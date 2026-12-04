"use strict";

const CACHE_NAME = "officer-tracker-shell-v1";
const APP_SHELL = [
  "/officer-tracking.html",
  "/officer_tracking.css",
  "/officer_tracking.js",
  "/manifest.json",
  "/assets/officer-tracking-icon.svg",
  "/assets/officer-tracking-192.png",
  "/assets/officer-tracking-512.png"
];

self.addEventListener("install", event => {
  event.waitUntil(caches.open(CACHE_NAME).then(cache => cache.addAll(APP_SHELL)));
  self.skipWaiting();
});

self.addEventListener("activate", event => {
  event.waitUntil(
    caches.keys().then(keys => Promise.all(
      keys.filter(key => key !== CACHE_NAME).map(key => caches.delete(key))
    ))
  );
  self.clients.claim();
});

self.addEventListener("fetch", event => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== self.location.origin || url.pathname.startsWith("/api/")) {
    return;
  }
  if (!APP_SHELL.includes(url.pathname)) return;
  event.respondWith(
    caches.match(request).then(cached => cached || fetch(request))
  );
});
