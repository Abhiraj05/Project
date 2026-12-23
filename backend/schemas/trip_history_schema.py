from pydantic import BaseModel, ConfigDict
from typing import Literal

# Describes a persisted trip-history record returned by the API.
class TripHistoryFetch(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    trip_id: int
    user_id: int
    status: str


# Validates a requested status change for a saved trip.
class TripHistoryUpdate(BaseModel):
    status: Literal["upcoming", "booking_requested", "completed", "cancelled"]
