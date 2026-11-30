"""An upgrade whose API migrations can't all be rewritten still proposes the bump."""

from __future__ import annotations

from pathlib import Path

import pytest

from depfix.clone import Checkout
from depfix.config import Settings
from depfix.core.models import BreakingChange, ChangeKind, ClassificationSource
from depfix.core.upgrade import StepKind, UpgradePlan
from depfix.core.upgrade_service import run_upgrade
from depfix.repoconfig.models import SUPPORTED_VERSION, RepoConfig
from depfix.scanners.models import RepoScanResult


def _migration(n: int) -> BreakingChange:
    return BreakingChange(
        package="openai",
        old_version="1.0.0",
        new_version="2.0.0",
        old_api=f"openai.Old{n}",
        new_api=f"openai.New{n}",
        description="renamed",
        migration_guide="",
        kind=ChangeKind.METHOD_RENAMED,
        source=ClassificationSource.MANUAL,
    )


def _plan(ecosystem: str, migrations: int) -> UpgradePlan:
    return UpgradePlan(
        provider_id="openai",
        package="openai",
        ecosystem=ecosystem,
        installed_version="1.2.0",
        target_version="2.1.0",
        migrations=[_migration(n) for n in range(migrations)],
    )


def _run(tmp_path: Path, plan: UpgradePlan, **settings: object):
    def no_fixer():
        raise AssertionError("no model should be asked")

    return run_upgrade(
        checkout=Checkout(path=tmp_path, is_temporary=False),
        scan_result=RepoScanResult(repo_full_name="o/r", commit_sha="abc"),
        plan=plan,
        settings=Settings(**settings),
        repo_config=RepoConfig(version=SUPPORTED_VERSION, verify=False),
        fixer_factory=no_fixer,
    )


@pytest.mark.parametrize(
    ("ecosystem", "manifest", "text", "expected"),
    [
        ("pypi", "requirements.txt", "openai>=1.2,<2\n", "openai>=2.1.0,<3\n"),
        ("rubygems", "Gemfile", "gem 'openai', '~> 1.2'\n", "gem 'openai', '~> 2.1'\n"),
    ],
)
def test_unresolved_migration_still_bumps_python_and_ruby(
    tmp_path: Path, ecosystem: str, manifest: str, text: str, expected: str
) -> None:
    (tmp_path / manifest).write_text(text)

    result = _run(tmp_path, _plan(ecosystem, migrations=1))

    assert result.rejected_reason == ""
    assert [e.relpath for e in result.committable] == [manifest]
    assert (tmp_path / manifest).read_text() == expected
    assert [c.old_api for c in result.unresolved] == ["openai.Old0"]
    assert any("needs a manual change: openai.Old0" in n for n in result.notes)
    assert [s.kind for s in result.steps] == [StepKind.MANIFEST]


def test_too_many_migrations_skips_the_model_and_bumps(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("openai==1.2.0\n")

    result = _run(tmp_path, _plan("pypi", migrations=3), upgrade_max_migrations=2)

    assert len(result.unresolved) == 3
    assert result.committable
    assert any("exceed upgrade_max_migrations=2" in n for n in result.notes)


def test_old_behaviour_is_one_setting_away(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("openai==1.2.0\n")

    result = _run(tmp_path, _plan("pypi", migrations=1), upgrade_bump_without_fixes=False)

    assert result.committable == []
    assert result.rejected_reason == "no source migration produced an edit"


def test_lockfile_refresh_keeps_committed_base_and_ignores_uncommitted_lockfiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from depfix.core import upgrade_service

    (tmp_path / "package-lock.json").write_text('{"v": 1}\n')
    (tmp_path / "web").mkdir()
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "package-lock.json"], check=True)

    def fake_refresh(root: Path, **_: object) -> tuple[bool, str]:
        (root / "package-lock.json").write_text('{"v": 2}\n')
        (root / "web" / "package-lock.json").write_text("{}\n")
        return True, "npm install --package-lock-only"

    monkeypatch.setattr("depfix.codemods.lockfile.try_refresh_javascript_lockfile", fake_refresh)
    from depfix.apply.workspace import WorkspaceEditor

    checkout = Checkout(path=tmp_path, is_temporary=True)
    edits, _ = upgrade_service._refresh_lockfile(
        checkout, WorkspaceEditor(checkout), _plan("npm", 0), Settings()
    )

    (edit,) = edits
    assert edit.relpath == "package-lock.json"
    assert edit.original_content == '{"v": 1}\n'
    assert edit.fixed_content == '{"v": 2}\n'
    assert (tmp_path / "package-lock.json").read_text() == '{"v": 2}\n'
