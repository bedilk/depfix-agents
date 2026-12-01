"""Bookkeeping for the hosted GitHub App: installations, repositories, the job
queue and spend.

The queue lives in the same Postgres database as everything else rather than
in Redis: jobs are few (one per repository per trigger), must survive
restarts, and need the same transaction as the installation and spend checks.
Workers claim with ``SELECT ... FOR UPDATE SKIP LOCKED`` on Postgres; SQLite
(tests and single-process use) claims with a guarded ``UPDATE``.
"""

from __future__ import annotations

import socket
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from depfix.storage.schema import (
    AppInstallationRow,
    AppRepoRow,
    JobRow,
    JobStatus,
    PackageWatchRow,
    WebhookDeliveryRow,
)

#: Kinds of job. Every job runs depfix for one repository; ``maintain`` only
#: handles comment commands and stale PRs, ``update`` also plans new updates.
UPDATE = "update"
MAINTAIN = "maintain"

#: Lower runs first.
PRIORITY = {"issue_comment": 0, "installation": 1, "push": 2, "feed": 3, "schedule": 4}


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    # SQLite hands timestamps back without a timezone.
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


# --- deliveries ---------------------------------------------------------------------


def first_delivery(session: Session, delivery_id: str, event: str) -> bool:
    """Record a webhook delivery; False if it was already handled."""
    if not delivery_id:
        return True
    if session.get(WebhookDeliveryRow, delivery_id) is not None:
        return False
    session.add(WebhookDeliveryRow(id=delivery_id[:64], event=event[:64]))
    session.flush()
    return True


# --- installations and repositories --------------------------------------------------


def upsert_installation(
    session: Session, installation_id: int, *, login: str = "", account_type: str = ""
) -> AppInstallationRow:
    row = session.get(AppInstallationRow, installation_id)
    if row is None:
        row = AppInstallationRow(id=installation_id)
        session.add(row)
    if login:
        row.account_login = login
    if account_type:
        row.account_type = account_type
    row.removed = False
    session.flush()
    return row


def set_installation_state(
    session: Session,
    installation_id: int,
    *,
    removed: bool | None = None,
    suspended: bool | None = None,
) -> None:
    row = session.get(AppInstallationRow, installation_id) or upsert_installation(
        session, installation_id
    )
    if removed is not None:
        row.removed = removed
    if suspended is not None:
        row.suspended = suspended
    if removed:
        for repo in session.scalars(
            select(AppRepoRow).where(AppRepoRow.installation_id == installation_id)
        ):
            session.delete(repo)
        cancel_jobs(session, installation_id=installation_id)
    session.flush()


def add_repos(session: Session, installation_id: int, full_names: Iterable[str]) -> list[str]:
    """Register repositories; returns the ones that are new."""
    added = []
    for name in full_names:
        row = session.scalar(select(AppRepoRow).where(AppRepoRow.full_name == name))
        if row is None:
            session.add(AppRepoRow(installation_id=installation_id, full_name=name))
            added.append(name)
        elif row.installation_id != installation_id:
            row.installation_id = installation_id
    session.flush()
    return added


def remove_repos(session: Session, full_names: Iterable[str]) -> None:
    names = list(full_names)
    for row in session.scalars(select(AppRepoRow).where(AppRepoRow.full_name.in_(names))):
        session.delete(row)
    for name in names:
        cancel_jobs(session, repo=name)
    session.flush()


def installation_known(session: Session, installation_id: int) -> bool:
    return session.get(AppInstallationRow, installation_id) is not None


def installation_active(session: Session, installation_id: int) -> bool:
    row = session.get(AppInstallationRow, installation_id)
    return row is not None and not row.removed and not row.suspended


def record_repo_run(
    session: Session, full_name: str, *, providers: list[str], packages: list[str]
) -> None:
    row = session.scalar(select(AppRepoRow).where(AppRepoRow.full_name == full_name))
    if row is None:
        return
    row.providers = ",".join(sorted(set(providers)))
    row.packages = ",".join(sorted(set(packages)))
    row.last_run_at = _now()
    session.flush()


# --- jobs ------------------------------------------------------------------------------


def enqueue(
    session: Session,
    *,
    installation_id: int,
    repo: str,
    kind: str = UPDATE,
    trigger: str = "schedule",
    payload: dict | None = None,
    delay_seconds: float = 0.0,
) -> JobRow | None:
    """Queue a job, or fold it into an equivalent one already waiting.

    At most one queued job exists per (repository, kind). A new trigger for a
    repository that is already queued only raises that job's priority; an
    ``update`` also absorbs a waiting ``maintain``, since an update run does
    both.
    """
    if not installation_active(session, installation_id):
        return None
    key = f"{repo}:{kind}"
    priority = PRIORITY.get(trigger, 5)
    waiting = list(
        session.scalars(
            select(JobRow).where(JobRow.repo_full_name == repo, JobRow.status == JobStatus.QUEUED)
        )
    )
    for job in waiting:
        if job.kind == kind or job.kind == UPDATE:
            if priority < job.priority:
                job.priority, job.trigger = priority, trigger
            session.flush()
            return job
        if kind == UPDATE and job.kind == MAINTAIN:
            job.status = JobStatus.SKIPPED
            job.last_error = "folded into an update job"
    job = JobRow(
        kind=kind,
        installation_id=installation_id,
        repo_full_name=repo,
        trigger=trigger,
        payload=payload or {},
        dedupe_key=key,
        priority=priority,
        run_after=_now() + timedelta(seconds=delay_seconds),
    )
    session.add(job)
    session.flush()
    return job


