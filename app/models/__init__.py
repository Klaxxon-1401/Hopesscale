"""Import models once so SQLAlchemy and Alembic see the full metadata graph."""

from .base import Base, utcnow
from .investment import Investment
from .investment_return import InvestmentReturnAccrual, InvestmentReturnSettlement
from .referral import DepositReferralCommission, Referral, ReferralCommission
from .tenant import Tenant
from .transaction import Transaction
from .user import User
from .wallet import Wallet
from .service_fee import AdminFeeWallet, AdminFeeCredit
from .email_otp import EmailOTPChallenge
from .profile_change import ProfileChangeRequest
from .withdrawal_address import WithdrawalAddress, WithdrawalAddressChangeRequest

__all__ = [
    "AdminFeeWallet",
    "AdminFeeCredit",
    "EmailOTPChallenge",
    "ProfileChangeRequest",
    "WithdrawalAddress",
    "WithdrawalAddressChangeRequest",
    "Base",
    "DepositReferralCommission",
    "Investment",
    "InvestmentReturnAccrual",
    "InvestmentReturnSettlement",
    "Referral",
    "ReferralLevelSet",
    "ReferralMembership",
    "ReferralDepositSnapshot",
    "ReferralAward",
    "ReferralAudit",
    "ReferralCommission",
    "Tenant",
    "Transaction",
    "User",
    "Wallet",
    "utcnow",
]

from .referral_sets import ReferralLevelSet, ReferralMembership, ReferralDepositSnapshot, ReferralAward, ReferralAudit
