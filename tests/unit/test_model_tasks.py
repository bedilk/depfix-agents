"""Unit tests for the model regression task set."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from rich.console import Console

from depfix import cli
from depfix.cli import build_parser
from depfix.llmmodels.tasks import (
    Check,
    TaskResult,
    compare,
    load_results,
    load_tasks,
    run_tasks,
    save_results,
)

TASKS = """
tasks:
  - id: capital
    prompt: "What is the capital of France? One word."
    checks:
      - contains: Paris
      - max_chars: 20
  - id: json
    prompt: "Return JSON with a name field."
    checks:
      - json_valid
      - json_has: name
"""
# A stand-in for "your app": answers depend on the model named in DEPFIX_MODEL.
APP = """
import os, sys
prompt = sys.stdin.read()
model = os.environ.get("DEPFIX_MODEL", "old")
if "capital" in prompt:
    print("Paris" if model != "bad" else "I think it might be Lyon, but I am not sure.")
else:
    print('{"name": "x"}' if model != "bad" else "name: x")
"""


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "tasks.yaml").write_text(TASKS)
    (tmp_path / "app.py").write_text(APP)
    return tmp_path


def _cmd(project: Path) -> str:
    return f"{sys.executable} {project / 'app.py'}"


@pytest.mark.parametrize(
    ("check", "output", "passes"),
    [
        (Check("contains", "Paris"), "It is paris.", True),
        (Check("contains", "Paris"), "Lyon", False),
        (Check("not_contains", "sorry"), "I'm sorry, I can't", False),
        (Check("regex", r"^\d{4}$"), "2026\n", True),
        (Check("regex", r"^\d{4}$"), "year 2026", False),
        (Check("equals", "yes"), " yes \n", True),
        (Check("equals", "yes"), "yes.", False),
        (Check("max_chars", 5), "123456", False),
        (Check("min_chars", 3), "ab", False),
        (Check("json_valid"), '{"a": 1}', True),
        (Check("json_valid"), "{a: 1}", False),
        (Check("json_has", ["a", "b"]), '{"a": 1}', False),
        (Check("json_has", "a"), '{"a": 1}', True),
        (Check("json_has", "a"), "[1]", False),
    ],
)
def test_checks(check: Check, output: str, passes: bool) -> None:
    assert (check.failure(output) == "") is passes


def test_load_tasks_reads_ids_prompts_and_checks(project: Path) -> None:
    tasks = load_tasks(project / "tasks.yaml")
    assert [t.id for t in tasks] == ["capital", "json"]
    assert [c.label for c in tasks[0].checks] == ["contains: Paris", "max_chars: 20"]
    assert [c.label for c in tasks[1].checks] == ["json_valid", "json_has: name"]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("tasks: []", "non-empty"),
        ("tasks:\n  - id: a\n    checks: [json_valid]", "no prompt"),
        ("tasks:\n  - id: a\n    prompt: p", "no checks"),
        ("tasks:\n  - id: a\n    prompt: p\n    checks: [{vibes: good}]", "unknown check 'vibes'"),
        ("tasks:\n  - id: a\n    prompt: p\n    checks: [{regex: '('}]", "bad regex"),
        (
            "tasks:\n  - {id: a, prompt: p, checks: [json_valid]}\n"
            "  - {id: a, prompt: q, checks: [json_valid]}",
            "used twice",
        ),
    ],
)
def test_load_tasks_rejects_mistakes(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "t.yaml"
    path.write_text(text)
    with pytest.raises(ValueError, match=message):
        load_tasks(path)


def test_run_tasks_passes_model_and_reports_each_failure(project: Path) -> None:
    tasks = load_tasks(project / "tasks.yaml")
    good = run_tasks(tasks, _cmd(project), cwd=project, model="new")
    assert all(r.passed for r in good.values())
    bad = run_tasks(tasks, _cmd(project), cwd=project, model="bad")
    assert bad["capital"].failures == ["does not contain 'Paris'", "is 44 characters (max 20)"]
    assert bad["json"].why == "is not valid JSON"


def test_run_tasks_reports_command_failures(project: Path) -> None:
    tasks = load_tasks(project / "tasks.yaml")
    crashed = run_tasks(tasks, f"{sys.executable} -c 'raise SystemExit(3)'", cwd=project)
    assert crashed["capital"].error.startswith("command exited with code 3")
    missing = run_tasks(tasks, "no-such-command-xyz", cwd=project)
    assert missing["capital"].error.startswith("command could not run")
    slow = run_tasks(
        tasks, f"{sys.executable} -c 'import time; time.sleep(5)'", cwd=project, timeout=0.3
    )
    assert slow["capital"].error == "command timed out after 0.3s"
    assert not slow["capital"].passed


def test_compare_separates_regressions_from_existing_failures() -> None:
    before = {
        "a": TaskResult("a"),
        "b": TaskResult("b"),
        "c": TaskResult("c", failures=["x"]),
        "d": TaskResult("d", failures=["x"]),
    }
    after = {
        "a": TaskResult("a"),
        "b": TaskResult("b", failures=["now wrong"]),
        "c": TaskResult("c"),
        "d": TaskResult("d", error="crashed"),
        "new": TaskResult("new", failures=["x"]),  # not in the baseline: not a regression
    }
    outcome = compare(before, after)
    assert outcome.regressed == ["b"]
    assert outcome.fixed == ["c"]
    assert outcome.still_failing == ["d", "new"]
    assert outcome.still_passing == ["a"]
    assert not outcome.ok


def test_results_round_trip(tmp_path: Path) -> None:
    results = {"a": TaskResult("a", "out"), "b": TaskResult("b", "x", ["bad"], "")}
    save_results(tmp_path / "sub" / "base.json", results, model="m1")
    loaded = load_results(tmp_path / "sub" / "base.json")
    assert loaded["a"].passed and loaded["b"].failures == ["bad"]


# ── CLI ──────────────────────────────────────────────────────────────────────


def _run(monkeypatch, handler, argv: list[str]) -> tuple[int, str]:
    recorder = Console(record=True, width=200)
    monkeypatch.setattr(cli, "console", recorder)
    return handler(build_parser().parse_args(argv)), recorder.export_text()


def test_regress_records_a_baseline_then_catches_a_worse_model(project: Path, monkeypatch) -> None:
    base = ["regress", "--tasks", str(project / "tasks.yaml"), "--run-cmd", _cmd(project)]
    base += ["--path", str(project), "--baseline-file", str(project / "base.json")]

    code, out = _run(monkeypatch, cli._cmd_regress, [*base, "--model", "new"])
    assert code == 2 and "no baseline" in out

    code, out = _run(monkeypatch, cli._cmd_regress, [*base, "--model", "old", "--record"])
    assert code == 0 and "Recorded 2 task result(s)" in out and "2 pass, 0 fail" in out

    code, out = _run(monkeypatch, cli._cmd_regress, [*base, "--model", "new"])
    assert code == 0 and "No regressions across 2 task(s)" in out

    code, out = _run(monkeypatch, cli._cmd_regress, [*base, "--model", "bad"])
    assert code == 1
    assert "REGRESSED" in out and "is not valid JSON" in out and "2 task(s) regressed" in out


def test_regress_can_compare_two_models_directly(project: Path, monkeypatch) -> None:
    argv = ["regress", "--tasks", str(project / "tasks.yaml"), "--run-cmd", _cmd(project)]
    argv += ["--path", str(project), "--baseline-model", "old", "--model", "bad"]
    argv += ["--baseline-file", str(project / "none.json")]
    code, _ = _run(monkeypatch, cli._cmd_regress, argv)
    assert code == 1


def test_models_fix_reverts_when_a_task_regresses(tmp_path: Path, monkeypatch) -> None:
    """The app reads its model from code, so rewriting the ID changes its answers."""
    (tmp_path / "config.py").write_text('MODEL = "gpt-4"\n')
    (tmp_path / "app.py").write_text(
        "import sys\nfrom config import MODEL\nsys.stdin.read()\n"
        "print('Lyon' if '5.6' in MODEL else 'Paris')\n"
    )
    (tmp_path / "tasks.yaml").write_text(
        "tasks:\n  - id: capital\n    prompt: capital of France?\n    checks:\n      - contains: Paris\n"
    )
    argv = ["models", "--path", str(tmp_path), "--fix", "--tasks", str(tmp_path / "tasks.yaml")]
    code, out = _run(monkeypatch, cli._cmd_models, [*argv, "--run-cmd", f"{sys.executable} app.py"])
    assert code == 1
    assert "REGRESSED" in out and "all edits were reverted" in out
    assert (tmp_path / "config.py").read_text() == 'MODEL = "gpt-4"\n'

    code, out = _run(monkeypatch, cli._cmd_models, argv)
    assert code == 2 and "--tasks needs --run-cmd" in out


def test_models_fix_keeps_edits_when_tasks_still_pass(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "config.py").write_text('MODEL = "gpt-4"\n')
    (tmp_path / "app.py").write_text("import sys\nsys.stdin.read()\nprint('Paris')\n")
    (tmp_path / "tasks.yaml").write_text(
        "tasks:\n  - id: capital\n    prompt: capital?\n    checks:\n      - contains: Paris\n"
    )
    argv = ["models", "--path", str(tmp_path), "--fix", "--tasks", str(tmp_path / "tasks.yaml")]
    code, out = _run(monkeypatch, cli._cmd_models, [*argv, "--run-cmd", f"{sys.executable} app.py"])
    assert code == 0 and "REGRESSED" not in out
    assert (tmp_path / "config.py").read_text() == 'MODEL = "gpt-5.6-sol"\n'
