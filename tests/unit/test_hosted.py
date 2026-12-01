"""Hosted GitHub App: webhooks, job queue, budgets, worker, scheduler, sandbox."""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from depfix.config import Settings
from depfix.hosted import scheduler, store
from depfix.hosted.webhooks import SignatureError, handle_delivery, verify_signature
from depfix.hosted.worker import JobResult, Worker, job_env, read_summary
from depfix.storage import session_scope
from depfix.storage.schema import AppRepoRow, JobRow, JobStatus
from depfix.verify.sandbox import container_argv, needs_network

SECRET = "s3cret"


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from depfix.storage import db as db_module
    from depfix.storage.schema import Base

    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_module, "_engine", engine)
    monkeypatch.setattr(
        db_module, "_session_factory", sessionmaker(bind=engine, expire_on_commit=False)
    )


def _deliver(event: str, payload: dict, *, delivery: str = "", secret: str = SECRET):
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    with session_scope() as session:
        return handle_delivery(
            session,
            secret=SECRET,
            headers={
                "X-GitHub-Event": event,
                "X-GitHub-Delivery": delivery or f"d-{event}-{len(body)}-{id(payload)}",
                "X-Hub-Signature-256": sig,
            },
            body=body,
        )


def _install(inst: int = 7, repos: tuple[str, ...] = ("acme/app",)) -> None:
    _deliver(
        "installation",
        {
            "action": "created",
            "installation": {"id": inst, "account": {"login": "acme", "type": "Organization"}},
            "repositories": [{"full_name": r} for r in repos],
        },
    )


def _jobs() -> list[tuple[str, str, str, str]]:
    with session_scope() as session:
        return [
            (j.repo_full_name, j.kind, j.trigger, j.status)
            for j in session.query(JobRow).order_by(JobRow.id)
        ]


# --- signature ------------------------------------------------------------------------


def test_signature_is_required_and_checked() -> None:
    body = b"{}"
    good = "sha256=" + hmac.new(b"k", body, hashlib.sha256).hexdigest()
    verify_signature("k", body, good)
    for secret, header in [("k", None), ("k", "sha1=abc"), ("k", good[:-1] + "0"), ("", good)]:
        with pytest.raises(SignatureError):
            verify_signature(secret, body, header)


def test_forged_delivery_changes_nothing(db: None) -> None:
    with pytest.raises(SignatureError), session_scope() as session:
        handle_delivery(
            session,
            secret=SECRET,
            headers={"X-GitHub-Event": "installation", "X-Hub-Signature-256": "sha256=00"},
            body=b'{"action": "created", "installation": {"id": 1}}',
        )
    assert _jobs() == []


# --- events --------------------------------------------------------------------------------


def test_installation_queues_a_first_run_per_repo(db: None) -> None:
    _install(repos=("acme/app", "acme/api"))
    assert _jobs() == [
        ("acme/app", "update", "installation", "queued"),
        ("acme/api", "update", "installation", "queued"),
    ]


def test_redelivery_is_ignored(db: None) -> None:
    payload = {
        "action": "created",
        "installation": {"id": 7, "account": {"login": "acme"}},
        "repositories": [{"full_name": "acme/app"}],
    }
    _deliver("installation", payload, delivery="same")
    assert _deliver("installation", payload, delivery="same").note == "duplicate delivery"
    assert len(_jobs()) == 1


def test_push_queues_only_for_manifest_changes_on_default_branch(db: None) -> None:
    _install()
    with session_scope() as session:
        session.query(JobRow).delete()
    base = {
        "installation": {"id": 7},
        "repository": {"full_name": "acme/app", "default_branch": "main"},
    }
    assert (
        _deliver(
            "push", {**base, "ref": "refs/heads/main", "commits": [{"modified": ["src/a.js"]}]}
        ).queued
        == []
    )
    assert (
        _deliver(
            "push", {**base, "ref": "refs/heads/dev", "commits": [{"modified": ["package.json"]}]}
        ).queued
        == []
    )
    assert _deliver(
        "push",
        {**base, "ref": "refs/heads/main", "commits": [{"modified": ["api/requirements.txt"]}]},
    ).queued == ["acme/app"]


def test_comment_command_jumps_the_queue_and_folds(db: None) -> None:
    _install()
    comment = {
        "action": "created",
        "installation": {"id": 7},
        "repository": {"full_name": "acme/app"},
        "issue": {"number": 3, "pull_request": {"url": "u"}},
        "comment": {"body": "@depfix rebase"},
    }
    _deliver("issue_comment", comment)
    # An update job was already queued by the installation; the command
    # folds into it and raises its priority instead of adding a second job.
    assert _jobs() == [("acme/app", "update", "issue_comment", "queued")]
    assert _deliver("issue_comment", {**comment, "comment": {"body": "nice"}}).queued == []


