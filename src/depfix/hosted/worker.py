"""``depfix worker``: run queued repository jobs.

One job is one ``depfix ci`` run for one repository, the same code path the
GitHub Action uses. The worker keeps the App's private key to itself and hands
each run only what it needs:

* an installation token scoped to that single repository (contents and pull
  requests, nothing else), used for cloning, branches, PRs and, through the
  depfix LLM service, for model calls;
* a throwaway job directory as ``HOME``, with its own SQLite database, plans
  and clones, deleted afterwards;
* the remaining monthly model budget of the installation, as ``--max-cost``.

Repository code is never executed by the worker or by ``depfix ci`` itself:
installs and test runs go through :mod:`depfix.verify.sandbox`, which, with
``SANDBOX_CONTAINER_IMAGE`` set, runs each command in its own locked-down
container -- network only for dependency installs, none for tests.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess  # nosec B404 - fixed argv, no shell
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from depfix.config import Settings
from depfix.gh.app import GitHubAppAuth
from depfix.hosted import store
from depfix.storage import session_scope
from depfix.storage.schema import JobRow

logger = logging.getLogger(__name__)

#: Environment passed into a job's ``depfix ci`` from the worker's own.
_PASSTHROUGH = (
    "PATH",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "LANG",
    "LC_ALL",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "SANDBOX_CONTAINER_IMAGE",
    "SANDBOX_CONTAINER_RUNTIME",
    "NPM_CONFIG_REGISTRY",
    "PIP_INDEX_URL",
)


@dataclass
class JobResult:
    ok: bool
    cost_usd: float = 0.0
    prs_opened: int = 0
    error: str = ""
    providers: tuple[str, ...] = ()
    packages: tuple[str, ...] = ()


def read_summary(path: Path) -> tuple[float, int]:
    """Total cost and PRs opened from a run's ``DEPFIX_RUN_SUMMARY`` lines."""
    cost, prs = 0.0, 0
    if not path.is_file():
        return cost, prs
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        cost += float(record.get("cost_usd") or 0.0)
        if record.get("command") == "apply":
            prs += int(record.get("prs_opened") or 0)
    return cost, prs


def detect(root: Path, providers_file: str) -> tuple[list[str], list[str]]:
    """Provider ids and ``ecosystem:package`` SDKs a checkout declares.

    Reads manifests only; nothing in the checkout runs.
    """
    from depfix.providers.loader import detect_providers_from_manifests, load_providers_file

    providers = detect_providers_from_manifests(root, load_providers_file(providers_file))
    packages = [f"{sdk.ecosystem}:{sdk.name}" for p in providers for sdk in p.sdk_packages]
    return [p.id for p in providers], packages


def job_env(
    settings: Settings, *, token: str, repo: str, trigger: str, home: Path
) -> dict[str, str]:
    env = {k: os.environ[k] for k in _PASSTHROUGH if k in os.environ}
    env.update(
        {
            "HOME": str(home),
            "TMPDIR": str(home / "tmp"),
            "GITHUB_TOKEN": token,
            "GITHUB_REPOSITORY": repo,
            # `schedule` makes `depfix ci` honour the repo's .depfix.yml schedule.
            "GITHUB_EVENT_NAME": "schedule" if trigger in ("schedule", "feed") else trigger,
            "DATABASE_URL": f"sqlite:///{home / 'depfix.db'}",
            "DEPFIX_RUN_SUMMARY": str(home / "summary.jsonl"),
            "PLAN_DIR": str(home / "plans"),
            "CLONE_DIR": str(home / "clones"),
            "DEPFIX_SANDBOX_MOUNT": str(home),
            "PIPELINE_REQUIRE_CONFIG_FILE": "false",
            # A repository's app server is not booted on shared infrastructure.
            "SMOKE_ALWAYS_RUN": "false",
            "GITHUB_API_URL": settings.github_api_url,
            "PYTHONUNBUFFERED": "1",
        }
    )
    if settings.hosted_llm_service_url:
        env.update(
            {
                "DEPFIX_LLM_PROXY_URL": settings.hosted_llm_service_url,
                "LLM_PROVIDER": "bedrock",
                "BEDROCK_MODEL": settings.bedrock_model,
                "BEDROCK_LIGHT_MODEL": settings.bedrock_light_model or settings.bedrock_model,
            }
        )
    return env


