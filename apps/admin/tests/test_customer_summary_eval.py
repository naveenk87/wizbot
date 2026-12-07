"""Prompt-level evals for the customer summary prompt against a real model (WIZ-44).

Purpose:
    The unit tests in test_customer_summary.py use a fake model, so they check the code around
    the prompt, not the prompt's wording. These evals send the WIZ-44 cases to the configured
    "summarise" model (get_llm("summarise"), the same registry settings as the app: Ollama by
    default, or MODEL_LLM_SUMMARISE=anthropic:... with ANTHROPIC_API_KEY) and check the
    result: greetings only and an answered parking question leave the summary blank, the
    anniversary message gives party, stay and other facts only, and recap items in a previous
    summary are removed. Use them after changing ai/customer_summary_prompt.yaml.

How it is used:
    Skipped unless SUMMARY_EVAL=1, so CI (no model) never runs them. Locally, with Ollama or a
    Claude key: `SUMMARY_EVAL=1 pytest -m llm_eval tests/test_customer_summary_eval.py -v`.
    Real models vary, so a failure means "look at the reply", which the assertion prints.

Contents:
    summariser(): the configured model. TestSummaryPromptEval: the cases.
"""

from __future__ import annotations

import os

import pytest
from wizbot_admin import customer_summary as cs
from wizbot_admin.config import Settings
from wizbot_admin.prompting import ChatTurn

from tests.test_customer_summary import ANNIVERSARY_CHAT, GREETINGS_CHAT, PARKING_CHAT

pytestmark = [
    pytest.mark.llm_eval,
    pytest.mark.skipif(os.environ.get("SUMMARY_EVAL") != "1", reason="SUMMARY_EVAL=1 not set"),
]


@pytest.fixture(scope="module")
def summariser():
    """The "summarise" model from the environment's model settings."""
    from wizbot_admin.ai.registry import load_registry

    registry = load_registry(Settings.from_env())
    yield registry.llm("summarise")
    registry.close()


def run(llm, turns, previous=None) -> cs.CustomerSummary:
    """One summariser run that must succeed; returns the new summary."""
    timeout = float(os.environ.get("SUMMARY_EVAL_TIMEOUT", "120"))
    outcome = cs.run_summariser(previous, turns, llm=llm, timeout=timeout)
    assert outcome.status == "updated", outcome.detail
    return outcome.summary


class TestSummaryPromptEval:
    """The WIZ-44 cases against the configured model."""

    def test_greetings_only_is_blank(self, summariser):
        s = run(summariser, GREETINGS_CHAT)
        assert s.is_blank(), s.data()

    def test_parking_question_records_nothing(self, summariser):
        s = run(summariser, PARKING_CHAT)
        assert s.is_blank(), s.data()

    def test_anniversary_message(self, summariser):
        s = run(summariser, ANNIVERSARY_CHAT)
        data = s.data()
        assert s.party and (s.party.adults, s.party.children) == (2, 1), data
        assert s.stay and "12 March" in (s.stay.check_in or ""), data
        facts = " ".join(s.other_details + s.special_requests).lower()
        assert "car" in facts and "anniversary" in facts, data
        assert not any(cs.is_recap(i) for i in s.other_details + s.special_requests), data
        assert s.name is None and s.address is None and s.travelling_from is None, data

    def test_recap_items_are_removed_on_refresh(self, summariser):
        previous = cs.CustomerSummary(
            name="Priya",
            other_details=["likes the look of the pool photos", "anniversary trip",
                           "wanted wifi details"],
        )
        s = run(summariser, [ChatTurn("customer", "Thanks, that's all for now")], previous)
        assert s.name == "Priya", s.data()
        assert "anniversary trip" in s.other_details, s.data()
        assert not any("wifi" in i.lower() for i in s.other_details), s.data()

    def test_customer_turns_into_noun_phrases(self, summariser):
        turns = [ChatTurn("customer", "Do you have rooms free next week? We need 2 bedrooms "
                                      "for a long weekend, we're coming from Leeds")]
        s = run(summariser, turns)
        assert s.looking_for and not cs.is_recap(s.looking_for), s.data()
        assert "?" not in s.looking_for, s.data()
        assert s.travelling_from and "leeds" in s.travelling_from.lower(), s.data()
