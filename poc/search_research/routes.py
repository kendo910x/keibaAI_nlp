"""Find public article links and collect their text before doing model inference."""

import errno
import gzip
import json
import os
import re
import socket
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from email.utils import parsedate_to_datetime
from functools import lru_cache
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

from research import ROOT, SERVER, collection_policy, digest, links_only, now, read, save


HEADERS = {"User-Agent": "KeibaNLPResearch/1.0"}
REQUEST_INTERVAL_SECONDS = 1.0
LAST_REQUEST = {}
HOCHI_STORY = ("main .article__wrap > .article__content p.article__text",
               "main .article__wrap h1.article__head", "main .article__wrap .article__date time")
HOCHI_PREVIEW = ("main .article__wrap .preview__wrap .preview__detail p.preview__text",
                 "main .article__wrap h1.preview__title", "main .article__wrap .preview__date time")
PUBLIC_ARTICLE_LAYOUTS = {
    ("hochi.news", "/articles/"): HOCHI_STORY,
    ("keiba.sponichi.co.jp", "/news/"): (
        ".article-topics p.article-texts", "h1.title-main-heading", "time"),
    ("www.keibalab.jp", "/topics/"): (
        "section.articleBody", ".post h1", ".post p.date"),
    ("keibana.com", "/news/"): (
        ".news__detail__article", ".news__detail h3.head", ".news__detail .date"),
    ("umatoku.hochi.co.jp", "/articles/"): (
        "article.news-article p.article__text", "article.news-article h1", "time.note__pubdate"),
    ("www.radionikkei.jp", "/keiba_article/news/"): (
        "article.article-box", "h2.proglam-article-title", "time.articles-time"),
    ("s.keibabook.co.jp", "/news/detail/"): (
        ".newsbox .newshonbun .honbun", ".newsbox .news h2", ".newsbox .news .date"),
    ("www.daily.co.jp", "/umaya/news/"): (
        ".mainTxt p.news-detail-desc", "h1.ttl-main", "time.date"),
}


class Unavailable(Exception):
    """A reason to keep the candidate without an article body."""

    def __init__(self, reason, retry_after=None):
        super().__init__(reason)
        self.retry_after = retry_after


def article_endpoint_error(exc):
    """Identify a failed article connection while preserving shared resource failures."""
    if isinstance(exc, socket.gaierror):
        return exc.errno == socket.EAI_NONAME
    if not isinstance(exc, (httpx.ConnectError, httpx.ReadError, httpx.WriteError,
                            httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout,
                            httpx.RemoteProtocolError)):
        return False
    cause = exc
    while cause is not None:
        if isinstance(cause, OSError) and cause.errno in (
            errno.ENETDOWN, errno.ENETUNREACH, errno.EADDRNOTAVAIL, errno.EMFILE,
            errno.ENFILE, errno.ENOBUFS, errno.ENOMEM, socket.EAI_AGAIN,
        ):
            return False
        cause = cause.__cause__ or cause.__context__
    return True


def url_key(url):
    p = urlsplit(url)
    pairs = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if k != "rf" and not k.startswith("utm_")]
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path or "/", urlencode(pairs), ""))


@lru_cache(maxsize=256)
def public_host(host):
    return all(ip_address(r[4][0]).is_global for r in socket.getaddrinfo(host, None))


def public_url(url):
    p = urlsplit(url)
    if (p.scheme not in ("https", "http") or not p.hostname or p.username is not None
            or p.password is not None or p.port not in (None, 80, 443) or not public_host(p.hostname)):
        raise Unavailable("unsupported_url")
    return p


def pace(url):
    if urlsplit(url).hostname in collection_policy().get("no_automated_fetch_hosts", ()):
        raise Unavailable("metadata_only")
    public_url(url)
    host = urlsplit(url).netloc
    if SERVER:
        # Each collector and browser on VM15 shares the same per-host wait.
        server_pace(host)
        return
    time.sleep(max(0, LAST_REQUEST.get(host, 0) + REQUEST_INTERVAL_SECONDS - time.monotonic()))
    LAST_REQUEST[host] = time.monotonic()


