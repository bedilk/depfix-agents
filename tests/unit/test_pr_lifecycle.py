"""Dependabot-style PR lifecycle: one PR per dependency, supersede, rebase,
stale close, comment commands, and the new .depfix.yml fields."""

from __future__ import annotations

import base64
import datetime
import json
from pathlib import Path

import httpx
import pytest

from depfix.apply.models import EditVerdict, FileEdit
from depfix.gh.commands import handled_marker, ignore_entries, parse_command, pending_commands
from depfix.gh.groups import merge_edits
from depfix.gh.lifecycle import (
    BumpMember,
    OpenPr,
    PrMeta,
    bump_branch_name,
    declared_floor,
    manifest_ecosystem,
    should_push,
    stale_prs,
    superseded_by,
    with_trailer,
)
from depfix.repoconfig import RepoConfigError, parse_repo_config
from depfix.repoconfig.edit import add_ignore


def _meta(package: str = "openai", to: str = "7.65.0", frm: str = "6.49.0", **kw) -> PrMeta:
    return PrMeta(ecosystem="npm", members=(BumpMember(package, frm, to, "openai"),), **kw)


def _pr(number: int, branch: str, meta: PrMeta | None) -> OpenPr:
    body = with_trailer("Bumps a thing.", meta) if meta else "hand-written"
    return OpenPr(
        number=number,
        head_branch=branch,
        base_branch="main",
        title="t",
        body=body,
        html_url=f"https://github.com/o/r/pull/{number}",
        meta=PrMeta.parse(body),
    )


# --- branch names and trailers ----------------------------------------------------


def test_one_branch_per_dependency() -> None:
    assert bump_branch_name("npm", "openai") == "depfix/npm/openai"
    assert bump_branch_name("npm", "@anthropic-ai/sdk") == "depfix/npm/anthropic-ai-sdk"


@pytest.mark.parametrize(
    ("paths", "eco"),
    [
        (["package.json", "package-lock.json"], "npm"),
        (["requirements.txt"], "pip"),
        (["requirements/base.txt"], "pip"),
        (["Gemfile"], "bundler"),
        (["lib/x.gemspec"], "bundler"),
        (["src/app.py"], "deps"),
    ],
)
def test_manifest_ecosystem(paths: list[str], eco: str) -> None:
    assert manifest_ecosystem(paths) == eco


def test_trailer_round_trips() -> None:
    meta = _meta("@scope/pkg", group="aws", code_changes=True)
    body = with_trailer("Some text\n\nmore", meta)

    assert PrMeta.parse(body) == meta
    assert PrMeta.parse(with_trailer(body, _meta())) == _meta()  # replaced, not appended


@pytest.mark.parametrize(
    ("spec", "floor"),
    [("^1.2", "1.2"), (">=7.0,<8", "7.0"), ("~> 5.0", "5.0"), ("==9.0.0", "9.0.0"), ("*", "")],
)
def test_declared_floor(spec: str, floor: str) -> None:
    assert declared_floor(spec) == floor


# --- supersede / rebase ---------------------------------------------------------------


def test_new_version_rewrites_the_existing_pr() -> None:
    existing = _pr(4, "depfix/npm/openai", _meta(to="7.60.0"))
    push, why = should_push(
        existing, _meta(to="7.65.0"), mergeable=True, foreign_commits=[], forced=False
    )
    assert push and "newest version" in why


def test_unchanged_mergeable_pr_is_left_alone() -> None:
    existing = _pr(4, "depfix/npm/openai", _meta())
    assert should_push(existing, _meta(), mergeable=True, foreign_commits=[], forced=False) == (
        False,
        "#4 is already up to date",
    )


def test_conflicting_pr_is_rebased() -> None:
    existing = _pr(4, "depfix/npm/openai", _meta())
    push, why = should_push(existing, _meta(), mergeable=False, foreign_commits=[], forced=False)
    assert push and "conflicts" in why


def test_rebase_request_forces_a_push() -> None:
    existing = _pr(4, "depfix/npm/openai", _meta())
    assert should_push(existing, _meta(), mergeable=True, foreign_commits=[], forced=True)[0]


def test_human_commits_are_never_overwritten_unless_recreate() -> None:
    existing = _pr(4, "depfix/npm/openai", _meta(to="7.60.0"))
    push, why = should_push(
        existing, _meta(), mergeable=False, foreign_commits=["abc123"], forced=True
    )
    assert not push and "abc123" in why
    assert should_push(
        existing, _meta(), mergeable=True, foreign_commits=["abc123"], forced=False, recreate=True
    )[0]


def test_older_per_version_prs_are_superseded() -> None:
    prs = [
        _pr(1, "depfix/3ded4ac8f8c5", _meta(to="7.60.0")),  # old hash-named branch
        _pr(2, "depfix/npm/openai", _meta()),  # the one being published
        _pr(3, "depfix/npm/stripe", _meta("stripe")),  # different dependency
        _pr(5, "depfix/abc", _meta(code_changes=True)),  # code migration: not superseded
        _pr(6, "feature/x", None),  # not depfix's
    ]
    out = superseded_by(prs, keep_branch="depfix/npm/openai", meta=_meta())
    assert [p.number for p in out] == [1]


