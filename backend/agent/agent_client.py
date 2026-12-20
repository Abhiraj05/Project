import os
from dotenv import load_dotenv

from langchain_groq import ChatGroq
from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy

from services.tool_registry import get_all_tools
from prompt.custom_trip import CUSTOM_TRIP_PROMPT
from schemas.trip_plan_schema import CustomTripItinerary

load_dotenv()

llm = ChatGroq(
    model=os.getenv("GROQ_MODEL"),
    api_key=os.getenv("GROQ_API_KEY"),
    temperature=0,
    max_tokens=8000
)


async def get_travel_agent():

    tools = await get_all_tools()

    agent = create_agent(
        model=llm,
        tools=tools,
        system_prompt=CUSTOM_TRIP_PROMPT,
        response_format=ToolStrategy(CustomTripItinerary),
    )

    return agent