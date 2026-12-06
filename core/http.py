"""Structured JSON helpers for AJAX and polling endpoints (TZ 4.5.2)."""

from __future__ import annotations

from typing import Any

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme

from core.exceptions import DomainError


def get_safe_redirect_url(request: HttpRequest, fallback_url: str) -> str:
    """Return a validated same-host redirect URL from `next` or `HTTP_REFERER`, else `fallback_url`."""
    candidates = (
        request.POST.get("next") if request.method == "POST" else None,
        request.GET.get("next"),
        request.META.get("HTTP_REFERER"),
    )
    allowed_hosts = {request.get_host()}
    require_https = request.is_secure()
    for candidate in candidates:
        if candidate and url_has_allowed_host_and_scheme(
            url=candidate,
            allowed_hosts=allowed_hosts,
            require_https=require_https,
        ):
            return candidate
    return fallback_url


def safe_referer_redirect(request: HttpRequest, fallback_url: str) -> HttpResponse:
    """Redirect to `next`/HTTP_REFERER only if it targets the same host/scheme; otherwise use fallback_url."""
    return redirect(get_safe_redirect_url(request, fallback_url))


def is_ajax_request(request: HttpRequest) -> bool:
    """Detect whether the incoming HTTP request expects a JSON response."""
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return True
    if request.content_type == "application/json":
        return True
    accept = request.headers.get("Accept", "")
    return "application/json" in accept and "text/html" not in accept


def json_ok(
    data: Any = None,
    *,
    status: int = 200,
    message: str | None = None,
) -> JsonResponse:
    """Return a uniform successful JSON payload."""
    payload: dict[str, Any] = {"ok": True}
    if message is not None:
        payload["message"] = message
    if data is not None:
        payload["data"] = data
    return JsonResponse(payload, status=status)


def json_error(
    code: str,
    message: str,
    status: int = 400,
    *,
    details: dict[str, Any] | None = None,
) -> JsonResponse:
    """Return a uniform error JSON payload with machine code and Ukrainian text."""
    error_body: dict[str, Any] = {
        "code": code,
        "message": message,
    }
    if details:
        error_body["details"] = details
    return JsonResponse({"ok": False, "error": error_body}, status=status)


def json_domain_error(exc: DomainError) -> JsonResponse:
    """Serialize a DomainError into a structured JSON error response."""
    return json_error(
        code=exc.code,
        message=exc.message,
        status=exc.http_status,
        details=exc.details or None,
    )
