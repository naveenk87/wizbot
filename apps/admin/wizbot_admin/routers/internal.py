"""Internal endpoints services/api calls for WhatsApp auto-replies (WIZ-40).

Purpose:
    services/api owns the messages, stages and summaries; the admin owns the knowledge base,
    the model registry and answer_question. When a customer writes, services/api builds the
    context and asks here for the reply text: POST /internal/replies runs answer_question with
    the "chat_reply" model, the customer's history, stage and summary, logs it to
    knowledge_questions with source "whatsapp" (so it shows next to Ask answers), and returns
    the text. It never sends anything. When services/api sends the business's cached MeruSync
    rooms and rates (`availability`, WIZ-47, WIZ-49) and the message asks about free rooms,
    the dates are read, checked and priced first (wizbot_admin.availability) and the result
    goes into the prompt and back in the response; stale data gives status
    availability_unconfirmed (services/api sends its fallback). On the conversation's first
    reply to an enquirer (first_reply, WIZ-42, WIZ-52) the business's welcome line opens the
    reply (wizbot_admin.greeting): its welcome sentence goes in front of an answer, and the
    response's `greeting` carries it for services/api to put in front of its fallback when
    there is no answer. Only a bare "Hi" gets the whole line alone, with status "greeted".
    WIZ-75: every message is read first, in one extract call (availability.read_stay), for
    the guest's details (name, dates, nights, party, chosen rooms, special requests). The read
    is merged into the stored details services/api sent (`guest_details`, latest wins, admin
    edits locked), the prompt gets the Guest details section, the availability check reuses
    the same read, and the response's `guest_details` carries the read for services/api to
    store against the chat.
    WIZ-80: `last_reply` is our last message in the chat; an answer that only repeats it is
    reworded, or comes back as no_answer.
    WIZ-77: when AUTO_REPLY_HANDOFF_ENABLED, the message is checked first for a customer who
    needs a person (wizbot_admin.handoff: keywords, then the "handoff_check" model, which runs
    alongside the guest details read). On a handoff answer_question is not called and nothing
    goes to knowledge_questions: the response has status "handoff", its handoff_reason
    (asked_for_human, rude, agitated, unhappy_with_reply) and, on a first reply, the short
    welcome in `greeting`; services/api sends its handoff text and pauses the chat.
    After a sent reply, POST /internal/contacts/{id}/summary/
    refresh refreshes the customer summary in the background when refresh_due() says so, with
    the same flow as the Chats Refresh button, and answers 202 straight away.

    These are not admin pages: there is no session. The middleware lets /internal/ through,
    and every route here checks `Authorization: Bearer <key>` in constant time against
    ADMIN_INTERNAL_KEYS; with no key configured they are closed (401). Bodies are validated
    and size-capped. Nothing here logs the question or the reply.

How it is used:
    main.create_app includes `router` (via ROUTERS). services/api's AdminClient
    (app.services.admin_client) is the caller.

Contents:
    MAX_QUESTION_CHARS, MAX_HISTORY_TURNS, MAX_TURN_CHARS, MAX_LAST_REPLY_CHARS: the
        body caps.
    HistoryTurn, ReplyRequest, RefreshRequest: the request bodies.
    require_internal_key(request): the bearer key check.
    router: POST /internal/replies, POST /internal/contacts/{contact_id}/summary/refresh.
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import hmac
import logging
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from .. import answering as ans
from .. import availability as av
from .. import guest_details as gd
from .. import handoff as hf
from ..ai.call_log import llm_call_context, with_llm_call_context
from ..customer_summary import CustomerSummary, SummaryConfig, refresh_if_due
from ..greeting import (
    business_greeting,
    fallback_greeting,
    greet,
    short_welcome,
    should_greet,
)
from ..models import Business
from ..stages import normalise_stage

log = logging.getLogger("wizbot_admin.internal")

router = APIRouter()

MAX_QUESTION_CHARS = 4000
MAX_HISTORY_TURNS = 50
MAX_TURN_CHARS = 4000
MAX_LAST_REPLY_CHARS = 4096  # WhatsApp's own limit for a text message
MAX_MESSAGE_IDS = 50


class HistoryTurn(BaseModel):
    """One earlier message of the conversation, as services/api's recent_history gives it."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["customer", "business"]
    text: Annotated[str, Field(max_length=MAX_TURN_CHARS)]
    at: datetime | None = None


