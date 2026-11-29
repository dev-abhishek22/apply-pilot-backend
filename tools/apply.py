"""
apply_job   — automate a single application via Playwright.
bulk_apply  — iterate over a job list with delays, skip duplicates.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from functools import wraps
import inspect
import logging
import os
import random
import re
import unicodedata
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlparse

from playwright.async_api import Page, async_playwright

from pathlib import Path

from config import APP_DIR, AppConfig, get_user_agent, load_config
from tools.session import load_cookies, save_cookies_from_context
from tools.tracker import (
    count_recent_applications_for_company,
    is_already_applied,
    mark_saved_job_by_url,
    record_application,
)

BROWSER_PROFILES_DIR = APP_DIR / "browser-profiles"

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Smart form auto-filler
# ---------------------------------------------------------------------------

_SENSITIVE_FORM_QUESTION = re.compile(
    r"\b(?:password|passcode|otp|captcha|security\s*answer|"
    r"security\s*question|secret|pin|cvv|card\s*number|bank\s*account|"
    r"aadhaar|aadhar|pan\s*(?:number|card)|passport\s*number|"
    r"social\s*security|ssn)\b|(?:verification|authentication)[-_\s]*code|"
    r"one[-_\s]*time[-_\s]*(?:password|code)",
    re.IGNORECASE,
)
_FORM_QUESTION_DYNAMIC_SUFFIX = re.compile(
    r"\s+(?:enter\s+your\s+answer\s+)?\d+\s+characters?\s+left\s*$",
    re.IGNORECASE,
)


def _normalize_form_question_key(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = " ".join(text.split())
    text = _FORM_QUESTION_DYNAMIC_SUFFIX.sub("", text)
    text = re.sub(r"\s*\*+\s*$", "", text)
    return text.casefold()[:512]


def _reviewed_form_answer(cfg: AppConfig, question: Any) -> str | None:
    rules = (cfg.autofill or {}).get("_reviewed_form_answers") or {}
    if not isinstance(rules, dict):
        return None
    key = _normalize_form_question_key(question)
    value = rules.get(key)
    if value is None:
        return None
    answer = str(value).strip()
    return answer or None


_SAFE_OPTION_ANSWER_ALIASES = {
    "yes": "yes",
    "true": "yes",
    "no": "no",
    "false": "no",
    "not applicable": "not_applicable",
    "n/a": "not_applicable",
    "na": "not_applicable",
}


def _normalize_option_answer(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    return " ".join(text.split()).casefold()


def _option_answers_match(candidate: Any, answer: Any) -> bool:
    """Match a reviewed categorical answer without fuzzy coercion.

    Substring matching is unsafe for categorical fields: for example, ``No``
    must never select ``Not applicable``.  Accept only a normalized exact
    match or an explicitly listed semantic alias such as No/False.
    """
    candidate_key = _normalize_option_answer(candidate)
    answer_key = _normalize_option_answer(answer)
    if not candidate_key or not answer_key:
        return False
    if candidate_key == answer_key:
        return True
    candidate_alias = _SAFE_OPTION_ANSWER_ALIASES.get(candidate_key)
    answer_alias = _SAFE_OPTION_ANSWER_ALIASES.get(answer_key)
    return bool(candidate_alias and candidate_alias == answer_alias)


def _option_matching_answer(options: list[Any], answer: Any) -> str | None:
    target = _normalize_option_answer(answer)
    if not target:
        return None
    placeholders = {
        "select",
        "select option",
        "select an option",
        "choose",
        "choose option",
        "choose an option",
        "please select",
        "-",
    }
    labels = [
        label
        for option in options
        if (label := " ".join(str(option or "").split()))
        and label.casefold() not in placeholders
    ]
    return next(
        (label for label in labels if _option_answers_match(label, target)),
        None,
    )


def _append_qa_log(
    qa_log: list[dict[str, Any]],
    *,
    question: Any,
    answer: Any,
    field_type: str,
    source: str,
    answer_status: str | None = None,
    confidence: Any = None,
) -> None:
    """Append one deduplicated, persistence-safe form answer.

    Authentication and identity-verification secrets are never retained in
    memory as answer history.  Their question is useful for diagnosing why a
    form stopped, so keep a redacted marker instead of the submitted value.
    """
    clean_question = re.sub(r"\s+", " ", str(question or "")).strip()
    clean_question = clean_question[:500] or "Unlabelled form field"
    clean_field_type = str(field_type or "text")[:32]
    sensitive = bool(_SENSITIVE_FORM_QUESTION.search(clean_question)) or (
        clean_field_type.casefold()
        in {"password", "hidden", "one-time-code", "otp", "secret"}
    )
    clean_answer = None if answer is None or sensitive else str(answer).strip()
    requested_status = str(answer_status or "").strip().casefold()
    status = (
        "redacted"
        if sensitive
        else requested_status
        if requested_status in {"answered", "unanswered"}
        else "answered"
        if clean_answer
        else "unanswered"
    )
    entry = {
        "question": clean_question,
        "answer": clean_answer,
        "type": clean_field_type,
        "source": str(source or "profile_rule")[:64],
        "status": status,
    }
    if confidence not in (None, ""):
        entry["confidence"] = confidence
    identity = (
        clean_question.casefold(),
        clean_answer,
        entry["type"],
        status,
    )
    if any(
        (
            str(existing.get("question") or "").strip().casefold(),
            existing.get("answer"),
            str(existing.get("type") or "text")[:32],
            str(existing.get("status") or ("answered" if existing.get("answer") else "unanswered")),
        )
        == identity
        for existing in qa_log
    ):
        return
    qa_log.append(entry)


def _finalize_apply_result(result: dict[str, Any]) -> dict[str, Any]:
    """Normalize the form audit contract and enforce secret redaction."""
    finalized = dict(result)
    normalized: list[dict[str, Any]] = []
    for raw in finalized.get("qa_log") or []:
        if not isinstance(raw, dict):
            continue
        _append_qa_log(
            normalized,
            question=raw.get("question"),
            answer=raw.get("answer"),
            field_type=str(raw.get("field_type") or raw.get("type") or "text"),
            source=str(
                raw.get("answer_source") or raw.get("source") or "profile_rule"
            ),
            answer_status=str(
                raw.get("answer_status") or raw.get("status") or ""
            ),
            confidence=raw.get("confidence"),
        )
    finalized["qa_log"] = normalized

    unanswered = [
        re.sub(r"\s+", " ", str(question)).strip()[:500]
        for question in (finalized.get("unanswered_questions") or [])
        if str(question or "").strip()
    ]
    unanswered.extend(
        str(entry["question"])
        for entry in normalized
        if entry.get("answer") is None and entry.get("status") == "unanswered"
    )
    unanswered = list(dict.fromkeys(unanswered))
    if unanswered or "unanswered_questions" in finalized:
        finalized["unanswered_questions"] = unanswered
    return finalized


def _audited_applyer(func):
    """Ensure every platform result exposes a safe, structured QA log."""
    @wraps(func)
    async def wrapped(page: Page, cfg: AppConfig, cover_note: str) -> dict[str, Any]:
        return _finalize_apply_result(await func(page, cfg, cover_note))

    return wrapped


async def _autofill_fields(
    page: Page,
    cfg: AppConfig,
    qa_log: list[dict[str, Any]] | None = None,
) -> int:
    """
    Scan all visible input/select/textarea fields on the page and fill them
    using the autofill config via JavaScript for reliability.
    Returns the number of fields filled.
    """
    af = cfg.autofill
    if not af:
        return 0

    # Build the full answer map to pass into JS
    answers: dict[str, str] = {
        "name": cfg.name,
        "email": cfg.email,
        "phone": cfg.phone,
        "current title": af.get("current_title", ""),
        "job title": af.get("current_title", ""),
        "designation": af.get("current_title", ""),
        "current company": af.get("current_company", ""),
        "current employer": af.get("current_company", ""),
        "employment status": af.get("current_status", ""),
        "gender": af.get("gender", ""),
        "date_of_birth": af.get("date_of_birth", ""),
        "dob": af.get("date_of_birth", ""),
        "notice_period": af.get("notice_period", ""),
        "notice period": af.get("notice_period", ""),
        "current_ctc": af.get("current_ctc", ""),
        "current ctc": af.get("current_ctc", ""),
        "current salary": af.get("current_ctc", ""),
        "expected_ctc": af.get("expected_ctc", ""),
        "expected ctc": af.get("expected_ctc", ""),
        "expected salary": af.get("expected_ctc", ""),
        "total_experience": af.get("total_experience", ""),
        "total experience": af.get("total_experience", ""),
        "overall experience": af.get("total_experience", ""),
        "current location": cfg.location,
        "preferred location": af.get("preferred_locations", [""])[0] if af.get("preferred_locations") else cfg.location,
        "location": cfg.location,
        "city": cfg.location,
        "highest qualification": af.get("highest_qualification", ""),
        "degree": af.get("highest_qualification", ""),
        "college": af.get("college", ""),
        "university": af.get("college", ""),
        "graduation year": af.get("graduation_year", ""),
        "passing year": af.get("graduation_year", ""),
        "cgpa": af.get("cgpa", ""),
        "work authorization": af.get("work_authorized_india", ""),
        "visa sponsorship": af.get("requires_sponsorship", ""),
        "relocate": af.get("willing_to_relocate", ""),
        "age": _age_from_autofill(af),
    }
    # Add experience keywords
    for k, v in af.get("experience", {}).items():
        answers[k.lower()] = v

    pref_locs = af.get("preferred_locations", [])

    # ---- Use JavaScript to find and fill all visible fields ----
    result = await page.evaluate(r'''(config) => {
        const answers = config.answers;
        const prefLocs = config.prefLocs;
        const expMap = config.expMap || {};
        const totalExperience = Number.parseFloat(config.totalExperience);
        const reviewedAnswers = config.reviewedAnswers || {};
        const optionAliases = config.optionAliases || {};
        let filled = 0;
        const qa = [];

        function getContext(el) {
            const ph = (el.placeholder || "").toLowerCase();
            const nm = (el.name || "").toLowerCase();
            const ar = (el.getAttribute("aria-label") || "").toLowerCase();
            const id = el.id || "";
            let lbl = "";
            if (id) {
                const labelEl = document.querySelector('label[for="' + id + '"]');
                if (labelEl) lbl = labelEl.textContent.toLowerCase();
            }
            // Also check parent/sibling text
            const parent = el.closest("div, li, td, span, label");
            const parentText = parent ? parent.textContent.toLowerCase().substring(0, 200) : "";
            return (ph + " " + nm + " " + ar + " " + lbl + " " + parentText).toLowerCase();
        }

        function isVisible(el) {
            return el.offsetParent !== null || el.offsetWidth > 0 || el.offsetHeight > 0;
        }

        function triggerChange(el) {
            el.dispatchEvent(new Event("input", {bubbles: true}));
            el.dispatchEvent(new Event("change", {bubbles: true}));
        }

        function setNativeValue(el, value) {
            const prototype = el.tagName === "TEXTAREA"
                ? window.HTMLTextAreaElement.prototype
                : window.HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(
                prototype, "value"
            )?.set;
            if (setter) setter.call(el, value);
            else el.value = value;
        }

        function questionFor(el, fallback = "") {
            const clean = value => String(value || "").replace(/\s+/g, " ").trim();
            const aria = clean(el.getAttribute("aria-label"));
            if (aria) return aria.slice(0, 500);
            if (el.id) {
                const label = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
                const text = clean(label?.textContent);
                if (text) return text.slice(0, 500);
            }
            const wrappingLabel = el.closest("label");
            const wrapped = clean(wrappingLabel?.textContent);
            if (wrapped) return wrapped.slice(0, 500);
            const placeholder = clean(el.placeholder);
            if (placeholder) return placeholder.slice(0, 500);
            const name = clean(el.name);
            if (name) return name.slice(0, 500);
            const parent = el.closest("div, li, td, fieldset");
            const parentText = clean(parent?.textContent);
            return (parentText || clean(fallback) || "Unlabelled form field").slice(0, 500);
        }

        function normalizeQuestion(value) {
            return String(value || "")
                .normalize("NFKC")
                .replace(/\s+/g, " ")
                .trim()
                .replace(/\s+(?:enter\s+your\s+answer\s+)?\d+\s+characters?\s+left\s*$/i, "")
                .replace(/\s*\*+\s*$/, "")
                .toLowerCase()
                .slice(0, 512);
        }

        function normalizeOptionAnswer(value) {
            return String(value || "")
                .normalize("NFKC")
                .replace(/\s+/g, " ")
                .trim()
                .toLowerCase();
        }

        function optionAnswersMatch(candidate, answer) {
            const candidateKey = normalizeOptionAnswer(candidate);
            const answerKey = normalizeOptionAnswer(answer);
            if (!candidateKey || !answerKey) return false;
            if (candidateKey === answerKey) return true;
            const candidateAlias = optionAliases[candidateKey];
            const answerAlias = optionAliases[answerKey];
            return Boolean(candidateAlias && candidateAlias === answerAlias);
        }

        function reviewedAnswerFor(el, explicitQuestion = "", fallback = "") {
            const key = normalizeQuestion(
                explicitQuestion || questionFor(el, fallback)
            );
            if (!Object.prototype.hasOwnProperty.call(reviewedAnswers, key)) {
                return null;
            }
            const value = String(reviewedAnswers[key] ?? "").trim();
            return value || null;
        }

        function isSensitiveField(el, question = "") {
            const secretHint = [el?.type, el?.autocomplete, el?.name, el?.id]
                .map(value => String(value || ""))
                .join(" ");
            return /\b(password|passcode|otp|captcha|security\s*answer|security\s*question|secret|pin|cvv|card\s*number|bank\s*account|aadhaar|aadhar|pan\s*(number|card)|passport\s*number|social\s*security|ssn)\b|(?:verification|authentication)[-_\s]*code|one[-_\s]*time[-_\s]*(password|code)/i.test(
                question + " " + secretHint
            );
        }

        function recordAnswer(el, answer, type, source, fallback = "", explicitQuestion = "") {
            const question = String(explicitQuestion || questionFor(el, fallback))
                .replace(/\s+/g, " ").trim().slice(0, 500) || "Unlabelled form field";
            if (isSensitiveField(el, question)) return;
            qa.push({
                question,
                answer: String(answer ?? ""),
                type,
                source,
                status: String(answer ?? "").trim() ? "answered" : "unanswered",
            });
        }

        function experienceTarget(ctx) {
            for (const [skill, years] of Object.entries(expMap)) {
                if (ctx.includes(skill.toLowerCase())) {
                    const parsed = Number.parseFloat(years);
                    return Number.isFinite(parsed) ? parsed : null;
                }
            }
            const named =
                ctx.match(/\b(?:years?|yrs?)\s+of\s+([a-z0-9 .+#/&-]{2,40}?)\s+(?:experience|exp)\b/) ||
                ctx.match(/\b(?:experience|exp)(?:\s+do\s+you\s+have)?\s+(?:with|in|using|on|as an?)\s+([a-z0-9 .+#/&-]{2,40})/);
            if (named) return 0;
            return Number.isFinite(totalExperience) ? totalExperience : null;
        }

        function pickNumericOption(options, target) {
            const parsed = [];
            for (const option of options) {
                const nums = (option.text.match(/\d+(?:\.\d+)?/g) || []).map(Number);
                if (!nums.length) continue;
                const lo = nums[0];
                let hi = nums.length > 1 ? nums[1] : nums[0];
                if (option.text.includes("+") && nums.length === 1) hi = Infinity;
                parsed.push({option, lo, hi});
            }
            const containing = parsed.filter(item => item.lo <= target && target <= item.hi);
            if (containing.length) {
                containing.sort((a, b) => (a.hi - a.lo) - (b.hi - b.lo));
                return containing[0].option;
            }
            let best = null;
            let bestDistance = Infinity;
            for (const item of parsed) {
                const midpoint = (item.lo + Math.min(item.hi, item.lo + 20)) / 2;
                const distance = Math.abs(midpoint - target);
                if (distance < bestDistance) {
                    bestDistance = distance;
                    best = item.option;
                }
            }
            return best;
        }

        // --- Text/number/tel inputs and textareas ---
        const inputs = document.querySelectorAll(
            'input[type="text"], input[type="number"], input[type="tel"], input[type="email"], ' +
            'input:not([type]), textarea'
        );
        for (const inp of inputs) {
            if (!isVisible(inp)) continue;
            // Skip search bars
            if (inp.placeholder && /search|keyword/i.test(inp.placeholder)) continue;

            const ctx = getContext(inp);
            if (isSensitiveField(inp, ctx)) continue;
            const reviewedAnswer = reviewedAnswerFor(inp, "", ctx);
            if (reviewedAnswer !== null) {
                if (String(inp.value || "").trim() !== reviewedAnswer) {
                    setNativeValue(inp, reviewedAnswer);
                    triggerChange(inp);
                    filled++;
                }
                recordAnswer(
                    inp,
                    reviewedAnswer,
                    inp.tagName === "TEXTAREA" ? "textarea" : (inp.type || "text"),
                    "reviewed_answer",
                    ctx,
                );
                continue;
            }
            if (inp.value && inp.value.trim()) continue;
            let matched = false;

            if (/experience|\bexp\b|years?/.test(ctx)) {
                const experience = experienceTarget(ctx);
                if (experience !== null) {
                    const value = String(experience);
                    setNativeValue(inp, value);
                    triggerChange(inp);
                    filled++;
                    recordAnswer(inp, value, inp.tagName === "TEXTAREA" ? "textarea" : "text", "experience_rule", ctx);
                    continue;
                }
            }

            // Try each answer key against the context
            for (const [key, val] of Object.entries(answers)) {
                if (!val) continue;
                const parts = key.split(/\s+/);
                if (parts.every(p => ctx.includes(p))) {
                    // Extra guard: don't fill "company name" with person name
                    if (key === "name" && (ctx.includes("company") || ctx.includes("job"))) continue;
                    setNativeValue(inp, val);
                    triggerChange(inp);
                    filled++;
                    matched = true;
                    recordAnswer(inp, val, inp.tagName === "TEXTAREA" ? "textarea" : "text", "profile_rule", ctx);
                    break;
                }
            }
        }

        // --- Select dropdowns ---
        const selects = document.querySelectorAll("select");
        for (const sel of selects) {
            if (!isVisible(sel)) continue;
            const ctx = getContext(sel);
            const options = Array.from(sel.options).map(o => ({
                text: o.textContent.toLowerCase().trim(),
                label: o.textContent.trim(),
                value: o.value
            }));

            let chosen = null;
            let chosenSource = "profile_rule";
            const reviewedAnswer = reviewedAnswerFor(sel, "", ctx);
            if (reviewedAnswer !== null) {
                const eligible = options.filter(option =>
                    option.text
                    && !/^(?:select|choose|please select)(?:\s+(?:an?\s+)?option)?$/.test(option.text)
                    && option.text !== "-"
                );
                chosen = eligible.find(option =>
                    optionAnswersMatch(option.text, reviewedAnswer)
                );
                if (chosen) {
                    chosenSource = "reviewed_answer";
                } else {
                    sel.selectedIndex = -1;
                    triggerChange(sel);
                    recordAnswer(
                        sel,
                        null,
                        "select",
                        "reviewed_answer_incompatible",
                        ctx,
                    );
                    continue;
                }
            }

            if (!chosen && ctx.includes("gender")) {
                const target = (answers.gender || "").toLowerCase();
                if (target) chosen = options.find(o => o.text.includes(target));
            } else if (!chosen && (ctx.includes("location") || ctx.includes("city") || ctx.includes("preferred"))) {
                for (const pref of prefLocs) {
                    chosen = options.find(o => o.text.includes(pref.toLowerCase()));
                    if (chosen) break;
                }
            } else if (!chosen && ctx.includes("notice")) {
                const target = (answers.notice_period || "").toLowerCase();
                if (target) chosen = options.find(o => o.text.includes(target));
            } else if (!chosen && (ctx.includes("experience") || ctx.includes("exp"))) {
                const target = experienceTarget(ctx);
                if (target !== null) chosen = pickNumericOption(options, target);
            }

            if (chosen) {
                sel.value = chosen.value;
                triggerChange(sel);
                filled++;
                recordAnswer(
                    sel,
                    chosen.label || chosen.text,
                    "select",
                    chosenSource,
                    ctx,
                );
            }
        }

        // --- Radio buttons ---
        const radios = document.querySelectorAll('input[type="radio"]');
        const radioGroups = {};
        for (const r of radios) {
            if (!isVisible(r)) continue;
            const name = r.name || "";
            if (!radioGroups[name]) radioGroups[name] = [];
            const label = (r.closest("label") || r.parentElement);
            const labelText = label ? label.textContent.toLowerCase().trim() : "";
            radioGroups[name].push({el: r, value: (r.value || "").toLowerCase(), label: labelText});
        }
        for (const [name, group] of Object.entries(radioGroups)) {
            const ctx = name.toLowerCase();
            const first = group[0]?.el;
            const fieldset = first?.closest("fieldset");
            const legend = fieldset?.querySelector("legend")?.textContent?.trim();
            const radioContainer = first?.closest('[role="radiogroup"]');
            const radioQuestion = legend
                || radioContainer?.getAttribute("aria-label")
                || name
                || questionFor(first, ctx);
            const reviewedAnswer = reviewedAnswerFor(first, radioQuestion, ctx);
            let target = reviewedAnswer?.toLowerCase() || null;
            let answerSource = reviewedAnswer ? "reviewed_answer" : "profile_rule";
            if (reviewedAnswer) {
                const reviewable = group.filter(
                    option => option.value || option.label
                );
                const reviewedMatch = reviewable.find(option =>
                    optionAnswersMatch(
                        option.label || option.value,
                        reviewedAnswer,
                    )
                );
                if (!reviewedMatch) {
                    for (const option of group) option.el.checked = false;
                    recordAnswer(
                        first,
                        null,
                        "radio",
                        "reviewed_answer_incompatible",
                        "",
                        radioQuestion,
                    );
                    continue;
                }
                reviewedMatch.el.checked = true;
                reviewedMatch.el.dispatchEvent(new Event("change", {bubbles: true}));
                filled++;
                recordAnswer(
                    reviewedMatch.el,
                    reviewedMatch.label || reviewedMatch.value,
                    "radio",
                    "reviewed_answer",
                    "",
                    radioQuestion,
                );
                continue;
            }
            if (!target && ctx.includes("gender")) target = (answers.gender || "").toLowerCase();
            else if (!target && (ctx.includes("location") || ctx.includes("remote"))) target = prefLocs[0]?.toLowerCase();

            if (target) {
                const match = group.find(r => r.value.includes(target) || r.label.includes(target));
                if (match) {
                    match.el.checked = true;
                    match.el.dispatchEvent(new Event("change", {bubbles: true}));
                    filled++;
                    recordAnswer(
                        match.el,
                        match.label || match.value,
                        "radio",
                        answerSource,
                        "",
                        radioQuestion,
                    );
                }
            }
        }

        // Capture the final value visible in the form, including values the
        // platform or browser pre-populated before automation ran.  Python
        // deduplicates these against values recorded while filling.
        for (const input of inputs) {
            if (!isVisible(input)) continue;
            if (input.placeholder && /search|keyword/i.test(input.placeholder)) continue;
            const value = String(input.value || "").trim();
            if (value) {
                recordAnswer(
                    input,
                    value,
                    input.tagName === "TEXTAREA" ? "textarea" : (input.type || "text"),
                    "existing_value",
                );
            }
        }
        for (const select of selects) {
            if (!isVisible(select)) continue;
            const option = select.options[select.selectedIndex];
            const value = String(option?.textContent || "").trim();
            if (select.value && value && !/^(?:select|choose|please select)\b/i.test(value)) {
                recordAnswer(select, value, "select", "existing_value");
            }
        }
        for (const [name, group] of Object.entries(radioGroups)) {
            const selected = group.find(item => item.el.checked);
            if (!selected) continue;
            const first = group[0]?.el;
            const fieldset = first?.closest("fieldset");
            const legend = fieldset?.querySelector("legend")?.textContent?.trim();
            const radioContainer = first?.closest('[role="radiogroup"]');
            const radioQuestion = legend
                || radioContainer?.getAttribute("aria-label")
                || name
                || questionFor(first, name);
            recordAnswer(
                selected.el,
                selected.label || selected.value,
                "radio",
                "existing_value",
                "",
                radioQuestion,
            );
        }

        // Required fields that remain empty must be part of the audit trail
        // too.  This is what lets the caller learn a new question instead of
        // merely seeing a generic "flow ended" failure.
        const requiredFields = document.querySelectorAll(
            'input[required], input[aria-required="true"], ' +
            'textarea[required], textarea[aria-required="true"], ' +
            'select[required], select[aria-required="true"]'
        );
        const recordedRadioGroups = new Set();
        for (const field of requiredFields) {
            if (!isVisible(field) || field.disabled) continue;
            const type = (field.type || field.tagName || "text").toLowerCase();
            if (type === "radio") {
                const groupName = field.name || questionFor(field);
                if (recordedRadioGroups.has(groupName)) continue;
                recordedRadioGroups.add(groupName);
                const group = Array.from(document.querySelectorAll('input[type="radio"]'))
                    .filter(item => (item.name || questionFor(item)) === groupName);
                if (!group.some(item => item.checked)) {
                    recordAnswer(field, null, "radio", "manual_required", groupName);
                }
                continue;
            }
            if (type === "checkbox") {
                if (!field.checked) {
                    recordAnswer(field, null, "checkbox", "manual_required");
                }
                continue;
            }
            const value = String(field.value ?? field.textContent ?? "").trim();
            if (!value) {
                const fieldType = field.tagName === "SELECT"
                    ? "select"
                    : field.tagName === "TEXTAREA" ? "textarea" : type;
                recordAnswer(field, null, fieldType, "manual_required");
            }
        }

        return {filled, qa};
    }''', {
        "answers": answers,
        "prefLocs": pref_locs,
        "expMap": {str(k).lower(): v for k, v in af.get("experience", {}).items()},
        "totalExperience": af.get("total_experience", ""),
        "reviewedAnswers": dict(af.get("_reviewed_form_answers") or {}),
        "optionAliases": dict(_SAFE_OPTION_ANSWER_ALIASES),
    })

    # Older test doubles and cached browser scripts may still return only the
    # integer count, so keep that contract compatible while accepting the new
    # structured result.
    if isinstance(result, dict):
        filled = int(result.get("filled") or 0)
        if qa_log is not None:
            for raw in result.get("qa") or []:
                if not isinstance(raw, dict):
                    continue
                _append_qa_log(
                    qa_log,
                    question=raw.get("question"),
                    answer=raw.get("answer"),
                    field_type=str(raw.get("type") or "text"),
                    source=str(raw.get("source") or "profile_rule"),
                )
        conflict = next(
            (
                entry
                for entry in qa_log or []
                if entry.get("source") == "reviewed_answer_incompatible"
            ),
            None,
        )
        if conflict is not None:
            raise RuntimeError(
                "Required question needs manual review because the corrected "
                f"answer is not an available option: {conflict['question']}"
            )
    else:
        filled = int(result or 0)
    if filled:
        logger.info("Autofill: filled %d fields", filled)
    return filled


# ---------------------------------------------------------------------------
# Resume upload helper
# ---------------------------------------------------------------------------

async def _upload_resume(page: Page, resume_path: str) -> bool:
    """
    Find any file-upload input on the page and upload the resume.
    Uses multiple strategies for maximum compatibility.
    Returns True if a file was uploaded.
    """
    # Strategy 1: Make ALL file inputs fully visible and interactable
    count = await page.evaluate('''() => {
        const inputs = document.querySelectorAll('input[type="file"]');
        for (const inp of inputs) {
            inp.style.cssText = "display:block !important; visibility:visible !important; opacity:1 !important; width:100px !important; height:30px !important; position:relative !important; z-index:99999 !important;";
            // Also make parents visible
            let parent = inp.parentElement;
            for (let i = 0; i < 5 && parent; i++) {
                parent.style.overflow = "visible";
                parent.style.display = "block";
                parent = parent.parentElement;
            }
        }
        return inputs.length;
    }''')

    if count > 0:
        # Try page.set_input_files with selector (more reliable than element handle)
        try:
            await page.set_input_files("input[type='file']", resume_path)
            logger.info("Resume uploaded via page.set_input_files")
            await page.wait_for_timeout(2000)
            return True
        except Exception as e:
            logger.debug("page.set_input_files failed: %s", e)

        # Fallback: try each file input element
        file_inputs = await page.query_selector_all("input[type='file']")
        for fi in file_inputs:
            try:
                await fi.set_input_files(resume_path)
                logger.info("Resume uploaded via element.set_input_files")
                await page.wait_for_timeout(2000)
                return True
            except Exception as e:
                logger.debug("element.set_input_files failed: %s", e)

    # Strategy 2: Click upload button/label and intercept file chooser
    upload_selectors = [
        "button:has-text('Upload')", "button:has-text('Attach')",
        "a:has-text('Upload Resume')", "a:has-text('Attach Resume')",
        "label:has-text('Upload')", "label:has-text('Attach')",
        "span:has-text('Upload Resume')", "span:has-text('upload resume')",
        "div:has-text('Upload Resume')",
        "label[for*='file']", "label[for*='resume']", "label[for*='upload']",
    ]
    for sel in upload_selectors:
        btn = await page.query_selector(sel)
        if btn:
            try:
                visible = await btn.is_visible()
                if not visible:
                    continue
                async with page.expect_file_chooser(timeout=5000) as fc_info:
                    await btn.click()
                file_chooser = await fc_info.value
                await file_chooser.set_files(resume_path)
                logger.info("Resume uploaded via file chooser (%s)", sel)
                await page.wait_for_timeout(2000)
                return True
            except Exception:
                pass

    # Strategy 3: Click ANY element that mentions upload/resume and intercept
    try:
        upload_el = await page.evaluate('''() => {
            const els = document.querySelectorAll('*');
            for (const el of els) {
                if (el.offsetParent === null) continue;
                const t = el.textContent.trim().toLowerCase();
                if (t.length < 50 && (t.includes('upload resume') || t.includes('attach resume') || t === 'upload' || t === 'attach')) {
                    return true;
                }
            }
            return false;
        }''')
        if upload_el:
            async with page.expect_file_chooser(timeout=5000) as fc_info:
                await page.click("text=/upload|attach/i")
            file_chooser = await fc_info.value
            await file_chooser.set_files(resume_path)
            logger.info("Resume uploaded via text-match click")
            await page.wait_for_timeout(2000)
            return True
    except Exception:
        pass

    return False


# ---------------------------------------------------------------------------
# CAPTCHA detection helper
# ---------------------------------------------------------------------------

async def _detect_captcha(page: Page) -> bool:
    """Check VISIBLE page text for CAPTCHA indicators (avoids false positives from scripts)."""
    try:
        text = (await page.inner_text("body")).lower()
    except Exception:
        text = (await page.content()).lower()
    indicators = ("recaptcha", "hcaptcha", "cf-challenge", "verify you are human")
    return any(ind in text for ind in indicators)


# ---------------------------------------------------------------------------
# Per-platform apply helpers
# ---------------------------------------------------------------------------

def _experience_answer(q: str, af: dict, exp_map: dict) -> str:
    """
    Years-of-experience answer for a question (already lower-cased).

    A question naming a specific technology we don't list must NOT inherit
    the blanket total-experience figure — that would claim years of
    experience in tools the candidate has never used. Those answer 0.
    Only genuinely total/overall questions get the blanket number.
    """
    for kw, yrs in exp_map.items():
        if kw in q:
            return str(yrs)
    total = str(af.get("total_experience", "")).strip()
    if re.search(r"\b(total|overall|cumulative|relevant|professional)\b", q):
        return total

    # Only answer 0 when the question actually names a subject we don't
    # recognise. A bare preposition is not enough — "experience in years"
    # and "experience in this role" are generic phrasings, and treating
    # them as unknown skills wrongly answered 0 for real DevOps questions.
    m = re.search(
        r"\b(?:years?|yrs?)\s+of\s+([a-z0-9 .+#/&-]{2,40}?)\s+(?:experience|exp)\b",
        q,
    ) or re.search(
        r"\b(?:experience|exp)(?:\s+do\s+you\s+have)?\s+"
        r"(?:with|in|using|on|as an?)\s+([a-z0-9 .+#/&-]{2,40})",
        q,
    )
    if not m:
        return total
    subject = m.group(1)
    subject = re.sub(r"\b(years?|yrs?|experience|exp|do|you|have|the|a|an)\b", " ", subject)
    subject = re.sub(r"\s+", " ", subject).strip(" ?.,")
    generic = {
        "", "this role", "role", "similar role", "field", "this field",
        "industry", "this industry", "domain", "this domain", "it",
        "software", "technology", "tech", "same", "this", "total",
    }
    if subject in generic:
        return total
    return "0"


def _age_from_autofill(af: dict) -> str:
    """Calculate age from the configured date of birth instead of hard-coding it."""
    raw = str(af.get("date_of_birth", "")).strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            born = datetime.strptime(raw, fmt).date()
            today = date.today()
            return str(today.year - born.year - ((today.month, today.day) < (born.month, born.day)))
        except ValueError:
            continue
    return str(af.get("age", ""))


def _classify_linkedin_text_answer(
    label: str, af: dict, exp_map: dict, cfg: AppConfig,
) -> str | None:
    """
    Decide what to type into a LinkedIn Easy Apply text/number question,
    given its question label (already lower-cased). Mirrors the Naukri
    chatbot classification logic so both platforms answer consistently.
    Returns ``None`` when the question cannot be answered from the saved
    profile.  Unknown factual questions must be reviewed by the user rather
    than guessed during a headless application.
    """
    q = label.lower()
    if re.search(r"current (job )?title|current designation|designation|role title", q):
        return af.get("current_title", "")
    if re.search(r"current company|current employer|present company|present employer", q):
        return af.get("current_company", "")
    if "current" in q and "ctc" in q:
        return str(af.get("current_ctc", "")).strip() or None
    if "expected" in q and ("ctc" in q or "salary" in q):
        return str(af.get("expected_ctc", "")).strip() or None
    if "ctc" in q or "salary" in q or "lpa" in q or "compensation" in q:
        value = af.get("current_ctc", "") if "current" in q else af.get("expected_ctc", "")
        return str(value).strip() or None
    # \bexp\b catches the common "total IT Exp" abbreviation. The word
    # boundary matters: a bare "exp" substring would also match "expected",
    # which the CTC branches above must keep owning.
    if "experience" in q or "years" in q or re.search(r"\bexp\b", q):
        return _experience_answer(q, af, exp_map)
    if "notice" in q and "negotia" in q:
        # Yes/no phrasing ("is your notice period negotiable?") vs. asking
        # for the actual number of negotiable days — the latter always
        # includes an explicit quantity cue like "how many"/"number of".
        if re.search(r"how many|number of", q):
            negotiable_days = str(af.get("notice_period_negotiable_days", "")).strip()
            m = re.search(r"\d+", negotiable_days)
            return (m.group(0) if m else negotiable_days) or None
        return str(af.get("notice_period_negotiable", "")).strip() or None
    if "notice" in q:
        notice = str(af.get("notice_period", "")).strip()
        if "day" in q or "how many" in q:
            m = re.search(r"\d+", notice)
            return (m.group(0) if m else notice) or None
        return notice or None
    if re.search(r"last working day|lwd|when.*leave|when.*available|when.*join", q):
        return af.get("last_working_day", "Currently Working")
    if re.search(r"primary cloud|preferred cloud|main cloud|cloud platform|which cloud", q):
        return str(af.get("primary_cloud", "")).strip() or None
    if re.search(r"contract|contractual|c2h|contract.based|contract to hire", q):
        return str(af.get("contract_based", "")).strip() or None
    if re.search(r"how many (organi[sz]ations|companies|employers)|number of (organi[sz]ations|companies|employers)", q):
        return str(af.get("total_organizations", "")).strip() or None
    if re.search(r"certificat|certified", q):
        certs = [c.lower() for c in af.get("certifications", [])]
        return "Yes" if any(c and c in q for c in certs) else "No"
    if re.search(r"current status|employment status|serving notice|resigned", q):
        return af.get("current_status", "").split(",")[0].strip() or "Employed"
    if re.search(r"work authori[sz]|legally authori[sz]|authori[sz]ed to work", q):
        return str(af.get("work_authorized_india", "")).strip() or None
    if re.search(r"visa|sponsor", q):
        return str(af.get("requires_sponsorship", "")).strip() or None
    if "relocat" in q:
        return str(af.get("willing_to_relocate", "")).strip() or None
    if re.search(r"highest qualification|highest education|degree", q):
        return af.get("highest_qualification", "")
    if re.search(r"college|university|institute", q):
        return af.get("college", "")
    if re.search(r"graduation year|passing year|passout year|year of graduation", q):
        return af.get("graduation_year", "")
    if re.search(r"cgpa|gpa", q):
        return af.get("cgpa", "")
    if "phone" in q or "mobile" in q:
        return cfg.phone
    if "location" in q or "city" in q:
        # "preferred location" = job placement preference; a bare
        # "location"/"city" field is almost always asking for the
        # candidate's actual city of residence, where a job-preference
        # value like "Remote" would be an invalid (non-)answer.
        if "preferred" in q:
            pref = af.get("preferred_locations", [])
            if pref:
                return pref[0]
        return cfg.location
    if "name" in q and "company" not in q:
        return cfg.name
    if "age" in q:
        return _age_from_autofill(af)
    return None


def _classify_linkedin_select(
    label: str, options: list[str], af: dict, exp_map: dict, cfg: AppConfig,
) -> str | None:
    """
    Pick an option for a LinkedIn <select> screening question.

    Factual questions (currently serving notice, currently in <city>,
    holding a certification) are answered from config so we never
    misrepresent the candidate; willingness-style questions default to Yes.
    Returns the option text to select, or None if there's nothing to pick.
    """
    q = label.lower()
    placeholders = {"", "-", "select an option", "please select", "choose an option"}
    real = [o for o in options if o.strip().lower() not in placeholders]
    if not real:
        return None

    def pick(prefix: str) -> str | None:
        return next((o for o in real if o.strip().lower().startswith(prefix)), None)

    yes, no = pick("yes"), pick("no")

    def configured_yes_no(key: str) -> str | None:
        raw = str(af.get(key, "")).strip().casefold()
        if raw in {"yes", "true", "1"}:
            return yes
        if raw in {"no", "false", "0"}:
            return no
        return None

    if yes and no and len(real) <= 3:
        if re.search(r"contract|contractual|c2h|contract.based|contract to hire", q):
            return configured_yes_no("contract_based")
        if re.search(r"work authori[sz]|legally authori[sz]|authori[sz]ed to work", q):
            return configured_yes_no("work_authorized_india")
        if re.search(r"visa|sponsor", q):
            return configured_yes_no("requires_sponsorship")
        if "relocat" in q:
            return configured_yes_no("willing_to_relocate")
        # --- factual: are you currently serving notice? ---
        if re.search(r"serving\s+(the\s+)?notice", q):
            status = (af.get("current_status") or "").lower()
            resigned = "resigned" in status and "not resigned" not in status
            return yes if (resigned or "serving" in status) else no
        # --- factual: are you currently in <city>? ---
        m = re.search(r"currently\s+(?:in|based in|located in|residing in)\s+([a-z\s]+)", q)
        if m:
            city = m.group(1).strip().rstrip("?").strip()
            home = (cfg.location or "").lower()
            return yes if city and city in home else no
        # --- factual: do you hold certification X? ---
        if re.search(r"certificat|certified", q):
            certs = [c.lower() for c in af.get("certifications", [])]
            return yes if any(c and c in q for c in certs) else no
        if re.search(r"notice.*negotia", q):
            return configured_yes_no("notice_period_negotiable")
        if re.search(r"onsite|in.person|office", q):
            preference = str(af.get("work_preference", "")).strip().casefold()
            if preference in {"any", "onsite", "hybrid"}:
                return yes
            if preference == "remote":
                return no
        return None

    # Numeric option lists (e.g. years of experience) — pick the closest
    # option to the configured figure, preferring a skill-specific value.
    ranges: list[tuple[float, float, str]] = []
    for o in real:
        found = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", o)]
        if found:
            lo, hi = found[0], (found[1] if len(found) > 1 else found[0])
            # "5+ years" is open-ended upward.
            if "+" in o and len(found) == 1:
                hi = float("inf")
            ranges.append((lo, hi, o))
    if ranges:
        if "experience" in q or "years" in q or re.search(r"\bexp\b", q):
            try:
                target = float(_experience_answer(q, af, exp_map))
            except (TypeError, ValueError):
                target = float(af.get("total_experience", "0") or 0)
        elif "notice" in q:
            raw_target = str(af.get("notice_period", ""))
            found = re.search(r"\d+(?:\.\d+)?", raw_target)
            if not found:
                return None
            target = float(found.group(0))
        elif re.search(r"current.*(?:ctc|salary)|(?:ctc|salary).*current", q):
            target = float(af.get("current_ctc", "0") or 0)
        elif re.search(r"expected.*(?:ctc|salary)|(?:ctc|salary).*expected", q):
            target = float(af.get("expected_ctc", "0") or 0)
        elif re.search(r"how many (?:organi[sz]ations|companies|employers)", q):
            target = float(af.get("total_organizations", "0") or 0)
        else:
            return None
        # Prefer the bucket the target actually falls inside ("2-5 years"
        # for 4) before falling back to the nearest midpoint.
        inside = [r for r in ranges if r[0] <= target <= r[1]]
        if inside:
            return min(inside, key=lambda r: r[1] - r[0])[2]
        return min(ranges, key=lambda r: abs((r[0] + min(r[1], r[0] + 20)) / 2 - target))[2]

    configured_targets: list[str] = []
    if "gender" in q:
        configured_targets.append(str(af.get("gender", "")))
    elif "location" in q or "city" in q:
        configured_targets.extend(str(v) for v in af.get("preferred_locations", []))
        configured_targets.append(cfg.location)
    elif re.search(r"current status|employment status", q):
        configured_targets.extend(
            part.strip() for part in str(af.get("current_status", "")).split(",")
        )
    for target in configured_targets:
        if not target:
            continue
        exact = next((o for o in real if o.strip().casefold() == target.casefold()), None)
        if exact:
            return exact
        partial = next((o for o in real if target.casefold() in o.casefold()), None)
        if partial:
            return partial
    return None


@_audited_applyer
async def _apply_linkedin(page: Page, cfg: AppConfig, cover_note: str) -> dict[str, Any]:
    """Apply via LinkedIn Easy Apply, answering screening questions like Naukri."""
    qa_log: list[dict[str, Any]] = []
    try:
        af = cfg.autofill or {}
        exp_map = dict(
            sorted(
                ((k.lower(), v) for k, v in af.get("experience", {}).items()),
                key=lambda kv: -len(kv[0]),
            )
        )
        submit_attempted = False

        # The Easy Apply control is NOT always a <button>: LinkedIn also
        # ships a variant that renders it as an <a>. Search buttons, links
        # and role=button alike.
        #
        # Match the text EXACTLY ('easy apply'), never as a substring — the
        # "similar jobs" cards further down the page also contain the words
        # "Easy Apply" inside a long label, and clicking one of those would
        # navigate to a completely different job.
        #
        # Don't gate on className either: LinkedIn's class names are build
        # hashes, so the old 'jobs-apply' check could never match.
        clicked = None
        for _ in range(12):
            clicked = await page.evaluate('''() => {
                const els = document.querySelectorAll('button, a, [role="button"]');
                for (const el of els) {
                    if (el.offsetParent === null) continue;
                    const aria = (el.getAttribute('aria-label') || '').trim().toLowerCase();
                    const text = (el.textContent || '').trim().toLowerCase();
                    if (aria.startsWith('easy apply to') || text === 'easy apply') {
                        const href = el.tagName === 'A' ? el.getAttribute('href') : null;
                        if (!href) el.click();
                        return {href: href};
                    }
                }
                return null;
            }''')
            if clicked:
                break
            await page.wait_for_timeout(500)

        if not clicked:
            external_href = await page.evaluate('''() => {
                const els = document.querySelectorAll('a, button, [role="button"]');
                for (const el of els) {
                    if (el.offsetParent === null) continue;
                    const text = ((el.getAttribute('aria-label') || '') + ' ' +
                        (el.textContent || '')).trim().toLowerCase();
                    if (/^(apply|continue to apply)|apply on company|company website/.test(text)) {
                        return el.tagName === 'A' ? (el.href || '') : '';
                    }
                }
                return '';
            }''')
            return {
                "success": False,
                "manual_required": True,
                "external_url": external_href or page.url,
                "error": "External application saved for manual review",
            }

        # When the control is an <a>, a synthetic .click() is a no-op —
        # navigate to its href (LinkedIn's server-driven apply flow URL)
        # instead, otherwise nothing ever happens and we'd wrongly report
        # the job as external-apply.
        href = clicked.get("href")
        if href:
            if href.startswith("/"):
                href = "https://www.linkedin.com" + href
            await page.goto(href, wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_timeout(2000)

        # LinkedIn ships two apply-flow variants: a native <dialog> opened
        # via showModal(), and a server-driven flow that renders a plain
        # container with role="dialog". Handle both. Playwright's
        # wait_for(state="visible") is unreliable for native <dialog>, so
        # poll instead: a <dialog> counts as open only when .open is true,
        # while a role="dialog" container just has to be present.
        modal = page.locator('dialog, [role="dialog"]').first
        modal_open = False
        for _ in range(20):
            modal_open = await page.evaluate("""() => {
                const d = document.querySelector('dialog');
                if (d) return !!d.open;
                return !!document.querySelector('[role="dialog"]');
            }""")
            if modal_open:
                break
            await page.wait_for_timeout(500)
        if not modal_open:
            return {"success": False, "error": "Easy Apply modal did not open in time"}

        for step in range(10):
            if await modal.count() == 0:
                break

            # The dialog can report open=True (or a page transition can
            # complete) before React hydrates its actual content — a lone
            # progress bar or loading text can appear before any real input
            # or actionable button exists, so require one of THOSE
            # specifically, not just any dialog content.
            for _ in range(20):
                has_content = await page.evaluate(
                    """() => {
                        const d = (document.querySelector('dialog') || document.querySelector('[role="dialog"]'));
                        if (!d) return false;
                        if (d.querySelector('input')) return true;
                        const btns = Array.from(d.querySelectorAll('button')).map(b => b.textContent.trim());
                        return btns.some(t => t === 'Next' || t === 'Review' || t === 'Submit application');
                    }"""
                )
                if has_content:
                    break
                await page.wait_for_timeout(400)
            if has_content:
                await page.wait_for_timeout(500)

            text = (await modal.inner_text()).lower()
            if "application sent" in text or "application submitted" in text or "your application was sent" in text:
                return {"success": True, "confirmation": f"LinkedIn Easy Apply submitted (answered {len(qa_log)} questions)", "qa_log": qa_log}

            # --- Resume page: make sure OUR configured resume is selected ---
            resume_name = Path(cfg.resume_path).name if cfg.resume_exists else ""
            if resume_name:
                card = modal.get_by_text(resume_name, exact=False)
                if await card.count() > 0:
                    is_selected = await page.evaluate(
                        """(name) => {
                            const modal = (document.querySelector('dialog') || document.querySelector('[role="dialog"]'));
                            const radios = modal.querySelectorAll('input[type="radio"]');
                            for (const r of radios) {
                                const card = r.closest('div[role="button"], div');
                                if (card && card.textContent.includes(name)) return r.checked;
                            }
                            return null;
                        }""",
                        resume_name,
                    )
                    if is_selected is False:
                        try:
                            await card.first.click()
                        except Exception:
                            pass
                elif cfg.resume_exists:
                    file_input = modal.locator("input[type='file']")
                    if await file_input.count() > 0:
                        await file_input.first.set_input_files(cfg.resume_path)
                        await page.wait_for_timeout(1000)

            # --- Fill empty required text/number/tel inputs ---
            # Query ALL non-special-purpose inputs and check the resolved
            # `.type` IDL property (defaults to "text"), rather than an
            # attribute-selector like input[type="text"] — some fields
            # (e.g. a "Location (city)" autocomplete) omit the type
            # attribute entirely and were silently invisible to this query.
            fields = await page.evaluate(r"""() => {
                const modal = (document.querySelector('dialog') || document.querySelector('[role="dialog"]'));
                if (!modal) return [];
                const skip = new Set(['radio', 'checkbox', 'file', 'hidden', 'password', 'submit', 'button', 'image', 'range', 'color', 'date', 'time', 'datetime-local']);
                const safeField = el => {
                    const secretHint = [el.type, el.autocomplete, el.name, el.id]
                        .map(value => String(value || '')).join(' ');
                    return !skip.has(el.type)
                        && !/\b(?:otp|passcode|secret|captcha)\b|(?:verification|authentication)[-_\s]*code|one[-_\s]*time[-_\s]*code/i.test(secretHint);
                };
                const inputs = Array.from(modal.querySelectorAll('input')).filter(safeField);
                inputs.push(...Array.from(modal.querySelectorAll('textarea')).filter(safeField));
                const out = [];
                inputs.forEach(el => {
                    if (el.offsetParent === null) return;
                    let label = el.getAttribute('aria-label') || '';
                    if (!label && el.id) {
                        const lbl = modal.querySelector('label[for="' + el.id + '"]');
                        if (lbl) label = lbl.textContent.trim();
                    }
                    out.push({
                        id: el.id,
                        label,
                        value: el.value,
                        type: el.tagName === 'TEXTAREA' ? 'textarea' : (el.type || 'text'),
                        required: !!el.required || el.getAttribute('aria-required') === 'true',
                    });
                });
                return out;
            }""")
            unanswered_required: list[str] = []
            for f in fields:
                if not f["label"]:
                    continue
                if _SENSITIVE_FORM_QUESTION.search(f["label"]):
                    continue
                reviewed_answer = _reviewed_form_answer(cfg, f["label"])
                if reviewed_answer is not None:
                    try:
                        if str(f.get("value") or "").strip() != reviewed_answer:
                            await modal.locator(f'[id="{f["id"]}"]').fill(
                                reviewed_answer
                            )
                        _append_qa_log(
                            qa_log,
                            question=f["label"],
                            answer=reviewed_answer,
                            field_type=f.get("type") or "text",
                            source="reviewed_answer",
                        )
                    except Exception as exc:
                        logger.warning(
                            "LinkedIn: failed to reuse reviewed answer for %r: %s",
                            f["label"],
                            exc,
                        )
                        unanswered_required.append(f["label"])
                    continue
                if f["value"]:
                    _append_qa_log(
                        qa_log,
                        question=f["label"],
                        answer=f["value"],
                        field_type=f.get("type") or "text",
                        source="existing_value",
                    )
                    continue
                value = _classify_linkedin_text_answer(f["label"].lower(), af, exp_map, cfg)
                if not value:
                    if f.get("required"):
                        unanswered_required.append(f["label"])
                    continue
                locator = modal.locator(f'[id="{f["id"]}"]')
                try:
                    await locator.fill(value)
                    _append_qa_log(
                        qa_log,
                        question=f["label"],
                        answer=value,
                        field_type="text",
                        source="profile_rule",
                    )
                except Exception as exc:
                    logger.warning("LinkedIn: failed to fill %r: %s", f["label"], exc)

            # --- Radio-button questions ---
            # LinkedIn wraps each option in a custom div[role="radio"] whose
            # OWN aria-label holds the real option text ("Yes"/"No") — the
            # native <input>'s associated <label for=""> exists but is
            # empty, and the fieldset has no <legend>; the actual question
            # text is a <p> sibling immediately before the fieldset. Decide
            # and click within a single evaluate call (like the Naukri
            # radio logic) so the click lands on the real interactive
            # element rather than a possibly non-interactive native input.
            answered_radios = await page.evaluate(r"""(config) => {
                const af = config.af;
                const expMap = config.expMap;
                const reviewedAnswers = config.reviewedAnswers || {};
                const optionAliases = config.optionAliases || {};
                const modal = (document.querySelector('dialog') || document.querySelector('[role="dialog"]'));
                if (!modal) return [];
                const answered = [];
                const normalizeQuestion = value => String(value || '')
                    .normalize('NFKC')
                    .replace(/\s+/g, ' ')
                    .trim()
                    .replace(/\s+(?:enter\s+your\s+answer\s+)?\d+\s+characters?\s+left\s*$/i, '')
                    .replace(/\s*\*+\s*$/, '')
                    .toLowerCase()
                    .slice(0, 512);
                const normalizeOptionAnswer = value => String(value || '')
                    .normalize('NFKC')
                    .replace(/\s+/g, ' ')
                    .trim()
                    .toLowerCase();
                const optionAnswersMatch = (candidate, answer) => {
                    const candidateKey = normalizeOptionAnswer(candidate);
                    const answerKey = normalizeOptionAnswer(answer);
                    if (!candidateKey || !answerKey) return false;
                    if (candidateKey === answerKey) return true;
                    const candidateAlias = optionAliases[candidateKey];
                    const answerAlias = optionAliases[answerKey];
                    return Boolean(candidateAlias && candidateAlias === answerAlias);
                };
                modal.querySelectorAll('fieldset').forEach(fs => {
                    const radios = fs.querySelectorAll('input[type="radio"]');
                    if (!radios.length) return;

                    let question = '';
                    const legend = fs.querySelector('legend');
                    if (legend) question = legend.textContent.trim();
                    if (!question) question = fs.getAttribute('aria-label') || '';
                    if (!question) {
                        const prev = fs.previousElementSibling;
                        if (prev && prev.tagName === 'P') question = prev.textContent.trim();
                    }
                    const q = question.toLowerCase();

                    const options = Array.from(radios).map(r => {
                        const wrapper = r.closest('[role="radio"]');
                        let label = wrapper ? (wrapper.getAttribute('aria-label') || '') : '';
                        if (!label) {
                            const lbl = document.querySelector('label[for="' + r.id + '"]');
                            label = lbl ? lbl.textContent.trim() : '';
                        }
                        return {
                            input: r,
                            clickTarget: wrapper || r,
                            label: label || r.value || '',
                        };
                    });
                    const reviewedAnswer = String(
                        reviewedAnswers[normalizeQuestion(question)] || ''
                    ).trim();
                    if (reviewedAnswer) {
                        const reviewedOption = options.find(option =>
                            optionAnswersMatch(option.label, reviewedAnswer)
                        );
                        if (reviewedOption) {
                            if (!reviewedOption.input.checked) {
                                reviewedOption.clickTarget.click();
                            }
                            answered.push({
                                question: (question || 'Unlabelled radio question').slice(0, 120),
                                answer: reviewedOption.label,
                                source: 'reviewed_answer',
                            });
                            return;
                        }
                        answered.push({
                            question: (question || 'Unlabelled radio question').slice(0, 120),
                            unknown: true,
                            source: 'reviewed_answer_incompatible',
                        });
                        return;
                    }
                    const checked = Array.from(radios).find(radio => radio.checked);
                    if (checked) {
                        const selected = options.find(option => option.input === checked);
                        answered.push({
                            question: (question || 'Unlabelled radio question').slice(0, 120),
                            answer: selected?.label || checked.value || 'Selected',
                            source: 'existing_value',
                        });
                        return;
                    }

                    // Prefer the option whose range CONTAINS the target
                    // ("2-5 years" for 4) rather than the nearest midpoint,
                    // which could land on a "0-2"/no-experience bucket.
                    function pickRange(options, target) {
                        const parsed = [];
                        options.forEach(o => {
                            const nums = (o.label.match(/\d+(\.\d+)?/g) || []).map(Number);
                            if (!nums.length) return;
                            const lo = nums[0];
                            let hi = nums.length >= 2 ? nums[1] : nums[0];
                            if (/\+/.test(o.label) && nums.length === 1) hi = Infinity;
                            parsed.push({lo: lo, hi: hi, o: o});
                        });
                        if (!parsed.length) return null;
                        const inside = parsed.filter(p => p.lo <= target && target <= p.hi);
                        if (inside.length) {
                            inside.sort((a, b) => (a.hi - a.lo) - (b.hi - b.lo));
                            return inside[0].o;
                        }
                        let best = null, bestDiff = Infinity;
                        parsed.forEach(p => {
                            const mid = (p.lo + Math.min(p.hi, p.lo + 20)) / 2;
                            const d = Math.abs(mid - target);
                            if (d < bestDiff) { bestDiff = d; best = p.o; }
                        });
                        return best;
                    }

                    let chosen = null;
                    if (/certificat|certified/.test(q)) {
                        const certs = (af.certifications || []).map(c => c.toLowerCase());
                        const hasCert = certs.some(c => c && q.includes(c));
                        chosen = options.find(o => hasCert ? /^yes/i.test(o.label) : /^no/i.test(o.label));
                    } else if (/contract|contractual|c2h|contract.based|contract to hire/.test(q)) {
                        const target = String(af.contract_based || '').toLowerCase();
                        chosen = options.find(o => target === 'yes' ? /^yes/i.test(o.label) : target === 'no' ? /^no/i.test(o.label) : false);
                    } else if (/work authori[sz]|legally authori[sz]|authori[sz]ed to work/.test(q)) {
                        const target = String(af.work_authorized_india || '').toLowerCase();
                        chosen = options.find(o => target === 'yes' ? /^yes/i.test(o.label) : target === 'no' ? /^no/i.test(o.label) : false);
                    } else if (/visa|sponsor/.test(q)) {
                        const target = String(af.requires_sponsorship || '').toLowerCase();
                        chosen = options.find(o => target === 'yes' ? /^yes/i.test(o.label) : target === 'no' ? /^no/i.test(o.label) : false);
                    } else if (/relocat/.test(q)) {
                        const target = String(af.willing_to_relocate || '').toLowerCase();
                        chosen = options.find(o => target === 'yes' ? /^yes/i.test(o.label) : target === 'no' ? /^no/i.test(o.label) : false);
                        if (!chosen && target === 'yes') {
                            for (const pref of (af.preferred_locations || [])) {
                                chosen = options.find(o => o.label.toLowerCase().includes(pref.toLowerCase()));
                                if (chosen) break;
                            }
                        }
                    } else if (/gender/.test(q)) {
                        const target = String(af.gender || '').toLowerCase();
                        chosen = target ? options.find(o => o.label.toLowerCase().includes(target)) : null;
                    } else if (/experience|years/.test(q)) {
                        let target = parseFloat(af.total_experience || '');
                        let matched = false;
                        for (const kw in expMap) {
                            if (q.includes(kw)) { target = parseFloat(expMap[kw]); matched = true; break; }
                        }
                        // A named technology we don't list must not inherit
                        // the blanket total — target 0 instead of claiming
                        // years in a tool the candidate hasn't used.
                        if (!matched && !/\b(total|overall|cumulative|relevant|professional)\b/.test(q)) {
                            const sm = q.match(/\b(?:years?|yrs?)\s+of\s+([a-z0-9 .+#\/&-]{2,40}?)\s+(?:experience|exp)\b/) ||
                                q.match(/\b(?:experience|exp)(?:\s+do\s+you\s+have)?\s+(?:with|in|using|on|as an?)\s+([a-z0-9 .+#\/&-]{2,40})/);
                            if (sm) {
                                const subj = sm[1]
                                    .replace(/\b(years?|yrs?|experience|exp|do|you|have|the|a|an)\b/g, ' ')
                                    .replace(/\s+/g, ' ').trim().replace(/[?.,]+$/, '');
                                const generic = ['', 'this role', 'role', 'similar role', 'field',
                                    'this field', 'industry', 'this industry', 'domain', 'this domain',
                                    'it', 'software', 'technology', 'tech', 'same', 'this', 'total'];
                                if (subj && generic.indexOf(subj) === -1) target = 0;
                            }
                        }
                        chosen = pickRange(options, target);
                    } else if (/notice/.test(q) && /negotia/.test(q)) {
                        // "Is your notice period negotiable?" (yes/no) vs.
                        // "how many days is it negotiable?" (numeric).
                        if (/how many|number of/.test(q)) {
                            const target = parseFloat(af.notice_period_negotiable_days || '');
                            let best = null, bestDiff = 999;
                            options.forEach(o => {
                                const nums = (o.label.match(/\d+(\.\d+)?/g) || []).map(Number);
                                const n = nums.length ? (nums.length >= 2 ? (nums[0] + nums[1]) / 2 : nums[0]) : NaN;
                                if (!isNaN(n) && Math.abs(n - target) < bestDiff) { bestDiff = Math.abs(n - target); best = o; }
                            });
                            chosen = best;
                        } else {
                            const target = String(af.notice_period_negotiable || '').toLowerCase();
                            chosen = options.find(o => target === 'yes' ? /^yes/i.test(o.label) : target === 'no' ? /^no/i.test(o.label) : false);
                        }
                    } else if (/onsite|in.person|office/.test(q)) {
                        const pref = String(af.work_preference || '').toLowerCase();
                        chosen = options.find(o => ['any', 'onsite', 'hybrid'].includes(pref) ? /^yes/i.test(o.label) : pref === 'remote' ? /^no/i.test(o.label) : false);
                    }
                    if (!chosen) {
                        answered.push({
                            question: (question || 'Unlabelled radio question').slice(0, 120),
                            unknown: true,
                        });
                        return;
                    }
                    if (chosen) {
                        chosen.clickTarget.click();
                        answered.push({
                            question: (question || 'Unlabelled radio question').slice(0, 120),
                            answer: chosen.label,
                            source: 'profile_rule',
                        });
                    }
                });
                return answered;
            }""", {
                "af": af,
                "expMap": exp_map,
                "reviewedAnswers": dict(af.get("_reviewed_form_answers") or {}),
                "optionAliases": dict(_SAFE_OPTION_ANSWER_ALIASES),
            })
            for a in answered_radios:
                if a.get("unknown"):
                    unanswered_required.append(a["question"])
                    if a.get("source") == "reviewed_answer_incompatible":
                        _append_qa_log(
                            qa_log,
                            question=a["question"],
                            answer=None,
                            field_type="radio",
                            source="reviewed_answer_incompatible",
                        )
                    continue
                _append_qa_log(
                    qa_log,
                    question=a["question"],
                    answer=a["answer"],
                    field_type="radio",
                    source=a.get("source") or "profile_rule",
                )

            # --- <select> dropdown questions ---
            # LinkedIn's server-driven apply flow renders many screening
            # questions as native selects left on a "Select an option"
            # placeholder. They're required, so leaving them unset silently
            # blocks the Review/Submit step forever.
            selects = await page.evaluate("""() => {
                const modal = (document.querySelector('dialog') || document.querySelector('[role="dialog"]'));
                if (!modal) return [];
                return Array.from(modal.querySelectorAll('select')).filter(s => s.offsetParent !== null).map(s => {
                    let label = s.getAttribute('aria-label') || '';
                    if (!label && s.id) {
                        const lbl = modal.querySelector('label[for="' + s.id + '"]');
                        if (lbl) label = lbl.textContent.trim();
                    }
                    if (!label) {
                        const p = s.closest('div');
                        if (p && p.previousElementSibling) label = p.previousElementSibling.textContent.trim();
                    }
                    return {
                        id: s.id, label: label,
                        value: s.value,
                        selected_text: s.options[s.selectedIndex]?.text || '',
                        required: !!s.required || s.getAttribute('aria-required') === 'true',
                        options: Array.from(s.options).map(o => o.text),
                    };
                });
            }""")
            placeholders = {"", "-", "select an option", "please select", "choose an option"}
            for s in selects:
                if not s.get("label"):
                    continue
                current_value = (s.get("value") or "").strip()
                current_answer = (s.get("selected_text") or current_value).strip()
                reviewed_answer = _reviewed_form_answer(cfg, s["label"])
                reviewed_choice = _option_matching_answer(
                    list(s.get("options") or []), reviewed_answer
                )
                if reviewed_answer is not None and not reviewed_choice:
                    _append_qa_log(
                        qa_log,
                        question=s["label"],
                        answer=None,
                        field_type="select",
                        source="reviewed_answer_incompatible",
                    )
                    unanswered_required.append(s["label"])
                    continue
                if reviewed_choice:
                    try:
                        await modal.locator(
                            f'[id="{s["id"]}"]'
                        ).select_option(label=reviewed_choice)
                        _append_qa_log(
                            qa_log,
                            question=s["label"],
                            answer=reviewed_choice,
                            field_type="select",
                            source="reviewed_answer",
                        )
                    except Exception as exc:
                        logger.warning(
                            "LinkedIn: failed to reuse reviewed select %r: %s",
                            s["label"][:60],
                            exc,
                        )
                        unanswered_required.append(s["label"])
                    continue
                if (
                    current_value.lower() not in placeholders
                    and current_answer.lower() not in placeholders
                ):
                    _append_qa_log(
                        qa_log,
                        question=s["label"],
                        answer=current_answer,
                        field_type="select",
                        source="existing_value",
                    )
                    continue
                choice = _classify_linkedin_select(s["label"], s["options"], af, exp_map, cfg)
                if not choice:
                    if s.get("required"):
                        unanswered_required.append(s["label"])
                    continue
                try:
                    await modal.locator(f'[id="{s["id"]}"]').select_option(label=choice)
                    _append_qa_log(
                        qa_log,
                        question=s["label"],
                        answer=choice,
                        field_type="select",
                        source="profile_rule",
                    )
                except Exception as exc:
                    logger.warning("LinkedIn: failed to set select %r: %s", s["label"][:60], exc)

            if unanswered_required:
                for unanswered in unanswered_required:
                    unanswered_key = _normalize_form_question_key(unanswered)
                    if not any(
                        _normalize_form_question_key(entry.get("question"))
                        == unanswered_key
                        and entry.get("answer") is None
                        for entry in qa_log
                    ):
                        _append_qa_log(
                            qa_log,
                            question=unanswered,
                            answer=None,
                            field_type="unknown",
                            source="manual_required",
                        )
                question = unanswered_required[0][:160]
                return {
                    "success": False,
                    "error": f"Required question needs manual answer: {question}",
                    "qa_log": qa_log,
                    "unanswered_questions": list(dict.fromkeys(unanswered_required)),
                }

            await page.wait_for_timeout(500)

            # --- Advance: Next / Review / Submit application ---
            # Match on visible text OR aria-label. get_by_role(name=...)
            # matches the ACCESSIBLE name, which here is the aria-label
            # ("Continue to next step") rather than the visible text
            # ("Next"), so exact-matching the visible label found nothing.
            # Submit is checked first so we never click past it.
            advanced = await page.evaluate("""() => {
                const modal = (document.querySelector('dialog') || document.querySelector('[role="dialog"]'));
                if (!modal) return null;
                const els = Array.from(modal.querySelectorAll('button, [role="button"]'))
                    .filter(e => e.offsetParent !== null && !e.disabled);
                const match = (e, textRe, ariaRe) => {
                    const t = (e.textContent || '').trim().toLowerCase();
                    const a = (e.getAttribute('aria-label') || '').trim().toLowerCase();
                    return textRe.test(t) || ariaRe.test(a);
                };
                const submit = els.find(e => match(e, /^submit application$/, /^submit application/));
                if (submit) { submit.click(); return 'submit'; }
                const review = els.find(e => match(e, /^review$/, /^review your application/));
                if (review) { review.click(); return 'review'; }
                const next = els.find(e => match(e, /^next$/, /^continue to next step/));
                if (next) { next.click(); return 'next'; }
                return null;
            }""")

            if advanced == "submit":
                submit_attempted = True
                for _ in range(10):
                    await page.wait_for_timeout(500)
                    body_text = (await page.inner_text("body")).lower()
                    if any(marker in body_text for marker in (
                        "application sent",
                        "application submitted",
                        "your application was sent",
                    )):
                        return {
                            "success": True,
                            "confirmation": f"LinkedIn Easy Apply submitted (answered {len(qa_log)} questions)",
                            "qa_log": qa_log,
                        }
                return {
                    "success": False,
                    "error": "Submit was clicked, but confirmation was not observed; final state is uncertain",
                    "qa_log": qa_log,
                }
            elif advanced is None:
                break
            await page.wait_for_timeout(2000)

        # The loop exited without ever reaching a submit confirmation — the
        # application was never actually sent, so this must not be reported
        # as success (that would falsely mark it "applied" in the tracker
        # DB and block any future retry).
        error = (
            "Submit was clicked, but confirmation was not observed; final state is uncertain"
            if submit_attempted
            else f"LinkedIn apply flow did not complete before submit (answered {len(qa_log)} questions)"
        )
        return {
            "success": False,
            "error": error,
            "qa_log": qa_log,
        }
    except Exception as exc:
        return {"success": False, "error": str(exc), "qa_log": qa_log}


async def _naukri_login(page: Page, cfg: AppConfig) -> bool:
    """Log in to Naukri inline if not already authenticated."""
    creds = cfg.credentials.get("naukri", {})
    email = creds.get("email", "")
    password = creds.get("password", "")
    if not email or not password:
        return False

    # Click "Login to apply" if visible
    login_btn = await page.query_selector("button#login-apply-button")
    if not login_btn or not await login_btn.is_visible():
        return True  # already logged in

    await login_btn.click()
    await page.wait_for_timeout(2000)

    # Fill login form
    email_input = await page.query_selector(
        "input[type='email'], input[placeholder*='Email'], input[id*='usernameField']"
    )
    pass_input = await page.query_selector(
        "input[type='password'], input[placeholder*='Password'], input[id*='passwordField']"
    )
    if email_input and pass_input:
        await email_input.fill(email)
        await pass_input.fill(password)
        submit = await page.query_selector(
            "button[type='submit'], button[class*='loginButton'], button:has-text('Login')"
        )
        if submit:
            await submit.click()
            await page.wait_for_timeout(4000)
            logger.info("Naukri: login submitted")
    return True


async def _naukri_already_applied(page: Page) -> bool:
    """Detect the visible terminal state Naukri renders after an application."""
    try:
        return bool(
            await page.evaluate(r"""() => {
                const visible = el => {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.visibility !== 'hidden'
                        && style.display !== 'none'
                        && rect.width > 0
                        && rect.height > 0;
                };
                const clean = value => String(value || '')
                    .replace(/\s+/g, ' ')
                    .trim()
                    .toLowerCase();
                const appliedText = text =>
                    /\b(?:you\s+(?:have\s+)?)?already\s+applied\b/.test(text)
                    || /\bapplication\s+(?:was\s+)?already\s+(?:submitted|sent)\b/.test(text);

                // Naukri may replace Apply with a disabled "Applied" control
                // or show a short status beside the job-header actions.
                const candidates = document.querySelectorAll(
                    'button#apply-button, button.apply-button, '
                    + 'button[disabled], [aria-disabled="true"], '
                    + '[class*="applied" i], [class*="apply" i], '
                    + '[id*="applied" i], [id*="apply" i], p, span'
                );
                for (const el of candidates) {
                    if (!visible(el)) continue;
                    const text = clean(el.innerText || el.textContent);
                    if (!text || text.length > 180) continue;
                    if (appliedText(text)) return true;
                    if (
                        /^(?:applied|application sent|application submitted)$/.test(text)
                        && (
                            el.matches('button, [aria-disabled="true"]')
                            || el.matches('[class*="applied" i], [id*="applied" i]')
                            || el.closest('[class*="apply" i], [id*="apply" i]')
                        )
                    ) return true;
                }

                // Some variants expose only a sentence in the job pane.
                const body = clean(document.body?.innerText);
                return /\byou\s+(?:have\s+)?already\s+applied\b/.test(body)
                    || /\bapplication\s+(?:was\s+)?already\s+(?:submitted|sent)\b/.test(body);
            }""")
        )
    except Exception:
        return False


@_audited_applyer
async def _apply_naukri(page: Page, cfg: AppConfig, cover_note: str) -> dict[str, Any]:
    """Apply on Naukri.com."""
    qa_log: list[dict[str, Any]] = []
    try:
        # Check if logged in — if "Login to apply" is visible, log in first
        login_btn = await page.query_selector("button#login-apply-button")
        if login_btn and await login_btn.is_visible():
            logged_in = await _naukri_login(page, cfg)
            if not logged_in:
                return {"success": False, "error": "Naukri login failed — check credentials in config.json"}
            # Reload the job page after login
            await page.reload(wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)

        # Once an application exists Naukri removes/replaces the direct Apply
        # button. Treat that as a confirmed terminal state, not a missing-
        # button failure.
        if await _naukri_already_applied(page):
            return {
                "success": True,
                "already_applied": True,
                "confirmation": "Already applied to this job on Naukri",
                "qa_log": qa_log,
            }

        # Check if this is an external-apply job — skip without clicking
        is_external = await page.evaluate('''() => {
            const extBtn = document.querySelector('button#company-site-button');
            return !!(extBtn && extBtn.offsetParent !== null);
        }''')
        if is_external:
            return {
                "success": False,
                "manual_required": True,
                "external_url": page.url,
                "error": "External application saved for manual review",
            }

        # Click the direct Apply button only
        clicked = await page.evaluate('''() => {
            const btn = document.querySelector('button#apply-button, button.apply-button');
            if (btn) {
                btn.scrollIntoView();
                btn.click();
                return true;
            }
            return false;
        }''')

        if not clicked:
            return {"success": False, "error": "No direct apply button found"}

        await page.wait_for_timeout(3000)

        # --- Naukri chatbot / multi-step apply loop ---
        # Naukri chatbot uses:
        #   - contenteditable div (class="textArea") for text answers (NOT <input>)
        #   - radio buttons (class="ssrc__radio") for choice answers
        #   - div.sendMsg "Save" (NOT <button>) to submit each answer
        #   - input.chatbot_Uploader[type=file] for resume upload
        af = cfg.autofill or {}
        # Sort longest-keyword-first so specific skills (e.g. "azure devops")
        # are matched before shorter substrings they contain (e.g. "devops").
        exp_map = dict(
            sorted(
                ((k.lower(), v) for k, v in af.get("experience", {}).items()),
                key=lambda kv: -len(kv[0]),
            )
        )
        answered = 0

        for step in range(15):
            await page.wait_for_timeout(2000)

            # Check if we're done — multiple success indicators
            text = (await page.inner_text("body")).lower()
            if "already applied" in text:
                return {
                    "success": True,
                    "already_applied": True,
                    "confirmation": "Already applied to this job on Naukri",
                    "qa_log": qa_log,
                }
            if any(kw in text for kw in (
                "application submitted", "applied successfully",
                "thank you for applying",
                "we have received your application",
                "your application has been sent",
                "successfully applied",
            )):
                return {"success": True, "confirmation": f"Naukri application submitted (answered {answered} questions)", "qa_log": qa_log}

            # Check if chatbot is closed or no more interactive elements
            chatbot_open = await page.evaluate("""() => {
                const wrapper = document.querySelector('div.chatbot_DrawerContentWrapper');
                if (!wrapper) return false;
                if (wrapper.offsetParent === null) return false;
                // Any interactive element?
                const ce = wrapper.querySelector('div[contenteditable="true"]');
                const radio = wrapper.querySelector('input[type="radio"]');
                const textInput = wrapper.querySelector('input[type="text"], input[type="number"], textarea');
                const file = wrapper.querySelector('input[type="file"]');
                return !!(ce || radio || textInput || file);
            }""")
            if step > 0 and not chatbot_open:
                return {
                    "success": False,
                    "error": "Application flow closed, but confirmation was not observed; final state is uncertain",
                    "qa_log": qa_log,
                }

            # --- Read the LAST chatbot question only ---
            question = await page.evaluate("""() => {
                // Get only the last bot message (the current question)
                const botItems = document.querySelectorAll('li.botItem');
                if (botItems.length === 0) return '';
                const lastBot = botItems[botItems.length - 1];
                const span = lastBot.querySelector('span');
                return span ? span.textContent.trim().toLowerCase() : lastBot.textContent.trim().toLowerCase();
            }""")
            logger.info("Naukri chatbot step %d Q: %s", step + 1, question[:60])

            # === 1) RADIO BUTTONS (ssrc__radio) ===
            has_radios = await page.evaluate("""() => {
                return document.querySelectorAll('input[type="radio"]').length > 0 &&
                    Array.from(document.querySelectorAll('input[type="radio"]')).some(r => r.offsetParent !== null);
            }""")

            if has_radios:
                chosen = await page.evaluate(r"""(config) => {
                    const q = config.question;
                    const af = config.af;
                    const expMap = config.expMap;
                    const optionAliases = config.optionAliases || {};
                    const normalizeOptionAnswer = value => String(value || '')
                        .normalize('NFKC')
                        .replace(/\s+/g, ' ')
                        .trim()
                        .toLowerCase();
                    const optionAnswersMatch = (candidate, answer) => {
                        const candidateKey = normalizeOptionAnswer(candidate);
                        const answerKey = normalizeOptionAnswer(answer);
                        if (!candidateKey || !answerKey) return false;
                        if (candidateKey === answerKey) return true;
                        const candidateAlias = optionAliases[candidateKey];
                        const answerAlias = optionAliases[answerKey];
                        return Boolean(candidateAlias && candidateAlias === answerAlias);
                    };
                    const radios = document.querySelectorAll('input[type="radio"]');
                    const options = [];
                    radios.forEach(r => {
                        if (!r.offsetParent) return;
                        const lbl = document.querySelector('label[for="' + r.id + '"]');
                        options.push({el: r, value: r.value, label: lbl ? lbl.textContent.trim().toLowerCase() : r.value});
                    });
                    if (!options.length) return false;

                    // Extract a representative number from an option's visible
                    // label ("8-10 years" -> 9, "4+ years" -> 4), falling back
                    // to the radio's raw `value` attribute only if the label
                    // has no digits at all. The `value` attribute is often an
                    // internal option id/index, not the displayed number, so
                    // it must never be trusted over the label text.
                    function numFromOption(o) {
                        const nums = (o.label.match(/\d+(\.\d+)?/g) || []).map(Number);
                        if (nums.length >= 2) return (nums[0] + nums[1]) / 2;
                        if (nums.length === 1) return nums[0];
                        const v = parseFloat(o.value);
                        return isNaN(v) ? NaN : v;
                    }

                    // Prefer the option whose range CONTAINS the target
                    // ("2-5 years" for 4) rather than the nearest midpoint,
                    // which could land on a "0-2"/no-experience bucket.
                    function pickRange(options, target) {
                        const parsed = [];
                        options.forEach(o => {
                            const nums = (o.label.match(/\d+(\.\d+)?/g) || []).map(Number);
                            if (!nums.length) return;
                            const lo = nums[0];
                            let hi = nums.length >= 2 ? nums[1] : nums[0];
                            if (/\+/.test(o.label) && nums.length === 1) hi = Infinity;
                            parsed.push({lo: lo, hi: hi, o: o});
                        });
                        if (!parsed.length) return null;
                        const inside = parsed.filter(p => p.lo <= target && target <= p.hi);
                        if (inside.length) {
                            inside.sort((a, b) => (a.hi - a.lo) - (b.hi - b.lo));
                            return inside[0].o;
                        }
                        let best = null, bestDiff = Infinity;
                        parsed.forEach(p => {
                            const mid = (p.lo + Math.min(p.hi, p.lo + 20)) / 2;
                            const d = Math.abs(mid - target);
                            if (d < bestDiff) { bestDiff = d; best = p.o; }
                        });
                        return best;
                    }

                    let chosen = null;
                    const reviewedAnswer = String(
                        config.reviewedAnswer || ''
                    ).trim();
                    if (reviewedAnswer) {
                        const reviewedOption = options.find(option =>
                            optionAnswersMatch(option.label, reviewedAnswer)
                        );
                        if (reviewedOption) {
                            reviewedOption.el.click();
                            return {
                                ok: true,
                                label: reviewedOption.label,
                                source: 'reviewed_answer',
                            };
                        }
                        return {
                            ok: false,
                            unknown: true,
                            label: null,
                            source: 'reviewed_answer_incompatible',
                        };
                    }

                    if (/notice/.test(q) && /negotia/.test(q)) {
                        // "Is your notice period negotiable?" (yes/no) vs.
                        // "how many days is it negotiable?" (numeric) —
                        // check BEFORE the general notice-period bucket
                        // matcher below, which would otherwise try to
                        // numeric-match Yes/No options and pick arbitrarily.
                        if (/how many|number of/.test(q)) {
                            const target = parseFloat(af.notice_period_negotiable_days || '');
                            let best = null, bestDiff = 999;
                            options.forEach(o => {
                                const n = numFromOption(o);
                                if (!isNaN(n) && Math.abs(n - target) < bestDiff) { bestDiff = Math.abs(n - target); best = o; }
                            });
                            chosen = best;
                        } else {
                            const target = String(af.notice_period_negotiable || '').toLowerCase();
                            chosen = options.find(o => target === 'yes' ? /^yes|true/.test(o.label) : target === 'no' ? /^no|false/.test(o.label) : false);
                        }
                    } else if (/immediate|joiner|notice|join/.test(q)) {
                        // Find closest option to notice period (default 15 days)
                        const noticeStr = String(af.notice_period || '');
                        const targetDays = parseInt(noticeStr.match(/\d+/)?.[0] || '');
                        let best = null, bestDiff = 999;
                        options.forEach(o => {
                            const n = numFromOption(o);
                            if (!isNaN(n) && Math.abs(n - targetDays) < bestDiff) {
                                bestDiff = Math.abs(n - targetDays);
                                best = o;
                            }
                        });
                        chosen = best;
                    } else if (/gender/.test(q)) {
                        const target = String(af.gender || '').toLowerCase();
                        chosen = target ? options.find(o => o.label.includes(target)) : null;
                    } else if (/contract|contractual|c2h|contract.based|contract to hire/.test(q)) {
                        const target = String(af.contract_based || '').toLowerCase();
                        const pattern = target === 'yes' ? /^yes|true/ : /^no|false/;
                        chosen = (target === 'yes' || target === 'no') ? options.find(o => pattern.test(o.label)) : null;
                    } else if (/relocat/.test(q)) {
                        // Some jobs phrase this as "which location can you
                        // relocate to?" (options are city names) — try that
                        // first. Otherwise it's a yes/no willingness
                        // question, and the answer is always yes.
                        for (const pref of (af.preferred_locations || [])) {
                            chosen = options.find(o => o.label.includes(pref.toLowerCase()));
                            if (chosen) break;
                        }
                        const relocate = String(af.willing_to_relocate || '').toLowerCase();
                        chosen = chosen || options.find(o => relocate === 'yes' ? /^yes|true/.test(o.label) : relocate === 'no' ? /^no|false/.test(o.label) : false);
                    } else if (/location|city/.test(q)) {
                        for (const pref of (af.preferred_locations || [])) {
                            chosen = options.find(o => o.label.includes(pref.toLowerCase()));
                            if (chosen) break;
                        }
                    } else if (/certificat|certified/.test(q)) {
                        // Only claim a certification the candidate actually
                        // lists in config — default to "No" otherwise so we
                        // never misrepresent qualifications.
                        const certs = (af.certifications || []).map(c => c.toLowerCase());
                        const hasCert = certs.some(c => c && q.includes(c));
                        chosen = options.find(o => hasCert ? /^yes|true/.test(o.label) : /^no|false/.test(o.label));
                    } else if (/onsite|in.person|office/.test(q)) {
                        const pref = String(af.work_preference || '').toLowerCase();
                        chosen = options.find(o => ['any', 'onsite', 'hybrid'].includes(pref) ? /yes|true/.test(o.label) : pref === 'remote' ? /no|false/.test(o.label) : false);
                    } else if (/current status|employment status|serving notice|resigned/.test(q)) {
                        // Try candidate substrings in order of specificity.
                        const candidates = (af.current_status || '').toLowerCase().split(',').map(s => s.trim()).filter(Boolean);
                        for (const c of candidates) {
                            chosen = options.find(o => o.label.includes(c));
                            if (chosen) break;
                        }
                    } else if (/how many (organi[sz]ations|companies|employers)|number of (organi[sz]ations|companies|employers)|orgs (worked|till date)/.test(q)) {
                        const target = parseInt(af.total_organizations || '');
                        let best = null, bestDiff = 999;
                        options.forEach(o => {
                            const n = numFromOption(o);
                            if (!isNaN(n) && Math.abs(n - target) < bestDiff) { bestDiff = Math.abs(n - target); best = o; }
                        });
                        chosen = best;
                    } else if (/experience|years/.test(q)) {
                        // Match a specific skill keyword first (expMap is
                        // pre-sorted longest-keyword-first), else fall back
                        // to the blanket total_experience figure.
                        let target = parseFloat(af.total_experience || '');
                        let matched = false;
                        for (const kw in expMap) {
                            if (q.includes(kw)) { target = parseFloat(expMap[kw]); matched = true; break; }
                        }
                        // A named technology we don't list must not inherit
                        // the blanket total — target 0 instead of claiming
                        // years in a tool the candidate hasn't used.
                        if (!matched && !/\b(total|overall|cumulative|relevant|professional)\b/.test(q)) {
                            const sm = q.match(/\b(?:years?|yrs?)\s+of\s+([a-z0-9 .+#\/&-]{2,40}?)\s+(?:experience|exp)\b/) ||
                                q.match(/\b(?:experience|exp)(?:\s+do\s+you\s+have)?\s+(?:with|in|using|on|as an?)\s+([a-z0-9 .+#\/&-]{2,40})/);
                            if (sm) {
                                const subj = sm[1]
                                    .replace(/\b(years?|yrs?|experience|exp|do|you|have|the|a|an)\b/g, ' ')
                                    .replace(/\s+/g, ' ').trim().replace(/[?.,]+$/, '');
                                const generic = ['', 'this role', 'role', 'similar role', 'field',
                                    'this field', 'industry', 'this industry', 'domain', 'this domain',
                                    'it', 'software', 'technology', 'tech', 'same', 'this', 'total'];
                                if (subj && generic.indexOf(subj) === -1) target = 0;
                            }
                        }
                        chosen = pickRange(options, target);
                    }
                    if (!chosen) {
                        return {ok: false, unknown: true, label: null};
                    }
                    if (chosen) { chosen.el.click(); return {ok: true, label: chosen.label}; }
                    return {ok: false, unknown: true, label: null};
                }""", {
                    "question": question,
                    "af": af,
                    "expMap": exp_map,
                    "reviewedAnswer": _reviewed_form_answer(cfg, question),
                    "optionAliases": dict(_SAFE_OPTION_ANSWER_ALIASES),
                })
                if chosen and chosen.get("ok"):
                    answered += 1
                    _append_qa_log(
                        qa_log,
                        question=question,
                        answer=chosen.get("label", ""),
                        field_type="radio",
                        source=chosen.get("source") or "profile_rule",
                    )
                elif chosen and chosen.get("unknown"):
                    _append_qa_log(
                        qa_log,
                        question=question,
                        answer=None,
                        field_type="radio",
                        source=chosen.get("source") or "manual_required",
                    )
                    return {
                        "success": False,
                        "error": f"Required question needs manual answer: {question[:160]}",
                        "qa_log": qa_log,
                        "unanswered_questions": [question[:500]],
                    }

            # === 2) CONTENTEDITABLE DIV (Naukri chatbot text input) ===
            has_contenteditable = await page.evaluate("""() => {
                const ce = document.querySelector('div[contenteditable="true"].textArea, div[contenteditable="true"][data-placeholder]');
                return !!(ce && ce.offsetParent !== null);
            }""")

            if has_contenteditable:
                reviewed_answer = _reviewed_form_answer(cfg, question)
                value = reviewed_answer or ""
                import re as _re
                # ORDER MATTERS: Check specific data fields BEFORE generic yes/no patterns.
                # CTC questions
                if reviewed_answer is not None:
                    pass
                elif "current" in question and "ctc" in question:
                    value = af.get("current_ctc", "")
                elif "expected" in question and "ctc" in question:
                    value = af.get("expected_ctc", "")
                elif "ctc" in question or "salary" in question or "lpa" in question or "compensation" in question:
                    value = af.get("current_ctc", "") if "current" in question or "present" in question else af.get("expected_ctc", "")
                # Experience questions (including "how many years of experience do you have in X")
                elif "experience" in question or "years" in question or ("year" in question and "exp" in question):
                    value = _experience_answer(question, af, exp_map)
                elif "notice" in question and "negotia" in question:
                    if _re.search(r"how many|number of", question):
                        negotiable_days = str(af.get("notice_period_negotiable_days", ""))
                        m = _re.search(r"\d+", negotiable_days)
                        value = m.group(0) if m else negotiable_days
                    else:
                        value = af.get("notice_period_negotiable", "")
                elif "notice" in question:
                    notice = af.get("notice_period", "")
                    # If it's a text input, type the full string. If asking days as number, extract digits.
                    if "day" in question or "how many" in question:
                        # Extract number from "60 days" → "60"
                        m = _re.search(r"\d+", notice)
                        value = m.group(0) if m else notice
                    else:
                        value = notice
                # Last Working Day (LWD) questions
                elif _re.search(r"last working day|lwd|last day|when.*leave|when.*available|when.*join", question):
                    value = af.get("last_working_day", "")
                # Primary cloud / preferred cloud questions
                elif _re.search(r"primary cloud|preferred cloud|main cloud|cloud platform|which cloud", question):
                    value = af.get("primary_cloud", "")
                # Contract / contract-based hiring questions
                elif _re.search(r"contract|contractual|c2h|contract.based|contract to hire|contract role|short term", question):
                    value = af.get("contract_based", "")
                elif _re.search(r"current (job )?title|current designation|designation|role title", question):
                    value = af.get("current_title", "")
                elif _re.search(r"current company|current employer|present company|present employer", question):
                    value = af.get("current_company", "")
                elif _re.search(r"work authori[sz]|legally authori[sz]|authori[sz]ed to work", question):
                    value = af.get("work_authorized_india", "")
                elif _re.search(r"visa|sponsor", question):
                    value = af.get("requires_sponsorship", "")
                elif "relocat" in question:
                    value = af.get("willing_to_relocate", "")
                elif _re.search(r"highest qualification|highest education|degree", question):
                    value = af.get("highest_qualification", "")
                elif _re.search(r"college|university|institute", question):
                    value = af.get("college", "")
                elif _re.search(r"graduation year|passing year|passout year|year of graduation", question):
                    value = af.get("graduation_year", "")
                elif _re.search(r"cgpa|gpa", question):
                    value = af.get("cgpa", "")
                elif "name" in question and "company" not in question:
                    value = cfg.name
                elif "email" in question:
                    value = cfg.email
                elif "phone" in question or "mobile" in question:
                    value = cfg.phone
                elif "location" in question or "city" in question:
                    # "preferred location" = job placement preference; a
                    # bare "location"/"city" question is almost always
                    # asking for actual city of residence, where a
                    # job-preference value like "Remote" isn't a valid city.
                    if "preferred" in question and af.get("preferred_locations"):
                        value = af["preferred_locations"][0]
                    else:
                        value = cfg.location
                elif "age" in question:
                    value = _age_from_autofill(af)
                elif _re.search(r"current status|employment status|serving notice|resigned", question):
                    value = af.get("current_status", "").split(",")[0].strip()
                elif _re.search(r"how many (organi[sz]ations|companies|employers)|number of (organi[sz]ations|companies|employers)|orgs (worked|till date)", question):
                    value = af.get("total_organizations", "")
                elif _re.search(r"certificat|certified", question):
                    certs = [c.lower() for c in af.get("certifications", [])]
                    value = "Yes" if any(c and c in question for c in certs) else "No"
                elif _re.search(r"onsite|in.person|office", question):
                    work_preference = str(af.get("work_preference", "")).lower()
                    if work_preference in {"any", "onsite", "hybrid"}:
                        value = "Yes"
                    elif work_preference == "remote":
                        value = "No"
                else:
                    _append_qa_log(
                        qa_log,
                        question=question,
                        answer=None,
                        field_type="text",
                        source="manual_required",
                    )
                    return {
                        "success": False,
                        "error": f"Required question needs manual answer: {question[:160]}",
                        "qa_log": qa_log,
                        "unanswered_questions": [question[:500]],
                    }

                if not str(value).strip():
                    _append_qa_log(
                        qa_log,
                        question=question,
                        answer=None,
                        field_type="text",
                        source="missing_profile_value",
                    )
                    return {
                        "success": False,
                        "error": f"Required question needs manual answer: {question[:160]}",
                        "qa_log": qa_log,
                        "unanswered_questions": [question[:500]],
                    }

                if value:
                    # Click the contenteditable, clear it, type via keyboard
                    ce_el = await page.query_selector('div[contenteditable="true"].textArea, div[contenteditable="true"][data-placeholder]')
                    if ce_el:
                        await ce_el.click()
                        await page.wait_for_timeout(300)
                        # Select all + delete to clear any old text
                        await page.keyboard.press("Control+a")
                        await page.keyboard.press("Meta+a")
                        await page.keyboard.press("Delete")
                        await page.wait_for_timeout(200)
                        # Type the value character by character
                        await page.keyboard.type(str(value), delay=50)
                        await page.wait_for_timeout(500)
                        answered += 1
                        _append_qa_log(
                            qa_log,
                            question=question,
                            answer=value,
                            field_type="text",
                            source=(
                                "reviewed_answer"
                                if reviewed_answer is not None
                                else "profile_rule"
                            ),
                        )
                        logger.info("Chatbot: typed '%s' for Q: %s", value, question[:40])

            # === 3) STANDARD TEXT INPUTS (fallback for non-chatbot forms) ===
            elif not has_radios:
                await _autofill_fields(page, cfg, qa_log)

            # === 4) RESUME UPLOAD — only when question asks for it ===
            if cfg.resume_exists and any(w in question for w in ("resume", "cv", "upload", "attach")):
                uploaded = await _upload_resume(page, cfg.resume_path)
                if uploaded:
                    answered += 1

            await page.wait_for_timeout(1000)

            # === 5) CLICK SAVE ===
            # Naukri chatbot Save is: <div class="send"><div class="sendMsg">Save</div></div>
            # The parent div has "disabled" class until input has text.
            # First remove disabled class, then click.
            save_clicked = await page.evaluate("""() => {
                // Remove disabled from send container
                const sendContainer = document.querySelector('div.send, div[class*="sendMsgbtn_container"] div.send');
                if (sendContainer) {
                    sendContainer.classList.remove('disabled');
                }
                // Click the sendMsg div
                const sendMsg = document.querySelector('div.sendMsg');
                if (sendMsg) {
                    sendMsg.click();
                    return 'sendMsg';
                }
                // Also try clicking the container itself
                if (sendContainer) {
                    sendContainer.click();
                    return 'sendContainer';
                }
                // Fallback: any element with text "Save"
                const all = document.querySelectorAll('div, button, a, span');
                for (const el of all) {
                    if (el.offsetParent === null) continue;
                    const t = el.textContent.trim();
                    if (t === 'Save' || t === 'Submit' || t === 'Next') {
                        el.click();
                        return t;
                    }
                }
                return '';
            }""")
            if save_clicked:
                logger.info("Naukri: clicked %s", save_clicked)

        # Final check
        text = (await page.inner_text("body")).lower()
        if "already applied" in text:
            return {
                "success": True,
                "already_applied": True,
                "confirmation": "Already applied to this job on Naukri",
                "qa_log": qa_log,
            }
        if "application submitted" in text or "applied successfully" in text:
            return {"success": True, "confirmation": f"Naukri applied (answered {answered} questions)", "qa_log": qa_log}

        return {
            "success": False,
            "error": "Naukri flow ended without a submission confirmation; final state is uncertain",
            "qa_log": qa_log,
        }
    except Exception as exc:
        return {"success": False, "error": str(exc), "qa_log": qa_log}


async def _element_destination_url(page: Page, element: Any) -> str:
    """Return an element's usable destination URL without following it."""
    destination = await element.evaluate(r"""(el) => {
        const link = el.closest('a[href]') || el.querySelector?.('a[href]');
        const form = el.closest('form[action]');
        return link?.href
            || el.href
            || el.getAttribute('data-apply-url')
            || el.getAttribute('data-href')
            || el.getAttribute('data-url')
            || el.getAttribute('formaction')
            || form?.action
            || '';
    }""")
    if not destination or str(destination).lower().startswith("javascript:"):
        return page.url
    return urljoin(page.url, str(destination))


def _is_external_url(destination: str, platform_domains: tuple[str, ...]) -> bool:
    """Whether a usable http(s) destination leaves the platform's domains."""
    host = (urlparse(destination).hostname or "").lower()
    if not host:
        return False
    return not any(host == domain or host.endswith(f".{domain}") for domain in platform_domains)


async def _manual_external_result(page: Page, element: Any, platform: str) -> dict[str, Any]:
    destination = await _element_destination_url(page, element)
    return {
        "success": False,
        "manual_required": True,
        "external_url": destination,
        "error": f"External {platform} application saved for manual review",
        "qa_log": [],
    }


@_audited_applyer
async def _apply_wellfound(page: Page, cfg: AppConfig, cover_note: str) -> dict[str, Any]:
    """Apply on Wellfound."""
    qa_log: list[dict[str, Any]] = []
    try:
        apply_btn = await page.query_selector(
            "button[data-test='apply-button'], button[class*='apply'], a[class*='apply']"
        )
        if not apply_btn:
            return {"success": False, "error": "Apply button not found on Wellfound"}

        await apply_btn.click()
        await page.wait_for_timeout(2000)

        await _autofill_fields(page, cfg, qa_log)

        # Cover note
        if cover_note:
            textarea = await page.query_selector(
                "textarea[name*='cover'], textarea[placeholder*='cover'], textarea[data-test='cover-letter']"
            )
            if textarea:
                await textarea.fill(cover_note)
                _append_qa_log(
                    qa_log,
                    question="Cover note",
                    answer=cover_note,
                    field_type="textarea",
                    source="generated_cover_note",
                )

        # Upload resume
        file_input = await page.query_selector("input[type='file']")
        if file_input and cfg.resume_exists:
            await file_input.set_input_files(cfg.resume_path)
            await page.wait_for_timeout(1000)

        # Submit
        submit_btn = await page.query_selector(
            "button[type='submit'], button[data-test='submit-application']"
        )
        if submit_btn:
            await submit_btn.click()
            await page.wait_for_timeout(2000)

        text = (await page.inner_text("body")).lower()
        if "application submitted" in text or "successfully applied" in text or "already applied" in text:
            return {
                "success": True,
                "confirmation": "Wellfound application submitted",
                "qa_log": qa_log,
            }
        return {
            "success": False,
            "error": "Wellfound flow ended without confirmation",
            "qa_log": qa_log,
        }
    except Exception as exc:
        return {"success": False, "error": str(exc), "qa_log": qa_log}


@_audited_applyer
async def _apply_indeed(page: Page, cfg: AppConfig, cover_note: str) -> dict[str, Any]:
    """Apply on Indeed."""
    qa_log: list[dict[str, Any]] = []
    try:
        apply_btn = await page.query_selector(
            "button#indeedApplyButton, button[class*='apply'], a[class*='apply']"
        )
        if not apply_btn:
            return {"success": False, "error": "Apply button not found on Indeed"}

        destination = await _element_destination_url(page, apply_btn)
        button_text = ((await apply_btn.inner_text()) or "").lower()
        if (
            "company site" in button_text
            or "employer site" in button_text
            or _is_external_url(destination, ("indeed.com", "indeed.co.in"))
        ):
            return await _manual_external_result(page, apply_btn, "Indeed")

        await apply_btn.click()
        await page.wait_for_timeout(2000)

        # Fill name
        name_input = await page.query_selector("input[name*='name'], input[id*='name']")
        if name_input:
            current = await name_input.input_value()
            if not current.strip():
                await name_input.fill(cfg.name)
                _append_qa_log(
                    qa_log,
                    question="Full name",
                    answer=cfg.name,
                    field_type="text",
                    source="profile_identity",
                )

        # Fill email
        email_input = await page.query_selector("input[name*='email'], input[type='email']")
        if email_input:
            current = await email_input.input_value()
            if not current.strip():
                await email_input.fill(cfg.email)
                _append_qa_log(
                    qa_log,
                    question="Email address",
                    answer=cfg.email,
                    field_type="email",
                    source="profile_identity",
                )

        # Fill phone
        phone_input = await page.query_selector("input[name*='phone'], input[id*='phone']")
        if phone_input:
            current = await phone_input.input_value()
            if not current.strip():
                await phone_input.fill(cfg.phone)
                _append_qa_log(
                    qa_log,
                    question="Phone number",
                    answer=cfg.phone,
                    field_type="tel",
                    source="profile_identity",
                )

        await _autofill_fields(page, cfg, qa_log)

        # Upload resume
        file_input = await page.query_selector("input[type='file']")
        if file_input and cfg.resume_exists:
            await file_input.set_input_files(cfg.resume_path)
            await page.wait_for_timeout(1000)

        # Continue / Submit
        for _ in range(5):
            cont_btn = await page.query_selector(
                "button[id*='continue'], button[class*='continue'], button[type='submit']"
            )
            if cont_btn:
                await cont_btn.click()
                await page.wait_for_timeout(1500)
                await _autofill_fields(page, cfg, qa_log)
                text = (await page.inner_text("body")).lower()
                if any(phrase in text for phrase in (
                    "application submitted", "application has been submitted",
                    "successfully applied", "your application was sent",
                    "already applied",
                )):
                    return {
                        "success": True,
                        "confirmation": "Indeed application submitted",
                        "qa_log": qa_log,
                    }
            else:
                break

        return {
            "success": False,
            "error": "Indeed flow ended without confirmation",
            "qa_log": qa_log,
        }
    except Exception as exc:
        return {"success": False, "error": str(exc), "qa_log": qa_log}


def _hirist_ctc_value(value: Any) -> str:
    """Format a configured CTC value without inventing a unit."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    return raw if re.search(r"[a-z]", raw, re.IGNORECASE) else f"{raw} LPA"


def _hirist_experience_value(value: Any) -> str:
    """Render decimal years as a recruiter-friendly years/months answer."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        total_months = max(0, round(float(raw) * 12))
    except ValueError:
        return raw
    years, months = divmod(total_months, 12)
    parts: list[str] = []
    if years:
        parts.append(f"{years} year{'s' if years != 1 else ''}")
    if months:
        parts.append(f"{months} month{'s' if months != 1 else ''}")
    return " ".join(parts) or "0 years"


def _hirist_text_answer(question: str, cfg: AppConfig) -> str | None:
    """Return a truthful saved-profile answer for one Hirist question."""
    q = re.sub(r"\s+", " ", str(question or "")).strip().lower()
    af = cfg.autofill or {}

    combined_ctc = (
        ("cctc" in q and "ectc" in q)
        or ("current" in q and "expected" in q and "ctc" in q)
    )
    if combined_ctc:
        current = _hirist_ctc_value(af.get("current_ctc"))
        expected = str(af.get("expected_ctc_note", "")).strip()
        expected = expected or _hirist_ctc_value(af.get("expected_ctc"))
        if current and expected:
            return f"Current CTC: {current}; Expected CTC: {expected}"
        return None
    if "cctc" in q:
        return _hirist_ctc_value(af.get("current_ctc")) or None
    if "ectc" in q:
        expected = str(af.get("expected_ctc_note", "")).strip()
        return expected or _hirist_ctc_value(af.get("expected_ctc")) or None

    if "notice" in q and re.search(r"last working day|\blwd\b", q):
        notice = str(af.get("notice_period", "")).strip()
        last_working_day = str(af.get("last_working_day", "")).strip()
        if notice and last_working_day:
            return f"{notice} ({last_working_day})"
        return notice or last_working_day or None

    if re.search(r"\btotal\s+(?:work\s+|professional\s+)?experience\b", q):
        return _hirist_experience_value(af.get("total_experience")) or None

    exp_map = dict(
        sorted(
            ((str(k).lower(), v) for k, v in af.get("experience", {}).items()),
            key=lambda item: -len(item[0]),
        )
    )
    answer = _classify_linkedin_text_answer(q, af, exp_map, cfg)
    return str(answer).strip() if answer is not None and str(answer).strip() else None


async def _fill_hirist_mandatory_questions(
    page: Page,
    cfg: AppConfig,
    qa_log: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Fill visible Hirist text questions and report unknown required ones.

    Hirist currently renders question text outside the textarea itself, often
    without a useful ``name`` or ``aria-label``. The DOM scan chooses the
    nearest small ancestor containing the question and assigns a temporary
    marker so Playwright can fill the exact field. Unknown factual questions
    are returned for manual review and are never guessed.
    """
    fields = await page.evaluate(
        r"""() => {
            const visible = (el) => {
                const style = window.getComputedStyle(el);
                const rect = el.getBoundingClientRect();
                return style.visibility !== 'hidden' && style.display !== 'none'
                    && rect.width > 0 && rect.height > 0;
            };
            const clean = (value) => String(value || '').replace(/\s+/g, ' ').trim();
            const questionFor = (el) => {
                let label = clean(el.getAttribute('aria-label'));
                if (!label && el.id) {
                    const explicit = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
                    if (explicit) label = clean(explicit.innerText || explicit.textContent);
                }
                if (label) return label;
                let node = el.parentElement;
                let fallback = '';
                for (let depth = 0; node && depth < 7; depth += 1, node = node.parentElement) {
                    const text = clean(node.innerText || node.textContent);
                    if (!text || text.length > 900) continue;
                    fallback = text;
                    if (text.includes('?') || text.includes('*')) return text;
                }
                return fallback;
            };
            const selector = [
                'textarea',
                'input[type="text"]',
                'input[type="number"]',
                'input[type="email"]',
                'input[type="tel"]',
                'input:not([type])',
                '[contenteditable="true"]',
            ].join(',');
            return Array.from(document.querySelectorAll(selector))
                .filter(el => {
                    if (!visible(el)) return false;
                    const secretHint = [el.type, el.autocomplete, el.name, el.id]
                        .map(value => String(value || '')).join(' ');
                    return !/\b(?:password|otp|passcode|secret|captcha)\b|(?:verification|authentication)[-_\s]*code|one[-_\s]*time[-_\s]*code/i.test(secretHint);
                })
                .map((el, index) => {
                    const marker = String(index);
                    el.setAttribute('data-applypilot-hirist-field', marker);
                    const question = questionFor(el);
                    return {
                        marker,
                        question,
                        value: clean(el.value || el.textContent),
                        type: el.tagName === 'TEXTAREA'
                            ? 'textarea'
                            : (el.type || (el.isContentEditable ? 'contenteditable' : 'text')),
                        required: Boolean(
                            el.required
                            || el.getAttribute('aria-required') === 'true'
                            || /\*/.test(question)
                            || /mandatory\s+question/i.test(question)
                        ),
                    };
                })
                .filter(field => field.required || field.question.includes('?'));
        }"""
    )
    if qa_log is None:
        qa_log = []
    unanswered: list[str] = []
    for field in fields:
        question = re.sub(
            r"\b(?:enter your answer|\d+\s*characters?\s*left)\b",
            " ",
            str(field.get("question") or ""),
            flags=re.IGNORECASE,
        )
        question = re.sub(r"\s+", " ", question).strip()
        if _SENSITIVE_FORM_QUESTION.search(question):
            continue
        reviewed_answer = _reviewed_form_answer(cfg, question)
        if reviewed_answer is not None:
            locator = page.locator(
                f'[data-applypilot-hirist-field="{field["marker"]}"]'
            )
            try:
                if str(field.get("value") or "").strip() != reviewed_answer:
                    await locator.fill(reviewed_answer)
                _append_qa_log(
                    qa_log,
                    question=question,
                    answer=reviewed_answer,
                    field_type=field.get("type") or "text",
                    source="reviewed_answer",
                )
            except Exception as exc:
                logger.warning(
                    "Hirist: failed to reuse reviewed answer for %r: %s",
                    question,
                    exc,
                )
                unanswered.append(question or "Unlabelled mandatory question")
            continue
        if field.get("value"):
            _append_qa_log(
                qa_log,
                question=question,
                answer=field["value"],
                field_type=field.get("type") or "text",
                source="existing_value",
            )
            continue
        answer = _hirist_text_answer(question, cfg)
        if not answer:
            if field.get("required"):
                unanswered.append(question or "Unlabelled mandatory question")
            continue
        locator = page.locator(
            f'[data-applypilot-hirist-field="{field["marker"]}"]'
        )
        try:
            await locator.fill(answer)
            _append_qa_log(
                qa_log,
                question=question,
                answer=answer,
                field_type="text",
                source="profile_rule",
            )
        except Exception as exc:
            logger.warning("Hirist: failed to fill %r: %s", question, exc)
            if field.get("required"):
                unanswered.append(question or "Unlabelled mandatory question")

    # Preserve order while preventing duplicate labels from noisy containers.
    unanswered = list(dict.fromkeys(unanswered))
    for question in unanswered:
        _append_qa_log(
            qa_log,
            question=question,
            answer=None,
            field_type="text",
            source="manual_required",
        )
    return qa_log, unanswered


async def _hirist_confirmation_detected(page: Page) -> bool:
    """Return true only for explicit Hirist submission evidence."""
    text = (await page.inner_text("body")).lower()
    if any(
        phrase in text
        for phrase in (
            "application submitted",
            "successfully applied",
            "already applied",
            "application has been submitted",
        )
    ):
        return True
    applied = page.get_by_role(
        "button",
        name=re.compile(r"^\s*Applied\s*$", re.IGNORECASE),
    )
    if await applied.count() > 0:
        return await applied.first.is_visible()
    return bool(await page.query_selector("[data-track='applied-job']"))


async def _hirist_submit_control(page: Page):
    """Find the visible application-form submit, never a header/search form."""
    candidates = page.locator("button[type='submit'], button.submit")
    for index in range(await candidates.count()):
        candidate = candidates.nth(index)
        if not await candidate.is_visible() or not await candidate.is_enabled():
            continue
        text = (await candidate.inner_text()).strip()
        aria_label = str(await candidate.get_attribute("aria-label") or "").strip()
        label = text or aria_label
        if re.fullmatch(
            r"(?:submit|submit application|send application|apply now)",
            label,
            flags=re.IGNORECASE,
        ):
            return candidate
    return None


@_audited_applyer
async def _apply_hirist(page: Page, cfg: AppConfig, cover_note: str) -> dict[str, Any]:
    """Apply on Hirist.tech."""
    qa_log: list[dict[str, Any]] = []
    try:
        external_link = await page.query_selector(
            "a[data-track='apply-job'][href], a:has-text('Apply on company')"
        )
        if external_link:
            return await _manual_external_result(page, external_link, "Hirist")

        apply_btn = await page.query_selector("button[data-track='apply-job']")
        if not apply_btn:
            exact_apply = page.get_by_role(
                "button",
                name=re.compile(r"^\s*Apply\s*$", re.IGNORECASE),
            )
            if await exact_apply.count() > 0:
                apply_btn = exact_apply.first
        if not apply_btn:
            return {"success": False, "error": "Apply button not found on Hirist"}

        await apply_btn.click()
        await page.wait_for_timeout(2000)

        # Some Hirist listings are true one-click applications. Check for
        # explicit evidence before assuming a questionnaire must exist.
        if await _hirist_confirmation_detected(page):
            return {
                "success": True,
                "confirmation": "Hirist application submitted",
                "qa_log": [],
            }

        qa_log, unanswered = await _fill_hirist_mandatory_questions(
            page, cfg, qa_log
        )
        if unanswered:
            questions = "; ".join(unanswered[:5])
            return {
                "success": False,
                "manual_required": True,
                "external_url": page.url,
                "reason": f"Hirist requires manual answers: {questions}",
                "error": f"Hirist requires manual answers: {questions}",
                "unanswered_questions": unanswered,
                "qa_log": qa_log,
            }

        # Upload resume
        file_input = await page.query_selector("input[type='file']")
        if file_input and cfg.resume_exists:
            await file_input.set_input_files(cfg.resume_path)
            await page.wait_for_timeout(1000)

        # Submit
        submit_btn = await _hirist_submit_control(page)
        if not submit_btn:
            return {
                "success": False,
                "manual_required": True,
                "external_url": page.url,
                "reason": "Hirist application form has no supported Submit button",
                "error": "Hirist application form has no supported Submit button",
                "qa_log": qa_log,
            }
        await submit_btn.click()
        await page.wait_for_timeout(3000)

        if await _hirist_confirmation_detected(page):
            return {
                "success": True,
                "confirmation": "Hirist application submitted",
                "qa_log": qa_log,
            }
        return {
            "success": False,
            "error": "Hirist form remained open after Submit; no confirmation was detected",
            "qa_log": qa_log,
        }
    except Exception as exc:
        return {"success": False, "error": str(exc), "qa_log": qa_log}


@_audited_applyer
async def _apply_glassdoor(page: Page, cfg: AppConfig, cover_note: str) -> dict[str, Any]:
    """Apply on Glassdoor."""
    qa_log: list[dict[str, Any]] = []
    try:
        # Glassdoor has "Easy Apply" and "Apply on employer site"
        # Only do Easy Apply
        easy_btn = await page.query_selector(
            "button[data-test='applyButton']:has-text('Easy Apply'), "
            "button[class*='EasyApply'], "
            "button:has-text('Easy Apply')"
        )
        if not easy_btn:
            # Check if it's an external apply
            ext_btn = await page.query_selector(
                "button:has-text('Apply on employer site'), "
                "a:has-text('Apply on employer site')"
            )
            if ext_btn:
                return await _manual_external_result(page, ext_btn, "Glassdoor")
            return {"success": False, "error": "No Easy Apply button found on Glassdoor"}

        destination = await _element_destination_url(page, easy_btn)
        if _is_external_url(destination, ("glassdoor.com", "glassdoor.co.in")):
            return await _manual_external_result(page, easy_btn, "Glassdoor")

        await easy_btn.click()
        await page.wait_for_timeout(3000)

        # Auto-fill form fields
        filled = await _autofill_fields(page, cfg, qa_log)

        # Upload resume if prompted
        if cfg.resume_exists:
            await _upload_resume(page, cfg.resume_path)

        # Multi-step: click Next/Submit up to 5 times
        for _ in range(5):
            text = (await page.inner_text("body")).lower()
            if any(phrase in text for phrase in (
                "application submitted", "application has been submitted",
                "successfully applied", "your application was sent", "already applied",
            )):
                return {
                    "success": True,
                    "confirmation": "Glassdoor Easy Apply submitted",
                    "qa_log": qa_log,
                }

            await _autofill_fields(page, cfg, qa_log)
            if cfg.resume_exists:
                await _upload_resume(page, cfg.resume_path)

            submit = await page.query_selector(
                "button:has-text('Submit'), button:has-text('Next'), "
                "button:has-text('Continue'), button[type='submit']"
            )
            if submit and await submit.is_visible():
                await submit.click()
                await page.wait_for_timeout(2500)
            else:
                break

        return {
            "success": False,
            "error": f"Glassdoor flow ended without confirmation (autofilled {filled} fields)",
            "qa_log": qa_log,
        }
    except Exception as exc:
        return {"success": False, "error": str(exc), "qa_log": qa_log}


@_audited_applyer
async def _apply_instahyre(page: Page, cfg: AppConfig, cover_note: str) -> dict[str, Any]:
    """Apply on Instahyre — mostly one-click 'Apply' or 'Interested'."""
    qa_log: list[dict[str, Any]] = []
    try:
        apply_btn = await page.query_selector(
            "button:has-text('Apply'), button:has-text('Interested'), "
            "button[class*='apply'], a[class*='apply'], "
            "button:has-text('I am interested')"
        )
        if not apply_btn:
            return {"success": False, "error": "Apply button not found on Instahyre"}

        destination = await _element_destination_url(page, apply_btn)
        button_text = ((await apply_btn.inner_text()) or "").lower()
        if (
            "company site" in button_text
            or "external" in button_text
            or _is_external_url(destination, ("instahyre.com",))
        ):
            return await _manual_external_result(page, apply_btn, "Instahyre")

        await apply_btn.click()
        await page.wait_for_timeout(3000)

        # Auto-fill any form that appears
        filled = await _autofill_fields(page, cfg, qa_log)

        # Upload resume if prompted
        if cfg.resume_exists:
            await _upload_resume(page, cfg.resume_path)

        # Click submit/confirm if present
        for _ in range(3):
            submit = await page.query_selector(
                "button:has-text('Submit'), button:has-text('Confirm'), "
                "button:has-text('Apply'), button[type='submit']"
            )
            if submit and await submit.is_visible():
                await submit.click()
                await page.wait_for_timeout(2000)
                await _autofill_fields(page, cfg, qa_log)
            else:
                break

        text = (await page.inner_text("body")).lower()
        if any(phrase in text for phrase in (
            "successfully applied", "application submitted", "application sent",
            "already applied", "interest sent", "profile shared",
        )):
            return {
                "success": True,
                "confirmation": "Instahyre application submitted",
                "qa_log": qa_log,
            }

        applied_button = await page.query_selector(
            "button:disabled:has-text('Applied'), button:disabled:has-text('Interested')"
        )
        if applied_button:
            return {
                "success": True,
                "confirmation": "Instahyre application submitted",
                "qa_log": qa_log,
            }

        return {
            "success": False,
            "error": f"Instahyre flow ended without confirmation (autofilled {filled} fields)",
            "qa_log": qa_log,
        }
    except Exception as exc:
        return {"success": False, "error": str(exc), "qa_log": qa_log}


@_audited_applyer
async def _apply_cutshort(page: Page, cfg: AppConfig, cover_note: str) -> dict[str, Any]:
    """Apply on Cutshort — one-click 'Apply' with optional questions."""
    qa_log: list[dict[str, Any]] = []
    try:
        apply_btn = await page.query_selector(
            "button:has-text('Apply'), button[class*='apply'], "
            "a:has-text('Apply'), button:has-text('I\\'m interested')"
        )
        if not apply_btn:
            return {"success": False, "error": "Apply button not found on Cutshort"}

        destination = await _element_destination_url(page, apply_btn)
        button_text = ((await apply_btn.inner_text()) or "").lower()
        if (
            "company site" in button_text
            or "external" in button_text
            or _is_external_url(destination, ("cutshort.io",))
        ):
            return await _manual_external_result(page, apply_btn, "Cutshort")

        await apply_btn.click()
        await page.wait_for_timeout(3000)

        # Auto-fill any form that appears
        filled = await _autofill_fields(page, cfg, qa_log)

        # Upload resume if prompted
        if cfg.resume_exists:
            await _upload_resume(page, cfg.resume_path)

        # Multi-step: submit through any questionnaire
        for _ in range(5):
            text = (await page.inner_text("body")).lower()
            if any(phrase in text for phrase in (
                "application submitted", "application has been submitted",
                "successfully applied", "application sent", "already applied",
            )):
                return {
                    "success": True,
                    "confirmation": "Cutshort application submitted",
                    "qa_log": qa_log,
                }

            await _autofill_fields(page, cfg, qa_log)
            if cfg.resume_exists:
                await _upload_resume(page, cfg.resume_path)

            submit = await page.query_selector(
                "button:has-text('Submit'), button:has-text('Next'), "
                "button:has-text('Apply'), button[type='submit']"
            )
            if submit and await submit.is_visible():
                await submit.click()
                await page.wait_for_timeout(2500)
            else:
                break

        text = (await page.inner_text("body")).lower()
        if any(phrase in text for phrase in (
            "successfully applied", "application submitted", "application sent",
            "already applied", "interest sent",
        )):
            return {
                "success": True,
                "confirmation": "Cutshort application submitted",
                "qa_log": qa_log,
            }

        applied_button = await page.query_selector(
            "button:disabled:has-text('Applied'), button:disabled:has-text('Interested')"
        )
        if applied_button:
            return {
                "success": True,
                "confirmation": "Cutshort application submitted",
                "qa_log": qa_log,
            }

        return {
            "success": False,
            "error": f"Cutshort flow ended without confirmation (autofilled {filled} fields)",
            "qa_log": qa_log,
        }
    except Exception as exc:
        return {"success": False, "error": str(exc), "qa_log": qa_log}


PLATFORM_APPLYERS = {
    "linkedin": _apply_linkedin,
    "naukri": _apply_naukri,
    "wellfound": _apply_wellfound,
    "indeed": _apply_indeed,
    "hirist": _apply_hirist,
    "glassdoor": _apply_glassdoor,
    "instahyre": _apply_instahyre,
    "cutshort": _apply_cutshort,
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def apply_job(
    job_url: str,
    platform: str,
    cover_note: str = "",
    job_title: str = "",
    company: str = "",
    match_score: float = 0.0,
) -> dict[str, Any]:
    """
    Automate a single job application.
    Returns {success, error?, confirmation?}.
    """
    platform = platform.lower().strip()
    if platform not in PLATFORM_APPLYERS:
        return {
            "success": False,
            "error": f"Unsupported platform: {platform}",
            "qa_log": [],
        }

    cfg = load_config()
    if not cfg.resume_exists:
        return {
            "success": False,
            "error": "Resume file not found. Set 'resume_path' in ~/.job-apply-mcp/config.json",
            "qa_log": [],
        }

    async with async_playwright() as pw:
        # LinkedIn needs persistent browser profile for auth
        if platform == "linkedin":
            profile_dir = str(BROWSER_PROFILES_DIR / "linkedin")
            Path(profile_dir).mkdir(parents=True, exist_ok=True)
            BROWSER_PROFILES_DIR.chmod(0o700)
            Path(profile_dir).chmod(0o700)
            context = await pw.firefox.launch_persistent_context(
                profile_dir, headless=cfg.headless,
                viewport={"width": 1280, "height": 800},
            )
            page = context.pages[0] if context.pages else await context.new_page()
            is_persistent = True

            # Navigate directly to the job posting — confirmed working
            # reliably via live testing. The previous search-page-with-
            # currentJobId redirect was unnecessary and made the Easy
            # Apply button/modal detection unreliable.
            await page.goto(job_url, wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_timeout(3000)
        else:
            browser = await pw.firefox.launch(headless=cfg.headless)
            context = await browser.new_context(
                user_agent=get_user_agent(),
                viewport={"width": 1280, "height": 800},
                locale="en-IN",
                timezone_id="Asia/Kolkata",
            )
            await load_cookies(context, platform)
            page = await context.new_page()
            is_persistent = False

            await page.goto(job_url, wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_timeout(3000)

        if await _detect_captcha(page):
            await context.close() if is_persistent else await browser.close()
            return {
                "success": False,
                "error": (
                    f"CAPTCHA detected on {platform}. "
                    "Please run save_session to log in manually, then retry."
                ),
                "captcha": True,
                "qa_log": [],
            }

        applyer = PLATFORM_APPLYERS[platform]
        result = _finalize_apply_result(await applyer(page, cfg, cover_note))

        # Save cookies after apply (non-LinkedIn only)
        if not is_persistent:
            try:
                await save_cookies_from_context(context, platform)
            except Exception:
                pass

        if is_persistent:
            await context.close()
        else:
            await browser.close()

    # Track in DB
    status = (
        "applied"
        if result.get("success")
        else "manual_required"
        if result.get("manual_required")
        else "failed"
    )
    try:
        record_application(
            job_title=job_title or "Unknown",
            company=company or "Unknown",
            platform=platform,
            job_url=job_url,
            status=status,
            confirmation=result.get("confirmation"),
            cover_note=cover_note or None,
            match_score=match_score,
        )
    except Exception as exc:
        logger.warning("Failed to record application: %s", exc)

    return result


async def _apply_in_tab(
    context,
    job_url: str,
    platform: str,
    cfg: AppConfig,
    cover_note: str = "",
    *,
    preview_callback: Callable[[bytes], Awaitable[None] | None] | None = None,
) -> dict[str, Any]:
    """Apply to a single job using a new tab in an existing browser context."""
    page = await context.new_page()
    preview_task: asyncio.Task[None] | None = None
    try:
        # Navigate directly to the job posting for all platforms, including
        # LinkedIn — confirmed reliable via live testing (see apply_job).
        await page.goto(job_url, wait_until="domcontentloaded", timeout=25_000)
        if preview_callback is not None:
            preview_task = asyncio.create_task(
                _capture_preview_loop(page, preview_callback)
            )
        await page.wait_for_timeout(2000 if platform != "linkedin" else 3000)

        if await _detect_captcha(page):
            return {
                "success": False,
                "error": "CAPTCHA detected",
                "captcha": True,
                "qa_log": [],
            }

        applyer = PLATFORM_APPLYERS.get(platform)
        if not applyer:
            return {
                "success": False,
                "error": f"Unsupported platform: {platform}",
                "qa_log": [],
            }

        result = _finalize_apply_result(await applyer(page, cfg, cover_note))
        if preview_callback is not None:
            await _emit_preview_frame(page, preview_callback)
        return result
    except Exception as exc:
        return {"success": False, "error": str(exc), "qa_log": []}
    finally:
        if preview_task is not None:
            preview_task.cancel()
            try:
                await preview_task
            except asyncio.CancelledError:
                pass
        await page.close()


def _preview_interval_seconds() -> float:
    raw = os.getenv("JOB_APPLY_PREVIEW_INTERVAL_SECONDS", "1.0")
    try:
        return min(5.0, max(0.5, float(raw)))
    except ValueError:
        return 1.0


async def _emit_preview_frame(
    page: Page,
    callback: Callable[[bytes], Awaitable[None] | None],
) -> None:
    """Capture one viewport frame without affecting the application flow."""
    try:
        frame = await page.screenshot(
            type="jpeg",
            quality=55,
            full_page=False,
            animations="disabled",
            caret="hide",
            timeout=5_000,
        )
        result = callback(frame)
        if inspect.isawaitable(result):
            await result
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("Could not update live application preview", exc_info=True)


async def _capture_preview_loop(
    page: Page,
    callback: Callable[[bytes], Awaitable[None] | None],
) -> None:
    while True:
        await _emit_preview_frame(page, callback)
        await asyncio.sleep(_preview_interval_seconds())


async def bulk_apply(
    jobs: list[dict[str, Any]],
    max_applications: int = 10,
    dry_run: bool = True,
    max_per_company: int | None = 10,
    company_window_days: int = 1,
    form_answer_rules: dict[str, str] | None = None,
    resume_path: str | None = None,
    headless: bool | None = None,
    progress_callback: Callable[[dict[str, Any]], Awaitable[None] | None]
    | None = None,
    preview_callback: Callable[
        [bytes, dict[str, Any]], Awaitable[None] | None
    ] | None = None,
) -> dict[str, Any]:
    """
    Apply to multiple jobs using a SINGLE browser session for speed.
    Delay between applications is 5-15 seconds.

    *max_per_company* caps how many roles go to one company (default 10).
    Staffing firms repost near-identical roles under separate URLs, so
    without a cap one recruiter can receive several applications, which
    reads as spam. The count is seeded from applications already recorded
    in the last *company_window_days* days, so the cap holds across
    consecutive batches rather than resetting each run. Pass None to
    disable.
    """
    applied: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    manual_required: list[dict[str, Any]] = []

    # Pre-filter before launching browser
    avoid_companies = [c.strip().lower() for c in load_config().autofill.get("avoid_companies", []) if c.strip()]
    per_company: dict[str, int] = {}
    to_apply: list[dict[str, Any]] = []
    selected_count = 0
    for job in jobs:
        if selected_count >= max_applications:
            break
        url = job.get("apply_url", "")
        platform = job.get("platform", "")
        if not url or not platform:
            skipped.append({**job, "reason": "Missing URL or platform"})
            continue
        if job.get("apply_mode") == "external":
            external_url = job.get("external_apply_url") or url
            manual_job = {
                **job,
                "manual_required": True,
                "external_url": external_url,
                "reason": "External application — saved for manual apply",
            }
            manual_required.append(manual_job)
            try:
                mark_saved_job_by_url(
                    url,
                    "manual_required",
                    external_url=external_url,
                    apply_mode="external",
                )
            except Exception as exc:
                logger.warning("Failed to mark external job in MySQL: %s", exc)
            continue
        if is_already_applied(url):
            skipped.append({**job, "reason": "Already applied"})
            continue
        company = job.get("company", "").strip().lower()
        if company and any(ac in company or company in ac for ac in avoid_companies):
            skipped.append({**job, "reason": "Current/previous employer — excluded"})
            continue
        if max_per_company is not None and company:
            if company not in per_company:
                # Seed from history so the cap spans batches, not just this one.
                per_company[company] = count_recent_applications_for_company(
                    job.get("company", ""), company_window_days
                )
            if per_company[company] >= max_per_company:
                skipped.append({
                    **job,
                    "reason": (
                        f"Company cap reached — already {per_company[company]} "
                        f"application(s) to this company in the last "
                        f"{company_window_days}d (max {max_per_company})"
                    ),
                })
                continue
        # Count before the dry_run branch so a preview reflects the same
        # selection a real run would make.
        if company:
            per_company[company] = per_company.get(company, 0) + 1
        selected_count += 1
        if dry_run:
            applied.append({**job, "dry_run": True})
            continue
        to_apply.append(job)

    if not to_apply or dry_run:
        # Nothing to actually apply to, or dry run already handled above
        pass
    else:
        cfg = load_config()
        if form_answer_rules:
            cfg.autofill = dict(cfg.autofill or {})
            cfg.autofill["_reviewed_form_answers"] = {
                str(question): str(answer)
                for question, answer in form_answer_rules.items()
                if str(question).strip() and str(answer).strip()
            }
        # Web batches select a versioned resume from the database. Override
        # this in-memory config instance only; never rewrite config.json.
        if resume_path:
            cfg.resume_path = str(resume_path)
        browser_headless = cfg.headless if headless is None else bool(headless)
        if not cfg.resume_exists:
            return {
                "summary": {"error": "Resume not found"},
                "applied": [], "skipped": skipped, "failed": [],
                "manual_required": manual_required,
            }

        # Split jobs: LinkedIn (persistent profile) vs others (shared context)
        linkedin_jobs = [j for j in to_apply if j.get("platform") == "linkedin"]
        other_jobs = [j for j in to_apply if j.get("platform") != "linkedin"]
        started_count = 0

        async def _process_job(context, job, idx, total):
            nonlocal started_count
            url = job["apply_url"]
            plat = job["platform"]
            title = job.get("title", "Unknown")
            company = job.get("company", "Unknown")
            started_count += 1
            position = started_count
            overall_total = len(to_apply)
            logger.info(
                "[%d/%d] Applying: %s @ %s",
                position,
                overall_total,
                title,
                company,
            )

            progress = {
                "job_match_id": job.get("job_match_id") or job.get("id"),
                "platform": plat,
                "title": title,
                "company": company,
                "location": job.get("location"),
                "apply_url": url,
                "position": position,
                "total": overall_total,
            }
            if progress_callback is not None:
                try:
                    callback_result = progress_callback(progress)
                    if inspect.isawaitable(callback_result):
                        await callback_result
                except Exception:
                    # Activity reporting must never interrupt the actual
                    # application attempt. Outcome persistence remains the
                    # authoritative terminal audit trail.
                    logger.warning(
                        "Application progress callback failed for %s",
                        url,
                        exc_info=True,
                    )

            if preview_callback is not None:
                async def emit_preview(frame: bytes) -> None:
                    callback_result = preview_callback(frame, progress)
                    if inspect.isawaitable(callback_result):
                        await callback_result

                result = await _apply_in_tab(
                    context,
                    url,
                    plat,
                    cfg,
                    job.get("cover_note", ""),
                    preview_callback=emit_preview,
                )
            else:
                result = await _apply_in_tab(
                    context, url, plat, cfg, job.get("cover_note", ""),
                )
            if result.get("manual_required"):
                external_url = result.get("external_url") or url
                manual_required.append({**job, **result})
                try:
                    mark_saved_job_by_url(
                        url,
                        "manual_required",
                        external_url=external_url,
                        apply_mode="external",
                    )
                except Exception as exc:
                    logger.warning("Failed to mark manual job in MySQL: %s", exc)
                return
            status = "applied" if result.get("success") else "failed"
            try:
                record_application(
                    job_title=title, company=company, platform=plat,
                    job_url=url, status=status,
                    confirmation=result.get("confirmation"),
                    cover_note=job.get("cover_note") or None,
                    match_score=job.get("match_score", 0),
                    job_location=job.get("location"),
                    salary=job.get("salary"),
                    description=job.get("description"),
                    posted_days_ago=job.get("posted_days_ago"),
                )
            except Exception as exc:
                logger.warning("Failed to record application in MySQL: %s", exc)
            if result.get("success"):
                applied.append({**job, **result})
            else:
                failed.append({**job, **result})

        async with async_playwright() as pw:
            # --- LinkedIn jobs: persistent browser profile ---
            if linkedin_jobs:
                profile_dir = str(BROWSER_PROFILES_DIR / "linkedin")
                Path(profile_dir).mkdir(parents=True, exist_ok=True)
                BROWSER_PROFILES_DIR.chmod(0o700)
                Path(profile_dir).chmod(0o700)
                li_ctx = await pw.firefox.launch_persistent_context(
                    profile_dir, headless=browser_headless,
                    viewport={"width": 1280, "height": 800},
                )
                for i, job in enumerate(linkedin_jobs):
                    await _process_job(li_ctx, job, i, len(linkedin_jobs))
                    if i < len(linkedin_jobs) - 1:
                        await asyncio.sleep(random.uniform(20, 30))
                await li_ctx.close()

            # --- Other platform jobs: shared context ---
            if other_jobs:
                browser = await pw.firefox.launch(headless=browser_headless)
                context = await browser.new_context(
                    user_agent=get_user_agent(),
                    viewport={"width": 1280, "height": 800},
                    locale="en-IN",
                    timezone_id="Asia/Kolkata",
                )
                platforms_loaded = set()
                for job in other_jobs:
                    p = job.get("platform", "")
                    if p and p not in platforms_loaded:
                        await load_cookies(context, p)
                        platforms_loaded.add(p)

                for i, job in enumerate(other_jobs):
                    await _process_job(context, job, i, len(other_jobs))
                    if i < len(other_jobs) - 1:
                        delay = random.uniform(20, 30)
                        await asyncio.sleep(delay)

                # Save cookies once at end
                for p in platforms_loaded:
                    try:
                        await save_cookies_from_context(context, p)
                    except Exception:
                        pass

                await browser.close()

    return {
        "summary": {
            "total_processed": len(applied) + len(skipped) + len(failed) + len(manual_required),
            "applied": 0 if dry_run else len(applied),
            "previewed": len(applied) if dry_run else 0,
            "skipped": len(skipped),
            "failed": len(failed),
            "manual_required": len(manual_required),
            "dry_run": dry_run,
        },
        "applied": applied,
        "skipped": skipped,
        "failed": failed,
        "manual_required": manual_required,
    }
