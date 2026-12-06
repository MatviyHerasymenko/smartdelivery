/**
 * Partner order dashboard live polling (<= 5s via polling.js) and AJAX FSM actions.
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

    function renderItemsList(items, compact) {
        if (!items || !items.length) {
            return "";
        }
        const rows = items.map(function (item) {
            let modsHtml = "";
            if (item.modifiers && item.modifiers.length) {
                if (compact) {
                    const names = item.modifiers
                        .map(function (m) {
                            return escapeHtml(m.modifier_name);
                        })
                        .join(", ");
                    modsHtml = ' <span class="text-muted">(' + names + ")</span>";
                } else {
                    const details = item.modifiers
                        .map(function (m) {
                            return (
                                escapeHtml(m.group_name) +
                                ": " +
                                escapeHtml(m.modifier_name)
                            );
                        })
                        .join("; ");
                    modsHtml = '<div class="text-muted ps-3">' + details + "</div>";
                }
            }
            const priceHtml = compact
                ? ""
                : ' <span class="text-muted">(' +
                  escapeHtml(item.line_total) +
                  " грн)</span>";
            return (
                '<li class="mb-1"><strong>' +
                escapeHtml(item.item_name) +
                "</strong> &times; " +
                escapeHtml(item.quantity) +
                priceHtml +
                modsHtml +
                "</li>"
            );
        });
        return '<ul class="list-unstyled small mb-2">' + rows.join("") + "</ul>";
    }

    function buildPrepOptionsHtml(defaultPrepMinutes) {
        const defaultVal = Number(defaultPrepMinutes) || 25;
        const presets = [15, 25, 40, 55];
        if (presets.indexOf(defaultVal) === -1 && defaultVal >= 5 && defaultVal <= 240) {
            presets.push(defaultVal);
            presets.sort(function (a, b) { return a - b; });
        }
        return presets
            .map(function (mins) {
                const selectedAttr = mins === defaultVal ? " selected" : "";
                return '<option value="' + mins + '"' + selectedAttr + ">~" + mins + " хв</option>";
            })
            .join("");
    }

    function renderIncomingCard(order, defaultPrepMinutes) {
        const deadlineHtml = order.confirm_deadline_time
            ? ' &middot; Підтвердити до ' + escapeHtml(order.confirm_deadline_time)
            : "";
        const commentHtml = order.customer_comment
            ? '<div class="small bg-light rounded p-2 mb-2"><strong>Коментар клієнта:</strong> ' +
              escapeHtml(order.customer_comment) +
              "</div>"
            : "";
        return (
            '<div class="col-12">' +
            '<div class="card sd-partner-incoming-card">' +
            '<div class="sd-partner-incoming-head d-flex justify-content-between align-items-center flex-wrap gap-2">' +
            '<div class="d-flex align-items-center flex-wrap gap-2">' +
            '<h3 class="h6 mb-0 text-white">Замовлення №' +
            escapeHtml(order.id) +
            "</h3>" +
            (order.pickup_code
                ? '<span class="badge text-bg-light text-dark font-monospace">' +
                  escapeHtml(order.pickup_code) +
                  "</span>"
                : "") +
            '<span class="small text-muted">' +
            escapeHtml(order.created_at) +
            " (Київ)" +
            deadlineHtml +
            " &middot; " +
            escapeHtml(order.client_name) +
            " (" +
            escapeHtml(order.contact_phone) +
            ")</span>" +
            "</div>" +
            '<div class="d-flex flex-wrap gap-1">' +
            '<span class="badge bg-warning text-dark">' +
            escapeHtml(order.status_display) +
            "</span>" +
            '<span class="badge text-bg-light text-dark">' +
            escapeHtml(order.payment_method_display) +
            "</span>" +
            '<span class="badge bg-success sd-num">' +
            escapeHtml(order.total) +
            " грн</span>" +
            "</div>" +
            "</div>" +
            '<div class="card-body p-3">' +
            renderItemsList(order.items, false) +
            commentHtml +
            '<div class="d-flex flex-wrap gap-2 pt-2 border-top align-items-center">' +
            '<select class="form-select form-select-sm js-prep-select" style="width: auto;" aria-label="Час приготування">' +
            buildPrepOptionsHtml(defaultPrepMinutes) +
            "</select>" +
            '<button type="button" class="btn btn-success btn-sm btn-touch js-partner-direct-action" data-action-url="' +
            escapeHtml(order.urls.confirm) +
            '" data-send-prep="1">Підтвердити</button>' +
            '<button type="button" class="btn btn-outline-danger btn-sm btn-touch js-open-reason-modal" data-action-url="' +
            escapeHtml(order.urls.reject) +
            '" data-modal-title="Відхилити замовлення №' +
            escapeHtml(order.id) +
            '" data-submit-label="Відхилити замовлення">Відхилити</button>' +
            "</div>" +
            "</div></div></div>"
        );
    }

    function renderActiveCard(order) {
        let readyBadgeHtml = "";
        if (order.ready_label) {
            readyBadgeHtml =
                '<span class="badge ' +
                (order.is_ready ? "text-bg-success" : "text-bg-warning") +
                '">' +
                escapeHtml(order.ready_label) +
                "</span>";
        }

        let courierHtml = "";
        if (order.courier) {
            const phonePart = order.courier.phone
                ? ", " + escapeHtml(order.courier.phone)
                : "";
            courierHtml =
                '<div class="small text-muted mb-2"><strong>Кур\'єр:</strong> ' +
                escapeHtml(order.courier.full_name) +
                " (" +
                escapeHtml(order.courier.transport_type_display) +
                phonePart +
                ")</div>";
        }

        const actions = [];
        if (order.can_mark_ready) {
            actions.push(
                '<button type="button" class="btn btn-primary btn-sm btn-touch js-partner-direct-action" data-action-url="' +
                    escapeHtml(order.urls.ready) +
                    '">Готове до видачі</button>'
            );
        }
        if (order.can_cancel) {
            actions.push(
                '<button type="button" class="btn btn-outline-danger btn-sm btn-touch js-open-reason-modal" data-action-url="' +
                    escapeHtml(order.urls.cancel) +
                    '" data-modal-title="Скасувати замовлення №' +
                    escapeHtml(order.id) +
                    '" data-submit-label="Скасувати замовлення">Скасувати замовлення</button>'
            );
        } else {
            actions.push(
                '<span class="small text-muted">Замовлення передано кур\'єру (в дорозі).</span>'
            );
        }
        if (order.urls && order.urls.support) {
            actions.push(
                '<a href="' +
                    escapeHtml(order.urls.support) +
                    '" class="btn btn-outline-secondary btn-sm ms-auto">Підтримка</a>'
            );
        }

        return (
            '<div class="col-12">' +
            '<div class="card shadow-sm border-0">' +
            '<div class="card-body p-3">' +
            '<div class="d-flex justify-content-between align-items-start flex-wrap gap-2 mb-2">' +
            "<div>" +
            '<h3 class="h6 mb-1">Замовлення №' +
            escapeHtml(order.id) +
            (order.pickup_code
                ? ' <span class="badge text-bg-dark font-monospace ms-1">' +
                  escapeHtml(order.pickup_code) +
                  "</span>"
                : "") +
            "</h3>" +
            '<div class="small text-muted">Підтверджено: ' +
            escapeHtml(order.confirmed_at || "—") +
            " (Київ) &middot; " +
            escapeHtml(order.client_name) +
            " (" +
            escapeHtml(order.contact_phone) +
            ")</div>" +
            "</div>" +
            '<div class="d-flex flex-wrap gap-1">' +
            '<span class="badge bg-primary">' +
            escapeHtml(order.status_display) +
            "</span>" +
            readyBadgeHtml +
            '<span class="badge text-bg-light border">' +
            escapeHtml(order.total) +
            " грн</span>" +
            "</div>" +
            "</div>" +
            courierHtml +
            renderItemsList(order.items, true) +
            '<div class="d-flex flex-wrap gap-2 pt-2 border-top align-items-center">' +
            actions.join("") +
            "</div>" +
            "</div></div></div>"
        );
    }

    function renderHistoryRow(order) {
        const badgeCls = order.status === "delivered" ? "bg-success" : "bg-danger";
        const reasonParts = [];
        if (order.outcome_reason_display) {
            reasonParts.push(order.outcome_reason_display);
        }
        if (
            order.outcome_reason_text &&
            order.outcome_reason_text !== order.outcome_reason_display
        ) {
            reasonParts.push(order.outcome_reason_text);
        }
        const reasonText = reasonParts.length ? reasonParts.join(": ") : "—";

        const paymentStatusText =
            order.status === "cancelled" && order.payment_method === "cash"
                ? "Скасовано, без оплати"
                : order.payment_status_display;

        return (
            "<tr>" +
            '<td class="fw-semibold">№' +
            escapeHtml(order.id) +
            "</td>" +
            '<td class="text-nowrap">' +
            escapeHtml(order.closed_at || "—") +
            "</td>" +
            '<td><span class="badge ' +
            badgeCls +
            '">' +
            escapeHtml(order.status_display) +
            "</span></td>" +
            "<td>" +
            escapeHtml(order.payment_method_display) +
            " (" +
            escapeHtml(paymentStatusText) +
            ")</td>" +
            '<td class="text-end text-nowrap fw-semibold">' +
            escapeHtml(order.total) +
            " грн</td>" +
            "<td>" +
            escapeHtml(reasonText) +
            "</td>" +
            "</tr>"
        );
    }

    function initPartnerDashboard() {
        const root = document.getElementById("sdPartnerDashboardRoot");
        if (!root) {
            return;
        }

        const pollUrl = root.getAttribute("data-poll-url");
        if (!pollUrl || !window.SmartDelivery || !window.SmartDelivery.createPoller) {
            return;
        }

        const incomingList = document.getElementById("sdPartnerIncomingList");
        const activeList = document.getElementById("sdPartnerActiveList");
        const historyList = document.getElementById("sdPartnerHistoryList");
        const incomingCount = document.getElementById("sdIncomingCount");
        const activeCount = document.getElementById("sdActiveCount");
        const historyCount = document.getElementById("sdHistoryCount");
        const incomingBadge = document.getElementById("sdIncomingBadge");
        const activeBadge = document.getElementById("sdActiveBadge");
        const historyBadge = document.getElementById("sdHistoryBadge");
        const pollTime = document.getElementById("sdPartnerPollTime");
        const connectionBanner = document.getElementById("sdPartnerConnectionBanner");
        const actionAlert = document.getElementById("sdPartnerActionAlert");

        const reasonModalEl = document.getElementById("sdPartnerReasonModal");
        const reasonForm = document.getElementById("sdPartnerReasonForm");
        const reasonTitle = document.getElementById("sdPartnerReasonModalLabel");
        const reasonTextarea = document.getElementById("id_partner_reason_text");
        const reasonSubmitBtn = document.getElementById("sdPartnerReasonSubmitBtn");
        const reasonError = document.getElementById("sdPartnerReasonError");

        const bsReasonModal =
            reasonModalEl && window.bootstrap && window.bootstrap.Modal
                ? new window.bootstrap.Modal(reasonModalEl)
                : null;

        function showAlert(kind, text) {
            if (!actionAlert) {
                return;
            }
            actionAlert.className = "alert alert-" + kind;
            actionAlert.textContent = text;
        }

        let prevIncomingIds = new Set();
        let hasInitializedIncoming = false;
        const originalDocTitle = document.title;

        function playIncomingChime() {
            try {
                const AudioCtx = window.AudioContext || window.webkitAudioContext;
                if (!AudioCtx) return;
                const ctx = new AudioCtx();
                const osc = ctx.createOscillator();
                const gain = ctx.createGain();
                osc.type = "sine";
                osc.frequency.setValueAtTime(880, ctx.currentTime);
                gain.gain.setValueAtTime(0.08, ctx.currentTime);
                gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.35);
                osc.connect(gain);
                gain.connect(ctx.destination);
                osc.start();
                osc.stop(ctx.currentTime + 0.35);
            } catch (_err) {
                // Ignore browser autoplay restrictions silently.
            }
        }

        function renderDashboard(data) {
            if (!data) {
                return;
            }
            const counts = data.counts || { incoming: 0, active: 0, history: 0 };
            if (incomingCount) incomingCount.textContent = String(counts.incoming);
            if (activeCount) activeCount.textContent = String(counts.active);
            if (historyCount) historyCount.textContent = String(counts.history);
            if (incomingBadge) incomingBadge.textContent = String(counts.incoming);
            if (activeBadge) activeBadge.textContent = String(counts.active);
            if (historyBadge) historyBadge.textContent = String(counts.history);
            if (pollTime && data.polled_at) {
                pollTime.textContent = "Оновлено: " + data.polled_at;
            }

            // Tab title & subtle Web Audio notification when a new incoming order arrives (B3).
            const currentIds = new Set((data.incoming || []).map(function (o) { return o.id; }));
            let hasBrandNew = false;
            if (hasInitializedIncoming) {
                currentIds.forEach(function (oid) {
                    if (!prevIncomingIds.has(oid)) {
                        hasBrandNew = true;
                    }
                });
            }
            if (hasBrandNew) {
                playIncomingChime();
            }
            prevIncomingIds = currentIds;
            hasInitializedIncoming = true;
            document.title =
                counts.incoming > 0
                    ? "(" + counts.incoming + " нові) " + originalDocTitle
                    : originalDocTitle;

            const defaultPrepMinutes = data.venue_default_prep_minutes || 25;
            if (incomingList) {
                if (data.incoming && data.incoming.length) {
                    incomingList.innerHTML = data.incoming
                        .map(function (order) {
                            return renderIncomingCard(order, defaultPrepMinutes);
                        })
                        .join("");
                } else {
                    incomingList.innerHTML =
                        '<div class="col-12"><div class="card shadow-sm border-0">' +
                        '<div class="card-body text-center text-muted small py-4">' +
                        "Немає нових замовлень, що очікують підтвердження.</div></div></div>";
                }
            }

            if (activeList) {
                if (data.active && data.active.length) {
                    activeList.innerHTML = data.active.map(renderActiveCard).join("");
                } else {
                    activeList.innerHTML =
                        '<div class="col-12"><div class="card shadow-sm border-0">' +
                        '<div class="card-body text-center text-muted small py-4">' +
                        "Наразі активних замовлень немає.</div></div></div>";
                }
            }

            if (historyList) {
                if (data.history && data.history.length) {
                    historyList.innerHTML = data.history
                        .map(renderHistoryRow)
                        .join("");
                } else {
                    historyList.innerHTML =
                        '<tr><td colspan="6" class="text-center text-muted py-4">' +
                        "Історія замовлень поки порожня.</td></tr>";
                }
            }
        }

        const poller = window.SmartDelivery.createPoller({
            url: pollUrl,
            intervalMs: 4000,
            onData: function (payload) {
                if (payload && payload.ok && payload.data) {
                    renderDashboard(payload.data);
                }
            },
            onConnectionChange: function (online) {
                if (connectionBanner) {
                    connectionBanner.classList.toggle("d-none", online);
                }
            },
        });

        async function runDirectAction(url, button, extraPayload) {
            if (button) {
                button.disabled = true;
            }
            try {
                const fetchOpts = { method: "POST" };
                if (extraPayload) {
                    fetchOpts.headers = { "Content-Type": "application/json" };
                    fetchOpts.body = JSON.stringify(extraPayload);
                }
                const res = await window.SmartDelivery.fetchJson(url, fetchOpts);
                showAlert(
                    "success",
                    (res && res.message) || "Статус замовлення оновлено."
                );
            } catch (err) {
                showAlert(
                    "danger",
                    (err && err.message) || "Не вдалося виконати дію."
                );
            } finally {
                if (button) {
                    button.disabled = false;
                }
                poller.triggerNow();
            }
        }

        root.addEventListener("click", function (event) {
            const directBtn = event.target.closest(".js-partner-direct-action");
            if (directBtn) {
                event.preventDefault();
                const actionUrl = directBtn.getAttribute("data-action-url");
                if (actionUrl) {
                    let payload = null;
                    if (directBtn.getAttribute("data-send-prep") === "1") {
                        const container = directBtn.parentElement;
                        const sel = container ? container.querySelector(".js-prep-select") : null;
                        if (sel && sel.value) {
                            payload = { estimated_prep_minutes: Number(sel.value) };
                        }
                    }
                    runDirectAction(actionUrl, directBtn, payload);
                }
                return;
            }

            const modalBtn = event.target.closest(".js-open-reason-modal");
            if (modalBtn && reasonForm) {
                event.preventDefault();
                reasonForm.setAttribute(
                    "action",
                    modalBtn.getAttribute("data-action-url") || ""
                );
                if (reasonTitle) {
                    reasonTitle.textContent =
                        modalBtn.getAttribute("data-modal-title") || "Вкажіть причину";
                }
                if (reasonSubmitBtn) {
                    reasonSubmitBtn.textContent =
                        modalBtn.getAttribute("data-submit-label") || "Підтвердити";
                }
                if (reasonTextarea) {
                    reasonTextarea.value = "";
                }
                if (reasonError) {
                    reasonError.className = "alert alert-danger py-2 small d-none";
                    reasonError.textContent = "";
                }
                if (bsReasonModal) {
                    bsReasonModal.show();
                }
            }
        });

        root.addEventListener("submit", function (event) {
            const form = event.target.closest(".js-partner-direct-form");
            if (!form) {
                return;
            }
            event.preventDefault();
            const submitBtn = form.querySelector('button[type="submit"]');
            let payload = null;
            const prepSelect = form.querySelector('select[name="estimated_prep_minutes"]');
            if (prepSelect && prepSelect.value) {
                payload = { estimated_prep_minutes: Number(prepSelect.value) };
            }
            runDirectAction(form.getAttribute("action"), submitBtn, payload);
        });

        if (reasonForm && window.SmartDelivery.fetchJson) {
            reasonForm.addEventListener("submit", async function (event) {
                event.preventDefault();
                const reasonText = reasonTextarea ? reasonTextarea.value.trim() : "";
                if (!reasonText) {
                    if (reasonError) {
                        reasonError.className = "alert alert-danger py-2 small";
                        reasonError.textContent = "Необхідно вказати причину операції.";
                    }
                    return;
                }

                if (reasonSubmitBtn) {
                    reasonSubmitBtn.disabled = true;
                }
                try {
                    const res = await window.SmartDelivery.fetchJson(
                        reasonForm.getAttribute("action"),
                        {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({ reason_text: reasonText }),
                        }
                    );
                    if (bsReasonModal) {
                        bsReasonModal.hide();
                    }
                    showAlert(
                        "success",
                        (res && res.message) || "Дію успішно виконано."
                    );
                    poller.triggerNow();
                } catch (err) {
                    if (reasonError) {
                        reasonError.className = "alert alert-danger py-2 small";
                        reasonError.textContent =
                            (err && err.message) || "Не вдалося виконати дію.";
                    }
                } finally {
                    if (reasonSubmitBtn) {
                        reasonSubmitBtn.disabled = false;
                    }
                }
            });
        }

        poller.start(false);
    }

    document.addEventListener("DOMContentLoaded", initPartnerDashboard);
})(window, document);
