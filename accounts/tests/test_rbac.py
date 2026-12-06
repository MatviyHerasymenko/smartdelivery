"""Role-based access control (RBAC) and verification gate tests (Stage 1)."""

from __future__ import annotations

from django.test import TestCase
from django.urls import reverse

from accounts.models import CourierProfile, CourierTransportType, User
from accounts.services import (
    register_client,
    register_courier,
    register_partner,
    set_user_active,
    verify_user,
)
from core.exceptions import DomainError


class RBACAccessTests(TestCase):
    def setUp(self):
        self.password = "ValidPass123!"
        self.client_user = register_client(
            email="rbac.client@example.com",
            password=self.password,
            full_name="Клієнт RBAC",
        )
        self.partner_user = register_partner(
            email="rbac.partner@example.com",
            password=self.password,
            full_name="Партнер RBAC",
        )
        self.courier_user = register_courier(
            email="rbac.courier@example.com",
            password=self.password,
            full_name="Кур'єр RBAC",
            phone="+380951112233",
            transport_type=CourierTransportType.BICYCLE,
        )
        self.admin_user = User.objects.create_superuser(
            email="rbac.admin@example.com",
            password=self.password,
            full_name="Адмін RBAC",
        )

        self.client_profile_url = reverse("accounts:client_profile")
        self.partner_url = reverse("accounts:partner_dashboard_stub")
        self.courier_url = reverse("accounts:courier_dashboard_stub")
        self.courier_profile_url = reverse("accounts:courier_profile")

    def test_anonymous_html_redirects_to_login_and_ajax_returns_401(self):
        for url in (
            self.client_profile_url,
            self.partner_url,
            self.courier_url,
            self.courier_profile_url,
        ):
            with self.subTest(url=url):
                resp_html = self.client.get(url)
                self.assertEqual(resp_html.status_code, 302)
                self.assertTrue(
                    resp_html["Location"].startswith(reverse("accounts:login"))
                )

                resp_ajax = self.client.get(
                    url,
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                self.assertEqual(resp_ajax.status_code, 401)
                payload = resp_ajax.json()
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error"]["code"], "authentication_required")

                resp_json_accept = self.client.get(
                    url,
                    HTTP_ACCEPT="application/json",
                )
                self.assertEqual(resp_json_accept.status_code, 401)

    def test_client_gets_403_on_partner_and_courier_routes(self):
        self.client.force_login(self.client_user)
        for url in (self.partner_url, self.courier_url, self.courier_profile_url):
            with self.subTest(url=url):
                resp_html = self.client.get(url)
                self.assertEqual(resp_html.status_code, 403)

                resp_ajax = self.client.get(
                    url,
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                self.assertEqual(resp_ajax.status_code, 403)
                self.assertEqual(resp_ajax.json()["error"]["code"], "forbidden")

    def test_partner_and_courier_cross_role_access_returns_403(self):
        verify_user(self.partner_user, actor=self.admin_user)
        verify_user(self.courier_user, actor=self.admin_user)

        self.client.force_login(self.partner_user)
        self.assertEqual(self.client.get(self.client_profile_url).status_code, 403)
        self.assertEqual(self.client.get(self.courier_url).status_code, 403)
        self.assertEqual(self.client.get(self.courier_profile_url).status_code, 403)

        self.client.force_login(self.courier_user)
        self.assertEqual(self.client.get(self.client_profile_url).status_code, 403)
        self.assertEqual(self.client.get(self.partner_url).status_code, 403)

    def test_unverified_partner_and_courier_blocked_until_admin_verifies(self):
        # Unverified partner
        self.client.force_login(self.partner_user)
        self.assertRedirects(
            self.client.get(self.partner_url),
            reverse("accounts:pending_verification"),
        )
        resp_ajax = self.client.get(
            self.partner_url,
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_ajax.status_code, 403)
        self.assertEqual(resp_ajax.json()["error"]["code"], "verification_required")

        # Verify partner via service -> access opens immediately
        verify_user(self.partner_user, actor=self.admin_user)
        self.assertEqual(self.client.get(self.partner_url).status_code, 200)
        resp_ok_ajax = self.client.get(
            self.partner_url,
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_ok_ajax.status_code, 200)
        self.assertTrue(resp_ok_ajax.json()["ok"])

        # Unverified courier
        self.client.force_login(self.courier_user)
        self.assertRedirects(
            self.client.get(self.courier_url),
            reverse("accounts:pending_verification"),
        )
        self.assertRedirects(
            self.client.get(self.courier_profile_url),
            reverse("accounts:pending_verification"),
        )
        resp_courier_ajax = self.client.get(
            self.courier_url,
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_courier_ajax.status_code, 403)
        self.assertEqual(
            resp_courier_ajax.json()["error"]["code"],
            "verification_required",
        )

        # Verify courier via service -> access opens immediately
        verify_user(self.courier_user, actor=self.admin_user)
        self.assertEqual(self.client.get(self.courier_url).status_code, 200)
        self.assertEqual(self.client.get(self.courier_profile_url).status_code, 200)

    def test_non_admin_cannot_verify_or_deactivate_via_service(self):
        with self.assertRaises(DomainError) as ctx:
            verify_user(self.partner_user, actor=self.client_user)
        self.assertEqual(ctx.exception.http_status, 403)

        with self.assertRaises(DomainError) as ctx2:
            set_user_active(self.partner_user, is_active=False, actor=self.client_user)
        self.assertEqual(ctx2.exception.http_status, 403)

    def test_deactivating_online_courier_turns_offline(self):
        verify_user(self.courier_user, actor=self.admin_user)
        CourierProfile.objects.filter(pk=self.courier_user.pk).update(is_online=True)

        set_user_active(self.courier_user, is_active=False, actor=self.admin_user)
        profile = CourierProfile.objects.get(pk=self.courier_user.pk)
        self.assertFalse(profile.is_online)
        self.assertIsNotNone(profile.online_changed_at)
