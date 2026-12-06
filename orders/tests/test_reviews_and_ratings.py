"""PostgreSQL tests for venue & courier star ratings, reviews, RBAC, moderation, and UI."""

from __future__ import annotations

import json
import uuid
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import CourierTransportType, User
from accounts.services import (
    register_client,
    register_courier,
    register_partner,
    verify_user,
)
from catalog.models import Venue, VenueCategory, Weekday, WorkingHoursMode
from catalog.selectors import list_catalog_venues
from catalog.services import (
    create_menu_item,
    create_menu_section,
    update_working_hours,
)
from core.exceptions import DomainError, ValidationFailed
from courier.services import (
    accept_order,
    deliver_order,
    fail_delivery,
    pickup_order,
    set_courier_online_status,
)
from orders.cart_services import add_to_cart
from orders.checkout_services import create_order_from_cart
from orders.constants import OrderStatus, PaymentMethod, ReasonCode
from orders.models import CourierReview, Order, VenueReview
from orders.review_selectors import (
    get_courier_rating_summary,
    get_courier_reviews,
    get_venue_rating_summary,
    get_venue_reviews,
)
from orders.review_services import (
    set_review_visibility,
    submit_courier_review,
    submit_order_reviews,
    submit_venue_review,
)
from orders.services import cancel_order_by_client, confirm_order, mark_order_ready


