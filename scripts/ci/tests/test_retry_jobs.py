import argparse
import base64
import importlib.util
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
import urllib.error


CI = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CI))
spec = importlib.util.spec_from_file_location("retry_jobs", CI / "retry_jobs.py")
retry_jobs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retry_jobs)


def job(job_id=1, name="ios / Simulator (baseline)", attempt=1,
        conclusion="failure", execution=1, **overrides):
    result = {
        "id": job_id,
        "name": name,
        "run_attempt": attempt,
        "status": "completed",
        "conclusion": conclusion,
        "started_at": f"2026-12-02T{execution:02d}:00:00Z",
        "completed_at": f"2026-12-02T{execution:02d}:30:00Z",
        "runner_id": 1000 + execution,
    }
    result.update(overrides)
    return result


def ids(jobs):
    return {item["id"] for item in jobs}


class RetryPlanTest(unittest.TestCase):
    def test_retries_failures_and_timeouts_but_not_other_conclusions(self):
        history = [job(index, name=conclusion, conclusion=conclusion)
                   for index, conclusion in enumerate(
                       ("failure", "timed_out", "success", "cancelled",
                        "neutral", "action_required"), start=1)]

        plan = retry_jobs.plan_retries(history)

        self.assertEqual(ids(plan["candidates"]), {1, 2})
        self.assertEqual(plan["exhausted"], [])
        self.assertEqual(plan["ambiguous"], [])

    def test_allows_three_retries_after_initial_execution(self):
        for executions in range(1, 6):
            history = [job(index, attempt=index, execution=index)
                       for index in range(1, executions + 1)]
            with self.subTest(executions=executions):
                plan = retry_jobs.plan_retries(history, max_retries=3)
                self.assertEqual(plan["counts"][history[0]["name"]], executions)
                self.assertEqual(ids(plan["candidates"]),
                                 {executions} if executions < 4 else set())
                self.assertEqual(ids(plan["exhausted"]),
                                 {executions} if executions >= 4 else set())

    def test_zero_retry_budget_never_schedules_a_retry(self):
        failed = job()
        plan = retry_jobs.plan_retries([failed], max_retries=0)
        self.assertEqual(plan["candidates"], [])
        self.assertEqual(ids(plan["exhausted"]), {failed["id"]})

    def test_global_attempt_number_does_not_consume_each_jobs_budget(self):
        failed = job(attempt=19)
        plan = retry_jobs.plan_retries([failed])
        self.assertEqual(plan["counts"][failed["name"]], 1)
        self.assertEqual(ids(plan["candidates"]), {failed["id"]})

    def test_manual_executions_also_consume_the_retry_budget(self):
        history = [job(index, attempt=attempt, execution=index)
                   for index, attempt in enumerate((1, 4, 9, 15), start=1)]
        plan = retry_jobs.plan_retries(history)
        self.assertEqual(plan["counts"][history[0]["name"]], 4)
        self.assertEqual(plan["candidates"], [])
        self.assertEqual(ids(plan["exhausted"]), {4})

    def test_real_successful_job_clones_do_not_count_as_new_executions(self):
        # GitHub run 46809542590 copied the resolve record into attempt 2
        # with a new id but preserved its execution timestamps and runner.
        original = job(
            143215985973, name="resolve", conclusion="success",
            started_at="2026-12-02T04:23:51Z",
            completed_at="2026-12-02T04:24:40Z", runner_id=1000002460)
        clone = {**original, "id": 143297042117, "run_attempt": 2}
        plan = retry_jobs.plan_retries([clone, original])
        self.assertEqual(plan["counts"], {"resolve": 1})
        self.assertEqual(plan["latest"]["resolve"]["id"], clone["id"])
        self.assertEqual(plan["candidates"], [])
        self.assertEqual(plan["ambiguous"], [])

    def test_failed_clones_do_not_exhaust_budget_or_select_stale_job_id(self):
        original = job()
        clones = [{**original, "id": attempt, "run_attempt": attempt}
                  for attempt in (1, 2, 3, 4, 5)]
        plan = retry_jobs.plan_retries(list(reversed(clones)))
        self.assertEqual(plan["counts"][original["name"]], 1)
        self.assertEqual(ids(plan["candidates"]), {5})

    def test_latest_success_replaces_an_earlier_failure(self):
        name = "ios / Simulator (Mac uiscene_plugin_lifecycle_test_ios, baseline Engine)"
        failed = job(
            143216465830, name=name,
            started_at="2026-12-02T06:32:19Z",
            completed_at="2026-12-02T07:16:24Z", runner_id=1000002524)
        succeeded = job(
            143297045381, name=name, attempt=2, conclusion="success",
            started_at="2026-12-02T07:34:50Z",
            completed_at="2026-12-02T08:19:47Z", runner_id=1000002534)
        plan = retry_jobs.plan_retries([succeeded, failed])
        self.assertEqual(plan["counts"][name], 2)
        self.assertEqual(plan["latest"][name]["id"], succeeded["id"])
        self.assertEqual(plan["candidates"], [])

    def test_real_queued_orphans_do_not_hide_the_terminal_result(self):
        failed = job(143216465830)
        orphan = job(
            143297044923, attempt=2, status="queued", conclusion=None,
            started_at="2026-12-02T07:34:34Z", completed_at=None,
            runner_id=None)
        running_orphan = {**orphan, "id": 143297045034,
                          "status": "in_progress"}
        plan = retry_jobs.plan_retries([failed, orphan, running_orphan])
        self.assertEqual(plan["counts"][failed["name"]], 1)
        self.assertEqual(ids(plan["candidates"]), {failed["id"]})
        self.assertEqual(plan["ambiguous"], [])

    def test_records_without_a_conclusion_do_not_consume_budget(self):
        failed = job()
        ignored = [job(2, attempt=2, execution=2, conclusion=None)]
        plan = retry_jobs.plan_retries([failed, *ignored])
        self.assertEqual(plan["counts"][failed["name"]], 1)
        self.assertEqual(ids(plan["candidates"]), {failed["id"]})

    def test_latest_skipped_job_does_not_retry_an_earlier_failure(self):
        failed = job()
        skipped = job(2, attempt=2, execution=2, conclusion="skipped")
        plan = retry_jobs.plan_retries([skipped, failed])
        self.assertEqual(plan["counts"][failed["name"]], 1)
        self.assertEqual(plan["latest"][failed["name"]]["id"], skipped["id"])
        self.assertEqual(plan["candidates"], [])

    def test_terminal_result_without_completion_timestamp_fails_closed(self):
        failed = job()
        incomplete = job(2, attempt=2, execution=2, completed_at=None)
        plan = retry_jobs.plan_retries([failed, incomplete])
        self.assertEqual(plan["counts"][failed["name"]], 1)
        self.assertEqual(set(plan["ambiguous"]), {failed["name"]})
        self.assertEqual(plan["candidates"], [])

    def test_cancelled_latest_execution_is_not_automatically_retried(self):
        failed = job()
        cancelled = job(2, attempt=2, execution=2, conclusion="cancelled")
        plan = retry_jobs.plan_retries([cancelled, failed])
        self.assertEqual(plan["counts"][failed["name"]], 2)
        self.assertEqual(plan["candidates"], [])
        self.assertEqual(plan["exhausted"], [])

    def test_same_attempt_duplicate_name_is_ambiguous(self):
        failed = job()
        collision = job(2, execution=2)
        safe = job(3, name="android / golden")
        plan = retry_jobs.plan_retries([failed, collision, safe])
        self.assertEqual(set(plan["ambiguous"]), {failed["name"]})
        self.assertEqual(ids(plan["candidates"]), {safe["id"]})

    def test_same_execution_on_different_runners_is_ambiguous(self):
        failed = job()
        collision = {**failed, "id": 2, "run_attempt": 2,
                     "runner_id": failed["runner_id"] + 1}
        plan = retry_jobs.plan_retries([failed, collision])
        self.assertEqual(set(plan["ambiguous"]), {failed["name"]})
        self.assertEqual(plan["candidates"], [])

    def test_missing_runner_id_does_not_make_a_clone_ambiguous(self):
        failed = job(runner_id=None)
        clone = {**failed, "id": 2, "run_attempt": 2, "runner_id": 1234}
        plan = retry_jobs.plan_retries([failed, clone])
        self.assertEqual(plan["counts"][failed["name"]], 1)
        self.assertEqual(plan["ambiguous"], [])
        self.assertEqual(ids(plan["candidates"]), {2})

    def test_missing_runner_in_first_record_does_not_hide_later_collision(self):
        failed = job(runner_id=None)
        clone = {**failed, "id": 2, "run_attempt": 2, "runner_id": 1234}
        collision = {**failed, "id": 3, "run_attempt": 3, "runner_id": 5678}
        for history in ([failed, clone, collision], [collision, failed, clone]):
            with self.subTest(ids=ids(history)):
                plan = retry_jobs.plan_retries(history)
                self.assertEqual(set(plan["ambiguous"]), {failed["name"]})
                self.assertEqual(plan["candidates"], [])

    def test_completed_infrastructure_failures_without_start_are_bounded(self):
        history = [job(index, attempt=index, execution=index,
                       started_at=None, runner_id=None)
                   for index in range(1, 5)]
        plan = retry_jobs.plan_retries(history)
        self.assertEqual(plan["counts"][history[0]["name"]], 4)
        self.assertEqual(plan["candidates"], [])
        self.assertEqual(ids(plan["exhausted"]), {4})

    def test_budget_is_independent_for_each_matrix_job(self):
        history = [job(index, name="ios", attempt=index, execution=index)
                   for index in range(1, 5)]
        history += [job(10, name="android", attempt=4)]
        plan = retry_jobs.plan_retries(history)
        self.assertEqual(plan["counts"], {"ios": 4, "android": 1})
        self.assertEqual(ids(plan["candidates"]), {10})
        self.assertEqual(ids(plan["exhausted"]), {4})


