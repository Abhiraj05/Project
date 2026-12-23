import asyncio
import logging
import time
from datetime import datetime
from sql.models.trip_plan_model import CustomTripPlan
from schemas.trip_plan_schema import TripPlanCreate
from sqlalchemy.ext.asyncio import AsyncSession
from services.llm_services import Generate_Trip_Service
from observability.tracing import observation, record_score, update_observation
from observability.config import settings as observability_settings

logger = logging.getLogger(__name__)

class Trip_Generation_Service:
    async def generate_trip(trip_plan_data: TripPlanCreate, current_user, db: AsyncSession):
        from mcp_integration.execution import request_id_context

        request = trip_plan_data.model_dump(mode="json")
        travel_days = (trip_plan_data.return_date - trip_plan_data.departure_date).days + 1
        with observation(
            "custom_trip_generation",
            input=request,
            metadata={
                "request_id": request_id_context.get(),
                "user_id": str(current_user.id),
                "environment": observability_settings.environment,
                "destination": trip_plan_data.destination,
                "travel_days": travel_days,
                "travelers": trip_plan_data.travelers,
                "pipeline_version": "trip-v2",
            },
        ) as trace:
            with observation("request_validation", metadata={"validator": "TripPlanCreate"}) as request_span:
                update_observation(request_span, output={"status": "passed"})
            
            # DIAGNOSTIC: Track total request time
            request_start = time.monotonic()
            try:
                itinerary = await Generate_Trip_Service.generate_trip(trip_plan_data.model_dump())
            except asyncio.CancelledError:
                request_duration = time.monotonic() - request_start
                logger.error(
                    "DIAGNOSTIC: Trip generation cancelled at root | "
                    "request_id=%s duration=%.2fs",
                    request_id_context.get(),
                    request_duration,
                )
                record_score(
                    trace,
                    name="generation_success",
                    value=0.0,
                    comment="CancelledError",
                )
                raise
            except Exception as exc:
                request_duration = time.monotonic() - request_start
                logger.error(
                    "DIAGNOSTIC: Trip generation failed | "
                    "request_id=%s exception=%s duration=%.2fs",
                    request_id_context.get(),
                    type(exc).__name__,
                    request_duration,
                )
                record_score(
                    trace,
                    name="generation_success",
                    value=0.0,
                    comment=type(exc).__name__,
                )
                raise
            finally:
                request_duration = time.monotonic() - request_start
                logger.info(
                    "DIAGNOSTIC: Trip generation completed | "
                    "request_id=%s duration=%.2fs",
                    request_id_context.get(),
                    request_duration,
                )
            record_score(trace, name="generation_success", value=1.0)
            record_score(
                trace,
                name="itinerary_complete",
                value=0.0 if itinerary.get("budget_status") == "incomplete" else 1.0,
            )
            record_score(
                trace,
                name="budget_status",
                value=str(itinerary.get("budget_status", "unknown")),
                data_type="CATEGORICAL",
            )
            with observation("trip_persistence"):
                db_generate_trip = CustomTripPlan(
                    user_id=current_user.id,
                    created_at=datetime.now(),
                    **trip_plan_data.model_dump(exclude={"origin", "guest_nationality"}),
                )

                try:
                    db.add(db_generate_trip)
                    await db.commit()
                    await db.refresh(db_generate_trip)
                except Exception:
                    await db.rollback()
                    raise

            response = {"trip": db_generate_trip, "itinerary": itinerary}
            with observation("final_response") as response_span:
                update_observation(response_span, output={
                    "status": "success",
                    "trip_id": getattr(db_generate_trip, "id", None),
                    "budget_status": itinerary.get("budget_status"),
                })
            update_observation(trace, output={
                "status": "success",
                "budget_status": itinerary.get("budget_status"),
                "estimated_total_cost": itinerary.get("estimated_total_cost"),
            })
            return response
