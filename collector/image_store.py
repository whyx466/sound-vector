# -*- coding: utf-8 -*-
"""通用图片抓取 + 微信云存储上传。

给资讯配图 / 歌手头像共用。路径前缀分开：
  articles/<uuid>.jpg   → articles.image
  artists/<uuid>.jpg    → artists.avatar

微信云存储 fileID 可以直接放进小程序 <image src>，不用配 downloadFile 域名。
上传沿用 collect_shows.py 验证过的三步：uploadfile 签名 → COS multipart → file_id。
"""
import json
import os
import re
import ssl
import struct
import time
import urllib.parse
import urllib.request
import uuid

import tcb_sink

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
_CTX = ssl._create_unverified_context()
_MAX = 8 * 1024 * 1024


def log(msg):
    print("[img] %s" % msg, flush=True)


def fetch_bytes(url, timeout=35, tries=2):
    if not url or not url.startswith("http"):
        return b""
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                "Referer": urllib.parse.urlsplit(url).scheme + "://" + urllib.parse.urlsplit(url).netloc + "/",
            })
            with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
                return r.read(_MAX)
        except Exception:
            if i + 1 < tries:
                time.sleep(0.6)
    return b""


def image_size(data):
    """不依赖 Pillow，读文件头拿宽高；读不出来返回 (0, 0)。"""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", data[16:24])
            return w, h
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            kind = data[12:16]
            if kind == b"VP8X":
                w = int.from_bytes(data[24:27], "little") + 1
                h = int.from_bytes(data[27:30], "little") + 1
                return w, h
            if kind == b"VP8 ":
                w, h = struct.unpack("<HH", data[26:30])
                return w & 0x3FFF, h & 0x3FFF
        if data[:2] == b"\xff\xd8":
            i = 2
            while i < min(len(data), 131072) - 9:
                if data[i] != 0xFF:
                    i += 1
                    continue
                mark = data[i + 1]
                if mark in (0xD8, 0xD9) or 0xD0 <= mark <= 0xD7:
                    i += 2
                    continue
                seglen = struct.unpack(">H", data[i + 2:i + 4])[0]
                if mark in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h, w = struct.unpack(">HH", data[i + 5:i + 9])
                    return w, h
                i += 2 + seglen
    except Exception:
        pass
    return 0, 0


def image_ext(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".jpg"


def upload_image(url, prefix, cache=None, force=False, min_bytes=900,
                 min_w=0, min_h=0, tk=None):
    """下载 → 云存储 → fileID；不符合尺寸/格式直接返回空串。cache 是 {url: fileID}。"""
    cache = cache if cache is not None else {}
    if not url:
        return ""
    if not force and url in cache:
        return cache[url]
    data = fetch_bytes(url)
    if len(data) < min_bytes:
        return ""
    w, h = image_size(data)
    if (w and w < min_w) or (h and h < min_h):
        return ""
    ext = image_ext(data)
    path = "%s/%s%s" % (prefix, uuid.uuid4().hex[:16], ext)
    mime = {".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg"}[ext]
    try:
        sign = None
        for attempt in range(2):
            # 并发场景下外面传的 tk 只在第一次用；重试必须自己重取，
            # 否则一堆线程拿同一个失效 token 集体 40001（2026-11-28 海报踩过）。
            _tk = tk if (attempt == 0 and tk) else tcb_sink.token(force=True)
            body = json.dumps({"env": tcb_sink.ENV, "path": path}).encode()
            req = urllib.request.Request(
                "https://api.weixin.qq.com/tcb/uploadfile?access_token=" + urllib.parse.quote(_tk),
                data=body, headers={"Content-Type": "application/json"})
            sign = json.loads(urllib.request.urlopen(req, timeout=30, context=_CTX).read().decode())
            if str(sign.get("errcode")) == "0":
                break
            if sign.get("errcode") not in (40001, 42001, -1):
                break
            time.sleep(0.8)
        if not sign or str(sign.get("errcode")) != "0":
            log("上传签名失败 %s" % str(sign)[:110])
            return ""
        boundary = "----sv" + uuid.uuid4().hex
        fields = {"key": path, "Signature": sign["authorization"],
                  "x-cos-security-token": sign["token"],
                  "x-cos-meta-fileid": sign["cos_file_id"]}
        parts = []
        for k, v in fields.items():
            parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                          % (boundary, k, v)).encode())
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n"
                      "Content-Type: %s\r\n\r\n" % (boundary, os.path.basename(path), mime)).encode())
        parts.append(data)
        parts.append(("\r\n--%s--\r\n" % boundary).encode())
        payload = b"".join(parts)
        req2 = urllib.request.Request(sign["url"], data=payload, method="POST", headers={
            "Content-Type": "multipart/form-data; boundary=" + boundary,
            "Content-Length": str(len(payload))})
        urllib.request.urlopen(req2, timeout=90, context=_CTX).read()
        cache[url] = sign["file_id"]
        return sign["file_id"]
    except Exception as e:
        log("上传失败 %s" % str(e)[:110])
        return ""


# ---------------------------------------------------------------- 页面取图

_BAD_NAME = re.compile(r"(logo|icon|sprite|placeholder|default[-_]?image|avatar|blank|loading)", re.I)


def pick_image(page):
    """从文章页拿最像正文头图的那张。og:image / twitter:image / JSON-LD，双向属性顺序都认。"""
    cands = []
    pats = [
        r'<meta[^>]+property=["\']og:image(?::url)?["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image(?::url)?["\']',
        r'<meta[^>]+name=["\']twitter:image(?::src)?["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']twitter:image(?::src)?["\']',
        r'["\'](?:image|thumbnailUrl|contentUrl)["\']\s*:\s*["\'](https?://[^"\']+\.(?:jpg|jpeg|png|webp)[^"\']*)["\']',
    ]
    for pat in pats:
        for m in re.findall(pat, page or "", re.I):
            u = m.strip().replace("&amp;", "&")
            if u.startswith("http") and u not in cands:
                cands.append(u)
    for u in cands:
        if _BAD_NAME.search(urllib.parse.urlsplit(u).path):
            continue
        return u
    return cands[0] if cands else ""


def fetch_page(url, timeout=25):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                   "Accept-Language": "en-US,en;q=0.9,zh;q=0.8"})
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            raw = r.read(900000)
        return raw.decode("utf-8", "ignore")
    except Exception:
        return ""
