from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock

from config import AppConfig
from tools.apply import (
    _append_qa_log,
    _apply_wellfound,
    _autofill_fields,
    _finalize_apply_result,
    _option_answers_match,
    _option_matching_answer,
)


def config() -> AppConfig:
    return AppConfig(
        name="Candidate",
        email="candidate@example.test",
        phone="0000000000",
        location="Gurugram, India",
        autofill={
            "current_title": "Software Engineer",
            "total_experience": 2.25,
            "experience": {"python": 2},
            "preferred_locations": ["Gurugram"],
        },
    )


class FormAnswerLogTests(unittest.TestCase):
    def test_corrected_select_never_falls_back_to_an_empty_option(self) -> None:
        self.assertIsNone(
            _option_matching_answer(
                ["", "Select an option", "Choose"],
                "A value that is not offered",
            )
        )

    def test_corrected_select_no_does_not_match_not_applicable(self) -> None:
        self.assertIsNone(
            _option_matching_answer(
                ["", "Select an option", "Not applicable"],
                "No",
            )
        )
        self.assertEqual(
            _option_matching_answer(["True", "False"], "No"),
            "False",
        )

    def test_corrected_radio_no_rejects_blank_and_unrelated_options(self) -> None:
        self.assertFalse(_option_answers_match("", "No"))
        self.assertFalse(_option_answers_match("Not applicable", "No"))
        self.assertTrue(_option_answers_match("False", "No"))

    def test_sensitive_answers_are_redacted_and_duplicates_are_removed(self) -> None:
        qa_log = []
        for _ in range(2):
            _append_qa_log(
                qa_log,
                question="Enter the OTP verification code",
                answer="123456",
                field_type="text",
                source="profile_rule",
            )

        self.assertEqual(len(qa_log), 1)
        self.assertIsNone(qa_log[0]["answer"])
        self.assertEqual(qa_log[0]["status"], "redacted")
        self.assertEqual(qa_log[0]["source"], "profile_rule")

    def test_unanswered_entries_are_exposed_as_unanswered_questions(self) -> None:
        result = _finalize_apply_result(
            {
                "success": False,
                "qa_log": [
                    {
                        "question": "Describe a production incident",
                        "answer": None,
                        "type": "textarea",
                        "source": "manual_required",
                    }
                ],
            }
        )

        self.assertEqual(
            result["unanswered_questions"],
            ["Describe a production incident"],
        )
        self.assertEqual(result["qa_log"][0]["type"], "textarea")
        self.assertEqual(result["qa_log"][0]["source"], "manual_required")

    def test_metadata_variants_survive_finalization(self) -> None:
        result = _finalize_apply_result(
            {
                "qa_log": [
                    {
                        "question": "Expected compensation",
                        "answer": "14 LPA",
                        "field_type": "select",
                        "answer_source": "candidate_profile",
                        "answer_status": "answered",
                        "confidence": "0.85",
                    }
                ]
            }
        )

        self.assertEqual(result["qa_log"][0]["type"], "select")
        self.assertEqual(
            result["qa_log"][0]["source"], "candidate_profile"
        )
        self.assertEqual(result["qa_log"][0]["status"], "answered")
        self.assertEqual(result["qa_log"][0]["confidence"], "0.85")

    def test_secret_field_type_is_redacted_even_with_generic_label(self) -> None:
        qa_log = []
        _append_qa_log(
            qa_log,
            question="Code",
            answer="123456",
            field_type="one-time-code",
            source="existing_value",
        )

        self.assertIsNone(qa_log[0]["answer"])
        self.assertEqual(qa_log[0]["status"], "redacted")

        _append_qa_log(
            qa_log,
            question="AuthenticationCode",
            answer="654321",
            field_type="text",
            source="existing_value",
        )
        self.assertIsNone(qa_log[1]["answer"])
        self.assertEqual(qa_log[1]["status"], "redacted")


class AutofillCaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_incompatible_reviewed_option_requires_manual_review(self) -> None:
        page = MagicMock()
        page.evaluate = AsyncMock(
            return_value={
                "filled": 0,
                "qa": [
                    {
                        "question": "Are you willing to relocate?",
                        "answer": None,
                        "type": "select",
                        "source": "reviewed_answer_incompatible",
                    }
                ],
            }
        )
        qa_log = []

        with self.assertRaisesRegex(RuntimeError, "corrected answer"):
            await _autofill_fields(page, config(), qa_log)

        self.assertEqual(qa_log[0]["source"], "reviewed_answer_incompatible")

    async def test_incompatible_reviewed_radio_requires_manual_review(self) -> None:
        page = MagicMock()
        page.evaluate = AsyncMock(
            return_value={
                "filled": 0,
                "qa": [
                    {
                        "question": "Are you willing to relocate?",
                        "answer": None,
                        "type": "radio",
                        "source": "reviewed_answer_incompatible",
                    }
                ],
            }
        )
        qa_log = []

        with self.assertRaisesRegex(RuntimeError, "corrected answer"):
            await _autofill_fields(page, config(), qa_log)

        self.assertEqual(qa_log[0]["type"], "radio")
        self.assertEqual(qa_log[0]["source"], "reviewed_answer_incompatible")

    async def test_returns_integer_and_accumulates_actual_chosen_values(self) -> None:
        page = MagicMock()
        page.evaluate = AsyncMock(
            return_value={
                "filled": 3,
                "qa": [
                    {
                        "question": "Years of Python experience",
                        "answer": "2",
                        "type": "text",
                        "source": "experience_rule",
                    },
                    {
                        "question": "Preferred location",
                        "answer": "Gurugram",
                        "type": "select",
                        "source": "profile_rule",
                    },
                    {
                        "question": "Work authorization",
                        "answer": "Yes",
                        "type": "radio",
                        "source": "profile_rule",
                    },
                    {
                        "question": "Account password",
                        "answer": "do-not-save",
                        "type": "text",
                        "source": "profile_rule",
                    },
                ],
            }
        )
        qa_log = []

        filled = await _autofill_fields(page, config(), qa_log)

        self.assertEqual(filled, 3)
        self.assertEqual(
            [entry["answer"] for entry in qa_log[:3]],
            ["2", "Gurugram", "Yes"],
        )
        self.assertEqual(
            [entry["type"] for entry in qa_log[:3]],
            ["text", "select", "radio"],
        )
        self.assertIsNone(qa_log[3]["answer"])
        self.assertEqual(qa_log[3]["status"], "redacted")

    async def test_legacy_integer_result_remains_supported(self) -> None:
        page = MagicMock()
        page.evaluate = AsyncMock(return_value=4)

        self.assertEqual(await _autofill_fields(page, config(), []), 4)

    async def test_platform_failure_still_has_qa_contract(self) -> None:
        page = MagicMock()
        page.query_selector = AsyncMock(return_value=None)

        result = await _apply_wellfound(page, config(), "")

        self.assertFalse(result["success"])
        self.assertEqual(result["qa_log"], [])


if __name__ == "__main__":
    unittest.main()
