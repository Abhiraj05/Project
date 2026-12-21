import json
import asyncio
import logging
from datetime import date
from typing import Any
from fastapi import HTTPException, status
from langchain.agents.structured_output import StructuredOutputError
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_google_genai.chat_models import (
    GoogleAPIError,
    GoogleAuthenticationError,
    GoogleContextOverflowError,
    GoogleInvalidRequestError,
    GooglePermissionDeniedError,
    GoogleRateLimitError,
)
from pydantic import ValidationError
from schemas.provider_results import NormalizedProviderResult
from prompt.preference_recommendation import PREFERENCE_RECOMMENDATION
from core.llm_config import client
from schemas.preference_recommendation_schema import PreferenceRecommendationSchema
from schemas.trip_plan_schema import CustomTripItinerary
from agent.agent_client import (
    TRIP_BUDGET_PROMPT,
    TRIP_RESEARCH_PROMPT,
    get_structured_budget_model,
    get_structured_trip_model,
    get_trip_search_tools,
    llm,
)
from prompt.custom_trip import CUSTOM_TRIP_PROMPT
from mcp_integration.config import settings
from core.gemini_request_budget import GeminiInputBudgetExceeded, enforce_request_budget
from services.trip_budget import (
    BudgetAllocationError,
    select_daily_activity_results,
    validate_budget_allocation,
)
from services.provider_results import normalize_provider_result, collect_provider_ids
from services.required_searches import required_search_outcomes, required_search_failure_status
from observability.tracing import observation, update_observation
from observability.context import generation_stage
from observability.prompts import resolve_prompt

logger = logging.getLogger(__name__)


def _normalize_itinerary_cardinality(value: Any) -> Any:
    """Apply application-owned collection caps before strict Pydantic validation."""
    if hasattr(value, "model_dump"):
        value = value.model_dump()
    if not isinstance(value, dict):
        return value

    normalized = dict(value)
    flight_information = normalized.get("flight_information")
    if isinstance(flight_information, dict):
        flight_information = dict(flight_information)
        options = flight_information.get("flight_options")
        if isinstance(options, list):
            usable_options = [
                option for option in options
                if isinstance(option, dict) and option
            ]
            flight_information["flight_options"] = usable_options[:1]
            if not usable_options:
                flight_information["search_status"] = "unavailable"
                flight_information["search_note"] = (
                    "The flight provider did not return usable itinerary details."
                )
        normalized["flight_information"] = flight_information

    for field in ("accommodation_recommendations", "restaurant_recommendations"):
        rows = normalized.get(field)
        if isinstance(rows, list):
            normalized[field] = rows[:1]

    days = normalized.get("days")
    if isinstance(days, list):
        normalized_days = []
        for day in days:
            if not isinstance(day, dict):
                normalized_days.append(day)
                continue
            normalized_day = dict(day)
            activities = normalized_day.get("activities")
            if isinstance(activities, list):
                normalized_day["activities"] = activities[:1]
            normalized_days.append(normalized_day)
        normalized["days"] = normalized_days

    for field in ("practical_tips", "data_limitations"):
        rows = normalized.get(field)
        if isinstance(rows, list):
            normalized[field] = rows[:8]
    return normalized

class Preference_LLM_Service:
    async def generate_preference_recommendations(preferences : dict):
        user_prompt = f"""
    Analyze the following user travel preferences:
    {json.dumps(preferences, indent=2)}

    Generate personalized travel destination recommendations
    based on these preferences.

    Return only the required JSON recommendation structure.
    """
        messages = [
            SystemMessage(content=PREFERENCE_RECOMMENDATION),
            HumanMessage(content=user_prompt),
        ]
        enforce_request_budget(messages, call_path="preference_recommendations")
        preference_prompt = await resolve_prompt(
            "preference_recommendation", PREFERENCE_RECOMMENDATION
        )
        messages[0] = SystemMessage(content=preference_prompt.text)
        structured_model = client.with_structured_output(
            PreferenceRecommendationSchema,
            method="json_schema",
        )
        try:
            with generation_stage("preference_recommendation", prompt=preference_prompt):
                response = await structured_model.ainvoke(messages)
        except GoogleRateLimitError as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="The recommendation service quota or rate limit was reached. Please retry later.",
            ) from exc
        except (GoogleAuthenticationError, GooglePermissionDeniedError) as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The recommendation service LLM configuration is invalid.",
            ) from exc
        except GoogleContextOverflowError as exc:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="The recommendation request exceeds the Gemini model's context limit.",
            ) from exc
        except (GoogleInvalidRequestError, GoogleAPIError) as exc:
            logger.warning("Gemini preference request failed", extra={"error_type": type(exc).__name__})
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The recommendation service could not complete the request.",
            ) from exc
        if isinstance(response, PreferenceRecommendationSchema):
            return response.model_dump()
        if isinstance(response, dict):
            return PreferenceRecommendationSchema.model_validate(response).model_dump()
        return PreferenceRecommendationSchema.model_validate(response).model_dump()


