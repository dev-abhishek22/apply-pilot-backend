"""Sanitize application-form answers before durable local storage."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any


_SENSITIVE_FIELD_TYPES = {
    "password",
    "hidden",
    "one-time-code",
    "otp",
    "secret",
}
_SENSITIVE_QUESTION = re.compile(
    r"(?:"
    r"\bpassword\b|\bpasscode\b|\bpass\s*phrase\b|"
    r"\botp\b|\bone[ -]?time(?:\s+password|\s+code)?\b|"
    r"\b(?:mfa|2fa)\b|\bauthentication\s+code\b|"
    r"\bverification\s+code\b|\bsecurity\s+(?:code|answer|question)\b|"
    r"\bcaptcha\b|"
    r"\b(?:cvv|cvc)\b|\b(?:credit|debit)\s+card\s+number\b|"
    r"\bbank\s+account(?:\s+number)?\b|\brouting\s+number\b|\bupi\s+pin\b|"
    r"\b(?:social\s+security|ssn)\b|\b(?:aadhaar|aadhar)\s+number\b|"
    r"\bpassport\s+number\b|\bpan\s+(?:card\s+)?number\b|"
    r"\b(?:national|tax)\s+id(?:entification)?(?:\s+number)?\b|"
    r"\bmother(?:'s|s)?\s+maiden\s+name\b"
    r")",
    re.IGNORECASE,
)
_DYNAMIC_SUFFIX = re.compile(
    r"\s+(?:enter\s+your\s+answer\s+)?\d+\s+characters?\s+left\s*$",
    re.IGNORECASE,
)
_CONTEXTUAL_QUESTION = re.compile(
    r"(?:"
    # A "why" answer is almost always tied to the current employer or role,
    # including short prompts such as "Why Acme?" where the company name is
    # not knowable in advance.
    r"\bwhy\b|"
    r"\b(?:attract(?:ed|s|ing)?|appeal(?:ed|s|ing)?)\b|"
    r"\b(?:interest(?:ed|s)?|excit(?:e|ed|es|ing)|motivat(?:e|ed|es|ing|ion))\b.*\b(?:about|in|to|for)\b|"
    r"\b(?:tell|explain|describe)\b.*\bwhy\b.*\b(?:join|apply|company|role|position|job|here|us)\b|"
    r"\bwhy\s+should\s+we\s+hire\s+you\b|"
    r"\b(?:good|great|ideal|best|right)\s+(?:a\s+)?(?:fit|candidate)\b|"
    r"\bhow\s+(?:would|will|can|could)\s+you\b.*\b(?:contribute|add\s+value|bring\s+value)\b|"
    r"\bwhat\b.*\b(?:bring|add|contribute)\b.*\b(?:value|team|company|role|position|job|opportunity)\b|"
    r"\bwhat\s+do\s+you\s+know\s+about\b|"
    r"\b(?:align|resonate)\b.*\b(?:values|mission|culture)\b|"
    r"\b(?:our|company)\s+(?:values|mission|culture|purpose)\b|"
    r"\b(?:this|the)\s+(?:company|employer|organization|team|role|position|job|opportunity)\b|"
    r"\b(?:worked|employed|applied|interviewed)\s+(?:at|for|with|to)\b.*\bbefore\b|"
    r"\bmotivation\s+(?:for|to)\s+(?:apply|join)\b|"
    r"\bcover\s+(?:letter|note)\b|"
    r"\bmessage\s+to\s+(?:the\s+)?hiring\s+(?:manager|team)\b"
    r")",
    re.IGNORECASE,
)

# Reviewed answers are reused only for clearly factual/profile questions. This
# deliberately prefers an occasional manual review over pasting a polished but
# employer-specific answer into the wrong application.
_REUSABLE_FACTUAL_QUESTION = re.compile(
    r"(?:"
    r"\b(?:full\s+)?name\b|\b(?:email|e-mail|phone|mobile)\b|"
    r"\b(?:address|city|state|country|location|postal\s+code|pin\s*code)\b|"
    r"\b(?:date\s+of\s+birth|dob|age|pronouns?|gender)\b|"
    r"\b(?:current\s+)?(?:job\s+)?title\b|\bcurrent\s+(?:company|employer)\b|"
    r"\b(?:years?|months?)\b.*\bexperience\b|\bexperience\b|"
    r"\b(?:skills?|technolog(?:y|ies)|tech\s*stack|programming\s+languages?|frameworks?|proficien(?:t|cy)|expertise)\b|"
    r"\b(?:education|degree|college|university|school|major|graduat(?:e|ed|ion)|gpa|cgpa|percentage|certifications?)\b|"
    r"\b(?:notice\s+period|availability|available\s+(?:from|to|on)|start\s+date|join(?:ing)?\s+date|last\s+working\s+day)\b|"
    r"\b(?:salary|compensation|ctc|pay|package)\b|"
    r"\b(?:work\s+authori[sz]ation|authori[sz]ed\s+to\s+work|visa|sponsorship|citizenship|permanent\s+resident)\b|"
    r"\b(?:relocat(?:e|ion)|remote|hybrid|on[- ]?site|travel|shifts?)\b|"
    r"\b(?:portfolio|github|gitlab|linkedin|website)\b|"
    r"\b(?:security\s+clearance|background\s+check)\b"
    r")",
    re.IGNORECASE,
)


def clean_form_text(value: Any, *, limit: int) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    return " ".join(text.split())[:limit]


def normalize_form_question(value: Any) -> str:
    question = clean_form_text(value, limit=2_000)
    question = _DYNAMIC_SUFFIX.sub("", question)
    question = re.sub(r"\s*\*+\s*$", "", question)
    return question.casefold()[:512]


def is_sensitive_form_question(question: Any, field_type: Any = None) -> bool:
    kind = clean_form_text(field_type, limit=32).casefold()
    if kind in _SENSITIVE_FIELD_TYPES:
        return True
    return bool(_SENSITIVE_QUESTION.search(str(question or "")))


def is_reusable_form_question(question: Any) -> bool:
    """Return true only for clearly factual, employer-independent answers."""
    normalized = normalize_form_question(question)
    return bool(
        normalized
        and not _CONTEXTUAL_QUESTION.search(normalized)
        and _REUSABLE_FACTUAL_QUESTION.search(normalized)
    )


def _confidence(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if Decimal("0") <= parsed <= Decimal("1") else None


def prepare_form_answer_records(
    qa_log: Any,
) -> list[dict[str, Any]]:
    """Return safe, bounded answer records; secret-like fields are omitted.

    The browser workers currently emit mappings containing ``question``,
    ``answer`` and ``type``. Newer answer engines may additionally provide
    ``answer_source``/``source`` and ``confidence``; those values are retained
    when present so the history is useful for later supervised improvements.
    """
    if not isinstance(qa_log, Iterable) or isinstance(qa_log, (str, bytes, Mapping)):
        return []

    records: list[dict[str, Any]] = []
    seen: set[tuple[str, str | None, str, str]] = set()
    for raw in qa_log:
        if not isinstance(raw, Mapping):
            continue
        question = clean_form_text(raw.get("question"), limit=2_000)
        answer_text = clean_form_text(raw.get("answer"), limit=10_000)
        answer = answer_text or None
        field_type = clean_form_text(
            raw.get("field_type") or raw.get("type") or "unknown",
            limit=32,
        ).casefold()
        if (
            not question or is_sensitive_form_question(question, field_type)
        ):
            continue
        normalized = normalize_form_question(question)
        if not normalized:
            continue
        requested_status = clean_form_text(
            raw.get("answer_status") or raw.get("status"), limit=32
        ).casefold()
        answer_status = (
            requested_status
            if requested_status in {"answered", "unanswered"}
            else "answered" if answer is not None else "unanswered"
        )
        source = clean_form_text(
            raw.get("answer_source")
            or raw.get("source")
            or ("automation" if answer_status == "answered" else "unresolved"),
            limit=64,
        ).casefold()
        identity = (normalized, answer, field_type or "unknown", answer_status)
        if identity in seen:
            continue
        seen.add(identity)
        records.append(
            {
                "sequence_number": len(records) + 1,
                "question": question,
                "normalized_question": normalized,
                "answer": answer,
                "answer_status": answer_status,
                "field_type": field_type or "unknown",
                "answer_source": source or "automation",
                "confidence": _confidence(raw.get("confidence")),
            }
        )
    return records


def build_reviewed_form_answer_rules(rows: Iterable[Any]) -> dict[str, str]:
    """Build one canonical answer per normalized question.

    ``rows`` must be ordered newest-first. Every occurrence remains in the
    audit table, while only explicitly approved or corrected answers are
    eligible to influence a future application. The first eligible row wins,
    so repeated questions do not overweight training or override a newer
    correction with an older answer.
    """
    rules: dict[str, str] = {}
    for row in rows:
        status = clean_form_text(
            getattr(row, "review_status", ""), limit=32
        ).casefold()
        if status not in {"approved", "corrected"}:
            continue
        question = clean_form_text(
            getattr(row, "normalized_question", "")
            or normalize_form_question(getattr(row, "question", "")),
            limit=512,
        )
        if not question or question in rules:
            continue
        if not is_reusable_form_question(question):
            continue
        raw_answer = (
            getattr(row, "corrected_answer", None)
            if status == "corrected"
            else getattr(row, "answer", None)
        )
        answer = clean_form_text(raw_answer, limit=10_000)
        if answer:
            rules[question] = answer
    return rules
