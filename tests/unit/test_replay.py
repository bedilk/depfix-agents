"""Unit tests for replaying recorded agent runs through fixed code."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from rich.console import Console

from depfix import cli
from depfix.cli import build_parser
from depfix.verify.replay import difference, load_runs, render_markdown, replay

NONE: frozenset[str] = frozenset()
# The "fixed code": classifies a ticket by keyword. It cannot handle refunds.
SCRIPT = """
import json, sys
ticket = json.loads(sys.stdin.read())
text = ticket["text"].lower()
if "crash" in text:
    sys.exit("cannot classify a crash report")
label = "billing" if "invoice" in text else "other"
print(json.dumps({"label": label, "priority": 2, "trace_id": "new", "score": 0.91}))
"""
RUNS = [
    {"id": "t1", "input": {"text": "Invoice is wrong"}, "output": {"label": "billing", "priority": 2, "trace_id": "a", "score": 0.9}},
    {"id": "t2", "input": {"text": "Hello"}, "output": {"priority": 2, "label": "other", "trace_id": "b", "score": 0.9}},
    {"id": "t3", "input": {"text": "Refund my invoice"}, "output": {"label": "refund", "priority": 1, "trace_id": "c", "score": 0.9}},
    {"id": "t4", "input": {"text": "App crash"}, "output": {"label": "bug", "priority": 1, "trace_id": "d", "score": 0.9}},
]  # fmt: skip


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "classify.py").write_text(SCRIPT)
    (tmp_path / "runs.jsonl").write_text("\n".join(json.dumps(r) for r in RUNS) + "\n")
    return tmp_path


def _cmd(project: Path) -> str:
    return f"{sys.executable} {project / 'classify.py'}"


@pytest.mark.parametrize(
    ("expected", "actual", "ignore", "tolerance", "result"),
    [
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}, NONE, 0.0, ""),
        ({"a": 1}, {"a": 2}, NONE, 0.0, "a: expected 1, got 2"),
        ({"a": 1.0}, {"a": 1.004}, NONE, 0.01, ""),
        ({"a": 1, "ts": 5}, {"a": 1, "ts": 9}, frozenset({"ts"}), 0.0, ""),
        ({"a": {"ts": 1, "v": [1, 2]}}, {"a": {"ts": 2, "v": [1, 3]}}, frozenset({"ts"}), 0.0, "a.v[1]: expected 2, got 3"),
        ({"a": 1}, {}, NONE, 0.0, "a is missing"),
        ({}, {"a": 1}, NONE, 0.0, "a is extra"),
        ([1, 2], [1], NONE, 0.0, "answer has 1 item(s), expected 2"),
        ("yes", "no", NONE, 0.0, "answer: expected 'yes', got 'no'"),
        (True, 1, NONE, 0.0, ""),  # JSON true and 1 compare equal in Python; accepted
    ],
)  # fmt: skip
def test_difference(expected, actual, ignore, tolerance, result) -> None:
    assert difference(expected, actual, ignore=ignore, tolerance=tolerance) == result


def test_load_runs_reads_json_lines_and_arrays(project: Path, tmp_path: Path) -> None:
    assert [r.id for r in load_runs(project / "runs.jsonl")] == ["t1", "t2", "t3", "t4"]
    array = tmp_path / "runs.json"
    array.write_text(json.dumps([{"input": "a", "output": "b"}]))
    assert load_runs(array)[0].id == "1"


@pytest.mark.parametrize(
    ("text", "message"),
    [("", "no recorded runs"), ("not json", "not valid JSON"), ('{"input": 1}', "needs both")],
)
def test_load_runs_rejects_bad_files(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "runs.jsonl"
    path.write_text(text)
    with pytest.raises(ValueError, match=message):
        load_runs(path)


def test_replay_measures_the_match_rate_and_names_the_mismatches(project: Path) -> None:
    runs = load_runs(project / "runs.jsonl")
    strict = replay(runs, _cmd(project), cwd=project)
    assert strict.matched == 0  # trace_id and score differ on every run

    report = replay(
        runs, _cmd(project), cwd=project, ignore_fields=frozenset({"trace_id"}), tolerance=0.05
    )
    assert (report.matched, report.total, report.rate) == (2, 4, 0.5)
    assert not report.passed
    reasons = {r.run_id: r.reason for r in report.mismatches}
    assert reasons["t3"] == "label: expected 'refund', got 'billing'"
    assert reasons["t4"] == "code exited with 1 cannot classify a crash report"

    markdown = render_markdown(report, command="classify")
    assert (
        "FAIL: the code matched the agent on 2 of 4 recorded runs (50.0%; required 100%)"
        in markdown
    )
    assert "- `t3`: label: expected 'refund', got 'billing'" in markdown


def test_replay_passes_at_a_lower_threshold_and_reports_timeouts(project: Path) -> None:
    runs = load_runs(project / "runs.jsonl")
    report = replay(
        runs,
        _cmd(project),
        cwd=project,
        ignore_fields=frozenset({"trace_id", "score"}),
        threshold=0.5,
    )
    assert report.passed
    slow = replay(
        runs[:1], f"{sys.executable} -c 'import time; time.sleep(5)'", cwd=project, timeout=0.3
    )
    assert slow.mismatches[0].reason == "timed out after 0.3s"
    with pytest.raises(RuntimeError, match="could not run the command"):
        replay(runs, "no-such-command-xyz", cwd=project)


def test_plain_text_answers_are_compared_trimmed(tmp_path: Path) -> None:
    (tmp_path / "runs.jsonl").write_text(json.dumps({"input": "hi", "output": "HI"}) + "\n")
    cmd = f'{sys.executable} -c "import sys; print(sys.stdin.read().upper())"'
    assert replay(load_runs(tmp_path / "runs.jsonl"), cmd, cwd=tmp_path).passed


def test_cli_replay(project: Path, monkeypatch) -> None:
    recorder = Console(record=True, width=200)
    monkeypatch.setattr(cli, "console", recorder)
    argv = ["replay", "--runs", str(project / "runs.jsonl"), "--cmd", _cmd(project)]
    argv += [
        "--ignore-field",
        "trace_id",
        "--ignore-field",
        "score",
        "--out",
        str(project / "r.md"),
    ]
    assert cli._cmd_replay(build_parser().parse_args(argv)) == 1
    assert "matched the agent on 2 of 4" in (project / "r.md").read_text()
    assert cli._cmd_replay(build_parser().parse_args([*argv, "--threshold", "0.5"])) == 0
    assert (
        cli._cmd_replay(build_parser().parse_args(["replay", "--runs", "missing", "--cmd", "x"]))
        == 2
    )
