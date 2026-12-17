/* HaviLAB service worker.
 *
 * Cache ownership is intentionally narrow:
 * - navigation requests are network-first with a cached shell fallback;
 * - versioned same-origin static assets are cache-first;
 * - update manifests and requests marked no-store are never intercepted.
 *
 * A new worker waits instead of skipping activation, so an open annotation
 * session is not replaced underneath the user. The release build inserts a
 * unique build id into CACHE_NAME before deployment.
 */

const SCOPE_PATH = self.location.pathname.replace(/\/sw\.js$/, "/");
const CACHE_PREFIX = `hvat-${SCOPE_PATH.replace(/[^A-Za-z0-9]+/g, "-")}-`;
const CACHE_NAME = `${CACHE_PREFIX}pages-3215134837-19095732112`;
const SHELL = ["./", "./index.html", "./manifest.json"];
const ASSET_EXTENSIONS = [
    ".css",
    ".js",
    ".json",
    ".wasm",
    ".png",
    ".svg",
    ".ico",
    ".woff",
    ".woff2",
];

self.addEventListener("install", (event) => {
    event.waitUntil(
        caches
            .open(CACHE_NAME)
            .then((cache) => cache.addAll(SHELL))
            .then(() => {
                // Do not call skipWaiting here. A new worker waits until the
                // existing clients are closed or explicitly ask to activate.
            })
    );
});

self.addEventListener("activate", (event) => {
    event.waitUntil(
        caches
            .keys()
            .then((keys) =>
                Promise.all(
                    keys
                        .filter(
                            (key) => key.startsWith(CACHE_PREFIX) && key !== CACHE_NAME
                        )
                        .map((key) => caches.delete(key))
                )
            )
            .then(() => {
                // Do not clients.claim(): old pages may still reference the
                // previous build's hashed assets.
            })
    );
});

self.addEventListener("message", (event) => {
    if (event.data && event.data.type === "SKIP_WAITING") {
        self.skipWaiting();
    }
});

self.addEventListener("fetch", (event) => {
    const request = event.request;
    if (request.method !== "GET") {
        return;
    }

    const url = new URL(request.url);
    if (url.origin !== self.location.origin) {
        return;
    }

    // Never serve update discovery or the worker itself from the app cache.
    if (
        url.pathname.endsWith("/sw.js") ||
        url.pathname.endsWith("/release-manifest.json") ||
        url.pathname.endsWith("/release-manifest.json.sig") ||
        request.cache === "no-store"
    ) {
        return;
    }

    if (request.mode === "navigate") {
        event.respondWith(networkFirst(event, request));
        return;
    }

    if (isCacheableAsset(url.pathname)) {
        event.respondWith(cacheFirst(event, request));
    }
});

/* Cache a copy of a successful response without holding back the page.
 *
 * The page streams the original while the copy is written in the background
 * (kept alive by waitUntil). Awaiting the write before answering made the page
 * wait for the whole download plus the cache write, and a reload that aborted
 * the transfer rejected the write with an uncaught AbortError. A failed write
 * only means the next load fetches the file again.
 */
function storeInBackground(event, cache, request, response) {
    if (!response.ok) {
        return;
    }
    event.waitUntil(cache.put(request, response.clone()).catch(() => {}));
}

async function networkFirst(event, request) {
    const cache = await caches.open(CACHE_NAME);
    try {
        const response = await fetch(request);
        storeInBackground(event, cache, request, response);
        return response;
    } catch (error) {
        const cached = await cache.match(request);
        if (cached) {
            return cached;
        }
        const shell = await cache.match(new URL("index.html", self.registration.scope));
        if (shell) {
            return shell;
        }
        throw error;
    }
}

async function cacheFirst(event, request) {
    const cache = await caches.open(CACHE_NAME);
    const cached = await cache.match(request);
    if (cached) {
        return cached;
    }
    const response = await fetch(request);
    storeInBackground(event, cache, request, response);
    return response;
}

function isCacheableAsset(pathname) {
    if (pathname.startsWith("/api/")) {
        return false;
    }
    return ASSET_EXTENSIONS.some((extension) => pathname.endsWith(extension));
}
