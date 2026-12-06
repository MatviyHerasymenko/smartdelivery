/**
 * Show/hide password toggle for Bootstrap `.input-group` password fields.
 */
(function () {
    "use strict";

    var EYE_SHOW_SVG =
        '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
        '<path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/>' +
        '<circle cx="12" cy="12" r="3"/></svg>';

    var EYE_HIDE_SVG =
        '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
        '<path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/>' +
        '<path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/>' +
        '<path d="M14.12 14.12a3 3 0 1 1-4.24-4.24"/>' +
        '<line x1="1" y1="1" x2="23" y2="23"/></svg>';

    function bindToggle(btn) {
        if (btn.dataset.sdPwdBound === "1") {
            return;
        }
        btn.dataset.sdPwdBound = "1";

        var group = btn.closest(".input-group");
        var input = group ? group.querySelector('input[type="password"], input[type="text"]') : null;
        if (!input) {
            return;
        }

        btn.innerHTML = EYE_SHOW_SVG;
        btn.setAttribute("aria-pressed", "false");

        btn.addEventListener("click", function () {
            var show = input.type === "password";
            input.type = show ? "text" : "password";
            btn.innerHTML = show ? EYE_HIDE_SVG : EYE_SHOW_SVG;
            btn.setAttribute("aria-pressed", show ? "true" : "false");
            btn.setAttribute("aria-label", show ? "Сховати пароль" : "Показати пароль");
            btn.setAttribute("title", show ? "Сховати пароль" : "Показати пароль");
        });
    }

    function initPasswordToggles() {
        document.querySelectorAll(".sd-password-toggle").forEach(bindToggle);
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", initPasswordToggles);
    } else {
        initPasswordToggles();
    }
})();
