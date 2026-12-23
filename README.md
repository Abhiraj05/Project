# Project

## Backend MCP configuration

Set `IGNAV_API_KEY` and `IGNAV_MCP_URL` in `backend/.env`. The backend sends the
API key in the `X-Api-Key` header and checks the MCP connection during startup.
`IGNAV_MCP_TIMEOUT_SECONDS` optionally sets the connection/tool timeout
(default: 30 seconds). Keep `.env` files out of source control.

## Optional Langfuse observability

The backend supports Langfuse Python SDK 5.x tracing. Create a Langfuse Cloud
project or use your existing self-hosted instance, then copy its public and
secret keys into `backend/.env`. Set `LANGFUSE_ENABLED=true` and configure
`LANGFUSE_BASE_URL` for the instance (Cloud EU:
`https://cloud.langfuse.com`; Cloud US: `https://us.cloud.langfuse.com`).
The SDK is initialized during FastAPI startup and flushed during shutdown.

Input and output capture default to `false`: observations retain hashes and
lengths instead of full content. Set `LANGFUSE_CAPTURE_INPUT=true` and/or
`LANGFUSE_CAPTURE_OUTPUT=true` only when prompt/result capture is approved for
your data. Sensitive keys, email addresses and phone-like strings are redacted.
Add application-specific sensitive field names to `LANGFUSE_SENSITIVE_FIELDS`
as a comma-separated list; built-in redactions always remain active.
When enabled, a custom trip request appears as a `custom_trip_generation` root
with budget, search, provider processing, Gemini generation, validation, MCP
tool and persistence child observations. Inspect traces in the Langfuse
project's Observability view. Tracing is best effort; an unavailable Langfuse
service does not stop the application.
Successful and failed requests receive deterministic `generation_success`,
`itinerary_complete`, and categorical `budget_status` scores. Prompts remain
local source-controlled prompts unless `LANGFUSE_PROMPT_MANAGEMENT=true` is
explicitly enabled. Optional Langfuse text prompts use names
`trip_budget_allocation`, `trip_search_planning`, `trip_final_itinerary`, and
`preference_recommendation`, with the label in `LANGFUSE_PROMPT_LABEL`.
Keep the current prompt text in Langfuse before enabling; unavailable prompts
fall back to the local source-controlled text.
