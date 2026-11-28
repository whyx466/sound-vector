# -*- coding: utf-8 -*-
"""声向 · MusicBrainz 艺人对齐层（2026-11-29）

价值：给 artists 集合补权威字段——MBID、country、官方别名（含中文/日文）。
这些别名直接喂给 collect_art_images.py 的头像匹配（现在要靠手工 SEARCH_HINT
处理「米津玄师→Kenshi Yonezu」「五月天→Mayday」，MusicBrainz 能自动提供）。

实测（2026-11-29）：
  - MusicBrainz WS/2 本机直连可用（走代理反而偶发 busy 503），需规范 UA + 重试。
  - GET /ws/2/artist/<mbid>?inc=aliases&fmt=json 返回 name/country/aliases。
  - GET /ws/2/artist/?query=artist:<名>&fmt=json 按名字找 MBID（score 排序）。
  - 限流 1 次/秒，必须遵守。

用法：
  python align_musicbrainz.py --dry-run --limit 10
  python align_musicbrainz.py --limit 60          # 补前 60 个缺 mbid 的艺人
  python align_musicbrainz.py --only 米津玄师      # 单个艺人调试
  python align_musicbrainz.py --selftest
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

import tcb_sink

HERE = os.path.dirname(os.path.abspath(__file__))
MB = "https://musicbrainz.org/ws/2/"
UA = "SoundVector/1.0 (https://github.com/whyx466/sound-vector; soundvector@example.com)"
CACHE_FILE = os.path.join(HERE, "mb_cache.json")


def log(msg):
    print("[MB] %s" % msg, flush=True)


def load_cache():
    if not os.path.exists(CACHE_FILE):
        return {}
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_cache(c):
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=1)


def mb_get(path, params, retries=4):
    u = MB + path + "?" + urllib.parse.urlencode(params)
    for i in range(retries):
        try:
            req = urllib.request.Request(u, headers={
                "User-Agent": UA, "Accept": "application/json"})
            return json.loads(urllib.request.urlopen(req, timeout=25).read().decode("utf-8"))
        except Exception as e:
            if i == retries - 1:
                log("  请求失败 %s" % str(e)[:70])
                return None
            time.sleep(2.5 * (i + 1))
    return None


def search_mbid(name):
    """按名字找最可能的艺人 MBID，返回 (mbid, score, matched_name) 或 None。"""
    d = mb_get("artist/", {"query": "artist:" + name, "fmt": "json", "limit": 5})
    for a in (d or {}).get("artists") or []:
        score = int(a.get("score") or 0)
        if score >= 85:
            return a.get("id"), score, a.get("name", "")
    return None


def artist_detail(mbid):
    d = mb_get("artist/" + mbid, {"inc": "aliases", "fmt": "json"})
    if not d or not d.get("id"):
        return None
    aliases = []
    for a in d.get("aliases") or []:
        n = str(a.get("name") or "").strip()
        if n and n not in aliases:
            aliases.append(n)
    return {
        "name": d.get("name", ""),
        "country": d.get("country", ""),
        "type": d.get("type", ""),
        "begin": str(d.get("life-span", {}).get("begin") or "")[:4],
        "aliases": aliases[:12],
    }


def best_alias(detail, current_name):
    """挑一个最值得写进 alias 的官方别名：优先中文/日文，其次英文，别覆盖同名。"""
    if not detail:
        return ""
    zh = [a for a in detail["aliases"] if re.search(r"[\u4e00-\u9fff\u3040-\u30ff]", a)]
    if zh:
        return zh[0]
    for a in detail["aliases"]:
        if a and a.lower() != str(current_name).lower():
            return a
    return ""


def align_row(row, cache):
    name = str(row.get("name") or "").strip()
    if not name:
        return None
    if name in cache:
        hit = cache[name]
        if not hit:
            return None
    else:
        found = search_mbid(name)
        if not found:
            cache[name] = None
            save_cache(cache)
            return None
        mbid, score, matched = found
        detail = artist_detail(mbid)
        time.sleep(1.1)  # MB 限流 1/s（detail 已经一次请求，这里保险）
        hit = {"mbid": mbid, "score": score, "matched": matched, "detail": detail}
        cache[name] = hit
        save_cache(cache)
    detail = hit.get("detail") or {}
    patch = {}
    if not row.get("mbid"):
        patch["mbid"] = hit["mbid"]
    if not row.get("country") and detail.get("country"):
        patch["country"] = detail["country"]
    # 只在现有 alias 为空或与 name 相同时补官方别名，避免覆盖人工维护的别名
    cur_alias = str(row.get("alias") or "").strip()
    if (not cur_alias or cur_alias.lower() == name.lower()):
        a = best_alias(detail, name)
        if a:
            patch["alias"] = a
    return patch or None


def run(limit, only, dry_run):
    cache = load_cache()
    rows = tcb_sink.fetch_all("artists")
    if only:
        todo = [r for r in rows if only in str(r.get("name") or "")]
    else:
        todo = [r for r in rows if not r.get("mbid") and r.get("name")]
    todo = todo[:limit]
    log("artists %d 条，待对齐 %d 条（缓存 %d）" % (len(rows), len(todo), len(cache)))
    if dry_run:
        for r in todo[:12]:
            p = align_row(r, cache)
            log("  [dry] %-18s -> %s" % (r["name"], json.dumps(p, ensure_ascii=False) if p else "无匹配"))
            time.sleep(1.1)
        return
    ok = miss = fail = 0
    for i, r in enumerate(todo, 1):
        try:
            patch = align_row(r, cache)
        except Exception as e:
            patch = None
            log("  %s ERR %s" % (r.get("name"), str(e)[:60]))
        if not patch:
            miss += 1
        else:
            good, mod = tcb_sink.update_by_id("artists", r["_id"], patch)
            if good:
                ok += 1
                log("  %d/%d %-18s -> %s" % (i, len(todo), r["name"],
                    json.dumps(patch, ensure_ascii=False)))
            else:
                fail += 1
        if i % 20 == 0:
            log("  ...%d/%d（成功 %d 无匹配 %d 失败 %d）" % (i, len(todo), ok, miss, fail))
    log("[对齐] 完成：成功 %d，无匹配 %d，失败 %d" % (ok, miss, fail))


def selftest():
    ok = fail = 0
    def ck(c, label):
        nonlocal ok, fail
        if c: ok += 1
        else: fail += 1; print("  ✗", label)
    d = {"aliases": ["Gareth Tong", "汤令山", "Gareth.T"], "country": "HK"}
    ck(best_alias(d, "Gareth.T") == "汤令山", "优先中文别名")
    ck(best_alias({"aliases": ["Foo", "Bar"]}, "Foo") == "Bar", "英文别名兜底")
    ck(best_alias({"aliases": []}, "X") == "", "无别名返回空")
    print("MusicBrainz 对齐自检：%d 通过 / %d 失败" % (ok, fail))
    return fail == 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--only", default="", help="只处理名字含此串的艺人")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        sys.exit(0 if selftest() else 1)
    log("=== MusicBrainz 艺人对齐 开始 ===")
    run(args.limit, args.only, args.dry_run)


if __name__ == "__main__":
    main()
