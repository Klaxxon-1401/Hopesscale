"""Post approved withdrawal fees to the administrative wallet."""

from sqlalchemy import select

from ..extensions import db
from ..models import AdminFeeCredit, AdminFeeWallet, Tenant, Transaction
from ..constants import WITHDRAWAL_FEE_BPS
from ..utils import basis_points
from .errors import ServiceError


def verified_withdrawal_fee(request: Transaction) -> tuple[int, int]:
    """Validate the recorded payout terms without inventing historical values."""
    details = request.details or {}
    fee, net = details.get("service_fee_cents"), details.get("requested_net_cents")
    gross = details.get("requested_gross_cents", request.amount_cents)
    if (type(fee) is not int or type(net) is not int or type(gross) is not int
            or gross != request.amount_cents or net < 0 or fee < 0 or net + fee != gross
            or fee != basis_points(gross, WITHDRAWAL_FEE_BPS)
            or details.get("service_fee_bps", WITHDRAWAL_FEE_BPS) != WITHDRAWAL_FEE_BPS):
        raise ServiceError("Withdrawal fee or net amount requires manual review.")
    return fee, net


def credit_withdrawal_fee(request: Transaction) -> None:
    """Credit once inside the caller's approval transaction."""
    if request.kind != "withdrawal" or request.status != "completed":
        raise ServiceError("Only completed withdrawals can credit service fees.")
    fee, _ = verified_withdrawal_fee(request)
    if fee <= 0:
        return
    # Serialize first-time wallet creation and subsequent credits per tenant.
    db.session.scalar(select(Tenant).where(Tenant.id == request.tenant_id).with_for_update())
    wallet = db.session.get(
        AdminFeeWallet, request.tenant_id, with_for_update=True, populate_existing=True,
    )
    # A concurrent caller may have posted the credit while we waited for the lock.
    existing = db.session.scalar(
        select(AdminFeeCredit).where(AdminFeeCredit.withdrawal_id == request.id)
    )
    if existing is not None:
        return
    if wallet is None:
        wallet = AdminFeeWallet(tenant_id=request.tenant_id, balance_cents=0)
        db.session.add(wallet)
        db.session.flush()
    wallet.balance_cents += fee
    db.session.add(AdminFeeCredit(
        tenant_id=request.tenant_id, withdrawal_id=request.id, amount_cents=fee,
    ))
    db.session.flush()
