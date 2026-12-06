/**
 * Client order detail live tracking (polling <= 5s via polling.js) and pre-T1 cancel.
 */
(function (window, document) {
    "use strict";

    const STEP_CODES = [
        "pending_partner",
        "processing",
        "courier_assigned",
        "in_delivery",
        "delivered",
    ];

    function initOrderTracking() {
        const root = document.getElementById("sdOrderTrackingRoot");
        if (!root) {
            return;
        }

        const pollUrl = root.getAttribute("data-poll-url");
        if (!pollUrl || !window.SmartDelivery || !window.SmartDelivery.createPoller) {
            return;
        }

        const statusBadge = document.getElementById("sdOrderStatusBadge");
        const readyBadge = document.getElementById("sdOrderReadyBadge");
        const paymentBadge = document.getElementById("sdOrderPaymentBadge");
        const stepper = document.getElementById("sdOrderStepper");
        const outcomeAlert = document.getElementById("sdOrderOutcomeAlert");
        const outcomeTitle = document.getElementById("sdOrderOutcomeTitle");
        const outcomeReason = document.getElementById("sdOrderOutcomeReason");
        const cancelSection = document.getElementById("sdClientCancelSection");
        const cancelForm = document.getElementById("sdClientCancelForm");
        const cancelBtn = document.getElementById("sdClientCancelBtn");
        const courierBody = document.getElementById("sdOrderCourierBody");
        const venuePhoneEl = document.getElementById("sdOrderVenuePhone");
        const connectionBanner = document.getElementById("sdOrderConnectionBanner");
        const actionAlert = document.getElementById("sdOrderActionAlert");
        const pinCard = document.getElementById("sdOrderPinCard");
        const pinValue = document.getElementById("sdOrderPinValue");
        const timingBar = document.getElementById("sdOrderTimingBar");
        const timingText = document.getElementById("sdOrderTimingText");
        const countdownBadge = document.getElementById("sdOrderCountdownBadge");
        const slaAlert = document.getElementById("sdOrderSlaAlert");
        const slaText = document.getElementById("sdOrderSlaText");

        let clockOffsetMs = 0;
        let activeDeadlineMs = null;
        let currentStatus = root.getAttribute("data-status") || "";
        const initialStatus = currentStatus;

        function syncClockOffset(serverNowIso) {
            if (!serverNowIso) return;
            const serverTs = Date.parse(serverNowIso);
            if (!Number.isNaN(serverTs)) {
                clockOffsetMs = serverTs - Date.now();
            }
        }

        function setActiveDeadline(isoStr) {
            if (!isoStr) {
                activeDeadlineMs = null;
                return;
            }
            const ts = Date.parse(isoStr);
            activeDeadlineMs = Number.isNaN(ts) ? null : ts;
        }

        function formatMmSs(totalSec) {
            const clamped = Math.max(0, Math.floor(totalSec));
            const mins = Math.floor(clamped / 60);
            const secs = clamped % 60;
            return String(mins).padStart(2, "0") + ":" + String(secs).padStart(2, "0");
        }

        function tickCountdown() {
            if (!countdownBadge) return;
            if (!activeDeadlineMs) {
                countdownBadge.classList.add("d-none");
                return;
            }
            const remainingSec = (activeDeadlineMs - (Date.now() + clockOffsetMs)) / 1000;
            countdownBadge.classList.remove("d-none");
            const prefix =
                currentStatus === "pending_partner"
                    ? "До автоскасування: "
                    : "Пошук кур'єра: ";
            countdownBadge.textContent = prefix + formatMmSs(remainingSec);
            if (remainingSec <= 60) {
                countdownBadge.className = "badge text-bg-danger ms-2";
            } else if (remainingSec <= 180) {
                countdownBadge.className = "badge text-bg-warning ms-2";
            } else {
                countdownBadge.className = "badge text-bg-primary ms-2";
            }
        }

        syncClockOffset(root.getAttribute("data-server-now"));
        setActiveDeadline(
            root.getAttribute("data-confirm-deadline") ||
                root.getAttribute("data-search-deadline")
        );
        tickCountdown();
        const countdownInterval = window.setInterval(tickCountdown, 1000);

        function showActionAlert(kind, message) {
            if (!actionAlert) {
                return;
            }
            actionAlert.className = "alert alert-" + kind;
            actionAlert.textContent = message;
        }

        function updateStepper(status) {
            if (!stepper) {
                return;
            }
            const activeIndex = STEP_CODES.indexOf(status);
            const items = stepper.querySelectorAll("li[data-step-code]");
            items.forEach(function (item, idx) {
                const box = item.querySelector("div");
                const pill = item.querySelector(".badge");
                if (!box || !pill) {
                    return;
                }
                const reached = activeIndex >= 0 && idx <= activeIndex;
                box.className =
                    "p-2 rounded border h-100 d-flex align-items-center gap-2 " +
                    (reached
                        ? "bg-dark text-white border-dark fw-semibold"
                        : "bg-light text-muted");
                pill.className =
                    "badge rounded-pill " + (reached ? "bg-light text-dark" : "bg-secondary");
            });
        }

        function updateCourier(courier) {
            if (!courierBody) {
                return;
            }
            courierBody.textContent = "";
            if (!courier) {
                const p = document.createElement("div");
                p.className = "text-muted";
                p.textContent = "Кур'єра ще не призначено.";
                courierBody.appendChild(p);
                return;
            }
            const headerEl = document.createElement("div");
            headerEl.className = "d-flex align-items-center flex-wrap gap-2 mb-1";

            const nameEl = document.createElement("span");
            nameEl.className = "fw-semibold";
            nameEl.textContent = courier.full_name || "";
            headerEl.appendChild(nameEl);

            if (courier.rating_avg) {
                const badgeEl = document.createElement("span");
                badgeEl.className = "sd-rating-pill";
                const starEl = document.createElement("span");
                starEl.className = "sd-star-icon";
                starEl.setAttribute("aria-hidden", "true");
                starEl.textContent = "\u2605";
                badgeEl.appendChild(starEl);
                badgeEl.appendChild(document.createTextNode(" " + courier.rating_avg + " "));
                if (courier.reviews_count) {
                    const cntEl = document.createElement("span");
                    cntEl.className = "fw-normal opacity-75";
                    cntEl.textContent = "(" + courier.reviews_count + ")";
                    badgeEl.appendChild(cntEl);
                }
                headerEl.appendChild(badgeEl);
            }
            courierBody.appendChild(headerEl);

            const transportEl = document.createElement("div");
            transportEl.className = "text-muted";
            transportEl.textContent =
                "Транспорт: " + (courier.transport_type_display || "");
            courierBody.appendChild(transportEl);

            if (courier.phone) {
                const phoneEl = document.createElement("div");
                phoneEl.className = "text-muted";
                const link = document.createElement("a");
                link.href = "tel:" + courier.phone;
                link.textContent = courier.phone;
                phoneEl.appendChild(document.createTextNode("Тел.: "));
                phoneEl.appendChild(link);
                courierBody.appendChild(phoneEl);
            } else if (courier.phone_masked) {
                const maskedEl = document.createElement("div");
                maskedEl.className = "text-muted fst-italic";
                maskedEl.textContent = "Контакт кур'єра приховано після завершення замовлення.";
                courierBody.appendChild(maskedEl);
            }
        }

        function renderState(data) {
            if (!data) {
                return;
            }

            currentStatus = data.status || "";
            root.setAttribute("data-status", currentStatus);
            root.setAttribute("data-is-final", data.is_final ? "true" : "false");
            syncClockOffset(data.server_now);
            setActiveDeadline(data.confirm_deadline_iso || data.search_deadline_iso);

            if (timingBar && timingText) {
                timingBar.classList.toggle("d-none", Boolean(data.is_final));
                if (!data.is_final) {
                    if (data.status === "pending_partner") {
                        timingText.textContent = "Очікуємо підтвердження закладу...";
                    } else if (data.status === "processing") {
                        timingText.textContent = data.estimated_ready_at
                            ? "Орієнтовна готовність кухні: ~" + data.estimated_ready_at + ". Шукаємо кур'єра..."
                            : "Замовлення готується. Шукаємо кур'єра...";
                    } else if (data.status === "courier_assigned") {
                        timingText.textContent = data.estimated_ready_at
                            ? "Кур'єр прямує до закладу. Орієнтовна готовність: ~" + data.estimated_ready_at + "."
                            : "Кур'єр призначений та прямує до закладу.";
                    } else if (data.status === "in_delivery") {
                        timingText.textContent = "Кур'єр уже в дорозі до вас!";
                    }
                }
            }
            tickCountdown();

            if (slaAlert && slaText) {
                const overdue = Boolean(data.sla && data.sla.is_sla_overdue);
                slaAlert.classList.toggle("d-none", !overdue);
                if (overdue) {
                    slaText.textContent = data.sla.sla_message || "";
                }
            }

            if (pinCard && pinValue) {
                const showPin = Boolean(data.delivery_pin);
                pinCard.classList.toggle("d-none", !showPin);
                if (showPin) {
                    pinValue.textContent = data.delivery_pin;
                }
            }

            if (statusBadge) {
                statusBadge.textContent = data.status_display || "";
                let cls = "bg-dark";
                if (data.status === "delivered") {
                    cls = "bg-success";
                } else if (
                    data.status === "cancelled" ||
                    data.status === "delivery_failed"
                ) {
                    cls = "bg-danger";
                }
                statusBadge.className = "badge fs-6 fw-semibold " + cls;
            }

            if (readyBadge) {
                if (data.ready_label) {
                    readyBadge.textContent = data.ready_label;
                    readyBadge.className =
                        "badge fs-6 fw-normal " +
                        (data.is_ready ? "text-bg-success" : "text-bg-warning");
                } else {
                    readyBadge.textContent = "";
                    readyBadge.className = "badge fs-6 fw-normal d-none";
                }
            }

            if (paymentBadge) {
                const statusLabel =
                    data.status === "cancelled" && data.payment_method === "cash"
                        ? "Скасовано (без оплати)"
                        : data.payment_status_display || "";
                paymentBadge.textContent =
                    (data.payment_method_display || "") + " — " + statusLabel;
            }

            if (data.is_final) {
                window.clearInterval(countdownInterval);
            }

            if (venuePhoneEl) {
                venuePhoneEl.classList.toggle("d-none", Boolean(data.is_final || !data.venue_phone));
            }

            updateStepper(data.status);
            updateCourier(data.courier);

            if (cancelSection) {
                cancelSection.classList.toggle("d-none", !data.can_cancel);
            }

            if (outcomeAlert && outcomeTitle && outcomeReason) {
                if (data.status === "delivered") {
                    outcomeAlert.className = "alert alert-success mb-3";
                    outcomeTitle.textContent = "Замовлення успішно доставлено!";
                    if (initialStatus !== "delivered") {
                        outcomeReason.className = "small mt-2";
                        outcomeReason.textContent = "";
                        const link = document.createElement("a");
                        link.href = window.location.pathname + "#sdOrderReviewSection";
                        link.className = "btn btn-sm btn-success";
                        link.textContent = "Оновити сторінку та залишити відгук";
                        link.addEventListener("click", function (ev) {
                            ev.preventDefault();
                            window.location.reload();
                        });
                        outcomeReason.appendChild(link);
                    } else {
                        outcomeReason.className = "small mt-1 d-none";
                        outcomeReason.textContent = "";
                    }
                } else if (
                    data.status === "cancelled" ||
                    data.status === "delivery_failed"
                ) {
                    outcomeAlert.className = "alert alert-danger mb-3";
                    outcomeTitle.textContent =
                        data.status === "cancelled"
                            ? "Замовлення скасовано"
                            : "Не вдалось доставити замовлення";
                    const parts = [];
                    if (data.outcome_reason_display) {
                        parts.push(data.outcome_reason_display);
                    }
                    if (
                        data.outcome_reason_text &&
                        data.outcome_reason_text !== data.outcome_reason_display
                    ) {
                        parts.push(data.outcome_reason_text);
                    }
                    if (parts.length > 0) {
                        outcomeReason.className = "small mt-1";
                        outcomeReason.textContent = "Причина: " + parts.join(" — ");
                    } else {
                        outcomeReason.className = "small mt-1 d-none";
                        outcomeReason.textContent = "";
                    }
                } else {
                    outcomeAlert.className = "alert d-none mb-3";
                }
            }
        }

        const poller = window.SmartDelivery.createPoller({
            url: pollUrl,
            intervalMs: 4000,
            onData: function (payload) {
                if (!payload || !payload.ok || !payload.data) {
                    return;
                }
                renderState(payload.data);
                if (payload.data.is_final) {
                    poller.stop();
                }
            },
            onConnectionChange: function (online) {
                if (connectionBanner) {
                    connectionBanner.classList.toggle("d-none", online);
                }
            },
        });

        if (root.getAttribute("data-is-final") !== "true") {
            poller.start(false);
        }

        if (cancelForm && window.SmartDelivery.fetchJson) {
            cancelForm.addEventListener("submit", async function (event) {
                event.preventDefault();
                if (cancelBtn) {
                    cancelBtn.disabled = true;
                }
                const reasonInput = cancelForm.querySelector('input[name="reason_text"]');
                const reasonText = reasonInput ? reasonInput.value : "";
                try {
                    const res = await window.SmartDelivery.fetchJson(
                        cancelForm.getAttribute("action"),
                        {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({ reason_text: reasonText }),
                        }
                    );
                    if (res && res.data) {
                        renderState(res.data);
                        if (res.data.is_final) {
                            poller.stop();
                        }
                    }
                    showActionAlert(
                        "success",
                        (res && res.message) || "Замовлення скасовано."
                    );
                } catch (err) {
                    showActionAlert(
                        "danger",
                        (err && err.message) || "Не вдалося скасувати замовлення."
                    );
                    poller.triggerNow();
                } finally {
                    if (cancelBtn) {
                        cancelBtn.disabled = false;
                    }
                }
            });
        }
    }

    document.addEventListener("DOMContentLoaded", initOrderTracking);
})(window, document);
