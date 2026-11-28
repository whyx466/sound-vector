#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给已有演出记录补「几点开演」（show_time / 更准的 show_start）。

用户要求「尽量抓取是什么时候演出」，日期有了但时间缺失的场次不少。
按 source_url 域名分流：
  macauticket.com → __NEXT_DATA__.proList.ShowDate 形如 "2026/12/25 20:00"
  klconcert.com   → 详情页 JSON-LD / 文本里的时间（取不到就跳过）
其它源直接跳过。

用法：
  python backfill_show_time.py --dry-run
  python backfill_show_time.py
"""

import argparse
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import collect_shows as CS  # noqa: E402
import tcb_sink  # noqa: E402


def from_macau(url):
    d = CS.next_data(CS.fetch_text(url))
    if not d:
        return "", ""
    pro = (d.get("props", {}).get("pageProps", {}) or {}).get("proList") or {}
    raw = str(pro.get("ShowDate") or "").strip()
    m = re.search(r"(20\d{2})[/-](\d{1,2})[/-](\d{1,2})\s*(\d{1,2}:\d{2})?", raw)
    if not m:
        return "", ""
    day = "%s-%02d-%02d" % (m.group(1), int(m.group(2)), int(m.group(3)))
    return day, (m.group(4) or "")


def from_klc(url):
    """详情页有 'Tuesday, December 1, 2026 · 6:00 PM MYT'，直接吃这行的本地时间。
    JSON-LD 里的 startDate 是 UTC（10:00+00:00 其实等于 18:00 MYT），拿它当开演时间会差 8 小时，
    所以只在没有那行文本时才退回 startDate，并且只取时间不取日期。"""
    page = CS.fetch_text(url)
    if not page:
        return "", ""
    m = re.search(r"·\s*(\d{1,2}):(\d{2})\s*(AM|PM)\s*MYT", page, re.I)
    if not m:
        m = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)\s*MYT", page, re.I)
    if m:
        h = int(m.group(1)) % 12
        if m.group(3).upper() == "PM":
            h += 12
        day = ""
        dm = re.search(r'data-run-dates[^>]*>\s*([A-Z][a-z]{2}\s+\d{1,2},\s*20\d{2})', page)
        if dm:
            day, _ = CS.parse_kl_date(dm.group(1))
        return day, "%02d:%s" % (h, m.group(2))
    return "", ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    rows = [r for r in tcb_sink.fetch_all("concerts") if not r.get("show_time")]
    todo = []
    for r in rows:
        u = str(r.get("source_url") or "")
        if "macauticket.com" in u:
            todo.append(("macau", r))
        elif "klconcert.com" in u:
            todo.append(("klc", r))
    if args.limit:
        todo = todo[:args.limit]
    print("[time] 缺时间 %d 条，可补源 %d 条" % (len(rows), len(todo)))
    if not todo:
        return

    # 抓页面是瓶颈（海外站点单个 3~10 秒），串行 150 条要十几分钟，先并发取回再串行写库。
    def work(item):
        src, r = item
        url = str(r.get("source_url") or "")
        try:
            return item, (from_macau(url) if src == "macau" else from_klc(url))
        except Exception:
            return item, ("", "")

    got = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for item, (day, hhmm) in ex.map(work, todo):
            got.append((item, day, hhmm))
    print("[time] 抓取完成，%d 条拿到时间" % sum(1 for _, d, h in got if h))

    ok = fail = skip = 0
    for i, ((src, r), day, hhmm) in enumerate(got, 1):
        if not hhmm:
            skip += 1
            continue
        patch = {"show_time": hhmm}
        # 只有原本没日期的才用这里补，别覆盖采集器已经写好的 show_start
        if day and not r.get("show_start"):
            patch["show_start"] = day
            patch["show_date"] = day
        if args.dry_run:
            print("  [dry] %s %s %s" % (day or "-", hhmm, (r.get("title") or "")[:34]))
            ok += 1
            continue
        good, mod = tcb_sink.update_by_id("concerts", r["_id"], patch)
        if good:
            ok += 1
            print("  %d/%d %s %s %s" % (i, len(got), day or "-", hhmm, (r.get("title") or "")[:32]))
        else:
            fail += 1
            print("  写回失败 %s %s" % (r.get("id"), str(mod)[:60]))
    print("[time] 成功 %d，失败 %d，源里没时间 %d" % (ok, fail, skip))


if __name__ == "__main__":
    main()
