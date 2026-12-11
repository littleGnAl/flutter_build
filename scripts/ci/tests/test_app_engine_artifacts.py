import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from android import Android, app_artifact_name, app_engine_plan
from golden import Golden


class AppEngineArtifactTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        self.root = self.workspace / "flutter"
        self.root.mkdir()
        self.runner = Android(self.root)
        self.git("init", "--quiet")
        self.git("config", "user.name", "CI")
        self.git("config", "user.email", "ci@example.invalid")
        self.builders = self.runner.src / "flutter/ci/builders"
        self.builders.mkdir(parents=True)
        self.write_config("linux_host_engine_test.json", "host", ["debug", "profile", "release"])
        self.write_config("linux_android_aot_engine.json", "android", ["profile", "release"])
        self.baseline = self.commit("--first-flag")
        self.target = self.commit("--second-flag")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args], text=True).strip()

    def write_config(self, filename, kind, modes, *flags):
        suffix, target = ("test", "flutter/build/dart:dart_sdk") if kind == "host" else ("x64", "flutter")
        builds = [{"name": f"ci/{kind}_{mode}_{suffix}", "gn": ["--no-rbe", *flags],
                   "ninja": {"targets": [target]}} for mode in modes]
        (self.builders / filename).write_text(json.dumps({"builds": builds}))

    def commit(self, flag):
        self.write_config("linux_android_debug_engine.json", "android", ["debug"], flag)
        self.git("add", "engine/src/flutter")
        self.git("commit", "--quiet", "-m", "builder " + flag)
        return self.git("rev-parse", "HEAD")

    def test_dispatch_plans_one_debug_pair_per_revision_across_both_suites(self):
        for baseline, emulators, debug, aot in (
            (self.target, True, [self.target], 2), (self.baseline, True, [self.target, self.baseline], 2),
            (self.target, False, [self.target], 0), (self.baseline, False, [self.target, self.baseline], 0),
            ("", True, [self.target], 2), ("", False, [], 0),
        ):
            with self.subTest(baseline=baseline, emulators=emulators):
                plan = app_engine_plan(self.runner, self.target, baseline, emulators)
                self.assertEqual([row["sha"] for row in plan["debug"]["include"]], debug)
                self.assertEqual(len(plan["aot"]["include"]), aot)
                if baseline:
                    self.assertEqual(plan["target-debug"] == plan["baseline-debug"], baseline == self.target)

    def test_key_tracks_both_builds_and_platform(self):
        recipe = self.runner.app_recipe("debug")
        name = app_artifact_name(recipe)
        self.assertEqual(recipe, self.runner.app_recipe("debug", revision=self.target))
        for change in ({"sha": self.baseline}, {"abi": "arm64-v8a"}, {"host": "linux-arm64"},
                       {"mode": "profile"}):
            self.assertNotEqual(app_artifact_name({**recipe, **change}), name)
        for spec in recipe["builds"]:
            for field in ("gn", "targets"):
                spec[field].append("changed")
                self.assertNotEqual(app_artifact_name(recipe), name)
                spec[field].pop()

    def write_runtime(self, spec):
        variant = spec["variant"]
        out = self.runner.src / "out" / variant
        if "android" in variant:
            paths = ["flutter.jar", "flutter_patched_sdk/platform_strong.dill"]
            paths += [f"{name}.{ext}" for name in ("flutter_embedding_debug", "x86_64_debug")
                      for ext in ("jar", "pom", "maven-metadata.xml")]
        else:
            paths = ["dart-sdk/bin/dart", "dart-sdk/bin/dartaotruntime",
                     "dart-sdk/bin/snapshots/frontend_server_aot.dart.snapshot",
                     "gen/dart-pkg/sky_engine/lib/ui/ui.dart", "font-subset", "impellerc", "libtessellator.so"]
        for name in paths:
            path = out / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    def package(self, sha):
        self.git("checkout", "--quiet", "--detach", sha)
        name = app_artifact_name(self.runner.app_recipe("debug"))
        with patch.object(self.runner, "run_build", side_effect=self.write_runtime), \
                patch("android.platform.system", return_value="Linux"), \
                patch("android.platform.machine", return_value="x86_64"):
            self.runner.build_app("debug", name)
        self.runner.validate_app(["debug"])
        out = self.runner.src / "out"
        if sha == self.baseline:
            (out / "ci/host_debug_test/baseline-only").touch()
        with tarfile.open(self.workspace / f"{name}.tar.gz", "w:gz") as archive:
            archive.add(out / "ci", arcname="out/ci")
        shutil.rmtree(out)
        return name

    def test_restore_reuses_one_pair_and_replaces_distinct_revisions_without_overlay(self):
        baseline, target = self.package(self.baseline), self.package(self.target)
        with patch.dict(os.environ, {"FLUTTER_BASELINE_SHA": self.baseline}):
            golden = Golden(self.root, self.workspace / "results", "android_engine_hcpp_tests", self.workspace)
        self.git("checkout", "--quiet", "--detach", self.baseline)
        self.assertEqual(golden.restore_debug_engine(), baseline)
        with patch.object(golden, "run") as extract:
            self.assertEqual(golden.restore_debug_engine(), baseline)
            extract.assert_not_called()
        self.git("checkout", "--quiet", "--detach", self.target)
        self.assertEqual(golden.restore_debug_engine(), target)
        host = self.runner.src / "out/host_debug_test"
        self.assertFalse((host / "baseline-only").exists())
        manifest = host / "flutter-ci-build.json"
        wrong = json.loads(manifest.read_text())
        wrong["builds"][1]["targets"].append("unexpected")
        manifest.write_text(json.dumps(wrong))
        with self.assertRaisesRegex(ValueError, "manifest does not match"):
            golden.restore_debug_engine()
        self.write_config("linux_android_debug_engine.json", "android", ["debug"], "--incompatible")
        with self.assertRaisesRegex(ValueError, "Missing matching debug engine archive"):
            golden.restore_debug_engine()


if __name__ == "__main__":
    unittest.main()
