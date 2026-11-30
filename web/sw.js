const CACHE = "qaznews-spectrum-v1";
const scope = new URL(self.registration.scope);
const start = new URL("./", scope).href;
const news = new URL("api/data", scope).href;
const assets = ["manifest.webmanifest", "icon-192.png", "icon-512.png"].map(path => new URL(path, scope).href);

async function storeNews(cache, response) {
  if (response.ok && response.headers.get("Content-Type")?.includes("application/json")) {
    const data = await response.clone().json().catch(()=>null);
    if (Array.isArray(data?.stories)) await cache.put(news, response.clone());
  }
  return response;
}

self.addEventListener("install", event => {
  event.waitUntil((async()=>{
    const cache = await caches.open(CACHE);
    await cache.addAll([start, ...assets]);
    try { await storeNews(cache, await fetch(news, {cache:"no-store"})); } catch {}
    await self.skipWaiting();
  })());
});
self.addEventListener("activate", event => {
  event.waitUntil((async()=>{
    const old = (await caches.keys()).filter(key=>key.startsWith("qaznews-spectrum-") && key!==CACHE);
    await Promise.all(old.map(key=>caches.delete(key)));
    await self.clients.claim();
  })());
});
self.addEventListener("fetch", event => {
  const request = event.request;
  if (request.method !== "GET") return;
  if (request.url === news) {
    event.respondWith((async()=>{
      const cache = await caches.open(CACHE);
      try {
        const response = await fetch(request);
        if (response.ok) return await storeNews(cache, response);
      } catch {}
      const saved = await cache.match(news);
      if (!saved) return Response.error();
      const headers = new Headers(saved.headers);
      headers.set("X-QazNews-Offline", "1");
      return new Response(saved.body, {status:200, headers});
    })());
  } else if (request.mode === "navigate" && [start, new URL("index.html", scope).href].includes(request.url)) {
    event.respondWith((async()=>{
      const cache = await caches.open(CACHE);
      try {
        const response = await fetch(request);
        if (response.ok) {
          await cache.put(start, response.clone()).catch(()=>{});
          return response;
        }
      } catch {}
      return await cache.match(start) || Response.error();
    })());
  } else if (assets.includes(request.url)) {
    event.respondWith(caches.match(request).then(response=>response || fetch(request)));
  }
});
