from pydantic import BaseModel, Field, ConfigDict, model_validator, field_validator
from datetime import date, timedelta
from typing import Any, Literal

# Allowed travel-interest values accepted when creating a trip plan.
TravelInterest = Literal[
    "adventure",
    "culture",
    "food",
    "relaxation",
    "nature",
    "shopping",
] 


# Describes the budget allocated to one trip date.
class DailyBudgetAllocation(BaseModel):
    date: date
    amount_inr: int = Field(ge=0)


# Validates budget categories and daily allowances for a whole travel group.
class TripBudgetAllocation(BaseModel):
    """Gemini's whole-group INR envelopes, validated independently in Python."""

    currency: Literal["INR"]
    flights_inr: int = Field(ge=0)
    accommodation_inr: int = Field(ge=0)
    food_inr: int = Field(ge=0)
    activities_inr: int = Field(ge=0)
    transportation_inr: int = Field(ge=0)
    other_inr: int = Field(ge=0)
    daily_food: list[DailyBudgetAllocation]
    daily_activities: list[DailyBudgetAllocation]

    @property
    def total_allocated_inr(self) -> int:
        return sum((
            self.flights_inr,
            self.accommodation_inr,
            self.food_inr,
            self.activities_inr,
            self.transportation_inr,
            self.other_inr,
        ))

# Validates the trip details submitted for itinerary generation.
class TripPlanCreate(BaseModel):
    origin: str = Field(min_length=2, max_length=100)
    destination: str = Field(description="name of the destination", min_length=2, max_length=100)
    departure_date: date
    return_date: date
    total_budget: int = Field(ge=10000, description="total budget of user")
    travelers: int = Field(gt=0, le=20, description="no of travelers")
    travel_interests: list[TravelInterest] = Field(
        default_factory=list
    )
    guest_nationality: str | None = Field(default=None, min_length=2, max_length=2)

    @field_validator("guest_nationality")
    @classmethod
    def validate_guest_nationality(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = value.strip().upper()
        if not normalized.isalpha():
            raise ValueError("Guest nationality must be an ISO alpha-2 country code")
        return normalized

    @model_validator(mode="after")
    def validate_dates(self):
        if self.return_date <= self.departure_date:
            raise ValueError("Return date must be after departure date")
        if (self.return_date - self.departure_date).days >= 31:
            raise ValueError("Trip duration cannot exceed 31 calendar days")
        return self


# Describes flight search status, returned options, and any search note.
class FlightInformation(BaseModel):
    search_status: Literal["success", "unavailable"] = "unavailable"
    # Flight tool response fields can vary; preserve the returned data as-is.
    # Flight provider fields vary; an object item schema avoids emitting an
    # unconstrained JSON Schema item (`items: {}`) to Gemini structured output.
    flight_options: list[dict[str, Any]] = Field(default_factory=list, max_length=1)
    search_note: str | None = Field(default=None, max_length=300)


# Represents a recommended accommodation or restaurant.
class PlaceRecommendation(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    provider_id: str | None = Field(default=None, max_length=512)
    details: str = Field(default="", max_length=500)
    price_note: str | None = Field(default=None, max_length=200)


# Groups estimated trip costs by expense category.
class TripCostBreakdown(BaseModel):
    flights: float = Field(ge=0)
    accommodation: float = Field(ge=0)
    food: float = Field(ge=0)
    transportation: float = Field(ge=0)
    activities: float = Field(ge=0)


# Provenance levels used for cost-breakdown categories and priced activities.
PriceStatus = Literal["verified", "estimated", "unavailable"]


# Describes one planned activity within a trip day.
class TripActivity(BaseModel):
    provider_id: str | None = Field(default=None, max_length=512)
    time: str | None = Field(default=None, max_length=40)
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    estimated_cost: float = Field(default=0, ge=0)
    price_status: PriceStatus = "unavailable"
    source_amount: float | None = Field(default=None, ge=0)
    source_currency: str | None = Field(default=None, min_length=3, max_length=3)
    amount_unit_type: Literal["PAX", "SERVICE"] | None = None


# Groups the date, title, and activities for one day in an itinerary.
class TripDay(BaseModel):
    day_number: int = Field(ge=1, le=31)
    date: date
    title: str = Field(min_length=1, max_length=120)
    activities: list[TripActivity] = Field(default_factory=list, max_length=1)


# Defines the generated trip itinerary and its estimated costs and details.
class CustomTripItinerary(BaseModel):
    origin: str = Field(min_length=2, max_length=100)
    destination: str = Field(min_length=2, max_length=100)
    departure_date: date
    return_date: date
    travelers: int = Field(gt=0, le=20)
    total_budget: float = Field(gt=0)
    estimated_total_cost: float = Field(default=0, ge=0)
    currency: Literal["INR"] = "INR"
    summary: str = Field(min_length=10, max_length=500)
    cost_breakdown: TripCostBreakdown
    flight_information: FlightInformation = Field(default_factory=FlightInformation)
    accommodation_recommendations: list[PlaceRecommendation] = Field(
        default_factory=list, max_length=1
    )
    restaurant_recommendations: list[PlaceRecommendation] = Field(
        default_factory=list, max_length=3
    )
    days: list[TripDay] = Field(min_length=1, max_length=31)
    practical_tips: list[str] = Field(default_factory=list, max_length=8)
    budget_status: Literal["within_budget", "over_budget", "incomplete"] = "incomplete"
    data_limitations: list[str] = Field(default_factory=list, max_length=8)
    cost_provenance: dict[str, PriceStatus] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_itinerary_dates(self):
        if self.return_date <= self.departure_date:
            raise ValueError(
                f"return_date {self.return_date.isoformat()} must be after "
                f"departure_date {self.departure_date.isoformat()}"
            )

        expected_day_count = (self.return_date - self.departure_date).days + 1
        if len(self.days) != expected_day_count:
            raise ValueError(
                f"Itinerary contains {len(self.days)} days; expected {expected_day_count} "
                f"days for the inclusive range {self.departure_date.isoformat()} "
                f"through {self.return_date.isoformat()}"
            )

        for index, day in enumerate(self.days):
            expected_date = self.departure_date + timedelta(days=index)
            if day.day_number != index + 1 or day.date != expected_date:
                raise ValueError(
                    f"Day at index {index} has day_number={day.day_number} and "
                    f"date={day.date.isoformat()}; expected day_number={index + 1} "
                    f"and date={expected_date.isoformat()}"
                )

        self.estimated_total_cost = round(
            sum(self.cost_breakdown.model_dump().values()), 2
        )
        if self.estimated_total_cost > self.total_budget:
            self.budget_status = "over_budget"
        elif self.flight_information.search_status != "success" or self.data_limitations:
            self.budget_status = "incomplete"

        return self


# Describes trip-plan fields returned from a database-backed record.
class TripPlanFetch(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    destination: str
    departure_date: date
    return_date: date
    total_budget: int
    travelers: int
    travel_interests: list[str] | None


