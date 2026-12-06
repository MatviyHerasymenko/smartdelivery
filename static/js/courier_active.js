/**
 * Courier active order screen:
 * - Live polling <= 5s via static/js/polling.js (unlocks Pickup when venue marks ready_at)
 * - Static Leaflet map with venue & delivery markers (no routes, no ETA, no GPS tracking)
 * - CSRF-protected AJAX actions: Refuse (T10), Pickup (T11), Deliver (T13 + cash check), Fail (T14)
 */
(function (window, document) {
    "use strict";

    function escapeHtml(value) {
        return String(value == null ? "" : value)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    function readJsonScript(id) {
        const el = document.getElementById(id);
        if (!el) {
            return null;
        }
        try {
            return JSON.parse(el.textContent || "null");
        } catch (_err) {
            return null;
        }
    }

    function initCourierActiveOrder() {
        const root = document.getElementById("sdCourierActiveRoot");
        if (!root) {
            return;
        }

        const pollUrl = root.getAttribute("data-poll-url");
        const connectionBanner = document.getElementById("sdActiveConnectionBanner");
        const actionAlert = document.getElementById("sdActiveActionAlert");
        const pollTimeEl = document.getElementById("sdActivePollTime");
        const noActiveBox = document.getElementById("sdNoActiveOrderBox");
        const activeContent = document.getElementById("sdActiveOrderContent");

        const statusBadge = document.getElementById("sdActiveStatusBadge");
        const readyBadge = document.getElementById("sdActiveReadyBadge");
        const stageAssignedPanel = document.getElementById("sdStageAssignedPanel");
        const stageInDeliveryPanel = document.getElementById("sdStageInDeliveryPanel");
        const pickupWaitNotice = document.getElementById("sdPickupWaitNotice");
        const pickupForm = document.getElementById("sdPickupForm");
        const pickupBtn = document.getElementById("sdPickupBtn");

        const deliverForm = document.getElementById("sdDeliverForm");
        const deliverBtn = document.getElementById("sdDeliverBtn");
        const cashCheckbox = document.getElementById("sdCashReceivedCheckbox");
        const pinBlock = document.getElementById("sdPinConfirmBlock");
        const pinInput = document.getElementById("sdDeliveryPinInput");
        const pinAttemptsInfo = document.getElementById("sdPinAttemptsInfo");

        const refuseForm = document.getElementById("sdRefuseForm");
        const refuseTextarea = document.getElementById("id_courier_refuse_reason");
        const refuseError = document.getElementById("sdRefuseError");
        const refuseSubmitBtn = document.getElementById("sdRefuseSubmitBtn");

        const failForm = document.getElementById("sdFailForm");
        const failTextarea = document.getElementById("id_courier_fail_reason_text");
        const failCommentMark = document.getElementById("sdFailCommentRequiredMark");
        const failError = document.getElementById("sdFailError");
        const failSubmitBtn = document.getElementById("sdFailSubmitBtn");

        const mapEl = document.getElementById("sdActiveOrderMap");
        const tileAlert = document.getElementById("sdActiveTileAlert");
        const refuseModalEl = document.getElementById("sdRefuseModal");
        const failModalEl = document.getElementById("sdFailModal");
        let lastCanPickup = Boolean(pickupBtn && !pickupBtn.disabled);

        function hideOpenModals() {
            if (!window.bootstrap || !window.bootstrap.Modal) {
                return;
            }
            [refuseModalEl, failModalEl].forEach(function (modalEl) {
                if (!modalEl) {
                    return;
                }
                const instance = window.bootstrap.Modal.getInstance(modalEl);
                if (instance) {
                    instance.hide();
                }
            });
        }

        function showAlert(kind, text) {
            if (!actionAlert) {
                return;
            }
            actionAlert.className = "alert alert-" + kind;
            actionAlert.textContent = text;
        }

        function syncCashDeliverButton() {
            if (!deliverForm || !deliverBtn) {
                return;
            }
            const requiresCash =
                deliverForm.getAttribute("data-requires-cash") === "true";
            const requiresPin =
                deliverForm.getAttribute("data-requires-pin") === "true";
            const cashOk = !requiresCash || Boolean(cashCheckbox && cashCheckbox.checked);
            const pinVal = pinInput ? pinInput.value.trim() : "";
            const pinOk = !requiresPin || /^\d{4}$/.test(pinVal);
            deliverBtn.disabled = !(cashOk && pinOk);
        }

        function syncFailCommentRequirement() {
            if (!failForm || !failTextarea) {
                return;
            }
            const checked = failForm.querySelector('input[name="reason_code"]:checked');
            const isOther = checked && checked.value === "other";
            failTextarea.required = Boolean(isOther);
            if (failCommentMark) {
                failCommentMark.classList.toggle("d-none", !isOther);
            }
        }

        function initStaticMap(initialOrder) {
            if (!mapEl || !initialOrder || typeof window.L === "undefined") {
                return;
            }
            const vLat = initialOrder.venue.lat;
            const vLng = initialOrder.venue.lng;
            const dLat = initialOrder.client.lat;
            const dLng = initialOrder.client.lng;

            const map = window.L.map(mapEl).setView([vLat, vLng], 13);
            let switchedToFallback = false;
            let primaryLoaded = false;
            let primaryErrors = 0;
            let fallbackErrors = 0;

            const tiles = window.L.tileLayer(
                "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
                {
                    maxZoom: 19,
                    attribution: "&copy; OpenStreetMap contributors",
                    referrerPolicy: "strict-origin-when-cross-origin",
                }
            );
            tiles.on("tileload", function () {
                primaryLoaded = true;
            });
            tiles.on("tileerror", function () {
                primaryErrors += 1;
                if (!primaryLoaded && !switchedToFallback && primaryErrors >= 2) {
                    switchedToFallback = true;
                    map.removeLayer(tiles);
                    const fallback = window.L.tileLayer(
                        "https://{s}.tile.openstreetmap.fr/hot/{z}/{x}/{y}.png",
                        {
                            subdomains: "abc",
                            maxZoom: 19,
                            attribution: "&copy; OpenStreetMap contributors, HOT",
                            referrerPolicy: "strict-origin-when-cross-origin",
                        }
                    );
                    fallback.on("tileerror", function () {
                        fallbackErrors += 1;
                        if (fallbackErrors >= 2 && tileAlert) {
                            tileAlert.classList.remove("d-none");
                        }
                    });
                    fallback.addTo(map);
                }
            });
            tiles.addTo(map);

            window.L.circleMarker([vLat, vLng], {
                radius: 9,
                color: "#ffffff",
                weight: 2.5,
                fillColor: "#0f172a",
                fillOpacity: 0.95,
            })
                .bindPopup(
                    "<strong>Заклад:</strong> " +
                        escapeHtml(initialOrder.venue.name) +
                        "<br>" +
                        escapeHtml(initialOrder.venue.address_text)
                )
                .addTo(map);

            window.L.circleMarker([dLat, dLng], {
                radius: 9,
                color: "#ffffff",
                weight: 2.5,
                fillColor: "#059669",
                fillOpacity: 0.95,
            })
                .bindPopup(
                    "<strong>Клієнт:</strong> " +
                        escapeHtml(initialOrder.client.full_name) +
                        "<br>" +
                        escapeHtml(
                            initialOrder.client.delivery_address_text ||
                                "Точка доставки"
                        )
                )
                .addTo(map);

            map.fitBounds(
                [
                    [vLat, vLng],
                    [dLat, dLng],
                ],
                { padding: [30, 30], maxZoom: 15 }
            );
        }

        function applyActiveOrderPayload(data, poller) {
            if (!data) {
                return;
            }
            if (pollTimeEl && data.polled_at) {
                pollTimeEl.textContent = "· Оновлено: " + data.polled_at;
            }

            if (!data.has_active_order || !data.order) {
                hideOpenModals();
                if (activeContent && !activeContent.classList.contains("d-none")) {
                    activeContent.classList.add("d-none");
                    if (noActiveBox) {
                        noActiveBox.classList.remove("d-none");
                    }
                    showAlert(
                        "info",
                        "Активне замовлення було завершено, скасовано або повернуто в чергу."
                    );
                }
                if (poller) {
                    poller.stop();
                }
                return;
            }

            const order = data.order;
            if (statusBadge) {
                statusBadge.textContent = order.status_display;
            }

            const isAssigned = order.status === "courier_assigned";
            const isInDelivery = order.status === "in_delivery";

            if (readyBadge) {
                readyBadge.classList.toggle("d-none", !isAssigned);
                if (isAssigned) {
                    readyBadge.textContent = order.is_ready
                        ? "Готове до видачі"
                        : "Готується";
                    readyBadge.className =
                        "badge " +
                        (order.is_ready ? "text-bg-success" : "text-bg-warning");
                }
            }

            if (stageAssignedPanel) {
                stageAssignedPanel.classList.toggle("d-none", !isAssigned);
            }
            if (stageInDeliveryPanel) {
                stageInDeliveryPanel.classList.toggle("d-none", !isInDelivery);
            }

            if (pickupWaitNotice) {
                pickupWaitNotice.classList.toggle("d-none", Boolean(order.is_ready));
            }
            lastCanPickup = Boolean(order.can_pickup);
            if (pickupBtn) {
                pickupBtn.disabled = !lastCanPickup;
            }
            if (deliverForm && typeof order.requires_pin_confirmation === "boolean") {
                deliverForm.setAttribute(
                    "data-requires-pin",
                    order.requires_pin_confirmation ? "true" : "false"
                );
                if (pinBlock) {
                    pinBlock.classList.toggle("d-none", !order.requires_pin_confirmation);
                }
            }
            if (pinAttemptsInfo && typeof order.pin_attempts_remaining === "number") {
                pinAttemptsInfo.textContent =
                    "Залишилось спроб: " + order.pin_attempts_remaining + " із 5.";
            }
            syncCashDeliverButton();
        }

        const initialData = readJsonScript("sdInitialActiveData");
        const hasInitialOrder = Boolean(
            initialData && initialData.has_active_order && initialData.order
        );
        if (hasInitialOrder) {
            initStaticMap(initialData.order);
        }

        const poller =
            hasInitialOrder &&
            pollUrl &&
            window.SmartDelivery &&
            window.SmartDelivery.createPoller
                ? window.SmartDelivery.createPoller({
                      url: pollUrl,
                      intervalMs: 4000,
                      onData: function (payload) {
                          if (payload && payload.ok && payload.data) {
                              applyActiveOrderPayload(payload.data, poller);
                          }
                      },
                      onConnectionChange: function (online) {
                          if (connectionBanner) {
                              connectionBanner.classList.toggle("d-none", online);
                          }
                      },
                  })
                : null;

        if (cashCheckbox) {
            cashCheckbox.addEventListener("change", syncCashDeliverButton);
        }
        if (pinInput) {
            pinInput.addEventListener("input", function () {
                pinInput.value = pinInput.value.replace(/\D/g, "").slice(0, 4);
                syncCashDeliverButton();
            });
        }
        syncCashDeliverButton();

        if (failForm) {
            failForm.addEventListener("change", function (event) {
                if (event.target.matches('input[name="reason_code"]')) {
                    syncFailCommentRequirement();
                }
            });
            syncFailCommentRequirement();
        }

        if (pickupForm && window.SmartDelivery && window.SmartDelivery.fetchJson) {
            pickupForm.addEventListener("submit", async function (event) {
                event.preventDefault();
                if (pickupBtn) {
                    pickupBtn.disabled = true;
                }
                try {
                    const res = await window.SmartDelivery.fetchJson(
                        pickupForm.getAttribute("action"),
                        { method: "POST" }
                    );
                    showAlert(
                        "success",
                        (res && res.message) || "Замовлення забрано у закладі."
                    );
                    if (res && res.data) {
                        applyActiveOrderPayload(res.data, poller);
                    }
                } catch (err) {
                    if (pickupBtn) {
                        pickupBtn.disabled = !lastCanPickup;
                    }
                    showAlert(
                        "danger",
                        (err && err.message) || "Не вдалося підтвердити забір."
                    );
                    if (poller) {
                        poller.triggerNow();
                    }
                }
            });
        }

        if (deliverForm && window.SmartDelivery && window.SmartDelivery.fetchJson) {
            deliverForm.addEventListener("submit", async function (event) {
                event.preventDefault();
                const requiresCash =
                    deliverForm.getAttribute("data-requires-cash") === "true";
                const requiresPin =
                    deliverForm.getAttribute("data-requires-pin") === "true";
                const cashReceived = cashCheckbox ? Boolean(cashCheckbox.checked) : false;
                const deliveryPin = pinInput ? pinInput.value.trim() : "";

                if (requiresCash && !cashReceived) {
                    showAlert(
                        "danger",
                        "Для готівкового замовлення підтвердьте отримання оплати від клієнта."
                    );
                    return;
                }
                if (requiresPin && !/^\d{4}$/.test(deliveryPin)) {
                    showAlert(
                        "danger",
                        "Введіть 4-значний PIN-код підтвердження отримання від клієнта."
                    );
                    return;
                }

                if (deliverBtn) {
                    deliverBtn.disabled = true;
                }
                try {
                    const payload = { cash_received: cashReceived };
                    if (deliveryPin) {
                        payload.delivery_pin = deliveryPin;
                    }
                    const res = await window.SmartDelivery.fetchJson(
                        deliverForm.getAttribute("action"),
                        {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify(payload),
                        }
                    );
                    if (res && res.data && res.data.redirect_url) {
                        window.location.href = res.data.redirect_url;
                        return;
                    }
                    showAlert(
                        "success",
                        (res && res.message) || "Замовлення доставлено!"
                    );
                } catch (err) {
                    showAlert(
                        "danger",
                        (err && err.message) || "Не вдалося підтвердити доставку."
                    );
                    if (poller) {
                        poller.triggerNow();
                    }
                    syncCashDeliverButton();
                }
            });
        }

        if (refuseForm && window.SmartDelivery && window.SmartDelivery.fetchJson) {
            refuseForm.addEventListener("submit", async function (event) {
                event.preventDefault();
                const reasonText = refuseTextarea ? refuseTextarea.value.trim() : "";
                if (!reasonText) {
                    if (refuseError) {
                        refuseError.className = "alert alert-danger py-2 small";
                        refuseError.textContent = "Необхідно вказати причину відмови.";
                    }
                    return;
                }

                if (refuseSubmitBtn) {
                    refuseSubmitBtn.disabled = true;
                }
                try {
                    const res = await window.SmartDelivery.fetchJson(
                        refuseForm.getAttribute("action"),
                        {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({ reason_text: reasonText }),
                        }
                    );
                    if (res && res.data && res.data.redirect_url) {
                        window.location.href = res.data.redirect_url;
                        return;
                    }
                } catch (err) {
                    if (refuseError) {
                        refuseError.className = "alert alert-danger py-2 small";
                        refuseError.textContent =
                            (err && err.message) || "Не вдалося відмовитись від замовлення.";
                    }
                    if (refuseSubmitBtn) {
                        refuseSubmitBtn.disabled = false;
                    }
                }
            });
        }

        if (failForm && window.SmartDelivery && window.SmartDelivery.fetchJson) {
            failForm.addEventListener("submit", async function (event) {
                event.preventDefault();
                const checked = failForm.querySelector(
                    'input[name="reason_code"]:checked'
                );
                const reasonCode = checked ? checked.value : "";
                const reasonText = failTextarea ? failTextarea.value.trim() : "";
                if (!reasonCode) {
                    if (failError) {
                        failError.className = "alert alert-danger py-2 small";
                        failError.textContent = "Оберіть причину невдалої доставки.";
                    }
                    return;
                }
                if (reasonCode === "other" && !reasonText) {
                    if (failError) {
                        failError.className = "alert alert-danger py-2 small";
                        failError.textContent =
                            "Для причини «Інша причина» коментар є обов'язковим.";
                    }
                    return;
                }

                if (failSubmitBtn) {
                    failSubmitBtn.disabled = true;
                }
                try {
                    const res = await window.SmartDelivery.fetchJson(
                        failForm.getAttribute("action"),
                        {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({
                                reason_code: reasonCode,
                                reason_text: reasonText,
                            }),
                        }
                    );
                    if (res && res.data && res.data.redirect_url) {
                        window.location.href = res.data.redirect_url;
                        return;
                    }
                } catch (err) {
                    if (failError) {
                        failError.className = "alert alert-danger py-2 small";
                        failError.textContent =
                            (err && err.message) ||
                            "Не вдалося зафіксувати невдалу доставку.";
                    }
                    if (failSubmitBtn) {
                        failSubmitBtn.disabled = false;
                    }
                }
            });
        }

        if (poller) {
            poller.start(false);
        }
    }

    document.addEventListener("DOMContentLoaded", initCourierActiveOrder);
})(window, document);
