from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from local_api.database import Base
from local_api.models import CandidateProfile, Education, ProfileSkill, Resume, User
from local_api.resume_parser import parse_resume_text
from local_api.routers.resumes import _same_education, apply_profile_import, preview_profile_import
from local_api.schemas import ResumeProfileImportRequest


RESUME_TEXT = """
Abhishek Srivastava
Backend Software Engineer
abhishek@example.com | +91 9936071811 | Gurugram, India
linkedin.com/in/abhishek | github.com/abhishek

PROFESSIONAL SUMMARY
Backend engineer with 2.5+ years of experience building scalable APIs.
Worked on RAG and vector search for 6 months.

TECHNICAL SKILLS
Node.js, TypeScript, NestJS, MySQL, Redis, AWS, Docker, RAG, Vector Search

WORK EXPERIENCE
Software Engineer
Collegedunia
Jan 2024 - Present | Gurugram, India
• Built backend services.

Software Engineer Intern
Softapper
Jan 2023 - Jun 2023
• Built REST APIs.

EDUCATION
B.Tech in Computer Science | Galgotias College of Engineering and Technology | 2020 - 2024
CGPA: 7.8

CERTIFICATIONS
AWS Cloud Practitioner | Amazon
"""


class ResumeParserTests(unittest.TestCase):
    def test_extracts_reviewable_profile_without_inflating_total_experience(self) -> None:
        result = parse_resume_text(RESUME_TEXT)

        self.assertEqual(result["contact"]["name"], "Abhishek Srivastava")
        self.assertEqual(result["contact"]["email"], "abhishek@example.com")
        self.assertEqual(result["basics"]["location"], "Gurugram, India")
        self.assertEqual(result["basics"]["total_experience_months"], 30)
        self.assertEqual(result["work_experiences"][0]["company"], "Collegedunia")
        self.assertEqual(result["work_experiences"][0]["title"], "Software Engineer")
        self.assertTrue(result["work_experiences"][0]["is_current"])
        self.assertEqual(result["work_experiences"][1]["employment_type"], "internship")
        self.assertEqual(result["educations"][0]["end_year"], 2024)
        self.assertEqual(result["educations"][0]["grade"], "7.8")
        self.assertEqual(result["certifications"][0]["issuer"], "Amazon")
        skills = {item["name"]: item for item in result["skills"]}
        self.assertEqual(skills["Node.js"]["experience_months"], 0)
        self.assertEqual(skills["RAG"]["experience_months"], 6)

    def test_incomplete_work_entry_is_retained_for_review_without_inventing_a_title(self) -> None:
        result = parse_resume_text(
            """Abhishek Srivastava
Backend Engineer with 2 years of experience
WORK EXPERIENCE
Collegedunia
Jan 2024 - Present
EDUCATION
B.Tech | Example College | 2020 - 2024
"""
        )

        self.assertEqual(len(result["work_experiences"]), 1)
        self.assertEqual(result["work_experiences"][0]["company"], "Collegedunia")
        self.assertEqual(result["work_experiences"][0]["title"], "")
        self.assertTrue(any("incomplete" in item.lower() for item in result["warnings"]))

    def test_skill_duration_is_not_mistaken_for_total_experience(self) -> None:
        result = parse_resume_text(
            """Candidate Name
Backend Engineer
TECHNICAL SKILLS
Python: 3 years
EDUCATION
B.Tech | Example College | 2020 - 2024
"""
        )

        self.assertIsNone(result["basics"]["total_experience_months"])
        skills = {item["name"]: item for item in result["skills"]}
        self.assertEqual(skills["Python"]["experience_months"], 36)

    def test_education_institution_is_not_used_as_current_location(self) -> None:
        result = parse_resume_text(
            """Candidate Name
Backend Engineer
EDUCATION
B.Tech in Computer Science
Galgotias College, India
2020 - 2024
"""
        )

        self.assertIsNone(result["basics"]["location"])

    def test_negated_skill_is_not_reported_as_a_positive_skill(self) -> None:
        result = parse_resume_text(
            """Candidate Name
Backend Engineer
PROFESSIONAL SUMMARY
No Java experience; focused on Python services.
TECHNICAL SKILLS
Python
"""
        )

        self.assertEqual([item["name"] for item in result["skills"]], ["Python"])

    def test_empty_text_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "no extractable text"):
            parse_resume_text("  \n ")


class ResumeProfileImportApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine, expire_on_commit=False)
        self.user = User(
            email="resume-import@example.test",
            password_hash="x",
            display_name="Existing Account Name",
        )
        self.other = User(
            email="other-resume@example.test",
            password_hash="x",
            display_name="Other",
        )
        self.db.add_all([self.user, self.other])
        self.db.flush()
        self.profile = CandidateProfile(
            user_id=self.user.id,
            headline="Keep my reviewed headline",
            total_experience_months=0,
        )
        self.db.add(self.profile)
        self.db.flush()
        self.db.add(
            ProfileSkill(
                profile_id=self.profile.id,
                name="Node.js",
                experience_months=24,
                proficiency="intermediate",
            )
        )
        self.db.add(
            Education(
                profile_id=self.profile.id,
                institution="Galgotias College of Engineering and Technology",
                degree="B.Tech",
                start_year=2020,
                end_year=2024,
            )
        )
        self.resume = Resume(
            user_id=self.user.id,
            original_filename="resume.pdf",
            storage_path="/tmp/resume-import-test.pdf",
            mime_type="application/pdf",
            size_bytes=100,
            checksum_sha256="a" * 64,
            extracted_text=RESUME_TEXT,
            parse_status="parsed",
            is_active=True,
            version=1,
        )
        self.db.add(self.resume)
        self.db.commit()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def test_preview_is_user_scoped_and_exposes_account_identity_as_preview_only(self) -> None:
        payload = preview_profile_import(self.resume.id, user=self.user, db=self.db)
        self.assertEqual(payload["contact"]["name"], "Abhishek Srivastava")
        self.assertEqual(payload["basics"]["total_experience_months"], 30)
        self.assertNotIn("name", payload["basics"])

        with self.assertRaises(HTTPException) as captured:
            preview_profile_import(self.resume.id, user=self.other, db=self.db)
        self.assertEqual(captured.exception.status_code, 404)

    def test_apply_fills_empty_scalars_and_merges_collections_without_duplicates(self) -> None:
        preview = preview_profile_import(self.resume.id, user=self.user, db=self.db)
        request = ResumeProfileImportRequest(
            basic_fields=["phone", "headline", "total_experience_months"],
            skill_names=[item["name"] for item in preview["skills"]],
            work_experience_indexes=[0],
            education_indexes=[0],
            certification_indexes=[0],
            basic_overrides={"phone": "+91 9999999999"},
            skill_overrides={
                "TypeScript": {
                    "name": "TypeScript",
                    "experience_months": 36,
                    "proficiency": "advanced",
                    "is_primary": True,
                }
            },
            work_experience_overrides={
                0: {
                    **preview["work_experiences"][0],
                    "title": "Backend Software Engineer",
                }
            },
        )

        with patch("local_api.routers.resumes.sync_profile_to_legacy_config"):
            result = apply_profile_import(
                self.resume.id, request, user=self.user, db=self.db
            )
            apply_profile_import(self.resume.id, request, user=self.user, db=self.db)

        self.assertEqual(result.headline, "Keep my reviewed headline")
        self.assertEqual(result.phone, "+91 9999999999")
        self.assertEqual(result.total_experience_months, 30)
        self.assertEqual(self.user.display_name, "Existing Account Name")
        skills = {item.name: item for item in result.skills}
        self.assertEqual(skills["Node.js"].experience_months, 24)
        self.assertEqual(skills["TypeScript"].experience_months, 36)
        self.assertTrue(skills["TypeScript"].is_primary)
        self.assertEqual(len(result.work_experiences), 1)
        self.assertEqual(result.work_experiences[0].title, "Backend Software Engineer")
        self.assertEqual(len(result.educations), 1)
        self.assertEqual(len(result.certifications), 1)

    def test_invalid_selection_does_not_mutate_profile(self) -> None:
        request = ResumeProfileImportRequest(
            basic_fields=["phone"],
            work_experience_indexes=[99],
        )
        with self.assertRaises(HTTPException) as captured:
            apply_profile_import(self.resume.id, request, user=self.user, db=self.db)
        self.assertEqual(captured.exception.status_code, 400)
        self.assertIsNone(self.profile.phone)

    def test_empty_or_failed_extraction_explains_ocr_limitation(self) -> None:
        empty = Resume(
            user_id=self.user.id,
            original_filename="scan.pdf",
            storage_path="/tmp/scan.pdf",
            mime_type="application/pdf",
            size_bytes=100,
            checksum_sha256="b" * 64,
            extracted_text=None,
            parse_status="parsed",
            version=2,
        )
        self.db.add(empty)
        self.db.commit()
        with self.assertRaises(HTTPException) as captured:
            preview_profile_import(empty.id, user=self.user, db=self.db)
        self.assertEqual(captured.exception.status_code, 422)
        self.assertIn("OCR", str(captured.exception.detail))

    def test_incomplete_work_draft_requires_a_reviewed_override(self) -> None:
        incomplete = Resume(
            user_id=self.user.id,
            original_filename="incomplete-work.pdf",
            storage_path="/tmp/incomplete-work.pdf",
            mime_type="application/pdf",
            size_bytes=100,
            checksum_sha256="c" * 64,
            extracted_text="""Candidate Name
Backend Engineer with 2 years of experience
WORK EXPERIENCE
Collegedunia
Jul 2023 - Present
• Built production APIs.
""",
            parse_status="parsed",
            version=3,
        )
        self.db.add(incomplete)
        self.db.commit()
        preview = preview_profile_import(incomplete.id, user=self.user, db=self.db)
        self.assertEqual(preview["work_experiences"][0]["title"], "")

        with self.assertRaises(HTTPException) as captured:
            apply_profile_import(
                incomplete.id,
                ResumeProfileImportRequest(work_experience_indexes=[0]),
                user=self.user,
                db=self.db,
            )
        self.assertEqual(captured.exception.status_code, 422)

        reviewed = dict(preview["work_experiences"][0])
        reviewed["title"] = "Software Engineer"
        reviewed["employment_type"] = "full_time"
        with patch("local_api.routers.resumes.sync_profile_to_legacy_config"):
            profile = apply_profile_import(
                incomplete.id,
                ResumeProfileImportRequest(
                    work_experience_indexes=[0],
                    work_experience_overrides={0: reviewed},
                ),
                user=self.user,
                db=self.db,
            )
        self.assertTrue(
            any(
                item.company == "Collegedunia" and item.title == "Software Engineer"
                for item in profile.work_experiences
            )
        )

    def test_semantic_education_duplicate_preserves_existing_record(self) -> None:
        variant = Resume(
            user_id=self.user.id,
            original_filename="education-variant.pdf",
            storage_path="/tmp/education-variant.pdf",
            mime_type="application/pdf",
            size_bytes=100,
            checksum_sha256="d" * 64,
            extracted_text="""Candidate Name
Software Engineer
EDUCATION
B.Tech — Computer Science & Engineering 2020 – 2024
Galgotias College, Noida, India
""",
            parse_status="parsed",
            version=4,
        )
        self.db.add(variant)
        self.db.commit()
        existing = self.profile.educations[0]
        existing_id = existing.id
        preview = preview_profile_import(variant.id, user=self.user, db=self.db)
        parsed = preview["educations"][0]
        self.assertEqual(parsed["institution"], "Galgotias College, Noida, India")
        self.assertEqual(
            parsed["degree"], "B.Tech — Computer Science & Engineering 2020 – 2024"
        )
        self.assertTrue(_same_education(existing, parsed))
        self.assertFalse(
            _same_education(
                existing,
                {**parsed, "institution": "Another College, Noida, India"},
            )
        )

        with patch("local_api.routers.resumes.sync_profile_to_legacy_config"):
            profile = apply_profile_import(
                variant.id,
                ResumeProfileImportRequest(education_indexes=[0]),
                user=self.user,
                db=self.db,
            )

        self.assertEqual(len(profile.educations), 1)
        self.assertEqual(profile.educations[0].id, existing_id)
        self.assertEqual(profile.educations[0].institution, existing.institution)
        self.assertEqual(profile.educations[0].degree, "B.Tech")


if __name__ == "__main__":
    unittest.main()
