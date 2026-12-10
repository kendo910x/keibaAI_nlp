"""Save an observed production listing before consuming its article candidates."""

import re
from datetime import date, timedelta
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import httpx
from corpus import article_day, connect, lookup
from discovery import BLOG, MEDIA, NET
from research import digest, now, read, save
from routes import Unavailable, get_html, rendered_html, url_key


def entry(target):
    source = target["source"]
    if source == "net":
        return "https://news.netkeiba.com/?pid=news_search&keyword=" + quote(
            target["name"]
        ), NET
    if source == "blog":
        return "https://www.yamaguchi-yoshino.com/search?q=" + quote(
            target["name"]
        ), BLOG
    day = date.fromisoformat(target["day"])
    url, selector = MEDIA[source]
    return url.format(year=day.year, month=day.month), selector


def next_page(soup, url, base):
    """Follow the displayed forward control within this list/search only."""
    start = urlsplit(base)
    for a in soup.select(
        'a[rel~=next], li.next a[href], a.-next[href], a[title="次へ"], .pagination a[href], .pager a[href], .pager-area a[href], a.pagenation-next'
    ):
        text = a.get_text(" ", strip=True)
        if not (
            "next" in a.get("rel", [])
            or "next" in str(a.get("class", []))
            or a.find_parent(class_="next")
            or re.search(r"次|NEXT|^[›»＞→]+$", text, re.I)
        ):
            continue
        dest = urljoin(url, a.get("href", ""))
        part = urlsplit(dest)
        if (
            part.hostname != start.hostname
            or part.scheme not in ("http", "https")
            or url_key(dest) == url_key(url)
        ):
            continue
        if part.path != start.path and not part.path.startswith(
            start.path.rstrip("/") + "/page/"
        ):
            continue
        query = parse_qs(part.query)
        if any(
            query.get(k) != v
            for k, v in parse_qs(start.query).items()
            if k in ("pid", "keyword", "q", "pg")
        ):
            continue
        return dest
    return None


def candidates(soup, selector, base):
    found = {}
    for a in soup.select(selector):
        href = a.get("href")
        if not href:
            continue
        link = urljoin(base, href)
        if urlsplit(link).hostname != urlsplit(base).hostname:
            continue
        key = url_key(link)
        label = (
            a.select_one(
                ".NewsTitle,.category-list-title,.news-list__item__title,.c-news__title"
            )
            or a
        )
        title = label.get_text(" ", strip=True)
        parent = a.find_parent(["li", "article"]) or a.parent
        when = a.select_one("time,.Time,.date") or parent.select_one("time,.Time,.date")
        raw = (when.get("datetime") or when.get_text(" ", strip=True)) if when else ""
        if not raw:
            for text in parent.stripped_strings:
                if re.fullmatch(
                    r"(?:20\d\d[年/.-])?\d{1,2}[月/]\d{1,2}日?(?:\s*[(（][月火水木金土日][)）])?",
                    text,
                ):
                    raw = text
                    break
        found.setdefault(key, dict(url=link, title=title[:240], date_label=raw))
    return list(found.values())


def navigation_day(raw, observed):
    """Estimate only the listing frontier; never assign this estimate to the article."""
    day = article_day(raw)
    if day:
        return day
    relative = re.fullmatch(r"(\d+)\s*(時間|分|日)前", raw.strip())
    if relative:
        return observed - timedelta(days=int(relative[1]) if relative[2] == "日" else 0)
    md = re.match(r"^(\d{1,2})[/月](\d{1,2})(?:日|\s|\(|（|$)", raw.strip())
    if md:
        try:
            day = date(observed.year, int(md[1]), int(md[2]))
            return (
                day.replace(year=day.year - 1)
                if day > observed + timedelta(days=7)
                else day
            )
        except ValueError:
            pass
    return None


