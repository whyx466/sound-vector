# -*- coding: utf-8 -*-
"""把「有实质正文却被标成 is_brief=true」的稿子恢复成长篇（2026-11-29）。

用户要求：热门/重要的资讯不要一句话，要长篇内容。
数据库里绝大多数简讯原文就没正文（1711/1751），无法变长篇（不编造）；
但有一批稿件 body 已有 100+ 字真实正文、却因历史规则被标成简讯，
这类恢复 is_brief=false 后详情页就能显示正文，属实打实的内容升级。

用法：
  python restore_brief_to_long.py --dry-run
  python restore_brief_to_long.py --apply --min-body 100
"""
import argparse
import tcb_sink

MIN_BODY_DEFAULT = 100


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只预览（默认行为）")
    ap.add_argument("--apply", action="store_true", help="真正写库；默认只预览")
    ap.add_argument("--min-body", type=int, default=MIN_BODY_DEFAULT,
                    help="正文至少 N 字才恢复（默认 100，太短的恢复成长篇没意义）")
    args = ap.parse_args()

    rows = tcb_sink.fetch_all("articles")
    todo = [r for r in rows
            if r.get("is_brief") and len(str(r.get("body") or "").strip()) >= args.min_body]
    print("[restore] articles %d 条，可恢复长篇 %d 条（正文>=%d字）" %
          (len(rows), len(todo), args.min_body))
    for r in todo[:30]:
        print("  id=%s | body %d | %s" %
              (r.get("id"), len(str(r.get("body") or "")), str(r.get("title") or "")[:46]))

    if not args.apply:
        print("[restore] dry-run 结束，未写库")
        return 0

    ok = fail = 0
    for r in todo:
        minutes = max(1, min(9, len(str(r.get("body") or "")) // 350))
        good, mod = tcb_sink.update_by_id("articles", r["_id"], {
            "is_brief": False,
            "read_minutes": minutes,
        })
        if good:
            ok += 1
        else:
            fail += 1
            print("  写回失败 id=%s %s" % (r.get("id"), str(mod)[:80]))
    print("[restore] 完成：恢复长篇 %d，失败 %d" % (ok, fail))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
