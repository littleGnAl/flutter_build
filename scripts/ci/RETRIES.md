# Automatic test job retries

`retry_failed_jobs.yaml` monitors the full Android/iOS workflow and the standalone
test workflows. After a run completes, it retries failed or timed-out jobs and
verified runner-acquisition cancellations up to
three additional times (four executions including the initial one). Independent
successful jobs are not rerun. GitHub can also rerun downstream dependants of a
selected job; this is the same behavior as the GitHub **Re-run job** operation.
Before requesting a rerun, the controller reads workflow definitions at the
target commit as data, follows `needs` and local reusable workflows, and checks
the execution budgets of all possible dependants. If any dependant has exhausted
its budget or was cancelled, that upstream retry is blocked. Unknown or ambiguous
dependency mappings are not automatically retried.

The controller belongs on the repository's default branch. It uses
`actions: write`; the test workflows retain their existing read-only permissions.
It only checks out controller code from the default branch, never the target
revision, and only accepts manually dispatched, same-repository test workflows
from an explicit allowlist.

## Counting and stopping

- Each job is identified by its complete matrix job name. Names must be unique.
- Budgets are reconstructed from completed execution timestamps. GitHub copies
  untouched jobs into new workflow attempts with new job IDs, and can leave
  unfinished placeholder jobs behind; neither consumes another retry.
- Actual manual reruns and dependent-job executions also consume the budget.
- A job that succeeds is left alone. Manual or unexplained cancellations are
  not resumed. Exhausted failures keep the test run red.
- A cancelled job with no runner and no steps is retried only when its check
  annotations contain GitHub's exact hosted-runner acquisition error. This
  platform failure consumes the same three-retry budget, with 60/120/240-second
  backoff. A cancelled run is eligible only if every latest cancelled job has
  that evidence and no history is ambiguous. These retries use the single-job
  endpoint, preserving independent successful jobs.
- Ambiguous names/timestamps are reported without automatically rerunning them.
- If all ordinary failed jobs have budget, they are retried together. If some
  have exhausted their budget or have a verified infrastructure cancellation,
  remaining eligible jobs are retried individually.
- GitHub's platform cap of 50 reruns per workflow run still applies.

The workflow attempt number is used only to confirm that a rerun was accepted,
not as a per-job counter. A lost POST response is reconciled against the live run
instead of blindly sending the mutation again.

## Long runs and concurrency

One controller per target run is active at a time. It waits for the target round
to finish before requesting another retry. Every four hours it dispatches a new
controller session on the default branch and exits. The continuation reads the
current target state and reconstructs budgets, so no mutable artifact or secret
counter is needed. This avoids relying on `workflow_run` recursively firing for
reruns made with `GITHUB_TOKEN` and accommodates six-hour test jobs.

Cancel the **target test workflow** to stop retries. Cancelling only a controller
stops that session but a later target completion event can start another one.

## Verification

Run `python3 -m unittest discover -s scripts/ci/tests` and actionlint before
deployment. `Verify automatic job retries` is a short manual integration check:
with `failures_before_success: 3`, the probe should fail three times, succeed on
its fourth execution, and leave the independent stable job at one execution.
Using `4` instead verifies that the controller stops after the retry budget is
exhausted and leaves the probe failed. These intentional failures are confined
to the verification workflow.