def server_pace(host, retry_seconds=None):
    import fcntl
    folder = ROOT / "pacing"
    folder.mkdir(exist_ok=True)
    with (folder / digest(host)).open("a+") as state:
        fcntl.flock(state, fcntl.LOCK_EX)
        state.seek(0)
        values = state.read().split()
        last, cooldown = map(float, values) if len(values)==2 else (0,0)
        current = time.time()
        if retry_seconds is None:
            if cooldown > current:
                raise Unavailable("cooldown", str(max(1,round(cooldown-current))))
            time.sleep(max(0, last + REQUEST_INTERVAL_SECONDS-current))
            last = time.time()
        else:
            cooldown = max(cooldown,current+retry_seconds)
        state.seek(0)
        state.truncate()
        state.write(f"{last} {cooldown}")


def retry_seconds(header, default=60):
    try:
        return max(1,int(header))
    except (TypeError, ValueError):
        try:
            return max(1,int(parsedate_to_datetime(header).timestamp()-time.time()))
        except (TypeError, ValueError, OverflowError):
            return default


def record_limit(url, status, header):
    if SERVER and status in (429,503):
        server_pace(urlsplit(url).netloc,retry_seconds(header))


def get_html(url):
    with httpx.Client(headers=HEADERS, timeout=20) as client:
        for _ in range(6):
            pace(url)
            r = client.get(url)
            if r.is_redirect:
                url = urljoin(url, r.headers["location"])
                continue
            if r.status_code != 200:
                record_limit(url,r.status_code,r.headers.get("retry-after"))
                raise Unavailable(f"http_{r.status_code}", r.headers.get("retry-after"))
            if "html" not in r.headers.get("content-type", "").lower():
                raise Unavailable("not_html")
            return str(r.url), BeautifulSoup(r.content, "html.parser")
    raise Unavailable("redirect_limit")


def browser_http_evidence(response, page):
    """Describe the main navigation without retaining cookies, raw headers or error text."""
    from playwright.sync_api import Error as BrowserError

    evidence = {"status": response.status, "cookie_sent": None, "response_sets_cookie": None}
    try:
        # The ordinary request.headers mapping omits security-related headers.
        evidence["cookie_sent"] = bool(response.request.header_value("cookie"))
    except BrowserError:
        pass
    with suppress(BrowserError):
        evidence["response_sets_cookie"] = bool(response.header_values("set-cookie"))
    if response.status not in (401, 403):
        return evidence

    headers = response.headers
    for name in ("x-request-id", "cf-ray", "x-amz-cf-id"):
        value = headers.get(name, "")
        if re.fullmatch(r"[A-Za-z0-9_-]{8,96}={0,2}", value):
            evidence.update(reference_source=name, reference_id=value)
            break
    try:
        notice = page.locator("html").evaluate(
            "node => (node.innerText || '').slice(0, 4096)", timeout=1000
        )
    except BrowserError:
        notice = ""
        evidence["notice_state"] = "unavailable"
    # Keep only fixed public statements, never arbitrary text from the error page.
    folded = notice.casefold()
    for phrase, label in (
        ("automated access is not permitted", "automated_access_restricted"),
        ("automated requests are not allowed", "automated_access_restricted"),
        ("自動アクセスを制限しています", "automated_access_restricted"),
        ("自動アクセスは禁止されています", "automated_access_restricted"),
        ("アクセスが集中しています", "site_congestion"),
    ):
        if phrase in folded:
            evidence.update(displayed_notice=label, matched_public_phrase=phrase)
            break
    for label, pattern in (
        ("too_many_requests", r"too many requests|rate limit exceeded|リクエストが多すぎ"),
        ("login_required", r"(?:login|authentication) required|ログインが必要"),
        ("access_denied", r"access denied|\bforbidden\b|アクセスが拒否|アクセスを拒否"),
    ):
        if "displayed_notice" not in evidence and re.search(pattern, notice, re.I):
            evidence["displayed_notice"] = label
            break
    if (response.status == 403 and headers.get("server", "").strip().lower() == "cloudfront"
            and "the request could not be satisfied" in folded and "generated by cloudfront" in folded):
        # The public template can say a request was blocked without naming the policy or rule.
        evidence["notice_template"] = "cloudfront"
        if "displayed_notice" not in evidence and re.search(r"\brequest blocked\.(?:\s|$)", folded):
            evidence.update(displayed_notice="request_blocked", matched_public_phrase="request blocked")
    if "displayed_notice" not in evidence and "notice_state" not in evidence:
        evidence["notice_state"] = "unrecognized" if notice.strip() else "empty"
    if "reference_id" not in evidence:
        match = re.search(
            r"(?:\brequest id|\breference (?:id|number)|照会番号)\s*[:：#]\s*"
            r"([0-9a-f]{16,64}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?=\s|$)",
            notice, re.I,
        )
        if match:
            evidence.update(reference_source="error_page", reference_id=match[1])
    return evidence


