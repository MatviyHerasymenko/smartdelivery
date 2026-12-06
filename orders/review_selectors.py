"""Read-only selectors for venue and courier ratings and public review feeds.

Rating averages are computed strictly on the server via PostgreSQL `AVG`/`COUNT`
over visible (`is_visible=True`) reviews and rounded half-up to 1 decimal place.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable

from django.db.models import Avg, Count

from accounts.models import CourierProfile
from catalog.models import Venue
from orders.models import CourierReview, VenueReview

ONE_DECIMAL = Decimal("0.1")


def round_rating(raw_avg: Decimal | float | None) -> Decimal | None:
    """Round an average rating half-up to 1 decimal place (e.g., 4.85 -> 4.9)."""
    if raw_avg is None:
        return None
    return Decimal(str(raw_avg)).quantize(ONE_DECIMAL, rounding=ROUND_HALF_UP)


def format_reviewer_name(full_name: str) -> str:
    """Format client name concisely for public review cards ('Олена Коваленко' -> 'Олена К.')."""
    parts = (full_name or "").strip().split()
    if len(parts) >= 2:
        return f"{parts[0]} {parts[1][0]}."
    return (full_name or "Клієнт").strip() or "Клієнт"


@dataclass(frozen=True)
class RatingSummary:
    """Aggregated rating stats for a venue or courier."""

    average: Decimal | None = None
    count: int = 0
    distribution: dict[int, int] = field(default_factory=dict)

    @property
    def has_ratings(self) -> bool:
        return self.count > 0 and self.average is not None

    @property
    def display_average(self) -> str:
        if not self.has_ratings or self.average is None:
            return "—"
        return f"{self.average:.1f}"

    @property
    def distribution_rows(self) -> list[dict[str, int]]:
        """Ordered 5..1 rows with count and integer percentage for visual rating bars."""
        rows: list[dict[str, int]] = []
        total = self.count
        for star in (5, 4, 3, 2, 1):
            star_count = self.distribution.get(star, 0)
            pct = int(round((star_count / total) * 100)) if total > 0 else 0
            rows.append({"star": star, "count": star_count, "percent": pct})
        return rows


def get_venue_rating_map(venue_ids: Iterable[int]) -> dict[int, RatingSummary]:
    """Batch-fetch rating summaries for a set of venues in a single indexed SQL query.

    Avoids Cartesian join multiplication when combined with menu-item counts in the catalog.
    """
    ids = list(venue_ids)
    if not ids:
        return {}
    rows = (
        VenueReview.objects.filter(venue_id__in=ids, is_visible=True)
        .values("venue_id")
        .annotate(avg_rating=Avg("rating"), reviews_count=Count("id"))
    )
    return {
        row["venue_id"]: RatingSummary(
            average=round_rating(row["avg_rating"]),
            count=int(row["reviews_count"] or 0),
        )
        for row in rows
    }


def get_venue_rating_summary(
    venue: Venue,
    *,
    include_distribution: bool = False,
) -> RatingSummary:
    """Compute rating summary (and optional 5★..1★ breakdown) for a single venue."""
    base_qs = VenueReview.objects.filter(venue=venue, is_visible=True)
    agg = base_qs.aggregate(avg_rating=Avg("rating"), reviews_count=Count("id"))
    count = int(agg["reviews_count"] or 0)
    distribution: dict[int, int] = {}
    if include_distribution and count > 0:
        counts = base_qs.values("rating").annotate(cnt=Count("id"))
        distribution = {int(row["rating"]): int(row["cnt"]) for row in counts}
    return RatingSummary(
        average=round_rating(agg["avg_rating"]) if count > 0 else None,
        count=count,
        distribution=distribution,
    )


def get_courier_rating_summary(
    courier: CourierProfile,
    *,
    include_distribution: bool = False,
) -> RatingSummary:
    """Compute rating summary (and optional 5★..1★ breakdown) for a single courier."""
    base_qs = CourierReview.objects.filter(courier=courier, is_visible=True)
    agg = base_qs.aggregate(avg_rating=Avg("rating"), reviews_count=Count("id"))
    count = int(agg["reviews_count"] or 0)
    distribution: dict[int, int] = {}
    if include_distribution and count > 0:
        counts = base_qs.values("rating").annotate(cnt=Count("id"))
        distribution = {int(row["rating"]): int(row["cnt"]) for row in counts}
    return RatingSummary(
        average=round_rating(agg["avg_rating"]) if count > 0 else None,
        count=count,
        distribution=distribution,
    )


def get_venue_reviews(
    venue: Venue,
    *,
    limit: int = 20,
    include_hidden: bool = False,
) -> list[VenueReview]:
    """Return newest venue reviews with client metadata."""
    qs = VenueReview.objects.filter(venue=venue).select_related("client", "order")
    if not include_hidden:
        qs = qs.filter(is_visible=True)
    reviews = list(qs.order_by("-created_at", "-id")[:limit])
    for rev in reviews:
        rev.author_short_name = format_reviewer_name(rev.client.full_name)
    return reviews


def get_courier_reviews(
    courier: CourierProfile,
    *,
    limit: int = 20,
    include_hidden: bool = False,
) -> list[CourierReview]:
    """Return newest courier reviews with venue/client metadata."""
    qs = CourierReview.objects.filter(courier=courier).select_related(
        "client",
        "order",
        "order__venue",
    )
    if not include_hidden:
        qs = qs.filter(is_visible=True)
    reviews = list(qs.order_by("-created_at", "-id")[:limit])
    for rev in reviews:
        rev.author_short_name = format_reviewer_name(rev.client.full_name)
    return reviews
