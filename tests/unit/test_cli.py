"""Tests for command-line parsing behaviour."""

from __future__ import annotations

from contextlib import contextmanager

import pytest

from depfix import cli
from depfix.cli import _cmd_pipeline, _scan_location, build_parser
from depfix.config import Settings
from depfix.core.models import BreakingChange, ChangeKind, ClassificationSource
from depfix.providers.loader import ProviderConfigError
from depfix.scanners.models import (
    CallSite,
    CallSiteKind,
    DeclaredDependency,
    MatchConfidence,
    RepoScanResult,
)


def test_log_format_is_accepted_after_watch_subcommand() -> None:
    args = build_parser().parse_args(["watch", "--once", "--log-format", "json"])

    assert args.command == "watch"
    assert args.once is True
    assert args.log_format == "json"


def test_log_format_is_accepted_before_watch_subcommand() -> None:
    args = build_parser().parse_args(["--log-format", "json", "watch", "--once"])

    assert args.command == "watch"
    assert args.log_format == "json"


def test_scan_accepts_legacy_local_path_package_and_old_api_arguments() -> None:
    args = build_parser().parse_args(
        [
            "scan",
            "--repo",
            "./path/to/checkout",
            "--package",
            "openai",
            "--old-api",
            "openai.Completion",
        ]
    )

    assert _scan_location(args) == ("./path/to/checkout", None)
    assert args.package == "openai"
    assert args.old_api == "openai.Completion"


def test_plan_and_apply_share_the_pipeline_inputs() -> None:
    for command in ("plan", "apply"):
        args = build_parser().parse_args(
            [
                command,
                "acme/widgets",
                "--change-file",
                "change.json",
                "--llm-provider",
                "ollama",
            ]
        )

        assert args.command == command
        assert args.repos == ["acme/widgets"]
        assert args.change_file == ["change.json"]
        assert args.llm_provider == "ollama"


@pytest.mark.parametrize("command", ["doctor", "fix", "pipeline"])
def test_removed_legacy_workflow_commands_are_rejected(command: str, capsys) -> None:
    """Plan/apply are the only public edit-and-PR workflow commands."""
    with pytest.raises(SystemExit) as exc_info:
        cli.main([command])

    assert exc_info.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_init_accepts_setup_and_offline_diagnostic_options() -> None:
    args = build_parser().parse_args(
        ["init", "--providers-file", "providers.test.yaml", "--offline"]
    )

    assert args.command == "init"
    assert args.providers_file == "providers.test.yaml"
    assert args.offline is True
    assert not hasattr(args, "repos")
    assert not hasattr(args, "provider")


def test_pr_list_accepts_a_repository() -> None:
    args = build_parser().parse_args(["pr", "list", "--repo", "acme/widgets"])

    assert args.command == "pr"
    assert args.pr_command == "list"
    assert args.repo == "acme/widgets"


def test_explicit_pipeline_repo_bypasses_repo_config_file_gate(monkeypatch) -> None:
    """Naming a repo is an explicit opt-in, unlike a fleet-wide run."""
    settings = Settings(llm_provider="ollama")
    args = build_parser().parse_args(["plan", "acme/widgets", "--provider", "openai"])

    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(
        cli,
        "load_providers_file",
        lambda _path: (_ for _ in ()).throw(ProviderConfigError("stop after setup")),
    )

    assert _cmd_pipeline(args) == 2
    assert settings.pipeline_require_config_file is False


def test_scan_with_auto_detected_changes_starts_with_broad_usage_discovery(
    monkeypatch, tmp_path
) -> None:
    """A normal scan finds repository usage before matching feed changes."""
    providers_file = tmp_path / "providers.yaml"
    providers_file.write_text(
        """providers:
  - id: openai
    sdk_packages: [{name: openai, ecosystem: npm}]
    feeds:
      - kind: fixture_change
        id: test
        old_token: '3.0.0'
        new_token: '4.0.0'
"""
    )
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    change = BreakingChange(
        package="openai",
        old_version="3.0.0",
        new_version="4.0.0",
        old_api="openai.createChatCompletion",
        new_api="openai.chat.completions.create",
        description="migration",
        migration_guide="",
        kind=ChangeKind.METHOD_RENAMED,
        source=ClassificationSource.MANUAL,
    )
    captured = {}
    settings = Settings(providers_file=str(providers_file), llm_provider="ollama")
    args = build_parser().parse_args(
        ["scan", "--path", str(checkout), "--provider", "openai", "--no-save"]
    )

    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "ensure_changes_detected", lambda *_args, **_kwargs: 1)
    monkeypatch.setattr(cli, "all_changes_for_provider", lambda _provider: [change])
    monkeypatch.setattr(cli, "latest_change_for_provider", lambda _provider: (change, 1))
    monkeypatch.setattr(cli, "_print_header", lambda: None)
    monkeypatch.setattr(cli, "_print_scan_result", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "_cmd_eval", lambda _args: 0)

    def capture_scan(_path, target, **_kwargs):
        captured["symbols"] = target.symbols
        return RepoScanResult(repo_full_name="local", commit_sha="test")

    monkeypatch.setattr(cli, "scan_path", capture_scan)

    assert cli._cmd_scan(args) == 0
    assert captured["symbols"] == ()


