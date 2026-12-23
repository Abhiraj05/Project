from pydantic import BaseModel, Field

# Validates the email address and one-time code during password recovery.
class VerifyOtpSchema(BaseModel):
    user_email: str = Field(description="user email")
    otp: int = Field(description="otp")