#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给 concerts 里缺海报的记录补图（并发）。

取图优先级：
  1) 库里已有 poster_url（采集时抓到的直链，只是上传失败）→ 直接重传
  2) 按 source_url / ticket_url 域名取：
       opentix.life    → og:image
       macauticket.com → __NEXT_DATA__.proList.PictureP
       ohmyhk.com      → og:image
       其它新闻/票务页  → og:image（老记录多为报道页，og:image 基本就是官宣图）
  3) 都拿不到就跳过

用法：
  python backfill_show_posters.py                # 补所有缺图记录
  python backfill_show_posters.py --limit 20
  python backfill_show_posters.py --dry-run
  python backfill_show_posters.py --skip-generic # 只补已有 poster_url 的
"""

import argparse
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import tcb_sink  # noqa: E402
import collect_shows as CS  # noqa: E402

BAD_IMG_KW = ("logo", "icon", "avatar", "sprite", "placeholder", "default",
              "share", "qrcode", "qr_", "blank", "loading", "1x1", "pixel")


def pick_og(page):
    for pat in (r'property="og:image"\s+content="([^"]+)"',
                r'content="([^"]+)"\s+property="og:image"',
                r'name="twitter:image"\s+content="([^"]+)"'):
        m = re.search(pat, page)
        if m:
            return m.group(1).strip()
    return ""


def poster_from_page(url):
    """返回该页面的海报原图 URL；取不到返回 ""。"""
    if not url:
        return ""
    if "macauticket.com" in url:
        d = CS.next_data(CS.fetch_text(url))
        if d:
            pro = (d.get("props", {}).get("pageProps", {}) or {}).get("proList") or {}
            if (pro.get("PictureP") or "").strip():
                return pro["PictureP"].strip()
    page = CS.fetch_text(url)
    if not page:
        return ""
    return pick_og(page)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--skip-generic", action="store_true",
                    help="只补库里已有 poster_url 的记录，不去抓页面")
    args = ap.parse_args()

    rows = tcb_sink.fetch_all("concerts")
    todo = [r for r in rows if not r.get("poster")]
    if args.limit:
        todo = todo[:args.limit]
    print("[backfill] 全库 %d 条，缺海报 %d 条，本轮处理 %d 条"
          % (len(rows), sum(1 for r in rows if not r.get("poster")), len(todo)))

    cache = CS.load_poster_cache()
    got = 0
    # 第一轮：库里已有 poster_url 的直接用，最省事
    for r in todo:
        if r.get("poster_url") and not r.get("poster"):
            r["_need_upload"] = True
    have = [r for r in todo if r.get("_need_upload")]
    print("[backfill] 其中已存 poster_url 可直传 %d 条" % len(have))

    # 第二轮：没有 poster_url 的去页面里找
    rest = [r for r in todo if not r.get("_need_upload")]
    if rest and not args.skip_generic:
        print("[backfill] 需抓页面找图 %d 条" % len(rest))
        for i, r in enumerate(rest, 1):
            u = (r.get("ticket_url") or "").strip() or (r.get("source_url") or "").strip()
            purl = poster_from_page(u)
            if purl and any(k in purl.lower() for k in BAD_IMG_KW):
                purl = ""
            if purl:
                r["poster_url"] = purl
                r["_need_upload"] = True
                got += 1
            if i % 10 == 0:
                print("  ...找图 %d/%d，命中 %d" % (i, len(rest), got))

    todo = [r for r in todo if r.get("_need_upload")]
    if not todo:
        print("[backfill] 没有可补的记录")
        return
    print("[backfill] 待上传 %d 张" % len(todo))
    if args.dry_run:
        for r in todo:
            print("  [dry] id=%s %s %s" % (r.get("id"), (r.get("title") or "")[:30],
                                           (r.get("poster_url") or "")[:70]))
        return

    CS.fill_posters(todo, cache)
    CS.save_poster_cache(cache)

    ok = fail = 0
    for r in todo:
        if not r.get("poster"):
            fail += 1
            continue
        good, mod = tcb_sink.update_by_id("concerts", r["_id"], {
            "poster": r["poster"],
            "poster_thumb": r.get("poster_thumb") or r["poster"],
            "poster_url": r.get("poster_url") or "",
        })
        if good:
            ok += 1
            print("  已补 id=%s %s" % (r.get("id"), (r.get("title") or "")[:34]))
        else:
            fail += 1
            print("  写回失败 id=%s %s" % (r.get("id"), str(mod)[:80]))
    print("[backfill] 成功 %d，失败 %d" % (ok, fail))


if __name__ == "__main__":
    main()
