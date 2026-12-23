from pydantic import BaseModel, Field
from typing import Literal

# Validates the account details submitted during sign-up.
class UserSchema(BaseModel):
    name: str = Field(description="name of the user")
    email: str = Field(description="user email id")
    gender: Literal["Male", "Female"] | None = Field(default=None, description="user gender")
    password: str = Field(min_length=8, max_length=128, description="user password")
    phone_no: str | None = Field(default=None, min_length=10, max_length=13, description="users phone number")