class ReplyRequest(BaseModel):
    """POST /internal/replies: one burst of customer messages and what services/api knows."""

    model_config = ConfigDict(extra="forbid")

    business_id: Annotated[str, Field(min_length=1, max_length=64)]
    conversation_id: uuid.UUID
    contact_id: uuid.UUID | None = None
    message_ids: Annotated[list[uuid.UUID], Field(max_length=MAX_MESSAGE_IDS)] = []
    question: Annotated[str, Field(min_length=1, max_length=MAX_QUESTION_CHARS)]
    history: Annotated[list[HistoryTurn], Field(max_length=MAX_HISTORY_TURNS)] = []
    stage: Annotated[str, Field(max_length=32)] | None = None
    customer: dict[str, Any] | None = None
    # WIZ-42: no outbound message in the conversation yet, so the reply opens with the welcome
    # line (for enquirers).
    first_reply: bool = False
    # WIZ-47/49: services/api's cached MeruSync rooms and rates (GET /v1/availability's JSON),
    # when the business has a property.
    availability: dict[str, Any] | None = None
    # WIZ-80: the last message we sent in the chat, however old, so it is never repeated. None
    # from an older services/api: the history's last business turn is used.
    last_reply: Annotated[str, Field(max_length=MAX_LAST_REPLY_CHARS)] | None = None
    # WIZ-75: the guest details stored against the chat ({data, admin_edited_fields}).
    guest_details: dict[str, Any] | None = None


class RefreshRequest(BaseModel):
    """POST /internal/contacts/{id}/summary/refresh, after an auto-reply was sent."""

    model_config = ConfigDict(extra="forbid")

    business_id: Annotated[str, Field(min_length=1, max_length=64)]
    conversation_id: uuid.UUID
    new_inbound: Annotated[int, Field(ge=0, le=1000)] = 1


def require_internal_key(request: Request) -> None:
    """Check `Authorization: Bearer <key>` against ADMIN_INTERNAL_KEYS, or raise 401."""
    keys = request.app.state.settings.admin_internal_keys
    scheme, _, presented = (request.headers.get("authorization") or "").partition(" ")
    matched = False
    for key in keys:  # compare with every key, so timing doesn't say which nearly matched
        matched |= hmac.compare_digest(key.encode(), presented.strip().encode())
    if not keys or scheme.lower() != "bearer" or not matched:
        raise HTTPException(401, detail="Not authenticated.", headers={"WWW-Authenticate": "Bearer"})


Internal = Depends(require_internal_key)


def _admin_business(request: Request, api_business: str) -> str | None:
    settings = request.app.state.settings
    with request.app.state.session_factory() as db:
        ids = list(db.scalars(select(Business.id).limit(2)))
    return settings.admin_business_id_for(api_business, ids)


def _stage(stage: str | None, settings: Any) -> str | None:
    """The stage as answer_question will use it: None when stages are off."""
    return normalise_stage(stage) if settings.customer_stages_enabled else None


def _last_reply(body: ReplyRequest) -> str:
    """Our last message in the chat (WIZ-80), "" when there is none."""
    if body.last_reply is not None:
        return body.last_reply
    return next((t.text for t in reversed(body.history) if t.role == "business"), "")