# --- stale ---------------------------------------------------------------------------------


def test_stale_when_base_already_upgraded_or_dependency_removed() -> None:
    prs = [
        _pr(1, "depfix/npm/openai", _meta()),
        _pr(2, "depfix/npm/stripe", _meta("stripe", to="17.1.0")),
        _pr(3, "depfix/npm/twilio", _meta("twilio", to="9.13.0")),
    ]
    current = {("npm", "openai"): "7.66.0", ("npm", "twilio"): "9.0.0"}

    verdicts = {v.pr.number: v.reason for v in stale_prs(prs, current)}

    assert set(verdicts) == {1, 2}
    assert "already at 7.66.0" in verdicts[1]
    assert "no longer a dependency" in verdicts[2]


def test_unknown_current_version_is_not_stale() -> None:
    prs = [_pr(1, "depfix/pip/openai", _meta())]
    assert stale_prs(prs, {("npm", "openai"): ""}) == []


# --- groups ---------------------------------------------------------------------------------


def _edit(path: str, before: str, after: str) -> FileEdit:
    return FileEdit(
        relpath=path,
        original_content=before,
        fixed_content=after,
        diff="",
        verdict=EditVerdict.KEPT,
        confidence=1.0,
    )


def test_group_merges_bumps_to_the_same_manifest() -> None:
    base = '{\n  "dependencies": {\n    "a": "1.0.0",\n    "b": "2.0.0"\n  }\n}\n'
    one = [_edit("package.json", base, base.replace('"1.0.0"', '"1.1.0"'))]
    two = [_edit("package.json", base, base.replace('"2.0.0"', '"2.5.0"'))]

    (merged,) = merge_edits([one, two])  # type: ignore[misc]

    assert '"a": "1.1.0"' in merged.fixed_content and '"b": "2.5.0"' in merged.fixed_content


def test_group_refuses_overlapping_edits() -> None:
    base = "a==1\n"
    assert merge_edits([[_edit("r.txt", base, "a==2\n")], [_edit("r.txt", base, "a==3\n")]]) is None


# --- config ---------------------------------------------------------------------------------


def test_new_config_fields() -> None:
    config = parse_repo_config(
        """
version: 1
schedule: {interval: weekly, day: tuesday}
labels: [dependencies]
reviewers: [alice, my-org/platform]
assignees: [bob]
ignore:
  - stripe
  - dependency: openai
    versions: ["7.*"]
groups:
  aws:
    patterns: ["@aws-sdk/*"]
    update_types: [minor, patch]
"""
    )
    assert config.schedule.is_due(datetime.date(2026, 12, 1))  # a Tuesday
    assert not config.schedule.is_due(datetime.date(2026, 12, 2))
    assert config.ignore == ("stripe",)
    assert config.ignores_version("openai", "7.65.0")
    assert not config.ignores_version("openai", "8.0.0")
    assert config.group_for("@aws-sdk/client-s3", "3.1.0", "3.2.0").name == "aws"  # type: ignore[union-attr]
    assert config.group_for("@aws-sdk/client-s3", "3.1.0", "4.0.0") is None  # major
    assert config.labels == ("dependencies",)


@pytest.mark.parametrize(
    "bad",
    [
        "version: 1\nschedule: hourly\n",
        "version: 1\ngroups: {x: {patterns: []}}\n",
        "version: 1\ngroups: {x: {patterns: [a], update_types: [huge]}}\n",
        "version: 1\nignore: [{versions: ['1.*']}]\n",
    ],
)
def test_invalid_new_fields_fail_loudly(bad: str) -> None:
    with pytest.raises(RepoConfigError):
        parse_repo_config(bad)


def test_add_ignore_keeps_comments_and_quotes_versions() -> None:
    text = "# my config\nversion: 1\nignore:\n  - stripe  # noisy\nlabels: [deps]\n"

    new = add_ignore(text, {"dependency": "openai", "versions": ["7.0"]})

    assert new is not None
    assert "# my config" in new and "# noisy" in new
    assert parse_repo_config(new).ignores_version("openai", "7.0")
    assert add_ignore(new, {"dependency": "openai", "versions": ["7.0"]}) is None


def test_add_ignore_creates_the_file() -> None:
    new = add_ignore(None, "openai")
    assert new is not None and parse_repo_config(new).ignore == ("openai",)


# --- comment commands -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "action"),
    [
        ("@depfix rebase", "rebase"),
        ("thanks!\n@depfix ignore this major version", "ignore-major"),
        ("@depfix  Ignore This Dependency", "ignore-dependency"),
        ("@depfix ignore this provider", "ignore-provider"),
        ("please @depfix rebase", None),
        ("@depfixer rebase", None),
    ],
)
def test_parse_command(body: str, action: str | None) -> None:
    assert parse_command(body) == action


