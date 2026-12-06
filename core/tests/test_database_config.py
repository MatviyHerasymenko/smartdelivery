"""PostgreSQL configuration and migration integrity tests (Stage 0)."""

from __future__ import annotations

from io import StringIO

from django.conf import settings
from django.core.management import call_command
from django.db import connection
from django.test import TestCase


class DatabaseConfigTests(TestCase):
    def test_database_backend_is_postgresql(self):
        self.assertEqual(connection.vendor, "postgresql")
        self.assertEqual(
            settings.DATABASES["default"]["ENGINE"],
            "django.db.backends.postgresql",
        )

    def test_core_project_settings_invariants(self):
        self.assertTrue(settings.USE_TZ)
        self.assertEqual(settings.TIME_ZONE, "Europe/Kyiv")
        self.assertEqual(settings.LANGUAGE_CODE, "uk")
        self.assertEqual(settings.AUTH_USER_MODEL, "accounts.User")

    def test_no_unapplied_or_missing_migrations(self):
        out = StringIO()
        call_command("makemigrations", "--check", "--dry-run", stdout=out)

    def test_sd_forbid_mutation_sql_function_exists(self):
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT proname
                FROM pg_proc
                WHERE proname = 'sd_forbid_mutation'
                """
            )
            row = cursor.fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "sd_forbid_mutation")

    def test_referrer_policy_allows_osm_tile_origin(self):
        self.assertEqual(
            settings.SECURE_REFERRER_POLICY,
            "strict-origin-when-cross-origin",
        )
        resp = self.client.get("/accounts/login/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.headers.get("Referrer-Policy"),
            "strict-origin-when-cross-origin",
        )
