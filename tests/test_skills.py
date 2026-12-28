import json
import os
import shlex
import subprocess
import tempfile
from tests.storage_case import StorageCase
from pathlib import Path
from unittest.mock import Mock, patch

from miniagent.core import Agent
from miniagent.processes import ProcessManager
from miniagent.security import Redactor
from miniagent.sessions import Session
from miniagent.skills import SkillLibrary
from miniagent.tools import ToolRegistry
from tests.test_core import ScriptedClient, call, completion


class SkillTests(StorageCase):
    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        home = patch("pathlib.Path.home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)
        self.session = Session(self.root, "custom", "fake", save=False)
        self.ui = Mock(take_pending_inputs=Mock(return_value=[]), has_pending_inputs=Mock(return_value=False))

    def skill(self, name, *, base=None, body="Private instructions", implicit=True):
        folder = (base or self.root) / ".agents" / "skills" / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: >\n  Check documents\n  in Chinese\n---\n{body}", encoding="utf-8")
        if not implicit:
            (folder / "agents").mkdir()
            (folder / "agents/openai.yaml").write_text("policy:\n  allow_implicit_invocation: false\n", encoding="utf-8")
        return folder

    def registry(self, auto=True):
        manager = ProcessManager(self.root, None, Redactor())
        self.addCleanup(manager.close)
        return ToolRegistry(self.root, manager, None, Redactor("private-token"), lambda: "read-only",
                            skills=SkillLibrary(self.root, auto=auto))

    def test_catalog_and_lazy_reads_are_separate_from_user_text(self):
        self.skill("review")
        request = call("s1", '{"name":"workspace:review"}', "read_skill")
        client = ScriptedClient([completion(None, [request]), completion()])
        agent = Agent(client, self.session, self.registry(), [], self.ui)
        self.assertTrue(agent.run("please check documents"))
        first, second = client.requests
        self.assertIn("Check documents in Chinese", first["messages"][0]["content"])
        self.assertNotIn("Private instructions", str(first))
        self.assertEqual(first["messages"][-1]["content"], "please check documents")
        self.assertIn("read_skill", str(first["tools"]))
        result = second["messages"][-1]
        self.assertEqual(result["tool_call_id"], "s1")
        self.assertEqual(json.loads(result["content"])["content"], "Private instructions")

    def test_skill_catalog_follows_tool_allowlist(self):
        self.skill("review")
        tools = self.registry()
        client = ScriptedClient([completion(), completion()])
        agent = Agent(client, self.session, tools, [], self.ui)
        tools.profile = {"tools": ["read_file"]}
        self.assertTrue(agent.run("inspect"))
        self.assertNotIn("Available Skills", str(client.requests[0]["messages"]))
        tools.profile = {"tools": ["read_skill"]}
        self.assertTrue(agent.run("inspect again"))
        self.assertIn("workspace:review", str(client.requests[1]["messages"]))

    def test_policy_multiple_mentions_shadow_and_turn_scope(self):
        self.skill("demo", implicit=False)
        self.skill("demo", base=self.home, body="global version")
        tools = self.registry()
        self.assertNotIn("demo", tools.skill_catalog())
        self.assertFalse(tools.execute("read_skill", {"name": "demo"})["ok"])
        client = ScriptedClient([completion(), completion()])
        agent = Agent(client, self.session, tools, [], self.ui)
        self.assertTrue(agent.run("$demo $global:demo compare"))
        self.assertEqual(self.session.data["active_turn"]["skills"], ["workspace:demo", "global:demo"])
        self.assertEqual(tools.execute("read_skill", {"name": "global:demo"})["content"], "global version")
        self.assertTrue(agent.run("explain demo"))
        self.assertNotIn("demo", tools.skill_catalog())
        self.assertFalse(tools.execute("read_skill", {"name": "demo"})["ok"])

    def test_paged_instructions_and_reference_keep_selected_scope(self):
        path = "references/checks.md"
        body = "长" * 8001 + f"\n[Checks]({path})"
        checks = "验" * 8001 + "done"
        for base, main, text in ((self.root, "workspace", "wrong copy"), (self.home, body, checks)):
            directory = self.skill("review", base=base, body=main)
            (directory / "references").mkdir()
            (directory / path).write_text(text, encoding="utf-8")
        tools = self.registry(auto=False)
        agent = Agent(ScriptedClient([completion()]), self.session, tools, [], self.ui)
        self.assertTrue(agent.run("$global:review check document"))

        def read_both(name, path):
            first = tools.execute("read_skill", {"name": name, "path": path})
            self.assertTrue(first["truncated"])
            second = tools.execute("read_skill", {"name": first["name"], "path": first["path"],
                                                  "offset": first["next_offset"]})
            self.assertFalse(second["truncated"])
            return second["name"], first["content"] + second["content"]

        name, instructions = read_both("global:review", "SKILL.md")
        self.assertEqual(instructions, body.replace("\n", os.linesep))
        self.assertEqual(read_both(name, path), ("global:review", checks))

    def test_system_installer_uses_normal_shell_approval(self):
        source = self.skill("demo", base=self.root / "catalog")
        approve = Mock(side_effect=[False, True])
        manager = ProcessManager(self.root, approve, Redactor())
        self.addCleanup(manager.close)
        library = SkillLibrary(self.root, auto=False)
        tools = ToolRegistry(self.root, manager, approve, Redactor(), skills=library)
        read = call("read", '{"name":"system:skill-installer"}', "read_skill")
        client = ScriptedClient([completion(None, [read]), completion()])
        agent = Agent(client, self.session, tools, [], self.ui)
        self.assertTrue(agent.run("$skill-installer install demo"))
        result = json.loads(client.requests[-1]["messages"][-1]["content"])
        args = [*result["skill_command"], "install", str(source)]
        if os.name != "nt":
            command = shlex.join(args)
        elif Path(manager.shell).stem.lower() in {"pwsh", "powershell"}:
            command = "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in args)
        else:
            command = subprocess.list2cmdline(args)
        target = self.root / ".agents/skills/demo/SKILL.md"
        self.assertFalse(tools.execute("run_command", {"command": command})["ok"])
        self.assertFalse(target.exists())
        self.assertTrue(tools.execute("run_command", {"command": command})["ok"])
        self.assertEqual(approve.call_count, 2)
        library.refresh()
        self.assertEqual(library.read(["workspace:demo"], "demo", "SKILL.md", 0)["content"], "Private instructions")

    def test_paused_task_retains_explicit_selection(self):
        self.skill("review")
        tools = self.registry(auto=False)
        agent = Agent(ScriptedClient([completion()]), self.session, tools, [], self.ui)
        agent._select_turn("$review test")
        agent._append_user("$review test")
        self.session.data["active_turn"]["jobs"].append("pending")
        self.session.data["status"] = "interrupted"
        self.assertTrue(agent.run("new task"))
        self.assertFalse(tools.skill_catalog())
        agent._select_turn(None)
        self.assertIn("workspace:review", tools.skill_catalog())

    def test_bounded_resources_redaction_and_paths(self):
        directory = self.skill("demo", body="长" * 8001)
        refs = directory / "references"
        refs.mkdir()
        (refs / "notes.md").write_text("private-token", encoding="utf-8")
        tools = self.registry()
        def read(**args):
            return tools.execute("read_skill", {"name": "demo", **args})
        self.assertTrue(read()["truncated"])
        self.assertEqual(read(offset=8000)["content"], "长")
        self.assertEqual(read(path="references/notes.md")["content"], "[REDACTED]")
        for path in ("../other", "references/../SKILL.md", "/etc/passwd", "references/.env",
                     "references/a:b", "references/../../outside", "agents/openai.yaml"):
            self.assertFalse(read(path=path)["ok"], path)
        self.assertFalse(read(offset=-1)["ok"])
        self.assertFalse(read(unsupported="value")["ok"])

    def test_linked_resource_is_refused(self):
        directory = self.skill("demo")
        (directory / "assets").mkdir()
        try:
            (directory / "assets/link").symlink_to(directory / "SKILL.md")
        except OSError:
            self.skipTest("Symbolic links unavailable")
        self.assertFalse(self.registry().execute("read_skill", {"name": "demo", "path": "assets/link"})["ok"])

    def test_invalid_metadata_skipped_without_reading_body(self):
        bad = self.skill("bad")
        (bad / "SKILL.md").write_text("---\nname: bad\nname: duplicate\n---\n", encoding="utf-8")
        self.skill("large", body="x" * 64001)
        tools = self.registry()
        self.assertEqual(tools.skills.errors, ["workspace:bad"])
        self.assertIn("workspace:large", tools.skill_catalog())
        self.assertFalse(tools.execute("read_skill", {"name": "large"})["ok"])

    def test_catalog_deltas_are_incremental_scoped_and_reset_on_compaction(self):
        folder = self.skill("demo")
        tools = self.registry()
        client = ScriptedClient([completion() for _ in range(7)])
        agent = Agent(client, self.session, tools, [], self.ui)

        def run(prompt):
            tools.skills.refresh()
            self.assertTrue(agent.run(prompt))
            return client.requests[-1]["messages"]

        baseline = run("first")
        self.skill("added", body="never eagerly read")
        self.skill("hidden", implicit=False)
        added = run("second")
        self.assertEqual(added[:len(baseline)], baseline)
        self.assertIn("workspace:added", str(added[len(baseline):]))
        self.assertNotIn("workspace:hidden", str(added))
        self.assertNotIn("never eagerly read", str(added))
        self.assertNotIn("workspace:demo", str(added[len(baseline):]))
        (folder / "SKILL.md").write_text(
            "---\nname: demo\ndescription: revised private-token\n---\nnew body", encoding="utf-8")
        edited = run("third")
        self.assertEqual(edited[:len(added)], added)
        self.assertIn("revised [REDACTED]", str(edited[len(added):]))
        self.assertNotIn("private-token", str(edited))
        self.assertNotIn("workspace:added", str(edited[len(added):]))
        tools.skills.disabled.add("workspace:demo")
        removed = run("fourth")
        self.assertIn("removed", str(removed[len(edited):]))
        self.assertIn("workspace:demo", str(removed[len(edited):]))
        self.assertFalse(tools.execute("read_skill", {"name": "demo"})["ok"])
        unchanged = run("fifth")
        self.assertEqual(unchanged[:len(removed)], removed)
        self.assertNotIn("workspace:", str(unchanged[len(removed):]))
        self.assertNotIn("workspace:added", str(self.session.messages))
        tools.skills.disabled.clear()
        self.session.data["context_start"] = len(self.session.messages)
        self.session.data["context_refs"] = [(1, None)]
        compacted = run("sixth")
        self.assertIn("workspace:added", compacted[0]["content"])
        self.assertIn("revised [REDACTED]", compacted[0]["content"])
        self.assertNotIn("workspace:", str(compacted[1:]))
        self.skill("another")
        self.assertIn("workspace:another", str(run("seventh")[1:]))

    def test_auto_off_and_profile_restrictions_also_apply_to_catalog_changes(self):
        self.skill("demo")
        tools = self.registry(auto=False)
        client = ScriptedClient([completion(), completion(), completion()])
        agent = Agent(client, self.session, tools, [], self.ui)
        self.assertTrue(agent.run("first"))
        self.skill("added")
        tools.skills.refresh()
        self.assertTrue(agent.run("second"))
        self.assertNotIn("workspace:added", str(client.requests[-1]))
        self.assertTrue(agent.run("$added third"))
        self.assertIn("workspace:added", str(client.requests[-1]))

    def test_resource_index_is_bounded_filtered_and_only_on_first_page(self):
        folder = self.skill("demo", body="a" * 8001)
        for path in ("references/sub/note.md", "assets/image.png", "scripts/example.py", "templates/out.md",
                     "references/.local/path", "references/test.key", "references/chatgpt-auth.dat", "other/file"):
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_bytes(b"resource data")
        tools = self.registry()

        def read(**args):
            return tools.execute("read_skill", {"name": "demo", **args})

        result = read()
        self.assertEqual(sorted(result["resources"]), [
            "assets/image.png", "references/sub/note.md", "scripts/example.py", "templates/out.md"])
        self.assertFalse(result["resources_truncated"])
        self.assertNotIn("resource data", str(result))
        self.assertNotIn("resources", read(offset=8000))
        self.assertNotIn("resources", read(path="references/sub/note.md"))
        for i in range(50):
            (folder / "references" / f"doc-{i}.md").touch()
        result = read()
        self.assertTrue(result["resources_truncated"])
        self.assertLessEqual(len(result["resources"]), 32)
        self.assertLessEqual(sum(map(len, result["resources"])), 2048)

    def test_skill_prefix_stays_frozen_and_explicit_mentions_persist_without_removal(self):
        from miniagent.prompts import instruction
        self.skill("review", body="Review body")
        self.skill("draw", body="Draw prompt body", implicit=False)
        tools = self.registry()
        fixed = [{"role": "system", "content": instruction("instructions") + "\n\nWorkspace: example"}]
        read_added = call("s_added", '{"name":"workspace:added"}', "read_skill")
        client = ScriptedClient([completion(), completion(None, [read_added]), completion(), completion()])
        agent = Agent(client, self.session, tools, fixed, self.ui)

        # Turn 1 establishes the frozen prefix window.
        self.assertTrue(agent.run("turn 1 plain"))
        req1 = client.requests[0]
        prefix_len = 2  # instructions + Available Skills
        baseline_tools = req1["tools"]
        baseline_prefix = req1["messages"][:prefix_len]
        self.assertIn("workspace:review", baseline_prefix[1]["content"])
        self.assertNotIn("workspace:draw", baseline_prefix[1]["content"])

        # Mid-session /skills refresh adds a new skill on disk without mutating the frozen prefix.
        self.skill("added", body="Added body")
        tools.skills.refresh()
        self.assertTrue(agent.run("$draw $added run both"))
        req2, req3 = client.requests[1], client.requests[2]
        self.assertEqual(req2["tools"], baseline_tools)
        self.assertEqual(req2["messages"][:prefix_len], baseline_prefix)
        self.assertEqual(req3["tools"], baseline_tools)
        self.assertEqual(req3["messages"][:prefix_len], baseline_prefix)
        self.assertNotIn("workspace:added", req2["messages"][1]["content"])
        turn2_user = req2["messages"][-1]
        self.assertIn("Requested Skills for this turn", turn2_user["content"])
        self.assertIn("workspace:draw", turn2_user["content"])
        self.assertIn("workspace:added", turn2_user["content"])
        self.assertEqual(json.loads(req3["messages"][-1]["content"])["content"], "Added body")

        # Turn 3 keeps Turn 2's user message byte-for-byte intact (zero removal) and enforces turn scope.
        self.assertTrue(agent.run("turn 3 plain"))
        req4 = client.requests[3]
        self.assertEqual(req4["tools"], baseline_tools)
        self.assertEqual(req4["messages"][:prefix_len], baseline_prefix)
        self.assertEqual(req4["messages"][:len(req3["messages"])], req3["messages"])
        self.assertFalse(tools.execute("read_skill", {"name": "draw"})["ok"])

        # Compaction opens a new prefix window that picks up the refreshed disk catalog.
        self.session.data["context_start"] = len(self.session.messages)
        self.assertIn("workspace:added", tools.base_skill_catalog())
