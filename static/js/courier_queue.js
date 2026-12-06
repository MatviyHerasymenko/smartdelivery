/**
 * Courier self-dispatch queue screen:
 * - Online / Offline toggle via CSRF-protected AJAX POST
 * - Leaflet OSM map with static venue & delivery markers (no route building, no GPS tracking)
 * - Optional one-time browser geolocation passed ONLY in query params (?lat=&lng=)
 * - Live JSON polling <= 5s via static/js/polling.js
 */
(function (window, document) {
    "use strict";

    const DEFAULT_CENTER = [50.4501, 30.5234]; // Kyiv
    const DEFAULT_ZOOM = 12;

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

    function renderQueueCard(order) {
        const readyBadge = order.is_ready
            ? '<span class="badge text-bg-success">Готове до видачі</span>'
            : '<span class="badge text-bg-warning">Готується</span>';

        const confirmedPart = order.confirmed_at
            ? "Підтверджено: " + escapeHtml(order.confirmed_at) + " (Київ)"
            : "";
        const deadlinePart = order.search_deadline_time
            ? " &middot; Пошук до " + escapeHtml(order.search_deadline_time)
            : "";

        const distToVenuePart =
            order.distance_to_venue_km != null
                ? " &middot; <strong>До закладу:</strong> " +
                  escapeHtml(order.distance_to_venue_km) +
                  " км"
                : "";

        const cashWarning = !order.is_cash_available
            ? '<div class="alert alert-warning py-1 px-2 small mb-2">Недоступно: досягнуто ліміт готівки на руках.</div>'
            : "";

        const disabledAttr = order.is_acceptable ? "" : " disabled";
        const reasonHint = order.unavailable_reason
            ? '<div class="small text-muted mt-1">' +
              escapeHtml(order.unavailable_reason) +
              "</div>"
            : "";

        const unitsBadge = order.items_units_count
            ? '<span class="badge text-bg-light border">' +
              escapeHtml(order.items_lines_count) +
              " поз. &middot; " +
              escapeHtml(order.items_units_count) +
              " од.</span>"
            : "";
        const floorBadge =
            order.delivery && order.delivery.floor
                ? ' <span class="badge text-bg-secondary ms-1">Поверх ' +
                  escapeHtml(order.delivery.floor) +
                  "</span>"
                : "";
        const cashChangeBadge = order.cash_change_from
            ? ' <span class="badge text-bg-warning ms-1">Решта з ' +
              escapeHtml(order.cash_change_from) +
              " грн</span>"
            : "";
        const prepHint =
            !order.is_ready && order.estimated_ready_at
                ? " (~" + escapeHtml(order.estimated_ready_at) + ")"
                : !order.is_ready && order.estimated_prep_minutes
                ? " (~" + escapeHtml(order.estimated_prep_minutes) + " хв)"
                : "";
        const finalReadyBadge = order.is_ready
            ? readyBadge
            : '<span class="badge text-bg-warning">Готується' + prepHint + "</span>";

        return (
            '<div class="col-12 col-lg-6">' +
            '<article class="card shadow-sm border-0 h-100">' +
            '<div class="card-body p-3 d-flex flex-column">' +
            '<div class="d-flex justify-content-between align-items-start flex-wrap gap-2 mb-2">' +
            "<div>" +
            '<h3 class="h6 mb-1">Замовлення №' +
            escapeHtml(order.id) +
            "</h3>" +
            '<div class="small text-muted">' +
            confirmedPart +
            deadlinePart +
            "</div>" +
            "</div>" +
            '<div class="d-flex flex-wrap gap-1">' +
            finalReadyBadge +
            '<span class="badge text-bg-light border">' +
            escapeHtml(order.payment_method_display) +
            "</span>" +
            unitsBadge +
            "</div>" +
            "</div>" +
            '<div class="sd-route-stops small mb-3 flex-grow-1">' +
            '<div class="sd-route-stop mb-2">' +
            '<div class="fw-semibold">' +
            escapeHtml(order.venue.name) +
            "</div>" +
            '<div class="text-muted">' +
            escapeHtml(order.venue.address_text) +
            "</div>" +
            "</div>" +
            '<div class="sd-route-stop sd-route-stop--drop mb-2">' +
            '<div class="fw-semibold">' +
            escapeHtml(order.delivery.address_text || "Точка на карті") +
            floorBadge +
            "</div>" +
            '<div class="text-muted">Відстань доставки: <strong>' +
            escapeHtml(order.distance_km) +
            " км</strong>" +
            distToVenuePart +
            "</div>" +
            "</div>" +
            '<div class="pt-1 border-top"><strong>Винагорода кур\'єра:</strong> <span class="fw-bold text-success sd-num">' +
            escapeHtml(order.delivery_fee) +
            ' грн</span> &middot; <span class="text-muted sd-num">Сума замовлення: ' +
            escapeHtml(order.total) +
            " грн</span>" +
            cashChangeBadge +
            "</div>" +
            "</div>" +
            cashWarning +
            '<div class="pt-2 border-top mt-auto">' +
            '<button type="button" class="btn btn-primary w-100 btn-touch js-courier-accept-btn" data-accept-url="' +
            escapeHtml(order.accept_url) +
            '"' +
            disabledAttr +
            ">Прийняти замовлення</button>" +
            reasonHint +
            "</div>" +
            "</div></article></div>"
        );
    }

    function initCourierQueue() {
        const root = document.getElementById("sdCourierQueueRoot");
        if (!root) {
            return;
        }

        const pollUrl = root.getAttribute("data-poll-url");
        const toggleOnlineUrl = root.getAttribute("data-toggle-online-url");

        const onlineBadge = document.getElementById("sdCourierOnlineBadge");
        const onlineForm = document.getElementById("sdCourierOnlineForm");
        const onlineToggleBtn = document.getElementById("sdCourierOnlineToggleBtn");
        const nextOnlineInput = document.getElementById("sdCourierNextOnlineInput");
        const offlineNotice = document.getElementById("sdOfflineNotice");
        const activeBanner = document.getElementById("sdActiveOrderBanner");
        const activeBannerNum = document.getElementById("sdActiveOrderBannerNum");
        const cashLimitBanner = document.getElementById("sdCashLimitBanner");
        const cashLimitBannerVal = document.getElementById("sdCashLimitBannerVal");
        const cashSummary = document.getElementById("sdCashOnHandSummary");
        const queueCount = document.getElementById("sdQueueCount");
        const queueList = document.getElementById("sdCourierQueueList");
        const pollTimeEl = document.getElementById("sdQueuePollTime");
        const connectionBanner = document.getElementById("sdCourierConnectionBanner");
        const actionAlert = document.getElementById("sdCourierActionAlert");

        const geoBtn = document.getElementById("sdCourierGeoBtn");
        const geoClearBtn = document.getElementById("sdCourierGeoClearBtn");
        const geoStatus = document.getElementById("sdCourierGeoStatus");
        const mapEl = document.getElementById("sdCourierQueueMap");
        const tileAlert = document.getElementById("sdCourierTileAlert");

        let currentLat = root.getAttribute("data-initial-lat") || null;
        let currentLng = root.getAttribute("data-initial-lng") || null;
        let map = null;
        let markersLayer = null;
        let courierMarker = null;
        let hasFittedInitialBounds = false;
        let lastIsOnline = false;
        let lastHasActiveOrder = false;

        function getCourierLatLng() {
            if (currentLat == null || currentLng == null || currentLat === "" || currentLng === "") {
                return null;
            }
            const lat = Number.parseFloat(currentLat);
            const lng = Number.parseFloat(currentLng);
            if (!Number.isFinite(lat) || !Number.isFinite(lng)) {
                return null;
            }
            return [lat, lng];
        }

        function renderCourierMarker(panToCourier) {
            if (!map || typeof window.L === "undefined") {
                return;
            }
            const pos = getCourierLatLng();
            if (!pos) {
                if (courierMarker) {
                    map.removeLayer(courierMarker);
                    courierMarker = null;
                }
                return;
            }
            const popupHtml =
                "<strong>Ваша поточна позиція</strong><br>" +
                '<span class="text-muted">' +
                escapeHtml(pos[0].toFixed(5)) +
                ", " +
                escapeHtml(pos[1].toFixed(5)) +
                "</span><br>" +
                "<small>Відстань до закладів рахується звідси</small>";

            if (!courierMarker) {
                const selfIcon = window.L.divIcon({
                    className: "sd-courier-self-icon",
                    html: '<span class="sd-courier-self-pin" aria-hidden="true"></span>',
                    iconSize: [22, 22],
                    iconAnchor: [11, 11],
                });
                courierMarker = window.L.marker(pos, {
                    icon: selfIcon,
                    zIndexOffset: 1000,
                })
                    .bindPopup(popupHtml)
                    .addTo(map);
            } else {
                courierMarker.setLatLng(pos);
                courierMarker.setPopupContent(popupHtml);
            }
            if (panToCourier) {
                map.setView(pos, Math.max(map.getZoom(), 13));
            }
        }

        function showAlert(kind, text) {
            if (!actionAlert) {
                return;
            }
            actionAlert.className = "alert alert-" + kind;
            actionAlert.textContent = text;
        }

        function initMap() {
            if (!mapEl || typeof window.L === "undefined") {
                return;
            }
            map = window.L.map(mapEl).setView(DEFAULT_CENTER, DEFAULT_ZOOM);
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
            markersLayer = window.L.layerGroup().addTo(map);
        }

        function updateMapMarkers(orders) {
            if (!map || !markersLayer || typeof window.L === "undefined") {
                return;
            }
            markersLayer.clearLayers();
            const bounds = [];

            (orders || []).forEach(function (order) {
                if (order.venue && order.venue.lat != null && order.venue.lng != null) {
                    const vPoint = [order.venue.lat, order.venue.lng];
                    bounds.push(vPoint);
                    window.L.circleMarker(vPoint, {
                        radius: 8,
                        color: "#ffffff",
                        weight: 2.5,
                        fillColor: "#0f172a",
                        fillOpacity: 0.95,
                    })
                        .bindPopup(
                            "<strong>Замовлення №" +
                                escapeHtml(order.id) +
                                " (Заклад)</strong><br>" +
                                escapeHtml(order.venue.name) +
                                "<br>" +
                                escapeHtml(order.venue.address_text) +
                                "<br>Винагорода: " +
                                escapeHtml(order.delivery_fee) +
                                " грн"
                        )
                        .addTo(markersLayer);
                }

                if (
                    order.delivery &&
                    order.delivery.lat != null &&
                    order.delivery.lng != null
                ) {
                    const dPoint = [order.delivery.lat, order.delivery.lng];
                    bounds.push(dPoint);
                    window.L.circleMarker(dPoint, {
                        radius: 8,
                        color: "#ffffff",
                        weight: 2.5,
                        fillColor: "#059669",
                        fillOpacity: 0.95,
                    })
                        .bindPopup(
                            "<strong>Замовлення №" +
                                escapeHtml(order.id) +
                                " (Доставка)</strong><br>" +
                                escapeHtml(order.delivery.address_text || "Точка на карті") +
                                "<br>Відстань: " +
                                escapeHtml(order.distance_km) +
                                " км"
                        )
                        .addTo(markersLayer);
                }
            });

            const courierPos = getCourierLatLng();
            if (courierPos) {
                bounds.push(courierPos);
            }
            renderCourierMarker(false);

            if (bounds.length && !hasFittedInitialBounds) {
                map.fitBounds(bounds, { padding: [30, 30], maxZoom: 15 });
                hasFittedInitialBounds = true;
            }
        }

        function updateOnlineControls(isOnline, hasActiveOrder) {
            lastIsOnline = Boolean(isOnline);
            lastHasActiveOrder = Boolean(hasActiveOrder);
            const offlineBlocked = Boolean(lastIsOnline && lastHasActiveOrder);

            if (onlineBadge) {
                onlineBadge.textContent = lastIsOnline ? "Онлайн" : "Офлайн";
                onlineBadge.className =
                    "badge px-3 py-2 " + (lastIsOnline ? "bg-success" : "bg-secondary");
            }
            if (nextOnlineInput) {
                nextOnlineInput.value = lastIsOnline ? "false" : "true";
            }
            if (onlineToggleBtn) {
                onlineToggleBtn.textContent = lastIsOnline
                    ? "Перейти в Офлайн"
                    : "Перейти в Онлайн";
                onlineToggleBtn.className =
                    "btn btn-sm btn-touch " +
                    (lastIsOnline ? "btn-outline-secondary" : "btn-success");
                onlineToggleBtn.disabled = offlineBlocked;
                onlineToggleBtn.title = offlineBlocked
                    ? "Неможливо перейти в Офлайн, поки є активне замовлення"
                    : "";
            }
            if (offlineNotice) {
                offlineNotice.classList.toggle("d-none", lastIsOnline);
            }
        }

        function renderQueueState(data) {
            if (!data) {
                return;
            }
            updateOnlineControls(data.is_online, data.has_active_order);

            if (activeBanner) {
                activeBanner.classList.toggle("d-none", !data.has_active_order);
            }
            if (activeBannerNum && data.active_order_id) {
                activeBannerNum.textContent = "№" + String(data.active_order_id);
            }

            if (cashSummary && data.cash_on_hand != null && data.courier_cash_limit != null) {
                cashSummary.textContent =
                    data.cash_on_hand + " / " + data.courier_cash_limit + " грн";
            }
            if (cashLimitBanner) {
                cashLimitBanner.classList.toggle("d-none", !data.cash_limit_reached);
            }
            if (cashLimitBannerVal && data.cash_on_hand != null) {
                cashLimitBannerVal.textContent =
                    data.cash_on_hand + " / " + data.courier_cash_limit + " грн";
            }
            if (queueCount) {
                queueCount.textContent = String(data.count || 0);
            }
            if (pollTimeEl && data.polled_at) {
                pollTimeEl.textContent = "· Оновлено: " + data.polled_at;
            }

            if (queueList) {
                if (data.orders && data.orders.length) {
                    queueList.innerHTML = data.orders.map(renderQueueCard).join("");
                } else {
                    queueList.innerHTML =
                        '<div class="col-12"><div class="card shadow-sm border-0">' +
                        '<div class="card-body text-center text-muted py-5">' +
                        '<p class="mb-1 fw-semibold">Наразі в черзі немає доступних замовлень.</p>' +
                        '<p class="small mb-0">Список оновлюється автоматично кожні 4 секунди.</p>' +
                        "</div></div></div>";
                }
            }

            updateMapMarkers(data.orders || []);
        }

        function buildPollUrl() {
            if (!pollUrl) {
                return "";
            }
            if (currentLat !== null && currentLng !== null) {
                const params = new URLSearchParams({
                    lat: String(currentLat),
                    lng: String(currentLng),
                });
                return pollUrl + "?" + params.toString();
            }
            return pollUrl;
        }

        initMap();
        const initialData = readJsonScript("sdInitialQueueData");
        if (initialData) {
            lastIsOnline = Boolean(initialData.is_online);
            lastHasActiveOrder = Boolean(initialData.has_active_order);
            if (initialData.orders) {
                updateMapMarkers(initialData.orders);
            }
        }

        const poller =
            pollUrl && window.SmartDelivery && window.SmartDelivery.createPoller
                ? window.SmartDelivery.createPoller({
                      url: pollUrl,
                      getUrl: buildPollUrl,
                      intervalMs: 4000,
                      onData: function (payload) {
                          if (payload && payload.ok && payload.data) {
                              renderQueueState(payload.data);
                          }
                      },
                      onConnectionChange: function (online) {
                          if (connectionBanner) {
                              connectionBanner.classList.toggle("d-none", online);
                          }
                      },
                  })
                : null;

        async function acceptOrder(url, button) {
            if (!url || !window.SmartDelivery || !window.SmartDelivery.fetchJson) {
                return;
            }
            if (button) {
                button.disabled = true;
            }
            try {
                const res = await window.SmartDelivery.fetchJson(url, {
                    method: "POST",
                });
                if (res && res.data && res.data.redirect_url) {
                    window.location.href = res.data.redirect_url;
                    return;
                }
                showAlert(
                    "success",
                    (res && res.message) || "Замовлення прийнято до виконання."
                );
            } catch (err) {
                showAlert(
                    "danger",
                    (err && err.message) || "Не вдалося прийняти замовлення."
                );
                if (button) {
                    button.disabled = false;
                }
                if (poller) {
                    poller.triggerNow();
                }
            }
        }

        if (onlineForm && toggleOnlineUrl && window.SmartDelivery && window.SmartDelivery.fetchJson) {
            onlineForm.addEventListener("submit", async function (event) {
                event.preventDefault();
                const targetOnline =
                    nextOnlineInput && nextOnlineInput.value === "true";
                if (onlineToggleBtn) {
                    onlineToggleBtn.disabled = true;
                }
                try {
                    const res = await window.SmartDelivery.fetchJson(toggleOnlineUrl, {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ is_online: targetOnline }),
                    });
                    if (res && res.data && typeof res.data.is_online === "boolean") {
                        updateOnlineControls(res.data.is_online, lastHasActiveOrder);
                    }
                    showAlert(
                        "success",
                        (res && res.message) || "Статус кур'єра оновлено."
                    );
                } catch (err) {
                    updateOnlineControls(lastIsOnline, lastHasActiveOrder);
                    showAlert(
                        "danger",
                        (err && err.message) || "Не вдалося змінити статус."
                    );
                } finally {
                    if (poller) {
                        poller.triggerNow();
                    }
                }
            });
        }

        root.addEventListener("click", function (event) {
            const btn = event.target.closest(".js-courier-accept-btn");
            if (btn) {
                event.preventDefault();
                acceptOrder(btn.getAttribute("data-accept-url"), btn);
            }
        });

        root.addEventListener("submit", function (event) {
            const form = event.target.closest(".js-courier-accept-form");
            if (!form) {
                return;
            }
            event.preventDefault();
            const btn = form.querySelector('button[type="submit"]');
            acceptOrder(form.getAttribute("action"), btn);
        });

        // Optional one-time geolocation (never stored in DB, no continuous watchPosition).
        if (geoBtn) {
            geoBtn.addEventListener("click", function () {
                if (!navigator.geolocation) {
                    if (geoStatus) {
                        geoStatus.textContent =
                            "Геолокація не підтримується вашим браузером.";
                    }
                    return;
                }
                geoBtn.disabled = true;
                if (geoStatus) {
                    geoStatus.textContent = "Визначення поточного положення...";
                }
                navigator.geolocation.getCurrentPosition(
                    function (pos) {
                        currentLat = pos.coords.latitude.toFixed(6);
                        currentLng = pos.coords.longitude.toFixed(6);
                        hasFittedInitialBounds = false;
                        renderCourierMarker(true);
                        geoBtn.disabled = false;
                        if (geoClearBtn) {
                            geoClearBtn.classList.remove("d-none");
                        }
                        if (geoStatus) {
                            geoStatus.textContent =
                                "Відстань до закладів розраховано за вашим положенням (координати не зберігаються на сервері).";
                        }
                        if (poller) {
                            poller.triggerNow();
                        }
                    },
                    function () {
                        geoBtn.disabled = false;
                        if (geoStatus) {
                            geoStatus.textContent =
                                "Не вдалося отримати геолокацію. Черга працює без відображення відстані до закладів.";
                        }
                    },
                    { enableHighAccuracy: false, timeout: 8000, maximumAge: 60000 }
                );
            });
        }

        if (geoClearBtn) {
            geoClearBtn.addEventListener("click", function () {
                currentLat = null;
                currentLng = null;
                renderCourierMarker(false);
                geoClearBtn.classList.add("d-none");
                if (geoStatus) {
                    geoStatus.textContent =
                        "Позицію скинуто. Координати не зберігаються на сервері.";
                }
                if (poller) {
                    poller.triggerNow();
                }
            });
        }

        if (poller) {
            poller.start(false);
        }
    }

    document.addEventListener("DOMContentLoaded", initCourierQueue);
})(window, document);
