"""Discover articles across publishers using a horse, its race or its active years."""

import re
from datetime import datetime, timedelta, timezone
from itertools import zip_longest
from urllib.parse import parse_qs, urlsplit

from corpus import connect
from discovery import VENUES
from research import digest, search
from routes import url_key


def query_for(target):
    name = '"' + target["name"] + '"'
    race = target.get("race") or "競馬"
    if target["type"] == "web_refine":
        when = (target.get("last") or "")[:4]
        day = (target.get("day") or "").replace("-", "")
        if re.fullmatch(r"\d{8}", day):
            when = f"{day[:4]}年{int(day[4:6])}月{int(day[6:])}日"
        terms = [name, race, when, "レース後" if target.get("stage") == "result" else "競走"]
        if target.get("exclude_host"):
            terms.append("-site:" + target["exclude_host"])
        return " ".join(t for t in terms if t)
    topic = "追い切り" if target.get("stage") in ("entries", "registration") else "コメント"
    terms = [name, race, topic]
    if target["type"] == "horse_web":
        # This horse already had a netkeiba-only search. Look for other publishers first.
        terms.append("-site:netkeiba.com")
    return " ".join(terms)


def result_race(target):
    key = target.get("origin", "")
    if target.get("stage") == "result" and re.fullmatch(r"\d{12}", key) and key[8:10] in VENUES:
        return key
    return None


def race_search(key, target):
    # The stored result sheet is in finish order. Its first named runner is a search
    # lead for the race, without attributing a story or a quotation to every runner.
    with connect() as c:
        row = c.execute("""SELECT data->'horses'->0->>'name' AS runner FROM observations
                           WHERE family='rosters' AND id=%s AND data->>'stage'='result'""",
                        ("jra-" + key + "-result",)).fetchone()
    subject = f"{key[:4]}年{int(key[4:6])}月{int(key[6:8])}日 {VENUES[key[8:10]]}{int(key[10:])}R"
    lead = f'"{row["runner"]}"' if row and row["runner"] else target.get("race", "競馬")
    query = f"{lead} {subject} レース後 コメント -site:netkeiba.com"
    return subject, query


def publisher(url):
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    return "netkeiba.com" if host.endswith(".netkeiba.com") else host


def search_results_page(url):
    """Recognize index pages that can contain both a racing headline and an article element."""
    try:
        parsed = urlsplit(url)
        host, path = parsed.hostname, parsed.path.rstrip("/")
    except ValueError:
        return False
    if host == "blogtag.ameba.jp":
        return re.fullmatch(r"/news/[^/]+", path) is not None
    return (host, path) in {
        ("search.yahoo.co.jp", "/image/search"),
        ("search.yahoo.co.jp", "/realtime/search"),
        ("auctions.yahoo.co.jp", "/search/search"),
    }


def article_candidate(result):
    url, title = result["url"], result["title"]
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            return False
        host, path = publisher(url), parsed.path.lower()
    except ValueError:
        return False
    if search_results_page(url):
        return False
    if re.search(r"(?:^|\.)(?:youtube\.com|youtu\.be|x\.com|instagram\.com|tiktok\.com)$", host):
        return False
    if (parsed.hostname == "race.netkeiba.com" and path.startswith(("/race/", "/yoso/"))
            or path.startswith("/db/race/")):
        return False
    if re.search(r"/(?:horse|horses|belong_horse|shutuba|racecard)(?:/|$)", path):
        return False
    if re.search(r"競走馬データ|戦績詳細|血統情報|競走成績一覧|出馬表\s*[|｜]", title):
        return False
    if not path.strip("/") and parse_qs(parsed.query).get("pid") != ["news_view"]:
        return False
    return bool(re.search(r"/(?:articles?|news|topics?|columns?|keiba_article|posts?|entry|p|n|race_newsdet)(?:[/_.-]|$)", path)
                or parse_qs(parsed.query).get("pid") == ["news_view"]
                or re.search(r"談話|調教|追い切り|快勝|初勝利|陣営|回顧|騎手|厩舎|インタビュー|デビュー|レース後", title))


