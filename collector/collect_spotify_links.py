#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
声向 SOUND VECTOR —— Spotify 公开链接 + 机器中文简介
====================================================
只存两类我们自己的东西：
  1) open.spotify.com 的公开链接（URL 字符串，指向艺人/曲目页面）
  2) 我们用规则模板写的中文标题 / 简介（摘抄榜单上的歌手+歌名）

刻意不做的（Spotify 条款红线）：
  - 不调用 Spotify Web API（不需要 token）
  - 不抓 Spotify 页面正文、曲目元数据、音频、封面、时长
  - 不把 Spotify 曲库建成可检索数据库
  - 只引用公开榜单（kworb.net 镜像）上出现的曲目ID拼回官方链接，
    属于「引用链接 + 自己的中文短评」，和正常用户分享歌曲链接等价。

数据源：kworb.net Spotify 六榜（global/us/jp/kr/hk/tw），
榜单行的 track 链接形如 ../track/0bYg9bo50gSsH3LtXe2SQn.html，
其中 22 位 ID 直接拼成 https://open.spotify.com/track/<ID>。

只在「相对上一轮快照发生变化」时产出（榜首易主 / 新歌进 Top5），
不把整份榜单每小时复制一遍。用独立的 _spotify_links_last.json 做对比，
由心跳 git add 持久化；不与 collect_charts 共用基线，避免互相覆盖。

用法：
  python collect_spotify_links.py --proxy 10808        # 指定代理
  python collect_spotify_links.py --proxy direct       # 云端直连
  python collect_spotify_links.py --days 14            # 只收近 N 天有变化的
  python collect_spotify_links.py --no-write           # 只产出不落盘
  python collect_spotify_links.py --selftest           # 自检
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import collect_global as cg  # noqa: E402

OUT_DIR = os.path.join(HERE, "out")
# 独立基线：collect_charts 会先跑并覆盖 _last_snapshot.json，若共用会出现
# 「读到的 prev 已是本轮、cur==prev 永远 0 条」。所以自己存一份，由心跳步骤
# git add 持久化到 runner（见 collect.yml 心跳）。
STATE = os.path.join(OUT_DIR, "charts", "_spotify_links_last.json")
SPOTIFY_CHARTS = [
    ("global", "Spotify 全球榜", "全球"),
    ("us", "Spotify 美国榜", "欧美"),
    ("jp", "Spotify 日本榜", "日本"),
    ("kr", "Spotify 韩国榜", "韩国"),
    ("hk", "Spotify 香港榜", "中国香港"),
    ("tw", "Spotify 台湾榜", "中国台湾"),
]
UA = cg.UA
TRACK_RE = re.compile(r"href=\"\.\./track/([A-Za-z0-9]{22})\.html\"", re.I)


def log(m):
    sys.stdout.write(str(m) + "\n")
    sys.stdout.flush()


def proxy_opener(proxy):
    """走 collect_global 现成的 fetch，不重复实现代理逻辑。"""
    return proxy


def fetch_chart(proxy, code, limit=20):
    """kworb 单榜 -> [{rank, artist, title, spotify_url}]。只取列表需要的字段。"""
    url = "https://kworb.net/spotify/country/%s_daily.html" % code
    html = cg.fetch(url, timeout=25, retry=1, headers={"User-Agent": UA})
    if not html or "Daily Chart" not in html:
        return []
    rows = re.findall(r"<tr>(.*?)</tr>", html, re.S)
    out = []
    for r in rows[1:limit + 1]:
        # 只从这一行里取 track ID，避免全局 findall 串行错位
        ids = TRACK_RE.findall(r)
        if not ids:
            continue
        tds = re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)
        cells = [re.sub(r"<[^>]+>", "", x).strip() for x in tds]
        if len(cells) < 3 or not cells[0].isdigit():
            continue
        at = cells[2]
        if " - " in at:
            artist, title = at.split(" - ", 1)
        else:
            artist, title = "", at
        if not title:
            continue
        out.append({
            "rank": int(cells[0]),
            "artist": artist.strip(),
            "title": title.strip(),
            "spotify_url": "https://open.spotify.com/track/" + ids[0],
        })
    return out


def capture(proxy):
    cur = {}
    for code, name, region in SPOTIFY_CHARTS:
        songs = fetch_chart(proxy, code)
        log("  %s: %d 首（含公开链接）" % (name, len(songs)))
        if songs:
            cur["spotify_" + code] = {
                "name": name, "region": region, "songs": songs,
            }
    return cur


def song_key(s):
    a = re.sub(r"[\s\W_]+", "", (s.get("artist") or "") + (s.get("title") or "")).lower()
    return a


def fmt_song(s):
    a, t = (s.get("artist") or "").strip(), (s.get("title") or "").strip()
    return (a + "《" + t + "》") if a and t else (t or a)


