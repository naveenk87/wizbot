"""Does this WhatsApp customer need a person? The handoff check (WIZ-77).

Purpose:
    Before a WhatsApp reply is written, POST /internal/replies asks check_handoff() whether a
    member of staff should take over: the customer asked for a person (asked_for_human), was
    rude, was agitated, or was unhappy with the bot's last answer (unhappy_with_reply). On a
    handoff answer_question is not called; the route returns status "handoff" with the reason,
    and services/api sends its AUTO_REPLY_HANDOFF_TEXT and pauses the chat until a team member
    presses Resume on the Chats page.

    Two steps, cheapest first:
    1. keyword_reason(): obvious asks for a person ("real person", "talk to a manager", "call
       me back") and obvious abuse, with no model call.
    2. The "handoff_check" model (temperature 0, JSON out, ai/handoff_prompt.yaml) reads the
       new message with the last HISTORY_TURNS turns. A plain "no", "no thanks", price
       objections and discount asks are not handoffs (the discount flow, WIZ-58/69, keeps
       working). The call is in the LLM call log (source "handoff"). When the model fails, times
       out, is not configured or answers something unreadable, there is no handoff: the
       customer still gets an answer.

    Customer text goes to the model defused (prompting.clean) and never to a log: logs carry
    the reason, the step (keyword or model) and timings only.

How it is used:
    routers/internal.py calls check_handoff(question, history, registry=..., timeout=...) when
    AUTO_REPLY_HANDOFF_ENABLED. Tested in tests/test_handoff.py with fake models; the real
    message cases for the eval set (WIZ-72) are in tests/handoff_cases.yaml.

Contents:
    REASONS, TASK, FALLBACK_TASKS, HISTORY_TURNS, PROMPT_FILE.
    Handoff: the verdict (handoff, reason, step).
    keyword_reason(text): the keyword step alone.
    build_messages(question, history): the model prompt.
    parse_verdict(reply): the model's JSON as a Handoff.
    check_handoff(question, history, *, registry, llm, timeout): both steps.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from .ai.call_log import llm_call_context
from .ai.llm import LLMError
from .ai.registry import ModelConfigError
from .prompting import THINK, clean, invoke_with_timeout

if TYPE_CHECKING:
    from .ai.llm import ChatModel
    from .ai.registry import ModelRegistry

log = logging.getLogger("wizbot_admin.handoff")

REASONS = ("asked_for_human", "rude", "agitated", "unhappy_with_reply")
TASK = "handoff_check"
# Used when no handoff_check model is configured (it is in default_models.yaml).
FALLBACK_TASKS = ("extract",)
HISTORY_TURNS = 3
PROMPT_FILE = Path(__file__).resolve().parent / "ai" / "handoff_prompt.yaml"
_JSON_OBJECT = re.compile(r"\{.*\}", re.S)

# Step 1: phrases that only mean "let me talk to a person". Kept narrow on purpose: anything
# less clear ("is the manager there today?") goes to the model.
_WHO = (
    r"(?:a\s+|an\s+|the\s+|your\s+|some\s+|real\s+|actual\s+|live\s+)*"
    r"(?:human|person|people|someone|somebody|agent|manager|owner|host|staff|team(?:\s+member)?|"
    r"representative|reception(?:ist)?|front\s+desk|operator|"
    r"customer\s+(?:care|service|support))"
)
_ASKED_FOR_HUMAN = re.compile(
    r"\b(?:"
    r"humans?"
    r"|(?:real|actual|live)\s+(?:person|people|agent)"
    r"|(?:speak|talk|chat|connect|transfer|put)\s+(?:me\s+)?(?:to|with|through\s+to)\s+" + _WHO
    + r"|(?:want|need|get|get\s+me|give\s+me)\s+(?:a\s+|an\s+|the\s+|your\s+)?"
    r"(?:human|real\s+person|person|manager|owner|host)\b(?!\s*(?:'s|number|no\b|contact))"
    + r"|(?:can|could|would|will|pls|please)\s+(?:you\s+|someone\s+|somebody\s+)?"
    r"(?:call|ring|phone)\s+me"
    r"|call\s+me\s+(?:back|now|asap|please|pls|urgently)"
    r"|give\s+me\s+a\s+call"
    r"|(?:am\s+i|are\s+you)\s+(?:talking|chatting|speaking)\s+(?:to|with)\s+a\s+(?:bot|robot|machine)"
    r")\b",
    re.I,
)
# Obvious abuse. The model catches the rest (and rudeness without swear words).
_RUDE = re.compile(
    r"\b(?:f+u+c+k+\w*|sh[i1]t+\w*|bastards?|bitch\w*|assholes?|arseholes?|idiots?|"
    r"stupid\s+(?:bot|thing|people|hotel)|moron\w*|scam(?:mers?)?|bloody\s+useless|"
    r"go\s+to\s+hell|shut\s+up)\b",
    re.I,
)


@dataclass(frozen=True)
class Handoff:
    """The check's verdict: whether to hand off, why, and which step said so."""

    handoff: bool
    reason: str | None = None
    step: str = "none"  # keyword | model | none (no handoff, or the model failed)