REPOSITORY = "littleGnAl/flutter_build"
RUN_ID = 46809542590


def workflow_run(attempt=1, status="completed", conclusion="failure", **overrides):
    result = {
        "id": RUN_ID,
        "repository": {"full_name": REPOSITORY},
        "head_repository": {"full_name": REPOSITORY},
        "event": "workflow_dispatch",
        "path": ".github/workflows/test_all.yaml",
        "status": status,
        "conclusion": conclusion,
        "run_attempt": attempt,
    }
    result.update(overrides)
    return result


class FakeClock:
    def __init__(self):
        self.now = 0
        self.sleeps = []
        self.on_sleep = None

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep:
            self.on_sleep()


class FakeAPI:
    def __init__(self, state=None, history=None):
        self.state = state if state is not None else workflow_run()
        self.history = history if history is not None else [job()]
        self.mutations = []
        self.history_reads = 0
        self.on_jobs = None
        self.on_rerun = self.finish_successfully

    def get_run(self, run_id):
        assert run_id == RUN_ID
        return self.state.copy()

    def jobs(self, run_id):
        assert run_id == RUN_ID
        self.history_reads += 1
        result = list(self.history)
        if self.on_jobs:
            self.on_jobs()
        return result

    def safe_candidates(self, run, plan):
        return plan["candidates"]

    def finish_successfully(self):
        self.state = workflow_run(self.state["run_attempt"] + 1,
                                  conclusion="success")

    def rerun_job(self, job_id):
        self.mutations.append(("job", job_id))
        self.on_rerun()

    def rerun_failed(self, run_id):
        self.mutations.append(("failed", run_id))
        self.on_rerun()

    def continue_controller(self, run_id):
        self.mutations.append(("continue", run_id))


