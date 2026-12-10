#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
声向 SOUND VECTOR —— 云端写库器
================================
把采集器/榜单脚本的产出写入 WorkBuddy 云数据库，供 GitHub Actions 等外部节点调用，
不依赖 WorkBuddy 桌面端与 MCP。

鉴权与权限（2026-11-19 实测）
--------------------------
- 端点：https://mp-api.app.workbuddy.host/.cloud/database/rest
- 头：x-wb-webapp-access-key: wbpk_...（小程序公钥，只读+受限插入）
- anon 只有 SELECT + 受限 INSERT（策略 articles_insert_collector）：
  只能插入 featured=false、title 4–200 字、source_url 以 http 开头、
  publish_date 不晚于今天、sort_order<100000、category 在白名单内的行。
  不能 UPDATE / DELETE / 置顶。所以本脚本只做插入，且必须先自行去重。

去重
----
articles 表没有 source_url 唯一索引，因此先拉云端现有 source_url + title，
归一化后比对，已存在的跳过。写入用逐条 POST（批量数组若被网关拒绝会自动降级）。

用法
----
  python cloud_writer.py                      # 自动找最新的 batch/events 文件
  python cloud_writer.py --batch out/batch_x.json --events out/charts/events_y.json
  python cloud_writer.py --dry-run            # 只统计不写入
