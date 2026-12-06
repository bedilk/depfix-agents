"""Unit tests for mechanical project rules checked against a diff."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from depfix.verify.evidence import Verdict, collect_evidence, is_test_file, render_markdown
from depfix.verify.models import TestCase, TestFramework, TestRunResult, TestStatus
from depfix.verify.rules import Rules, check_rules, load_rules, parse_diff

DIFF = """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -3,0 +4,2 @@ def run():
+    print("debug")
+    return 1
@@ -10 +12 @@
-    old()
+    new()  # TODO tidy
diff --git a/old.py b/old.py
--- a/old.py
+++ /dev/null
@@ -1 +0,0 @@
-gone
diff --git a/migrations/001.sql b/migrations/001.sql
--- /dev/null
+++ b/migrations/001.sql
@@ -0,0 +1 @@
+DROP TABLE users;
"""


def test_parse_diff_collects_added_lines_with_line_numbers() -> None:
    files = parse_diff(DIFF)
    assert [f.path for f in files] == ["src/app.py", "migrations/001.sql"]
    assert files[0].added_lines == [
        (4, '    print("debug")'),
        (5, "    return 1"),
        (12, "    new()  # TODO tidy"),
    ]
    assert files[1].added_lines == [(1, "DROP TABLE users;")]


def test_check_rules_reports_each_broken_rule() -> None:
    rules = Rules(
        forbid_paths=("migrations/*", "*.lock"),
        forbid_added=(r"print\(", r"TODO"),
        require_tests_changed=True,
        max_files_changed=2,
    )
    changed = ["src/app.py", "old.py", "migrations/001.sql"]
    found = check_rules(rules, changed, parse_diff(DIFF), is_test_file=is_test_file)
    assert found == [
        "changed protected path `migrations/*`: migrations/001.sql",
        r"added forbidden pattern `print\(` at src/app.py:4",
        "added forbidden pattern `TODO` at src/app.py:12",
        "changed source files without changing any test file",
        "changed 3 files (limit is 2)",
    ]


def test_a_compliant_change_breaks_no_rules() -> None:
    rules = Rules(
        forbid_paths=("migrations/*",), forbid_added=("TODO",), require_tests_changed=True
    )
    diff = "+++ b/src/a.py\n@@ -0,0 +1 @@\n+x = 1\n+++ b/tests/test_a.py\n@@ -0,0 +1 @@\n+assert True\n"
    changed = ["src/a.py", "tests/test_a.py"]
    assert check_rules(rules, changed, parse_diff(diff), is_test_file=is_test_file) == []
    assert check_rules(Rules(), ["x.py"], [], is_test_file=is_test_file) == []


def test_load_rules(tmp_path: Path) -> None:
    path = tmp_path / "rules.yaml"
    path.write_text(
        "forbid_paths: ['migrations/*']\nforbid_added: ['TODO']\nrequire_tests_changed: true\nmax_files_changed: 20\n"
    )
    assert load_rules(path) == Rules(("migrations/*",), ("TODO",), True, 20)
    path.write_text("no_swearing: true\n")
    with pytest.raises(ValueError, match="unknown rule"):
        load_rules(path)
    path.write_text("forbid_added: ['(']\n")
    with pytest.raises(ValueError, match="bad pattern"):
        load_rules(path)


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
    )


def test_a_broken_rule_fails_the_evidence_report(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "migrations").mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    (root / "requirements.txt").write_text("")
    (root / "app.py").write_text("x = 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    _git(root, "checkout", "-q", "-b", "agent")
    (root / "app.py").write_text("x = 2\nprint(x)\n")
    (root / "migrations" / "1.sql").write_text("DROP TABLE t;\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "change")

    passing = TestRunResult(
        framework=TestFramework.PYTEST, cases=[TestCase(name="t", status=TestStatus.PASSED)]
    )
    kwargs = {"base": "main", "install": False, "runner": lambda *a, **k: passing}
    rules = Rules(forbid_paths=("migrations/*",), forbid_added=(r"print\(",))

    report = collect_evidence(root, rules=rules, **kwargs)
    assert report.verdict is Verdict.FAIL
    assert report.rule_violations == [
        "changed protected path `migrations/*`: migrations/1.sql",
        r"added forbidden pattern `print\(` at app.py:2",
    ]
    assert (
        "- FAIL: breaks a project rule: changed protected path `migrations/*`"
        in render_markdown(report)
    )

    # The same change passes when no rules are given.
    assert collect_evidence(root, **kwargs).verdict is Verdict.PASS
