from __future__ import annotations

import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from config import AppConfig
from local_api.database import Base
from local_api.models import User
from local_api.routers.auth import seed_profile_from_config
from local_api.services import sync_profile_to_legacy_config


def database_session() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return Session(engine, expire_on_commit=False)


class ProfileImportTests(unittest.TestCase):
    def test_existing_autofill_is_fully_seeded_without_writing_config(self):
        config = AppConfig(
            name="Owner",
            email="owner@example.test",
            phone="123",
            location="India",
            experience_years=2,
            search={"save_min_score": 0.6},
            autofill={
                "total_experience": "2.25",
                "current_status": "Currently working",
                "current_title": "SDE 1",
                "current_ctc": "7.5 LPA",
                "expected_ctc": "14",
                "notice_period": "20 days",
                "gender": "Male",
                "date_of_birth": "22/01/2003",
                "work_authorized_india": "Yes",
                "requires_sponsorship": "No",
                "willing_to_relocate": "Yes",
                "work_preference": "Remote",
                "preferred_locations": ["Remote", "Gurugram"],
                "experience": {"Node.js": "3", "Python": "2"},
                "highest_qualification": "BTech",
                "college": "Example College",
                "education_start_year": "2020",
                "graduation_year": "2024",
                "cgpa": "7.8",
                "current_company": "Example Co",
                "full_time_organizations": "Example Co",
                "internship_organizations": "Example Labs",
                "certifications": ["Example Certificate"],
            },
        )
        db = database_session()
        try:
            user = User(
                email="owner@example.test",
                password_hash="unused",
                display_name="Owner",
            )
            db.add(user)
            db.flush()
            with patch("local_api.routers.auth.load_config", return_value=config):
                profile = seed_profile_from_config(db, user)
                db.commit()

            self.assertEqual(profile.total_experience_months, 27)
            self.assertEqual(str(profile.current_ctc), "7.5")
            self.assertEqual(str(profile.expected_ctc), "14")
            self.assertEqual(profile.notice_period_days, 20)
            self.assertEqual(profile.gender, "male")
            self.assertEqual(profile.date_of_birth.isoformat(), "2003-01-22")
            self.assertFalse(profile.requires_sponsorship)
            self.assertTrue(profile.willing_to_relocate)
            self.assertEqual(profile.remote_preference, "remote")
            self.assertEqual({item.name for item in profile.skills}, {"Node.js", "Python"})
            self.assertEqual(profile.educations[0].institution, "Example College")
            self.assertEqual(profile.certifications[0].name, "Example Certificate")
            self.assertEqual(profile.custom_answers["current_company"], "Example Co")
        finally:
            db.close()

    def test_profile_sync_preserves_unmodeled_work_until_user_edits_it(self):
        config = AppConfig(
            autofill={
                "current_company": "Existing Company",
                "full_time_organizations": "Existing Company",
                "internship_organizations": "Existing Internship",
                "certifications": ["Existing Certificate"],
            },
            credentials={"linkedin": {"email": "kept", "password": "kept"}},
            database={"name": "kept"},
        )
        db = database_session()
        try:
            user = User(
                email="owner@example.test",
                password_hash="unused",
                display_name="Owner",
            )
            db.add(user)
            db.flush()
            profile = seed_profile_from_config(
                db,
                user,
            )
            profile.work_authorization = "Authorized to work in India"
            db.commit()
            saved: list[AppConfig] = []
            with (
                patch("local_api.services.load_config", return_value=config),
                patch("local_api.services.save_config", side_effect=saved.append),
            ):
                sync_profile_to_legacy_config(db, user.id)

            result = saved[0]
            self.assertEqual(result.autofill["current_company"], "Existing Company")
            self.assertEqual(result.autofill["full_time_organizations"], "Existing Company")
            self.assertEqual(result.autofill["certifications"], ["Existing Certificate"])
            self.assertEqual(result.autofill["work_authorized_india"], "Yes")
            self.assertEqual(result.credentials["linkedin"]["password"], "kept")
            self.assertEqual(result.database["name"], "kept")
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
