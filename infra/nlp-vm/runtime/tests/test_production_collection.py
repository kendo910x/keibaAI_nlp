"""Regression tests for production stopping, page continuity and the interpretation guard."""

import asyncio
import errno
import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from tempfile import TemporaryDirectory
from uuid import uuid4
from contextlib import ExitStack, closing, contextmanager, nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
from bs4 import BeautifulSoup

runtime = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(runtime))
repo = next((p for p in runtime.parents if (p / "poc/search_research").is_dir()), None)
if repo:
    sys.path.insert(0, str(repo / "poc/search_research"))
os.environ.setdefault("KEIBA_RESEARCH_DIR", "/tmp/keiba-raw-fixtures")

import jobs
import raw_pages
import research
import routes


@unittest.skipUnless(os.environ.get("KEIBA_RAW_TRIAL_TEST") == "1", "requires isolated PostgreSQL")
class HistoricalNewsRetryTests(unittest.TestCase):
    def setUp(self):
        import corpus
        from profile_db import trial

        self.assertTrue(trial())
        self.db = self.enterContext(corpus.connect())
        self.db.autocommit = True
        # Independent worker sessions must see the same committed plans, waits and advisory locks.
        schema = "retry_test_" + uuid4().hex
        self.db.execute(f"CREATE SCHEMA {schema}")
        self.addCleanup(self.db.execute, f"DROP SCHEMA {schema} CASCADE")
        for table in ("plans", "work_items", "collection_control", "route_waits", "observations"):
            self.db.execute(f"CREATE TABLE {schema}.{table} (LIKE collection.{table} INCLUDING ALL)")
        self.db.execute(f"SET search_path={schema},pg_catalog")
        self.db.execute("INSERT INTO collection_control(singleton) VALUES (true)")

        open_trial_connection = corpus.connect
        def connect():
            c = open_trial_connection()
            c.execute(f"SET search_path={schema},pg_catalog")
            c.execute("SET statement_timeout='4s'")
            c.commit()
            return c

        self.connect = connect
        self.enterContext(patch.object(jobs, "connect", side_effect=connect))
        self.enterContext(patch.object(corpus, "connect", side_effect=connect))
        self.enterContext(patch.object(raw_pages, "connect", side_effect=connect))
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(jobs, "ROOT", Path(folder)))
        self.enterContext(patch.object(research, "ROOT", Path(folder)))
        self.enterContext(patch.object(research, "SERVER", True))
        self.enterContext(patch.object(jobs.time, "sleep", side_effect=AssertionError("unexpected wait in bounded run")))
        self.race = dict(type="horse", source="net", name="前週のレース")
        self.horse = dict(type="horse", source="net", horse_id="historical-id", name="過去名簿の馬")
        other_horse = dict(self.horse, horse_id="second-id", name="次の名簿馬")
        self.history = jobs.create("history", "historical roster", "operation",
                                   [self.race, self.horse, other_horse], {"horse_search": "net"})
        self.db.execute("UPDATE plans SET state='waiting' WHERE id=%s", (self.history,))

    def hold(self, seconds):
        self.db.execute("""INSERT INTO route_waits VALUES ('net-news-search', now()+%s*interval '1 second', 'net_search_refused')
            ON CONFLICT(source) DO UPDATE SET retry_at=excluded.retry_at, reason=excluded.reason""", (seconds,))

    def owner(self, connection, plan):
        connection.execute("SELECT pg_advisory_lock(hashtextextended(%s,0))", (plan,))

    def test_live_roster_gets_first_attempt_and_other_daily_sources_continue(self):
        article = dict(type="selected_article", source="search", name="別媒体", title="記事", url="https://fixture.example/story")
        daily = jobs.create("daily", "old daily search", "operation", [self.race, article], {})
        self.hold(300)
        calls = []

        def execute(target, plan, **kwargs):
            calls.append(target["name"])
            if target.get("horse_id"):
                self.assertEqual(jobs.run(daily, steps=1)["items"], {"queued": 1, "done": 1})
            return {"route_status": "ok"}, []

        with patch.object(jobs, "execute", side_effect=execute):
            self.assertEqual(jobs.run(self.history, steps=1)["items"], {"queued": 3})
            self.assertEqual(jobs.run(daily, steps=2)["items"], {"queued": 1, "done": 1})
            self.assertEqual(calls, [article["name"]])
            self.hold(-1)
            with self.connect() as live_history:
                self.owner(live_history, self.history)
                self.assertEqual(jobs.run(daily, steps=1)["items"], {"queued": 1, "done": 1})
            # Even a busy daily service doing unrelated work must not make the selected probe yield.
            other = jobs.create("daily", "unrelated active daily worker", "operation", [], {})
            self.db.execute("UPDATE plans SET state='running' WHERE id=%s", (other,))
            with self.connect() as active_daily:
                self.owner(active_daily, other)
                self.assertEqual(jobs.run(self.history, steps=1)["items"], {"queued": 2, "done": 1})
            self.assertEqual(calls, [article["name"], self.horse["name"]])
            self.db.execute("UPDATE plans SET state='waiting' WHERE id=%s", (self.history,))
            with self.connect() as live_history:
                self.owner(live_history, self.history)
                self.assertEqual(jobs.run(daily, steps=1)["items"], {"done": 2})
            self.assertEqual(calls[-1], self.race["name"])

    def test_refused_roster_attempt_preserves_the_server_wait(self):
        daily = jobs.create("daily", "old race", "operation", [self.race], {})
        self.hold(-1)
        with patch.object(jobs.raw_pages, "page_step",
                          return_value=({"route_status": "http_403", "retry_after": "90000"}, [])) as request:
            self.assertEqual(jobs.run(self.history, steps=1)["items"], {"queued": 3})
            self.assertEqual(jobs.run(daily, steps=1)["items"], {"queued": 1})
            self.assertEqual(jobs.run(self.history, steps=1)["items"], {"queued": 3})
            request.assert_called_once()
            self.assertEqual(request.call_args.args[0]["horse_id"], self.horse["horse_id"])
        hold = self.db.execute("""SELECT reason,retry_at>now()+interval '89995 seconds' AS respected
                        FROM route_waits WHERE source='net-news-search'""").fetchone()
        self.assertEqual(hold, {"reason": "net_search_refused", "respected": True})

    def test_unavailable_roster_allows_one_daily_attempt(self):
        for why in ("no live worker", "history paused", "no ready horse"):
            with self.subTest(why=why), self.connect() as peer:
                self.hold(-1)
                self.db.execute("UPDATE collection_control SET history_paused=%s", (why == "history paused",))
                if why != "no live worker":
                    self.owner(peer, self.history)
                if why == "no ready horse":
                    self.db.execute("UPDATE work_items SET ready_at=now()+interval '1 hour' WHERE plan_id=%s", (self.history,))
                daily = jobs.create("daily", "first daily", "operation", [self.race], {})
                rival = jobs.create("daily", "concurrent daily", "operation", [self.race], {})
                def execute(target, plan, **kwargs):
                    if str(plan["id"]) == daily:
                        self.assertEqual(jobs.run(rival, steps=1)["items"], {"queued": 1})
                    return {"route_status": "ok"}, []
                with patch.object(jobs, "execute", side_effect=execute) as request:
                    self.assertEqual(jobs.run(daily, steps=1)["items"], {"done": 1})
                    request.assert_called_once()
                    self.assertEqual(jobs.run(rival, steps=1)["items"], {"done": 1})

    def test_worker_loss_before_a_response_keeps_the_shared_wait(self):
        daily = jobs.create("daily", "daily competitor", "operation", [self.race], {})
        self.hold(-1)
        browser = Mock(is_open=False)
        browser.read.side_effect = SystemExit("worker lost during request")
        with self.assertRaises(SystemExit):
            jobs.run(self.history, steps=1, news_session=browser)
        wait = self.db.execute("""SELECT retry_at>now() AS active FROM route_waits WHERE source='net-news-search'""").fetchone()
        self.assertTrue(wait["active"])
        self.assertEqual(self.db.execute("SELECT count(*) n FROM observations").fetchone()["n"], 0)
        jobs.run(self.history, steps=1, news_session=browser)
        jobs.run(daily, steps=1, news_session=browser)
        browser.read.assert_called_once()
        self.db.execute("UPDATE route_waits SET retry_at=now()-interval '1 second' WHERE source='net-news-search'")
        browser.read.side_effect = lambda start, url, selector, evidence: (url, BeautifulSoup("<main></main>", "html.parser"))
        self.assertEqual(jobs.run(self.history, steps=1, news_session=browser)["items"], {"done": 1, "queued": 2})
        self.assertEqual(browser.read.call_count, 2)
        self.assertEqual(self.db.execute("SELECT count(*) n FROM observations").fetchone()["n"], 1)

    def test_suspended_browser_state_is_cleared_at_refusal_or_explicit_stop(self):
        for reason in ("shared refusal", "plan stopped", "history paused"):
            with self.subTest(reason=reason):
                self.db.execute("DELETE FROM route_waits")
                self.db.execute("UPDATE plans SET stop_requested=%s WHERE id=%s", (reason == "plan stopped", self.history))
                self.db.execute("UPDATE collection_control SET history_paused=%s", (reason == "history paused",))
                if reason == "shared refusal":
                    self.hold(300)
                browser = Mock(is_open=False, has_state=True)
                browser.close.side_effect = lambda: setattr(browser, "has_state", False)
                jobs.run(self.history, steps=1, news_session=browser)
                browser.read.assert_not_called()
                browser.close.assert_called_once()
                self.assertFalse(browser.has_state)

    def crash_after_recording_refusal(self):
        self.hold(-1)
        browser = Mock(is_open=False)
        browser.read.side_effect = routes.Unavailable("http_403", "90000")
        with patch.object(raw_pages, "listing_work", side_effect=SystemExit("worker lost after recording")):
            with self.assertRaises(SystemExit):
                jobs.run(self.history, steps=1, news_session=browser)
        row = self.db.execute("SELECT id,data FROM observations WHERE family='listings'").fetchone()
        self.assertEqual(row["data"], research.read("listings", row["id"]))
        self.assertEqual((row["data"]["subject"], row["data"]["status"]), (self.horse["name"], "http_403"))
        self.assertTrue(row["data"]["news_recheck"])
        self.db.execute("UPDATE route_waits SET retry_at=now()-interval '1 second' WHERE source='net-news-search'")
        return browser, row["id"]

    def test_worker_loss_after_observation_replays_the_saved_refusal(self):
        daily = jobs.create("daily", "daily competitor", "operation", [self.race], {})
        browser, observation_id = self.crash_after_recording_refusal()
        jobs.run(self.history, steps=1, news_session=browser)
        jobs.run(daily, steps=1, news_session=browser)
        browser.read.assert_called_once()
        work = self.db.execute("""SELECT state,result FROM work_items WHERE plan_id=%s AND target->>'horse_id'=%s""",
                               (self.history, self.horse["horse_id"])).fetchone()
        self.assertEqual((work["state"], work["result"]["observations"]), ("queued", [observation_id]))
        self.assertEqual(work["result"]["route_status"], "http_403")
        self.assertTrue(self.db.execute("""SELECT retry_at>now()+interval '24 hours' AS respected
                    FROM route_waits WHERE source='net-news-search' AND reason='net_search_refused'""").fetchone()["respected"])

    def test_daily_respects_a_recorded_refusal_even_if_the_history_worker_has_not_resumed(self):
        daily = jobs.create("daily", "first worker back", "operation", [self.race], {})
        browser, _ = self.crash_after_recording_refusal()
        self.assertEqual(jobs.run(daily, steps=1, news_session=browser)["items"], {"queued": 1})
        browser.read.assert_called_once()
        self.assertEqual(self.db.execute("SELECT count(*) n FROM observations").fetchone()["n"], 1)
        hold = self.db.execute("""SELECT retry_at>now()+interval '24 hours' AS respected
                        FROM route_waits WHERE source='net-news-search'""").fetchone()
        self.assertTrue(hold["respected"])

    def test_successful_transport_with_a_denial_notice_closes_session_and_keeps_roster_pending(self):
        self.hold(-1)
        browser = Mock(is_open=False, has_state=False)
        def close():
            browser.is_open = browser.has_state = False
        browser.close.side_effect = close
        def denial(start, url, selector, evidence):
            browser.is_open = browser.has_state = True
            evidence.update(status=200, session_reused=True, _denial_label_location="heading")
            return url, BeautifulSoup("<h1>403 Forbidden</h1><p>private marker</p>", "html.parser")
        browser.read.side_effect = denial
        self.assertEqual(jobs.run(self.history, steps=1, news_session=browser)["items"], {"queued": 3})
        browser.read.assert_called_once()
        browser.close.assert_called_once()
        row = self.db.execute("SELECT id,data FROM observations").fetchone()
        self.assertEqual(row["data"], research.read("listings", row["id"]))
        self.assertEqual(row["data"]["status"], "access_denied_page")
        self.assertEqual(row["data"]["http_evidence"]["status"], 200)
        self.assertNotIn("private marker", json.dumps(row["data"]))
        wait = self.db.execute("""SELECT reason,retry_at>now()+interval '23 hours 59 minutes' AS active
                                  FROM route_waits WHERE source='net-news-search'""").fetchone()
        self.assertEqual(wait, {"reason": "net_search_refused", "active": True})

    def test_restart_recovers_denial_page_with_http_200_without_another_search(self):
        self.hold(-1)
        daily = jobs.create("daily", "first worker back", "operation", [self.race], {})
        browser = Mock(is_open=False)
        def denial(start, url, selector, evidence):
            evidence.update(status=200, _denial_label_location="body")
            return url, BeautifulSoup("<body>Access Denied</body>", "html.parser")
        browser.read.side_effect = denial
        with patch.object(raw_pages, "listing_work", side_effect=SystemExit("worker lost after saving")):
            with self.assertRaises(SystemExit):
                jobs.run(self.history, steps=1, news_session=browser)
        self.db.execute("UPDATE route_waits SET retry_at=now()-interval '1 second' WHERE source='net-news-search'")
        self.assertEqual(jobs.run(daily, steps=1, news_session=browser)["items"], {"queued": 1})
        browser.read.assert_called_once()
        row = self.db.execute("SELECT id,data FROM observations").fetchone()
        self.assertEqual(row["data"], research.read("listings", row["id"]))
        self.assertEqual((row["data"]["status"], row["data"]["http_evidence"]["status"]), ("access_denied_page", 200))
        work = self.db.execute("""SELECT state,result FROM work_items WHERE plan_id=%s AND target->>'horse_id'=%s""",
                               (self.history, self.horse["horse_id"])).fetchone()
        self.assertEqual((work["state"], work["result"]["observations"]), ("queued", [row["id"]]))
        self.assertEqual(work["result"]["deferred"], "net_search_refused")
        self.assertTrue(self.db.execute("""SELECT retry_at>now()+interval '23 hours 59 minutes' AS held
                           FROM route_waits WHERE source='net-news-search'""").fetchone()["held"])


