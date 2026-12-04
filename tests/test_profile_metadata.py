import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import db, tier_profiles
from app.applied_page import build_decisions_page


V2_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tier-profiles.v2.fixture.json"


class DatabaseMigrationTests(unittest.TestCase):
    def test_additive_job_metadata_columns_back_up_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(path)
            conn.execute("""CREATE TABLE jobs(
                id INTEGER PRIMARY KEY,
                title TEXT,
                company TEXT,
                location TEXT,
                url TEXT UNIQUE,
                description TEXT,
                source TEXT,
                score INTEGER,
                matches TEXT,
                redflags TEXT,
                fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""")
            conn.execute("""CREATE TABLE decisions(
                job_key TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                company TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                score INTEGER NOT NULL DEFAULT 0,
                applied_at TEXT,
                created_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            )""")
            conn.execute(
                "INSERT INTO jobs(title, company, url, description, source, score, matches, redflags) "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("Old role", "Legacy Co", "https://example.com/old", "old body",
                 "global", 7, "[]", "[]"),
            )
            conn.execute(
                "INSERT INTO decisions(job_key, status, title, company, source, score) "
                "VALUES(?,?,?,?,?,?)",
                ("old-key", "applied", "Old role", "Legacy Co", "global", 7),
            )
            conn.commit()
            conn.close()

            old_path = db.DB_PATH
            db.DB_PATH = path
            try:
                db.init_db()
                columns_conn = db.get_conn()
                try:
                    columns = {
                        row["name"]
                        for row in columns_conn.execute("PRAGMA table_info(jobs)").fetchall()
                    }
                    decision_columns = {
                        row["name"]
                        for row in columns_conn.execute("PRAGMA table_info(decisions)").fetchall()
                    }
                finally:
                    columns_conn.close()
                self.assertIn("batch_id", columns)
                self.assertIn("fetched_under_profile", columns)
                self.assertIn("profile_name", decision_columns)
                jobs = db.get_jobs()
                self.assertEqual(len(jobs), 1)
                self.assertEqual(jobs[0]["title"], "Old role")
                self.assertIsNone(jobs[0]["batch_id"])
                self.assertIsNone(jobs[0]["fetched_under_profile"])
                decision = db.get_decision("old-key")
                self.assertEqual(decision["title"], "Old role")
                self.assertEqual(decision["profile_name"], "")
            finally:
                db.DB_PATH = old_path

            backups = list(Path(tmp).glob("legacy.db.bak-*"))
            self.assertEqual(len(backups), 1)
            backup = sqlite3.connect(backups[0])
            try:
                columns = {
                    row[1] for row in backup.execute("PRAGMA table_info(jobs)").fetchall()
                }
                decision_columns = {
                    row[1] for row in backup.execute("PRAGMA table_info(decisions)").fetchall()
                }
                count = backup.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
                decision_count = backup.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
            finally:
                backup.close()
            self.assertNotIn("batch_id", columns)
            self.assertNotIn("profile_name", decision_columns)
            self.assertEqual(count, 1)
            self.assertEqual(decision_count, 1)


class BatchMetadataTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tempdir.name) / "batches.db"
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tempdir.cleanup()

    def _job(self, url, title="Role", **extra):
        return {
            "title": title,
            "company": "Example",
            "url": url,
            "desc": "body",
            "score": 1,
            "matches": [],
            "redFlags": [],
            **extra,
        }

    def test_rows_keep_the_latest_batch_and_new_imports_are_stamped(self):
        db.save_jobs(
            [self._job("https://example.com/old")],
            "local",
            batch_id="20261110T080000-old001",
            profile_id="local-core",
        )
        db.save_jobs(
            [self._job("https://example.com/new")],
            "local",
            batch_id="20261110T090000-new001",
            profile_id="local-adjacent",
        )
        db.set_latest_batch("local", "20261110T090000-new001")

        rows = {row["url"]: row for row in db.get_jobs("local")}
        self.assertEqual(
            rows["https://example.com/old"]["batch_id"], "20261110T080000-old001"
        )
        self.assertEqual(
            rows["https://example.com/old"]["fetched_under_profile"], "local-core"
        )
        self.assertEqual(
            rows["https://example.com/new"]["batch_id"], "20261110T090000-new001"
        )
        self.assertEqual(db.get_latest_batches()["local"], "20261110T090000-new001")

    def test_replace_restamps_the_latest_run_and_keeps_one_row(self):
        db.save_jobs(
            [self._job("https://example.com/role")],
            "global",
            batch_id="batch-one",
            profile_id="global-core",
        )
        db.save_jobs(
            [self._job("https://example.com/role")],
            "global",
            batch_id="batch-two",
            profile_id="global-adjacent",
        )
        rows = db.get_jobs("global")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["batch_id"], "batch-two")
        self.assertEqual(rows[0]["fetched_under_profile"], "global-adjacent")

    def test_latest_batch_rejects_unknown_scopes(self):
        self.assertFalse(db.set_latest_batch("both", "batch"))
        self.assertEqual(db.get_latest_batches(), {})


class ActiveProfileTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tempdir.name) / "profiles.db"
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tempdir.cleanup()

    def test_each_scope_has_an_independent_active_profile(self):
        self.assertEqual(
            db.get_active_profiles(), {"global": "custom", "local": "custom"}
        )
        self.assertTrue(db.set_active_profile_id("global", "global-core"))
        self.assertEqual(db.get_active_profile_id("global"), "global-core")
        self.assertEqual(db.get_active_profile_id("local"), "custom")
        self.assertFalse(db.set_active_profile_id("both", "global-core"))
        self.assertFalse(db.set_active_profile_id("global", "  "))

    def test_active_profiles_persist_per_scope(self):
        self.assertTrue(db.set_active_profile_id("global", "global-core"))
        self.assertTrue(db.set_active_profile_id("local", "local-core"))

        # A fresh connection/initialisation must read the same per-scope values.
        db.init_db()
        self.assertEqual(
            db.get_active_profiles(),
            {"global": "global-core", "local": "local-core"},
        )

        # Updating one scope must leave the other scope untouched.
        self.assertTrue(db.set_active_profile_id("global", "global-adjacent"))
        self.assertEqual(
            db.get_active_profiles(),
            {"global": "global-adjacent", "local": "local-core"},
        )

    def test_endpoint_accepts_only_a_matching_v2_profile(self):
        import run

        previous = (run._v2_profiles, run._v2_profile_map)
        profiles = tier_profiles.load_v2_profiles(V2_FIXTURE)
        run._v2_profiles = profiles
        run._v2_profile_map = {profile["id"]: profile for profile in profiles}
        try:
            def call(payload):
                class FakeHandler:
                    def _read_json(self):
                        return payload

                    def _respond_json(self, code, body):
                        self.code = code
                        self.body = body

                handler = FakeHandler()
                with mock.patch.object(run, "_build_dashboard"), \
                        mock.patch.object(run, "_profiles_payload", return_value={}):
                    run.DashboardHandler._handle_set_active_profile(handler)
                return handler

            handler = call({"scope": "global", "profile_id": "global-core"})
            self.assertEqual(handler.code, 200)
            self.assertEqual(db.get_active_profile_id("global"), "global-core")

            # A Global profile cannot be selected for the Local scope.
            handler = call({"scope": "local", "profile_id": "global-core"})
            self.assertEqual(handler.code, 400)
            self.assertEqual(db.get_active_profile_id("local"), "custom")

            handler = call({"scope": "global", "profile_id": "missing"})
            self.assertEqual(handler.code, 400)
            self.assertEqual(db.get_active_profile_id("global"), "global-core")

            handler = call({"scope": "global", "profile_id": "custom"})
            self.assertEqual(handler.code, 200)
            self.assertEqual(db.get_active_profile_id("global"), "custom")
        finally:
            run._v2_profiles, run._v2_profile_map = previous


