"""Prove that fixed code behaves like the agent it replaces.

Teams turn a repeated agent task into an ordinary script to save cost. The
risk is that the script silently differs from the agent. This module replays
recorded agent runs through the script and compares the answers, so the switch
is backed by a measured match rate, and the inputs that still need the agent
are listed by name.

Deterministic: no LLM. The script is run as a command; each recorded input goes
to its standard input and the answer is read from its standard output.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class RecordedRun:
    id: str
    input: Any
    output: Any


@dataclass
class ReplayResult:
    run_id: str
    matched: bool
    reason: str = ""  # why it did not match


@dataclass
class ReplayReport:
    results: list[ReplayResult] = field(default_factory=list)
    threshold: float = 1.0

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def matched(self) -> int:
        return sum(1 for r in self.results if r.matched)

    @property
    def rate(self) -> float:
        return self.matched / self.total if self.total else 0.0

    @property
    def mismatches(self) -> list[ReplayResult]:
        return [r for r in self.results if not r.matched]

    @property
    def passed(self) -> bool:
        return self.total > 0 and self.rate >= self.threshold


def load_runs(path: Path) -> list[RecordedRun]:
    """Read recorded runs: JSON Lines (or a JSON array) of {id, input, output}."""
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"{path}: no recorded runs")
    try:
        rows = (
            json.loads(text)
            if text.startswith("[")
            else [json.loads(line) for line in text.splitlines() if line.strip()]
        )
    except ValueError as exc:
        raise ValueError(f"{path}: not valid JSON or JSON Lines: {exc}") from exc
    runs: list[RecordedRun] = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict) or "input" not in row or "output" not in row:
            raise ValueError(f"{path}: run {index} needs both 'input' and 'output'")
        runs.append(RecordedRun(str(row.get("id") or index), row["input"], row["output"]))
    return runs


def _as_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _parse(value: Any) -> Any:
    """Structured data if the value is (or contains) JSON; otherwise trimmed text."""
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return value.strip()


def _strip(value: Any, ignore: frozenset[str]) -> Any:
    if isinstance(value, dict):
        return {k: _strip(v, ignore) for k, v in value.items() if k not in ignore}
    if isinstance(value, list):
        return [_strip(v, ignore) for v in value]
    return value


def difference(
    expected: Any, actual: Any, *, ignore: frozenset[str], tolerance: float, path: str = ""
) -> str:
    """The first place two answers differ, or "" when they are equivalent.

    Dictionary key order never matters; fields in ``ignore`` are skipped; numbers
    may differ by up to ``tolerance``.
    """
    where = path or "answer"
    if isinstance(expected, dict) and isinstance(actual, dict):
        keys = sorted((expected.keys() | actual.keys()) - ignore)
        for key in keys:
            child = f"{path}.{key}" if path else str(key)
            if key not in actual:
                return f"{child} is missing"
            if key not in expected:
                return f"{child} is extra"
            found = difference(
                expected[key], actual[key], ignore=ignore, tolerance=tolerance, path=child
            )
            if found:
                return found
        return ""
    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            return f"{where} has {len(actual)} item(s), expected {len(expected)}"
        for index, (left, right) in enumerate(zip(expected, actual, strict=True)):
            found = difference(
                left, right, ignore=ignore, tolerance=tolerance, path=f"{path}[{index}]"
            )
            if found:
                return found
        return ""
    number = (int, float)
    if (
        isinstance(expected, number)
        and isinstance(actual, number)
        and not isinstance(expected, bool)
        and not isinstance(actual, bool)
    ):
        return (
            ""
            if abs(expected - actual) <= tolerance
            else f"{where}: expected {expected}, got {actual}"
        )
    if expected == actual:
        return ""
    return f"{where}: expected {_short(expected)}, got {_short(actual)}"


def _short(value: Any) -> str:
    text = _as_text(value)
    return repr(text if len(text) <= 60 else text[:57] + "...")


def replay(
    runs: list[RecordedRun],
    command: str,
    *,
    cwd: Path,
    ignore_fields: frozenset[str] = frozenset(),
    tolerance: float = 0.0,
    threshold: float = 1.0,
    timeout: float = 60.0,
) -> ReplayReport:
    """Run every recorded input through ``command`` and compare with the agent's answer."""
    argv = shlex.split(command)
    report = ReplayReport(threshold=threshold)
    for run in runs:
        try:
            done = subprocess.run(
                argv,
                input=_as_text(run.input),
                capture_output=True,
                text=True,
                cwd=cwd,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            report.results.append(ReplayResult(run.id, False, f"timed out after {timeout:g}s"))
            continue
        except OSError as exc:
            raise RuntimeError(f"could not run the command: {exc}") from exc
        if done.returncode != 0:
            tail = (done.stderr or "").strip().splitlines()[-1:] or [""]
            report.results.append(
                ReplayResult(run.id, False, f"code exited with {done.returncode} {tail[0]}".strip())
            )
            continue
        found = difference(
            _strip(_parse(run.output), ignore_fields),
            _strip(_parse(done.stdout), ignore_fields),
            ignore=ignore_fields,
            tolerance=tolerance,
        )
        report.results.append(ReplayResult(run.id, not found, found))
    return report


def render_markdown(report: ReplayReport, *, command: str) -> str:
    verdict = "PASS" if report.passed else "FAIL"
    lines = [
        "## depfix replay",
        "",
        f"**{verdict}: the code matched the agent on {report.matched} of {report.total} recorded runs "
        f"({report.rate:.1%}; required {report.threshold:.0%})**",
        "",
        f"Command: `{command}`",
    ]
    if report.mismatches:
        lines += ["", f"**Runs where the code differs ({len(report.mismatches)})**", ""]
        lines += [f"- `{r.run_id}`: {r.reason}" for r in report.mismatches[:30]]
        if len(report.mismatches) > 30:
            lines.append(f"- … and {len(report.mismatches) - 30} more")
        lines += [
            "",
            "Keep sending inputs like these to the agent, or fix the code and replay again.",
        ]
    lines += ["", "<sub>Measured by replaying recorded agent runs. No LLM was involved.</sub>"]
    return "\n".join(lines) + "\n"