class RawRouteTests(unittest.TestCase):
    def test_tospo_missing_body_saves_only_static_structure_on_the_ordinary_capture(self):
        import corpus

        race = "https://tospo-keiba.jp/race/123/race-detail/"
        news = "https://tospo-keiba.jp/breaking_news/123"
        outside = "https://example.test/article/123"
        private_marker = "fixture-text-not-to-be-recorded"
        script_shell = f"""<html><head><script type="module" src="/app.js"></script></head><body>
            <nav>会員登録はこちら</nav><main></main><footer>この記事は有料会員限定</footer>
            <div hidden><p>{private_marker}</p></div></body></html>"""
        members = f"<main><h1>見出し</h1><p>この記事は<strong>有料会員限定</strong>です。</p><p>{private_marker}</p></main>"
        static = f"<main><p>{private_marker}</p></main><script type='application/ld+json'>{{}}</script>"
        cases = (
            (race + "stable-comment", race + "stable-comment", script_shell, "article_element_missing", (1, 0, 0, False, True, False)),
            (race + "training", race + "training", members, "article_element_missing", (1, 2, 2, True, False, True)),
            (news, news, static, "article_element_missing", (1, 1, 1, True, False, False)),
            (news, news, "<article><p>通常の本文</p></article>", "ok", None),
            (news, outside, script_shell, "article_element_missing", None),
            (outside, news, script_shell, "article_element_missing", None),
            (news, news, None, "http_403", None),
        )
        with TemporaryDirectory() as folder, ExitStack() as stack:
            db = None
            if os.environ.get("KEIBA_RAW_TRIAL_TEST") == "1":
                from profile_db import trial
                self.assertTrue(trial())
                db = stack.enter_context(corpus.connect())
                stack.enter_context(db.transaction(force_rollback=True))
                stack.enter_context(patch.object(corpus, "connect", return_value=nullcontext(db)))
            stack.enter_context(patch.object(research, "ROOT", Path(folder)))
            stack.enter_context(patch.object(research, "SERVER", db is not None))
            stack.enter_context(patch.object(routes, "known_articles", return_value={}))
            target = dict(type="selected_article", source="search", name="fixture", title="fixture")
            plan = dict(id="fixture", kind="daily", scope="operation", input={})
            for url, final, html, status, expected in cases:
                with self.subTest(url=url, final=final, status=status), patch.object(routes, "get_html") as fetch:
                    if html is None:
                        fetch.side_effect = routes.Unavailable(status)
                    else:
                        fetch.return_value = final, BeautifulSoup(html, "html.parser")
                    result, _ = jobs.execute(dict(target, url=url), plan)
                    hit = result["hits"][0]
                    saved = research.read("captures", hit["capture_id"])
                    self.assertEqual((saved["status"], hit["status"]), (status, status))
                    fetch.assert_called_once_with(url)
                    self.assertNotIn(private_marker, json.dumps(saved))
                    if expected is None:
                        self.assertNotIn("missing_article_structure", saved)
                    else:
                        mains, paragraphs, main_paragraphs, has_text, has_script, has_notice = expected
                        self.assertEqual(saved["missing_article_structure"], dict(http_status=200, article_elements=0,
                                         main_elements=mains, paragraphs=paragraphs, main_paragraphs=main_paragraphs,
                                         has_static_text=has_text, has_executable_script=has_script, has_membership_notice=has_notice))
                        self.assertNotIn("body", saved)
                        self.assertNotIn("version_id", saved)
                        if db is not None:
                            row = db.execute("SELECT evidence,version_id FROM captures WHERE id=%s", (saved["id"],)).fetchone()
                            self.assertEqual(row, {"evidence": saved, "version_id": None})
            with patch.object(routes, "links_only", return_value=True), patch.object(routes, "get_html") as fetch:
                result, _ = jobs.execute(dict(target, url=news), plan)
                fetch.assert_not_called()
                saved = research.read("captures", result["hits"][0]["capture_id"])
                self.assertEqual(saved["status"], "metadata_only")
                self.assertNotIn("missing_article_structure", saved)

    def test_browser_reported_denial_labels_only_on_empty_news_search(self):
        plan = dict(id="fixture", kind="history", scope="operation", input={})
        target = dict(type="horse", source="net", name="fixture")
        url, _ = raw_pages.entry(target)
        for html, report, expected in (
            ("<title>HTTP 403: Forbidden</title><p>private marker</p>", "title", "access_denied_page"),
            ("<h1>Access Denied</h1><p>private marker</p>", "heading", "access_denied_page"),
            ("<body>アクセスが拒否されました。</body>", "body", "access_denied_page"),
            ("<p>該当するニュースはありません</p>", None, "no_matching_links"),
            ("<h1 hidden>403 Forbidden</h1><p>0 results</p>", None, "no_matching_links"),
            ("<title>Access Denied についての記事</title><p>403 Forbidden が表示された</p>", None, "no_matching_links"),
            ("<h1>Forbidden</h1>", "unrecognized", "no_matching_links"),
            ('<h1>Forbidden</h1><a class="story" href="/story">記事</a>', "heading", "ok"),
            ('<h1>Forbidden</h1><a rel="next" href="?pid=news_search&amp;keyword=fixture&amp;page=2">次</a>', "heading", "ok"),
        ):
            with self.subTest(html=html):
                def page(start, selector, http_evidence):
                    http_evidence["status"] = 200
                    if report:
                        http_evidence["_denial_label_location"] = report
                    return url, BeautifulSoup(html, "html.parser")
                with (patch.object(raw_pages, "entry", return_value=(url, "a.story")),
                      patch.object(raw_pages, "rendered_html", side_effect=page),
                      patch.object(raw_pages, "save", return_value={"id": "fixture"}) as save):
                    result, _ = jobs.execute(target, plan)
                evidence = save.call_args.args[1]["http_evidence"]
                location = report if expected == "access_denied_page" else None
                self.assertEqual(result["route_status"], expected)
                self.assertEqual(result.get("deferred"), "net_search_refused" if location else None)
                self.assertEqual((evidence["status"], evidence.get("notice_location")), (200, location))
                self.assertEqual("final_url" in save.call_args.args[1], location is None)
                self.assertNotIn("_denial_label_location", evidence)
                self.assertNotIn("private marker", json.dumps(save.call_args.args[1]))
        with (patch.object(raw_pages, "get_html", return_value=(url, BeautifulSoup("<h1>Forbidden</h1>", "html.parser"))),
              patch.object(raw_pages, "save", return_value={"id": "fixture"})):
            other, _ = jobs.execute(dict(target, source="blog"), plan)
            self.assertEqual(other["route_status"], "no_matching_links")

    @unittest.skipUnless(os.environ.get("KEIBA_RAW_TRIAL_TEST") == "1", "requires isolated PostgreSQL")
    def test_hochi_preview_and_old_single_paragraph_capture(self):
        import corpus
        from profile_db import trial

        self.assertTrue(trial())
        url = "https://hochi.news/articles/20261205-OHT1T50001.html"
        full_url = url + "?page=1"
        preview = """<main><div class="article__wrap"><div class="preview__wrap">
          <h1 class="preview__title">競走記事</h1><div class="preview__date"><time>2026年12月5日</time></div>
          <div class="preview__detail"><p class="preview__text">公開された冒頭。</p></div>
          <a class="readmore__label" href="?page=1">続きを読む</a></div></div></main>"""
        story = """<main><div class="article__wrap"><h1 class="article__head">競走記事</h1>
          <div class="article__date"><time>2026年12月5日</time></div>
          <div class="article__content"><p class="article__text" itemprop="articleBody">最初の段落。</p>
          <p class="article__text">二番目の段落。</p><p class="article__text" hidden>非表示</p></div>
          <aside><p class="article__text">関連記事</p></aside></div></main>"""
        target = dict(type="selected_article", source="search", name="試験馬", title="競走記事",
                      url=url, search_id="fixture-search", rank=3, queue_key="web-article/test")
        with (TemporaryDirectory() as folder, corpus.connect() as db, db.transaction(force_rollback=True),
              patch.object(corpus, "connect", return_value=nullcontext(db)),
              patch.object(jobs, "connect", return_value=nullcontext(Mock(wraps=db))),
              patch.object(research, "ROOT", Path(folder)), patch.object(jobs, "ROOT", Path(folder)),
              patch.object(research, "SERVER", True), patch.object(routes, "SERVER", True),
              patch.object(routes, "get_html", side_effect=lambda u: (u, BeautifulSoup(
                  {url: preview, full_url: story}[u], "html.parser"))) as opened):
            old_body = "競走記事\n最初の段落。"
            old = research.save("captures", dict(url=full_url, final_url=full_url, title=target["title"],
                body=old_body, version_id=research.digest(full_url + "\n" + old_body), status="ok",
                source_element="p", source_classes=["article__text"], observed_at=research.now()))
            plan = jobs.create("daily", "公開本文の回収", "operation", [target], {})
            self.assertEqual(jobs.run(plan, steps=3)["items"], {"done": 2})
            rows = db.execute("SELECT target,result FROM work_items WHERE plan_id=%s ORDER BY position", (plan,)).fetchall()
            first = rows[0]["result"]["hits"][0]
            second = rows[1]["result"]["hits"][0]
            self.assertEqual((first["status"], second["status"]), ("partial", "ok"))
            self.assertEqual(rows[1]["target"]["preview_capture_id"], first["capture_id"])
            self.assertEqual(rows[1]["target"]["search_id"], target["search_id"])
            self.assertEqual(rows[1]["target"]["url"], full_url)
            first_raw = research.read("captures", first["capture_id"])
            full_raw = research.read("captures", second["capture_id"])
            self.assertEqual(first_raw["body"], "競走記事\n公開された冒頭。")
            self.assertTrue(first_raw["truncated"])
            self.assertEqual(full_raw["published_label"], "2026年12月5日")
            self.assertEqual(full_raw["body"], "競走記事\n最初の段落。\n二番目の段落。")
            self.assertTrue(second["revisited"])
            for rec in (first_raw, full_raw, old):
                saved = db.execute("SELECT body FROM versions WHERE id=%s", (rec["version_id"],)).fetchone()
                self.assertEqual(saved["body"], rec["body"])
            self.assertTrue(routes.capture_url("別の馬", full_url)["known"])
            self.assertEqual([call.args[0] for call in opened.call_args_list], [url, full_url])

            other_url = url.replace("50001", "50002")
            denied = jobs.create("daily", "本文リンクが拒否された場合", "operation",
                                 [{**target, "url": other_url}], {})
            def reject_continuation(u):
                if u == other_url:
                    return u, BeautifulSoup(preview, "html.parser")
                raise routes.Unavailable("http_403")
            opened.side_effect = reject_continuation
            before = opened.call_count
            self.assertEqual(jobs.run(denied, steps=4)["items"], {"done": 1, "failed": 1})
            self.assertEqual([call.args[0] for call in opened.call_args_list[before:]], [other_url, other_url + "?page=1"])
            self.assertTrue(db.execute("SELECT 1 FROM route_waits WHERE source='hochi.news' AND retry_at>now()").fetchone())
            self.assertTrue(db.execute("SELECT 1 FROM versions WHERE source_url=%s AND partial", (other_url,)).fetchone())

    def test_hochi_preview_offers_only_the_displayed_public_link_to_the_same_story(self):
        url = "https://hochi.news/articles/20261205-OHT1T50001.html"
        for href, label in (("https://other.test/?page=1", "続きを読む"), ("/articles/other.html?page=1", "続きを読む"),
                            ("?page=1", "ログインして続きを読む"), ("/login", "続きを読む"), ("?page=1&token=x", "続きを読む"),
                            ("https://[invalid", "続きを読む")):
            html = f"""<main><div class="article__wrap"><div class="preview__wrap"><h1 class="preview__title">記事</h1>
              <div class="preview__detail"><p class="preview__text">一般公開の冒頭。</p></div>
              <a class="readmore__label" href="{href}">{label}</a></div></div></main>"""
            with (self.subTest(href=href, label=label), TemporaryDirectory() as folder,
                  patch.object(research, "ROOT", Path(folder)), patch.object(research, "SERVER", False),
                  patch.object(routes, "get_html", return_value=(url, BeautifulSoup(html, "html.parser"))) as opened):
                rec = routes.article("試験馬", url, "記事")
                self.assertEqual(rec["status"], "partial")
                self.assertNotIn("public_continuation_url", rec)
                opened.assert_called_once_with(url)

    @unittest.skipUnless(os.environ.get("KEIBA_RAW_TRIAL_TEST") == "1", "requires isolated PostgreSQL")
    def test_held_history_follows_verified_saved_pages_without_searching(self):
        import corpus
        from profile_db import trial

        self.assertTrue(trial())
        name = "保存分試験"
        seed = dict(type="horse", source="net", name=name, horse_id="horse-one")
        start, selector = raw_pages.entry(seed)
        def page(n):
            return start + "&page=" + str(n)
        def task(n, horse="horse-one"):
            return dict(seed, type="page", horse_id=horse, url=page(n))
        def article(n):
            return dict(url="https://news.netkeiba.com/?pid=news_view&no=" + str(n), title="記事", date_label="2017年1月1日")

        with (TemporaryDirectory() as folder, corpus.connect() as db, db.transaction(force_rollback=True),
              patch.object(corpus, "connect", return_value=nullcontext(db)),
              patch.object(jobs, "connect", return_value=nullcontext(Mock(wraps=db))),
              patch.object(jobs, "ROOT", Path(folder)), patch.object(research, "ROOT", Path(folder)),
              patch.object(research, "SERVER", True), patch.object(jobs, "execute") as external):
            db.execute("CREATE TEMP TABLE route_waits (LIKE collection.route_waits INCLUDING ALL) ON COMMIT DROP")
            source = jobs.create("daily", "original listing fixture", "operation", [], {})
            ident = jobs.create("history", "saved page fixture", "operation",
                                [seed, task(2), task(2, "horse-two"), task(5), task(6), task(7)], {"horse_search": "net"})

            def save_page(n, **overrides):
                record = dict(plan=source, subject=name, channel="net/" + name, observed_at=research.now(),
                              url=page(n), final_url=page(n), head=False, day="2026-12-01", status="ok",
                              selector=selector, candidates=[article(1)], navigation=[page(n + 1)])
                return research.save("listings", {**record, **overrides})

            two = save_page(2)
            three = save_page(3, candidates=[article(1), article(2)])
            save_page(5, status="http_403")
            save_page(6, final_url=page(2))
            corrupt = save_page(7)
            (Path(folder) / "listings" / (corrupt["id"] + ".json")).write_text("{}", encoding="utf-8")
            known = research.save("captures", dict(article(1), status="ok", body="本文", observed_at=research.now(),
                                  version_id=research.digest(article(1)["url"] + "\n本文")))
            db.execute("""INSERT INTO route_waits VALUES
                ('net-news-search',now()+interval '24 hours','net_search_refused'),
                ('news.netkeiba.com',now()+interval '12 hours','article_refused'),
                ('*',now()+interval '1 hour','fixture common wait')""")
            self.assertEqual(jobs.run(ident, steps=8)["items"], {"queued": 6})
            db.execute("DELETE FROM route_waits WHERE source='*'")
            self.assertEqual(jobs.run(ident, steps=1)["items"]["done"], 1)
            after = jobs.run(ident, steps=10)
            self.assertEqual(after["items"], {"done": 4, "queued": 7})
            self.assertEqual(jobs.run(ident, steps=10)["items"], after["items"])
            rows = db.execute("SELECT target,state,result FROM work_items WHERE plan_id=%s ORDER BY position", (ident,)).fetchall()
            done = [w for w in rows if w["state"] == "done"]
            self.assertCountEqual([w["result"]["observations"][0] for w in done],
                                  [two["id"], two["id"], three["id"], three["id"]])
            self.assertTrue(all(w["result"]["reused_listing"] and w["result"]["listing_source_plan"] == source
                                and w["result"]["hits"][0]["capture_id"] == known["id"] and w["result"]["known"] == 1 for w in done))
            self.assertCountEqual([w["target"]["url"] for w in rows if w["target"]["type"] == "selected_article"], [article(2)["url"]])
            self.assertEqual({w["target"]["horse_id"] for w in rows if w["target"].get("url") == page(4)}, {"horse-one", "horse-two"})
            self.assertTrue(db.execute("SELECT retry_at=now()+interval '24 hours' ok FROM route_waits WHERE source='net-news-search'").fetchone()["ok"])
            external.assert_not_called()

    def test_news_session_rejects_different_origin_before_launch(self):
        session = routes.ListingBrowserSession()
        origin = "https://news.example.test/"
        with patch.object(routes, "public_url"), patch.object(routes, "_listing_context") as launch:
            for other in ("https://other.example.test/", "http://news.example.test/", "https://news.example.test:444/"):
                with self.assertRaisesRegex(routes.Unavailable, "unexpected_listing_origin"):
                    session.read(origin, other, "main", {})
            launch.assert_not_called()
        self.assertFalse(session.is_open)

    @unittest.skipUnless(os.environ.get("KEIBA_BROWSER_EXECUTABLE") and os.environ.get("KEIBA_RAW_TRIAL_TEST") == "1",
                         "requires isolated PostgreSQL and Chromium")
    def test_workers_retain_anonymous_cookies_across_successes_and_stop_on_refusal(self):
        import corpus
        import operations
        from profile_db import trial

        self.assertTrue(trial())
        first = "session=fixture-first-value"
        second = "session=fixture-replacement"
        issued = {"/history-one": first, "/set": first, "/rotate": second,
                  "/expire": "session=; Max-Age=0", "/empty": first}
        expected = {"/history-one": None, "/history-two": first, "/set": None, "/peer": first, "/rotate": first,
                    "/expire": second, "/empty": None, "/denied": first}
        received = []
        browsers = []
        launch = routes._listing_context

        @contextmanager
        def observe_browser():
            with launch() as context:
                browsers.append(context.browser)
                yield context

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path not in expected and self.path != "/held":
                    self.send_error(404)
                    return
                received.append((self.path, self.headers.get("Cookie")))
                self.send_response(403 if self.path == "/denied" else 200)
                self.send_header("Content-Type", "text/html")
                if self.path in issued:
                    self.send_header("Set-Cookie", issued[self.path] + "; Path=/; HttpOnly")
                if self.path == "/denied":
                    self.send_header("Retry-After", "90000")
                self.end_headers()
                self.wfile.write(b"<main>listing</main>")

        def target(name):
            return dict(type="horse", source="net", name=name)

        def no_browser_thread():
            self.assertFalse(any(t.name.startswith("news-browser") for t in threading.enumerate()))
            self.assertTrue(browsers)
            self.assertFalse(any(b.is_connected() for b in browsers))

        with (ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, TemporaryDirectory() as folder,
              corpus.connect() as db, db.transaction(force_rollback=True), ExitStack() as stack):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(server.shutdown)
            origin = f"http://127.0.0.1:{server.server_port}"

            def only_fixture(url):
                self.assertTrue(url.startswith(origin + "/"), url)

            # Keep the worker's transactions inside this rollback, with a private route-wait table.
            db.execute("CREATE TEMP TABLE route_waits (LIKE collection.route_waits INCLUDING ALL) ON COMMIT DROP")
            stack.enter_context(patch.object(jobs, "connect", return_value=nullcontext(Mock(wraps=db))))
            for module in (corpus, operations):
                stack.enter_context(patch.object(module, "connect", return_value=nullcontext(db)))
            for module in (jobs, research):
                stack.enter_context(patch.object(module, "ROOT", Path(folder)))
            stack.enter_context(patch.object(research, "SERVER", True))
            stack.enter_context(patch.object(routes, "_listing_context", new=observe_browser))
            stack.enter_context(patch.object(routes, "public_url", side_effect=only_fixture))
            stack.enter_context(patch.object(routes, "pace", side_effect=only_fixture))
            stack.enter_context(patch.object(raw_pages, "entry", side_effect=lambda t: (origin + "/" + t["name"], "main")))
            history = jobs.create("history", "news history fixture", "operation", [target("history-one"), target("history-two")], {})
            def delay(plan, name):
                db.execute("""UPDATE work_items SET ready_at=now()+interval '1 hour'
                    WHERE plan_id=%s AND target->>'name'=%s""", (plan, name))

            def release(plan, name):
                db.execute("UPDATE work_items SET ready_at=NULL WHERE plan_id=%s AND target->>'name'=%s", (plan, name))

            delay(history, "history-two")
            def history_wait(_):
                no_browser_thread()
                self.assertEqual(received, [("/history-one", None)])
                release(history, "history-two")

            with patch.object(jobs, "time") as history_clock:
                history_clock.sleep.side_effect = history_wait
                self.assertEqual(jobs.run(history)["state"], "done")
                history_clock.sleep.assert_called_once()
            no_browser_thread()

            yahoo = dict(type="horse", source="yahoo", name="separate async search")
            first_plan = jobs.create("daily", "news day one", "operation", [target("set"), yahoo, target("rotate")], {})
            peer_plan = jobs.create("daily", "another ready daily plan", "operation", [target("peer")], {})
            next_plan = jobs.create("daily", "news day two", "operation", [target(n) for n in ("expire", "empty", "denied", "held")], {})
            delay(first_plan, "rotate")
            polls = iter(([first_plan, peer_plan], [first_plan], None, [next_plan], [next_plan], []))
            def outstanding(_):
                plans = next(polls)
                if plans is None:
                    # A complete pass found no eligible work. The next poll must run without Chromium.
                    no_browser_thread()
                    self.assertEqual(received, list(expected.items())[:4])
                    release(first_plan, "rotate")
                    return [first_plan]
                return plans

            with (patch.object(operations, "outstanding", side_effect=outstanding),
                  patch.object(operations, "time"), patch.object(jobs.horse_search, "step",
                  new=AsyncMock(return_value=({"route_status": "ok"}, []))) as yahoo_search):
                operations.daily_workers()
            yahoo_search.assert_awaited_once()
            no_browser_thread()
            self.assertEqual(received, list(expected.items()))
            self.assertEqual(jobs.status(next_plan)["items"], {"done": 2, "queued": 2})
            hold = db.execute("""SELECT reason, retry_at = now()+interval '90000 seconds' AS respected
                                 FROM route_waits WHERE source='net-news-search'""").fetchone()
            self.assertEqual(hold, {"reason": "net_search_refused", "respected": True})
            observations = db.execute("""SELECT data FROM observations WHERE family='listings'
                AND data->>'plan' = ANY(%s)""", ([history, first_plan, peer_plan, next_plan],)).fetchall()
            self.assertEqual(len(observations), len(expected))
            for row in observations:
                saved = row["data"]
                path = "/" + saved["subject"]
                self.assertEqual(research.read("listings", saved["id"]), saved)
                self.assertNotIn("fixture-first-value", json.dumps(saved))
                self.assertNotIn("fixture-replacement", json.dumps(saved))
                self.assertEqual(saved["http_evidence"], {"status": 403 if path == "/denied" else 200,
                                 "cookie_sent": expected[path] is not None,
                                 "response_sets_cookie": path in issued,
                                 **({"notice_state": "unrecognized", "redirected": False,
                                     "final_same_origin": True} if path == "/denied" else {}),
                                 **({"idle_cookies_restored": True} if path in ("/history-two", "/rotate") else {}),
                                 "session_reused": path not in ("/set", "/history-one", "/history-two", "/rotate")})

    @unittest.skipUnless(os.environ.get("KEIBA_BROWSER_EXECUTABLE"), "requires Chromium and Playwright")
    def test_suspended_anonymous_browser_respects_cookie_expiry_path_and_close(self):
        first = "fixture-first"
        replacement = "fixture-replacement"
        issue = ["session=" + first + "; Path=/; HttpOnly",
                 "section=fixture-section; Path=/news/; HttpOnly",
                 "short=fixture-expiring; Path=/; Max-Age=5; HttpOnly"]
        issued = {"/issue": issue, "/news/rotate": ["session=" + replacement + "; Path=/; HttpOnly"],
                  "/news/drop": ["session=; Path=/; Max-Age=0", "section=; Path=/news/; Max-Age=0"],
                  "/denied": ["error=fixture-refusal; Path=/; HttpOnly"]}
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/favicon.ico":
                    self.send_error(404)
                    return
                cookies = SimpleCookie(self.headers.get("Cookie") or "")
                received.append((self.path, {key: value.value for key, value in cookies.items()}))
                self.send_response(403 if self.path == "/denied" else 200)
                self.send_header("Content-Type", "text/html")
                for header in issued.get(self.path, ()):
                    self.send_header("Set-Cookie", header)
                self.end_headers()
                self.wfile.write(b"<main>listing</main>")

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, ExitStack() as stack:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(server.shutdown)
            origin = f"http://127.0.0.1:{server.server_port}"
            def local_only(url):
                self.assertTrue(url.startswith(origin + "/"), url)
            stack.enter_context(patch.object(routes, "public_url", side_effect=local_only))
            stack.enter_context(patch.object(routes, "pace", side_effect=local_only))
            session = stack.enter_context(closing(routes.ListingBrowserSession()))

            def read(path, expected_cookies, *, restored=False, reused=False):
                evidence = {}
                before = len(received)
                if path == "/denied":
                    with self.assertRaisesRegex(routes.Unavailable, "http_403"):
                        session.read(origin, origin + path, "main", evidence)
                else:
                    session.read(origin, origin + path, "main", evidence)
                self.assertEqual(received[before:], [(path, expected_cookies)])
                self.assertEqual(evidence["cookie_sent"], bool(expected_cookies))
                self.assertEqual(evidence["response_sets_cookie"], path in issued)
                self.assertEqual(evidence["session_reused"], reused)
                if restored:
                    self.assertIs(evidence["idle_cookies_restored"], True)
                else:
                    self.assertNotIn("idle_cookies_restored", evidence)
                self.assertNotIn("fixture-", json.dumps(evidence))

            read("/issue", {})
            read("/news/before", {"session": first, "section": "fixture-section", "short": "fixture-expiring"}, reused=True)
            session.suspend()
            self.assertFalse(session.is_open)
            self.assertTrue(session.has_state)
            self.assertFalse(any(t.name.startswith("news-browser") for t in threading.enumerate()))
            # Advance past the real browser cookie lifetime while the browser is closed.
            threading.Event().wait(5.3)
            self.assertEqual(len(received), 2)
            read("/public", {"session": first}, restored=True)
            read("/news/rotate", {"session": first, "section": "fixture-section"}, reused=True)
            session.suspend()
            read("/news/drop", {"session": replacement, "section": "fixture-section"}, restored=True)
            session.suspend()
            read("/denied", {})
            self.assertFalse(session.has_state)
            read("/issue", {})
            session.suspend()
            session.close()
            self.assertFalse(session.has_state)
            read("/news/fresh", {})

    @unittest.skipUnless(os.environ.get("KEIBA_BROWSER_EXECUTABLE"), "requires Chromium and Playwright")
    def test_explicit_denial_must_be_visible_in_the_rendered_page(self):
        fixtures = (
            ("<title>403 Forbidden</title>", "title"),
            ("<h1>Access Denied</h1><p>Request refused.</p>", "heading"),
            ("<main>403 Forbidden</main>", "body"),
            ("<main><h1 hidden>403 Forbidden</h1><p>0件</p></main>", None),
            ("<style>.off { display: none }</style><div class=off><h1>403 Forbidden</h1></div>", None),
            ("<div style='opacity:0'><h1>403 Forbidden</h1></div>", None),
            ("<article><h1>403 Forbidden</h1><p>HTTPの解説</p></article>", None),
            ("<h1>検索結果</h1><p>該当する記事は0件です</p>", None),
        )
        with routes._listing_context() as context:
            page = context.new_page()
            for html, expected in fixtures:
                with self.subTest(html=html):
                    page.set_content(html)
                    self.assertEqual(routes._visible_denial_location(page), expected)

    @unittest.skipUnless(os.environ.get("KEIBA_BROWSER_EXECUTABLE"), "requires Chromium and Playwright")
    def test_browser_listing_evidence_is_saved_without_session_secrets(self):
        received = []
        reference = "01234567-89ab-cdef-0123-456789abcdef"

        class Handler(BaseHTTPRequestHandler):
            def version_string(self):
                return "CloudFront" if self.path == "/blocked" else super().version_string()

            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/denied")
                    self.send_header("Set-Cookie", "session=fixture-private; Path=/; HttpOnly")
                    self.end_headers()
                    return
                if self.path not in ("/plain", "/denied", "/ok", "/blocked"):
                    self.send_error(404)
                    return
                received.append((self.path, bool(self.headers.get("Cookie"))))
                self.send_response(200 if self.path == "/ok" else 403)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                if self.path == "/ok":
                    body = '<a class="article" href="/article">sample</a>'
                elif self.path == "/denied":
                    body = f"<p>Too many requests</p><p>Request ID: {reference}</p>"
                elif self.path == "/blocked":
                    body = "<h2>The request could not be satisfied.</h2><p>Request blocked.</p><pre>Generated by cloudfront (CloudFront)</pre>"
                else:
                    self.send_header("Retry-After", "90000")
                    self.send_header("X-Request-ID", "fixture-request-123")
                    self.send_header("Set-Cookie", "session=fixture-private")
                    body = "<h1>Access denied</h1>"
                self.end_headers()
                self.wfile.write((body + "<p>fixture-private</p>").encode())

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, TemporaryDirectory() as folder, ExitStack() as stack:
            origin = f"http://127.0.0.1:{server.server_port}"
            def only_fixture(url):
                self.assertTrue(url.startswith(origin + "/"), url)

            connection = None
            if os.environ.get("KEIBA_RAW_TRIAL_TEST") == "1":
                import corpus
                from profile_db import trial
                self.assertTrue(trial())
                connection = stack.enter_context(corpus.connect())
                stack.enter_context(connection.transaction(force_rollback=True))
                stack.enter_context(patch.object(corpus, "connect", return_value=nullcontext(connection)))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            plan = dict(id=uuid4(), kind="history", scope="operation", input={})
            target = dict(type="horse", source="net", name="fixture")
            records = []
            try:
                with (patch.object(research, "ROOT", Path(folder)), patch.object(research, "SERVER", connection is not None),
                      patch.object(routes, "public_url", side_effect=only_fixture),
                      patch.object(routes, "pace", side_effect=only_fixture)):
                    for path, expected in (("/plain", "http_403"), ("/redirect", "http_403"), ("/ok", "ok"), ("/blocked", "http_403")):
                        with patch.object(raw_pages, "entry", return_value=(origin + path, "a.article")):
                            result, _ = jobs.execute(target, plan)
                        self.assertEqual(result["route_status"], expected)
                        if expected == "http_403":
                            self.assertEqual(result["deferred"], "net_search_refused")
                        saved = research.read("listings", result["observations"][0])
                        self.assertNotIn("fixture-private", json.dumps(saved))
                        if connection is not None:
                            row = connection.execute("SELECT data FROM observations WHERE family='listings' AND id=%s",
                                                     (saved["id"],)).fetchone()
                            self.assertEqual(row["data"], saved)
                        records.append(saved)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(received, [("/plain", False), ("/denied", True), ("/ok", False), ("/blocked", False)])
        self.assertEqual(records[0]["retry_after"], "90000")
        self.assertEqual(records[0]["http_evidence"], dict(status=403, cookie_sent=False,
                         response_sets_cookie=True,
                         redirected=False, final_same_origin=True,
                         reference_source="x-request-id", reference_id="fixture-request-123",
                         displayed_notice="access_denied"))
        self.assertEqual(records[1]["http_evidence"], dict(status=403, cookie_sent=True,
                         response_sets_cookie=False,
                         redirected=True, final_same_origin=True,
                         reference_source="error_page", reference_id=reference, displayed_notice="too_many_requests"))
        self.assertEqual(records[2]["http_evidence"], dict(status=200, cookie_sent=False, response_sets_cookie=False))
        self.assertEqual(records[3]["http_evidence"], dict(status=403, cookie_sent=False, response_sets_cookie=False,
                         redirected=False, final_same_origin=True, notice_template="cloudfront",
                         displayed_notice="request_blocked", matched_public_phrase="request blocked"))

    @unittest.skipUnless(os.environ.get("KEIBA_BROWSER_EXECUTABLE"), "requires Playwright")
    def test_unavailable_browser_evidence_is_unknown(self):
        from playwright.sync_api import Error
        response = Mock(status=403, headers={"x-request-id": "private value / not an id"})
        response.request.header_value.side_effect = Error("closed")
        response.header_values.side_effect = Error("closed")
        page = Mock()
        page.locator.return_value.evaluate.side_effect = Error("detached")
        self.assertEqual(routes.browser_http_evidence(response, page),
                         dict(status=403, cookie_sent=None, response_sets_cookie=None, notice_state="unavailable"))

    def test_error_page_only_retains_public_reason_phrase(self):
        response = Mock(status=403, headers={})
        response.request.header_value.return_value = None
        response.header_values.return_value = []
        page = Mock()
        for text, expected in (
            ("Forbidden\n自動アクセスを制限しています\nprivate-fixture",
             {"displayed_notice": "automated_access_restricted", "matched_public_phrase": "自動アクセスを制限しています"}),
            ("アクセスが集中しています", {"displayed_notice": "site_congestion", "matched_public_phrase": "アクセスが集中しています"}),
            ("Forbidden", {"displayed_notice": "access_denied"}),
            ("private-fixture", {"notice_state": "unrecognized"}), (" ", {"notice_state": "empty"}),
        ):
            with self.subTest(text=text):
                page.locator.return_value.evaluate.return_value = text
                self.assertEqual(routes.browser_http_evidence(response, page),
                                 {"status": 403, "cookie_sent": False, "response_sets_cookie": False, **expected})

    @unittest.skipUnless(os.environ.get("KEIBA_BROWSER_EXECUTABLE"), "requires Playwright")
    def test_cloudfront_block_notice_does_not_guess_the_blocking_rule(self):
        template = "403 ERROR\nThe request could not be satisfied.\n{}\nGenerated by cloudfront (CloudFront)\n{}"
        headers = {"server": "CloudFront", "x-cache": "Error from cloudfront"}
        page = Mock()
        for server, body, display, template_seen in (
            (headers, template.format("Request blocked.", "private-fixture"), "request_blocked", True),
            (headers, template.format("Request blocked.", "too many requests"), "too_many_requests", True),
            (headers, template.format("There might be too much traffic or a configuration error.", ""), None, True),
            (headers, "Private origin content mentioning request blocked.", None, False),
            ({}, template.format("Request blocked.", ""), None, False),
        ):
            with self.subTest(server=server, body=body):
                response = Mock(status=403, headers=server)
                response.request.header_value.return_value = None
                response.header_values.return_value = []
                page.locator.return_value.evaluate.return_value = body
                evidence = routes.browser_http_evidence(response, page)
                self.assertEqual(evidence.get("displayed_notice"), display)
                self.assertEqual(evidence.get("notice_template"), "cloudfront" if template_seen else None)
                self.assertEqual(evidence.get("matched_public_phrase"), "request blocked" if display == "request_blocked" else None)
                self.assertNotIn("private-fixture", json.dumps(evidence))

    def test_article_transport_scope(self):
        self.assertTrue(routes.article_endpoint_error(httpx.ReadTimeout("timed out")))
        self.assertTrue(routes.article_endpoint_error(httpx.ConnectError("[Errno 111] Connection refused")))
        for error in (httpx.PoolTimeout("pool"), httpx.ProxyError("proxy"), OSError(errno.ENOSPC, "disk")):
            self.assertFalse(routes.article_endpoint_error(error))
        error = httpx.ConnectError("local network down")
        error.__cause__ = OSError(errno.ENETUNREACH, "network unreachable")
        self.assertFalse(routes.article_endpoint_error(error))

    def test_selected_article_data_error_is_local_and_outage_propagates(self):
        from psycopg import DataError, OperationalError

        target = dict(type="selected_article", name="馬", url="https://example.test/a", title="記事")
        plan = dict(kind="daily", scope="operation")
        with patch.object(jobs, "capture_url", side_effect=DataError("invalid \x00input")):
            result, further = jobs.execute(target, plan)
        self.assertEqual((result["route_status"], result["failed"], further), ("invalid_article_data", 1, []))
        self.assertFalse(result.get("service_failure"))
        self.assertNotIn("\x00", result["error"])
        with patch.object(jobs, "capture_url", side_effect=OperationalError("connection lost")):
            with self.assertRaises(OperationalError):
                jobs.execute(target, plan)

    @unittest.skipUnless(os.environ.get("KEIBA_RAW_TRIAL_TEST") == "1", "requires isolated PostgreSQL")
    def test_nul_article_preserves_raw_version_and_can_be_reused(self):
        import corpus
        from psycopg.types.json import Jsonb
        from profile_db import trial

        self.assertTrue(trial())
        url = "https://example.test/articles/" + uuid4().hex
        page = BeautifulSoup("<article><h1>馬\x00名</h1><p>前\x00後 / \\u0000 / ␀</p></article>", "html.parser")
        target = dict(type="selected_article", name="馬", url=url, title="記事")
        plan = dict(kind="daily", scope="operation")
        with (
            corpus.connect() as c, c.transaction(force_rollback=True), TemporaryDirectory() as directory,
            patch.object(corpus, "connect", return_value=nullcontext(c)),
            patch.object(research, "ROOT", Path(directory)),
            patch.object(research, "SERVER", True), patch.object(routes, "SERVER", True),
            patch.object(routes, "get_html", return_value=(url, page)) as fetch,
        ):
            first, _ = jobs.execute(target, plan)
            again, _ = jobs.execute(target, plan)
            self.assertEqual((first["saved"], again["known"], fetch.call_count), (1, 1, 1))
            hit = first["hits"][0]
            raw = research.read("captures", hit["capture_id"])
            self.assertIn("前\x00後", raw["body"])
            self.assertEqual(raw["version_id"], research.digest(url + "\n" + raw["body"]))
            # Replaying the original file uses the same capture and version.
            corpus.persist(c, "captures", raw, "server")
            saved = c.execute("""SELECT v.id,v.body,v.title,c.evidence FROM captures c
                JOIN versions v ON v.id=c.version_id WHERE c.id=%s""", (hit["capture_id"],)).fetchone()
            self.assertEqual(saved["id"], raw["version_id"])
            self.assertEqual(saved["body"], raw["body"].replace("\x00", "␀"))
            self.assertIn(r"\u0000", saved["body"])
            self.assertEqual((saved["title"], saved["evidence"]["title"]), ("馬␀名", "馬␀名"))
            stored_work = c.execute("SELECT %s::jsonb AS result", (Jsonb(first),)).fetchone()["result"]
            self.assertEqual(stored_work["hits"][0]["title"], "馬␀名")

    def test_visible_navigation_and_complete_saved_candidates(self):
        root = "https://www.keibalab.jp/topics/backnumber.html"
        page = BeautifulSoup(
            '<ul class="indexContentsList"><li><a href="/topics/9/">共通欄</a></li></ul><ul class="tabList"><li><a href="/topics/1/">一</a></li><li><a href="/topics/2/">二</a></li></ul><ul class="pager"><li class="next"><a href="?page=2">NEXT »</a></li></ul>',
            "html.parser",
        )
        saved = {}

        def keep(_, data):
            saved.update(data)
            return dict(data, id="fixture-list")

        with (
            patch.object(raw_pages, "get_html", return_value=(root, page)),
            patch.object(raw_pages, "save", side_effect=keep),
        ):
            result, more = raw_pages.page_step(
                dict(type="media", source="lab", day="2026-11-28", limit=1),
                dict(id="fixture", kind="history", input={}),
            )
        self.assertEqual(len(saved["candidates"]), 2)
        self.assertEqual(
            (more[0]["count"], more[0]["offset"], more[1]["url"]),
            (2, 0, root + "?page=2"),
        )
        self.assertEqual(result["route_status"], "ok")

    @unittest.skipUnless(os.environ.get("KEIBA_RAW_TRIAL_TEST") == "1", "requires isolated PostgreSQL")
    def test_daily_pages_bridge_a_gap_since_the_previous_observation(self):
        from psycopg.types.json import Jsonb
        from corpus import connect
        from profile_db import trial

        self.assertTrue(trial())
        base = "https://www.keibalab.jp/topics/backnumber.html"
        page = BeautifulSoup(
            '<ul class="tabList"><li><a href="/topics/1/">一</a><time>2026-11-08</time></li></ul>'
            '<a rel="next" href="?page=2">次へ</a>', "html.parser"
        )
        with (
            connect() as connection,
            connection.transaction(force_rollback=True),
            patch.object(raw_pages, "get_html", return_value=(base, page)),
            patch.object(raw_pages, "save", return_value={"id": "saved-list"}),
            patch.object(raw_pages, "connect", return_value=nullcontext(connection)),
        ):
            target = dict(type="media", source="lab", day="2026-11-28", name="frontier-fixture")
            plan = dict(id="fixture", kind="daily", input={"day": target["day"]})
            _, tasks = raw_pages.page_step(target, plan)
            self.assertEqual([t["type"] for t in tasks], ["listing"])
            history = dict(channel="lab/frontier-fixture", head=True, day="2026-11-01",
                           status="ok", candidates=[{"url": base + "/older"}])
            connection.execute("INSERT INTO observations(family,id,data) VALUES ('listings',%s,%s)",
                               ("frontier-fixture", Jsonb(history)))
            _, tasks = raw_pages.page_step(target, plan)
            self.assertEqual([t["type"] for t in tasks], ["listing", "page"])

    def test_rate_limit_does_not_consume_blocked_article(self):
        items = [
            dict(url="https://example.com/" + str(n), title=str(n)) for n in range(3)
        ]
        batch = {}

        def keep(_, data):
            batch.update(data)
            return dict(data, id="batch")

        with (
            patch.object(
                routes, "read", return_value=dict(subject="馬", candidates=items)
            ),
            patch.object(routes, "known_articles", return_value={}),
            patch.object(routes, "save", side_effect=keep),
            patch.object(
                routes,
                "article",
                side_effect=[
                    dict(status="ok", id="a", final_url=items[0]["url"]),
                    dict(status="http_429", id="b", retry_after="90"),
                ],
            ),
        ):
            result = routes.collect("list", 0, 3)
        self.assertEqual(
            (
                result["next_offset"],
                result["remaining"],
                result["deferred"],
                result["retry_after"],
            ),
            (1, 2, "http_429", "90"),
        )
        self.assertEqual(len(batch["results"]), 2)

    def test_no_llm_or_interpretation_queue_in_raw_mode(self):
        with (
            patch.object(research, "SERVER", True),
            patch.object(
                research,
                "collection_policy",
                return_value={"article_interpretation": False},
            ),
            patch.object(research.httpx, "AsyncClient") as client,
        ):
            with self.assertRaisesRegex(ValueError, "保留"):
                asyncio.run(research.interpret("dummy"))
            with self.assertRaisesRegex(ValueError, "保留"):
                jobs.interpretation(["dummy"])
            client.assert_not_called()


