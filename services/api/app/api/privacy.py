"""Public privacy policy page (GET /privacy), linked from the Meta app's settings (WIZ-37).

Purpose:
    Meta won't publish a WhatsApp app without a Privacy Policy URL, and an unpublished app only
    gets the dashboard's test webhooks. This page gives the app a public URL on the same host as
    the webhook (an ngrok tunnel in development, api.<domain> on AWS).

How it is used:
    The customer summary paragraph (WIZ-38) states CUSTOMER_SUMMARY_RETENTION_DAYS.
    Mounted through app.api.router. No auth, and left out of the OpenAPI schema because it's a
    page, not part of the API. The operator's name and contact email come from settings
    (PRIVACY_OPERATOR_NAME, PRIVACY_CONTACT_EMAIL) so no personal details live in the repository;
    the contact line is left out when no email is set. Covered by tests/test_privacy.py.

Contents:
    router: the APIRouter for this module.
    render_privacy_policy(settings): the page's HTML.
    privacy_policy(request): GET /privacy.
"""

from __future__ import annotations

from html import escape

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.config import Settings

router = APIRouter(tags=["privacy"])

_STYLE = """
body { font-family: system-ui, -apple-system, "Segoe UI", sans-serif; line-height: 1.6;
       color: #111b21; background: #f0f2f5; margin: 0; }
main { max-width: 760px; margin: 2rem auto; background: #fff; padding: 2rem 2.5rem;
       border-radius: 8px; }
h1 { color: #008069; margin-top: 0; }
h2 { font-size: 1.15rem; margin-top: 1.75rem; }
.updated { color: #54656f; font-size: 0.9rem; }
@media (prefers-color-scheme: dark) {
  body { background: #0b141a; color: #e9edef; }
  main { background: #111b21; }
  h1 { color: #00a884; }
  .updated { color: #8696a0; }
}
"""


def render_privacy_policy(settings: Settings) -> str:
    """Return the privacy policy page as HTML, filled in from settings."""
    operator = escape(settings.privacy_operator_name)
    updated = escape(settings.privacy_last_updated)
    retention = settings.webhook_log_retention_days
    log_retention = (
        f"Raw webhook deliveries are deleted after {retention} days."
        if retention > 0
        else "Raw webhook deliveries are kept until they are deleted by the operator."
    )
    days = settings.customer_summary_retention_days
    summary_retention = (
        f"It is deleted {days} days after your last message"
        if days > 0
        else "It is kept until it is deleted by the business or the operator"
    )
    llm_days = settings.llm_call_log_retention_days
    llm_retention = (
        f"for up to {llm_days} days" if llm_days > 0 else "until they are deleted by the operator"
    )
    email = settings.privacy_contact_email.strip()
    contact = (
        f'<p>Questions or requests: <a href="mailto:{escape(email, quote=True)}">'
        f"{escape(email)}</a>.</p>"
        if email
        else "<p>Questions or requests: contact the business you messaged on WhatsApp.</p>"
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Privacy policy · {operator}</title>
<style>{_STYLE}</style>
</head>
<body>
<main>
<h1>Privacy policy</h1>
<p class="updated">Last updated {updated}</p>

<p>{operator} provides an automated WhatsApp assistant that businesses use to answer their
customers' messages. This policy explains what we do with information when you message a
business that uses {operator} on WhatsApp.</p>

<h2>What we collect</h2>
<ul>
<li>Your WhatsApp phone number and the profile name you set in WhatsApp.</li>
<li>The messages you send and receive in that chat, including any photos, documents, audio or
other media.</li>
<li>Delivery information from WhatsApp, such as when a message was sent, delivered or read.</li>
</ul>
<p>We also keep a short summary of what you tell the business about yourself and your stay,
such as the name you give, the dates you mention, who is coming and any special requests, so
replies don't have to ask again. We also keep the details of the stay you are asking about
(your name, dates, who is coming, the rooms you chose and any special requests) so every
reply uses the latest ones. {summary_retention} (the stay details go with it), and you can ask
for both to be deleted at any time.</p>
<p>We do not ask for passwords, payment card numbers or other sensitive details. Please don't
send them in a chat.</p>

<h2>Why we use it</h2>
<ul>
<li>To receive your messages and reply to them, including automated answers drawn from the
business's own information.</li>
<li>To tell you which rooms are free for the dates you ask about. We read the business's own
availability calendar for this; nothing about you (your number, name or messages) is sent to
the booking system.</li>
<li>To let the business's staff read the conversation and reply themselves.</li>
<li>To keep the service secure and working, and to fix problems.</li>
</ul>
<p>We do not sell your information or use it for advertising.</p>

<h2>Who we share it with</h2>
<ul>
<li>The business you are messaging.</li>
<li>Meta, which runs WhatsApp and the WhatsApp Business Platform that carries the messages.</li>
<li>Service providers that host our systems or generate automated answers for us, who may only
use the information to provide that service.</li>
<li>Authorities, when the law requires it.</li>
</ul>

<h2>How long we keep it</h2>
<p>Conversations are kept while the business uses {operator}, so its staff can see earlier
messages, unless you or the business ask us to delete them sooner. {log_retention}</p>
<p>Messages and the customer summary sent to the AI model that writes automated answers are
kept {llm_retention} for quality checks and troubleshooting.</p>

<h2>Your choices and rights</h2>
<p>You can delete your stored chat yourself: send the message <strong>RESET CHAT</strong> (in
capitals) to the business. We then delete your messages, any photos or files you sent, the
summary, your stay details and your booking status, and reply to confirm; your next message
starts a new chat.
Raw webhook deliveries and the copies kept from the AI model are not deleted by this, and are
removed when their retention period above ends. The chat on your own phone is not changed.</p>
<p>You can stop messaging the business at any time. You can ask for a copy of your information,
or ask us to correct or delete it, and we will do so unless the law requires us to keep it.
Depending on where you live, you may also be able to complain to your data protection
authority.</p>

<h2>Security</h2>
<p>Information is sent over encrypted connections and stored on access-controlled systems.</p>

<h2>Changes</h2>
<p>We may update this policy. The date at the top shows when it last changed.</p>

<h2>Contact</h2>
{contact}
</main>
</body>
</html>
"""


@router.get("/privacy", response_class=HTMLResponse, include_in_schema=False)
async def privacy_policy(request: Request) -> HTMLResponse:
    """Serve the public privacy policy page."""
    return HTMLResponse(render_privacy_policy(request.app.state.settings))
