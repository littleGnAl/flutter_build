#!/usr/bin/env python3
"""Run Android suites from the selected Flutter checkout, without LUCI services."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time


BUILD_TASKS = (
    "build_aar_module_test", "engine_dependency_proxy_test",
    "gradle_desugar_classes_test", "gradle_java8_compile_test",
    "gradle_plugin_bundle_test", "gradle_plugin_fat_apk_test",
    "gradle_plugin_light_apk_test", "module_custom_host_app_name_test",
    "module_host_with_custom_build_test", "build_android_host_app_with_module_aar",
    "android_java17_build_android_host_app_with_module_aar",
    "build_android_host_app_with_module_source", "plugin_dependencies_test",
    "plugin_test_android_variants", "plugin_test_android_standard",
    "android_release_builds_exclude_dev_dependencies_test",
    "android_java11_dependency_smoke_tests", "android_java17_dependency_smoke_tests",
    "plugin_test",  # Before the Android standard / variants tasks were split.
)

# All non-golden DeviceLab tasks assigned to a Linux_android_emu platform in
# the researched upstream configuration. Unknown additions fail planning.
EMULATOR_MODES = {
    "android_views": ["debug"],
    "android_display_cutout": ["debug"],
    "android_defines_test": ["debug"],
    "external_textures_integration_test": ["debug"],
    "native_assets_android": ["debug", "profile", "release"],
    "android_engine_flags_debug_test": ["debug"],
    "android_engine_flags_release_test": ["release"],
    "android_intent_security_test": ["release"],
    "android_intent_parsing_test": ["debug", "profile", "release"],
}

def dependencies(value):
    return json.loads(value) if isinstance(value, str) else (value or [])


def dependency(properties, name):
    return next((d["version"] for d in dependencies(properties.get("dependencies"))
                 if d["dependency"] == name), None)


def avd_configuration(version):
    match = re.fullmatch(r"android_(\d+)_(google_apis(?:_ps16k)?)_x64\.textpb", version or "")
    if not match:
        raise ValueError(f"Unsupported upstream AVD configuration: {version!r}")
    # Android 17's stable SDK/platform and system image use 37.0, although the
    # upstream AVD proto and ro.build.version.sdk call it API 37.
    sdk_version = "37.0" if match[1] == "37" else match[1]
    return {"api": sdk_version, "target": match[2], "arch": "x86_64"}


def avd_dependencies(properties, platform_properties):
    config = (dependency(properties, "android_virtual_device")
              or dependency(platform_properties, "android_virtual_device"))
    version = (dependency(properties, "avd_cipd_version")
               or dependency(platform_properties, "avd_cipd_version"))
    if not version:
        raise ValueError("Official AVD dependency has no avd_cipd_version pin")
    return {**avd_configuration(config), "avd_config": config, "avd_cipd_version": version}


def local_gn(arguments):
    """Keep source flags except remote execution; never use a Google RBE server."""
    result = [arg for arg in arguments if not re.match(r"--(?:no-)?(?:rbe|goma)(?:=|$)", arg)]
    if "--no-lto" not in result:
        result.append("--no-lto")
    return result


def app_artifact_name(recipe):
    digest = hashlib.sha256(json.dumps(recipe, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return f"android-app-engine-{recipe['sha']}-{recipe['host']}-{recipe['abi']}-{recipe['mode']}-{digest}"


def app_engine_plan(runner, source, baseline, emulators):
    pairs = [(source, mode) for mode in ("debug", "profile", "release")] if emulators else []
    if baseline:
        pairs.extend([(source, "debug"), (baseline, "debug")])
    rows = []
    for sha, mode in dict.fromkeys(pairs):
        recipe = runner.app_recipe(mode, revision=sha)
        rows.append({"sha": sha, "mode": mode, "artifact": app_artifact_name(recipe)})
    debug = [row for row in rows if row["mode"] == "debug"]
    names = {row["sha"]: row["artifact"] for row in debug}
    return {"debug": {"include": debug}, "aot": {"include": [r for r in rows if r["mode"] != "debug"]},
            "target-debug": names.get(source, ""), "baseline-debug": names.get(baseline, ""),
            "baseline": baseline}


def android_ndk(root, revision=None):
    candidates = (
        "packages/flutter_tools/gradle/src/main/kotlin/FlutterExtension.kt",
        "packages/flutter_tools/gradle/src/main/groovy/flutter.groovy",
        "packages/flutter_tools/gradle/flutter.gradle",
    )
    for relative in candidates:
        if revision:
            blob = subprocess.run(["git", "show", f"{revision}:{relative}"], cwd=root,
                                  capture_output=True, text=True)
            if blob.returncode:
                continue
            contents = blob.stdout
        else:
            source = root / relative
            if not source.is_file():
                continue
            contents = source.read_text()
        match = re.search(r'\bndkVersion\b(?:\s*:\s*String)?\s*=\s*[\'"](\d+\.\d+\.\d+)[\'"]', contents)
        if match:
            return match[1], relative
    raise ValueError("Cannot determine the target ref's Android NDK version from its Flutter extension")


def complete_ndk(directory, version):
    metadata = directory / "source.properties"
    if not metadata.is_file() or not (directory / "ndk-build").is_file():
        return False
    properties = dict(re.findall(r"(?m)^(Pkg\.(?:BaseRevision|Revision))[ \t]*=[ \t]*(\S+)[ \t]*$",
                                 metadata.read_text(errors="replace")))
    revision = properties.get("Pkg.Revision", "")
    # sdkmanager also uses numerical package IDs for preview NDKs such as r28-beta2.
    if revision != version and not (properties.get("Pkg.BaseRevision") == version
                                    and revision.startswith(version + "-")):
        return False
    return any((toolchain / "bin/clang").is_file() and (toolchain / "sysroot/usr/include").is_dir()
               for toolchain in (directory / "toolchains/llvm/prebuilt").glob("*"))


def task_is_noop(source):
    """Recognize the upstream placeholder without excluding future real tests."""
    source = re.sub(r"/\*.*?\*/|//[^\n]*", "", source, flags=re.S)
    main = re.search(r"\b(?:Future<void>|void)\s+main\s*\([^)]*\)\s*(?:async\s*)?\{(.*)\}\s*$",
                     source, re.S)
    if not main:
        return False
    body = re.sub(r"\s+", "", main[1])
    return body in {"", "awaittask(()async{returnTaskResult.success(null);});"}


@contextmanager
def flutter_plugin_repositories(root, outputs, dry_run=False):
    """Let Flutter's included build fetch plugin dependencies from Maven Central."""
    settings = root / "packages/flutter_tools/gradle/settings.gradle.kts"
    if dry_run or not settings.is_file():
        yield
        return
    original = settings.read_bytes()
    source = original.decode("utf-8")
    # Only adapt refs using the implicit Plugin Portal default. Preserve any
    # explicit plugin repository policy supplied by the selected Flutter ref.
    if re.search(r"(?m)^\s*pluginManagement\s*\{", source):
        yield
        return
    prefix = """pluginManagement {
    repositories {
        mavenCentral()
        gradlePluginPortal()
    }
}

"""
    patched = prefix.encode("utf-8") + original
    relative = settings.relative_to(root).as_posix()
    outputs.mkdir(parents=True, exist_ok=True)
    (outputs / "flutter-gradle-settings.patch").write_text("".join(difflib.unified_diff(
        source.splitlines(keepends=True), (prefix + source).splitlines(keepends=True),
        fromfile="a/" + relative, tofile="b/" + relative,
    )))
    try:
        settings.write_bytes(patched)
        yield
    finally:
        settings.write_bytes(original)


