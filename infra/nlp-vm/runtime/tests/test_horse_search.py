"""Horse discovery must reach other publishers, preserve old work and respect refusals."""

import asyncio
import gzip
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from uuid import NAMESPACE_URL, uuid4, uuid5

runtime = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(runtime))
repo = next((p for p in runtime.parents if (p / "poc/search_research").is_dir()), None)
if repo:
    sys.path.insert(0, str(repo / "poc/search_research"))
os.environ.setdefault("KEIBA_RESEARCH_DIR", "/tmp/keiba-search-fixtures")

import horse_search
import jobs


class ArticleSearchTests(unittest.TestCase):
    def run_step(self, rows, target=None, status="ok"):
        returned = dict(status=status, search_id="observation", results=rows)
        target = target or dict(type="horse", name="架空馬", horse_id="42", source="yahoo")
        with patch.object(horse_search, "recorded_search", AsyncMock(return_value=returned)):
            return asyncio.run(horse_search.step(target, {"id": "plan"}))

    def test_search_result_pages_do_not_become_articles(self):
        indexes = [
            "https://search.yahoo.co.jp/image/search?p=horse",
            "https://auctions.yahoo.co.jp/search/search/?p=horse",
            "https://blogtag.ameba.jp/news/keiba",
            "https://search.yahoo.co.jp/realtime/search?p=horse",
        ]
        articles = [
            "https://search.yahoo.co.jp/realtime/search/matome/123",
            "https://news.yahoo.co.jp/articles/abc",
            "https://ameblo.jp/sample/entry-123.html",
        ]
        rows = [dict(url=url, title="調教後の騎手インタビュー") for url in indexes + articles]
        result, follow = self.run_step(rows)
        self.assertEqual(result["candidate_count"], len(articles))
        self.assertEqual([t["url"] for t in follow if t["type"] == "selected_article"], articles)
        self.assertEqual([t["rank"] for t in follow if t["type"] == "selected_article"], [5, 6, 7])

    def test_previously_queued_search_result_page_finishes_without_fetch(self):
        target = dict(type="selected_article", source="search", name="架空馬", title="騎手の談話",
                      url="https://search.yahoo.co.jp/realtime/search?p=horse",
                      search_id="original-search", queue_key="web-article/existing")
        plan = dict(kind="daily", scope="operation")
        with patch.object(jobs, "capture_url", return_value={"status": "ok", "known": True}) as fetch:
            result, follow = jobs.execute(target, plan)
            self.assertEqual((result["route_status"], result.get("skipped"), follow),
                             ("no_matching_links", "search_results_page", []))
            fetch.assert_not_called()
            jobs.execute(dict(target, url="https://search.yahoo.co.jp/realtime/search/matome/123"), plan)
            fetch.assert_called_once()

    def test_article_links_keep_publishers_and_skip_profiles_and_duplicate_url(self):
        rows = [dict(url=url,title=title) for url,title in [
            ("https://db.netkeiba.com/horse/42/", "架空馬 | 競走馬データ"),
            ("https://example.jp/news/1", "新馬戦"),
            ("https://example.jp/news/1?utm_source=x", "新馬戦"),
            ("https://example.jp/news/2", "新馬戦後"),
            ("https://example.org/articles/22", "厩舎を訪問"),
            ("https://race.netkeiba.com/race/comment.html?race_id=1", "厩舎コメント | 京都"),
        ]]
        result, work = self.run_step(rows)
        self.assertEqual(result["publishers"], ["example.jp", "example.org"])
        self.assertEqual([w["rank"] for w in work], [2, 5, 4])
        self.assertTrue(all(w["search_id"] == "observation" for w in work))

    def test_refine_uses_actual_race_or_career_year_and_rotates_the_publisher(self):
        target = dict(type="horse", name="架空馬", source="yahoo", last="20180421", race="京都記念")
        row = dict(url="https://news.netkeiba.com/?pid=news_view&no=1", title="京都記念")
        result, (_, refine) = self.run_step([row], target)
        self.assertIn("京都記念", result["search_query"])
        query = horse_search.query_for(refine)
        self.assertIn("2018", query)
        self.assertIn("-site:netkeiba.com", query)
        _, follow = self.run_step([], refine, "zero")
        self.assertEqual(follow, [])
        self.assertIn("-site:netkeiba.com", horse_search.query_for(dict(target, type="horse_web")))

    def test_blocked_search_is_pending_and_honours_a_later_retry_time(self):
        result, follow = self.run_step([], status="blocked")
        self.assertEqual((result["route_status"], follow), ("search_wait", []))
        when = datetime.now(timezone.utc) + timedelta(days=2)
        self.assertGreater(horse_search.retry_seconds(dict(status="rate_limited", detail=f"retryable_at={when.isoformat()}")), 170000)

    def test_sparse_result_horses_share_one_race_search(self):
        origin = dict(type="horse", stage="result", origin="202611290801", source="yahoo")
        _, first = self.run_step([], dict(origin, name="馬一"), "zero")
        _, second = self.run_step([], dict(origin, name="馬二"), "zero")
        self.assertEqual(first[0]["queue_key"], second[0]["queue_key"])
        db = Mock()
        db.execute.return_value.fetchone.return_value = {"runner": "結果表の先頭馬"}
        from contextlib import nullcontext
        with patch.object(horse_search, "connect", return_value=nullcontext(db)):
            result, _ = self.run_step([], first[0], "zero")
        self.assertEqual(result["search_subject"], "2026年11月29日 京都1R")
        self.assertIn("結果表の先頭馬", result["search_query"])
        self.assertNotIn("馬一", result["search_query"])

    def test_net_only_history_keeps_original_plan_id_for_an_old_caller(self):
        roster = Mock()
        roster.read_bytes.return_value = gzip.compress(json.dumps({"horses":[{"horse_id":"42","name":"馬","years":["2018"]}]}).encode())
        with patch.object(jobs, "history_roster_file", return_value=roster), patch.object(jobs, "create") as create:
            jobs.history(source="yahoo", media=["lab"])
        definition = create.call_args.args[4]
        old = {**definition, "source": "net", "media": ["lab"]}
        old.pop("horse_search")
        old.pop("history_search_deadline")
        original_id = uuid5(NAMESPACE_URL, "keiba-history/" + json.dumps(old, sort_keys=True))
        self.assertEqual(create.call_args.kwargs["ident"], str(original_id))
        self.assertEqual([(w["type"], w["source"]) for w in create.call_args.args[3]], [("horse", "net")])
        self.assertEqual(definition["horse_search"], "net")
        self.assertEqual(definition["media"], [])

    def test_daily_keeps_yahoo_and_media(self):
        with patch.object(jobs, "create") as create:
            jobs.daily("2026-12-09", sources=["lab", "hochi"])
        self.assertEqual(create.call_args.args[4]["horse_search"], "yahoo")
        self.assertEqual({w["source"] for w in create.call_args.args[3] if w["type"] == "media"},
                         {"lab", "hochi"})

    def test_history_agent_preserves_the_daily_web_route(self):
        from contextlib import nullcontext
        import collection_mcp

        db = Mock()
        db.execute.return_value.fetchone.return_value = {"input": {"horse_search": "net"}}
        with patch.object(collection_mcp, "check_plan", side_effect=["history", "daily"]), \
             patch.object(collection_mcp, "trial", return_value=False), \
             patch.object(collection_mcp, "connect", return_value=nullcontext(db)), \
             patch.object(collection_mcp, "recorded_search", new_callable=AsyncMock) as yahoo:
            with self.assertRaisesRegex(ValueError, "netkeiba"):
                asyncio.run(collection_mcp.plan_search("history", "馬", "馬 競馬"))
            yahoo.assert_not_awaited()
            asyncio.run(collection_mcp.plan_search("daily", "馬", "馬 競馬"))
            yahoo.assert_awaited_once_with("daily", "馬", "馬 競馬", 6)

    def test_archive_matches_shared_suffixes_and_normalized_names(self):
        from history_archive import HorseNames

        names = HorseNames(["スター", "ブルースター", "スタート"])
        self.assertEqual(names.matches("ﾌﾞﾙｰｽﾀｰが走る。スターも出走。"), {"スター", "ブルースター"})
        self.assertEqual(names.matches("ブルー\nスタート"), {"スター", "スタート"})


