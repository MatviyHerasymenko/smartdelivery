/**
 * CSRF token helper and structured JSON fetch wrapper for SmartDelivery.
 */
(function (window, document) {
    "use strict";

    function getCookie(name) {
        if (!document.cookie) {
            return "";
        }
        const cookies = document.cookie.split(";");
        for (let i = 0; i < cookies.length; i += 1) {
            const cookie = cookies[i].trim();
            if (cookie.startsWith(name + "=")) {
                return decodeURIComponent(cookie.slice(name.length + 1));
            }
        }
        return "";
    }

    function getCsrfToken() {
        const fromCookie = getCookie("csrftoken");
        if (fromCookie) {
            return fromCookie;
        }
        const meta = document.querySelector('meta[name="csrf-token"]');
        return meta ? meta.getAttribute("content") || "" : "";
    }

    function isSafeMethod(method) {
        return /^(GET|HEAD|OPTIONS|TRACE)$/i.test(method || "GET");
    }

    /**
     * Perform a fetch request with automatic CSRF header and JSON error parsing.
     */
    async function fetchJson(url, options) {
        const opts = Object.assign({}, options || {});
        const method = (opts.method || "GET").toUpperCase();
        const headers = new Headers(opts.headers || {});

        headers.set("X-Requested-With", "XMLHttpRequest");
        if (!headers.has("Accept")) {
            headers.set("Accept", "application/json");
        }
        if (!isSafeMethod(method) && !headers.has("X-CSRFToken")) {
            const token = getCsrfToken();
            if (token) {
                headers.set("X-CSRFToken", token);
            }
        }

        opts.headers = headers;
        if (!opts.credentials) {
            opts.credentials = "same-origin";
        }

        const response = await fetch(url, opts);
        let payload = null;
        try {
            payload = await response.json();
        } catch (_err) {
            payload = null;
        }

        if (!response.ok || (payload && payload.ok === false)) {
            const errInfo = (payload && payload.error) || {};
            const error = new Error(
                errInfo.message || "Помилка під час виконання запиту."
            );
            error.status = response.status;
            error.code = errInfo.code || "http_error";
            error.details = errInfo.details || null;
            error.payload = payload;
            throw error;
        }

        return payload;
    }

    window.SmartDelivery = window.SmartDelivery || {};
    window.SmartDelivery.getCsrfToken = getCsrfToken;
    window.SmartDelivery.fetchJson = fetchJson;
})(window, document);