@contextmanager
def _listing_context():
    from playwright.sync_api import Error as BrowserError, sync_playwright

    with sync_playwright() as p:
        try:
            executable = os.environ.get("KEIBA_BROWSER_EXECUTABLE")
            browser = p.chromium.launch(headless=True, **({"executable_path": executable}
                                        if executable else {"channel": "msedge"}))
        except BrowserError as exc:
            raise Unavailable("browser_unavailable") from exc
        try:
            try:
                context = browser.new_context(locale="ja-JP")
            except BrowserError as exc:
                raise Unavailable("browser_unavailable") from exc
            yield context
        finally:
            with suppress(BrowserError):
                browser.close()


def _visible_denial_location(page):
    """Only classify a short standalone refusal shown by the rendered search page."""
    return page.evaluate(r"""() => {
        const label = /^(?:(?:(?:HTTP(?:\/\d+(?:\.\d+)?)?|Error)\s+)?403(?:\s*[-:：]?\s*(?:Forbidden|Access Denied))?|Forbidden|Access Denied|アクセス(?:が拒否されました|を拒否しました|拒否))[.。]?$/i;
        const matches = text => text && text.length <= 100 && label.test(text.trim().replace(/\s+/g, " "));
        const visible = el => el && !el.closest('[hidden], [aria-hidden="true"]')
            && el.checkVisibility({opacityProperty: true, visibilityProperty: true});
        if (matches(document.title)) return "title";
        const heading = Array.from(document.querySelectorAll("h1")).find(el => !el.closest("article") && visible(el));
        if (heading && matches(heading.innerText)) return "heading";
        const body = document.body;
        if (!visible(body) || !matches(body.innerText) || body.querySelector("article")) return null;
        const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
        const words = [];
        while (walker.nextNode()) {
            const node = walker.currentNode;
            if (visible(node.parentElement)) words.push(node.textContent.trim());
        }
        return matches(words.filter(Boolean).join(" ")) ? "body" : null;
    }""")


def _render_listing(context, url, selector, http_evidence):
    from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

    try:
        page = context.new_page()
    except BrowserError as exc:
        raise Unavailable("browser_unavailable") from exc
    try:
        blocked = []
        def guard(route):
            request = route.request
            if request.resource_type in ("image", "font", "media"):
                return route.abort()
            if request.is_navigation_request() and request.frame == page.main_frame:
                try:
                    pace(request.url)
                except (Unavailable, OSError, ValueError, httpx.HTTPError) as exc:
                    blocked.append(exc)
                    return route.abort()
            return route.continue_()

        page.route("**/*", guard)
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except BrowserError as exc:
            if blocked:raise blocked[-1] from exc
            raise Unavailable("browser_navigation_failed") from exc
        if not response:
            raise Unavailable("browser_no_response")
        if http_evidence is not None:
            http_evidence.update(browser_http_evidence(response, page))
            if response.status in (401, 403):
                # Describe where the refusal occurred without retaining any redirect URL or query.
                http_evidence["redirected"] = response.request.redirected_from is not None
                http_evidence["final_same_origin"] = _origin(response.url) == _origin(url)
        if response.status != 200:
            record_limit(page.url,response.status,response.headers.get("retry-after"))
            raise Unavailable(f"http_{response.status}", response.headers.get("retry-after"))
        try:
            page.locator(selector).first.wait_for(state="attached", timeout=8000)
        except BrowserTimeout:
            if http_evidence is not None:
                with suppress(BrowserError):
                    location = _visible_denial_location(page)
                    if location:
                        http_evidence["_denial_label_location"] = location
        final_url, html = page.url, page.content()
    finally:
        # The context is private to this serial reader. Close any popup as well as the listing.
        for opened in context.pages:
            with suppress(BrowserError):
                opened.close()
    if context.pages:
        raise Unavailable("browser_unavailable")
    return final_url, BeautifulSoup(html, "html.parser")