@unittest.skipUnless(os.environ.get("KEIBA_RAW_TRIAL_TEST") == "1", "requires isolated PostgreSQL")
class CollectionMonitoringTests(unittest.TestCase):
    def test_dashboard_and_hourly_check_use_real_waits_and_completed_work(self):
        import dashboard
        import health
        import raw_control
        from corpus import connect
        from profile_db import trial

        self.assertTrue(trial())
        ident = uuid4()
        with connect() as c, c.transaction(force_rollback=True):
            c.execute("UPDATE collection_control SET all_paused=false,history_paused=false WHERE singleton")
            c.execute("""INSERT INTO plans(id,kind,label,scope,state,started_at,input,owner)
                VALUES (%s,'daily','monitor fixture','operation','running',now()-interval '2 hours','{}','test')""",
                (ident,))
            c.execute("INSERT INTO work_items(plan_id,position,target) VALUES (%s,0,'{}')", (ident,))
            self.assertEqual(raw_control.operating_status(c)[0], "ワーカー中断・再開待ち")
            c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(ident),))
            self.assertEqual(raw_control.operating_status(c)[0], "原文を収集中")
            c.execute("INSERT INTO route_waits VALUES ('*',now()+interval '1 day','fixture failure')")
            with patch.object(dashboard, "trial", return_value=False):
                html = BeautifulSoup(dashboard.home(c), "html.parser")
            field = html.find("dt", string="運転状態")
            self.assertEqual(field.find_next_sibling("dd").get_text(strip=True), "共通障害で再試行待ち")
            self.assertIn("fixture failure", html.get_text())
            health.record_hourly_progress(c)
            def observation():
                return c.execute("SELECT state,detail FROM health WHERE name='collection_progress'").fetchone()
            first = observation()
            self.assertEqual(first["state"], "failed")
            self.assertIn("共通障害", first["detail"])
            retry_at = c.execute("SELECT retry_at FROM route_waits WHERE source='*'").fetchone()["retry_at"]
            self.assertIn(f"全経路は{retry_at:%m/%d %H:%M} JSTまで待機", first["detail"])
            c.execute("UPDATE route_waits SET retry_at=now()-interval '1 minute' WHERE source='*'")
            health.record_hourly_progress(c)
            self.assertEqual(observation(), first)
            history = uuid4()
            c.execute("""INSERT INTO plans(id,kind,label,scope,state,input,owner)
                VALUES (%s,'history','monitor fixture','operation','waiting','{}','test')""", (history,))
            c.execute("INSERT INTO work_items(plan_id,position,target) VALUES (%s,0,'{}')", (history,))
            c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(history),))
            historical = next(p for p in raw_control.operating_status(c)[3] if p["id"] == history)
            self.assertEqual(historical["state"], "daily_priority")
            c.execute("UPDATE health SET checked_at=now()-interval '2 hours' WHERE name='collection_progress'")
            health.record_hourly_progress(c)
            self.assertIn("1時間以上未完了", observation()["detail"])
            c.execute("UPDATE work_items SET state='done',updated_at=now() WHERE plan_id=%s", (ident,))
            c.execute("UPDATE health SET checked_at=now()-interval '2 hours' WHERE name='collection_progress'")
            health.record_hourly_progress(c)
            self.assertEqual(observation()["state"], "ok")
            c.execute("UPDATE collection_control SET all_paused=true WHERE singleton")
            self.assertEqual(raw_control.operating_status(c)[0], "全収集を手動停止")


