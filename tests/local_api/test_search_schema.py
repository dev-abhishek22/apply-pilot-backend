from __future__ import annotations

import unittest

from pydantic import ValidationError

from local_api.schemas import SearchRunCreate


class SearchRunSchemaTests(unittest.TestCase):
    def payload(self, **overrides):
        return {
            "keywords": ["Backend Engineer"],
            "platforms": ["linkedin"],
            **overrides,
        }

    def test_default_max_results_is_one_hundred(self):
        request = SearchRunCreate(**self.payload())
        self.assertEqual(request.max_results, 100)

    def test_technology_filters_are_optional_clean_and_deduplicated(self):
        request = SearchRunCreate(
            **self.payload(
                preferred_keywords=[" Node.js ", "node.JS", "TypeScript"],
                excluded_keywords=[" Java ", "Spring Boot", "java"],
            )
        )
        self.assertEqual(request.preferred_keywords, ["Node.js", "TypeScript"])
        self.assertEqual(request.excluded_keywords, ["Java", "Spring Boot"])

    def test_technology_filters_are_limited(self):
        with self.assertRaises(ValidationError):
            SearchRunCreate(
                **self.payload(preferred_keywords=["x" * 101])
            )
        with self.assertRaises(ValidationError):
            SearchRunCreate(
                **self.payload(excluded_keywords=[str(index) for index in range(31)])
            )

    def test_max_results_accepts_supported_boundaries(self):
        self.assertEqual(
            SearchRunCreate(**self.payload(max_results=1)).max_results,
            1,
        )
        self.assertEqual(
            SearchRunCreate(**self.payload(max_results=500)).max_results,
            500,
        )

    def test_max_results_rejects_values_outside_supported_range(self):
        for value in (0, 501):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                SearchRunCreate(**self.payload(max_results=value))

    def test_company_selection_is_optional_and_limited_to_twenty(self):
        self.assertEqual(SearchRunCreate(**self.payload()).company_ids, [])
        selected = list(range(1, 21))
        self.assertEqual(
            SearchRunCreate(**self.payload(company_ids=selected)).company_ids,
            selected,
        )
        with self.assertRaises(ValidationError):
            SearchRunCreate(**self.payload(company_ids=list(range(1, 22))))

    def test_broad_company_filter_accepts_full_catalog_selection(self):
        selected = list(range(1, 501))
        request = SearchRunCreate(
            **self.payload(
                keywords=["Backend", "Full Stack", "SDE 1"],
                platforms=["linkedin", "naukri", "hirist"],
                company_ids=selected,
                company_search_mode="broad_filter",
            )
        )
        self.assertEqual(request.company_ids, selected)
        self.assertEqual(request.company_search_mode, "broad_filter")

    def test_broad_company_filter_requires_a_company_selection(self):
        with self.assertRaisesRegex(
            ValidationError, "requires at least one selected company"
        ):
            SearchRunCreate(
                **self.payload(company_search_mode="broad_filter")
            )

    def test_targeted_search_limits_company_role_combinations_per_platform(self):
        with self.assertRaisesRegex(ValidationError, "60 unique company-role"):
            SearchRunCreate(
                **self.payload(
                    keywords=[f"Role {index}" for index in range(4)],
                    company_ids=list(range(1, 17)),
                )
            )

    def test_targeted_search_limits_total_platform_query_visits(self):
        with self.assertRaisesRegex(ValidationError, "180 total"):
            SearchRunCreate(
                **self.payload(
                    keywords=[f"Role {index}" for index in range(4)],
                    platforms=["linkedin", "naukri", "hirist", "indeed"],
                    company_ids=list(range(1, 16)),
                )
            )

    def test_targeted_workload_counts_only_unique_nonblank_values(self):
        request = SearchRunCreate(
            **self.payload(
                keywords=["Backend", " backend ", "", "   "],
                platforms=["linkedin", " LINKEDIN "],
                company_ids=[1, 1, 2],
            )
        )
        self.assertEqual(request.company_ids, [1, 1, 2])

    def test_ordinary_search_is_unchanged_by_targeted_workload_limits(self):
        request = SearchRunCreate(
            **self.payload(
                keywords=[f"Role {index}" for index in range(20)],
                platforms=[
                    "linkedin",
                    "naukri",
                    "hirist",
                    "indeed",
                    "wellfound",
                    "glassdoor",
                    "instahyre",
                    "cutshort",
                ],
            )
        )
        self.assertEqual(request.company_ids, [])


if __name__ == "__main__":
    unittest.main()
