# -*- coding: utf-8 -*-
"""从本地备份生成小程序内置的资讯快照

为什么要有这个
--------------
2026-11-21：云服务资源点用掉 81.5%，暂停后资讯列表/详情全部取不到，小程序只剩空壳。
数据只有 1.9 MB、一千来条，完全可以打一份快照进代码包——云挂了、欠费了、断网了，
用户照样能翻资讯。这条路径不花任何云额度，也是唯一"永不停止"的兜底。

快照内容
--------
列表字段（不含 body，因为 body 占体积的九成且详情页可跳原文）。
字段名与库列一一对应，前端 fromRow() 可直接吃，不需要额外适配层。

体积控制（2026-11-21 实测，全部按紧凑 JSON 算）
--------
    lean 全量 1025 条            797 KB
    lean 全量 + 正文（292 篇有文） 956 KB   ← 正文一共只占 156 KB
    上传后主包 ≈ 881 - 332 + 956 = 1.46 MB（上限 2 MB）

正文比想象中便宜得多（九成文章是简讯，body 为空），所以默认就给全量 + 正文：
打开小程序一次都不读云，照样能翻完 1025 条、292 篇有全文。
内容更新靠重新生成本文件 + 上传体验版（免费、不审核），几分钟的事。

用法
----
    python gen_snapshot.py                 # 默认全量 + 正文
    python gen_snapshot.py --limit 400     # 只要最近 400 条（更省包体）
    python gen_snapshot.py --no-body       # 不带正文（详情页给摘要 + 原文链接）
    python gen_snapshot.py --dump <路径>    # 指定 dump.json
"""
import argparse
import glob
import json
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT = os.path.join(ROOT, "音乐资讯小程序", "data", "snapshot.js")

# 与 utils/articles.js 的 COLUMNS 对齐（去掉 body）。
# 键名保持库列原名，前端 fromRow 直接消费，不做二次映射。
KEEP = [
    "id", "category", "title", "summary", "source", "source_url", "tag",
    "publish_date", "featured", "sort_order", "created_at", "region", "entity_ids",
    "is_brief", "concert_ids", "artist_ids", "view_count", "external_heat",
    "verify_status", "cross_source_count",     "title_cn", "summary_cn",
    # 2026-11-29：原文页抓来的头图（云存储 fileID），一句话简讯不会写这个字段
    "image",
]
# 这些值等于默认值时直接省略，能省约 15% 体积
FALSY = (None, "", [], 0, False)

# 演出 / 歌手：这两张表 79 + 255 行、约 138 KB，是文章改成包内读取之后
# 唯一还会在冷启动被整表读的东西。一起打进包，首装才真正是 0 行返回。
CONCERT_KEEP = [
    "id", "title", "artist", "category", "region", "city", "venue", "show_date",
    "price_range", "ticket_url", "ticket_platform", "sale_status", "source_url",
    "artist_ids", "sort_order",
    # 2026-11-28：海报（云存储 fileID）与场次字段必须进包，
    # 否则首屏走包内快照时海报永远不显示（只在下拉刷新后才出现）。
    "poster", "show_start", "show_date_note", "show_time", "external_id",
    # poster_thumb 不单独带：采集时两者是同一个 fileID，前端 concertFromRow 有
    # `posterThumb: row.poster_thumb || row.poster` 兜底，带上等于重复 278 份字符串。
]
ARTIST_KEEP = [
    "id", "name", "alias", "region", "genre", "summary", "wiki_url", "hot", "sort_order",
    "avatar",  # 2026-11-29：歌手头像，KTV 式圆头像；没抓到走文字首字兜底
]


def latest_dump():
    pats = sorted(glob.glob(os.path.join(ROOT, "备份", "cloud-dump-*", "dump.json")))
    return pats[-1] if pats else ""