"""

from datetime import datetime, timezone, timedelta
import re

# created_at 一律写显式北京时间。GitHub runner 在 UTC 区，datetime.now() 会写 UTC
# 却不带标记，前端 new Date() 按本地(北京)解析就差 8 小时（2026-12-01 用户反馈）。
# 规则：缺省/纯日期/零点 → 当前北京时间；naive 串按 UTC 解释后 +8；带时区串转北京；
# 未来时间 → 拉回当前。输出一律 "%Y-%m-%dT%H:%M:%S+08:00"。
def _normalize_created_at(raw):
    _BJ = timezone(timedelta(hours=8))
    _now_bj = datetime.now(_BJ)
    _fmt = lambda d: d.strftime("%Y-%m-%dT%H:%M:%S+08:00")
    s = str(raw or "").strip()
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        s += "T12:00:00"
    if not s or s.endswith("T00:00:00") or len(s) < 19:
        return _fmt(_now_bj)
    core = s[:19]
    try:
        dt = datetime.strptime(core, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return _fmt(_now_bj)
    m = re.search(r"(Z|[+-][0-9]{2}:?[0-9]{2})$", s)
    if m:
        z = m.group(1)
        if z == "Z":
            dt = dt.replace(tzinfo=timezone.utc).astimezone(_BJ).replace(tzinfo=None)
        else:
            sign = 1 if z[0] == "+" else -1
            digits = z[1:].replace(":", "")
            off = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:4])))
            dt = dt.replace(tzinfo=off).astimezone(_BJ).replace(tzinfo=None)
    else:
        dt = dt.replace(tzinfo=timezone.utc).astimezone(_BJ).replace(tzinfo=None)
    if dt > _now_bj.replace(tzinfo=None):
        return _fmt(_now_bj)
    return _fmt(dt.replace(tzinfo=None))

import argparse
import glob
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

import distill

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "out")
CHART_DIR = os.path.join(OUT_DIR, "charts")


def _hot_names():
    """热门歌手名集合（release_artists.json 重点艺人）：命中者不压成一句话。
    2026-11-29 用户要求「热门/重要的不要一句话，要长篇」。只读本地名单，0 网络请求。"""
    d = load_json(os.path.join(HERE, "release_artists.json")) or {}
    out = set()
    for a in (d.get("artists") or []):
        for k in ("name", "alias"):
            v = str(a.get(k) or "").strip()
            if len(v) >= 2:
                out.add(v.lower())
    return out

REST = os.environ.get("WB_REST_URL", "https://mp-api.app.workbuddy.host/.cloud/database/rest").rstrip("/")
# 不硬编码：本机用 WB_KEY 环境变量或 .wb_key 文件；公开仓库由 GitHub Secrets 注入。
def _load_key():
    k = os.environ.get("WB_KEY", "").strip()
    if k:
        return k
    for p in (os.path.join(HERE, ".wb_key"),
              os.path.join(os.path.dirname(HERE), ".workbuddy", ".wb_key")):
        try:
            with open(p, "r", encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            continue
    return ""


KEY = _load_key()

VALID_CATEGORIES = {
    "game", "kpop", "jpop", "cpop", "vocal", "west", "globalpop", "folk",
    "heritage", "guofeng", "electro", "hiphop", "funk", "blues", "rock",
    "classical", "musical", "ost", "industry", "report", "history",
    "gossip", "greaterchina", "campus", "exam",
}

# 非音乐内容硬过滤（与自动化任务的内容审核红线一致，脚本层再兜一道）
# 2026-11-19 补：NME/Soompi 这类"音乐垂媒"现在也发小游戏攻略、剧集预告，
# 之前靠域名白名单直接放行，导致 Wordle 答案、韩剧预告混进音乐库。
# 纯游戏稿硬拦（2026-12-10 用户投诉：GTA VI 重大更新稿混进「世界流行」栏）。
# 旧 NON_MUSIC_PAT 只认 GTA 6 不认罗马数字 GTA VI，且摘要提到《The Album》
# 会触发音乐豁免。这里改为只看标题、摘要不参与判定，且音乐词优先放行：
# 标题同时命中游戏主体 + 游戏事件、且没有任何音乐词，才判为纯游戏稿拒收。
GAME_SUBJECT_PAT = re.compile(
    r"\bGTA\s*(?:VI|6|5|IV)\b|\bGrand Theft Auto\b|侠盗猎车|"
    r"\bFortnite\b|\bMinecraft\b|\bRoblox\b|\bCall of Duty\b|\bCOD\b|"
    r"\bValorant\b|\bLeague of Legends\b|\bApex Legends\b|\bElden Ring\b|"
    r"\bPlayStation\b|\bXbox\b|\bNintendo\b|\bSwitch\b|"
    r"\bSteam\b|\bEpic Games\b|\bBlizzard\b|\bRiot\b(?!\s*Games)|"
    r"游戏(?:更新|补丁|发售|上线|版本|赛季|攻略|实机|测评|预告|彩蛋)",
    re.I)
GAME_EVENT_PAT = re.compile(
    r"atualiza|actualiza|update|patch|补丁|更新|新版本|版本更新|"
    r"上线|发售|发售日|release|launch|\bDLC\b|season\s?\d|赛季|"
    r"修复|bug|漏洞|攻略|通关|彩蛋|玩法|地图|角色|"
    r"gameplay|trailer|预告|实机|测评|评分|"
    r"veja o que muda|看看有哪些变化|重大变化",
    re.I)
# 标题里只要出现这些，就是真音乐稿（原声带派对、虚拟乐队出道、GTA 电台音乐），放行。
GAME_MUSIC_PAT = re.compile(
    r"soundtrack|原声|配乐|\bost\b|album|专辑|專輯|\bsongs?\b|歌曲|新歌|single|"
    r"music|音乐|音樂|concert|演唱会|演唱會|巡演|\btour\b|festival|"
    r"\bband\b|乐队|樂團|singer|歌手|rapper|composer|作曲|"
    r"virtual (?:band|idol|group)|grupo virtual|虚拟(?:乐队|偶像|歌手)|"
    r"release party|试听|试听会|debut|出道|\bMV\b|music video|"
    r"songwriter|\bcharts?\b|榜单",
    re.I)


def is_pure_game(title):
    t = title or ""
    return bool(GAME_SUBJECT_PAT.search(t) and GAME_EVENT_PAT.search(t)
                and not GAME_MUSIC_PAT.search(t))


NON_MUSIC_PAT = re.compile(
    r"\b(GTA\s?6|game ?play|gaming|playstation|xbox|nintendo|esports?|"
    r"wordle|quordle|connections answers|strands hints|nyt games|crossword|"
    r"hints? (and )?(answers? )?for today|"
    r"玩家|游戏评分|发售日|抢玩|改区|销量榜)\b", re.I)

# 体育/摔角/赛事类硬拦（2026-11-29 用户投诉：「音乐哪来的 WWE」）。
# Billboard 等音乐垂媒的 /culture/ 栏目会发 WWE 观赛指南、NFL 比赛前瞻，
# 靠域名白名单全放了进来。这些与音乐无关，标题点名即拒。
SPORT_NON_MUSIC_PAT = re.compile(
    r"\bWWE\b|\bAEW\b|\bUFC\b|\bMMA\b|\bNXT\b|wrestl(?:ing|er|emanias?)|"
    r"boxing (?:match|fight|card)|title fight|undisputed championship|"
    r"\bNFL\b\s+(?:game|match|thanksgiving)|"
    r"\bNBA\b\s+(?:game|match|finals)|"
    r"\bNHL\b|\bMLB\b|national dog show|dog show|"
    r"摔角|職業摔角|职业摔角|拳击赛|格斗赛|综合格斗",
    re.I)

# 观看方式/购票指南类：这类稿子本质是带货软文（"点这里订阅才能看"），
# 不是音乐资讯。标题命中且通篇没有演出/唱片事实时拒录。
WATCH_GUIDE_PAT = re.compile(
    r"where to watch|how to watch|watch live|live online|"
    r"livestream(?:ing)? (?:guide|free)|stream(?:ing)? (?:it )?(?:free|online)|"
    r"在线免费观看|免费在线观看|在哪里免费观看|如何在线观看|观看指南|"
    r"直播观看指南|观看(?:的)?正确方式|哪里(?:可以)?(?:在线)?购买",
    re.I)
# 豁免：明确是音乐演出/唱片本体，不是"怎么收看电视"的软文。
WATCH_GUIDE_EXEMPT_PAT = re.compile(
    r"concert|演唱会|演唱會|音乐节|音樂節|音乐剧|音乐剧|album|专辑|專輯|"
    r"vinyl|黑胶|single release|新歌|新专辑|巡演|tour\b|festival lineup",
    re.I)

# 音乐事件豁免：标题点明是演出/唱片本体时，即便夹在体育赛事或购物栏目里也保留。
# （U2 在 NFL 中场秀献唱、K-pop 巡演门票开售、音乐纪录片上线，都是音乐资讯。）
MUSIC_EVENT_EXEMPT_PAT = re.compile(
    r"concert|演唱会|演唱會|巡演|巡迴|演出|表演|perform|驻场|駐場|residency|"
    r"音乐节|音樂節|音乐剧|halftime|中场秀|中場秀|"
    r"live (?:stream|show|set|concert)|现场直播|現場直播|"
    r"\btour\b|album|专辑|專輯|single|单曲|單曲|唱片|vinyl|黑胶|"
    r"awards?|颁奖|頒獎|documentary|纪录片|紀錄片|"
    r"festival lineup|line-?up",
    re.I)

# 电商促销/订阅折扣：黑五耳机、流媒体订阅、有声书、DAW 插件优惠，
# 全都不是资讯。只认明确的促销词，不碰 "deal/agreement"（授权协议类产业新闻）。
DEAL_PAT = re.compile(
    r"black friday|cyber monday|prime day|"
    r"promo code|coupon code|discount code|streaming deal|"
    r"优惠券|促销码|折扣|立减|省\s*\d+\s*%|节省\s*\d+\s*%|低至\s*\d+\s*折|"
    r"订阅优惠|订阅降价|订阅折扣|会员优惠",
    re.I)
# 唱片/演出类促销仍可能是音乐内容（如 Record Store Day 黑五黑胶盘点）。
DEAL_EXEMPT_PAT = re.compile(
    r"唱片|黑胶|vinyl|record store day|专辑|專輯|album|concert|演唱会|巡演|音乐节",
    re.I)

# 舞台/文学类干扰：BroadwayWorld、Slipped Disc 这类站既发音乐剧也发话剧、
# 书评与文学节，光靠域名放行会混进「莎士比亚戏剧节」「诗人谈书」。
# 这里点名拦截，标题命中就直接不收（正文里出现不算，避免误杀音乐剧稿件）。
STAGE_NON_MUSIC_PAT = re.compile(
    r"莎士比亚|shakespeare|话剧|話劇|舞台剧《|戏剧节|戲劇節|戏剧评论|"
    r"诗人|詩人|诗集|詩集|书评|書評|文学节|文學節|"
    r"\bplayhouse\b|book festival|poet\b",
    re.I)

# 与上面配套的豁免项：同一标题里出现了这些，说明确实是音乐类演出报道。
STAGE_EXEMPT_PAT = re.compile(
    r"音乐剧|音樂劇|musical\b|歌剧|歌劇|opera\b|concert|演唱会|演唱會|"
    r"交响|交響|symphony|ballet|芭蕾|音乐节|音樂節|festival lineup",
    re.I)

# 攻略/游戏/体育栏目的路径，即便来源是音乐媒体也不收。
# 攻略/游戏/体育/带货栏目的路径，即便来源是音乐媒体也不收。
# Billboard 的 /culture/product-recommendations/ 是联盟营销栏目（WWE 观赛指南、
# 黑五耳机优惠都挂在这里），2026-11-29 加，从 URL 层就挡掉。
NON_MUSIC_URL_PAT = re.compile(
    r"/(gaming-guides?|game-guides?|wordle|connections|crossword)/|"
    r"product-recommendations?/|/(?:deals?|shopping|shop)/|"
    r"/(?:nfl|nba|nhl|mlb|wwe|ufc)/", re.I)

# 严格模式：云端没有 LLM 审核，靠"必须出现音乐强关键词 或 来自音乐垂媒"来守质量。
# 只在标题+摘要都看不出音乐相关性、且来源不是音乐媒体时拒绝，避免误杀演出/产业稿。
MUSIC_PAT = re.compile(
    r"music|musical|album|song|single|track|tour|concert|festival|band\b|singer|"
    r"rapper|producer|composer|orchestra|opera|soundtrack|remix|debut|chart|"
    r"billboard|grammy|cma\b|eurovision|coachella|glastonbury|vma\b|"
    r"spotify|vinyl|remaster|duet|mixtape|ep\b|lp\b|"
    r"音乐|专辑|单曲|歌曲|演唱会|音乐节|交响|歌剧|音乐剧|原声|配乐|歌手|"
    r"乐队|作曲|编曲|榜单|巡演|现场|唱片|金曲|歌迷|乐评|声乐|民乐|戏曲",
    re.I)

# 纯音乐垂直媒体：来自这些域名的一律放行（它们不会发纯游戏/体育/影视新闻）。
# 注意不要把 NME、Soompi、Variety、Rolling Stone 放进来——它们同时发游戏攻略与影视稿。
MUSIC_DOMAINS = {
    "billboard.com", "musicbusinessworldwide.com", "digitalmusicnews.com",
    "completemusicupdate.com", "musically.com", "pitchfork.com", "stereogum.com",
    "spin.com", "brooklynvegan.com", "djmag.com",
    "pollstar.com", "operanews.com", "hypebot.com",
}

# 一手来源：机构/公司/平台官网。这些域名上的公告就是原始出处，可直接 verified。
OFFICIAL_DOMAINS = {
    "ifpi.org", "riaa.com", "cisac.org", "soundexchange.com", "ascap.com",
    "bmi.com", "prsformusic.com", "ppluk.com", "sacem.fr", "gema.de",
    "jasrac.or.jp", "komca.or.kr", "mcsc.com.cn", "capa.com.cn",
    "chnmusic.org.cn", "cnosonline.com", "cflac.org.cn", "ihchina.cn",
    "spotify.com", "apple.com", "ticketmaster.com", "livenation.com",
    "damai.cn", "cityline.com", "kktix.com", "cotaiticketing.com",
    "umusic.com", "sonymusic.com", "wmg.com", "universal-music.com",
    "gov.cn", "copyright.gov", "europa.eu",
    # 音乐平台官方发行页：专辑/单曲在该平台上线本身就是一手事实（2026-11-27 加）。
    # 注意必须放在 WEAK_DOMAINS 通配的 163.com/qq.com 之前判，否则会被误标 suspect。
    "music.163.com", "y.qq.com", "songsearch.kugou.com", "www.kugou.com",
}

# 平台一手发行页：这些路径是「艺人/专辑/单曲」本身，而非聚合首页。
PLATFORM_RELEASE_PAT = re.compile(
    r"^https?://(music\.163\.com/(album|artist|song)/|y\.qq\.com/|www\.kugou\.com/)",
    re.I)

# 弱来源：自媒体、聚合、UGC。不能作为唯一依据，进库也标 suspect 并显示"待核实"。
WEAK_DOMAINS = {
    "mp.weixin.qq.com", "baijiahao.baidu.com", "toutiao.com", "zhihu.com",
    "weibo.com", "douban.com", "kuaishou.com", "douyin.com", "bilibili.com",
    "sohu.com", "163.com", "qq.com", "sina.com.cn", "ifeng.com",
}

# 待核实措辞：非一手来源出现这些词，又没有一手出处，多半是传言，直接不收
RUMOR_PAT = re.compile(
    r"网传|疯传|据传|传闻|爆料|知情人|内部消息|疑似|被曝|"
    r"rumou?r|reportedly|allegedly", re.I)

# 首页 / 栏目页 / 分页 / 搜索页：读者点进去看不到这条新闻，等于无法核对
LISTING_PAT = re.compile(
    r"/(category|categories|tag|tags|topic|topics|channel|section|archive|"
    r"search|author|column|topics?)(/|$)", re.I)


def link_grade(url):
    """判断链接精度：article 直达单篇 / listing 首页或栏目页 / none 无有效链接。

    首页、栏目页、分页、搜索页打开后看不到这条新闻本身，读者没法核对，
    因此不算合格原文链接：内容照样保留，但降级为 suspect 并写明原因。
    """
    m = re.match(r"^https?://([^/?#]+)([^?#]*)", url or "", re.I)
    if not m:
        return "none"
    path = (m.group(2) or "").rstrip("/")
    if not path:
        return "listing"
    if LISTING_PAT.search(path) or re.search(r"/page/\d+$", path, re.I):
        return "listing"
    return "article"


def link_note(url):
    """给前端看的一句话说明，写清链接为什么不够准。"""
    grade = link_grade(url)
    if grade == "listing":
        return "来源链接只到首页或栏目页，未直达单篇，需检索标题核对原文"
    if grade == "none":
        return "来源链接缺失或格式无效"
    return ""


def _in(host, domains):
    return any(host == d or host.endswith("." + d) for d in domains)


def verify_fields(url, title):
    """按来源等级给出可信度三字段。脚本不联网，只做等级判定，不冒充已核实。

    - 一手官网 / 音乐垂媒原文 → verified, count=1（该媒体的原创报道即一手）
    - 弱来源（聚合、自媒体、UGC）→ suspect，前端显示"待核实"
    - 其他未知域名 → unverified，留给每小时自检联网核实
    """
    host = _domain(url)
    # 平台一手发行页优先判：即使域名的父域（163.com/qq.com）在弱来源里，
    # 专辑页本身是平台官方发布，算一手，不能标 suspect。
    if PLATFORM_RELEASE_PAT.match(url or ""):
        return {"verify_status": "verified", "cross_source_count": 1,
                "verify_note": "音乐平台官方发行页（%s）" % host}
    if _in(host, OFFICIAL_DOMAINS):
        return {"verify_status": "verified", "cross_source_count": 1,
                "verify_note": "机构/平台官网发布（%s），脚本判定一手" % host}
    if _in(host, MUSIC_DOMAINS):
        return {"verify_status": "verified", "cross_source_count": 1,
                "verify_note": "音乐媒体原创报道（%s）" % host}
    if _in(host, WEAK_DOMAINS):
        return {"verify_status": "suspect", "cross_source_count": 0,
                "verify_note": "聚合/自媒体来源（%s），未回溯一手" % host}
    return {"verify_status": "unverified", "cross_source_count": 0, "verify_note": ""}


def log(msg):
    print("[写库] " + msg, flush=True)


def _req(method, path, body=None, extra_headers=None):
    url = REST + path
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    hd = {
        "x-wb-webapp-access-key": KEY,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Prefer": "return=representation",
    }
    if extra_headers:
        hd.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=hd, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode("utf-8", "ignore")
            return r.status, (json.loads(raw) if raw.strip() else [])
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "ignore")
        return e.code, raw[:400]
    except Exception as e:
        return 0, str(e)[:200]


def norm_title(t):
    return re.sub(r"[\s\W_]+", "", (t or "")).lower()


def norm_url(u):
    """归一化 source_url 用于去重。

    普通链接剥掉查询串与尾斜杠即可；但公众号文章的唯一标识全在查询串里
    （__biz/mid/idx/sn），剥掉后所有 mp.weixin.qq.com/s?... 会塌成同一个键，
    互相误判重复。因此对公众号链接保留这四个参数、去掉 chksm/#rd 等噪声，
    并统一 http→https（同一篇文章两种 scheme 也应视为同一篇）。
    """
    u = (u or "").split("#")[0].strip()
    m = re.match(r"^(https?://mp\.weixin\.qq\.com/s)\?(.+)$", u, re.I)
    if m:
        keep = [kv for kv in m.group(2).split("&")
                if kv.split("=", 1)[0].lower() in ("__biz", "mid", "idx", "sn")]
        return "https://mp.weixin.qq.com/s" + ("?" + "&".join(keep) if keep else "")
    # YouTube 视频唯一标识在 v 参数里（watch?v=xxx）；剥掉会让所有视频塌成同一键，
    # 和公众号同理。保留 v，去掉 t/list/si 等噪声参数。
    m2 = re.match(r"^(https?://(?:www\.)?youtube\.com/watch)\?(.+)$", u, re.I)
    if m2:
        v = next((kv for kv in m2.group(2).split("&")
                  if kv.split("=", 1)[0].lower() == "v" and len(kv.split("=", 1)[-1]) >= 8), None)
        if v:
            return "https://www.youtube.com/watch?" + v
    return re.sub(r"^http://", "https://", u.split("?")[0], flags=re.I).rstrip("/").lower()


def fetch_existing():
    """拉云端现有 source_url 与 title（最多 8000 条，足够覆盖去重窗口）。"""
    status, data = _req("GET", "/articles?select=source_url,title&order=id.desc&limit=8000")
    if status != 200 or not isinstance(data, list):
        log("警告：读取现有数据失败（HTTP %s），去重将不可靠，已中止" % status)
        return None
    urls = {norm_url(r.get("source_url"))
            for r in data if r.get("source_url")}
    titles = {norm_title(r.get("title")) for r in data if r.get("title")}
    log("云端现有 %d 条，source_url %d 个" % (len(data), len(urls)))
    return urls, titles


# ---------------------------------------------------------------------------
# 本地库出口（2026-11-23，云服务资源点耗尽后的唯一写路径）
# ---------------------------------------------------------------------------
# 背景：云库返回 DATABASE_RESOURCE_ISOLATED，读也读不了、写也写不了。
# 与其等 12/19 恢复，不如让采集结果直接落在本机——小程序的读路径早已改成
# 「包内快照优先」（1.9.9），所以只要把新稿并进 data/snapshot.js 再发一次体验版，
# 效果和以前完全一样，且不花任何云资源点。
#
# 结构：本地库 = 最新云端备份 dump.json（基线）+ 备份/local-store/articles.json（增量）。
# 增量只存新采的，不复制基线，体积小、好审。
LOCAL_DIR = os.path.normpath(os.path.join(HERE, "..", "备份", "local-store"))
LOCAL_FILE = os.path.join(LOCAL_DIR, "articles.json")


def local_baseline():
    """最近一次云端备份里的 articles（基线）。"""
    pats = sorted(glob.glob(os.path.normpath(
        os.path.join(HERE, "..", "备份", "cloud-dump-*", "dump.json"))))
    if not pats:
        return []
    data = load_json(pats[-1])
    if not isinstance(data, dict):
        return []
    rows = data.get("articles") or []
    return rows if isinstance(rows, list) else []


def local_increment():
    """云端隔离期间新采的稿（增量），按写入顺序排列。"""
    data = load_json(LOCAL_FILE)
    if isinstance(data, dict):
        data = data.get("articles")
    return data if isinstance(data, list) else []


def local_all():
    """基线 + 增量，按 sort_order 降序（新在前）。"""
    rows = list(local_baseline()) + list(local_increment())
    rows.sort(key=lambda r: int(r.get("sort_order") or 0), reverse=True)
    return rows


def fetch_existing_local():
    """本地去重集合。口径与 fetch_existing 一致，只是数据来自本机。"""
    rows = local_all()
    urls = {norm_url(r.get("source_url")) for r in rows if r.get("source_url")}
    titles = {norm_title(r.get("title")) for r in rows if r.get("title")}
    log("本地库 %d 条（基线 %d + 增量 %d），source_url %d 个"
        % (len(rows), len(local_baseline()), len(local_increment()), len(urls)))
    return urls, titles


def write_rows_local(rows, dry_run=False):
    """写增量库。sort_order 从「基线+增量」的最大值往上加，保证新稿排最前。"""
    if not rows:
        return 0, 0
    base_rows = local_all()
    base = max([int(r.get("sort_order") or 0) for r in base_rows] + [0])
    # id 基线：用现有稿的最大 id+1，绝不能用时间戳（会跳出 1xxx 区间，详情页按 id 取不到）。
    id_base = max([int(r.get("id") or 0) for r in base_rows] + [0])
    log("本地库当前最大 sort_order=%d / id=%d，本轮待写 %d 条" % (base, id_base, len(rows)))

    payloads = []
    for i, r in enumerate(rows, 1):
        payload = {k: v for k, v in r.items() if not k.startswith("_")}
        payload["sort_order"] = base + i
        payload["tag"] = payload.get("tag") or ""
        # 与云端 RLS 口径保持一致，避免本地与线上两种数据形态（以后回迁不用再洗一遍）。
        payload["featured"] = False
        payload["title"] = (payload.get("title") or "").strip()[:200]
        payload["source_url"] = (payload.get("source_url") or "").strip()
        payload["publish_date"] = clamp_date(payload.get("publish_date"))
        if payload.get("category") not in VALID_CATEGORIES:
            payload["category"] = "gossip"
        # id 必须给且必须连续：小程序按 id 取详情，时间戳 id 会跳出 1xxx 区间导致详情打不开。
        payload["id"] = id_base + i
        # created_at = 真实入库时刻，详情页「更新于 X月X日 HH:MM」读它。
        # 不能拿 publish_date 推「当天中午」：上午 10 点抓到的稿会显示 12:00，
        # 用户一眼就看出是未来时间（2026-11-28 反馈）。缺省/零点/纯日期一律用当前时刻，
        # 上游给的任何未来时间也拉回当前时刻。
        # created_at 统一规范化为显式北京时间（见 _normalize_created_at）
        payload["created_at"] = _normalize_created_at(payload.get("created_at"))
        payloads.append(payload)

    if dry_run:
        for r in payloads[:50]:
            log("  [dry-local] %s | %s | %s"
                % (r["category"], r["title"][:60], r["source_url"][:60]))
        return len(payloads), 0

    merged = payloads + local_increment()
    os.makedirs(LOCAL_DIR, exist_ok=True)
    with open(LOCAL_FILE, "w", encoding="utf-8") as f:
        json.dump({"updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                   "count": len(merged), "articles": merged},
                  f, ensure_ascii=False, indent=1)
    log("已写本地库：新增 %d 条，增量累计 %d 条 → %s"
        % (len(payloads), len(merged), LOCAL_FILE))
    return len(payloads), 0


def load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def latest(pattern):
    # 按修改时间取最新批次：字典序会让 batch_wechat_* 永远压过 batch_2026*，
    # 导致每小时任务反复把同一批旧微信稿入库（2026-11-26 实测）。
    files = glob.glob(pattern)
    if not files:
        return None
    return max(files, key=lambda p: (os.path.getmtime(p), p))


def today_str():
    """业务日期按北京时间算。

    GitHub Actions 跑在 UTC，直接用本机时间会让北京时间 0:00–8:00 这段
    把「今天」算成昨天，凌晨的稿子日期就被钳错一天。
    """
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 8 * 3600))


def clamp_date(d):
    """publish_date 不得晚于今天（云端策略会拒未来日期）。"""
    d = (d or "").strip()[:10]
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
        return today_str()
    return d if d <= today_str() else today_str()


def build_rows(batch_path, events_path):
    """把批采与榜单事件统一成 articles 行。"""
    rows = []
    if batch_path:
        j = load_json(batch_path) or {}
        for a in (j.get("articles") or []):
            body = (a.get("body") or "").strip()
            rows.append({
                "category": a.get("category"),
                "title": (a.get("title") or "").strip(),
                "summary": (a.get("summary") or "").strip()[:400],
                # 采集阶段已翻好的中文（见 translate_zh.py）；没有就留空，下面统一补。
                "title_cn": (a.get("title_cn") or "").strip()[:200],
                "summary_cn": (a.get("summary_cn") or "").strip()[:400],
                # 公众号等渠道有全文正文的保留；没有就空串（简讯）。
                "body": body[:4000],
                "source": (a.get("source") or "").strip()[:120],
                "source_url": (a.get("source_url") or "").strip(),
                "tag": "",
                "publish_date": clamp_date(a.get("publish_date")),
                "read_minutes": int(a.get("read_minutes") or (min(9, max(1, len(body) // 350)) if body else 1)),
                "featured": False,
                "region": a.get("region") or "全球",
                "is_brief": bool(a.get("is_brief")) if a.get("is_brief") is not None else not body,
                # gap = 用户问了但站内没有，采集器定向补抓回来的稿件
                "_origin": a.get("_origin") or "batch",
            })
    if events_path:
        j = load_json(events_path) or {}
        for e in (j.get("events") or []):
            rows.append({
                "category": e.get("category") or "gossip",
                "title": (e.get("title") or "").strip(),
                "summary": (e.get("summary") or "").strip()[:400],
                "title_cn": (e.get("title_cn") or "").strip()[:200],
                "summary_cn": (e.get("summary_cn") or "").strip()[:400],
                "body": "",
                "source": (e.get("source") or "").strip()[:120],
                "source_url": (e.get("source_url") or "").strip(),
                "tag": "流媒体榜",
                "publish_date": today_str(),
                "read_minutes": 1,
                "featured": False,
                "region": e.get("region") or "全球",
                "is_brief": True,
                "_origin": "chart",
            })
    return rows


def _domain(url):
    m = re.match(r"https?://([^/]+)", url or "", re.I)
    d = (m.group(1) if m else "").lower()
    return d[4:] if d.startswith("www.") else d


def _is_music_domain(url):
    d = _domain(url)
    return any(d == x or d.endswith("." + x) for x in MUSIC_DOMAINS)


def filter_rows(rows, existing, limit=0):
    urls, titles = existing
    kept, stats = [], {"empty": 0, "bad_url": 0, "dup_url": 0, "dup_title": 0,
                       "non_music": 0, "weak_music": 0, "bad_cat": 0,
                       "rumor": 0, "suspect": 0, "listing_url": 0, "thin_title": 0,
                       "ops_reject": 0, "ops_rewrite": 0, "scrubbed": 0, "briefed": 0}
    for r in rows:
        if not r["title"] or len(r["title"]) < 4:
            stats["empty"] += 1
            continue
        # 标题质量（2026-11-19 补）：RSS 首条常是栏目名本身，例「Latest Hits!」「Music」，
        # 长度够但没有信息量，进库后像一张空白卡片。8 字符以下或纯栏目词一律丢。
        t_raw = r["title"].strip()
        if len(t_raw) < 8 or re.fullmatch(
                r"(latest\s+)?(hits?|news|music|entertainment|videos?|photos?|"
                r"reviews?|features?|trending|hot\s+news|top\s+stories)\W*",
                t_raw, re.I):
            stats["thin_title"] += 1
            continue
        r["title"] = r["title"][:200]
        if not r["source_url"].startswith("http"):
            stats["bad_url"] += 1
            continue
        # 运营稿提炼（2026-11-19 用户投诉：观演攻略/票务提示不该原文入库）：
        # 有演出事实的压成一句话简讯，纯通知直接拒录。必须在去重前做，
        # 否则同题材稿会以原长标题占住标题位，压成的一句话反而被判重复。
        d = distill.analyze(r["title"], r.get("body") or "", r.get("source") or "")
        if d["action"] == "reject":
            stats["ops_reject"] += 1
            log("  [拒录] %s | %s" % (d["reason"], r["title"][:50]))
            continue
        if d["action"] == "rewrite":
            stats["ops_rewrite"] += 1
            r["title"] = d["title"]
            r["summary"] = d["summary"]
            r["body"] = ""
            r["is_brief"] = True
            r["read_minutes"] = 1
            log("  [提炼] %s" % d["title"])
        # 去噪声（2026-11-19 用户二次投诉：关注xxx/油价xxx/编辑署名/此前报道跨推
        # 这类没用信息不该出现在正文里）。保留新闻事实，清掉引流与运营尾巴。
        b0, s0 = r.get("body") or "", r.get("summary") or ""
        b1, s1 = distill.scrub(b0), distill.scrub(s0)
        if b1 != b0 or s1 != s0:
            stats["scrubbed"] += 1
            r["body"], r["summary"] = b1, s1
            log("  [去噪] %s" % r["title"][:40])
        # 简讯优先（2026-11-19 用户要求：重点一句话讲透，只有热点才多内容）：
        # 非热点长文压缩成一句话简讯；热点/报告/音乐史保留正文与数字。
        if not r.get("is_brief"):
            if "_hot_names_cache" not in globals():
                globals()["_hot_names_cache"] = _hot_names()
            chg, ns, nb, nib, nrm = distill.brief_check(
                r["title"], r.get("summary") or "", r.get("body") or "",
                r.get("category") or "", bool(r.get("featured")),
                r.get("external_heat") or 0, globals()["_hot_names_cache"])
            if chg:
                stats["briefed"] += 1
                r["summary"], r["body"] = ns, nb
                r["is_brief"], r["read_minutes"] = nib, nrm
                log("  [简讯] %s" % r["title"][:40])
        u = norm_url(r["source_url"])
        # 滚动榜单 URL 是固定的榜单入口，榜首每次易主都会复用同一链接；
        # 按 URL 去重会把新事件吞掉（2026-11-26 实测 8 条榜首变化只剩 1 条）。
        # 榜单只按标题去重，标题含具体歌曲与榜单名，重复事件仍会被下面的标题检查挡住。
        if r.get("_origin") != "chart" and u in urls:
            stats["dup_url"] += 1
            continue
        nt = norm_title(r["title"])
        if nt in titles:
            stats["dup_title"] += 1
            continue
        # 真假核实（脚本层只能判来源等级）：一手/垂媒原文记 verified，弱来源记 suspect。
        # 传言类标题若没有一手出处，直接不收 —— 用户明确要求把假新闻挡在库外。
        vf = verify_fields(r["source_url"], r["title"])
        # 链接不直达单篇：内容保留入库，但降级为存疑并写明原因，读者点原文能看出问题。
        if link_grade(r["source_url"]) != "article":
            stats["listing_url"] += 1
            vf = {"verify_status": "suspect", "cross_source_count": 0,
                  "verify_note": link_note(r["source_url"])}
        if RUMOR_PAT.search(r["title"]) and vf["verify_status"] != "verified":
            stats["rumor"] += 1
            continue
        # 榜单事件天然是音乐，不做相关性判断
        if r.get("_origin") != "chart":
            if NON_MUSIC_PAT.search(r["title"] + " " + (r.get("summary") or "")):
                stats["non_music"] += 1
                continue
            if is_pure_game(r["title"]):
                stats["non_music"] += 1
                log("  [拒录·纯游戏] %s" % r["title"][:50])
                continue
            # 音乐事件豁免：演出/唱片/颁奖礼/音乐纪录片本体，下面几道过滤器都放行。
            _music_event = bool(MUSIC_EVENT_EXEMPT_PAT.search(r["title"]))
            if not _music_event and NON_MUSIC_URL_PAT.search(r["source_url"]):
                stats["non_music"] += 1
                log("  [拒录·栏目] %s" % r["title"][:50])
                continue
            # 体育/摔角（WWE、NFL 赛前前瞻、拳赛）——与音乐无关，标题点名即拒。
            hay2 = r["title"] + " " + (r.get("summary") or "")
            if not _music_event and SPORT_NON_MUSIC_PAT.search(hay2):
                stats["non_music"] += 1
                log("  [拒录·体育] %s" % r["title"][:50])
                continue
            # 观看指南类带货文（"在哪里免费观看…直播"）：没有演出/唱片事实就不收。
            if (not _music_event and WATCH_GUIDE_PAT.search(r["title"])
                    and not WATCH_GUIDE_EXEMPT_PAT.search(r["title"])):
                stats["non_music"] += 1
                log("  [拒录·观看指南] %s" % r["title"][:50])
                continue
            # 电商促销（黑五设备/流媒体订阅/有声书优惠）：唱片与演出促销除外。
            if (DEAL_PAT.search(r["title"])
                    and not DEAL_EXEMPT_PAT.search(r["title"])):
                stats["non_music"] += 1
                log("  [拒录·促销] %s" % r["title"][:50])
                continue
            # 舞台/文学类：标题点名「莎士比亚/话剧/诗人/书评」就挡，除非同句里有
            # 明确的音乐形式（"音乐剧《莎士比亚》"/"musical at Playhouse"），
            # 那种是正经音乐剧报道，不能误杀。
            if STAGE_NON_MUSIC_PAT.search(r["title"]) and not STAGE_EXEMPT_PAT.search(r["title"]):
                stats["non_music"] += 1
                continue
            # 严格模式：既不含音乐关键词、又非音乐垂媒 → 判为不相关
            # gap 例外：用户点名问的人/事，标题里往往没有 music/album
            # （如「BIGBANG 近况」），再卡关键词就永远补不上。
            hay = r["title"] + " " + (r.get("summary") or "")
            if (r.get("_origin") != "gap"
                    and not MUSIC_PAT.search(hay)
                    and not _is_music_domain(r["source_url"])):
                stats["weak_music"] += 1
                continue
        if r["category"] not in VALID_CATEGORIES:
            r["category"] = "gossip"
            stats["bad_cat"] += 1
        if vf["verify_status"] == "suspect":
            stats["suspect"] += 1
        r.update(vf)
        urls.add(u)
        titles.add(nt)
        kept.append(r)
        if limit and len(kept) >= limit:
            break
    return kept, stats


def attach_article_images(rows, workers=8):
    """入库即配图（2026-11-29）：写库前并发抓 source_url 原网页 og:image，
    上传微信云存储后塞进 image 字段——一次写库搞定，无二次写回、无时序差。

    起因：配图原是独立定时任务（art-images.yml 每天仅 2 次、优先长篇、名额 140），
    新稿入库后要排队且常落空，用户反馈「后面更新的这几个都没自动配图」。
    实测最近 10 条无图稿原网页 og:image 命中 10/10，所以在入库这一步直接抓。

    取不到原网页图时，用已有头像的歌手兜底（用户点名「热门歌手资讯要有图」）。
    全程 try/except：抓图/上传/模块任一失败都不影响入库，大不了留空由 art-images.yml 兜底。
    """
    if not rows:
        return 0
    try:
        import image_store as IMG
        from concurrent.futures import ThreadPoolExecutor, as_completed
    except Exception as e:
        log("  [配图] image_store 不可用，跳过（%s）" % str(e)[:80])
        return 0

    # 歌手头像索引（兜底）：只用已有 avatar 的，按名字长度降序避免短名抢先误命中
    artist_index = []
    try:
        import tcb_sink
        for a in tcb_sink.fetch_all("artists"):
            av = a.get("avatar")
            if not av:
                continue
            for k in ("name", "alias"):
                v = str(a.get(k) or "").strip().split(" from ")[0]
                if len(v) >= 2 and re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9.&'\- ]+", v):
                    artist_index.append((v.lower(), av))
        artist_index.sort(key=lambda x: len(x[0]), reverse=True)
    except Exception:
        pass

    def grab(r):
        """返回 (row, flag, val)：flag='url' 需上传，'fid' 直链，'' 无图。"""
        url = str(r.get("source_url") or "")
        try:
            if url.startswith("http"):
                page = IMG.fetch_page(url, timeout=12)
                img = IMG.pick_image(page) if page else ""
                if img:
                    return r, "url", img
        except Exception:
            pass
        # 原网页没图 → 标题/摘要里匹配已有头像的歌手
        if artist_index:
            blob = " ".join(str(r.get(k) or "") for k in
                            ("title", "title_cn", "summary", "summary_cn")).lower()
            for needle, fid in artist_index:
                if needle in blob:
                    return r, "fid", fid
        return r, "", ""

    found = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(grab, r) for r in rows]
        for fu in as_completed(futs):
            try:
                found.append(fu.result())
            except Exception:
                pass

    cache, ok = {}, 0
    for r, flag, val in found:
        try:
            if flag == "fid":
                # 歌手头像兜底：artists.avatar 可能还是失效的 cloud:// fileID。
                # 必须先映射自托管 https，映射不到就换品牌封面，绝不写死链。
                val = IMG.cloud_to_selfhost(val) or IMG.FALLBACK_IMAGE
                r["image"] = val
                ok += 1
            elif flag == "url":
                fid = IMG.upload_image(val, "articles", cache=cache, min_w=260, min_h=170)
                if fid:
                    r["image"] = fid
                    ok += 1
        except Exception:
            pass
    log("  [配图] 入库即配图 %d/%d 条（原网页 og:image + 歌手头像兜底）" % (ok, len(rows)))
    return ok


def write_rows(rows, dry_run=False):
    if not rows:
        return 0, 0
    status, data = _req("GET", "/articles?select=sort_order&order=sort_order.desc&limit=1")
    base = 0
    if status == 200 and isinstance(data, list) and data:
        base = int(data[0].get("sort_order") or 0)
    log("当前最大 sort_order=%d，本轮待写 %d 条" % (base, len(rows)))

    if dry_run:
        for r in rows[:50]:
            log("  [dry] %s | %s | %s" % (r["category"], r["title"][:60], r["source_url"][:60]))
        return len(rows), 0

    ok = fail = 0
    for i, r in enumerate(rows, 1):
        payload = {k: v for k, v in r.items() if not k.startswith("_")}
        payload["sort_order"] = base + i
        payload["tag"] = payload.get("tag") or ""
        # 写库前最后一道门：对齐 RLS articles_insert_collector，防止非法分类/
        # 未来日期撞 42501（2026-11-21 根治，与 github-deploy 版一致）。
        payload["featured"] = False
        payload["title"] = (payload.get("title") or "").strip()[:200]
        payload["source_url"] = (payload.get("source_url") or "").strip()
        payload["publish_date"] = clamp_date(payload.get("publish_date"))
        if payload.get("category") not in VALID_CATEGORIES:
            payload["category"] = "gossip"
        status, resp = _req("POST", "/articles", payload)
        if status in (200, 201):
            ok += 1
        else:
            fail += 1
            log("  写入失败(id=%d) HTTP %s %s | %s" % (i, status, str(resp)[:140], r["title"][:40]))
        time.sleep(0.15)  # 轻微节流，避免网关限速
    return ok, fail


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch", default=None)
    ap.add_argument("--events", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="本轮最多写多少条（0=不限）")
    ap.add_argument("--region", default=None,
                    help="只写指定地区，逗号分隔（如 新加坡,马来西亚,泰国）。留空=不限")
    ap.add_argument("--proxy", default=os.environ.get("https_proxy") or os.environ.get("http_proxy"),
                    help="翻译走代理，如 7897；GitHub Actions 直连可留空")
    ap.add_argument("--no-translate", action="store_true", help="跳过翻译，直接写原文")
    ap.add_argument("--local", action="store_true",
                    help="写本地库而不是云库（云服务隔离/欠费时用；之后 gen_snapshot.py 会并进小程序包）")
    ap.add_argument("--tcb", action="store_true",
                    help="写微信云开发（2026-11-25 起的主力出口；需要 TCB_SECRET）")
    ap.add_argument("--no-image", action="store_true",
                    help="关闭入库即配图（默认开启：抓原网页 og:image 写进 image 字段）")
    args = ap.parse_args()

    # 本地模式不需要写库密钥：整条链路只在本机跑，永不联网入库。
    if args.tcb:
        try:
            import tcb_sink
            if not tcb_sink._secret():
                log("错误：--tcb 需要 AppSecret。设置环境变量 TCB_SECRET，或写入 采集器/.tcb_secret")
                return 2
        except Exception as e:
            log("错误：云开发写入模块不可用（%s）" % str(e)[:120])
            return 2
    elif not args.local and not KEY:
        log("错误：缺少写入密钥。请设置环境变量 WB_KEY，或写入 采集器/.wb_key")
        return 2

    batch = args.batch or latest(os.path.join(OUT_DIR, "batch_*.json"))
    events = args.events or latest(os.path.join(CHART_DIR, "events_*.json"))
    log("批采：%s" % (os.path.basename(batch) if batch else "无"))
    log("榜单：%s" % (os.path.basename(events) if events else "无"))

    rows = build_rows(batch, events)
    log("候选 %d 条（批采+榜单）" % len(rows))
    if not rows:
        log("无候选，结束")
        return 0

    if args.tcb:
        import tcb_sink
        try:
            existing = tcb_sink.existing(2000)
        except Exception as e:
            log("读云端去重集失败（%s），中止" % str(e)[:120])
            return 2
    elif args.local:
        existing = fetch_existing_local()
    else:
        existing = fetch_existing()
    if existing is None:
        return 2
    kept, stats = filter_rows(rows, existing, args.limit)
    log("过滤：空标题 %(empty)d / 标题无信息量 %(thin_title)d / 坏链接 %(bad_url)d / 重复链接 %(dup_url)d / "
        "重复标题 %(dup_title)d / 非音乐 %(non_music)d / 音乐相关性弱 %(weak_music)d / "
        "纠正分类 %(bad_cat)d / 传言剔除 %(rumor)d / 弱来源标存疑 %(suspect)d / "
        "链接不达单篇 %(listing_url)d / 运营稿提炼 %(ops_rewrite)d / 运营稿拒录 %(ops_reject)d / "
        "噪声清理 %(scrubbed)d / 简讯压缩 %(briefed)d" % stats)
    log("待写入 %d 条" % len(kept))

    if args.region:
        want = {x.strip() for x in args.region.split(",") if x.strip()}
        before = len(kept)
        kept = [r for r in kept if r.get("region") in want]
        log("地区过滤 %s：%d → %d 条" % ("/".join(sorted(want)), before, len(kept)))

    # 外文稿件先补中文标题/摘要再入库：读者打开就是中文，不必等前端逐条现翻。
    # 2026-11-26 改用 translator（内置词典 + 逐条大模型翻译 + 译后纠察）：
    #   旧 translate_zh.fill_rows 走 Google gtx 被限流、批量超时，导致 GitHub 只能 --no-translate，
    #   新稿 title_cn 全空（用户截图那批英文标题）。实测大模型端点仍可用、约 1-2s/条。
    # 翻不出来也不拦：留空即可，不把英文写进 *_cn。
    if not args.no_translate and kept:
        try:
            from translator import translate_row
            done = 0
            for r in kept:
                try:
                    done += translate_row(r)
                except Exception:
                    pass  # 单条失败不影响整批
            log("逐条翻译完成：补中文 %d 条（词典纠察已启用）" % done)
        except Exception as e:
            log("翻译步骤跳过（%s），入库后由前端兜底" % str(e)[:80])
        # 2026-11-21 用户报「没翻译」：11-18 有一整批 403 篇入库时翻译步骤静默失败，
        # title_cn/summary_cn 全空躺在库里，前端只能显示英文原文。这里必须自己报警——
        # 漏了就补，别等人发现（补齐脚本：python backfill_cn.py --limit 900）。
        miss = len([r for r in kept if not str(r.get("title_cn") or "").strip()])
        if kept and miss * 5 >= len(kept):
            log("!! 中文覆盖不足：%d/%d 条没有 title_cn，跑完请执行 backfill_cn.py 补齐"
                % (miss, len(kept)))

    if args.tcb:
        import tcb_sink
        # 入库即配图（2026-11-29）：写库前抓原网页 og:image，塞进 image 一次写入。
        # 全程 try/except 在 attach_article_images 内部兜住，抓不到也不影响正文入库。
        if kept and not args.dry_run and not args.no_image:
            try:
                attach_article_images(kept)
            except Exception as e:
                log("  [配图] 整体跳过（%s），不影响入库" % str(e)[:100])
        ok, fail = tcb_sink.write_rows(kept, args.dry_run)
    elif args.local:
        ok, fail = write_rows_local(kept, args.dry_run)
    else:
        ok, fail = write_rows(kept, args.dry_run)
    log("=== 完成：成功 %d，失败 %d ===" % (ok, fail))
    if fail:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
