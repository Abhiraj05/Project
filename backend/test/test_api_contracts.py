import pytest
from pydantic import ValidationError

from schemas.set_new_password_schema import SetNewPasswordSchema
from schemas.trip_history_schema import TripHistoryUpdate
from schemas.user_schema import UserSchema
from services.otp_generation import generate_otp


def test_signup_contract_allows_optional_profile_fields():
    user = UserSchema(
        name="Taylor Traveler",
        email="taylor@example.com",
        password="SecurePass123",
    )

    assert user.gender is None
    assert user.phone_no is None


def test_password_update_contract_requires_reset_token():
    request = SetNewPasswordSchema(
        user_password="SecurePass123",
        reset_token="a" * 43,
    )

    assert request.reset_token == "a" * 43
    with pytest.raises(ValidationError):
        SetNewPasswordSchema(user_password="SecurePass123")


def test_trip_history_accepts_frontend_approval_status():
    update = TripHistoryUpdate(status="booking_requested")

    assert update.status == "booking_requested"
    with pytest.raises(ValidationError):
        TripHistoryUpdate(status="unknown")


def test_password_reset_code_has_six_digits():
    otp = generate_otp()

    assert len(otp) == 6
    assert otp.isdigit()
