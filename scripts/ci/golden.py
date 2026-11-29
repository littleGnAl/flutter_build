#!/usr/bin/env python3
"""Compare target Android screenshots with an independent capture at the official merge base."""
from __future__ import annotations
import argparse
from contextlib import contextmanager, ExitStack, nullcontext
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

SUITES = (
    "android_engine_vulkan_tests", "android_engine_opengles_tests", "android_engine_hcpp_tests",
    "android_hardware_smoke_vulkan_tests", "android_hardware_smoke_opengles_tests",
    "android_hardware_smoke_vulkan_instrumented_tests",
    "android_hardware_smoke_opengles_instrumented_tests",
)


def golden_inventory(directory):
    return {str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(directory.rglob("*.png"))
            if not {"failures", "results"}.intersection(path.relative_to(directory).parts)}


def capture_actuals(source):
    anchor = ("  Future<bool> compare(Uint8List imageBytes, Uri golden) async {\n"
              "    final io.File goldenFile = _getTestFilePath(golden);")
    if source.count(anchor) != 1:
        raise ValueError("Android golden comparator changed; cannot capture comparison evidence")
    addition = '''
    final String? actualsDirectory = io.Platform.environment['FLUTTER_GOLDEN_ACTUALS_DIR'];
    if (actualsDirectory != null) {
      final io.File actual = io.File(path.join(actualsDirectory,
        '${goldenFile.path.hashCode.toUnsigned(32)}.actual.png'));
      await actual.parent.create(recursive: true);
      await actual.writeAsBytes(imageBytes);
      print('Golden actual: ${goldenFile.path} -> ${actual.path}');
    }'''
    return source.replace(anchor, anchor + addition, 1)


def source_matrix(root, policy=None, unavailable=None):
    import yaml
    from android import avd_dependencies, dependency
    if policy is None:
        from official_ci import Policy
        policy = Policy.load(root)

    ci = yaml.load((root / ".ci.yaml").read_text(), Loader=yaml.BaseLoader)
    runner = (root / "dev/bots/test.dart").read_text()
    registered = set(re.findall(r"['\"]([a-z][a-z0-9_]+)['\"]\s*:", runner))
    matrix = []
    for suite in SUITES:
        candidates = [target for target in ci["targets"]
                      if target.get("properties", {}).get("shard") == suite
                      and target["name"].startswith("Linux_android_emu")]
        if not candidates:
            if unavailable is not None:
                unavailable.append({"target": suite, "suite": suite,
                                    "reason": "no official emulator target in this Flutter revision"})
            continue
        if len(candidates) != 1:
            raise ValueError(f"Expected one official emulator target for {suite}")
        target = candidates[0]
        if reason := policy.rejection(target, ci):
            if unavailable is not None:
                unavailable.append({"target": target["name"], "suite": suite, "reason": reason})
            continue
        if suite not in registered:
            raise ValueError(f"Official emulator target has no registered runner for {suite}")
        platform = target["name"].split()[0].lower()
        platform_props = ci["platform_properties"][platform]["properties"]
        avd = avd_dependencies(target["properties"], platform_props)
        jdk = dependency(target["properties"], "open_jdk") or dependency(platform_props, "open_jdk")
        if not jdk or not jdk.startswith("version:"):
            raise ValueError(f"No supported JDK dependency for {suite}")
        matrix.append({"suite": suite, "jdk": jdk.removeprefix("version:"), **avd})
    return {"include": matrix}


def maven_repository(root, destination):
    """Same local Maven layout as Flutter Tools' _getLocalEngineRepo."""
    engine = root / "engine/src/out/android_debug_x64"
    for artifact in ("flutter_embedding_debug", "x86_64_debug"):
        pom = engine / f"{artifact}.pom"
        project = ET.fromstring(pom.read_text())
        version = next((child.text for child in project
                        if child.tag.rsplit("}", 1)[-1] == "version"), None)
        if not version or "/" in version:
            raise ValueError(f"Missing local Maven artifact version: {pom}")
        directory = destination / "io/flutter" / artifact
        (directory / version).mkdir(parents=True, exist_ok=True)
        for extension in ("pom", "jar"):
            source = engine / f"{artifact}.{extension}"
            if not source.is_file():
                raise ValueError(f"Missing local Engine artifact: {source}")
            target = directory / version / f"{artifact}-{version}.{extension}"
            target.unlink(missing_ok=True)
            target.symlink_to(source)
        metadata = engine / f"{artifact}.maven-metadata.xml"
        if not metadata.is_file():
            raise ValueError(f"Missing Maven metadata: {metadata}")
        link = directory / "maven-metadata.xml"
        link.unlink(missing_ok=True)
        link.symlink_to(metadata)
    return {
        "ORG_GRADLE_PROJECT_local-engine-repo": str(destination),
        "ORG_GRADLE_PROJECT_local-engine-build-mode": "debug",
        "ORG_GRADLE_PROJECT_local-engine-out": str(engine),
        "ORG_GRADLE_PROJECT_local-engine-host-out": str(root / "engine/src/out/host_debug_test"),
        "ORG_GRADLE_PROJECT_target-platform": "android-x64",
    }


