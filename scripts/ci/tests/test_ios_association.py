import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


sys.path.insert(0, str(Path(__file__).parents[1]))
import ios_association


class IOSAssociationTests(unittest.TestCase):
    def download(self, command, output, *, code=200, body=b'{"applinks": {}}'):
        Path(command[command.index("--output") + 1]).write_bytes(body)
        Path(command[command.index("--dump-header") + 1]).write_text(f"HTTP/2 {code}\n")
        output.write(json.dumps({"http_code": code, "time_total": 0.2}).encode())

    def test_verifies_downloaded_json_with_domain_not_cdn_host_and_records_failure(self):
        calls = []

        def execute(command, *, stdout, stderr, timeout, check):
            calls.append(command)
            if command[0] == "curl":
                self.download(command, stdout)
                self.assertEqual(command[1], "--disable")
                self.assertEqual(command[command.index("--connect-timeout") + 1], "10")
                self.assertEqual(command[command.index("--max-time") + 1], "60")
                self.assertNotIn("--insecure", command)
                self.assertNotIn("--location", command)
                return subprocess.CompletedProcess(command, 0)
            self.assertEqual(command[:4], ["sudo", "-n", "swcutil", "verify"])
            self.assertEqual(command[command.index("-d") + 1], ios_association.DOMAIN)
            self.assertEqual(command[command.index("-u") + 1], ios_association.TEST_URL)
            self.assertEqual(timeout, 30)
            stdout.write(b"Pattern did not match\n")
            return subprocess.CompletedProcess(command, 1)

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
                ios_association.subprocess, "run", side_effect=execute):
            report = ios_association.diagnose(directory)
            self.assertEqual(len(calls), 4)
            self.assertEqual(json.loads((Path(directory) / "association-network.json").read_text()), report)
            for item in report["endpoints"].values():
                self.assertTrue(item["download_succeeded"])
                self.assertTrue(item["valid_json"])
                self.assertEqual(item["verification"]["exit_code"], 1)
                self.assertIn("did not match", (Path(directory) / item["verification"]["stdout"]).read_text())

    def test_http_error_and_invalid_json_never_invoke_verifier(self):
        def execute(command, *, stdout, **kwargs):
            self.assertEqual(command[0], "curl")
            if command[-1] == ios_association.ENDPOINTS["origin"]:
                self.download(command, stdout, code=503)
            else:
                self.download(command, stdout, body=b"not JSON")
            return subprocess.CompletedProcess(command, 0)

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
                ios_association.subprocess, "run", side_effect=execute) as run:
            report = ios_association.diagnose(directory)
            self.assertEqual(run.call_count, 2)
            self.assertFalse(report["endpoints"]["origin"]["download_succeeded"])
            self.assertTrue(report["endpoints"]["cdn"]["download_succeeded"])
            self.assertFalse(report["endpoints"]["cdn"]["valid_json"])
            self.assertEqual(report["endpoints"]["cdn"]["verification"]["status"], "skipped")

    def test_process_timeout_preserves_partial_output_and_continues_other_endpoint(self):
        def execute(command, *, stdout, stderr, timeout, **kwargs):
            if command[-1] == ios_association.ENDPOINTS["origin"]:
                stderr.write(b"partial TLS diagnostic\n")
                raise subprocess.TimeoutExpired(command, timeout)
            if command[0] == "curl":
                self.download(command, stdout)
                return subprocess.CompletedProcess(command, 0)
            raise subprocess.TimeoutExpired(command, timeout)

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
                ios_association.subprocess, "run", side_effect=execute):
            report = ios_association.diagnose(directory)
            origin = report["endpoints"]["origin"]
            self.assertTrue(origin["curl"]["timed_out"])
            self.assertIsNone(origin["curl"]["exit_code"])
            self.assertEqual(origin["verification"]["status"], "skipped")
            self.assertIn("partial TLS", (Path(directory) / origin["curl"]["stderr"]).read_text())
            self.assertTrue(report["endpoints"]["cdn"]["verification"]["timed_out"])

    def test_missing_tool_is_recorded_and_cli_remains_non_blocking(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
                ios_association.subprocess, "run", side_effect=FileNotFoundError("curl not found")), \
                mock.patch.object(sys, "argv", ["ios_association.py", "--results", directory]):
            self.assertEqual(ios_association.main(), 0)
            report = json.loads((Path(directory) / "association-network.json").read_text())
            for item in report["endpoints"].values():
                self.assertEqual(item["curl"]["error"], "curl not found")
                self.assertFalse(item["download_succeeded"])
                self.assertEqual(item["verification"]["status"], "skipped")


if __name__ == "__main__":
    unittest.main()
