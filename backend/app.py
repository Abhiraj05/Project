import uuid

from fastapi import FastAPI, Request
from routers import auth,user,trips,chat,preference,contact
from middleware.cors import middleware
from core.lifespan import lifespan




# app initialise
app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def add_request_id(request: Request, call_next):
    from mcp_integration.execution import request_id_context

    supplied_id = request.headers.get("X-Request-ID", "")
    request_id = supplied_id[:100] if supplied_id and supplied_id.isprintable() else str(uuid.uuid4())
    token = request_id_context.set(request_id)
    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response
    finally:
        request_id_context.reset(token)


app.include_router(auth.router)
app.include_router(user.router)
app.include_router(trips.router)
app.include_router(chat.router)
app.include_router(preference.router)
app.include_router(contact.router)



# middleware
middleware(app)

# test route
@app.get("/")
def test():
    return {"message": "server is running...."}
