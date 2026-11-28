# -*- coding: utf-8 -*-
"""声向 · YouTube 一手视频采集（2026-11-29）

背景（实测硬证据，2026-11-29）：
  - 密钥早已有（.google_key / GOOGLE_API_KEY），本机 v2rayN 代理 10808 下 Google 全域可达。
  - 但这把 key 所在项目的 `search` 端点配额被限到 100/天，一次 search=100 单位，
    即每天只够搜 1 次，用完就 429 RESOURCE_EXHAUSTED。
  - `channels.list` / `playlistItems.list` / `videos.list` 是 1 单位/次，实测仍可用。
  - 从 YouTube 搜索页（免配额）可直接提取 channelId，用来建立「艺人→频道」映射。

策略（彻底绕开 search 配额）：
  1. 频道映射存 youtube_channels.json：{艺人名: {channel_id, uploads, title, ...}}。
  2. 首次建档：YouTube 搜索页抓 channelId（免配额）→ channels.list 换 uploads 播放列表 ID。
  3. 日常采集：直接对 uploads 播放列表 playlistItems.list（1 单位/频道），
     取最近上传，按发布日期过滤，转成资讯行。
  4. 全程不调用 search 端点，配额 10000/天足够每小时全量跑。

用法：
  python collect_youtube.py --build              # 只建/补频道映射（免配额，慢）
  python collect_youtube.py --build --limit 20   # 只补前 20 个艺人频道
  python collect_youtube.py                      # 用现有映射采集近 7 天视频并落盘
  python collect_youtube.py --days 3 --no-write
  python collect_youtube.py --selftest
"""
import argparse
import datetime
import json
import os
import re
import sys
import time
import urllib.parse

import collect_global as cg

HERE = os.path.dirname(os.path.abspath(__file__))
CHANNELS_FILE = os.path.join(HERE, "youtube_channels.json")
OUT_DIR = os.path.join(HERE, "out")
API = "https://www.googleapis.com/youtube/v3/"


def log(msg):
    cg.log("[YT] " + str(msg))


