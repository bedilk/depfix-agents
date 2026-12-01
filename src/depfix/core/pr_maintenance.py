"""Keep a repository's open depfix pull requests current.

Runs at the start of every ``depfix ci``, before new work is planned:

1. **Comment commands** on open depfix PRs (``@depfix rebase``,
   ``@depfix ignore this version`` ...; see :mod:`depfix.gh.commands`).
2. **Stale PRs**: a bump PR whose dependency the base branch already has at
   or past the PR's version, or no longer declares, is closed.

Superseding and rebasing happen when the PR is published again (see
:meth:`depfix.orchestrator.runner.Orchestrator._publish`).
"""

from __future__ import annotations

import logging
import re
import subprocess  # nosec B404 - fixed argv, no shell
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from depfix.gh.app import GitHubAppAuth, GitHubAppError
from depfix.gh.commands import Command, handled_marker, ignore_entries, pending_commands
from depfix.gh.lifecycle import (
    REQUESTED_REBASES,
    REQUESTED_RECREATES,
    OpenPr,
    PullRequests,
    declared_floor,
    stale_prs,
)
from depfix.repoconfig.edit import add_ignore

logger = logging.getLogger(__name__)

CONFIG_BRANCH = "depfix/config"


@dataclass
class MaintenanceResult:
    commands: list[str] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    config_change: str = ""

    def lines(self) -> list[str]:
        out = [f"command: {c}" for c in self.commands]
        out += [f"closed: {c}" for c in self.closed]
        if self.config_change:
            out.append(f"config: {self.config_change}")
        return out


# --- what the base branch has ------------------------------------------------------