def page_step(target, plan, *, news_session=None):
    start, selector = entry(target)
    url = target.get("url", start)
    source = target["source"]
    channel = source + "/" + target.get("name", "")
    data = dict(
        subject=target.get("name", source),
        url=url,
        selector=selector,
        observed_at=now(),
        channel=channel,
        plan=str(plan["id"]),
        head=url_key(url) == url_key(start),
        day=plan["input"].get("day") if plan["kind"] == "daily" else None,
        candidates=[],
        navigation=[],
    )
    if target.get("news_recheck"):
        data["news_recheck"] = target["news_recheck"]
    http_evidence = {}
    try:
        if source == "net" and news_session is not None:
            final, soup = news_session.read(start, url, selector, http_evidence)
        elif source == "net":
            final, soup = rendered_html(url, selector, http_evidence=http_evidence)
        else:
            final, soup = get_html(url)
        rows = candidates(soup, selector, final)
        nav = next_page(soup, final, start)
        data.update(
            final_url=final,
            candidates=rows,
            navigation=[nav] if nav else [],
            status="ok" if rows or nav else "no_matching_links",
        )
    except (Unavailable, httpx.HTTPError, OSError) as exc:
        data.update(
            status=str(exc) or type(exc).__name__,
            retry_after=getattr(exc, "retry_after", None),
            common=isinstance(exc, (httpx.TransportError, OSError))
            or str(exc)
            in (
                "browser_unavailable",
                "browser_navigation_failed",
                "browser_no_response",
            ),
        )
    location = http_evidence.pop("_denial_label_location", None)
    if (source == "net" and data["status"] == "no_matching_links" and http_evidence.get("status") == 200
            and location in ("title", "heading", "body")):
        data.pop("final_url")
        data["status"] = "access_denied_page"
        http_evidence.update(displayed_notice="access_denied", notice_location=location)
    if http_evidence:
        data["http_evidence"] = http_evidence
    data["id"] = save("listings", data)["id"]
    return listing_work(target, plan, data, start)


def listing_work(target, plan, data, start):
    source = target["source"]
    channel = data["channel"]
    result = dict(
        route_status=data["status"],
        observations=[data["id"]],
        candidate_count=len(data["candidates"]),
        retry_after=data.get("retry_after"),
        service_failure=data.get("common", False),
    )
    context = {
        k: target[k]
        for k in (
            "source",
            "name",
            "horse_id",
            "day",
            "race",
            "stage",
            "origin",
            "first",
            "last",
            "limit",
        )
        if k in target
    }
    group = (
        channel
        + "/"
        + str(context.get("horse_id", ""))
        + "/"
        + (start if source == "radio" else "")
    )
    follow = []
    if data["candidates"]:
        follow.append(
            dict(
                context,
                type="listing",
                listing_id=data["id"],
                offset=0,
                count=len(data["candidates"]),
                limit=min(target.get("limit", 8), 16),
                queue_key="slice/" + data["id"] + "/0",
            )
        )
    if not data["navigation"]:
        return result, follow
    nav = data["navigation"][0]
    if url_key(nav) == url_key(start) or target.get("overlap"):
        return result, follow
    overlap = False
    if plan["kind"] == "daily" and data["day"] and data["candidates"]:
        dates = [
            navigation_day(
                hit["date_label"] or hit["url"], date.fromisoformat(data["day"])
            )
            for hit in data["candidates"]
        ]
        with connect() as c:
            prior = c.execute(
                """SELECT data->'candidates' AS items, data->>'day' AS day FROM observations WHERE family='listings'
              AND data->>'channel'=%s AND data->>'head'='true' AND data->>'day'<%s AND data->>'status'='ok'
              ORDER BY data->>'day' DESC, data->>'observed_at' DESC NULLS LAST, id DESC LIMIT 1""",
                (channel, data["day"]),
            ).fetchone()
        cutoff = date.fromisoformat(data["day"]) - timedelta(days=8)
        if prior:
            cutoff = min(cutoff, date.fromisoformat(prior["day"]) - timedelta(days=1))
        if all(dates) and max(dates) < cutoff:
            return result, follow
        if prior:
            old = {url_key(hit["url"]) for hit in prior["items"]}
            current = {url_key(hit["url"]) for hit in data["candidates"]}
            overlap = bool(old) and len(old & current) >= min(3, len(old), len(current))
    follow.append(
        dict(
            context,
            type="page",
            url=nav,
            overlap=overlap,
            queue_key="page/" + digest(group + "/" + url_key(nav)),
        )
    )
    return result, follow


