import contextlib
import io
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from miniagent.cli import main
from miniagent.skills import BUILTINS, SYSTEM, SkillLibrary


URL = "https://github.com/example/project/tree/main/skills/.curated/demo"
TEXT = "---\nname: demo\ndescription: Test skill\n---\nTest body"


def archive(extra=None):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as output:
        output.writestr("project-main/skills/other/SKILL.md", "ignored")
        output.writestr("project-main/skills/.curated/demo/SKILL.md", TEXT)
        if extra is not None:
            if isinstance(extra, str) and "\\" in extra:
                # Windows ZipInfo normalizes backslashes on construction. Preserve the malformed member.
                member = zipfile.ZipInfo()
                member.filename = extra
                extra = member
            output.writestr(extra, "test")
    return data.getvalue()


class SkillAdminTests(unittest.TestCase):
    def test_windows_device_names_are_rejected_on_every_host(self):
        from miniagent.skill_admin import _name, _parts

        for name in ("con", "aux", "com1", "lpt9"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                _name(name)
            with self.subTest(path=name), self.assertRaises(ValueError):
                _parts(f"assets/{name.upper()}.txt")
        self.assertEqual(_name("console"), "console")

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        home = patch("pathlib.Path.home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)
        self.source = self.root / "demo"
        self.source.mkdir()
        (self.source / "SKILL.md").write_text(TEXT, encoding="utf-8")
        self.target = self.root / ".agents/skills/demo"

    def invoke(self, *args, ok=True):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = main(["skill", *map(str, args)])
        self.assertEqual(code, 0 if ok else 1, output.getvalue())
        return output.getvalue()

    def test_system_commands_create_validate_refresh_and_no_auto(self):
        library = SkillLibrary(self.root, auto=False)
        self.assertEqual(library.catalog([]), "")
        selected = list(library.mentions("$skill-creator $system:skill-installer test"))
        self.assertEqual(selected, ["system:skill-creator", "system:skill-installer"])
        prefix = library.read(selected, "skill-creator", "SKILL.md", 0)["skill_command"]
        subprocess.run([*prefix, "create", "demo", "--description", "引用: 中文", "--body", "步骤"],
                       cwd=self.root, check=True, capture_output=True)
        self.invoke("validate", self.target)
        library.refresh()
        self.assertEqual(library.entries["workspace:demo"].description, "引用: 中文")
        self.assertEqual(library.read(["workspace:demo"], "demo", "SKILL.md", 0)["content"].strip(), "步骤")
        self.invoke("create", "demo", "--description", "new", "--body", "new", "-C", self.root, ok=False)
        self.assertNotIn("new", (self.target / "SKILL.md").read_text(encoding="utf-8"))

    def test_builtin_wins_and_custom_version_stays_addressable(self):
        directory = self.target.parent / "skill-creator"
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(TEXT.replace("demo", "skill-creator"), encoding="utf-8")
        library = SkillLibrary(self.root)
        self.assertEqual(library.key("skill-creator"), "system:skill-creator")
        self.assertNotIn("workspace:skill-creator", library.catalog([]))
        key = "workspace:skill-creator"
        self.assertEqual(library.read([key], key, "SKILL.md", 0)["content"], "Test body")

    def test_create_invalid_data_and_reserved_names(self):
        for name, body in [("bad--name", "x"), ("skill-installer", "x"), ("../demo", "x"), ("demo", " ")]:
            self.invoke("create", name, "--description", "x", "--body", body, "-C", self.root, ok=False)
        self.assertFalse(self.target.exists())
        (self.source / "agents").mkdir()
        (self.source / "agents/openai.yaml").write_text('policy: {allow_implicit_invocation: "false"}')
        self.invoke("validate", self.source, ok=False)

    def test_global_install_preserves_policy_and_resources(self):
        (self.source / "agents").mkdir()
        (self.source / "agents/openai.yaml").write_text("policy: {allow_implicit_invocation: false}")
        (self.source / "assets").mkdir()
        (self.source / "assets/file").write_bytes(b"\x00\xff")
        self.invoke("install", self.source, "--global")
        library = SkillLibrary(self.root)
        self.assertNotIn("global:demo", library.catalog([]))
        skill = library.entries["global:demo"]
        self.assertFalse(skill.implicit)
        self.assertEqual((skill.directory / "assets/file").read_bytes(), b"\x00\xff")
        self.assertFalse(self.target.exists())

    def test_builtin_examples_do_not_trigger_resource_warnings(self):
        for name in BUILTINS:
            self.assertNotIn("Warning", self.invoke("validate", SYSTEM / name))

    def test_policy_uses_yaml_types_and_rejects_null_policy_and_bad_keys(self):
        (self.source / "agents").mkdir()
        policy = self.source / "agents/openai.yaml"
        for value in ("policy:\n", "policy:\n  allow_implicit_invocation: tRuE\n",
                      "policy:\n  allow_implicit_invocation:false\n"):
            with self.subTest(value=value):
                policy.write_text(value, encoding="utf-8")
                self.invoke("validate", self.source, ok=False)
        policy.write_text("policy:\n  allow_implicit_invocation: false\n", encoding="utf-8")
        self.invoke("validate", self.source)
        for text in (TEXT.replace(": ", ":"), TEXT.replace("Test skill", "# missing description")):
            (self.source / "SKILL.md").write_text(text, encoding="utf-8")
            self.invoke("validate", self.source, ok=False)

    def test_validate_warns_only_for_unavailable_local_resources(self):
        refs = self.source / "references"
        refs.mkdir()
        (refs / "real file.md").write_text("data", encoding="utf-8")
        (refs / "real(1).md").touch()
        (self.source / "SKILL.md").write_text(TEXT + """
[present](./references/real%20file.md#section)
[parentheses](references/real(1).md)
[missing](references/missing.md#details)
[repeat](references/missing.md)
![diagram](assets/chart.png)
[web](https://example.org/references/external.md)
[local](#heading)
`[example](references/inline.md)`

    [sample](references/indented.md)

```md
[example](references/example.md)
```
""", encoding="utf-8")
        output = self.invoke("validate", self.source)
        self.assertIn("Warning", output)
        self.assertEqual(output.count("references/missing.md"), 1)
        self.assertIn("assets/chart.png", output)
        for name in ("real", "external.md", "inline.md", "indented.md", "example.md", "heading"):
            self.assertNotIn(name, output)
        self.assertIn("Valid:", output)

    def test_install_conflict_changed_source_invalid_update_and_backup(self):
        args = ("install", self.source, "-C", self.root)
        self.invoke(*args)
        self.invoke(*args, ok=False)
        other = self.home / "demo"
        other.mkdir()
        (other / "SKILL.md").write_text(TEXT + " other")
        self.invoke("install", other, "--update", "-C", self.root, ok=False)
        (self.source / "SKILL.md").write_text("broken")
        self.invoke(*args, "--update", ok=False)
        self.assertEqual((self.target / "SKILL.md").read_text(), TEXT)
        (self.source / "SKILL.md").write_text(TEXT + " revised")
        self.invoke(*args, "--update")
        self.assertEqual((self.target / "SKILL.md").read_text(), TEXT + " revised")
        backup, = self.target.parent.glob(".backup-*/demo/SKILL.md")
        self.assertEqual(backup.read_text(), TEXT)

    def test_failed_publish_restores_backup(self):
        args = ("install", self.source, "-C", self.root)
        self.invoke(*args)
        rename = Path.rename

        def fail_staging(path, to):
            if path.parent.name.startswith(".stage-"):
                raise OSError("publish failed")
            return rename(path, to)

        with patch.object(Path, "rename", fail_staging):
            self.invoke(*args, "--update", ok=False)
        self.assertEqual((self.target / "SKILL.md").read_text(), TEXT)

    @patch("miniagent.skill_admin._download")
    def test_github_subtree_and_ref_update(self, download):
        download.return_value = archive("project-main/skills/.curated/demo/references/doc.md")
        self.invoke("install", URL, "-C", self.root)
        download.assert_called_once_with("example", "project", "main")
        self.assertTrue((self.target / "references/doc.md").is_file())
        self.assertFalse((self.target.parent / "other").exists())
        self.invoke("install", URL.replace("/main/", "/v2/"), "--update", "-C", self.root)

    @patch("miniagent.skill_admin._download")
    def test_untrusted_urls_and_archives(self, download):
        for url in (URL.replace("github.com", "github.com.example"), URL + "?token=x",
                    URL.replace("/main/", "/../"), URL.replace("https:", "http:")):
            self.invoke("install", url, "-C", self.root, ok=False)
        download.assert_not_called()
        prefix = "project-main/skills/.curated/demo/"
        link = zipfile.ZipInfo(prefix + "link")
        link.external_attr = stat.S_IFLNK << 16
        for extra in ("../escape", "a\\b", ".env", "con", "x:y", link):
            download.return_value = archive(extra if extra is link else prefix + extra)
            self.invoke("install", URL, "-C", self.root, ok=False)
        with patch("miniagent.skill_admin.MAX_SKILL", 2):
            download.return_value = archive()
            self.invoke("install", URL, "-C", self.root, ok=False)
        self.assertFalse(self.target.exists())

    def test_reject_local_links(self):
        link = self.source / "file"
        try:
            link.symlink_to(self.source / "SKILL.md")
        except OSError:
            self.skipTest("Symbolic links unavailable")
        self.invoke("install", self.source, "-C", self.root, ok=False)
        self.assertFalse(self.target.exists())
