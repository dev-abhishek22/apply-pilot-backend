from __future__ import annotations

import unittest

from automation.classification import (
    CandidateSnapshot,
    RecommendationState,
    UserDecision,
    apply_user_override,
    classify_job,
    preflight_bulk_selection,
)


class ClassificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.candidate = CandidateSnapshot(
            experience_years=2.25,
            skills=("Python", "FastAPI", "MySQL", "Redis"),
            target_roles=("Backend Engineer", "Backend Developer"),
            preferred_locations=("India", "Remote"),
            min_match_score=0.50,
            has_active_resume=True,
            connected_platforms=frozenset({"linkedin", "hirist"}),
        )

    def job(self, **overrides):
        value = {
            "title": "Backend Engineer - Python/FastAPI",
            "description": "Build FastAPI services using Python, MySQL and Redis",
            "company": "Example Labs",
            "location": "Remote, India",
            "platform": "linkedin",
            "apply_url": "https://linkedin.com/jobs/view/123",
            "apply_mode": "auto",
            "experience_min": 2,
            "posted_days_ago": 2,
            "required_skills": ["Python", "FastAPI", "MySQL"],
        }
        value.update(overrides)
        return value

    def test_recommended_job_is_automation_ready(self):
        result = classify_job(self.job(), self.candidate)
        self.assertEqual(result.recommendation_state, RecommendationState.RECOMMENDED)
        self.assertTrue(result.automation_ready)
        self.assertGreaterEqual(result.match_score, 0.5)
        self.assertEqual(result.blockers, ())

    def test_experience_stretch_is_retained_and_can_be_overridden(self):
        result = classify_job(self.job(experience_min=4), self.candidate)
        self.assertEqual(result.recommendation_state, RecommendationState.NEEDS_REVIEW)
        self.assertIn("experience_stretch", result.warnings)
        self.assertTrue(result.automation_ready)

        overridden = apply_user_override(result)
        self.assertEqual(overridden.recommendation_state, RecommendationState.RECOMMENDED)
        self.assertTrue(overridden.user_override)
        self.assertEqual(overridden.user_decision, UserDecision.APPLY_ANYWAY)

    def test_external_job_is_manual_even_when_high_match(self):
        result = classify_job(
            self.job(
                apply_mode="external",
                external_apply_url="https://company.example/apply/123",
            ),
            self.candidate,
        )
        self.assertEqual(result.recommendation_state, RecommendationState.MANUAL_REQUIRED)
        self.assertFalse(result.automation_ready)
        self.assertIn("external_application", result.blockers)

    def test_already_applied_is_hard_excluded(self):
        result = classify_job(self.job(already_applied=True), self.candidate)
        self.assertEqual(result.recommendation_state, RecommendationState.EXCLUDED)
        self.assertFalse(result.automation_ready)
        self.assertIn("already_applied", result.blockers)

    def test_preflight_requires_review_override(self):
        normal = classify_job(self.job(), self.candidate).to_dict()
        stretch_result = classify_job(self.job(experience_min=5), self.candidate)
        stretch = stretch_result.to_dict()
        result = preflight_bulk_selection([normal, stretch])
        self.assertEqual(len(result["eligible"]), 1)
        self.assertEqual(len(result["rejected"]), 1)

        override = apply_user_override(stretch_result).to_dict()
        result = preflight_bulk_selection([normal, override])
        self.assertEqual(len(result["eligible"]), 2)


if __name__ == "__main__":
    unittest.main()