def test_uninstall_forgets_repos_and_cancels_jobs(db: None) -> None:
    _install()
    _deliver("installation", {"action": "deleted", "installation": {"id": 7}})
    with session_scope() as session:
        assert session.query(AppRepoRow).count() == 0
    assert _jobs()[0][3] == "skipped"


def test_repositories_removed(db: None) -> None:
    _install(repos=("acme/app", "acme/api"))
    _deliver(
        "installation_repositories",
        {
            "action": "removed",
            "installation": {"id": 7},
            "repositories_removed": [{"full_name": "acme/api"}],
        },
    )
    with session_scope() as session:
        assert [r.full_name for r in session.query(AppRepoRow)] == ["acme/app"]


# --- queue ----------------------------------------------------------------------------------


def test_claim_order_one_running_job_per_repo_and_backoff(db: None) -> None:
    _install(repos=("acme/a", "acme/b"))
    with session_scope() as session:
        store.enqueue(
            session, installation_id=7, repo="acme/b", kind="maintain", trigger="issue_comment"
        )
    with session_scope() as session:
        first = store.claim(session, "w1")
        assert first is not None and first.repo_full_name == "acme/b"  # priority 0 via fold
        second = store.claim(session, "w2")
        assert second is not None and second.repo_full_name == "acme/a"
        assert store.claim(session, "w3") is None
        store.fail(session, second, "boom")
        assert second.status == JobStatus.QUEUED
        assert second.run_after > datetime.now(UTC) + timedelta(minutes=4)


def test_budget(db: None) -> None:
    _install()
    with session_scope() as session:
        job = store.claim(session)
        assert job is not None
        store.finish(session, job, cost_usd=3.5)
        assert store.remaining_budget(session, 7, 5.0) == pytest.approx(1.5)
        inst = session.get(store.AppInstallationRow, 7)
        inst.monthly_budget_usd = 3.0
        assert store.remaining_budget(session, 7, 5.0) == 0.0


# --- worker ----------------------------------------------------------------------------------


class _Auth:
    def installation_token(self, *a: object, **k: object):
        from depfix.gh.models import InstallationToken

        return InstallationToken("ghs_tok", datetime.max.replace(tzinfo=UTC), 7)


def test_worker_runs_depfix_ci_with_a_scoped_token(db: None, tmp_path: Path) -> None:
    _install()
    script = tmp_path / "fake_depfix.py"
    script.write_text(
        "import json, os, sys\n"
        "env = {k: os.environ.get(k) for k in ('GITHUB_TOKEN','GITHUB_REPOSITORY','GITHUB_EVENT_NAME','GITHUB_APP_PRIVATE_KEY')}\n"
        f"open({str(tmp_path / 'seen.json')!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'env': env}}))\n"
        "s = os.environ['DEPFIX_RUN_SUMMARY']\n"
        "open(s, 'a').write(json.dumps({'command': 'plan', 'cost_usd': 0.25}) + '\\n')\n"
        "open(s, 'a').write(json.dumps({'command': 'apply', 'cost_usd': 0, 'prs_opened': 2}) + '\\n')\n"
    )
    settings = Settings(hosted_work_dir=str(tmp_path / "work"), _env_file=None)
    worker = Worker(settings, _Auth(), command=["python3", str(script)])  # type: ignore[arg-type]

    def fake_clone(owner, name, *, token, dest, home):
        dest.mkdir()
        (dest / "package.json").write_text('{"dependencies": {"openai": "4.0.0"}}')
        return ""

    worker.clone = fake_clone  # type: ignore[method-assign]
    assert worker.run_once()

    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["argv"][:3] == ["ci", "--repo", "acme/app"]
    assert "--max-cost" in seen["argv"]
    assert seen["env"] == {
        "GITHUB_TOKEN": "ghs_tok",
        "GITHUB_REPOSITORY": "acme/app",
        "GITHUB_EVENT_NAME": "installation",
        "GITHUB_APP_PRIVATE_KEY": None,
    }
    with session_scope() as session:
        job = session.query(JobRow).one()
        assert (job.status, job.cost_usd, job.prs_opened) == ("done", 0.25, 2)
        repo = session.query(AppRepoRow).one()
        assert repo.providers == "openai" and "npm:openai" in repo.packages
    assert list((tmp_path / "work").iterdir()) == []  # job dir removed


def test_worker_with_no_budget_only_maintains(db: None, tmp_path: Path) -> None:
    _install()
    with session_scope() as session:
        session.get(store.AppInstallationRow, 7).monthly_budget_usd = 0.0
    calls = []

    class W(Worker):
        def execute(self, **kw):
            calls.append(kw["kind"])
            return JobResult(True)

    W(Settings(_env_file=None), _Auth()).run_once()  # type: ignore[arg-type]
    assert calls == ["maintain"]