def _answer(request: Request, body: ReplyRequest, business_id: str) -> dict:
    """answer_question + save_question in this worker thread, with its own session."""
    settings = request.app.state.settings
    try:
        customer = CustomerSummary.from_api(body.customer) if body.customer else None
    except ValueError:  # a malformed summary is left out rather than failing the reply
        customer = None
    context = llm_call_context(
        business_id=business_id,
        source="auto_reply",
        conversation_id=body.conversation_id,
        contact_id=body.contact_id,
        stage=body.stage,
    )
    with context, request.app.state.session_factory() as db:
        greeting = ""
        if should_greet(body.first_reply, _stage(body.stage, settings)):
            business = db.get(Business, business_id)
            stored = business.greeting if business is not None else None
            greeting = business_greeting(stored, settings.reply_greeting)
        history = [ans.ChatTurn(t.role, t.text, t.at) for t in body.history]
        # WIZ-77: does the customer need a person? An obvious ask or abuse is answered at once;
        # otherwise the model check runs alongside the guest details read below.
        handoff_check: concurrent.futures.Future[hf.Handoff] | None = None
        pool: concurrent.futures.ThreadPoolExecutor | None = None
        if settings.auto_reply_handoff_enabled:
            reason = hf.keyword_reason(body.question)
            if reason is not None:
                log.info("handoff by keyword reason=%s", reason)
                return _handoff(hf.Handoff(True, reason, "keyword"), greeting)
            pool = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="handoff")
            handoff_check = pool.submit(
                contextvars.copy_context().run,
                hf.check_handoff,
                body.question,
                history,
                registry=request.app.state.models,
                timeout=settings.handoff_timeout_seconds,
            )
        config = av.AvailabilityConfig.from_settings(settings)
        # WIZ-75: read the guest's details from this message first (one extract call, also
        # used by the availability check); what they just said wins, on this very reply.
        known = gd.GuestDetails.from_api(body.guest_details)
        stay = av.read_stay(
            body.question,
            config=config,
            history=history,
            customer=customer,
            guest=known,
            snapshot=body.availability,
            registry=request.app.state.models,
        )
        read = gd.read_from_stay(stay, av.snapshot_units(body.availability))
        if handoff_check is not None and pool is not None:
            try:
                verdict = handoff_check.result()
            except Exception:  # noqa: BLE001 - a failed check never stops the reply
                log.exception("handoff check crashed")
                verdict = hf.NO_HANDOFF
            finally:
                pool.shutdown(wait=False)
            if verdict.handoff:
                return _handoff(verdict, greeting, read)
        guest = gd.merge_read(known, read)
        availability = av.availability_for(
            body.question,
            snapshot=body.availability,
            config=config,
            history=history,
            customer=customer,
            registry=request.app.state.models,
            stay=stay,
            guest=guest,
        )
        answer = ans.answer_question(
            db,
            business_id,
            body.question,
            retriever=request.app.state.knowledge,
            config=ans.AnswerConfig.from_settings(settings),
            model_task="chat_reply",
            registry=request.app.state.models,
            history=history,
            stage=body.stage,
            customer=customer,
            greeting=short_welcome(greeting) if greeting else "",
            availability=availability,
            guest_details=guest,
            last_reply=_last_reply(body),
        )
        row = ans.save_question(db, answer, business_id=business_id, source="whatsapp")
        # WIZ-67: no [n] citation marks in WhatsApp replies.
        text = ans.strip_citations(answer.text) if answer.status == "answered" else ""
        status, text = greet(answer.status, text, greeting, body.question)
        return {
            "status": status,
            "reply_text": text,
            # WIZ-52: the welcome for services/api to put before its fallback text ("" if none).
            "greeting": fallback_greeting(status, greeting, body.question),
            "question_id": row.id,
            "model": answer.model,
            "sources": [
                {"number": s.number, "item_id": s.item_id, "title": s.title, "cited": s.cited}
                for s in answer.sources
            ],
            # WIZ-47: services/api keeps it as the contact's last check (Chats panel).
            "availability": answer.availability,
            # WIZ-75: what this message said, for services/api to store against the chat.
            "guest_details": None if read.is_empty() else read.to_json(),
        }


def _handoff(verdict: hf.Handoff, greeting: str, read: gd.GuestRead | None = None) -> dict:
    """The response for a customer who needs a person (WIZ-77): no answer, no question row."""
    return {
        "status": "handoff",
        "handoff_reason": verdict.reason,
        "reply_text": "",
        # A first reply opens with the short welcome, as the fallback does (WIZ-52).
        "greeting": short_welcome(greeting) if greeting else "",
        "question_id": None,
        "model": None,
        "sources": [],
        "availability": None,
        # The guest details read alongside the check, still worth keeping.
        "guest_details": None if read is None or read.is_empty() else read.to_json(),
    }


@router.post("/internal/replies", dependencies=[Internal])
async def internal_reply(request: Request, body: ReplyRequest):
    """The reply text for a burst of customer messages: {status, reply_text, question_id,
    model, sources, availability, greeting, guest_details, handoff_reason}. Nothing is sent
    from here."""
    business_id = await run_in_threadpool(_admin_business, request, body.business_id)
    if business_id is None:
        return JSONResponse({"detail": "Unknown business."}, status_code=404)
    result = await run_in_threadpool(_answer, request, body, business_id)
    log.info(
        "whatsapp answer %s question_id=%s conversation_id=%s",
        result["status"],
        result["question_id"],
        body.conversation_id,
    )
    return result


@router.post(
    "/internal/contacts/{contact_id}/summary/refresh", status_code=202, dependencies=[Internal]
)
def internal_summary_refresh(
    request: Request, contact_id: uuid.UUID, body: RefreshRequest, tasks: BackgroundTasks
):
    """Refresh the customer summary in the background when it is due; answers 202 at once."""
    settings = request.app.state.settings
    if not settings.customer_summary_enabled:
        return {"status": "disabled"}
    business_id = _admin_business(request, body.business_id)
    tasks.add_task(
        with_llm_call_context(
            refresh_if_due,
            business_id=business_id,
            source="summary_refresh",
            conversation_id=body.conversation_id,
            contact_id=contact_id,
        ),
        request.app.state.conversations,
        request.app.state.models,
        body.business_id,
        str(body.conversation_id),
        str(contact_id),
        new_inbound=body.new_inbound,
        config=SummaryConfig.from_settings(settings),
    )
    return {"status": "accepted"}
