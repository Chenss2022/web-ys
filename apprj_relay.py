#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
热播影视（AppRJ）国内中转 — 最小单文件版

用途：
    Cloudflare Worker 访问 http://v.rbotv.cn 会被源站返回 520/403；
    把本文件放到国内服务器（阿里云等）运行，Worker 通过它中转取数据。
    它只提供：
        GET /apprj/api?path=/v3/...&...     （签名 POST 到 v.rbotv.cn）
        GET /apprj/resolve?u=...&p=...      （NBY 播放地址解析）
        GET /health
    没有通用 /proxy，不会变成开放代理。

依赖：Python 3.8+，只用标准库，无需 pip install。

用法：
    python3 apprj_relay.py            # 默认 8080
    python3 apprj_relay.py 9000       # 指定端口

可选鉴权：
    设置环境变量 RELAY_TOKEN=你的随机串
    并在 Cloudflare Worker 设置 APPRJ_RELAY_TOKEN=同一个串（wrangler secret put）
"""

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

APPRJ_BASE = "http://v.rbotv.cn"
APPRJ_SECRET = "7gp0bnd2sr85ydii2j32pcypscoc4w6c7g5spl"
APPRJ_PATHS = {
    "/v3/type/top_type",
    "/v3/home/type_search",
    "/v3/home/vod_details",
    "/v3/home/search",
}
RELAY_TOKEN = os.environ.get("RELAY_TOKEN", "").strip()
TIMEOUT = 25


def upstream(url, data=None, headers=None, timeout=TIMEOUT):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(32 * 1024 * 1024)


class Handler(BaseHTTPRequestHandler):
    server_version = "AppRJRelay/1.0"

    def log_message(self, fmt, *args):
        try:
            sys.stdout.write("  %s\n" % (fmt % args))
        except Exception:
            pass

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _authorized(self):
        if not RELAY_TOKEN:
            return True
        if self.headers.get("X-Relay-Token", "") == RELAY_TOKEN:
            return True
        self._json(401, {"error": "unauthorized"})
        return False

    def _api(self, query):
        qs = urllib.parse.parse_qs(query or "")
        path = (qs.get("path") or [""])[0]
        if path not in APPRJ_PATHS:
            self._json(400, {"error": "unsupported apprj path"})
            return
        params = {}
        for k in ("type_id", "limit", "page", "keyword", "vod_id"):
            v = (qs.get(k) or [""])[0]
            if v != "":
                params[k] = v
        ts = str(int(time.time()))
        params["timestamp"] = ts
        params["sign"] = hashlib.md5((APPRJ_SECRET + ts).encode("utf-8")).hexdigest()
        data = urllib.parse.urlencode(params).encode("utf-8")
        headers = {
            "User-Agent": "okhttp-okgo/jeasonlzy",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Accept": "*/*",
        }
        try:
            raw = upstream(APPRJ_BASE + path, data=data, headers=headers)
            json.loads(raw.decode("utf-8", "replace"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
        except Exception as e:
            self._json(502, {"error": "apprj upstream failed: " + str(e)[:300]})

    def _resolve(self, query):
        qs = urllib.parse.parse_qs(query or "")
        u = (qs.get("u") or [""])[0]
        if not u:
            self._json(400, {"error": "missing u"})
            return
        try:
            parsed = json.loads((qs.get("p") or ["[]"])[0])
            bases = parsed if isinstance(parsed, list) else [parsed]
        except Exception:
            bases = []
        if not bases and u.lower().startswith(("http://", "https://")):
            self._json(200, {"url": u, "ua": ""})
            return
        for base in bases:
            if not isinstance(base, str) or not base:
                continue
            try:
                host = (urllib.parse.urlsplit(base).hostname or "").lower()
            except Exception:
                continue
            if not (host == "api.nbyjson.top" or host.endswith(".nbyjson.top")):
                continue
            ts = str(int(time.time()))
            sign = hashlib.md5((APPRJ_SECRET + ts).encode("utf-8")).hexdigest()
            full = base + u + "&sign=" + sign + "&timestamp=" + ts
            try:
                raw = upstream(full, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"}, timeout=20)
                j = json.loads(raw.decode("utf-8", "replace"))
                if isinstance(j, dict) and isinstance(j.get("url"), str) and j["url"].lower().startswith(("http://", "https://")):
                    self._json(200, {"url": j["url"], "ua": j.get("UA") or ""})
                    return
            except Exception:
                continue
        self._json(502, {"error": "apprj resolve failed"})

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            self._json(200, {"ok": True, "service": "apprj-relay"})
            return
        if parsed.path == "/apprj/api":
            if self._authorized():
                self._api(parsed.query)
            return
        if parsed.path == "/apprj/resolve":
            if self._authorized():
                self._resolve(parsed.query)
            return
        self._json(404, {"error": "not found"})


def main():
    port = 8080
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            pass
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print("")
    print("  AppRJ 国内中转已启动")
    print("  端口: %d" % port)
    print("  接口: /apprj/api  /apprj/resolve  /health")
    print("  鉴权: %s" % ("已启用 RELAY_TOKEN" if RELAY_TOKEN else "未启用（建议用安全组限制来源或设置 RELAY_TOKEN）"))
    print("  停止: Ctrl+C")
    print("")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  已停止。")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