def rendered_html(url, selector, *, http_evidence=None):
    """One-shot rendering for callers without a collection session."""
    public_url(url)
    with _listing_context() as context:
        return _render_listing(context, url, selector, http_evidence)


def _origin(url):
    part = urlsplit(url)
    return part.scheme, part.hostname, part.port or (443 if part.scheme == "https" else 80)


class ListingBrowserSession:
    """Keep the browser's own anonymous context between successful same-origin listings."""

    def __init__(self):
        self._executor = None
        self._resources = ExitStack()
        self._context = None
        self._site = None
        self._idle_cookies = []

    @property
    def is_open(self):
        return self._executor is not None

    @property
    def has_state(self):
        return self.is_open or bool(self._idle_cookies)

    def read(self, start_url, url, selector, http_evidence):
        try:
            public_url(url)
            site = _origin(start_url)
            if _origin(url) != site or (self._site is not None and site != self._site):
                raise Unavailable("unexpected_listing_origin")
            if self._executor is None:
                # The worker also uses asyncio.run for Yahoo. Sync Playwright must stay on its own thread.
                self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="news-browser")
            return self._executor.submit(self._read, site, url, selector, http_evidence).result()
        except BaseException:
            self.close()
            raise

    def _read(self, site, url, selector, http_evidence):
        reused = self._context is not None
        restored = False
        if not reused:
            self._context = self._resources.enter_context(_listing_context())
            self._site = site
            current_time = time.time()
            valid = [cookie for cookie in self._idle_cookies
                     if cookie["expires"] == -1 or cookie["expires"] > current_time]
            self._idle_cookies = []
            if valid:
                try:
                    self._context.add_cookies(valid)
                except Exception:
                    # Validation errors can contain cookie data. Keep it out of observations.
                    raise Unavailable("browser_unavailable") from None
                restored = True
        try:
            final, soup = _render_listing(self._context, url, selector, http_evidence)
        finally:
            if "status" in http_evidence:
                http_evidence["session_reused"] = reused
                if restored:
                    http_evidence["idle_cookies_restored"] = True
        if _origin(final) != site:
            self._release_context()
        return final, soup

    def _release_context(self):
        self._context = None
        self._site = None
        self._resources.close()

    def _site_cookies(self):
        if self._context is None:
            return []
        host = self._site[1]
        # Include other paths on this host; Chromium applies domain, path, expiry and partition attributes.
        return [cookie for cookie in self._context.cookies()
                if host == cookie["domain"].lstrip(".")
                or (cookie["domain"].startswith(".") and host.endswith(cookie["domain"]))]

    def suspend(self):
        """End a normal idle browser while keeping only this worker's same-site cookies in memory."""
        if not self.is_open:
            return
        site = self._site
        try:
            cookies = self._executor.submit(self._site_cookies).result()
        except Exception:
            # Cookie state is optional; a failed export must leave no state or exception payload behind.
            cookies = []
        finally:
            self.close()
        if cookies:
            self._site = site
            self._idle_cookies = cookies

    def close(self):
        self._idle_cookies = []
        self._site = None
        if self._executor is not None:
            try:
                self._executor.submit(self._release_context).result()
            finally:
                self._executor.shutdown()
                self._executor = None


def anchor_rows(soup, selector, base):
    found = {}
    if selector:
        for link in soup.select(selector):
            href = link.get("href", "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:")):
                continue
            url = urljoin(base, href)
            if urlsplit(url).scheme in ("http", "https"):
                label = link.select_one(".txt, .News_Title, .news-list__item__title, .category-list-title, dt.title") or link
                lines = label.get_text("\n", strip=True).splitlines()
                if len(lines) > 1 and lines[0] in ("ニュース", "レース関連"):
                    lines = lines[1:]
                title = lines[0][:240] if lines else ""
                key = url_key(url)
                if key not in found or not found[key]["title"]:
                    found[key] = dict(url=url, title=title)
    return list(found.values())


