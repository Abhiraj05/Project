from pydantic import BaseModel, Field, ConfigDict, EmailStr, field_validator
from typing import Literal

pref_travel_style = Literal["adventure", "relaxation", "luxury", "culture", "budget", "family"]

budget_preferences = Literal["budget", "mid-range", "premium", "luxury"]

class EditPersonalInfo(BaseModel): 
    name : str = Field(min_length=2 , max_length=50 , description="user name")
    email : str = EmailStr
    travel_style : list[pref_travel_style] = Field(default="adventure")
    budget_preference : list[budget_preferences] = Field(default="budget")

class UserProfileFetch(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    fullname: str = Field(min_length=2, max_length=50)
    email: EmailStr
    travel_style: str = "adventure"
    budget: str = "budget"
    preferences: list[str] = Field(default_factory=list)

    @field_validator("travel_style", "budget", mode="before")
    @classmethod
    def normalize_lowercase(cls, value):
        if isinstance(value, str):
            return value.strip().lower().replace("_", "-")
        return value