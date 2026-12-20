"""Fixed public search examples. No network or provider credentials required."""
import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from miniagent.tools import ToolRegistry, bing, search_quality, web


def rss(*items):
    body = "".join(f"<item><title>{title}</title><link>{url}</link>"
                   "<pubDate>周四, 17 12月 2026 11:01:00 GMT</pubDate></item>" for title, url in items)
    return None, "text/xml", f"<rss><channel>{body}</channel></rss>"


EMPTY_HTML = None, "text/html", '<li class="b_no"></li>'


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.approve = Mock(return_value=True)
        self.tools = ToolRegistry(Path.cwd(), None, self.approve, lambda value: value)
        self.tools.search_enabled = True
        request = patch.object(web, "_request")
        self.send = request.start()
        self.addCleanup(request.stop)

    def search(self, query, *responses, **kwargs):
        self.send.side_effect = responses
        return self.tools.execute("web_search", dict(query=query, **kwargs))

    def test_discovery_retries_and_separates_feed_date(self):
        query = "最新 大模型 发布 新闻 本周 OpenAI Gemini Claude DeepSeek 2026"
        unrelated = rss(("最新新闻 2026 发布", "https://portal.example/"), ("电视剧", "https://tv.example/"))
        hit = rss(("大模型发布时间轴", "https://ai.example/models"), ("模型发布", "https://ai.example/report"))
        result = self.search(query, unrelated, hit, category="news")
        self.assertEqual(result["queries_used"], [query, "大模型发布"])
        self.assertEqual(result["quality"], "good")
        self.assertEqual(result["request_count"], 2)
        self.assertEqual(result["returned_count"], 2)
        self.assertEqual(result["total_candidates"], 4)
        item = result["results"][0]
        self.assertEqual(item["search_result_date"], "2026-12-17")
        self.assertEqual(item["published_date"], "")
        self.assertEqual(item["date_source"], "bing_rss_pubDate")
        self.assertEqual(item["date_confidence"], "low")
        self.assertIn("feed timestamp", result["date_note"])
        self.assertNotIn("source_note", result)
        self.assertEqual(bing.result_date("Thu, 17 Dec 2026 12:00:00 GMT"), "2026-12-17")
        self.assertEqual(bing.result_date("not a date"), "")

    def test_empty_rss_html_and_domain_budget(self):
        offsite = rss(("GPT-6.3 Astra", "https://fakeopenai.com/page"))
        result = self.search("site:openai.com GPT-6.3 Astra", offsite, offsite, EMPTY_HTML)
        self.assertEqual(result["results"], [])
        self.assertEqual(result["quality"], "empty")
        self.assertEqual(result["suggested_sources"], ["https://openai.com/news/"])
        self.assertIn("unvisited", result["source_note"])
        self.assertNotIn("date_note", result)
        self.assertEqual(self.approve.call_count, 3)
        urls = [parse_qs(urlsplit(call.args[0]).query) for call in self.send.call_args_list]
        self.assertTrue(all("site:openai.com" in item["q"][0] for item in urls))
        self.assertNotEqual(urls[0]["q"], urls[1]["q"])
        self.assertNotIn("format", urls[2])

    def test_domain_intersection(self):
        result = self.search("site:openai.com GPT", domains=["example.org"])
        self.assertEqual(result["error_code"], "INVALID_ARGUMENT")
        self.send.assert_not_called()
        result = self.search("site:openai.com GPT", rss(("GPT", "https://openai.com/x"),
                             ("GPT", "https://docs.openai.com/gpt")), domains=["docs.openai.com"])
        self.assertEqual([r["url"] for r in result["results"]], ["https://docs.openai.com/gpt"])

    def test_weak_results_recover_via_html(self):
        html = '<li class="b_algo"><h2><a href="https://example.org/report">OpenAI 发布新模型</a></h2></li>'
        result = self.search("OpenAI latest model release", rss(("OpenAI 价格", "https://example.org/")),
                             rss(), (None, "text/html", html))
        self.assertEqual(result["queries_used"][-1], "OpenAI 新模型")
        self.assertEqual(result["quality"], "good")
        self.assertEqual(result["results"][0]["title"], "OpenAI 发布新模型")

    def test_irrelevant_and_empty_are_distinct(self):
        result = self.search("大模型发布", rss(("今日头条", "https://news.example/")), EMPTY_HTML)
        self.assertEqual(result["quality"], "irrelevant")
        self.assertEqual(result["results"], [])
        result = self.search("hello", rss(), EMPTY_HTML)
        self.assertEqual(result["quality"], "empty")
        self.assertEqual(result["request_count"], 2)

    def test_low_quality_preserves_hits_if_followup_fails(self):
        items = rss(("Python", "https://python.org/doc"), ("foo", "https://example.org/a"),
                    ("bar", "https://example.org/b"))
        result = self.search("Python", items, web.ToolError("HTTP 503", "WEB_ERROR"))
        self.assertEqual(result["quality"], "low")
        self.assertEqual(result["returned_count"], 1)

    def test_missing_subject_triggers_retry_even_on_official_site(self):
        result = self.search("Python asyncio documentation",
                             rss(("Python documentation", "https://docs.python.org/")),
                             rss(("Python asyncio documentation", "https://docs.python.org/asyncio")))
        self.assertEqual(result["queries_used"][-1], "asyncio Python documentation")
        self.assertEqual(result["results"][0]["url"], "https://docs.python.org/asyncio")

    def test_exact_and_operator_queries(self):
        for query in ('"GPT-6.3 Astra"', 'GPT-6.3 Astra', 'Python OR Go', 'foo -bar', 'filetype:pdf hello'):
            self.assertIsNone(search_quality.refine(query, []))
        self.assertEqual(search_quality.refine("最新大模型新闻", []), "大模型发布")
        self.assertEqual(search_quality.refine("大模型 发布", []), "大模型发布")
        exact = rss(("GPT-6.3 Astra", "https://example.org/a#one"),
                    ("GPT-6.3 Astra", "https://example.org/a#two"))
        result = self.search('"GPT-6.3 Astra"', exact)
        self.assertEqual(result["total_candidates"], 1)
        self.send.assert_called_once()

    def test_official_preference_and_price_intent(self):
        result = self.search("OpenAI API 价格", rss(("OpenAI API 价格", "https://other.example/pricing"),
                             ("OpenAI API 价格", "https://openai.com/pricing")))
        self.assertEqual(result["results"][0]["url"], "https://openai.com/pricing")
        self.assertEqual(result["quality"], "good")

    def test_exa_respects_domains_without_retry(self):
        self.tools.exa_key = "fake"
        data = {"results": [{"title": "Python", "url": "https://notpython.org/"}]}
        result = self.search("Python", (None, "application/json", json.dumps(data)), domains=["python.org"])
        self.assertEqual(result["provider"], "exa")
        self.assertEqual(result["results"], [])
        self.send.assert_called_once()

    def test_fetch_article_dates(self):
        html = ('<meta property="article:published_time" content="2026-12-11T08:00:00Z">'
                '<meta property="article:modified_time" content="2026-12-13"><p>Report</p>')
        self.send.return_value = None, "text/html", html
        result = self.tools.execute("web_fetch", {"url": "https://example.org/news"})
        self.assertEqual(result["published_date"], "2026-12-11")
        self.assertEqual(result["updated_date"], "2026-12-13")
        self.assertEqual(result["date_source"], "article_metadata")