def listing(subject: str, url: str, selector: str, next_selector: str = "",
            render: bool = False) -> dict:
    """Save the discovered article links and actual navigation links from a public listing."""
    start = time.monotonic()
    record = dict(subject=subject, url=url, selector=selector, next_selector=next_selector,
                  route="browser_dom" if render else "public_html", candidates=[], navigation=[])
    try:
        final, soup = rendered_html(url, selector) if render else get_html(url)
        candidates = anchor_rows(soup, selector, final)
        record.update(final_url=final, title=soup.title.get_text(strip=True) if soup.title else "",
                      candidates=candidates, navigation=anchor_rows(soup, next_selector, final),
                      status="ok" if candidates else "no_matching_links")
    except (Unavailable, httpx.HTTPError, OSError, ValueError, ImportError) as exc:
        record["status"] = str(exc)
        if getattr(exc, "retry_after", None):
            record["retry_after"] = exc.retry_after
    record.update(observed_at=now(), seconds=round(time.monotonic()-start, 2))
    save("listings", record)
    return dict(listing_id=record["id"], status=record["status"], count=len(record["candidates"]),
                examples=record["candidates"][:4], navigation=record["navigation"][:15],
                retry_after=record.get("retry_after"))


def known_articles(keys=()):
    if SERVER:
        from corpus import lookup
        return lookup(list(keys))
    latest = {}
    for p in (ROOT / "captures").glob("*.json"):
        item = json.loads(p.read_text(encoding="utf-8"))
        if item.get("status") in ("ok", "partial") and item.get("body"):
            for url in (item["url"], item["final_url"]):
                key = url_key(url)
                version = (item["observed_at"], item["id"])
                if key not in latest or latest[key] < version:
                    latest[key] = version
    return {key: version[1] for key, version in latest.items()}


def hochi_read_more(paragraph, final_url):
    wrapper = paragraph.find_parent(class_="preview__wrap")
    link = wrapper.select_one("a.readmore__label[href]") if wrapper else None
    if not link or link.get_text(strip=True) != "続きを読む":
        return None
    try:
        dest = urlsplit(urljoin(final_url, link["href"]))
    except ValueError:
        return None
    current = urlsplit(final_url)
    if ((dest.scheme, dest.netloc, dest.path) == ("https", "hochi.news", current.path)
            and parse_qsl(dest.query, keep_blank_values=True) == [("page", "1")]
            and not dest.fragment and url_key(dest.geturl()) != url_key(final_url)):
        return dest.geturl()
    return None


def missing_tospo_article_structure(soup):
    """Characterize the static HTML already received. Record only counts and flags."""
    has_script = any(script.get("type", "").lower().split(";")[0].strip() in
                     ("", "module", "text/javascript", "application/javascript")
                     for script in soup.find_all("script"))
    # Ignore page chrome, inactive elements, and text explicitly hidden in the supplied HTML.
    for node in soup.select("head, header, nav, footer, aside, script, style, template, noscript, [hidden], [aria-hidden=true]"):
        node.decompose()
    for node in soup.select("[style]"):
        if node.attrs is not None and re.search(r"display\s*:\s*none\b|visibility\s*:\s*hidden\b", node.get("style", ""), re.I):
            node.decompose()
    content = soup.body or soup
    text = content.get_text(" ", strip=True)
    membership_notice = re.search(
        r"(?:この記事(?:の続き)?は|ここから先は|この先は|続きは)\s*(?:有料|プレミアム)?会員(?:限定|専用)"
        r"|続きを読むには\s*(?:無料|有料)?(?:会員登録|ログイン)が必要", text)
    return dict(http_status=200, article_elements=len(content.find_all("article")),
                main_elements=len(content.find_all("main")), paragraphs=len(content.find_all("p")),
                main_paragraphs=len(content.select("main p")), has_static_text=bool(text),
                has_executable_script=has_script, has_membership_notice=bool(membership_notice))


