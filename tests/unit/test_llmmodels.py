"""Unit tests for the model-retirement catalog, scanner and rewriter."""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest
from rich.console import Console

from depfix import cli
from depfix.cli import build_parser
from depfix.llmmodels import (
    default_catalog,
    find_model_usages,
    load_catalog,
    rewrite_models,
    rewrite_text,
)

CATALOG = default_catalog()
TODAY = date(2026, 11, 19)


def _write(root: Path, relpath: str, text: str) -> Path:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ── catalog ──────────────────────────────────────────────────────────────────


def test_catalog_entries_carry_date_replacement_and_source() -> None:
    entry = CATALOG.get("claude-sonnet-4-5-20250929")
    assert entry is not None
    assert entry.provider == "anthropic"
    assert entry.retires == date(2026, 11, 30)
    assert entry.replacement == "claude-sonnet-5-5"
    assert entry.source_url.startswith("https://platform.claude.com/")
    assert entry.status(TODAY) == "retiring"
    assert entry.urgency(TODAY).days_left == 11
    assert entry.status(date(2026, 11, 30)) == "retired"


def test_every_replacement_chain_ends_or_is_marked_manual() -> None:
    for model, entry in CATALOG.entries.items():
        final = CATALOG.final_replacement(model)
        if entry.replacement is None:
            assert final is None
        else:
            # Never point code at a model that is itself in the catalog.
            assert final is None or final not in CATALOG.entries


def test_final_replacement_skips_replacements_that_have_since_retired() -> None:
    assert CATALOG.get("o1-preview").replacement == "o3"
    assert CATALOG.final_replacement("o1-preview") == "gpt-6.1-sol"
    assert CATALOG.final_replacement("gpt-3.5-turbo-0613") == "gpt-5.6-terra"


def test_final_replacement_is_none_when_provider_names_no_single_model() -> None:
    assert CATALOG.final_replacement("whisper-1") is None
    assert CATALOG.final_replacement("claude-mythos-preview") is None


def test_load_catalog_rejects_duplicates_and_bad_dates(tmp_path: Path) -> None:
    dup = _write(
        tmp_path,
        "dup.yaml",
        "providers:\n  x:\n    models:\n"
        "      - {ids: [a, a], retires: 2026-01-01, replacement: b}\n",
    )
    with pytest.raises(ValueError, match="listed twice"):
        load_catalog(dup)
    bad = _write(
        tmp_path, "bad.yaml", "providers:\n  x:\n    models:\n      - {ids: [a], retires: soon}\n"
    )
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        load_catalog(bad)


# ── scanning ─────────────────────────────────────────────────────────────────


def test_finds_model_ids_in_code_and_config(tmp_path: Path) -> None:
    _write(tmp_path, "app.py", 'client.messages.create(model="claude-3-opus-20240229")\n')
    _write(tmp_path, "src/chat.ts", "const MODEL = 'gpt-4o-2024-08-06';\n")
    _write(tmp_path, "config/llm.yaml", "model: openai/gpt-4\n")
    _write(tmp_path, ".env.example", "LLM_MODEL=gpt-3.5-turbo\n")
    found = {(u.relpath, u.line, u.model) for u in find_model_usages(tmp_path, CATALOG)}
    assert found == {
        ("app.py", 1, "claude-3-opus-20240229"),
        ("src/chat.ts", 1, "gpt-4o-2024-08-06"),
        ("config/llm.yaml", 1, "gpt-4"),
        (".env.example", 1, "gpt-3.5-turbo"),
    }


@pytest.mark.parametrize(
    "line",
    [
        'model = "claude-sonnet-5-5"',  # active model
        'model = "gpt-4-turbo-2099-01-01"',  # longer ID that merely starts with a retired one
        'model = "gpt-4o"',  # undated alias the provider has not listed
        'model = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"',  # Bedrock: own schedule
        'model = "claude-sonnet-4-5@20250929"',  # Vertex: own schedule
        'model = "ft:gpt-3.5-turbo-0613:acme::8abc"',  # fine-tune
        'retries = "o3"',  # short ID with nothing saying it is a model
        'url = "https://example.com/docs/gpt-4/"',
    ],
)
def test_ignores_lookalikes(tmp_path: Path, line: str) -> None:
    _write(tmp_path, "app.py", line + "\n")
    assert find_model_usages(tmp_path, CATALOG) == []


