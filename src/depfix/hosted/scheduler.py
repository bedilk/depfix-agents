"""``depfix scheduler``: decide which repositories need a run.

Each tick does two things:

1. **Shared registry polling.** Every SDK any installed repository uses is
   looked up once, for all tenants together. When a package's latest version
   moves, only the repositories that use it get a job (trigger ``feed``).
2. **Sweep.** A repository that hasn't run for ``HOSTED_SWEEP_HOURS`` gets a
   job (trigger ``schedule``), so comment commands, stale PRs and anything
   the feed missed are picked up. The repository's own ``.depfix.yml``
   ``schedule`` still decides whether that run proposes new updates.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import timedelta
from urllib.parse import quote

import httpx

from depfix.config import Settings
from depfix.hosted import store
from depfix.storage import session_scope

logger = logging.getLogger(__name__)


def latest_version(http: httpx.Client, settings: Settings, ecosystem: str, package: str) -> str:
    """The registry's current latest version, or "" when unknown."""
    try:
        if ecosystem == "npm":
            url = f"{settings.npm_registry_url.rstrip('/')}/-/package/{quote(package, safe='@')}/dist-tags"
            resp = http.get(url)
            return str(resp.json().get("latest") or "") if resp.status_code == 200 else ""
        if ecosystem in ("pypi", "pip"):
            url = f"{settings.pypi_registry_url.rstrip('/')}/pypi/{quote(package, safe='')}/json"
            resp = http.get(url)
            return str(resp.json()["info"]["version"]) if resp.status_code == 200 else ""
        if ecosystem in ("rubygems", "gem"):
            url = (
                f"{settings.rubygems_registry_url.rstrip('/')}/api/v1/versions/"
                f"{quote(package, safe='')}/latest.json"
            )
            resp = http.get(url)
            return str(resp.json().get("version") or "") if resp.status_code == 200 else ""
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        logger.debug("latest version lookup failed for %s:%s", ecosystem, package, exc_info=True)
    return ""


@dataclass
class TickResult:
    packages_checked: int = 0
    packages_moved: list[str] = field(default_factory=list)
    queued: list[str] = field(default_factory=list)


def tick(settings: Settings, *, http: httpx.Client | None = None) -> TickResult:
    result = TickResult()
    with session_scope() as session:
        watched = store.watched_packages(session)
    owned = http is None
    client = http or httpx.Client(timeout=settings.http_timeout, follow_redirects=True)
    moved: dict[tuple[str, str], str] = {}
    try:
        for ecosystem, package in watched:
            version = latest_version(client, settings, ecosystem, package)
            result.packages_checked += 1
            with session_scope() as session:
                if store.note_version(session, ecosystem, package, version):
                    moved[(ecosystem, package)] = version
    finally:
        if owned:
            client.close()

    with session_scope() as session:
        for key, version in moved.items():
            result.packages_moved.append(f"{key[0]}:{key[1]}@{version}")
            for repo in store.watched_packages(session).get(key, []):
                if store.enqueue(
                    session,
                    installation_id=repo.installation_id,
                    repo=repo.full_name,
                    trigger="feed",
                    payload={"package": key[1], "version": version},
                ):
                    result.queued.append(repo.full_name)
        for repo in store.repos_due(
            session, older_than=timedelta(hours=settings.hosted_sweep_hours)
        ):
            if store.enqueue(
                session,
                installation_id=repo.installation_id,
                repo=repo.full_name,
                trigger="schedule",
            ):
                result.queued.append(repo.full_name)
    result.queued = sorted(set(result.queued))
    logger.info(
        "scheduler: %d packages checked, %d moved, %d repos queued",
        result.packages_checked,
        len(result.packages_moved),
        len(result.queued),
    )
    return result


def run_forever(settings: Settings, *, interval_seconds: float) -> None:
    while True:
        started = time.monotonic()
        try:
            tick(settings)
        except Exception:
            logger.exception("scheduler tick failed")
        time.sleep(max(1.0, interval_seconds - (time.monotonic() - started)))
