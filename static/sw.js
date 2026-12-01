/* 豆绿减脂搭子 PWA service worker
 * 静态资源可离线打开；聊天与实时数据始终优先请求网络。
 */
const CACHE_NAME = "doulv-shell-v22";
// 只缓存离线快照与周趋势；聊天、密钥等实时接口绝不落盘。
const CACHEABLE_API = new Set(["/api/offline-data", "/api/trends"]);
const APP_SHELL = [
  "/",
  "/static/index.html",
  "/static/vendor/three.min.js",
  "/static/vendor/p5.min.js",
  "/manifest.webmanifest",
  "/static/icons/icon.svg",
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png",
  "/static/icons/apple-touch-icon.png",
  "/static/icons/favicon.png",
  "/static/avatars/laurel-left.png",
  "/static/avatars/laurel-right.png",
  "/static/avatars/icon-trophy.png",
  "/static/avatars/icon-shuffle.png",
  "/static/avatars/day2-latte.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) => cache.addAll(APP_SHELL))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((key) => key !== CACHE_NAME)
            .map((key) => caches.delete(key))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  // API：默认网络优先，离线时返回可读的 JSON 错误。
  if (url.pathname.startsWith("/api/")) {
    if (CACHEABLE_API.has(url.pathname)) {
      // 离线快照与趋势：网络优先，成功后按完整 URL（含 user_id）缓存。
      event.respondWith(
        fetch(request)
          .then((response) => {
            if (response.ok) {
              const copy = response.clone();
              caches
                .open(CACHE_NAME)
                .then((cache) => cache.put(request, copy))
                .catch(() => {});
            }
            return response;
          })
          .catch(() =>
            caches.match(request).then(
              (cached) =>
                cached ||
                new Response(
                  JSON.stringify({ detail: "离线状态，只能查看上次同步的数据。" }),
                  {
                    status: 503,
                    headers: { "Content-Type": "application/json; charset=utf-8" },
                  }
                )
            )
          )
      );
      return;
    }

    event.respondWith(
      fetch(request).catch(
        () =>
          new Response(
            JSON.stringify({ detail: "离线状态，暂时无法连接搭子，请联网后再试。" }),
            {
              status: 503,
              headers: { "Content-Type": "application/json; charset=utf-8" },
            }
          )
      )
    );
    return;
  }

  // 页面导航：网络优先（强制绕过 HTTP 缓存），断网时回退到缓存的单页。
  if (request.mode === "navigate") {
    event.respondWith(
      fetch(new Request(request, { cache: "reload" }))
        .then((response) => {
          const copy = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put("/", copy));
          return response;
        })
        .catch(() =>
          caches
            .match("/")
            .then((cached) => cached || caches.match("/static/index.html"))
        )
    );
    return;
  }

  // 静态资源：缓存优先，拿到新版本后顺手更新缓存。
  event.respondWith(
    caches.match(request).then((cached) => {
      if (cached) return cached;

      return fetch(request)
        .then((response) => {
          if (response.ok) {
            const copy = response.clone();
            caches
              .open(CACHE_NAME)
              .then((cache) => cache.put(request, copy))
              .catch(() => {});
          }
          return response;
        })
        .catch(() => cached);
    })
  );
});
