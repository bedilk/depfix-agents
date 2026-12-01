"""Combine several bumps' edits into one change set for a grouped PR."""

from __future__ import annotations

import dataclasses
import difflib

from depfix.apply.models import FileEdit


def _merge_texts(base: str, versions: list[str]) -> str | None:
    """Apply each version's changes to ``base``; None if any two overlap."""
    base_lines = base.splitlines(keepends=True)
    hunks: list[tuple[int, int, list[str]]] = []
    for text in versions:
        new_lines = text.splitlines(keepends=True)
        matcher = difflib.SequenceMatcher(a=base_lines, b=new_lines, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag != "equal":
                hunks.append((i1, i2, new_lines[j1:j2]))
    hunks.sort(key=lambda h: (h[0], h[1]))
    deduped: list[tuple[int, int, list[str]]] = []
    for hunk in hunks:
        if deduped and deduped[-1] == hunk:
            continue
        if deduped and hunk[0] < max(deduped[-1][1], deduped[-1][0] + 1):
            return None
        deduped.append(hunk)
    out: list[str] = []
    cursor = 0
    for i1, i2, replacement in deduped:
        out.extend(base_lines[cursor:i1])
        out.extend(replacement)
        cursor = i2
    out.extend(base_lines[cursor:])
    return "".join(out)


def merge_edits(edit_sets: list[list[FileEdit]]) -> list[FileEdit] | None:
    """One edit per file covering every set's change, or None on a conflict.

    Every set must start from the same base (one base-branch commit), which
    holds for bumps planned in the same run.
    """
    by_path: dict[str, list[FileEdit]] = {}
    for edits in edit_sets:
        for edit in edits:
            by_path.setdefault(edit.relpath, []).append(edit)
    merged: list[FileEdit] = []
    for edits in by_path.values():
        if len(edits) == 1:
            merged.append(edits[0])
            continue
        base = edits[0].original_content
        if any(e.original_content != base for e in edits):
            return None
        text = _merge_texts(base, [e.fixed_content for e in edits])
        if text is None:
            return None
        merged.append(dataclasses.replace(edits[0], fixed_content=text))
    return merged
