from pydantic import BaseModel, Field


# Describes one destination suggested from the user's travel preferences.
class DestinationRecommendation(BaseModel):
    destination_name: str
    country: str
    continent: str
    category: str
    starting_price: float | None
    currency: str
    description: str
    ideal_duration: str
    best_time_to_visit: str


# Wraps the destination recommendations returned by the recommendation service.
class PreferenceRecommendationSchema(BaseModel):
    recommendations: list[DestinationRecommendation]