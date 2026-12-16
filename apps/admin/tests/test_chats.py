"""Tests for the three-panel Chats page (WIZ-27), with the messaging API mocked.

Purpose:
    Checks each acceptance criterion of WIZ-27 against the admin app, using
    tests/fake_conversations_api.py in place of the WIZ-11 endpoints: the users list, the
    conversation, the details panel, grouping per user, loading more without gaps or
    duplicates, the URL, access and tenant scoping, empty, error and not-connected states,
    non-text messages and media, plus the presentation helpers in wizbot_admin.chats.

How it is used:
    Run with `pytest` from apps/admin. Each test signs up through the JSON API, so the
    TestClient carries a session cookie.

Contents:
    Fixtures api, chats_app, chats_client, signed_in.
    Test classes per panel and concern, and TestAcceptance: the WIZ-17 style scenario (a
    business with two users; open one; check its messages and details).
"""

import html
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from tests.conftest import PASSWORD, make_settings
from tests.fake_conversations_api import BASE, SERVICE_KEY, FakeConversationsApi
from wizbot_admin import chats
from wizbot_admin.main import create_app


@pytest.fixture
def api():
    """A fake WIZ-11 API with no data."""
    return FakeConversationsApi()


def build(api, **overrides):
    """An admin app whose conversations client talks to the fake API."""
    return create_app(make_settings(**overrides), conversations=api.client())


@pytest.fixture
def chats_client(api):
    """A TestClient (not following redirects) for an admin app wired to the fake API."""
    with TestClient(build(api), follow_redirects=False) as c:
        yield c


