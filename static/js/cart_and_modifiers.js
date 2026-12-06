/**
 * Client-side cart & modifier modal logic and checkout double-submit guard (Stage 3).
 *
 * NOTE: Any price preview computed here is purely for UI feedback.
 * Authoritative pricing, modifier validation, and totals are always calculated on the server.
 */
(function (window, document) {
    "use strict";

    function toKopecks(decimalStr) {
        const str = String(decimalStr || "0").trim();
        const parts = str.split(".");
        const hryvnias = parseInt(parts[0] || "0", 10) || 0;
        const frac = (parts[1] || "00").padEnd(2, "0").slice(0, 2);
        const kopecks = parseInt(frac, 10) || 0;
        return hryvnias * 100 + kopecks;
    }

    function formatKopecks(totalKopecks) {
        const safe = Math.max(0, Math.round(totalKopecks));
        const hryvnias = Math.floor(safe / 100);
        const kopecks = String(safe % 100).padStart(2, "0");
        return hryvnias + "." + kopecks + " грн";
    }

    function updateCartBadges(count) {
        const badges = [
            document.getElementById("navCartBadge"),
            document.getElementById("venueCartCountBadge"),
        ];
        badges.forEach(function (badge) {
            if (!badge) return;
            badge.textContent = String(count);
            if (count > 0) {
                badge.classList.remove("d-none");
            } else {
                badge.classList.add("d-none");
            }
        });
    }

    function showFeedback(message, isError, cartUrl) {
        const box = document.getElementById("sdCartFeedback");
        if (!box) return;
        box.className = "alert alert-dismissible fade show mb-3 " + (isError ? "alert-danger" : "alert-success");
        box.innerHTML = "";

        const textSpan = document.createElement("span");
        textSpan.textContent = message;
        box.appendChild(textSpan);

        if (!isError && cartUrl) {
            const link = document.createElement("a");
            link.href = cartUrl;
            link.className = "alert-link ms-2";
            link.textContent = "Перейти до кошика";
            box.appendChild(link);
        }

        const closeBtn = document.createElement("button");
        closeBtn.type = "button";
        closeBtn.className = "btn-close";
        closeBtn.setAttribute("data-bs-dismiss", "alert");
        closeBtn.setAttribute("aria-label", "Закрити");
        box.appendChild(closeBtn);
    }

    function initVenueMenuCart() {
        const dataEl = document.getElementById("sdMenuItemsData");
        if (!dataEl) {
            return;
        }
        let menuItems = {};
        try {
            menuItems = JSON.parse(dataEl.textContent || "{}");
        } catch (_err) {
            return;
        }

        const modModalEl = document.getElementById("sdModifierModal");
        const conflictModalEl = document.getElementById("sdVenueConflictModal");
        const modForm = document.getElementById("sdModifierForm");
        const modGroupsContainer = document.getElementById("sdModifierGroupsContainer");
        const modTitle = document.getElementById("sdModifierModalLabel");
        const modDesc = document.getElementById("sdModifierItemDesc");
        const modAlert = document.getElementById("sdModifierModalAlert");
        const modQtyInput = document.getElementById("sdModifierQty");
        const modPreview = document.getElementById("sdModifierTotalPreview");
        const modSubmitBtn = document.getElementById("sdModifierSubmitBtn");
        const conflictMsg = document.getElementById("sdVenueConflictMessage");
        const confirmReplaceBtn = document.getElementById("sdConfirmReplaceVenueBtn");
        const qtyMinusBtn = document.getElementById("sdQtyMinus");
        const qtyPlusBtn = document.getElementById("sdQtyPlus");

        const modModal = modModalEl && window.bootstrap ? new window.bootstrap.Modal(modModalEl) : null;
        const conflictModal = conflictModalEl && window.bootstrap ? new window.bootstrap.Modal(conflictModalEl) : null;

        let activeItem = null;
        let pendingPayload = null;
        let pendingUrl = modModalEl ? modModalEl.dataset.cartAddUrl : "/cart/add/";

        function showModalError(msg) {
            if (!modAlert) return;
            if (msg) {
                modAlert.textContent = msg;
                modAlert.classList.remove("d-none");
            } else {
                modAlert.textContent = "";
                modAlert.classList.add("d-none");
            }
        }

        function computePreviewTotal() {
            if (!activeItem || !modPreview || !modGroupsContainer || !modQtyInput) {
                return;
            }
            const qty = Math.min(50, Math.max(1, parseInt(modQtyInput.value, 10) || 1));
            let unitKopecks = toKopecks(activeItem.price);
            const checkedInputs = modGroupsContainer.querySelectorAll("input:checked");
            checkedInputs.forEach(function (inp) {
                unitKopecks += toKopecks(inp.dataset.priceDelta);
            });
            modPreview.textContent = formatKopecks(unitKopecks * qty);
        }

        function renderModifierModal(item) {
            activeItem = item;
            showModalError("");
            if (modTitle) {
                modTitle.textContent = item.name + " (" + item.price + " грн)";
            }
            if (modDesc) {
                if (item.description) {
                    modDesc.textContent = item.description;
                    modDesc.classList.remove("d-none");
                } else {
                    modDesc.textContent = "";
                    modDesc.classList.add("d-none");
                }
            }
            if (modQtyInput) {
                modQtyInput.value = "1";
            }
            if (!modGroupsContainer) {
                return;
            }
            modGroupsContainer.innerHTML = "";

            (item.modifier_groups || []).forEach(function (group) {
                const wrapper = document.createElement("fieldset");
                wrapper.className = "mb-3";
                wrapper.dataset.groupId = String(group.id);
                wrapper.dataset.groupName = group.name;
                wrapper.dataset.required = group.is_required ? "1" : "0";
                wrapper.dataset.selectionType = group.selection_type;

                const legend = document.createElement("legend");
                legend.className = "h6 fs-6 mb-2 d-flex align-items-center flex-wrap gap-2";
                const nameNode = document.createElement("span");
                nameNode.textContent = group.name;
                legend.appendChild(nameNode);

                const badge = document.createElement("span");
                badge.className = group.is_required
                    ? "badge text-bg-warning text-dark fw-normal"
                    : "badge text-bg-light border text-muted fw-normal";
                badge.textContent = group.is_required
                    ? group.selection_type_label + ", обов'язково"
                    : group.selection_type_label;
                legend.appendChild(badge);
                wrapper.appendChild(legend);

                const inputType = group.selection_type === "single" ? "radio" : "checkbox";
                const inputName = "mod_group_" + group.id;

                // Optional single-choice group gets a "None" choice so users can deselect.
                if (group.selection_type === "single" && !group.is_required) {
                    const noneDiv = document.createElement("div");
                    noneDiv.className = "form-check mb-1";
                    const noneInput = document.createElement("input");
                    noneInput.type = "radio";
                    noneInput.className = "form-check-input";
                    noneInput.name = inputName;
                    noneInput.id = "mod_none_" + group.id;
                    noneInput.value = "";
                    noneInput.dataset.priceDelta = "0.00";
                    noneInput.checked = true;
                    noneInput.addEventListener("change", computePreviewTotal);

                    const noneLabel = document.createElement("label");
                    noneLabel.className = "form-check-label text-muted";
                    noneLabel.htmlFor = noneInput.id;
                    noneLabel.textContent = "Без додаткової опції";

                    noneDiv.appendChild(noneInput);
                    noneDiv.appendChild(noneLabel);
                    wrapper.appendChild(noneDiv);
                }

                (group.modifiers || []).forEach(function (mod) {
                    const row = document.createElement("div");
                    row.className = "form-check d-flex justify-content-between align-items-center mb-1";

                    const left = document.createElement("div");
                    const inp = document.createElement("input");
                    inp.type = inputType;
                    inp.className = "form-check-input";
                    inp.name = inputName;
                    inp.id = "mod_opt_" + mod.id;
                    inp.value = String(mod.id);
                    inp.dataset.priceDelta = mod.price_delta;
                    if (!mod.is_available) {
                        inp.disabled = true;
                    }
                    inp.addEventListener("change", computePreviewTotal);

                    const lbl = document.createElement("label");
                    lbl.className = "form-check-label" + (mod.is_available ? "" : " text-decoration-line-through text-muted");
                    lbl.htmlFor = inp.id;
                    lbl.textContent = mod.name;
                    if (!mod.is_available) {
                        const stopBadge = document.createElement("span");
                        stopBadge.className = "badge bg-secondary ms-1";
                        stopBadge.textContent = "стоп-лист";
                        lbl.appendChild(stopBadge);
                    }

                    left.appendChild(inp);
                    left.appendChild(lbl);
                    row.appendChild(left);

                    if (toKopecks(mod.price_delta) > 0) {
                        const priceSpan = document.createElement("span");
                        priceSpan.className = "small text-muted text-nowrap ms-2";
                        priceSpan.textContent = "+" + mod.price_delta + " грн";
                        row.appendChild(priceSpan);
                    }

                    wrapper.appendChild(row);
                });

                modGroupsContainer.appendChild(wrapper);
            });

            computePreviewTotal();
            if (modModal) {
                modModal.show();
            }
        }

        async function submitAddToCart(url, payload) {
            pendingUrl = url;
            pendingPayload = payload;
            try {
                const resp = await window.SmartDelivery.fetchJson(url, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                if (modModal) {
                    modModal.hide();
                }
                if (conflictModal) {
                    conflictModal.hide();
                }
                const data = (resp && resp.data) || {};
                if (typeof data.cart_items_count === "number") {
                    updateCartBadges(data.cart_items_count);
                }
                showFeedback(
                    (resp && resp.message) || "Позицію додано до кошика.",
                    false,
                    data.cart_url || "/cart/"
                );
            } catch (err) {
                if (err && err.code === "cart_venue_conflict" && conflictModal) {
                    if (conflictMsg) {
                        conflictMsg.textContent = err.message;
                    }
                    if (modModal && modModalEl && modModalEl.classList.contains("show")) {
                        modModalEl.addEventListener(
                            "hidden.bs.modal",
                            function () {
                                conflictModal.show();
                            },
                            { once: true }
                        );
                        modModal.hide();
                    } else {
                        conflictModal.show();
                    }
                    return;
                }
                const errText = (err && err.message) || "Не вдалося додати позицію до кошика.";
                if (modModalEl && modModalEl.classList.contains("show")) {
                    showModalError(errText);
                } else {
                    showFeedback(errText, true);
                }
            }
        }

        document.querySelectorAll(".js-add-to-cart").forEach(function (btn) {
            btn.addEventListener("click", function () {
                const itemId = btn.dataset.itemId;
                const url = btn.dataset.cartAddUrl || "/cart/add/";
                const item = menuItems[itemId];
                if (!item) return;

                if (btn.dataset.hasModifiers === "1") {
                    renderModifierModal(item);
                } else {
                    btn.disabled = true;
                    submitAddToCart(url, {
                        menu_item_id: item.id,
                        modifier_ids: [],
                        quantity: 1,
                        replace_venue: false,
                    }).finally(function () {
                        btn.disabled = false;
                    });
                }
            });
        });

        if (qtyMinusBtn && modQtyInput) {
            qtyMinusBtn.addEventListener("click", function () {
                const current = parseInt(modQtyInput.value, 10) || 1;
                modQtyInput.value = String(Math.max(1, current - 1));
                computePreviewTotal();
            });
        }
        if (qtyPlusBtn && modQtyInput) {
            qtyPlusBtn.addEventListener("click", function () {
                const current = parseInt(modQtyInput.value, 10) || 1;
                modQtyInput.value = String(Math.min(50, current + 1));
                computePreviewTotal();
            });
        }
        if (modQtyInput) {
            modQtyInput.addEventListener("input", computePreviewTotal);
        }

        if (modForm) {
            modForm.addEventListener("submit", function (event) {
                event.preventDefault();
                if (!activeItem) return;
                showModalError("");

                const selectedIds = [];
                const fieldsets = modGroupsContainer.querySelectorAll("fieldset");
                for (let i = 0; i < fieldsets.length; i += 1) {
                    const fs = fieldsets[i];
                    const checked = fs.querySelectorAll("input:checked");
                    const chosenInGroup = [];
                    checked.forEach(function (inp) {
                        if (inp.value) {
                            chosenInGroup.push(parseInt(inp.value, 10));
                        }
                    });
                    if (fs.dataset.required === "1" && chosenInGroup.length < 1) {
                        showModalError(
                            "Оберіть обов'язковий варіант у групі «" + fs.dataset.groupName + "»."
                        );
                        return;
                    }
                    chosenInGroup.forEach(function (id) {
                        selectedIds.push(id);
                    });
                }

                const qty = Math.min(50, Math.max(1, parseInt(modQtyInput.value, 10) || 1));
                if (modSubmitBtn) {
                    modSubmitBtn.disabled = true;
                }
                const url = modModalEl ? modModalEl.dataset.cartAddUrl : "/cart/add/";
                submitAddToCart(url, {
                    menu_item_id: activeItem.id,
                    modifier_ids: selectedIds,
                    quantity: qty,
                    replace_venue: false,
                }).finally(function () {
                    if (modSubmitBtn) {
                        modSubmitBtn.disabled = false;
                    }
                });
            });
        }

        if (confirmReplaceBtn) {
            confirmReplaceBtn.addEventListener("click", function () {
                if (!pendingPayload) return;
                confirmReplaceBtn.disabled = true;
                const retryPayload = Object.assign({}, pendingPayload, { replace_venue: true });
                submitAddToCart(pendingUrl, retryPayload).finally(function () {
                    confirmReplaceBtn.disabled = false;
                });
            });
        }
    }

    function initCheckoutDoubleSubmitGuard() {
        const checkoutForm = document.getElementById("sdCheckoutForm");
        const submitBtn = document.getElementById("sdCheckoutSubmitBtn");
        if (!checkoutForm || !submitBtn) {
            return;
        }
        const originalLabel = submitBtn.textContent;
        checkoutForm.addEventListener("submit", function (event) {
            if (event.defaultPrevented) {
                return;
            }
            if (submitBtn.dataset.submitting === "1") {
                event.preventDefault();
                return;
            }
            submitBtn.dataset.submitting = "1";
            submitBtn.disabled = true;
            submitBtn.textContent = "Оформлюємо замовлення...";
        });
        window.addEventListener("pageshow", function (event) {
            if (event.persisted) {
                submitBtn.dataset.submitting = "0";
                submitBtn.disabled = false;
                submitBtn.textContent = originalLabel;
            }
        });
    }

    function init() {
        initVenueMenuCart();
        initCheckoutDoubleSubmitGuard();
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})(window, document);