def current_versions(root: Path, wanted: set[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """(ecosystem, package) -> version on the checked-out branch.

    The lockfile's resolved version when there is one, otherwise the
    declaration's floor. A package missing from the result is not declared.
    """
    from depfix.ecosystems.manifests import scan_python_dependencies, scan_ruby_dependencies
    from depfix.scanners.manifest import scan_manifests

    found: dict[tuple[str, str], str] = {}
    by_eco: dict[str, list[str]] = {}
    for eco, package in wanted:
        by_eco.setdefault(eco, []).append(package)
    if by_eco.get("npm"):
        for m in scan_manifests(root, by_eco["npm"]).matches:
            version = m.resolved_version or declared_floor(m.declared_range or "")
            found[("npm", m.package)] = _max_version(found.get(("npm", m.package)), version)
    scanners = {"pip": scan_python_dependencies, "bundler": scan_ruby_dependencies}
    for eco, scan in scanners.items():
        if not by_eco.get(eco):
            continue
        for d in scan(root, by_eco[eco]):
            version = d.resolved_version or declared_floor(d.declared_version or "")
            found[(eco, d.package)] = _max_version(found.get((eco, d.package)), version)
    # A package the scanners didn't find is only "no longer a dependency" if
    # no manifest mentions it at all; a declaration form a scanner doesn't
    # read (Pipfile, requirements/*.txt ...) counts as present, version unknown.
    missing = {key for key in wanted if key not in found}
    if missing:
        texts = _manifest_texts(root)
        for eco, package in missing:
            pattern = re.compile(rf"(?<![\w.-]){re.escape(package)}(?![\w-])", re.IGNORECASE)
            if any(pattern.search(t) for t in texts):
                found[(eco, package)] = ""
    return found


_MANIFEST_GLOBS = (
    "package.json",
    "requirements*.txt",
    "requirements*.in",
    "requirements/*.txt",
    "pyproject.toml",
    "Pipfile",
    "setup.py",
    "setup.cfg",
    "Gemfile",
    "gems.rb",
    "*.gemspec",
)
_SKIP = {"node_modules", ".git", "vendor", ".venv", "venv", "dist", "build"}


def _manifest_texts(root: Path) -> list[str]:
    texts = []
    for pattern in _MANIFEST_GLOBS:
        for path in root.rglob(pattern):
            if any(part in _SKIP for part in path.relative_to(root).parts[:-1]):
                continue
            try:
                texts.append(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
    return texts


def _max_version(a: str | None, b: str) -> str:
    from depfix.gh.lifecycle import version_at_least

    if not a:
        return b
    return a if version_at_least(a, b) else b


def _checkout_head(root: Path) -> str:
    try:
        return subprocess.run(  # nosec B603 B607 - fixed argv
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


# --- config writes ---------------------------------------------------------------


def write_config(
    prs: PullRequests, *, base: str, path: str, new_text: str, sha: str | None, message: str
) -> str:
    """Commit ``.depfix.yml`` to the base branch, or open a PR when it's protected."""
    resp = prs.put_file(path, new_text, branch=base, message=message, sha=sha)
    if resp.status_code < 400:
        return f"committed {path} to {base}"
    logger.info("direct commit of %s refused (%s); opening a PR", path, resp.status_code)
    prs.create_branch(CONFIG_BRANCH, prs.ref_sha(base))
    on_branch = prs.file_text(path, CONFIG_BRANCH)
    resp = prs.put_file(
        path,
        new_text,
        branch=CONFIG_BRANCH,
        message=message,
        sha=on_branch[1] if on_branch else None,
    )
    if resp.status_code >= 400:
        raise GitHubAppError(f"could not write {path}: {resp.status_code} {resp.text[:200]}")
    existing = [p for p in prs.list_open(base=base) if p.head_branch == CONFIG_BRANCH]
    if existing:
        return f"updated {existing[0].html_url}"
    pr = prs.open(
        head=CONFIG_BRANCH,
        base=base,
        title="depfix: update .depfix.yml",
        body=(
            f"{message}\n\nThe base branch is protected, so this change to `{path}` "
            "needs a merge. Until it is merged, scheduled runs may propose the ignored "
            "update again."
        ),
    )
    return f"opened {pr.html_url}"


# --- commands --------------------------------------------------------------------------


def _handle(
    prs: PullRequests,
    cmd: Command,
    pr: OpenPr,
    *,
    base: str,
    config_path: str,
    result: MaintenanceResult,
) -> None:
    marker = handled_marker(cmd.comment_id)
    if not cmd.trusted:
        prs.comment(
            pr.number,
            f"@{cmd.author} only people with write access to this repository can run "
            f"depfix commands.\n{marker}",
        )
        return
    prs.react(cmd.comment_id, "+1")
    if cmd.action in ("rebase", "recreate"):
        (REQUESTED_RECREATES if cmd.action == "recreate" else REQUESTED_REBASES).add(pr.number)
        verb = "recreate" if cmd.action == "recreate" else "rebase"
        prs.comment(pr.number, f"depfix will {verb} this PR on this run.\n{marker}")
        result.commands.append(f"#{pr.number} {verb}")
        return

    entries = ignore_entries(cmd, pr)
    if not entries:
        prs.comment(pr.number, f"There is nothing in this PR to ignore.\n{marker}")
        return
    current = prs.file_text(config_path, base)
    text, sha = (current[0], current[1]) if current else (None, None)
    for entry in entries:
        text = add_ignore(text, entry) or text
    what = ", ".join(
        e if isinstance(e, str) else f"{e['dependency']} {' '.join(e.get('versions') or ['(all)'])}"
        for e in entries
    )
    if current is None or text != current[0]:
        assert text is not None
        result.config_change = write_config(
            prs,
            base=base,
            path=config_path,
            new_text=text,
            sha=sha,
            message=f"depfix: ignore {what} (requested by @{cmd.author} in #{pr.number})",
        )
    prs.close_pr(
        pr.number,
        f"OK, depfix will ignore {what}: added to `{config_path}` "
        f"({result.config_change or 'already there'}).\n{marker}",
        delete_branch=pr.head_branch,
    )
    result.commands.append(f"#{pr.number} {cmd.action}")


# --- entry point --------------------------------------------------------------------------


def maintain_pull_requests(
    *,
    gh_auth: GitHubAppAuth,
    repo: str,
    root: Path | None,
    base_branch: str | None = None,
    config_path: str = ".depfix.yml",
    api_url: str = "https://api.github.com",
    client: httpx.Client | None = None,
) -> MaintenanceResult:
    owner, _, name = repo.partition("/")
    result = MaintenanceResult()
    installation = gh_auth.resolve_installation_for_repo(owner, name)
    base = base_branch or gh_auth.default_ref(owner, name)
    token = gh_auth.installation_token(
        installation.id,
        repositories=(name,),
        permissions={"contents": "write", "pull_requests": "write"},
    )
    with PullRequests(token.token, owner, name, api_url=api_url, client=client) as prs:
        open_prs = [pr for pr in prs.list_open(base=base) if pr.is_depfix]
        if not open_prs:
            return result

        handled: set[int] = set()
        for pr in open_prs:
            try:
                commands = pending_commands(pr.number, prs.comments(pr.number))
            except GitHubAppError as exc:
                logger.warning("could not read comments on #%d: %s", pr.number, exc)
                continue
            for cmd in commands:
                try:
                    _handle(prs, cmd, pr, base=base, config_path=config_path, result=result)
                except Exception as exc:
                    logger.exception("depfix command on #%d failed", pr.number)
                    prs.comment(
                        pr.number,
                        f"depfix could not run that command: {type(exc).__name__}: {exc}\n"
                        f"{handled_marker(cmd.comment_id)}",
                    )
                if cmd.action.startswith("ignore") and cmd.trusted:
                    handled.add(pr.number)
                    break

        remaining = [pr for pr in open_prs if pr.number not in handled]
        if root is None or not remaining:
            return result
        if _checkout_head(root) != gh_auth.ref_sha(owner, name, base):
            logger.info("checkout is not %s's tip; not judging PRs stale from it", base)
            return result
        wanted = {
            (pr.meta.ecosystem, m.package) for pr in remaining if pr.meta for m in pr.meta.members
        }
        current = current_versions(root, wanted)
        for verdict in stale_prs(remaining, current):
            try:
                prs.close_pr(
                    verdict.pr.number,
                    f"Closing: {verdict.reason} on `{base}`, so this update is no longer needed.",
                    delete_branch=verdict.pr.head_branch,
                )
                result.closed.append(f"#{verdict.pr.number} ({verdict.reason})")
            except GitHubAppError as exc:
                logger.warning("could not close #%d: %s", verdict.pr.number, exc)
    return result
