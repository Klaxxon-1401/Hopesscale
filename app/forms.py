"""Focus-scoped WTForms used by server-rendered routes.

All POST forms are CSRF-protected by Flask-WTF. WTForms handles structural
validation; domain services repeat critical checks because HTTP handlers must
never be the only line of defence.
"""

from __future__ import annotations

from flask import current_app
from flask_wtf import FlaskForm
from wtforms import (
    BooleanField,
    PasswordField,
    SelectField,
    StringField,
    SubmitField,
)
from wtforms.validators import DataRequired, Email, EqualTo, Length, Optional, ValidationError

from .constants import ACCOUNT_DEPOSIT_CENTS, ACCOUNT_DEPOSIT_ERROR, NETWORK_CHOICES, TIER_CHOICES
from .services.payments import validate_wallet_address
from .services.errors import ServiceError
from .utils import is_valid_referral_code, normalize_referral_code, parse_money_to_cents


def _strip(value: str | None) -> str:
    return (value or "").strip()


def _money_range(minimum: int | None = None, maximum: int | None = None):
    """Validate a currency input and attach exact integer cents to the field."""

    def validate(form, field) -> None:
        try:
            cents = parse_money_to_cents(field.data)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if minimum is not None and cents < minimum:
            raise ValidationError(f"Minimum amount is ${minimum / 100:,.2f}.")
        if maximum is not None and cents > maximum:
            raise ValidationError(f"Maximum amount is ${maximum / 100:,.2f}.")
        field.cents = cents

    return validate


class SignupForm(FlaskForm):
    tier_code = SelectField(
        "Account tier",
        choices=TIER_CHOICES,
        default="finpulse",
        validators=[DataRequired()],
    )
    full_name = StringField(
        "Full name",
        filters=[_strip],
        validators=[DataRequired(), Length(min=2, max=80)],
    )
    email = StringField(
        "Email address",
        filters=[_strip],
        validators=[DataRequired(), Email(), Length(max=255)],
    )
    password = PasswordField(
        "Password",
        validators=[
            DataRequired(),
            Length(
                min=12,
                max=128,
                message="Use 12–128 characters for your password.",
            ),
        ],
    )
    confirm_password = PasswordField(
        "Confirm password",
        validators=[
            DataRequired(),
            EqualTo("password", message="Passwords do not match."),
        ],
    )
    workspace_name = StringField(
        "Workspace name",
        filters=[_strip],
        validators=[Length(max=60)],
    )
    referral_code = StringField(
        "Invite code",
        filters=[_strip],
        validators=[Length(max=16)],
    )
    accept_terms = BooleanField(
        "I understand this is a demo, not a real investment service",
        validators=[DataRequired(message="Please confirm that this is a demo.")],
    )
    submit = SubmitField("Create account")

    def validate_referral_code(self, field) -> None:
        if field.data and not is_valid_referral_code(normalize_referral_code(field.data)):
            raise ValidationError("Enter a valid invite code.")

    def validate(self, extra_validators=None) -> bool:
        # Validate the declared fields first, then enforce the conditional rule:
        # a workspace name is required only for self-service workspace creation.
        # Invited members join the inviter's existing workspace.
        valid = super().validate(extra_validators=extra_validators)
        if not self.referral_code.data and not self.workspace_name.data:
            self.workspace_name.errors.append(
                "Choose a workspace name, or use an invite code."
            )
            valid = False
        return valid


class LoginForm(FlaskForm):
    email = StringField(
        "Email address",
        filters=[_strip],
        validators=[DataRequired(), Email(), Length(max=255)],
    )
    password = PasswordField(
        "Password",
        validators=[DataRequired(), Length(min=1, max=128)],
    )
    submit = SubmitField("Sign in")