@unittest.skipUnless(
    os.environ.get("KEIBA_RAW_TRIAL_TEST") == "1",
    "requires the operator's empty trial database",
)
class PersistedControlTests(unittest.TestCase):
    def test_sticky_stop_same_plan_and_waiting_source(self):
        from collection_mcp import plan_step
        from corpus import connect
        from profile_db import trial
        import raw_control

        self.assertTrue(trial())
        with connect() as c:
            self.assertEqual(
                c.execute("select count(*) n from plans").fetchone()["n"], 0
            )
        ident = jobs.create(
            "history",
            "isolated control check",
            "operation",
            [dict(type="calendar"), dict(type="media", source="lab"), dict(type="media", source="book")],
            {},
        )
        jobs.request_stop(ident)
        self.assertEqual(plan_step(ident)["state"], "paused")
        cli = Path(jobs.__file__).with_name("jobs.py")
        out = subprocess.check_output(
            [sys.executable, "-B", str(cli), "run", ident], text=True
        )
        self.assertIn('"stop_requested": true', out)
        jobs.resume(ident)

        def execute(target, *_args, **_kwargs):
            return (
                dict(route_status="http_429", retry_after="90")
                if target["type"] == "calendar"
                else dict(route_status="no_matching_links")
            ), []

        with patch.object(jobs, "execute", side_effect=execute):
            self.assertEqual(plan_step(ident, 2)["state"], "waiting")
        with connect() as c:
            states = c.execute(
                "SELECT state FROM work_items WHERE plan_id=%s ORDER BY position",
                (ident,),
            ).fetchall()
            self.assertEqual([r["state"] for r in states], ["queued", "queued", "done"])
            self.assertTrue(
                c.execute(
                    "SELECT retry_at>now() AS held FROM route_waits WHERE source='lab'"
                ).fetchone()["held"]
            )
        raw_control.change("pause-all")
        self.assertEqual(plan_step(ident, 1)["state"], "paused")
        with self.assertRaisesRegex(ValueError, "stopped"):
            jobs.create("daily", "blocked", "operation", [], {})
        raw_control.change("resume-all")
        self.assertEqual(jobs.status(ident)["items"], {"done": 1, "queued": 2})