@pytest.mark.parametrize(
    ("extra", "expected"), [([], ["detect", "scan"]), (["--eval"], ["detect", "scan", "evaluate"])]
)
def test_scan_evaluates_only_when_asked(monkeypatch, tmp_path, extra, expected) -> None:
    """The regression corpus is an opt-in final scan phase (``--eval``)."""
    providers_file = tmp_path / "providers.yaml"
    providers_file.write_text(
        """providers:
  - id: openai
    sdk_packages: [{name: openai, ecosystem: npm}]
    feeds:
      - kind: fixture_change
        id: test
        old_token: '3.0.0'
        new_token: '4.0.0'
"""
    )
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    args = build_parser().parse_args(
        ["scan", "--path", str(checkout), "--provider", "openai", "--no-save", *extra]
    )
    settings = Settings(providers_file=str(providers_file), llm_provider="ollama")
    phases: list[str] = []

    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(
        cli,
        "ensure_changes_detected",
        lambda *_args, **_kwargs: phases.append("detect") or 0,
    )
    monkeypatch.setattr(cli, "all_changes_for_provider", lambda _provider: [])
    monkeypatch.setattr(cli, "latest_change_for_provider", lambda _provider: (None, None))
    monkeypatch.setattr(cli, "_print_header", lambda: None)
    monkeypatch.setattr(cli, "_print_scan_result", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        cli,
        "scan_path",
        lambda *_args, **_kwargs: (
            phases.append("scan") or RepoScanResult(repo_full_name="local", commit_sha="test")
        ),
    )
    monkeypatch.setattr(cli, "_cmd_eval", lambda _args: phases.append("evaluate") or 0)

    assert cli._cmd_scan(args) == 0
    assert phases == expected


def test_scan_derives_feed_candidate_only_from_observed_api_usage(monkeypatch, tmp_path) -> None:
    providers_file = tmp_path / "providers.yaml"
    providers_file.write_text(
        """providers:
  - id: openai
    sdk_packages: [{name: openai, ecosystem: npm}]
    feeds: [{kind: fixture_change, id: test, old_token: '3.0.0', new_token: '4.0.0'}]
"""
    )
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    candidate = BreakingChange(
        package="openai",
        old_version="3.0.0",
        new_version="4.0.0",
        old_api="openai.createChatCompletion",
        new_api="openai.chat.completions.create",
        description="migration",
        migration_guide="",
        kind=ChangeKind.METHOD_RENAMED,
        source=ClassificationSource.LLM_SYNTHESIS,
        provider_id="openai",
    )
    settings = Settings(providers_file=str(providers_file), llm_provider="ollama")
    args = build_parser().parse_args(
        ["scan", "--path", str(checkout), "--provider", "openai", "--no-save"]
    )
    seen: dict[str, object] = {}

    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "ensure_changes_detected", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(cli, "all_changes_for_provider", lambda _provider: [])
    monkeypatch.setattr(cli, "latest_change_for_provider", lambda _provider: (None, None))
    monkeypatch.setattr(cli, "_build_completer", lambda _settings, **_kw: object())
    monkeypatch.setattr(cli, "_print_header", lambda: None)
    monkeypatch.setattr(cli, "_print_scan_result", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "_print_scan_assessments", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "_cmd_eval", lambda _args: 0)

    @contextmanager
    def fake_session_scope():
        yield object()

    monkeypatch.setattr(cli, "session_scope", fake_session_scope)

    def discover(_session, **kwargs):
        seen.update(kwargs)
        return [candidate]

    monkeypatch.setattr(cli, "discover_usage_candidates", discover)
    monkeypatch.setattr(
        cli,
        "scan_path",
        lambda *_args, **_kwargs: RepoScanResult(
            repo_full_name="local",
            commit_sha="test",
            call_sites=[
                CallSite(
                    filepath="src/openai.js",
                    line_number=1,
                    column=0,
                    line_content="openai.createChatCompletion({})",
                    kind=CallSiteKind.METHOD_CALL,
                    confidence=MatchConfidence.HIGH,
                    symbol="openai.createChatCompletion",
                    provider_id="openai",
                )
            ],
        ),
    )

    assert cli._cmd_scan(args) == 0
    assert seen["observed_symbols"] == ["openai.createChatCompletion"]