class AdminUserForm(FlaskForm):
    """Account fields an administrator may edit without rewriting the ledger."""

    full_name = StringField(
        "Full name", filters=[_strip], validators=[DataRequired(), Length(min=2, max=80)]
    )
    email = StringField(
        "Email address", filters=[_strip], validators=[DataRequired(), Email(), Length(max=255)]
    )
    role = SelectField(
        "Role",
        choices=[("investor", "Investor"), ("owner", "Workspace owner"), ("admin", "Administrator")],
        validators=[DataRequired()],
    )
    tier_code = SelectField(
        "Account tier", choices=TIER_CHOICES, validators=[DataRequired()]
    )
    status = SelectField(
        "Account status",
        choices=[("active", "Active"), ("suspended", "Suspended")],
        validators=[DataRequired()],
    )
    referral_code = StringField(
        "Referral code",
        filters=[lambda value: normalize_referral_code(_strip(value))],
        validators=[DataRequired(), Length(min=4, max=16)],
    )
    workspace_name = StringField(
        "Workspace name", filters=[_strip], validators=[DataRequired(), Length(min=2, max=80)]
    )
    new_password = PasswordField(
        "Set a new password",
        validators=[Optional(), Length(min=12, max=128, message="Use 12–128 characters.")],
    )

    def validate_referral_code(self, field) -> None:
        if not is_valid_referral_code(field.data):
            raise ValidationError("Use 4–16 letters or numbers.")


class DepositForm(FlaskForm):
    amount = StringField(
        "Amount",
        default="1000.00",
        filters=[_strip],
        validators=[DataRequired()],
    )
    network = SelectField(
        "Network",
        choices=NETWORK_CHOICES,
        validators=[DataRequired()],
    )
    source_address = StringField(
        "Sending wallet address",
        filters=[_strip],
        validators=[DataRequired(), Length(min=20, max=128)],
    )
    transaction_id = StringField(
        "Transaction ID (optional)",
        filters=[_strip],
        validators=[Length(max=64)],
        render_kw={"placeholder": "e.g. TX-1234567890"},
    )
    submit = SubmitField("Create deposit request")

    def validate_amount(self, field) -> None:
        try:
            cents = parse_money_to_cents(field.data)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if cents != ACCOUNT_DEPOSIT_CENTS:
            raise ValidationError(ACCOUNT_DEPOSIT_ERROR)
        field.cents = cents

    def validate_source_address(self, field) -> None:
        try:
            validate_wallet_address(field.data, self.network.data)
        except ServiceError as exc:
            raise ValidationError(exc.message) from exc


class WithdrawalForm(FlaskForm):
    account_id = StringField("Deposit account", validators=[DataRequired()])
    include_affiliate = BooleanField("Include available affiliate commissions")
    amount = StringField(
        "Amount",
        filters=[_strip],
        validators=[DataRequired()],
    )
    network = SelectField(
        "Network",
        choices=NETWORK_CHOICES,
        validators=[DataRequired()],
    )
    destination_address = StringField(
        "Destination wallet address",
        filters=[_strip],
        validators=[DataRequired(), Length(min=20, max=128)],
    )
    acknowledge = BooleanField(
        "I understand this is a demo request and no real funds are sent",
        validators=[DataRequired(message="Please confirm this is a demo request.")],
    )
    submit = SubmitField("Request withdrawal")

    def validate_amount(self, field) -> None:
        _money_range(
            minimum=current_app.config["WITHDRAWAL_MIN_CENTS"],
        )(self, field)

    def validate_destination_address(self, field) -> None:
        try:
            validate_wallet_address(field.data, self.network.data)
        except ServiceError as exc:
            raise ValidationError(exc.message) from exc


class InvestmentForm(FlaskForm):
    amount = StringField(
        "Amount",
        filters=[_strip],
        validators=[DataRequired()],
    )
    acknowledge = BooleanField(
        "I understand this demo position does not buy securities and its returns are examples",
        validators=[DataRequired(message="Please confirm this is a demo position.")],
    )
    submit = SubmitField("Open position")

    def validate_amount(self, field) -> None:
        _money_range(maximum=5_000_000_00)(self, field)


class ConfirmActionForm(FlaskForm):
    """An empty CSRF-protected form for state-changing buttons."""

    submit = SubmitField("Confirm")