def runner_resources():
    snapshot = {"timestamp": datetime.now(timezone.utc).isoformat(), "memory_kb": {},
                "processes": []}
    proc = Path("/proc")
    try:
        for line in (proc / "meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            if key in {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}:
                snapshot["memory_kb"][key] = int(value.split()[0])
    except OSError:
        pass
    for status in proc.glob("[0-9]*/status"):
        try:
            fields = dict(line.split(":", 1) for line in status.read_text().splitlines())
            snapshot["processes"].append({"pid": int(status.parent.name),
                                          "name": fields["Name"].strip(),
                                          "rss_kb": int(fields.get("VmRSS", "0 kB").split()[0])})
        except (OSError, ValueError, KeyError):
            continue
    snapshot["processes"] = sorted(snapshot["processes"], key=lambda p: p["rss_kb"], reverse=True)[:12]
    return snapshot


@contextmanager
def monitor_android(outputs, *, enabled=True, capture_logcat=True, interval=30):
    """Retain pre-disconnect logcat and host memory without changing test results."""
    if not enabled:
        yield
        return
    outputs.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()

    def sample():
        try:
            line = json.dumps(runner_resources())
            with (outputs / "runner-resources.jsonl").open("a") as log:
                log.write(line + "\n")
            print("[Android resources] " + line, flush=True)
        except OSError as error:
            print(f"Could not collect Android resource diagnostics: {error}", flush=True)

    def sample_periodically():
        while not stop.wait(interval):
            sample()

    sample()
    worker = threading.Thread(target=sample_periodically, daemon=True)
    worker.start()
    process = None
    logcat = None
    try:
        adb = shutil.which("adb") if capture_logcat else None
        if adb:
            logcat = (outputs / "logcat-live.log").open("a")
            try:
                process = subprocess.Popen([adb, "logcat", "-v", "threadtime"],
                                           stdout=logcat, stderr=subprocess.STDOUT)
            except OSError as error:
                logcat.write(f"Could not start live logcat: {error}\n")
        yield
    finally:
        stop.set()
        worker.join(timeout=5)
        if process is not None:
            try:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired) as error:
                print(f"Could not stop live logcat: {error}", flush=True)
        if logcat is not None:
            logcat.close()


