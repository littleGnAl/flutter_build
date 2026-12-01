"""Temporary, scoped iOS universal-link RCA driver (not a product test override)."""
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ios

original_task = ios.patch_standalone_universal_link_prewarm
original_diagnostics = ios.patch_simulator_association_diagnostics
scene_source = Path("dev/integration_tests/ios_universal_link/ios/Runner/SceneDelegate.swift")


def replace_once(source, old, new):
    if source.count(old) != 1:
        raise ValueError(f"RCA patch expected exactly one anchor: {old[:70]!r}")
    return source.replace(old, new, 1)


def variant_task(source):
    patched = original_task(source)
    if patched == source:
        raise ValueError("Missing split build and test anchor in pinned DeviceLab task")
    patched = replace_once(
        patched,
        "const String warmCase = 'RunnerUITests/RunnerUITests/testWarmStartUniversalLink';",
        """final String? variant = Platform.environment['FLUTTER_BUILD_RCA_ARM'];
            if (variant != 'keep' && variant != 'relaunch') {
              throw StateError('Expected one RCA arm');
            }
            final String warmCase = 'RunnerUITests/RunnerUITests/'
                '${variant == 'keep' ? 'testWarmStartUniversalLink' : 'testWarmStartUniversalLinkAfterRelaunch'}';""",
    )
    first = patched.index("            if (!warmPassed)")
    last = patched.index("          } finally", first)
    return patched[:first] + "            return warmPassed;\n" + patched[last:]


def instrument_swift(source, *, preserve_warm_process=False):
    if not preserve_warm_process:
        raise ValueError("Refusing to instrument a different fixture")
    method = r"(?ms)^  func testWarmStartUniversalLink\(\) throws \{\n.*?^  \}"
    body = r"""  func testWarmStartUniversalLink() throws {
    try compareWarmDelivery(relaunch: false)
  }

  @MainActor
  func testWarmStartUniversalLinkAfterRelaunch() throws {
    try compareWarmDelivery(relaunch: true)
  }

  @MainActor
  private func compareWarmDelivery(relaunch: Bool) throws {
    guard #available(iOS 16.4, *) else {
      throw XCTSkip("system.open(url) is only available on iOS 16.4+")
    }
    let arm = relaunch ? "relaunch" : "keep"
    let app = XCUIApplication()
    let safari = XCUIApplication(bundleIdentifier: "com.apple.mobilesafari")
    let probe = URL(string: "https://flutter-dashboard.appspot.com/invalid_cold")!
    let measured = URL(string: "https://flutter-dashboard.appspot.com/invalid_warm")!
    func mark(_ event: String) {
      print("LINK_RCA arm=\(arm) t=\(Date().timeIntervalSince1970) \(event) app=\(app.state.rawValue) Safari=\(safari.state.rawValue)")
    }
    app.launch()
    XCTAssertTrue(app.staticTexts["Home Page"].waitForExistence(timeout: 10))
    app.terminate()
    XCTAssertTrue(app.wait(for: .notRunning, timeout: 10))
    let deadline = ProcessInfo.processInfo.systemUptime + 180
    var ready = false
    repeat {
      mark("probe.open")
      XCUIDevice.shared.system.open(probe)
      if app.wait(for: .runningForeground, timeout: 5) {
        ready = app.staticTexts[probe.absoluteString].waitForExistence(timeout: 10)
        mark("probe.appForeground route=\(ready)")
        break
      }
      mark("probe.noApp")
      guard app.state == .notRunning, safari.state == .runningForeground else { break }
      XCUIDevice.shared.press(.home)
    } while ProcessInfo.processInfo.systemUptime < deadline
    XCTAssertTrue(ready, "LINK_RCA inconclusive: common cold system probe did not establish delivery")
    mark("commonBaseline")

    // Keep the actual measured URL absent in both arms, so a stale route
    // from the readiness probe cannot make the measured observation pass.
    if relaunch {
      mark("relaunch.begin")
      app.terminate()
      XCTAssertTrue(app.wait(for: .notRunning, timeout: 10))
      app.launch()
      XCTAssertTrue(app.staticTexts["Home Page"].waitForExistence(timeout: 10))
      mark("relaunch.end")
    }
    XCTAssertFalse(app.staticTexts[measured.absoluteString].exists)
    XCUIDevice.shared.press(.home)
    XCTAssertTrue(app.wait(for: .runningBackground, timeout: 5) ||
      app.state == .runningBackgroundSuspended)
    mark("measured.open")
    XCUIDevice.shared.system.open(measured)
    let foreground = app.wait(for: .runningForeground, timeout: 10)
    mark("measured.foreground=\(foreground)")
    XCTAssertTrue(foreground, "LINK_RCA measured system request did not foreground Runner")
    let route = app.staticTexts[measured.absoluteString].waitForExistence(timeout: 10)
    mark("measured.route=\(route)")
    XCTAssertTrue(route, "LINK_RCA measured URL did not reach the Dart fixture")
    XCTAssertFalse(app.staticTexts["Home Page"].exists)
  }"""
    if len(re.findall(method, source)) != 1:
        raise ValueError("Missing pinned warm case")
    return re.sub(method, lambda _: body, source, count=1)


def diagnostics(source):
    patched = original_diagnostics(source)
    return replace_once(
        patched,
        '(eventMessage CONTAINS[c] "Timeout waiting for first frame when launching a URL.")',
        '(eventMessage CONTAINS[c] "Timeout waiting for first frame when launching a URL.") OR '
        '(subsystem == "ci.flutter-build.link-rca")',
    )


def run():
    root = Path(os.environ.get("FLUTTER_ROOT", "flutter")).resolve()
    file = root / scene_source
    before = file.read_bytes()
    source = replace_once(before.decode(), "import UIKit", "import UIKit\nimport os")
    source = replace_once(source, "class SceneDelegate: FlutterSceneDelegate {\n}", r'''class SceneDelegate: FlutterSceneDelegate {
  private let rca = Logger(subsystem: "ci.flutter-build.link-rca", category: "delivery")

  override func scene(_ scene: UIScene, continue userActivity: NSUserActivity) {
    rca.notice("LINK_RCA scene.continue \(userActivity.webpageURL?.absoluteString ?? "<none>", privacy: .public)")
    super.scene(scene, continue: userActivity)
  }

  override func scene(_ scene: UIScene, willConnectTo session: UISceneSession,
    options connectionOptions: UIScene.ConnectionOptions) {
    for activity in connectionOptions.userActivities {
      rca.notice("LINK_RCA scene.connect \(activity.webpageURL?.absoluteString ?? "<none>", privacy: .public)")
    }
    super.scene(scene, willConnectTo: session, options: connectionOptions)
  }
}''')
    ios.patch_warm_universal_link_delivery = instrument_swift
    ios.patch_standalone_universal_link_prewarm = variant_task
    ios.patch_simulator_association_diagnostics = diagnostics
    try:
        file.write_text(source)
        return ios.main()
    finally:
        file.write_bytes(before)


if __name__ == "__main__":
    sys.exit(run())
