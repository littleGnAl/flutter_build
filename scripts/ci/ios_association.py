#!/usr/bin/env python3
"""Collect read-only AASA transport and pattern diagnostics on a macOS runner."""
import argparse
import json
from pathlib import Path
import subprocess
import time


DOMAIN = "flutter-dashboard.appspot.com"
TEST_URL = f"https://{DOMAIN}/invalid_warm"
ENDPOINTS = {
    "origin": f"https://{DOMAIN}/.well-known/apple-app-site-association",
    "cdn": f"https://app-site-association.cdn-apple.com/a/v1/{DOMAIN}",
}
CURL_METRICS = (
    '{"http_code":"%{http_code}","ssl_verify_result":%{ssl_verify_result},'
    '"time_namelookup":%{time_namelookup},"time_connect":%{time_connect},'
    '"time_appconnect":%{time_appconnect},"time_starttransfer":%{time_starttransfer},'
    '"time_total":%{time_total},"size_download":%{size_download}}\n'
)


def run_command(command, *, stdout, stderr, timeout):
    """Preserve partial output even if a child times out or cannot start."""
    started = time.monotonic()
    result = {"exit_code": None, "timed_out": False,
              "stdout": stdout.name, "stderr": stderr.name}
    try:
        with stdout.open("wb") as output, stderr.open("wb") as errors:
            completed = subprocess.run(command, stdout=output, stderr=errors,
                                       timeout=timeout, check=False)
            result["exit_code"] = completed.returncode
    except subprocess.TimeoutExpired:
        result.update(timed_out=True, error=f"Command exceeded {timeout} seconds")
    except OSError as error:
        result["error"] = str(error)
    result["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return result


def inspect_endpoint(name, url, results):
    response = results / f"aasa-{name}.json"
    headers = results / f"aasa-{name}-headers.txt"
    metrics = results / f"aasa-{name}-curl.json"
    response.unlink(missing_ok=True)
    headers.unlink(missing_ok=True)
    # Do not follow redirects: an AASA endpoint must serve its content directly.
    # --disable ignores ~/.curlrc, including any local TLS-verification overrides.
    curl = run_command([
        "curl", "--disable", "--silent", "--show-error", "--proto", "=https",
        "--connect-timeout", "10", "--max-time", "60",
        "--dump-header", str(headers), "--output", str(response),
        "--write-out", CURL_METRICS, url,
    ], stdout=metrics, stderr=results / f"aasa-{name}-curl-stderr.log", timeout=65)
    result = {"url": url, "response": response.name, "headers": headers.name,
              "curl": curl, "download_succeeded": False, "valid_json": False,
              "verification": {"status": "skipped"}}
    try:
        timing = json.loads(metrics.read_text())
        result["metrics"] = timing
        result["download_succeeded"] = (
            curl["exit_code"] == 0 and not curl["timed_out"]
            and 200 <= int(timing["http_code"]) < 300
        )
    except (OSError, ValueError, TypeError, KeyError) as error:
        result["metrics_error"] = str(error)
    if not result["download_succeeded"]:
        result["verification"]["reason"] = "AASA download did not succeed"
        return result
    try:
        json.loads(response.read_text())
        result["valid_json"] = True
    except (OSError, ValueError) as error:
        result["json_error"] = str(error)
        result["verification"]["reason"] = "Downloaded AASA is not readable JSON"
        return result
    # Both downloads describe DOMAIN, including the response obtained from CDN.
    # verify reads the supplied JSON; it does not change approval or AASA caches.
    verification = run_command([
        "sudo", "-n", "swcutil", "verify", "-d", DOMAIN,
        "-j", str(response), "-u", TEST_URL,
    ], stdout=results / f"aasa-{name}-verify.log",
        stderr=results / f"aasa-{name}-verify-stderr.log", timeout=30)
    verification["status"] = (
        "completed" if verification["exit_code"] is not None else "error"
    )
    result["verification"] = verification
    return result


def diagnose(results):
    """Write observations without making network diagnostics gate the real test."""
    results = Path(results)
    results.mkdir(parents=True, exist_ok=True)
    report = {"domain": DOMAIN, "test_url": TEST_URL, "endpoints": {}}
    for name, url in ENDPOINTS.items():
        try:
            report["endpoints"][name] = inspect_endpoint(name, url, results)
        except Exception as error:
            report["endpoints"][name] = {"url": url, "error": str(error)}
    (results / "association-network.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", required=True, type=Path)
    args = parser.parse_args()
    try:
        report = diagnose(args.results)
        print(json.dumps(report, indent=2), flush=True)
    except Exception as error:
        # In particular, a failed artifact write must not replace the test result.
        print(f"Could not save AASA diagnostics: {type(error).__name__}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