def retry_seconds(result):
    detail = result.get("detail", "")
    when = re.search(r"\bretryable_at=(\S+)", detail)
    delay = 0
    if when:
        try:
            delay = int((datetime.fromisoformat(when[1]) - datetime.now(timezone.utc)).total_seconds()) + 1
        except (ValueError, TypeError):
            pass
    refused = result["status"] == "blocked" or re.search(r"\bhttp=(401|403)\b", detail)
    return max(delay, 86400 if refused else 300)


async def recorded_search(plan_id, subject, query, limit=8):
    """Reuse today's identical observation and space new calls across both workers and Hermes."""
    with connect() as c:
        prior = c.execute(
            """SELECT o.id, o.data FROM agent_searches a JOIN observations o
               ON o.family='searches' AND o.id=a.search_id
               WHERE a.subject=%s AND a.query=%s AND (o.data->>'requested')::int >= %s
                 AND o.data->>'status' IN ('ok','zero') AND (o.data->>'observed_at')::timestamptz >= current_date
               ORDER BY o.data->>'observed_at' DESC LIMIT 1""", (subject, query, limit)
        ).fetchone()
        if prior:
            c.execute("INSERT INTO agent_searches VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                      (plan_id, prior["id"], subject, query))
            return dict(search_id=prior["id"], status=prior["data"]["status"],
                        results=prior["data"]["results"], reused=True)
        slot = c.execute(
            """INSERT INTO route_waits VALUES ('yahoo',clock_timestamp()+interval '15 seconds','Yahoo検索の間隔')
               ON CONFLICT (source) DO UPDATE SET retry_at=excluded.retry_at, reason=excluded.reason
               WHERE route_waits.retry_at<=clock_timestamp() RETURNING retry_at"""
        ).fetchone()
        if not slot:
            return dict(status="waiting", results=[])
    result = await search(subject, query, limit)
    with connect() as c:
        c.execute("INSERT INTO agent_searches VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                  (plan_id, result["search_id"], subject, query))
        if result["status"] not in ("ok", "zero"):
            c.execute("""UPDATE route_waits SET retry_at=greatest(retry_at,now()+%s),reason=%s
                         WHERE source='yahoo'""",
                      (timedelta(seconds=retry_seconds(result)), "Yahoo検索 " + result["status"]))
    return result


async def step(target, plan):
    race = result_race(target)
    context = race_search(race, target) if race and target["type"] == "web_refine" else None
    subject, query = context or (target["name"], query_for(target))
    result = await recorded_search(plan["id"], subject, query)
    observation = result.get("search_id")
    report = dict(search_query=query, search_subject=subject, observations=[observation] if observation else [],
                  search_status=result["status"], reused_search=bool(result.get("reused")))
    if result["status"] not in ("ok", "zero"):
        return dict(report, route_status="search_wait"), []
    subject_key = "race/" + race if context else str(target.get("horse_id") or target["name"])
    seen = set()
    groups = {}
    for rank, item in enumerate(result["results"], 1):
        if not article_candidate(item):
            continue
        key = url_key(item["url"])
        if key in seen:
            continue
        seen.add(key)
        article = dict(type="selected_article", source="search", name=subject,
                       url=item["url"], title=item["title"], search_id=observation,
                       rank=rank, queue_key="web-article/" + digest(subject_key + "/" + key))
        groups.setdefault(publisher(item["url"]), []).append(article)
    # Take one article from each publisher before a second from the same outlet.
    hosts = set(groups)
    ordered = [group for host, group in groups.items() if host != "netkeiba.com"]
    if "netkeiba.com" in groups:
        ordered.append(groups["netkeiba.com"])
    follow = [item for group in zip_longest(*ordered) for item in group if item is not None]
    if target["type"] != "web_refine" and len(hosts - {"netkeiba.com"}) < 2:
        refine = dict(target, type="web_refine", source="yahoo", parent_search=observation,
                      queue_key="web-race/" + race if race else "web-refine/" + digest(subject_key))
        if len(hosts) == 1:
            refine["exclude_host"] = next(iter(hosts))
        elif target["type"] != "horse_web" and ("netkeiba.com" in hosts or not hosts):
            refine["exclude_host"] = "netkeiba.com"
        follow.append(refine)
    return dict(report, route_status="ok" if seen else "no_matching_links",
                candidate_count=len(seen), publishers=sorted(hosts)), follow
