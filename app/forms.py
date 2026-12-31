"""Focus-scoped WTForms used by server-rendered routes.

All POST forms are CSRF-protected by Flask-WTF. WTForms handles structural
validation; domain services repeat critical checks because HTTP handlers must
never be the only line of defence.
"""

from __future__ import annotations

import uuid

from flask import current_app
from flask_wtf import FlaskForm
from wtforms import (
    BooleanField,
    HiddenField,
    PasswordField,
    SelectField,
    StringField,
    TextAreaField,
    SubmitField,
)
from wtforms.validators import DataRequired, Email, EqualTo, Length, Optional, ValidationError

from .constants import ACCOUNT_DEPOSIT_CENTS, ACCOUNT_DEPOSIT_ERROR, NETWORK_CHOICES, TIER_CHOICES
from .services.payments import validate_tx_hash, validate_wallet_address
from .services.errors import ServiceError
from .utils import is_valid_referral_code, normalize_referral_code, normalize_mobile_number, parse_money_to_cents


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
    mobile_number = StringField(
        "Mobile number",
        default="+91 ",
        filters=[_strip],
        validators=[DataRequired(message="Enter your mobile number."), Length(max=32)],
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
    referral_code = StringField(
        "Use a referral code",
        filters=[_strip],
        validators=[Length(max=16)],
    )
    accept_terms = BooleanField(
        "I understand that projected credits are estimates",
        validators=[DataRequired(message="Please acknowledge that credits shown in projections are estimates.")],
    )
    submit = SubmitField("Create account")

    def validate_referral_code(self, field) -> None:
        normalized = normalize_referral_code(field.data)
        if normalized and not is_valid_referral_code(normalized):
            raise ValidationError("Enter a valid referral code.")

    def validate_mobile_number(self, field) -> None:
        if not field.data:
            raise ValidationError("Enter a valid international mobile number, including country code.")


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


class ForgotPasswordForm(FlaskForm):
    email = StringField(
        "Email address",
        filters=[_strip],
        validators=[DataRequired(), Email(), Length(max=255)],
    )
    submit = SubmitField("Send reset link")


class ResetPasswordForm(FlaskForm):
    password = PasswordField(
        "New password",
        validators=[DataRequired(), Length(min=12, max=128, message="Use 12–128 characters.")],
    )
    confirm_password = PasswordField(
        "Confirm new password",
        validators=[
            DataRequired(),
            EqualTo("password", message="Passwords do not match."),
        ],
    )
    submit = SubmitField("Update password")


class ProfileChangeRequestForm(FlaskForm):
    """A complete proposed profile snapshot reviewed as one decision."""

    full_name = StringField(
        "Full name", filters=[_strip], validators=[DataRequired(), Length(min=2, max=80)]
    )
    email = StringField(
        "Email address", filters=[_strip], validators=[DataRequired(), Email(), Length(max=255)]
    )
    mobile_number = StringField(
        "Mobile number", filters=[_strip], validators=[DataRequired(), Length(max=32)]
    )
    submit = SubmitField("Submit profile change request")

    def validate_mobile_number(self, field) -> None:
        if not normalize_mobile_number(field.data):
            raise ValidationError("Enter a valid international mobile number, including country code.")


class ProfileChangeDecisionForm(FlaskForm):
    decision = SelectField(
        "Decision", choices=[("approved", "Approve all requested changes"), ("rejected", "Reject request")],
        validators=[DataRequired()],
    )
    review_note = StringField("Review note", filters=[_strip], validators=[Optional(), Length(max=500)])
    submit = SubmitField("Record decision")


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
        choices=[("investor", "Investor"), ("owner", "Member (account owner)"), ("admin", "Administrator")],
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
        "Unique ID / referral ID",
        filters=[lambda value: normalize_referral_code(_strip(value))],
        validators=[DataRequired(), Length(min=10, max=10, message="Use exactly 10 characters.")],
    )
    new_password = PasswordField(
        "Set a new password",
        validators=[Optional(), Length(min=12, max=128, message="Use 12–128 characters.")],
    )

    def validate_referral_code(self, field) -> None:
        if not is_valid_referral_code(field.data):
            raise ValidationError("Use exactly 10 characters from the member-ID alphabet.")


