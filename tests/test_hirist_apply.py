from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from config import AppConfig
from tools.apply import (
    _apply_hirist,
    _fill_hirist_mandatory_questions,
    _hirist_submit_control,
    _hirist_text_answer,
)


def config() -> AppConfig:
    return AppConfig(
        name="Candidate",
        email="candidate@example.test",
        phone="0000000000",
        location="Gurugram, India",
        autofill={
            "notice_period": "30 days",
            "last_working_day": "Currently Working",
            "current_ctc": "7.5",
            "expected_ctc": "14",
            "total_experience": "2.25",
            "experience": {"python": 2},
        },
    )


class HiristAnswerTests(unittest.TestCase):
    def test_known_hirist_questions_use_saved_profile_values(self) -> None:
        cfg = config()

        self.assertEqual(
            _hirist_text_answer(
                "What is your official notice period or Last working day?*",
                cfg,
            ),
            "30 days (Currently Working)",
        )
        self.assertEqual(
            _hirist_text_answer("What is your CCTC & ECTC?*", cfg),
            "Current CTC: 7.5 LPA; Expected CTC: 14 LPA",
        )
        self.assertEqual(
            _hirist_text_answer("What is your total experience?*", cfg),
            "2 years 3 months",
        )

    def test_unknown_factual_question_is_not_guessed(self) -> None:
        self.assertIsNone(
            _hirist_text_answer(
                "What active government security clearance do you hold?*",
                config(),
            )
        )


class HiristFormTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_answer_is_kept_in_the_audit_log(self) -> None:
        page = MagicMock()
        page.evaluate = AsyncMock(
            return_value=[
                {
                    "marker": "0",
                    "question": "What is your notice period?*",
                    "value": "60 days",
                    "type": "text",
                    "required": True,
                },
                {
                    "marker": "1",
                    "question": "Phone verification code*",
                    "value": "123456",
                    "type": "text",
                    "required": True,
                },
            ]
        )

        qa_log, unanswered = await _fill_hirist_mandatory_questions(
            page,
            config(),
        )

        self.assertEqual(unanswered, [])
        self.assertEqual(len(qa_log), 1)
        self.assertEqual(qa_log[0]["answer"], "60 days")
        self.assertEqual(qa_log[0]["source"], "existing_value")
        page.locator.assert_not_called()

    async def test_fills_known_fields_and_reports_unknown_mandatory_field(self) -> None:
        fields = [
            {
                "marker": "0",
                "question": "What is your official notice period or Last working day?* Enter your answer 500 characters left",
                "value": "",
                "required": True,
            },
            {
                "marker": "1",
                "question": "What is your CCTC & ECTC?*",
                "value": "",
                "required": True,
            },
            {
                "marker": "2",
                "question": "What is your total experience?*",
                "value": "",
                "required": True,
            },
            {
                "marker": "3",
                "question": "What active security clearance do you hold?*",
                "value": "",
                "required": True,
            },
        ]
        page = MagicMock()
        page.evaluate = AsyncMock(return_value=fields)
        filled: dict[str, str] = {}

        def locator(selector: str):
            marker = selector.split('="', 1)[1].split('"', 1)[0]
            field = MagicMock()

            async def fill(value: str) -> None:
                filled[marker] = value

            field.fill = fill
            return field

        page.locator.side_effect = locator

        qa_log, unanswered = await _fill_hirist_mandatory_questions(
            page,
            config(),
        )

        self.assertEqual(
            filled,
            {
                "0": "30 days (Currently Working)",
                "1": "Current CTC: 7.5 LPA; Expected CTC: 14 LPA",
                "2": "2 years 3 months",
            },
        )
        self.assertEqual(len(qa_log), 4)
        self.assertEqual(
            qa_log[-1],
            {
                "question": "What active security clearance do you hold?*",
                "answer": None,
                "type": "text",
                "source": "manual_required",
                "status": "unanswered",
            },
        )
        self.assertEqual(
            unanswered,
            ["What active security clearance do you hold?*"],
        )

    async def test_unknown_required_question_routes_manual_without_submit(self) -> None:
        apply_button = MagicMock()
        apply_button.click = AsyncMock()
        page = MagicMock()
        page.url = "https://www.hirist.tech/j/example"
        page.wait_for_timeout = AsyncMock()
        page.inner_text = AsyncMock(return_value="Submit a Form")

        async def query_selector(selector: str):
            if selector == "button[data-track='apply-job']":
                return apply_button
            return None

        page.query_selector = AsyncMock(side_effect=query_selector)
        exact_button = MagicMock()
        exact_button.count = AsyncMock(return_value=0)
        page.get_by_role.return_value = exact_button

        with patch(
            "tools.apply._fill_hirist_mandatory_questions",
            new=AsyncMock(
                return_value=(
                    [],
                    ["What active security clearance do you hold?*"],
                )
            ),
        ):
            result = await _apply_hirist(page, config(), "")

        self.assertTrue(result["manual_required"])
        self.assertIn("security clearance", result["reason"])
        self.assertFalse(
            any(
                "type='submit'" in str(call.args[0])
                for call in page.query_selector.await_args_list
            )
        )
        apply_button.click.assert_awaited_once()

    async def test_submit_control_ignores_unrelated_submit_buttons(self) -> None:
        search = MagicMock()
        search.is_visible = AsyncMock(return_value=True)
        search.is_enabled = AsyncMock(return_value=True)
        search.inner_text = AsyncMock(return_value="Search")
        search.get_attribute = AsyncMock(return_value=None)
        submit = MagicMock()
        submit.is_visible = AsyncMock(return_value=True)
        submit.is_enabled = AsyncMock(return_value=True)
        submit.inner_text = AsyncMock(return_value="Submit application")
        submit.get_attribute = AsyncMock(return_value=None)
        candidates = MagicMock()
        candidates.count = AsyncMock(return_value=2)
        candidates.nth.side_effect = [search, submit]
        page = MagicMock()
        page.locator.return_value = candidates

        selected = await _hirist_submit_control(page)

        self.assertIs(selected, submit)

    async def test_one_click_confirmation_skips_questionnaire(self) -> None:
        apply_button = MagicMock()
        apply_button.click = AsyncMock()
        page = MagicMock()
        page.wait_for_timeout = AsyncMock()
        page.inner_text = AsyncMock(return_value="Successfully applied")

        async def query_selector(selector: str):
            if selector == "button[data-track='apply-job']":
                return apply_button
            return None

        page.query_selector = AsyncMock(side_effect=query_selector)
        with patch(
            "tools.apply._fill_hirist_mandatory_questions",
            new_callable=AsyncMock,
        ) as fill_questions:
            result = await _apply_hirist(page, config(), "")

        self.assertTrue(result["success"])
        fill_questions.assert_not_awaited()

    async def test_filled_form_without_confirmation_is_attention_result(self) -> None:
        apply_button = MagicMock()
        apply_button.click = AsyncMock()
        submit_button = MagicMock()
        submit_button.click = AsyncMock()
        page = MagicMock()
        page.wait_for_timeout = AsyncMock()

        async def query_selector(selector: str):
            if selector == "button[data-track='apply-job']":
                return apply_button
            return None

        page.query_selector = AsyncMock(side_effect=query_selector)
        with (
            patch(
                "tools.apply._hirist_confirmation_detected",
                new=AsyncMock(side_effect=[False, False]),
            ),
            patch(
                "tools.apply._fill_hirist_mandatory_questions",
                new=AsyncMock(return_value=([{"question": "Experience"}], [])),
            ),
            patch(
                "tools.apply._hirist_submit_control",
                new=AsyncMock(return_value=submit_button),
            ),
        ):
            result = await _apply_hirist(page, config(), "")

        self.assertFalse(result["success"])
        self.assertFalse(result.get("manual_required", False))
        self.assertIn("remained open", result["error"])
        submit_button.click.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