class Golden:
    def __init__(self, root, outputs, suite, engine_artifacts=Path("engine-artifacts")):
        self.root, self.outputs, self.suite = root.resolve(), outputs.resolve(), suite
        self.outputs.mkdir(parents=True, exist_ok=True)
        self.android = Path(__file__).with_name("android.py").resolve()
        self.hardware = "hardware_smoke" in suite
        project = "android_hardware_smoke_test" if self.hardware else "android_engine_test"
        self.project = self.root / "dev/integration_tests" / project
        self.source = subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True).strip()
        self.baseline = os.environ["FLUTTER_BASELINE_SHA"]
        self.engine_artifacts = engine_artifacts.resolve()
        self.installed_engine = None

    def run(self, command, *, cwd=None, env=None, log="run.log", check=True):
        command = list(map(str, command))
        print("$ " + shlex.join(command), flush=True)
        with (self.outputs / log).open("a") as output:
            output.write("$ " + shlex.join(command) + "\n")
            output.flush()
            with subprocess.Popen(command, cwd=cwd or self.root, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, errors="replace") as process:
                assert process.stdout is not None
                for line in process.stdout:
                    print(line, end="", flush=True)
                    output.write(line)
                    output.flush()
                result = process.wait()
        if result and check:
            raise subprocess.CalledProcessError(result, command)
        return result

    def android_command(self, *arguments):
        self.run([sys.executable, self.android, "--flutter-root", self.root, *arguments])

    @contextmanager
    def temporary_patch(self, file, original, patched, artifact):
        relative = str(file.relative_to(self.root))
        (self.outputs / artifact).write_text("".join(difflib.unified_diff(
            original.splitlines(keepends=True), patched.splitlines(keepends=True),
            fromfile=relative, tofile=relative)))
        try:
            file.write_text(patched)
            yield
        finally:
            file.write_text(original)

    def local_comparator(self, *, capture=False):
        comparator = self.root / "dev/tools/android_driver_extensions/lib/src/goldens.dart"
        original = comparator.read_text()
        anchor = "final String testScriptDir = path.dirname(testScriptPath);"
        if original.count(anchor) != 1:
            raise ValueError("Android golden comparator changed; cannot locate the source driver's directory")
        patched = original.replace(anchor, "final String testScriptDir = "
                                   "io.Platform.environment['FLUTTER_GOLDEN_DRIVER_DIR'] ?? path.dirname(testScriptPath);")
        if capture:
            patched = capture_actuals(patched)
        patch = "capture-actuals.patch" if capture else "baseline-comparator.patch"
        return self.temporary_patch(comparator, original, patched, patch)

    def instrumented_texture_capture(self):
        if self.suite != "android_hardware_smoke_opengles_instrumented_tests":
            return nullcontext()
        fixture = (self.project / "android/app/src/androidTest/java/com/example/"
                   "android_hardware_smoke_test/FlutterActivityTest.kt")
        driver = self.root / "dev/tools/android_driver_extensions/lib/src/backend/android/driver.dart"
        if not fixture.is_file() or not driver.is_file():
            return nullcontext()
        original = fixture.read_text()
        host = driver.read_text()
        schedule = "}, SCREENSHOT_CAPTURE_DELAY_MS, TimeUnit.MILLISECONDS)"
        texture = "Constants.PLATFORM_VIEW_TEXTURE_LAYER_TEST"
        # This fixture captures the native texture after 200 ms. On a hosted AVD
        # the visible frame can still contain only the Flutter overlay. Match
        # the host driver's settling time before the first pixel comparison.
        if (original.count(schedule) != 1 or f"templateTest({texture})" not in original
                or "private const val SCREENSHOT_CAPTURE_DELAY_MS = 200L" not in original
                or "await _waitFor2s();\n    return _AdbScreencap" not in host
                or "Duration(seconds: 2)" not in host):
            return nullcontext()
        delay = f"if (testName == {texture}) 2000L else SCREENSHOT_CAPTURE_DELAY_MS"
        patched = original.replace(schedule, f"}}, {delay}, TimeUnit.MILLISECONDS)")
        print("Using the host driver's 2 s screenshot delay for the OpenGL ES texture-layer test", flush=True)
        return self.temporary_patch(fixture, original, patched, "instrumentation-capture.patch")

    def restore_debug_engine(self):
        from android import Android, app_artifact_name
        runner = Android(self.root)
        name = app_artifact_name(runner.app_recipe("debug"))
        if name == self.installed_engine:
            runner.validate_app(["debug"])
            print(f"Reusing installed engine {name}", flush=True)
            return name

        archive = self.engine_artifacts / f"{name}.tar.gz"
        if not archive.is_file():
            raise ValueError(f"Missing matching debug engine archive: {archive}")
        out = runner.src / "out"
        out.mkdir(parents=True, exist_ok=True)
        current = out / "ci"
        if current.exists() and self.installed_engine is None:
            raise ValueError(f"Unexpected pre-existing golden engine output: {current}")
        # Install a fresh pair together. Overlaying a second tarball could leave
        # files from the baseline in a target that no longer produces them.
        with tempfile.TemporaryDirectory(dir=out) as staging:
            staging = Path(staging)
            self.run(["tar", "-xzf", archive, "-C", staging])
            previous = staging / "previous"
            if self.installed_engine:
                current.rename(previous)
            try:
                (staging / "out/ci").rename(current)
                runner.validate_app(["debug"])
            except BaseException:
                if current.exists():
                    current.rename(staging / "rejected")
                if previous.exists():
                    previous.rename(current)
                raise
        self.installed_engine = name
        print(f"Restored verified engine {name}", flush=True)
        return name

    def checkout(self, revision):
        # Only operate in the dedicated checkout created by setup-flutter-tests.
        workspace = os.environ.get("GITHUB_WORKSPACE")
        if not workspace or self.root != Path(workspace).resolve() / "flutter":
            raise ValueError("Golden checkout must be the dedicated workspace/flutter clone")
        self.android_command("restore-flutter-wrapper")
        self.run(["git", "checkout", "--force", "--detach", revision])
        actual = subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True).strip()
        if actual != revision:
            raise ValueError(f"Expected golden source revision {revision}, found {actual}")
        previous = self.installed_engine
        artifact = self.restore_debug_engine()
        if previous and previous != artifact:
            self.run([self.root / "bin/flutter", "clean"], cwd=self.project)
        self.run([self.root / "bin/flutter", "pub", "get"])
        self.run([self.root / "bin/dart", "pub", "get"], cwd=self.root / "dev/bots")
        self.android_command("install-flutter-wrapper", "--modes", "debug")
        return artifact

    def baseline_images(self):
        env = {**os.environ, "UPDATE_GOLDENS": "1", "SHARD": self.suite,
               "FLUTTER_GOLDEN_DRIVER_DIR": str(self.project / "test_driver")}
        env.pop("SWARMING_TASK_ID", None)
        env.pop("LUCI_CONTEXT", None)
        if not self.hardware:
            self.run([self.root / "bin/cache/dart-sdk/bin/dart", "dev/bots/test.dart"],
                     env=env, log="baseline.log")
            return
        # The official hardware shard deletes PNGs in finally. Generate with
        # its driver directly so we can archive the baseline before cleanup.
        self.run([self.root / "bin/flutter", "create", "--platform=android",
                  "--no-overwrite", "."], cwd=self.project, log="baseline.log")
        manifest = self.project / "android/app/src/main/AndroidManifest.xml"
        original = manifest.read_text()
        backend = "opengles" if "opengles" in self.suite else "vulkan"
        patched, count = re.subn(
            r'(<meta-data android:name="io.flutter.embedding.android.ImpellerBackend" android:value=")[^"]+(" />)',
            lambda match: match[1] + backend + match[2], original,
        )
        if count != 1:
            raise ValueError("Hardware smoke backend metadata contract changed")
        manifest.write_text(patched)
        try:
            self.run([self.root / "bin/flutter", "drive", "--driver=test_driver/driver_test.dart",
                      "--target=integration_test/integration_test_wrapper.dart", "--no-dds",
                      "--no-enable-dart-profiling"], cwd=self.project, env=env, log="baseline.log")
        finally:
            manifest.write_text(original)

    def execute(self):
        from android import monitor_android
        with ExitStack() as contexts, monitor_android(self.outputs):
            return self._execute(contexts)

    def _execute(self, contexts):
        from official_avd import session
        captured = self.outputs / "baseline-images"
        statuses = {}
        metadata = {"suite": self.suite, "target_sha": self.source, "baseline_sha": self.baseline,
                    "engine_artifacts": {},
                    "golden_policy": "same emulator; update enabled only on official baseline"}
        try:
            metadata["engine_artifacts"]["baseline"] = self.checkout(self.baseline)
            contexts.enter_context(session(self.outputs / "avd"))
            with self.local_comparator():
                self.baseline_images()
            directory = self.project / "test_driver"
            inventory = golden_inventory(directory)
            if not inventory:
                raise ValueError("Baseline run produced no reference screenshots")
            for filename in inventory:
                destination = captured / filename
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(directory / filename, destination)
            metadata["baseline_images"] = inventory
            metadata["engine_artifacts"]["target"] = self.checkout(self.source)
            directory = self.project / "test_driver"
            # Reintroduce only references built from the trusted baseline.
            for filename in inventory:
                destination = directory / filename
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(captured / filename, destination)
            env = os.environ.copy()
            for key in ("UPDATE_GOLDENS", "SWARMING_TASK_ID", "LUCI_CONTEXT"):
                env.pop(key, None)
            env["SHARD"] = self.suite
            actuals = self.outputs / "actual-images"
            env["FLUTTER_GOLDEN_ACTUALS_DIR"] = str(actuals)
            env["FLUTTER_GOLDEN_DRIVER_DIR"] = str(directory)
            if "instrumented" in self.suite:
                # Direct Gradle calls must also select the source Engine.
                maven = Path(os.environ.get("RUNNER_TEMP", str(self.outputs))) / ("golden-maven-" + self.suite)
                env.update(maven_repository(self.root, maven))
            with self.local_comparator(capture=True), self.instrumented_texture_capture():
                statuses["compare"] = self.run(
                    [self.root / "bin/cache/dart-sdk/bin/dart", "dev/bots/test.dart"],
                    env=env, log="target.log", check=False,
                )
            metadata["actual_image_count"] = len(list(actuals.glob("*.png")))
            if not statuses["compare"] and not metadata["actual_image_count"]:
                raise ValueError("Target shard reported success without comparing screenshots")
            # Engine tests do not clean PNGs. Ensure comparison did not update
            # any baseline image. Hardware shard removes files by design.
            if not self.hardware:
                current = golden_inventory(directory)
                if any(current.get(name) != digest for name, digest in inventory.items()):
                    raise ValueError("Target run modified the trusted golden references")
            return statuses["compare"]
        finally:
            metadata["statuses"] = statuses
            (self.outputs / "manifest.json").write_text(json.dumps(metadata, indent=2) + "\n")
            self.android_command("restore-flutter-wrapper")
            for pattern in ("**/failures/**/*.png", "**/results/**/*.png", "**/reports/androidTests/**/*"):
                for path in self.project.glob(pattern):
                    if path.is_file() and path.stat().st_size < 20_000_000:
                        destination = self.outputs / "artifacts" / path.relative_to(self.project)
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(path, destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--suite", choices=SUITES)
    selection.add_argument("--plan", action="store_true")
    parser.add_argument("--flutter-root", type=Path, default=Path(os.environ.get("FLUTTER_ROOT", "flutter")))
    parser.add_argument("--engine-artifacts", type=Path, default=Path("engine-artifacts"))
    parser.add_argument("--outputs", type=Path, default=Path(os.environ.get("FLUTTER_TEST_OUTPUTS_DIR", "test-results")) / "golden")
    args = parser.parse_args()
    if args.plan:
        excluded = []
        matrix = source_matrix(args.flutter_root, unavailable=excluded)
        available = {entry["suite"] for entry in matrix["include"]}
        unavailable = sorted(set(SUITES) - available)
        args.outputs.mkdir(parents=True, exist_ok=True)
        (args.outputs / "plan.json").write_text(json.dumps({
            "matrix": matrix, "unavailable_in_ref": unavailable, "excluded": excluded,
        }, indent=2) + "\n")
        if unavailable:
            message = "Android golden suites not scheduled for this Flutter revision: " + ", ".join(unavailable)
            message += "\n" + "\n".join(f"{item['target']}: {item['reason']}" for item in excluded)
            print(message, file=sys.stderr)
            if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
                with Path(summary).open("a") as output:
                    output.write("\n" + message + "\n")
        print("matrix=" + json.dumps(matrix, separators=(",", ":")))
        print("has-tests=" + str(bool(matrix["include"])).lower())
        return 0
    scheduled = source_matrix(args.flutter_root)
    if args.suite not in {entry["suite"] for entry in scheduled["include"]}:
        raise ValueError(f"Android golden suite is not scheduled by the official target CI: {args.suite}")
    return Golden(args.flutter_root, args.outputs, args.suite, args.engine_artifacts).execute()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        print(f"::error::{error}", file=sys.stderr)
        sys.exit(1)
