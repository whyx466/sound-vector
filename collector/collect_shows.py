#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""演出票务采集：澳门售票网（macauticket.com）与台湾 OPENTIX。
重点覆盖大湾区港澳台 + 东南亚，抓演出时间、场馆、票价、**海报**。

海报处理（2026-12-07 云存储欠费冻结后）：下载原图 → 自托管 https 直链；
配 SV_IMG_DIR + SV_IMG_BASE 落盘服务器，没配则用品牌兜底封面，绝不再产 cloud:// 死链。
旧云存储上传仅 SV_ALLOW_CLOUD_UPLOAD=1 时保留。

用法：
  python collect_shows.py --dry-run          # 只看，不写库不传图
  python collect_shows.py --no-poster        # 写库但不传海报
  python collect_shows.py --limit-detail 10  # 只对前 N 条抓详情（快速验证）
  python collect_shows.py                    # 全量
"""

import argparse
import html
import json
import os
import re
import ssl
import sys
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
import urllib.parse
import urllib.request
import uuid
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import tcb_sink  # noqa: E402
try:
    import image_store as IMG  # noqa: E402
except Exception:  # 老包可能没带 image_store，降级为只写空串，不产死链
    IMG = None

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

POSTER_CACHE = os.path.join(HERE, "out", ".poster_cache.json")
STORE = os.path.join(HERE, "out", "shows_store.json")

MACAU_BASE = "https://www.macauticket.com"
MACAU_LIST = MACAU_BASE + "/"
OPENTIX_BASE = "https://www.opentix.life"

# 只收音乐类：其余（戲劇/舞蹈/體育/旅遊/電影）不进音乐资讯站
MUSIC_TYPES = {"音樂", "音乐"}
MUSIC_KW = ("演唱會", "演唱会", "音樂會", "音乐会", "音樂節", "音乐节", "電音節", "电音节",
            "巡演", "巡迴", "巡回", "樂季", "乐季", "live", "LIVE", "Live", "concert", "Concert",
            "音樂祭", "音乐祭", "演奏", "交響", "交响", "中樂", "中乐", "管弦", "音樂劇", "音乐剧")
# 明确不是音乐演出的词（套票、酒店、航展之类混在音樂类型里）
EXCLUDE_KW = ("酒店", "入住", "套票", "航展", "自助餐", "餐飲", "餐饮", "門票 +", "门票 +")


def log(msg):
    print("[shows] " + str(msg), flush=True)


def fetch(url, timeout=30, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
                "Referer": MACAU_BASE + "/" if "macauticket" in url else OPENTIX_BASE + "/",
            })
            with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
                return r.read()
        except Exception as e:
            last = e
            if i < tries - 1:
                time.sleep(1.2 * (i + 1))
    log("抓取失败 %s：%s" % (url[:90], str(last)[:100]))
    return None


def fetch_text(url, **kw):
    b = fetch(url, **kw)
    return b.decode("utf-8", "replace") if b else None


def next_data(html):
    """取 Next.js 的 __NEXT_DATA__ JSON。"""
    if not html:
        return None
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


# ---------------------------------------------------------------- 日期与状态

def norm_date(raw):
    """从五花八门的 ShowDate 里取首个日期，返回 (YYYY-MM-DD 或 '', 展示用原文)。

    澳门实际格式：
      2027/02/10-11 20:00
      2026/12/11-13 09:00-17:00
      2026/12/12-13,19-20 19:00
      04/12/2026 - 21/03/2027   (DD/MM/YYYY)
      2026/12/24,25,26,27,31 | 2027/01/01,02,03,09,10
      -   /  --
    """
    t = (raw or "").lstrip("-").strip()
    if not t:
        return "", ""
    # 优先 YYYY/MM/DD 或 YYYY-MM-DD
    m = re.search(r"(20\d{2})[/-](\d{1,2})[/-](\d{1,2})", t)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return "%04d-%02d-%02d" % (y, mo, d), t
    # 退回 DD/MM/YYYY
    m = re.search(r"(\d{1,2})/(\d{1,2})/(20\d{2})", t)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return "%04d-%02d-%02d" % (y, mo, d), t
    return "", t


def infer_status(sale_begin, sale_end, now=None):
    """按售票窗口推断状态 —— 列表接口的 WEBStatusStr 全是「售罄」，不可信。"""
    now = now or datetime.now()
    fmt = "%Y-%m-%d %H:%M:%S"

    def parse(s):
        s = (s or "").strip()
        if not s:
            return None
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            return None

    b, e = parse(sale_begin), parse(sale_end)
    if e and now > e:
        return "已结束"
    if b and now < b:
        return "待开售"
    if b or e:
        return "售票中"
    return "待核实"


def pick_category(title, pro_type):
    t = title or ""
    if any(k in t for k in ("音樂節", "音乐节", "電音節", "电音节", "音樂祭", "音乐祭", "美食節", "美食节")):
        return "festival"
    if "演唱會" in t or "演唱会" in t or "巡迴" in t or "巡演" in t or "巡回" in t or "FANMEETING" in t.upper():
        return "concert"
    if pro_type and pro_type in MUSIC_TYPES:
        return "classical"
    return "concert"


def is_music(title, pro_type):
    t = title or ""
    if any(k in t for k in EXCLUDE_KW):
        return False
    if pro_type and pro_type in MUSIC_TYPES:
        return True
    return any(k in t for k in MUSIC_KW)


def clean_venue(raw):
    v = re.sub(r"\s+", " ", (raw or "")).strip()
    return v[:80]


def infer_region(venue, title="", default="中国澳门"):
    """澳门售票网也卖珠海/香港的场子，地区要按场馆落，不能一律算澳门。"""
    blob = (venue or "") + " " + (title or "")
    if any(k in blob for k in ("珠海", "橫琴", "横琴", "廣州", "广州", "深圳", "東莞", "东莞", "中山", "佛山")):
        city = next((k for k in ("珠海", "橫琴", "横琴", "廣州", "广州", "深圳", "東莞", "东莞", "中山", "佛山")
                     if k in blob), "")
        return "中国大陆", city
    if "香港" in blob:
        return "中国香港", "香港"
    if "澳門" in blob or "澳门" in blob:
        return "中国澳门", "澳门"
    return default, "澳门" if default == "中国澳门" else ""


def guess_artist(title):
    """从标题里取艺人。澳门标题常见「主办方：2027 XX巡回演唱会」或「XX 2026【专辑】巡演 澳门站」。"""
    t = (title or "").strip()
    # 去掉主办方前缀（金沙/银河/威尼斯人/伦敦人…：）
    t = re.sub(r"^[^：:]{2,24}[：:]", lambda m: "" if any(
        k in m.group(0) for k in ("榮譽呈獻", "荣誉呈献", "呈獻", "呈献", "主辦", "主办",
                                  "榮譽", "荣誉", "誠意", "诚意", "獨家", "独家")) else m.group(0), t)
    t = re.sub(r"^(20\d{2})\s*", "", t)          # 前导年份
    t = re.sub(r"^(澳門|澳门|金沙|銀河|银河|新濠|美高梅|永利|百老匯|百老汇)", "", t).strip()
    # 优先取《「【 之前的主体
    m = re.match(r"^(.{2,24}?)\s*[《「【]", t)
    if m:
        name = re.sub(r"\s*20\d{2}\s*$", "", m.group(1)).strip()
        if 2 <= len(name) <= 24:
            return name
    # 再取「演唱会/巡迴/巡演」之前
    m = re.match(r"^(.{2,24}?)\s*(?:世界)?(?:巡迴|巡回|巡演|演唱會|演唱会)", t)
    if m:
        name = re.sub(r"\s*20\d{2}\s*$", "", m.group(1)).strip()
        if 2 <= len(name) <= 24:
            return name
    return ""


# ---------------------------------------------------------------- 海报

def fill_posters(rows, cache, workers=12, tk=None):
    """并发下载+上传海报。海外 CDN 单张要十几秒，串行 130 条要 40 分钟，并发压到几分钟。"""
    jobs = [(r, r.get("poster_url") or "") for r in rows if (r.get("poster_url") and not r.get("poster"))]
    if not jobs:
        return rows
    if tk is None:
        try:
            tk = tcb_sink.token()
        except Exception:
            pass
    log("海报并发处理 %d 张（%d 线程）" % (len(jobs), workers))

    def work(item):
        r, url = item
        return r, upload_poster(url, cache, tk=tk)

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for r, fid in ex.map(work, jobs):
            done += 1
            if fid:
                r["poster"] = fid
                # poster_thumb 若还是旧 cloud:// 死链，必须同步成同一张 https，
                # 否则列表缩略图仍坏（14:30 实测 283 条就是这么漏的）
                if not r.get("poster_thumb") or str(r["poster_thumb"]).startswith("cloud://"):
                    r["poster_thumb"] = fid
            if done % 20 == 0:
                log("  ...海报 %d/%d" % (done, len(jobs)))
    log("海报完成 %d 张" % sum(1 for r in rows if r.get("poster")))
    return rows


def load_poster_cache():
    try:
        with open(POSTER_CACHE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_poster_cache(c):
    os.makedirs(os.path.dirname(POSTER_CACHE), exist_ok=True)
    try:
        with open(POSTER_CACHE, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False)
    except Exception as e:
        log("海报缓存写入失败：%s" % str(e)[:80])


def upload_poster(url, cache, force=False, tk=None):
    """下载海报 → 传微信云存储 → 返回 cloud fileID；失败返回空串。

    tk：并发时由主线程取好一次传进来，避免十几个线程同时刷新 access_token
    把彼此的 token 顶掉（表现为 errcode 40001）。
    """
    if not url:
        return ""
    if not force and url in cache:
        cached = cache[url]
        if str(cached).startswith("cloud://"):
            cache.pop(url, None)  # 旧缓存里的死链不能复用
        else:
            return cached
    local_dir = os.environ.get("SV_IMG_DIR", "").strip()
    base_url = os.environ.get("SV_IMG_BASE", "").strip()
    allow_cloud = os.environ.get("SV_ALLOW_CLOUD_UPLOAD", "").strip().lower() in ("1", "true", "yes")
    if not (local_dir and base_url) and not allow_cloud:
        # 没配自托管目录时绝不传微信云存储：用品牌兜底封面，保证是可用 https
        return (IMG.FALLBACK_IMAGE if IMG else "")
    data = fetch(url, timeout=40, tries=2)
    if not data or len(data) < 500:
        log("海报下载失败：%s" % url[:80])
        return ""
    ext = ".webp" if data[:4] == b"RIFF" else (".png" if data[:8].startswith(b"\x89PNG") else ".jpg")
    if local_dir and base_url:
        try:
            os.makedirs(local_dir, exist_ok=True)
            fname = uuid.uuid4().hex[:16] + ext
            with open(os.path.join(local_dir, fname), "wb") as f:
                f.write(data)
            https_url = base_url.rstrip("/") + "/" + fname
            cache[url] = https_url
            log("海报自托管 %d KB → %s" % (len(data) // 1024, fname))
            return https_url
        except Exception as e:
            log("海报自托管落盘失败：%s" % str(e)[:100])
            return (IMG.FALLBACK_IMAGE if IMG else "")
    path = "shows/%s%s" % (uuid.uuid4().hex[:16], ext)
    try:
        sign = None
        # access_token 会被别的进程刷新顶掉，遇到 40001/42001 强制换一次再试。
        # 注意：并发时外面传进来的 tk 只用于第一次尝试，重试必须自己重取，
        # 否则十几张图会一起拿着同一个失效 token 反复失败（2026-11-28 130 张里坏了 30 张）。
        for attempt in range(2):
            _tk = tk if (attempt == 0 and tk) else tcb_sink.token(force=True)
            body = json.dumps({"env": tcb_sink.ENV, "path": path}).encode()
            req = urllib.request.Request(
                "https://api.weixin.qq.com/tcb/uploadfile?access_token=" + urllib.parse.quote(_tk),
                data=body, headers={"Content-Type": "application/json"})
            sign = json.loads(urllib.request.urlopen(req, timeout=30).read().decode())
            if str(sign.get("errcode")) == "0":
                break
            if sign.get("errcode") not in (40001, 42001, -1):
                break
            time.sleep(0.8)
        if not sign or str(sign.get("errcode")) != "0":
            log("上传签名失败：%s" % str(sign)[:150])
            return ""

        boundary = "----sv" + uuid.uuid4().hex
        mime = {"webp": "image/webp", "png": "image/png", "jpg": "image/jpeg"}[ext[1:]]
        fields = {"key": path, "Signature": sign["authorization"],
                  "x-cos-security-token": sign["token"], "x-cos-meta-fileid": sign["cos_file_id"]}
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
        urllib.request.urlopen(req2, timeout=90).read()
        fid = sign["file_id"]
        cache[url] = fid
        log("海报已上传 %d KB → %s" % (len(data) // 1024, fid.split("/")[-1]))
        return fid
    except Exception as e:
        log("海报上传失败：%s" % str(e)[:120])
        return ""


# ---------------------------------------------------------------- 澳门售票网

def macau_list():
    html = fetch_text(MACAU_LIST)
    d = next_data(html)
    if not d:
        log("澳门：列表页无 __NEXT_DATA__")
        return []
    rows = (d.get("props", {}).get("pageProps", {}) or {}).get("showListData") or []
    log("澳门：列表 %d 条" % len(rows))
    return rows


def macau_detail(code):
    html = fetch_text("%s/programme/%s" % (MACAU_BASE, code))
    d = next_data(html)
    if not d:
        return {}
    pro = (d.get("props", {}).get("pageProps", {}) or {}).get("proList") or {}
    venue = ""
    pl = pro.get("ProListData") or []
    if pl and isinstance(pl, list):
        venue = clean_venue(pl[0].get("VenueName"))
    if not venue:
        vn = re.findall(r'"VenueName"\s*:\s*"([^"]{2,60})"', html or "")
        venue = clean_venue(vn[0]) if vn else ""
    return {
        "sale_begin": pro.get("SaleBegin") or "",
        "sale_end": pro.get("SaleEnd") or "",
        "venue": venue,
        "price": (pro.get("PriceDesc") or "").strip(),
        "poster": pro.get("PictureP") or "",
        "poster_s": pro.get("PictureS") or "",
        "show_date": pro.get("ShowDate") or "",
        "show_time": pro.get("ShowTime") or "",
    }


def collect_macau(limit_detail=0, with_poster=True, cache=None, skip_keys=None):
    rows = macau_list()
    cache = cache if cache is not None else {}
    out, skipped = [], 0
    picked = [r for r in rows if is_music(r.get("ProName1"), r.get("ProType"))]
    log("澳门：音乐类 %d / %d" % (len(picked), len(rows)))
    if limit_detail:
        picked = picked[:limit_detail]
    for i, r in enumerate(picked, 1):
        code = (r.get("ProCode") or "").strip()
        if not code:
            continue
        title = (r.get("ProName1") or "").strip()
        if skip_keys is not None and ("ext:macau:" + code) in skip_keys:
            continue
        det = macau_detail(code)
        show_raw = det.get("show_date") or r.get("ShowDate") or ""
        show_start, show_text = norm_date(show_raw)
        status = infer_status(det.get("sale_begin"), det.get("sale_end"))
        if status == "已结束":
            skipped += 1
            continue
        price = det.get("price") or (r.get("Price") or "")
        if price and not price.startswith("$") and "详" not in price and "詳" not in price:
            price = price
        price_range = price.strip()
        if price_range in ("詳見下表", "详见下表", "-", ""):
            price_range = "以平台为准"
        elif not price_range.startswith("MOP") and price_range.startswith("$"):
            price_range = "MOP " + price_range
        url = "%s/programme/%s" % (MACAU_BASE, code)
        poster_url = det.get("poster") or r.get("PictureP") or ""
        thumb_url = det.get("poster_s") or r.get("PictureS") or poster_url
        poster = ""
        poster_thumb = ""
        # 海报统一在末尾并发处理（见 fill_posters）：串行一张要十几秒，130 条根本跑不完
        out.append({
            "title": title[:200],
            "artist": guess_artist(title),
            "artist_ids": "",
            "category": pick_category(title, r.get("ProType")),
            "region": infer_region(det.get("venue"), title)[0],
            "city": infer_region(det.get("venue"), title)[1],
            "venue": det.get("venue") or "",
            "show_date": show_start or show_text,
            "show_date_note": show_text if (show_start and show_text and show_text != show_start) else "",
            "show_start": show_start,
            "show_time": (det.get("show_time") or "").strip(),
            "price_range": price_range,
            "ticket_url": url,
            "ticket_platform": "澳门售票网",
            "sale_status": status,
            "source_url": url,
            "poster": poster,
            "poster_thumb": poster_thumb,
            "poster_url": poster_url,
            "external_id": "macau:" + code,
        })
        log("  %d/%d %s | %s | %s%s" % (i, len(picked), status, show_start or show_raw,
                                        "有海报 " if poster else "", title[:34]))
        time.sleep(0.35)
    if with_poster:
        fill_posters(out, cache)
    log("澳门：可入库 %d 条（跳过已结束 %d）" % (len(out), skipped))
    return out


# ---------------------------------------------------------------- OPENTIX（台湾）

def collect_opentix(limit_detail=20, with_poster=True, cache=None):
    """OPENTIX 列表页 SSR 里带 programs（title/startDateTime），
    但海报与场馆要进详情页，所以按开演时间最近的前 N 条抓。"""
    cache = cache if cache is not None else {}
    html = fetch_text(OPENTIX_BASE + "/program")
    if not html:
        log("OPENTIX：列表页抓取失败")
        return []
    items = re.findall(
        r'\{id:"(\d+)",departmentId:[^,]*,title:"((?:[^"\\]|\\.)*)",'
        r'startDateTime:(\d+),endDateTime:[^,]*,updatedTime:\d+\}', html)
    log("OPENTIX：列表解析到 %d 个节目" % len(items))
    now_ts = time.time()
    cand = []
    for pid, title, st in items:
        try:
            ts = int(st)
        except ValueError:
            continue
        title = title.encode().decode("unicode_escape", "ignore") if "\\u" in title else title
        if ts < now_ts - 86400 or ts > now_ts + 400 * 86400:
            continue
        if not is_music(title, ""):
            continue
        cand.append((ts, pid, title))
    cand.sort()
    log("OPENTIX：未来音乐类 %d 个，取最近 %d 个抓详情" % (len(cand), limit_detail))
    out = []
    for i, (ts, pid, title) in enumerate(cand[:limit_detail], 1):
        url = "%s/program/%s" % (OPENTIX_BASE, pid)
        page = fetch_text(url)
        if not page:
            continue
        title2 = title
        m = re.search(r'property="og:title"\s+content="([^"]+)"', page)
        if m:
            title2 = m.group(1).strip()
        poster_url = ""
        # 注意：Nuxt 输出的 meta 带 data-n-head/data-hid，属性顺序不固定，
        # 不能写成 <meta property="og:image"，只能按 property= 定位。
        m = re.search(r'property="og:image"\s+content="([^"]+)"', page)
        if m:
            poster_url = m.group(1).strip()
        venue = ""
        m = re.search(r'"venueName"\s*:\s*"([^"]{2,60})"', page)
        if m:
            venue = clean_venue(m.group(1))
        show_start = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        poster = upload_poster(poster_url, cache) if (with_poster and poster_url) else ""
        out.append({
            "title": title2[:200],
            "artist": guess_artist(title2),
            "artist_ids": "",
            "category": pick_category(title2, "音樂"),
            "region": "中国台湾",
            "city": "",
            "venue": venue,
            "show_date": show_start,
            "show_date_note": "",
            "show_start": show_start,
            "show_time": datetime.fromtimestamp(ts).strftime("%H:%M"),
            "price_range": "以平台为准",
            "ticket_url": url,
            "ticket_platform": "OPENTIX 兩廳院文化生活",
            "sale_status": "售票中",
            "source_url": url,
            "poster": poster,
            "poster_thumb": poster,
            "poster_url": poster_url,
            "external_id": "opentix:" + pid,
        })
        log("  %d/%d %s | %s%s" % (i, min(limit_detail, len(cand)), show_start,
                                   "有海报 " if poster else "", title2[:34]))
        time.sleep(0.6)
    return out


# ---------------------------------------------------------------- 马来西亚 klconcert.com

KLC_BASE = "https://klconcert.com"
KL_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
             "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
KL_CITY = (("kuala lumpur", "吉隆坡"), ("kl", "吉隆坡"), ("penang", "槟城"),
           ("johor", "新山"), ("kota kinabalu", "亚庇"), ("sabah", "亚庇"),
           ("kuching", "古晋"), ("genting", "云顶"), ("selangor", "雪兰莪"),
           ("petaling", "八打灵再也"), ("melaka", "马六甲"), ("malacca", "马六甲"))


def parse_kl_date(raw):
    """'Dec 1, 2026' / 'Nov 30, Dec 1 & Dec 2, 2026 · 3 nights' → (YYYY-MM-DD, 原文)"""
    t = (raw or "").strip()
    if not t:
        return "", ""
    y = re.search(r"(20\d{2})", t)
    year = int(y.group(1)) if y else datetime.now().year
    m = re.search(r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})", t, re.I)
    if not m:
        return "", t
    mo = KL_MONTHS.get(m.group(1).lower()[:3], 0)
    d = int(m.group(2))
    if not mo:
        return "", t
    return "%04d-%02d-%02d" % (year, mo, d), t


def kl_city(venue):
    v = (venue or "").lower()
    for k, name in KL_CITY:
        if k in v:
            return name
    return ""


def collect_klconcert(months=("december-2026", "january-2027"), limit=0,
                      with_poster=True, cache=None, skip_keys=None):
    """klconcert.com 是马来西亚演唱会聚合站：每张卡片自带场馆/日期/海报直链，无需进详情页。"""
    cache = cache if cache is not None else {}
    out = []
    for mon in months:
        page = fetch_text("%s/concerts/%s" % (KLC_BASE, mon))
        if not page:
            continue
        pos = [(m.start(), m.group(1)) for m in
               re.finditer(r'href="/concert/([a-z0-9\-]+)"', page)]
        log("马来西亚 %s：%d 张卡片" % (mon, len(pos)))
        for idx, (p, slug) in enumerate(pos):
            end = pos[idx + 1][0] if idx + 1 < len(pos) else p + 4000
            seg = page[p:end]
            img = re.search(r'<img src="(https://[^"]+posters/[^"]+)" alt="([^"]*)"', seg)
            ven = re.search(r'map-pin[^>]*></span>\s*<span[^>]*>([^<]+)</span>', seg)
            dt = re.search(r'calendar[^>]*></span>\s*<span[^>]*>([^<]+)</span>', seg)
            desc = re.search(r'line-clamp-2 mb-2[^>]*>([^<]{3,120})</p>', seg)
            tags = re.findall(r'rounded-full text-\[9px\][^>]*>([A-Za-z &\-]{3,30})</span>', seg)
            venue = html.unescape(ven.group(1)).strip() if ven else ""
            raw_date = html.unescape(dt.group(1)).strip() if dt else ""
            # alt 形如 "Irene Yeh & Carris Tsai concert poster"
            alt = html.unescape(img.group(2)) if img else ""
            artist = re.sub(r"\s+concert\s+poster$", "", alt, flags=re.I).strip()
            title = html.unescape(desc.group(1)).strip() if desc else artist
            # 站点把「艺人」和「巡演名」分开放，标题里常常只有巡演名（如 "Live in Malaysia 2026"），
            # 拼上艺人名才能一眼看出是谁的场
            if artist and artist.lower() not in title.lower():
                title = "%s · %s" % (artist, title)
            if not title:
                continue
            # 云端已有这条就整条跳过：不重下详情、不重传海报（第二轮起才跑得动）
            if skip_keys is not None and ("ext:klc:" + slug) in skip_keys:
                continue
            # klconcert 本身就是演唱会聚合站，不必再按关键词判音乐；
            # 只剔掉明确不是音乐演出的类型（单口喜剧、魔术、剧场等）
            low_tags = " ".join(tags).lower()
            if any(k in low_tags for k in ("comedy", "talk", "theatre", "theater", "magic", "sport")):
                continue
            if any(k in title.lower() for k in ("comedy", "stand-up", "stand up", "即興喜劇", "即兴喜剧")):
                continue
            show_start, show_text = parse_kl_date(raw_date)
            if show_start:
                try:
                    if datetime.strptime(show_start, "%Y-%m-%d").date() < datetime.now().date():
                        continue  # 已过去的场次
                except ValueError:
                    pass
            url = "%s/concert/%s" % (KLC_BASE, slug)
            poster_url = img.group(1) if img else ""
            poster = ""
            out.append({
                "title": title[:200],
                "artist": artist[:60],
                "artist_ids": "",
                "category": "festival" if any(k in title for k in ("Festival", "音樂節", "音乐节", "Fest")) else "concert",
                "region": "马来西亚",
                "city": kl_city(venue),
                "venue": clean_venue(venue),
                "show_date": show_start or show_text,
                "show_date_note": show_text if (show_start and show_text and show_text != show_start) else "",
                "show_start": show_start,
                "show_time": "",
                "price_range": "以平台为准",
                "ticket_url": url,
                "ticket_platform": "KL Concert",
                "sale_status": "售票中",
                "source_url": url,
                "poster": poster,
                "poster_thumb": poster,
                "poster_url": poster_url,
                "external_id": "klc:" + slug,
            })
            if len(out) % 20 == 0:
                log("  ...马来西亚已采 %d 条" % len(out))
        if limit and len(out) >= limit:
            out = out[:limit]
            break
    if with_poster:
        fill_posters(out, cache)
    log("马来西亚：可入库 %d 条" % len(out))
    return out


# ---------------------------------------------------------------- 香港 ohmyhk.com

HK_BASE = "https://www.ohmyhk.com"
HK_STATUS = (("售罄", "已售罄"), ("已開售", "售票中"), ("已开售", "售票中"),
             ("待開售", "待开售"), ("待开售", "待开售"), ("延期", "待核实"), ("取消", "待核实"))


def parse_hk_date(raw, now=None):
    """'11月28日–11月29日' → (YYYY-MM-DD, 原文)。页面不写年份，按当前月推断跨年。"""
    now = now or datetime.now()
    t = (raw or "").strip()
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", t)
    if not m:
        return "", t
    mo, d = int(m.group(1)), int(m.group(2))
    year = now.year if mo >= now.month else now.year + 1
    return "%04d-%02d-%02d" % (year, mo, d), t


def hk_status(raw):
    t = (raw or "").strip()
    for k, v in HK_STATUS:
        if k in t:
            return v
    return "待核实"


def collect_ohmyhk(with_poster=True, cache=None, limit=0, skip_keys=None):
    """ohmyhk.com 的「演唱會時間表」是表格页，月份靠推断年份，海报要进详情页取 og:image。"""
    cache = cache if cache is not None else {}
    page = fetch_text(HK_BASE + "/concerts")
    if not page:
        log("香港：列表页抓取失败")
        return []
    trs = re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S)
    log("香港：表格 %d 行" % len(trs))
    out = []
    for tr in trs:
        cells = [html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c))).strip()
                 for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)]
        if len(cells) < 5 or cells[0] in ("日期", ""):
            continue
        links = re.findall(r'href="([^"]+)"', tr)
        detail = next((u for u in links if "ohmyhk.com" in u), links[0] if links else "")
        title, venue = cells[1], cells[2]
        if not title:
            continue
        show_start, show_text = parse_hk_date(cells[0])
        if not show_start:
            continue
        try:
            if datetime.strptime(show_start, "%Y-%m-%d").date() < datetime.now().date():
                continue
        except ValueError:
            continue
        if not is_music(title, ""):
            continue
        _ext = "hk:" + (re.sub(r"[^a-z0-9]+", "-", detail.lower()).strip("-")[-60:] or title[:40])
        if skip_keys is not None and ("ext:" + _ext) in skip_keys:
            continue
        poster_url = ""
        if detail:
            dp = fetch_text(detail)
            if dp:
                m = re.search(r'property="og:image"\s+content="([^"]+)"', dp)
                if m:
                    poster_url = m.group(1).strip()
                # 详情页 og:title 常被站点改写成「艺人+年份」的短标题，
                # 反而丢掉剧名/巡演名；表格里的「蔡徐坤《The Deadman》演唱會 香港站」更完整，
                # 所以只用详情页补海报，不动标题。
            time.sleep(0.3)
        poster = ""
        out.append({
            "title": title[:200],
            "artist": guess_artist(title),
            "artist_ids": "",
            "category": "festival" if any(k in title for k in ("音樂節", "音乐节", "Festival")) else "concert",
            "region": "中国香港",
            "city": "香港",
            "venue": clean_venue(venue),
            "show_date": show_start,
            "show_date_note": show_text if show_text != show_start else "",
            "show_start": show_start,
            "show_time": "",
            "price_range": (cells[3] or "以平台为准").strip(),
            "ticket_url": detail or HK_BASE + "/concerts",
            "ticket_platform": "快達票/Cityline 等",
            "sale_status": hk_status(cells[4] if len(cells) > 4 else ""),
            "source_url": detail or HK_BASE + "/concerts",
            "poster": poster,
            "poster_thumb": poster,
            "poster_url": poster_url,
            "external_id": _ext,
        })
        log("  %s | %s | %s%s" % (show_start, hk_status(cells[4] if len(cells) > 4 else ""),
                                  "有海报 " if poster else "", title[:34]))
        if limit and len(out) >= limit:
            break
    if with_poster:
        fill_posters(out, cache)
    log("香港：可入库 %d 条" % len(out))
    return out


# ---------------------------------------------------------------- 泰国 Eventpop

EP_BASE = "https://www.eventpop.me"
# Eventpop 是综合票务站，音乐之外还有课程/展销/电竞/交友，
# 用「默认收 + 明确排除」比「关键词白名单」召回高（泰国站标题多为英泰混排，白名单漏太多）。
EP_EXCLUDE = ("bootcamp", "course", "workshop", "masterclass", "seminar", "conference",
              "training", "dating", "matchmaking", "expo", "sales ", "b2b", "esports",
              "mlbb", "marathon", "yoga", "networking", "career", "job fair", "class",
              "คอร์ส", "อบรม", "สัมมนา", "เรียน")

# 泰文月份缩写（พ.ย. 这类带点的要整段匹配）
TH_MONTHS = {"ม.ค.": 1, "ก.พ.": 2, "มี.ค.": 3, "เม.ย.": 4, "พ.ค.": 5, "มิ.ย.": 6,
             "ก.ค.": 7, "ส.ค.": 8, "ก.ย.": 9, "ต.ค.": 10, "พ.ย.": 11, "ธ.ค.": 12}


def parse_th_text(s):
    """'28 พ.ย. 2026 18:00 - 29 พ.ย. 2026 01:00' → (YYYY-MM-DD, HH:MM, 原文)；取不到返回 ('', '', 原文)"""
    t = (s or "").strip()
    m = re.search(r"(\d{1,2})\s+(\S+)\s+(20\d{2})(?:\s+(\d{1,2}:\d{2}))?", t)
    if not m:
        return "", "", t
    mo = TH_MONTHS.get(m.group(2))
    if not mo:
        return "", "", t
    return "%s-%02d-%02d" % (m.group(3), mo, int(m.group(1))), (m.group(4) or ""), t


def ep_blocks(page):
    """Eventpop 首页把活动数据塞在 React 的 data-react-props 里，一次能拿三个板块。"""
    out = []
    for m in re.finditer(r'data-react-props="(.*?)"', page, re.S):
        try:
            d = json.loads(html.unescape(m.group(1)))
        except Exception:
            continue
        if isinstance(d, dict) and d.get("eventDetails"):
            out.append((d.get("blockName") or "", d["eventDetails"]))
    return out


def ep_split_location(loc):
    """'Bangkok Island, Bangkok, Thailand' → (场馆, 城市)"""
    parts = [p.strip() for p in (loc or "").split(",") if p.strip()]
    if not parts:
        return "", ""
    venue = parts[0]
    city = ""
    if len(parts) >= 2:
        city = parts[-2]
    city = re.sub(r"\s*(Province|Thailand|จังหวัด)$", "", city, flags=re.I).strip()
    return clean_venue(venue), city


def collect_eventpop(with_poster=True, cache=None, limit=0, skip_keys=None):
    """泰国 Eventpop：首页 React props 内嵌活动 JSON，自带日期/场馆/竖版海报。"""
    cache = cache if cache is not None else {}
    page = fetch_text(EP_BASE + "/")
    if not page:
        log("泰国：首页抓取失败")
        return []
    blocks = ep_blocks(page)
    if not blocks:
        log("泰国：没解析到活动块")
        return []
    seen = set()
    items = []
    for name, evs in blocks:
        # 「Music & Festival」板块本身已筛过类型，直接全收；其余板块按关键词判音乐
        music_block = "music" in name.lower() or "festival" in name.lower()
        for ev in evs:
            if ev.get("id") in seen:
                continue
            seen.add(ev.get("id"))
            items.append((music_block, ev))
    log("泰国：%d 个板块，去重后 %d 个活动" % (len(blocks), len(items)))

    out = []
    for music_block, ev in items:
        title = (ev.get("title") or "").strip()
        if not title:
            continue
        low = title.lower()
        if any(k in low for k in EP_EXCLUDE):
            continue
        slug = (ev.get("slug") or "").strip()
        eid = ev.get("id")
        ext = "ep:%s" % (slug or eid)
        if skip_keys is not None and ("ext:" + ext) in skip_keys:
            continue
        # 日期一律以 start_at/end_at 的 ISO 字段为准：首页会按请求头/地域返回
        # 泰文或英文两套 event_duration（"29 Nov at 18:00" / "29 พ.ย. 2026 18:00"），
        # 靠文本解析会随语言漂移（2026-11-28 实测 15 条全解析成空）。9 位 ISO 永不出错。
        start_iso = (ev.get("start_at") or "").strip()
        end_iso = (ev.get("end_at") or "").strip()
        show_start = show_time = ""
        if re.match(r"20\d{2}-\d{2}-\d{2}T", start_iso):
            show_start = start_iso[:10]
            show_time = start_iso[11:16]
            raw = ""
        else:
            show_start, show_time, raw = parse_th_text(ev.get("event_duration") or "")
            if not show_start:
                show_start, show_time, raw = parse_th_text(ev.get("event_date_formatted") or "")
        if show_start:
            try:
                if datetime.strptime(show_start, "%Y-%m-%d").date() < datetime.now().date():
                    continue
            except ValueError:
                pass
        end = end_iso[:10] if re.match(r"20\d{2}-\d{2}-\d{2}", end_iso) else ""
        note = ""
        if end and start_ok(end) and end != show_start:
            note = "%s 起至 %s" % (show_start, end)
        elif raw and raw != show_start:
            note = raw
        venue, city = ep_split_location(ev.get("location_name") or "")
        posters = ev.get("posters") or {}
        purl = (posters.get("original") or posters.get("large") or
                (ev.get("poster_squares") or {}).get("original") or ev.get("poster") or "")
        url = "%s/e/%s/%s" % (EP_BASE, eid, slug) if slug else EP_BASE
        price = ev.get("min_price")
        out.append({
            "title": title[:200],
            "artist": guess_artist(title),
            "artist_ids": "",
            "category": "festival" if any(k in title for k in ("Festival", "Fest", "音樂節", "音乐节")) else "concert",
            "region": "泰国",
            "city": city,
            "venue": venue,
            "show_date": show_start or raw[:40],
            "show_date_note": note[:80],
            "show_start": show_start,
            "show_time": show_time,
            "price_range": ("฿%s 起" % int(price)) if isinstance(price, (int, float)) and price else "以平台为准",
            "ticket_url": url,
            "ticket_platform": "Eventpop",
            "sale_status": "售票中",
            "source_url": url,
            "poster": "",
            "poster_thumb": "",
            "poster_url": purl,
            "external_id": ext,
        })
        log("  %s %s | %s | %s" % (show_start or "?", show_time, title[:38], venue[:24]))
        if limit and len(out) >= limit:
            break
    if with_poster:
        fill_posters(out, cache)
    log("泰国：可入库 %d 条" % len(out))
    return out


def start_ok(d):
    try:
        datetime.strptime(d, "%Y-%m-%d")
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 写库

def existing_keys():
    """现有 concerts 的去重键：external_id / source_url / (title+show_start)。"""
    rows = tcb_sink.query('db.collection("concerts").limit(1000).get()') or []
    keys = set()
    for r in rows:
        if r.get("external_id"):
            keys.add("ext:" + str(r["external_id"]))
        if r.get("source_url"):
            keys.add("url:" + str(r["source_url"]).strip())
        keys.add("tt:" + re.sub(r"\s+", "", str(r.get("title") or ""))[:80] + "|" + str(r.get("show_date") or "")[:10])
    log("云端现有 concerts %d 条" % len(rows))
    return keys, rows


def dedup(rows, keys):
    out = []
    for r in rows:
        k1 = "ext:" + r["external_id"]
        k2 = "url:" + r["source_url"]
        k3 = "tt:" + re.sub(r"\s+", "", r["title"])[:80] + "|" + str(r.get("show_date") or "")[:10]
        if k1 in keys or k2 in keys or k3 in keys:
            continue
        keys.add(k1)
        keys.add(k2)
        keys.add(k3)
        out.append(r)
    return out


def write_concerts(rows, dry_run=False, batch_size=50):
    if not rows:
        return 0, 0
    base_sort, base_id = tcb_sink.max_sort_and_id("concerts")
    log("云端 max sort_order=%d id=%d，本轮写 %d 条" % (base_sort, base_id, len(rows)))
    payloads = []
    now_s = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    for i, r in enumerate(rows, 1):
        p = {k: v for k, v in r.items() if not k.startswith("_")}
        nid = base_id + i
        p["id"] = nid
        p["sort_order"] = base_sort + i
        p["_id"] = str(nid)
        p["created_at"] = now_s
        p["updated_at"] = now_s
        payloads.append(p)
    if dry_run:
        for p in payloads[:40]:
            log("  [dry] %s | %s | %s | %s | poster=%s"
                % (p["id"], p["sale_status"], p.get("show_start", ""), p["title"][:40],
                   "Y" if p.get("poster") else "N"))
        return len(payloads), 0
    ok = fail = 0
    for i in range(0, len(payloads), batch_size):
        chunk = payloads[i:i + batch_size]
        n, err = tcb_sink.add_batch("concerts", chunk)
        if n:
            ok += n
        else:
            fail += len(chunk)
            log("批次 %d 失败：%s" % (i // batch_size + 1, err))
        time.sleep(0.25)
    return ok, fail


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-poster", action="store_true")
    ap.add_argument("--limit-detail", type=int, default=0, help="澳门只抓前 N 条详情；0=全部")
    ap.add_argument("--opentix-limit", type=int, default=0, help="OPENTIX 抓多少条详情；0=跳过")
    ap.add_argument("--klc-limit", type=int, default=0, help="马来西亚最多采多少条；0=全部")
    ap.add_argument("--hk-limit", type=int, default=0, help="香港最多采多少条；0=全部")
    ap.add_argument("--ep-limit", type=int, default=0, help="泰国 Eventpop 最多采多少条；0=全部")
    ap.add_argument("--source", default="macau",
                    choices=["macau", "opentix", "klc", "hk", "ep", "all"],
                    help="macau=澳门；opentix=台湾；klc=马来西亚；hk=香港；ep=泰国")
    args = ap.parse_args()

    cache = load_poster_cache()
    with_poster = not args.no_poster
    skip, _ = existing_keys()

    rows = []
    if args.source in ("macau", "all"):
        rows += collect_macau(args.limit_detail, with_poster, cache, skip)
    if args.source in ("opentix", "all"):
        n = args.opentix_limit or 20
        rows += collect_opentix(n, with_poster, cache)
    if args.source in ("klc", "all"):
        rows += collect_klconcert(limit=args.klc_limit, with_poster=with_poster, cache=cache, skip_keys=skip)
    if args.source in ("hk", "all"):
        rows += collect_ohmyhk(with_poster=with_poster, cache=cache, limit=args.hk_limit, skip_keys=skip)
    if args.source in ("ep", "all"):
        rows += collect_eventpop(with_poster=with_poster, cache=cache, limit=args.ep_limit, skip_keys=skip)

    save_poster_cache(cache)

    if not rows:
        log("没有采到数据")
        return
    keys, _ = existing_keys()
    fresh = dedup(rows, keys)
    log("去重后新增 %d 条（原始 %d）" % (len(fresh), len(rows)))

    os.makedirs(os.path.dirname(STORE), exist_ok=True)
    with open(STORE, "w", encoding="utf-8") as f:
        json.dump({"generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                   "count": len(fresh), "shows": fresh}, f, ensure_ascii=False, indent=1)

    ok, fail = write_concerts(fresh, dry_run=args.dry_run)
    log("写入完成：成功 %d，失败 %d" % (ok, fail))


if __name__ == "__main__":
    main()