def source_plan(root, policy=None):
    import yaml
    if policy is None:
        from official_ci import Policy
        policy = Policy.load(root)

    ci = yaml.safe_load((root / ".ci.yaml").read_text())
    platforms = ci["platform_properties"]
    targets = policy.targets(ci)
    ndk, ndk_source = android_ndk(root)
    builds = []
    unavailable = []

    def task_source(task):
        path = root / f"dev/devicelab/bin/tasks/{task}.dart"
        if not path.is_file():
            raise ValueError(f"Configured Android CI task has no source file: {task}")
        return path.read_text()

    def absent_reason(task, prefix):
        candidates = [target for target in ci["targets"]
                      if target["name"].startswith(prefix)
                      and target.get("properties", {}).get("task_name") == task]
        reasons = [policy.rejection(target, ci) for target in candidates]
        return "; ".join(sorted({reason for reason in reasons if reason})) or "not configured by this ref's CI"

    def jdk(target, platform):
        version = (dependency(target.get("properties", {}), "open_jdk")
                   or dependency(platforms.get(platform, {}).get("properties", {}), "open_jdk"))
        if not version or not version.startswith("version:"):
            raise ValueError(f"No supported JDK dependency for {target['name']}")
        return version.removeprefix("version:")

    for task in BUILD_TASKS:
        target = next((t for t in targets if t["name"].startswith("Linux ")
                       and t.get("properties", {}).get("task_name") == task), None)
        if target is None:
            unavailable.append({"task": task, "suite": "build",
                                "reason": absent_reason(task, "Linux ")})
            continue
        if task_is_noop(task_source(task)):
            unavailable.append({"task": task, "suite": "build",
                                "reason": "official task is a no-op placeholder"})
            continue
        builds.append({"task": task, "jdk": jdk(target, "linux")})
    # Detect newly configured Android host checks rather than quietly omitting
    # them. Benchmarks are owned by dedicated performance infrastructure.
    excluded_host = {"analyzer_benchmark", "technical_debt__cost"}
    for target in targets:
        task = target.get("properties", {}).get("task_name")
        if (target["name"].startswith("Linux ") and task and task not in BUILD_TASKS
                and target.get("recipe") == "devicelab/devicelab_drone"
                and dependency(target["properties"], "android_sdk")):
            if task in excluded_host or task.startswith("web_benchmarks_"):
                continue
            raise ValueError(f"New Android host task needs an explicit coverage decision: {task}")
    emulator = []
    for target in targets:
        platform = target["name"].split(" ", 1)[0].lower()
        if not platform.startswith("linux_android_emu"):
            continue
        task = target.get("properties", {}).get("task_name")
        if not task:  # The golden shards have a separate workflow.
            continue
        if task not in EMULATOR_MODES:
            raise ValueError(f"New Android emulator task needs an explicit mode/coverage decision: {task}")
        if task_is_noop(task_source(task)):
            unavailable.append({"task": task, "suite": "emulator",
                                "reason": "official task is a no-op placeholder"})
            continue
        avd = avd_dependencies(target.get("properties", {}), platforms[platform]["properties"])
        emulator.append({"task": task, "id": f"{task}-{platform}",
                         "modes": ",".join(EMULATOR_MODES[task]), "ndk": ndk,
                         "jdk": jdk(target, platform), **avd})
    configured_emulator = {item["task"] for item in emulator}
    unavailable.extend({"task": task, "suite": "emulator",
                        "reason": absent_reason(task, "Linux_android_emu")}
                       for task in EMULATOR_MODES if task not in configured_emulator
                       and not any(item["task"] == task and item["suite"] == "emulator" for item in unavailable))
    embedding = []
    for suite, configuration in (("java", "linux_unopt"), ("native", "linux_android_emulator")):
        if policy.engine_enabled(root, configuration):
            embedding.append({"suite": suite})
        else:
            unavailable.append({"task": suite, "suite": "embedding",
                                "reason": "engine builder is not scheduled by the official CI policy"})
    return {"build": {"include": builds}, "emulator": {"include": emulator},
            "embedding": {"include": embedding},
            "coverage": {"unavailable": unavailable, "ndk": ndk, "ndk_source": ndk_source,
                         "selected_builds": builds, "selected_emulator": emulator,
                         "selected_embedding": embedding}}


def write_plan_coverage(root, plan):
    outputs = Path(os.environ.get("FLUTTER_TEST_OUTPUTS_DIR", "test-results"))
    outputs.mkdir(parents=True, exist_ok=True)
    report = {"resolved_sha": os.environ.get("FLUTTER_RESOLVED_SHA"), **plan["coverage"]}
    (outputs / "android-coverage.json").write_text(json.dumps(report, indent=2) + "\n")
    lines = ["### Android coverage for the selected Flutter ref", "",
             f"Selected: {len(plan['build']['include'])} build checks and "
             f"{len(plan['emulator']['include'])} emulator configurations and "
             f"{len(plan['embedding']['include'])} embedding suites.", "",
             "The following reviewed features are unavailable in this ref's CI:", ""]
    lines += [f"- `{item['task']}` ({item['suite']}): {item['reason']}"
              for item in report["unavailable"]]
    text = "\n".join(lines) + "\n"
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            summary.write(text)
    print(text, file=sys.stderr)


