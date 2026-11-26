from __future__ import annotations

import unittest

from config import AppConfig
from tools.apply import (
    _classify_linkedin_select,
    _classify_linkedin_text_answer,
)


class ApplyQuestionSafetyTests(unittest.TestCase):
    def setUp(self):
        self.config = AppConfig(
            name="Candidate",
            email="candidate@example.test",
            phone="0000000000",
            location="Gurugram, India",
            autofill={
                "total_experience": 2.25,
                "experience": {"python": 2},
                "work_authorized_india": "Yes",
                "requires_sponsorship": "No",
                "willing_to_relocate": "Yes",
                "preferred_locations": ["Gurugram", "Bengaluru"],
            },
        )

    def test_unknown_text_question_is_never_guessed(self):
        answer = _classify_linkedin_text_answer(
            "do you currently hold active security clearance?",
            self.config.autofill,
            {"python": 2},
            self.config,
        )
        self.assertIsNone(answer)

    def test_known_factual_question_uses_profile(self):
        answer = _classify_linkedin_text_answer(
            "are you legally authorized to work in india?",
            self.config.autofill,
            {"python": 2},
            self.config,
        )
        self.assertEqual(answer, "Yes")

    def test_unknown_select_does_not_pick_first_option(self):
        answer = _classify_linkedin_select(
            "What is your security clearance level?",
            ["Select an option", "Top Secret", "Secret", "None"],
            self.config.autofill,
            {"python": 2},
            self.config,
        )
        self.assertIsNone(answer)

    def test_experience_select_uses_saved_experience(self):
        answer = _classify_linkedin_select(
            "How many years of Python experience do you have?",
            ["Select an option", "0-1 years", "2-3 years", "4+ years"],
            self.config.autofill,
            {"python": 2},
            self.config,
        )
        self.assertEqual(answer, "2-3 years")

    def test_unknown_technology_experience_is_zero_not_total(self):
        text_answer = _classify_linkedin_text_answer(
            "How many years of Kubernetes experience do you have?",
            self.config.autofill,
            {"python": 2},
            self.config,
        )
        select_answer = _classify_linkedin_select(
            "How many years of Kubernetes experience do you have?",
            ["Select an option", "0 years", "1-2 years", "3+ years"],
            self.config.autofill,
            {"python": 2},
            self.config,
        )
        self.assertEqual(text_answer, "0")
        self.assertEqual(select_answer, "0 years")


if __name__ == "__main__":
    unittest.main()
