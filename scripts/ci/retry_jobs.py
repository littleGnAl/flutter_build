#!/usr/bin/env python3
"""Reconcile bounded job retries without running code from the target revision."""

import argparse
import base64
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request

from retry_dependencies import safe_candidates


MAX_RETRIES = 3
CONTROLLER = "retry_failed_jobs.yaml"
ALLOWED_WORKFLOWS = {
    ".github/workflows/test_all.yaml",
    ".github/workflows/test_ios.yaml",
    ".github/workflows/test_android.yaml",
    ".github/workflows/test_android_tools.yaml",
    ".github/workflows/test_android_goldens.yaml",
    ".github/workflows/verify_job_retries.yaml",
}
RETRYABLE = {"failure", "timed_out"}
ACQUISITION_ERROR = "The job was not acquired by Runner of type hosted even after multiple attempts"


def unassigned_cancelled(job):
    return (job.get("status") == "completed" and job.get("conclusion") == "cancelled"
            and bool(job.get("completed_at")) and job.get("runner_id") in (None, 0)
            and job.get("runner_name") in (None, "") and job.get("steps") == [])


def execution_key(job):
    return (job.get("run_id"), job.get("name"), job.get("started_at"), job.get("completed_at"))


def acquisition_cancelled_run(plan):
    cancelled = [job for job in plan["latest"].values() if job["conclusion"] == "cancelled"]
    return (bool(cancelled) and not plan["ambiguous"]
            and all(job.get("runner_acquisition_failure") is True for job in cancelled))


def cancellation_history_incomplete(history, plan, attempt):
    terminal_times = defaultdict(list)
    for job in history:
        if (job.get("run_attempt") == attempt and job.get("status") == "completed"
                and job.get("conclusion") is not None and job.get("completed_at")):
            terminal_times[job.get("name")].append(job["completed_at"])
    return (any(job["run_attempt"] != attempt for job in plan["latest"].values()
                if job["conclusion"] == "cancelled")
            or any(job.get("run_attempt") == attempt
                   and (job.get("status") != "completed" or job.get("conclusion") is None)
                   and (not job.get("started_at")
                        or not any(end >= job["started_at"] for end in terminal_times[job.get("name")]))
                   for job in history))


def plan_retries(history, max_retries=MAX_RETRIES):
    """Count actual completed executions, not copied IDs or workflow attempts.

    GitHub copies untouched jobs into later workflow attempts, and can leave
    queued/in-progress placeholders even after a run is completed. Neither is
    another execution. Ambiguous matrix names are deliberately not retried.
    """
    if not 0 <= max_retries <= MAX_RETRIES:
        raise ValueError("The retry limit must be between zero and three")
    executions = defaultdict(dict)
    runners = defaultdict(set)
    per_attempt = defaultdict(set)
    latest = {}
    ambiguous = set()
    for job in history:
        if job.get("status") != "completed" or job.get("conclusion") is None:
            continue
        name = job.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("A completed job has no stable name")
        attempt = job.get("run_attempt")
        if not isinstance(attempt, int) or attempt < 1:
            ambiguous.add(name)
            continue
        completed = job.get("completed_at") or ""
        rank = (attempt, completed, job.get("id", 0))
        old = latest.get(name)
        if old is None or rank > (old["run_attempt"], old.get("completed_at") or "", old["id"]):
            latest[name] = job
        # A newly skipped dependency must not resurrect an older failed result.
        if job["conclusion"] == "skipped":
            continue
        if not completed:
            ambiguous.add(name)
            continue
        signature = (job.get("started_at"), completed)
        runner = job.get("runner_id") or None
        if runner:
            runners[(name, signature)].add(runner)
        if len(runners[(name, signature)]) > 1:
            ambiguous.add(name)
        previous = executions[name].get(signature)
        if previous is not None:
            previous_runner = previous.get("runner_id") or None
            if runner and previous_runner and runner != previous_runner:
                ambiguous.add(name)
            if previous.get("conclusion") != job.get("conclusion"):
                ambiguous.add(name)
        else:
            executions[name][signature] = job
        per_attempt[(name, attempt)].add(signature)
        if len(per_attempt[(name, attempt)]) > 1:
            ambiguous.add(name)
    counts = {name: len(items) for name, items in executions.items()}
    failed = [job for name, job in sorted(latest.items())
              if (job["conclusion"] in RETRYABLE or job.get("runner_acquisition_failure") is True)
              and name not in ambiguous]
    return {
        "candidates": [job for job in failed if counts[job["name"]] <= max_retries],
        "exhausted": [job for job in failed if counts[job["name"]] > max_retries],
        "ambiguous": sorted(ambiguous),
        "counts": counts,
        "latest": latest,
    }