class Generate_Trip_Service:

    async def generate_trip(trip_plan_data: dict):
        return await Generate_Trip_Service._generate_trip_impl(trip_plan_data)

    @staticmethod
    async def _generate_trip_impl(trip_plan_data: dict):
        try:
            async with asyncio.timeout(settings.trip_timeout):
                with observation("budget_allocation", metadata={"currency": "INR"}) as budget_span:
                    budget_prompt = await resolve_prompt("trip_budget_allocation", TRIP_BUDGET_PROMPT)
                    with generation_stage("budget_allocation", prompt=budget_prompt):
                        allocation_response = await get_structured_budget_model().ainvoke([
                            SystemMessage(content=budget_prompt.text),
                            HumanMessage(content=json.dumps(trip_plan_data, default=str)),
                        ])
                    allocation = validate_budget_allocation(
                        allocation_response, trip_plan_data
                    )
                    update_observation(budget_span, output={
                        "allocation_inr": allocation.model_dump(mode="json"),
                        "allocated_total_inr": allocation.total_allocated_inr,
                        "validation_status": "passed",
                    })

                with observation("search_planning"):
                    research_prompt = await resolve_prompt("trip_search_planning", TRIP_RESEARCH_PROMPT)
                    tools = await get_trip_search_tools()
                    tool_registry = {tool.name: tool for tool in tools}
                    search_model = llm.bind_tools(tools)
                    departure = trip_plan_data["departure_date"]
                    return_date = trip_plan_data["return_date"]
                    if isinstance(departure, str):
                        departure = date.fromisoformat(departure)
                    if isinstance(return_date, str):
                        return_date = date.fromisoformat(return_date)
                    requested_dates = [
                        departure.fromordinal(departure.toordinal() + offset)
                        for offset in range((return_date - departure).days + 1)
                    ]
                    search_messages = [
                        SystemMessage(content=research_prompt.text),
                        HumanMessage(content=(
                            "Customer trip request and Gemini budget allocation (INR, whole group):\n"
                            + json.dumps({
                                "trip": trip_plan_data,
                                "budget_allocation": allocation.model_dump(mode="json"),
                            }, default=str, ensure_ascii=False)
                            + "\nMANDATORY TOOL EXECUTION: call ignav__search_flights, "
                            "nuitee__get_data_hotels, geoapify__search_places with "
                            "category=catering.restaurant, and search_daily_activities "
                            "with every requested date. Do not finish the search phase "
                            "until these mandatory calls are requested."
                        )),
                    ]
                    tool_results: list[dict[str, Any]] = []
                    used_searches: set[tuple[str, str]] = set()
                    tool_results.extend(await Generate_Trip_Service._run_search_rounds(
                        search_model, search_messages, tool_registry, used_searches, research_prompt
                    ))
                    initial_outcomes = required_search_outcomes(tool_results, requested_dates)
                    missing = [
                        row for row in initial_outcomes
                        if row["mandatory"] and row["status"] != "SUCCESS"
                    ]
                    if missing:
                        missing_names = ", ".join(
                            f"{row['search']} ({row.get('date') or 'trip-wide'})"
                            for row in missing
                        )
                        logger.warning(
                            "Gemini did not request all mandatory tools; starting controlled recovery "
                            "missing=%s",
                            missing_names,
                        )
                        search_messages.append(HumanMessage(content=(
                            "Recovery required: the following mandatory searches were not "
                            f"successfully requested/executed: {missing_names}. Request each "
                            "missing mandatory tool now with the exact trip arguments."
                        )))
                        tool_results.extend(await Generate_Trip_Service._run_search_rounds(
                            search_model, search_messages, tool_registry, used_searches,
                            research_prompt,
                        ))

                with observation(
                    "required_provider_search_validation",
                    metadata={"required_search_count": 3 + len(requested_dates)},
                ) as search_validation_span:
                    required_outcomes = required_search_outcomes(tool_results, requested_dates)
                    failed_outcomes = [
                        outcome for outcome in required_outcomes
                        if outcome["mandatory"] and outcome["status"] != "SUCCESS"
                    ]
                    update_observation(search_validation_span, output={
                        "status": "failed" if failed_outcomes else "passed",
                        "outcomes": required_outcomes,
                    })
                    if failed_outcomes:
                        with observation(
                            "required_search_failure",
                            input={"outcomes": required_outcomes},
                            metadata={"failed_search_count": len(failed_outcomes)},
                        ) as failure_span:
                            update_observation(
                                failure_span,
                                level="ERROR",
                                status_message="RequiredProviderSearchFailed",
                                output={"status": "stopped_before_itinerary_generation"},
                            )
                        failed_names = ", ".join(
                            f"{row['search']} ({row.get('date') or 'trip-wide'}): {row['status']}"
                            for row in failed_outcomes
                        )
                        raise HTTPException(
                            status_code=required_search_failure_status(required_outcomes),
                            detail={
                                "success": False,
                                "error": {
                                    "code": "REQUIRED_PROVIDER_SEARCH_FAILED",
                                    "message": "Trip generation stopped because one or more required provider searches did not return usable results.",
                                    "summary": failed_names,
                                    "details": required_outcomes,
                                },
                            },
                        )

                with observation(
                    "provider_processing",
                    input=tool_results,
                    metadata={"tool_result_count": len(tool_results)},
                ) as provider_span:
                    with observation("provider_compaction", metadata={"input_count": len(tool_results)}):
                        compact_results = Generate_Trip_Service._compact_results(
                            tool_results, departure, return_date
                        )
                    with observation("provider_normalization", metadata={"input_count": len(compact_results)}):
                        verified_results = [
                            normalize_provider_result(row).model_dump(exclude_none=True)
                            for row in compact_results
                        ]
                    update_observation(provider_span, output={
                        "retained_results": verified_results,
                        "statuses": [row.get("status") for row in verified_results],
                    })
                with observation("budget_price_validation", metadata={"result_count": len(verified_results)}):
                    conflicts = Generate_Trip_Service._budget_price_conflicts(
                        verified_results, allocation
                    )
                if conflicts and settings.max_reallocation_cycles:
                    reallocation_request = {
                        "trip": trip_plan_data,
                        "current_allocation": allocation.model_dump(mode="json"),
                        "verified_price_conflicts": conflicts,
                        "instruction": (
                            "Reallocate the same total group budget around these verified INR prices. "
                            "Keep all categories and daily dates, and keep the total at or below budget."
                        ),
                    }
                    with observation("budget_reallocation", input=conflicts):
                        with generation_stage("budget_reallocation", prompt=budget_prompt):
                            revised_response = await get_structured_budget_model().ainvoke([
                                SystemMessage(content=budget_prompt.text),
                                HumanMessage(content=json.dumps(reallocation_request, default=str)),
                            ])
                        revised_allocation = validate_budget_allocation(
                            revised_response, trip_plan_data
                        )
                    if revised_allocation != allocation:
                        allocation = revised_allocation
                        search_messages.append(HumanMessage(content=(
                            "One controlled reallocation cycle: updated group INR allocation follows. "
                            "Search again only for categories whose verified price exceeded the old allocation; "
                            "use a cheaper result if available.\n"
                            + json.dumps({
                                "budget_allocation": allocation.model_dump(mode="json"),
                                "price_conflicts": conflicts,
                            }, ensure_ascii=False, default=str)
                        )))
                        used_searches.clear()
                        tool_results.extend(await Generate_Trip_Service._run_search_rounds(
                            search_model, search_messages, tool_registry, used_searches, research_prompt
                        ))
                        # Reallocation can trigger another search round. Validate the
                        # complete accumulated results again before any model sees them.
                        with observation(
                            "required_provider_search_validation_after_reallocation",
                            metadata={"required_search_count": 3 + len(requested_dates)},
                        ) as reallocation_validation_span:
                            reallocation_outcomes = required_search_outcomes(
                                tool_results, requested_dates
                            )
                            reallocation_failures = [
                                outcome for outcome in reallocation_outcomes
                                if outcome["mandatory"] and outcome["status"] != "SUCCESS"
                            ]
                            update_observation(reallocation_validation_span, output={
                                "status": "failed" if reallocation_failures else "passed",
                                "outcomes": reallocation_outcomes,
                            })
                            if reallocation_failures:
                                with observation(
                                    "required_search_failure",
                                    input={"outcomes": reallocation_outcomes},
                                    metadata={"failed_search_count": len(reallocation_failures)},
                                ) as failure_span:
                                    update_observation(
                                        failure_span,
                                        level="ERROR",
                                        status_message="RequiredProviderSearchFailedAfterReallocation",
                                        output={"status": "stopped_before_itinerary_generation"},
                                    )
                                failed_names = ", ".join(
                                    f"{row['search']} ({row.get('date') or 'trip-wide'}): {row['status']}"
                                    for row in reallocation_failures
                                )
                                raise HTTPException(
                                    status_code=required_search_failure_status(reallocation_outcomes),
                                    detail={
                                        "success": False,
                                        "error": {
                                            "code": "REQUIRED_PROVIDER_SEARCH_FAILED",
                                            "message": "Trip generation stopped because one or more required provider searches did not return usable results.",
                                            "summary": failed_names,
                                            "details": reallocation_outcomes,
                                        },
                                    },
                                )
                        compact_results = Generate_Trip_Service._compact_results(
                            tool_results, departure, return_date
                        )
                        verified_results = [
                            normalize_provider_result(row).model_dump(exclude_none=True)
                            for row in compact_results
                        ]
                        remaining_conflicts = Generate_Trip_Service._budget_price_conflicts(
                            verified_results, allocation
                        )
                        if remaining_conflicts:
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail="Verified provider prices exceed the trip's available category budget.",
                            )
                final_prompt = json.dumps({
                    "trip_request": trip_plan_data,
                    "gemini_budget_allocation_inr": allocation.model_dump(mode="json"),
                    "provider_results": verified_results,
                }, ensure_ascii=False, separators=(",", ":"), default=str)
                with observation("itinerary_generation", input={
                    "trip_request": trip_plan_data,
                    "budget_allocation_inr": allocation.model_dump(mode="json"),
                    "verified_provider_results": verified_results,
                }, metadata={"provider_result_count": len(verified_results)}) as itinerary_span:
                    itinerary_prompt = await resolve_prompt("trip_final_itinerary", CUSTOM_TRIP_PROMPT)
                    with generation_stage("final_itinerary", prompt=itinerary_prompt):
                        itinerary = await get_structured_trip_model().ainvoke([
                            SystemMessage(content=itinerary_prompt.text),
                            HumanMessage(content=(
                                "Generate one itinerary from this request and supplied provider data. "
                                "Use only provider results for IDs, availability and provider prices.\n"
                                + final_prompt
                            )),
                        ])
                    update_observation(itinerary_span, output={
                        "structured_output_status": "parsed",
                        "itinerary": itinerary,
                    })
        except BudgetAllocationError as exc:
            logger.warning("Gemini budget allocation rejected: %s", str(exc))
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Trip planner could not create a valid budget allocation.",
            ) from exc
        except StructuredOutputError as exc:
            logger.warning(
                "Gemini itinerary structured output failed: cause_type=%s",
                type(exc.__cause__).__name__ if exc.__cause__ is not None else "unknown",
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Trip planner could not produce a valid itinerary. Please retry.",
            ) from exc
        except TimeoutError as exc:
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="Trip planning timed out while waiting for travel services.",
            ) from exc
        except GeminiInputBudgetExceeded as exc:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=str(exc),
            ) from exc
        except GoogleRateLimitError as exc:
            logger.warning("Gemini trip request quota/rate limit exceeded")
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="The trip planner quota or rate limit was reached. Please retry later.",
            ) from exc
        except (GoogleAuthenticationError, GooglePermissionDeniedError) as exc:
            logger.warning("Gemini trip request authentication/configuration failed")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The trip planner LLM configuration is invalid.",
            ) from exc
        except GoogleContextOverflowError as exc:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="The trip request exceeds the Gemini model's context limit. Shorten the request and try again.",
            ) from exc
        except (GoogleInvalidRequestError, GoogleAPIError) as exc:
            provider_error = exc.__cause__
            provider_message = getattr(provider_error, "message", None)
            provider_code = getattr(provider_error, "code", None) or getattr(exc, "code", None)
            provider_status = getattr(provider_error, "status", None) or getattr(exc, "status", None)
            provider_status_text = str(provider_status).upper()
            logger.warning(
                "Gemini trip request failed: type=%s provider_code=%s provider_status=%s reason=%s",
                type(exc).__name__,
                provider_code,
                provider_status,
                (provider_message or str(exc))[:300],
            )
            if provider_code in (504, "504") or "DEADLINE" in provider_status_text:
                raise HTTPException(
                    status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                    detail="Gemini timed out while completing the trip request. Please retry.",
                ) from exc
            if provider_code in (503, "503") or "UNAVAILABLE" in provider_status_text:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Gemini is temporarily busy. Please retry the trip request shortly.",
                    headers={"Retry-After": "2"},
                ) from exc
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The trip planner could not complete the request. Please retry.",
            ) from exc

        try:
            with observation("itinerary_schema_validation") as schema_span:
                itinerary = CustomTripItinerary.model_validate(
                    _normalize_itinerary_cardinality(itinerary)
                )
                update_observation(schema_span, output={
                    "status": "passed",
                    "day_count": len(itinerary.days),
                    "budget_status": itinerary.budget_status,
                    "calculated_total_inr": itinerary.estimated_total_cost,
                })
        except ValidationError as exc:
            error_summary = [
                {"path": error.get("loc", ()), "type": error.get("type")}
                for error in exc.errors(include_input=False)
            ]
            logger.warning("Gemini itinerary failed local Pydantic validation: errors=%s", error_summary)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Trip planner returned an itinerary that did not match the required format.",
            ) from exc

        try:
            with observation("provider_reference_validation", metadata={"provider_result_count": len(verified_results)}) as reference_span:
                Generate_Trip_Service._validate_provider_references(
                    itinerary, verified_results
                )
                update_observation(reference_span, output={"status": "passed"})
        except ValueError as exc:
            logger.warning("Provider reference validation failed: %s", str(exc))
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Trip planner returned a provider reference that was not in verified search results.",
            ) from exc

        with observation("request_consistency_validation"):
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
                    logger.warning("Gemini itinerary does not match the request field=%s", field)
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=f"Trip planner returned a plan that does not match the requested {field}.",
                    )

        return itinerary.model_dump(mode="json")

    @staticmethod
    async def _run_search_rounds(
        search_model: Any,
        messages: list[Any],
        tool_registry: dict[str, Any],
        used_searches: set[tuple[str, str]],
        prompt: Any = None,
    ) -> list[dict[str, Any]]:
        """Run at most the configured finite number of Gemini tool-call turns."""
        results_out: list[dict[str, Any]] = []
        for _round in range(settings.max_research_rounds):
            with generation_stage("tool_selection", prompt=prompt):
                assistant_message = await search_model.ainvoke(messages)
            calls = getattr(assistant_message, "tool_calls", []) or []
            if not calls:
                break
            messages.append(assistant_message)
            for call in calls:
                logger.info(
                    "Gemini requested MCP/application tool",
                    extra={
                        "mcp_tool": call.get("name", ""),
                        "tool_requested_by_gemini": True,
                        "tool_execution_occurred": False,
                    },
                )
            results = await asyncio.gather(*(
                Generate_Trip_Service._execute_planned_tool(
                    call, tool_registry, used_searches
                )
                for call in calls
            ))
            for call, result in zip(calls, results):
                logger.info(
                    "Gemini tool execution completed",
                    extra={
                        "mcp_tool": call.get("name", ""),
                        "tool_requested_by_gemini": True,
                        "tool_execution_occurred": result.get("status") not in {"rejected", "skipped"},
                        "tool_execution_status": result.get("status"),
                    },
                )
                results_out.append(result)
                messages.append(ToolMessage(
                    content=json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str),
                    tool_call_id=call.get("id", "unknown"),
                ))
        return results_out

    @staticmethod
    def _budget_price_conflicts(
        results: list[dict[str, Any]], allocation: Any
    ) -> list[dict[str, Any]]:
        category_fields = {
            "flight": "flights_inr",
            "hotel": "accommodation_inr",
            "restaurant": "food_inr",
            "activity": "activities_inr",
        }
        conflicts: list[dict[str, Any]] = []
        candidates: dict[str, list[float]] = {}
        candidate_ids: dict[str, list[str | None]] = {}
        for raw in results:
            normalized = NormalizedProviderResult.model_validate(raw)
            if normalized.status != "success":
                continue
            tool = normalized.tool
            if tool.endswith("__search_flights"):
                category = "flight"
            elif tool.endswith("__get_data_hotels") or tool.endswith("__get_public_price"):
                category = "hotel"
            elif tool.endswith("__search_places"):
                category = "restaurant" if "restaurant" in str(normalized.arguments.get("category", "")) else "activity"
            elif tool == "search_daily_activities":
                category = "activity"
            else:
                continue
            for record in normalized.records:
                if record.amount is None or record.currency != "INR":
                    continue
                bucket = f"{category}:{record.date}" if category == "activity" else category
                candidates.setdefault(bucket, []).append(record.amount)
                candidate_ids.setdefault(bucket, []).append(record.provider_id)
        for bucket, amounts in candidates.items():
            category, _, activity_date = bucket.partition(":")
            field = category_fields[category]
            category_budget = getattr(allocation, field)
            if category == "activity":
                daily_budget = next((
                    row.amount_inr for row in allocation.daily_activities
                    if row.date.isoformat() == activity_date
                ), category_budget)
                current_budget = daily_budget
            else:
                current_budget = category_budget
            cheapest = min(amounts)
            if cheapest > current_budget:
                conflicts.append({
                    "category": category,
                    "date": activity_date or None,
                    "provider_id": candidate_ids[bucket][amounts.index(cheapest)],
                    "verified_price_inr": cheapest,
                    "current_category_budget_inr": current_budget,
                })
        return conflicts

    @staticmethod
    async def _execute_planned_tool(
        call: dict[str, Any],
        tool_registry: dict[str, Any],
        used_searches: set[tuple[str, str]],
    ) -> dict[str, Any]:
        """Validate a Gemini tool call, enforce the stage allowlist, then execute."""
        name = call.get("name", "")
        arguments = call.get("args", {})
        tool = tool_registry.get(name)
        call_id = call.get("id", "unknown")
        if tool is None:
            return {"tool": name, "status": "rejected", "reason": "Tool is not registered."}
        if not isinstance(arguments, dict):
            return {"tool": name, "status": "rejected", "reason": "Tool arguments must be an object."}

        discriminator = str(arguments.get("category", "")) if name.endswith("__search_places") else ""
        search_key = (name, discriminator)
        if search_key in used_searches:
            return {"tool": name, "status": "skipped", "reason": "Duplicate search request."}
        used_searches.add(search_key)

        try:
            schema = tool.args_schema
            with observation(
                "tool_argument_validation",
                input={"tool": name, "arguments": arguments},
                metadata={"tool": name},
            ):
                validated = schema.model_validate(arguments)
            result = await tool.coroutine(**validated.model_dump(exclude_unset=True))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Trip search tool call failed: tool=%s error_type=%s",
                name,
                type(exc).__name__,
            )
            return {
                "tool": name,
                "status": "unavailable",
                "error_category": type(exc).__name__,
            }

        content = result[0] if isinstance(result, tuple) and result else result
        if not isinstance(content, (str, int, float, bool, dict, list)) and content is not None:
            content = str(content)
        if isinstance(content, str):
            try:
                parsed = json.loads(content)
            except (TypeError, ValueError):
                parsed = content
        else:
            parsed = content
        status_value = "unavailable" if (
            isinstance(parsed, dict) and str(parsed.get("status", "")).casefold() == "error"
        ) else "success"
        outcome = {
            "tool": name,
            "status": status_value,
            "arguments": arguments,
            "result": parsed,
            "tool_call_id": call_id,
        }
        if isinstance(parsed, dict):
            if parsed.get("error_category"):
                outcome["error_category"] = str(parsed["error_category"])[:80]
            try:
                outcome["retry_count"] = max(0, int(parsed.get("retry_count", 0)))
            except (TypeError, ValueError):
                outcome["retry_count"] = 0
        return outcome

    @staticmethod
    def _compact_results(
        results: list[dict[str, Any]], departure: date, return_date: date
    ) -> list[dict[str, Any]]:
        """Deduplicate provider searches and retain one activity result per date."""
        latest: dict[tuple[str, str], dict[str, Any]] = {}
        daily_rows: list[dict[str, Any]] = []
        for row in results:
            tool = row.get("tool", "")
            if tool == "search_daily_activities":
                value = row.get("result")
                if isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except (TypeError, ValueError):
                        value = {}
                if isinstance(value, dict):
                    daily_rows.extend(value.get("daily_activity_results", []))
                continue
            if tool.endswith("__search_places"):
                category = str(row.get("arguments", {}).get("category", "unknown"))
                key = (tool, category)
            else:
                key = (tool, "")
            latest[key] = {field: value for field, value in row.items() if field != "tool_call_id"}

        compact = list(latest.values())

        if daily_rows:
            selected = select_daily_activity_results(daily_rows, departure, return_date)
            compact.append({
                "tool": "search_daily_activities",
                "status": "success" if selected else "unavailable",
                "result": {"daily_activity_results": selected},
            })
        return compact

    @staticmethod
    def _validate_provider_references(
        itinerary: CustomTripItinerary,
        results: list[dict[str, Any]],
    ) -> None:
        by_category: dict[str, set[str]] = {
            "flight": set(), "hotel": set(), "restaurant": set(), "activity": set()
        }
        records_by_category: dict[str, dict[str, list[Any]]] = {
            category: {} for category in by_category
        }
        for raw in results:
            result = NormalizedProviderResult.model_validate(raw)
            if result.status != "success":
                continue
            name = result.tool
            category = None
            if name.endswith("__search_flights"):
                category = "flight"
            elif name.endswith("__get_data_hotels") or name.endswith("__get_public_price"):
                category = "hotel"
            elif name.endswith("__search_places"):
                place_category = str(result.arguments.get("category", ""))
                category = "restaurant" if "restaurant" in place_category else "activity"
            elif name == "search_daily_activities":
                category = "activity"
            if category:
                for record in result.records:
                    if not record.provider_id:
                        continue
                    by_category[category].add(record.provider_id)
                    records_by_category[category].setdefault(record.provider_id, []).append(record)

        references: list[tuple[str, str]] = []
        for recommendation in itinerary.accommodation_recommendations:
            if recommendation.provider_id:
                references.append(("hotel", recommendation.provider_id))
        for recommendation in itinerary.restaurant_recommendations:
            if recommendation.provider_id:
                references.append(("restaurant", recommendation.provider_id))
        for day in itinerary.days:
            for activity in day.activities:
                if activity.provider_id:
                    references.append(("activity", activity.provider_id))
        for category, reference in references:
            if reference not in by_category[category]:
                raise ValueError(f"unverified {category} reference")

        for day in itinerary.days:
            activity = day.activities[0]
            if activity.provider_id:
                matches = records_by_category["activity"].get(activity.provider_id, [])
                if not matches:
                    raise ValueError("unverified activity reference")
                dated = [record for record in matches if record.date]
                if dated and not any(record.date == day.date.isoformat() for record in dated):
                    raise ValueError("activity date does not match the requested itinerary day")
                priced = [
                    record.amount for record in matches
                    if record.amount is not None and record.currency == "INR"
                ]
                if priced and activity.estimated_cost not in priced:
                    raise ValueError("activity price does not match provider data")

        for option in itinerary.flight_information.flight_options:
            option_ids = collect_provider_ids(NormalizedProviderResult(
                tool="flight-output", provider="model", status="success", data=option
            ))
            if option_ids and not option_ids.issubset(by_category["flight"]):
                raise ValueError("unverified flight reference")
            if by_category["flight"] and not option_ids:
                raise ValueError("flight result omitted its verified provider reference")
