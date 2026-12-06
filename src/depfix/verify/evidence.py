"""Proof-of-safety evidence for any pull request, whoever (or whatever) wrote it.

Runs the repo's own test suite on the base commit and on the head commit, in
clean copies of each, and reports what the change actually did: which tests
newly fail, which were removed, and whether the changed lines were executed at
all. The result is a verdict backed by observations, not by the author's claim
that "tests pass".

No LLM is involved. The commits are exported with ``git archive``, so the
working tree and the repo's git metadata are never touched.
"""

from __future__ import annotations

import io
import subprocess
import tarfile
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from depfix.verify.coverage import CoverageReport, check_changed_lines
from depfix.verify.manager import install_dependencies
from depfix.verify.models import TestRunResult, TestStatus
from depfix.verify.rules import Rules, check_rules, parse_diff
from depfix.verify.runner import run_tests

_ECOSYSTEM_MARKERS = (
    ("javascript", ("package.json",)),
    ("python", ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg")),
    ("go", ("go.mod",)),
    ("ruby", ("Gemfile",)),
)
_JS_SUFFIXES = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx")
_TEST_MARKERS = ("test", "spec", "__tests__")
_MAX_LISTED = 20


class Verdict(StrEnum):
    PASS = "pass"  # nosec B105 -- verdict name, not a password
    UNPROVEN = "unproven"  # nothing broke, but the evidence has a gap
    FAIL = "fail"  # the change breaks tests that passed before


@dataclass
class EvidenceReport:
    """What was observed when the base and head commits were tested side by side."""

    base_sha: str
    head_sha: str
    ecosystem: str
    files_changed: list[str]
    lines_added: int
    lines_removed: int
    base_run: TestRunResult
    head_run: TestRunResult
    coverage: CoverageReport
    install_notes: list[str] = field(default_factory=list)
    rule_violations: list[str] = field(default_factory=list)

    @property
    def test_files_changed(self) -> list[str]:
        return [f for f in self.files_changed if is_test_file(f)]

    @property
    def degraded(self) -> bool:
        """True when per-test results are not comparable between the two runs."""
        return any(
            run.crashed or run.used_fallback_parser or not run.cases
            for run in (self.base_run, self.head_run)
        )

    def _identities(self, run: TestRunResult, status: TestStatus | None = None) -> set[str]:
        return {c.identity for c in run.cases if status is None or c.status is status}

    @property
    def newly_failing(self) -> list[str]:
        """Tests failing on head that were not failing on base (including new tests)."""
        return sorted(self.head_run.failed_identities - self.base_run.failed_identities)

    @property
    def fixed(self) -> list[str]:
        return sorted(
            self.base_run.failed_identities & self._identities(self.head_run, TestStatus.PASSED)
        )

    @property
    def tests_added(self) -> list[str]:
        return sorted(self._identities(self.head_run) - self._identities(self.base_run))

    @property
    def tests_removed(self) -> list[str]:
        return sorted(self._identities(self.base_run) - self._identities(self.head_run))

    @property
    def newly_skipped(self) -> list[str]:
        return sorted(
            self._identities(self.head_run, TestStatus.SKIPPED)
            & self._identities(self.base_run, TestStatus.PASSED)
        )

    @property
    def reasons(self) -> list[tuple[Verdict, str]]:
        """Each finding that keeps this change from a clean pass, worst first."""
        found: list[tuple[Verdict, str]] = []
        found += [(Verdict.FAIL, f"breaks a project rule: {v}") for v in self.rule_violations]
        if self.head_run.crashed and not self.base_run.crashed:
            found.append((Verdict.FAIL, "the test suite runs on base but crashes on head"))
        elif not self.degraded and self.newly_failing:
            found.append((Verdict.FAIL, f"{len(self.newly_failing)} test(s) newly fail"))
        elif self.head_run.exit_code != 0 and self.base_run.exit_code == 0:
            found.append((Verdict.FAIL, "the test command passes on base but fails on head"))
        if not self.head_run.cases and not self.head_run.crashed:
            found.append((Verdict.UNPROVEN, "no tests ran on head"))
        elif self.degraded:
            found.append((Verdict.UNPROVEN, "per-test results could not be compared"))
        if self.tests_removed:
            found.append((Verdict.UNPROVEN, f"{len(self.tests_removed)} test(s) were removed"))
        if self.newly_skipped:
            found.append(
                (Verdict.UNPROVEN, f"{len(self.newly_skipped)} passing test(s) are now skipped")
            )
        # Coverage that could not be collected is shown in the report but does
        # not downgrade the verdict; only lines known to be unexecuted do.
        if self.coverage.ran and self.coverage.any_uncovered:
            found.append((Verdict.UNPROVEN, _coverage_cell(self.coverage)))
        return sorted(found, key=lambda pair: pair[0] is not Verdict.FAIL)

    @property
    def verdict(self) -> Verdict:
        reasons = self.reasons
        if any(level is Verdict.FAIL for level, _ in reasons):
            return Verdict.FAIL
        return Verdict.UNPROVEN if reasons else Verdict.PASS


def is_test_file(relpath: str) -> bool:
    lowered = relpath.lower()
    return any(marker in lowered for marker in _TEST_MARKERS)


def detect_ecosystem(root: Path) -> str:
    for ecosystem, markers in _ECOSYSTEM_MARKERS:
        if any((root / marker).is_file() for marker in markers):
            return ecosystem
    return "javascript"


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(  # nosec B607 -- fixed argv, git resolved from PATH by design
        ["git", "-C", str(root), *args], capture_output=True, text=True, timeout=120
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _export(root: Path, sha: str, dest: Path) -> None:
    """Materialise commit ``sha`` in ``dest`` without touching the working tree."""
    archive = subprocess.run(  # nosec B607 -- fixed argv, git resolved from PATH by design
        ["git", "-C", str(root), "archive", "--format=tar", sha], capture_output=True, timeout=300
    )
    if archive.returncode != 0:
        raise RuntimeError(f"git archive {sha} failed: {archive.stderr.decode().strip()}")
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(dest, filter="data")


def _show(root: Path, sha: str, relpath: str) -> str:
    try:
        return _git(root, "show", f"{sha}:{relpath}")
    except (RuntimeError, UnicodeDecodeError):
        return ""


def _ignore_trivial_lines(coverage: CoverageReport, head_dir: Path) -> CoverageReport:
    """Drop changed lines with nothing to execute (a lone brace, a blank line)."""
    for file_cov in coverage.files:
        source = (head_dir / file_cov.relpath).read_text(encoding="utf-8", errors="replace")
        lines = source.splitlines()
        file_cov.changed_lines = tuple(
            n
            for n in file_cov.changed_lines
            if n in file_cov.covered_lines
            or (n <= len(lines) and any(ch.isalnum() for ch in lines[n - 1]))
        )
    return coverage


def collect_evidence(
    root: Path,
    *,
    base: str,
    head: str = "HEAD",
    timeout: float = 600.0,
    ecosystem: str | None = None,
    install: bool = True,
    runner: Callable[..., TestRunResult] = run_tests,
    installer: Callable[..., Any] = install_dependencies,
    rules: Rules | None = None,
) -> EvidenceReport:
    """Test ``head`` against its merge-base with ``base`` and report the difference.

    Raises ``RuntimeError`` when ``root`` is not a git checkout or a ref cannot
    be resolved. Test failures never raise; they are the evidence.
    """
    root = Path(root).resolve()
    head_sha = _git(root, "rev-parse", "--verify", f"{head}^{{commit}}").strip()
    base_sha = _git(root, "merge-base", base, head_sha).strip()

    files: list[str] = []
    added = removed = 0
    for row in _git(root, "diff", "--numstat", "--no-renames", base_sha, head_sha).splitlines():
        plus, minus, path = row.split("\t", 2)
        files.append(path)
        added += int(plus) if plus.isdigit() else 0
        removed += int(minus) if minus.isdigit() else 0

    violations: list[str] = []
    if rules is not None:
        diff = _git(root, "diff", "--unified=0", "--no-renames", base_sha, head_sha)
        violations = check_rules(rules, files, parse_diff(diff), is_test_file=is_test_file)

    notes: list[str] = []
    with tempfile.TemporaryDirectory(prefix="depfix-evidence-") as tmp:
        base_dir, head_dir = Path(tmp) / "base", Path(tmp) / "head"
        coverage_dir = Path(tmp) / "coverage"
        _export(root, base_sha, base_dir)
        _export(root, head_sha, head_dir)
        ecosystem = ecosystem or detect_ecosystem(head_dir)

        runs: list[TestRunResult] = []
        for label, checkout in (("base", base_dir), ("head", head_dir)):
            if install:
                installed = installer(checkout, timeout=timeout, ecosystem=ecosystem)
                if not installed.ok:
                    reason = installed.skipped_reason or "install command failed"
                    notes.append(f"dependency install on {label}: {reason}")
            use_coverage = label == "head" and ecosystem == "javascript"
            runs.append(
                runner(
                    checkout,
                    timeout=timeout,
                    ecosystem=ecosystem,
                    coverage_dir=coverage_dir if use_coverage else None,
                )
            )

        if ecosystem != "javascript":
            coverage = CoverageReport(
                skipped_reason=f"line coverage is not collected for {ecosystem}"
            )
        else:
            edits = [
                SimpleNamespace(
                    relpath=path,
                    original_content=_show(root, base_sha, path),
                    fixed_content=(head_dir / path).read_text(encoding="utf-8", errors="replace"),
                )
                for path in files
                if path.endswith(_JS_SUFFIXES)
                and not is_test_file(path)
                and (head_dir / path).is_file()
            ]
            coverage = _ignore_trivial_lines(
                check_changed_lines(coverage_dir, head_dir, edits), head_dir
            )

    return EvidenceReport(
        base_sha=base_sha,
        head_sha=head_sha,
        ecosystem=ecosystem,
        files_changed=files,
        lines_added=added,
        lines_removed=removed,
        base_run=runs[0],
        head_run=runs[1],
        coverage=coverage,
        install_notes=notes,
        rule_violations=violations,
    )


def _counts(run: TestRunResult) -> str:
    if run.timed_out:
        return "timed out"
    if run.crashed:
        return "crashed"
    if not run.cases:
        return "no tests ran"
    by_status = {s: sum(1 for c in run.cases if c.status is s) for s in TestStatus}
    return (
        f"{by_status[TestStatus.PASSED]} passed, {by_status[TestStatus.FAILED]} failed, "
        f"{by_status[TestStatus.SKIPPED]} skipped"
    )


def _coverage_cell(coverage: CoverageReport) -> str:
    if not coverage.ran:
        return f"not measured ({coverage.skipped_reason})"
    missed = sum(len(f.changed_lines) - len(f.covered_lines) for f in coverage.files)
    if missed:
        return f"{missed} changed line(s) were never executed by the tests"
    return "every changed line was executed"


def _bullets(title: str, items: list[str]) -> list[str]:
    if not items:
        return []
    lines = ["", f"**{title} ({len(items)})**", ""]
    lines += [f"- `{item}`" for item in items[:_MAX_LISTED]]
    if len(items) > _MAX_LISTED:
        lines.append(f"- … and {len(items) - _MAX_LISTED} more")
    return lines


def render_markdown(report: EvidenceReport) -> str:
    """The evidence as a PR comment."""
    verdict = report.verdict
    headline = {
        Verdict.PASS: "PASS: the test suite ran on both commits and nothing got worse",
        Verdict.UNPROVEN: "UNPROVEN: nothing broke, but the evidence has gaps",
        Verdict.FAIL: "FAIL: this change breaks tests that passed before",
    }[verdict]
    test_files = report.test_files_changed
    lines = [
        "## depfix evidence",
        "",
        f"**{headline}**",
        "",
        "| | |",
        "|---|---|",
        f"| Compared | `{report.base_sha[:10]}` (base) → `{report.head_sha[:10]}` (head) |",
        f"| Change | {len(report.files_changed)} file(s), +{report.lines_added} / "
        f"-{report.lines_removed}, {len(test_files)} test file(s) touched |",
        f"| Tests on base | {_counts(report.base_run)} |",
        f"| Tests on head | {_counts(report.head_run)} |",
        f"| Changed lines executed | {_coverage_cell(report.coverage)} |",
    ]
    if report.reasons:
        lines += ["", "**Findings**", ""]
        lines += [f"- {level.value.upper()}: {text}" for level, text in report.reasons]
    if not report.degraded:
        lines += _bullets("Newly failing tests", report.newly_failing)
        lines += _bullets("Tests fixed by this change", report.fixed)
    lines += _bullets("Tests removed", report.tests_removed)
    lines += _bullets("Passing tests now skipped", report.newly_skipped)
    lines += _bullets("Tests added", report.tests_added)
    for file_cov in report.coverage.files:
        missed = sorted(set(file_cov.changed_lines) - set(file_cov.covered_lines))
        if missed:
            shown = ", ".join(str(n) for n in missed[:_MAX_LISTED])
            lines += ["", f"Changed lines never executed in `{file_cov.relpath}`: {shown}"]
    lines += (
        [""] + [f"Note: {note}" for note in report.install_notes] if report.install_notes else []
    )
    lines += [
        "",
        f"<sub>Measured by running the repo's own {report.head_run.framework.value} suite "
        "on clean copies of both commits. No LLM was involved.</sub>",
    ]
    return "\n".join(lines) + "\n"
