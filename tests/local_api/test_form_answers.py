from __future__ import annotations

import hashlib
import unittest

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from local_api.database import Base
from local_api.form_answers import (
    is_sensitive_form_question,
    is_reusable_form_question,
    normalize_form_question,
    prepare_form_answer_records,
)
from local_api.models import ApplicationFormAnswer, JobMatch, User
from local_api.routers.workflow import list_form_answers, review_form_answer
from local_api.schemas import FormAnswerReviewUpdate


class FormAnswerSanitizerTests(unittest.TestCase):
    def test_company_specific_questions_are_audit_only(self) -> None:
        contextual_questions = (
            "Why do you want to work here?",
            "Why should we hire you?",
            "Tell us why you want to join",
            "Why Acme?",
            "What attracted you to Acme?",
            "Tell us about your interest in Acme",
            "Describe why you are a good fit for Acme",
            "What interests you about this opportunity?",
            "What makes you a good fit for this role?",
            "How would you contribute to our team?",
            "What do you know about Acme?",
            "Have you applied to Acme before?",
            # Unknown free-form questions stay available for audit/correction,
            # but are not silently promoted into global autofill rules.
            "Tell us something important about yourself",
        )
        for question in contextual_questions:
            with self.subTest(question=question):
                self.assertFalse(is_reusable_form_question(question))

    def test_common_factual_profile_questions_are_reusable(self) -> None:
        factual_questions = (
            "What is your notice period?",
            "How many years of Node.js experience do you have?",
            "What is your expected CTC?",
            "Are you authorized to work in India?",
            "Are you willing to relocate?",
            "What is your highest degree?",
            "Share your LinkedIn profile",
        )
        for question in factual_questions:
            with self.subTest(question=question):
                self.assertTrue(is_reusable_form_question(question))

    def test_normalizes_dynamic_question_text(self) -> None:
        self.assertEqual(
            normalize_form_question(
                "  What is your notice period?* Enter your answer 500 characters left "
            ),
            "what is your notice period?",
        )

    def test_skips_secrets_but_keeps_job_screening_answers(self) -> None:
        records = prepare_form_answer_records(
            [
                {"question": "Expected CTC", "answer": "14 LPA", "type": "text"},
                {"question": "Password", "answer": "secret", "type": "text"},
                {"question": "Verification code", "answer": "123456"},
                {
                    "question": "Code",
                    "answer": "123456",
                    "type": "one-time-code",
                },
                {
                    "question": "Security clearance",
                    "answer": "None",
                    "source": "candidate_profile",
                    "confidence": "0.8",
                },
                {
                    "question": "What production system have you designed?*",
                    "answer": "",
                    "type": "text",
                    "answer_status": "unanswered",
                },
                {
                    "question": "What production system have you designed?*",
                    "answer": "",
                    "type": "text",
                    "answer_status": "unanswered",
                },
            ]
        )
        self.assertEqual(len(records), 3)
        self.assertEqual(records[0]["answer"], "14 LPA")
        self.assertEqual(records[1]["answer_source"], "candidate_profile")
        self.assertEqual(str(records[1]["confidence"]), "0.8")
        self.assertIsNone(records[2]["answer"])
        self.assertEqual(records[2]["answer_status"], "unanswered")
        self.assertEqual(records[2]["answer_source"], "unresolved")
        self.assertTrue(is_sensitive_form_question("Enter CAPTCHA"))
        self.assertTrue(
            is_sensitive_form_question("Anything", field_type="password")
        )
        self.assertTrue(
            is_sensitive_form_question("Code", field_type="one-time-code")
        )
        self.assertFalse(is_sensitive_form_question("Security clearance"))


class FormAnswerApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine, expire_on_commit=False)
        self.owner = User(
            email="answers@example.test",
            password_hash="x",
            display_name="Owner",
        )
        self.other = User(
            email="other-answers@example.test",
            password_hash="x",
            display_name="Other",
        )
        self.db.add_all([self.owner, self.other])
        self.db.flush()
        job_url = "https://example.test/jobs/backend-engineer"
        self.db.add(
            JobMatch(
                user_id=self.owner.id,
                platform="linkedin",
                title="Backend Engineer",
                company="Example Labs",
                source_url=job_url,
                url_hash=hashlib.sha256(job_url.encode()).hexdigest(),
            )
        )
        self.db.flush()
        self.db.add_all(
            [
                self._answer(
                    self.owner.id,
                    1,
                    platform="linkedin",
                    question="Expected CTC",
                    answer="14 LPA",
                    outcome="confirmed",
                ),
                self._answer(
                    self.owner.id,
                    2,
                    platform="naukri",
                    question="Notice period",
                    answer="30 days",
                    outcome="needs_attention",
                ),
                self._answer(
                    self.other.id,
                    3,
                    platform="linkedin",
                    question="Expected CTC",
                    answer="Private other-user value",
                    outcome="confirmed",
                ),
            ]
        )
        self.db.commit()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    @staticmethod
    def _answer(
        user_id: int,
        identifier: int,
        *,
        platform: str,
        question: str,
        answer: str,
        outcome: str,
    ) -> ApplicationFormAnswer:
        return ApplicationFormAnswer(
            user_id=user_id,
            batch_id=identifier,
            batch_item_id=identifier,
            job_match_id=identifier,
            platform=platform,
            question=question,
            normalized_question=normalize_form_question(question),
            answer=answer,
            field_type="text",
            answer_source="automation",
            application_outcome=outcome,
            attempt_number=1,
            sequence_number=1,
        )

    def test_list_is_user_scoped_and_filterable(self) -> None:
        page = list_form_answers(
            page=1,
            page_size=25,
            platform="linkedin",
            application_outcome="confirmed",
            review_status=None,
            job_id=None,
            q="expected ctc",
            user=self.owner,
            db=self.db,
        )
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["items"][0].answer, "14 LPA")
        self.assertEqual(page["items"][0].job_title, "Backend Engineer")
        self.assertEqual(page["items"][0].company, "Example Labs")

    def test_owner_can_record_a_corrected_training_answer(self) -> None:
        page = list_form_answers(
            page=1,
            page_size=25,
            platform="naukri",
            application_outcome=None,
            review_status=None,
            job_id=None,
            q=None,
            user=self.owner,
            db=self.db,
        )
        row = review_form_answer(
            page["items"][0].id,
            FormAnswerReviewUpdate(
                review_status="corrected",
                corrected_answer="20 days",
                review_notes="Use the current notice period",
            ),
            self.owner,
            self.db,
        )
        self.assertEqual(row.review_status, "corrected")
        self.assertEqual(row.corrected_answer, "20 days")
        self.assertIsNotNone(row.reviewed_at)

        with self.assertRaises(HTTPException) as error:
            review_form_answer(
                row.id,
                FormAnswerReviewUpdate(review_status="approved"),
                self.other,
                self.db,
            )
        self.assertEqual(error.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
