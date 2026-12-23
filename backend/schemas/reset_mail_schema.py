from pydantic import BaseModel, Field 

# Validates the email address used to request a password-reset code.
class ResetMailSchema(BaseModel):
    user_email: str = Field(description="user email")