def log(m):
    sys.stdout.write(str(m) + "\n")
    sys.stdout.flush()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dump", default="", help="dump.json 路径，默认取最新备份")
    ap.add_argument("--limit", type=int, default=0, help="取最新 N 条；0 = 全量（默认）")
    ap.add_argument("--no-body", action="store_true", help="不打包正文（详情页只给摘要 + 原文链接）")
    ap.add_argument("--body-limit", type=int, default=0,
                    help="只给最新 N 条带正文，其余不带（0=全部带）。控制主包体积用")
    ap.add_argument("--no-local", action="store_true",
                    help="不并入 备份/local-store 的本地增量（只用 dump）")
    ap.add_argument("--out", default=OUT)
    args = ap.parse_args()

    path = args.dump or latest_dump()
    if not path or not os.path.exists(path):
        log("!! 找不到 dump.json，先跑 python backup_cloud.py")
        return 2

    with open(path, "r", encoding="utf-8") as f:
        dump = json.load(f)
    rows = dump.get("articles") or []
    if not rows:
        log("!! dump 里没有 articles")
        return 2

    # 本地增量（2026-11-23）：云库隔离期间采集器用 `cloud_writer.py --local` 写进
    # 备份/local-store/articles.json 的新稿，默认并进快照——否则包内永远是备份那天为止的内容。
    incr_path = os.path.join(ROOT, "备份", "local-store", "articles.json")
    added = 0
    if not args.no_local and os.path.exists(incr_path):
        try:
            with open(incr_path, "r", encoding="utf-8") as f:
                inc = json.load(f)
            inc = inc.get("articles") if isinstance(inc, dict) else inc
            if isinstance(inc, list) and inc:
                # 按 id 索引基线：增量里同 id 的行当作「覆盖补丁」（只覆盖非空字段），
                # 不同 id 的当作新稿追加。这样本地库既能加新内容，也能修错译/补漏翻，
                # 不用回头去改 dump（dump 是灾难恢复基线，应当保持原样）。
                by_id = {str(r.get("id")): r for r in rows}
                seen_url = {(r.get("source_url") or "").strip() for r in rows}
                blank = (None, "", [], 0, False)
                for r in inc:
                    rid = str(r.get("id"))
                    if rid in by_id:
                        target = by_id[rid]
                        for k, v in r.items():
                            if v in blank:
                                continue
                            if k in ("id", "sort_order"):
                                continue
                            target[k] = v
                        continue
                    u = (r.get("source_url") or "").strip()
                    # 榜单事件用滚动榜单页当 source_url（kworb/QQ/网易云等），同一链接
                    # 不同小时的榜首易主是不同新闻，不能按 URL 去重；其余稿件照旧去重。
                    is_chart = r.get("tag") == "流媒体榜"
                    if u and u in seen_url and not is_chart:
                        continue
                    if not is_chart:
                        seen_url.add(u)
                    by_id[rid] = r
                    rows.append(r)
                    added += 1
                log("并入本地增量 %d 条（库内 %d 条）" % (added, len(inc)))
        except Exception as e:
            log("!! 本地增量读取失败（%s），本次只用备份数据" % str(e)[:80])

    # sort_order 越大越新（与前端 orderBy 一致）；缺 sort_order 时退回 created_at
    def key(r):
        so = r.get("sort_order")
        try:
            return (float(so) if so is not None else 0.0,
                    str(r.get("created_at") or ""))
        except (TypeError, ValueError):
            return (0.0, str(r.get("created_at") or ""))

    rows = sorted(rows, key=key, reverse=True)
    if args.limit and args.limit > 0:
        rows = rows[:args.limit]

    with_body = not args.no_body
    out = []
    for idx, r in enumerate(rows):
        # 正文只给最新 N 条：整包体积的大头就是 body，全带上 1400 条会顶穿 2MB 主包。
        # 旧稿不带 body，前端点进详情再走云端补（bodyPending 逻辑本来就有兜底）。
        keep_body = with_body and (args.body_limit <= 0 or idx < args.body_limit)
        keys = KEEP + (["body"] if keep_body else [])
        item = {}
        for k in keys:
            v = r.get(k)
            if v in FALSY and not (k == "id"):
                continue
            # 长文本裁一下：摘要超过 240 字时前端也只显示两行。正文不裁——那是要读的。
            if k in ("summary", "summary_cn") and isinstance(v, str) and len(v) > 240:
                v = v[:240]
            item[k] = v
        out.append(item)

    payload = {
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "source": "cloud-dump:" + os.path.basename(os.path.dirname(path)),
        "total": len(out),
        "withBody": with_body,
        "articles": out,
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write("// 由 采集器/gen_snapshot.py 生成，勿手改。\n")
        f.write("// 云端取不到数据时，前端回落到这份内置快照；含正文时可离线读全文。\n")
        f.write("module.exports = " + body + ";\n")

    kb = os.path.getsize(args.out) / 1024.0
    log("快照 %d 条（%s）→ %s" % (len(out), "含正文" if with_body else "不含正文", args.out))
    log("体积 %.1f KB；时间跨度 %s ~ %s" % (
        kb, str(out[-1].get("created_at"))[:10], str(out[0].get("created_at"))[:10]))
    if kb > 1200:
        log("!! 超过 1200 KB，主包会吃紧（上限 2 MB），建议 --limit 调小或 --no-body")

    # 演出 / 歌手一起打包：启动直接读，0 请求 0 资源点。
    def pick(r, keep):
        return dict((k, r.get(k)) for k in keep if r.get(k) not in FALSY or k == "id")

    concerts = dump.get("concerts") or []
    artists = dump.get("artists") or []

    def pick_artist(r):
        d = pick(r, ARTIST_KEEP)
        # 歌手简介在列表里只显示两行，整段带进包纯属浪费（341 个歌手能省几十 KB）
        s = d.get("summary")
        if isinstance(s, str) and len(s) > 120:
            d["summary"] = s[:120]
        return d

    stage = {
        "generatedAt": payload["generatedAt"],
        "concerts": [pick(r, CONCERT_KEEP) for r in concerts],
        "artists": [pick_artist(r) for r in artists],
    }
    stage_body = json.dumps(stage, ensure_ascii=False, separators=(",", ":"))
    stage_out = os.path.join(os.path.dirname(args.out), "stage.js")
    with open(stage_out, "w", encoding="utf-8") as f:
        f.write("// 由 采集器/gen_snapshot.py 生成，勿手改。\n")
        f.write("// 演出与歌手的包内快照：启动时直接读，不花资源点；下拉刷新才更新。\n")
        f.write("module.exports = " + stage_body + ";\n")
    log("演出 %d 条 / 歌手 %d 条 → %s（%.1f KB）" % (
        len(concerts), len(artists), stage_out, os.path.getsize(stage_out) / 1024.0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
