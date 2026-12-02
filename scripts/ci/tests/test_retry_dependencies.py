"""Dependency-closure checks for the jobs GitHub can rerun together."""

from pathlib import Path
import sys
import textwrap
import unittest


CI = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CI))
from retry_dependencies import safe_candidates


WORKFLOW = ".github/workflows/root.yaml"


def job(name, *, conclusion="failure", job_id=1):
    return {"id": job_id, "name": name, "status": "completed",
            "conclusion": conclusion}


class RetryDependenciesTest(unittest.TestCase):
    def choose(self, source, jobs, counts, candidates=None, *, files=None,
               max_executions=4, ambiguous_names=()):
        workflows = {WORKFLOW: textwrap.dedent(source)}
        workflows.update({path: textwrap.dedent(value)
                          for path, value in (files or {}).items()})
        latest = {item["name"]: item for item in jobs}
        if candidates is None:
            candidates = [item for item in jobs
                          if item["conclusion"] in {"failure", "timed_out"}]
        return safe_candidates(
            WORKFLOW, workflows.__getitem__, latest, counts, candidates,
            max_executions=max_executions, ambiguous_names=ambiguous_names)

    def test_allows_upstream_when_every_downstream_job_has_budget(self):
        upstream, downstream = job("a"), job("b", conclusion="success")
        chosen = self.choose("""
            jobs:
              a: {runs-on: ubuntu-latest}
              b: {needs: a, runs-on: ubuntu-latest}
        """, [upstream, downstream], {"a": 3, "b": 3})
        self.assertEqual(chosen, [upstream])
        self.assertIs(chosen[0], upstream)

    def test_exhausted_downstream_blocks_upstream_even_if_successful(self):
        upstream, downstream = job("a"), job("b", conclusion="success")
        self.assertEqual(self.choose("""
            jobs:
              a: {runs-on: ubuntu-latest}
              b: {needs: a, runs-on: ubuntu-latest}
        """, [upstream, downstream], {"a": 1, "b": 4}), [])

    def test_transitive_downstream_budget_is_checked(self):
        jobs = [job("a"), job("b"), job("c", conclusion="success")]
        self.assertEqual(self.choose("""
            jobs:
              a: {runs-on: ubuntu-latest}
              b: {needs: [a], runs-on: ubuntu-latest}
              c: {needs: [b], runs-on: ubuntu-latest}
        """, jobs, {"a": 1, "b": 1, "c": 4}), [])

    def test_cancelled_downstream_blocks_upstream(self):
        upstream, downstream = job("a"), job("b", conclusion="cancelled")
        self.assertEqual(self.choose("""
            jobs:
              a: {runs-on: ubuntu-latest}
              b: {needs: a, runs-on: ubuntu-latest}
        """, [upstream, downstream], {"a": 1, "b": 1}), [])

    def test_verified_runner_acquisition_cancellation_is_retryable_within_budget(self):
        candidate = job("a", conclusion="cancelled")
        candidate["runner_acquisition_failure"] = True
        source = "jobs:\n  a: {runs-on: ubuntu-latest}\n"
        self.assertEqual(self.choose(source, [candidate], {"a": 3},
                                     [candidate]), [candidate])
        self.assertEqual(self.choose(source, [candidate], {"a": 4},
                                     [candidate]), [])

    def test_verified_runner_acquisition_downstream_still_obeys_budget(self):
        upstream, downstream = job("a"), job("b", conclusion="cancelled")
        downstream["runner_acquisition_failure"] = True
        source = """
            jobs:
              a: {runs-on: ubuntu-latest}
              b: {needs: a, runs-on: ubuntu-latest}
        """
        self.assertEqual(self.choose(source, [upstream, downstream],
                                     {"a": 1, "b": 3}), [upstream])
        self.assertEqual(self.choose(source, [upstream, downstream],
                                     {"a": 1, "b": 4}), [])

    def test_unverified_runner_acquisition_flag_does_not_allow_cancellation(self):
        upstream, downstream = job("a"), job("b", conclusion="cancelled")
        source = """
            jobs:
              a: {runs-on: ubuntu-latest}
              b: {needs: a, runs-on: ubuntu-latest}
        """
        for flag in (None, False, "true"):
            with self.subTest(flag=flag):
                downstream["runner_acquisition_failure"] = flag
                self.assertEqual(self.choose(source, [upstream, downstream],
                                             {"a": 1, "b": 1}), [])

    def test_ambiguous_downstream_blocks_upstream(self):
        upstream, downstream = job("a"), job("b", conclusion="success")
        self.assertEqual(self.choose("""
            jobs:
              a: {runs-on: ubuntu-latest}
              b: {needs: a, runs-on: ubuntu-latest}
        """, [upstream, downstream], {"a": 1, "b": 1},
            ambiguous_names={"b"}), [])

    def test_ambiguous_downstream_missing_from_latest_still_blocks_upstream(self):
        upstream = job("a")
        self.assertEqual(self.choose("""
            jobs:
              a: {runs-on: ubuntu-latest}
              b: {needs: a, runs-on: ubuntu-latest}
        """, [upstream], {"a": 1}, ambiguous_names={"b"}), [])

    def test_unknown_ambiguous_name_missing_from_latest_blocks_nonleaf(self):
        upstream = job("a")
        downstream = job("b", conclusion="success")
        self.assertEqual(self.choose("""
            jobs:
              a: {runs-on: ubuntu-latest}
              b: {needs: a, runs-on: ubuntu-latest}
        """, [upstream, downstream], {"a": 1, "b": 1},
            ambiguous_names={"unknown historical job"}), [])

    def test_candidate_itself_must_be_below_budget_and_not_cancelled_or_ambiguous(self):
        source = "jobs:\n  a: {runs-on: ubuntu-latest}\n"
        for conclusion, count, ambiguous in (
                ("failure", 4, ()), ("cancelled", 1, ()),
                ("failure", 1, {"a"})):
            with self.subTest(conclusion=conclusion, count=count,
                              ambiguous=ambiguous):
                candidate = job("a", conclusion=conclusion)
                self.assertEqual(self.choose(
                    source, [candidate], {"a": count}, [candidate],
                    ambiguous_names=ambiguous), [])

    def test_custom_execution_limit_applies_to_dependency_closure(self):
        upstream, downstream = job("a"), job("b", conclusion="success")
        self.assertEqual(self.choose("""
            jobs:
              a: {runs-on: ubuntu-latest}
              b: {needs: a, runs-on: ubuntu-latest}
        """, [upstream, downstream], {"a": 1, "b": 2},
            max_executions=2), [])

    def test_skipped_downstream_can_have_no_completed_execution_count(self):
        upstream, downstream = job("a"), job("b", conclusion="skipped")
        self.assertEqual(self.choose("""
            jobs:
              a: {runs-on: ubuntu-latest}
              b: {needs: a, runs-on: ubuntu-latest}
        """, [upstream, downstream], {"a": 1}), [upstream])

    def test_exhausted_upstream_and_independent_job_do_not_block_leaf(self):
        ancestor = job("a", conclusion="success")
        leaf = job("b")
        other = job("independent", conclusion="cancelled")
        self.assertEqual(self.choose("""
            jobs:
              a: {runs-on: ubuntu-latest}
              b: {needs: a, runs-on: ubuntu-latest}
              independent: {runs-on: ubuntu-latest}
        """, [ancestor, leaf, other], {"a": 4, "b": 1, "independent": 4}),
            [leaf])

    def test_duplicate_display_names_are_not_a_unique_definition_match(self):
        candidate = job("Shared display")
        self.assertEqual(self.choose("""
            jobs:
              a: {name: Shared display, runs-on: ubuntu-latest}
              b: {name: Shared display, runs-on: ubuntu-latest}
        """, [candidate], {candidate["name"]: 1}), [])

    def test_overlapping_expression_templates_are_ambiguous(self):
        candidate = job("Build linux")
        self.assertEqual(self.choose("""
            jobs:
              a:
                name: Build ${{ matrix.platform }}
                runs-on: ubuntu-latest
              b:
                name: Build ${{ matrix.variant }}
                runs-on: ubuntu-latest
        """, [candidate], {candidate["name"]: 1}), [])

    def test_expression_name_preserves_literal_punctuation(self):
        name = "Simulator (Mac uiscene_plugin_lifecycle_test_ios, baseline Engine)"
        candidate = job(name)
        self.assertEqual(self.choose("""
            jobs:
              simulator:
                name: Simulator (${{ matrix.source_target }}, baseline Engine)
                runs-on: macos-15
        """, [candidate], {name: 1}), [candidate])

    def test_default_job_id_matches_optional_matrix_suffix(self):
        for name in ("unit", "unit (linux, 3.11)"):
            with self.subTest(name=name):
                candidate = job(name)
                self.assertEqual(self.choose("""
                    jobs:
                      unit:
                        runs-on: ubuntu-latest
                        strategy:
                          matrix: {os: [linux], python: ['3.11']}
                """, [candidate], {name: 1}), [candidate])

    def test_default_matrix_name_truncated_before_closing_parenthesis_matches(self):
        name = "unit (linux, long matrix value..."
        candidate = job(name)
        self.assertEqual(self.choose("""
            jobs:
              unit:
                runs-on: ubuntu-latest
                strategy:
                  matrix: ${{ fromJSON(needs.resolve.outputs.matrix) }}
        """, [candidate], {name: 1}), [candidate])

    def test_matrix_upstream_checks_every_possible_downstream_instance(self):
        upstream = job("build (linux)")
        downstream = [job("Test linux", conclusion="success"),
                      job("Test macos", conclusion="success")]
        self.assertEqual(self.choose("""
            jobs:
              build:
                runs-on: ubuntu-latest
                strategy: {matrix: {os: [linux, macos]}}
              test:
                name: Test ${{ matrix.os }}
                needs: build
                runs-on: ubuntu-latest
                strategy: {matrix: {os: [linux, macos]}}
        """, [upstream, *downstream],
            {"build (linux)": 1, "Test linux": 1, "Test macos": 4}), [])

    def test_matrix_siblings_do_not_share_a_single_job_retry_budget(self):
        selected = job("test (linux)")
        for conclusion, count in (("success", 4), ("cancelled", 1)):
            with self.subTest(conclusion=conclusion, count=count):
                sibling = job("test (macos)", conclusion=conclusion)
                self.assertEqual(self.choose("""
                    jobs:
                      test:
                        runs-on: ubuntu-latest
                        strategy: {matrix: {os: [linux, macos]}}
                """, [selected, sibling],
                    {selected["name"]: 1, sibling["name"]: count},
                    [selected]), [selected])

    def test_ambiguous_matrix_sibling_missing_from_latest_does_not_block_leaf(self):
        selected = job("test (linux)")
        self.assertEqual(self.choose("""
            jobs:
              test:
                runs-on: ubuntu-latest
                strategy: {matrix: {os: [linux, macos]}}
        """, [selected], {selected["name"]: 1},
            ambiguous_names={"test (macos)"}), [selected])

    def test_unknown_job_display_name_fails_closed(self):
        unknown = job("not a job in the workflow")
        self.assertEqual(self.choose("""
            jobs:
              a: {runs-on: ubuntu-latest}
        """, [unknown], {unknown["name"]: 1}), [])

    def test_unknown_historical_row_does_not_block_a_known_leaf(self):
        leaf = job("leaf")
        unknown = job("unknown historical job", conclusion="cancelled")
        self.assertEqual(self.choose("""
            jobs:
              leaf: {runs-on: ubuntu-latest}
        """, [leaf, unknown], {"leaf": 1, unknown["name"]: 4}), [leaf])

    def test_unknown_historical_row_blocks_a_nonleaf_candidate(self):
        upstream = job("upstream")
        downstream = job("downstream", conclusion="success")
        unknown = job("unknown historical job", conclusion="cancelled")
        self.assertEqual(self.choose("""
            jobs:
              upstream: {runs-on: ubuntu-latest}
              downstream: {needs: upstream, runs-on: ubuntu-latest}
        """, [upstream, downstream, unknown],
            {"upstream": 1, "downstream": 1, unknown["name"]: 4}), [])

    def test_reusable_child_propagates_to_caller_downstream_jobs(self):
        child = job("Build suite / compile")
        publish = job("publish", conclusion="success")
        source = """
            jobs:
              bundle:
                name: Build suite
                uses: ./.github/workflows/child.yaml
              publish:
                needs: bundle
                runs-on: ubuntu-latest
        """
        files = {".github/workflows/child.yaml": """
            jobs:
              compile: {runs-on: ubuntu-latest}
        """}
        self.assertEqual(self.choose(source, [child, publish],
                                     {child["name"]: 1, "publish": 4},
                                     files=files), [])
        self.assertEqual(self.choose(source, [child, publish],
                                     {child["name"]: 1, "publish": 3},
                                     files=files), [child])

    def test_nested_local_reusable_workflows_use_full_display_path(self):
        candidate = job("outer / inner / Build (linux)")
        files = {
            ".github/workflows/child.yaml": """
                jobs:
                  inner: {uses: ./.github/workflows/grandchild.yaml}
            """,
            ".github/workflows/grandchild.yaml": """
                jobs:
                  leaf:
                    name: Build (${{ matrix.os }})
                    runs-on: ubuntu-latest
            """,
        }
        self.assertEqual(self.choose("""
            jobs:
              outer: {uses: ./.github/workflows/child.yaml}
        """, [candidate], {candidate["name"]: 1}, files=files), [candidate])

    def test_reusable_child_keeps_its_internal_dependencies(self):
        upstream = job("suite / compile")
        downstream = job("suite / test", conclusion="cancelled")
        self.assertEqual(self.choose("""
            jobs:
              suite: {uses: ./.github/workflows/child.yaml}
        """, [upstream, downstream],
            {upstream["name"]: 1, downstream["name"]: 1}, files={
                ".github/workflows/child.yaml": """
                    jobs:
                      compile: {runs-on: ubuntu-latest}
                      test: {needs: compile, runs-on: ubuntu-latest}
                """,
            }), [])

    def test_external_reusable_workflow_fails_closed(self):
        candidate = job("external / test")
        with self.assertRaises(ValueError):
            self.choose("""
                jobs:
                  external:
                    uses: other/repository/.github/workflows/ci.yaml@main
            """, [candidate], {candidate["name"]: 1})

    def test_missing_reusable_workflow_fails_closed(self):
        candidate = job("child / test")
        with self.assertRaises(ValueError):
            self.choose("""
                jobs:
                  child: {uses: ./.github/workflows/missing.yaml}
            """, [candidate], {candidate["name"]: 1})

    def test_invalid_yaml_unknown_needs_and_cycles_fail_closed(self):
        sources = {
            "invalid YAML": "jobs: [unterminated",
            "unknown dependency": """
                jobs:
                  a: {needs: missing, runs-on: ubuntu-latest}
            """,
            "dynamic dependency": """
                jobs:
                  a:
                    needs: ${{ inputs.dependency }}
                    runs-on: ubuntu-latest
            """,
            "dependency cycle": """
                jobs:
                  a: {needs: b, runs-on: ubuntu-latest}
                  b: {needs: a, runs-on: ubuntu-latest}
            """,
            "self dependency": """
                jobs:
                  a: {needs: a, runs-on: ubuntu-latest}
            """,
            "unclosed name expression": """
                jobs:
                  a:
                    name: "${{ matrix.name"
                    runs-on: ubuntu-latest
            """,
        }
        for description, source in sources.items():
            with self.subTest(description=description):
                candidate = job("a")
                with self.assertRaises(ValueError):
                    self.choose(source, [candidate], {"a": 1})

    def test_recursive_reusable_workflow_fails_closed(self):
        candidate = job("child / again / test")
        with self.assertRaises(ValueError):
            self.choose("""
                jobs:
                  child: {uses: ./.github/workflows/child.yaml}
            """, [candidate], {candidate["name"]: 1}, files={
                ".github/workflows/child.yaml": """
                    jobs:
                      again: {uses: ./.github/workflows/root.yaml}
                """,
            })

    def test_observed_uiscene_and_golden_names_match_target_revision_fixtures(self):
        # These are the relevant definitions from the observed test revision.
        # The controller is deployed independently on main, whose test YAML can
        # have different names and dependencies. Production loads target SHA
        # data, so this regression must not read the controller checkout's YAML.
        workflows = {
            ".github/workflows/test_all.yaml": """
                jobs:
                  resolve: {runs-on: ubuntu-latest}
                  android:
                    needs: resolve
                    uses: ./.github/workflows/test_android.yaml
                  ios:
                    needs: resolve
                    uses: ./.github/workflows/test_ios.yaml
            """,
            ".github/workflows/test_ios.yaml": """
                jobs:
                  resolve: {runs-on: ubuntu-latest}
                  simulator:
                    name: Simulator (${{ matrix.source_target }}, baseline Engine)
                    needs: resolve
                    runs-on: macos-15
                    strategy:
                      matrix: ${{ fromJSON(needs.resolve.outputs.simulator) }}
            """,
            ".github/workflows/test_android.yaml": """
                jobs:
                  resolve: {runs-on: ubuntu-latest}
                  app-engine-debug:
                    needs: resolve
                    runs-on: ubuntu-latest
                  golden:
                    needs: [resolve, app-engine-debug]
                    runs-on: ubuntu-latest
                    strategy:
                      matrix: ${{ fromJSON(needs.resolve.outputs.goldens) }}
            """,
            ".github/workflows/test_android_goldens.yaml": """
                jobs:
                  goldens:
                    uses: ./.github/workflows/test_android.yaml
            """,
        }
        workflows = {path: textwrap.dedent(source)
                     for path, source in workflows.items()}
        cases = (
            (".github/workflows/test_all.yaml",
             "ios / Simulator (Mac uiscene_plugin_lifecycle_test_ios, baseline Engine)"),
            (".github/workflows/test_all.yaml",
             "android / golden (android_engine_hcpp_tests, 25.0.2, 35, google_apis, "
             "x86_64, android_35_google_apis_x64.te..."),
            (".github/workflows/test_ios.yaml",
             "Simulator (Mac module_uiscene_test_ios, baseline Engine)"),
            (".github/workflows/test_android_goldens.yaml",
             "goldens / golden (android_engine_vulkan_tests)"),
        )
        for workflow_path, name in cases:
            with self.subTest(workflow=workflow_path, name=name):
                candidate = job(name)
                chosen = safe_candidates(
                    workflow_path, workflows.__getitem__,
                    {name: candidate}, {name: 1}, [candidate])
                self.assertEqual(chosen, [candidate])


if __name__ == "__main__":
    unittest.main()
