"""GitHub App webhook handling.

Every delivery is authenticated with the App's webhook secret
(``X-Hub-Signature-256``, HMAC-SHA256 over the raw body, compared in constant
time) before its JSON is even parsed, and recorded by delivery id so a
redelivery does nothing twice. Handling only ever writes bookkeeping and
queues jobs; all GitHub writes happen later, in a worker.

Events:

* ``installation`` / ``installation_repositories`` -- remember which repos the
  App may touch; queue a first run for newly added ones; forget removed ones.
* ``push`` to the default branch that touches a dependency manifest -- queue
  an update run (stale PRs close, new updates are planned).
* ``issue_comment`` with an ``@depfix`` command on a depfix PR -- queue a
  maintain run, first in line.
* ``pull_request`` closed on a depfix branch -- queue a maintain run so
  superseded and stale PRs are tidied.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from depfix.gh.branch import BRANCH_PREFIX
from depfix.gh.commands import parse_command
from depfix.hosted import store

logger = logging.getLogger(__name__)

_MANIFEST_RE = re.compile(
    r"(^|/)(package\.json|package-lock\.json|pnpm-lock\.yaml|yarn\.lock|"
    r"requirements[^/]*\.(txt|in)|pyproject\.toml|Pipfile(\.lock)?|poetry\.lock|uv\.lock|"
    r"Gemfile(\.lock)?|gems\.rb|[^/]+\.gemspec|go\.mod|\.depfix\.yml)$"
)


class SignatureError(ValueError):
    """The delivery is not signed with the App's webhook secret."""


def verify_signature(secret: str, body: bytes, header: str | None) -> None:
    if not secret:
        raise SignatureError("no webhook secret configured")
    if not header or not header.startswith("sha256="):
        raise SignatureError("missing X-Hub-Signature-256")
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, header.strip()):
        raise SignatureError("signature mismatch")


@dataclass
class Handled:
    """What a delivery caused, for the HTTP response and logs."""

    event: str
    action: str = ""
    queued: list[str] = field(default_factory=list)
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "event": self.event,
            "action": self.action,
            "queued": self.queued,
            "note": self.note,
        }


def _repo_names(items: list[dict] | None) -> list[str]:
    return [str(r["full_name"]) for r in items or [] if r.get("full_name")]


def handle_event(session: Session, event: str, payload: dict[str, Any]) -> Handled:
    action = str(payload.get("action") or "")
    out = Handled(event=event, action=action)
    installation = payload.get("installation") or {}
    inst_id = int(installation.get("id") or 0)

    if event == "ping":
        out.note = "pong"
        return out

    if event == "installation":
        account = installation.get("account") or {}
        if action in ("created", "new_permissions_accepted", "unsuspend"):
            store.upsert_installation(
                session,
                inst_id,
                login=str(account.get("login") or ""),
                account_type=str(account.get("type") or ""),
            )
            store.set_installation_state(session, inst_id, suspended=False)
            if action == "created":
                for repo in store.add_repos(
                    session, inst_id, _repo_names(payload.get("repositories"))
                ):
                    if store.enqueue(
                        session, installation_id=inst_id, repo=repo, trigger="installation"
                    ):
                        out.queued.append(repo)
        elif action == "deleted":
            store.set_installation_state(session, inst_id, removed=True)
            out.note = "installation removed"
        elif action == "suspend":
            store.set_installation_state(session, inst_id, suspended=True)
            out.note = "installation suspended"
        return out

    if event == "installation_repositories":
        store.upsert_installation(session, inst_id)
        for repo in store.add_repos(
            session, inst_id, _repo_names(payload.get("repositories_added"))
        ):
            if store.enqueue(session, installation_id=inst_id, repo=repo, trigger="installation"):
                out.queued.append(repo)
        store.remove_repos(session, _repo_names(payload.get("repositories_removed")))
        return out

    repository = payload.get("repository") or {}
    repo = str(repository.get("full_name") or "")
    if not repo or not inst_id:
        out.note = "no repository or installation in payload"
        return out
    # A repository the service hasn't seen yet (installed before the service
    # started, or a missed delivery) is registered on its first event.
    if store.installation_active(session, inst_id) or not store.installation_known(
        session, inst_id
    ):
        store.upsert_installation(session, inst_id)
        store.add_repos(session, inst_id, [repo])

    if event == "push":
        default_ref = f"refs/heads/{repository.get('default_branch') or ''}"
        if payload.get("ref") != default_ref:
            out.note = "not the default branch"
            return out
        touched = {
            path
            for commit in payload.get("commits") or []
            for key in ("added", "modified", "removed")
            for path in commit.get(key) or []
        }
        if not any(_MANIFEST_RE.search(path) for path in touched):
            out.note = "no dependency manifest changed"
            return out
        if store.enqueue(session, installation_id=inst_id, repo=repo, trigger="push"):
            out.queued.append(repo)
        return out

    if event == "issue_comment":
        issue = payload.get("issue") or {}
        body = str((payload.get("comment") or {}).get("body") or "")
        if action != "created" or not issue.get("pull_request") or parse_command(body) is None:
            out.note = "not a depfix command on a pull request"
            return out
        if store.enqueue(
            session,
            installation_id=inst_id,
            repo=repo,
            kind=store.MAINTAIN,
            trigger="issue_comment",
            payload={"pr": issue.get("number")},
        ):
            out.queued.append(repo)
        return out

    if event == "pull_request":
        pr = payload.get("pull_request") or {}
        head = str((pr.get("head") or {}).get("ref") or "")
        if action != "closed" or not head.startswith(BRANCH_PREFIX):
            out.note = "not a closed depfix pull request"
            return out
        if store.enqueue(
            session, installation_id=inst_id, repo=repo, kind=store.MAINTAIN, trigger="push"
        ):
            out.queued.append(repo)
        return out

    out.note = "event not used"
    return out


def handle_delivery(
    session: Session,
    *,
    secret: str,
    headers: dict[str, str],
    body: bytes,
) -> Handled:
    """Authenticate, dedupe and handle one delivery. Raises SignatureError."""
    lower = {k.lower(): v for k, v in headers.items()}
    verify_signature(secret, body, lower.get("x-hub-signature-256"))
    event = lower.get("x-github-event", "")
    delivery = lower.get("x-github-delivery", "")
    if not store.first_delivery(session, delivery, event):
        return Handled(event=event, note="duplicate delivery")
    payload = json.loads(body.decode("utf-8") or "{}")
    if not isinstance(payload, dict):
        raise ValueError("payload is not a JSON object")
    handled = handle_event(session, event, payload)
    logger.info("webhook %s %s %s", event, handled.action, handled.as_dict())
    return handled
