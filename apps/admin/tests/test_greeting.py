"""Tests for WIZ-42 and WIZ-52: the welcome line on the first reply, and looking_for.

Purpose:
    Covers wizbot_admin.greeting (which line, when to greet, how it joins the reply), POST
    /internal/replies with first_reply (WIZ-52: the welcome sentence without its "How may I
    assist you?" in front of an answer or, as `greeting`, of services/api's fallback; the
    whole line alone as "greeted" only for a bare "Hi"; never for later replies or booked
    guests; the business's own line or none), the opening note in the prompt, the Chats page's Welcome message form, the
    REPLY_GREETING setting, and the new looking_for summary field (block line, edit form).

How it is used:
    Runs with the rest of the admin tests (`pytest` in apps/admin). Reuses the fakes and
    fixtures of tests/test_auto_replies.py and tests/test_customer_summary.py.

Contents:
    TestGreetingRules, TestFirstReply, TestWelcomeMessageForm, TestLookingFor, and
    test_reply_greeting_from_env.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from tests.test_auto_replies import AUTH, api, build, chats, client, llm, pipeline, reply_body  # noqa: F401
from tests.test_customer_summary import PRIYA, priya
from wizbot_admin import answering as ans
from wizbot_admin import customer_summary as cs
from wizbot_admin.config import Settings
from wizbot_admin.greeting import (
    DEFAULT_GREETING,
    MAX_GREETING_CHARS,
    business_greeting,
    clean_greeting,
    fallback_greeting,
    greet,
    is_bare_greeting,
    short_welcome,
    should_greet,
)
from wizbot_admin.ingestion.embeddings import ApproxTokenizer
from wizbot_admin.models import Business

WELCOME = "Welcome to Grand Beach Villa. How may I assist you?"
SHORT = "Welcome to Grand Beach Villa."
ASKS = "Please give availablity for 5th and 6th Jan"


def set_greeting(app, value):
    """Store `value` as the only business's welcome line."""
    with app.state.session_factory() as db:
        business = db.scalars(select(Business)).one()
        business.greeting = value
        db.commit()


class TestGreetingRules:
    """wizbot_admin.greeting on its own."""

    def test_default_is_naveens_line(self):
        assert DEFAULT_GREETING == WELCOME
        assert Settings().reply_greeting == WELCOME

    def test_business_line_default_and_off(self):
        assert business_greeting(None) == WELCOME
        assert business_greeting(None, "Hello!") == "Hello!"
        assert business_greeting("Hi there.", "Hello!") == "Hi there."
        assert business_greeting("", "Hello!") == ""

    def test_clean_greeting_is_one_capped_line(self):
        assert clean_greeting("  Welcome\n to   us. ") == "Welcome to us."
        assert len(clean_greeting("x" * 1000)) == MAX_GREETING_CHARS
        assert clean_greeting(None) == ""

    @pytest.mark.parametrize(
        ("first", "stage", "expected"),
        [
            (True, "enquirer", True),
            (True, None, True),  # stages off: still a new customer
            (True, "booked", False),
            (True, "staying", False),
            (False, "enquirer", False),
        ],
    )
    def test_should_greet(self, first, stage, expected):
        assert should_greet(first, stage) is expected

    def test_short_welcome_drops_the_closing_question(self):
        assert short_welcome(WELCOME) == SHORT
        assert short_welcome("Hello from the villa!") == "Hello from the villa!"
        assert short_welcome("How can I help?") == "How can I help?"  # nothing would be left
        assert short_welcome("Hi! We are open. Ask away!") == "Hi! We are open. Ask away!"

    @pytest.mark.parametrize(
        "question, expected",
        [
            ("Hi", True),
            ("hello there!", True),
            ("Good morning", True),
            ("Namaste 🙏", True),
            ("", True),
            ("Hi, do you have parking?", False),
            (ASKS, False),
            ("Is it free on 15th?", False),
        ],
    )
    def test_is_bare_greeting(self, question, expected):
        assert is_bare_greeting(question) is expected

    def test_greet_joins_the_line_to_the_reply(self):
        assert greet("answered", "Yes [1].", WELCOME) == ("answered", f"{SHORT}\n\nYes [1].")
        assert greet("nothing_relevant", "", WELCOME) == ("greeted", WELCOME)
        assert greet("no_answer", "", WELCOME, "Hi") == ("greeted", WELCOME)
        # WIZ-52: a real question with no answer is not swapped for the welcome line.
        assert greet("no_answer", "", WELCOME, ASKS) == ("no_answer", "")
        assert greet("availability_unconfirmed", "", WELCOME, ASKS) == (
            "availability_unconfirmed",
            "",
        )
        assert greet("timeout", "", WELCOME) == ("timeout", "")  # services/api retries
        assert greet("answered", "Yes.", "") == ("answered", "Yes.")
        assert greet("nothing_relevant", "", "") == ("nothing_relevant", "")

    def test_fallback_greeting_for_services_api(self):
        assert fallback_greeting("no_answer", WELCOME, ASKS) == SHORT
        assert fallback_greeting("nothing_relevant", WELCOME, ASKS) == SHORT
        assert fallback_greeting("availability_unconfirmed", WELCOME, ASKS) == SHORT
        assert fallback_greeting("answered", WELCOME, ASKS) == ""  # already in the reply
        assert fallback_greeting("greeted", WELCOME, "Hi") == ""
        assert fallback_greeting("timeout", WELCOME, ASKS) == ""
        assert fallback_greeting("no_answer", "", ASKS) == ""

    def test_opening_note_only_with_a_greeting(self):
        system = ans.build_messages("Parking?", [], stage="enquirer", greeting=WELCOME)[0][1]
        assert f'"{WELCOME}"' in system and "do not greet the customer" in system
        assert system.index("do not greet") < system.index("Rules:")
        plain = ans.build_messages("Parking?", [], stage="enquirer")[0][1]
        assert "do not greet" not in plain and WELCOME not in plain
        assert ans.build_messages("Parking?", [])[0][1] == ans.build_messages(
            "Parking?", [], greeting=""
        )[0][1]


