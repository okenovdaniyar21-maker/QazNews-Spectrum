import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

import ai
import analyzer
import collector
import fulltext
import run
import server
import test_parsers


class ParserTests(unittest.TestCase):
    def test_existing_regressions(self):
        for test in (test_parsers.test_feeds, test_parsers.test_article_text,
                     test_parsers.test_enrichment_budget_and_cache, test_parsers.test_news_sitemap):
            with self.subTest(test=test.__name__):
                test()

    def test_public_rss_and_nested_sitemap_recover_direct_links(self):
        host = "https://publisher.example"
        when = "2026-11-27T10:30:00Z"
        pages = {
            host + "/robots.txt": ("User-agent: *\nDisallow: /private\nSitemap: /maps.xml", "text/plain"),
            host + "/": ('<link rel="alternate" type="application/atom+xml" href="/feed">', "text/html"),
            host + "/feed": ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Atom headline</title>'
                              f'<link href="/from-atom"/><updated>{when}</updated><content type="html">'
                              '&lt;p&gt;A full feed article.&lt;/p&gt;</content></entry></feed>', "text/xml"),
            host + "/maps.xml": (f"<sitemapindex><sitemap><loc>{host}/news.xml</loc></sitemap>"
                                  f"<sitemap><loc>{host}/private/map.xml</loc></sitemap></sitemapindex>", "text/xml"),
            host + "/news.xml": (f"<urlset><url><loc>{host}/from-map</loc><news><title>News from map</title>"
                                 f"<publication_date>{when}</publication_date></news></url></urlset>", "text/xml"),
            host + "/from-map": ('<article><p>' + 'Visible full article. ' * 20 + '</p></article>', "text/html"),
        }
        network = fulltext.Network()
        network.get = Mock(side_effect=lambda url, *a, **kw: pages[url])
        network.pace = Mock(return_value=True)
        source = {"id": "p", "domain": "publisher.example", "group": "gov", "fetch": [{"type": "gnews"}]}
        wrapper = "https://news.google.com/rss/articles/"
        articles = [{"source_id": "p", "title": title, "url": wrapper + str(i), "published": when}
                    for i, title in enumerate(("Atom headline", "News from map"))]
        with patch.object(fulltext, "Network", return_value=network):
            self.assertEqual(collector.recover_publisher_links(articles, {"p": source}, log=lambda _: None), 2)
            with tempfile.TemporaryDirectory() as tmp, patch.object(fulltext, "CACHE", Path(tmp) / "texts.json"):
                fulltext.enrich_articles(articles, {"p": source}, log=lambda _: None)
        self.assertEqual([a["fulltext"]["status"] for a in articles], ["available", "available"])
        self.assertEqual(articles[1]["url"], host + "/from-map")
        self.assertEqual(articles[1]["discovery_url"], wrapper + "1")
        self.assertFalse(any("/private/" in call.args[0] for call in network.get.call_args_list))

    def test_public_structured_text_requires_free_marker(self):
        network = Mock()
        network.robots.return_value.can_fetch.return_value = True
        length = "Visible paragraph in the public version. " * 20
        url = "https://publisher.example/news"

        def make(free):
            data = {"@graph": [{"@type": "NewsArticle", "articleBody": length, **free}]}
            return '<script type="application/ld+json">' + json.dumps(data) + "</script>", "text/html"

        for marker, expected in (({}, "unavailable"), ({"isAccessibleForFree": False}, "paywalled"),
                                 ({"isAccessibleForFree": True}, "available")):
            with self.subTest(marker=marker):
                network.get.return_value = make(marker)
                self.assertEqual(fulltext.extract(url, network=network)["status"], expected)

    def test_restore_saved_text_requires_same_publication(self):
        article = {"id": "1", "source_id": "p", "title": "A story", "published": "2026-11-27",
                   "url": "https://publisher.example/story"}
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            old = {**article, "fulltext": fulltext.present("Full text.", article["url"])}
            collector.write_atomic(folder / "articles-1.json", json.dumps({"articles": [old]}))
            other = {**article, "published": "2026-11-20"}
            self.assertEqual(collector.restore_saved_texts([other], folder), 0)
            self.assertEqual(collector.restore_saved_texts([article], folder), 1)
            self.assertEqual(article["fulltext"]["text"], "Full text.")


def api_answer(content):
    return {"model": "example/model:free", "choices": [{"finish_reason": "stop", "message": {"content": content}}]}