def load_channels():
    if not os.path.exists(CHANNELS_FILE):
        return {}
    try:
        with open(CHANNELS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_channels(d):
    with open(CHANNELS_FILE, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)


def api_get(path, params, timeout=20):
    params = dict(params)
    params["key"] = cg.GOOGLE_API_KEY
    u = API + path + "?" + urllib.parse.urlencode(params)
    txt = cg.fetch(u, timeout=timeout, retry=1)
    if not txt:
        return None
    try:
        d = json.loads(txt)
    except Exception:
        return None
    if "error" in d:
        log("API 错误 %s" % d["error"].get("message", "")[:90])
        return None
    return d


def search_channel_id(name):
    """从 YouTube 搜索页免配额提取频道 ID，返回出现频次最高的 UC 开头 ID。"""
    q = urllib.parse.quote(name + " official channel")
    u = "https://www.youtube.com/results?search_query=" + q
    page = cg.fetch(u, timeout=25, retry=1)
    if not page:
        return ""
    ids = re.findall(r'"channelId":"(UC[0-9A-Za-z_-]{22})"', page)
    if not ids:
        return ""
    from collections import Counter
    return Counter(ids).most_common(1)[0][0]


def build_channels(limit=0):
    """为名单里没有频道映射的艺人补频道。"""
    if not cg.GOOGLE_API_KEY:
        log("无 GOOGLE_API_KEY，无法建档")
        return
    artists = []
    try:
        sys.path.insert(0, HERE)
        import collect_releases as cr
        artists = cr.load_artists()
    except Exception as e:
        log("读艺人名单失败 %s" % str(e)[:80])
        return
    ch = load_channels()
    todo = [a for a in artists if a.get("name") and a["name"] not in ch]
    if limit:
        todo = todo[:limit]
    log("建档：名单 %d 艺人，待补 %d（已有映射 %d）" % (len(artists), len(todo), len(ch)))
    ok = 0
    for i, a in enumerate(todo, 1):
        name = a["name"]
        # 用中文全名去搜；带英文别名的一并试
        queries = [name]
        alias = str(a.get("alias") or "").strip()
        if alias and alias not in queries:
            queries.append(alias)
        cid = ""
        for q in queries:
            cid = search_channel_id(q)
            if cid:
                break
        if not cid:
            log("  %d/%d %-16s 搜索页未找到频道" % (i, len(todo), name))
            continue
        d = api_get("channels", {"part": "snippet,contentDetails", "id": cid})
        items = (d or {}).get("items") or []
        if not items:
            log("  %d/%d %-16s channels.list 无返回" % (i, len(todo), name))
            continue
        sn = items[0].get("snippet", {})
        uploads = ((items[0].get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads", "")
        ch[name] = {
            "channel_id": cid,
            "uploads": uploads,
            "title": sn.get("title", ""),
            "category": a.get("category", ""),
        }
        ok += 1
        log("  %d/%d %-16s -> %-22s %s" % (i, len(todo), name, sn.get("title", "")[:20], cid))
        save_channels(ch)  # 每个都落盘，中断不丢
        time.sleep(1.1)
    log("建档完成：新增 %d，映射总计 %d" % (ok, len(ch)))


def fetch_channel_videos(entry, days, max_results=8):
    """对单个频道的 uploads 播放列表取最近视频；返回资讯行列表。"""
    uploads = entry.get("uploads") or ""
    if not uploads:
        return []
    d = api_get("playlistItems", {
        "part": "snippet", "playlistId": uploads,
        "maxResults": max_results, "order": "date",
    })
    rows = []
    cutoff = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    today = datetime.date.today().isoformat()
    for it in (d or {}).get("items") or []:
        sn = it.get("snippet", {})
        vid = (sn.get("resourceId") or {}).get("videoId")
        title = str(sn.get("title") or "").strip()
        pub = str(sn.get("publishedAt") or "")[:10]
        if not vid or not title or not pub:
            continue
        if not (cutoff <= pub <= today):
            continue
        if not news_worthy(title):
            continue
        rows.append({
            "title": title,
            "source_url": "https://www.youtube.com/watch?v=" + vid,
            "source": "YouTube / " + (entry.get("title") or "官方频道"),
            "publish_date": pub,
            "summary": (str(sn.get("description") or "")[:150]),
            "category_hint": _hint(entry.get("category", "")),
            "via": "youtube",
            "_origin": "youtube",
            "image": _thumb(sn),
        })
    return rows


def _thumb(snippet):
    th = snippet.get("thumbnails") or {}
    for k in ("high", "medium", "default"):
        if k in th and th[k].get("url"):
            return th[k]["url"]
    return ""


def _hint(cat):
    return {"kpop": "kpop", "jpop": "jpop", "west": "west"}.get(cat, "cpop")


# ---- 新闻价值筛选（2026-11-29 加，对齐项目「水歌过滤」铁律）----------------
# uploads 播放列表里大量是短视频/fancam/吃播/幕后打卡，不能当资讯发。
# 命中正面特征才留；命中纯娱乐特征直接丢。宁可少发，不发花絮。
NEWS_PAT = re.compile(
    r"(official\s*(music\s*video|video|audio|mv|lyrics?)|official\s*mv|"
    r"music\s*video|\bMV\b|M/V|新歌|新单曲|新专辑|full\s*album|全碟|專輯|专辑|"
    r"comes?back|comeback|teaser|预告| pre-?release|"
    r"world\s*tour|tour\s*|巡演|演唱会|演唱會|live\s*stage|舞台|"
    r"%\s*(单曲|新歌)|new\s*single|Single\s*\《|"
    r"发布|發布|発売|リリース|上线|上線|drop| OUT NOW)", re.I)
# 这些是「有由头」但对标题来说是噪声的花絮/日常，命中即丢（除非同时含 MV/新歌等硬词）。
JUNK_PAT = re.compile(
    r"(^\s*[#＃]|#\w{2,}\s+#|"  # 纯标签短视频：以 # 开头或两个以上连续 tag
    r"behind|幕后|幕後|花絮|饭拍|飯拍|fancam|"
    r"吃播|먹방|challenge\s*|challenge$|tik\s*tok|shorts?\b|"
    r"vlog|VLOG|日常|喜聞樂見|吃|요리|"
    r"greetings|season.s|sketch|爆米花|샴푸|꿀팁)", re.I)
# 硬新闻词：即使命中 JUNK 也保留（如「新歌 MV 幕后花絮」）。
HARD_PAT = re.compile(r"(official\s*(music\s*video|mv|audio)|music\s*video|\bMV\b|新歌|新单曲|全碟|new\s*single)", re.I)


def news_worthy(title):
    t = str(title or "")
    if HARD_PAT.search(t):
        return True
    if JUNK_PAT.search(t):
        return False
    return bool(NEWS_PAT.search(t))


def collect(days=7, max_per_channel=8):
    if not cg.GOOGLE_API_KEY:
        log("无 GOOGLE_API_KEY，跳过")
        return []
    ch = load_channels()
    if not ch:
        log("无频道映射，请先运行 --build")
        return []
    log("采集：频道 %d 个，窗口近 %d 天" % (len(ch), days))
    found = []
    for i, (name, entry) in enumerate(ch.items(), 1):
        try:
            rows = fetch_channel_videos(entry, days, max_per_channel)
            for r in rows:
                r["_artist"] = name
            log("  %d/%d %-16s -> %d 条" % (i, len(ch), name, len(rows)))
            found.extend(rows)
        except Exception as e:
            log("  %s ERR %s" % (name, str(e)[:70]))
        time.sleep(0.35)  # 温和节流
    # 按 URL 去重
    seen, uniq = set(), []
    for r in found:
        if r["source_url"] in seen:
            continue
        seen.add(r["source_url"])
        uniq.append(r)
    uniq.sort(key=lambda x: (x.get("publish_date") or "", x.get("_artist") or ""), reverse=True)
    for r in uniq:
        r.pop("_artist", None)
    return uniq


def write_batch(rows):
    os.makedirs(OUT_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M")
    path = os.path.join(OUT_DIR, "batch_youtube_%s.json" % stamp)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "count": len(rows), "articles": rows, "via": "youtube",
        }, f, ensure_ascii=False, indent=1)
    log("落盘 %s（%d 条）" % (os.path.basename(path), len(rows)))
    return path


def selftest():
    ok = fail = 0
    def ck(c, label):
        nonlocal ok, fail
        if c: ok += 1
        else: fail += 1; print("  ✗", label)
    ck(bool(cg.GOOGLE_API_KEY), "已读到 GOOGLE_API_KEY")
    ck("UC" in str(cg.GOOGLE_API_KEY or "")[:6] or len(cg.GOOGLE_API_KEY or "") > 20, "密钥格式")
    ck(_hint("kpop") == "kpop" and _hint("") == "cpop", "分类映射")
    ck(bool(_thumb({"thumbnails": {"high": {"url": "http://x"}}})), "缩略图提取")
    ck(news_worthy("Taylor Swift - Cardigan Official Music Video"), "官方 MV 保留")
    ck(news_worthy("周杰倫【湘女多情】Official Music Video"), "中文官方 MV 保留")
    ck(not news_worthy("beat it #aespa #æspa #WINTER #윈터"), "纯标签短视频丢弃")
    ck(not news_worthy("[하니랑 슈아랑] EP.2 DREAMPLATE 요리"), "吃播日常丢弃")
    ck(news_worthy("Namuuhan MV 预告 Teaser"), "MV 预告保留")
    print("YouTube 采集自检：%d 通过 / %d 失败" % (ok, fail))
    return fail == 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", action="store_true", help="建/补频道映射")
    ap.add_argument("--limit", type=int, default=0, help="建档时最多补几个艺人")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        sys.exit(0 if selftest() else 1)
    if args.build:
        build_channels(args.limit)
        return
    log("=== 声向 YouTube 一手视频采集 开始 ===")
    if cg.detect_proxy(None) is None:
        log("警告：无可用代理")
    rows = collect(args.days)
    log("共 %d 条" % len(rows))
    for r in rows[:12]:
        log("  %s %s" % (r["publish_date"], r["title"][:58]))
    if not args.no_write and rows:
        write_batch(rows)


if __name__ == "__main__":
    main()
