/* 집라인 — 최소 서비스워커
 * 원칙
 *  - 모든 요청은 네트워크 우선(패스스루). 네트워크가 실패(오프라인)할 때만 캐시로 폴백.
 *  - 경매 데이터(data/*.json, data/manifest.json 등 *.json)는 절대 캐시하지 않는다.
 *    → 오래된 물건·구역 정보가 캐시에 묶여 보이는 일을 막는다.
 *  - 외부 요청(카카오 SDK·지도 타일 등)은 건드리지 않는다.
 */
const CACHE = 'jipline-shell-v1';
const SHELL = [
  './',
  './index.html',
  './manifest.webmanifest',
  './assets/favicon.ico',
  './assets/favicon-16.png',
  './assets/favicon-32.png',
  './assets/apple-touch-icon.png',
  './assets/icon-192.png',
  './assets/icon-512.png',
  './assets/logo-header.png',
  './assets/og-jipline.png'
];

self.addEventListener('install', function (e) {
  e.waitUntil(
    caches.open(CACHE)
      .then(function (c) {
        return Promise.all(SHELL.map(function (u) {
          return c.add(new Request(u, { cache: 'reload' })).catch(function () {});
        }));
      })
      .then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener('activate', function (e) {
  e.waitUntil(
    caches.keys()
      .then(function (keys) {
        return Promise.all(keys.filter(function (k) { return k !== CACHE; }).map(function (k) { return caches.delete(k); }));
      })
      .then(function () { return self.clients.claim(); })
  );
});

function isDataRequest(url) {
  return url.pathname.indexOf('/data/') >= 0 || /\.json$/i.test(url.pathname);
}

self.addEventListener('fetch', function (e) {
  const req = e.request;
  if (req.method !== 'GET') return;

  let url;
  try { url = new URL(req.url); } catch (err) { return; }

  // 외부(다른 출처) 요청·앱 범위 밖 요청은 브라우저 기본 처리
  if (url.origin !== self.location.origin) return;
  if (req.url.indexOf(self.registration.scope) !== 0) return;

  // 데이터(JSON)는 서비스워커가 가로채지도, 캐시하지도 않는다 — 항상 네트워크 직행
  if (isDataRequest(url)) return;

  // 네트워크 우선 → 성공 시 최신본으로 캐시 갱신, 실패 시에만 캐시 폴백
  e.respondWith(
    fetch(req).then(function (res) {
      if (res && res.ok && res.type === 'basic') {
        const copy = res.clone();
        caches.open(CACHE).then(function (c) { c.put(req, copy); }).catch(function () {});
      }
      return res;
    }).catch(function () {
      return caches.match(req).then(function (hit) {
        if (hit) return hit;
        if (req.mode === 'navigate') {
          return caches.match('./index.html').then(function (h) { return h || Response.error(); });
        }
        return Response.error();
      });
    })
  );
});
