from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from local_api.database import Base
from local_api.models import AutomationTask, TargetCompany, User
from local_api.routers.companies import (
    create_company,
    delete_company,
    import_company_names,
    list_companies,
    normalize_company_name,
    parse_company_csv,
)
from local_api.routers.workflow import create_search
from local_api.schemas import CompanyCreate, SearchRunCreate


class CompanyCatalogTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        self.db = Session(engine, expire_on_commit=False)
        self.owner = User(
            email="owner@example.test",
            password_hash="x",
            display_name="Owner",
        )
        self.other = User(
            email="other@example.test",
            password_hash="x",
            display_name="Other",
        )
        self.db.add_all([self.owner, self.other])
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_normalization_is_case_unicode_and_punctuation_tolerant(self):
        self.assertEqual(
            normalize_company_name("  AT&T—India  "),
            normalize_company_name("at and t india"),
        )
        self.assertEqual(normalize_company_name("Café Labs"), "cafe labs")
        self.assertEqual(normalize_company_name("北京 科技"), "北京 科技")

    def test_catalog_is_user_scoped_and_custom_add_is_idempotent(self):
        first = create_company(
            CompanyCreate(name="OpenAI"), self.owner, self.db
        )
        repeated = create_company(
            CompanyCreate(name=" openai "), self.owner, self.db
        )
        other = create_company(
            CompanyCreate(name="OpenAI"), self.other, self.db
        )

        self.assertEqual(first.id, repeated.id)
        self.assertNotEqual(first.id, other.id)
        owner_page = list_companies(
            q=None,
            page=1,
            page_size=50,
            user=self.owner,
            db=self.db,
        )
        self.assertEqual(owner_page["total"], 1)
        self.assertEqual(owner_page["items"][0].name, "OpenAI")

        with self.assertRaises(HTTPException) as error:
            delete_company(other.id, self.owner, self.db)
        self.assertEqual(error.exception.status_code, 404)

    def test_bom_csv_imports_500_names_and_deduplicates(self):
        csv_bytes = (
            "\ufeffCompany Name\r\n"
            + "\r\n".join(f"Company {index}" for index in range(500))
            + "\r\nCompany 1\r\n"
        ).encode("utf-8")
        names = parse_company_csv(csv_bytes)
        self.assertEqual(len(names), 501)

        result = import_company_names(self.db, self.owner.id, names)
        self.db.commit()
        self.assertEqual(result["imported_count"], 500)
        self.assertEqual(result["skipped_count"], 1)
        self.assertEqual(result["total"], 500)

        repeated = import_company_names(self.db, self.owner.id, names)
        self.assertEqual(repeated["imported_count"], 0)
        self.assertEqual(repeated["skipped_count"], 501)

    def test_csv_requires_supported_header(self):
        with self.assertRaisesRegex(ValueError, "Company Name"):
            parse_company_csv(b"Organization\nExample\n")

    def test_overlong_normalized_company_name_is_rejected_clearly(self):
        expands_after_normalization = "&" * 100
        with self.assertRaises(HTTPException) as error:
            create_company(
                CompanyCreate(name=expands_after_normalization),
                self.owner,
                self.db,
            )
        self.assertEqual(error.exception.status_code, 400)
        self.assertIn("normalization", str(error.exception.detail))

        csv_bytes = (
            "Company Name\n" + expands_after_normalization + "\n"
        ).encode("utf-8")
        with self.assertRaisesRegex(ValueError, "row 2.*normalization"):
            parse_company_csv(csv_bytes)

        result = import_company_names(
            self.db,
            self.owner.id,
            [expands_after_normalization],
        )
        self.assertEqual(result["imported_count"], 0)
        self.assertEqual(result["skipped_count"], 1)

    def test_search_snapshots_selected_companies_and_enqueues_names(self):
        company = create_company(
            CompanyCreate(name="Anthropic"), self.owner, self.db
        )
        payload = SearchRunCreate(
            keywords=["Backend Engineer"],
            platforms=["linkedin"],
            company_ids=[company.id],
        )
        with patch(
            "local_api.routers.workflow.candidate_snapshot",
            return_value={"experience_years": 2},
        ):
            run = create_search(payload, self.owner, self.db)

        self.assertEqual(run.target_companies, ["Anthropic"])
        task = self.db.scalar(
            select(AutomationTask).where(
                AutomationTask.user_id == self.owner.id,
                AutomationTask.task_type == "search_jobs",
            )
        )
        self.assertIsNotNone(task)
        self.assertEqual(task.payload["companies"], ["Anthropic"])
        self.assertEqual(task.payload["company_search_mode"], "targeted")

    def test_broad_filter_mode_is_forwarded_to_search_worker(self):
        companies = [
            create_company(
                CompanyCreate(name=f"Company {index}"), self.owner, self.db
            )
            for index in range(25)
        ]
        payload = SearchRunCreate(
            keywords=["Backend Engineer"],
            platforms=["linkedin"],
            company_ids=[company.id for company in companies],
            company_search_mode="broad_filter",
        )
        with patch(
            "local_api.routers.workflow.candidate_snapshot",
            return_value={"experience_years": 2},
        ):
            run = create_search(payload, self.owner, self.db)

        self.assertEqual(len(run.target_companies), 25)
        task = self.db.scalar(
            select(AutomationTask).where(
                AutomationTask.user_id == self.owner.id,
                AutomationTask.task_type == "search_jobs",
            )
        )
        self.assertIsNotNone(task)
        self.assertEqual(task.payload["company_search_mode"], "broad_filter")
        self.assertEqual(len(task.payload["companies"]), 25)

    def test_search_rejects_company_owned_by_another_account(self):
        company = create_company(
            CompanyCreate(name="Private Target"), self.other, self.db
        )
        payload = SearchRunCreate(
            keywords=["Engineer"],
            platforms=["linkedin"],
            company_ids=[company.id],
        )
        with self.assertRaises(HTTPException) as error:
            create_search(payload, self.owner, self.db)
        self.assertEqual(error.exception.status_code, 400)
        self.assertEqual(
            self.db.scalars(select(TargetCompany)).all(),
            [company],
        )


if __name__ == "__main__":
    unittest.main()
