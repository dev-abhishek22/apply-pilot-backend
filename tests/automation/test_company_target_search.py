from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, patch

from automation.classification import CandidateSnapshot
from automation.handlers import search_handler
from automation.pipeline import (
    SearchRequest,
    _company_search_queries,
    match_target_company,
    normalize_company_name,
    run_search,
)
from automation.queue import TaskEnvelope
from tools.search import _prepare_search_queries


class MemorySearchPersistence:
    def __init__(self) -> None:
        self.jobs: list[dict] = []
        self.platforms: list[tuple[str, dict]] = []
        self.finished: dict | None = None

    async def search_started(self, search_run_id):
        return None

    async def platform_finished(self, search_run_id, platform, **values):
        self.platforms.append((platform, values))

    async def save_discovered_jobs(self, search_run_id, jobs):
        self.jobs.extend(jobs)
        return len(jobs)

    async def search_finished(self, search_run_id, **values):
        self.finished = values


class CompanyMatchingTests(unittest.TestCase):
    def test_normalization_strips_only_trailing_legal_suffixes(self):
        self.assertEqual(
            normalize_company_name("Amazon Development Centre (India) Pvt. Ltd."),
            ("amazon", "development", "centre", "india"),
        )

    def test_common_company_variants_match_selected_brand(self):
        self.assertEqual(
            match_target_company(
                "Amazon Development Centre (India) Pvt Ltd", ["Amazon"]
            ),
            "Amazon",
        )
        self.assertEqual(
            match_target_company("Meta Platforms, Inc.", ["Meta"]),
            "Meta",
        )
        self.assertEqual(
            match_target_company("Google India Private Limited", ["Google"]),
            "Google",
        )

    def test_matching_rejects_uncontrolled_prefix_and_subset_variants(self):
        self.assertIsNone(match_target_company("Square", ["Square Yards"]))
        self.assertIsNone(
            match_target_company("Apple Federal Credit Union", ["Apple"])
        )
        self.assertIsNone(match_target_company("Meta IT Services", ["Meta"]))
        self.assertIsNone(match_target_company("Pineapple Labs", ["Apple"]))
        self.assertIsNone(match_target_company("Metadata Systems", ["Meta"]))
        self.assertIsNone(match_target_company("", ["Amazon"]))

    def test_unicode_company_names_support_exact_matching(self):
        self.assertEqual(
            normalize_company_name("東京エレクトロン"),
            ("東京エレクトロン",),
        )
        self.assertEqual(
            match_target_company("東京エレクトロン", ["東京エレクトロン"]),
            "東京エレクトロン",
        )

    def test_query_combinations_are_stable_and_deduplicated(self):
        self.assertEqual(
            _company_search_queries(
                ["Backend Engineer", "Backend Engineer", "Full Stack"],
                ["Amazon", "Meta", "amazon"],
            ),
            [
                "Backend Engineer Amazon",
                "Full Stack Amazon",
                "Backend Engineer Meta",
                "Full Stack Meta",
            ],
        )

    def test_tool_query_preparation_deduplicates_and_adds_remote_once(self):
        self.assertEqual(
            _prepare_search_queries(
                ["ignored"],
                ["Backend Amazon", " backend amazon ", "Remote Meta"],
                remote=True,
            ),
            ["Backend Amazon remote", "Remote Meta"],
        )
        self.assertEqual(
            _prepare_search_queries(
                ["Backend", "Full Stack"], None, remote=False
            ),
            ["Backend, Full Stack"],
        )


class CompanyTargetPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_targeted_search_uses_one_multi_query_call_and_filters_results(self):
        persistence = MemorySearchPersistence()
        discovered = [
            {
                "title": "Backend Engineer",
                "company": "Amazon Development Centre India Pvt Ltd",
                "match_score": 0.9,
                "apply_url": "https://example.test/amazon/1",
                "platform": "linkedin",
            },
            {
                "title": "Full Stack Engineer",
                "company": "Meta Platforms",
                "match_score": 0.8,
                "apply_url": "https://example.test/meta/2",
                "platform": "linkedin",
            },
            {
                "title": "Backend Engineer",
                "company": "Unselected Corp",
                "match_score": 0.99,
                "apply_url": "https://example.test/other/3",
                "platform": "linkedin",
            },
            {
                "title": "iOS Engineer",
                "company": "Pineapple Labs",
                "match_score": 0.95,
                "apply_url": "https://example.test/pineapple/4",
                "platform": "linkedin",
            },
        ]

        def classified(jobs, _candidate):
            return [dict(job, recommendation_state="recommended") for job in jobs]

        mocked_search = AsyncMock(return_value=discovered)
        with (
            patch("automation.pipeline.search_jobs", mocked_search),
            patch("automation.pipeline.classify_jobs", side_effect=classified),
        ):
            result = await run_search(
                SearchRequest(
                    search_run_id=7,
                    candidate=CandidateSnapshot(experience_years=2),
                    keywords=("Backend Engineer", "Full Stack Engineer"),
                    platforms=("linkedin",),
                    companies=("Amazon", "Meta", "Apple"),
                    fetch_linkedin_descriptions=False,
                ),
                persistence,
            )

        mocked_search.assert_awaited_once()
        call = mocked_search.await_args
        self.assertEqual(
            call.kwargs["search_queries"],
            [
                "Backend Engineer Amazon",
                "Full Stack Engineer Amazon",
                "Backend Engineer Meta",
                "Full Stack Engineer Meta",
                "Backend Engineer Apple",
                "Full Stack Engineer Apple",
            ],
        )
        self.assertEqual(len(persistence.jobs), 2)
        self.assertEqual(
            {job["target_company"] for job in persistence.jobs},
            {"Amazon", "Meta"},
        )
        self.assertEqual(result["candidate_count"], 2)
        self.assertEqual(result["target_companies"], ["Amazon", "Meta", "Apple"])
        self.assertFalse(call.kwargs["fetch_jd"])

    async def test_query_cap_fails_before_any_platform_navigation(self):
        persistence = MemorySearchPersistence()
        mocked_search = AsyncMock()
        with patch("automation.pipeline.search_jobs", mocked_search):
            with self.assertRaisesRegex(
                ValueError, "limited to 60 role/company combinations"
            ):
                await run_search(
                    SearchRequest(
                        search_run_id=70,
                        candidate=CandidateSnapshot(experience_years=2),
                        keywords=tuple(f"Role {index}" for index in range(4)),
                        platforms=("linkedin", "naukri"),
                        companies=tuple(
                            f"Company {index}" for index in range(16)
                        ),
                    ),
                    persistence,
                )

        mocked_search.assert_not_awaited()
        self.assertIsNotNone(persistence.finished)
        self.assertEqual(persistence.finished["discovered_count"], 0)
        self.assertIn("this request has 64", persistence.finished["error"])

    async def test_broad_filter_searches_roles_once_then_filters_companies(self):
        persistence = MemorySearchPersistence()
        mocked_search = AsyncMock(
            side_effect=[
                [
                    {
                        "title": "Backend Engineer",
                        "company": "Amazon Development Centre India Pvt Ltd",
                        "match_score": 0.9,
                        "apply_url": "https://example.test/amazon/1",
                        "platform": "linkedin",
                    },
                    {
                        "title": "Backend Engineer",
                        "company": "Unselected Corp",
                        "match_score": 0.99,
                        "apply_url": "https://example.test/other/2",
                        "platform": "linkedin",
                    },
                ],
                [
                    {
                        "title": "Full Stack Engineer",
                        "company": "Meta Platforms, Inc.",
                        "match_score": 0.8,
                        "apply_url": "https://example.test/meta/3",
                        "platform": "linkedin",
                    }
                ],
            ]
        )

        def classified(jobs, _candidate):
            return [dict(job, recommendation_state="recommended") for job in jobs]

        with (
            patch("automation.pipeline.search_jobs", mocked_search),
            patch("automation.pipeline.classify_jobs", side_effect=classified),
        ):
            result = await run_search(
                SearchRequest(
                    search_run_id=71,
                    candidate=CandidateSnapshot(experience_years=2),
                    keywords=("Backend", "Full Stack"),
                    platforms=("linkedin",),
                    companies=("Amazon", "Meta") + tuple(
                        f"Company {index}" for index in range(498)
                    ),
                    company_search_mode="broad_filter",
                    fetch_linkedin_descriptions=True,
                ),
                persistence,
            )

        self.assertEqual(mocked_search.await_count, 2)
        for call in mocked_search.await_args_list:
            self.assertNotIn("search_queries", call.kwargs)
            self.assertFalse(call.kwargs["fetch_jd"])
        self.assertEqual(
            [call.kwargs["keywords"] for call in mocked_search.await_args_list],
            [["Backend"], ["Full Stack"]],
        )
        self.assertEqual(
            {job["target_company"] for job in persistence.jobs},
            {"Amazon", "Meta"},
        )
        self.assertEqual(result["candidate_count"], 2)
        self.assertEqual(result["company_search_mode"], "broad_filter")

    async def test_ordinary_search_keeps_per_keyword_calls_and_no_filter(self):
        persistence = MemorySearchPersistence()
        mocked_search = AsyncMock(
            side_effect=[
                [
                    {
                        "title": "Backend Engineer",
                        "company": "Any Company",
                        "match_score": 0.8,
                        "apply_url": "https://example.test/jobs/1",
                        "platform": "naukri",
                    }
                ],
                [],
            ]
        )
        with patch("automation.pipeline.search_jobs", mocked_search):
            await run_search(
                SearchRequest(
                    search_run_id=8,
                    candidate=CandidateSnapshot(experience_years=2),
                    keywords=("Backend", "Full Stack"),
                    platforms=("naukri",),
                ),
                persistence,
            )

        self.assertEqual(mocked_search.await_count, 2)
        self.assertNotIn("search_queries", mocked_search.await_args_list[0].kwargs)
        self.assertEqual(persistence.jobs[0]["company"], "Any Company")
        self.assertEqual(persistence.jobs[0]["search_keyword"], "Backend")

    async def test_handler_passes_company_snapshot_from_task_payload(self):
        persistence = MemorySearchPersistence()
        task = TaskEnvelope(
            id=2,
            task_type="search_jobs",
            payload={
                "search_run_id": 11,
                "candidate": {"experience_years": 2},
                "keywords": ["Backend"],
                "preferred_keywords": ["Node.js", "TypeScript"],
                "excluded_keywords": ["Java"],
                "platforms": ["linkedin"],
                "companies": ["Amazon", "Meta"],
                "company_search_mode": "broad_filter",
            },
        )
        mocked_run = AsyncMock(return_value={"saved_count": 0})
        with patch("automation.handlers.run_search", mocked_run):
            result = await search_handler(persistence)(task)

        self.assertEqual(result, {"saved_count": 0})
        request = mocked_run.await_args.args[0]
        self.assertEqual(request.companies, ("Amazon", "Meta"))
        self.assertEqual(request.company_search_mode, "broad_filter")
        self.assertEqual(request.preferred_keywords, ("Node.js", "TypeScript"))
        self.assertEqual(request.excluded_keywords, ("Java",))


if __name__ == "__main__":
    unittest.main()
