# -*- coding: utf-8 -*-
"""云库全量备份：把 13 张表拉成 JSON + 生成可回灌的 restore.sql

为什么要有这个脚本
------------------
2026-11-21 用户发现 WorkBuddy 云服务资源点已用 81.5%（8154/10000），暂停后
「相关数据暂时保留 30 天」，逾期永久删除。库虽小（约 2.6 MB），但 1017 条资讯
和账号/收藏/历史是不可重建的，必须先有一份本地副本，再谈移库。

用法
----
    python backup_cloud.py                    # 全量备份到 备份/cloud-dump-<日期>/
    python backup_cloud.py --tables articles  # 只备份指定表
    python backup_cloud.py --dry-run          # 只统计行数，不写文件

输出
----
    <out>/<table>.json     原始行（select=*，分页拉全）
    <out>/dump.json        全部表合一的单文件，便于整体搬走
    <out>/restore.sql      TRUNCATE + INSERT，可直接灌进任何 Postgres
    <out>/manifest.json    每表行数、字节数、拉取时间——核对完整性用

注意
----
* 走 PostgREST（/.cloud/database/rest），只读，绝不 PATCH（WB_KEY 只有 INSERT 权限）。
* sv_ai_training 开了 RLS，anon 直连读不到，本脚本会标记 SKIP，由 RPC 单独取。
* 拉下来的 JSON 含 password_hash / token，属敏感数据，只放本地，别提交仓库。
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
try:
    import tcb_sink  # 正式库通道（微信云开发）
except Exception:  # pragma: no cover
    tcb_sink = None

DEFAULT_REST = "https://mp-api.app.workbuddy.host/.cloud/database/rest"

# 有数值 id、可直接用 tcb_sink.fetch_all 拉全的集合
TCB_TABLES = ("articles", "artists", "concerts", "entities")

# 表顺序：先主表后关联表，restore 时按此顺序 INSERT
TABLES = [
    "articles",
    "artists",
    "concerts",
    "entities",
    "search_queries",
    "suggestions",
    "users",
    "sv_accounts",
    "sv_users",
    "sv_favorites",
    "sv_history",
    "sv_audit_log",
]
RLS_TABLES = ["sv_ai_training"]  # 需要 RPC 才能读
PAGE = 500


def log(msg):
    sys.stdout.write(str(msg) + "\n")
    sys.stdout.flush()


def load_key():
    for path in (
        os.path.join(HERE, ".wb_key"),
        os.path.join(os.path.dirname(HERE), ".workbuddy", ".wb_key"),
    ):
        try:
            with open(path, "r", encoding="utf-8") as f:
                k = f.read().strip()
            if k:
                return k
        except Exception:
            pass
    return os.environ.get("WB_KEY", "").strip()


KEY = load_key()
REST = (os.environ.get("WB_REST_URL") or DEFAULT_REST).rstrip("/")


def fetch_page(table, offset, limit=PAGE):
    qs = urllib.parse.urlencode({"select": "*", "limit": limit, "offset": offset})
    url = "%s/%s?%s" % (REST, table, qs)
    req = urllib.request.Request(
        url,
        headers={"x-wb-webapp-access-key": KEY, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=40) as r:
        raw = r.read().decode("utf-8", "ignore")
    return json.loads(raw)


def fetch_table(table, quiet=False):
    """分页拉全。返回 (rows, err)。"""
    rows = []
    offset = 0
    while True:
        try:
            page = fetch_page(table, offset)
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "ignore")[:200]
            except Exception:
                pass
            return rows, "HTTP %s %s" % (e.code, body)
        except Exception as e:
            return rows, str(e)[:160]
        if not isinstance(page, list):
            return rows, "BAD_RESPONSE %s" % str(page)[:120]
        rows.extend(page)
        if len(page) < PAGE:
            break
        offset += PAGE
        if offset > 200000:  # 保险丝
            break
        time.sleep(0.05)
    if not quiet:
        log("  %-16s %5d 行" % (table, len(rows)))
    return rows, None


def sql_literal(v):
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (dict, list)):
        v = json.dumps(v, ensure_ascii=False)
    s = str(v).replace("'", "''")
    return "'" + s + "'"


def build_restore(dump, out_path):
    """生成 TRUNCATE + INSERT。列名按首行的 keys 推导，兼容各表字段差异。"""
    lines = [
        "-- 由 采集器/backup_cloud.py 生成，%s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "-- 回灌到任意 Postgres：psql -f restore.sql",
        "SET client_encoding = 'UTF8';",
        "BEGIN;",
        "",
    ]
    for table, rows in dump.items():
        if not rows:
            lines.append("-- %s: 无数据，跳过" % table)
            continue
        cols = list(rows[0].keys())
        collist = ", ".join('"%s"' % c for c in cols)
        lines.append("-- %s: %d 行" % (table, len(rows)))
        lines.append('TRUNCATE TABLE public."%s" CASCADE;' % table)
        batch = []
        for r in rows:
            vals = ", ".join(sql_literal(r.get(c)) for c in cols)
            batch.append("(%s)" % vals)
        # 单条 INSERT 最多 200 行，避免语句过长
        for i in range(0, len(batch), 200):
            chunk = batch[i:i + 200]
            lines.append(
                'INSERT INTO public."%s" (%s) VALUES\n%s\nON CONFLICT DO NOTHING;'
                % (table, collist, ",\n".join(chunk))
            )
        lines.append("")
    lines.append("COMMIT;")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return os.path.getsize(out_path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tables", default="", help="逗号分隔的表名，默认全部")
    ap.add_argument("--out", default="", help="输出目录")
    ap.add_argument("--dry-run", action="store_true", help="只统计行数")
    ap.add_argument("--sql", action="store_true", default=True, help="同时生成 restore.sql")
    args = ap.parse_args()

    if not KEY:
        log("!! 未找到 WB_KEY（采集器/.wb_key 或 .workbuddy/.wb_key）")
        return 2

    tables = [t.strip() for t in args.tables.split(",") if t.strip()] or TABLES
    out_dir = args.out or os.path.join(
        os.path.dirname(HERE), "备份", "cloud-dump-" + datetime.now().strftime("%Y-%m-%d")
    )

    log("备份目标：%s" % out_dir if not args.dry_run else "dry-run，不写文件")
    log("REST：%s" % REST)

    dump = {}
    manifest = {"created_at": datetime.now().isoformat(timespec="seconds"),
                "rest": REST, "tables": {}}

    for t in tables:
        rows, err = None, None
        # 2026-11-28：正式库已迁到微信云开发，WorkBuddy REST 端点恒返 402
        # DATABASE_RESOURCE_ISOLATED，走它会写出 0 行假备份。这几张有数值 id 的表
        # 改走 tcb_sink；sv_* 表没有 id 字段，仍走原通道（失败会如实标 error）。
        if t in TCB_TABLES:
            try:
                rows = tcb_sink.fetch_all(t)
            except Exception as e:
                err = "tcb: " + str(e)[:110]
        else:
            rows, err = fetch_table(t, quiet=args.dry_run)
        if err:
            log("  !! %-14s %s" % (t, err))
            manifest["tables"][t] = {"rows": len(rows or []), "error": err}
            continue
        dump[t] = rows
        manifest["tables"][t] = {"rows": len(rows)}

    for t in RLS_TABLES:
        if t in tables or not args.tables:
            log("  -- %-14s 开 RLS，需走 RPC，跳过（auto_train.py 可重建）" % t)
            manifest["tables"][t] = {"rows": None, "skipped": "RLS"}

    total = sum(len(v) for v in dump.values())
    log("合计 %d 行 / %d 张表" % (total, len(dump)))
    if args.dry_run:
        return 0

    os.makedirs(out_dir, exist_ok=True)
    for t, rows in dump.items():
        p = os.path.join(out_dir, t + ".json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=1)
        manifest["tables"][t]["bytes"] = os.path.getsize(p)

    # RLS 表（sv_accounts/favorites/history/audit_log/suggestions）匿名 key 只能读到空数组，
    # 那是「假成功」。若同目录已有 rls_tables.json（由管理层通道导出），合并进来并把行数标出来，
    # 否则 manifest 会显示 0 行，让人误以为这些表本来就是空的。
    rls_path = os.path.join(out_dir, "rls_tables.json")
    if os.path.exists(rls_path):
        with open(rls_path, "r", encoding="utf-8") as f:
            rls = json.load(f)
        for t, rows in rls.items():
            dump[t] = rows
            manifest["tables"][t] = {"rows": len(rows), "source": "rls_tables.json"}
        log("合并 RLS 表 %d 张（来自 rls_tables.json）" % len(rls))

    p = os.path.join(out_dir, "dump.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(dump, f, ensure_ascii=False)
    manifest["dump_bytes"] = os.path.getsize(p)

    sql_bytes = build_restore(dump, os.path.join(out_dir, "restore.sql"))
    manifest["restore_bytes"] = sql_bytes

    with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)

    log("dump.json %.1f KB，restore.sql %.1f KB" % (manifest["dump_bytes"] / 1024.0,
                                                    sql_bytes / 1024.0))
    log("完成：%s" % out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
