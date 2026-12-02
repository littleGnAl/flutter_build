import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


sys.path.insert(0, str(Path(__file__).parents[1]))

SPEC = importlib.util.spec_from_file_location("ios_ci", Path(__file__).parents[1] / "ios.py")
ios = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ios)


def fixture_build(extension=False):
    variant = "ci/ios_debug_unopt_sim_arm64" + ("_extension_safe" if extension else "")
    return {
        "gn": ["--ios", "--simulator", "--unoptimized", "--simulator-cpu", "arm64",
               "--rbe", "--xcode-symlinks", "--runtime-mode", "debug",
               "--target-dir", variant] + (["--darwin-extension-safe"] if extension else []),
        "ninja": {"config": variant, "targets": ["flutter/testing/ios_scenario_app", "ios_test_flutter"]},
        "tests": [
            {"script": "flutter/testing/run_tests.py", "parameters": ["--variant", variant, "--type", "objc", "--ios-variant", variant]},
            {"script": "flutter/testing/ios_scenario_app/run_ios_tests.sh", "parameters": [variant]},
        ],
    }


def fixture_native_runners(root, *, legacy_embedding=False, legacy_shell=False):
    src = root / "engine/src"
    testing = src / "flutter/testing"
    scenario = testing / "ios_scenario_app"
    (scenario / "bin").mkdir(parents=True)
    # Legacy contracts copied from littleGnAl/flutter@225e8f4e687e34a0f5c21c3f56d90e934b5ced76.
    embedding = """def run_objc_tests(ios_variant='ios_debug_sim_unopt', test_filter=None):
  new_simulator_name = 'IosUnitTestsSimulator'
  create_simulator = [
      'xcrun '
      'simctl '
      'create '
      '%s com.apple.CoreSimulator.SimDeviceType.iPhone-11' % new_simulator_name
  ]
  run_cmd(create_simulator, shell=True)
""" if legacy_embedding else "parser.add_argument('--ios-runtime')\n"
    if legacy_shell:
        shell = (" " + chr(92) + "\n").join([
            '\"$DART\"',
            '  --disable-dart-dev',
            '  testing/ios_scenario_app/bin/run_ios_tests.dart',
            '  \"$@\"',
        ]) + "\n"
    else:
        shell = '\"$DART\" \"$SCRIPT_DIR/bin/run_ios_tests.dart\" \"$@\"\n'
    dart = "if (args.length > 1 || args.contains('-h')) {}\naddOption('os-runtime'); addOption('os-version');\n"
    (testing / "run_tests.py").write_text(embedding)
    (scenario / "run_ios_tests.sh").write_text(shell)
    (scenario / "bin/run_ios_tests.dart").write_text(dart)
    return embedding, shell, dart


def native_policy():
    policy = mock.Mock(branch="master")
    policy.engine_enabled.return_value = True
    return policy


def fixture_policy(root, branch="flutter-3.35-candidate.0", removed=()):
    targets = json.loads((root / ".ci.yaml").read_text())["targets"]
    return ios.Policy(branch=branch, root_targets={t["name"] for t in targets} - set(removed),
                      engine_targets={"Mac mac_unopt"}, source_sha="", official_sha="", default_sha="")


def fixture_335_tasks(root):
    directory = root / "dev/devicelab/bin/tasks"
    directory.mkdir(parents=True)
    missing = {"ios_universal_link_test", "uiscene_plugin_lifecycle_test_ios", "hello_world_impeller_ios_sdfs",
               "module_uiscene_test_ios"}
    simulator = ["native_assets_ios_simulator", "hot_mode_dev_cycle_ios_simulator"]
    tasks = [task for task in ios.SIMULATOR_TASKS if task not in missing]
    baseline = ["module_test_ios", "build_ios_framework_module_test", "plugin_test_ios"]
    targets = []
    for task in [*tasks, *baseline]:
        prefix = "Mac_x64" if task == "hot_mode_dev_cycle_ios_simulator" else "Mac_arm64"
        targets.append({"name": prefix + " " + task, "properties": {"task_name": task}})
        source = "testWithNewIOSSimulator('sim', callback);" if task in simulator else "await task(physicalDeviceTask());"
        (directory / (task + ".dart")).write_text(source)
    configuration = {
        "enabled_branches": ["master", "flutter-.*-candidate.*"],
        "platform_properties": {"mac_x64": {"properties": {"cpu": "x86"}},
                                "mac_arm64": {"properties": {"cpu": "arm64"}}},
        "targets": targets,
    }
    (root / ".ci.yaml").write_text(json.dumps(configuration))
    engine = root / "engine/src/flutter"
    (engine / "ci/builders").mkdir(parents=True)
    (engine / "ci/builders/mac_unopt.json").write_text(json.dumps({"builds": [fixture_build(), fixture_build(True)]}))
    (engine / ".ci.yaml").write_text(json.dumps({"enabled_branches": configuration["enabled_branches"],
        "targets": [{"name": "Mac mac_unopt", "properties": {"config_name": "mac_unopt"}}]}))
    return simulator, baseline


