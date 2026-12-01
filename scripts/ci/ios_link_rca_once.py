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
    first = patched.index("            if (!warmPassed)")
    last = patched.index("          } finally", first)
    return patched[:first] + "            return warmPassed;\n" + patched[last:]


def instrument_swift(source, *, preserve_warm_process=False):
    if not preserve_warm_process:
        raise ValueError("Refusing to instrument a different fixture")
    method = r"(?ms)^  func testWarmStartUniversalLink\(\) throws \{\n.*?^  \}"
    body = r"""  func testWarmStartUniversalLink() throws {
    guard #available(iOS 16.4, *) else {
      throw XCTSkip("system.open(url) is only available on iOS 16.4+")
    }

    let app = XCUIApplication()
    let settings = XCUIApplication(bundleIdentifier: "com.apple.Preferences")
    let safari = XCUIApplication(bundleIdentifier: "com.apple.mobilesafari")
    let probe = URL(string: "https://flutter-dashboard.appspot.com/invalid_cold")!
    let measured = URL(string: "https://flutter-dashboard.appspot.com/invalid_warm")!

    func mark(_ event: String) {
      print("LINK_RCA t=\(Date().timeIntervalSince1970) \(event) app=\(app.state.rawValue) Settings=\(settings.state.rawValue) Safari=\(safari.state.rawValue)")
    }

    func background(_ arm: String) -> Bool {
      // Verify an independent foreground app. The Home gesture visibly
      // succeeded in the previous xcresult even when XCTest missed Runner's
      // exact Running Background state.
      settings.activate()
      let ready = settings.wait(for: .runningForeground, timeout: 10)
      mark("\(arm).settingsForeground=\(ready)")
      return ready
    }

    func open(_ url: URL, in arm: String) -> (foreground: Bool, route: Bool) {
      mark("\(arm).open \(url.path)")
      XCUIDevice.shared.system.open(url)
      let foreground = app.wait(for: .runningForeground, timeout: 10)
      mark("\(arm).foreground=\(foreground)")
      guard foreground else { return (false, false) }
      let route = app.staticTexts[url.absoluteString].waitForExistence(timeout: 10)
      mark("\(arm).route=\(route)")
      return (true, route)
    }

    app.launch()
    XCTAssertTrue(app.staticTexts["Home Page"].waitForExistence(timeout: 10))
    // One simulator and installation for both arms; cold app routing is
    // independently covered by the unchanged canonical suite.
    let deadline = ProcessInfo.processInfo.systemUptime + 180
    var ready = false
    repeat {
      XCTAssertTrue(background("probe"), "LINK_RCA inconclusive: Settings did not foreground")
      let result = open(probe, in: "probe")
      ready = result.route
      // Retry only while the OS sent the link to Safari. If Runner got the
      // URL but the Dart route is absent, that is a different failure.
      if result.foreground || safari.state != .runningForeground { break }
    } while ProcessInfo.processInfo.systemUptime < deadline
    XCTAssertTrue(ready, "LINK_RCA inconclusive: common system probe did not reach Dart")
    mark("commonBaseline")

    XCTAssertFalse(app.staticTexts[measured.absoluteString].exists)
    XCTAssertTrue(background("keep"), "LINK_RCA inconclusive: could not background keep arm")
    let keep = open(measured, in: "keep")

    mark("relaunch.begin")
    app.terminate()
    XCTAssertTrue(app.wait(for: .notRunning, timeout: 10))
    app.launch()
    XCTAssertTrue(app.staticTexts["Home Page"].waitForExistence(timeout: 10))
    XCTAssertFalse(app.staticTexts[measured.absoluteString].exists)
    mark("relaunch.end")
    XCTAssertTrue(background("relaunch"), "LINK_RCA inconclusive: could not background relaunch arm")
    let relaunch = open(measured, in: "relaunch")

    mark("comparison keep=\(keep) relaunch=\(relaunch)")
    XCTAssertTrue(keep.route && relaunch.route, "LINK_RCA keep=\(keep), relaunch=\(relaunch)")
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
