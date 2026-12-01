"""``@depfix`` comment commands on depfix pull requests.

Supported, mirroring Dependabot:

* ``@depfix rebase`` -- rebase the PR onto its base branch on this run.
* ``@depfix recreate`` -- rebuild the PR from scratch, overwriting edits.
* ``@depfix ignore this version`` -- never propose this version again.
* ``@depfix ignore this major version`` -- skip this major line.
* ``@depfix ignore this dependency`` -- never update this dependency.
* ``@depfix ignore this provider`` -- stop all updates for this provider.

Ignore decisions are written to ``.depfix.yml`` (see
:mod:`depfix.repoconfig.edit`). Only people with write access to the
repository (owner, member, collaborator) can run commands. Each handled
comment gets a reply carrying a hidden marker, so a scheduled run never
handles it twice.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from depfix.gh.lifecycle import OpenPr

logger = logging.getLogger(__name__)

_COMMAND_RE = re.compile(
    r"^\s*@depfix\s+(?P<cmd>rebase|recreate|ignore this (?:major version|version|dependency|provider))\b",
    re.IGNORECASE | re.MULTILINE,
)
_HANDLED_RE = re.compile(r"<!-- depfix:handled (\d+) -->")
TRUSTED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


@dataclass(frozen=True)
class Command:
    pr_number: int
    comment_id: int
    author: str
    trusted: bool
    action: str  # rebase | recreate | ignore-version | ignore-major | ignore-dependency | ignore-provider


_ACTIONS = {
    "rebase": "rebase",
    "recreate": "recreate",
    "ignore this version": "ignore-version",
    "ignore this major version": "ignore-major",
    "ignore this dependency": "ignore-dependency",
    "ignore this provider": "ignore-provider",
}


def parse_command(body: str) -> str | None:
    match = _COMMAND_RE.search(body or "")
    return _ACTIONS[" ".join(match.group("cmd").lower().split())] if match else None


def pending_commands(pr_number: int, comments: list[dict[str, Any]]) -> list[Command]:
    """Commands in ``comments`` (oldest first) that have no handled-marker reply."""
    handled = {int(m.group(1)) for c in comments for m in _HANDLED_RE.finditer(c.get("body") or "")}
    out = []
    for c in comments:
        action = parse_command(c.get("body") or "")
        if action is None or int(c["id"]) in handled:
            continue
        out.append(
            Command(
                pr_number=pr_number,
                comment_id=int(c["id"]),
                author=str((c.get("user") or {}).get("login") or ""),
                trusted=str(c.get("author_association") or "") in TRUSTED,
                action=action,
            )
        )
    return out


def handled_marker(comment_id: int) -> str:
    return f"<!-- depfix:handled {comment_id} -->"


def ignore_entries(command: Command, pr: OpenPr) -> list[str | dict[str, Any]]:
    """The ``.depfix.yml`` ``ignore`` entries an ignore command adds."""
    meta = pr.meta
    if meta is None:
        return []
    out: list[str | dict[str, Any]] = []
    for member in meta.members:
        if command.action == "ignore-version":
            out.append({"dependency": member.package, "versions": [member.to_version]})
        elif command.action == "ignore-major":
            major = member.to_version.split(".", 1)[0]
            out.append({"dependency": member.package, "versions": [f"{major}.*"]})
        elif command.action == "ignore-dependency":
            out.append({"dependency": member.package})
        elif command.action == "ignore-provider" and member.provider_id:
            out.append(member.provider_id)
    return list({repr(e): e for e in out}.values())
