# -*- coding: utf-8 -*-
"""给资讯补配图、给歌手补头像（2026-11-29）。

资讯：只处理非「一句话」简讯，从原文页 og:image / twitter:image / JSON-LD 取图，
      下载后传微信云存储写 articles.image。取不到就留空，不硬凑站标。
歌手：iTunes Search API 免 key（album/musicVideo 的 artwork 实测可取 600×600），
      下载后传云存储写 artists.avatar。

用法：
  python collect_art_images.py --kind articles --dry-run --limit 20
  python collect_art_images.py --kind articles --limit 80
  python collect_art_images.py --kind artists --limit 40
  python collect_art_images.py --kind all --limit 80
"""
import argparse
import difflib
import json
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta

import tcb_sink
import image_store as IMG


def log(msg):
    print("[art] %s" % msg, flush=True)


# --------------------------------------------------------------- 资讯配图

def article_candidates(rows, days, limit):
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    out = []
    for r in rows:
        if r.get("image"):
            continue
        if r.get("is_brief"):
            continue
        if str(r.get("verify_status") or "") == "fake":
            continue
        u = str(r.get("source_url") or "")
        if not u.startswith("http"):
            continue
        d = str(r.get("publish_date") or "")[:10]
        if d and d < cutoff:
            continue
        # 有正文/长摘要/官宣的排前面：用户要求「重要的长篇优先配人物图」
        weight = (2 if r.get("featured") else 0) + min(
            3, len(str(r.get("body") or "")) // 400) + min(
            2, len(str(r.get("summary") or "")) // 100)
        out.append((-weight, d, r))
    out.sort(key=lambda x: (x[0], x[1]), reverse=False)
    out.sort(key=lambda x: x[1], reverse=True)
    return [r for _, _, r in out[:limit]]


def probe_article(r):
    url = str(r.get("source_url") or "")
    page = IMG.fetch_page(url)
    return r, IMG.pick_image(page) if page else ""


def run_articles(args):
    rows = tcb_sink.fetch_all("articles")
    # 原文页没图时，如果这篇关联了已有头像的歌手，就拿歌手头像兜底
    # （用户点名「著名歌手的资讯尽可能配人物图」）。fileID 已经是云存储直链，不用再传。
    avatars = {}
    try:
        for a in tcb_sink.fetch_all("artists"):
            if a.get("avatar"):
                try:
                    avatars[int(a.get("id") or 0)] = a["avatar"]
                except (TypeError, ValueError):
                    pass
    except Exception:
        pass
    todo = article_candidates(rows, args.days, args.limit)
    log("articles %d 条，待配图 %d 条（近 %d 天、非简讯）" % (len(rows), len(todo), args.days))
    if args.dry_run:
        for r in todo[:15]:
            log("  [dry] %s | %s" % (str(r.get("publish_date"))[:10], (r.get("title") or "")[:52]))
        return

    found = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        jobs = {ex.submit(probe_article, r): r for r in todo}
        for fu in as_completed(jobs):
            try:
                r, img = fu.result()
            except Exception:
                continue
            if img:
                found.append((r, img, ""))
                continue
            for aid in (r.get("artist_ids") or []):
                try:
                    fid = avatars.get(int(aid))
                except (TypeError, ValueError):
                    fid = None
                if fid:
                    found.append((r, "", fid))
                    break
    log("原文页/歌手头像找到可用图片 %d/%d 条" % (len(found), len(todo)))

    cache = {}
    ok = fail = 0
    for i, (r, img, direct) in enumerate(found, 1):
        fid = direct or IMG.upload_image(img, "articles", cache=cache, min_w=260, min_h=170)
        if not fid:
            fail += 1
            continue
        good, mod = tcb_sink.update_by_id("articles", r["_id"], {"image": fid})
        if good:
            ok += 1
            log("  %d/%d %s → %s" % (i, len(found), (r.get("title") or "")[:30], fid.split("/")[-1]))
        else:
            fail += 1
            log("  写回失败 %s %s" % (r.get("id"), str(mod)[:80]))
        if i % 20 == 0:
            log("  ...%d/%d" % (i, len(found)))
    log("[articles] 完成：成功 %d，失败 %d" % (ok, fail))


# --------------------------------------------------------------- 歌手头像

def _sim(a, b):
    a = "".join(ch for ch in str(a or "").lower() if ch.isalnum())
    b = "".join(ch for ch in str(b or "").lower() if ch.isalnum())
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def itunes_art(name):
    """返回 (图片地址, 命中名, 相似度)；iTunes 的 musicArtist 不带 artwork，
    所以走 album / musicVideo，拿到的封面/MV 图就是 KTV 那种歌手墙图。"""
    best = None
    for entity in ("album", "musicVideo"):
        u = "https://itunes.apple.com/search?" + urllib.parse.urlencode({
            "term": name, "entity": entity, "limit": 5, "country": "US"})
        try:
            req = urllib.request.Request(u, headers={"User-Agent": IMG.UA})
            d = json.loads(urllib.request.urlopen(req, timeout=20, context=IMG._CTX).read().decode())
        except Exception:
            continue
        for x in d.get("results") or []:
            art = str(x.get("artworkUrl100") or "")
            if not art:
                continue
            score = _sim(name, x.get("artistName"))
            if best is None or score > best[2]:
                best = (art.replace("100x100bb", "600x600bb"),
                        x.get("artistName") or "", score)
        if best and best[2] >= 0.9:
            break
    return best or ("", "", 0.0)


def best_art(row):
    """中文名 / 艺名都试一遍：库里 Gareth.T 的 alias 是「汤令山」，
    iTunes 只认 Gareth.T；薛之谦 → Joker Xue、米津玄師 → Kenshi Yonezu 同理。"""
    names = [str(row.get("name") or "").strip()]
    alias = str(row.get("alias") or "").strip()
    if alias and alias not in names:
        names.append(alias)
    best = ("", "", 0.0)
    for nm in names:
        if not nm:
            continue
        art, hit, score = itunes_art(nm)
        if score > best[2]:
            best = (art, hit, score)
        if best[2] >= 0.95:
            break
    return best


def run_artists(args):
    rows = tcb_sink.fetch_all("artists")
    todo = [r for r in rows if not r.get("avatar") and r.get("name")][:args.limit]
    log("artists %d 条，待补头像 %d 条" % (len(rows), len(todo)))
    if args.dry_run:
        for r in todo[:15]:
            art, hit, score = best_art(r)
            log("  [dry] %-16s → %-20s %.2f %s" % (r["name"], hit, score, art[:52]))
            time.sleep(3.2)
        return

    cache = {}
    ok = fail = miss = 0
    for i, r in enumerate(todo, 1):
        art, hit, score = best_art(r)
        if not art or score < 0.5:
            miss += 1
        else:
            fid = IMG.upload_image(art, "artists", cache=cache, min_w=200, min_h=200)
            if fid:
                good, mod = tcb_sink.update_by_id("artists", r["_id"], {"avatar": fid})
                if good:
                    ok += 1
                    log("  %d/%d %-14s → %-18s %.2f" % (i, len(todo), r["name"], hit[:18], score))
                else:
                    fail += 1
            else:
                fail += 1
        # iTunes 实测约 20 次/分钟，慢一点免得整批 429
        time.sleep(3.2)
        if i % 20 == 0:
            log("  ...%d/%d（成功 %d 无图 %d 失败 %d）" % (i, len(todo), ok, miss, fail))
    log("[artists] 完成：成功 %d，源里没图 %d，失败 %d" % (ok, miss, fail))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", default="articles", choices=["articles", "artists", "all"])
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--days", type=int, default=30, help="资讯只补最近 N 天的")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    log("=== 配图补录 %s ===" % args.kind)
    if args.kind in ("articles", "all"):
        run_articles(args)
    if args.kind in ("artists", "all"):
        run_artists(args)


if __name__ == "__main__":
    main()