def sign_up(client, email="owner@example.com", business="Acme Bakery"):
    """Sign up through the JSON API; returns the new admin's business id."""
    resp = client.post(
        "/api/auth/signup",
        json={"business_name": business, "email": email, "password": PASSWORD},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["business"]["id"]


@pytest.fixture
def signed_in(chats_client):
    """The chats client, signed in as an admin of Acme Bakery."""
    sign_up(chats_client)
    return chats_client


def map_businesses(client, mapping):
    """Point admin business ids at API business ids. Settings are frozen; tests may bend that."""
    settings = client.app.state.settings
    object.__setattr__(settings, "chats_business_map", tuple(mapping.items()))
    object.__setattr__(settings, "chats_fallback_business_id", "")


def rows(page_html):
    """The conversation ids of the users-list rows, in order."""
    return re.findall(r'class="chat-row[^"]*" data-id="([^"]+)"', page_html)


def message_ids(page_html):
    """The message ids shown in the conversation, in order."""
    return re.findall(r'class="msg msg-(?:in|out)" data-id="([^"]+)"', page_html)


def conversation(page_html):
    """Only the middle panel's HTML."""
    start = page_html.index('aria-label="Conversation"')
    return page_html[start:page_html.index('id="details"')]


def text_of(page_html):
    """The page's visible text, roughly: tags dropped, entities decoded, spaces collapsed."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page_html)).split())


class TestAccess:
    """AC7: login is required, and a business only sees its own chats."""

    @pytest.mark.parametrize("path", ["/chats", "/chats/0b9a8c2e-1111-4a4a-9d9d-000000000001",
                                      "/chats/_rows?cursor=30"])
    def test_signed_out_redirects_to_login(self, chats_client, path):
        resp = chats_client.get(path)
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/login?next=/chats")

    def test_calls_api_with_service_key_and_business(self, signed_in, api):
        signed_in.get("/chats")
        req = api.requests[-1]
        assert req.headers["authorization"] == f"Bearer {SERVICE_KEY}"
        assert req.headers["x-business-id"] == "default"  # dev/test fallback

    def test_other_business_chat_is_not_found(self, chats_client, api):
        acme = sign_up(chats_client)
        map_businesses(chats_client, {acme: "biz-acme"})
        api.add_message(api.add_contact("biz-acme", "447700900001", "Ann"), "ours")
        theirs = api.add_contact("biz-other", "447700900002", "Bob")
        api.add_message(theirs, "secret of another business")

        resp = chats_client.get(f"/chats/{theirs}")

        assert resp.status_code == 404
        assert "Chat not found" in resp.text
        assert "secret of another business" not in resp.text
        assert "Bob" not in resp.text
        assert "Ann" in resp.text  # the list still shows our own users

    def test_malformed_id_is_not_found(self, signed_in):
        resp = signed_in.get("/chats/not-a-uuid")
        assert resp.status_code == 404
        assert "Chat not found" in resp.text

    def test_unmapped_business_outside_dev_sees_not_connected(self, api):
        app = build(api, app_env="production", chats_fallback_business_id="default")
        with TestClient(app, follow_redirects=False) as client:
            sign_up(client)
            resp = client.get("/chats")
        assert resp.status_code == 200
        assert "once WhatsApp is connected" in resp.text
        assert api.requests == []

    def test_business_map(self):
        settings = make_settings(chats_business_map=(("a", "x"),), chats_fallback_business_id="d")
        assert settings.api_business_id_for("a") == "x"
        assert settings.api_business_id_for("b") == "d"
        prod = make_settings(app_env="production", chats_business_map=(("a", "x"),))
        assert prod.api_business_id_for("a") == "x"
        assert prod.api_business_id_for("b") is None


class TestUsersPanel:
    """AC1, AC5, AC8: the left panel."""

    def test_empty(self, signed_in):
        resp = signed_in.get("/chats")
        assert resp.status_code == 200
        assert "No chats yet" in resp.text
        assert "Select a chat" in resp.text

    def test_newest_activity_first_with_name_or_number_preview_and_time(
        self, signed_in, api, monkeypatch
    ):
        # Rows show a time of day only for today, so pin "today" to the fake API's day.
        class FixedDatetime(chats.datetime):
            @classmethod
            def now(cls, tz=None):
                return BASE + timedelta(hours=1)

        monkeypatch.setattr(chats, "datetime", FixedDatetime)
        ann = api.add_contact("default", "447700900001", "Ann")
        api.add_message(ann, "Hi from Ann")
        nameless = api.add_contact("default", "447700900002")
        api.add_message(nameless, "Thanks!", direction="outbound", status="read")

        page = signed_in.get("/chats").text

        assert rows(page) == [nameless, ann]
        text = text_of(page)
        assert "+447700900002 09:02 You: Thanks!" in text
        assert "Ann 09:01 Hi from Ann" in text

    def test_search_is_passed_to_the_api(self, signed_in, api):
        api.add_contact("default", "447700900001", "Ann")
        bob = api.add_contact("default", "447700900002", "Bob")
        page = signed_in.get("/chats?q=bo").text
        assert rows(page) == [bob]
        assert api.requests[-1].url.params["q"] == "bo"
        assert 'No chats match "zzz"' in html.unescape(signed_in.get("/chats?q=zzz").text)

    def test_load_more_has_no_gaps_or_duplicates(self, signed_in, api):
        ids = [api.add_contact("default", f"4477009{i:05d}", f"User {i}") for i in range(35)]
        for cid in ids:
            api.add_message(cid, "hi")
        first = signed_in.get("/chats").text
        assert len(rows(first)) == 30
        more = re.search(r'data-more="([^"]+)"', first).group(1)

        resp = signed_in.get(html.unescape(more))

        assert resp.status_code == 200
        assert resp.headers["x-chats-fragment"] == "rows"
        seen = rows(first) + rows(resp.text)
        assert seen == list(reversed(ids))
        assert "data-more" not in resp.text

    def test_api_down_shows_error_with_retry(self, signed_in, api):
        api.fail = True
        resp = signed_in.get("/chats")
        assert resp.status_code == 503
        assert "Couldn&#39;t load chats." in resp.text or "Couldn't load chats." in resp.text
        assert "Retry" in resp.text
        assert signed_in.get("/chats/_rows?cursor=30").status_code == 503


class TestConversationPanel:
    """AC2, AC4, AC5, AC6: the middle panel."""

    def test_messages_in_order_in_and_out_with_status(self, signed_in, api):
        cid = api.add_contact("default", "447700900001", "Ann")
        a = api.add_message(cid, "Do you open on Sunday?")
        b = api.add_message(cid, "Yes, 9 to 5.", direction="outbound", status="delivered")
        c = api.add_message(cid, "Great")
        d = api.add_message(cid, "Order failed?", direction="outbound", status="failed",
                            error={"code": 131026, "title": "Message undeliverable"})

        resp = signed_in.get(f"/chats/{cid}")

        assert resp.status_code == 200
        page = resp.text
        assert message_ids(page) == [a["id"], b["id"], c["id"], d["id"]]
        assert f'class="msg msg-in" data-id="{a["id"]}"' in page
        assert f'class="msg msg-out" data-id="{b["id"]}"' in page
        assert 'class="msg-status status-delivered"' in page
        assert 'class="msg-status status-failed"' in page
        assert "Message undeliverable (131026)" in page
        assert 'datetime="2026-11-24T09:01:00Z"' in page
        assert page.count('class="msg-status') == 2  # inbound messages have no status

    def test_selected_user_is_in_the_url_and_highlighted(self, signed_in, api):
        cid = api.add_contact("default", "447700900001", "Ann")
        page = signed_in.get(f"/chats/{cid}").text
        assert f'class="chat-row is-active" data-id="{cid}"' in page
        assert f'href="/chats/{cid}" aria-current="page"' in page
        assert "has-selection" in page

    def test_text_is_escaped(self, signed_in, api):
        cid = api.add_contact("default", "447700900001", "<b>Ann</b>")
        api.add_message(cid, "<script>alert(1)</script>")
        page = signed_in.get(f"/chats/{cid}").text
        assert "<script>alert(1)</script>" not in page
        assert "&lt;script&gt;" in page
        assert "<b>Ann</b>" not in page

    def test_messages_are_grouped_per_user(self, signed_in, api):
        ann = api.add_contact("default", "447700900001", "Ann")
        bob = api.add_contact("default", "447700900002", "Bob")
        api.add_message(ann, "only for Ann")
        api.add_message(bob, "only for Bob")
        ann_page = conversation(signed_in.get(f"/chats/{ann}").text)
        bob_page = conversation(signed_in.get(f"/chats/{bob}").text)
        assert "only for Ann" in ann_page and "only for Bob" not in ann_page
        assert "only for Bob" in bob_page and "only for Ann" not in bob_page

    def test_older_messages_load_without_gaps_or_duplicates(self, signed_in, api):
        cid = api.add_contact("default", "447700900001", "Ann")
        all_ids = [api.add_message(cid, f"m{i}")["id"] for i in range(120)]

        page = signed_in.get(f"/chats/{cid}").text
        shown = message_ids(page)
        assert shown == all_ids[-50:]
        # The last messages call (the Stage section's calls come after it, WIZ-39).
        messages_calls = [r for r in api.requests if r.url.path.endswith("/messages")]
        assert messages_calls[-1].url.params["order"] == "desc"
        while (more := re.search(r'data-more="(/chats/[^"]+/_older[^"]*)"', page)):
            resp = signed_in.get(html.unescape(more.group(1)))
            assert resp.status_code == 200
            assert resp.headers["x-chats-fragment"] == "messages"
            page = resp.text
            shown = message_ids(page) + shown
        assert shown == all_ids

    def test_older_for_unknown_chat_is_404(self, signed_in):
        assert signed_in.get(
            "/chats/0b9a8c2e-1111-4a4a-9d9d-000000000001/_older?cursor=50"
        ).status_code == 404

    def test_empty_conversation(self, signed_in, api):
        cid = api.add_contact("default", "447700900001", "Ann")
        assert "No messages in this chat yet." in signed_in.get(f"/chats/{cid}").text

    def test_chat_api_error_shows_retry(self, signed_in, api, monkeypatch):
        cid = api.add_contact("default", "447700900001", "Ann")
        handle = api.handle

        def flaky(request):
            if request.url.path.endswith("/messages"):
                api.fail = True
            try:
                return handle(request)
            finally:
                api.fail = False

        monkeypatch.setattr(api, "handle", flaky)
        app = create_app(make_settings(), conversations=api.client())
        with TestClient(app, follow_redirects=False) as client:
            sign_up(client)
            resp = client.get(f"/chats/{cid}")
        assert resp.status_code == 503
        assert "load this chat." in resp.text and "Retry" in resp.text
        assert rows(resp.text) == [cid]


class TestNonTextMessages:
    """AC2: placeholders with the type, and a media link."""

    def test_type_placeholders_and_media_links(self, signed_in, api):
        cid = api.add_contact("default", "447700900001", "Ann")
        img = api.add_message(cid, "Our cake", type="image", media={})
        api.add_message(cid, None, type="document", media={"filename": "menu.pdf", "status": "pending"})
        api.add_message(cid, None, type="audio", media={"status": "failed"})
        api.add_message(cid, None, type="location")
        page = signed_in.get(f"/chats/{cid}").text
        text = text_of(page)
        assert "Image · Open Our cake" in text
        assert f'href="/chats/media/{img["media"]["id"]}"' in page
        assert "Document: menu.pdf · Downloading" in text
        assert "Audio · File unavailable" in text
        assert "Location" in text

    def test_local_media_is_streamed(self, signed_in, api):
        cid = api.add_contact("default", "447700900001", "Ann")
        media_id = api.add_message(cid, None, type="image", media={"filename": "cake.jpg"})["media"]["id"]
        resp = signed_in.get(f"/chats/media/{media_id}")
        assert resp.status_code == 200
        assert resp.content == b"JPG"
        assert resp.headers["content-type"] == "image/jpeg"
        assert "cake.jpg" in resp.headers["content-disposition"]

    def test_s3_media_redirects_to_signed_url(self, signed_in, api):
        cid = api.add_contact("default", "447700900001", "Ann")
        url = "https://bucket.s3.amazonaws.com/x.jpg?X-Amz-Signature=abc"
        media_id = api.add_message(cid, None, type="image", media={"url": url})["media"]["id"]
        resp = signed_in.get(f"/chats/media/{media_id}")
        assert resp.status_code == 302
        assert resp.headers["location"] == url

    def test_media_not_ready_and_not_found(self, signed_in, api):
        cid = api.add_contact("default", "447700900001", "Ann")
        pending = api.add_message(cid, None, type="video", media={"status": "pending"})["media"]["id"]
        assert signed_in.get(f"/chats/media/{pending}").status_code == 409
        assert signed_in.get("/chats/media/0b9a8c2e-1111-4a4a-9d9d-000000000001").status_code == 404
        assert signed_in.get("/chats/media/nope").status_code == 404

    def test_media_url_outside_the_api_media_path_is_refused(self, signed_in, api):
        cid = api.add_contact("default", "447700900001", "Ann")
        media_id = api.add_message(cid, None, type="image", media={"url": "/internal/secrets"})["media"]["id"]
        assert signed_in.get(f"/chats/media/{media_id}").status_code == 503


class TestDetailsPanel:
    """AC3: the name and phone number, then the sections (Stage, WIZ-39; Guest details, WIZ-75;
    no Customer summary since WIZ-76)."""

    def test_name_and_number_only(self, signed_in, api):
        cid = api.add_contact("default", "447700900001", "Ann")
        page = signed_in.get(f"/chats/{cid}").text
        details = page[page.index('id="details"'):page.index("</aside>")]
        contact_info = details[:details.index('class="details-sections"')]
        assert '<dd class="details-name">Ann</dd>' in contact_info
        assert '<dd class="details-number">+447700900001</dd>' in contact_info
        assert re.findall(r"<dt>([^<]+)</dt>", contact_info) == ["Name", "Phone number"]
        sections = details[details.index('class="details-sections"'):]
        assert re.findall(r'<section class="details-section ([\w-]+)', sections) == [
            "auto-reply-section", "stage-section", "guest-section",
            "ai-history-section",
        ]

    def test_no_details_without_a_selection(self, signed_in, api):
        api.add_contact("default", "447700900001", "Ann")
        page = signed_in.get("/chats").text
        assert "details-name" not in page


class TestAcceptance:
    """WIZ-27 scenario, in the WIZ-17 Given/When/Then style.

    Given a business with two WhatsApp users who have exchanged messages with it
    When the admin signs in and opens the first user's chat
    Then the users list shows both users
    And the conversation shows that user's messages only, in order
    And the details panel shows that user's name and number
    And reloading the URL shows the same chat
    """

    def test_open_one_of_two_users(self, chats_client, api):
        acme = sign_up(chats_client)
        map_businesses(chats_client, {acme: "acme"})
        ann = api.add_contact("acme", "447700900001", "Ann Baker")
        bob = api.add_contact("acme", "447700900002", "Bob Smith")
        api.add_message(ann, "Hello, are you open?")
        api.add_message(bob, "Do you deliver?")
        api.add_message(ann, "Yes, until 6pm.", direction="outbound", status="read")

        dashboard = chats_client.get("/").text
        assert 'href="/chats"' in dashboard
        listing = chats_client.get("/chats").text
        assert rows(listing) == [ann, bob]

        chat = chats_client.get(f"/chats/{ann}")
        assert chat.status_code == 200
        middle = text_of(conversation(chat.text))
        assert middle.index("Hello, are you open?") < middle.index("Yes, until 6pm.")
        assert "Do you deliver?" not in middle
        assert '<dd class="details-name">Ann Baker</dd>' in chat.text
        assert '<dd class="details-number">+447700900001</dd>' in chat.text

        assert chats_client.get(f"/chats/{ann}").text == chat.text


class TestHelpers:
    """wizbot_admin.chats presentation helpers."""

    def test_display_name_and_initial(self):
        assert chats.display_name({"name": " Ann ", "wa_id": "44"}) == "Ann"
        assert chats.display_name({"name": None, "wa_id": "447700900001"}) == "+447700900001"
        assert chats.display_name(None) == "Unknown"
        assert chats.initial({"name": "ann"}) == "A"
        assert chats.initial({"wa_id": "44"}) == "#"

    def test_preview(self):
        assert chats.preview(None) == "No messages yet"
        assert chats.preview({"type": "text", "text": "Hi\nthere", "direction": "inbound"}) == "Hi there"
        assert chats.preview({"type": "image", "text": None, "direction": "outbound"}) == "You: Image"
        assert chats.preview({"type": "image", "text": "Cake", "direction": "inbound"}) == "Image: Cake"

    def test_type_and_status_labels(self):
        assert chats.type_label({"type": "text"}) == ""
        assert chats.type_label({"type": "document", "media": {"filename": "a.pdf"}}) == "Document: a.pdf"
        assert chats.type_label({"type": "brand_new"}) == "Brand_new"
        assert chats.status_label({"direction": "inbound", "status": "received"}) == ""
        assert chats.status_label({"direction": "outbound", "status": "read"}) == "Read"
        assert chats.status_label({"direction": "outbound", "status": "pending"}) == "Sending"

    def test_times(self):
        now = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
        assert chats.list_time("2026-11-24T09:05:00Z", now) == "09:05"
        assert chats.list_time("2026-11-02T09:05:00+00:00", now) == "2 Nov"
        assert chats.list_time("2025-11-02T09:05:00Z", now) == "02/11/2025"
        assert chats.list_time("garbage", now) == ""
        assert chats.short_time("2026-11-24T09:05:00Z") == "24 Nov 2026, 09:05"
        assert chats.iso("2026-11-24T10:05:00+01:00") == "2026-11-24T09:05:00Z"


class TestAiHistory:
    """WIZ-43: clear (or restore) the chat history the AI gets; messages and summary kept."""

    def test_clear_then_undo_keeps_messages_and_summary(self, signed_in, api):
        cid = api.add_contact("default", "447700900001", "Ana")
        api.add_message(cid, "Do you have parking?")
        api.set_summary(api.contact_id(cid), {"name": "Ana"})
        page = signed_in.get(f"/chats/{cid}").text
        assert "Clear AI history" in page
        assert "clear_summary" not in page
        assert "Undo" not in page

        resp = signed_in.post(f"/chats/{cid}/ai-history", data={"cleared": "1"})
        assert resp.status_code == 303
        assert resp.headers["location"] == f"/chats/{cid}?ai_history=cleared#details"
        assert api.ai_history_calls[-1]["cleared"] is True
        assert api.ai_history_calls[-1]["changed_by"]
        assert "clear_summary" not in api.ai_history_calls[-1]
        assert api.contact_id(cid) in api.summaries

        page = signed_in.get(f"/chats/{cid}?ai_history=cleared").text
        assert "AI history cleared. The next reply starts fresh." in page
        assert "The AI only sees messages sent after that." in page
        assert "Do you have parking?" in page  # the message is still shown
        assert "Clear AI history again" in page and "Undo" in page

        resp = signed_in.post(f"/chats/{cid}/ai-history", data={"cleared": "0"})
        assert resp.headers["location"] == f"/chats/{cid}?ai_history=restored#details"
        assert api.conversations[cid]["history_cleared_at"] is None

    def test_another_business_chat_is_404(self, signed_in, api):
        cid = api.add_contact("cafe", "447700900001", "Ana")
        assert signed_in.post(f"/chats/{cid}/ai-history", data={"cleared": "1"}).status_code == 404

    def test_api_failure_says_so(self, signed_in, api):
        cid = api.add_contact("default", "447700900001", "Ana")
        api.fail_ai_history = True
        resp = signed_in.post(f"/chats/{cid}/ai-history", data={"cleared": "1"})
        assert resp.headers["location"] == f"/chats/{cid}?ai_history=failed#details"
        page = signed_in.get(f"/chats/{cid}?ai_history=failed").text
        assert "the AI history is unchanged" in page
