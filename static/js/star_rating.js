/**
 * Accessible star-rating helper: displays live Ukrainian label next to selected 1–5 star group.
 */
(function (document) {
    "use strict";

    const RATING_LABELS = {
        1: "1 / 5 — Погано",
        2: "2 / 5 — Нижче середнього",
        3: "3 / 5 — Задовільно",
        4: "4 / 5 — Добре",
        5: "5 / 5 — Відмінно!",
    };

    function initStarPickers() {
        const pickers = document.querySelectorAll(".sd-star-picker");
        pickers.forEach(function (picker) {
            const outputSelector = picker.getAttribute("data-label-target");
            const outputEl = outputSelector ? document.querySelector(outputSelector) : null;
            const radios = picker.querySelectorAll('input[type="radio"]');

            function syncLabel() {
                if (!outputEl) return;
                const checked = picker.querySelector('input[type="radio"]:checked');
                if (checked && RATING_LABELS[checked.value]) {
                    outputEl.textContent = RATING_LABELS[checked.value];
                    outputEl.classList.remove("text-muted");
                    outputEl.classList.add("text-warning-emphasis", "fw-semibold");
                } else {
                    outputEl.textContent = "Оберіть оцінку";
                    outputEl.classList.add("text-muted");
                    outputEl.classList.remove("text-warning-emphasis", "fw-semibold");
                }
            }

            radios.forEach(function (radio) {
                radio.addEventListener("change", syncLabel);
            });
            syncLabel();
        });
    }

    document.addEventListener("DOMContentLoaded", initStarPickers);
})(document);
