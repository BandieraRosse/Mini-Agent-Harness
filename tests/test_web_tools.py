"""Network-free web tool tests, including the HTTP wire and approval boundary."""
import io
import json
import os
import socket
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from miniagent import commands, config
from miniagent.cli import parser
from miniagent.core import Agent
from miniagent.processes import ProcessManager
from miniagent.presentation import ToolRecord, tool_fragments
from miniagent.security import Redactor
from miniagent.sessions import Session
from miniagent.tools import ToolRegistry, web
from tests.storage_case import StorageCase
from tests.test_core import ScriptedClient, call, completion


class WebToolTests(StorageCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.mode = "ask"
        self.approve = Mock(return_value=True)
        self.tools = ToolRegistry(self.root, None, self.approve, Redactor("test-exa-key"), lambda: self.mode)
        self.tools.search_enabled = True
        self.tools.exa_key = "test-exa-key"
        self.request = self.tools.execute
        dns_patch = patch.object(socket, "getaddrinfo")
        self.dns = dns_patch.start()
        self.addCleanup(dns_patch.stop)
        self.dns.return_value = [self.address("93.184.216.34")]
        sock_patch = patch.object(socket, "socket")
        self.socket = sock_patch.start().return_value
        self.addCleanup(sock_patch.stop)
        proxies_patch = patch.object(web.urllib.request, "getproxies", return_value={})
        self.proxies = proxies_patch.start()
        self.addCleanup(proxies_patch.stop)
        bypass_patch = patch.object(web.urllib.request, "proxy_bypass", return_value=False)
        self.proxy_bypass = bypass_patch.start()
        self.addCleanup(bypass_patch.stop)

    @staticmethod
    def address(ip):
        return socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80)

    def fetch(self, url="http://example.org/page", **kwargs):
        return self.request("web_fetch", dict(url=url, **kwargs))

    def names(self):
        return {s["function"]["name"] for s in self.tools.schemas}

    def test_saved_search_and_overrides(self):
        with patch.object(config, "user_directory", return_value=self.root):
            prefs = config.Preferences()
            self.assertTrue(prefs.search_enabled(parser().parse_args([]).search))
            self.assertFalse(prefs.search_enabled(False))
            prefs.save(config.Config(model="saved-model"))
            app = Mock(preferences=prefs, agent=Mock(tools=self.tools))
            commands.dispatch(app, "/search off")
            saved = config.Preferences()
            self.assertEqual(saved.config().model, "saved-model")
            self.assertFalse(saved.search_enabled())
            self.assertTrue(saved.search_enabled(True))
            saved.save(config.Config(provider="openai"))
            self.assertFalse(config.Preferences().search_enabled())
            app.preferences = saved
            commands.dispatch(app, "/search on")
            self.assertTrue(config.Preferences().search_enabled())
            self.assertEqual(config.Preferences().config().provider, "openai")

    def test_search_and_read_only(self):
        self.assertIsNone(parser().parse_args([]).search)
        self.assertTrue(parser(web=True).parse_args(["--search"]).search)
        self.assertFalse(parser().parse_args(["--no-search"]).search)
        self.tools.search_enabled = False
        self.assertNotIn("web_fetch", self.names())
        self.assertEqual(self.fetch()["error_code"], "WEB_DENIED")
        self.mode = "read-only"
        self.tools.search_enabled = True
        self.tools.exa_key = None
        self.assertIn("web_search", self.names())
        self.assertIn("web_fetch", self.names())
        self.assertNotIn("run_command", self.names())
        self.tools.search_enabled = False
        self.assertEqual(self.request("web_search", dict(query="hello"))["error_code"], "WEB_DENIED")
        self.assertNotIn("web_fetch", self.tools.parallel_safe)
        self.dns.assert_not_called()

    def test_settings_and_toggle(self):
        app = Mock(agent=Mock(tools=self.tools), redact=self.tools.redact, fixed=[])
        app.ui.choose.side_effect = ["exa", "save"]
        app.ui.ask.return_value = "new-search-key"
        with patch.object(config, "user_directory", return_value=self.root), \
                patch.object(commands, "user_directory", return_value=self.root), patch.dict(os.environ, EXA_API_KEY=""):
            commands.settings(app, "/settings", "")
            self.assertEqual(config.load_exa_key(), "new-search-key")
            self.assertEqual(app.redact(config.load_exa_key()), "[REDACTED]")
            with patch.dict(os.environ, EXA_API_KEY="env-key"):
                self.assertEqual(config.load_exa_key(), "env-key")
        commands.dispatch(app, "/search off")
        self.assertNotIn("web_fetch", self.names())
        commands.dispatch(app, "/search on")
        self.assertIn("web_search", self.names())

    def test_denied_before_dns_and_validation(self):
        self.approve.return_value = False
        self.assertEqual(self.fetch()["error_code"], "APPROVAL_DENIED")
        self.assertEqual(self.request("web_search", {"query": "test-exa-key"})["error_code"], "WEB_DENIED")
        for args in ({"query": " "}, {"query": "hi", "max_results": 11}, {"query": "hi", "domains": [1]}):
            self.assertEqual(self.request("web_search", args)["error_code"], "INVALID_ARGUMENT")
        for url in ("file:///tmp/test", "http://user@example.org", "https://example.org:8000", "http://localhost"):
            self.assertFalse(self.fetch(url)["ok"])
        for url in ("http://127.0.0.1/", "http://169.254.169.254/latest", "http://[::1]/",
                    "http://127.1/", "http://0x7f.0.0.1/"):
            self.assertEqual(self.fetch(url)["error_code"], "WEB_DENIED")
        self.dns.assert_not_called()

    def test_public_dns_pinned_and_mixed_answers_refused(self):
        for ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:127.0.0.1", "ff02::1"):
            self.dns.return_value = [self.address("93.184.216.34"), self.address(ip)]
            self.assertEqual(self.fetch()["error_code"], "WEB_DENIED")
        self.socket.connect.assert_not_called()

    def test_redirect_approved_and_checked_again(self):
        self.socket.makefile.return_value = io.BytesIO(
            b"HTTP/1.1 302 Found\r\nLocation: http://other.example/path\r\n\r\n")
        self.dns.side_effect = [[self.address("93.184.216.34")], [self.address("192.168.1.2")]]
        self.assertEqual(self.fetch()["error_code"], "WEB_DENIED")
        self.socket.connect.assert_called_once_with(("93.184.216.34", 80))
        self.assertEqual(self.approve.call_count, 2)
        self.approve.assert_called_with("web", "GET http://other.example/path")
        self.assertNotIn(b"test-exa-key", self.socket.sendall.call_args.args[0])

    def test_html_and_paging(self):
        html = (b"<title>Docs</title><script>bad</script><p>test-exa-key</p>"
                b"<pre>if x:\n    return 2</pre><a href='/link'>next</a>")
        wire = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n" + html
        self.socket.makefile.side_effect = [io.BytesIO(wire) for _ in range(3)]
        first = self.fetch(limit=10)
        self.assertTrue(first["truncated"])
        self.assertEqual(first["title"], "Docs")
        rest = self.fetch(offset=first["next_offset"])
        content = first["content"] + rest["content"]
        self.assertTrue(content.startswith("[REDACTED]"))
        self.assertIn("if x:\n    return 2", content)
        self.assertIn("http://example.org/link", content)
        self.assertNotIn("bad", content)
        self.assertFalse(rest["truncated"])
        self.assertEqual(self.fetch(offset=999)["error_code"], "INVALID_OFFSET")

    def test_errors_and_limits(self):
        for wire in (b"HTTP/1.1 403 Forbidden\r\n\r\nsecret", b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n\r\n",
                     b"HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\nshort", b"HTTP/1.1 200 OK\r\n\r\n" + b"x" * 20):
            self.socket.makefile.return_value = io.BytesIO(wire)
            with patch.object(web, "MAX_BYTES", 16):
                result = self.fetch()
                self.assertEqual(result["error_code"], "WEB_ERROR")
                self.assertNotIn("secret", str(result))

    def test_bing_rss_domains_and_budget(self):
        self.tools.exa_key = None
        xml = """<rss><channel>
            <item><link>https://badexample.org/</link></item>
            <item><link>https://docs.example.org/</link><title>A &amp; B</title><description>中文 ok</description></item>
            <item><link>https://example.org/</link></item></channel></rss>"""
        with patch.object(web, "_request", return_value=(None, "text/xml", xml)) as send:
            result = self.request("web_search", dict(query="中文 &", domains=["example.org"], max_results=1))
        self.assertEqual(result["results"], [dict(url="https://docs.example.org/", title="A & B",
                                                  snippet="中文 ok", published_date="", relevance_score=.712)])
        self.assertIn("format=rss", send.call_args.args[0])
        self.assertIn("site%3Aexample.org", send.call_args.args[0])
        self.assertFalse(send.call_args.kwargs)

    def test_bing_refines_missing_term_and_deduplicates_before_limit(self):
        self.tools.exa_key = None
        first = "<item><link>https://python.org/</link><title>Python</title></item>"
        hit = "<item><link>https://docs.python.org/asyncio</link><title>Python asyncio</title></item>"
        responses = [(None, "text/xml", f"<rss><channel>{items}</channel></rss>")
                     for items in (first, hit + hit + first)]
        args = dict(query="Python asyncio documentation", max_results=2, domains=["python.org"])
        with patch.object(web, "_request", side_effect=responses) as send:
            result = self.request("web_search", args)
        self.assertEqual([row["title"] for row in result["results"]], ["Python asyncio", "Python"])
        self.assertIn("asyncio+Python+documentation", send.call_args.args[0])
        self.assertIn("site%3Apython.org", send.call_args.args[0])
        self.assertEqual(self.approve.call_count, 2)
        with patch.object(web, "_request", side_effect=[responses[1]]) as send:
            self.assertTrue(self.request("web_search", args)["ok"])
            send.assert_called_once()
        self.approve.side_effect = [True, False]
        with patch.object(web, "_request", side_effect=responses) as send:
            self.assertEqual(self.request("web_search", args)["error_code"], "APPROVAL_DENIED")
            send.assert_called_once()

    def test_bing_fallback_approval(self):
        self.tools.exa_key = None
        html = '<li class="b_algo"><h2><a href="https://example.org/">A<b>B</b></a></h2><p>hello test</p></li>'
        with patch.object(web, "_request", side_effect=[(None, "text/xml", "broken"), (None, "text/html", html)]) as send:
            result = self.request("web_search", dict(query="hello"))
        self.assertEqual(result["results"][0]["title"], "AB")
        self.assertEqual(result["results"][0]["snippet"], "hello test")
        self.assertNotIn("format=rss", send.call_args.args[0])
        self.assertEqual(self.approve.call_count, 2)
        self.approve.side_effect = [True, False]
        with patch.object(web, "_request", side_effect=web.ToolError("HTTP 503", "WEB_ERROR")) as send:
            self.assertEqual(self.request("web_search", dict(query="hello"))["error_code"], "APPROVAL_DENIED")
            send.assert_called_once()

    def test_bing_stops_without_fallback(self):
        self.tools.exa_key = None
        for response, expected in [
            (web.ToolError("HTTP 403", "WEB_ERROR"), "WEB_ERROR"),
            ((None, "text/html", "<title>验证码</title>"), "WEB_DENIED"),
            (web.ToolError("HTTP 429", "WEB_ERROR"), "WEB_ERROR"),
            (web.ToolError("denied", "WEB_DENIED"), "WEB_DENIED"),
        ]:
            with patch.object(web, "_request", side_effect=[response]) as send:
                result = self.request("web_search", dict(query="hello"))
                self.assertEqual(result.get("error_code"), expected)
                send.assert_called_once()

    def test_exa_and_summary(self):
        row = dict(title="Docs", highlights=["public " + "x" * 600], url="https://docs.python.org/")
        args = dict(query="Python", domains=["docs.python.org"], max_results=1)
        with patch.object(web, "_request", return_value=(None, "application/json", json.dumps(dict(results=[row])))) as send:
            result = self.request("web_search", args)
        self.assertEqual(send.call_args.args[0], web.EXA)
        self.assertEqual(send.call_args.kwargs["payload"], dict(query="Python", numResults=1,
                         includeDomains=args["domains"], contents={"highlights": True}))
        self.assertTrue(result["untrusted"])
        self.assertEqual(len(result["results"][0]["snippet"]), 500)
        self.assertNotIn("test-exa-key", str(result) + str(self.approve.call_args))
        record = ToolRecord("web_search", args, result)
        self.assertIn("1 条结果", str(tool_fragments(record)))
        self.assertIn(row["url"], str(tool_fragments(record, detailed=True)))

    def test_exa_does_not_forward_key_on_redirect(self):
        with patch.object(web.http.client, "HTTPSConnection") as https:
            connection = https.return_value
            response = connection.getresponse.return_value.__enter__.return_value
            response.status = 302
            response.getheader.return_value = "https://other.example/"
            result = self.request("web_search", {"query": "Python"})
            self.assertEqual(result["error_code"], "WEB_ERROR")
            https.assert_called_once_with("api.exa.ai", 443, timeout=15)
            connection.request.assert_called_once()
            self.assertEqual(connection.request.call_args.args[3]["x-api-key"], "test-exa-key")
            self.assertNotIn("test-exa-key", str(result))

    def test_agent_archives_sources_without_replaying_search(self):
        manager = ProcessManager(self.root, self.approve, self.tools.redact)
        self.addCleanup(manager.close)
        self.tools.process_manager = manager
        session = Session(self.root, "custom", "fake", save=False)
        ui = Mock(take_pending_inputs=Mock(return_value=[]), has_pending_inputs=Mock(return_value=False))
        client = ScriptedClient([completion(None, [call("s1", '{"query":"Python"}', "web_search")]), completion()])
        agent = Agent(client, session, self.tools, [], ui)
        text = '{"results":[{"url":"https://python.org/","highlights":["test-exa-key"]}]}'
        with patch.object(web, "_request", return_value=(None, "application/json", text)) as send:
            self.assertTrue(agent.run("search Python"))
            result = client.requests[-1]["messages"][-1]
            self.assertEqual(result["tool_call_id"], "s1")
            archive = self.request("read_tool_result", dict(tool_call_id="s1"))
            self.assertIn("https://python.org/", archive["content"])
            self.assertNotIn("test-exa-key", str(session.messages) + str(client.requests))
            send.assert_called_once()

    def test_https_fetch_uses_configured_proxy_and_keeps_auth_in_tunnel(self):
        self.proxies.return_value = {"https": "http://alice:p%40ss@127.0.0.1:7890"}
        with patch.object(web.http.client, "HTTPSConnection") as https:
            conn = https.return_value
            resp = conn.getresponse.return_value.__enter__.return_value
            resp.status = 200
            resp.length = 0
            resp.headers.get_content_type.return_value = "text/plain"
            resp.read1.side_effect = [b"via proxy", b""]
            result = self.fetch("https://arxiv.org/abs/2610.04433")
        self.assertTrue(result["ok"])
        self.assertEqual(result["content"], "via proxy")
        https.assert_called_once_with("127.0.0.1", 7890, timeout=web.PROXY_CONNECT_TIMEOUT)
        conn.set_tunnel.assert_called_once()
        tunnel_args, tunnel_kwargs = conn.set_tunnel.call_args
        self.assertEqual(tunnel_args, ("arxiv.org", 443))
        self.assertIn("Proxy-Authorization", tunnel_kwargs["headers"])
        self.assertNotIn("Proxy-Authorization", conn.request.call_args.args[3])
        self.socket.connect.assert_not_called()

    def test_http_fetch_uses_proxy_absolute_uri_and_bypasses_when_configured(self):
        self.proxies.return_value = {"http": "127.0.0.1:7890"}
        with patch.object(web.http.client, "HTTPConnection") as http_cls:
            conn = http_cls.return_value
            resp = conn.getresponse.return_value.__enter__.return_value
            resp.status = 200
            resp.length = 0
            resp.headers.get_content_type.return_value = "text/plain"
            resp.read1.side_effect = [b"http proxy", b""]
            result = self.fetch("http://example.org/docs?a=1")
        self.assertTrue(result["ok"])
        http_cls.assert_called_once_with("127.0.0.1", 7890, timeout=web.PROXY_CONNECT_TIMEOUT)
        self.assertEqual(conn.request.call_args.args[1], "http://example.org/docs?a=1")
        self.assertEqual(conn.request.call_args.args[3]["Host"], "example.org")

        self.proxy_bypass.return_value = True
        self.socket.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\ndirect ok")
        direct = self.fetch("http://example.org/docs")
        self.assertTrue(direct["ok"])
        self.assertEqual(direct["content"], "direct ok")
        self.socket.connect.assert_called_once_with(("93.184.216.34", 80))

    def test_proxy_fallback_to_direct_on_connect_or_gateway_failure(self):
        self.proxies.return_value = {"http": "http://u:secretpass@127.0.0.1:7890"}
        real_http = web.http.client.HTTPConnection
        self.socket.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\nfallback ok")
        with patch.object(web.http.client, "HTTPConnection") as http_cls:
            proxy_conn = Mock()
            proxy_conn.connect.side_effect = ConnectionRefusedError("refused")
            http_cls.side_effect = [proxy_conn, real_http("example.org", 80, timeout=15)]
            result = self.fetch("http://example.org/page")
        self.assertTrue(result["ok"])
        self.assertEqual(result["content"], "fallback ok")
        self.assertNotIn(b"Proxy-Authorization", self.socket.sendall.call_args.args[0])

        self.socket.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\nfrom direct")
        with patch.object(web.http.client, "HTTPConnection") as http_cls:
            proxy_conn = MagicMock()
            proxy_resp = proxy_conn.getresponse.return_value.__enter__.return_value
            proxy_resp.status = 502
            http_cls.side_effect = [proxy_conn, real_http("example.org", 80, timeout=15)]
            result = self.fetch("http://example.org/page")
        self.assertTrue(result["ok"])
        self.assertEqual(result["content"], "from direct")

    def test_proxy_does_not_fallback_on_origin_403_and_redacts_proxy_errors(self):
        self.proxies.return_value = {"https": "http://u:supersecret@127.0.0.1:7890"}
        with patch.object(web.http.client, "HTTPSConnection") as https:
            conn = https.return_value
            resp = conn.getresponse.return_value.__enter__.return_value
            resp.status = 403
            result = self.fetch("https://example.org/private")
        self.assertEqual(result["error_code"], "WEB_ERROR")
        self.assertEqual(result["error"], "HTTP 403")
        https.assert_called_once()

        with patch.object(web.http.client, "HTTPSConnection") as https:
            proxy_conn = Mock()
            proxy_conn.connect.side_effect = ConnectionRefusedError("supersecret")
            direct_conn = Mock()
            direct_conn.request.side_effect = TimeoutError("timed out")
            https.side_effect = [proxy_conn, direct_conn]
            result = self.fetch("https://example.org/slow")
        self.assertEqual(result["error_code"], "WEB_ERROR")
        self.assertIn("proxy fallback to direct also failed", result["error"])
        self.assertIn("timed out", result["error"])
        self.assertNotIn("supersecret", str(result))

    def test_post_exa_falls_back_only_before_send(self):
        self.proxies.return_value = {"https": "http://127.0.0.1:7890"}
        body = json.dumps({"results": [{"url": "https://docs.python.org/", "title": "Docs", "highlights": ["ok"]}]})
        with patch.object(web.http.client, "HTTPSConnection") as https:
            proxy_conn = Mock()
            proxy_conn.connect.side_effect = ConnectionRefusedError("proxy down")
            direct_conn = MagicMock()
            direct_resp = direct_conn.getresponse.return_value.__enter__.return_value
            direct_resp.status = 200
            direct_resp.length = 0
            direct_resp.headers.get_content_type.return_value = "application/json"
            direct_resp.read1.side_effect = [body.encode(), b""]
            https.side_effect = [proxy_conn, direct_conn]
            result = self.request("web_search", {"query": "Python"})
        self.assertTrue(result["ok"])
        self.assertEqual(https.call_count, 2)

        with patch.object(web.http.client, "HTTPSConnection") as https:
            proxy_conn = Mock()
            proxy_conn.getresponse.side_effect = TimeoutError("read timeout after send")
            https.return_value = proxy_conn
            result = self.request("web_search", {"query": "Python"})
        self.assertEqual(result["error_code"], "WEB_ERROR")
        https.assert_called_once()

    def test_proxy_ssrf_blocks_private_dns_and_allows_fake_ip_or_unresolvable(self):
        self.proxies.return_value = {"https": "http://127.0.0.1:7890"}
        self.dns.return_value = [self.address("192.168.1.10")]
        with patch.object(web.http.client, "HTTPSConnection") as https:
            self.assertEqual(self.fetch("https://internal.example/")["error_code"], "WEB_DENIED")
            https.assert_not_called()

        for dns_behavior in ([self.address("198.18.0.5")], socket.gaierror("proxy-only dns")):
            if isinstance(dns_behavior, Exception):
                self.dns.side_effect = dns_behavior
            else:
                self.dns.side_effect = None
                self.dns.return_value = dns_behavior
            with patch.object(web.http.client, "HTTPSConnection") as https:
                conn = https.return_value
                resp = conn.getresponse.return_value.__enter__.return_value
                resp.status = 200
                resp.length = 0
                resp.headers.get_content_type.return_value = "text/plain"
                resp.read1.side_effect = [b"ok", b""]
                self.assertTrue(self.fetch("https://arxiv.org/abs/2610.04433")["ok"])

    def test_unsupported_proxy_scheme_falls_back_to_direct(self):
        self.proxies.return_value = {"http": "socks5://127.0.0.1:1080"}
        self.socket.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\ndirect")
        result = self.fetch("http://example.org/page")
        self.assertTrue(result["ok"])
        self.assertEqual(result["content"], "direct")