def claim(session: Session, worker_id: str | None = None) -> JobRow | None:
    """Take the next runnable job, or None. Commit promptly after calling."""
    worker_id = worker_id or f"{socket.gethostname()}"[:64]
    now = _now()
    # One running job per repository: a repo's PR branches are written by one
    # run at a time.
    busy = select(JobRow.repo_full_name).where(JobRow.status == JobStatus.RUNNING)
    stmt = (
        select(JobRow)
        .where(
            JobRow.status == JobStatus.QUEUED,
            JobRow.run_after <= now,
            JobRow.repo_full_name.not_in(busy),
        )
        .order_by(JobRow.priority, JobRow.run_after, JobRow.id)
        .limit(1)
    )
    if session.get_bind().dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    job = session.scalar(stmt)
    if job is None:
        return None
    claimed = session.execute(
        update(JobRow)
        .where(JobRow.id == job.id, JobRow.status == JobStatus.QUEUED)
        .values(
            status=JobStatus.RUNNING,
            started_at=now,
            worker_id=worker_id,
            attempts=JobRow.attempts + 1,
        )
    )
    if claimed.rowcount != 1:  # type: ignore[attr-defined]
        return None
    session.refresh(job)
    return job


def finish(session: Session, job: JobRow, *, cost_usd: float = 0.0, prs_opened: int = 0) -> None:
    job.status = JobStatus.DONE
    job.cost_usd += cost_usd
    job.prs_opened += prs_opened
    job.finished_at = _now()
    job.last_error = ""
    session.flush()


def skip(session: Session, job: JobRow, reason: str) -> None:
    job.status = JobStatus.SKIPPED
    job.finished_at = _now()
    job.last_error = reason[:2000]
    session.flush()


def fail(session: Session, job: JobRow, error: str, *, cost_usd: float = 0.0) -> None:
    """Retry with exponential backoff until max_attempts, then give up."""
    job.cost_usd += cost_usd
    job.last_error = error[:2000]
    if job.attempts < job.max_attempts:
        job.status = JobStatus.QUEUED
        job.run_after = _now() + timedelta(minutes=5 * 3 ** (job.attempts - 1))
    else:
        job.status = JobStatus.FAILED
        job.finished_at = _now()
    session.flush()


def requeue_stale(session: Session, *, older_than: timedelta) -> int:
    """Return jobs whose worker died mid-run to the queue."""
    cutoff = _now() - older_than
    stale = list(
        session.scalars(
            select(JobRow).where(JobRow.status == JobStatus.RUNNING, JobRow.started_at < cutoff)
        )
    )
    for job in stale:
        fail(session, job, "worker stopped without finishing the job")
    return len(stale)


def cancel_jobs(
    session: Session, *, installation_id: int | None = None, repo: str | None = None
) -> None:
    stmt = update(JobRow).where(JobRow.status == JobStatus.QUEUED)
    if installation_id is not None:
        stmt = stmt.where(JobRow.installation_id == installation_id)
    if repo is not None:
        stmt = stmt.where(JobRow.repo_full_name == repo)
    session.execute(stmt.values(status=JobStatus.SKIPPED, last_error="cancelled: access removed"))


# --- spend -------------------------------------------------------------------------------


def month_spend(session: Session, installation_id: int, *, now: datetime | None = None) -> float:
    now = now or _now()
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    total = session.scalar(
        select(func.coalesce(func.sum(JobRow.cost_usd), 0.0)).where(
            JobRow.installation_id == installation_id, JobRow.created_at >= start
        )
    )
    return float(total or 0.0)


def remaining_budget(session: Session, installation_id: int, default_budget: float) -> float:
    row = session.get(AppInstallationRow, installation_id)
    budget = default_budget
    if row is not None and row.monthly_budget_usd is not None:
        budget = row.monthly_budget_usd
    return max(0.0, budget - month_spend(session, installation_id))


# --- package watch -------------------------------------------------------------------------


def watched_packages(session: Session) -> dict[tuple[str, str], list[AppRepoRow]]:
    """(ecosystem, package) -> repositories whose last run used it."""
    out: dict[tuple[str, str], list[AppRepoRow]] = {}
    for repo in session.scalars(select(AppRepoRow)):
        for item in filter(None, repo.packages.split(",")):
            eco, _, name = item.partition(":")
            out.setdefault((eco, name), []).append(repo)
    return out


def note_version(session: Session, ecosystem: str, package: str, version: str) -> bool:
    """Store the latest version seen; True when it changed (not on first sight)."""
    row = session.scalar(
        select(PackageWatchRow).where(
            PackageWatchRow.ecosystem == ecosystem, PackageWatchRow.package == package
        )
    )
    first = row is None
    if row is None:
        row = PackageWatchRow(ecosystem=ecosystem, package=package)
        session.add(row)
    changed = not first and bool(version) and row.latest_version != version
    if version:
        row.latest_version = version
    row.checked_at = _now()
    session.flush()
    return changed


def repos_due(session: Session, *, older_than: timedelta) -> list[AppRepoRow]:
    cutoff = _now() - older_than
    return [
        repo
        for repo in session.scalars(select(AppRepoRow))
        if repo.last_run_at is None or _aware(repo.last_run_at) < cutoff  # type: ignore[operator]
    ]