class APIError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class GitHub:
    def __init__(self, repository, token, *, sleep=time.sleep):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", repository):
            raise ValueError("Expected an owner/repository name")
        self.repository = repository
        self.token = token
        self.sleep = sleep
        self.workflow_cache = {}
        self.acquisition_failures = set()

    def request(self, method, path, data=None):
        url = "https://api.github.com/repos/" + self.repository + path
        body = None if data is None else json.dumps(data).encode()
        # Mutations are never blindly retried: a lost response may have been
        # accepted. The controller checks the run's state before doing more.
        attempts = 5 if method == "GET" else 1
        for attempt in range(attempts):
            request = urllib.request.Request(url, data=body, method=method, headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
                "Cache-Control": "no-cache",
            })
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    content = response.read()
                    return json.loads(content) if content else {}
            except urllib.error.HTTPError as error:
                status = error.code
                transient = status == 429 or 500 <= status < 600
            except (urllib.error.URLError, TimeoutError, OSError):
                status = 0
                transient = True
            if not transient or attempt == attempts - 1:
                raise APIError(status, f"GitHub {method} {path} failed (HTTP {status or 'network error'})")
            self.sleep(min(2 ** (attempt + 1), 16))
        raise AssertionError("unreachable")

    def get_run(self, run_id):
        return self.request("GET", f"/actions/runs/{run_id}")

    def jobs(self, run_id):
        jobs = []
        for page in range(1, 101):
            result = self.request("GET", f"/actions/runs/{run_id}/jobs?filter=all&per_page=100&page={page}")
            batch = result["jobs"]
            jobs.extend(batch)
            if len(batch) < 100:
                return self.classify_cancellations(jobs)
        raise RuntimeError("Job history exceeded the pagination safety limit")

    def classify_cancellations(self, jobs):
        for job in jobs:
            if not unassigned_cancelled(job) or execution_key(job) in self.acquisition_failures:
                continue
            # A lack of steps alone does not distinguish a manual cancellation.
            # Require GitHub's exact hosted-runner acquisition error as evidence.
            check_url = job.get("check_run_url") or ""
            match = re.fullmatch(r"https://api\.github\.com/repos/"
                                 + re.escape(self.repository) + r"/check-runs/([0-9]+)", check_url)
            if not match:
                continue
            for page in range(1, 11):
                annotations = self.request("GET", f"/check-runs/{match[1]}/annotations?per_page=100&page={page}")
                verified = any(item.get("annotation_level") == "failure"
                               and item.get("message", "").strip() == ACQUISITION_ERROR
                               for item in annotations)
                if verified:
                    self.acquisition_failures.add(execution_key(job))
                    break
                if len(annotations) < 100:
                    break
        # A carried-over record may have a new check ID without copied
        # annotations. Proof belongs to the actual execution, not the copy ID.
        return [{**job, "runner_acquisition_failure": True}
                if unassigned_cancelled(job) and execution_key(job) in self.acquisition_failures
                else job for job in jobs]

    def rerun_job(self, job_id):
        return self.request("POST", f"/actions/jobs/{job_id}/rerun", {})

    def rerun_failed(self, run_id):
        return self.request("POST", f"/actions/runs/{run_id}/rerun-failed-jobs", {})

    def safe_candidates(self, run, plan):
        def load_workflow(path):
            if not re.fullmatch(r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml", path):
                raise ValueError("Unsupported reusable workflow path")
            sha = run["head_sha"]
            if not re.fullmatch(r"[0-9a-f]{40}", sha):
                raise ValueError("Expected an immutable workflow revision")
            key = (sha, path)
            if key not in self.workflow_cache:
                result = self.request("GET", f"/contents/{path}?ref={sha}")
                if result.get("encoding") != "base64":
                    raise ValueError("Unsupported workflow content encoding")
                self.workflow_cache[key] = base64.b64decode(result["content"]).decode()
            return self.workflow_cache[key]
        # Target YAML is parsed only as data; privileged execution stays on main.
        return safe_candidates(run["path"].split("@")[0], load_workflow,
                               plan["latest"], plan["counts"], plan["candidates"],
                               max_executions=MAX_RETRIES + 1,
                               ambiguous_names=plan["ambiguous"])

    def continue_controller(self, run_id):
        branch = self.request("GET", "")["default_branch"]
        # Duplicate wake-ups are safe: concurrency serializes them and each
        # reconciles live history. This does NOT apply to job-rerun mutations.
        for attempt in range(5):
            try:
                return self.request("POST", f"/actions/workflows/{CONTROLLER}/dispatches", {
                    "ref": branch, "inputs": {"run_id": str(run_id)},
                })
            except APIError as error:
                if attempt == 4 or (error.status not in (0, 429) and not 500 <= error.status < 600):
                    raise
                self.sleep(2 ** (attempt + 1))


def validate_run(run, repository, run_id):
    if run.get("id") != run_id:
        raise ValueError("Unexpected target workflow run")
    if run.get("repository", {}).get("full_name") != repository:
        raise ValueError("The target must belong to this repository")
    if (run.get("head_repository") or {}).get("full_name") != repository:
        raise ValueError("Runs from forks are not eligible for automatic retries")
    if run.get("event") != "workflow_dispatch":
        raise ValueError("Only manually dispatched test workflows are eligible")
    if run.get("path", "").split("@")[0] not in ALLOWED_WORKFLOWS:
        raise ValueError("This workflow is not in the test retry allowlist")


class Controller:
    def __init__(self, api, repository, run_id, *, max_retries=MAX_RETRIES,
                 poll_seconds=30, session_seconds=240 * 60,
                 clock=time.monotonic, sleep=time.sleep, report=None):
        self.api, self.repository, self.run_id = api, repository, run_id
        self.max_retries = max_retries
        self.poll_seconds, self.session_seconds = poll_seconds, session_seconds
        self.clock, self.sleep = clock, sleep
        self.report = report or (lambda event: print(json.dumps(event, ensure_ascii=False), flush=True))

    def current(self):
        run = self.api.get_run(self.run_id)
        validate_run(run, self.repository, self.run_id)
        return run

    def wait_for_attempt(self, previous_attempt, *, allow_previous_cancelled=False):
        deadline = self.clock() + 180
        while self.clock() < deadline:
            run = self.current()
            if run["run_attempt"] > previous_attempt:
                return True
            if (run["status"] == "completed" and run["conclusion"] == "cancelled"
                    and not allow_previous_cancelled):
                return False
            self.sleep(min(self.poll_seconds, 10))
        raise RuntimeError("A rerun was requested but a newer attempt could not be confirmed; not repeating the POST")

    def run(self):
        deadline = self.clock() + self.session_seconds
        requested = set()
        stale_since = None
        while True:
            run = self.current()
            if run["status"] == "completed" and run["conclusion"] in ("success", "neutral", "skipped"):
                self.report({"event": "finished", "run_id": self.run_id, "conclusion": run["conclusion"]})
                return run["conclusion"]
            # A workflow_dispatch continuation is supported with GITHUB_TOKEN.
            # Do not depend on a rerun recursively emitting workflow_run events.
            if self.clock() >= deadline:
                self.api.continue_controller(self.run_id)
                self.report({"event": "continued", "run_id": self.run_id})
                return "continued"
            if run["status"] != "completed":
                self.sleep(self.poll_seconds)
                continue
            if run["conclusion"] not in RETRYABLE and run["conclusion"] != "cancelled":
                self.report({"event": "not_retryable", "conclusion": run["conclusion"]})
                return "not_retryable"
            if run["run_attempt"] >= 51:
                self.report({"event": "platform_limit", "message": "GitHub permits at most 50 reruns per workflow run"})
                return "platform_limit"
            history = self.api.jobs(self.run_id)
            plan = plan_retries(history, self.max_retries)
            # A user may have rerun or cancelled the target while we paginated.
            fresh = self.current()
            if fresh["status"] != "completed" or fresh["run_attempt"] != run["run_attempt"] or fresh["conclusion"] != run["conclusion"]:
                continue
            if run["conclusion"] == "cancelled" and not acquisition_cancelled_run(plan):
                self.report({"event": "finished", "run_id": self.run_id, "conclusion": "cancelled"})
                return "cancelled"
            # Run metadata and job history can become visible at different times.
            # Never issue another POST for the same completed execution.
            stale = (not any(j.get("run_attempt") == run["run_attempt"] for j in history)
                     or (run["conclusion"] == "cancelled"
                         and cancellation_history_incomplete(history, plan, run["run_attempt"]))
                     or any((j["name"], j.get("started_at"), j.get("completed_at")) in requested
                            for j in plan["candidates"]))
            if stale:
                stale_since = self.clock() if stale_since is None else stale_since
                if self.clock() - stale_since >= 180:
                    raise RuntimeError("Job history did not advance; not repeating a rerun POST")
                self.sleep(min(self.poll_seconds, 10))
                continue
            stale_since = None
            if not plan["candidates"]:
                self.report({"event": "budget_exhausted", "run_id": self.run_id,
                             "exhausted": [j["name"] for j in plan["exhausted"]],
                             "ambiguous": plan["ambiguous"], "executions": plan["counts"]})
                return "exhausted"
            eligible = self.api.safe_candidates(run, plan)
            if not eligible:
                self.report({"event": "dependency_budget_limit", "run_id": self.run_id,
                             "message": "Cannot safely rerun these jobs and their dependants within the budget"})
                return "dependency_budget_limit"
            non_success = [job for job in plan["latest"].values()
                           if job["conclusion"] not in ("success", "neutral", "skipped")]
            # Batch only ordinary failures when all have budget. Verified
            # infrastructure cancellations use the explicit single-job API.
            batch = (len(eligible) > 1 and not plan["ambiguous"]
                     and len(non_success) == len(eligible)
                     and all(job["conclusion"] in RETRYABLE for job in eligible))
            selected = eligible if batch else eligible[:1]
            if any(job.get("runner_acquisition_failure") is True for job in selected):
                delay = min(60 * 2 ** (max(plan["counts"][j["name"]] for j in selected) - 1), 240)
                self.report({"event": "runner_capacity_backoff", "seconds": delay,
                             "jobs": [j["name"] for j in selected]})
                self.sleep(delay)
            fresh = self.current()
            if fresh["status"] != "completed" or fresh["run_attempt"] != run["run_attempt"] or fresh["conclusion"] != run["conclusion"]:
                continue
            self.report({"event": "retry_requested", "run_id": self.run_id,
                         "mode": "failed_jobs" if batch else "single_job",
                         "jobs": [{"name": j["name"], "id": j["id"],
                                   "retry": plan["counts"][j["name"]],
                                   "max_retries": self.max_retries} for j in selected]})
            try:
                if batch:
                    self.api.rerun_failed(self.run_id)
                else:
                    self.api.rerun_job(selected[0]["id"])
            except APIError as error:
                if error.status not in (0, 409, 422, 429) and not 500 <= error.status < 600:
                    raise
                self.report({"event": "rerun_response_uncertain", "status": error.status})
            requested.update((j["name"], j.get("started_at"), j.get("completed_at")) for j in selected)
            if not self.wait_for_attempt(run["run_attempt"],
                                         allow_previous_cancelled=run["conclusion"] == "cancelled"):
                return "cancelled"


def parse_run_id(value):
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise argparse.ArgumentTypeError("run-id must be a canonical positive integer")
    return int(value)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", type=parse_run_id, required=True)
    args = parser.parse_args()
    if args.run_id <= 0:
        parser.error("run-id must be positive")
    events = []

    def report(event):
        events.append(event)
        print(json.dumps(event, ensure_ascii=False), flush=True)

    try:
        repo = os.environ["GITHUB_REPOSITORY"]
        api = GitHub(repo, os.environ["GH_TOKEN"])
        Controller(api, repo, args.run_id, report=report).run()
        return 0
    except (APIError, ValueError, RuntimeError, KeyError) as error:
        report({"event": "controller_error", "message": str(error)})
        return 1
    finally:
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            # JSON remains inert even when job names contain Markdown syntax.
            content = json.dumps(events, ensure_ascii=False, indent=2).replace("`", "\\u0060")
            with Path(summary).open("a") as output:
                output.write(f"## Automatic job retries\n\nTarget run: {args.run_id}\n\n```json\n{content}\n```\n")


if __name__ == "__main__":
    sys.exit(main())