def test_short_ids_count_when_the_line_says_model(tmp_path: Path) -> None:
    _write(tmp_path, "app.py", 'MODEL = "o3"\n')
    assert [u.model for u in find_model_usages(tmp_path, CATALOG)] == ["o3"]


def test_skips_vendored_directories_lockfiles_and_docs(tmp_path: Path) -> None:
    for relpath in ("node_modules/x/index.js", "package-lock.json", "README.md", "venv/a.py"):
        _write(tmp_path, relpath, '"gpt-4"\n')
    assert find_model_usages(tmp_path, CATALOG) == []


# ── rewriting ────────────────────────────────────────────────────────────────


def test_rewrite_text_replaces_only_models_with_a_named_replacement() -> None:
    text = (
        'a = "claude-3-opus-20240229"\n'
        'b = "anthropic/claude-sonnet-4-5"\n'
        'c = "whisper-1"\n'  # provider offers two choices: left for a human
        'd = "claude-sonnet-5-5"\n'
    )
    new_text, replaced = rewrite_text(text, CATALOG)
    assert replaced == 2
    assert new_text == (
        'a = "claude-opus-4-8"\n'
        'b = "anthropic/claude-sonnet-5-5"\n'
        'c = "whisper-1"\n'
        'd = "claude-sonnet-5-5"\n'
    )


def test_rewrite_models_edits_files_and_returns_originals(tmp_path: Path) -> None:
    path = _write(tmp_path, "app.py", 'model = "gpt-4"\n')
    _write(tmp_path, "other.py", "x = 1\n")
    originals = rewrite_models(tmp_path, CATALOG)
    assert originals == {"app.py": 'model = "gpt-4"\n'}
    assert path.read_text() == 'model = "gpt-5.6-sol"\n'
    assert find_model_usages(tmp_path, CATALOG) == []


# ── CLI ──────────────────────────────────────────────────────────────────────


def _run(monkeypatch, argv: list[str]) -> tuple[int, str]:
    recorder = Console(record=True, width=200)
    monkeypatch.setattr(cli, "console", recorder)
    code = cli._cmd_models(build_parser().parse_args(argv))
    return code, recorder.export_text()


def test_cli_reports_usages_and_check_sets_exit_code(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path, "app.py", 'model = "claude-3-opus-20240229"\n')
    code, out = _run(monkeypatch, ["models", "--path", str(tmp_path)])
    assert code == 0
    assert "claude-3-opus-20240229" in out and "claude-opus-4-8" in out and "app.py:1" in out
    code, _ = _run(monkeypatch, ["models", "--path", str(tmp_path), "--check"])
    assert code == 1


def test_cli_clean_repo_passes_check(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path, "app.py", 'model = "claude-sonnet-5-5"\n')
    code, out = _run(monkeypatch, ["models", "--path", str(tmp_path), "--check"])
    assert code == 0
    assert "No retired or retiring model IDs" in out


def test_cli_fix_keeps_edits_when_eval_still_passes(tmp_path: Path, monkeypatch) -> None:
    path = _write(tmp_path, "app.py", 'model = "gpt-4"\n')
    ok = f"{sys.executable} -c pass"
    code, out = _run(monkeypatch, ["models", "--path", str(tmp_path), "--fix", "--eval-cmd", ok])
    assert code == 0
    assert path.read_text() == 'model = "gpt-5.6-sol"\n'
    assert "0 before, 0 after" in out


def test_cli_fix_reverts_when_eval_starts_failing(tmp_path: Path, monkeypatch) -> None:
    path = _write(tmp_path, "app.py", 'model = "gpt-4"\n')
    # Passes only while the old model ID is still in the file.
    script = "import sys; sys.exit(0 if 'gpt-4\"' in open('app.py').read() else 1)"
    _write(tmp_path, "eval_check.txt", script)
    cmd = f"{sys.executable} -c \"exec(open('eval_check.txt').read())\""
    code, out = _run(monkeypatch, ["models", "--path", str(tmp_path), "--fix", "--eval-cmd", cmd])
    assert code == 1
    assert path.read_text() == 'model = "gpt-4"\n'
    assert "reverted" in out
