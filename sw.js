/* 影视仓 网页版 · Service Worker
 * 目的：让页面能"安装"成图标、断网时也能打开外壳。
 * 策略：
 *   - /proxy、/stream、/health 完全不接管（这些必须实时，不能缓存）
 *   - 同源 GET：网络优先，失败回退缓存
 *   - 跨域（片源/图片）：不接管，交给浏览器
 */

const VERSION = 'ysc-v11';
const SHELL = [
  './',
  './index.html',
  './app.js',
  './style.css',
  './manifest.json',
  './demo-config.json',
  './icons/icon-192.png',
  './icons/icon-512.png',
  './icons/apple-touch-icon.png'
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(VERSION).then((cache) => {
      // 单个失败不影响整体安装
      return Promise.all(
        SHELL.map((u) => cache.add(new Request(u, { cache: 'reload' })).catch(() => null))
      );
    }).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== VERSION).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

function isBypass(url) {
  return (
    url.pathname === '/proxy' ||
    url.pathname === '/stream' ||
    url.pathname === '/health' ||
    url.pathname.startsWith('/quark/') ||
    url.pathname.startsWith('/star2/') ||
    url.pathname.startsWith('/apprj/') ||
    url.pathname.startsWith('/baidu/') ||
    url.pathname.startsWith('/uc/') ||
    url.pathname.startsWith('/proxy/') ||
    url.pathname.startsWith('/stream/')
  );
}

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;

  let url;
  try { url = new URL(req.url); } catch (e) { return; }

  // 只接管同源、且不是代理/播放通道
  if (url.origin !== self.location.origin) return;
  if (isBypass(url)) return;

  event.respondWith(
    fetch(req)
      .then((resp) => {
        // 成功就顺手更新缓存（只缓存 200 的基本资源）
        if (resp && resp.ok && resp.type === 'basic') {
          const copy = resp.clone();
          caches.open(VERSION).then((c) => c.put(req, copy)).catch(() => {});
        }
        return resp;
      })
      .catch(() => {
        // 断网：回缓存；导航请求回退到 index.html
        return caches.match(req).then((hit) => {
          if (hit) return hit;
          if (req.mode === 'navigate') return caches.match('./index.html');
          return new Response('离线且未缓存', { status: 504, statusText: 'Offline' });
        });
      })
  );
});