NO_HANDOFF = Handoff(False)


def keyword_reason(text: str) -> str | None:
    """asked_for_human or rude when the text plainly says so, else None."""
    flat = " ".join((text or "").split())
    if _ASKED_FOR_HUMAN.search(flat):
        return "asked_for_human"
    if _RUDE.search(flat):
        return "rude"
    return None


@lru_cache(maxsize=1)
def load_prompt() -> dict[str, str]:
    """The system and user templates from ai/handoff_prompt.yaml."""
    data = yaml.safe_load(PROMPT_FILE.read_text(encoding="utf-8"))
    return {"system": data["system"].strip(), "user": data["user"].strip()}


def build_messages(question: str, history: Sequence[Any] = ()) -> list[tuple[str, str]]:
    """The model prompt: rules, the last HISTORY_TURNS turns and the new message, with the
    customer's text defused (prompting.clean)."""
    prompt = load_prompt()
    turns = [t for t in history if str(getattr(t, "text", "") or "").strip()][-HISTORY_TURNS:]
    lines = []
    for turn in turns:
        who = "guest" if getattr(turn, "role", "") == "customer" else "us"
        lines.append(f'<message from="{who}">{clean(" ".join(str(turn.text).split()))}</message>')
    history_text = ("Earlier messages:\n" + "\n".join(lines) + "\n") if lines else ""
    user = (
        prompt["user"]
        .replace("{history}", history_text)
        .replace("{message}", clean(question.strip()))
    )
    return [("system", prompt["system"]), ("human", user)]


def parse_verdict(reply: str | None) -> Handoff | None:
    """The model's JSON as a Handoff; None when it isn't a readable verdict. A handoff with an
    unknown reason is not a handoff."""
    match = _JSON_OBJECT.search(THINK.sub("", reply or ""))
    try:
        data = json.loads(match.group(0)) if match else None
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("handoff"), bool):
        return None
    if not data["handoff"]:
        return NO_HANDOFF
    reason = str(data.get("reason") or "").strip().lower()
    return Handoff(True, reason, "model") if reason in REASONS else NO_HANDOFF


def _model(registry: ModelRegistry | None) -> ChatModel | None:
    if registry is None:
        return None
    for task in (TASK, *FALLBACK_TASKS):
        try:
            return registry.llm(task)
        except ModelConfigError:
            continue
    return None


def check_handoff(
    question: str,
    history: Sequence[Any] = (),
    *,
    registry: ModelRegistry | None = None,
    llm: ChatModel | None = None,
    timeout: float = 8.0,
) -> Handoff:
    """Whether a person should take over this chat: keywords first, then the model."""
    started = time.monotonic()
    reason = keyword_reason(question)
    if reason is not None:
        log.info("handoff by keyword reason=%s", reason)
        return Handoff(True, reason, "keyword")
    model = llm or _model(registry)
    if model is None:
        log.warning("handoff check skipped: no handoff_check model configured")
        return NO_HANDOFF
    try:
        with llm_call_context(source="handoff"):
            reply = invoke_with_timeout(model, build_messages(question, history), timeout, "handoff")
    except (TimeoutError, LLMError) as exc:
        log.warning("handoff check failed: %s", type(exc).__name__)
        return NO_HANDOFF
    verdict = parse_verdict(reply)
    duration_ms = int((time.monotonic() - started) * 1000)
    if verdict is None:
        log.warning("handoff check unreadable duration_ms=%s", duration_ms)
        return NO_HANDOFF
    if verdict.handoff:
        log.info("handoff by model reason=%s duration_ms=%s", verdict.reason, duration_ms)
    return verdict
