"""Local release invariants without a live service or a real launcher."""
import hashlib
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

        def broken_install(*args):
            self.launcher.write_bytes(b"wrong launcher")
            raise ValueError("wrong digest")

        for failure in ("verify_source", "install_checked"):
            with patch.object(release, "verify_source"), patch.object(release, "install_checked"), \
                    patch.object(release, failure, side_effect=broken_install), self.assertRaises(ValueError):
                release.activate(manifest(), "a", self.root, self.root)
            self.assertEqual(self.current.read_bytes(), b"original manifest")
            self.assertEqual(self.launcher.read_bytes(), b"original launcher")

    def test_failure_before_publish_leaves_source_untouched(self):
        self.current.write_bytes(b"old")
        with patch.object(release, "preflight", return_value="a"), patch.object(release, "check_sources"), \
                patch.object(release.subprocess, "run"), patch.object(release.build_release, "build_release",
                    return_value=manifest()), patch.object(release, "check_candidate"), \
                patch.object(release, "git", return_value=""), patch.object(release, "smoke_test", side_effect=OSError), \
                self.assertRaises(OSError):
            release.publish("1.0.0")
        self.assertEqual(self.current.read_bytes(), b"old")
        self.assertFalse(release.record_path("1.0.0").exists())
