import asyncio

from langchain_core.messages import HumanMessage

from agent.agent_client import get_travel_agent


async def main():
    agent = await get_travel_agent()
    response = await agent.ainvoke({
        "messages": [
            HumanMessage(
                content="Find hotels in Goa for December 15 to December 18, 2026"
            )
        ]
    })
    print(response["messages"][-1].content)


if __name__ == "__main__":
    asyncio.run(main())
