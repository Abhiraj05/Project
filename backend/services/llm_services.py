import json
import asyncio
from fastapi import HTTPException, status
from langchain.agents.structured_output import StructuredOutputError
from pydantic import ValidationError
from prompt.preference_recommendation import PREFERENCE_RECOMMENDATION
from core.llm_config import client, GROQ_MODEL
from schemas.preference_recommendation_schema import PreferenceRecommendationSchema
from schemas.trip_plan_schema import CustomTripItinerary
from agent.agent_client import get_travel_agent
from mcp_integration.config import settings

class Preference_LLM_Service:
    async def generate_preference_recommendations(preferences : dict):
        user_prompt = f"""
    Analyze the following user travel preferences:
    {json.dumps(preferences, indent=2)}

    Generate personalized travel destination recommendations
    based on these preferences.

    Return only the required JSON recommendation structure.
    """
        response = await client.chat.completions.create(
        model=GROQ_MODEL,
        messages=[
            {
                "role": "system",
                "content": PREFERENCE_RECOMMENDATION
            },
            {
                "role": "user",
                "content": user_prompt
            }
        ],
        temperature=0.3,
        max_completion_tokens=2000
    )

       

        llm_output = response.choices[0].message.content

        if not llm_output:
            raise ValueError("LLM returned an empty response")

        validated_response = PreferenceRecommendationSchema.model_validate_json(
        llm_output
    )

        return validated_response.model_dump()


class Generate_Trip_Service:

    async def generate_trip(trip_plan_data: dict):
       

        user_prompt = f"""
Create a custom trip itinerary from the following
user-selected trip details:

{json.dumps(trip_plan_data, indent=2, default=str)}

Return only the JSON object required by the system instructions.
"""

        try:
            async with asyncio.timeout(settings.trip_timeout):
                # Agent discovery and all LLM/tool turns share one deadline.
                agent = await get_travel_agent()
                response = await agent.ainvoke({
                    "messages": [
                        {"role": "user", "content": user_prompt}
                    ]
                })
        except StructuredOutputError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Trip planner could not produce a valid itinerary. Please retry.",
            ) from exc
        except TimeoutError as exc:
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="Trip planning timed out while waiting for travel services.",
            ) from exc

        structured_response = response.get("structured_response")
        if structured_response is None:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Trip planner did not return a structured itinerary. Please retry.",
            )

        try:
            itinerary = CustomTripItinerary.model_validate(structured_response)
        except ValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Trip planner returned an itinerary that did not match the required format.",
            ) from exc

        for field in (
            "origin",
            "destination",
            "departure_date",
            "return_date",
            "travelers",
            "total_budget",
        ):
            requested_value = trip_plan_data[field]
            if field in {"origin", "destination"}:
                matches = (
                    getattr(itinerary, field).strip().casefold()
                    == str(requested_value).strip().casefold()
                )
            else:
                matches = getattr(itinerary, field) == requested_value

            if not matches:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Trip planner returned a plan that does not match the requested {field}.",
                )

        return itinerary.model_dump(mode="json")