def _news_page_number(url, name):
    if not isinstance(url, str):
        return 0
    try:
        parts = urlsplit(url)
    except ValueError:
        return 0
    query = parse_qs(parts.query, keep_blank_values=True)
    pages = query.pop("page", [])
    if ((parts.scheme, parts.netloc, parts.path) == ("https", "news.netkeiba.com", "/")
            and query == {"pid": ["news_search"], "keyword": [name]} and len(pages) == 1
            and re.fullmatch(r"[1-9][0-9]{0,8}", pages[0])):
        return int(pages[0])
    return 0


def _news_article_candidate(hit):
    if not isinstance(hit, dict) or not isinstance(hit.get("url"), str) or not isinstance(hit.get("title"), str):
        return False
    try:
        parts = urlsplit(hit["url"])
    except ValueError:
        return False
    query = parse_qs(parts.query)
    numbers = query.get("no", [])
    return ((parts.scheme, parts.netloc, parts.path) == ("https", "news.netkeiba.com", "/")
            and query.get("pid") == ["news_view"] and len(numbers) == 1 and numbers[0].isascii() and numbers[0].isdigit())


def saved_history_pages(c, plan_id):
    """Offer exact, successful continuation pages to the worker during this search hold."""
    pending_sql = """SELECT * FROM work_items WHERE plan_id=%s AND state IN ('queued','working')
        AND NOT (state='working' AND coalesce(result ? 'news_recheck',false))
        AND target->>'type'='page' AND target->>'source'='net' AND target ? 'horse_id'
        AND (ready_at IS NULL OR ready_at<=now()) ORDER BY position"""
    catalog_sql = """SELECT o.id,o.data FROM observations o JOIN plans p ON p.id::text=o.data->>'plan'
        WHERE o.family='listings' AND p.scope='operation' AND p.kind IN ('history','daily')
        AND o.data->>'url'=ANY(%s) AND o.data->>'channel'='net/'||(o.data->>'subject')
        AND o.data->>'head'='false' AND o.data->>'status' IN ('ok','no_matching_links')
        AND o.data->>'url'=o.data->>'final_url'
        ORDER BY o.data->>'observed_at' DESC,o.id DESC"""
    offered = set()
    while True:
        wanted = {}
        for work in c.execute(pending_sql, (plan_id,)):
            if work["position"] in offered:
                continue
            offered.add(work["position"])
            target = work["target"]
            if _news_page_number(target.get("url"), target["name"]) >= 2:
                wanted.setdefault((target["name"], target["url"]), []).append(work)
        if not wanted:
            return
        urls = sorted({url for _, url in wanted})
        for row in c.execute(catalog_sql, (urls,)).fetchall():
            saved = row["data"]
            key = (saved["subject"], saved["url"])
            if key not in wanted:
                continue
            number = _news_page_number(saved["url"], saved["subject"])
            nav = saved.get("navigation")
            if not isinstance(nav, list) or len(nav) > 1 or any(_news_page_number(n, key[0]) <= number for n in nav):
                continue
            if not isinstance(saved.get("candidates"), list) or not all(_news_article_candidate(hit) for hit in saved["candidates"]):
                continue
            try:
                original = read("listings", row["id"])
            except (FileNotFoundError, ValueError):
                original = None
            if original != saved or saved.get("id") != row["id"]:
                print("saved listing could not be verified", row["id"], flush=True)
                continue
            for work in wanted.pop(key):
                yield work, saved
        # The worker has now queued any successors observed in this round.


def reuse_history_page(target, plan, saved):
    start, _ = entry(target)
    result, follow = listing_work(target, plan, saved, start)
    result.update(reused_listing=True, listing_observed_at=saved["observed_at"],
                  listing_source_plan=saved["plan"])
    candidates = saved["candidates"]
    keys = [url_key(hit["url"]) for hit in candidates]
    known = lookup(keys)
    follow = [t for t in follow if t["type"] != "listing"]
    hits = []
    for hit, key in zip(candidates, keys):
        if key in known:
            hits.append(dict(url=hit["url"], status="known", known=True, capture_id=known[key]))
        else:
            # This is an ordinary article task with its own host wait and capture provenance.
            follow.append(dict(type="selected_article", source="net", name=target["name"], listing_id=saved["id"],
                               url=hit["url"], title=hit["title"], queue_key="archive-article/" + digest(key)))
    result.update(hits=hits, known=len(hits))
    return result, follow
