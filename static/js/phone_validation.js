/* Live diagnostic validation for Ukrainian phone inputs (+380XXXXXXXXX). */
(function () {
    "use strict";

    var FULL_PHONE_RE = /^\+380[0-9]{9}$/;

    function sanitizePastedPhone(raw) {
        var trimmed = (raw || "").trim();
        if (!trimmed) {
            return "";
        }
        // Strip common formatting separators (spaces, dashes, parentheses) if user pastes "+38 (099) 123-45-67".
        var stripped = trimmed.replace(/[\s\-()]/g, "");
        if (/^0[0-9]{9}$/.test(stripped)) {
            return "+38" + stripped;
        }
        if (/^380[0-9]{9}$/.test(stripped)) {
            return "+" + stripped;
        }
        return stripped;
    }

    function diagnosePhone(value) {
        if (!value) {
            return { state: "empty", message: "" };
        }
        if (FULL_PHONE_RE.test(value)) {
            return { state: "valid", message: "Формат номера коректний (+380XXXXXXXXX)." };
        }
        if (/\s/.test(value)) {
            return {
                state: "invalid",
                message: "Приберіть пробіли — введіть номер суцільно у форматі +380XXXXXXXXX.",
            };
        }
        if (/[^+0-9]/.test(value) || value.indexOf("+", 1) !== -1) {
            return {
                state: "invalid",
                message: "Номер може містити лише початковий знак «+» та цифри.",
            };
        }
        if (!value.startsWith("+380")) {
            return {
                state: "invalid",
                message: "Номер має починатися з коду України +380 (наприклад: +380991234567).",
            };
        }
        var tail = value.slice(4);
        if (tail.length < 9) {
            return {
                state: "invalid",
                message:
                    "Недостатньо цифр: після +380 потрібно 9 цифр (введено " +
                    tail.length +
                    " із 9).",
            };
        }
        if (tail.length > 9) {
            return {
                state: "invalid",
                message:
                    "Забагато цифр: після +380 потрібно рівно 9 цифр (введено " +
                    tail.length +
                    " із 9).",
            };
        }
        return { state: "invalid", message: "Введіть номер у форматі +380XXXXXXXXX." };
    }

    function ensureFeedbackEl(input) {
        var existing = input.parentElement
            ? input.parentElement.querySelector(".js-ua-phone-feedback")
            : null;
        if (existing) {
            return existing;
        }
        var el = document.createElement("div");
        el.className = "small mt-1 js-ua-phone-feedback";
        el.setAttribute("aria-live", "polite");
        input.insertAdjacentElement("afterend", el);
        return el;
    }

    function attachPhoneValidator(input) {
        if (input.dataset.uaPhoneBound === "1") {
            return;
        }
        input.dataset.uaPhoneBound = "1";
        var feedback = ensureFeedbackEl(input);

        function renderState(showEmptyRequired) {
            var val = input.value.trim();
            var result = diagnosePhone(val);
            if (result.state === "empty") {
                input.classList.remove("is-valid", "is-invalid");
                if (showEmptyRequired && input.required) {
                    input.classList.add("is-invalid");
                    feedback.className = "small mt-1 text-danger js-ua-phone-feedback";
                    feedback.textContent = "Вкажіть номер телефону у форматі +380XXXXXXXXX.";
                } else {
                    feedback.className = "small mt-1 text-muted js-ua-phone-feedback";
                    feedback.textContent = "";
                }
                return;
            }
            if (result.state === "valid") {
                input.classList.remove("is-invalid");
                input.classList.add("is-valid");
                feedback.className = "small mt-1 text-success js-ua-phone-feedback";
                feedback.textContent = result.message;
            } else {
                input.classList.remove("is-valid");
                input.classList.add("is-invalid");
                feedback.className = "small mt-1 text-danger js-ua-phone-feedback";
                feedback.textContent = result.message;
            }
        }

        input.addEventListener("focus", function () {
            if (!input.value.trim()) {
                input.value = "+380";
                renderState(false);
            }
        });

        input.addEventListener("paste", function (event) {
            var clip = event.clipboardData || window.clipboardData;
            if (clip && typeof clip.getData === "function") {
                var pastedText = clip.getData("text");
                if (pastedText) {
                    event.preventDefault();
                    input.value = sanitizePastedPhone(pastedText);
                    renderState(false);
                    return;
                }
            }
            window.setTimeout(function () {
                var cleaned = sanitizePastedPhone(input.value);
                if (cleaned !== input.value) {
                    input.value = cleaned;
                }
                renderState(false);
            }, 0);
        });

        input.addEventListener("input", function () {
            renderState(false);
        });

        input.addEventListener("blur", function () {
            if (input.value.trim() === "+380" && !input.required) {
                input.value = "";
            }
            renderState(false);
        });

        if (input.form) {
            input.form.addEventListener("submit", function () {
                if (input.value.trim() === "+380" && !input.required) {
                    input.value = "";
                }
            });
        }

        if (input.value.trim()) {
            renderState(false);
        }
    }

    function init() {
        var selector = [
            'input[data-ua-phone="true"]',
            'input.js-ua-phone',
            'input[name="phone"]',
            'input[name="contact_phone"]',
            'input[name="venue_phone"]',
        ].join(", ");
        var inputs = document.querySelectorAll(selector);
        for (var i = 0; i < inputs.length; i++) {
            attachPhoneValidator(inputs[i]);
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
