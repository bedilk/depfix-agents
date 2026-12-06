"""A team's own regression tasks for model changes.

A task is a prompt plus plain checks on the answer ("must contain X", "must be
valid JSON"). The tasks are sent through the team's own command, so they
exercise the real application, not a bare model. Running the same tasks before
and after a model change shows exactly which ones the new model breaks.

depfix never calls a model itself here: the command does. No LLM judges the
answers; every check is deterministic.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

MODEL_ENV = "DEPFIX_MODEL"
CHECK_KINDS = (
    "contains",
    "not_contains",
    "regex",
    "equals",
    "json_valid",
    "json_has",
    "max_chars",
    "min_chars",
)


@dataclass(frozen=True)
class Check:
    kind: str
    value: Any = None

    @property
    def label(self) -> str:
        return (
            self.kind if self.value is None or self.value is True else f"{self.kind}: {self.value}"
        )

    def failure(self, output: str) -> str:
        """Why ``output`` fails this check, or "" when it passes."""
        text, value = output.strip(), self.value
        if self.kind == "contains":
            return "" if str(value).lower() in text.lower() else f"does not contain {value!r}"
        if self.kind == "not_contains":
            return f"contains {value!r}" if str(value).lower() in text.lower() else ""
        if self.kind == "regex":
            return "" if re.search(str(value), text) else f"does not match /{value}/"
        if self.kind == "equals":
            return "" if text == str(value).strip() else f"is not exactly {value!r}"
        if self.kind == "max_chars":
            return "" if len(text) <= int(value) else f"is {len(text)} characters (max {value})"
        if self.kind == "min_chars":
            return "" if len(text) >= int(value) else f"is {len(text)} characters (min {value})"
        try:
            parsed = json.loads(text)
        except ValueError:
            return "is not valid JSON"
        if self.kind == "json_has":
            keys = [value] if isinstance(value, str) else list(value)
            missing = [k for k in keys if not isinstance(parsed, dict) or k not in parsed]
            return f"JSON lacks {', '.join(missing)}" if missing else ""
        return ""


@dataclass(frozen=True)
class Task:
    id: str
    prompt: str
    checks: tuple[Check, ...]


@dataclass
class TaskResult:
    task_id: str
    output: str = ""
    failures: list[str] = field(default_factory=list)  # empty means the task passed
    error: str = ""  # the command itself failed or timed out

    @property
    def passed(self) -> bool:
        return not self.failures and not self.error

    @property
    def why(self) -> str:
        return self.error or "; ".join(self.failures)


def load_tasks(path: Path) -> list[Task]:
    """Read a task file; raises ``ValueError`` with the task named on any mistake."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    raw_tasks = data.get("tasks") if isinstance(data, dict) else data
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise ValueError(f"{path}: expected a non-empty 'tasks' list")
    tasks: list[Task] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_tasks, start=1):
        task_id = str(raw.get("id") or f"task-{index}")
        if task_id in seen:
            raise ValueError(f"{path}: task id {task_id!r} is used twice")
        seen.add(task_id)
        if not raw.get("prompt"):
            raise ValueError(f"{path}: task {task_id!r} has no prompt")
        checks: list[Check] = []
        for entry in raw.get("checks") or []:
            if isinstance(entry, str):
                entry = {entry: True}
            for kind, value in entry.items():
                if kind not in CHECK_KINDS:
                    raise ValueError(
                        f"{path}: task {task_id!r} has unknown check {kind!r} "
                        f"(use one of: {', '.join(CHECK_KINDS)})"
                    )
                if kind == "regex":
                    try:
                        re.compile(str(value))
                    except re.error as exc:
                        raise ValueError(
                            f"{path}: task {task_id!r} has a bad regex: {exc}"
                        ) from exc
                checks.append(Check(kind, value))
        if not checks:
            raise ValueError(f"{path}: task {task_id!r} has no checks, so it can never fail")
        tasks.append(Task(task_id, str(raw["prompt"]), tuple(checks)))
    return tasks


def run_tasks(
    tasks: list[Task],
    command: str,
    *,
    cwd: Path,
    model: str | None = None,
    timeout: float = 120.0,
) -> dict[str, TaskResult]:
    """Run every task through ``command`` and check the answers.

    The prompt goes to the command's standard input and the answer is read from
    its standard output. ``model``, when given, is passed in ``DEPFIX_MODEL``.
    """
    env = dict(os.environ)
    if model:
        env[MODEL_ENV] = model
    argv = shlex.split(command)
    results: dict[str, TaskResult] = {}
    for task in tasks:
        result = TaskResult(task.id)
        try:
            done = subprocess.run(
                argv, input=task.prompt, capture_output=True, text=True, cwd=cwd, env=env,
                timeout=timeout,
            )  # fmt: skip
        except subprocess.TimeoutExpired:
            result.error = f"command timed out after {timeout:g}s"
        except OSError as exc:
            result.error = f"command could not run: {exc}"
        else:
            result.output = done.stdout
            if done.returncode != 0:
                tail = (done.stderr or "").strip().splitlines()[-1:] or [""]
                result.error = f"command exited with code {done.returncode} {tail[0]}".strip()
            else:
                failures = (check.failure(done.stdout) for check in task.checks)
                result.failures = list(dict.fromkeys(f for f in failures if f))
        results[task.id] = result
    return results


@dataclass(frozen=True)
class Comparison:
    """How a candidate run differs from the baseline run of the same tasks."""

    regressed: list[str]  # passed before, fail now
    fixed: list[str]  # failed before, pass now
    still_failing: list[str]
    still_passing: list[str]

    @property
    def ok(self) -> bool:
        return not self.regressed


def compare(before: dict[str, TaskResult], after: dict[str, TaskResult]) -> Comparison:
    regressed: list[str] = []
    fixed: list[str] = []
    still_failing: list[str] = []
    still_passing: list[str] = []
    for task_id, new in after.items():
        old_passed = before[task_id].passed if task_id in before else False
        bucket = (
            (still_passing if new.passed else regressed)
            if old_passed
            else (fixed if new.passed else still_failing)
        )
        bucket.append(task_id)
    return Comparison(regressed, fixed, still_failing, still_passing)


def save_results(path: Path, results: dict[str, TaskResult], *, model: str | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "model": model,
        "results": {
            k: {"output": r.output, "failures": r.failures, "error": r.error}
            for k, r in results.items()
        },
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def load_results(path: Path) -> dict[str, TaskResult]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        k: TaskResult(k, v.get("output", ""), list(v.get("failures", [])), v.get("error", ""))
        for k, v in data["results"].items()
    }