def article(subject, url, title, listing_id=None):
    start = time.monotonic()
    rec = dict(subject=subject, url=url, title=title, listing_id=listing_id,
               route="public_html", started_at=now())
    try:
        if links_only(url):
            raise Unavailable("metadata_only")
        final, soup = get_html(url)
        if links_only(final):
            raise Unavailable("metadata_only")
        location = urlsplit(final)
        public_preview = False
        if location.hostname == "keibana.com":
            full = soup.select_one(".news__detail__article .btn-detail a[href]")
            if full and "記事全文" in full.get_text(strip=True):
                dest = urljoin(final, full["href"])
                same_article = (urlsplit(dest).hostname,urlsplit(dest).path) == (location.hostname,location.path)
                public_preview = True
                if same_article and url_key(dest)!=url_key(final):
                    try:
                        opened, whole = get_html(dest)
                        if whole.select_one(".news__detail__article") and not whole.select_one(".news__detail__article .btn-detail"):
                            final,soup,public_preview = opened,whole,False
                    except Unavailable as exc:
                        if str(exc) not in ("http_401","http_403","http_404"):
                            raise
        layout = next((selectors for (host, prefix), selectors in PUBLIC_ARTICLE_LAYOUTS.items()
                       if location.hostname == host and location.path.startswith(prefix)), None)
        if layout:
            # Exclude hidden text before selecting the publisher's paragraphs.
            for node in soup.select('[hidden], [aria-hidden=true], [style]'):
                if node.attrs is not None and (node.has_attr("hidden") or node.get("aria-hidden") == "true"
                        or re.search(r"display\s*:\s*none\b|visibility\s*:\s*hidden\b", node.get("style", ""), re.I)):
                    node.decompose()
            parts = soup.select(layout[0])
            if layout == HOCHI_STORY and not parts:
                parts = soup.select(HOCHI_PREVIEW[0])
                layout = HOCHI_PREVIEW if parts else None
                public_preview = bool(parts)
        if not layout:
            main = next((node for selector in (".NewsArticle_Body", ".news_contents_area", ".entry-content",
                                               "[itemprop=articleBody]", "article")
                         if (node := soup.select_one(selector)) is not None), None)
            parts = [main] if main is not None else []
        jra_result = (urlsplit(final).hostname in ("www.jra.go.jp", "jra.jp")
                      and "/datafile/seiseki/g1/" in urlsplit(final).path and "/result/" in urlsplit(final).path)
        if not parts and jra_result:
            parts = soup.select("#contentsBody > h2 + div.grid")[:1]
        if not parts:
            if urlsplit(url).hostname == location.hostname == "tospo-keiba.jp":
                rec["missing_article_structure"] = missing_tospo_article_structure(soup)
            raise Unavailable("article_element_missing")
        main = parts[0]
        for part in parts:
            for node in part.select("script, style, template, [hidden], [aria-hidden=true], .mov_btn, .btn-detail"):
                node.decompose()
        text = "\n".join(part.get_text("\n", strip=True) for part in parts).strip()
        wall = re.search(r"続きを読むには.{0,15}(?:登録|ログイン)|ここから先は有料", text)
        if wall:
            text = text[:wall.start()].strip()
        if not re.search(r"\w", text) or (wall and text.strip() == title.strip()):
            raise Unavailable("no_public_article_body")
        notice = main.find_next_sibling(class_="NewsReadMore")
        preview = bool(public_preview or wall or (notice and re.search(r"登録|ログイン|有料", notice.get_text(strip=True))))
        heading = soup.select_one(layout[1] if layout else
                                  ".NewsArticle_Header h1, .news_title h1, h1.entry-title, article h1")
        if jra_result:
            heading = soup.select_one("#contentsBody > h2")
        headline = heading.get_text(" ", strip=True) if heading else title
        has_headline = text.partition("\n")[0] == headline if layout else text.startswith(headline)
        body = headline + "\n" + text if headline and not has_headline else text
        date = soup.select_one(layout[2]) if layout else None
        if date is None:
            date = soup.select_one('meta[property="article:published_time"], time[datetime], '
                                   '.ArticleNewsData, .news_title .date')
        published = (date.get("content") or date.get("datetime") or date.get_text(" ", strip=True)) if date else None
        rec.update(status="partial" if preview else "ok", title=headline, final_url=final, fetched_at=now(), body=body,
                   version_id=digest(final + "\n" + body), published_label=published, truncated=preview,
                   source_access="public_preview" if preview else "public_view",
                   extraction="public_article_element", source_element=main.name,
                   source_classes=main.get("class", []))
        if layout:
            rec["source_selector"] = layout[0]
        if layout == HOCHI_PREVIEW:
            continuation = hochi_read_more(main, final)
            if continuation and url_key(continuation) != url_key(url):
                rec["public_continuation_url"] = continuation
    except (Unavailable, httpx.HTTPError, OSError, ValueError) as exc:
        rec["status"] = str(exc) or type(exc).__name__
        if article_endpoint_error(exc):
            rec["deferred"] = "article_transport"
        else:
            rec["service_failure"] = isinstance(exc, (httpx.TransportError, OSError))
        if getattr(exc, "retry_after", None):
            rec["retry_after"] = exc.retry_after
    rec.update(observed_at=now(), seconds=round(time.monotonic()-start, 2))
    save("captures", rec)
    return rec


