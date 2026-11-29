from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from automation.handlers import application_handler
from automation.queue import TaskEnvelope
from config import AppConfig
from local_api.form_answers import build_reviewed_form_answer_rules
from tools.apply import _reviewed_form_answer


class ReviewedFormAnswerRuleTests(unittest.IsolatedAsyncioTestCase):
    def test_newest_reviewed_occurrence_becomes_the_canonical_answer(self) -> None:
        rows = [
            SimpleNamespace(
                normalized_question="what is your notice period?",
                question="What is your notice period?",
                answer="30 days",
                corrected_answer="20 days",
                review_status="corrected",
            ),
            SimpleNamespace(
                normalized_question="what is your notice period?",
                question="What is your notice period?",
                answer="60 days",
                corrected_answer=None,
                review_status="approved",
            ),
            SimpleNamespace(
                normalized_question="expected ctc?",
                question="Expected CTC?",
                answer="14 LPA",
                corrected_answer=None,
                review_status="unreviewed",
            ),
            SimpleNamespace(
                normalized_question="why do you want to work here?",
                question="Why do you want to work here?",
                answer="Because this company is ideal for me",
                corrected_answer=None,
                review_status="approved",
            ),
        ]

        self.assertEqual(
            build_reviewed_form_answer_rules(rows),
            {"what is your notice period?": "20 days"},
        )

    def test_browser_lookup_uses_the_same_question_normalization(self) -> None:
        cfg = AppConfig(
            autofill={
                "_reviewed_form_answers": {
                    "what is your notice period?": "20 days"
                }
            }
        )

        self.assertEqual(
            _reviewed_form_answer(
                cfg,
                "What is your notice period?* Enter your answer 500 characters left",
            ),
            "20 days",
        )

    async def test_application_handler_forwards_reviewed_rules(self) -> None:
        task = TaskEnvelope(
            id=1,
            task_type="apply_batch",
            payload={
                "batch_id": 7,
                "jobs": [],
                "max_applications": 1,
                "form_answer_rules": {
                    "what is your notice period?": "20 days"
                },
            },
        )

        with patch(
            "automation.handlers.run_application_batch",
            new=AsyncMock(return_value={"batch_id": 7}),
        ) as run_batch:
            result = await application_handler(object())(task)

        request = run_batch.await_args.args[0]
        self.assertEqual(
            dict(request.form_answer_rules),
            {"what is your notice period?": "20 days"},
        )
        self.assertEqual(result, {"batch_id": 7})


if __name__ == "__main__":
    unittest.main()
