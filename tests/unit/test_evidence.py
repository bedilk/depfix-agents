"""Unit tests for PR proof-of-safety evidence (base vs head test comparison)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from depfix.cli import build_parser
from depfix.verify.coverage import CoverageReport, FileCoverage
from depfix.verify.evidence import (
    EvidenceReport,
    Verdict,
    collect_evidence,
    detect_ecosystem,
    is_test_file,
    render_markdown,
)
from depfix.verify.models import TestCase, TestFramework, TestRunResult, TestStatus

P, F, S = TestStatus.PASSED, TestStatus.FAILED, TestStatus.SKIPPED


def _run(cases: dict[str, TestStatus], **kwargs) -> TestRunResult:
    return TestRunResult(
        framework=TestFramework.PYTEST,
        command=("pytest",),
        exit_code=1 if F in cases.values() else 0,
        cases=[TestCase(name=name, status=status) for name, status in cases.items()],
        **kwargs,
    )


def _report(base: TestRunResult, head: TestRunResult, coverage: CoverageReport | None = None):
    return EvidenceReport(
        base_sha="a" * 40,
        head_sha="b" * 40,
        ecosystem="python",
        files_changed=["src/app.py", "tests/test_app.py"],
        lines_added=5,
        lines_removed=2,
        base_run=base,
        head_run=head,
        coverage=coverage or CoverageReport(skipped_reason="not collected"),
    )


# ── verdicts ─────────────────────────────────────────────────────────────────


def test_pass_when_nothing_got_worse() -> None:
    report = _report(_run({"a": P, "b": P}), _run({"a": P, "b": P, "c": P}))
    assert report.verdict is Verdict.PASS
    assert report.tests_added == ["c"]
    assert report.reasons == []


def test_fail_when_a_passing_test_now_fails() -> None:
    report = _report(_run({"a": P, "b": P}), _run({"a": P, "b": F}))
    assert report.verdict is Verdict.FAIL
    assert report.newly_failing == ["b"]


def test_a_test_that_already_failed_on_base_is_not_blamed_on_the_change() -> None:
    report = _report(_run({"a": P, "flaky": F}), _run({"a": P, "flaky": F}))
    assert report.newly_failing == []
    assert report.verdict is Verdict.PASS


def test_fixed_tests_are_reported() -> None:
    report = _report(_run({"a": F}), _run({"a": P}))
    assert report.fixed == ["a"]
    assert report.verdict is Verdict.PASS


def test_a_new_test_that_fails_is_a_failure() -> None:
    report = _report(_run({"a": P}), _run({"a": P, "new": F}))
    assert report.verdict is Verdict.FAIL


def test_deleting_or_skipping_tests_is_unproven_not_pass() -> None:
    removed = _report(_run({"a": P, "b": P}), _run({"a": P}))
    assert removed.verdict is Verdict.UNPROVEN
    assert removed.tests_removed == ["b"]
    skipped = _report(_run({"a": P, "b": P}), _run({"a": P, "b": S}))
    assert skipped.verdict is Verdict.UNPROVEN
    assert skipped.newly_skipped == ["b"]


def test_no_tests_is_unproven() -> None:
    report = _report(_run({}), _run({}))
    assert report.verdict is Verdict.UNPROVEN
    assert (Verdict.UNPROVEN, "no tests ran on head") in report.reasons


def test_head_crash_is_a_failure_but_a_crash_on_both_is_unproven() -> None:
    crashed = _run({}, timed_out=True)
    assert _report(_run({"a": P}), crashed).verdict is Verdict.FAIL
    assert _report(crashed, crashed).verdict is Verdict.UNPROVEN


def test_unexecuted_changed_lines_are_unproven() -> None:
    coverage = CoverageReport(ran=True, files=[FileCoverage("src/app.js", (3, 4, 9), (3,))])
    report = _report(_run({"a": P}), _run({"a": P}), coverage)
    assert report.verdict is Verdict.UNPROVEN
    markdown = render_markdown(report)
    assert "Changed lines never executed in `src/app.js`: 4, 9" in markdown


def test_markdown_states_the_verdict_and_lists_regressions() -> None:
    markdown = render_markdown(_report(_run({"a": P, "b": P}), _run({"a": P, "b": F})))
    assert "FAIL: this change breaks tests that passed before" in markdown
    assert "| Tests on base | 2 passed, 0 failed, 0 skipped |" in markdown
    assert "| Tests on head | 1 passed, 1 failed, 0 skipped |" in markdown
    assert "**Newly failing tests (1)**" in markdown and "- `b`" in markdown
    assert "2 file(s), +5 / -2, 1 test file(s) touched" in markdown
    assert "not measured (not collected)" in markdown


# ── helpers ──────────────────────────────────────────────────────────────────


def test_is_test_file_and_ecosystem_detection(tmp_path: Path) -> None:
    assert is_test_file("tests/test_app.py") and is_test_file("src/app.spec.ts")
    assert not is_test_file("src/app.py")
    assert detect_ecosystem(tmp_path) == "javascript"
    (tmp_path / "go.mod").write_text("module x\n")
    assert detect_ecosystem(tmp_path) == "go"
    (tmp_path / "pyproject.toml").write_text("")
    assert detect_ecosystem(tmp_path) == "python"


# ── collect_evidence against a real git repo ─────────────────────────────────


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    (root / "requirements.txt").write_text("")
    (root / "app.py").write_text("VALUE = 1\n")
    (root / "tests" / "test_app.py").write_text("def test_value(): pass\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    _git(root, "checkout", "-q", "-b", "feature")
    (root / "app.py").write_text("VALUE = 2\nEXTRA = 3\n")
    _git(root, "commit", "-q", "-am", "change")
    return root


def test_collect_evidence_tests_clean_copies_of_both_commits(repo: Path) -> None:
    seen: list[tuple[str, str]] = []
    installed: list[str] = []

    def runner(checkout: Path, **kwargs) -> TestRunResult:
        content = (checkout / "app.py").read_text()
        seen.append((checkout.name, content))
        assert kwargs["ecosystem"] == "python" and kwargs["coverage_dir"] is None
        return _run({"test_value": P if "VALUE = 1" in content else F})

    def installer(checkout: Path, **kwargs):
        installed.append(checkout.name)
        return SimpleNamespace(ok=False, skipped_reason="offline")

    # An uncommitted edit must not leak into either copy.
    (repo / "app.py").write_text("VALUE = 99\n")
    report = collect_evidence(repo, base="main", runner=runner, installer=installer)

    assert seen == [("base", "VALUE = 1\n"), ("head", "VALUE = 2\nEXTRA = 3\n")]
    assert installed == ["base", "head"]
    assert report.base_sha == _git(repo, "rev-parse", "main")
    assert report.head_sha == _git(repo, "rev-parse", "feature")
    assert (report.files_changed, report.lines_added, report.lines_removed) == (["app.py"], 2, 1)
    assert report.ecosystem == "python"
    assert report.verdict is Verdict.FAIL
    assert report.install_notes == [
        "dependency install on base: offline",
        "dependency install on head: offline",
    ]
    assert (repo / "app.py").read_text() == "VALUE = 99\n"
    assert _git(repo, "worktree", "list").count("\n") == 0


def test_collect_evidence_can_skip_install(repo: Path) -> None:
    def installer(*args, **kwargs):
        raise AssertionError("install must not run")

    report = collect_evidence(
        repo, base="main", install=False, runner=lambda *a, **k: _run({"t": P}), installer=installer
    )
    assert report.verdict is Verdict.PASS


def test_collect_evidence_rejects_unknown_refs_and_non_repos(repo: Path, tmp_path: Path) -> None:
    with pytest.raises(RuntimeError):
        collect_evidence(repo, base="no-such-branch", runner=lambda *a, **k: _run({}))
    with pytest.raises(RuntimeError):
        collect_evidence(tmp_path, base="main", runner=lambda *a, **k: _run({}))


def test_evidence_cli_arguments() -> None:
    args = build_parser().parse_args(["evidence", "--base", "origin/main", "--comment-pr", "7"])
    assert (args.base, args.head, args.comment_pr, args.no_install) == (
        "origin/main",
        "HEAD",
        7,
        False,
    )


def test_v8_coverage_honours_nested_zero_count_ranges(tmp_path: Path) -> None:
    """A called function with an untaken branch must not count the branch as executed."""
    import json

    from depfix.verify.coverage import parse_v8_coverage

    source = "function f(x) {\n  if (x) {\n    return 1;\n  }\n  return 2;\n}\nfunction unused() {\n  return 3;\n}\n"
    path = tmp_path / "a.js"
    path.write_text(source)
    branch = (source.index("{", source.index("if")), source.index("}") + 1)
    unused = (source.index("function unused"), len(source) - 1)
    functions = [
        {"ranges": [{"startOffset": 0, "endOffset": len(source), "count": 1}]},
        {
            "ranges": [
                {"startOffset": 0, "endOffset": source.index("function unused") - 1, "count": 2},
                {"startOffset": branch[0], "endOffset": branch[1], "count": 0},
            ]
        },
        {"ranges": [{"startOffset": unused[0], "endOffset": unused[1], "count": 0}]},
    ]
    cov = tmp_path / "cov"
    cov.mkdir()
    (cov / "coverage-1.json").write_text(
        json.dumps({"result": [{"url": path.resolve().as_uri(), "functions": functions}]})
    )
    assert parse_v8_coverage(cov, path) == {1, 2, 5, 6}
