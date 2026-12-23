from pydantic import BaseModel, Field

# Validates the new password and its single-use reset token.
class SetNewPasswordSchema(BaseModel):
    user_password: str = Field(description="user new password")
    reset_token: str = Field(min_length=32, description="single-use password reset token")