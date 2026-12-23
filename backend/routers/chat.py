import logging

import jwt
from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from auth.jwt_token import ALGORITHM, SECRET_KEY
from services.llm_services import llm

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent", tags=["Agent"])

CHAT_SYSTEM_PROMPT = (
    "You are TravelAI, a helpful travel planning assistant. Give practical, "
    "concise travel guidance. Do not claim that bookings or provider prices "
    "are confirmed. For a detailed itinerary, direct the user to the trip "
    "planner so their dates, budget, and traveler details can be submitted."
)


def _message_text(content):
    """Extract readable text from supported assistant response content."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            item["text"]
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        )
    return ""


@router.websocket("/chat")
async def chat_with_agent(
    websocket: WebSocket,
    token: str = Query(...),
):
    """authenticate and return one travel-assistant response."""
    await websocket.accept()

    try:
        claims = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        if not claims.get("sub"):
            await websocket.close(code=4401, reason="Authentication required")
            return
    except jwt.InvalidTokenError:
        await websocket.close(code=4401, reason="Authentication required")
        return

    try:
        payload = await websocket.receive_json()
        history = payload.get("messages") if isinstance(payload, dict) else None
        if not isinstance(history, list) or not history or len(history) > 12:
            await websocket.send_json({"error": "Invalid chat history."})
            await websocket.close(code=1008)
            return

        messages = [SystemMessage(content=CHAT_SYSTEM_PROMPT)]
        for item in history:
            if (
                not isinstance(item, dict)
                or item.get("role") not in {"user", "assistant"}
                or not isinstance(item.get("content"), str)
                or not item["content"].strip()
                or len(item["content"]) > 4000
            ):
                await websocket.send_json({"error": "Invalid chat message."})
                await websocket.close(code=1008)
                return

            message_type = HumanMessage if item["role"] == "user" else AIMessage
            messages.append(message_type(content=item["content"]))

        response = await llm.ainvoke(messages)
        response_text = _message_text(response.content)
        if not response_text:
            await websocket.send_json(
                {"error": "The assistant returned an empty response. Please try again."}
            )
            await websocket.close(code=1011)
            return

        await websocket.send_json({"message": response_text})
        await websocket.close()
    except WebSocketDisconnect:
        return
    except Exception:
        logger.exception("Travel assistant request failed")
        try:
            await websocket.send_json(
                {"error": "TravelAI is temporarily unavailable. Please try again."}
            )
            await websocket.close(code=1011)
        except RuntimeError:
            pass