@unittest.skipUnless(os.environ.get("KEIBA_RAW_TRIAL_TEST") == "1", "requires isolated PostgreSQL")
class TransportWorkerTests(unittest.TestCase):
    def test_failed_urls_release_other_articles_and_rejoin_the_same_plan(self):
        from corpus import connect
        from profile_db import trial

        self.assertTrue(trial())
        suffix = uuid4().hex
        bad = "https://first.test/refused/" + suffix
        good = "https://second.test/article/" + suffix
        slow = "https://third.test/timeout/" + suffix
        tail = "https://third.test/next/" + suffix
        listing = research.save("listings", dict(subject="馬", candidates=[
            dict(url=slow, title="更新された記事"), dict(url=tail, title="後続記事")]))

        def selected(url):
            return dict(type="selected_article", source="search", name="馬", url=url, title="検証記事")

        ident = jobs.create("daily", "article retry fixture", "operation", [
            selected(bad), selected(good), dict(type="listing", source="fixture", listing_id=listing["id"], offset=0),
        ], {})
        errors = {bad: httpx.ConnectError("[Errno 111] Connection refused"), slow: httpx.ReadTimeout("timed out")}

        def fetch(url):
            if url in errors:
                raise errors[url]
            return url, BeautifulSoup("<article><p>保存を確認する本文</p></article>", "html.parser")

        with patch.object(routes, "get_html", side_effect=fetch) as fetched:
            self.assertEqual(jobs.run(ident, steps=6)["items"], {"done": 3, "queued": 2})
            self.assertCountEqual([call.args[0] for call in fetched.call_args_list], [bad, good, slow, tail])
            with connect() as c:
                pending = c.execute("""SELECT target, result, ready_at BETWEEN now()+interval '59 min'
                    AND now()+interval '61 min' AS held FROM work_items WHERE plan_id=%s AND state='queued'""",
                    (ident,)).fetchall()
                self.assertTrue(all(row["held"] for row in pending))
                retry = next(row["target"] for row in pending if row["target"]["url"] == slow)
                self.assertEqual((retry["listing_id"], retry["revisit"]), (listing["id"], True))
                self.assertEqual(research.read("captures", retry["retry_capture_id"])["status"], "timed out")
                self.assertFalse(c.execute("SELECT 1 FROM route_waits WHERE source='*' AND retry_at>now()").fetchone())
                urls = c.execute("SELECT source_url FROM versions WHERE source_url IN (%s,%s)", (good,tail)).fetchall()
                self.assertCountEqual([row["source_url"] for row in urls], [good,tail])
                # Advance only these fixture items to their first due time.
                c.execute("UPDATE work_items SET ready_at=now() WHERE plan_id=%s AND state='queued'", (ident,))
            del errors[slow]
            self.assertEqual(jobs.run(ident, steps=3)["items"], {"done": 4, "queued": 1})
            with connect() as c:
                remaining = c.execute("""SELECT target->>'url' AS url, result->>'retry_after' AS delay,
                    ready_at>now()+interval '23 hours' AS held FROM work_items WHERE plan_id=%s AND state='queued'""",
                    (ident,)).fetchone()
                self.assertEqual(remaining, dict(url=bad, delay="86400", held=True))
                recovered = c.execute("""SELECT evidence->>'listing_id' AS listing FROM captures
                    WHERE requested_key=%s AND version_id IS NOT NULL""", (slow,)).fetchone()
                self.assertEqual(recovered["listing"], listing["id"])
                c.execute("UPDATE work_items SET ready_at=now() WHERE plan_id=%s AND state='queued'", (ident,))
            del errors[bad]
            self.assertEqual(jobs.run(ident, steps=2)["state"], "done")