def build_article(s, chart_name, region, kind, rank_from=None):
    """规则模板生成中文标题/简介——摘抄歌手+歌名，不翻译、不调 LLM、不抓 Spotify。"""
    name = fmt_song(s)
    today = datetime.now().strftime("%Y-%m-%d")
    # 简介不重复塞链接：链接在 source_url 字段，卡片有跳转按钮。
    # 用户要求「摘抄个标题就行、不用那么严重」——中文短句 + 榜位说明足够。
    if kind == "new_no1":
        title = "%s 登顶%s" % (name, chart_name)
        summary = "%s榜首易主：%s 升至第 1 位，可在 Spotify 收听。" % (chart_name, name)
    elif kind == "new_entry":
        title = "%s 新歌空降%s Top 5" % (name, chart_name)
        summary = "%s最新榜单：%s 首次上榜即冲到第 %d 位，可在 Spotify 收听。" % (
            chart_name, name, s["rank"])
    else:  # big_climb
        title = "%s 飙升%d位冲入%s前十" % (name, rank_from - s["rank"], chart_name)
        summary = "%s：%s 排名由第 %d 位升至第 %d 位，可在 Spotify 收听。" % (
            chart_name, name, rank_from, s["rank"])
    return {
        "title": "%s - %s" % (s.get("artist"), s.get("title")),
        "title_cn": title,
        "summary": summary,
        "summary_cn": summary,
        "category": "gossip",
        "source": chart_name,
        "source_url": s["spotify_url"],   # 只存公开链接
        "publish_date": today,
        "tag": "流媒体榜",
        "is_brief": True,
        "region": region,
        "via": "spotify_links",
        "_spotify_kind": kind,
    }


def detect(cur, prev):
    """对比两轮快照，只产出榜首易主 / 新歌空降 Top5，避免重复刷屏。
    首轮无基线时产出每榜榜首各 1 条（6 条），让 24×7 第一天就有内容；
    之后靠 URL 去重，同一首歌不会重复入库。"""
    events = []
    if not prev:
        for key, info in cur.items():
            songs = info.get("songs", [])
            if songs:
                events.append(build_article(songs[0], info["name"], info["region"], "new_no1"))
        return events
    for key, info in cur.items():
        old = prev.get(key)
        if not old:
            continue
        old_songs = old.get("songs", [])
        new_songs = info.get("songs", [])
        if not old_songs or not new_songs:
            continue
        name, region = info["name"], info["region"]
        if song_key(old_songs[0]) != song_key(new_songs[0]):
            events.append(build_article(new_songs[0], name, region, "new_no1"))
        old_keys = {song_key(s) for s in old_songs}
        for s in new_songs[:5]:
            if song_key(s) not in old_keys:
                events.append(build_article(s, name, region, "new_entry"))
    # 同一首歌在多个榜空降：只留最高名次那条，避免刷屏
    seen, out = set(), []
    for e in events:
        k = song_key({"artist": e["title"].split(" - ")[0], "title": e["title"].split(" - ", 1)[-1]})
        if k in seen:
            continue
        seen.add(k)
        out.append(e)
    return out


def selftest():
    ok = fail = 0

    def ck(cond, label):
        nonlocal ok, fail
        if cond:
            ok += 1
        else:
            fail += 1
            print("FAIL:", label)

    ck(bool(TRACK_RE.search('<a href="../track/0bYg9bo50gSsH3LtXe2SQn.html">All I Want</a>')),
       "track ID 提取")
    sid = TRACK_RE.findall('<a href="../track/0bYg9bo50gSsH3LtXe2SQn.html">x</a>')[0]
    ck(sid == "0bYg9bo50gSsH3LtXe2SQn", "track ID 值")
    s = {"artist": "Mariah Carey", "title": "All I Want", "rank": 1,
         "spotify_url": "https://open.spotify.com/track/" + sid}
    a = build_article(s, "Spotify 全球榜", "全球", "new_no1")
    ck(a["source_url"] == "https://open.spotify.com/track/" + sid, "链接直达 Spotify")
    ck("Mariah Carey《All I Want》" in a["title_cn"], "中文标题摘抄歌手歌名")
    ck(a["is_brief"] is True and a["category"] == "gossip", "简讯字段")
    ck("可在 Spotify 收听" in a["summary_cn"] and "http" not in a["summary_cn"],
       "简介只提 Spotify 不重复塞链接")
    a2 = build_article(dict(s, rank=3), "Spotify 全球榜", "全球", "new_entry")
    ck("第 3 位" in a2["summary_cn"], "空降名次")
    ck(song_key(s) == song_key(dict(s, title=" All I Want ")), "歌曲身份归一化")
    print("Spotify 链接采集自检：%d 通过 / %d 失败" % (ok, fail))
    return fail == 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--proxy", default=None)
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        sys.exit(0 if selftest() else 1)

    os.makedirs(OUT_DIR, exist_ok=True)
    proxy = cg.detect_proxy(args.proxy)
    if proxy is None:
        log("终止：无可用网络通道")
        sys.exit(2)

    log("=== Spotify 公开链接采集 开始（代理 %s）==" % (proxy or "直连"))
    cur = capture(proxy)
    if not cur:
        log("警告：本轮未抓到榜单")
        sys.exit(1)

    prev = None
    if os.path.exists(STATE):
        try:
            with open(STATE, "r", encoding="utf-8") as f:
                prev = json.load(f)
        except Exception:
            prev = None

    articles = detect(cur, prev)
    log("本轮产出 %d 条（榜首易主 / 新歌空降，只含公开链接+中文简介）" % len(articles))

    if not args.no_write and articles:
        stamp = time.strftime("%Y%m%d_%H%M")
        path = os.path.join(OUT_DIR, "batch_spotify_%s.json" % stamp)
        payload = {
            "generated_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "count": len(articles), "articles": articles, "via": "spotify_links",
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        log("落盘 → %s" % path)
        print(path)
    # 状态滚动保存（即使 --no-write 也存，避免反复首轮刷 6 条榜首）
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump({"generated_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
                   "charts": cur}, f, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
