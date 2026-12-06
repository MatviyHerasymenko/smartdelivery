/* SmartDelivery Leaflet + Carto Voyager / OSM address picker.
 *
 * Features:
 * - Modern CartoDB Voyager Retina tiles with automatic OpenStreetMap fallback;
 * - Crisp custom SVG pin marker (click-to-place & draggable);
 * - Address autocomplete search & reverse geocoding via backend Nominatim proxy;
 * - Browser Geolocation API button with Ukrainian status messages;
 * - Tile error warning banner & required-coordinates form submit guard.
 */
(function () {
    "use strict";

    const DEFAULT_LAT = 50.4501;
    const DEFAULT_LNG = 30.5234;
    const DEFAULT_ZOOM = 12;
    const SELECTED_ZOOM = 16;
    const PRIMARY_TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
    const FALLBACK_TILE_URL =
        "https://{s}.tile.openstreetmap.fr/hot/{z}/{x}/{y}.png";
    const instances = [];

    function parseCoord(raw) {
        if (raw === null || raw === undefined || String(raw).trim() === "") {
            return null;
        }
        const num = Number(String(raw).replace(",", "."));
        return Number.isFinite(num) ? num : null;
    }

    function formatCoord(val) {
        return Number(val).toFixed(6);
    }

    function isContainerVisible(el) {
        return !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
    }

    function createPinIcon() {
        return window.L.divIcon({
            className: "sd-leaflet-pin-wrap",
            html:
                '<div class="sd-leaflet-pin">' +
                '<svg width="32" height="40" viewBox="0 0 32 40" fill="none" xmlns="http://www.w3.org/2000/svg">' +
                '<path d="M16 1C8.268 1 2 7.268 2 15c0 9.6 12.1 22.1 13.3 23.3a1 1 0 0 0 1.4 0C17.9 37.1 30 24.6 30 15 30 7.268 23.732 1 16 1Z" fill="#0f172a" stroke="#ffffff" stroke-width="2"/>' +
                '<circle cx="16" cy="15" r="5" fill="#ffffff"/>' +
                "</svg>" +
                "</div>",
            iconSize: [32, 40],
            iconAnchor: [16, 39],
            popupAnchor: [0, -36],
        });
    }

    function addModernTileLayer(map, onFatalTileError) {
        let switchedToFallback = false;
        let primaryLoaded = false;
        let primaryErrors = 0;
        let fallbackErrors = 0;

        const primary = window.L.tileLayer(PRIMARY_TILE_URL, {
            maxZoom: 19,
            attribution: "&copy; OpenStreetMap contributors",
            referrerPolicy: "strict-origin-when-cross-origin",
        });

        primary.on("tileload", function () {
            primaryLoaded = true;
        });

        primary.on("tileerror", function () {
            primaryErrors += 1;
            if (!primaryLoaded && !switchedToFallback && primaryErrors >= 2) {
                switchedToFallback = true;
                map.removeLayer(primary);
                const fallback = window.L.tileLayer(FALLBACK_TILE_URL, {
                    subdomains: "abc",
                    maxZoom: 19,
                    attribution: "&copy; OpenStreetMap contributors, HOT",
                    referrerPolicy: "strict-origin-when-cross-origin",
                });
                fallback.on("tileerror", function () {
                    fallbackErrors += 1;
                    if (fallbackErrors >= 2 && onFatalTileError) {
                        onFatalTileError();
                    }
                });
                fallback.addTo(map);
            }
        });

        primary.addTo(map);
    }

    function initContainer(container) {
        if (container.dataset.sdMapInitialized === "1") {
            return null;
        }
        container.dataset.sdMapInitialized = "1";

        const mapCanvas = container.querySelector(".sd-map-canvas");
        const latInput = document.querySelector(container.dataset.latInput);
        const lngInput = document.querySelector(container.dataset.lngInput);
        const addressInput = container.dataset.addressInput
            ? document.querySelector(container.dataset.addressInput)
            : null;
        const coordsBadge = container.dataset.coordsDisplay
            ? document.querySelector(container.dataset.coordsDisplay)
            : null;
        const geoBtn = container.dataset.geoBtn
            ? document.querySelector(container.dataset.geoBtn)
            : null;
        const tileAlert = container.dataset.tileAlert
            ? document.querySelector(container.dataset.tileAlert)
            : null;
        const missingAlert = container.dataset.missingAlert
            ? document.querySelector(container.dataset.missingAlert)
            : null;
        const geoStatus = container.dataset.geoStatus
            ? document.querySelector(container.dataset.geoStatus)
            : null;
        const reverseUrl = container.dataset.reverseUrl || "";
        const searchUrl = container.dataset.searchUrl || "";

        if (!mapCanvas || !latInput || !lngInput) {
            return null;
        }

        const form = container.closest("form");
        let map = null;
        let marker = null;
        let reverseAbort = null;
        let searchAbort = null;
        let searchTimer = null;
        let searchInputEl = null;

        function showTileWarning(message) {
            if (!tileAlert) return;
            if (message) {
                tileAlert.textContent = message;
            }
            tileAlert.classList.remove("d-none");
        }

        function setGeoStatus(text, isError) {
            if (!geoStatus) return;
            geoStatus.textContent = text || "";
            geoStatus.classList.toggle("text-danger", !!isError);
            geoStatus.classList.toggle("text-muted", !isError);
        }

        function updateCoordsDisplay(lat, lng) {
            if (!coordsBadge) return;
            if (lat !== null && lng !== null) {
                coordsBadge.textContent =
                    "Координати: " + formatCoord(lat) + ", " + formatCoord(lng);
                coordsBadge.classList.remove("text-bg-secondary");
                coordsBadge.classList.add("text-bg-success");
            } else {
                coordsBadge.textContent = "Координати не обрано";
                coordsBadge.classList.remove("text-bg-success");
                coordsBadge.classList.add("text-bg-secondary");
            }
        }

        async function resolveAddressFromCoords(lat, lng) {
            if (!reverseUrl || !addressInput) {
                return;
            }
            if (reverseAbort) {
                reverseAbort.abort();
            }
            reverseAbort = new AbortController();
            setGeoStatus("Визначаємо адресу за точкою...", false);

            try {
                const url =
                    reverseUrl +
                    "?lat=" +
                    encodeURIComponent(formatCoord(lat)) +
                    "&lng=" +
                    encodeURIComponent(formatCoord(lng));
                const resp = await fetch(url, {
                    method: "GET",
                    headers: { "X-Requested-With": "XMLHttpRequest" },
                    signal: reverseAbort.signal,
                });
                if (!resp.ok) {
                    throw new Error("reverse_failed");
                }
                const payload = await resp.json();
                const data = payload && payload.data ? payload.data : null;
                if (data && data.found && data.address) {
                    addressInput.value = data.address;
                    if (searchInputEl) {
                        searchInputEl.value = data.address;
                    }
                    setGeoStatus("Адресу визначено автоматично (за потреби уточніть).", false);
                } else {
                    setGeoStatus(
                        "Точку обрано. За потреби вкажіть назву вулиці та будинку нижче.",
                        false
                    );
                }
            } catch (err) {
                if (err && err.name === "AbortError") {
                    return;
                }
                setGeoStatus(
                    "Точку обрано. Введіть або уточніть адресу текстом нижче.",
                    false
                );
            }
        }

        function setPoint(lat, lng, options) {
            const opts = options || {};
            const recenter = Boolean(opts.recenter);
            const shouldReverse = Boolean(opts.reverse);
            const latStr = formatCoord(lat);
            const lngStr = formatCoord(lng);
            latInput.value = latStr;
            lngInput.value = lngStr;
            updateCoordsDisplay(lat, lng);

            if (missingAlert) {
                missingAlert.classList.add("d-none");
            }

            if (map && typeof window.L !== "undefined") {
                if (!marker) {
                    marker = window.L.marker([lat, lng], {
                        draggable: true,
                        icon: createPinIcon(),
                    }).addTo(map);
                    marker.on("dragend", function (ev) {
                        const pos = ev.target.getLatLng();
                        setPoint(pos.lat, pos.lng, { recenter: false, reverse: true });
                    });
                } else {
                    marker.setLatLng([lat, lng]);
                }
                if (recenter) {
                    const targetZoom = Math.max(map.getZoom(), SELECTED_ZOOM);
                    if (typeof map.flyTo === "function") {
                        map.flyTo([lat, lng], targetZoom, { duration: 0.45 });
                    } else {
                        map.setView([lat, lng], targetZoom);
                    }
                }
            }

            if (shouldReverse) {
                resolveAddressFromCoords(lat, lng);
            }
        }

        // Inject address autocomplete search bar above the map when `data-search-url` is provided.
        if (searchUrl) {
            const searchWrap = document.createElement("div");
            searchWrap.className = "sd-geo-search position-relative mb-2";

            const inputGroup = document.createElement("div");
            inputGroup.className = "input-group input-group-sm";

            const iconSpan = document.createElement("span");
            iconSpan.className = "input-group-text bg-white text-muted";
            iconSpan.innerHTML =
                '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" aria-hidden="true"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>';

            searchInputEl = document.createElement("input");
            searchInputEl.type = "search";
            searchInputEl.className = "form-control";
            searchInputEl.placeholder = "Пошук вулиці або будинку (напр.: Київ, Хрещатик 15)...";
            searchInputEl.setAttribute("aria-label", "Пошук адреси на карті");
            searchInputEl.setAttribute("autocomplete", "off");
            if (addressInput && addressInput.value) {
                searchInputEl.value = addressInput.value;
            }

            const searchBtn = document.createElement("button");
            searchBtn.type = "button";
            searchBtn.className = "btn btn-outline-secondary";
            searchBtn.textContent = "Знайти";

            inputGroup.appendChild(iconSpan);
            inputGroup.appendChild(searchInputEl);
            inputGroup.appendChild(searchBtn);

            const resultsBox = document.createElement("div");
            resultsBox.className = "sd-geo-results list-group shadow-sm d-none";
            resultsBox.setAttribute("role", "listbox");

            searchWrap.appendChild(inputGroup);
            searchWrap.appendChild(resultsBox);
            mapCanvas.parentNode.insertBefore(searchWrap, mapCanvas);

            function hideResults() {
                resultsBox.classList.add("d-none");
                resultsBox.textContent = "";
            }

            function selectCandidate(item) {
                const lat = parseCoord(item.lat);
                const lng = parseCoord(item.lng);
                if (lat === null || lng === null) return;
                if (addressInput) {
                    addressInput.value = item.address || item.display_name || "";
                }
                searchInputEl.value = item.address || item.display_name || "";
                hideResults();
                setPoint(lat, lng, { recenter: true, reverse: false });
                setGeoStatus("Адресу знайдено та позначено на карті.", false);
            }

            function renderCandidates(items, fallback) {
                resultsBox.textContent = "";
                if (!items || !items.length) {
                    const emptyItem = document.createElement("div");
                    emptyItem.className = "list-group-item small text-muted";
                    emptyItem.textContent = fallback
                        ? "Сервіс пошуку тимчасово недоступний — позначте точку кліком на карті."
                        : "Нічого не знайдено. Спробуйте уточнити вулицю чи позначте точку на карті.";
                    resultsBox.appendChild(emptyItem);
                    resultsBox.classList.remove("d-none");
                    return;
                }
                items.forEach(function (item) {
                    const btn = document.createElement("button");
                    btn.type = "button";
                    btn.className = "list-group-item list-group-item-action text-start py-2 px-3";
                    btn.setAttribute("role", "option");

                    const titleDiv = document.createElement("div");
                    titleDiv.className = "small fw-semibold text-body";
                    titleDiv.textContent = item.address || item.display_name;
                    btn.appendChild(titleDiv);

                    if (item.display_name && item.display_name !== item.address) {
                        const subDiv = document.createElement("div");
                        subDiv.className = "text-muted text-truncate";
                        subDiv.style.fontSize = "0.75rem";
                        subDiv.textContent = item.display_name;
                        btn.appendChild(subDiv);
                    }

                    btn.addEventListener("click", function () {
                        selectCandidate(item);
                    });
                    resultsBox.appendChild(btn);
                });
                resultsBox.classList.remove("d-none");
            }

            async function runSearch(queryText, autoPickFirst) {
                const q = (queryText || "").trim();
                if (q.length < 3) {
                    hideResults();
                    return;
                }
                if (searchAbort) {
                    searchAbort.abort();
                }
                searchAbort = new AbortController();
                try {
                    const resp = await fetch(
                        searchUrl + "?q=" + encodeURIComponent(q),
                        {
                            method: "GET",
                            headers: { "X-Requested-With": "XMLHttpRequest" },
                            signal: searchAbort.signal,
                        }
                    );
                    if (!resp.ok) {
                        throw new Error("search_failed");
                    }
                    const payload = await resp.json();
                    const data = payload && payload.data ? payload.data : {};
                    const items = Array.isArray(data.results) ? data.results : [];
                    if (autoPickFirst && items.length > 0) {
                        selectCandidate(items[0]);
                    } else {
                        renderCandidates(items, Boolean(data.fallback));
                    }
                } catch (err) {
                    if (err && err.name === "AbortError") {
                        return;
                    }
                    renderCandidates([], true);
                }
            }

            searchInputEl.addEventListener("input", function () {
                if (searchTimer) {
                    window.clearTimeout(searchTimer);
                }
                const val = searchInputEl.value;
                if (val.trim().length < 3) {
                    hideResults();
                    return;
                }
                searchTimer = window.setTimeout(function () {
                    runSearch(val, false);
                }, 420);
            });

            searchInputEl.addEventListener("keydown", function (ev) {
                if (ev.key === "Enter") {
                    ev.preventDefault();
                    if (searchTimer) {
                        window.clearTimeout(searchTimer);
                    }
                    runSearch(searchInputEl.value, true);
                } else if (ev.key === "Escape") {
                    hideResults();
                }
            });

            searchBtn.addEventListener("click", function () {
                runSearch(searchInputEl.value, false);
            });

            document.addEventListener("click", function (ev) {
                if (!searchWrap.contains(ev.target)) {
                    hideResults();
                }
            });
        }

        const initLat = parseCoord(latInput.value);
        const initLng = parseCoord(lngInput.value);
        updateCoordsDisplay(initLat, initLng);

        if (typeof window.L === "undefined") {
            showTileWarning(
                "Бібліотека карти або сервіс тайлів недоступні. Спробуйте оновити сторінку або визначити геолокацію."
            );
        } else {
            const center =
                initLat !== null && initLng !== null
                    ? [initLat, initLng]
                    : [DEFAULT_LAT, DEFAULT_LNG];
            const zoom =
                initLat !== null && initLng !== null ? SELECTED_ZOOM : DEFAULT_ZOOM;

            map = window.L.map(mapCanvas, { scrollWheelZoom: false }).setView(center, zoom);

            addModernTileLayer(map, function () {
                showTileWarning(
                    "Сервіс тайлів карти тимчасово недоступний. Ви все одно можете вказати точку кліком або через геолокацію."
                );
            });

            if (initLat !== null && initLng !== null) {
                setPoint(initLat, initLng, { recenter: false, reverse: false });
            }

            map.on("click", function (ev) {
                setPoint(ev.latlng.lat, ev.latlng.lng, { recenter: false, reverse: true });
            });

            // Optional read-only venue markers overlay (А8)
            const markersScriptSelector = container.dataset.markersScript;
            if (markersScriptSelector) {
                const scriptEl = document.querySelector(markersScriptSelector);
                if (scriptEl) {
                    try {
                        const venues = JSON.parse(scriptEl.textContent || "[]");
                        venues.forEach(function (v) {
                            const vLat = parseCoord(v.lat);
                            const vLng = parseCoord(v.lng);
                            if (vLat === null || vLng === null) return;
                            const color = v.is_open ? "#059669" : "#64748b";
                            const cm = window.L.circleMarker([vLat, vLng], {
                                radius: 8,
                                color: "#ffffff",
                                weight: 2.5,
                                fillColor: color,
                                fillOpacity: 0.95,
                            }).addTo(map);

                            const popupWrap = document.createElement("div");
                            popupWrap.className = "small";
                            const titleEl = document.createElement("strong");
                            titleEl.textContent = v.name || "";
                            popupWrap.appendChild(titleEl);
                            if (v.avg_rating) {
                                const ratingEl = document.createElement("span");
                                ratingEl.className = "ms-1 fw-semibold";
                                ratingEl.style.color = "#d97706";
                                ratingEl.textContent = "★ " + v.avg_rating;
                                popupWrap.appendChild(ratingEl);
                            }
                            if (v.category) {
                                const catEl = document.createElement("div");
                                catEl.className = "text-muted";
                                catEl.textContent = v.category;
                                popupWrap.appendChild(catEl);
                            }
                            const statusEl = document.createElement("div");
                            statusEl.textContent = v.is_open
                                ? "Відкрито"
                                : v.is_paused
                                ? "Прийом призупинено"
                                : "Зачинено";
                            statusEl.style.color = v.is_paused ? "#d97706" : color;
                            statusEl.className = "fw-medium";
                            popupWrap.appendChild(statusEl);
                            if (v.url) {
                                const linkEl = document.createElement("a");
                                linkEl.href = v.url;
                                linkEl.textContent = "Переглянути →";
                                linkEl.className = "d-inline-block mt-1 fw-semibold";
                                popupWrap.appendChild(linkEl);
                            }
                            cm.bindPopup(popupWrap);
                        });
                    } catch (_err) {
                        // Ignore malformed venue markers JSON
                    }
                }
            }
        }

        if (geoBtn) {
            geoBtn.addEventListener("click", function () {
                if (!navigator.geolocation) {
                    setGeoStatus("Ваш браузер не підтримує геолокацію.", true);
                    return;
                }
                setGeoStatus("Визначаємо місцезнаходження...", false);
                geoBtn.disabled = true;

                navigator.geolocation.getCurrentPosition(
                    function (position) {
                        geoBtn.disabled = false;
                        setPoint(
                            position.coords.latitude,
                            position.coords.longitude,
                            { recenter: true, reverse: true }
                        );
                        if (!reverseUrl || !addressInput) {
                            setGeoStatus("Місцезнаходження визначено.", false);
                        }
                    },
                    function (err) {
                        geoBtn.disabled = false;
                        let msg = "Не вдалося визначити місцезнаходження.";
                        if (err && err.code === 1) {
                            msg = "Доступ до геолокації заборонено у браузері.";
                        } else if (err && err.code === 3) {
                            msg = "Перевищено час очікування геолокації.";
                        }
                        setGeoStatus(msg, true);
                    },
                    { enableHighAccuracy: true, timeout: 10000, maximumAge: 60000 }
                );
            });
        }

        if (form) {
            form.addEventListener("submit", function (event) {
                const required = container.dataset.requireCoords === "true";
                if (!required || !isContainerVisible(container)) {
                    return;
                }
                const currentLat = parseCoord(latInput.value);
                const currentLng = parseCoord(lngInput.value);
                if (currentLat === null || currentLng === null) {
                    event.preventDefault();
                    if (missingAlert) {
                        missingAlert.classList.remove("d-none");
                        missingAlert.scrollIntoView({ behavior: "smooth", block: "center" });
                    }
                }
            });
        }

        const api = {
            container: container,
            invalidateSize: function () {
                if (map) {
                    window.setTimeout(function () {
                        map.invalidateSize();
                    }, 60);
                }
            },
        };
        instances.push(api);
        return api;
    }

    function initAll() {
        document.querySelectorAll(".sd-map-picker").forEach(initContainer);
    }

    function invalidateAll() {
        instances.forEach(function (inst) {
            inst.invalidateSize();
        });
    }

    window.SmartDeliveryMapPicker = {
        initAll: initAll,
        initContainer: initContainer,
        invalidateAll: invalidateAll,
    };

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", initAll);
    } else {
        initAll();
    }
})();