class RetryControllerTest(unittest.TestCase):
    def controller(self, api, clock=None, **options):
        clock = clock or FakeClock()
        return retry_jobs.Controller(
            api, REPOSITORY, RUN_ID, clock=clock, sleep=clock.sleep,
            poll_seconds=10, report=lambda event: None, **options)

    def test_success_and_cancellation_stop_without_reading_history(self):
        for conclusion in ("success", "cancelled"):
            with self.subTest(conclusion=conclusion):
                api = FakeAPI(workflow_run(conclusion=conclusion))
                self.assertEqual(self.controller(api).run(), conclusion)
                self.assertEqual(api.history_reads, 0)
                self.assertEqual(api.mutations, [])

    def test_waits_for_whole_run_before_retrying_failed_jobs(self):
        api = FakeAPI(workflow_run(status="in_progress", conclusion=None))
        clock = FakeClock()
        clock.on_sleep = lambda: setattr(api, "state", workflow_run(conclusion="cancelled"))
        self.assertEqual(self.controller(api, clock).run(), "cancelled")
        self.assertEqual(clock.sleeps, [10])
        self.assertEqual(api.history_reads, 0)
        self.assertEqual(api.mutations, [])

    def test_rechecks_cancellation_after_reading_job_history(self):
        api = FakeAPI()
        api.on_jobs = lambda: setattr(api, "state", workflow_run(conclusion="cancelled"))
        self.assertEqual(self.controller(api).run(), "cancelled")
        self.assertEqual(api.mutations, [])

    def test_manual_rerun_during_history_read_prevents_stale_retry(self):
        api = FakeAPI()
        api.on_jobs = lambda: setattr(api, "state", workflow_run(2, conclusion="success"))
        self.assertEqual(self.controller(api).run(), "success")
        self.assertEqual(api.mutations, [])

    def test_retry_loop_stops_after_three_additional_failed_executions(self):
        api = FakeAPI()

        def fail_again():
            attempt = api.state["run_attempt"] + 1
            api.state = workflow_run(attempt)
            api.history.append(job(attempt, attempt=attempt, execution=attempt))

        api.on_rerun = fail_again
        self.assertEqual(self.controller(api).run(), "exhausted")
        self.assertEqual(api.mutations, [("job", 1), ("job", 2), ("job", 3)])
        self.assertEqual(api.state["run_attempt"], 4)

    def test_batches_failures_when_every_failed_job_has_budget(self):
        api = FakeAPI(history=[job(1, name="ios"), job(2, name="android")])
        self.assertEqual(self.controller(api).run(), "success")
        self.assertEqual(api.mutations, [("failed", RUN_ID)])

    def test_does_not_batch_an_exhausted_job_with_an_eligible_job(self):
        history = [job(index, name="ios", attempt=index, execution=index)
                   for index in range(1, 5)]
        history.append(job(10, name="android", attempt=4))
        api = FakeAPI(workflow_run(4), history)
        self.assertEqual(self.controller(api).run(), "success")
        self.assertEqual(api.mutations, [("job", 10)])

    def test_dependency_budget_can_block_an_otherwise_eligible_job(self):
        api = FakeAPI()
        api.safe_candidates = lambda run, plan: []
        self.assertEqual(self.controller(api).run(), "dependency_budget_limit")
        self.assertEqual(api.mutations, [])

    def test_batch_does_not_include_failure_blocked_by_dependency_budget(self):
        api = FakeAPI(history=[job(1, name="ios"), job(2, name="android")])
        api.safe_candidates = lambda run, plan: [item for item in plan["candidates"]
                                                if item["id"] == 2]
        self.assertEqual(self.controller(api).run(), "success")
        self.assertEqual(api.mutations, [("job", 2)])

    def test_cancellation_during_dependency_check_prevents_mutation(self):
        api = FakeAPI()

        def candidates(run, plan):
            api.state = workflow_run(conclusion="cancelled")
            return plan["candidates"]

        api.safe_candidates = candidates
        self.assertEqual(self.controller(api).run(), "cancelled")
        self.assertEqual(api.mutations, [])

    def test_uncertain_post_waits_for_new_attempt_without_duplicate_request(self):
        api = FakeAPI()
        clock = FakeClock()

        def uncertain_post():
            raise retry_jobs.APIError(502, "Response was lost")

        def publish_new_attempt():
            if len(clock.sleeps) == 2:
                api.state = workflow_run(2, conclusion="success")

        api.on_rerun = uncertain_post
        clock.on_sleep = publish_new_attempt
        self.assertEqual(self.controller(api, clock).run(), "success")
        self.assertEqual(api.mutations, [("job", 1)])
        self.assertEqual(clock.sleeps, [10, 10])

    def test_unconfirmed_post_fails_closed_instead_of_posting_again(self):
        api = FakeAPI()
        clock = FakeClock()

        def uncertain_post():
            raise retry_jobs.APIError(0, "Network response was lost")

        api.on_rerun = uncertain_post
        with self.assertRaisesRegex(RuntimeError, "newer attempt could not be confirmed"):
            self.controller(api, clock).run()
        self.assertEqual(api.mutations, [("job", 1)])
        self.assertEqual(clock.now, 180)

    def test_successful_post_also_waits_for_fresh_attempt_before_replanning(self):
        api = FakeAPI()
        clock = FakeClock()
        api.on_rerun = lambda: None
        clock.on_sleep = lambda: setattr(api, "state", workflow_run(2, conclusion="success"))
        self.assertEqual(self.controller(api, clock).run(), "success")
        self.assertEqual(api.mutations, [("job", 1)])
        self.assertEqual(clock.sleeps, [10])

    def test_waits_for_job_history_to_catch_up_with_run_attempt(self):
        api = FakeAPI(workflow_run(2), [job()])
        clock = FakeClock()
        clock.on_sleep = lambda: setattr(api, "history", [
            job(), job(2, attempt=2, execution=2)])
        self.assertEqual(self.controller(api, clock).run(), "success")
        self.assertEqual(api.mutations, [("job", 2)])
        self.assertGreaterEqual(len(clock.sleeps), 1)

    def test_stale_job_history_never_authorizes_a_retry(self):
        api = FakeAPI(workflow_run(2), [job()])
        clock = FakeClock()
        with self.assertRaises(RuntimeError):
            self.controller(api, clock).run()
        self.assertEqual(api.mutations, [])
        self.assertGreaterEqual(clock.now, 180)
        self.assertLessEqual(clock.now, 190)

    def test_new_attempt_clone_cannot_repeat_a_requested_execution(self):
        original = job()
        api = FakeAPI(history=[original])
        clock = FakeClock()

        def publish_only_clone():
            attempt = api.state["run_attempt"] + 1
            api.state = workflow_run(attempt)
            api.history.append({**original, "id": attempt,
                                "run_attempt": attempt})

        api.on_rerun = publish_only_clone
        with self.assertRaises(RuntimeError):
            self.controller(api, clock).run()
        self.assertEqual(api.mutations, [("job", 1)])
        self.assertGreaterEqual(clock.now, 180)
        self.assertLessEqual(clock.now, 190)

    def test_actual_new_execution_after_clone_may_use_remaining_budget(self):
        original = job()
        api = FakeAPI(history=[original])
        clock = FakeClock()

        def rerun():
            if len(api.mutations) == 1:
                api.state = workflow_run(2)
                api.history = [original, {**original, "id": 2, "run_attempt": 2}]
            else:
                api.finish_successfully()

        api.on_rerun = rerun
        clock.on_sleep = lambda: setattr(api, "history", [
            original, job(3, attempt=2, execution=2)])
        self.assertEqual(self.controller(api, clock).run(), "success")
        self.assertEqual(api.mutations, [("job", 1), ("job", 3)])
        self.assertGreaterEqual(len(clock.sleeps), 1)

    def test_cancellation_while_confirming_post_stops_the_controller(self):
        api = FakeAPI()
        api.on_rerun = lambda: setattr(api, "state", workflow_run(conclusion="cancelled"))
        self.assertEqual(self.controller(api).run(), "cancelled")
        self.assertEqual(api.mutations, [("job", 1)])

    def test_forbidden_post_does_not_wait_or_repeat(self):
        api = FakeAPI()
        clock = FakeClock()

        def forbidden():
            raise retry_jobs.APIError(403, "Forbidden")

        api.on_rerun = forbidden
        with self.assertRaises(retry_jobs.APIError):
            self.controller(api, clock).run()
        self.assertEqual(api.mutations, [("job", 1)])
        self.assertEqual(clock.sleeps, [])

    def test_long_running_target_continues_in_a_new_controller_session(self):
        api = FakeAPI(workflow_run(status="in_progress", conclusion=None))
        self.assertEqual(self.controller(api, session_seconds=0).run(), "continued")
        self.assertEqual(api.mutations, [("continue", RUN_ID)])
        self.assertEqual(api.history_reads, 0)

    def test_new_controller_session_reconstructs_exhausted_budget(self):
        api = FakeAPI(workflow_run(8), [
            job(index, attempt=index * 2, execution=index)
            for index in range(1, 5)])
        self.assertEqual(self.controller(api).run(), "exhausted")
        self.assertEqual(api.mutations, [])

    def test_github_platform_limit_stops_retrying(self):
        api = FakeAPI(workflow_run(51))
        self.assertEqual(self.controller(api).run(), "platform_limit")
        self.assertEqual(api.mutations, [])

    def test_only_trusted_manually_dispatched_test_runs_are_eligible(self):
        invalid = [
            {"id": RUN_ID + 1},
            {"repository": {"full_name": "other/repository"}},
            {"head_repository": {"full_name": "fork/flutter_build"}},
            {"head_repository": None},
            {"event": "pull_request"},
            {"path": ".github/workflows/deploy.yaml"},
        ]
        for overrides in invalid:
            with self.subTest(overrides=overrides):
                api = FakeAPI(workflow_run(**overrides))
                with self.assertRaises(ValueError):
                    self.controller(api).run()
                self.assertEqual(api.mutations, [])