def test_pending_commands_skip_handled_and_flag_untrusted() -> None:
    comments = [
        {"id": 1, "body": "@depfix rebase", "user": {"login": "a"}, "author_association": "OWNER"},
        {"id": 2, "body": handled_marker(1), "user": {"login": "bot"}},
        {"id": 3, "body": "@depfix rebase", "user": {"login": "x"}, "author_association": "NONE"},
    ]
    (cmd,) = pending_commands(7, comments)
    assert cmd.comment_id == 3 and not cmd.trusted


def test_ignore_entries() -> None:
    pr = _pr(1, "depfix/npm/openai", _meta())
    cmd = pending_commands(
        1, [{"id": 9, "body": "@depfix ignore this major version", "author_association": "OWNER"}]
    )[0]
    assert ignore_entries(cmd, pr) == [{"dependency": "openai", "versions": ["7.*"]}]


# --- maintenance end to end against a fake GitHub ---------------------------------------------


class _FakeGitHub:
    def __init__(self, files: dict[str, str]) -> None:
        self.files = files
        self.calls: list[tuple[str, str, object]] = []
        meta = _meta()
        self.pr = {
            "number": 4,
            "title": "depfix: bump openai from 6.49.0 to 7.65.0",
            "body": with_trailer("body", meta),
            "html_url": "https://github.com/o/r/pull/4",
            "head": {"ref": "depfix/npm/openai", "repo": {"full_name": "o/r"}},
            "base": {"ref": "main", "repo": {"full_name": "o/r"}},
        }
        self.comments = [
            {
                "id": 77,
                "body": "@depfix ignore this version",
                "user": {"login": "owner"},
                "author_association": "OWNER",
            }
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/repos/o/r")
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body))
        if request.method == "GET" and path == "/pulls":
            return httpx.Response(200, json=[self.pr])
        if request.method == "GET" and path == "/issues/4/comments":
            return httpx.Response(200, json=self.comments)
        if request.method == "GET" and path.startswith("/contents/"):
            name = path.removeprefix("/contents/")
            if name not in self.files:
                return httpx.Response(404)
            content = base64.b64encode(self.files[name].encode()).decode()
            return httpx.Response(200, json={"content": content, "sha": "s1"})
        if request.method == "PUT" and path.startswith("/contents/"):
            self.files[path.removeprefix("/contents/")] = base64.b64decode(
                body["content"]  # type: ignore[index]
            ).decode()
            return httpx.Response(200, json={})
        return httpx.Response(200, json={})


class _Auth:
    def resolve_installation_for_repo(self, owner: str, name: str):
        from depfix.gh.models import Installation

        return Installation(1, owner, "User", "all")

    def default_ref(self, owner: str, name: str) -> str:
        return "main"

    def installation_token(self, *a: object, **k: object):
        from depfix.gh.models import InstallationToken

        return InstallationToken("t", datetime.datetime.max.replace(tzinfo=datetime.UTC), 1)


def test_ignore_command_writes_config_and_closes_pr() -> None:
    from depfix.core.pr_maintenance import maintain_pull_requests

    fake = _FakeGitHub({".depfix.yml": "version: 1\n"})
    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        result = maintain_pull_requests(
            gh_auth=_Auth(),  # type: ignore[arg-type]
            repo="o/r",
            root=None,
            client=client,
        )

    config = parse_repo_config(fake.files[".depfix.yml"])
    assert config.ignores_version("openai", "7.65.0")
    assert ("PATCH", "/pulls/4", {"state": "closed"}) in fake.calls
    assert ("DELETE", "/git/refs/heads/depfix/npm/openai", None) in fake.calls
    replies = [b["body"] for m, p, b in fake.calls if p == "/issues/4/comments" and m == "POST"]
    assert any(handled_marker(77) in r for r in replies)
    assert result.commands == ["#4 ignore-version"]


def test_stale_pr_closed_from_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from depfix.core import pr_maintenance

    (tmp_path / "package.json").write_text('{"dependencies": {"openai": "7.70.0"}}\n')
    fake = _FakeGitHub({})
    fake.comments = []
    auth = _Auth()
    auth.ref_sha = lambda *a: "abc"  # type: ignore[attr-defined]
    monkeypatch.setattr(pr_maintenance, "_checkout_head", lambda root: "abc")
    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        result = pr_maintenance.maintain_pull_requests(
            gh_auth=auth,  # type: ignore[arg-type]
            repo="o/r",
            root=tmp_path,
            client=client,
        )

    assert result.closed and "already at 7.70.0" in result.closed[0]
    assert ("PATCH", "/pulls/4", {"state": "closed"}) in fake.calls


def test_legacy_pr_recognised_by_title_and_superseded() -> None:
    legacy = OpenPr.from_api(
        {
            "number": 2,
            "title": "depfix: bump openai from 6.49.0 to 7.65.0",
            "body": "<!-- depfix:v1 change=abc -->",
            "head": {"ref": "depfix/3ded4ac8f8c5", "repo": {"full_name": "o/r"}},
            "base": {"ref": "main", "repo": {"full_name": "o/r"}},
        }
    )
    assert [
        p.number for p in superseded_by([legacy], keep_branch="depfix/npm/openai", meta=_meta())
    ] == [2]
