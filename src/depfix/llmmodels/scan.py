"""Find retired or retiring LLM model IDs in a checkout, and rewrite them.

A model ID is just a string, so there is no call graph to walk: the scan is a
token match over source and config files. Deterministic, no LLM.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from depfix.llmmodels.catalog import CATALOG_PATH, ModelRetirement, RetirementCatalog

SKIP_DIRS = frozenset(
    {
        ".git", ".hg", ".svn", ".depfix", ".depfix-venv", "node_modules", "venv", ".venv", "env",
        "dist", "build", "out", "target", "vendor", "coverage", "__pycache__", ".next", ".nuxt",
        ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".idea", ".vscode",
    }
)  # fmt: skip
TEXT_SUFFIXES = frozenset(
    {
        ".py", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".rb", ".java", ".kt", ".rs",
        ".php", ".cs", ".swift", ".scala", ".ex", ".exs", ".sh", ".json", ".yaml", ".yml", ".toml",
        ".ini", ".cfg", ".env", ".tf", ".tfvars",
    }
)  # fmt: skip
_LOCKFILES = frozenset({"package-lock.json", "pnpm-lock.yaml", "npm-shrinkwrap.json"})
MAX_FILE_BYTES = 1_000_000

# Prefixes that cannot be mistaken for anything else. Short IDs without one
# (the OpenAI o-series, for example) only count on a line that also says "model".
_DISTINCTIVE = re.compile(
    r"^(?:claude-|gpt-|chatgpt-|text-|dall-e|whisper-|tts-|sora-|codex-|computer-use)"
)
_MODEL_WORD = re.compile(r"model", re.IGNORECASE)


def _git_files(root: Path) -> list[Path] | None:
    """Tracked and untracked-but-not-ignored files, or ``None`` outside a git checkout."""
    try:
        listed = subprocess.run(  # nosec B607 -- fixed argv, git resolved from PATH by design
            [
                "git",
                "-C",
                str(root),
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode != 0:
        return None
    return [
        root / name for name in sorted(listed.stdout.decode(errors="replace").split("\0")) if name
    ]


def _walk(root: Path) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            yield Path(dirpath) / name


def iter_text_files(root: Path) -> Iterator[Path]:
    """Source and config files under ``root``, skipping vendored and build output.

    In a git checkout ``.gitignore`` decides what is build output.
    """
    listed = _git_files(root)
    for path in listed if listed is not None else _walk(root):
        name = path.name
        if name in _LOCKFILES or path == CATALOG_PATH:
            continue
        if SKIP_DIRS.intersection(path.relative_to(root).parts[:-1]):
            continue
        if path.suffix.lower() not in TEXT_SUFFIXES and not name.startswith(".env"):
            continue
        try:
            if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
                continue
        except OSError:
            continue
        yield path


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


@dataclass(frozen=True)
class ModelUsage:
    """One place a retired or retiring model ID appears."""

    relpath: str
    line: int
    model: str
    entry: ModelRetirement
    snippet: str


def _pattern(catalog: RetirementCatalog) -> re.Pattern[str]:
    # Whole tokens only, so a short ID does not match inside a longer one, and a
    # Bedrock ("anthropic.<id>-v1:0"), Vertex ("<id>@date") or fine-tune ("ft:<id>:org")
    # ID is left alone: those follow a different schedule.
    ids = "|".join(re.escape(m) for m in sorted(catalog.entries, key=len, reverse=True))
    return re.compile(rf"(?<![\w.\-/:@])(?:(?!ft:)[a-z][a-z_]*[/:])?(?P<id>{ids})(?![\w.\-:@])")


def _matches(line: str, pattern: re.Pattern[str]) -> Iterator[re.Match[str]]:
    has_model_word: bool | None = None
    for match in pattern.finditer(line):
        if not _DISTINCTIVE.match(match.group("id")):
            if has_model_word is None:
                has_model_word = bool(_MODEL_WORD.search(line))
            if not has_model_word:
                continue
        yield match


def find_model_usages(root: Path, catalog: RetirementCatalog) -> list[ModelUsage]:
    """Every use of a catalogued model ID under ``root``, in path/line order."""
    pattern = _pattern(catalog)
    usages: list[ModelUsage] = []
    for path in iter_text_files(root):
        text = read_text(path)
        if text is None:
            continue
        relpath = path.relative_to(root).as_posix()
        for number, line in enumerate(text.splitlines(), start=1):
            for match in _matches(line, pattern):
                model = match.group("id")
                usages.append(
                    ModelUsage(relpath, number, model, catalog.entries[model], line.strip()[:160])
                )
    return usages


def rewrite_text(text: str, catalog: RetirementCatalog) -> tuple[str, int]:
    """Point every rewritable model ID in ``text`` at its final replacement.

    IDs whose provider names no single replacement are left untouched.
    Returns the new text and how many IDs were replaced.
    """
    pattern = _pattern(catalog)
    replaced = 0
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        for match in reversed(list(_matches(line, pattern))):
            target = catalog.final_replacement(match.group("id"))
            if target is None:
                continue
            line = line[: match.start("id")] + target + line[match.end("id") :]
            replaced += 1
        out.append(line)
    return "".join(out), replaced


def rewrite_models(root: Path, catalog: RetirementCatalog) -> dict[str, str]:
    """Rewrite model IDs on disk. Returns ``{relpath: original text}`` for undo."""
    originals: dict[str, str] = {}
    for path in iter_text_files(root):
        text = read_text(path)
        if text is None:
            continue
        new_text, replaced = rewrite_text(text, catalog)
        if replaced:
            originals[path.relative_to(root).as_posix()] = text
            path.write_text(new_text, encoding="utf-8")
    return originals


def restore(root: Path, originals: dict[str, str]) -> None:
    """Undo :func:`rewrite_models`."""
    for relpath, text in originals.items():
        (root / relpath).write_text(text, encoding="utf-8")