class TestFirstReply:
    """POST /internal/replies with first_reply."""

    def post(self, client, **changes):
        resp = client.post("/internal/replies", json=reply_body(**changes), headers=AUTH)
        assert resp.status_code == 200, resp.text
        return resp.json()

    def test_first_answer_opens_with_the_welcome_line(self, client, llm):
        body = self.post(client, stage="enquirer", first_reply=True)
        assert body["status"] == "answered"
        assert body["reply_text"] == (
            f"{SHORT}\n\nYes, there is free parking behind the house [1]."
        )
        assert "How may I assist you" not in body["reply_text"]
        assert body["greeting"] == ""
        assert "do not greet the customer" in llm.prompt

    def test_a_first_hi_gets_the_welcome_line_alone(self, client, pipeline, llm):
        pipeline.chunks = []
        body = self.post(client, stage="enquirer", first_reply=True, question="Hi", history=[])
        assert (body["status"], body["reply_text"]) == ("greeted", WELCOME)
        assert body["greeting"] == ""
        assert llm.calls == []

    def test_first_i_dont_know_leaves_the_welcome_to_the_fallback(self, client, llm):
        # WIZ-52: the customer asked something; services/api sends the welcome, then its
        # fallback, instead of "How may I assist you?".
        llm.reply = "I don't know."
        body = self.post(client, stage="enquirer", first_reply=True, question=ASKS)
        assert (body["status"], body["reply_text"]) == ("no_answer", "")
        assert body["greeting"] == SHORT

    def test_later_i_dont_know_has_no_welcome(self, client, llm):
        llm.reply = "I don't know."
        body = self.post(client, stage="enquirer", first_reply=False, question=ASKS)
        assert (body["status"], body["greeting"]) == ("no_answer", "")

    def test_later_replies_have_no_welcome_line(self, client, llm):
        body = self.post(client, stage="enquirer", first_reply=False)
        assert body["reply_text"] == "Yes, there is free parking behind the house [1]."
        assert "do not greet" not in llm.prompt
        assert self.post(client, stage="enquirer")["reply_text"].startswith("Yes")  # default

    def test_booked_guests_are_not_welcomed(self, client):
        body = self.post(client, stage="booked", first_reply=True)
        assert not body["reply_text"].startswith("Welcome")

    def test_the_business_line_and_off(self, client):
        set_greeting(client.app, "Hello from the villa!")
        body = self.post(client, stage="enquirer", first_reply=True)
        assert body["reply_text"].startswith("Hello from the villa!\n\nYes")
        set_greeting(client.app, "")
        body = self.post(client, stage="enquirer", first_reply=True)
        assert body["reply_text"].startswith("Yes")

    def test_server_default_from_settings(self, api, pipeline, llm):  # noqa: F811
        from fastapi.testclient import TestClient

        from tests.test_knowledge import add_text, sign_up
        from wizbot_admin import knowledge as kb

        app = build(api, pipeline, llm, reply_greeting="Hi, welcome!")
        with TestClient(app, follow_redirects=False) as c:
            sign_up(c)
            item = add_text(c, "Free parking behind the house.", title="Parking").json()["id"]
            pipeline.chunks = [kb.RetrievedChunk(item, "Free parking behind the house.", 0.9)]
            body = self.post(c, stage="enquirer", first_reply=True)
            assert body["reply_text"].startswith("Hi, welcome!\n\n")

    def test_the_logged_answer_is_the_models_text(self, client):
        body = self.post(client, stage="enquirer", first_reply=True)
        from wizbot_admin.models import KnowledgeQuestion

        with client.app.state.session_factory() as db:
            row = db.get(KnowledgeQuestion, body["question_id"])
        assert not row.answer.startswith("Welcome")


