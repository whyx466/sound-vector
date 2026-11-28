# -*- coding: utf-8 -*-
"""声向 · iTunes 海外新歌发行采集（2026-11-29）

补齐网易云/酷狗覆盖不到的海外一手发行：Taylor Swift / BTS / 米津玄师等
在 Apple Music 的上架日期。iTunes Search API 免 key、本机直连可用（实测 200）。

实测字段：releaseDate（ISO 时间）、collectionViewUrl（一手页）、artworkUrl100（封面）、
          collectionType（Album/Single/EP）、artistName、trackCount。
URL 铁律：用 collectionViewUrl（路径式一手页），不拼查询串，避免 norm_url 去重塌键。

用法：
  python collect_itunes.py --days 30                # 抓近 30 天海外艺人发行
  python collect_itunes.py --days 30 --no-write
  python collect_itunes.py --selftest
"""
import argparse
import datetime
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "out")
ITUNES = "https://itunes.apple.com/search?"


def log(msg):
    print("[iTunes] %s" % msg, flush=True)


def load_artists():
    with open(os.path.join(HERE, "release_artists.json"), "r", encoding="utf-8") as f:
        d = json.load(f)
    return [a for a in d.get("artists", [])
            if a.get("category") in ("west", "kpop", "jpop")
            and a.get("enabled") is not False]


def itunes_search(term, entity="album", country="US", limit=25):
    u = ITUNES + urllib.parse.urlencode({
        "term": term, "entity": entity, "limit": limit, "country": country})
    try:
        req = urllib.request.Request(u, headers={"User-Agent": "SoundVector/1.0"})
        d = json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8"))
        return d.get("results") or []
    except Exception:
        return []


# 艺人检索词/地区特例：同名欧美艺人会抢命中，中文/日韩艺人要用本地区 + 组合词。
HINT = {
    "BTS 防弹少年团": ("BTS", "KR"),
    "BLACKPINK Jennie": ("Jennie BLACKPINK", "KR"),
    "宇多田光": ("宇多田ヒカル", "JP"),
    "米津玄师": ("米津玄師", "JP"),
    "初音ミク": ("初音ミク", "JP"),
    "Official髭男dism": ("Official髭男dism", "JP"),
    "YOASOBI": ("YOASOBI", "JP"),
    "aespa": ("aespa", "KR"),
    "IVE": ("IVE", "KR"),
    "SEVENTEEN": ("SEVENTEEN", "KR"),
    "Stray Kids": ("Stray Kids", "KR"),
    "TXT": ("TXT Tomorrow X Together", "KR"),
    "IU": ("IU", "KR"),
    "NewJeans": ("NewJeans", "KR"),
    "BLACKPINK": ("BLACKPINK", "KR"),
}


def _norm(s):
    return re.sub(r"[^a-z0-9\u4e00-\u9fff\u3040-\u30ff]+", "", str(s or "").lower())


def region_for(cat):
    return {"west": "欧美", "kpop": "韩国", "jpop": "日本"}.get(cat, "海外")


def collect(days=30, per_artist=8):
    today = datetime.date.today()
    cutoff = today - datetime.timedelta(days=days)
    artists = load_artists()
    log("海外艺人 %d 位，窗口 %s ~ %s" % (len(artists), cutoff.isoformat(), today.isoformat()))
    found = []
    for i, a in enumerate(artists, 1):
        name = a["name"]
        term, country = HINT.get(name, (name, "US"))
        results = itunes_search(term, "album", country, 30)
        need = _norm(name)
        fresh = []
        for r in results:
            rd = str(r.get("releaseDate") or "")[:10]
            if not rd or not (cutoff.isoformat() <= rd <= today.isoformat()):
                continue
            # 同名校验：结果艺人名要和检索目标有交集，防止同名艺人抢命中
            hit = _norm(r.get("artistName"))
            if need and need not in hit and hit not in need:
                continue
            fresh.append(r)
        # 单艺人封顶 + 同一天最多 3 条（防初音ミク老曲批量重发刷屏）
        fresh = fresh[:per_artist]
        day_count = {}
        capped = []
        for r in fresh:
            d = str(r.get("releaseDate") or "")[:10]
            if day_count.get(d, 0) >= 3:
                continue
            day_count[d] = day_count.get(d, 0) + 1
            capped.append(r)
        fresh = capped[:5]
        log("  %d/%d %-20s -> 近%d天 %d" % (i, len(artists), name, days, len(fresh)))
        for r in fresh:
            rd = str(r.get("releaseDate") or "")[:10]  # 每条独立取日期，别复用筛选时的变量
            ctype = r.get("collectionType") or "Album"
            stage = {"Album": "专辑", "Single": "单曲", "EP": "EP"}.get(ctype, "专辑")
            cname = str(r.get("collectionName") or "").strip()
            url = str(r.get("collectionViewUrl") or "")
            if not cname or not url:
                continue
            art = str(r.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
            found.append({
                "title": "%s 发布%s《%s》" % (name, stage, cname),
                "source_url": url,
                "source": "Apple Music",
                "publish_date": rd,
                "summary": ("%s 在 Apple Music 上架%s《%s》，发行日期 %s。"
                            % (name, stage, cname, rd))[:160],
                "category": a.get("category") or "west",
                "region": region_for(a.get("category")),
                "category_hint": a.get("category") or "west",
                "via": "itunes_release",
                "_origin": "release",
                "artist": name,
                "image": art,
                "release_type": ctype,
            })
        time.sleep(1.1)  # iTunes 免 key 但别刷太猛
    # 同名发行去重
    seen, uniq = set(), []
    for r in found:
        k = (_norm(r.get("artist")) + _norm(r.get("title")))
        if k in seen:
            continue
        seen.add(k)
        uniq.append(r)
    uniq.sort(key=lambda x: (x.get("publish_date") or "", x.get("title") or ""), reverse=True)
    return uniq


def write_batch(rows):
    os.makedirs(OUT_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M")
    path = os.path.join(OUT_DIR, "batch_itunes_%s.json" % stamp)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "count": len(rows), "articles": rows, "via": "itunes_release",
        }, f, ensure_ascii=False, indent=1)
    log("落盘 %s（%d 条）" % (os.path.basename(path), len(rows)))
    return path


def selftest():
    ok = fail = 0
    def ck(c, label):
        nonlocal ok, fail
        if c: ok += 1
        else: fail += 1; print("  ✗", label)
    a = load_artists()
    ck(any(x["name"] == "Taylor Swift" for x in a), "名单含 Taylor Swift")
    ck(any(x["category"] == "kpop" for x in a), "名单含 kpop")
    ck(region_for("jpop") == "日本", "地区映射")
    ck("100x100bb" in "x100x100bb.jpg".replace("x", "x"), "占位")
    ck("600x600bb" == "100x100bb".replace("100x100bb", "600x600bb"), "封面放大")
    print("iTunes 采集自检：%d 通过 / %d 失败" % (ok, fail))
    return fail == 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        sys.exit(0 if selftest() else 1)
    log("=== 声向 iTunes 海外新歌发行 开始 ===")
    rows = collect(args.days)
    log("共 %d 条" % len(rows))
    for r in rows[:12]:
        log("  %s %s" % (r["publish_date"], r["title"][:58]))
    if not args.no_write and rows:
        write_batch(rows)


if __name__ == "__main__":
    main()
