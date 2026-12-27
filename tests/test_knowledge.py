"""Offline integration of management, retrieval, credentials and tool visibility."""

from array import array
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from miniagent import commands, documents, embedding, knowledge, management, rag
from tests.storage_case import StorageCase


class KnowledgeTests(StorageCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        with patch("miniagent.config.user_directory", return_value=self.root / "config"):
            self.app = self.terminal_app(self.root, "--no-save", "--trust", "--search", "--enable-rag")
        self.tools = self.app.agent.tools
        self.source = self.root / "a b.md"
        self.source.write_text("# 介绍\n上下文压缩\nasyncio document\n", encoding="utf-8")

    def act(self, command):
        name, _, arg = command.partition(" ")
        specs = management.actions(self.tools.rag_enabled)[name]
        return management.perform(self.app, name, *management.parse(name, arg, specs))

    def seed(self):
        self.act("/corpus create 资料")
        self.act('/corpus add 资料 "a b.md"')

    def test_nested_embedding_uses_existing_permission_checks(self):
        with patch.object(management, "perform", return_value={}) as perform:
            commands.dispatch(self.app, "/corpus embedding list")
            perform.assert_called_once_with(self.app, "/embedding", "list", [])
        with patch.object(self.app.ui, "approval", "read-only"), self.assertRaisesRegex(ValueError, "未批准"):
            commands.dispatch(self.app, "/corpus embedding delete test")

    def test_lifecycle(self):
        self.assertFalse(knowledge.location(self.root).exists())
        self.assertNotIn("search_corpus", str(self.tools.schemas))
        self.seed()
        self.assertEqual(self.act('/corpus add 资料 "a b.md"'), "unchanged")
        self.assertEqual(self.tools.execute("list_corpora", {})["corpora"][0]["documents"], 1)
        found = self.tools.execute("search_corpus", dict(corpus="资料", query="压缩"))
        self.assertTrue(found["ok"], found)
        self.assertEqual(found["results"][0]["section"], "介绍")
        self.assertEqual(self.act("/corpus read 资料 1"), found["results"])
        self.source.write_text("replacement", encoding="utf-8")
        self.act("/corpus update 资料 1")
        self.assertFalse(self.act("/corpus search 资料 压缩")["results"])
        self.act("/corpus rename 资料 data")
        self.assertEqual(self.act("/corpus docs data")[0]["id"], 2)
        self.act("/corpus remove data 2")
        self.act("/corpus delete data")
        self.assertTrue(self.source.exists())

    def test_formats_and_exports(self):
        (self.root / "page.html").write_text("<p>visible<script>hidden</script></p>", encoding="utf-8")
        (self.root / "table.docx").write_bytes(documents.export_docx(["hello"]))
        self.act("/corpus create data")
        self.assertEqual(self.act("/corpus add data .")["added"], 3)
        self.assertFalse(self.act("/corpus search data hidden")["results"])
        for ext in ("docx", "md", "tex"):
            output = Path(self.act("/corpus export data hello new." + ext))
            self.assertTrue(output.stat().st_size)
            with self.assertRaises(FileExistsError):
                self.act("/corpus export data hello new." + ext)
        self.assertIn("table.docx", documents._docx((self.root / "new.docx").read_bytes()))

    def test_chinese_phrase_and_heading(self):
        self.seed()
        (self.root / "guide.md").write_text("# 上下文压缩\n处理长对话", encoding="utf-8")
        self.act("/corpus add 资料 guide.md")
        rows = self.act("/corpus search 资料 上下文压缩")["results"]
        if self.act("/corpus status 资料")["fts5"]:
            self.assertEqual(rows[0]["path"], "guide.md")
        self.assertFalse(self.act("/corpus search 资料 压力")["results"])

    def test_guard(self):
        self.seed()
        for path in ("../x", ".env", "private.key"):
            with self.assertRaises(ValueError):
                self.act("/corpus add 资料 " + path)
        self.app.ui.approval = "read-only"
        with self.assertRaises(ValueError):
            self.act("/corpus delete 资料")
        self.assertTrue(self.tools.execute("search_corpus", dict(corpus="资料", query="asyncio"))["ok"])
        self.assertFalse(self.tools.execute("read_document", dict(corpus="资料", doc_id=-1))["ok"])

    def test_embedding(self):
        self.seed()
        self.act("/embedding set local http://127.0.0.1:11434/api/embed bge")
        with patch("miniagent.embedding.embed", return_value=[array("f", [1, 0])]):
            self.act("/corpus index 资料 local")
            self.assertEqual(self.act("/corpus search 资料 hello")["mode"], "hybrid")
            self.assertTrue(self.act("/corpus search 资料 hello vector")["results"])
        with patch("miniagent.embedding.embed", side_effect=ValueError("denied")), self.assertRaises(ValueError):
            self.act("/corpus index 资料 local")
        self.assertTrue(self.act("/corpus status 资料")["indexes"])
        self.act("/embedding set local https://example.org/v1/embeddings new")
        self.assertEqual(self.act("/corpus search 资料 asyncio")["mode"], "keyword")
        self.assertFalse(self.act("/corpus status 资料")["indexes"])

    def test_profile_model_effort_survives_protocol_change(self):
        self.app.change_model("target low")
        self.app.change_model("previous high")
        self.act("/agent create demo description prompt target")
        self.act("/agent use demo")
        self.assertEqual(self.app.agent.client.config.reasoning_effort, "low")
        commands.dispatch(self.app, "/api chat")
        self.assertEqual(self.app.preferences.effort(self.app.config.provider, "target"), "low")
        self.assertEqual(self.app.preferences.effort(self.app.config.provider, "previous"), "high")

    def test_profile_preserves_current_effort_but_defaults_new_model_to_auto(self):
        self.app.change_model("current high")
        self.app.set_mode(reasoning_effort="low", search_mode="bing")
        self.act("/agent create same description prompt current")
        self.act("/agent create fresh description prompt unseen")
        self.act("/agent use same")
        self.assertEqual(self.app.config.reasoning_effort, "low")
        self.act("/agent use fresh")
        self.assertEqual(self.app.config.reasoning_effort, "auto")
        self.assertEqual(self.app.config.search_mode, "bing")
        self.act("/agent off")
        self.assertEqual(self.app.config.model, "unseen")
        self.assertEqual(self.app.config.reasoning_effort, "auto")

    def test_profiles(self):
        self.seed()
        self.app.session.data.update(active_turn={"start": 0}, status="complete")
        self.act("/corpus create private")
        self.act('/agent create review demo "be concise" test search_corpus [] 资料')
        self.act("/agent copy review another")
        self.act("/agent use review")
        self.assertEqual(self.app.agent.fixed[-1]["content"], "be concise")
        self.assertEqual(self.app.config.model, "test")
        self.assertFalse(self.tools.execute("read_file", dict(path="a b.md"))["ok"])
        self.assertFalse(self.tools.execute("search_corpus", dict(corpus="private", query="x"))["ok"])
        self.assertTrue(self.tools.execute("search_corpus", dict(corpus="资料", query="x"))["ok"])
        self.act("/agent off")
        self.act("/agent delete review")
        self.assertTrue(self.tools.execute("read_file", dict(path="a b.md"))["ok"])

    def test_skill_catalog_tracks_agent_scope_in_both_directions(self):
        self.act("/skills create demo description instructions")
        self.act("/agent create empty description prompt - - []")

        def check(visible):
            prefix = self.app.agent.request_messages(fit=False)
            self.assertEqual("workspace:demo" in str(prefix), visible)
            names = [item["function"]["name"] for item in self.tools.schemas]
            self.assertEqual("read_skill" in names, visible)
            self.assertEqual(self.tools.execute("read_skill", {"name": "workspace:demo"})["ok"], visible)

        check(True)
        self.act("/agent use empty")
        check(False)
        self.app.session.data["summary"] = "new window"
        check(False)
        self.act("/agent off")
        check(True)

    def test_skill(self):
        self.seed()
        self.act("/skills create demo description instructions")
        self.act("/skills link demo 资料")
        self.act('/skills add demo templates/sample.md "a b.md"')
        self.assertIn("资料", self.tools.execute("read_skill", dict(name="demo"))["corpora"])
        self.assertIn(
            "asyncio", self.tools.execute("read_skill", dict(name="demo", path="templates/sample.md"))["content"]
        )
        self.act("/skills disable demo")
        self.assertFalse(self.tools.execute("read_skill", dict(name="demo"))["ok"])
        self.act("/skills enable demo")
        self.act("/skills edit demo changed content")
        self.assertEqual(self.act("/skills show demo")["body"].strip(), "content")
        self.act("/skills delete demo")
        self.assertNotIn("workspace:demo", self.app.skills.entries)

    def test_protocol(self):
        for url in ["http://example.org/embeddings", "https://a:b@server/embeddings"]:
            with self.assertRaises(ValueError):
                embedding.settings(url, "model")
        rows = [{"index": 1, "embedding": [0, 1]}, {"index": 0, "embedding": [3, 4]}]
        self.assertAlmostEqual(embedding.decode(dict(data=rows), 2, False)[0][0], 0.6)
        with self.assertRaises(ValueError):
            embedding.decode(dict(embeddings=[[0, 0]]), 1, True)

    def test_publish(self):
        self.seed()
        session = self.app.session
        session.data.update(active_turn={"start": 0}, status="complete")
        hit = self.act("/corpus search 资料 asyncio")
        session.messages.extend(
            [
                {"role": "assistant", "tool_calls": [{"id": "x", "function": {"name": "search_corpus"}}]},
                {"role": "tool", "tool_call_id": "x", "content": json.dumps(hit)},
                {"role": "assistant", "content": "项目说明"},
            ]
        )
        path = Path(self.act("/corpus publish summary.md"))
        self.assertIn("a b.md", path.read_text(encoding="utf8"))
        self.assertIn("项目说明", path.read_text(encoding="utf8"))

    def test_multimodal(self):
        from tests.test_images import png

        (self.root / "example.png").write_bytes(png())
        self.act("/skills create demo description instructions")
        self.act("/skills add demo assets/image.png example.png")
        self.app.args.vision = "on"
        self.act("/skills attach demo assets/image.png")
        self.assertEqual(self.app.pending_images, [png()])
        with self.assertRaises(ValueError):
            self.act("/skills remove demo assets/../SKILL.md")

    def test_index_approval(self):
        self.seed()
        self.act("/embedding set local http://127.0.0.1:11434/api/embed bge")
        self.app.ui.approval = "ask"
        with (
            patch.object(self.tools, "approve", side_effect=[True, False]),
            patch("urllib.request.build_opener") as send,
        ):
            with self.assertRaises(ValueError):
                self.act("/corpus index 资料 local")
            send.assert_not_called()

    def test_embedding_requests_and_multiple_indexes(self):
        self.seed()
        self.act("/embedding set a https://example.org/v1/embeddings model-a")
        self.act("/embedding set b http://127.0.0.1:11434/api/embed model-b")
        with (
            patch("miniagent.embedding.key_file", return_value=self.root / "missing.key"),
            patch("urllib.request.build_opener") as factory,
        ):
            send = factory.return_value.open
            response = send.return_value.__enter__.return_value
            response.read.return_value = b'{"data":[{"index":0,"embedding":[1,0]}]}'
            self.act("/corpus index 资料 a")
            self.assertEqual(json.loads(send.call_args.args[0].data)["model"], "model-a")
            response.read.return_value = b'{"embeddings":[[0,1,0]]}'
            self.act("/corpus index 资料 b")
            self.assertEqual(len(self.act("/corpus status 资料")["indexes"]), 2)
            self.assertTrue(self.act("/corpus search 资料 example hybrid")["results"])
            self.act("/corpus use 资料 a")
            self.act("/corpus unindex 资料 b")
            self.assertEqual(self.act("/corpus status 资料")["active"], "a")
            self.source.write_text("edited", encoding="utf-8")
            self.act("/corpus update 资料 1")
            self.assertEqual(self.act("/corpus search 资料 edited")["mode"], "keyword")

    def test_no_index_no_write_and_relink(self):
        self.assertEqual(self.act("/corpus list"), [])
        self.assertFalse(knowledge.location(self.root).exists())
        self.seed()
        self.act("/agent create demo test system - - - 资料")
        self.act("/corpus rename 资料 new")
        self.assertEqual(self.act("/agent list")["agents"]["demo"]["corpora"], ["new"])
        with self.assertRaises(ValueError):
            self.act("/corpus delete new")
        self.act("/agent delete demo")
        self.act("/corpus delete new")
        self.assertNotIn("search_corpus", str(self.tools.schemas))

    def test_agent_uses_only_retrieved_chunks_and_publishes(self):
        from tests.test_core import ScriptedClient, call, completion

        self.seed()
        request = call("kb1", '{"corpus":"资料","query":"asyncio","mode":"keyword"}', "search_corpus")
        client = ScriptedClient([completion(None, [request]), completion("文档给出了异步示例。")])
        client.config = self.app.config
        self.app.agent.client = client
        self.assertTrue(self.app.agent.run("检索资料库，解释异步示例"))
        first, second = client.requests
        self.assertNotIn("asyncio document", str(first))
        result = second["messages"][-1]
        self.assertEqual(result["tool_call_id"], "kb1")
        self.assertIn("asyncio document", result["content"])
        path = Path(self.act("/corpus publish summary.md"))
        self.assertIn("a b.md", path.read_text(encoding="utf-8"))
        self.act("/agent create demo description system")
        self.act("/agent use demo")
        self.assertEqual(self.tools.profile["prompt"], "system")

    def test_hidden_corpus_fields_do_not_erase_profile_restrictions(self):
        self.seed()
        self.act("/agent create review description prompt - - - 资料")
        with patch.dict(os.environ, MINIAGENT_ENABLE_RAG=""):
            default_app = self.terminal_app(self.root, "--no-save", "--trust")
        commands.dispatch(default_app, "/agent edit review changed prompt")
        profiles = management.perform(default_app, "/agent", "list", [])
        self.assertEqual(profiles["agents"]["review"]["corpora"], ["资料"])
        self.assertNotIn("search_corpus", profiles["tools"])

    def test_rag_disabled_by_default_and_env_opt_in(self):
        self.seed()
        with patch("miniagent.config.user_directory", return_value=self.root / "config"), patch.dict(
            os.environ, {"MINIAGENT_ENABLE_RAG": ""}, clear=False
        ):
            default_app = self.terminal_app(self.root, "--no-save", "--trust", "--search")
        self.assertFalse(default_app.agent.tools.rag_enabled)
        self.assertFalse(default_app.agent.tools.has_corpus)
        for tool_name in rag.CORPUS_TOOLS:
            self.assertNotIn(tool_name, default_app.agent.tools._specs)
            self.assertFalse(hasattr(default_app.agent.tools, "_" + tool_name))
            self.assertNotIn(tool_name, str(default_app.agent.tools.schemas))
            self.assertIn(tool_name, self.tools._specs)
        denied = default_app.agent.tools.execute("search_corpus", dict(corpus="资料", query="asyncio"))
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error_code"], "PERMISSION_DENIED")
        for cmd in ("/corpus list", "/corpus help", "/corpus create extra", "/embedding list", "/corpus embedding list"):
            with self.assertRaisesRegex(ValueError, "--enable-rag"):
                commands.dispatch(default_app, cmd)
        with self.assertRaisesRegex(ValueError, "--enable-rag"):
            management.browse(default_app, {"corpus": "资料"})
        info = management.overview(default_app)
        self.assertFalse(info["rag_enabled"])
        self.assertEqual(info["corpora"], [])
        self.assertNotIn("/corpus", info["actions"])
        self.assertNotIn("/embedding", info["actions"])
        self.assertNotIn("link", info["actions"]["/skills"])
        self.assertNotIn("语料库", str(info["actions"]))
        self.assertNotIn("/corpus", commands.info_panel(default_app, "/help", "").text())
        self.assertIn("/corpus", commands.info_panel(self.app, "/help", "").text())
        with patch.object(default_app.ui, "print") as output:
            commands.dispatch(default_app, "/skills help")
            commands.dispatch(default_app, "/agent help")
        self.assertNotIn("语料库", str(output.call_args_list))
        # Non-RAG management commands still work when RAG is disabled.
        self.assertIsInstance(management.perform(default_app, "/skills", "list", []), dict)
        self.assertTrue(rag.is_enabled(True))
        with patch("miniagent.config.user_directory", return_value=self.root / "config"), patch.dict(
            os.environ, {"MINIAGENT_ENABLE_RAG": "1"}, clear=False
        ):
            env_app = self.terminal_app(self.root, "--no-save", "--trust", "--search")
        self.assertTrue(env_app.agent.tools.rag_enabled)
        self.assertIn("search_corpus", str(env_app.agent.tools.schemas))
