"""Move a PyPI or RubyGems dependency declaration to a target version.

This is the Dependabot-style "bump the declared version" writer for Python
and Ruby manifests. It keeps each declaration's operator style instead of
replacing it with an exact pin:

* a floor (``>=1.2``, ``~=1.2``, ``~> 1.2``, ``^1.2``, ``==1.2``) moves to the target;
* a ceiling (``<2``, ``<=1.9``) is kept when the target already satisfies it
  and widened just enough when it does not;
* exclusions (``!=1.3``) and environment markers, extras, comments and quoting
  are kept as written.

Edits are textual and minimal: a manifest is never reserialised, so the
diff a reviewer sees is only the version text that changed.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from depfix.ecosystems.manifests import _normalize_pypi

_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*$")
_PY_SKIP = frozenset(
    {
        "node_modules",
        ".git",
        "dist",
        "build",
        ".venv",
        "venv",
        ".depfix-venv",
        "__pycache__",
        ".tox",
    }
)
_RUBY_SKIP = frozenset({".git", "vendor", "node_modules", ".bundle", ".depfix-bundle"})


@dataclass(frozen=True)
class DeclarationBump:
    """One manifest whose declaration(s) of ``package`` were moved to a target."""

    manifest_relpath: str
    original_content: str
    fixed_content: str
    package: str
    section: str
    old_range: str
    new_range: str
    lock_hint: str = "regenerate the lockfile before merging"

    @property
    def note(self) -> str:
        return (
            f"{self.manifest_relpath}: bumped {self.package} {self.old_range!r} -> "
            f"{self.new_range!r}; {self.lock_hint}"
        )

    # Aliases kept for callers written against the older PyPI/Gemfile bumps.
    @property
    def old_spec(self) -> str:
        return self.old_range

    @property
    def new_spec(self) -> str:
        return self.new_range


@dataclass(frozen=True)
class BumpPlan:
    bumps: list[DeclarationBump]
    declines: list[str]


# --- version arithmetic --------------------------------------------------------


def _parts(version: str) -> list[int] | None:
    version = version.strip().lstrip("v")
    if not _VERSION_RE.match(version):
        return None
    return [int(p) for p in version.split(".")]


def _cmp(a: list[int], b: list[int]) -> int:
    width = max(len(a), len(b))
    pa, pb = a + [0] * (width - len(a)), b + [0] * (width - len(b))
    return (pa > pb) - (pa < pb)


def _fmt(parts: Iterable[int]) -> str:
    return ".".join(str(p) for p in parts)


def _same_precision(target: list[int], like: list[int]) -> str:
    """``target`` written with as many components as ``like`` (at least two)."""
    width = max(2, len(like))
    padded = target + [0] * max(0, width - len(target))
    return _fmt(padded[:width])


def _raise_ceiling(old: list[int], target: list[int]) -> list[int]:
    """The smallest ceiling of ``old``'s shape that admits ``target``.

    ``<2`` / target 3.1.0 -> ``<4``; ``<2.0`` -> ``<4.0``; ``<1.5`` / 1.6.2 -> ``<1.7``.
    """
    nonzero = [i for i, p in enumerate(old) if p != 0]
    pos = nonzero[-1] if nonzero else 0
    padded = target + [0] * max(0, len(old) - len(target))
    raised = padded[: pos + 1]
    raised[pos] += 1
    return raised + [0] * (len(old) - pos - 1)


def major_of(spec: str) -> int | None:
    match = re.search(r"\d+", spec)
    return int(match.group(0)) if match else None


# --- clause rewriting ----------------------------------------------------------

_PEP440_CLAUSE_RE = re.compile(
    r"^(?P<lead>\s*)(?P<op>===|==|~=|>=|<=|!=|<|>)(?P<ws>\s*)(?P<ver>[^\s,]+)(?P<trail>\s*)$"
)
_RUBY_CLAUSE_RE = re.compile(
    r"^(?P<lead>\s*)(?P<op>~>|>=|<=|!=|=|<|>)?(?P<ws>\s*)(?P<ver>[^\s]+)(?P<trail>\s*)$"
)
_POETRY_CLAUSE_RE = re.compile(
    r"^(?P<lead>\s*)(?P<op>\^|~(?!=))(?P<ws>\s*)(?P<ver>[^\s,]+)(?P<trail>\s*)$"
)


def _rewrite_clause(op: str, ver: str, target: list[int]) -> str | None:
    """New version text for one ``op ver`` clause, or None to leave it alone."""
    if ver.endswith(".*"):
        old = _parts(ver[:-2])
        if old is None or op != "==":
            return None
        padded = target + [0] * max(0, len(old) - len(target))
        new = _fmt(padded[: len(old)])
        return new + ".*" if _cmp(old, padded[: len(old)]) < 0 else None
    old = _parts(ver)
    if old is None:
        return None
    # Floors only ever move forward: a declaration already at or past the
    # target is left alone rather than downgraded.
    if op in ("==", "===", "=", ">=", ">", "", "^", "~"):
        return _fmt(target) if _cmp(old, target) < 0 else None
    if op in ("~=", "~>"):
        new = _same_precision(target, old)
        return new if _cmp(old, _parts(new) or old) < 0 else None
    if op == "<":
        return None if _cmp(target, old) < 0 else _fmt(_raise_ceiling(old, target))
    if op == "<=":
        return None if _cmp(target, old) <= 0 else _fmt(target)
    return None  # "!=" and anything unknown


def _rewrite_spec(
    spec: str, target: list[int], *, split: str, clause_res: tuple[re.Pattern[str], ...]
) -> str | None:
    """Rewrite a comma-separated specifier; None when nothing it says can be moved."""
    clauses = spec.split(split) if split else [spec]
    out: list[str] = []
    changed = False
    for clause in clauses:
        match = next((m for r in clause_res if (m := r.match(clause))), None)
        if match is None:
            if clause.strip() in ("", "*"):
                out.append(clause)
                continue
            return None
        op = match.group("op") or ""
        new_ver = _rewrite_clause(op, match.group("ver"), target)
        if new_ver is None:
            out.append(clause)
            continue
        if op == ">":
            op = ">="
        changed = True
        out.append(f"{match.group('lead')}{op}{match.group('ws')}{new_ver}{match.group('trail')}")
    if not changed:
        return None
    return split.join(out) if split else out[0]


def rewrite_pep440(spec: str, target_version: str) -> str | None:
    """``">=1.0,<2"`` at 2.3.0 -> ``">=2.3.0,<3"``. None if there is no version to move."""
    target = _parts(target_version)
    if target is None:
        return None
    new = _rewrite_spec(spec, target, split=",", clause_res=(_PEP440_CLAUSE_RE,))
    return new if new != spec else None


def rewrite_poetry(spec: str, target_version: str) -> str | None:
    """Poetry/Pipfile constraint: ``^1.2``, ``~1.2``, bare ``1.2`` or PEP 440 clauses."""
    target = _parts(target_version)
    if target is None or spec.strip() in ("", "*"):
        return None
    bare = _parts(spec)
    if bare is not None:
        return _fmt(target) if _cmp(bare, target) != 0 else None
    new = _rewrite_spec(spec, target, split=",", clause_res=(_POETRY_CLAUSE_RE, _PEP440_CLAUSE_RE))
    return new if new != spec else None


def _ruby_admits(clause: str, target: list[int]) -> bool:
    match = _RUBY_CLAUSE_RE.match(clause)
    old = _parts(match.group("ver")) if match else None
    if match is None or old is None:
        return True
    op = match.group("op") or "="
    c = _cmp(target, old)
    if op == "~>":
        ceiling = old[:-1] if len(old) > 1 else old
        ceiling = [*ceiling[:-1], ceiling[-1] + 1]
        return c >= 0 and _cmp(target, ceiling) < 0
    return {
        "=": c == 0,
        "!=": c != 0,
        ">=": c >= 0,
        ">": c > 0,
        "<=": c <= 0,
        "<": c < 0,
    }.get(op, True)


def _admits(op: str, ver: str, target: list[int]) -> bool:
    """Whether one clause (PEP 440, Ruby or Poetry operator) allows ``target``."""
    if op in ("~>", "~="):
        return _ruby_admits(f"~> {ver}", target)
    old = _parts(ver)
    if old is None:
        return True
    if op == "^":
        width = next((i for i, p in enumerate(old) if p != 0), len(old) - 1)
        ceiling = [*old[:width], old[width] + 1]
        return _cmp(target, old) >= 0 and _cmp(target, ceiling) < 0
    if op == "~":
        ceiling = [old[0] + 1] if len(old) == 1 else [old[0], old[1] + 1]
        return _cmp(target, old) >= 0 and _cmp(target, ceiling) < 0
    return _ruby_admits(f"{'=' if op in ('==', '===', '') else op} {ver}", target)


_ANY_CLAUSE_RE = re.compile(
    r"^\s*(?P<op>===|==|~=|~>|>=|<=|!=|\^|~|=|<|>)?\s*(?P<ver>v?\d+(?:\.\d+)*)\s*$"
)


def observed_floor(declared: str, feed_version: str) -> str | None:
    """The version a declaration proves a repository is on, relative to a newer feed.

    An exact pin (``==9.0.0``, ``= 9.0``, ``9.0.0``) is that version. A range
    that cannot reach ``feed_version`` (``>=7.0,<8``, ``~> 5.0``, ``^1.2``) proves
    the repository is on its floor's line, so the floor is returned. A range
    that already admits the feed version says nothing about what is installed:
    None. Versions come back as ``MAJOR.MINOR.PATCH``.
    """
    target = _parts(feed_version)
    if target is None or not declared.strip():
        return None
    clauses = []
    for raw in declared.split(","):
        match = _ANY_CLAUSE_RE.match(raw)
        if match is None:
            return None
        clauses.append((match.group("op") or "", match.group("ver").lstrip("v")))

    def three(ver: str) -> str:
        parts = _parts(ver) or [0]
        return _fmt([*parts, 0, 0, 0][:3])

    exact = [ver for op, ver in clauses if op in ("==", "===", "=", "")]
    if exact:
        return three(exact[0])
    if all(_admits(op, ver, target) for op, ver in clauses):
        return None
    floors = [ver for op, ver in clauses if op in (">=", ">", "~=", "~>", "^", "~")]
    return three(floors[0]) if floors else None


def ruby_constraints_admit(clauses: list[str], target_version: str) -> bool:
    """Whether a gem requirement already allows ``target_version``."""
    target = _parts(target_version)
    return target is None or all(_ruby_admits(c, target) for c in clauses)


def rewrite_ruby_clause(clause: str, target_version: str) -> str | None:
    target = _parts(target_version)
    if target is None:
        return None
    new = _rewrite_spec(clause, target, split="", clause_res=(_RUBY_CLAUSE_RE,))
    return new if new != clause else None


# --- PyPI manifests --------------------------------------------------------------

_SPECIFIER = r"(?:===|==|~=|>=|<=|!=|<|>)"
_REQ_LINE_RE = re.compile(
    rf"^(?P<prefix>\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?)"
    rf"(?P<spec>\s*{_SPECIFIER}[^;#\r\n]*?)(?P<marker>\s*;[^#\r\n]*?)?"
    r"(?P<comment>\s*#.*?)?(?P<newline>\r?\n)?$"
)
_PEP621_ENTRY_RE = re.compile(
    r"(?P<quote>['\"])(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)"
    rf"(?P<extras>\[[^\]]*\])?(?P<spec>\s*{_SPECIFIER}[^'\";\r\n]*)"
    r"(?P<marker>\s*;[^'\"\r\n]*)?(?P=quote)"
)
_TABLE_RE = re.compile(r"^\s*\[\[?(?P<name>[^\]]+)\]\]?\s*(?:#.*)?$")
_TABLE_ENTRY_RE = re.compile(
    r"^(?P<lead>\s*(?P<name>[\"']?[A-Za-z0-9][A-Za-z0-9._-]*[\"']?)\s*=\s*)"
    r"(?P<quote>['\"])(?P<body>[^'\"\r\n]*)(?P=quote)"
)
_INLINE_VERSION_RE = re.compile(
    r"^(?P<lead>\s*(?P<name>[\"']?[A-Za-z0-9][A-Za-z0-9._-]*[\"']?)\s*=\s*\{[^}\r\n]*?\bversion\s*=\s*)"
    r"(?P<quote>['\"])(?P<body>[^'\"\r\n]*)(?P=quote)"
)


def _is_dependency_table(table: str, filename: str) -> bool:
    table = table.strip()
    if filename == "Pipfile":
        return table in ("packages", "dev-packages")
    return table.startswith("tool.poetry") and table.endswith("dependencies")


def _iter(root: Path, skip: frozenset[str], pattern: str) -> list[Path]:
    return sorted(
        p
        for p in root.rglob(pattern)
        if p.is_file() and not any(part in skip for part in p.relative_to(root).parts[:-1])
    )


def _requirement_files(root: Path) -> list[Path]:
    found = set(_iter(root, _PY_SKIP, "requirements*.txt"))
    found |= set(_iter(root, _PY_SKIP, "requirements*.in"))
    found |= {p for p in _iter(root, _PY_SKIP, "*.txt") if p.parent.name == "requirements"}
    return sorted(found)


def _bump_requirements(text: str, wanted: str, target: str) -> tuple[str, str | None, str | None]:
    old_spec = new_spec = None
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        match = _REQ_LINE_RE.match(line)
        if match is None or _normalize_pypi(match.group("name")) != wanted:
            out.append(line)
            continue
        spec = match.group("spec")
        new = rewrite_pep440(spec.strip(), target)
        if new is None:
            out.append(line)
            continue
        old_spec, new_spec = old_spec or spec.strip(), new_spec or new
        lead = spec[: len(spec) - len(spec.lstrip())]
        out.append(
            f"{match.group('prefix')}{lead}{new}{match.group('marker') or ''}"
            f"{match.group('comment') or ''}{match.group('newline') or ''}"
        )
    return "".join(out), old_spec, new_spec


def _bump_toml_like(
    text: str, wanted: str, target: str, filename: str
) -> tuple[str, str | None, str | None]:
    old_spec = new_spec = None
    table = ""
    out: list[str] = []

    def entry(match: re.Match[str]) -> str:
        nonlocal old_spec, new_spec
        if _normalize_pypi(match.group("name")) != wanted:
            return match.group(0)
        new = rewrite_pep440(match.group("spec").strip(), target)
        if new is None:
            return match.group(0)
        old_spec, new_spec = old_spec or match.group("spec").strip(), new_spec or new
        return (
            f"{match.group('quote')}{match.group('name')}{match.group('extras') or ''}"
            f"{new}{match.group('marker') or ''}{match.group('quote')}"
        )

    for line in text.splitlines(keepends=True):
        header = _TABLE_RE.match(line)
        if header:
            table = header.group("name")
            out.append(line)
            continue
        if _is_dependency_table(table, filename):
            match = _INLINE_VERSION_RE.match(line) or _TABLE_ENTRY_RE.match(line)
            if match and _normalize_pypi(match.group("name").strip("'\"")) == wanted:
                body = match.group("body")
                new = rewrite_poetry(body, target)
                if new is not None:
                    old_spec, new_spec = old_spec or body, new_spec or new
                    q = match.group("quote")
                    line = f"{match.group('lead')}{q}{new}{q}{line[match.end() :]}"
            out.append(line)
            continue
        out.append(_PEP621_ENTRY_RE.sub(entry, line) if filename == "pyproject.toml" else line)
    return "".join(out), old_spec, new_spec


def bump_pypi_declarations(root: Path, package: str, target_version: str) -> BumpPlan:
    """Move every versioned declaration of ``package`` to ``target_version``."""
    wanted = _normalize_pypi(package)
    target = target_version.strip().lstrip("v")
    if _parts(target) is None:
        return BumpPlan([], [f"{target_version!r} is not a plain release version"])
    bumps: list[DeclarationBump] = []
    unversioned: list[str] = []
    candidates: list[tuple[Path, str]] = [(p, "requirements") for p in _requirement_files(root)]
    candidates += [(p, "pyproject") for p in _iter(root, _PY_SKIP, "pyproject.toml")]
    candidates += [(p, "Pipfile") for p in _iter(root, _PY_SKIP, "Pipfile")]
    for path, kind in candidates:
        try:
            original = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if kind == "requirements":
            fixed, old, new = _bump_requirements(original, wanted, target)
        else:
            fixed, old, new = _bump_toml_like(original, wanted, target, path.name)
        relpath = path.relative_to(root).as_posix()
        if old is not None and new is not None and fixed != original:
            bumps.append(DeclarationBump(relpath, original, fixed, package, kind, old, new))
        elif re.search(rf"(?im)^\s*['\"]?{re.escape(package)}['\"]?\s*(?:$|[=;#\[,])", original):
            unversioned.append(relpath)
    declines = []
    if not bumps:
        if unversioned:
            declines.append(
                f"{package} is declared without a version range in {', '.join(unversioned[:3])}; "
                "only its lockfile pins it, so there is no declaration to move"
            )
        else:
            declines.append(
                f"no requirements file, pyproject.toml or Pipfile declares {package} with a "
                "version depfix can rewrite (it may be transitive or declared in setup.py)"
            )
    return BumpPlan(bumps, declines)


# --- RubyGems manifests ------------------------------------------------------------

_GEM_DECL_RE = re.compile(
    r"^(?P<lead>\s*(?:gem|[A-Za-z_]\w*\.add_(?:runtime_|development_)?dependency)\s*\(?\s*)"
    r"(?P<q>['\"])(?P<name>[\w.-]+)(?P=q)"
    r"(?P<constraints>(?:\s*,\s*(?:['\"][^'\"]*['\"]|%w?[\[(][^\])]*[\])]))*)"
    r"(?P<rest>.*)$",
    re.MULTILINE,
)
_QUOTED_RE = re.compile(r"(?P<q>['\"])(?P<spec>[^'\"]*)(?P=q)")


def _ruby_files(root: Path) -> list[Path]:
    return sorted(
        set(_iter(root, _RUBY_SKIP, "Gemfile"))
        | set(_iter(root, _RUBY_SKIP, "gems.rb"))
        | set(_iter(root, _RUBY_SKIP, "*.gemspec"))
    )


def _bump_ruby_text(
    text: str, package: str, target: str, *, widen_only: bool = False
) -> tuple[str, str | None, str | None, bool]:
    old_spec = new_spec = None
    unversioned = False

    def replace(match: re.Match[str]) -> str:
        nonlocal old_spec, new_spec, unversioned
        if match.group("name") != package:
            return match.group(0)
        constraints = match.group("constraints")
        specs = [m.group("spec") for m in _QUOTED_RE.finditer(constraints)]
        if not specs:
            unversioned = True
            return match.group(0)
        if widen_only and ruby_constraints_admit(specs, target):
            return match.group(0)
        changed: list[str] = []

        def one(m: re.Match[str]) -> str:
            new = rewrite_ruby_clause(m.group("spec"), target)
            if new is None:
                changed.append(m.group("spec"))
                return m.group(0)
            changed.append(new)
            return f"{m.group('q')}{new}{m.group('q')}"

        rewritten = _QUOTED_RE.sub(one, constraints)
        if rewritten == constraints:
            return match.group(0)
        old_spec, new_spec = old_spec or ", ".join(specs), new_spec or ", ".join(changed)
        return f"{match.group('lead')}{match.group('q')}{package}{match.group('q')}{rewritten}{match.group('rest')}"

    return _GEM_DECL_RE.sub(replace, text), old_spec, new_spec, unversioned


def bump_ruby_declarations(root: Path, package: str, target_version: str) -> BumpPlan:
    """Move every versioned ``gem``/``add_dependency`` of ``package`` to the target."""
    target = target_version.strip().lstrip("v")
    if _parts(target) is None:
        return BumpPlan([], [f"{target_version!r} is not a plain release version"])
    bumps: list[DeclarationBump] = []
    unversioned: list[str] = []
    for path in _ruby_files(root):
        try:
            original = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        # A gemspec states what a library's users may install: only widen it
        # when the new release falls outside, never force a higher floor.
        fixed, old, new, bare = _bump_ruby_text(
            original, package, target, widen_only=path.suffix == ".gemspec"
        )
        relpath = path.relative_to(root).as_posix()
        if old is not None and new is not None and fixed != original:
            section = "gemspec" if path.suffix == ".gemspec" else "Gemfile"
            bumps.append(
                DeclarationBump(
                    relpath,
                    original,
                    fixed,
                    package,
                    section,
                    old,
                    new,
                    lock_hint="run `bundle lock --update` before merging",
                )
            )
        elif bare:
            unversioned.append(relpath)
    declines = []
    if not bumps:
        if unversioned:
            declines.append(
                f"{package} is declared without a version constraint in "
                f"{', '.join(unversioned[:3])}; only Gemfile.lock pins it, so there is no "
                "declaration to move"
            )
        else:
            declines.append(f"no Gemfile or gemspec declares {package} with a version constraint")
    return BumpPlan(bumps, declines)


def bump_declarations(root: Path, ecosystem: str, package: str, target_version: str) -> BumpPlan:
    if ecosystem == "python":
        return bump_pypi_declarations(root, package, target_version)
    if ecosystem == "ruby":
        return bump_ruby_declarations(root, package, target_version)
    return BumpPlan([], [f"no declaration writer for {ecosystem}"])


@dataclass(frozen=True)
class DriftBumps:
    bumps: list[DeclarationBump]
    declines: list[str]
    cross_major: bool = False


def drift_declaration_bumps(
    root: Path, ecosystem: str, package: str, old_version: str, new_version: str, policy: str
) -> DriftBumps:
    """Declaration edits for one registry drift (``old_version`` -> ``new_version``).

    ``policy`` is :func:`depfix.codemods.lockfile.dependency_drift_policy`'s
    verdict: ``automatic`` only stays within the declared major; ``review_pr``
    may cross it (the PR is then opened for review). A declaration on a major
    the drift record does not describe is left for that major's own record.
    """
    if policy == "declined":
        return DriftBumps([], [])
    plan = bump_declarations(root, ecosystem, package, new_version)
    old_major, new_major = major_of(old_version), major_of(new_version)
    kept: list[DeclarationBump] = []
    declines = list(plan.declines)
    cross = False
    for bump in plan.bumps:
        declared = major_of(bump.old_range)
        if declared is not None and declared not in (old_major, new_major):
            declines.append(
                f"{bump.manifest_relpath}: declared {bump.old_range!r} (major {declared}), but "
                f"this drift record is for major {old_major}; a rescan will produce the record "
                "for this declaration"
            )
            continue
        crosses = declared is not None and declared != new_major
        if crosses and policy == "automatic":
            declines.append(
                f"{bump.manifest_relpath}: refusing to bump {package} {bump.old_range!r} to "
                f"{new_version} automatically -- that crosses a major boundary"
            )
            continue
        cross = cross or crosses
        kept.append(bump)
    return DriftBumps(kept, declines if not kept else [], cross)
