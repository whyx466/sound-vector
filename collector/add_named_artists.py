# -*- coding: utf-8 -*-
"""补用户点名但库里没有的歌手（2026-11-29）。

汤令山其实已经在库：name=Gareth.T、alias=汤令山，不重复加。
iTunes 只认艺名（薛之谦→Joker Xue、米津玄師→Kenshi Yonezu），所以 alias 要写清楚，
collect_art_images.best_art() 会拿 alias 再搜一次取头像。
"""
from datetime import datetime

import tcb_sink

NAMES = [
    ("薛之谦", "Joker Xue", "中国大陆", "cpop", 88),
    ("米津玄師", "Kenshi Yonezu", "日本", "jpop", 92),
    ("嵐", "ARASHI", "日本", "jpop", 86),
    ("King Gnu", "King Gnu", "日本", "jpop", 84),
    ("宇多田ヒカル", "Hikaru Utada", "日本", "jpop", 90),
]


def main():
    rows = tcb_sink.fetch_all("artists")
    have = set()
    for r in rows:
        for k in ("name", "alias"):
            v = str(r.get(k) or "").strip()
            if v:
                have.add(v.lower())
    smax, imax = tcb_sink.max_sort_and_id("artists")
    now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    add = []
    for name, alias, region, genre, hot in NAMES:
        if name.lower() in have or alias.lower() in have:
            print("已有，跳过：%s" % name)
            continue
        imax += 1
        smax += 1
        add.append({
            "id": imax,
            "name": name,
            "alias": alias,
            "region": region,
            "genre": genre,
            "summary": "%s（%s）" % (name, alias),
            "wiki_url": "",
            "hot": hot,
            "sort_order": smax,
            "created_at": now,
        })
        print("新增：%s / %s (id=%d)" % (name, alias, imax))
    if add:
        ok, err = tcb_sink.add_batch("artists", add)
        print("写入成功 %d，错误 %s" % (ok, err[:120]))


if __name__ == "__main__":
    main()
