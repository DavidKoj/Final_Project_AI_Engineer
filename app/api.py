"""Backend API used by the Telegram bot. Every call must carry the shared X-Internal-Token.

This is a demo deployment, not a production-hardened service (see README).
"""

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from typing import Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from app.agent.chat import EVENTS
from app.config import settings
from app.db.session import init_db
from app.maintenance import Maintenance
from app.runtime import runtime

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)
WARM_UP_TIMEOUT_SECONDS = 300


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Start-up and shutdown of the backend, run by FastAPI around serving requests.

    Start-up creates the database tables, builds the agent, loads the chat model into memory and starts the maintenance
    thread; the API answers only after this, so /health reports healthy only when replies are fast. Shutdown stops the
    maintenance thread.
    """
    if not settings.internal_api_token:
        logger.warning("INTERNAL_API_TOKEN is not set: the API rejects every call until it is configured.")
    init_db()
    _ = runtime.agent  # build the agent (and its checkpointer) before the first request
    # Load the chat model into memory before /health answers, so the bot (which waits for a healthy
    # backend) starts only when replies are fast.
    try:
        if await asyncio.wait_for(asyncio.to_thread(runtime.deps.understand.warm_up), timeout=WARM_UP_TIMEOUT_SECONDS):
            logger.info("Chat model loaded and ready.")
    except asyncio.TimeoutError:
        logger.warning("The chat model did not load within %s seconds; starting anyway.", WARM_UP_TIMEOUT_SECONDS)
    maintenance = Maintenance(runtime, settings.maintenance_interval_minutes)
    maintenance.start()
    yield
    maintenance.stop()


app = FastAPI(title="Country Park Assistant API", lifespan=lifespan)


def require_internal_token(x_internal_token: str = Header(default="")) -> None:
    """FastAPI dependency: reject the call with 401 unless it carries the shared X-Internal-Token."""
    expected = settings.internal_api_token
    if not expected or not hmac.compare_digest(x_internal_token, expected):
        raise HTTPException(status_code=401, detail="Invalid internal token.")


# --- Schemas ---
class AttachmentIn(BaseModel):
    """A photo or document the user sent in Telegram, referenced by its Telegram file ID."""
    kind: Literal["photo", "document"]
    file_id: str = Field(min_length=1, max_length=256)
    name: str = Field(default="Attachment", max_length=200)


class ChatIn(BaseModel):
    """One user input from the bot: a text message, a keyboard event, or an attachment."""
    telegram_user_id: str = Field(min_length=1, max_length=32)
    text: str = Field(default="", max_length=2000)
    event: Optional[Literal[EVENTS]] = None  # type: ignore[valid-type]
    attachment: Optional[AttachmentIn] = None


class ChatOut(BaseModel):
    """The agent's reply: the text, answer buttons, and the user's mode and member ID after the turn."""
    text: str
    buttons: list[str]
    role: str
    member_id: Optional[str]


class DecisionIn(BaseModel):
    """The manager's Approve / Decline on a request card."""
    telegram_user_id: str = Field(min_length=1, max_length=32)
    approved: bool


class DecisionOut(BaseModel):
    """A summary of the decision, shown to the manager."""
    text: str


# --- Endpoints ---
@app.get("/health")
def health() -> dict:
    """Liveness check used by Docker Compose (no token needed)."""
    return {"status": "ok"}


@app.post("/chat", response_model=ChatOut, dependencies=[Depends(require_internal_token)])
def chat(body: ChatIn) -> ChatOut:
    """Process one message or button press from a Telegram user and return the agent's reply."""
    reply = runtime.agent.handle(
        body.telegram_user_id, body.text, body.event, body.attachment.model_dump() if body.attachment else None
    )
    return ChatOut(text=reply.text, buttons=reply.buttons, role=reply.role, member_id=reply.member_id)


@app.post("/requests/{request_id}/decision", response_model=DecisionOut, dependencies=[Depends(require_internal_token)])
def decide_request(request_id: str, body: DecisionIn) -> DecisionOut:
    """The club manager's Approve / Decline buttons on a request card."""
    if not runtime.deps.is_admin(body.telegram_user_id):
        raise HTTPException(status_code=403, detail="Only the club manager can decide requests.")
    return DecisionOut(text=runtime.deps.approvals.decide(request_id, body.approved))
