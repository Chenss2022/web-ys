#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
影视仓 网页版 · 本地服务器 + CORS 代理

为什么需要它：
    浏览器直接请求第三方影视接口会被 CORS 拦（接口不返回 Access-Control-Allow-Origin）。
    这个小服务器做两件事：
      1. 把网页文件发给手机
      2. /proxy?url=... 由服务器代取，绕开跨域限制

用法（零依赖，Python 3.8+ 即可）：
    python serve.py
    python serve.py 8080          # 指定端口

然后手机连同一个 WiFi，浏览器打开打印出来的地址。
"""

import gzip
import hashlib
import html as htmlmod
import http.cookiejar
import io
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Windows 控制台中文不乱码
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PORT = 8080
UA = "okhttp/3.12.0"
MAX_BYTES = 32 * 1024 * 1024  # 单次代理最大 32MB

# 热播影视（周六剧场 APK 内的 AppRJ）协议参数
APPRJ_BASE = "http://v.rbotv.cn"
APPRJ_SECRET = "7gp0bnd2sr85ydii2j32pcypscoc4w6c7g5spl"
APPRJ_PATHS = {
    "/v3/type/top_type",
    "/v3/home/type_search",
    "/v3/home/vod_details",
    "/v3/home/search",
}

# 夸克网盘（仅本地 / 阿里云版提供，Cloudflare 原型不含这些接口）
QUARK_UA_PC = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
QUARK_UA_CLOUD = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) quark-cloud-drive/3.0.1 Chrome/100.0.4896.160 Electron/18.3.5.12-a038f7b798 Safari/537.36 Channel/pckk_other_ch"
QUARK_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))
QUARK_SESSIONS = {}   # sid -> cookie（仅进程内存，不落盘）
QUARK_RES_CACHE = {}  # (sid, fid) -> {url, ts}
QUARK_SAVED = {}      # (pwd_id, fid) -> saved_fid（避免重复转存）
QUARK_LEVEL_ORDER = {"4k": 6, "super": 5, "2k": 4, "high": 3, "normal": 2, "low": 1}

# Star2 网盘站点（Yoursmile.jar 的 Star2 extends NetPan 移植）
STAR2_BASE = "https://1.star2.cn"
STAR2_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/109.0.0.0 Safari/537.36"
STAR2_STATE = {"cookie": "", "ts": 0}
STAR2_LOCK = threading.Lock()

# FourKZN（4K指南）与花卷：同为 Yoursmile.jar 的 NetPan 子类，公开页面直接出夸克/百度等网盘链接
FOURK_BASE = "https://4kzn.cc"
HJ_BASE = "https://www.hjzhencai.top"
NETDISK_HOST_HINTS = ("pan.quark.cn", "drive.uc.cn", "pan.baidu.com", "alipan.com", "aliyundrive.com",
                      "115.com", "cloud.189.cn", "123pan.com", "pan.xunlei.com", "139.com")

# 百度网盘（公开分享：verify → tplconfig → share/list → share/streaming）
BAIDU_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
BAIDU_SESSIONS = {}

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
}


def detect_system_proxy():
    """探测系统代理。

    为什么需要：本机可能开着 Clash/V2Ray 之类的本地代理（如 127.0.0.1:7890），
    浏览器和 PowerShell 会自动走它，但 Python 默认不走 —— 直连经常被 DNS 污染或超时。
    """
    # 1) 环境变量优先
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
              "ALL_PROXY", "all_proxy"):
        v = os.environ.get(k)
        if v:
            return v

    # 2) Windows 注册表（IE/系统代理）
    if sys.platform == "win32":
        try:
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            )
            enable, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if enable:
                server, _ = winreg.QueryValueEx(key, "ProxyServer")
                if server:
                    if "=" in server:  # 形如 http=127.0.0.1:7890;https=127.0.0.1:7890
                        parts = {}
                        for seg in server.split(";"):
                            if "=" in seg:
                                k2, v2 = seg.split("=", 1)
                                parts[k2.strip().lower()] = v2.strip()
                        return parts.get("https") or parts.get("http")
                    return server
        except Exception:
            pass
    return None


def normalize_proxy(p):
    if not p:
        return None
    p = p.strip()
    if "://" not in p:
        p = "http://" + p
    return p


SYSTEM_PROXY = normalize_proxy(detect_system_proxy())


def build_openers():
    """返回 (走代理的 opener, 直连 opener)。"""
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    proxied = None
    if SYSTEM_PROXY and SYSTEM_PROXY.lower().startswith("http"):
        proxied = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": SYSTEM_PROXY, "https": SYSTEM_PROXY})
        )
    return proxied, direct


PROXY_OPENER, DIRECT_OPENER = build_openers()


def to_ascii_url(u: str) -> str:
    """把中文域名等 IDN 转成 punycode。

    为什么必须做：urllib 不会自动处理非 ASCII 主机名，
    请求 http://www.饭太硬.cc/tv 会直接抛异常 → 前端看到 502。
    """
    try:
        p = urllib.parse.urlsplit(u)
        host = p.hostname or ""
        if not host:
            return u
        try:
            host_ascii = host.encode("idna").decode("ascii")
        except Exception:
            host_ascii = host
        netloc = host_ascii
        if p.port:
            netloc += ":%d" % p.port
        if p.username:
            cred = p.username + ((":" + p.password) if p.password else "")
            netloc = cred + "@" + netloc
        return urllib.parse.urlunsplit(
            (p.scheme, netloc, p.path or "/", p.query, p.fragment)
        )
    except Exception:
        return u


def looks_like_json(b: bytes) -> bool:
    return b.lstrip()[:1] in (b"{", b"[")


def fetch_upstream(target: str):
    """先走系统代理，失败再直连。返回 (bytes, content_type)。"""
    errors = []
    attempts = []
    if PROXY_OPENER is not None:
        attempts.append(("proxy", PROXY_OPENER))
    attempts.append(("direct", DIRECT_OPENER))

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    for label, opener in attempts:
        req = urllib.request.Request(target, headers={
            "User-Agent": UA,
            "Accept": "*/*",
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": "zh-CN,zh;q=0.9",
        })
        try:
            with opener.open(req, timeout=25) as resp:
                raw = resp.read(MAX_BYTES)
                ctype = resp.headers.get("Content-Type", "")
                return raw, ctype
        except Exception as e:
            errors.append("%s: %s" % (label, str(e)[:160]))

    raise RuntimeError(" | ".join(errors) if errors else "unknown")


def apprj_request(url: str, data=None, headers=None, timeout=25):
    """访问热播影视上游：先直连，失败再走系统代理。返回 bytes。"""
    errors = []
    attempts = [("direct", DIRECT_OPENER)]
    if PROXY_OPENER is not None:
        attempts.append(("proxy", PROXY_OPENER))
    for label, opener in attempts:
        req = urllib.request.Request(url, data=data, headers=headers or {})
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.read(MAX_BYTES)
        except Exception as e:
            errors.append("%s: %s" % (label, str(e)[:160]))
    raise RuntimeError(" | ".join(errors) if errors else "unknown")


def guess_charset(content_type: str) -> str:
    ct = (content_type or "").lower()
    if "charset=" in ct:
        return ct.split("charset=")[-1].split(";")[0].strip() or "utf-8"
    return "utf-8"


def decode_body(raw: bytes, content_type: str) -> bytes:
    """解压并统一转成 UTF-8，避免中文乱码。"""
    enc = (content_type or "").lower()
    if "gzip" in enc or raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
    elif "deflate" in enc:
        try:
            raw = zlib.decompress(raw)
        except Exception:
            try:
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)
            except Exception:
                pass

    # 若已是合法 UTF-8 就不动
    try:
        raw.decode("utf-8")
        return raw
    except UnicodeDecodeError:
        pass

    # 否则按声明或常见中文编码重编码成 UTF-8
    for cs in (guess_charset(content_type), "gb18030", "gbk", "latin-1"):
        try:
            return raw.decode(cs).encode("utf-8")
        except Exception:
            continue
    return raw


# ---------------- 夸克网盘 API ----------------
def quark_headers(cookie, ua=None, json_body=False):
    h = {
        "User-Agent": ua or QUARK_UA_PC,
        "Referer": "https://pan.quark.cn/",
        "Origin": "https://pan.quark.cn",
        "Accept": "application/json, text/plain, */*",
    }
    if cookie:
        h["Cookie"] = cookie
    if json_body:
        h["Content-Type"] = "application/json"
    return h


def quark_req(url, obj=None, cookie="", ua=None, timeout=25):
    """调用夸克 JSON API，返回 (http_status, parsed_json)。"""
    data = None
    if obj is not None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=quark_headers(cookie, ua, obj is not None))
    try:
        with QUARK_DIRECT.open(req, timeout=timeout) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                return r.status, {"_raw": raw.decode("utf-8", "replace")[:500]}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"_raw": raw[:500]}
    except Exception as e:
        return 0, {"error": str(e)[:300]}


def quark_member(cookie):
    st, j = quark_req(
        "https://drive-pc.quark.cn/1/clouddrive/member?pr=ucpro&fr=pc&uc_param_str=&fetch_subscribe=true&_ch=home&fetch_identity=true",
        cookie=cookie)
    if st != 200 or not isinstance(j, dict) or not j.get("data"):
        return None
    mt = str(j["data"].get("member_type") or "")
    up = mt.upper()
    is_vip = up not in ("", "NONE", "UNPAID", "NORMAL")
    is_svip = ("SVIP" in up) or ("SUPER" in up)
    return {"member_type": mt, "is_vip": is_vip, "is_svip": is_svip}


def quark_account(cookie):
    st, j = quark_req("https://pan.quark.cn/account/info?fr=pc&platform=pc", cookie=cookie)
    if st == 200 and isinstance(j, dict) and j.get("success"):
        d = j.get("data") or {}
        return {"ok": True, "nickname": d.get("nickname") or ""}
    return {"ok": False, "nickname": ""}


def quark_parse_share(url, pwd=""):
    m = re.search(r"pan\.quark\.cn/s/([A-Za-z0-9_-]+)", url or "")
    if not m:
        return "", ""
    pwd_id = m.group(1)
    if not pwd:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        pwd = (q.get("pwd") or [""])[0]
    return pwd_id, pwd or ""


def quark_share_token(cookie, pwd_id, passcode):
    st, j = quark_req("https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token?pr=ucpro&fr=pc",
                      {"pwd_id": pwd_id, "passcode": passcode}, cookie=cookie)
    if st == 200 and isinstance(j, dict) and (j.get("data") or {}).get("stoken"):
        return j["data"]["stoken"], None
    return None, (j.get("message") or j.get("error") or ("HTTP %s" % st))


def quark_detail(cookie, pwd_id, stoken, pdir="0"):
    q = urllib.parse.urlencode({
        "pr": "ucpro", "fr": "pc", "pwd_id": pwd_id, "stoken": stoken, "pdir_fid": pdir or "0",
        "force": "0", "_page": "1", "_size": "100", "_fetch_banner": "1", "_fetch_share": "1",
        "_fetch_total": "1", "_sort": "file_type:asc,file_name:asc",
    })
    st, j = quark_req("https://drive-pc.quark.cn/1/clouddrive/share/sharepage/detail?" + q, cookie=cookie)
    if st != 200 or not isinstance(j, dict) or not j.get("data"):
        return None, (j.get("message") or j.get("error") or ("HTTP %s" % st))
    return j["data"], None


def quark_save(cookie, pwd_id, stoken, fid, fid_token):
    """转存单个文件到自己网盘，返回 (saved_fid, error)。"""
    body = {"fid_list": [fid], "fid_token_list": [fid_token], "pwd_id": pwd_id, "stoken": stoken, "pdir_fid": "0"}
    st, j = quark_req("https://drive-pc.quark.cn/1/clouddrive/share/sharepage/save?pr=ucpro&fr=pc", body, cookie=cookie)
    if st != 200 or not isinstance(j, dict) or not (j.get("data") or {}).get("task_id"):
        msg = (j.get("message") or j.get("error") or ("HTTP %s" % st)) if isinstance(j, dict) else ("HTTP %s" % st)
        if isinstance(j, dict) and (j.get("code") == 32003 or "capacity" in str(msg).lower()):
            msg = "夸克网盘空间不足，请清理网盘后重试（%s）" % msg
        return None, msg
    task = j["data"]["task_id"]
    for i in range(20):
        time.sleep(0.7)
        st2, j2 = quark_req(
            "https://drive-pc.quark.cn/1/clouddrive/task?pr=ucpro&fr=pc&task_id=%s&retry_index=%d" % (task, i),
            cookie=cookie)
        d = (j2.get("data") or {}) if isinstance(j2, dict) else {}
        sa = (d.get("save_as") or {}).get("save_as_top_fids") or []
        if d.get("status") == 2 and sa:
            return sa[0], None
        msg = str(j2.get("message") or "") if isinstance(j2, dict) else ""
        if (isinstance(j2, dict) and (j2.get("code") == 32003 or d.get("status") == 3)) or "capacity limit" in msg.lower():
            if j2.get("code") == 32003 or "capacity" in msg.lower():
                msg = "夸克网盘空间不足，请清理网盘后重试（%s）" % (msg or "capacity limit")
            return None, msg or "转存任务失败"
    return None, "转存超时"


def quark_find_share_file(cookie, pwd_id, stoken, target_fid):
    """在分享目录里按 fid 找文件名/大小（用于转存前查重）。"""
    seen = set()
    def walk(pdir, level):
        if level > 3 or pdir in seen:
            return None
        seen.add(pdir)
        data, e = quark_detail(cookie, pwd_id, stoken, pdir)
        if not data:
            return None
        subs = []
        for f in (data.get("list") or []):
            if f.get("fid") == target_fid:
                return {"name": f.get("file_name") or "", "size": f.get("size") or 0}
            if f.get("dir"):
                subs.append(f.get("fid") or "0")
        for s in subs:
            r = walk(s, level + 1)
            if r:
                return r
        return None
    return walk("0", 0)


def quark_list_own(cookie, pdir):
    q = urllib.parse.urlencode({"pr": "ucpro", "fr": "pc", "pdir_fid": pdir, "_page": "1", "_size": "100",
                                "_fetch_total": "1", "_fetch_sub_dirs": "0", "_sort": "file_type:asc,updated_at:desc"})
    st, j = quark_req("https://drive-pc.quark.cn/1/clouddrive/file/sort?" + q, cookie=cookie)
    return (j.get("data") or {}).get("list") or [] if isinstance(j, dict) else []


def quark_find_own_file(cookie, name, size):
    """自己网盘「来自：分享」里已有同名同大小文件则复用，避免重复转存占空间。"""
    if not name:
        return ""
    share_dir = ""
    for f in quark_list_own(cookie, "0"):
        if f.get("dir") and f.get("file_name") == "来自：分享":
            share_dir = f.get("fid") or ""
            break
    if not share_dir:
        return ""
    for f in quark_list_own(cookie, share_dir):
        if (not f.get("dir")) and f.get("file_name") == name and int(f.get("size") or 0) == int(size or 0):
            return f.get("fid") or ""
    return ""


def quark_transcode(cookie, fid):
    """v2/play：返回 (最高可用转码档, 全部档位)。"""
    st, j = quark_req("https://drive-pc.quark.cn/1/clouddrive/file/v2/play?pr=ucpro&fr=pc",
                      {"fid": fid, "resolutions": "normal,low,high,super,2k,4k", "supports": "fmp4,m3u8"},
                      cookie=cookie)
    levels = []
    best = None
    if st == 200 and isinstance(j, dict):
        for v in ((j.get("data") or {}).get("video_list") or []):
            vi = v.get("video_info") or {}
            item = {
                "resolution": v.get("resolution") or "",
                "right": v.get("right") or "",
                "accessible": bool(v.get("accessable")),
                "url": (vi.get("url") or "") if v.get("accessable") else "",
            }
            levels.append(item)
            if item["accessible"] and item["url"]:
                if best is None or QUARK_LEVEL_ORDER.get(item["resolution"], 0) > QUARK_LEVEL_ORDER.get(best["resolution"], 0):
                    best = item
    return best, levels


def quark_find_key(obj, key):
    if isinstance(obj, dict):
        if key in obj and obj[key]:
            return obj[key]
        for v in obj.values():
            r = quark_find_key(v, key)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = quark_find_key(v, key)
            if r:
                return r
    return None


def quark_original(cookie, fid):
    """非会员原画下载：聊天发送文件 -> acquire_dl_token -> file/download 带 token。"""
    st, j = quark_req("https://drive-pc.quark.cn/1/clouddrive/file/info?pr=ucpro&fr=pc&fid=%s&_fetch_full_path=0&need_profile_tags=1" % fid,
                      cookie=cookie)
    d = (j.get("data") or {}) if isinstance(j, dict) else {}
    name = d.get("file_name") or ""
    if not name:
        return None, "file/info 失败"
    gid, lid = str(uuid.uuid4()), str(uuid.uuid4())
    body = {"conversations": [{"conversation_id": "300000003429402383", "conversation_type": 3,
              "file_list": [{"client_extra": {"device_model": "TVBOX", "group_id": gid, "local_msg_id": lid},
                             "content": name, "fid": fid}], "merge_file": 0}], "return_msg_as_list": 1}
    st, j = quark_req("https://drive-social-api.quark.cn/1/clouddrive/chat/conv/msg/batch_send?pr=ucpro&fr=pc&sys=win32&ve=3.15.0",
                      body, cookie=cookie, ua=QUARK_UA_CLOUD)
    store = quark_find_key(j, "store_msg_id") if isinstance(j, dict) else None
    if not store:
        return None, "batch_send 失败: %s" % str(j)[:160]
    st, j = quark_req("https://drive-social-api.quark.cn/1/clouddrive/chat/conv/file/acquire_dl_token?pr=ucpro&fr=pc&sys=win32&ve=3.15.0",
                      {"conversation_id": "300000003429402383", "conversation_type": 3, "msg_id": store},
                      cookie=cookie, ua=QUARK_UA_CLOUD)
    tok = ((j.get("data") or {}).get("token") or "") if isinstance(j, dict) else ""
    if not tok:
        return None, "acquire_dl_token 失败"
    st, j = quark_req("https://drive-pc.quark.cn/1/clouddrive/file/download?pr=ucpro&fr=pc",
                      {"fids": [fid], "token": tok}, cookie=cookie, ua=QUARK_UA_CLOUD)
    arr = (j.get("data") or []) if isinstance(j, dict) else []
    if st == 200 and arr and arr[0].get("download_url"):
        return {"url": arr[0]["download_url"], "name": arr[0].get("file_name") or name,
                "size": arr[0].get("size") or d.get("size") or 0, "format": arr[0].get("format_type") or ""}, None
    return None, (j.get("message") if isinstance(j, dict) else "") or ("HTTP %s" % st)


# ---------------- Star2 网盘站点（移植 Yoursmile.jar 的 Star2 extends NetPan） ----------------
def _star2_open(url, headers):
    last = None
    for op in (QUARK_DIRECT, PROXY_OPENER):
        if op is None:
            continue
        try:
            return op.open(urllib.request.Request(url, headers=headers), timeout=25)
        except Exception as e:
            last = e
    raise last


def _star2_merge_cookie(sc):
    parts = {}
    for c in sc or []:
        kv = c.split(";")[0]
        if "=" in kv:
            k, v = kv.split("=", 1)
            parts[k.strip()] = v.strip()
    if not parts:
        return
    with STAR2_LOCK:
        cur = {}
        for kv in (STAR2_STATE.get("cookie") or "").split(";"):
            if "=" in kv:
                k, v = kv.split("=", 1)
                cur[k.strip()] = v.strip()
        cur.update(parts)
        STAR2_STATE["cookie"] = "; ".join(k + "=" + v for k, v in cur.items())
        STAR2_STATE["ts"] = time.time()


def _star2_refresh_cookie():
    with _star2_open(STAR2_BASE + "/", {"User-Agent": STAR2_UA, "Accept": "text/html,*/*"}) as r:
        r.read(1024)
        sc = r.headers.get_all("Set-Cookie") or []
    new_cookie = "; ".join(c.split(";")[0] for c in sc)
    with STAR2_LOCK:
        STAR2_STATE["cookie"] = new_cookie
        STAR2_STATE["ts"] = time.time()
    return new_cookie


def star2_get(path):
    url = path if path.startswith("http") else STAR2_BASE + path
    last = None
    for attempt in range(2):
        with STAR2_LOCK:
            need_cookie = (not STAR2_STATE["cookie"]) or (time.time() - STAR2_STATE["ts"] > 600)
            cookie = STAR2_STATE["cookie"]
        if need_cookie:
            try:
                cookie = _star2_refresh_cookie()
            except Exception:
                pass
        h = {"User-Agent": STAR2_UA, "Referer": STAR2_BASE + "/", "Accept": "text/html,application/xhtml+xml,*/*"}
        if cookie:
            h["Cookie"] = cookie
        try:
            with _star2_open(url, h) as r:
                raw = r.read()
                _star2_merge_cookie(r.headers.get_all("Set-Cookie") or [])
                return raw.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (401, 403, 412) and attempt == 0:
                # 会话过期：清空 Cookie，刷新后重试一次
                with STAR2_LOCK:
                    STAR2_STATE["cookie"] = ""
                    STAR2_STATE["ts"] = 0
                continue
            raise
    raise last


def star2_strip(s):
    return htmlmod.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


def star2_parse_title(s):
    """移植 Star2.s(String)：拆出 名称/分类/备注/年份。"""
    res = {"a": "", "b": "", "c": "", "d": ""}
    t = star2_strip(s)
    if not t:
        return res
    t = re.sub(r"〖置顶〗|【置顶】", "", t).strip()
    rest = t
    m = re.match(r"^[【\[]([^】\]]+)[】\]]\s*(.*)$", rest)
    if m:
        res["b"] = m.group(1).strip()
        rest = m.group(2).strip()
    m2 = re.match(r"^((?:19|20)\d{2})\.(.*)$", rest)
    if m2:
        res["d"] = m2.group(1)
        rest = m2.group(2).strip()
    idx = rest.rfind(".")
    if idx > 0:
        res["a"] = rest[:idx].strip()
        c = rest[idx + 1:].strip()
        res["c"] = c
        if re.match(r"^(?:19|20)\d{2}$", c) and not res["d"]:
            res["d"] = c
    else:
        m3 = re.search(r"([【\[（\(].*?[】\]）\)])$", rest) or re.search(r"(\d+部(?:合集)?|\d+集全?)$", rest)
        if m3:
            res["a"] = rest[:m3.start()].strip()
            res["c"] = m3.group(1).strip()
        else:
            res["a"] = rest
    if not res["a"]:
        res["a"] = rest or t
    return res


def star2_items_from_blocks(blocks):
    out = []
    for block in blocks:
        am = re.search(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not am:
            continue
        href = htmlmod.unescape(am.group(1)).strip()
        if href.startswith("http") and "1.star2.cn" not in href:
            continue
        tm = re.search(r'<a\b[^>]*href="[^"]+"[^>]*title="([^"]*)"', block, re.S)
        raw_title = htmlmod.unescape(tm.group(1)) if (tm and tm.group(1).strip()) else star2_strip(am.group(2))
        pt = star2_parse_title(raw_title)
        rm = re.search(r'<span[^>]*class="[^"]*(?:hot|time)[^"]*"[^>]*>(.*?)</span>', block, re.S)
        remark = star2_strip(rm.group(1)) if rm else pt["c"]
        year = pt["d"] or (remark[:4] if re.match(r"^(?:19|20)\d{2}", remark) else "")
        out.append({"id": href + "#" + pt["a"], "name": pt["a"], "pic": "", "remarks": remark, "year": year})
    return out


def star2_home():
    page = star2_get("/")
    tabs = re.findall(r'<div[^>]*class="[^"]*\btab-item\b[^"]*"[^>]*>(.*?)</div>', page, re.S)
    classes = []
    for i, t in enumerate(tabs):
        name = star2_strip(t)
        if name:
            classes.append({"type_id": str(i), "type_name": name})
    return {"class": classes, "list": []}


def star2_list(t, pg):
    page = star2_get("/")
    boxes = re.findall(r'<ul[^>]*class="[^"]*ranking-box[^"]*"[^>]*>(.*?)</ul>', page, re.S)
    if not boxes:
        boxes = re.findall(r'<div[^>]*class="[^"]*ranking-box[^"]*"[^>]*>(.*?)</div>', page, re.S)
    try:
        idx = int(t)
    except Exception:
        idx = 0
    if idx < 0 or idx >= len(boxes):
        idx = 0
    items = []
    if boxes:
        lis = re.findall(r"<li[^>]*>(.*?)</li>", boxes[idx], re.S)
        items = star2_items_from_blocks(lis)
    return {"page": 1, "pagecount": 1, "limit": len(items), "list": [
        {"vod_id": it["id"], "vod_name": it["name"], "vod_pic": "", "vod_remarks": it["remarks"], "vod_year": it["year"], "vod_area": ""}
        for it in items]}


def star2_search(kw):
    page = star2_get("/search/?keyword=" + urllib.parse.quote(kw))
    blocks = re.findall(r'<li[^>]*class="[^"]*\bitem\b[^"]*"[^>]*>(.*?)</li>', page, re.S)
    items = star2_items_from_blocks(blocks)
    return {"page": 1, "pagecount": 1, "limit": len(items), "list": [
        {"vod_id": it["id"], "vod_name": it["name"], "vod_pic": "", "vod_remarks": it["remarks"], "vod_year": it["year"], "vod_area": ""}
        for it in items]}


def quark_collect_share(share_url):
    """匿名读取夸克分享目录（支持多层文件夹），返回视频文件列表。"""
    pwd_id, pwd = quark_parse_share(share_url)
    if not pwd_id:
        return None, "无效的夸克分享链接"
    stoken, err = quark_share_token("", pwd_id, pwd)
    if not stoken:
        return None, err or "获取分享失败"
    videos = []
    seen = set()
    iso_count = 0
    def walk(pdir, level):
        nonlocal iso_count
        if level > 3 or len(videos) > 500 or pdir in seen:
            return
        seen.add(pdir)
        data, e = quark_detail("", pwd_id, stoken, pdir)
        if not data:
            return
        for f in (data.get("list") or []):
            if f.get("dir"):
                walk(f.get("fid") or "0", level + 1)
            else:
                nm = f.get("file_name") or ""
                if re.search(r"\.(mp4|mkv|mov|m4v|avi|flv|ts|webm|wmv)$", nm, re.I):
                    videos.append({"fid": f.get("fid") or "", "token": f.get("share_fid_token") or "", "name": nm, "size": f.get("size") or 0})
                elif nm.lower().endswith(".iso"):
                    iso_count += 1
    walk("0", 0)
    return {"pwd_id": pwd_id, "stoken": stoken, "videos": videos, "iso": iso_count}, None


NETDISK_NAMES = {"quark": "夸克网盘", "baidu": "百度网盘", "uc": "UC网盘", "aliyun": "阿里云盘",
                 "115": "115网盘", "123": "123云盘", "139": "移动云盘", "189": "天翼云盘",
                 "xunlei": "迅雷云盘", "other": "网盘"}


def star2_netdisk_kind(url):
    u = (url or "").lower()
    if "pan.quark.cn/s/" in u: return "quark"
    if "pan.baidu.com/s/" in u: return "baidu"
    if "drive.uc.cn/s/" in u: return "uc"
    if "alipan.com/s/" in u or "aliyundrive.com/s/" in u: return "aliyun"
    if "115.com/s/" in u: return "115"
    if "123pan.com" in u: return "123"
    if "139.com" in u: return "139"
    if "189.cn" in u: return "189"
    if "xunlei.com" in u: return "xunlei"
    return "other"


# ---------------- 百度网盘（公开分享匿名转码流） ----------------
def _baidu_new_opener():
    cj = http.cookiejar.CookieJar()
    ctx = ssl._create_unverified_context()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj), urllib.request.ProxyHandler({}),
                                       urllib.request.HTTPSHandler(context=ctx)), cj


def _baidu_req(opener, url, data=None, headers=None, timeout=25):
    h = {"User-Agent": BAIDU_UA, "Referer": "https://pan.baidu.com/", "Accept": "*/*"}
    if headers:
        h.update(headers)
    if isinstance(data, dict):
        data = urllib.parse.urlencode(data).encode("utf-8")
    with opener.open(urllib.request.Request(url, data=data, headers=h), timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def baidu_parse_link(url):
    m = re.search(r"pan\.baidu\.com/s/([A-Za-z0-9_-]+)", url or "")
    if not m:
        return "", ""
    sid = m.group(1)
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    pwd = (q.get("pwd") or q.get("password") or [""])[0]
    surl = sid[1:] if (sid.startswith("1") and len(sid) > 1) else sid
    return surl, pwd


def baidu_verify(surl, pwd):
    if not surl:
        return None, "无效的百度网盘分享链接"
    opener, cj = _baidu_new_opener()
    page = "https://pan.baidu.com/s/1" + surl + (("?pwd=" + pwd) if pwd else "")
    try:
        _baidu_req(opener, page)
        if pwd:
            vurl = "https://pan.baidu.com/share/verify?" + urllib.parse.urlencode({
                "t": str(int(time.time() * 1000)), "surl": surl, "channel": "chunlei", "web": "1",
                "app_id": "250528", "clienttype": "0"})
            st, vb = _baidu_req(opener, vurl, data={"pwd": pwd, "vcode": "", "vcode_str": ""}, headers={
                "Referer": page, "Origin": "https://pan.baidu.com", "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"})
            try:
                vj = json.loads(vb.strip())
                if vj.get("errno") not in (0, None):
                    return None, "百度提取码错误或分享已失效（errno=%s）" % vj.get("errno")
            except Exception:
                pass
        st, h = _baidu_req(opener, page)
    except Exception as e:
        return None, "百度分享页请求失败：" + str(e)[:80]
    m = re.search(r'<script id="locals-data" type="application/json">\s*(\{.*?\})\s*</script>', h, re.S)
    if not m:
        return None, "百度分享页解析失败"
    try:
        data = json.loads(m.group(1))
    except Exception:
        return None, "百度分享页数据损坏"
    uk = str(data.get("share_uk") or "")
    shareid = str(data.get("shareid") or "")
    if not uk or not shareid:
        return None, "该百度分享需要登录或已失效"
    bdclnd = ""
    for c in cj:
        if c.name == "BDCLND":
            bdclnd = c.value
    sign = ""
    ts = ""
    try:
        tu = "https://pan.baidu.com/share/tplconfig?" + urllib.parse.urlencode({
            "surl": "1" + surl, "fields": "cfrom_id,Espace_info,card_info,sign,timestamp"})
        st, tb = _baidu_req(opener, tu, headers={"Referer": page, "X-Requested-With": "XMLHttpRequest"})
        tj = json.loads(tb)
        if tj.get("errno") != 0:
            return None, "百度 tplconfig 失败（errno=%s）" % tj.get("errno")
        td = tj.get("data") or {}
        sign = td.get("sign") or ""
        ts = td.get("timestamp") or ""
    except Exception as e:
        return None, "百度播放签名获取失败：" + str(e)[:80]
    if not sign:
        return None, "没有拿到百度播放签名"
    return {"opener": opener, "cj": cj, "surl": surl, "pwd": pwd, "uk": uk, "shareid": shareid, "page": page,
            "bdclnd": bdclnd, "sign": sign, "timestamp": ts}, None


def baidu_collect_share(link):
    surl, pwd = baidu_parse_link(link)
    if not surl:
        return None, "无效的百度网盘分享链接"
    ctx, err = baidu_verify(surl, pwd)
    if not ctx:
        return None, err
    videos = []
    seen = set()

    def list_dir(is_root, d="", page=1):
        if is_root:
            q = {"page": page, "num": 100, "shorturl": surl, "root": 1, "web": 1, "app_id": "250528",
                 "channel": "chunlei", "clienttype": 0, "order": "time", "desc": 1}
        else:
            q = {"uk": ctx["uk"], "shareid": ctx["shareid"], "page": page, "num": 100, "dir": d, "web": 1,
                 "app_id": "250528", "channel": "chunlei", "clienttype": 0, "order": "time", "desc": 1}
        try:
            st, b = _baidu_req(ctx["opener"], "https://pan.baidu.com/share/list?" + urllib.parse.urlencode(q),
                               headers={"Referer": ctx["page"], "X-Requested-With": "XMLHttpRequest"})
            j = json.loads(b)
            if j.get("errno") not in (0, None):
                return []
            return j.get("list") or []
        except Exception:
            return []

    def walk(items, level):
        if level > 3 or len(videos) > 500:
            return
        for x in items:
            if x.get("isdir") in (1, "1", True):
                d = x.get("path") or ""
                if d and d not in seen and level < 3:
                    seen.add(d)
                    walk(list_dir(False, d), level + 1)
            else:
                nm = x.get("server_filename") or ""
                if re.search(r"\.(mp4|mkv|mov|m4v|avi|flv|ts|webm|wmv)$", nm, re.I):
                    videos.append({"fs_id": str(x.get("fs_id") or ""), "name": nm, "size": x.get("size") or 0, "path": x.get("path") or ""})

    walk(list_dir(True), 0)
    return {"ctx": ctx, "videos": videos}, None


def baidu_play(payload):
    surl = str(payload.get("surl") or "")
    pwd = str(payload.get("pwd") or "")
    fs_id = str(payload.get("fs_id") or "")
    if not surl or not fs_id:
        return None, "缺少百度播放参数"
    ctx, err = baidu_verify(surl, pwd)
    if not ctx:
        return None, err
    last = ""
    for typ in ("M3U8_AUTO_1080", "M3U8_AUTO_720", "M3U8_AUTO_480"):
        q = {"uk": ctx["uk"], "fid": fs_id, "sign": ctx["sign"], "timestamp": ctx["timestamp"],
             "shareid": ctx["shareid"], "type": typ}
        url = "https://pan.baidu.com/share/streaming?" + urllib.parse.urlencode(q)
        try:
            st, b = _baidu_req(ctx["opener"], url, headers={"Referer": ctx["page"], "X-Requested-With": "XMLHttpRequest"})
            if b.startswith("#EXTM3U"):
                sid = uuid.uuid4().hex[:16]
                ctx["type"] = typ
                BAIDU_SESSIONS[sid] = ctx
                return {"sid": sid, "type": typ,
                        "proxy": "/baidu/proxy?sid=" + sid + "&u=" + urllib.parse.quote(url, safe="")}, None
            last = b[:120]
        except Exception as e:
            last = str(e)[:120]
    return None, "百度取流失败：" + last


# ---------------- UC 网盘（pc-api.uc.cn，与夸克同构；播放需 UC Cookie） ----------------
UC_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) uc-cloud-drive/1.8.5 Chrome/100.0.4896.160 Electron/18.3.5.16-a1b2c3d Safari/537.36 Channel/pckk_other_ch"
UC_SESSIONS = {}
UC_SAVED = {}


def uc_req(path, obj=None, cookie=""):
    url = path if path.startswith("http") else "https://pc-api.uc.cn/1/clouddrive/" + path
    h = {"User-Agent": UC_UA, "Referer": "https://drive.uc.cn/", "Origin": "https://drive.uc.cn", "Accept": "application/json, text/plain, */*"}
    if cookie:
        h["Cookie"] = cookie
    data = None
    if obj is not None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        h["Content-Type"] = "application/json"
    try:
        with QUARK_DIRECT.open(urllib.request.Request(url, data=data, headers=h), timeout=25) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                return r.status, {"_raw": raw.decode("utf-8", "replace")[:300]}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"_raw": raw[:300]}
    except Exception as e:
        return 0, {"error": str(e)[:300]}


def uc_parse_share(url):
    m = re.search(r"drive\.uc\.cn/s/([A-Za-z0-9]+)", url or "")
    if not m:
        return "", ""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    pwd = (q.get("pwd") or q.get("password") or [""])[0]
    return m.group(1), pwd


def uc_share_token(pwd_id, passcode):
    st, j = uc_req("share/sharepage/token?pr=UCBrowser&fr=pc", {"pwd_id": pwd_id, "passcode": passcode or ""})
    if st == 200 and isinstance(j, dict) and (j.get("data") or {}).get("stoken"):
        return j["data"]["stoken"], None
    return None, (j.get("message") if isinstance(j, dict) else "") or ("HTTP %s" % st)


def uc_detail(pwd_id, stoken, pdir):
    q = urllib.parse.urlencode({"pr": "UCBrowser", "fr": "pc", "pwd_id": pwd_id, "stoken": stoken, "pdir_fid": pdir or "0",
                                "force": "0", "_page": "1", "_size": "100", "_fetch_banner": "1", "_fetch_share": "1",
                                "_fetch_total": "1", "_sort": "file_type:asc,file_name:asc"})
    st, j = uc_req("share/sharepage/detail?" + q)
    if st == 200 and isinstance(j, dict) and j.get("data"):
        return j["data"], None
    return None, (j.get("message") if isinstance(j, dict) else "") or ("HTTP %s" % st)


def uc_status(cookie):
    st, j = uc_req("member?pr=UCBrowser&fr=pc&fetch_subscribe=true&_ch=home", cookie=cookie)
    if st != 200 or not isinstance(j, dict) or not j.get("data"):
        return None
    d = j["data"] or {}
    mt = str(d.get("member_type") or "")
    up = mt.upper()
    mi = d.get("member_info") or {}
    return {"member_type": mt or "UNKNOWN", "is_vip": up not in ("", "NONE", "UNPAID", "NORMAL"),
            "is_svip": ("SVIP" in up) or ("SUPER" in up) or ("SVIP" in str(mi.get("member_type") or "").upper()),
            "nickname": d.get("nickname") or mi.get("nickname") or ""}


def uc_collect_share(link):
    pwd_id, pwd = uc_parse_share(link)
    if not pwd_id:
        return None, "无效的 UC 分享链接"
    stoken, err = uc_share_token(pwd_id, pwd)
    if not stoken:
        return None, err or "获取 UC 分享失败"
    videos = []
    iso_count = 0
    seen = set()

    def walk(pdir, level):
        nonlocal iso_count
        if level > 3 or len(videos) > 500 or pdir in seen:
            return
        seen.add(pdir)
        data, e = uc_detail(pwd_id, stoken, pdir)
        if not data:
            return
        for f in (data.get("list") or []):
            if f.get("dir"):
                walk(f.get("fid") or "0", level + 1)
            else:
                nm = f.get("file_name") or ""
                if re.search(r"\.(mp4|mkv|mov|m4v|avi|flv|ts|webm|wmv)$", nm, re.I):
                    videos.append({"fid": f.get("fid") or "", "token": f.get("share_fid_token") or "", "name": nm, "size": f.get("size") or 0})
                elif nm.lower().endswith(".iso"):
                    iso_count += 1

    walk("0", 0)
    return {"pwd_id": pwd_id, "stoken": stoken, "videos": videos, "iso": iso_count}, None


def uc_save(cookie, pwd_id, stoken, fid, fid_token):
    body = {"fid_list": [fid], "fid_token_list": [fid_token], "pwd_id": pwd_id, "stoken": stoken, "pdir_fid": "0"}
    st, j = uc_req("share/sharepage/save?pr=UCBrowser&fr=pc", body, cookie)
    if st != 200 or not isinstance(j, dict) or not (j.get("data") or {}).get("task_id"):
        msg = (j.get("message") if isinstance(j, dict) else "") or ("HTTP %s" % st)
        if isinstance(j, dict) and (j.get("code") == 32003 or "capacity" in str(msg).lower()):
            msg = "UC 网盘空间不足，请清理后重试（%s）" % msg
        return None, msg
    task = j["data"]["task_id"]
    for i in range(20):
        time.sleep(0.7)
        st2, j2 = uc_req("task?pr=UCBrowser&fr=pc&task_id=%s&retry_index=%d" % (task, i), cookie=cookie)
        d = (j2.get("data") or {}) if isinstance(j2, dict) else {}
        sa = (d.get("save_as") or {}).get("save_as_top_fids") or []
        if d.get("status") == 2 and sa:
            return sa[0], None
        msg = str(j2.get("message") or "") if isinstance(j2, dict) else ""
        if (isinstance(j2, dict) and j2.get("code") == 32003) or d.get("status") == 3 or "capacity limit" in msg.lower():
            return None, msg or "UC 转存任务失败"
    return None, "UC 转存超时"


def uc_transcode(cookie, fid):
    st, j = uc_req("file/v2/play?pr=UCBrowser&fr=pc", {"fid": fid, "resolutions": "normal,low,high,super,2k,4k", "supports": "fmp4,m3u8"}, cookie)
    levels = []
    best = None
    if st == 200 and isinstance(j, dict):
        for v in ((j.get("data") or {}).get("video_list") or []):
            vi = v.get("video_info") or {}
            item = {"resolution": v.get("resolution") or "", "right": v.get("right") or "",
                    "accessible": bool(v.get("accessable")), "url": (vi.get("url") or "") if v.get("accessable") else ""}
            levels.append(item)
            if item["accessible"] and item["url"]:
                if best is None or QUARK_LEVEL_ORDER.get(item["resolution"], 0) > QUARK_LEVEL_ORDER.get(best["resolution"], 0):
                    best = item
    return best, levels


def netdisk_build_flags(links):
    """网盘链接列表 → (线路名列表, 每线路剧集列表)。夸克线路展开分享目录，其余网盘先占位。"""
    flags = []
    eps_all = []
    counts = {}
    for link in links:
        kind = star2_netdisk_kind(link)
        base_name = NETDISK_NAMES.get(kind, "网盘")
        counts[kind] = counts.get(kind, 0) + 1
        fname = base_name if counts[kind] == 1 else (base_name + " " + str(counts[kind]))
        eps = []
        if kind == "quark":
            info, err = quark_collect_share(link)
            if info and info.get("videos"):
                for v in info["videos"]:
                    payload = {"pwd_id": info["pwd_id"], "stoken": info["stoken"], "fid": v["fid"], "token": v["token"], "name": v["name"]}
                    enc = urllib.parse.quote(json.dumps(payload, ensure_ascii=False), safe="")
                    ep_name = re.sub(r"\.(mp4|mkv|mov|m4v|avi|flv|ts|webm|wmv)$", "", v["name"], flags=re.I) or v["name"]
                    ep_name = ep_name.replace("$", " ").replace("#", " ")
                    eps.append({"name": ep_name, "url": "quarkauto:" + enc})
            else:
                if info and info.get("iso"):
                    msg = "该夸克分享仅含原盘 ISO（" + str(info["iso"]) + " 个），浏览器无法直接播放"
                    eps.append({"name": "夸克网盘（仅原盘ISO）", "url": "star2unsupported:" + urllib.parse.quote(msg, safe="")})
                else:
                    msg = "夸克分享目录为空或已失效：" + (err or "没有视频文件")
                    eps.append({"name": "夸克网盘（无法读取）", "url": "star2unsupported:" + urllib.parse.quote(msg, safe="")})
        elif kind == "baidu":
            info, err = baidu_collect_share(link)
            if info and info.get("videos"):
                for v in info["videos"]:
                    payload = {"surl": info["ctx"]["surl"], "pwd": info["ctx"]["pwd"], "fs_id": v["fs_id"], "name": v["name"], "path": v.get("path") or ""}
                    enc = urllib.parse.quote(json.dumps(payload, ensure_ascii=False), safe="")
                    ep_name = re.sub(r"\.(mp4|mkv|mov|m4v|avi|flv|ts|webm|wmv)$", "", v["name"], flags=re.I) or v["name"]
                    ep_name = ep_name.replace("$", " ").replace("#", " ")
                    eps.append({"name": ep_name, "url": "baiduauto:" + enc})
            else:
                msg = "百度网盘分享无法读取：" + (err or "没有视频文件")
                eps.append({"name": "百度网盘（无法读取）", "url": "star2unsupported:" + urllib.parse.quote(msg, safe="")})
        elif kind == "uc":
            info, err = uc_collect_share(link)
            if info and info.get("videos"):
                for v in info["videos"]:
                    payload = {"pwd_id": info["pwd_id"], "stoken": info["stoken"], "fid": v["fid"], "token": v["token"], "name": v["name"]}
                    enc = urllib.parse.quote(json.dumps(payload, ensure_ascii=False), safe="")
                    ep_name = re.sub(r"\.(mp4|mkv|mov|m4v|avi|flv|ts|webm|wmv)$", "", v["name"], flags=re.I) or v["name"]
                    ep_name = ep_name.replace("$", " ").replace("#", " ")
                    eps.append({"name": ep_name, "url": "ucauto:" + enc})
            else:
                if info and info.get("iso"):
                    msg = "该 UC 分享仅含原盘 ISO（" + str(info["iso"]) + " 个），浏览器无法直接播放"
                    eps.append({"name": "UC网盘（仅原盘ISO）", "url": "star2unsupported:" + urllib.parse.quote(msg, safe="")})
                else:
                    msg = "UC 分享无法读取：" + (err or "没有视频文件")
                    eps.append({"name": "UC网盘（无法读取）", "url": "star2unsupported:" + urllib.parse.quote(msg, safe="")})
        else:
            msg = base_name + "解析尚未适配，请选择夸克网盘线路"
            eps.append({"name": base_name + "（暂不支持）", "url": "star2unsupported:" + urllib.parse.quote(msg, safe="")})
        if eps:
            flags.append(fname)
            eps_all.append(eps)
    return flags, eps_all


def star2_detail(vid):
    parts = vid.split("#", 1)
    href = parts[0].strip()
    hint = parts[1].strip() if len(parts) > 1 else ""
    if not href.startswith("http") and not href.startswith("/"):
        href = "/" + href
    page = star2_get(href)
    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S)
    raw_title = star2_strip(h1.group(1)) if h1 else hint
    pt = star2_parse_title(raw_title)
    name = pt["a"] or hint or raw_title
    links = []
    for a in re.findall(r"<a\b[^>]*>", page, re.S):
        if "dlipp-dl-btn" not in a:
            continue
        hm = re.search(r'href="([^"]+)"', a)
        if hm:
            u = htmlmod.unescape(hm.group(1)).strip()
            if u and u not in links:
                links.append(u)
    if not links:
        for m in re.finditer(r'href="(https?://[^"]+)"', page):
            u = htmlmod.unescape(m.group(1)).strip()
            if star2_netdisk_kind(u) != "other" and u not in links:
                links.append(u)
    flags, eps_all = netdisk_build_flags(links)
    play_from = "$$$".join(flags)
    play_url = "$$$".join("#".join(e["name"] + "$" + e["url"] for e in eps) for eps in eps_all)
    pic = ""
    om = re.search(r'<meta[^>]*property="og:image"[^>]*content="([^"]+)"', page) or re.search(r'<meta[^>]*content="([^"]+)"[^>]*property="og:image"', page)
    if om:
        pic = htmlmod.unescape(om.group(1))
    return {"vod_id": vid, "vod_name": name, "vod_pic": pic, "vod_remarks": pt["c"], "vod_year": pt["d"], "vod_area": "",
            "vod_content": "Star2 网盘源 · 共 " + str(len(flags)) + " 条线路（夸克线路需在设置里填写 Cookie，点击后自动转存并播放）",
            "vod_play_from": play_from, "vod_play_url": play_url}


# ---------------- FourKZN（4K指南，WordPress/OneNav 主题） ----------------
def _pan_site_get(url, referer):
    h = {"User-Agent": STAR2_UA, "Referer": referer, "Accept": "text/html,application/xhtml+xml,*/*"}
    with _star2_open(url, h) as r:
        return r.read().decode("utf-8", "replace")


def _netdisk_links_from_html(page):
    links = []
    for m in re.finditer(r'href="([^"]+)"', page):
        u = htmlmod.unescape(m.group(1)).strip()
        if star2_netdisk_kind(u) != "other" and u not in links:
            links.append(u)
    return links


def fourk_parse_items(page):
    out = []
    for m in re.finditer(r"<article\b([^>]*)>(.*?)</article>", page, re.S):
        attrs, block = m.group(1), m.group(2)
        if "posts-item" not in attrs or "book-item" not in attrs:
            continue
        am = re.search(r'<a\b[^>]*class="[^"]*item-image[^"]*"[^>]*href="([^"]+)"', block) or re.search(r'<a\b[^>]*href="([^"]+)"', block)
        if not am:
            continue
        href = htmlmod.unescape(am.group(1)).strip()
        tm = re.search(r'<h3[^>]*class="[^"]*item-title[^"]*"[^>]*>(.*?)</h3>', block, re.S) or re.search(r'class="item-title[^"]*"[^>]*>(.*?)</', block, re.S)
        title = star2_strip(tm.group(1)) if tm else ""
        if not title:
            continue
        pic = ""
        im = re.search(r"<img\b[^>]*>", block)
        if im:
            pm = re.search(r'data-src="([^"]+)"', im.group(0)) or re.search(r'src="([^"]+)"', im.group(0))
            if pm:
                pic = htmlmod.unescape(pm.group(1))
        rm = re.search(r'<div[^>]*class="[^"]*text-muted[^"]*"[^>]*>(.*?)</div>', block, re.S)
        remark = star2_strip(rm.group(1)) if rm else ""
        out.append({"vod_id": href + "#" + title, "vod_name": title, "vod_pic": pic, "vod_remarks": remark, "vod_year": "", "vod_area": ""})
    return out


def fourk_home():
    return {"class": [{"type_id": "zuixin", "type_name": "最新"}, {"type_id": "top250", "type_name": "TOP250"},
                      {"type_id": "dianying", "type_name": "电影"}, {"type_id": "juji", "type_name": "剧集"}], "list": []}


def fourk_list(t, pg):
    try:
        p = max(1, int(pg))
    except Exception:
        p = 1
    if t not in ("zuixin", "top250", "dianying", "juji"):
        t = "zuixin"
    page = _pan_site_get("%s/books/%s/page/%d" % (FOURK_BASE, t, p), FOURK_BASE + "/")
    items = fourk_parse_items(page)
    return {"page": p, "pagecount": (p + 1) if len(items) >= 20 else p, "limit": len(items), "list": items}


def fourk_search(kw, pg):
    try:
        p = max(1, int(pg))
    except Exception:
        p = 1
    url = FOURK_BASE + "/?s=" + urllib.parse.quote(kw)
    if p > 1:
        url += "&page=%d" % p
    page = _pan_site_get(url, FOURK_BASE + "/")
    items = fourk_parse_items(page)
    return {"page": p, "pagecount": (p + 1) if len(items) >= 10 else p, "limit": len(items), "list": items}


def fourk_detail(vid):
    parts = vid.split("#", 1)
    href = parts[0].strip()
    hint = parts[1].strip() if len(parts) > 1 else ""
    url = href if href.startswith("http") else FOURK_BASE + (href if href.startswith("/") else "/" + href)
    page = _pan_site_get(url, FOURK_BASE + "/")
    h1 = re.search(r'<h1[^>]*class="[^"]*site-name[^"]*"[^>]*>(.*?)</h1>', page, re.S) or re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S)
    name = star2_strip(h1.group(1)) if h1 else hint
    pic = ""
    im = re.search(r'<img\b[^>]*class="[^"]*lazy[^"]*"[^>]*>', page, re.S) or re.search(r"<img\b[^>]*>", page, re.S)
    if im:
        pm = re.search(r'data-src="([^"]+)"', im.group(0)) or re.search(r'src="([^"]+)"', im.group(0))
        if pm:
            pic = htmlmod.unescape(pm.group(1))
    info = ""
    im2 = re.search(r'<div[^>]*class="[^"]*panel-body[^"]*"[^>]*>', page, re.S)
    if im2:
        info = star2_strip(page[im2.end():im2.end() + 1600])[:300]
    links = _netdisk_links_from_html(page)
    flags, eps_all = netdisk_build_flags(links)
    play_from = "$$$".join(flags)
    play_url = "$$$".join("#".join(e["name"] + "$" + e["url"] for e in eps) for eps in eps_all)
    return {"vod_id": vid, "vod_name": name, "vod_pic": pic, "vod_remarks": "", "vod_year": "", "vod_area": "",
            "vod_content": (info or ("FourKZN(4K指南) 网盘源 · 共 " + str(len(flags)) + " 条线路（夸克线路需在设置里填写 Cookie，点击后自动转存并播放）")),
            "vod_play_from": play_from, "vod_play_url": play_url}


# ---------------- 花卷（MacCMS mxtheme 主题） ----------------
def hj_parse_poster_items(page):
    out = []
    for m in re.finditer(r"<a\b([^>]*)>(.*?)</a>", page, re.S):
        attrs, inner = m.group(1), m.group(2)
        if "module-poster-item" not in attrs and "module-card-item-poster" not in attrs:
            continue
        hm = re.search(r'href="([^"]+)"', attrs)
        if not hm:
            continue
        href = htmlmod.unescape(hm.group(1)).strip()
        if "/vod/detail/" not in href:
            continue
        tm = re.search(r'title="([^"]+)"', attrs)
        title = htmlmod.unescape(tm.group(1)).strip() if tm else ""
        if not title:
            nm = re.search(r'<div[^>]*class="[^"]*module-poster-item-title[^"]*"[^>]*>(.*?)</div>', inner, re.S)
            title = star2_strip(nm.group(1)) if nm else ""
        if not title:
            continue
        pic = ""
        im = re.search(r"<img\b[^>]*>", inner)
        if im:
            pm = re.search(r'data-original="([^"]+)"', im.group(0)) or re.search(r'data-src="([^"]+)"', im.group(0)) or re.search(r'src="([^"]+)"', im.group(0))
            if pm:
                pic = htmlmod.unescape(pm.group(1))
        rm = re.search(r'<div[^>]*class="[^"]*module-item-note[^"]*"[^>]*>(.*?)</div>', inner, re.S)
        remark = star2_strip(rm.group(1)) if rm else ""
        out.append({"vod_id": href + "#" + title, "vod_name": title, "vod_pic": pic, "vod_remarks": remark, "vod_year": "", "vod_area": ""})
    return out


def hj_parse_search_items(page):
    out = []
    parts = re.split(r'<div[^>]*class="[^"]*module-card-item module-item[^"]*"[^>]*>', page)
    for block in parts[1:]:
        hm = re.search(r'href="([^"]*?/vod/detail/[^"]+)"', block)
        if not hm:
            continue
        href = htmlmod.unescape(hm.group(1)).strip()
        tm = re.search(r'<div[^>]*class="[^"]*module-card-item-title[^"]*"[^>]*>\s*<a[^>]*>(.*?)</a>', block, re.S)
        title = star2_strip(tm.group(1)) if tm else ""
        if not title:
            continue
        pic = ""
        im = re.search(r"<img\b[^>]*>", block)
        if im:
            pm = re.search(r'data-original="([^"]+)"', im.group(0)) or re.search(r'data-src="([^"]+)"', im.group(0)) or re.search(r'src="([^"]+)"', im.group(0))
            if pm:
                pic = htmlmod.unescape(pm.group(1))
        rm = re.search(r'<div[^>]*class="[^"]*module-item-note[^"]*"[^>]*>(.*?)</div>', block, re.S)
        remark = star2_strip(rm.group(1)) if rm else ""
        out.append({"vod_id": href + "#" + title, "vod_name": title, "vod_pic": pic, "vod_remarks": remark, "vod_year": "", "vod_area": ""})
    return out


def hj_home():
    page = _pan_site_get(HJ_BASE + "/", HJ_BASE + "/")
    classes = []
    seen = set()
    for m in re.finditer(r"<a\b([^>]*)>(.*?)</a>", page, re.S):
        attrs, inner = m.group(1), m.group(2)
        hm = re.search(r'href="([^"]+)"', attrs)
        if not hm:
            continue
        href = hm.group(1)
        if "/label/" in href:
            continue
        gm = re.search(r"/vod/(?:type|show)/id/(\w+)\.html", href) or re.search(r"/vodtype/(\w+)\.html", href)
        if not gm:
            continue
        gid = gm.group(1)
        if gid in seen:
            continue
        tm = re.search(r'title="([^"]+)"', attrs)
        name = htmlmod.unescape(tm.group(1)).strip() if tm else star2_strip(inner)
        if name:
            seen.add(gid)
            classes.append({"type_id": gid, "type_name": name})
    if not classes:
        for gid, nm in [("22", "花卷高帧"), ("1", "花卷电影"), ("2", "花卷剧集"), ("3", "花卷动漫"), ("23", "花卷AI短剧"), ("21", "花卷综艺"), ("24", "4K原盘")]:
            classes.append({"type_id": gid, "type_name": nm})
    return {"class": classes, "list": []}


def hj_list(t, pg):
    try:
        p = max(1, int(pg))
    except Exception:
        p = 1
    if p == 1:
        url = HJ_BASE + "/index.php/vod/show/id/%s.html" % t
    else:
        url = HJ_BASE + "/index.php/vod/show/id/%s/page/%d.html" % (t, p)
    page = _pan_site_get(url, HJ_BASE + "/")
    items = hj_parse_poster_items(page)
    pc = p
    for m in re.finditer(r"/page/(\d+)\.html", page):
        try:
            pc = max(pc, int(m.group(1)))
        except Exception:
            pass
    if not items:
        pc = p
    return {"page": p, "pagecount": min(max(pc, p), 500), "limit": len(items), "list": items}


def hj_search(kw, pg):
    try:
        p = max(1, int(pg))
    except Exception:
        p = 1
    if p <= 1:
        url = HJ_BASE + "/index.php/vod/search.html?wd=" + urllib.parse.quote(kw)
    else:
        url = HJ_BASE + "/index.php/vod/search/page/%d/wd/%s.html" % (p, urllib.parse.quote(kw))
    page = _pan_site_get(url, HJ_BASE + "/")
    items = hj_parse_search_items(page)
    return {"page": p, "pagecount": (p + 1) if len(items) >= 10 else p, "limit": len(items), "list": items}


def hj_detail(vid):
    parts = vid.split("#", 1)
    href = parts[0].strip()
    hint = parts[1].strip() if len(parts) > 1 else ""
    url = href if href.startswith("http") else HJ_BASE + (href if href.startswith("/") else "/" + href)
    page = _pan_site_get(url, HJ_BASE + "/")
    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S)
    name = star2_strip(h1.group(1)) if h1 else hint
    pic = ""
    pm = re.search(r'<div[^>]*class="[^"]*module-info-poster[^"]*"[^>]*>(.*?)</div>', page, re.S)
    if pm:
        im = re.search(r"<img\b[^>]*>", pm.group(1))
        if im:
            am = re.search(r'data-original="([^"]+)"', im.group(0)) or re.search(r'data-src="([^"]+)"', im.group(0)) or re.search(r'src="([^"]+)"', im.group(0))
            if am:
                pic = htmlmod.unescape(am.group(1))
    links = []
    for m in re.finditer(r'data-clipboard-text="([^"]+)"', page):
        u = htmlmod.unescape(m.group(1)).strip()
        if star2_netdisk_kind(u) != "other" and u not in links:
            links.append(u)
    for m in re.finditer(r'href="([^"]+)"', page):
        u = htmlmod.unescape(m.group(1)).strip()
        if star2_netdisk_kind(u) != "other" and u not in links:
            links.append(u)
    intro = ""
    im2 = re.search(r'<div[^>]*class="[^"]*module-info-introduction-content[^"]*"[^>]*>(.*?)</div>', page, re.S)
    if im2:
        intro = star2_strip(im2.group(1)).replace("[收起部分]", "").strip()
    flags, eps_all = netdisk_build_flags(links)
    play_from = "$$$".join(flags)
    play_url = "$$$".join("#".join(e["name"] + "$" + e["url"] for e in eps) for eps in eps_all)
    return {"vod_id": vid, "vod_name": name, "vod_pic": pic, "vod_remarks": "", "vod_year": "", "vod_area": "",
            "vod_content": intro[:300] or ("花卷网盘源 · 共 " + str(len(flags)) + " 条线路（夸克线路需在设置里填写 Cookie，点击后自动转存并播放）"),
            "vod_play_from": play_from, "vod_play_url": play_url}


# ---------------- Wogg / kongbai 系 MacCMS 网盘站（歌、多多、蜡笔、虎斑） ----------------
MACCMS_SITES = {
    "ge": ["https://woog.nxog.eu.org", "https://ogkk.nxog.eu.org", "https://woog.430520.xyz"],
    "duoduo": ["https://yydsys.de5.net", "https://tv.214521.xyz", "https://tv.yydsys.cc"],
    "labi": ["http://tvpanpan.site", "http://www.tvpanpan.site"],
    "huban": ["http://38.76.197.172:16969"],
    "muou": ["https://123.666291.xyz"],
}
MACCMS_NAMES = {"ge": "歌网盘", "duoduo": "多多网盘", "labi": "蜡笔网盘", "huban": "虎斑网盘", "muou": "木偶网盘"}


def maccms_fetch(sid, path):
    bases = MACCMS_SITES.get(sid) or []
    if not bases:
        raise Exception("未知网盘站点")
    last = None
    for base in bases:
        url = base.rstrip("/") + path
        try:
            h = {"User-Agent": STAR2_UA, "Referer": base.rstrip("/") + "/", "Accept": "text/html,application/xhtml+xml,*/*"}
            with _star2_open(url, h) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
    raise last or Exception("站点不可达")


def maccms_home(sid):
    page = maccms_fetch(sid, "/")
    classes = []
    seen = set()
    for m in re.finditer(r"<a\b([^>]*)>(.*?)</a>", page, re.S):
        attrs, inner = m.group(1), m.group(2)
        hm = re.search(r'href="([^"]+)"', attrs)
        if not hm:
            continue
        href = hm.group(1)
        gm = re.search(r"/vod/(?:type|show)/id/(\w+)\.html", href) or re.search(r"/vodtype/(\w+)\.html", href)
        if not gm:
            continue
        gid = gm.group(1)
        if gid in seen:
            continue
        tm = re.search(r'title="([^"]+)"', attrs)
        name = htmlmod.unescape(tm.group(1)).strip() if tm else star2_strip(inner).replace("\xa0", " ").strip()
        if name:
            seen.add(gid)
            classes.append({"type_id": gid, "type_name": name})
    if not classes:
        for gid, nm in [("1", "电影"), ("2", "剧集"), ("3", "动漫"), ("4", "综艺")]:
            classes.append({"type_id": gid, "type_name": nm})
    return {"class": classes, "list": []}


def maccms_parse_list(page):
    out = []
    seen = set()
    for m in re.finditer(r'<a\b[^>]*href="(/index\.php/vod/detail/id/(\d+)\.html)"[^>]*title="([^"]+)"', page):
        href, fid, title = m.group(1), m.group(2), htmlmod.unescape(m.group(3)).strip()
        if href in seen or not title:
            continue
        seen.add(href)
        out.append({"vod_id": href + "#" + title, "vod_name": title, "vod_pic": "", "vod_remarks": "", "vod_year": "", "vod_area": ""})
        if len(out) >= 120:
            break
    return out


def maccms_parse_search(page):
    out = []
    seen = set()
    parts = re.split(r'<div[^>]*class="[^"]*module-search-item[^"]*"[^>]*>', page)
    for block in parts[1:]:
        hm = re.search(r'<h3[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*title="([^"]+)"', block, re.S) or re.search(r'<a[^>]*href="(/index\.php/vod/detail/id/\d+\.html)"[^>]*title="([^"]+)"', block, re.S)
        if not hm:
            continue
        href = htmlmod.unescape(hm.group(1)).strip()
        title = htmlmod.unescape(hm.group(2)).strip()
        if not title or href in seen:
            continue
        seen.add(href)
        rm = re.search(r'<a[^>]*class="[^"]*video-serial[^"]*"[^>]*>(.*?)</a>', block, re.S)
        remark = star2_strip(rm.group(1)) if rm else ""
        pic = ""
        im = re.search(r"<img\b[^>]*>", block)
        if im:
            pm = re.search(r'data-src="([^"]+)"', im.group(0)) or re.search(r'data-original="([^"]+)"', im.group(0)) or re.search(r'src="([^"]+)"', im.group(0))
            if pm:
                pic = htmlmod.unescape(pm.group(1))
        out.append({"vod_id": href + "#" + title, "vod_name": title, "vod_pic": pic, "vod_remarks": remark, "vod_year": "", "vod_area": ""})
    if not out:
        out = maccms_parse_list(page)
    return out


def maccms_list(sid, t, pg):
    try:
        p = max(1, int(pg))
    except Exception:
        p = 1
    t = str(t or "1")
    paths = ["/index.php/vod/type/id/%s.html" % t, "/index.php/vod/show/id/%s.html" % t]
    if p > 1:
        paths = ["/index.php/vod/type/id/%s/page/%d.html" % (t, p), "/index.php/vod/show/id/%s/page/%d.html" % (t, p)]
    page = None
    for path in paths:
        try:
            page = maccms_fetch(sid, path)
            if page and len(page) > 300:
                break
        except Exception:
            page = None
    if not page:
        return {"page": p, "pagecount": p, "limit": 0, "list": []}
    items = maccms_parse_list(page)
    return {"page": p, "pagecount": p, "limit": len(items), "list": items}


def maccms_search(sid, kw, pg):
    try:
        p = max(1, int(pg))
    except Exception:
        p = 1
    if p <= 1:
        path = "/index.php/vod/search.html?wd=" + urllib.parse.quote(kw)
    else:
        path = "/index.php/vod/search/page/%d/wd/%s.html" % (p, urllib.parse.quote(kw))
    page = maccms_fetch(sid, path)
    items = maccms_parse_search(page)
    return {"page": p, "pagecount": (p + 1) if len(items) >= 10 else p, "limit": len(items), "list": items}


def maccms_detail(sid, vid):
    parts = vid.split("#", 1)
    href = parts[0].strip()
    hint = parts[1].strip() if len(parts) > 1 else ""
    path = href if href.startswith("/") or href.startswith("http") else "/" + href
    page = maccms_fetch(sid, path)
    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S)
    name = star2_strip(h1.group(1)) if h1 else hint
    pic = ""
    pm = re.search(r'<div[^>]*class="[^"]*(?:module-item-pic|video-cover|module-info-poster)[^"]*"[^>]*>(.*?)</div>', page, re.S)
    if pm:
        im = re.search(r"<img\b[^>]*>", pm.group(1))
        if im:
            am = re.search(r'data-src="([^"]+)"', im.group(0)) or re.search(r'data-original="([^"]+)"', im.group(0)) or re.search(r'src="([^"]+)"', im.group(0))
            if am:
                pic = htmlmod.unescape(am.group(1))
    links = []
    for m in re.finditer(r'data-(?:clipboard-text|url|link|copy)="([^"]+)"', page):
        u = htmlmod.unescape(m.group(1)).strip()
        if star2_netdisk_kind(u) != "other" and u not in links:
            links.append(u)
    for m in re.finditer(r'href="([^"]+)"', page):
        u = htmlmod.unescape(m.group(1)).strip()
        if star2_netdisk_kind(u) != "other" and u not in links:
            links.append(u)
    flags, eps_all = netdisk_build_flags(links)
    play_from = "$$$".join(flags)
    play_url = "$$$".join("#".join(e["name"] + "$" + e["url"] for e in eps) for eps in eps_all)
    return {"vod_id": vid, "vod_name": name, "vod_pic": pic, "vod_remarks": "", "vod_year": "", "vod_area": "",
            "vod_content": MACCMS_NAMES.get(sid, "网盘") + " · 共 " + str(len(flags)) + " 条线路（夸克/UC 线路需在设置里填 Cookie，百度公开分享免 Cookie）",
            "vod_play_from": play_from, "vod_play_url": play_url}


class Handler(BaseHTTPRequestHandler):
    server_version = "YSCWeb/1.0"

    # ---------- 日志精简 ----------
    def log_message(self, fmt, *args):
        try:
            sys.stdout.write("  %s\n" % (fmt % args))
        except Exception:
            pass

    # ---------- 通用响应 ----------
    def _send(self, code, body=b"", content_type="text/plain; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Cache-Control", "no-store")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    # ---------- 静态文件 ----------
    def _serve_file(self, path):
        if path == "/" or path == "":
            path = "/index.html"
        rel = urllib.parse.unquote(path.lstrip("/"))
        full = os.path.normpath(os.path.join(ROOT, rel))
        if not full.startswith(ROOT):
            self._send(403, b"forbidden")
            return
        if not os.path.isfile(full):
            self._send(404, ("404 %s" % rel).encode("utf-8"))
            return
        ext = os.path.splitext(full)[1].lower()
        ctype = MIME.get(ext, "application/octet-stream")
        with open(full, "rb") as f:
            body = f.read()
        self._send(200, body, ctype)

    # ---------- 代理 ----------
    def _serve_proxy(self, query):
        qs = urllib.parse.parse_qs(query or "")
        target = (qs.get("url") or [""])[0]
        if not target:
            self._send(400, b'{"error":"missing url"}', "application/json; charset=utf-8")
            return
        if not target.lower().startswith(("http://", "https://")):
            target = "https://" + target

        target = to_ascii_url(target)

        try:
            raw, ctype = fetch_upstream(target)
        except urllib.error.HTTPError as e:
            body = json.dumps({"error": "upstream %s" % e.code}, ensure_ascii=False).encode("utf-8")
            self._send(502, body, "application/json; charset=utf-8")
            return
        except Exception as e:
            body = json.dumps({"error": str(e)[:400]}, ensure_ascii=False).encode("utf-8")
            self._send(502, body, "application/json; charset=utf-8")
            return

        body = decode_body(raw, ctype)

        # 很多影视站把 JSON 配置伪装成图片（Content-Type: image/jpeg / image/x-ms-bmp）
        # 这里按实际内容纠正类型，避免前端/浏览器误判
        if looks_like_json(body):
            out_type = "application/json; charset=utf-8"
        elif "json" in ctype or "xml" in ctype or "text" in ctype:
            out_type = ctype
            if "charset" not in out_type.lower():
                out_type += "; charset=utf-8"
        else:
            out_type = "text/plain; charset=utf-8"

        self._send(200, body, out_type)

    # ---------- 热播影视（AppRJ） ----------
    def _serve_apprj_api(self, query):
        qs = urllib.parse.parse_qs(query or "")
        path = (qs.get("path") or [""])[0]
        if path not in APPRJ_PATHS:
            self._send(400, b'{"error":"unsupported apprj path"}', "application/json; charset=utf-8")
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
            raw = apprj_request(APPRJ_BASE + path, data=data, headers=headers)
            json.loads(raw.decode("utf-8", "replace"))  # 确认上游返回 JSON
            self._send(200, raw, "application/json; charset=utf-8")
        except Exception as e:
            body = json.dumps({"error": str(e)[:400]}, ensure_ascii=False).encode("utf-8")
            self._send(502, body, "application/json; charset=utf-8")

    def _serve_apprj_resolve(self, query):
        qs = urllib.parse.parse_qs(query or "")
        u = (qs.get("u") or [""])[0]
        if not u:
            self._send(400, b'{"error":"missing u"}', "application/json; charset=utf-8")
            return
        try:
            parsed = json.loads((qs.get("p") or ["[]"])[0])
            bases = parsed if isinstance(parsed, list) else [parsed]
        except Exception:
            bases = []
        if not bases and u.lower().startswith(("http://", "https://")):
            body = json.dumps({"url": u, "ua": ""}, ensure_ascii=False).encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8")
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
                raw = apprj_request(full, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"}, timeout=20)
                j = json.loads(raw.decode("utf-8", "replace"))
                if isinstance(j, dict) and isinstance(j.get("url"), str) and j["url"].lower().startswith(("http://", "https://")):
                    body = json.dumps({"url": j["url"], "ua": j.get("UA") or ""}, ensure_ascii=False).encode("utf-8")
                    self._send(200, body, "application/json; charset=utf-8")
                    return
            except Exception:
                continue
        self._send(502, b'{"error":"apprj resolve failed"}', "application/json; charset=utf-8")

    # ---------- 夸克网盘 ----------
    def _qjson(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _serve_quark_status(self, query):
        cookie = (self.headers.get("X-Quark-Cookie") or "").strip()
        if not cookie:
            qs = urllib.parse.parse_qs(query or "")
            cookie = (qs.get("cookie") or [""])[0].strip()
        if not cookie:
            self._qjson(400, {"ok": False, "error": "缺少 Cookie"})
            return
        acc = quark_account(cookie)
        mem = quark_member(cookie)
        if not acc.get("ok") and not mem:
            self._qjson(401, {"ok": False, "error": "Cookie 无效或已过期"})
            return
        sid = uuid.uuid4().hex[:16]
        QUARK_SESSIONS[sid] = cookie
        self._qjson(200, {
            "ok": True, "sid": sid, "nickname": acc.get("nickname") or "",
            "member_type": (mem or {}).get("member_type") or "UNKNOWN",
            "is_vip": bool((mem or {}).get("is_vip")),
            "is_svip": bool((mem or {}).get("is_svip")),
        })

    def _serve_quark_list(self, query):
        qs = urllib.parse.parse_qs(query or "")
        sid = (qs.get("sid") or [""])[0]
        cookie = QUARK_SESSIONS.get(sid) or (self.headers.get("X-Quark-Cookie") or "").strip()
        if not cookie:
            self._qjson(401, {"ok": False, "error": "未登录夸克，请先在设置里填 Cookie"})
            return
        url = (qs.get("url") or [""])[0]
        pwd = (qs.get("pwd") or [""])[0]
        pdir = (qs.get("pdir") or ["0"])[0]
        stoken = (qs.get("stoken") or [""])[0]
        pwd_id, pwd2 = quark_parse_share(url, pwd)
        if not pwd_id:
            self._qjson(400, {"ok": False, "error": "不是有效的夸克分享链接（pan.quark.cn/s/...）"})
            return
        if not stoken:
            stoken, err = quark_share_token(cookie, pwd_id, pwd2)
            if not stoken:
                self._qjson(400, {"ok": False, "error": "获取分享失败: %s" % err})
                return
        data, err = quark_detail(cookie, pwd_id, stoken, pdir)
        if data is None:
            self._qjson(400, {"ok": False, "error": "读取目录失败: %s" % err})
            return
        files = []
        for f in (data.get("list") or []):
            files.append({
                "fid": f.get("fid") or "",
                "name": f.get("file_name") or "",
                "size": f.get("size") or 0,
                "dir": bool(f.get("dir")),
                "file_type": f.get("file_type"),
                "token": f.get("share_fid_token") or "",
            })
        title = ((data.get("share") or {}).get("title")) or ""
        self._qjson(200, {"ok": True, "pwd_id": pwd_id, "stoken": stoken, "pdir": pdir, "title": title, "list": files})

    def _serve_quark_play(self, query):
        qs = urllib.parse.parse_qs(query or "")
        sid = (qs.get("sid") or [""])[0]
        cookie = QUARK_SESSIONS.get(sid) or (self.headers.get("X-Quark-Cookie") or "").strip()
        if not cookie:
            self._qjson(401, {"ok": False, "error": "未登录夸克"})
            return
        fid = (qs.get("fid") or [""])[0]
        fid_token = (qs.get("token") or [""])[0]
        pwd_id = (qs.get("pwd_id") or [""])[0]
        stoken = (qs.get("stoken") or [""])[0]
        saved_fid = (qs.get("saved_fid") or [""])[0]
        mode = (qs.get("mode") or ["auto"])[0]
        cache_key = (pwd_id, fid)
        if not saved_fid and cache_key in QUARK_SAVED:
            saved_fid = QUARK_SAVED[cache_key]
        if not saved_fid:
            if not (fid and fid_token and pwd_id and stoken):
                self._qjson(400, {"ok": False, "error": "缺少分享文件参数"})
                return
            # 先查重：自己网盘「来自：分享」已有同名同大小文件就直接复用，避免重复转存占空间
            try:
                info = quark_find_share_file(cookie, pwd_id, stoken, fid)
                if info:
                    existing = quark_find_own_file(cookie, info["name"], info["size"])
                    if existing:
                        saved_fid = existing
            except Exception:
                saved_fid = ""
            if not saved_fid:
                saved_fid, err = quark_save(cookie, pwd_id, stoken, fid, fid_token)
                if not saved_fid:
                    self._qjson(400, {"ok": False, "error": "转存失败: %s" % err})
                    return
            QUARK_SAVED[cache_key] = saved_fid
        elif cache_key[0] and cache_key[1]:
            QUARK_SAVED[cache_key] = saved_fid
        out = {"ok": True, "saved_fid": saved_fid, "member_type": "", "is_vip": False, "is_svip": False}
        mem = quark_member(cookie) or {}
        out.update({"member_type": mem.get("member_type") or "", "is_vip": bool(mem.get("is_vip")), "is_svip": bool(mem.get("is_svip"))})
        if mode in ("auto", "transcode"):
            best, levels = quark_transcode(cookie, saved_fid)
            out["transcode"] = {"best": best, "levels": levels}
        if mode in ("auto", "original"):
            orig, err = quark_original(cookie, saved_fid)
            out["original"] = orig
            if not orig:
                out["original_error"] = err
        self._qjson(200, out)

    def _serve_quark_proxy(self, query):
        qs = urllib.parse.parse_qs(query or "")
        sid = (qs.get("sid") or [""])[0]
        target = (qs.get("u") or [""])[0]
        cookie = QUARK_SESSIONS.get(sid)
        if not cookie:
            self._send(403, b'{"error":"no quark session"}', "application/json; charset=utf-8")
            return
        if not target.lower().startswith("https://"):
            self._send(400, b'{"error":"bad url"}', "application/json; charset=utf-8")
            return
        host = (urllib.parse.urlsplit(target).hostname or "").lower()
        if not (host == "quark.cn" or host.endswith(".quark.cn")):
            self._send(403, b'{"error":"host not allowed"}', "application/json; charset=utf-8")
            return
        headers = {"User-Agent": QUARK_UA_PC, "Referer": "https://pan.quark.cn/", "Cookie": cookie,
                   "Accept": "*/*", "Accept-Encoding": "identity"}
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng
        try:
            resp = QUARK_DIRECT.open(urllib.request.Request(target, headers=headers), timeout=30)
        except urllib.error.HTTPError as e:
            body = e.read()[:400]
            self._send(e.code, body, "text/plain; charset=utf-8")
            return
        except Exception as e:
            self._send(502, ("proxy err " + str(e)[:200]).encode("utf-8"), "text/plain; charset=utf-8")
            return
        try:
            status = resp.status
            ctype = resp.headers.get("Content-Type", "application/octet-stream")
            path_l = (urllib.parse.urlsplit(target).path or "").lower()
            if "mpegurl" in ctype.lower() or path_l.endswith(".m3u8"):
                text = resp.read().decode("utf-8", "replace")
                out = []
                for line in text.splitlines():
                    s = line.strip()
                    if s and not s.startswith("#"):
                        absu = urllib.parse.urljoin(target, s)
                        out.append("/quark/proxy?sid=%s&u=%s" % (sid, urllib.parse.quote(absu, safe="")))
                    else:
                        if s.startswith("#") and 'URI="' in s:
                            def _repl(m):
                                absu = urllib.parse.urljoin(target, m.group(1))
                                return 'URI="/quark/proxy?sid=%s&u=%s"' % (sid, urllib.parse.quote(absu, safe=""))
                            s = re.sub(r'URI="([^"]+)"', _repl, s)
                        out.append(s)
                self._send(200, "\n".join(out).encode("utf-8"), "application/vnd.apple.mpegurl; charset=utf-8")
                return
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            clen = resp.headers.get("Content-Length")
            if clen:
                self.send_header("Content-Length", clen)
            cr = resp.headers.get("Content-Range")
            if cr:
                self.send_header("Content-Range", cr)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
        finally:
            try:
                resp.close()
            except Exception:
                pass

    # ---------- Star2 网盘站点 ----------
    def _serve_star2_home(self):
        try:
            self._qjson(200, star2_home())
        except Exception as e:
            self._qjson(502, {"error": str(e)[:200]})

    def _serve_star2_list(self, query):
        qs = urllib.parse.parse_qs(query or "")
        t = (qs.get("t") or ["0"])[0]
        pg = (qs.get("pg") or ["1"])[0]
        try:
            self._qjson(200, star2_list(t, pg))
        except Exception as e:
            self._qjson(502, {"error": str(e)[:200]})

    def _serve_star2_search(self, query):
        qs = urllib.parse.parse_qs(query or "")
        kw = (qs.get("wd") or [""])[0].strip()
        if not kw:
            self._qjson(200, {"page": 1, "pagecount": 1, "list": []})
            return
        try:
            res = star2_search(kw)
            self._qjson(200, res)
        except Exception as e:
            self._qjson(502, {"error": str(e)[:200]})

    def _serve_star2_detail(self, query):
        qs = urllib.parse.parse_qs(query or "")
        ids = (qs.get("ids") or [""])[0]
        try:
            self._qjson(200, {"list": [star2_detail(ids)]})
        except Exception as e:
            self._qjson(502, {"error": str(e)[:200]})

    # ---------- FourKZN / 花卷 ----------
    def _serve_fourk_home(self):
        try:
            self._qjson(200, fourk_home())
        except Exception as e:
            self._qjson(502, {"error": str(e)[:200]})

    def _serve_fourk_list(self, query):
        qs = urllib.parse.parse_qs(query or "")
        try:
            self._qjson(200, fourk_list((qs.get("t") or ["zuixin"])[0], (qs.get("pg") or ["1"])[0]))
        except Exception as e:
            self._qjson(502, {"error": str(e)[:200]})

    def _serve_fourk_search(self, query):
        qs = urllib.parse.parse_qs(query or "")
        kw = (qs.get("wd") or [""])[0].strip()
        if not kw:
            self._qjson(200, {"page": 1, "pagecount": 1, "list": []})
            return
        try:
            self._qjson(200, fourk_search(kw, (qs.get("pg") or ["1"])[0]))
        except Exception as e:
            self._qjson(502, {"error": str(e)[:200]})

    def _serve_fourk_detail(self, query):
        qs = urllib.parse.parse_qs(query or "")
        ids = (qs.get("ids") or [""])[0]
        try:
            self._qjson(200, {"list": [fourk_detail(ids)]})
        except Exception as e:
            self._qjson(502, {"error": str(e)[:200]})

    def _serve_hj_home(self):
        try:
            self._qjson(200, hj_home())
        except Exception as e:
            self._qjson(502, {"error": str(e)[:200]})

    def _serve_hj_list(self, query):
        qs = urllib.parse.parse_qs(query or "")
        try:
            self._qjson(200, hj_list((qs.get("t") or ["1"])[0], (qs.get("pg") or ["1"])[0]))
        except Exception as e:
            self._qjson(502, {"error": str(e)[:200]})

    def _serve_hj_search(self, query):
        qs = urllib.parse.parse_qs(query or "")
        kw = (qs.get("wd") or [""])[0].strip()
        if not kw:
            self._qjson(200, {"page": 1, "pagecount": 1, "list": []})
            return
        try:
            self._qjson(200, hj_search(kw, (qs.get("pg") or ["1"])[0]))
        except Exception as e:
            self._qjson(502, {"error": str(e)[:200]})

    def _serve_hj_detail(self, query):
        qs = urllib.parse.parse_qs(query or "")
        ids = (qs.get("ids") or [""])[0]
        try:
            self._qjson(200, {"list": [hj_detail(ids)]})
        except Exception as e:
            self._qjson(502, {"error": str(e)[:200]})

    # ---------- 百度网盘 ----------
    def _serve_baidu_play(self, query):
        qs = urllib.parse.parse_qs(query or "")
        payload = {"surl": (qs.get("surl") or [""])[0], "pwd": (qs.get("pwd") or [""])[0],
                   "fs_id": (qs.get("fs_id") or [""])[0]}
        try:
            res, err = baidu_play(payload)
            if not res:
                self._qjson(400, {"ok": False, "error": err or "百度取流失败"})
                return
            res["ok"] = True
            self._qjson(200, res)
        except Exception as e:
            self._qjson(502, {"ok": False, "error": str(e)[:200]})

    def _serve_baidu_proxy(self, query):
        qs = urllib.parse.parse_qs(query or "")
        sid = (qs.get("sid") or [""])[0]
        target = (qs.get("u") or [""])[0]
        ctx = BAIDU_SESSIONS.get(sid)
        if not ctx:
            self._send(403, b'{"error":"no baidu session"}', "application/json; charset=utf-8")
            return
        if not target.lower().startswith("https://"):
            self._send(400, b'{"error":"bad url"}', "application/json; charset=utf-8")
            return
        host = (urllib.parse.urlsplit(target).hostname or "").lower()
        if not (host == "pan.baidu.com" or host == "baidupcs.com" or host.endswith(".baidupcs.com") or host.endswith(".baidupcs.com.cn")):
            self._send(403, b'{"error":"host not allowed"}', "application/json; charset=utf-8")
            return
        headers = {"User-Agent": BAIDU_UA, "Referer": "https://pan.baidu.com/", "Accept": "*/*", "Accept-Encoding": "identity"}
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng
        try:
            resp = ctx["opener"].open(urllib.request.Request(target, headers=headers), timeout=30)
        except urllib.error.HTTPError as e:
            body = e.read()[:400]
            self._send(e.code, body, "text/plain; charset=utf-8")
            return
        except Exception as e:
            self._send(502, ("baidu proxy err " + str(e)[:200]).encode("utf-8"), "text/plain; charset=utf-8")
            return
        try:
            status = resp.status
            ctype = resp.headers.get("Content-Type", "application/octet-stream")
            path_l = (urllib.parse.urlsplit(target).path or "").lower()
            if "mpegurl" in ctype.lower() or path_l.endswith(".m3u8") or path_l.endswith("/share/streaming"):
                text = resp.read().decode("utf-8", "replace")
                if not text.lstrip().startswith("#EXTM3U"):
                    self._send(502, text[:300].encode("utf-8"), "text/plain; charset=utf-8")
                    return
                out = []
                for line in text.splitlines():
                    s = line.strip()
                    if s and not s.startswith("#"):
                        absu = urllib.parse.urljoin(target, s)
                        out.append("/baidu/proxy?sid=%s&u=%s" % (sid, urllib.parse.quote(absu, safe="")))
                    else:
                        if s.startswith("#") and 'URI="' in s:
                            def _repl(m):
                                absu = urllib.parse.urljoin(target, m.group(1))
                                return 'URI="/baidu/proxy?sid=%s&u=%s"' % (sid, urllib.parse.quote(absu, safe=""))
                            s = re.sub(r'URI="([^"]+)"', _repl, s)
                        out.append(s)
                self._send(200, "\n".join(out).encode("utf-8"), "application/vnd.apple.mpegurl; charset=utf-8")
                return
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            clen = resp.headers.get("Content-Length")
            if clen:
                self.send_header("Content-Length", clen)
            cr = resp.headers.get("Content-Range")
            if cr:
                self.send_header("Content-Range", cr)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
        finally:
            try:
                resp.close()
            except Exception:
                pass

    # ---------- UC 网盘 ----------
    def _serve_uc_status(self, query):
        cookie = (self.headers.get("X-UC-Cookie") or "").strip()
        if not cookie:
            qs = urllib.parse.parse_qs(query or "")
            cookie = (qs.get("cookie") or [""])[0].strip()
        if not cookie:
            self._qjson(400, {"ok": False, "error": "缺少 UC Cookie"})
            return
        mem = uc_status(cookie)
        if not mem:
            self._qjson(401, {"ok": False, "error": "UC Cookie 无效或已过期"})
            return
        sid = uuid.uuid4().hex[:16]
        UC_SESSIONS[sid] = cookie
        self._qjson(200, {"ok": True, "sid": sid, "nickname": mem.get("nickname") or "UC用户",
                          "member_type": mem.get("member_type") or "UNKNOWN",
                          "is_vip": bool(mem.get("is_vip")), "is_svip": bool(mem.get("is_svip"))})

    def _serve_uc_play(self, query):
        qs = urllib.parse.parse_qs(query or "")
        sid = (qs.get("sid") or [""])[0]
        cookie = UC_SESSIONS.get(sid) or (self.headers.get("X-UC-Cookie") or "").strip()
        if not cookie:
            self._qjson(401, {"ok": False, "error": "请先在设置里填写并检测 UC Cookie"})
            return
        fid = (qs.get("fid") or [""])[0]
        fid_token = (qs.get("token") or [""])[0]
        pwd_id = (qs.get("pwd_id") or [""])[0]
        stoken = (qs.get("stoken") or [""])[0]
        saved_fid = (qs.get("saved_fid") or [""])[0]
        key = (pwd_id, fid)
        if not saved_fid and key in UC_SAVED:
            saved_fid = UC_SAVED[key]
        if not saved_fid:
            if not (fid and fid_token and pwd_id and stoken):
                self._qjson(400, {"ok": False, "error": "缺少 UC 分享文件参数"})
                return
            saved_fid, err = uc_save(cookie, pwd_id, stoken, fid, fid_token)
            if not saved_fid:
                self._qjson(400, {"ok": False, "error": "转存失败: %s" % err})
                return
            UC_SAVED[key] = saved_fid
        best, levels = uc_transcode(cookie, saved_fid)
        self._qjson(200, {"ok": True, "saved_fid": saved_fid, "transcode": {"best": best, "levels": levels}})

    def _serve_uc_proxy(self, query):
        qs = urllib.parse.parse_qs(query or "")
        sid = (qs.get("sid") or [""])[0]
        target = (qs.get("u") or [""])[0]
        cookie = UC_SESSIONS.get(sid)
        if not cookie:
            self._send(403, b'{"error":"no uc session"}', "application/json; charset=utf-8")
            return
        if not target.lower().startswith("https://"):
            self._send(400, b'{"error":"bad url"}', "application/json; charset=utf-8")
            return
        host = (urllib.parse.urlsplit(target).hostname or "").lower()
        if not (host == "uc.cn" or host.endswith(".uc.cn")):
            self._send(403, b'{"error":"host not allowed"}', "application/json; charset=utf-8")
            return
        headers = {"User-Agent": UC_UA, "Referer": "https://drive.uc.cn/", "Cookie": cookie, "Accept": "*/*", "Accept-Encoding": "identity"}
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng
        try:
            resp = QUARK_DIRECT.open(urllib.request.Request(target, headers=headers), timeout=30)
        except urllib.error.HTTPError as e:
            self._send(e.code, e.read()[:400], "text/plain; charset=utf-8")
            return
        except Exception as e:
            self._send(502, ("uc proxy err " + str(e)[:200]).encode("utf-8"), "text/plain; charset=utf-8")
            return
        try:
            status = resp.status
            ctype = resp.headers.get("Content-Type", "application/octet-stream")
            path_l = (urllib.parse.urlsplit(target).path or "").lower()
            if "mpegurl" in ctype.lower() or path_l.endswith(".m3u8"):
                text = resp.read().decode("utf-8", "replace")
                out = []
                for line in text.splitlines():
                    s = line.strip()
                    if s and not s.startswith("#"):
                        absu = urllib.parse.urljoin(target, s)
                        out.append("/uc/proxy?sid=%s&u=%s" % (sid, urllib.parse.quote(absu, safe="")))
                    else:
                        if s.startswith("#") and 'URI="' in s:
                            def _repl(m):
                                absu = urllib.parse.urljoin(target, m.group(1))
                                return 'URI="/uc/proxy?sid=%s&u=%s"' % (sid, urllib.parse.quote(absu, safe=""))
                            s = re.sub(r'URI="([^"]+)"', _repl, s)
                        out.append(s)
                self._send(200, "\n".join(out).encode("utf-8"), "application/vnd.apple.mpegurl; charset=utf-8")
                return
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            clen = resp.headers.get("Content-Length")
            if clen:
                self.send_header("Content-Length", clen)
            cr = resp.headers.get("Content-Range")
            if cr:
                self.send_header("Content-Range", cr)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
        finally:
            try:
                resp.close()
            except Exception:
                pass

    # ---------- Wogg / kongbai 系通用 MacCMS 网盘站点 ----------
    def _serve_maccms(self, sid, action, query):
        if sid not in MACCMS_SITES:
            self._qjson(404, {"error": "unknown netdisk site"})
            return
        qs = urllib.parse.parse_qs(query or "")
        try:
            if action == "home":
                res = maccms_home(sid)
            elif action == "list":
                res = maccms_list(sid, (qs.get("t") or ["1"])[0], (qs.get("pg") or ["1"])[0])
            elif action == "search":
                kw = (qs.get("wd") or [""])[0].strip()
                res = maccms_search(sid, kw, (qs.get("pg") or ["1"])[0]) if kw else {"page": 1, "pagecount": 1, "list": []}
            elif action == "detail":
                ids = (qs.get("ids") or [""])[0]
                res = {"list": [maccms_detail(sid, ids)]}
            else:
                self._qjson(404, {"error": "unknown action"})
                return
            self._qjson(200, res)
        except Exception as e:
            self._qjson(502, {"error": str(e)[:200]})

    # ---------- 通用播放代理 /stream（M3U8 重写 + 分片/Range 代理） ----------
    def _serve_stream(self, query):
        qs = urllib.parse.parse_qs(query or "")
        target = (qs.get("url") or [""])[0].strip()
        if not target or not target.lower().startswith(("http://", "https://")):
            self._send(400, b'{"error":"missing or bad url"}', "application/json; charset=utf-8")
            return
        host = (urllib.parse.urlsplit(target).hostname or "").lower()
        headers = {"User-Agent": QUARK_UA_PC, "Accept": "*/*", "Accept-Encoding": "identity"}
        if host:
            headers["Referer"] = "https://" + host + "/"
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng
        attempts = [QUARK_DIRECT]
        if PROXY_OPENER is not None:
            attempts.append(PROXY_OPENER)
        resp = None
        last_err = None
        for op in attempts:
            try:
                resp = op.open(urllib.request.Request(target, headers=headers), timeout=25)
                break
            except urllib.error.HTTPError as e:
                try:
                    body = e.read()[:300]
                except Exception:
                    body = b""
                self._send(e.code, body, "text/plain; charset=utf-8")
                return
            except Exception as e:
                last_err = e
        if resp is None:
            self._send(502, ("stream fetch failed: " + str(last_err)[:200]).encode("utf-8"), "text/plain; charset=utf-8")
            return
        try:
            status = resp.status
            ctype = resp.headers.get("Content-Type", "application/octet-stream")
            path_l = (urllib.parse.urlsplit(target).path or "").lower()
            if "mpegurl" in ctype.lower() or path_l.endswith(".m3u8") or ".m3u8" in path_l:
                text = resp.read().decode("utf-8", "replace")
                if not text.lstrip().startswith("#EXTM3U"):
                    self._send(502, text[:300].encode("utf-8", "replace"), "text/plain; charset=utf-8")
                    return
                out = []
                for line in text.splitlines():
                    s = line.strip()
                    if s and not s.startswith("#"):
                        absu = urllib.parse.urljoin(target, s)
                        out.append("/stream?url=" + urllib.parse.quote(absu, safe=""))
                    else:
                        if s.startswith("#") and 'URI="' in s:
                            def _repl(m):
                                absu = urllib.parse.urljoin(target, m.group(1))
                                return 'URI="/stream?url=' + urllib.parse.quote(absu, safe="") + '"'
                            s = re.sub(r'URI="([^"]+)"', _repl, s)
                        out.append(s)
                self._send(200, "\n".join(out).encode("utf-8"), "application/vnd.apple.mpegurl; charset=utf-8")
                return
            # 图片伪装 TS：部分采集源把 MPEG-TS 分片做成 index0.jpeg（JPEG 头 + TS 数据）
            # 检测到 TS 同步字节串就剥掉图片头，按 video/mp2t 返回
            if "image/" in ctype.lower() or path_l.endswith((".jpeg", ".jpg", ".png", ".webp")):
                raw = resp.read()
                off = None
                for i in range(0, min(len(raw), 2048)):
                    if raw[i] == 0x47 and i + 188 * 3 + 1 < len(raw) and raw[i + 188] == 0x47 and raw[i + 376] == 0x47 and raw[i + 564] == 0x47:
                        off = i
                        break
                if off is not None:
                    self._send(200, raw[off:], "video/mp2t")
                else:
                    self._send(200, raw, ctype)
                return
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            clen = resp.headers.get("Content-Length")
            if clen:
                self.send_header("Content-Length", clen)
            cr = resp.headers.get("Content-Range")
            if cr:
                self.send_header("Content-Range", cr)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
        finally:
            try:
                resp.close()
            except Exception:
                pass

    # ---------- 路由 ----------
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/proxy":
            self._serve_proxy(parsed.query)
        elif parsed.path == "/stream":
            self._serve_stream(parsed.query)
        elif parsed.path == "/apprj/api":
            self._serve_apprj_api(parsed.query)
        elif parsed.path == "/apprj/resolve":
            self._serve_apprj_resolve(parsed.query)
        elif parsed.path == "/quark/status":
            self._serve_quark_status(parsed.query)
        elif parsed.path == "/quark/list":
            self._serve_quark_list(parsed.query)
        elif parsed.path == "/quark/play":
            self._serve_quark_play(parsed.query)
        elif parsed.path == "/quark/proxy":
            self._serve_quark_proxy(parsed.query)
        elif parsed.path == "/star2/home":
            self._serve_star2_home()
        elif parsed.path == "/star2/list":
            self._serve_star2_list(parsed.query)
        elif parsed.path == "/star2/search":
            self._serve_star2_search(parsed.query)
        elif parsed.path == "/star2/detail":
            self._serve_star2_detail(parsed.query)
        elif parsed.path == "/fourkzn/home":
            self._serve_fourk_home()
        elif parsed.path == "/fourkzn/list":
            self._serve_fourk_list(parsed.query)
        elif parsed.path == "/fourkzn/search":
            self._serve_fourk_search(parsed.query)
        elif parsed.path == "/fourkzn/detail":
            self._serve_fourk_detail(parsed.query)
        elif parsed.path == "/huajuan/home":
            self._serve_hj_home()
        elif parsed.path == "/huajuan/list":
            self._serve_hj_list(parsed.query)
        elif parsed.path == "/huajuan/search":
            self._serve_hj_search(parsed.query)
        elif parsed.path == "/huajuan/detail":
            self._serve_hj_detail(parsed.query)
        elif parsed.path == "/baidu/play":
            self._serve_baidu_play(parsed.query)
        elif parsed.path == "/baidu/proxy":
            self._serve_baidu_proxy(parsed.query)
        elif parsed.path == "/uc/status":
            self._serve_uc_status(parsed.query)
        elif parsed.path == "/uc/play":
            self._serve_uc_play(parsed.query)
        elif parsed.path == "/uc/proxy":
            self._serve_uc_proxy(parsed.query)
        elif parsed.path.startswith("/maccms/"):
            seg = parsed.path.strip("/").split("/")
            if len(seg) == 3:
                self._serve_maccms(seg[1], seg[2], parsed.query)
            else:
                self._qjson(404, {"error": "bad maccms path"})
        elif parsed.path == "/ping":
            info = json.dumps({
                "ok": True,
                "proxy": SYSTEM_PROXY or "direct",
            }, ensure_ascii=False).encode("utf-8")
            self._send(200, info, "application/json; charset=utf-8")
        else:
            self._serve_file(parsed.path)

    def do_HEAD(self):
        self.do_GET()

    def do_OPTIONS(self):
        self._send(204, b"", "text/plain; charset=utf-8")


def lan_ips():
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.append(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:
        host = socket.gethostname()
        for info in socket.getaddrinfo(host, None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except Exception:
        pass
    return [ip for ip in ips if not ip.startswith("169.254.")]


class WebServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
    allow_reuse_address = True


def main():
    port = DEFAULT_PORT
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            pass

    srv = WebServer(("0.0.0.0", port), Handler)
    ips = lan_ips() or ["127.0.0.1"]

    print("")
    print("  ┌──────────────────────────────────────────────┐")
    print("  │        影视仓 网页版 · 本地服务已启动         │")
    print("  └──────────────────────────────────────────────┘")
    print("")
    print("  手机和电脑连同一个 WiFi，然后在手机浏览器打开：")
    print("")
    for ip in ips:
        print("      http://%s:%d" % (ip, port))
    print("")
    print("  本机自测：  http://127.0.0.1:%d" % port)
    print("  代理自检：  http://127.0.0.1:%d/ping" % port)
    print("")
    if SYSTEM_PROXY:
        print("  上游代理：  %s（已自动识别，走不通会自动退回直连）" % SYSTEM_PROXY)
    else:
        print("  上游代理：  直连（没检测到系统代理）")
    print("")
    print("  提示：Safari 里点「分享 → 添加到主屏幕」，就像个 App 了。")
    print("  停止服务：Ctrl + C")
    print("")

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  已停止。")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
