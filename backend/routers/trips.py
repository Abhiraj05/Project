import logging
from datetime import datetime, timezone

from fastapi import status, HTTPException, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import APIRouter
from sqlalchemy import and_, select
from db.db_connection import create_db_connection
from auth.jwt_token import get_current_user
from schemas.trip_history_schema import TripHistoryUpdate
from schemas.trip_plan_schema import TripPlanCreate
from sql.models.trip_history_model import TripHistory
from sql.models.trip_plan_model import CustomTripPlan
from dependencies.trip_rate_limit import trip_generation_rate_limit
from services.trip_generation_service import Trip_Generation_Service
from sql.models.preference_recommendation_model import PreferenceRecommendation

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/trip",
                   tags=["Trip"])


@router.get("/history")
async def get_trip_history(current_user=Depends(get_current_user),db: AsyncSession = Depends(create_db_connection)):
    """list the authenticated user's saved trips and statuses."""
    query = (
        select(CustomTripPlan, TripHistory.status)
        .outerjoin(
            TripHistory,
            and_(
                TripHistory.trip_id == CustomTripPlan.id,
                TripHistory.user_id == current_user.id,
            ),
        )
        .where(CustomTripPlan.user_id == current_user.id)
        .order_by(CustomTripPlan.created_at.desc())
    )
    rows = (await db.execute(query)).all()
    return [
        {
            "id": trip.id,
            "destination": trip.destination,
            "departure_date": trip.departure_date,
            "return_date": trip.return_date,
            "total_budget": trip.total_budget,
            "travelers": trip.travelers,
            "travel_interests": trip.travel_interests or [],
            "status": history_status or "upcoming",
        }
        for trip, history_status in rows
    ]


@router.put("/history/{trip_id}")
async def update_trip_history(
    trip_id: int,
    history_data: TripHistoryUpdate,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(create_db_connection),
):
    """update the status of an owned trip."""
    trip = await db.scalar(
        select(CustomTripPlan).where(
            CustomTripPlan.id == trip_id,
            CustomTripPlan.user_id == current_user.id,
        )
    )
    if trip is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="trip not found",
        )

    history = await db.scalar(
        select(TripHistory).where(
            TripHistory.trip_id == trip_id,
            TripHistory.user_id == current_user.id,
        )
    )
    if history is None:
        history = TripHistory(
            trip_id=trip_id,
            user_id=current_user.id,
            status=history_data.status,
            updated_at=datetime.now(timezone.utc),
        )
        db.add(history)
    else:
        history.status = history_data.status
        history.updated_at = datetime.now(timezone.utc)

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    return {"message": "trip history updated", "status": history.status}


@router.post("/custom-trip-plan", dependencies=[Depends(trip_generation_rate_limit)])
async def custom_trip_plan(trip_plan_data: TripPlanCreate, current_user=Depends(get_current_user),db: AsyncSession = Depends(create_db_connection)):
    """generate and persist a personalized itinerary."""
    return await Trip_Generation_Service.generate_trip(trip_plan_data = trip_plan_data , current_user = current_user , db=db)


@router.get("/suggested-trips")
async def suggested_trips(current_user=Depends(get_current_user),db: AsyncSession = Depends(create_db_connection)):
    """return recommendations saved for the user."""
    recommendation = await db.scalar(
        select(PreferenceRecommendation)
        .where(PreferenceRecommendation.user_id == current_user.id)
        .order_by(PreferenceRecommendation.created_at.desc())
        .limit(1)
    )
    if recommendation is None:
        return {"recommendations": []}
    return recommendation.preferences