@unittest.skipUnless(os.environ.get("KEIBA_RAW_TRIAL_TEST") == "1", "requires isolated PostgreSQL")
class StoredSearchTests(unittest.TestCase):
    def test_fresh_runs_alternate_new_and_previously_searched_horses(self):
        from corpus import connect
        from profile_db import trial

        self.assertTrue(trial())
        ident = jobs.create("history", "two old and two new", "operation", [
            dict(type=kind, source="yahoo", name=str(i)) for i,kind in enumerate(("horse","horse","horse_web","horse_web"))
        ], {"horse_search":"yahoo"})
        with patch.object(jobs,"execute",return_value=({"route_status":"ok"}, [])):
            for _ in range(2):
                jobs.run(ident, 1)
        with connect() as c:
            self.assertEqual([r["position"] for r in c.execute(
                "SELECT position FROM work_items WHERE plan_id=%s AND state='done' ORDER BY position", (ident,))], [0,2])

    def test_refused_news_search_holds_just_that_route(self):
        from corpus import connect
        from profile_db import trial

        self.assertTrue(trial())
        ident = jobs.create("history", "refused listing", "operation",
                            [dict(type="page", source="net", name="馬"),
                             dict(type="selected_article", source="search", name="馬", url="https://other.example/article/1", title="談話")], {})
        with patch.object(jobs.raw_pages, "page_step", return_value=({"route_status":"http_403"}, [])), \
             patch.object(jobs, "capture_url", return_value={"status":"ok","known":True,"capture_id":"old"}):
            jobs.run(ident, 2)
        with connect() as c:
            self.assertEqual([r["state"] for r in c.execute("SELECT state FROM work_items WHERE plan_id=%s ORDER BY position", (ident,))], ["queued", "done"])
            self.assertTrue(c.execute("SELECT retry_at>now()+interval '23 hours' ok FROM route_waits WHERE source='net-news-search'").fetchone()["ok"])

    def test_worker_cache_lineage_and_provider_only_hold(self):
        from corpus import connect
        from profile_db import trial
        from research import save

        self.assertTrue(trial())
        name = "試験馬" + uuid4().hex[:6]
        target = dict(type="horse", name=name, source="yahoo", horse_id="42")
        ident = jobs.create("history", "isolated Yahoo", "operation", [target], {"horse_search": "yahoo"})
        observed = dict(subject=name, query=horse_search.query_for(target), requested=8, status="ok",
                        observed_at=datetime.now(timezone.utc).isoformat(),
                        results=[dict(url="https://publisher.example/news/2",title="架空の取材")])
        doc = save("searches", observed)
        with patch.object(horse_search, "search", AsyncMock(return_value=dict(
                search_id=doc["id"], status="ok", results=observed["results"]))) as provider:
            jobs.run(ident, 1)
            other = jobs.create("daily", "same query", "operation", [], {})
            cached = asyncio.run(horse_search.recorded_search(other, name, observed["query"]))
            self.assertTrue(cached["reused"])
            self.assertEqual(provider.await_count, 1)
        with connect() as c:
            rows = c.execute("SELECT target,state,result FROM work_items WHERE plan_id=%s ORDER BY position", (ident,)).fetchall()
            self.assertEqual(rows[0]["state"], "done")
            self.assertEqual(rows[1]["target"]["search_id"], doc["id"])
            self.assertEqual(rows[2]["target"]["type"], "web_refine")
            self.assertEqual(c.execute("SELECT count(*) n FROM agent_searches WHERE search_id=%s", (doc["id"],)).fetchone()["n"], 2)
            c.execute("UPDATE route_waits SET retry_at=now() WHERE source='yahoo'")
        blocked = dict(search_id=uuid4().hex,status="blocked",results=[],detail="http=403")
        with patch.object(horse_search, "search", AsyncMock(return_value=blocked)):
            asyncio.run(horse_search.recorded_search(other, name, "別の競走"))
        with connect() as c:
            self.assertTrue(c.execute("SELECT retry_at>now()+interval '23 hours' ok FROM route_waits WHERE source='yahoo'").fetchone()["ok"])
            self.assertFalse(c.execute("SELECT 1 FROM route_waits WHERE source='*' AND retry_at>now()").fetchone())
