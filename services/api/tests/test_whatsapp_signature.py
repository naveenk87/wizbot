"""Unit tests for app.services.whatsapp_signature.

Purpose:
    Checks webhook signatures are made in Meta's format and only validate for the right body,
    secret and header.

How it is used:
    Run with `make test`. No fixtures needed.

Contents:
    Signatures look like "sha256=<64 hex chars>" and validate for the body they were made for.
    A changed body, another secret, a missing header or a missing "sha256=" prefix is rejected,
    and an empty app secret never validates.
"""

from app.services.whatsapp_signature import compute_signature, is_valid_signature

BODY = b'{"object":"whatsapp_business_account"}'


def test_signature_matches_meta_format():
    signature = compute_signature(BODY, "secret")
    assert signature.startswith("sha256=")
    assert len(signature) == len("sha256=") + 64


def test_valid_signature_is_accepted():
    assert is_valid_signature(BODY, compute_signature(BODY, "secret"), "secret")


def test_tampered_body_wrong_secret_and_missing_header_are_rejected():
    signature = compute_signature(BODY, "secret")
    assert not is_valid_signature(BODY + b" ", signature, "secret")
    assert not is_valid_signature(BODY, signature, "other-secret")
    assert not is_valid_signature(BODY, None, "secret")
    assert not is_valid_signature(BODY, signature.removeprefix("sha256="), "secret")


def test_empty_app_secret_never_validates():
    assert not is_valid_signature(BODY, compute_signature(BODY, ""), "")