def test_read_summary(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text(
        '{"command": "plan", "cost_usd": 0.1}\nnot json\n{"command": "apply", "prs_opened": 1}\n'
    )
    assert read_summary(path) == (0.1, 1)


def test_job_env_carries_no_app_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "-----BEGIN RSA PRIVATE KEY-----")
    monkeypatch.setenv("DATABASE_URL", "postgresql://shared")
    env = job_env(
        Settings(_env_file=None), token="t", repo="a/b", trigger="schedule", home=tmp_path
    )
    assert "GITHUB_APP_PRIVATE_KEY" not in env
    assert env["DATABASE_URL"].startswith("sqlite:///")
    assert env["GITHUB_EVENT_NAME"] == "schedule"


# --- scheduler ---------------------------------------------------------------------------------


def test_scheduler_polls_each_package_once_and_fans_out(db: None) -> None:
    _install(repos=("acme/a", "acme/b", "acme/c"))
    with session_scope() as session:
        for job in session.query(JobRow):
            job.status = "done"
        for name, pkgs in [
            ("acme/a", "npm:openai"),
            ("acme/b", "npm:openai,pypi:stripe"),
            ("acme/c", "pypi:stripe"),
        ]:
            store.record_repo_run(session, name, providers=["x"], packages=pkgs.split(","))
    versions = {"openai": "7.0.0", "stripe": "17.0.0"}
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(request.url.path)
        if "openai" in request.url.path:
            return httpx.Response(200, json={"latest": versions["openai"]})
        return httpx.Response(200, json={"info": {"version": versions["stripe"]}})

    settings = Settings(_env_file=None)
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        first = scheduler.tick(settings, http=http)
        assert first.packages_moved == [] and first.queued == []  # baseline
        versions["openai"] = "7.1.0"
        second = scheduler.tick(settings, http=http)

    assert len(hits) == 4  # two packages, once each per tick
    assert second.packages_moved == ["npm:openai@7.1.0"]
    assert second.queued == ["acme/a", "acme/b"]


def test_sweep_queues_repos_not_run_recently(db: None) -> None:
    _install()
    with session_scope() as session:
        session.query(JobRow).delete()
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404))) as http:
        assert scheduler.tick(Settings(_env_file=None), http=http).queued == ["acme/app"]


# --- sandbox -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "net"),
    [
        (("npm", "ci", "--ignore-scripts"), True),
        (("/usr/bin/npm", "install"), True),
        (("python3", "-m", "pip", "install", "-r", "requirements.txt"), True),
        (("bundle", "install"), True),
        (("npm", "test"), False),
        (("npx", "jest"), False),
        (("/work/.depfix-venv/bin/python", "-m", "pytest"), False),
        (("go", "test", "./..."), False),
        (("node", "server.js"), False),
    ],
)
def test_only_dependency_installs_get_network(argv: tuple[str, ...], net: bool) -> None:
    assert needs_network(argv) is net


def test_container_argv_is_locked_down(tmp_path: Path) -> None:
    job = tmp_path / "job"
    (job / "repo").mkdir(parents=True)
    argv = container_argv(
        ("/usr/local/bin/npm", "test"),
        cwd=job / "repo",
        env={"CI": "1", "HOME": "/root", "GITHUB_TOKEN": "x"} | {},
        image="depfix-runner",
        runtime="docker",
        mount=job,
        timeout=60,
        name="n",
    )
    joined = " ".join(argv)
    for flag in (
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=512",
    ):
        assert flag in argv
    assert f"{job.resolve()}:{job.resolve()}" in joined
    assert argv[-3:] == ("depfix-runner", "npm", "test")  # host binary replaced by image's


# --- HTTP server ---------------------------------------------------------------------------------


def test_http_endpoint(db: None) -> None:
    from http.server import ThreadingHTTPServer

    from depfix.hosted.server import make_handler

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(SECRET))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        body = json.dumps({"zen": "hi"}).encode()
        sig = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        req = urllib.request.Request(
            f"{base}/webhooks/github",
            data=body,
            headers={
                "X-GitHub-Event": "ping",
                "X-GitHub-Delivery": "p1",
                "X-Hub-Signature-256": sig,
            },
        )
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 202 and json.loads(resp.read())["note"] == "pong"
        bad = urllib.request.Request(
            f"{base}/webhooks/github", data=body, headers={"X-Hub-Signature-256": "sha256=0"}
        )
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(bad)
        assert err.value.code == 401
        with urllib.request.urlopen(f"{base}/healthz") as resp:
            assert json.loads(resp.read()) == {"ok": True}
    finally:
        httpd.shutdown()