class TestWelcomeMessageForm:
    """The Welcome message form under the auto-reply switch on the Chats page."""

    def test_shows_the_default(self, chats):
        page = chats.get("/chats").text
        assert 'class="greeting-edit"' in page
        assert f">{WELCOME}</textarea>" in page
        assert "This is the default." in page
        assert "Use the default" not in page

    def test_save_off_and_back_to_default(self, chats):
        resp = chats.post("/chats/greeting", data={"greeting": " Hello\n there! ", "next": "/chats"})
        assert (resp.status_code, resp.headers["location"]) == (303, "/chats?greeting=saved")
        page = chats.get(resp.headers["location"]).text
        assert ">Hello there!</textarea>" in page and "Welcome message saved." in page
        assert "Use the default" in page

        resp = chats.post("/chats/greeting", data={"greeting": "", "next": "/chats"})
        assert resp.headers["location"] == "/chats?greeting=off"
        page = chats.get(resp.headers["location"]).text
        assert "(off)" in page and "Welcome message turned off." in page

        resp = chats.post("/chats/greeting", data={"action": "default", "next": "/chats"})
        assert resp.headers["location"] == "/chats?greeting=default"
        with chats.app.state.session_factory() as db:
            assert db.scalars(select(Business)).one().greeting is None

    def test_next_must_be_a_chats_path(self, chats):
        resp = chats.post("/chats/greeting", data={"greeting": "Hi", "next": "https://evil"})
        assert resp.headers["location"] == "/chats?greeting=saved"

    def test_needs_sign_in(self, chats):
        chats.cookies.clear()
        resp = chats.post("/chats/greeting", data={"greeting": "Hi"})
        assert resp.status_code in (303, 401)
        with chats.app.state.session_factory() as db:
            assert db.scalars(select(Business)).one().greeting is None


class TestLookingFor:
    """The looking_for summary field (WIZ-42)."""

    def test_block_line(self):
        s = cs.CustomerSummary.model_validate({**PRIYA, "looking_for": "a room for 3 nights"})
        block = cs.customer_block(s, 300, ApproxTokenizer()).splitlines()
        assert block[1:3] == ["name: Priya", "looking for: a room for 3 nights"]

    def test_still_to_ask_starts_with_it_and_drops_it_once_known(self):
        system = ans.build_messages("Hi", [], customer=cs.CustomerSummary(), stage="enquirer")[0][1]
        assert "<still_to_ask>what they are looking for, arrival date" in system
        known = cs.CustomerSummary(looking_for="a table for dinner")
        system = ans.build_messages("Hi", [], customer=known, stage="enquirer")[0][1]
        assert "<still_to_ask>arrival date and number of nights" in system

    def test_summariser_prompt_asks_for_it(self):
        text = cs.PROMPT_FILE.read_text(encoding="utf-8")
        assert '"looking_for": str|null' in text

    def test_edit_form_saves_it(self, chats, api):
        cid = priya(api)
        contact = api.contact_id(cid)
        api.set_summary(contact, PRIYA)
        page = chats.get(f"/chats/{cid}").text
        assert 'name="looking_for"' in page
        form = {"name": "Priya", "looking_for": "a room", "travelling_from": "Manchester",
                "stay_check_in": "12 March", "stay_check_out": "15 March", "stay_nights": "3",
                "party_adults": "2", "party_children": "1", "party_notes": "6 year old",
                "special_requests": "late check-in ~10pm", "other_details": ""}
        chats.post(f"/chats/{cid}/summary", data=form)
        assert api.summaries[contact]["data"]["looking_for"] == "a room"
        assert api.summaries[contact]["admin_edited_fields"] == ["looking_for"]
        assert "Looking for" in chats.get(f"/chats/{cid}").text


def test_reply_greeting_from_env(monkeypatch):
    """REPLY_GREETING sets the server default; unset means Naveen's line."""
    monkeypatch.setenv("REPLY_GREETING", "Hello!")
    assert Settings.from_env().reply_greeting == "Hello!"
    monkeypatch.delenv("REPLY_GREETING")
    assert Settings.from_env().reply_greeting == WELCOME
