"""Domain constants shared by routes, services, templates and tests."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Plan:
    code: str
    name: str
    min_cents: int
    term_months: int
    monthly_rate_bps: int
    description: str
    accent: str
    risk: str = "Illustrative"

    @property
    def monthly_rate_percent(self) -> str:
        return f"{self.monthly_rate_bps / 100:.2f}%"

    @property
    def annual_rate_percent(self) -> str:
        # A simple annualisation for display only; not a promise of compounding.
        return f"{self.monthly_rate_bps * 12 / 100:.2f}%"


# The monthly rates are deliberately illustrative. They are stored in basis
# points (1 bps = 0.01%) so all calculations stay in integers.
PLANS: dict[str, Plan] = {
    "foundation": Plan(
        code="foundation",
        name="Foundation",
        min_cents=10_000,
        term_months=6,
        monthly_rate_bps=75,
        description="Legacy illustrative plan retained for compatibility with older local records.",
        accent="gold",
    ),
    "meridian": Plan(
        code="meridian",
        name="Meridian",
        min_cents=100_000,
        term_months=12,
        monthly_rate_bps=125,
        description="The balanced demo portfolio with a twelve-month distribution schedule.",
        accent="amber",
    ),
    "summit": Plan(
        code="summit",
        name="Summit",
        min_cents=500_000,
        term_months=24,
        monthly_rate_bps=175,
        description="A longer illustrated horizon for testing multi-year ledger projections.",
        accent="warm",
    ),
}

PLAN_CHOICES = [(plan.code, plan.name) for plan in PLANS.values()]


# --------------------------------------------------------------------------
# Deposit and withdrawal economics
# --------------------------------------------------------------------------
WITHDRAWAL_FEE_BPS = 200
ACCOUNT_DEPOSIT_CENTS = 50_000
ACCOUNT_DEPOSIT_ERROR = "Each new account requires a minimum deposit of $500."
# The 10th and 25th are UTC settlement and withdrawal-request dates.
WITHDRAWAL_REQUEST_DAYS = (10, 25)


# Referral commission schedule
# --------------------------------------------------------------------------
# Level 1 = the investor's direct referrer; level 2 = that person's referrer,
# and so on. Each entry is a percentage of the *investor's principal* expressed
# in basis points. The tree stops after five levels.
REFERRAL_RATES_BPS: tuple[int, ...] = (300, 100, 50, 25, 25)

REFERRAL_LEVELS = tuple(
    {
        "level": index + 1,
        "rate_bps": rate,
        "rate_percent": f"{rate / 100:.2f}%",
    }
    for index, rate in enumerate(REFERRAL_RATES_BPS)
)

@dataclass(frozen=True)
class AccountTier:
    code: str
    name: str
    entry_amount_usd_cents: int
    spot_bonus_bps: int
    monthly_return_usd_cents: int
    term_months: int
    referral_rates_bps: tuple[int, ...]
    description: str
    # Kept as a compatibility property for older configuration readers. These
    # dates are withdrawal windows, not return-payment dates.
    payout_days: tuple[int, int] = WITHDRAWAL_REQUEST_DAYS


TIERS: dict[str, AccountTier] = {
    "finpulse": AccountTier(
        code="finpulse",
        name="Hopesscale",
        entry_amount_usd_cents=ACCOUNT_DEPOSIT_CENTS,
        spot_bonus_bps=500,
        monthly_return_usd_cents=12_381,
        term_months=15,
        referral_rates_bps=REFERRAL_RATES_BPS,
        description=(
            "Minimum deposit of $500. A 5% one-time deposit bonus "
            "applies to the verified deposit. The monthly return is "
            "calculated at 12.381% of actual principal, divided by the "
            "calendar month's actual number of days, and accrued daily "
            "after each completed 24-hour period for 15 months. Returns settle on the 10th and 25th UTC. "
            "Spot bonuses are separately withdrawable after 24 hours. Combined returns and referrals are withdrawable on the 10th and 25th (UTC)."),
        ),
}
TIER_CHOICES = [(tier.code, tier.name) for tier in TIERS.values()]
REFERRAL_RATES_BY_TIER = {
    code: tier.referral_rates_bps for code, tier in TIERS.items()
}


# Payment networks used by the manual deposit/withdrawal flow.
NETWORKS: dict[str, str] = {
    "bsc": "Binance Smart Chain",
    "tron": "Tron Chain",
}
NETWORK_CHOICES = list(NETWORKS.items())


TRANSACTION_KIND_LABELS = {
    "deposit": "Deposit",
    "withdrawal": "Withdrawal",
    "withdrawal_refund": "Withdrawal refund",
    "investment": "Position allocation",
    "return": "Distribution credit",
    "referral": "Referral commission",
}

TRANSACTION_STATUS_LABELS = {
    "pending": "Pending",
    "completed": "Completed",
    "rejected": "Rejected",
    "failed": "Failed",
}

INVESTMENT_STATUS_LABELS = {
    "active": "Active",
    "matured": "Matured",
    "cancelled": "Cancelled",
}
