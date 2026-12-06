/**
 * Lightweight JSON polling client (interval <= 5s) with automatic reconnection
 * after transient network errors and pause/resume on tab visibility changes.
 */
(function (window, document) {
    "use strict";

    const DEFAULT_INTERVAL_MS = 4000;
    const MAX_BACKOFF_MS = 15000;

    function createPoller(config) {
        if (!config || !config.url) {
            throw new Error("createPoller requires a url option.");
        }

        const baseIntervalMs = Math.min(
            Math.max(Number(config.intervalMs) || DEFAULT_INTERVAL_MS, 1000),
            5000
        );
        const maxBackoffMs = Math.max(
            Number(config.maxBackoffMs) || MAX_BACKOFF_MS,
            baseIntervalMs
        );
        const onData = typeof config.onData === "function" ? config.onData : function () {};
        const onError = typeof config.onError === "function" ? config.onError : function () {};
        const onConnectionChange =
            typeof config.onConnectionChange === "function"
                ? config.onConnectionChange
                : function () {};

        let timerId = null;
        let controller = null;
        let running = false;
        let consecutiveErrors = 0;
        let isOnline = true;

        function setOnlineState(nextState) {
            if (isOnline !== nextState) {
                isOnline = nextState;
                onConnectionChange(isOnline);
            }
        }

        function scheduleNext(delayMs) {
            if (!running) {
                return;
            }
            if (timerId !== null) {
                window.clearTimeout(timerId);
            }
            timerId = window.setTimeout(pollOnce, delayMs);
        }

        async function pollOnce() {
            if (!running) {
                return;
            }
            if (document.visibilityState === "hidden") {
                scheduleNext(baseIntervalMs);
                return;
            }

            if (controller) {
                controller.abort();
            }
            controller = new AbortController();

            const targetUrl =
                typeof config.getUrl === "function" ? config.getUrl() : config.url;

            try {
                const fetchJson = window.SmartDelivery && window.SmartDelivery.fetchJson;
                const payload = fetchJson
                    ? await fetchJson(targetUrl, { signal: controller.signal })
                    : await fetch(targetUrl, {
                          credentials: "same-origin",
                          headers: {
                              "X-Requested-With": "XMLHttpRequest",
                              Accept: "application/json",
                          },
                          signal: controller.signal,
                      }).then(function (resp) {
                          if (!resp.ok) {
                              throw new Error("HTTP " + resp.status);
                          }
                          return resp.json();
                      });

                consecutiveErrors = 0;
                setOnlineState(true);
                onData(payload);
                scheduleNext(baseIntervalMs);
            } catch (err) {
                if (err && err.name === "AbortError") {
                    return;
                }
                consecutiveErrors += 1;
                setOnlineState(false);
                onError(err);

                const backoff = Math.min(
                    baseIntervalMs * Math.pow(2, Math.min(consecutiveErrors - 1, 3)),
                    maxBackoffMs
                );
                scheduleNext(backoff);
            }
        }

        function handleVisibilityChange() {
            if (running && document.visibilityState === "visible") {
                pollOnce();
            }
        }

        function handleBrowserOnline() {
            if (running) {
                pollOnce();
            }
        }

        return {
            start: function (immediate) {
                if (running) {
                    return;
                }
                running = true;
                document.addEventListener("visibilitychange", handleVisibilityChange);
                window.addEventListener("online", handleBrowserOnline);
                if (immediate === false) {
                    scheduleNext(baseIntervalMs);
                } else {
                    pollOnce();
                }
            },
            stop: function () {
                running = false;
                if (timerId !== null) {
                    window.clearTimeout(timerId);
                    timerId = null;
                }
                if (controller) {
                    controller.abort();
                    controller = null;
                }
                document.removeEventListener("visibilitychange", handleVisibilityChange);
                window.removeEventListener("online", handleBrowserOnline);
            },
            triggerNow: function () {
                if (running) {
                    pollOnce();
                }
            },
        };
    }

    window.SmartDelivery = window.SmartDelivery || {};
    window.SmartDelivery.createPoller = createPoller;
})(window, document);
