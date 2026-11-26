from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, patch

from automation.classification import CandidateSnapshot
from automation.pipeline import (
    ApplicationBatchRequest,
    SearchRequest,
    application_outcomes,
    canonical_job_url,
    run_search,
    run_application_batch,
)


class MemorySearchPersistence:
    def __init__(self):
        self.jobs = []
        self.platforms = []
        self.finished = None

    async def search_started(self, search_run_id):
        return None

    async def platform_finished(self, search_run_id, platform, **values):
        self.platforms.append((platform, values))

    async def save_discovered_jobs(self, search_run_id, jobs):
        self.jobs.extend(jobs)
        return len(jobs)

    async def search_finished(self, search_run_id, **values):
        self.finished = values


class MemoryApplicationPersistence:
    def __init__(self):
        self.outcomes = []
        self.summary = None
        self.failure = None

    async def batch_started(self, batch_id):
        return None

    async def record_outcome(self, batch_id, outcome):
        self.outcomes.append(outcome)

    async def batch_finished(self, batch_id, summary):
        self.summary = summary

    async def batch_failed(self, batch_id, error):
        self.failure = {"batch_id": batch_id, "error": error}


class PipelineTests(unittest.TestCase):
    def test_tracking_parameters_are_removed(self):
        first = canonical_job_url(
            "https://www.linkedin.com/jobs/view/12?trackingId=x&utm_source=y"
        )
        second = canonical_job_url("https://www.linkedin.com/jobs/view/12")
        self.assertEqual(first, second)

    def test_empty_url_stays_empty_for_missing_url_fallback(self):
        self.assertEqual(canonical_job_url(""), "")

    def test_application_outcomes_never_turn_failure_into_applied(self):
        result = {
            "applied": [
                {
                    "apply_url": "https://a",
                    "success": True,
                    "confirmation": "Submitted",
                }
            ],
            "manual_required": [{"apply_url": "https://b", "error": "External"}],
            "failed": [
                {"apply_url": "https://c", "error": "CAPTCHA detected", "captcha": True},
                {"apply_url": "https://d", "error": "Button missing"},
            ],
            "skipped": [{"apply_url": "https://e", "reason": "Already applied"}],
        }
        statuses = {
            item["apply_url"]: item["outcome_status"]
            for item in application_outcomes(result)
        }
        self.assertEqual(statuses["https://a"], "confirmed")
        self.assertEqual(statuses["https://b"], "manual_required")
        self.assertEqual(statuses["https://c"], "needs_attention")
        self.assertEqual(statuses["https://d"], "failed")
        self.assertEqual(statuses["https://e"], "skipped")

    def test_applied_bucket_without_evidence_is_needs_attention(self):
        [outcome] = application_outcomes(
            {"applied": [{"apply_url": "https://example.test/job/2"}]}
        )
        self.assertEqual(outcome["outcome_status"], "needs_attention")

    def test_unverified_submission_is_needs_attention(self):
        result = {
            "failed": [
                {
                    "apply_url": "https://example.test/job/1",
                    "error": (
                        "Submit was clicked, but confirmation was not observed; "
                        "final state is uncertain"
                    ),
                }
            ]
        }
        [outcome] = application_outcomes(result)
        self.assertEqual(outcome["outcome_status"], "needs_attention")


class SearchPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_pseudo_errors_are_not_saved_and_low_matches_are_retained(self):
        persistence = MemorySearchPersistence()
        candidate = CandidateSnapshot(
            experience_years=2,
            target_roles=("Backend Engineer",),
            skills=("Python",),
            has_active_resume=True,
            connected_platforms=frozenset({"linkedin"}),
        )
        discovered = [
            {
                "title": "[LOGIN] LinkedIn session expired",
                "company": "",
                "match_score": 0,
                "apply_url": "https://linkedin.com/login",
                "platform": "linkedin",
            },
            {
                "title": "Marketing Specialist",
                "company": "Example",
                "description": "Campaigns",
                "location": "India",
                "match_score": 0.1,
                "apply_url": "https://linkedin.com/jobs/view/55",
                "platform": "linkedin",
                "apply_mode": "auto",
                "experience_min": 4,
            },
        ]
        with patch("automation.pipeline.search_jobs", AsyncMock(return_value=discovered)):
            result = await run_search(
                SearchRequest(
                    search_run_id=1,
                    candidate=candidate,
                    keywords=("Backend",),
                    platforms=("linkedin",),
                    fetch_linkedin_descriptions=False,
                ),
                persistence,
            )
        self.assertEqual(result["saved_count"], 1)
        self.assertEqual(len(persistence.jobs), 1)
        self.assertEqual(
            persistence.jobs[0]["recommendation_state"], "needs_review"
        )
        self.assertIn("linkedin", result["platform_errors"])

    async def test_batch_passes_selected_resume_and_headless_mode(self):
        persistence = MemoryApplicationPersistence()
        batch_result = {
            "summary": {"applied": 1},
            "applied": [
                {
                    "id": 7,
                    "apply_url": "https://example.test/job/7",
                    "success": True,
                    "confirmation": "Submitted",
                }
            ],
            "manual_required": [],
            "failed": [],
            "skipped": [],
        }
        mocked = AsyncMock(return_value=batch_result)
        with patch("automation.pipeline.bulk_apply", mocked):
            result = await run_application_batch(
                ApplicationBatchRequest(
                    batch_id=3,
                    jobs=({"id": 7, "apply_url": "https://example.test/job/7"},),
                    max_applications=1,
                    resume_path="/private/tmp/resume-selected.pdf",
                    headless=True,
                ),
                persistence,
            )
        self.assertEqual(result["summary"]["confirmed"], 1)
        self.assertEqual(
            mocked.await_args.kwargs["resume_path"],
            "/private/tmp/resume-selected.pdf",
        )
        self.assertTrue(mocked.await_args.kwargs["headless"])

    async def test_batch_reconciles_jobs_omitted_by_application_limit(self):
        persistence = MemoryApplicationPersistence()
        batch_result = {
            "summary": {"applied": 1},
            "applied": [
                {
                    "id": 1,
                    "apply_url": "https://example.test/job/1",
                    "success": True,
                    "confirmation": "Submitted",
                }
            ],
            "manual_required": [],
            "failed": [],
            "skipped": [],
        }
        jobs = tuple(
            {
                "id": job_id,
                "apply_url": f"https://example.test/job/{job_id}",
            }
            for job_id in (1, 2, 3)
        )
        with patch(
            "automation.pipeline.bulk_apply", AsyncMock(return_value=batch_result)
        ):
            result = await run_application_batch(
                ApplicationBatchRequest(
                    batch_id=8,
                    jobs=jobs,
                    max_applications=1,
                ),
                persistence,
            )

        self.assertEqual(result["summary"]["terminal_count"], 3)
        self.assertEqual(result["summary"]["reconciled_count"], 2)
        self.assertEqual(
            [item["outcome_status"] for item in persistence.outcomes],
            ["confirmed", "skipped", "skipped"],
        )
        self.assertTrue(persistence.outcomes[-1]["synthetic_outcome"])

    async def test_missing_resume_result_terminalizes_every_item(self):
        persistence = MemoryApplicationPersistence()
        batch_result = {
            "summary": {"error": "Resume not found"},
            "applied": [],
            "manual_required": [],
            "failed": [],
            "skipped": [],
        }
        jobs = (
            {"id": 1, "apply_url": "https://example.test/job/1"},
            {"id": 2, "apply_url": "https://example.test/job/2"},
        )
        with patch(
            "automation.pipeline.bulk_apply", AsyncMock(return_value=batch_result)
        ):
            result = await run_application_batch(
                ApplicationBatchRequest(
                    batch_id=9,
                    jobs=jobs,
                    max_applications=2,
                    resume_path="/missing/resume.pdf",
                ),
                persistence,
            )

        self.assertEqual(result["summary"]["needs_attention"], 2)
        self.assertEqual(result["summary"]["terminal_count"], 2)
        self.assertTrue(
            all(
                item["outcome_status"] == "needs_attention"
                for item in persistence.outcomes
            )
        )
        self.assertIsNone(persistence.failure)

    async def test_unexpected_worker_error_marks_batch_failed_and_propagates(self):
        persistence = MemoryApplicationPersistence()
        with patch(
            "automation.pipeline.bulk_apply",
            AsyncMock(side_effect=RuntimeError("browser crashed")),
        ):
            with self.assertRaisesRegex(RuntimeError, "browser crashed"):
                await run_application_batch(
                    ApplicationBatchRequest(
                        batch_id=10,
                        jobs=(
                            {
                                "id": 1,
                                "apply_url": "https://example.test/job/1",
                            },
                        ),
                        max_applications=1,
                    ),
                    persistence,
                )

        self.assertEqual(persistence.failure["batch_id"], 10)
        self.assertEqual(persistence.failure["error"], "browser crashed")


if __name__ == "__main__":
    unittest.main()
