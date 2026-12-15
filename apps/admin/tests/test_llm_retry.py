"""Tests for resending a logged model call with the current system prompt (WIZ-66).

Purpose:
    Checks that the system message is rebuilt from the prompt files for the call's task (with
    the original's stage, <still_to_ask> line and welcome note), that every other message is
    sent as it was with the question last, that the resend is logged as a "retry" call linked
    to the original, that it never reaches services/api (so nothing goes to WhatsApp), and that
    access, business scoping and unsendable calls are handled.

How it is used:
    Runs with the rest of the admin tests (`pytest` in apps/admin). No real model: the
    registry is tests/test_llm_log.py's LCRegistry of ScriptedChat models.

Contents:
    test_* functions.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.test_knowledge import sign_up
from tests.test_llm_log import (
    LCRegistry,
    ScriptedChat,
    api,  # noqa: F401 (fixture)
    build,
    full,
    other_business,
    pipeline,  # noqa: F401 (fixture)
    rows,
    seed,
    web,  # noqa: F401 (fixture)
)
from wizbot_admin import answering as ans
from wizbot_admin import availability as av
from wizbot_admin import customer_summary as cs
from wizbot_admin.llm_retry import can_resend, current_system_prompt, resend_messages

HUMAN = (
    "<customer>name: Ana</customer>\n\nContext chunks:\n\n"
    '<chunk n="1">Pool 9-5.</chunk>\n\nQuestion: Pool hours?'
)


def enquirer_prompt() -> str:
    """Today's enquirer system message with a <still_to_ask> line and a welcome note."""
    [(_, system), _] = ans.build_messages(
        "q", [], customer={"name": "Ana"}, stage="enquirer", greeting="Hello from the villa"
    )
    assert "<still_to_ask>" in system and "Hello from the villa" in system
    return system


def call(**values):
    base = {
        "id": "orig-1",
        "model_task": "chat_reply",
        "stage": "enquirer",
        "text_truncated": False,
        "request_messages": [
            {"role": "system", "content": "OLD PROMPT"},
            {"role": "human", "content": "Hi"},
            {"role": "ai", "content": "Welcome!"},
            {"role": "human", "content": HUMAN},
        ],
    }
    base.update(values)
    return base


def test_answer_system_is_rebuilt_keeping_still_to_ask_and_greeting():
    current = enquirer_prompt()
    stale = current.replace("Rules:", "Old rules:")
    c = call(
        request_messages=[{"role": "system", "content": stale}, {"role": "human", "content": HUMAN}]
    )
    system = current_system_prompt(c)
    assert system.rebuilt and system.text == current
    assert "stages/enquirer.yaml" in system.source


def test_answer_system_without_stage_or_when_stages_are_off():
    plain = ans.build_messages("q", [])[0][1]
    assert current_system_prompt(call(stage=None)).text == plain
    assert current_system_prompt(call(), stages_enabled=False).text == plain


def test_other_tasks_use_their_prompt_files_or_keep_the_original():
    assert (
        current_system_prompt(call(model_task="summarise")).text
        == cs.load_summary_prompt()["system"]
    )
    assert current_system_prompt(call(model_task="extract")).text == av.load_prompt()["system"]
    kept = current_system_prompt(call(model_task="mystery"))
    assert not kept.rebuilt and kept.text == "OLD PROMPT"


def test_other_messages_are_kept_with_the_question_last():
    messages, _ = resend_messages(call())
    assert messages[0][0] == "system" and messages[0][1] != "OLD PROMPT"
    assert messages[1:] == [("human", "Hi"), ("ai", "Welcome!"), ("human", HUMAN)]


def test_cannot_resend_without_text_or_cut_short():
    assert can_resend(call()) is None
    assert "wasn't stored" in can_resend(call(request_messages=None))
    assert "cut short" in can_resend(call(text_truncated=True))


def test_resend_logs_a_retry_call_and_never_touches_the_api(web, api):
    f = web.app.state.session_factory
    original = seed(
        f,
        business_id=web.business_id,
        source="auto_reply",
        model_task="chat_reply",
        stage="enquirer",
        conversation_id="conv-7",
        request_messages=[
            {"role": "system", "content": "OLD PROMPT"},
            {"role": "human", "content": HUMAN},
        ],
    )
    api_calls_before = len(api.requests)
    response = web.post(f"/llm-log/{original}/resend")
    assert response.status_code == 303
    new_id = response.headers["location"].rsplit("/", 1)[1]
    row = full(f, new_id)
    assert (row.source, row.retry_of, row.model_task) == ("retry", original, "chat_reply")
    assert (row.business_id, row.conversation_id, row.stage) == (
        web.business_id,
        "conv-7",
        "enquirer",
    )
    assert row.request_messages[0]["content"] != "OLD PROMPT"
    assert row.request_messages[-1] == {"role": "human", "content": HUMAN}
    assert row.response_text == "Yes, it has step-free access [1]."
    assert len(api.requests) == api_calls_before  # nothing sent through services/api
    page = web.get(f"/llm-log/{new_id}").text
    assert f'href="/llm-log/{original}"' in page and "Retry" in page
    assert "Resend" in web.get(f"/llm-log/{original}").text


def test_api_resend_returns_the_new_call(web):
    f = web.app.state.session_factory
    original = seed(f, business_id=web.business_id)
    data = web.post(f"/api/llm-calls/{original}/resend").json()
    assert data["source"] == "retry" and data["retry_of"] == original
    assert data["response_text"] and data["request_messages"][-1]["content"].endswith("Pool hours?")
    assert len(rows(f)) == 2


def test_resend_of_a_timeout_opens_the_timed_out_retry(api, pipeline):
    app = build(api, pipeline, answer_timeout_seconds=1)
    app.state.models = LCRegistry(app.state.models.recorder, answer=ScriptedChat(delay=1.5))
    with TestClient(app, follow_redirects=False) as c:
        c.business_id = sign_up(c)
        original = seed(app.state.session_factory, business_id=c.business_id)
        response = c.post(f"/llm-log/{original}/resend")
        assert response.status_code == 303
        new_id = response.headers["location"].rsplit("/", 1)[1]
        assert full(app.state.session_factory, new_id).status in ("timeout", "late")


def test_unsendable_and_other_business_calls(web):
    f = web.app.state.session_factory
    no_text = seed(f, business_id=web.business_id, request_messages=None, text_stored=False)
    assert "Resend isn't available" in web.get(f"/llm-log/{no_text}").text
    assert web.post(f"/llm-log/{no_text}/resend").status_code == 409
    assert web.post(f"/api/llm-calls/{no_text}/resend").status_code == 409
    theirs = seed(f, business_id=other_business(web.app))
    assert web.post(f"/llm-log/{theirs}/resend").status_code == 404
    assert web.post(f"/api/llm-calls/{theirs}/resend").status_code == 404
    assert len(rows(f)) == 2  # nothing was sent


def test_resend_needs_log_access(api, pipeline):
    app = build(
        api, pipeline, app_env="production", llm_log_admin_emails=frozenset({"ops@example.com"})
    )
    with TestClient(app, follow_redirects=False) as c:
        c.business_id = sign_up(c)
        original = seed(app.state.session_factory, business_id=c.business_id)
        assert c.post(f"/llm-log/{original}/resend").status_code == 403
        assert c.post(f"/api/llm-calls/{original}/resend").status_code == 403
