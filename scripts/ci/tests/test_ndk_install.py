import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import android


class NdkInstallTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.sdk = self.root / "sdk"
        self.version = "28.2.13676358"
        self.ndk = self.sdk / "ndk" / self.version
        self.calls = self.root / "calls"
        manager = self.sdk / "cmdline-tools/latest/bin/sdkmanager"
        manager.parent.mkdir(parents=True)
        (self.sdk / "licenses").mkdir()
        (self.sdk / "licenses/android-sdk-license").touch()
        manager.write_text("#!" + sys.executable + "\n" + textwrap.dedent("""
            import os, sys
            from pathlib import Path
            root_arg, package = sys.argv[1:]
            root = Path(root_arg.removeprefix('--sdk_root='))
            assert (root / 'licenses/android-sdk-license').is_file()
            version = package.removeprefix('ndk;')
            ndk = root / 'ndk' / version
            if ndk.exists():
                sys.exit('CXX1101: incomplete NDK already installed')
            ndk.mkdir(parents=True)
            calls = Path(os.environ['TEST_NDK_CALLS'])
            with calls.open('a') as log:
                print(package, file=log)
            if len(calls.read_text().splitlines()) == 1:
                (ndk / '.installer').touch()
                sys.exit('java.io.IOException: Premature EOF')
            if os.environ.get('TEST_NDK_BROKEN'):
                sys.exit(0)
            (ndk / 'source.properties').write_text('Pkg.Revision = ' + version + '\\n')
            (ndk / 'ndk-build').touch()
            toolchain = ndk / 'toolchains/llvm/prebuilt/linux-x86_64'
            (toolchain / 'bin').mkdir(parents=True)
            (toolchain / 'bin/clang').touch()
            (toolchain / 'sysroot/usr/include').mkdir(parents=True)
        """))
        manager.chmod(0o755)
        self.env = patch.dict(os.environ, {"ANDROID_HOME": str(self.sdk), "TEST_NDK_CALLS": str(self.calls),
                                          "FLUTTER_TEST_OUTPUTS_DIR": str(self.root / "logs")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.runner = android.Android(self.root)

    def test_truncated_download_recovers_and_complete_install_is_reused(self):
        self.ndk.mkdir(parents=True)
        (self.ndk / ".installer").touch()
        other = self.ndk.parent / "27.0.12077973"
        other.mkdir()
        with patch.object(android.time, "sleep"):
            self.runner.prepare_ndk(self.version)
            self.runner.prepare_ndk(self.version)
        self.assertEqual(self.calls.read_text().splitlines(), ["ndk;" + self.version] * 2)
        self.assertEqual((self.ndk / "source.properties").read_text().strip(), "Pkg.Revision = " + self.version)
        self.assertFalse((self.ndk / ".installer").exists())
        self.assertTrue(other.is_dir())
        metadata = self.ndk / "source.properties"
        metadata.write_text(f"Pkg.Revision = {self.version}-beta2\nPkg.BaseRevision = {self.version}\n")
        self.assertTrue(android.complete_ndk(self.ndk, self.version))
        self.assertFalse(android.complete_ndk(self.ndk, "27.0.12077973"))

    def test_sdkmanager_success_without_a_complete_package_fails_before_gradle(self):
        with patch.dict(os.environ, {"TEST_NDK_BROKEN": "yes"}), patch.object(android.time, "sleep"):
            with self.assertRaisesRegex(ValueError, "incomplete"):
                self.runner.prepare_ndk(self.version)
        self.assertEqual(len(self.calls.read_text().splitlines()), 3)
        self.assertFalse(self.ndk.exists())

    def test_golden_baseline_uses_its_own_pin_and_only_installs_distinct_versions(self):
        config = self.root / "packages/flutter_tools/gradle/src/main/kotlin/FlutterExtension.kt"
        config.parent.mkdir(parents=True)
        older = "27.0.12077973"
        config.write_text(f'val ndkVersion: String = "{older}"')

        def git(*arguments):
            return subprocess.check_output(["git", "-C", str(self.root), *arguments], text=True).strip()

        git("init", "-q")
        git("add", "packages")
        git("-c", "user.name=CI", "-c", "user.email=ci@example.invalid", "commit", "-qm", "baseline")
        baseline = git("rev-parse", "HEAD")
        for current, expected in ((older, [older]), (self.version, [self.version, older])):
            config.write_text(f'val ndkVersion: String = "{current}"')
            args = ["android.py", "--flutter-root", str(self.root), "prepare-ndk", "--baseline", baseline]
            with patch.object(sys, "argv", args), patch.object(android.Android, "prepare_ndk") as install:
                android.main()
            self.assertEqual([call.args[0] for call in install.call_args_list], expected)

    def test_compatibility_jobs_prepare_the_ndk_before_selecting_the_test_jdk(self):
        import yaml
        repo = Path(__file__).resolve().parents[3]
        workflow = yaml.safe_load((repo / ".github/workflows/test_android.yaml").read_text())
        for name in ("gradle-dependencies", "build-compatibility", "emulator", "golden"):
            steps = workflow["jobs"][name]["steps"]
            setup = next(s for s in steps if s.get("uses") == "./.github/actions/setup-flutter-tests")
            self.assertEqual(setup["with"].get("android_ndk"), "true", name)
            self.assertLess(steps.index(setup), next(i for i, s in enumerate(steps)
                                                      if s.get("uses") == "actions/setup-java@v4"))


if __name__ == "__main__":
    unittest.main()
