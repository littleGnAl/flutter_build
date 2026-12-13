import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest
import zipfile

import yaml


REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts/merge_release.sh"
ENGINE = "a" * 40
RAW = f"flutter_infra_release/flutter/{ENGINE}"
MAVEN = f"download.flutter.io/io/flutter/arm64_v8a_release/1.0.0-{ENGINE}"


class ReleaseWorkflowTest(unittest.TestCase):
    def test_all_releases_include_guide_and_standalone_script_only_when_enabled(self):
        for name, archive in (
            ("custom_build_android.yaml", "release-assets/*.zip"),
            ("custom_build_ios.yaml", "${{ env.ZIP_NAME }}"),
            ("build-dart-sdk.yml", "${{ env.ZIP_NAME }}"),
        ):
            with self.subTest(workflow=name):
                workflow = yaml.safe_load((REPO / ".github/workflows" / name).read_text())
                steps = workflow["jobs"]["package-and-release"]["steps"]
                release, = [s for s in steps if s.get("uses", "").startswith("softprops/action-gh-release@")]
                self.assertEqual(release["if"], "${{ inputs.upload_release }}")
                options = release["with"]
                self.assertTrue(options["fail_on_unmatched_files"])
                self.assertCountEqual(options["files"].splitlines(), [
                    archive, "release/README.md", "scripts/merge_release.sh",
                ])
                self.assertTrue((REPO / "release/README.md").is_file())


class MergeReleaseTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.assets = self.root / "release assets"
        self.assets.mkdir()
        self.dist = self.root / "dist"
        # Release users only have the downloaded file, without a repository checkout.
        shutil.copyfile(SCRIPT, self.root / "merge_release.sh")

    def make_zip(self, name, files):
        path = self.assets / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as bundle:
            for key, content in files.items():
                bundle.writestr(key, content)
        return path

    def merge(self, *args, success=True):
        result = subprocess.run(
            ["sh", "./merge_release.sh", *args], cwd=self.root, capture_output=True, text=True, timeout=20,
            env={**os.environ, "PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}"},
        )
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        self.assertEqual(list(self.root.glob(".merge-release.*")), [])
        return result

    def test_download_multiple_tags_and_merge_with_no_inner_extraction(self):
        self.make_zip("tag-ios/bundle.zip", {
            "debug-artifacts.zip": b"ios-zip",
            "profile-artifacts.zip": b"ios-profile",
            "release-artifacts.zip": b"ios-release",
        })
        self.make_zip("tag-dart/bundle.zip", {"darwin-x64/bin/dart": b"dart-x64"})
        self.make_zip("tag-android/bundle.zip", {
            f"arm64-release/{MAVEN}/engine.jar": b"jar",
            "arm64-release/android-arm64-release/artifacts.zip": b"android-zip",
        })
        gh = self.root / "gh"
        gh.write_text("""#!/bin/sh
set -eu
test "$1 $2" = "release download"
shift 2
while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo) test "$2" = "example/repo"; shift 2 ;;
    --dir) target=$2; shift 2 ;;
    --pattern) shift 2 ;;
    --) shift; break ;;
    *) exit 1 ;;
  esac
done
cp "release assets/$1/bundle.zip" "$target/"
""")
        gh.chmod(0o755)
        self.merge("-r", "example/repo", "tag-ios", "tag-dart", "tag-android")
        self.assertEqual((self.dist / MAVEN / "engine.jar").read_bytes(), b"jar")
        self.assertEqual((self.dist / RAW / "ios/artifacts.zip").read_bytes(), b"ios-zip")
        for platform in ("ios-profile", "ios-release"):
            self.assertEqual((self.dist / RAW / platform / "artifacts.zip").read_text(), platform)
        with zipfile.ZipFile(self.dist / RAW / "dart-sdk-darwin-x64.zip") as sdk:
            self.assertEqual(sdk.read("dart-sdk/bin/dart"), b"dart-x64")
        self.assertEqual((self.dist / RAW / "android-arm64-release/artifacts.zip").read_bytes(),
                         b"android-zip")

    def test_android_shared_archives_have_one_owner(self):
        for variant in ("arm64-debug", "arm64-profile", "armv7a-debug"):
            platform = "android-arm64" if variant.startswith("arm64") else "android-arm"
            self.make_zip(variant + ".zip", {
                f"{variant}/android-javadoc.zip": variant,
                f"{variant}/{platform}/impeller_sdk.zip": variant,
            })
        self.merge("-d", self.assets, "-e", ENGINE)
        self.assertEqual((self.dist / RAW / "android-javadoc.zip").read_text(), "armv7a-debug")
        self.assertEqual((self.dist / RAW / "android-arm64/impeller_sdk.zip").read_text(), "arm64-debug")

    def test_missing_or_filtered_files_cannot_publish_an_empty_directory(self):
        self.merge("-e", ENGINE, "-d", self.assets, success=False)
        self.make_zip("partial.zip", {"arm64-profile/android-javadoc.zip": b"unused"})
        self.merge("-e", ENGINE, "-d", self.assets, success=False)
        self.assertFalse(self.dist.exists())

    def test_sdk_requires_version_and_restores_executables(self):
        self.make_zip("dart.zip", {"darwin-arm64/bin/dart": b"tool", "darwin-arm64/revision": b"sha"})
        self.merge("-d", self.assets, success=False)
        self.assertFalse(self.dist.exists())
        self.merge("-d", self.assets, "-o", "out path", "-e", ENGINE)
        with zipfile.ZipFile(self.root / "out path" / RAW / "dart-sdk-darwin-arm64.zip") as sdk:
            self.assertEqual(sdk.read("dart-sdk/revision"), b"sha")
            self.assertTrue((sdk.getinfo("dart-sdk/bin/dart").external_attr >> 16) & stat.S_IXUSR)

    def test_rejects_invalid_versions_and_ambiguous_input(self):
        self.make_zip("ios.zip", {"release-artifacts.zip": b"ios"})
        self.merge("-d", self.assets, "tag", success=False)
        for version in ("", "abc", "z" * 40):
            with self.subTest(version=version):
                self.merge("-d", self.assets, "-e", version, success=False)
        self.make_zip("raw.zip", {"flutter_infra_release/flutter/short/engine.zip": b"zip"})
        self.merge("-d", self.assets, "-e", ENGINE, success=False)
        self.assertFalse(self.dist.exists())

    def test_layout_checksums_and_existing_output(self):
        path = self.make_zip("app.zip", {f"{RAW}/ios-release/artifacts.zip": b"unchanged"})
        sums = self.assets / "SHA256SUMS"
        sums.write_text("0" * 64 + "  app.zip\n")
        self.merge("-d", self.assets, success=False)
        self.assertFalse(self.dist.exists())
        sums.write_text(hashlib.sha256(path.read_bytes()).hexdigest() + "  app.zip\n")
        self.merge("-d", self.assets)
        self.merge("-d", self.assets, success=False)
        self.assertEqual((self.dist / RAW / "ios-release/artifacts.zip").read_bytes(), b"unchanged")

    def test_checksum_manifest_must_cover_each_zip(self):
        path = self.make_zip("a.zip", {f"{RAW}/ios/artifacts.zip": b"ios"})
        self.make_zip("b.zip", {f"{RAW}/ios-profile/artifacts.zip": b"ios-profile"})
        sums = self.assets / "SHA256SUMS"
        for extra in ("", "x" * 64 + "  b.zip\n"):
            sums.write_text(hashlib.sha256(path.read_bytes()).hexdigest() + "  a.zip\n" + extra)
            self.merge("-d", self.assets, success=False)
            self.assertFalse(self.dist.exists())

    def test_commented_checksum_does_not_cover_a_zip(self):
        first = self.make_zip("a.zip", {f"{RAW}/ios/artifacts.zip": b"ios"})
        second = self.make_zip("b file.zip", {f"{RAW}/ios-profile/artifacts.zip": b"profile"})
        sums = self.assets / "SHA256SUMS"
        a = hashlib.sha256(first.read_bytes()).hexdigest()
        b = hashlib.sha256(second.read_bytes()).hexdigest()
        sums.write_text(f"{a}  a.zip\n#{b[1:]}  b file.zip\n")
        result = self.merge("-d", self.assets, success=False)
        self.assertIn("No SHA256 for b file.zip", result.stderr)
        self.assertFalse(self.dist.exists())
        sums.write_text(f"# Release assets\n{a}  a.zip\n{b} *b file.zip\n")
        self.merge("-d", self.assets)

    def test_maven_version_is_checked_after_normalizing_zip_paths(self):
        for index, separator in enumerate(("/./", "//", "/.//./")):
            with self.subTest(separator=separator):
                path = MAVEN.replace("flutter/arm64", f"flutter{separator}arm64")
                self.make_zip("maven.zip", {f"arm64-release/{path}/engine.jar": b"jar"})
                output = self.root / f"mismatch-{index}"
                result = self.merge("-d", self.assets, "-e", "b" * 40, "-o", output, success=False)
                self.assertIn("Mixed engine versions", result.stderr)
                self.assertFalse(output.exists())
        self.merge("-d", self.assets)
        self.assertEqual((self.dist / MAVEN / "engine.jar").read_bytes(), b"jar")

    def test_local_merge_uses_the_same_zips_and_bytes_in_both_passes(self):
        original = self.make_zip("app.zip", {f"{RAW}/ios/artifacts.zip": b"original"})
        digest = hashlib.sha256(original.read_bytes()).hexdigest()
        (self.assets / "SHA256SUMS").write_text(f"{digest}  app.zip\n")
        self.make_zip("pending/replacement.zip", {f"{RAW}/ios/artifacts.zip": b"changed"})
        self.make_zip("pending/late.zip", {f"{RAW}/ios-profile/artifacts.zip": b"late"})
        # Change the source after the ZIP listing, without relying on timing or sleeps.
        unzip = self.root / "unzip"
        unzip.write_text("""#!/bin/sh
set -eu
command -p unzip "$@"
if [ "$1" = "-Z" ]; then
  cd "release assets"
  cat pending/replacement.zip > app.zip
  mv pending/late.zip .
fi
""")
        unzip.chmod(0o755)
        self.merge("-d", self.assets)
        self.assertTrue((self.assets / "late.zip").is_file())
        self.assertNotEqual(hashlib.sha256(original.read_bytes()).hexdigest(), digest)
        self.assertEqual((self.dist / RAW / "ios/artifacts.zip").read_bytes(), b"original")
        self.assertFalse((self.dist / RAW / "ios-profile/artifacts.zip").exists())

    def test_mixed_versions_and_conflicts_do_not_leave_partial_output(self):
        self.make_zip("raw.zip", {f"{RAW}/engine_stamp.json": b"one"})
        self.merge("-d", self.assets, "-e", "b" * 40, success=False)
        self.make_zip("maven.zip", {MAVEN.replace(ENGINE, "b" * 40) + "/engine.jar": b"jar"})
        self.merge("-d", self.assets, success=False)
        self.make_zip("maven.zip", {f"{RAW}/engine_stamp.json": b"two"})
        self.merge("-d", self.assets, success=False)
        self.assertFalse(self.dist.exists())

    def test_rejects_unrecognized_paths_traversal_and_symlinks(self):
        link = zipfile.ZipInfo(f"{RAW}/link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for name in ("unrelated/file.txt", f"{RAW}/../unexpected", link):
            with self.subTest(entry=name):
                self.make_zip("invalid.zip", {name: b"target"})
                self.merge("-d", self.assets, "-e", ENGINE, success=False)
                self.assertFalse(self.dist.exists())


if __name__ == "__main__":
    unittest.main()
