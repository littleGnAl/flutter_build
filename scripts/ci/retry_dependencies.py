"""Check rerun dependency budgets using workflow definitions as inert data.

GitHub's single-job rerun also executes dependants. Read the exact target
revision's YAML before permitting that operation; never execute its contents.
Unsupported or ambiguous graphs fail closed rather than assuming a job is a
leaf. Matrix instances share a definition, so dependency checks conservatively
include every downstream instance.
"""

from collections import defaultdict
from pathlib import PurePosixPath
import re

import yaml


_EXPRESSION = re.compile(r"\$\{\{.*?\}\}")
# A reusable-workflow path separates display-name segments with ' / '. An
# expression that itself produces that separator is unsupported, not guessed.
_SEGMENT = r"(?:(?! / ).)*"
_JOB_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")


def _display_pattern(name, matrix):
    if not isinstance(name, str) or not name or "\n" in name:
        raise ValueError("Unsupported job display name")
    pieces, position = [], 0
    for expression in _EXPRESSION.finditer(name):
        pieces.extend((re.escape(name[position:expression.start()]), _SEGMENT))
        position = expression.end()
    tail = name[position:]
    if "${{" in tail:
        raise ValueError("Unclosed expression in job display name")
    pieces.append(re.escape(tail))
    pattern = "".join(pieces)
    if matrix:
        # The API truncates long automatically generated matrix names with
        # '...', sometimes removing the final ')'. Do not require that suffix.
        pattern += r"(?: \(" + _SEGMENT + r")?"
    return pattern


def _local_workflow(path):
    if not isinstance(path, str):
        raise ValueError("Unsupported reusable workflow path")
    normalized = path.removeprefix("./")
    parts = PurePosixPath(normalized).parts
    if (not normalized.startswith(".github/workflows/") or ".." in parts
            or len(parts) != 3 or "@" in normalized
            or PurePosixPath(normalized).suffix not in {".yaml", ".yml"}):
        raise ValueError(f"Only local reusable workflows are supported: {path}")
    return normalized


class _Graph:
    def __init__(self, load_workflow):
        self.load_workflow = load_workflow
        self.edges = defaultdict(set)
        self.patterns = {}
        self.serial = 0
        self.cache = {}

    def node(self):
        self.serial += 1
        if self.serial > 4000:
            raise ValueError("Workflow dependency graph is too large")
        self.edges[self.serial]
        return self.serial

    def read(self, path):
        if path not in self.cache:
            try:
                document = yaml.safe_load(self.load_workflow(path))
            except (KeyError, OSError, yaml.YAMLError) as error:
                raise ValueError(f"Cannot read workflow dependency data: {path}") from error
            if not isinstance(document, dict) or not isinstance(document.get("jobs"), dict):
                raise ValueError(f"Workflow has no jobs mapping: {path}")
            self.cache[path] = document["jobs"]
        return self.cache[path]

    def workflow(self, path, prefix="", stack=()):
        path = _local_workflow(path)
        if path in stack or len(stack) > 10:
            raise ValueError("Recursive or excessively nested reusable workflow")
        jobs = self.read(path)
        entry, exit_node = self.node(), self.node()
        nodes = {}
        for job_id, definition in jobs.items():
            if (not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id)
                    or not isinstance(definition, dict)):
                raise ValueError(f"Unsupported job definition in {path}")
            nodes[job_id] = (self.node(), self.node())
        for job_id, definition in jobs.items():
            start, finish = nodes[job_id]
            self.edges[entry].add(start)
            self.edges[finish].add(exit_node)
            needs = definition.get("needs", [])
            if isinstance(needs, str):
                needs = [needs]
            if (not isinstance(needs, list)
                    or any(not isinstance(dependency, str) or dependency not in nodes
                           for dependency in needs)):
                raise ValueError(f"Unsupported dependency for {path}: {job_id}")
            for dependency in needs:
                self.edges[nodes[dependency][1]].add(start)
            strategy = definition.get("strategy", {})
            if not isinstance(strategy, dict):
                raise ValueError(f"Unsupported matrix strategy for {path}: {job_id}")
            pattern = prefix + _display_pattern(
                definition.get("name", job_id), "matrix" in strategy)
            self.patterns[start] = re.compile(pattern)
            reusable = definition.get("uses")
            if reusable is not None:
                child_entry, child_exit = self.workflow(
                    reusable, pattern + re.escape(" / "), stack + (path,))
                self.edges[start].add(child_entry)
                self.edges[child_exit].add(finish)
            else:
                self.edges[start].add(finish)
        return entry, exit_node

    def check_acyclic(self):
        active, visited = set(), set()

        def visit(node):
            if node in active:
                raise ValueError("Workflow dependency cycle")
            if node in visited:
                return
            active.add(node)
            for child in self.edges[node]:
                visit(child)
            active.remove(node)
            visited.add(node)

        for node in self.edges:
            visit(node)

    def descendants(self, start):
        pending, reached = [start], set()
        while pending:
            node = pending.pop()
            if node in reached:
                continue
            reached.add(node)
            pending.extend(self.edges[node])
        return reached.intersection(self.patterns)


def safe_candidates(workflow_path, load_workflow, latest_jobs, counts,
                    candidates, max_executions=4, *, ambiguous_names=()):
    """Return candidates whose entire possible rerun closure has budget.

    ``load_workflow`` must return YAML from the target run's immutable revision.
    Missing or unsupported workflow data raises ValueError. Display names that
    cannot be mapped uniquely are never selected. A known leaf remains safe
    when unrelated historical names cannot be mapped, but an upstream job does
    not: an unknown row could be an exhausted dependant.
    """
    if not isinstance(max_executions, int) or max_executions < 1:
        raise ValueError("Expected a positive execution limit")
    graph = _Graph(load_workflow)
    graph.workflow(workflow_path)
    graph.check_acyclic()
    ambiguous_names = set(ambiguous_names)
    # Invalid history records can be marked ambiguous before the caller is able
    # to put them in latest_jobs. Their possible descendants must still block.
    observed_names = set(latest_jobs).union(ambiguous_names, counts)
    matches = {
        name: {node for node, pattern in graph.patterns.items()
               if pattern.fullmatch(name)}
        for name in observed_names
    }
    chosen = []
    for candidate in candidates:
        name = candidate.get("name")
        matched = matches.get(name, set())
        if len(matched) != 1:
            continue
        node = next(iter(matched))
        affected = graph.descendants(node)
        unsafe = False
        for other_name in observed_names:
            other = latest_jobs.get(other_name, {})
            possible = matches[other_name]
            if not possible:
                if affected != {node}:
                    unsafe = True
                    break
                continue
            if not possible.intersection(affected):
                continue
            # Selecting one matrix instance does not rerun its siblings. Only
            # downstream definitions fan out to all of their matrix instances.
            if possible == {node} and other_name != name:
                continue
            if (len(possible) != 1 or other_name in ambiguous_names
                    or counts.get(other_name, 0) >= max_executions
                    or (other.get("conclusion") == "cancelled"
                        and other.get("runner_acquisition_failure") is not True)):
                unsafe = True
                break
        if not unsafe:
            chosen.append(candidate)
    return chosen
