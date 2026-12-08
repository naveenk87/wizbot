"""Customer stages on the admin side: labels, stage prompt files and the summary seam (WIZ-39).

Purpose:
    A customer is an enquirer, a booked guest, a current occupant or a past guest. The stage is
    stored in services/api (customer_stages) and set on the Chats page; the answer service
    (answering.answer_question) picks a stage section for the prompt from
    ai/stages/<stage>.yaml. This module owns the stage keys and labels for the admin, loads
    and checks those files, and works out which details an enquirer hasn't given yet.

    Customer summary (WIZ-38): `customer` is a customer_summary.CustomerSummary (or a plain
    dict with its fields). missing_details() reads its fields by the names in enquirer.yaml's
    ask_for (stay, party, special_requests) with getattr or dict lookup; an empty stay or
    party is None on a CustomerSummary, so it counts as missing. Nothing here extracts
    details from messages.

How it is used:
    main.create_app calls check_stage_prompts() so a missing or broken file stops start-up.
    answering.build_messages calls stage_section(); routers/chats.py and routers/ask.py use
    STAGES and STAGE_LABELS for the select and the chips.

Contents:
    STAGES, DEFAULT_STAGE, STAGE_LABELS: the keys (journey order) and display labels.
    DATED_STAGES: the stages that keep confirmed stay dates.
    StagePromptError: a stage prompt file is missing, has no instructions or a bad entry.
    load_stage_prompt(stage), check_stage_prompts(): the per-stage prompt files.
    Few-shot examples (WIZ-45): a stage file may have an optional `examples:` list; each
    example has `turns`, each turn a `customer` message, an optional `still_to_ask` and the
    `reply`. answering.stage_section renders them in the system message (never as chat turns).
    normalise_stage(value): a stage key, enquirer for an unknown one, None for none.
    missing_details(customer, ask_for): ask_for labels the summary doesn't have yet.
    stage_label(stage): the label for a key, or the key itself.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger("wizbot_admin.stages")

STAGE_DIR = Path(__file__).parent / "ai" / "stages"
STAGES = ("enquirer", "booked", "staying", "past")
DEFAULT_STAGE = "enquirer"
# Stages whose confirmed check-in/check-out dates are kept (the Stage form clears them for
# enquirers). services/api moves booked and staying on by these dates.
DATED_STAGES = ("booked", "staying", "past")
# Display labels. services/api's app.models.customer_stage.STAGE_LABELS has the same text, and
# each ai/stages/<stage>.yaml repeats its label (check_stage_prompts keeps them in step).
# Renaming a stage is a change to these three places; the keys never change.
STAGE_LABELS = {
    "enquirer": "Enquirer",
    "booked": "Booked guest",
    "staying": "Current occupant",
    "past": "Past guest",
}


class StagePromptError(RuntimeError):
    """A stage has no prompt file, or its file has no instructions or a malformed entry."""


def _text(value: Any) -> str:
    return str(value).strip() if isinstance(value, (str, int, float)) else ""


def _load_examples(name: str, raw: Any) -> list[list[dict[str, str]]]:
    """The optional `examples:` list (WIZ-45) as a list of turn lists; [] when missing."""
    if raw is None:
        return []
    bad = StagePromptError(
        f"{name}: examples must be a list of {{turns: [{{customer, reply, still_to_ask?}}]}}"
    )
    if not isinstance(raw, list):
        raise bad
    examples = []
    for example in raw:
        turns = example.get("turns") if isinstance(example, Mapping) else None
        if not isinstance(turns, list) or not turns:
            raise bad
        out = []
        for turn in turns:
            if not isinstance(turn, Mapping):
                raise bad
            customer, reply = _text(turn.get("customer")), _text(turn.get("reply"))
            if not customer or not reply:
                raise bad
            out.append({"customer": customer, "still_to_ask": _text(turn.get("still_to_ask")),
                        "reply": reply})
        examples.append(out)
    return examples


@lru_cache(maxsize=len(STAGES))
def load_stage_prompt(stage: str) -> dict[str, Any]:
    """ai/stages/<stage>.yaml as {label, instructions, ask_for: [{field, label}, ...],
    examples: [[{customer, still_to_ask, reply}, ...], ...]}."""
    if stage not in STAGES:
        raise StagePromptError(f"unknown stage {stage!r}")
    path = STAGE_DIR / f"{stage}.yaml"
    if not path.is_file():
        raise StagePromptError(f"stage {stage!r} has no prompt file {path.name}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    instructions = str(data.get("instructions") or "").strip()
    if not instructions:
        raise StagePromptError(f"{path.name} has no instructions")
    ask_for = []
    for entry in data.get("ask_for") or []:
        if not isinstance(entry, Mapping) or not entry.get("field"):
            raise StagePromptError(f"{path.name}: each ask_for entry needs a field and label")
        ask_for.append({"field": str(entry["field"]), "label": str(entry.get("label") or entry["field"])})
    return {
        "label": str(data.get("label") or STAGE_LABELS[stage]),
        "instructions": instructions,
        "ask_for": ask_for,
        "examples": _load_examples(path.name, data.get("examples")),
    }


def check_stage_prompts() -> None:
    """Load every stage's prompt file; raise StagePromptError if one is missing or broken."""
    for stage in STAGES:
        prompt = load_stage_prompt(stage)
        if prompt["label"] != STAGE_LABELS[stage]:
            raise StagePromptError(
                f"{stage}.yaml label {prompt['label']!r} differs from STAGE_LABELS"
            )


def normalise_stage(value: str | None) -> str | None:
    """A known stage key; None or "" stays None (no stage); anything else is enquirer."""
    if value is None:
        return None
    key = str(value).strip().lower()
    if not key:
        return None
    if key not in STAGES:
        log.warning("unknown customer stage, answering as %s", DEFAULT_STAGE)
        return DEFAULT_STAGE
    return key


def stage_label(stage: str | None) -> str:
    """The display label for a stage key ("" for None, the key itself if unknown)."""
    if not stage:
        return ""
    return STAGE_LABELS.get(stage, stage)


def _field(customer: Any, name: str) -> Any:
    if isinstance(customer, Mapping):
        return customer.get(name)
    return getattr(customer, name, None)


def missing_details(customer: Any, ask_for: list[dict[str, str]]) -> list[str]:
    """The labels of ask_for fields the customer summary has no value for, in ask_for order.

    None means there is no summary, so nothing is known to be missing: returns [].
    """
    if customer is None:
        return []
    out = []
    for entry in ask_for:
        value = _field(customer, entry["field"])
        if value is None or value == "" or value == [] or value == {}:
            out.append(entry["label"])
    return out