def fixture_module_uiscene_task(root):
    # Official target and simulator contract at flutter/flutter@bc9b0371.
    task = "module_uiscene_test_ios"
    path = root / ".ci.yaml"
    configuration = json.loads(path.read_text())
    configuration["targets"].append({
        "name": "Mac " + task,
        "recipe": "devicelab/devicelab_drone",
        "properties": {"task_name": task},
    })
    path.write_text(json.dumps(configuration))
    (root / "dev/devicelab/bin/tasks" / (task + ".dart")).write_text("""
await testWithNewIOSSimulator(
  'TestAdd2AppSim',
  deviceTypeId: 'com.apple.CoreSimulator.SimDeviceType.iPad-Pro-11-inch-3rd-generation',
  (String deviceId) async { await testNativeApp(deviceId); },
);
""")
    return task


class IOSCITests(unittest.TestCase):
    def test_normalize_result_zip_names_preserves_both_archives(self):
        with tempfile.TemporaryDirectory() as directory:
            results = Path(directory)
            (results / "failure-21:44.zip").write_bytes(b"captured")
            (results / "failure-21-44.zip").write_bytes(b"existing")
            (results / "unrelated:file.log").write_text("untouched")
            ios.normalize_result_zip_names(results)
            self.assertEqual((results / "failure-21-44.zip").read_bytes(), b"existing")
            self.assertEqual((results / "failure-21-44-2.zip").read_bytes(), b"captured")
            self.assertFalse((results / "failure-21:44.zip").exists())
            self.assertTrue((results / "unrelated:file.log").is_file())

    def test_association_diagnostics_run_before_teardown_and_are_idempotent(self):
        source = ("Future<void> removeIOSSimulator(String? deviceId) async {\n"
                  "  if (deviceId != null && deviceId != '') {\n"
                  "    shutdown(deviceId);\n  }\n}\n")
        result = ios.patch_simulator_association_diagnostics(source)
        self.assertIn("'simctl', 'spawn', deviceId", result)
        self.assertIn("'com.google.experimental0.dev', 'app'", result)
        self.assertLess(result.index("Process.run"), result.index("shutdown(deviceId)"))
        self.assertEqual(ios.patch_simulator_association_diagnostics(result), result)

    def test_warm_universal_link_waits_for_real_system_delivery(self):
        before = """class RunnerUITests: XCTestCase {
  func testWarmStartUniversalLink() throws {
    let app = XCUIApplication()
    app.launch()
    XCTAssertTrue(button.waitForExistence(timeout: 10))
    XCUIDevice.shared.press(.home)
    let url = URL(string: "https://flutter-dashboard.appspot.com/warm")!
    XCUIDevice.shared.system.open(url)
    XCTAssertTrue(button.waitForExistence(timeout: 10))
    button.tap()
  }
  func testWarmStartCustomScheme() throws {
    XCUIDevice.shared.system.open(url)
  }
}
"""
        after = ios.patch_warm_universal_link_delivery(before)
        readiness, warm = after.rsplit('    app.launch()\n', 1)
        self.assertIn('app.launch()\n    app.terminate()', readiness)
        self.assertIn('app.wait(for: .notRunning', readiness)
        self.assertIn('app.state == .notRunning, safari.state == .runningForeground', readiness)
        self.assertIn('ProcessInfo.processInfo.systemUptime < deadline', readiness)
        self.assertIn('systemUptime + 120', after)
        self.assertIn('app.terminate()\n        break', readiness)

        measured, custom_scheme = warm.split('  func testWarmStartCustomScheme', 1)
        self.assertEqual(measured.count('XCUIDevice.shared.system.open(url)'), 1)
        self.assertIn('app.wait(for: .runningBackground', measured)
        self.assertIn('app.wait(for: .runningForeground', measured)
        self.assertNotIn('app.activate()', after)
        self.assertTrue(measured.endswith('    XCTAssertTrue(button.waitForExistence(timeout: 10))\n    button.tap()\n  }\n'))
        self.assertEqual(before.split('  func testWarmStartCustomScheme')[1], custom_scheme)
        self.assertEqual(ios.patch_warm_universal_link_delivery(after), after)
        unrelated = before.replace('flutter-dashboard.appspot.com', 'example.org')
        self.assertEqual(ios.patch_warm_universal_link_delivery(unrelated), unrelated)

    def test_standalone_link_readiness_precedes_one_real_warm_request(self):
        before = """class RunnerUITests: XCTestCase {
  func testColdStartUniversalLink() throws {
    app.open(coldUniversalLink)
    XCTAssertTrue(coldUniversalRoute.exists)
  }
  func testColdStartCustomScheme() throws {
    app.open(coldCustomScheme)
    XCTAssertTrue(coldCustomRoute.exists)
  }
  func testWarmStartUniversalLink() throws {
    let app = XCUIApplication()
    app.launch()
    XCTAssertTrue(app.staticTexts["Home Page"].waitForExistence(timeout: 10))
    XCUIDevice.shared.press(.home)
    let url = URL(string: "https://flutter-dashboard.appspot.com/invalid_warm")!
    XCUIDevice.shared.system.open(url)
    XCTAssertTrue(app.staticTexts[url.absoluteString].waitForExistence(timeout: 10))
    XCTAssertFalse(app.staticTexts["Home Page"].exists)
  }
  func testWarmStartCustomScheme() throws {
    app.launch()
    XCUIDevice.shared.press(.home)
    XCUIDevice.shared.system.open(customScheme)
    XCTAssertTrue(warmCustomRoute.exists)
  }
}
"""
        after = ios.patch_warm_universal_link_delivery(before, preserve_warm_process=True)
        prefix, target = after.split('  func testWarmStartUniversalLink', 1)
        target, suffix = target.split('  func testWarmStartCustomScheme', 1)
        self.assertEqual(prefix, before.split('  func testWarmStartUniversalLink', 1)[0])
        self.assertEqual(suffix, before.split('  func testWarmStartCustomScheme', 1)[1])
        self.assertEqual(target.count('app.launch()'), 2)
        fixture, measured = target.rsplit('    app.launch()\n', 1)
        self.assertLess(fixture.index('app.launch()'), fixture.index('app.staticTexts["Home Page"]'))
        self.assertLess(fixture.index('app.staticTexts["Home Page"]'), fixture.index('app.terminate()'))
        self.assertLess(fixture.index('app.terminate()'), fixture.index('XCUIDevice.shared.system.open(associationProbe)'))
        self.assertIn('https://flutter-dashboard.appspot.com/invalid_cold', fixture)
        self.assertIn('guard app.wait(for: .notRunning, timeout: 10)', fixture)
        self.assertIn('if app.state == .notRunning {\n        XCUIDevice.shared.system.open(associationProbe)', fixture)
        self.assertIn('app.staticTexts[associationProbe.absoluteString].waitForExistence', fixture)
        self.assertLess(fixture.index('guard associationReady else'), fixture.rindex('app.terminate()'))
        self.assertLess(fixture.rindex('app.terminate()'), fixture.rindex('app.wait(for: .notRunning'))
        self.assertNotIn('settings', fixture)
        self.assertNotIn('app.activate()', target)
        self.assertNotIn('app.open(', target)
        self.assertNotIn('XCUIDevice.shared.press(.home)', target)
        self.assertNotIn('app.terminate()', measured)
        self.assertEqual(measured.count('settings.activate()'), 1)
        self.assertEqual(measured.count('XCUIDevice.shared.system.open(url)'), 1)
        self.assertLess(measured.index('settings.wait(for: .runningForeground'),
                        measured.index('XCUIDevice.shared.system.open(url)'))
        self.assertLess(measured.index('XCUIDevice.shared.system.open(url)'), measured.index('while '))
        original_assertions = before.split('    XCUIDevice.shared.system.open(url)\n', 1)[1].split(
            '  func testWarmStartCustomScheme', 1)[0]
        self.assertTrue(measured.endswith(original_assertions))
        self.assertEqual(ios.patch_warm_universal_link_delivery(
            after, preserve_warm_process=True), after)

    def test_standalone_link_fixture_refuses_retry_after_observed_launch(self):
        before = """  func testWarmStartUniversalLink() throws {
    let app = XCUIApplication()
    app.launch()
    XCUIDevice.shared.press(.home)
    let url = URL(string: "https://flutter-dashboard.appspot.com/invalid_warm")!
    XCUIDevice.shared.system.open(url)
  }
"""
        after = ios.patch_warm_universal_link_delivery(before, preserve_warm_process=True)
        fixture = after.rsplit('    app.launch()\n', 1)[0]
        self.assertIn('systemUptime + 600', fixture)
        self.assertIn('while ProcessInfo.processInfo.systemUptime < associationDeadline', fixture)
        self.assertIn('case .runningBackground, .runningBackgroundSuspended:\n          observedLaunch = true', fixture)
        self.assertIn('case .runningForeground:\n          observedLaunch = true', fixture)
        self.assertIn('guard !observedLaunch, app.state == .notRunning else {\n'
                      '        XCTFail("System started Runner for the association probe, but it did not stay in the foreground; refusing to retry")\n'
                      '        return', fixture)
        self.assertIn('XCTFail("System delivered the association probe to Runner, but its exact Dart route was missing; refusing to retry")\n'
                      '          return', fixture)
        self.assertLess(fixture.index('guard !observedLaunch'), fixture.index('print("Waiting for system'))
        self.assertIn('XCTFail("Universal Link fixture timed out after 600 seconds without system delivery to Runner")\n'
                      '      return', fixture)

    def test_local_flags_remove_remote_options_and_values(self):
        flags = ios.local_gn_flags([
            "--ios", "--rbe", "--rbe-server-address", "socket", "--rbe-platform=mac",
            "--xcode-symlinks", "--target-dir", "ci/ios_debug", "--no-lto",
        ])
        self.assertEqual(flags, ["--ios", "--target-dir", "ci/ios_debug", "--no-lto",
                                 "--no-rbe", "--no-goma"])

    def test_selects_normal_and_extension_build_independently(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            builder = root / "engine/src/flutter/ci/builders/mac_unopt.json"
            builder.parent.mkdir(parents=True)
            builder.write_text(json.dumps({"builds": [fixture_build(), fixture_build(True)]}))
            self.assertEqual(ios.find_build(root, "ios")["ninja"]["config"],
                             "ci/ios_debug_unopt_sim_arm64")
            self.assertTrue(ios.find_build(root, "ios", True)["ninja"]["config"].endswith("extension_safe"))

    def test_ambiguous_builder_fails_instead_of_testing_wrong_variant(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            builder = root / "engine/src/flutter/ci/builders/mac_unopt.json"
            builder.parent.mkdir(parents=True)
            builder.write_text(json.dumps({"builds": [fixture_build(), fixture_build()]}))
            with self.assertRaisesRegex(ValueError, "Expected one"):
                ios.find_build(root, "ios")

    def test_runtime_chooses_latest_available_compatible_ios(self):
        device = "com.apple.CoreSimulator.SimDeviceType.iPhone-SE-3rd-generation"
        def runtime(version, available=True, compatible=True):
            return {"identifier": "com.apple.CoreSimulator.SimRuntime.iOS-" + version.replace(".", "-"),
                    "version": version, "isAvailable": available,
                    "supportedDeviceTypes": [{"identifier": device if compatible else "another-device"}]}
        selected = ios.select_runtime({"runtimes": [runtime("26.2"), runtime("26.10"),
                                                          runtime("27.0", False), runtime("28.0", True, False)]})
        self.assertEqual(selected["version"], "26.10")

    def test_no_compatible_runtime_is_explicit_failure(self):
        with self.assertRaisesRegex(ValueError, "No available"):
            ios.select_runtime({"runtimes": []})

    def test_scenario_patch_changes_only_obsolete_argument_guard(self):
        old = "if (args.length > 1 || args.contains('-h')) {\n  exit(1);\n}\nassert(testPassed);\n"
        new = ios.patch_scenario_text(old)
        self.assertEqual(new, "if (args.contains('-h')) {\n  exit(1);\n}\nassert(testPassed);\n")
        self.assertEqual(ios.patch_scenario_text(new), new)

    def test_embedding_failure_still_runs_scenario_and_restores_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            results = root / "results"
            results.mkdir()
            _, _, original = fixture_native_runners(root)
            runner = root / "engine/src/flutter/testing/ios_scenario_app/bin/run_ios_tests.dart"
            runtime = {"identifier": "com.apple.CoreSimulator.SimRuntime.iOS-26-2",
                       "isAvailable": True, "version": "26.2"}
            with mock.patch.object(ios, "find_build", return_value=fixture_build()), \
                    mock.patch.object(ios, "build_engine", return_value="ci/ios_debug_unopt_sim_arm64"), \
                    mock.patch.object(ios.subprocess, "check_output", return_value=json.dumps({"runtimes": [runtime]})), \
                    mock.patch.object(ios, "run", side_effect=[7, 0]) as run:
                self.assertEqual(ios.run_native(root, results, 2, False, policy=native_policy()), 1)
            self.assertEqual(run.call_count, 2)
            self.assertIn("--ios-runtime", run.call_args_list[0].args[0])
            self.assertIn("--os-runtime=" + runtime["identifier"], run.call_args_list[1].args[0])
            self.assertEqual(run.call_args_list[1].kwargs["cwd"], root / "engine/src")
            self.assertFalse((results / "embedding-runner.patch").exists())
            self.assertEqual(runner.read_text(), original)
            self.assertTrue((results / "scenario-runner.patch").is_file())
            self.assertEqual(json.loads((results / "results.json").read_text()),
                             {"embedding": 7, "scenario": 0})

    def test_legacy_embedding_selects_runtime_without_unsupported_cli_flag(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            results = root / "results"
            results.mkdir()
            original, _, _ = fixture_native_runners(root, legacy_embedding=True)
            runner = root / "engine/src/flutter/testing/run_tests.py"
            runtime = {"identifier": "com.apple.CoreSimulator.SimRuntime.iOS-26-2",
                       "isAvailable": True, "version": "26.2"}

            def execute(command, **kwargs):
                if "flutter/testing/run_tests.py" in command:
                    self.assertNotIn("--ios-runtime", command)
                    patched = runner.read_text()
                    self.assertIn("iPhone-11 " + runtime["identifier"], patched)
                    compile(patched, str(runner), "exec")
                    return 7
                return 0

            with mock.patch.object(ios, "find_build", return_value=fixture_build()), \
                    mock.patch.object(ios, "build_engine", return_value="ci/ios_debug_unopt_sim_arm64"), \
                    mock.patch.object(ios.subprocess, "check_output", return_value=json.dumps({"runtimes": [runtime]})), \
                    mock.patch.object(ios, "run", side_effect=execute):
                self.assertEqual(ios.run_native(root, results, 2, False, policy=native_policy()), 1)
            self.assertEqual(runner.read_text(), original)
            self.assertTrue((results / "embedding-runner.patch").is_file())

    def test_legacy_scenario_shell_runs_from_flutter_source_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            results = root / "results"
            results.mkdir()
            _, original_shell, original_dart = fixture_native_runners(root, legacy_shell=True)
            src = root / "engine/src"
            runtime = {"identifier": "com.apple.CoreSimulator.SimRuntime.iOS-18-2",
                       "isAvailable": True, "version": "18.2"}

            def execute(command, **kwargs):
                if command[0].endswith("run_ios_tests.sh"):
                    self.assertEqual(kwargs["cwd"], src / "flutter")
                    self.assertTrue((kwargs["cwd"] / "testing/ios_scenario_app/bin/run_ios_tests.dart").is_file())
                    self.assertTrue(Path(command[0]).is_file())
                return 0

            with mock.patch.object(ios, "find_build", return_value=fixture_build()), \
                    mock.patch.object(ios, "build_engine", return_value="ci/ios_debug_unopt_sim_arm64"), \
                    mock.patch.object(ios.subprocess, "check_output", return_value=json.dumps({"runtimes": [runtime]})), \
                    mock.patch.object(ios, "run", side_effect=execute):
                self.assertEqual(ios.run_native(root, results, 2, False, policy=native_policy()), 0)
            self.assertEqual((src / "flutter/testing/ios_scenario_app/run_ios_tests.sh").read_text(), original_shell)
            self.assertEqual((src / "flutter/testing/ios_scenario_app/bin/run_ios_tests.dart").read_text(), original_dart)

    def test_unknown_legacy_simulator_contract_fails_before_patching(self):
        with self.assertRaisesRegex(ValueError, "unsupported simulator creation"):
            ios.embedding_runtime_options("def run_objc_tests(): pass\n",
                                          "com.apple.CoreSimulator.SimRuntime.iOS-18-2")
        with self.assertRaisesRegex(ValueError, "Invalid iOS simulator runtime"):
            ios.embedding_runtime_options("legacy runner", "runtime; arbitrary shell command")

    def test_fstring_embedding_selects_runtime_in_actual_simctl_command(self):
        # Simulator creation at flutter/flutter@bc9b0371 has no runtime CLI.
        source = """def run_objc_tests():
  new_simulator_name = 'IosUnitTestsSimulator'
  create_simulator = [
      'xcrun '
      'simctl '
      'create '
      f'{new_simulator_name} com.apple.CoreSimulator.SimDeviceType.iPhone-11'
  ]
  run_cmd(create_simulator, shell=True)
"""
        runtime = "com.apple.CoreSimulator.SimRuntime.iOS-26-2"
        patched, options = ios.embedding_runtime_options(source, runtime)
        self.assertEqual(options, [])
        execute = mock.Mock()
        namespace = {"run_cmd": execute}
        exec(compile(patched, "run_tests.py", "exec"), namespace)
        namespace["run_objc_tests"]()
        execute.assert_called_once_with([
            "xcrun simctl create IosUnitTestsSimulator "
            "com.apple.CoreSimulator.SimDeviceType.iPhone-11 " + runtime,
        ], shell=True)
        with self.assertRaisesRegex(ValueError, "unsupported simulator creation"):
            ios.embedding_runtime_options(source + source, runtime)

    def test_config_only_signing_patch_preserves_real_builds_and_existing_flags(self):
        source = """await flutter('build', options: <String>['ios', '--release']);
await flutter('build', options: <String>['ios', '--config-only']);
await flutter(
  'build',
  options: <String>['ios', '--config-only', '-v'],
  workingDirectory: appDir.path,
);
await flutter('build', options: <String>['ios', '--config-only', '--no-codesign']);
await flutter('run', options: <String>['ios', '--config-only']);
expect(output, contains('Built build/ios/iphoneos/Runner.app'));
"""
        expected = source.replace(
            "options: <String>['ios', '--config-only']);\nawait flutter(\n",
            "options: <String>['ios', '--config-only', '--no-codesign']);\nawait flutter(\n",
        ).replace("['ios', '--config-only', '-v']",
                  "['ios', '--config-only', '--no-codesign', '-v']")
        patched = ios.patch_config_only_codesigning(source)
        self.assertEqual(patched, expected)
        self.assertEqual(ios.patch_config_only_codesigning(patched), patched)

    def test_module_config_only_patch_is_recorded_and_restored_for_all_outcomes(self):
        for task in ("module_test_ios", "module_uiscene_test_ios"):
            for outcome in (0, 9, OSError("runner failed")):
                with self.subTest(task=task, outcome=outcome), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    fixture_335_tasks(root)
                    simulator = task == "module_uiscene_test_ios"
                    if simulator:
                        fixture_module_uiscene_task(root)
                    task_path = root / "dev/devicelab/bin/tasks" / (task + ".dart")
                    source = task_path.read_text() + "\nawait flutter('build', options: <String>['ios', '--config-only']);\n"
                    # Preserve exact source bytes, including line endings.
                    original = source.replace("\n", "\r\n").encode()
                    task_path.write_bytes(original)
                    results = root / "results"
                    results.mkdir()

                    def execute(command, **kwargs):
                        if "bin/test_runner.dart" in command:
                            self.assertIn("['ios', '--config-only', '--no-codesign']", task_path.read_text())
                            self.assertNotIn("--local-engine", command)
                            if isinstance(outcome, Exception):
                                raise outcome
                            return outcome
                        self.assertEqual(task_path.read_bytes(), original)
                        return 0

                    target = ("Mac " if simulator else "Mac_arm64 ") + task
                    with mock.patch.object(ios.sys, "platform", "darwin"), \
                            mock.patch.object(ios.platform, "machine", return_value="arm64"), \
                            mock.patch.object(ios, "run", side_effect=execute):
                        if isinstance(outcome, Exception):
                            with self.assertRaisesRegex(OSError, "runner failed"):
                                ios.run_devicelab(root, results, task, target, simulator=simulator,
                                                 policy=fixture_policy(root, branch="master"))
                        else:
                            self.assertEqual(ios.run_devicelab(root, results, task, target, simulator=simulator,
                                                              policy=fixture_policy(root, branch="master")),
                                             int(bool(outcome)))
                    self.assertEqual(task_path.read_bytes(), original)
                    patch = (results / (task + "-config-only.patch")).read_text()
                    self.assertIn("+await flutter('build', options: <String>['ios', '--config-only', '--no-codesign']);", patch)

    def test_old_ref_preserves_only_available_official_tasks_and_cpu(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            simulator, baseline = fixture_335_tasks(root)
            policy = fixture_policy(root)
            unavailable = []
            self.assertEqual(ios.simulator_tasks(root, unavailable=unavailable, policy=policy), simulator)
            self.assertEqual(ios.baseline_tasks(root, policy=policy), baseline)
            entries = ios.task_entries(root, ios.SIMULATOR_TASKS, simulator=True, policy=policy)
            runners = {entry["task"]: entry["runner"] for entry in entries}
            self.assertEqual(runners["native_assets_ios_simulator"], "macos-15")
            self.assertEqual(runners["hot_mode_dev_cycle_ios_simulator"], "macos-15-intel")
            reasons = {item["task"]: item["reason"] for item in unavailable}
            self.assertEqual(reasons["uiscene_plugin_lifecycle_test_ios"], "task_file_absent")
            self.assertEqual(reasons["channels_integration_test_ios"], "requires_physical_device_in_this_ref")

    def test_unconstrained_universal_link_plan_uses_intel_simulator(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture_335_tasks(root)
            other_task = fixture_module_uiscene_task(root)
            task = "ios_universal_link_test"
            path = root / ".ci.yaml"
            configuration = json.loads(path.read_text())
            configuration["targets"].append({
                "name": "Mac " + task, "properties": {"task_name": task},
            })
            path.write_text(json.dumps(configuration))
            (root / "dev/devicelab/bin/tasks" / (task + ".dart")).write_text(
                "testWithNewIOSSimulator('UniversalLinkTestSim', callback);")
            entries = ios.task_entries(root, ios.SIMULATOR_TASKS, simulator=True,
                                       policy=fixture_policy(root, branch="master"))
            selected = {entry["task"]: entry for entry in entries}
            self.assertEqual(selected[task], {
                "task": task, "source_target": "Mac " + task,
                "runner": "macos-15-intel", "cpu": "x64", "id": "Mac-" + task,
            })
            self.assertEqual((selected[other_task]["runner"], selected[other_task]["cpu"]),
                             ("macos-15", "arm64"))

    def test_universal_link_runner_respects_official_cpu_constraints(self):
        cases = [
            ("Mac", {}, {"cpu": "arm64"}, ("macos-15", "arm64")),
            ("Mac", {"cpu": "arm64"}, {}, ("macos-15", "arm64")),
            ("Mac", {"cpu": "x86"}, {"cpu": "arm64"}, ("macos-15", "arm64")),
            ("Mac", {"cpu": "arm64"}, {"cpu": "x86"}, ("macos-15-intel", "x64")),
            ("Mac_arm64", {}, {}, ("macos-15", "arm64")),
            ("Mac_x64", {}, {}, ("macos-15-intel", "x64")),
        ]
        for prefix, platform_properties, target_properties, expected in cases:
            with self.subTest(prefix=prefix, platform=platform_properties, target=target_properties):
                configuration = {"platform_properties": {
                    prefix.lower(): {"properties": platform_properties},
                }}
                target = {"name": prefix + " ios_universal_link_test", "properties": {
                    "task_name": "ios_universal_link_test", **target_properties,
                }}
                self.assertEqual(ios.target_runner(configuration, target), expected)

    def test_plan_emits_cpu_matrices_and_empty_job_guards(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            simulator, baseline = fixture_335_tasks(root)
            policy = fixture_policy(root)
            results, output, summary = root / "results", root / "outputs", root / "summary"
            argv = [str(Path(ios.__file__)), "plan", "--flutter-root", str(root), "--results", str(results)]
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary)}), \
                    mock.patch.object(ios.Policy, "load", return_value=policy), mock.patch.object(sys, "argv", argv):
                self.assertEqual(ios.main(), 0)
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
            self.assertEqual([entry["task"] for entry in json.loads(values["baseline"])["include"]], baseline)
            self.assertEqual([entry["task"] for entry in json.loads(values["simulator"])["include"]], simulator)
            self.assertEqual(values["has-simulator"], "true")
            self.assertEqual(values["has-native"], "true")
            self.assertIn("plugin_test_darwin", summary.read_text())
            empty = ios.Policy(branch="master", root_targets=set(), engine_targets=set(),
                               source_sha="", official_sha="", default_sha="")
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}):
                ios.plan_tasks(root, results, policy=empty)
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
            for name in ("simulator", "baseline", "native"):
                self.assertEqual(values["has-" + name], "false")
                self.assertEqual(json.loads(values[name]), {"include": []})

    def test_release_policy_removes_bringup_and_retired_tasks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture_335_tasks(root)
            path = root / ".ci.yaml"
            config = json.loads(path.read_text())
            name = "Mac_x64 hot_mode_dev_cycle_ios_simulator"
            next(target for target in config["targets"] if target["name"] == name)["bringup"] = True
            path.write_text(json.dumps(config))
            removed = "Mac_arm64 module_test_ios"
            policy = fixture_policy(root, removed={removed})
            self.assertEqual(ios.simulator_tasks(root, policy=policy), ["native_assets_ios_simulator"])
            self.assertNotIn("module_test_ios", ios.baseline_tasks(root, policy=policy))
            self.assertIn("hot_mode_dev_cycle_ios_simulator", ios.simulator_tasks(root, policy=fixture_policy(root, branch="master")))

    def test_unscheduled_new_simulator_source_does_not_add_a_case(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture_335_tasks(root)
            task = root / "dev/devicelab/bin/tasks/new_simulator_test.dart"
            task.write_text("testWithNewIOSSimulator('sim', callback);")
            policy = fixture_policy(root)
            self.assertNotIn("new_simulator_test", ios.simulator_tasks(root, policy=policy))
            path = root / ".ci.yaml"
            config = json.loads(path.read_text())
            config["targets"].append({"name": "Mac_arm64 new_simulator_test", "properties": {"task_name": "new_simulator_test"}})
            path.write_text(json.dumps(config))
            with self.assertRaisesRegex(ValueError, "build-mode review"):
                ios.simulator_tasks(root, policy=fixture_policy(root))

    def test_module_uiscene_plans_and_runs_only_when_officially_scheduled(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            fixture_335_tasks(root)
            task = fixture_module_uiscene_task(root)
            policy = fixture_policy(root, branch="master")
            results = root / "results"
            plan = ios.plan_tasks(root, results, policy=policy)
            entries = [entry for entry in plan["simulator"]["include"] if entry["task"] == task]
            self.assertEqual(entries, [{"task": task, "source_target": "Mac " + task,
                                       "runner": "macos-15", "cpu": "arm64", "id": "Mac-" + task}])
            self.assertNotIn(task, [entry["task"] for entry in plan["baseline"]["include"]])
            argv = [str(Path(ios.__file__)), "simulator", "--flutter-root", str(root),
                    "--results", str(results), "--task", task, "--source-target", "Mac " + task]
            with mock.patch.dict(os.environ), \
                    mock.patch.object(ios.sys, "platform", "darwin"), \
                    mock.patch.object(ios.platform, "machine", return_value="arm64"), \
                    mock.patch.object(ios.Policy, "load", return_value=policy), \
                    mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(ios, "run", side_effect=[0, 0, 9]) as run:
                self.assertEqual(ios.main(), 1)
            self.assertEqual(run.call_count, 3)
            self.assertEqual(run.call_args.args[0], [root / "bin/cache/dart-sdk/bin/dart",
                "bin/test_runner.dart", "test", "--exit", "--task", task,
                "--results-file", str(results / (task + "-devicelab.json"))])
            self.assertEqual(run.call_args.kwargs["env"]["FLUTTER_LOGS_DIR"], str(results.resolve()))
            unscheduled = fixture_policy(root, branch="master", removed={"Mac " + task})
            self.assertNotIn(task, ios.simulator_tasks(root, policy=unscheduled))

    def test_native_scope_respects_builder_and_per_test_branch_filters(self):
        build = fixture_build()
        build["tests"][1]["test_if"] = "master$"
        self.assertEqual(set(ios.native_suites(build, mock.Mock(branch="flutter-3.35-candidate.0"))), {"embedding"})
        self.assertEqual(set(ios.native_suites(build, native_policy())), {"embedding", "scenario"})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            policy = native_policy()
            policy.engine_enabled.return_value = False
            self.assertEqual(ios.native_matrix(root, policy), {"include": []})
            with mock.patch.object(ios, "build_engine") as build:
                with self.assertRaisesRegex(ValueError, "does not schedule"):
                    ios.run_native(root, root, 2, False, policy=policy)
                build.assert_not_called()

    def test_simulator_executes_only_selected_official_task_without_extra_smoke(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture_335_tasks(root)
            results = root / "results"
            results.mkdir()
            task = "hot_mode_dev_cycle_ios_simulator"
            with mock.patch.object(ios.sys, "platform", "darwin"), \
                    mock.patch.object(ios.platform, "machine", return_value="x86_64"), \
                    mock.patch.object(ios, "build_engine") as build, \
                    mock.patch.object(ios, "run", side_effect=[0, 0, 9]) as run:
                self.assertEqual(ios.run_devicelab(root, results, task, "Mac_x64 " + task,
                                                 simulator=True, policy=fixture_policy(root)), 1)
            build.assert_not_called()
            self.assertEqual(run.call_count, 3)
            command = run.call_args.args[0]
            self.assertIn(task, command)
            self.assertNotIn("--local-engine", command)
            self.assertEqual(json.loads((results / "results.json").read_text()), {task: 9})
            self.assertEqual(json.loads((results / "coverage.json").read_text())["cpu"], "x64")
            self.assertFalse((root / "bin/flutter.ci-ios-original").exists())

    def test_task_execution_rejects_wrong_cpu_and_unscheduled_target_before_commands(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture_335_tasks(root)
            task = "hot_mode_dev_cycle_ios_simulator"
            with mock.patch.object(ios.sys, "platform", "darwin"), \
                    mock.patch.object(ios.platform, "machine", return_value="arm64"), \
                    mock.patch.object(ios, "run") as run:
                with self.assertRaisesRegex(ValueError, "requires macOS/x86_64"):
                    ios.run_devicelab(root, root, task, "Mac_x64 " + task, simulator=True, policy=fixture_policy(root))
                with self.assertRaisesRegex(ValueError, "not scheduled"):
                    ios.run_devicelab(root, root, task, "Mac_arm64 " + task, simulator=True, policy=fixture_policy(root))
                run.assert_not_called()

    def test_standalone_link_prefers_normal_public_aasa_route(self):
        standard = "<string>applinks:flutter-dashboard.appspot.com</string>"
        developer = "<string>applinks:flutter-dashboard.appspot.com?mode=developer</string>"
        other = "<string>applinks:example.com?mode=developer</string>"
        both = f"\t{standard}\n\t{developer}\n\t{other}\n"
        patched = ios.patch_standalone_universal_link_use_cdn(both)
        self.assertEqual(patched, f"\t{standard}\n\t{other}\n")
        self.assertEqual(ios.patch_standalone_universal_link_use_cdn(patched), patched)
        self.assertEqual(ios.patch_standalone_universal_link_use_cdn(developer), developer)

    def test_standalone_link_preinstalls_on_same_simulator_before_testing(self):
        before = """import 'dart:async';
        simulatorDeviceId = deviceId;
          await flutter('build', options: <String>['ios', '-v', '--simulator', '--config-only']);
          return runXcodeTests(
            platformDirectory: iosDir,
            destination: 'id=$deviceId',
            testName: projectName,
            configuration: 'Debug',
            skipCodesign: true,
          );"""
        after = ios.patch_standalone_universal_link_prewarm(before)
        self.assertIn("import 'dart:io';", after)
        self.assertEqual(after.count("destination: 'id=$deviceId'"), 3)
        self.assertEqual(after.count("extraOptions: buildOptions"), 1)
        self.assertIn("'-parallel-testing-enabled', 'NO'", after)
        self.assertEqual(after.count("'bootstatus'"), 1)
        self.assertLess(after.index('simulatorDeviceId = deviceId'), after.index("'bootstatus'"))
        self.assertLess(after.index("'bootstatus'"), after.index('await flutter('))
        self.assertLess(after.index('await flutter('), after.index('build-for-testing'))
        self.assertLess(after.index('build-for-testing'), after.index("'install'"))
        self.assertLess(after.index("'install'"), after.index("test-without-building"))
        self.assertNotIn("'openurl'", after)
        self.assertNotIn("'launch'", after)
        self.assertIn("'-only-testing:$warmCase'", after)
        self.assertIn("'-skip-testing:$warmCase'", after)
        self.assertLess(after.index("'-only-testing:$warmCase'"), after.index("if (!warmPassed)"))
        self.assertLess(after.index("if (!warmPassed)"), after.index("'-skip-testing:$warmCase'"))
        self.assertEqual(ios.patch_standalone_universal_link_prewarm(after), after)
        without_boot_anchor = before.replace('        simulatorDeviceId = deviceId;\n', '')
        self.assertEqual(ios.patch_standalone_universal_link_prewarm(without_boot_anchor),
                         without_boot_anchor)

    def test_targeted_ios_plan_keeps_only_the_official_module_job(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture_335_tasks(root)
            policy = fixture_policy(root)
            plan = ios.plan_tasks(root, root / "results", policy=policy, only_task="module_test_ios")
            self.assertEqual(plan["simulator"]["include"], [])
            self.assertEqual(plan["native"]["include"], [])
            self.assertEqual([entry["source_target"] for entry in plan["baseline"]["include"]],
                             ["Mac_arm64 module_test_ios"])
            with self.assertRaisesRegex(ValueError, "does not schedule"):
                ios.plan_tasks(root, root / "results", policy=policy, only_task="does_not_exist")

    def test_module_xcode_patch_preserves_test_and_result_bundle(self):
        before = "            resultBundlePath,\n            'test',\n            'COMPILER_INDEX_STORE_ENABLE=NO',\n"
        after = ios.patch_module_ios_xcode_workers(before)
        self.assertIn("            '-jobs',\n            '2',\n", after)
        self.assertIn("'test',\n            'COMPILER_INDEX_STORE_ENABLE=NO'", after)
        self.assertIn("resultBundlePath,", after)
        self.assertEqual(ios.patch_module_ios_xcode_workers(after), after)
        self.assertEqual(ios.patch_module_ios_xcode_workers(before * 2), before * 2)

    def test_baseline_preserves_upstream_modes_and_has_no_local_engine(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture_335_tasks(root)
            results = root / "results"
            results.mkdir()
            with mock.patch.object(ios.sys, "platform", "darwin"), \
                    mock.patch.object(ios.platform, "machine", return_value="arm64"), \
                    mock.patch.object(ios, "build_engine") as build, \
                    mock.patch.object(ios, "run", return_value=0) as run:
                self.assertEqual(ios.run_devicelab(root, results, "module_test_ios", "Mac_arm64 module_test_ios",
                                                 policy=fixture_policy(root)), 0)
            build.assert_not_called()
            self.assertNotIn("--local-engine", run.call_args.args[0])
            self.assertEqual(json.loads((results / "coverage.json").read_text())["engine_origin"],
                             "selected-framework-and-tools-with-baseline-engine")


if __name__ == "__main__":
    unittest.main()