class RetryGitHubAPITest(unittest.TestCase):
    def test_dependency_workflow_is_loaded_at_immutable_sha_and_cached(self):
        api = retry_jobs.GitHub(REPOSITORY, "test-token")
        source = """name: Test Flutter Android and iOS
on: workflow_dispatch
jobs:
  ios:
    name: iOS unit tests
    runs-on: ubuntu-latest
    steps:
      - run: exit 1
"""
        api.request = Mock(return_value={
            "encoding": "base64",
            "content": base64.b64encode(source.encode()).decode(),
        })
        run = workflow_run(head_sha="a" * 40)
        plan = retry_jobs.plan_retries([job(name="iOS unit tests")])
        self.assertEqual(ids(api.safe_candidates(run, plan)), {1})
        self.assertEqual(ids(api.safe_candidates(run, plan)), {1})
        api.request.assert_called_once_with(
            "GET", "/contents/.github/workflows/test_all.yaml?ref=" + "a" * 40)

    def test_dependency_workflow_rejects_mutable_or_invalid_revision(self):
        for sha in ("main", "a" * 39, "a" * 41, "../main"):
            with self.subTest(sha=sha):
                api = retry_jobs.GitHub(REPOSITORY, "test-token")
                api.request = Mock()
                plan = retry_jobs.plan_retries([job(name="ios")])
                with self.assertRaises(ValueError):
                    api.safe_candidates(workflow_run(head_sha=sha), plan)
                api.request.assert_not_called()

    def test_history_is_paginated_using_filter_all(self):
        api = retry_jobs.GitHub(REPOSITORY, "test-token")
        first = [job(index, name=f"matrix-{index}") for index in range(1, 101)]
        last = [job(101, name="last-matrix")]
        api.request = Mock(side_effect=[{"jobs": first}, {"jobs": last}])
        self.assertEqual(api.jobs(RUN_ID), first + last)
        self.assertEqual(api.request.call_args_list[0].args, (
            "GET", f"/actions/runs/{RUN_ID}/jobs?filter=all&per_page=100&page=1"))
        self.assertEqual(api.request.call_args_list[1].args, (
            "GET", f"/actions/runs/{RUN_ID}/jobs?filter=all&per_page=100&page=2"))

    def test_transient_get_failure_retries(self):
        sleep = Mock()
        api = retry_jobs.GitHub(REPOSITORY, "test-token", sleep=sleep)
        response = io.BytesIO(json.dumps({"status": "completed"}).encode())
        with patch.object(retry_jobs.urllib.request, "urlopen", side_effect=[
                urllib.error.URLError("temporary failure"), response]) as request:
            self.assertEqual(api.request("GET", "/actions/runs/1"),
                             {"status": "completed"})
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once()

    def test_post_network_failure_is_never_blindly_retried(self):
        sleep = Mock()
        api = retry_jobs.GitHub(REPOSITORY, "test-token", sleep=sleep)
        with patch.object(retry_jobs.urllib.request, "urlopen", side_effect=
                          urllib.error.URLError("response lost")) as request:
            with self.assertRaises(retry_jobs.APIError):
                api.rerun_job(1)
        self.assertEqual(request.call_count, 1)
        sleep.assert_not_called()

    def test_continuation_dispatches_controller_from_default_branch(self):
        api = retry_jobs.GitHub(REPOSITORY, "test-token")
        api.request = Mock(side_effect=[{"default_branch": "main"}, {}])
        api.continue_controller(RUN_ID)
        self.assertEqual(api.request.call_args_list[1].args, (
            "POST", "/actions/workflows/retry_failed_jobs.yaml/dispatches",
            {"ref": "main", "inputs": {"run_id": str(RUN_ID)}}))

    def test_continuation_retries_transient_repository_and_dispatch_failures(self):
        sleep = Mock()
        api = retry_jobs.GitHub(REPOSITORY, "test-token", sleep=sleep)
        repo = io.BytesIO(json.dumps({"default_branch": "main"}).encode())
        with patch.object(retry_jobs.urllib.request, "urlopen", side_effect=[
                urllib.error.URLError("temporary repository lookup failure"),
                repo,
                urllib.error.URLError("dispatch response lost"),
                io.BytesIO(b"")]) as request:
            api.continue_controller(RUN_ID)
        methods = [call.args[0].get_method() for call in request.call_args_list]
        self.assertEqual(methods, ["GET", "GET", "POST", "POST"])
        self.assertEqual(sleep.call_count, 2)

    def test_continuation_dispatch_retry_budget_is_bounded(self):
        sleep = Mock()
        api = retry_jobs.GitHub(REPOSITORY, "test-token", sleep=sleep)
        posts = []

        def urlopen(request, **kwargs):
            if request.get_method() == "GET":
                return io.BytesIO(json.dumps({"default_branch": "main"}).encode())
            posts.append(request)
            raise urllib.error.URLError("dispatch unavailable")

        with patch.object(retry_jobs.urllib.request, "urlopen", side_effect=urlopen):
            with self.assertRaises(retry_jobs.APIError):
                api.continue_controller(RUN_ID)
        self.assertGreater(len(posts), 1)
        self.assertLessEqual(len(posts), 5)
        self.assertEqual(sleep.call_count, len(posts) - 1)


class RetryRunIDTest(unittest.TestCase):
    def test_parses_canonical_positive_decimal_run_ids(self):
        for value in ("1", "46809542590"):
            with self.subTest(value=value):
                self.assertEqual(retry_jobs.parse_run_id(value), int(value))

    def test_rejects_noncanonical_or_nonascii_run_ids(self):
        invalid = ("", "0", "-1", "+1", " 1", "1 ", "01", "1.0", "1e2",
                   "1_000", "１２３", "12\n", "$(id)", "1/2")
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises((ValueError, argparse.ArgumentTypeError)):
                    retry_jobs.parse_run_id(value)


if __name__ == "__main__":
    unittest.main()