class ProfileReloadAndResetTests(unittest.TestCase):
    def setUp(self):
        import run

        self.run = run
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tempdir.name) / "catalog.db"
        db.init_db()
        self.profiles = tier_profiles.load_v2_profiles(V2_FIXTURE)
        self.profile_map = {profile["id"]: profile for profile in self.profiles}

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tempdir.cleanup()

    @staticmethod
    def _handler():
        class FakeHandler:
            def _respond_json(self, code, body):
                self.code = code
                self.body = body

        return FakeHandler()

    def _patches(self, path):
        return (
            mock.patch.object(self.run, "_v2_profiles", self.profiles),
            mock.patch.object(self.run, "_v2_profile_map", self.profile_map),
            mock.patch.object(self.run, "_v2_profiles_error", None),
            mock.patch.object(tier_profiles, "TIER_V2_PATH", path),
            mock.patch.object(self.run, "_build_dashboard"),
        )

    def test_reload_keeps_the_previous_catalog_when_the_file_is_invalid(self):
        invalid = Path(self.tempdir.name) / "invalid.v2.json"
        invalid.write_text("{not valid json", encoding="utf-8")
        handler = self._handler()
        patches = self._patches(invalid)
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            self.run.DashboardHandler._handle_profiles_reload(handler)

            self.assertEqual(handler.code, 500)
            self.assertEqual(
                [profile["id"] for profile in self.run._v2_profiles],
                [profile["id"] for profile in self.profiles],
            )
            self.assertTrue(self.run._v2_profiles_error)
            self.assertEqual(handler.body["status"], "error")
            self.assertTrue(handler.body["v2"]["loaded"])
            self.assertEqual(handler.body["v2"]["count"], len(self.profiles))
            self.assertIn("error", handler.body)

    def test_reload_with_a_missing_file_falls_back_to_custom(self):
        db.set_active_profile_id("global", "global-core")
        missing = Path(self.tempdir.name) / "absent.v2.json"
        handler = self._handler()
        patches = self._patches(missing)
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            self.run.DashboardHandler._handle_profiles_reload(handler)

            self.assertEqual(handler.code, 500)
            self.assertEqual(self.run._v2_profiles, [])
            self.assertEqual(self.run._v2_profile_map, {})
            self.assertEqual(self.run._v2_profiles_error, "not found")
            self.assertEqual(handler.body["status"], "error")
            self.assertFalse(handler.body["v2"]["loaded"])
            self.assertEqual(handler.body["v2"]["count"], 0)
            self.assertEqual(handler.body["active"]["global"]["id"], "custom")
            self.assertEqual(
                handler.body["active"]["global"]["name"], "Custom (workspace)"
            )

    def test_reset_switches_both_scopes_to_custom(self):
        db.save_scoring_profile({"core_weight": 9})
        db.set_active_profile_id("global", "global-core")
        db.set_active_profile_id("local", "local-core")
        handler = self._handler()
        with mock.patch.object(self.run, "_build_dashboard"), \
                mock.patch.object(self.run, "_load_scoring_profile"):
            self.run.DashboardHandler._handle_profile_reset(handler)

        self.assertEqual(handler.code, 200)
        self.assertEqual(handler.body["status"], "ok")
        self.assertEqual(
            db.get_active_profiles(), {"global": "custom", "local": "custom"}
        )
        self.assertIsNone(db.get_scoring_profile())


class DecisionSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tempdir.name) / "decisions.db"
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tempdir.cleanup()

    def test_decision_snapshot_keeps_the_profile_name(self):
        self.assertTrue(db.set_decision(
            "snapshot-key",
            "applied",
            snapshot={
                "title": "Platform Engineer",
                "company": "Example Co",
                "source": "global",
                "score": 22,
                "profileName": "Global core",
            },
        ))
        decision = db.get_decision("snapshot-key")
        self.assertEqual(decision["profile_name"], "Global core")
        page = build_decisions_page([decision], "applied")
        self.assertIn("Global core", page)
        self.assertIn("Score 22", page)


class ReadTimeRescoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tempdir.name) / "rescore.db"
        db.init_db()
        db.add_keyword("focus", "react", "core_skills", "global")

        import run

        self.run = run
        self.previous = {
            "global": run._global_jobs,
            "local": run._local_jobs,
            "profile": run._scoring_profile,
            "loaded": run._profile_loaded,
            "v2": run._v2_profiles,
            "v2_map": run._v2_profile_map,
            "v2_error": run._v2_profiles_error,
        }
        run._global_jobs = [{
            "title": "React Engineer",
            "company": "Example",
            "location": "Remote",
            "url": "https://example.com/react",
            "desc": "Build interfaces",
            "source": "global",
            "batch_id": "batch-read",
            "fetched_under_profile": "custom",
        }]
        run._local_jobs = []
        run._scoring_profile = None
        run._profile_loaded = True
        run._v2_profiles = []
        run._v2_profile_map = {}
        run._v2_profiles_error = "not found"

    def tearDown(self):
        self.run._global_jobs = self.previous["global"]
        self.run._local_jobs = self.previous["local"]
        self.run._scoring_profile = self.previous["profile"]
        self.run._profile_loaded = self.previous["loaded"]
        self.run._v2_profiles = self.previous["v2"]
        self.run._v2_profile_map = self.previous["v2_map"]
        self.run._v2_profiles_error = self.previous["v2_error"]
        db.DB_PATH = self.old_path
        self.tempdir.cleanup()

    def _call(self):
        with mock.patch.object(self.run.db, "save_jobs") as save:
            first = self.run._api_jobs()
            second = self.run._api_jobs()
        save.assert_not_called()
        return first, second

    def test_repeated_rescoring_is_deterministic_and_never_saves(self):
        first, second = self._call()
        strip = lambda rows: [
            {key: value for key, value in row.items() if key != "scored_at"}
            for row in rows
        ]
        self.assertEqual(strip(first), strip(second))
        self.assertEqual(first[0]["score"], 8)
        self.assertEqual(first[0]["profile_id"], "custom")
        self.assertEqual(first[0]["batch_id"], "batch-read")
        self.assertEqual(first[0]["fetched_under_profile"], "custom")
        self.assertTrue(first[0]["scored_at"])

    def test_switching_to_a_v2_profile_rescores_on_read(self):
        profiles = tier_profiles.load_v2_profiles(V2_FIXTURE)
        self.run._v2_profiles = profiles
        self.run._v2_profile_map = {profile["id"]: profile for profile in profiles}
        db.set_active_profile_id("global", "global-core")
        self.run._global_jobs[0]["title"] = "Software Engineer"
        self.run._global_jobs[0]["desc"] = "react"

        first, second = self._call()
        self.assertEqual(first[0]["score"], 4)  # Core skills 4; no Role-type group.
        self.assertEqual(first[0]["profile_id"], "global-core")
        self.assertEqual(first[0]["profileName"], "Global Core")
        self.assertEqual(
            {key: value for key, value in first[0].items() if key != "scored_at"},
            {key: value for key, value in second[0].items() if key != "scored_at"},
        )

    def test_missing_v2_file_falls_back_to_custom(self):
        db.set_active_profile_id("global", "global-core")
        missing = Path(self.tempdir.name) / "absent.v2.json"
        try:
            self.assertFalse(self.run._reload_tier_profiles(missing))
            self.assertEqual(self.run._v2_profiles_error, "not found")
            entry = self.run._active_profile_entry("global")
            self.assertEqual(entry["id"], "custom")
            self.assertEqual(entry["name"], "Custom (workspace)")
        finally:
            self.run._v2_profiles = self.previous["v2"]
            self.run._v2_profile_map = self.previous["v2_map"]
            self.run._v2_profiles_error = self.previous["v2_error"]


if __name__ == "__main__":
    unittest.main()
