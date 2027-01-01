"""Local release invariants without a live service or a real launcher."""
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import release


def manifest(version="1.0.0", data=b"package"):
    return dict(version=version, python_min="3.10", filename=f"miniagent-{version}.tar.gz",
                size=len(data), sha256=hashlib.sha256(data).hexdigest())


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.enter_patch(patch.object(release, "PUBLIC", self.root))
        (self.root / "history").mkdir()
        self.current = self.root / "manifest.json"
        self.launcher = self.root / "miniagent"

    def enter_patch(self, context):
        context.start()
        self.addCleanup(context.stop)

    def test_clean_main_required(self):
        for branch, status in (("feature", ""), ("main", "?? untracked"), ("main", " M tracked")):
            with patch.object(release, "git", side_effect=[branch, status]), self.assertRaises(ValueError):
                release.preflight("1.0.0")

    @unittest.skipUnless(os.name == "posix", "Linux distribution host")
    def test_deploy_uses_source_version_without_tagging(self):
        with (patch.dict(os.environ, VERSION=""),
              patch.object(Path, "home", return_value=self.root),
              patch.object(release.build_release, "source_version", return_value="1.0.0"),
              patch.object(release, "publish", return_value=(manifest(), "abc")) as publish,
              patch.object(release, "activate") as activate,
              patch.object(release, "git") as git):
            release.main(["deploy"])
            publish.assert_called_once_with("1.0.0", extra_checks=False)
            activate.assert_called_once_with(manifest(), "abc", release.install.default_prefix(),
                                             self.root / ".local/bin", extra_checks=False)
            git.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "Linux distribution host")
    def test_release_extra_checks_are_explicit(self):
        with (patch.dict(os.environ, VERSION="1.0.0"), patch.object(Path, "home", return_value=self.root),
              patch.object(release, "publish", return_value=(manifest(), "abc")) as publish,
              patch.object(release, "activate") as activate, patch.object(release, "tag_release") as tag):
            for flags in ([], ["--verify"]):
                release.main(["release", *flags])
                publish.assert_called_with("1.0.0", extra_checks=bool(flags))
                self.assertEqual(activate.call_args.kwargs["extra_checks"], bool(flags))
                tag.assert_called_with(manifest(), "abc")

    def test_fast_publish_archives_without_tests_or_trial_install(self):
        def build(stage, *, commit):
            (stage / manifest()["filename"]).write_bytes(b"package")
            return manifest()

        with (patch.object(release, "preflight", return_value="a"), patch.object(release, "check_sources"),
              patch.object(release.subprocess, "run") as run, patch.object(release, "git", return_value=""),
              patch.object(release.build_release, "build_release", side_effect=build),
              patch.object(release, "smoke_test") as trial):
            self.assertEqual(release.publish("1.0.0"), (manifest(), "a"))
            self.assertEqual(release.recorded("1.0.0")["git_commit"], "a")
            run.assert_not_called()
            trial.assert_not_called()

    def test_fast_switch_installs_once_and_rolls_back_on_failure(self):
        self.current.write_bytes(b"old")
        self.launcher.write_bytes(b"original")
        with (patch.object(release, "verify_source") as verify, patch.object(release, "install_checked") as check,
              patch.object(release.install, "install", side_effect=OSError) as install, self.assertRaises(OSError)):
            release.activate(manifest(), "abc", self.root, self.root)
        install.assert_called_once_with(release.SOURCE, self.root, self.root, expected=manifest(), direct=True)
        verify.assert_not_called()
        check.assert_not_called()
        self.assertEqual(self.current.read_bytes(), b"old")
        self.assertEqual(self.launcher.read_bytes(), b"original")

    def test_release_can_tag_previous_deployment(self):
        release.save_candidate(manifest(), "abc", b"package")
        before = release.recorded("1.0.0")
        self.assertIsNone(before["git_tag"])
        with patch.object(release, "git", return_value="") as git:
            release.tag_release(manifest(), "abc")
            git.assert_called_with("tag", "-a", "v1.0.0", "abc", "-m", release.tag_message(manifest()))
        self.assertEqual(release.recorded("1.0.0"), dict(before, git_tag="v1.0.0"))

    def test_untagged_version_conflict_stops_before_build(self):
        release.save_candidate(manifest(), "abc", b"package")
        with (patch.object(release, "git", side_effect=["main", "", "other", ""]),
              self.assertRaisesRegex(ValueError, "Bump the version")):
            release.preflight("1.0.0")

    def test_license_must_match_release_commit(self):
        content = b"Test license\n"
        digest = hashlib.sha1(b"blob 13\0" + content, usedforsecurity=False).hexdigest()
        files = {"LICENSE": content}
        with (patch.object(release.build_release, "_source_files", return_value=files),
              patch.object(release, "git", return_value=f"100644 blob {digest}\tLICENSE") as git):
            release.check_sources("HEAD")
            self.assertIn("LICENSE", git.call_args.args)
            files["LICENSE"] = b"Changed license\n"
            with self.assertRaisesRegex(ValueError, "LICENSE"):
                release.check_sources("HEAD")

    def test_version_guard(self):
        for value in ("", "0.1", "0.01.1", "../1.0.2", "1.0.2-rc"):
            with self.assertRaises(ValueError):
                release.record_path(value)
        self.assertGreater(release.version_key("0.4.10"), release.version_key("0.4.9"))

    def test_preview_cannot_write_public_directory(self):
        with patch.object(release.build_release, "ROOT", self.root), self.assertRaisesRegex(ValueError, "make release"):
            release.build_release.build_release(self.root / "dist/preview/../releases")

    def test_repeat_identical_build_and_reject_conflict_after_rollback(self):
        release.save_candidate(manifest(), "a", b"package")
        prior = release.recorded("1.0.0")
        release.save_candidate(manifest(), "a", b"package")
        self.assertEqual(prior, release.recorded("1.0.0"))
        for candidate, commit in ((manifest(data=b"changed"), "a"), (manifest(), "b"), (manifest("0.9.9"), "c")):
            with self.assertRaises(ValueError):
                release.check_candidate(candidate, commit)
        self.assertEqual((self.root / manifest()["filename"]).read_bytes(), b"package")

    def test_rollback_rejects_corrupt_archive(self):
        release.save_candidate(manifest(), "a", b"package")
        (self.root / manifest()["filename"]).write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "digest"):
            release.recorded("1.0.0")

    def test_failed_switch_restores_manifest_and_launcher(self):
        self.current.write_bytes(b"original manifest")
        self.launcher.write_bytes(b"original launcher")
        shortcut = self.root / 'ma'
        original = release.install.launcher_text(self.root)
        shortcut.write_text(original, encoding='utf-8')

        def broken_install(*args):
            self.launcher.write_bytes(b"wrong launcher")
            shortcut.write_bytes(b'wrong shortcut')
            raise ValueError("wrong digest")

        for failure in ("verify_source", "install_checked"):
            with patch.object(release, "verify_source"), patch.object(release, "install_checked"), \
                    patch.object(release, failure, side_effect=broken_install), self.assertRaises(ValueError):
                release.activate(manifest(), "a", self.root, self.root, extra_checks=True)
            self.assertEqual(self.current.read_bytes(), b"original manifest")
            self.assertEqual(self.launcher.read_bytes(), b"original launcher")
            self.assertEqual(shortcut.read_text(encoding='utf-8'), original)

    def test_failure_before_publish_leaves_source_untouched(self):
        self.current.write_bytes(b"old")
        with patch.object(release, "preflight", return_value="a"), patch.object(release, "check_sources"), \
                patch.object(release.subprocess, "run"), patch.object(release.build_release, "build_release",
                    return_value=manifest()), patch.object(release, "check_candidate"), \
                patch.object(release, "git", return_value=""), patch.object(release, "smoke_test", side_effect=OSError), \
                self.assertRaises(OSError):
            release.publish("1.0.0", extra_checks=True)
        self.assertEqual(self.current.read_bytes(), b"old")
        self.assertFalse(release.record_path("1.0.0").exists())
