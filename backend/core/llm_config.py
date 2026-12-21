import os
from dotenv import load_dotenv
from agent.agent_client import BudgetedChatGoogleGenerativeAI

load_dotenv()

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = os.environ["GEMINI_MODEL"]

client = BudgetedChatGoogleGenerativeAI(
    model=GEMINI_MODEL,
    google_api_key=GEMINI_API_KEY,
    temperature=0.3,
    max_retries=0,
    request_timeout=float(os.getenv("GEMINI_REQUEST_TIMEOUT", "90")),
)