class ReviewsAndRatingsTests(TestCase):
    """End-to-end PostgreSQL tests for VenueReview & CourierReview."""

    def setUp(self) -> None:
        self.admin = User.objects.create_superuser(
            email="rev.admin@example.com",
            password="Password123!",
            full_name="Адмін Відгуків",
            phone="+380671000001",
        )
        self.category = VenueCategory.objects.create(
            name="Ресторани",
            slug="restaurants-rev",
            sort_order=1,
            is_active=True,
        )
        self.client_a = register_client(
            email="rev.client.a@example.com",
            password="Password123!",
            full_name="Олена Коваленко",
            phone="+380671000011",
        )
        self.client_b = register_client(
            email="rev.client.b@example.com",
            password="Password123!",
            full_name="Андрій Шевченко",
            phone="+380671000012",
        )
        self.partner_a = register_partner(
            email="rev.partner.a@example.com",
            password="Password123!",
            full_name="Партнер А",
            phone="+380671000021",
            venue_data={
                "name": "Піца Альфа",
                "category": self.category,
                "phone": "+380671000022",
                "address_text": "Хрещатик 10",
                "latitude": Decimal("50.450100"),
                "longitude": Decimal("30.523400"),
            },
        )
        verify_user(self.partner_a, actor=self.admin)
        self.partner_a.refresh_from_db()
        self.venue_a = Venue.objects.get(owner=self.partner_a)
        update_working_hours(
            self.venue_a,
            actor=self.admin,
            schedule_entries=[
                {"weekday": day, "mode": WorkingHoursMode.ALL_DAY, "opens_at": None, "closes_at": None}
                for day in Weekday.values
            ],
        )
        self.section_a = create_menu_section(self.venue_a, actor=self.partner_a, name="Піца")
        self.dish_a1 = create_menu_item(
            self.section_a, actor=self.partner_a, name="Маргарита", price=Decimal("180.00")
        )
        self.dish_a2 = create_menu_item(
            self.section_a, actor=self.partner_a, name="Пепероні", price=Decimal("210.00")
        )

        self.partner_b = register_partner(
            email="rev.partner.b@example.com",
            password="Password123!",
            full_name="Партнер Б",
            phone="+380671000031",
            venue_data={
                "name": "Суші Бета",
                "category": self.category,
                "phone": "+380671000032",
                "address_text": "Хрещатик 12",
                "latitude": Decimal("50.450200"),
                "longitude": Decimal("30.523500"),
            },
        )
        verify_user(self.partner_b, actor=self.admin)
        self.partner_b.refresh_from_db()
        self.venue_b = Venue.objects.get(owner=self.partner_b)
        update_working_hours(
            self.venue_b,
            actor=self.admin,
            schedule_entries=[
                {"weekday": day, "mode": WorkingHoursMode.ALL_DAY, "opens_at": None, "closes_at": None}
                for day in Weekday.values
            ],
        )
        self.section_b = create_menu_section(self.venue_b, actor=self.partner_b, name="Роли")
        self.dish_b1 = create_menu_item(
            self.section_b, actor=self.partner_b, name="Філадельфія", price=Decimal("260.00")
        )

        self.courier_user = register_courier(
            email="rev.courier@example.com",
            password="Password123!",
            full_name="Ігор Мельник",
            phone="+380671000041",
            transport_type=CourierTransportType.BICYCLE,
        )
        verify_user(self.courier_user, actor=self.admin)
        self.courier_user.refresh_from_db()
        self.courier = self.courier_user.courier_profile
        set_courier_online_status(self.courier_user, is_online=True)

    def _create_order(
        self,
        *,
        buyer: User | None = None,
        dish=None,
        partner: User | None = None,
        deliver: bool = True,
        fail: bool = False,
        cancel: bool = False,
    ) -> Order:
        buyer = buyer or self.client_a
        dish = dish or self.dish_a1
        partner = partner or self.partner_a
        add_to_cart(buyer, menu_item_id=dish.pk, quantity=1)
        order, _ = create_order_from_cart(
            buyer,
            checkout_token=uuid.uuid4(),
            payment_method=PaymentMethod.CARD,
            address_lat=Decimal("50.451000"),
            address_lng=Decimal("30.524000"),
            address_text="Хрещатик 20",
            contact_phone=buyer.phone,
        )
        if cancel:
            cancel_order_by_client(order.pk, buyer, reason_text="Передумав")
            order.refresh_from_db()
            return order
        if not deliver and not fail:
            return order

        confirm_order(order.pk, partner, estimated_prep_minutes=20)
        mark_order_ready(order.pk, partner)
        accept_order(order.pk, self.courier_user)
        pickup_order(order.pk, self.courier_user)
        order.refresh_from_db()
        if fail:
            fail_delivery(
                order.pk,
                self.courier_user,
                reason_code=ReasonCode.CLIENT_UNREACHABLE,
                reason_text="Не відповідав",
            )
        else:
            deliver_order(order.pk, self.courier_user, delivery_pin=order.delivery_pin)
        order.refresh_from_db()
        return order

    def test_postgres_check_and_unique_constraints_and_order_freeze(self) -> None:
        """PostgreSQL enforces rating 1..5 CHECK, 1-to-1 uniqueness, and keeps Order frozen."""
        order = self._create_order(deliver=True)

        # Rating 0 or 6 violates PostgreSQL CHECK constraint
        for bad_rating in (0, 6):
            with self.subTest(bad_rating=bad_rating):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        VenueReview.objects.create(
                            order=order,
                            venue=self.venue_a,
                            client=self.client_a,
                            rating=bad_rating,
                        )
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        CourierReview.objects.create(
                            order=order,
                            courier=self.courier,
                            client=self.client_a,
                            rating=bad_rating,
                        )

        # Valid reviews succeed on a frozen delivered order
        vr = submit_venue_review(order.pk, self.client_a, rating=5, comment="Смачно!")
        cr = submit_courier_review(order.pk, self.client_a, rating=4, comment="Швидко!")
        self.assertEqual(vr.rating, 5)
        self.assertEqual(cr.rating, 4)

        # Duplicate reviews blocked both by service and by DB unique constraint
        with self.assertRaises(ValidationFailed):
            submit_venue_review(order.pk, self.client_a, rating=3)
        with self.assertRaises(ValidationFailed):
            submit_courier_review(order.pk, self.client_a, rating=2)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                VenueReview.objects.create(
                    order=order,
                    venue=self.venue_a,
                    client=self.client_a,
                    rating=4,
                )

        # Final Order row itself remains frozen by orders_order_guard()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Order.objects.filter(pk=order.pk).update(customer_comment="hack")

    def test_service_rbac_status_validation_and_atomicity(self) -> None:
        """Only owning client on a delivered order can review; atomic rollback on partial error."""
        pending_order = self._create_order(deliver=False)
        cancelled_order = self._create_order(deliver=False, cancel=True)
        failed_order = self._create_order(deliver=False, fail=True)
        delivered_order = self._create_order(deliver=True)

        # Non-delivered orders cannot be reviewed
        for bad_order in (pending_order, cancelled_order, failed_order):
            with self.assertRaises(ValidationFailed):
                submit_venue_review(bad_order.pk, self.client_a, rating=5)
            with self.assertRaises(ValidationFailed):
                submit_courier_review(bad_order.pk, self.client_a, rating=5)

        # Foreign client, partner, courier cannot review Client A's order (403)
        for forbidden_actor in (self.client_b, self.partner_a, self.courier_user):
            with self.assertRaises(DomainError) as ctx:
                submit_order_reviews(delivered_order.pk, forbidden_actor, venue_rating=5)
            self.assertEqual(ctx.exception.http_status, 403)

        # Invalid rating formats / empty submission rejected
        with self.assertRaises(ValidationFailed):
            submit_order_reviews(delivered_order.pk, self.client_a)
        with self.assertRaises(ValidationFailed):
            submit_venue_review(delivered_order.pk, self.client_a, rating=True)
        with self.assertRaises(ValidationFailed):
            submit_venue_review(delivered_order.pk, self.client_a, rating=5, comment="x" * 1001)

        # Atomic rollback: valid venue_rating + invalid courier_rating saves NEITHER
        with self.assertRaises(ValidationFailed):
            submit_order_reviews(
                delivered_order.pk,
                self.client_a,
                venue_rating=5,
                venue_comment="Ок",
                courier_rating=9,
            )
        self.assertFalse(VenueReview.objects.filter(order=delivered_order).exists())
        self.assertFalse(CourierReview.objects.filter(order=delivered_order).exists())

        # Valid combined submission saves BOTH
        res = submit_order_reviews(
            delivered_order.pk,
            self.client_a,
            venue_rating=5,
            venue_comment="Гаряча піца",
            courier_rating=4,
            courier_comment="Привітний кур'єр",
        )
        self.assertIsNotNone(res["venue_review"])
        self.assertIsNotNone(res["courier_review"])

    def test_rating_aggregation_catalog_sorting_and_moderation(self) -> None:
        """Averages round half-up, catalog sorts by rating without join skew, moderation hides."""
        o1 = self._create_order(buyer=self.client_a, dish=self.dish_a1, partner=self.partner_a)
        o2 = self._create_order(buyer=self.client_b, dish=self.dish_a2, partner=self.partner_a)
        o3 = self._create_order(buyer=self.client_a, dish=self.dish_a1, partner=self.partner_a)
        o_b = self._create_order(buyer=self.client_a, dish=self.dish_b1, partner=self.partner_b)

        # Venue A: 5, 4, 4 -> avg 4.333... -> 4.3; Courier: 5, 5, 4 -> 4.666... -> 4.7
        r1 = submit_venue_review(o1.pk, self.client_a, rating=5, comment="Топ")
        submit_venue_review(o2.pk, self.client_b, rating=4, comment="Добре")
        submit_venue_review(o3.pk, self.client_a, rating=4, comment="Норм")
        submit_courier_review(o1.pk, self.client_a, rating=5)
        submit_courier_review(o2.pk, self.client_b, rating=5)
        submit_courier_review(o3.pk, self.client_a, rating=4)

        # Venue B: 5 -> avg 5.0
        submit_venue_review(o_b.pk, self.client_a, rating=5, comment="Ідеальні суші")

        v_a_summary = get_venue_rating_summary(self.venue_a, include_distribution=True)
        self.assertEqual(v_a_summary.average, Decimal("4.3"))
        self.assertEqual(v_a_summary.count, 3)
        self.assertEqual(v_a_summary.distribution[5], 1)
        self.assertEqual(v_a_summary.distribution[4], 2)

        c_summary = get_courier_rating_summary(self.courier, include_distribution=True)
        self.assertEqual(c_summary.average, Decimal("4.7"))
        self.assertEqual(c_summary.count, 3)

        # Catalog sorting by rating places Venue B (5.0) before Venue A (4.3)
        ranked = list_catalog_venues(sort_by="rating")
        self.assertEqual(ranked[0].venue.pk, self.venue_b.pk)
        self.assertEqual(ranked[0].avg_rating, Decimal("5.0"))
        self.assertEqual(ranked[1].venue.pk, self.venue_a.pk)
        self.assertEqual(ranked[1].avg_rating, Decimal("4.3"))
        self.assertEqual(ranked[1].reviews_count, 3)

        # Non-admin cannot moderate reviews
        with self.assertRaises(DomainError) as ctx:
            set_review_visibility(r1, self.partner_a, is_visible=False)
        self.assertEqual(ctx.exception.http_status, 403)

        # Admin hides the 5-star review of Venue A -> avg drops to 4.0, count=2
        set_review_visibility(r1, self.admin, is_visible=False)
        updated_summary = get_venue_rating_summary(self.venue_a)
        self.assertEqual(updated_summary.average, Decimal("4.0"))
        self.assertEqual(updated_summary.count, 2)
        self.assertEqual(len(get_venue_reviews(self.venue_a)), 2)

        # Restoring brings it back to 4.3, count=3
        set_review_visibility(r1, self.admin, is_visible=True)
        self.assertEqual(get_venue_rating_summary(self.venue_a).average, Decimal("4.3"))

    def test_http_views_json_polling_and_admin_actions(self) -> None:
        """Full HTTP integration across Client, Catalog, Partner, Courier, and Admin."""
        order = self._create_order(deliver=True)

        client_http = Client()
        client_http.force_login(self.client_a)

        # Order detail shows review form before submission
        detail_before = client_http.get(reverse("orders:detail", args=[order.pk]))
        self.assertEqual(detail_before.status_code, 200)
        self.assertContains(detail_before, "sdOrderReviewForm")

        # Submit both venue & courier reviews via HTML POST
        post_resp = client_http.post(
            reverse("orders:submit_reviews", args=[order.pk]),
            data={
                "venue_rating": "5",
                "venue_comment": "Найкраща Маргарита в Києві!",
                "courier_rating": "5",
                "courier_comment": "Блискавична доставка!",
            },
            follow=True,
        )
        self.assertEqual(post_resp.status_code, 200)
        self.assertContains(post_resp, "Усі відгуки залишено")
        self.assertContains(post_resp, "Найкраща Маргарита в Києві!")
        self.assertContains(post_resp, "Блискавична доставка!")

        # Client order history shows rating badges
        hist_resp = client_http.get(reverse("orders:history"))
        self.assertEqual(hist_resp.status_code, 200)
        self.assertContains(hist_resp, "Заклад 5/5")
        self.assertContains(hist_resp, "Кур'єр 5/5")

        # Client status poll includes courier rating
        poll_resp = client_http.get(reverse("orders:status_poll", args=[order.pk]))
        self.assertEqual(poll_resp.status_code, 200)
        courier_data = poll_resp.json()["data"]["courier"]
        self.assertEqual(courier_data["rating_avg"], "5.0")
        self.assertEqual(courier_data["reviews_count"], 1)

        # Public catalog & venue detail display the rating & anonymized reviewer name ("Олена К.")
        home_resp = Client().get(reverse("catalog:home") + "?sort=rating")
        self.assertEqual(home_resp.status_code, 200)
        self.assertContains(home_resp, "5,0")

        venue_resp = Client().get(reverse("catalog:venue_detail", args=[self.venue_a.pk]))
        self.assertEqual(venue_resp.status_code, 200)
        self.assertContains(venue_resp, "Найкраща Маргарита в Києві!")
        self.assertContains(venue_resp, "Олена К.")

        # Partner dashboard shows venue rating & review
        partner_http = Client()
        partner_http.force_login(self.partner_a)
        p_resp = partner_http.get(reverse("orders:partner_dashboard"))
        self.assertEqual(p_resp.status_code, 200)
        self.assertContains(p_resp, "Найкраща Маргарита в Києві!")

        # Courier screens (queue, active, history, profile) display courier rating & review
        courier_http = Client()
        courier_http.force_login(self.courier_user)
        for url_name in ("courier:queue", "courier:active_order", "courier:history", "accounts:courier_profile"):
            r = courier_http.get(reverse(url_name))
            self.assertEqual(r.status_code, 200, f"Failed for {url_name}")
            self.assertContains(r, "5.0")
        prof_resp = courier_http.get(reverse("accounts:courier_profile"))
        self.assertContains(prof_resp, "Блискавична доставка!")
        self.assertEqual(len(get_courier_reviews(self.courier)), 1)

        # AJAX JSON submission on a second order works & rejects foreign user (403)
        order2 = self._create_order(deliver=True)
        other_http = Client()
        other_http.force_login(self.client_b)
        r_forbid = other_http.post(
            reverse("orders:submit_reviews", args=[order2.pk]),
            data=json.dumps({"venue_rating": 5}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_forbid.status_code, 403)

        r_ajax = client_http.post(
            reverse("orders:submit_reviews", args=[order2.pk]),
            data=json.dumps({"venue_rating": 4, "venue_comment": "Добре!"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_ajax.status_code, 200)
        self.assertTrue(r_ajax.json()["ok"])

        # Admin moderation views are accessible, readonly (no add/delete), and hide action works
        admin_http = Client()
        admin_http.force_login(self.admin)
        vr = VenueReview.objects.get(order=order)
        self.assertEqual(admin_http.get("/admin/orders/venuereview/").status_code, 200)
        self.assertEqual(admin_http.get("/admin/orders/courierreview/").status_code, 200)
        self.assertEqual(admin_http.get("/admin/orders/venuereview/add/").status_code, 403)
        self.assertEqual(admin_http.get(f"/admin/orders/venuereview/{vr.pk}/delete/").status_code, 403)

        hide_resp = admin_http.post(
            "/admin/orders/venuereview/",
            data={
                "action": "action_hide_reviews",
                "_selected_action": [str(vr.pk)],
            },
            follow=True,
        )
        self.assertEqual(hide_resp.status_code, 200)
        vr.refresh_from_db()
        self.assertFalse(vr.is_visible)
