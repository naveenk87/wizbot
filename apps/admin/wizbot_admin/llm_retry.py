"""Resending a logged model call with the current system prompt (WIZ-66).

Purpose:
    When a prompt file changes, the admin wants to see how an earlier, real call would go now.
    The LLM call page's Resend button sends that call again: the system message is rebuilt from
    the prompt files as they are now, and every other message (chat history, the <customer>
    and <availability> blocks, the same knowledge chunks, and the question as the last human
    message) is sent exactly as it was. Retrieval, the customer summary and the chat history
    can't be re-read from the log, and keeping them the same means the reply only changes
    because the system prompt (or the task's model) did.

    The resend only calls the model. It never sends anything to WhatsApp, writes no
    knowledge_questions row and changes no summary. The model wrapper logs it like any call,
    with source "retry" and retry_of pointing at the original, so the page can show it.

How the system message is rebuilt, by the call's task:
    answer, chat_reply: ai/answer_prompt.yaml with ai/stages/<stage>.yaml for the call's
        stage (when CUSTOMER_STAGES_ENABLED). The enquirer's <still_to_ask> line, the
        welcome-line opening note and the Guest details section (WIZ-75) come from the
        original system message, since the summary and first-reply state they were made from
        aren't stored with the call.
    summarise: ai/customer_summary_prompt.yaml. extract: ai/availability_prompt.yaml.
    Any other task: the original system message is kept (SystemPrompt.rebuilt is False).
    The prompt caches are cleared first, so a prompt file edited on a running server counts.

How it is used:
    routers/llm_log.py: POST /llm-log/{id}/resend and POST /api/llm-calls/{id}/resend call
    resend(app, call, admin_user_id) with a call from LLMCallReader.get (already scoped).

Contents:
    ANSWER_TASKS, SUMMARY_TASKS, EXTRACT_TASKS.
    can_resend(call): None, or why the call can't be resent.
    SystemPrompt, current_system_prompt(call, stages_enabled): the rebuilt system message.
    resend_messages(call, stages_enabled): (messages to send, SystemPrompt).
    ResendResult, resend(app, call, admin_user_id): run it and return the new call's id.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from . import answering as ans
from . import availability as av
from . import customer_summary as cs
from .ai.call_log import capture, llm_call_context
from .ai.llm import LLMError
from .ai.registry import ModelConfigError
from .prompting import invoke_with_timeout
from .stages import load_stage_prompt, normalise_stage

ANSWER_TASKS = ("answer", "chat_reply")
SUMMARY_TASKS = ("summarise",)
EXTRACT_TASKS = ("extract",)

# The line stage_section writes, on its own line; the stage instructions also mention
# "<still_to_ask> line" in passing, so match a whole line only, and take the last one.
_STILL_TO_ASK = re.compile(r"^<still_to_ask>([^\n]*)</still_to_ask>$", re.M)
# WIZ-75: the original's Guest details section (guest text in it is defused, so it can't
# hold the closing tag), copied as it was into the resend.
_GUEST_DETAILS = re.compile(r"^<guest_details>\n.*?^</guest_details>$", re.M | re.S)


def can_resend(call: dict[str, Any]) -> str | None:
    """None if `call` (LLMCallReader.get's dict) can be resent, else why not, for the page."""
    messages = call.get("request_messages")
    if not messages:
        return "The prompt text wasn't stored for this call, so it can't be resent."
    if call.get("text_truncated"):
        return "The prompt was stored cut short, so it can't be resent as it was."
    if not call.get("model_task"):
        return "This call has no model task, so there's no model to resend it to."
    if not any(m.get("role") == "human" for m in messages):
        return "This call has no question to resend."
    return None


@dataclass(frozen=True)
class SystemPrompt:
    """The system message for a resend, and whether it came from the current prompt files."""

    text: str
    rebuilt: bool
    source: str  # which prompt files, or why the original was kept


def _clear_prompt_caches() -> None:
    for cached in (
        ans.load_prompt,
        load_stage_prompt,
        cs.load_summary_prompt,
        av.load_prompt,
    ):
        cached.cache_clear()


def _greeting(original: str) -> str:
    """The welcome line the original opening note quoted, or "" (WIZ-42)."""
    template = ans.load_prompt()["opening_note"]
    if "{greeting}" not in template:
        return ""
    before, after = template.split("{greeting}", 1)
    after = after.split("\n", 1)[0]  # up to the end of the greeting's line
    match = re.search(re.escape(before) + r"(.*?)" + re.escape(after), original, re.S)
    return match.group(1) if match else ""


def current_system_prompt(call: dict[str, Any], stages_enabled: bool = True) -> SystemPrompt:
    """The system message the call's task would get from the prompt files now."""
    original = next(
        (m["content"] for m in call["request_messages"] if m.get("role") == "system"), ""
    )
    task = call.get("model_task")
    _clear_prompt_caches()
    if task in ANSWER_TASKS:
        stage = normalise_stage(call.get("stage")) if stages_enabled else None
        still = _STILL_TO_ASK.findall(original)
        section = ans.stage_section(stage, still_to_ask=still[-1] if still else "")
        section += ans.opening_note(_greeting(original))
        guest = _GUEST_DETAILS.findall(original)
        text = (
            ans.load_prompt()["system"]
            .replace("{stage_instructions}", section)
            .replace("{guest_details}", f"{guest[-1]}\n\n" if guest else "")
        )
        files = "answer_prompt.yaml" + (f" + stages/{stage}.yaml" if stage else "")
        return SystemPrompt(text, True, files)
    if task in SUMMARY_TASKS:
        return SystemPrompt(
            cs.load_summary_prompt()["system"], True, "customer_summary_prompt.yaml"
        )
    if task in EXTRACT_TASKS:
        return SystemPrompt(av.load_prompt()["system"], True, "availability_prompt.yaml")
    return SystemPrompt(original, False, f"no prompt file known for task {task!r}; original kept")


def resend_messages(
    call: dict[str, Any], stages_enabled: bool = True
) -> tuple[list[tuple[str, str]], SystemPrompt]:
    """The current system message, then every other message exactly as originally sent."""
    system = current_system_prompt(call, stages_enabled)
    rest = [
        (m.get("role") or "human", m.get("content") or "")
        for m in call["request_messages"]
        if m.get("role") != "system"
    ]
    while rest and rest[-1][0] != "human":  # the question stays the last message
        rest.pop()
    return [("system", system.text), *rest], system


@dataclass(frozen=True)
class ResendResult:
    """What a resend did: the new call's id (None when nothing was logged) and any error."""

    call_id: str | None
    status: str  # ok | timeout | error | unavailable
    reply: str | None = None
    error: str | None = None
    system: SystemPrompt | None = None


def resend(app: Any, call: dict[str, Any], admin_user_id: str | None) -> ResendResult:
    """Send `call` again with the current system prompt, to the task's current model.

    Only the model is called: nothing goes to WhatsApp or services/api. The new call is logged
    with source "retry", retry_of the original's id, and the original's business, conversation,
    contact and stage, so it stays in the same business's log.
    """
    reason = can_resend(call)
    if reason:
        return ResendResult(None, "unavailable", error=reason)
    settings = app.state.settings
    messages, system = resend_messages(call, bool(settings.customer_stages_enabled))
    try:
        llm = app.state.models.llm(call["model_task"])
    except ModelConfigError as exc:
        return ResendResult(None, "unavailable", error=str(exc), system=system)
    timeout = ans.AnswerConfig.from_settings(settings).timeout_seconds
    with (
        llm_call_context(
            business_id=call.get("business_id"),
            source="retry",
            conversation_id=call.get("conversation_id"),
            contact_id=call.get("contact_id"),
            stage=call.get("stage"),
            admin_user_id=admin_user_id,
            retry_of=call["id"],
        ),
        capture() as cap,
    ):
        try:
            reply = invoke_with_timeout(llm, messages, timeout, name="retry")
        except TimeoutError as exc:
            return ResendResult(cap.last_id, "timeout", error=str(exc), system=system)
        except LLMError as exc:
            return ResendResult(cap.last_id, "error", error=str(exc), system=system)
    return ResendResult(cap.last_id, "ok", reply=reply, system=system)