def collect(listing_id: str, offset: int = 0, limit: int = 20, revisit: bool = False, *, stop_check=None) -> dict:
    """Save a slice of a listing, skip known URLs and return the next zero-based offset."""
    source = read("listings", listing_id)
    if offset < 0 or not 1 <= limit <= 100 or offset > len(source["candidates"]):
        raise ValueError("Use a valid listing offset and 1..100 articles per call")
    start = time.monotonic()
    known = known_articles(url_key(hit["url"]) for hit in source["candidates"][offset:offset+limit])
    results = []
    retry_current = False
    retry_after = None
    service_failure = False
    deferred = None
    stopped = False
    for hit in source["candidates"][offset:offset + limit]:
        if stop_check and stop_check():
            stopped = True
            break
        key = url_key(hit["url"])
        update = revisit is True or (revisit == "updates" and bool(re.search("更新|訂正|追記", hit.get("title",""))))
        if not update and key in known:
            results.append(dict(url=hit["url"], status="known", capture_id=known[key]))
            continue
        rec = article(source["subject"], hit["url"], hit["title"], listing_id)
        unchanged = rec.get("version_id") and key in known and read("captures",known[key]).get("version_id")==rec["version_id"]
        results.append(dict(url=hit["url"], status="known" if unchanged else rec["status"], capture_id=rec["id"]))
        if rec["status"] in ("ok", "partial"):
            known[key] = known[url_key(rec["final_url"])] = rec["id"]
        service_failure = bool(rec.get("service_failure"))
        retry_current = service_failure or rec.get("deferred") == "article_transport" or rec["status"] in ("http_429", "http_503","cooldown")
        if retry_current or rec["status"] in ("http_403", "http_401"):
            retry_after = rec.get("retry_after")
            if retry_current:
                deferred = rec.get("deferred") or rec["status"]
            if deferred == "article_transport":
                results[-1].update(title=hit["title"], revisit=update)
            break
    cursor = offset + len(results) - int(retry_current)
    record = save("batches", dict(listing_id=listing_id, subject=source["subject"], offset=offset,
                  next_offset=cursor, retry_after=retry_after, observed_at=now(), results=results,
                  seconds=round(time.monotonic()-start, 2)))
    counts = {s: sum(row["status"] == s for row in results) for s in {row["status"] for row in results}}
    return dict(batch_id=record["id"], counts=counts, next_offset=cursor,
                remaining=len(source["candidates"])-cursor, retry_after=retry_after, examples=results[:4],
                deferred=deferred, service_failure=service_failure,
                stopped=stopped)


def capture_url(subject: str, url: str, title: str = "", revisit: bool = False, *, listing_id=None) -> dict:
    """Capture an article URL found on a public page. Reuse a stored URL by default."""
    key = url_key(url)
    prior_id = known_articles([key]).get(key)
    prior = read("captures", prior_id) if prior_id else None
    if prior and not revisit:
        location = urlsplit(prior.get("final_url") or url)
        # The former generic articleBody selector kept just the first paragraph on these pages.
        revisit = (location.hostname == "hochi.news" and location.path.startswith("/articles/")
                   and prior.get("source_element") == "p" and "article__text" in (prior.get("source_classes") or [])
                   and not prior.get("source_selector"))
    rec = prior if prior and not revisit else article(subject, url, title, listing_id)
    hit = dict(capture_id=rec["id"], status=rec["status"], known=bool(prior and rec.get("version_id")==prior["version_id"]),
                revisited=bool(prior and revisit),retry_after=rec.get("retry_after"),service_failure=rec.get("service_failure",False),
                deferred=rec.get("deferred"),
                url=rec.get("final_url", url), title=rec["title"], chars=len(rec.get("body", "")))
    if rec.get("public_continuation_url"):
        hit["public_continuation_url"] = rec["public_continuation_url"]
    return hit