def test_scan_records_resolved_usage_in_the_managed_catalog(monkeypatch, tmp_path) -> None:
    """A persisted scan writes its resolved usage before plan eligibility."""
    import depfix.catalog as catalog

    providers_file = tmp_path / "providers.yaml"
    providers_file.write_text(
        """providers:
  - id: openai
    sdk_packages: [{name: openai, ecosystem: npm}]
    feeds: [{kind: fixture_change, id: test, old_token: '3.0.0', new_token: '4.0.0'}]
"""
    )
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    candidate = BreakingChange(
        package="openai",
        old_version="3.0.0",
        new_version="4.0.0",
        old_api="openai.createChatCompletion",
        new_api="openai.chat.completions.create",
        description="migration",
        migration_guide="",
        kind=ChangeKind.METHOD_RENAMED,
        source=ClassificationSource.LLM_SYNTHESIS,
        provider_id="openai",
        evidence="release note says use openai.chat.completions.create",
    )
    settings = Settings(providers_file=str(providers_file), llm_provider="ollama")
    args = build_parser().parse_args(["scan", "--path", str(checkout), "--provider", "openai"])
    learned: dict[str, object] = {}

    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "ensure_changes_detected", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(cli, "all_changes_for_provider", lambda _provider: [])
    monkeypatch.setattr(cli, "latest_change_for_provider", lambda _provider: (None, None))
    monkeypatch.setattr(cli, "_build_completer", lambda _settings, **_kw: object())
    monkeypatch.setattr(cli, "_print_header", lambda: None)
    monkeypatch.setattr(cli, "_print_scan_result", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "_print_scan_assessments", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "_cmd_eval", lambda _args: 0)
    monkeypatch.setattr(cli, "init_schema", lambda: None)
    monkeypatch.setattr(cli, "record_scan", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(cli, "record_scan_assessments", lambda *_args, **_kwargs: [])

    @contextmanager
    def fake_session_scope():
        yield object()

    monkeypatch.setattr(cli, "session_scope", fake_session_scope)
    monkeypatch.setattr(cli, "discover_usage_candidates", lambda *_args, **_kwargs: [candidate])
    monkeypatch.setattr(
        cli,
        "scan_path",
        lambda *_args, **_kwargs: RepoScanResult(
            repo_full_name="local",
            commit_sha="observed-sha",
            dependencies=[
                DeclaredDependency("openai", "package-lock.json", "^3", "3.3.0", "lockfile"),
                DeclaredDependency("unrelated", "package-lock.json", "^1", "1.0.0", "lockfile"),
            ],
            call_sites=[
                CallSite(
                    filepath="src/openai.js",
                    line_number=1,
                    column=0,
                    line_content="openai.createChatCompletion({})",
                    kind=CallSiteKind.METHOD_CALL,
                    confidence=MatchConfidence.HIGH,
                    symbol="openai.createChatCompletion",
                    provider_id="openai",
                )
            ],
        ),
    )

    def record(path, **kwargs):
        learned["path"] = path
        learned.update(kwargs)
        return 1

    monkeypatch.setattr(catalog, "record_detected_usage", record)

    assert cli._cmd_scan(args) == 0
    assert learned["path"] == ".depfix/repository_migrations.yaml"
    assert learned["commit_sha"] == "observed-sha"
    assert learned["detected_symbols"] == ["openai.createChatCompletion"]
    assert learned["classified_changes"] == [candidate]
    assert learned["sdk_versions"] == {"openai": "3.3.0"}


# -- tiered model routing ------------------------------------------------------


def test_resolve_light_model_returns_separate_ids_for_bedrock() -> None:
    settings = Settings(
        llm_provider="bedrock",
        bedrock_model="us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        bedrock_light_model="us.anthropic.claude-haiku-4-5-20251001-v1:0",
    )
    light, heavy = cli._resolve_light_model(settings)
    assert light == "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    assert heavy == "us.anthropic.claude-sonnet-4-5-20250929-v1:0"


def test_resolve_light_model_falls_back_to_heavy_when_empty() -> None:
    settings = Settings(
        llm_provider="bedrock",
        bedrock_model="us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        bedrock_light_model="",
    )
    light, heavy = cli._resolve_light_model(settings)
    assert light == heavy


def test_resolve_light_model_works_for_gemini() -> None:
    settings = Settings(
        llm_provider="gemini",
        gemini_model="gemini-2.5-flash",
        gemini_light_model="gemini-2.0-flash-lite",
    )
    light, heavy = cli._resolve_light_model(settings)
    assert light == "gemini-2.0-flash-lite"
    assert heavy == "gemini-2.5-flash"


def test_resolve_light_model_works_for_ollama() -> None:
    settings = Settings(
        llm_provider="ollama",
        ollama_model="qwen2.5-coder:7b",
        ollama_light_model="",
    )
    light, heavy = cli._resolve_light_model(settings)
    assert light == heavy == "qwen2.5-coder:7b"


# ── report command ───────────────────────────────────────────────────────────


def test_version_gap_major() -> None:
    gap, risk = cli._version_gap("3.1.0", "4.73.0")
    assert gap == "major"
    assert "Breaking" in risk


def test_version_gap_minor() -> None:
    gap, _ = cli._version_gap("4.1.0", "4.5.0")
    assert gap == "minor"


def test_version_gap_patch() -> None:
    gap, _ = cli._version_gap("4.5.0", "4.5.3")
    assert gap == "patch"


def test_version_gap_current() -> None:
    gap, _ = cli._version_gap("4.5.0", "4.5.0")
    assert gap == "current"


def test_version_gap_ahead() -> None:
    gap, _ = cli._version_gap("5.0.0", "4.5.0")
    assert gap == "current"


def test_version_gap_unparseable() -> None:
    gap, _ = cli._version_gap("latest", "4.5.0")
    assert gap == "unknown"


def test_report_parser_accepted() -> None:
    args = build_parser().parse_args(["report", "--path", "/tmp/repo"])
    assert args.command == "report"
    assert args.path == "/tmp/repo"


# ── quickstart command ───────────────────────────────────────────────────────


def test_quickstart_parser_accepted() -> None:
    args = build_parser().parse_args(["quickstart", "--path", "/tmp/app"])
    assert args.command == "quickstart"
    assert args.path == "/tmp/app"


def test_quickstart_parser_defaults() -> None:
    args = build_parser().parse_args(["quickstart"])
    assert args.command == "quickstart"
    assert args.path is None


# ── scan --comment-pr / --annotate ───────────────────────────────────────────


def test_scan_comment_pr_flag_parsed() -> None:
    args = build_parser().parse_args(
        ["scan", "--path", "/tmp", "--provider", "openai", "--comment-pr", "42"]
    )
    assert args.comment_pr == 42


def test_scan_annotate_flag_parsed() -> None:
    args = build_parser().parse_args(
        ["scan", "--path", "/tmp", "--provider", "openai", "--annotate"]
    )
    assert args.annotate is True


# ── _llm_is_configured ──────────────────────────────────────────────────────


def test_llm_is_configured_gemini_with_key() -> None:
    settings = Settings(llm_provider="gemini", google_api_key="sk-test")
    assert cli._llm_is_configured(settings) is True


def test_llm_is_configured_gemini_without_key() -> None:
    settings = Settings(llm_provider="gemini", google_api_key="")
    assert cli._llm_is_configured(settings) is False


def test_llm_is_configured_bedrock_with_profile() -> None:
    settings = Settings(llm_provider="bedrock", bedrock_profile="default")
    assert cli._llm_is_configured(settings) is True


def test_llm_is_configured_bedrock_without_credentials() -> None:
    settings = Settings(llm_provider="bedrock", bedrock_access_key="", bedrock_profile="")
    assert cli._llm_is_configured(settings) is False


def test_llm_is_configured_ollama_always_true() -> None:
    settings = Settings(llm_provider="ollama")
    assert cli._llm_is_configured(settings) is True


# ── report / quickstart / scan-output fixes ─────────────────────────────────


def _bc(kind: ChangeKind, old_api: str, new_api: str) -> BreakingChange:
    return BreakingChange(
        package="openai",
        old_version="3.0.0",
        new_version="4.0.0",
        old_api=old_api,
        new_api=new_api,
        description="",
        migration_guide="",
        kind=kind,
        source=ClassificationSource.LLM_SYNTHESIS,
        provider_id="openai",
    )


def test_report_looks_up_npm_version_when_pypi_package_shares_the_name(
    monkeypatch, tmp_path
) -> None:
    providers_file = tmp_path / "providers.yaml"
    providers_file.write_text(
        """providers:
  - id: openai
    sdk_packages:
      - {name: openai, ecosystem: npm}
      - {name: openai, ecosystem: pypi}
    feeds: [{kind: fixture_change, id: t, old_token: '3', new_token: '4'}]
"""
    )
    (tmp_path / "package.json").write_text('{"dependencies": {"openai": "3.3.0"}}')
    calls: list[tuple[str, str]] = []

    def fake_latest(_npm, package, ecosystem):
        calls.append((package, ecosystem))
        return "7.0.0"

    monkeypatch.setattr(cli, "get_settings", lambda: Settings(providers_file=str(providers_file)))
    monkeypatch.setattr(cli, "_fetch_latest_version", fake_latest)
    args = build_parser().parse_args(["report", "--path", str(tmp_path)])
    assert cli._cmd_report(args) == 0
    assert calls == [("openai", "npm")]


@pytest.mark.parametrize(
    ("remote", "expected"),
    [
        ("https://github.com/bedilk/depfix-demo", "bedilk/depfix-demo"),
        ("https://github.com/bedilk/depfix-demo.git", "bedilk/depfix-demo"),
        ("git@github.com:bedilk/depfix-demo.git", "bedilk/depfix-demo"),
        ("https://gitlab.com/x/y.git", None),
    ],
)
def test_github_slug_from_origin(tmp_path, remote, expected) -> None:
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", remote], check=True)
    assert cli._github_slug(tmp_path) == expected


def test_github_slug_none_without_git(tmp_path) -> None:
    assert cli._github_slug(tmp_path) is None


def test_scan_assessments_hide_drift_and_unmatched_by_default(monkeypatch) -> None:
    from rich.console import Console

    from depfix.scanners.matching import ScanChangeAssessment, ScanMatchStatus

    recorder = Console(record=True, width=200)
    monkeypatch.setattr(cli, "console", recorder)
    assessments = [
        ScanChangeAssessment(
            _bc(ChangeKind.DEPENDENCY_VERSION_BUMP, "openai@3.0.0", "openai@4.0.0"),
            ScanMatchStatus.ACTIONABLE,
            "drift",
        ),
        ScanChangeAssessment(
            _bc(
                ChangeKind.METHOD_RENAMED, "openai.createChatCompletion", "chat.completions.create"
            ),
            ScanMatchStatus.ACTIONABLE,
            "1 call site",
        ),
        ScanChangeAssessment(
            _bc(ChangeKind.METHOD_REMOVED, "openai.createEdit", ""),
            ScanMatchStatus.NO_CALL_SITES,
            "none",
        ),
    ]
    cli._print_scan_assessments(assessments)
    out = recorder.export_text()
    assert "createChatCompletion" in out
    assert "openai@3.0.0" not in out
    assert "createEdit" not in out
    assert "1 version-drift record(s)" in out
    assert "1 change(s) with no matching call site" in out

    recorder = Console(record=True, width=200)
    monkeypatch.setattr(cli, "console", recorder)
    cli._print_scan_assessments(assessments, show_all=True)
    out = recorder.export_text()
    assert "openai@3.0.0" in out and "createEdit" in out


# ── ci command ───────────────────────────────────────────────────────────────

_CI_PROVIDERS = """
providers:
  - id: openai
    name: OpenAI
    sdk_packages: [{ecosystem: npm, name: openai}]
    feeds: [{kind: fixture_change, id: t, old_token: '3', new_token: '4'}]
  - id: stripe
    name: Stripe
    sdk_packages: [{ecosystem: npm, name: stripe}]
    feeds: [{kind: fixture_change, id: s, old_token: '1', new_token: '2'}]
"""


def _ci_setup(monkeypatch, tmp_path, *, token="ghs_x", scan_rc=None):
    providers_file = tmp_path / "providers.yaml"
    providers_file.write_text(_CI_PROVIDERS)
    (tmp_path / "package.json").write_text('{"dependencies": {"openai": "3.3.0"}}')
    settings = Settings(
        providers_file=str(providers_file), github_token=token, github_app_id="", _env_file=None
    )
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.delenv("GITHUB_WORKSPACE", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/widgets")
    calls: list[list[str]] = []

    def fake_dispatch(args):
        providers = args.provider if isinstance(args.provider, list) else [args.provider]
        calls.append([args.command, *providers])
        return (scan_rc or {}).get(providers[0], 0) if args.command == "scan" else 0

    monkeypatch.setattr(cli, "_dispatch", fake_dispatch)
    from depfix.core import pr_maintenance
    from depfix.orchestrator.plan import PlanArtifact

    def fake_maintain(**kwargs):
        calls.append(["maintain"])
        return pr_maintenance.MaintenanceResult()

    monkeypatch.setattr(pr_maintenance, "maintain_pull_requests", fake_maintain)
    monkeypatch.setattr(
        PlanArtifact, "plans_for_repo", classmethod(lambda cls, repo, directory=None: [object()])
    )
    return calls


def test_ci_with_nothing_planned_does_not_apply(monkeypatch, tmp_path) -> None:
    from depfix.orchestrator.plan import PlanArtifact

    calls = _ci_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(
        PlanArtifact, "plans_for_repo", classmethod(lambda cls, repo, directory=None: [])
    )
    assert cli._cmd_ci(build_parser().parse_args(["ci", "--path", str(tmp_path)])) == 0
    assert calls == [["maintain"], ["scan", "openai"], ["plan", "openai"]]


def test_ci_scheduled_run_outside_schedule_only_maintains(monkeypatch, tmp_path) -> None:
    calls = _ci_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    (tmp_path / ".depfix.yml").write_text("version: 1\nschedule: monthly\n")
    monkeypatch.setattr(
        cli,
        "datetime",
        type(
            "D",
            (),
            {"now": staticmethod(lambda tz=None: __import__("datetime").datetime(2026, 12, 2))},
        ),
    )
    assert cli._cmd_ci(build_parser().parse_args(["ci", "--path", str(tmp_path)])) == 0
    assert calls == [["maintain"]]


def test_ci_detects_providers_then_scans_plans_and_applies(monkeypatch, tmp_path) -> None:
    calls = _ci_setup(monkeypatch, tmp_path)
    args = build_parser().parse_args(["ci", "--path", str(tmp_path)])
    assert cli._cmd_ci(args) == 0
    assert calls == [["maintain"], ["scan", "openai"], ["plan", "openai"], ["apply", "openai"]]


def test_ci_dry_run_never_applies(monkeypatch, tmp_path) -> None:
    calls = _ci_setup(monkeypatch, tmp_path)
    args = build_parser().parse_args(
        ["ci", "--path", str(tmp_path), "--provider", "openai,stripe", "--dry-run"]
    )
    assert cli._cmd_ci(args) == 0
    assert calls == [["scan", "openai"], ["scan", "stripe"], ["plan", "openai", "stripe"]]


def test_ci_skips_a_provider_whose_scan_failed_and_reports_it(monkeypatch, tmp_path) -> None:
    calls = _ci_setup(monkeypatch, tmp_path, scan_rc={"openai": 1})
    args = build_parser().parse_args(
        ["ci", "--path", str(tmp_path), "--provider", "openai", "--provider", "stripe"]
    )
    assert cli._cmd_ci(args) == 1
    assert calls[-2:] == [["plan", "stripe"], ["apply", "stripe"]]


def test_ci_without_tracked_dependencies_is_a_clean_no_op(monkeypatch, tmp_path) -> None:
    calls = _ci_setup(monkeypatch, tmp_path)
    (tmp_path / "package.json").write_text('{"dependencies": {"left-pad": "1.0.0"}}')
    assert cli._cmd_ci(build_parser().parse_args(["ci", "--path", str(tmp_path)])) == 0
    assert calls == [["maintain"]]


def test_ci_without_github_credentials_fails_before_scanning(monkeypatch, tmp_path) -> None:
    calls = _ci_setup(monkeypatch, tmp_path, token="")
    assert cli._cmd_ci(build_parser().parse_args(["ci", "--path", str(tmp_path)])) == 2
    assert calls == []


def test_build_gh_auth_falls_back_to_a_plain_token() -> None:
    from depfix.gh import GitHubTokenAuth

    auth = cli._build_gh_auth(Settings(github_token="ghs_x", github_app_id="", _env_file=None))
    assert isinstance(auth, GitHubTokenAuth)
    auth.close()
    assert cli._build_gh_auth(Settings(github_token="", github_app_id="", _env_file=None)) is None