class Android:
    def __init__(self, root, dry_run=False):
        self.root = root.resolve()
        self.src = self.root / "engine/src"
        self.outputs = Path(os.environ.get("FLUTTER_TEST_OUTPUTS_DIR", "test-results")).resolve()
        self.dry_run = dry_run

    def run(self, command, cwd=None, env=None):
        command = [str(c) for c in command]
        print(f"+ ({cwd or self.root}) {shlex.join(command)}", flush=True)
        if not self.dry_run:
            self.outputs.mkdir(parents=True, exist_ok=True)
            with (self.outputs / "android-commands.log").open("a") as log:
                log.write(f"{cwd or self.root}: {shlex.join(command)}\n")
            with (self.outputs / "android-run.log").open("a") as log:
                with subprocess.Popen(command, cwd=cwd or self.root, env=env,
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      text=True, errors="replace") as process:
                    assert process.stdout is not None
                    for line in process.stdout:
                        print(line, end="", flush=True)
                        log.write(line)
                        log.flush()
                    code = process.wait()
                if code:
                    raise subprocess.CalledProcessError(code, command)

    def config(self, filename, name, revision=None):
        path = self.src / "flutter/ci/builders" / filename
        contents = (subprocess.check_output(["git", "show", f"{revision}:{path.relative_to(self.root)}"],
                                            cwd=self.root, text=True) if revision else path.read_text())
        config = json.loads(contents)
        return next(b for b in config["builds"] if b["name"] == name)

    @staticmethod
    def build_spec(config, targets=None):
        return {"variant": config["name"], "gn": local_gn(config["gn"]),
                "targets": config["ninja"]["targets"] if targets is None else targets}

    def run_build(self, spec):
        self.run(["./flutter/tools/gn", *spec["gn"]], self.src)
        self.run(["ninja", "-j2", "-C", f"out/{spec['variant']}", *spec["targets"]], self.src)

    def build(self, filename, name, targets=None):
        self.run_build(self.build_spec(self.config(filename, name), targets))

    def app_builds(self, mode, revision=None):
        filename = "linux_android_debug_engine.json" if mode == "debug" else "linux_android_aot_engine.json"
        target = self.config(filename, f"ci/android_{mode}_x64", revision)
        # Use the official mode's GN setup; build local tooling, not the host UT suite.
        host_config = self.config("linux_host_engine_test.json", f"ci/host_{mode}_test", revision)
        sdk_targets = [t for t in host_config["ninja"]["targets"]
                       if t in ("flutter/build/dart:dart_sdk", "flutter/build/dart:copy_dart_sdk")]
        if not sdk_targets:
            raise ValueError("The selected ref's host builder has no reviewed Dart SDK target")
        host_targets = [*sdk_targets, "flutter/flutter_frontend_server:frontend_server",
                        "flutter/shell/testing", "flutter/tools/font_subset",
                        "flutter/impeller/compiler:impellerc",
                        "flutter/impeller/tessellator:tessellator_shared", "sky_engine"]
        const_finder = self.src / "flutter/tools/const_finder/BUILD.gn"
        has_const_finder = (subprocess.check_output(
            ["git", "ls-tree", "--name-only", revision, "--", str(const_finder.relative_to(self.root))],
            cwd=self.root, text=True).strip() if revision else const_finder.is_file())
        if has_const_finder:
            host_targets.append("flutter/tools/const_finder")
        return [self.build_spec(target), self.build_spec(host_config, host_targets)]

    def app_recipe(self, mode, revision=None):
        sha = revision or subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.root, text=True).strip()
        return {"sha": sha, "host": "linux-x64", "abi": "x86_64", "mode": mode,
                "builds": self.app_builds(mode, revision)}

    def build_app(self, mode, expected_artifact=None):
        if self.dry_run:
            for spec in self.app_builds(mode):
                self.run_build(spec)
            return
        if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
            raise ValueError("The Android x64 app engine builder requires a Linux x86_64 host")
        recipe = self.app_recipe(mode)
        artifact = app_artifact_name(recipe)
        if expected_artifact and expected_artifact != artifact:
            raise ValueError(f"Planned {expected_artifact}, but the checkout would build {artifact}")
        print(f"Building {artifact}", flush=True)
        for spec in recipe["builds"]:
            self.run_build(spec)
            manifest = self.src / "out" / spec["variant"] / "flutter-ci-build.json"
            manifest.write_text(json.dumps({**recipe, "variant": spec["variant"]}, indent=2) + "\n")
        self.engine_aliases([mode])

    def native_avd(self):
        config = self.config("linux_android_emulator.json", "ci/android_emulator_debug_x64")
        test = next(t for t in config["tests"] if "android_virtual_device" in t.get("contexts", []))
        return avd_dependencies({"dependencies": test["test_dependencies"]}, config)

    def prepare_ndk(self, version):
        import fcntl
        if not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise ValueError(f"Invalid Android NDK revision: {version!r}")
        sdk = Path(os.environ["ANDROID_HOME"]).resolve()
        manager = sdk / "cmdline-tools/latest/bin/sdkmanager"
        target = sdk / "ndk" / version
        if self.dry_run:
            self.run([manager, f"--sdk_root={sdk}", f"ndk;{version}"])
            return
        if complete_ndk(target, version):
            print(f"Using installed Android NDK {version} at {target}", flush=True)
            return
        target.parent.mkdir(exist_ok=True)
        with (target.parent / f".flutter-ci-{version}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if complete_ndk(target, version):
                print(f"Using installed Android NDK {version} at {target}", flush=True)
                return
            # sdkmanager can leave an apparently installed package after an EOF.
            # A fresh SDK root for each attempt keeps incomplete downloads away from Gradle.
            delays = (0, 5, 20)
            for attempt, delay in enumerate(delays, start=1):
                if delay:
                    time.sleep(delay)
                print(f"Preparing Android NDK {version}, attempt {attempt}/{len(delays)}", flush=True)
                with tempfile.TemporaryDirectory(prefix=".flutter-ci-ndk-", dir=target.parent) as temporary:
                    staging = Path(temporary)
                    if (sdk / "licenses").is_dir():
                        shutil.copytree(sdk / "licenses", staging / "licenses")
                    prepared = staging / "ndk" / version
                    try:
                        self.run([manager, f"--sdk_root={staging}", f"ndk;{version}"],
                                 env={**os.environ, "ANDROID_HOME": str(staging), "ANDROID_SDK_ROOT": str(staging)})
                        if not complete_ndk(prepared, version):
                            raise ValueError(f"sdkmanager produced an incomplete NDK {version}")
                    except (subprocess.CalledProcessError, ValueError) as error:
                        if attempt == len(delays):
                            raise
                        print(f"NDK installation will retry: {error}", flush=True)
                        continue
                    previous = staging / "previous"
                    if target.exists() or target.is_symlink():
                        target.rename(previous)
                    try:
                        prepared.rename(target)
                    except OSError:
                        if previous.exists() or previous.is_symlink():
                            previous.rename(target)
                        raise
                    print(f"Installed verified Android NDK {version} at {target}", flush=True)
                    return

    def prepare_gradle_dependencies(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as directory:
            plugin = Path(directory) / "gradle_seed"
            self.run([self.root / "bin/flutter", "create", "--template=plugin", "--platforms=android", plugin])
            # The generated app declares the Android and Kotlin plugins and
            # includes Flutter's own Gradle build, which also resolves `kotlin-dsl`.
            build = plugin / "example/android"
            command = [build / "gradlew", "--no-daemon", "--refresh-dependencies", "--console=plain",
                       "--info", "--stacktrace", ":app:checkDebugAarMetadata", ":app:checkReleaseAarMetadata"]
            with flutter_plugin_repositories(self.root, self.outputs, self.dry_run):
                for delay in (15, 45):
                    try:
                        self.run(command, build)
                        return
                    except subprocess.CalledProcessError:
                        print(f"Retrying Gradle dependency resolution in {delay}s", flush=True)
                        time.sleep(delay)
                self.run(command, build)

    def java(self, build=True):
        name = "ci/android_debug_unopt"
        if build:
            self.build("linux_unopt.json", name, ["flutter/shell/platform/android:android_jar"])
        gradle = self.root / "engine/src/flutter/shell/platform/android/test_runner/build.gradle"
        original = gradle.read_text()
        patched = original.replace('jvmArgs "-Xmx8g"', 'jvmArgs "-Xmx2g"').replace(
            'maxHeapSize "8g"', 'maxHeapSize "2g"').replace(
            "maxParallelForks availableProcessors", "maxParallelForks 1")
        if patched == original:
            raise ValueError("Upstream Java memory settings changed; update explicit runner limits")
        env = dict(os.environ)
        # run_java_tests selects the ref's vendored ANDROID_HOME and JAVA_HOME.
        # The runner's deprecated SDK_ROOT would conflict with that SDK in AGP.
        env.pop("ANDROID_SDK_ROOT", None)
        # Robolectric downloads its SDK jars inside the test JVM, independently of Gradle repositories.
        repo_option = "-Drobolectric.dependency.repo.url=https://maven-central.storage-download.googleapis.com/maven2"
        env["JAVA_TOOL_OPTIONS"] = f"{repo_option} {env.get('JAVA_TOOL_OPTIONS', '')}".rstrip()
        with ExitStack() as cleanup:
            if not self.dry_run:
                self.outputs.mkdir(parents=True, exist_ok=True)
                (self.outputs / "java-build.gradle.original").write_text(original)
                (self.outputs / "java-build.gradle.runner").write_text(patched)
                cleanup.callback(gradle.write_text, original)
                gradle.write_text(patched)
                # run_java_tests passes this private --gradle-user-home, so it
                # does not load the mirror from the workflow's GRADLE_USER_HOME.
                init_dir = self.src / "out" / name / "robolectric_tests/.gradle/init.d"
                init_dir.mkdir(parents=True, exist_ok=True)
                policy = (Path(__file__).resolve().parents[2]
                          / ".github/actions/setup-flutter-tests/android-repositories.gradle")
                with tempfile.NamedTemporaryFile(dir=init_dir, prefix="flutter-ci-",
                                                 suffix=".init.gradle", delete=False) as script:
                    cleanup.callback(Path(script.name).unlink, missing_ok=True)
                    script.write(policy.read_bytes())
            self.run([sys.executable, "flutter/testing/run_tests.py", "--type", "java",
                      "--android-variant", name], self.src, env)

    def task(self, name, modes):
        if name not in BUILD_TASKS and name not in EMULATOR_MODES:
            raise ValueError(f"Unreviewed DeviceLab task: {name}")
        dart = self.root / "bin/cache/dart-sdk/bin/dart"
        lab = self.root / "dev/devicelab"
        self.run([dart, "pub", "get"], lab)
        if modes:
            self.install_wrapper(modes)
        try:
            # run.dart carries actual TaskResult failures through its exit status.
            command = [dart, "bin/run.dart", "--task", name,
                       "--results-file", self.outputs / f"{name}.json"]
            if modes:
                command.append("--use-emulator")
            with monitor_android(self.outputs, enabled=not self.dry_run, capture_logcat=bool(modes)):
                with flutter_plugin_repositories(self.root, self.outputs, self.dry_run):
                    self.run(command, lab)
        finally:
            if modes:
                self.collect_adb()
                self.restore_wrapper()

    def collect_adb(self, log_name="logcat.txt", timeout=30):
        """Collect bounded, best-effort diagnostics without replacing test results."""
        if self.dry_run:
            return
        try:
            self.outputs.mkdir(parents=True, exist_ok=True)
            # The emulator action stops its device before workflow cleanup.
            # Preserve logs already captured while that device was still alive.
            with (self.outputs / log_name).open("a") as output:
                adb = shutil.which("adb")
                if not adb:
                    output.write("\nLogcat collection skipped: adb is unavailable.\n")
                    return
                output.write("\nCollecting adb logcat -d\n")
                output.flush()
                try:
                    result = subprocess.run([adb, "logcat", "-d"], stdout=output,
                                            stderr=subprocess.STDOUT, check=False, timeout=timeout)
                    if result.returncode:
                        output.write(f"\nLogcat collection exited with status {result.returncode}.\n")
                except subprocess.TimeoutExpired:
                    message = f"Logcat collection timed out after {timeout} seconds."
                    output.write("\n" + message + "\n")
                    print("::warning::" + message, flush=True)
        except OSError as error:
            print(f"::warning::Unable to collect logcat: {error}", flush=True)

    def install_wrapper(self, modes):
        binary = self.root / "bin/flutter"
        original = self.root / "bin/flutter.ci-original"
        if not self.dry_run:
            self.engine_aliases(modes)
            self.outputs.mkdir(parents=True, exist_ok=True)
            if not original.exists():
                shutil.copy2(binary, original)
            elif "FLUTTER_CI_ANDROID_WRAPPER" not in binary.read_text():
                # A new checkout may replace the wrapper between baseline and target.
                shutil.copy2(binary, original)
            config = {"root": str(self.root), "modes": modes, "outputs": str(self.outputs)}
            (self.root / "bin/flutter.ci-wrapper.json").write_text(json.dumps(config))
            script = Path(__file__).resolve()
            binary.write_text("#!/bin/sh\n# FLUTTER_CI_ANDROID_WRAPPER\nexec " +
                              shlex.quote(sys.executable) + " " + shlex.quote(str(script)) +
                              " --flutter-root " + shlex.quote(str(self.root)) +
                              " flutter-command -- \"$@\"\n")
            binary.chmod(0o755)
            (self.outputs / "flutter-wrapper.sh").write_text(binary.read_text())

    def engine_aliases(self, modes):
        # Flutter's Android Gradle plugin derives engine/src from the parent of
        # the output folder. Pass flat aliases so the extra CI directory cannot
        # turn that calculation into engine/src/out/out/<variant>.
        for mode in modes:
            for name in (f"android_{mode}_x64", f"host_{mode}_test"):
                target = self.src / "out/ci" / name
                alias = self.src / "out" / name
                if not target.is_dir():
                    raise ValueError(f"Source engine output is missing: {target}")
                if alias.is_symlink() and alias.resolve() == target.resolve():
                    continue
                if alias.exists() or alias.is_symlink():
                    raise ValueError(f"Refusing to replace existing engine output: {alias}")
                alias.symlink_to(Path("ci") / name, target_is_directory=True)

    def validate_app(self, modes):
        """Fail before launching a test if a transferred artifact is incomplete."""
        self.engine_aliases(modes)
        for mode in modes:
            target = self.src / f"out/android_{mode}_x64"
            host = self.src / f"out/host_{mode}_test"
            required = [target / "flutter.jar", target / "flutter_patched_sdk/platform_strong.dill",
                        host / "dart-sdk/bin/dart", host / "dart-sdk/bin/dartaotruntime",
                        host / "dart-sdk/bin/snapshots/frontend_server_aot.dart.snapshot",
                        host / "gen/dart-pkg/sky_engine/lib/ui/ui.dart",
                        host / "font-subset", host / "impellerc", host / "libtessellator.so"]
            if (self.src / "flutter/tools/const_finder/BUILD.gn").is_file():
                required.append(host / "gen/const_finder.dart.snapshot")
            for artifact in (f"flutter_embedding_{mode}", f"x86_64_{mode}"):
                required += [target / f"{artifact}.{ext}" for ext in ("jar", "pom", "maven-metadata.xml")]
            missing = [str(p) for p in required if not p.is_file()]
            if mode != "debug" and not any((target / p / "gen_snapshot").is_file()
                                            for p in (".", "clang_x64")):
                missing.append(str(target / "clang_x64/gen_snapshot"))
            if missing:
                raise ValueError("Incomplete source runtime artifact:\n" + "\n".join(missing))
            recipe = self.app_recipe(mode)
            for spec in recipe["builds"]:
                manifest = self.src / "out" / spec["variant"] / "flutter-ci-build.json"
                if json.loads(manifest.read_text()) != {**recipe, "variant": spec["variant"]}:
                    raise ValueError(f"Engine manifest does not match {app_artifact_name(recipe)}: {manifest}")

    def restore_wrapper(self):
        binary = self.root / "bin/flutter"
        original = self.root / "bin/flutter.ci-original"
        if not self.dry_run and original.exists():
            shutil.copy2(original, binary)
            original.unlink()
            (self.root / "bin/flutter.ci-wrapper.json").unlink(missing_ok=True)


def golden_driver_directory(project, arguments):
    # Match DriveCommand._getTestFile. Under `dart test`, Platform.script
    # points to a temporary kernel instead of the source driver.
    project = project.resolve()
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--driver", type=Path)
    parser.add_argument("-t", "--target", type=Path)
    options, remaining = parser.parse_known_args(arguments)
    if options.driver:
        return (project / options.driver).resolve().parent
    positional = (Path(arg) for arg in remaining if not arg.startswith("-") and arg.endswith(".dart"))
    target = options.target or next(positional, Path("lib/main.dart"))
    relative = (project / target).resolve().relative_to(project)
    return project / "test_driver" / Path(*relative.parts[1:]).parent


def flutter_arguments(args, root, modes):
    """Only select artifacts; preserve all test/app arguments and assertions."""
    command = next((a for a in args if not a.startswith("-")), "")
    if (command not in {"build", "run", "test", "drive", "install", "attach"}
            or "--config-only" in args or "--uninstall-only" in args):
        return args, None
    explicit = next((m for m in ("release", "profile", "debug") if f"--{m}" in args), None)
    mode = explicit or ("release" if command in {"build", "install"} else "debug")
    if mode not in modes:
        raise ValueError(f"Task requested {mode} but only {modes} local artifacts were provided")
    if any(a.startswith("--local-engine") for a in args):
        raise ValueError("Do not mix DeviceLab fixed local-engine flags with mode-selecting wrapper")
    target = f"android_{mode}_x64"
    host = f"host_{mode}_test"
    for variant in (target, host):
        directory = root / "engine/src/out" / variant
        if not directory.is_dir():
            raise ValueError(f"Required source-engine output missing: {variant}")
        manifest = json.loads((directory / "flutter-ci-build.json").read_text())
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
        if manifest["sha"] != sha:
            raise ValueError(f"Engine output {variant} belongs to {manifest['sha']}, checkout is {sha}")
    selected = [f"--local-engine-src-path={root / 'engine/src'}",
                f"--local-engine={target}", f"--local-engine-host={host}"]
    # Global artifact flags precede the command, including when run by Gradle.
    return [*selected, *args], mode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flutter-root", type=Path, default=Path(os.environ.get("FLUTTER_ROOT", "flutter")))
    parser.add_argument("--dry-run", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("plan")
    engine_plan = sub.add_parser("plan-app-engines")
    engine_plan.add_argument("--emulators", choices=("true", "false"), required=True)
    engine_plan.add_argument("--goldens", choices=("true", "false"), required=True)
    sub.add_parser("native-avd")
    ndk = sub.add_parser("prepare-ndk")
    ndk.add_argument("--baseline", default="")
    sub.add_parser("prepare-gradle-dependencies")
    sub.add_parser("java")
    sub.add_parser("build-native")
    sub.add_parser("native")
    build_app = sub.add_parser("build-app")
    build_app.add_argument("--mode", choices=["debug", "profile", "release"], required=True)
    build_app.add_argument("--expected-artifact")
    wrapper = sub.add_parser("install-flutter-wrapper")
    wrapper.add_argument("--modes", required=True)
    sub.add_parser("restore-flutter-wrapper")
    diagnostics = sub.add_parser("collect-adb")
    diagnostics.add_argument("--log-name", choices=("logcat.txt", "logcat.log"), default="logcat.txt")
    validate = sub.add_parser("validate-app")
    validate.add_argument("--modes", required=True)
    task = sub.add_parser("task")
    task.add_argument("--name", required=True)
    task.add_argument("--modes", default="")
    flutter = sub.add_parser("flutter-command")
    flutter.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    runner = Android(args.flutter_root, args.dry_run)
    if args.command == "plan":
        plan = source_plan(runner.root)
        write_plan_coverage(runner.root, plan)
        for key in ("build", "emulator", "embedding"):
            value = plan[key]
            line = (f"{key}={json.dumps(value, separators=(',', ':'))}\n"
                    f"has-{key}={str(bool(value['include'])).lower()}\n")
            if "GITHUB_OUTPUT" in os.environ:
                with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                    output.write(line)
            else:
                print(line, end="")
    elif args.command == "plan-app-engines":
        from prepare_checkout import git, official_baseline
        source = git(runner.root, "rev-parse", "HEAD")
        baseline = official_baseline(runner.root, source) if args.goldens == "true" else ""
        for key, value in app_engine_plan(runner, source, baseline, args.emulators == "true").items():
            print(f"{key}={json.dumps(value, separators=(',', ':')) if isinstance(value, dict) else value}")
    elif args.command == "native-avd":
        for key, value in runner.native_avd().items():
            print(f"{key}={value}")
            if "GITHUB_OUTPUT" in os.environ:
                with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                    output.write(f"{key}={value}\n")
    elif args.command == "prepare-ndk":
        versions = [android_ndk(runner.root)[0]]
        if args.baseline:
            if not re.fullmatch(r"[0-9a-f]{40}", args.baseline):
                raise ValueError(f"Invalid golden baseline: {args.baseline!r}")
            versions.append(android_ndk(runner.root, args.baseline)[0])
        for version in dict.fromkeys(versions):
            runner.prepare_ndk(version)
    elif args.command == "prepare-gradle-dependencies":
        runner.prepare_gradle_dependencies()
    elif args.command == "java":
        runner.java()
    elif args.command == "build-native":
        runner.build("linux_android_emulator.json", "ci/android_emulator_debug_x64")
    elif args.command == "native":
        try:
            runner.run(["adb", "shell", "df", "-k", "/data/local/tmp"], runner.src)
            runner.run([sys.executable, "flutter/testing/run_tests.py", "--type", "android",
                        "--android-variant", "ci/android_emulator_debug_x64"], runner.src)
        finally:
            runner.collect_adb()
    elif args.command == "build-app":
        runner.build_app(args.mode, args.expected_artifact)
    elif args.command == "install-flutter-wrapper":
        runner.install_wrapper(args.modes.split(","))
    elif args.command == "restore-flutter-wrapper":
        runner.restore_wrapper()
    elif args.command == "collect-adb":
        runner.collect_adb(args.log_name)
    elif args.command == "validate-app":
        runner.validate_app(args.modes.split(","))
    elif args.command == "task":
        runner.task(args.name, args.modes.split(",") if args.modes else [])
    elif args.command == "flutter-command":
        config = json.loads((runner.root / "bin/flutter.ci-wrapper.json").read_text())
        arguments = args.arguments[1:] if args.arguments[:1] == ["--"] else args.arguments
        selected, mode = flutter_arguments(arguments, runner.root, config["modes"])
        if arguments[:1] == ["drive"] and "FLUTTER_GOLDEN_DRIVER_DIR" in os.environ:
            os.environ["FLUTTER_GOLDEN_DRIVER_DIR"] = str(golden_driver_directory(Path.cwd(), arguments[1:]))
        with (Path(config["outputs"]) / "flutter-mode-selection.jsonl").open("a") as log:
            log.write(json.dumps({"mode": mode, "arguments": selected}) + "\n")
        original = runner.root / "bin/flutter.ci-original"
        os.execv(str(original), [str(original), *selected])


if __name__ == "__main__":
    try:
        main()
    except (ValueError, StopIteration, KeyError, subprocess.CalledProcessError) as error:
        print(f"Android CI failed: {error}", file=sys.stderr)
        sys.exit(error.returncode if isinstance(error, subprocess.CalledProcessError) else 1)