class DepositForm(FlaskForm):
    amount = StringField(
        "Amount",
        default="500.00",
        filters=[_strip],
        validators=[DataRequired()],
    )
    network = SelectField(
        "Network",
        id="deposit_network",
        choices=[("", "Choose a network"), *NETWORK_CHOICES],
        validators=[DataRequired()],
    )
    source_address = StringField(
        "Sending wallet address",
        filters=[_strip],
        validators=[DataRequired(), Length(min=20, max=128)],
    )
    transaction_id = StringField(
        "Transaction ID",
        filters=[_strip],
        validators=[DataRequired(message="Enter the deposit transaction ID."), Length(max=128)],
        render_kw={"placeholder": "BSC: 0x + 64 hex characters · TRON: 64 hex characters"},
    )
    submit = SubmitField("Create deposit request")

    def validate_amount(self, field) -> None:
        try:
            cents = parse_money_to_cents(field.data)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if cents < ACCOUNT_DEPOSIT_CENTS:
            raise ValidationError(ACCOUNT_DEPOSIT_ERROR)
        field.cents = cents

    def validate_source_address(self, field) -> None:
        try:
            validate_wallet_address(field.data, self.network.data)
        except ServiceError as exc:
            raise ValidationError(exc.message) from exc

    def validate_transaction_id(self, field) -> None:
        try:
            field.data = validate_tx_hash(field.data, self.network.data)
        except ServiceError as exc:
            raise ValidationError(exc.message) from exc


class WithdrawalForm(FlaskForm):
    request_token = HiddenField(default=lambda: uuid.uuid4().hex, validators=[DataRequired()])
    amount = StringField(
        "Amount",
        filters=[_strip],
        validators=[DataRequired()],
    )
    acknowledge = BooleanField(
        "I confirm the amount and my registered withdrawal address",
        validators=[DataRequired(message="Please confirm the withdrawal details.")],
    )
    submit = SubmitField("Request withdrawal")

    def validate_request_token(self, field) -> None:
        try:
            uuid.UUID(field.data)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValidationError("Invalid withdrawal request token. Refresh the form.") from exc

    def validate_amount(self, field) -> None:
        _money_range(
            minimum=current_app.config["WITHDRAWAL_MIN_CENTS"],
        )(self, field)

class SpotWithdrawalForm(WithdrawalForm):
    """Spot bonuses have no scheduled withdrawal minimum."""

    def validate_amount(self, field) -> None:
        _money_range(minimum=1)(self, field)


class WithdrawalAddressForm(FlaskForm):
    network = SelectField(
        "Network", choices=[("", "Choose a network"), *NETWORK_CHOICES],
        validators=[DataRequired()],
    )
    address = StringField(
        "Wallet address", filters=[_strip], validators=[DataRequired(), Length(min=20, max=128)]
    )
    submit = SubmitField("Continue to email verification")

    def validate_address(self, field) -> None:
        try:
            validate_wallet_address(field.data, self.network.data)
        except ServiceError as exc:
            raise ValidationError(exc.message) from exc


class WithdrawalAddressOTPForm(FlaskForm):
    code = StringField(
        "Email verification code", filters=[_strip],
        validators=[DataRequired(), Length(min=6, max=6)],
    )
    submit = SubmitField("Verify and continue")

    def validate_code(self, field) -> None:
        if not field.data.isascii() or not field.data.isdigit():
            raise ValidationError("Enter the six-digit code sent to your email.")


class WithdrawalAddressDecisionForm(FlaskForm):
    decision = SelectField(
        "Decision",
        choices=[("approved", "Approve address change"), ("rejected", "Reject address change")],
        validators=[DataRequired()],
    )
    rejection_reason = TextAreaField(
        "Rejection reason", filters=[_strip], validators=[Optional(), Length(max=500)]
    )
    submit = SubmitField("Record decision")

    def validate(self, extra_validators=None):
        valid = super().validate(extra_validators=extra_validators)
        if self.decision.data == "rejected" and not self.rejection_reason.data:
            self.rejection_reason.errors.append("Enter a reason when rejecting an address change.")
            valid = False
        return valid


class InvestmentForm(FlaskForm):
    amount = StringField(
        "Amount",
        filters=[_strip],
        validators=[DataRequired()],
    )
    acknowledge = BooleanField(
        "I understand that projected credits are estimates",
        validators=[DataRequired(message="Please acknowledge that credits shown in projections are estimates.")],
    )
    submit = SubmitField("Open position")

    def validate_amount(self, field) -> None:
        _money_range()(self, field)


class ConfirmActionForm(FlaskForm):
    """An empty CSRF-protected form for state-changing buttons."""

    submit = SubmitField("Confirm")