def story_answer():
    return {"headline": "Neutral title", "summary": ["Summary"],
            "views": {g: "A point of view" if g == "gov" else "" for g in ai.GROUP_RU},
            "differences": []}


class AITests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        for patcher in (patch.object(ai, "CACHE", self.folder / "ai.sqlite3"),
                        patch.object(ai.time, "sleep"), patch.object(ai, "_next_request", 0.0),
                        patch.object(ai, "_cooldown_until", 0.0)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.config = {"key": "test-key", "model": "example/model:free", "fallback": "openrouter/free", "limit": 2}
        self.log = Mock()
        source = {"id": "1", "source": "Media", "group": "gov", "title": "Title", "url": "https://publisher.example"}
        self.story = {"title": "Story", "articles": [source],
                      "percents": dict.fromkeys(ai.GROUP_RU, 25), "sources_count": 2}

    def test_env_reloads_and_rejects_paid_models(self):
        with patch.object(ai, "ROOT", self.folder), patch.dict(os.environ, {}, clear=True):
            env = self.folder / ".env"
            env.write_text("OPENROUTER_API_KEY=first\n", encoding="utf-8-sig")
            self.assertEqual(ai.settings()["key"], "first")
            env.write_text("OPENROUTER_API_KEY=second\nOPENROUTER_MODEL=paid/model\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                ai.settings()
            with patch.dict(os.environ, {"OPENROUTER_MODEL": ai.FREE_ROUTER}):
                self.assertEqual(ai.settings()["key"], "second")

    def test_cache_reuses_story_and_brief_and_invalidates_changed_text(self):
        out = {"stories": [self.story]}
        responses = [api_answer(json.dumps(story_answer())), api_answer('{"bullets":["Brief"],"pattern":"Pattern"}')]
        with patch.object(ai, "_post", side_effect=responses) as post:
            session = ai.Session(self.config)
            self.assertEqual(ai.enrich(out, log=self.log, session=session), 1)
            self.assertEqual(ai.briefing(out, log=self.log, session=session)["pattern"], "Pattern")
            self.assertEqual(session.calls, 2)
            self.assertEqual(post.call_args_list[0].args[0]["model"], "example/model:free")

        with patch.object(ai, "_post") as post:
            offline = ai.Session({**self.config, "key": ""})
            ai.enrich(out, log=self.log, session=offline)
            ai.briefing(out, log=self.log, session=offline)
            self.assertEqual(offline.hits, 2)
            self.story["articles"][0]["fulltext"] = fulltext.present("New evidence", self.story["articles"][0]["url"])
            ai.enrich(out, log=self.log, session=offline)
            self.assertEqual(offline.hits, 2)
            post.assert_not_called()

    def test_validated_fallback_and_shared_budget(self):
        out = {"stories": [self.story]}
        with patch.object(ai, "_post", side_effect=[api_answer('{"headline":42}'), api_answer(json.dumps(story_answer()))]) as post:
            session = ai.Session(self.config)
            ai.enrich(out, session=session, log=self.log)
            self.assertEqual(self.story["ai"]["summary"], ["Summary"])
            self.assertEqual(post.call_args_list[1].args[0]["model"], ai.FREE_ROUTER)
            self.assertIsNone(ai.briefing(out, session=session, log=self.log))
            self.assertEqual(post.call_count, 2)

    def test_accepts_fenced_partial_json_without_reasking(self):
        response = {"headline": "Банк изменил условия", "summary": "Изменены условия кредита.",
                    "views": {"gov": {"framing": "Новости банка"}, "telegram": "unsupported"},
                    "extra": "ignore"}
        content = "Готово:\n```json\n" + json.dumps([response], ensure_ascii=False) + "\n```"
        with patch.object(ai, "_post", return_value=api_answer(content)) as post:
            session = ai.Session(self.config)
            ai.enrich({"stories": [self.story]}, session=session, log=self.log)
            post.assert_called_once()
        value = self.story["ai"]
        self.assertEqual(value["summary"], ["Изменены условия кредита."])
        self.assertEqual(value["views"], {"gov": {"framing": "Новости банка"}})
        self.assertEqual(value["differences"], [])
        self.assertNotIn("extra", value)
        self.assertNotIn("headline_tags", value)

    def test_truncation_retries_in_json_mode_then_prefers_it(self):
        truncated = api_answer('{"headline":"partial')
        truncated["choices"][0]["finish_reason"] = "length"
        answer = api_answer(json.dumps(story_answer()))
        cfg = {**self.config, "model": ai.FREE_ROUTER, "limit": 3}
        with patch.object(ai, "_post", side_effect=[truncated, answer, answer]) as post:
            session = ai.Session(cfg)
            args = (ai.SYSTEM, "A real article", ai.SCHEMA, "story_comparison")
            self.assertEqual(session.chat(*args)[0]["summary"], ["Summary"])
            self.assertEqual(session.chat(*args)[0]["summary"], ["Summary"])
            first, retry, next_story = (call.args[0] for call in post.call_args_list)
            self.assertEqual(first["response_format"]["type"], "json_schema")
            self.assertEqual(retry["response_format"]["type"], "json_object")
            self.assertGreater(retry["max_tokens"], first["max_tokens"])
            self.assertEqual(retry["plugins"], [{"id": "response-healing"}])
            self.assertEqual(next_story["response_format"]["type"], "json_object")

    def test_diagnostics_distinguish_missing_core_fields_from_truncation(self):
        truncated = api_answer('{"headline":"valid","summary":["some evidence"]}')
        truncated["choices"][0]["finish_reason"] = "length"
        cases = ((truncated, "обрезан"), (api_answer("not JSON"), "синтаксис"),
                 (api_answer('{"headline":"valid"}'), "заголовок или сводка"))
        for response, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ai.ResponseError, message):
                ai._decode(response, ai.SCHEMA)

    def test_auth_rate_limit_and_network_fail_gracefully(self):
        out = {"stories": [self.story]}
        for error in (urllib.error.HTTPError(ai.API, 401, "", {}, None),
                      urllib.error.URLError("DNS unavailable"),
                      urllib.error.HTTPError(ai.API, 429, "", {"Retry-After": "61"}, None)):
            with self.subTest(error=error), patch.object(ai, "_post", side_effect=error) as post:
                session = ai.Session(self.config)
                ai.enrich(out, session=session, log=self.log)
                self.assertIsNone(ai.briefing(out, session=session, log=self.log))
                self.assertEqual(post.call_count, 1)
                self.assertTrue(session.stopped)


class PipelineTests(unittest.TestCase):
    def test_end_to_end_build_and_server_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            web, data = base / "web", base / "data"
            web.mkdir()
            data.mkdir()
            (web / "app.html").write_bytes((run.WEB / "app.html").read_bytes())
            fixture = json.loads((run.DATA / "articles.json").read_text(encoding="utf-8"))
            collector.write_atomic(data / "articles.json", json.dumps(fixture, ensure_ascii=False))
            before = (data / "articles.json").read_bytes()
            with (patch.object(run, "DATA", data), patch.object(run, "WEB", web),
                  patch.object(collector, "collect", return_value={"articles": [], "meta": {}})):
                result = run.pipeline(offline=False, use_ai=False, log=lambda _: None)
                self.assertEqual((data / "articles.json").read_bytes(), before)
                self.assertEqual(result["meta"]["articles"], len(fixture["articles"]))
                self.assertTrue(result["stories"])
                self.assertIn("window.__DATA__ = {", (web / "index.html").read_text(encoding="utf-8"))
                def request(path, method="GET"):
                    raw = f"{method} {path} HTTP/1.0\r\nHost: localhost\r\n\r\n".encode()
                    conn = Mock()
                    conn.makefile.return_value = io.BytesIO(raw)
                    server.Handler(conn, ("127.0.0.1", 8000), Mock())
                    response = b"".join(call.args[0] for call in conn.sendall.call_args_list)
                    head, body = response.split(b"\r\n\r\n", 1)
                    self.assertIn(b"200 OK", head)
                    return body

                live = json.loads(request("/api/data"))
                self.assertEqual(live["meta"]["stories"], result["meta"]["stories"])
                self.assertIn(b"QAZNEWS", request("/"))
                self.assertIn("running", json.loads(request("/api/status")))
                with patch.object(server, "refresh", return_value=True) as refresh:
                    self.assertTrue(json.loads(request("/api/refresh", "POST"))["started"])
                    refresh.assert_called_once()
                with patch.object(server, "search", return_value={"stories": []}) as search:
                    self.assertEqual(json.loads(request("/api/search?q=test&w=7d"))["stories"], [])
                    search.assert_called_once_with("test", "7d")


if __name__ == "__main__":
    unittest.main()