def excerpt(capture_id: str, offset: int = 0, length: int = 700) -> dict:
    """Read a small slice of an already captured article without model inference."""
    rec = read("captures", capture_id)
    body = rec.get("body", "")
    if offset < 0 or not 1 <= length <= 3000:
        raise ValueError("Use a nonnegative offset and length of 1..3000")
    return dict(title=rec["title"], url=rec.get("final_url", rec["url"]), status=rec["status"],
                chars=len(body), text=body[offset:offset+length], published=rec.get("published_label"))


def daily_horse(horse):
    display = horse["name"]
    name = re.sub(r"^[(（](?:外|地|市|父|抽)[)）]\s*", "", display)
    if name == display:
        return horse
    return {**horse, "name": name, "display_name": horse.get("display_name", display)}


def history_roster_file():
    return (Path("/opt/nlp-research/inputs") if SERVER else ROOT / "rosters") / "history-jra.json.gz"


def seeds(roster: str, offset: int = 0, limit: int = 12, name: str = "", year: str = "") -> dict:
    """Read a published or historical roster. Filter by a name fragment or activity year."""
    if not re.fullmatch(r"[a-z0-9-]+", roster) or offset < 0 or not 1 <= limit <= 100:
        raise ValueError("Use a roster name, nonnegative offset and limit of 1..100")
    p = ROOT / "rosters" / (roster + ".json")
    if roster == "history-jra" and SERVER:
        data = json.loads(gzip.decompress(history_roster_file().read_bytes()))
    elif re.fullmatch(r"[a-f0-9]{32}", roster) and (ROOT / "roster_pages" / p.name).is_file():
        data = read("roster_pages", roster)
    else:
        raw = p.read_bytes() if p.is_file() else gzip.decompress(p.with_suffix(".json.gz").read_bytes())
        data = json.loads(raw)
    horses = data["horses"]
    if "stage" in data:
        horses = (daily_horse(horse) for horse in horses)
    rows = [h for h in horses if name in h["name"] and (not year or year in h.get("years", []))]
    source_details = {k: data[k] for k in ("race_key", "observed_at", "start", "end", "domain") if k in data}
    if "id" in data:
        source_details["observation_id"] = data["id"]
    return dict(roster=roster, source=data["source"], stage=data.get("stage", "history"),
                count=len(rows), horses=rows[offset:offset+limit],
                next_offset=min(offset+limit, len(rows)), **source_details)


def roster_page(roster: str, stage: str, race_key: str, url: str, selector: str, scope: str = "research") -> dict:
    """Read horse-name cells on a public roster. Keep this dated observation and update the named copy."""
    if not re.fullmatch(r"[a-z0-9-]+", roster) or roster == "history-jra":
        raise ValueError("Choose a daily roster name")
    final, soup = get_html(url)
    horses = []
    for cell in soup.select(selector):
        name = cell.get_text(" ", strip=True)
        if name:
            horse = daily_horse({"name": name})
            link = cell if cell.name == "a" else cell.select_one("a[href]")
            if link and link.get("href"):
                horse["source_link"] = urljoin(final, link["href"])
            horses.append(horse)
    rec = save("roster_pages", dict(roster=roster, stage=stage, race_key=race_key, source=final, scope=scope,
               selector=selector, observed_at=now(), horses=horses))
    if horses:
        dest = ROOT / "rosters" / (roster + ".json")
        dest.parent.mkdir(exist_ok=True)
        temp = dest.with_suffix("." + uuid.uuid4().hex + ".tmp")
        temp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        temp.replace(dest)
        if SERVER:
            from corpus import record
            record("rosters",{**rec,"id":roster,"observation_id":rec["id"]})
    return dict(roster=roster, observation_id=rec["id"], count=len(horses), examples=horses[:5])