class Worker:
    def __init__(
        self,
        settings: Settings,
        gh_auth: GitHubAppAuth,
        *,
        command: list[str] | None = None,
    ) -> None:
        self._settings = settings
        self._gh = gh_auth
        self._command = command or [sys.executable, "-m", "depfix.cli"]

    # -- one job ------------------------------------------------------------------

    def run_once(self) -> bool:
        """Claim and run one job. False when the queue had nothing runnable."""
        with session_scope() as session:
            store.requeue_stale(
                session,
                older_than=timedelta(seconds=self._settings.hosted_job_timeout_seconds * 2),
            )
            job = store.claim(session)
            if job is None:
                return False
            job_id, repo, inst, kind, trigger = (
                job.id,
                job.repo_full_name,
                job.installation_id,
                job.kind,
                job.trigger,
            )
            active = store.installation_active(session, inst)
            budget = store.remaining_budget(session, inst, self._settings.hosted_monthly_budget_usd)
            if not active:
                store.skip(session, job, "installation removed or suspended")
                return True

        if kind == store.UPDATE and budget <= 0:
            logger.info("%s: monthly budget used up; handling commands and stale PRs only", repo)
            kind = store.MAINTAIN

        result = self.execute(
            repo=repo, installation_id=inst, kind=kind, trigger=trigger, budget=budget
        )
        with session_scope() as session:
            row = session.get(JobRow, job_id)
            assert row is not None
            if result.ok:
                store.finish(session, row, cost_usd=result.cost_usd, prs_opened=result.prs_opened)
            else:
                store.fail(session, row, result.error, cost_usd=result.cost_usd)
            if result.providers or result.ok:
                store.record_repo_run(
                    session, repo, providers=list(result.providers), packages=list(result.packages)
                )
        return True

    def execute(
        self, *, repo: str, installation_id: int, kind: str, trigger: str, budget: float
    ) -> JobResult:
        owner, _, name = repo.partition("/")
        base = Path(self._settings.hosted_work_dir or tempfile.gettempdir())
        base.mkdir(parents=True, exist_ok=True)
        home = Path(tempfile.mkdtemp(prefix="depfix-job-", dir=base))
        (home / "tmp").mkdir()
        try:
            token = self._gh.installation_token(
                installation_id,
                repositories=(name,),
                permissions={"contents": "write", "pull_requests": "write"},
            ).token
            checkout = home / "repo"
            error = self.clone(owner, name, token=token, dest=checkout, home=home)
            if error:
                return JobResult(False, error=error)
            providers, packages = detect(checkout, self._settings.providers_file)

            argv = [*self._command, "ci", "--repo", repo, "--path", str(checkout)]
            if kind == store.MAINTAIN:
                argv.append("--maintain-only")
            else:
                argv += ["--max-cost", f"{budget:.4f}"]
            try:
                proc = subprocess.run(  # nosec B603 - fixed argv
                    argv,
                    cwd=str(home),
                    env=job_env(self._settings, token=token, repo=repo, trigger=trigger, home=home),
                    capture_output=True,
                    text=True,
                    timeout=self._settings.hosted_job_timeout_seconds,
                )
            except subprocess.TimeoutExpired:
                cost, prs = read_summary(home / "summary.jsonl")
                return JobResult(
                    False, cost, prs, "job timed out", tuple(providers), tuple(packages)
                )
            cost, prs = read_summary(home / "summary.jsonl")
            output = (proc.stdout + proc.stderr).replace(token, "***")
            logger.info("%s: depfix ci exited %d\n%s", repo, proc.returncode, output[-4000:])
            if proc.returncode not in (0, 1):
                # 1 = some provider or stage failed but the run completed.
                return JobResult(
                    False, cost, prs, output[-1500:], tuple(providers), tuple(packages)
                )
            return JobResult(True, cost, prs, "", tuple(providers), tuple(packages))
        except Exception as exc:
            logger.exception("job for %s failed", repo)
            return JobResult(False, error=f"{type(exc).__name__}: {exc}")
        finally:
            shutil.rmtree(home, ignore_errors=True)

    def clone(self, owner: str, name: str, *, token: str, dest: Path, home: Path) -> str:
        """Shallow-clone the repository; returns an error message or ""."""
        proc = subprocess.run(  # nosec B603 B607 - fixed argv
            [
                "git",
                "clone",
                "--depth=1",
                "--quiet",
                f"https://x-access-token:{token}@github.com/{owner}/{name}.git",
                str(dest),
            ],
            capture_output=True,
            text=True,
            timeout=self._settings.clone_timeout,
            env={
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(home),
                "GIT_TERMINAL_PROMPT": "0",
            },
        )
        return "" if proc.returncode == 0 else proc.stderr.replace(token, "***")[-1000:]

    # -- loop ------------------------------------------------------------------------

    def run_forever(self, *, poll_seconds: float = 5.0) -> None:
        while True:
            try:
                worked = self.run_once()
            except Exception:
                logger.exception("worker iteration failed")
                worked = False
            if not worked:
                time.sleep(poll_seconds)
