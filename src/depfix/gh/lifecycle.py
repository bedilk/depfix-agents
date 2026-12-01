"""The life of a depfix pull request after it is opened.

Dependabot's behaviour, for depfix's version-bump PRs:

* **One PR per dependency.** A bump lives on a branch named after the
  dependency, not the version (``depfix/npm/openai``). When a newer release
  appears, the same branch and PR are updated; an older-style PR for the same
  dependency is closed as superseded.
* **Rebase only when needed.** An open PR for the same target version is left
  alone unless GitHub reports it can't merge, or someone asked for a rebase.
  A branch someone else has pushed commits to is never force-pushed.
* **Close when obsolete.** A PR whose dependency the base branch already has
  at (or past) the PR's version, or no longer declares, is closed.

Each PR carries a machine-readable trailer (``<!-- depfix:pr ... -->``) with
the dependency, its ecosystem and target version, so later runs can recognise
it without a database.
"""

from __future__ import annotations

import base64
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

import httpx

from depfix.gh.app import GitHubAppError
from depfix.gh.branch import BRANCH_PREFIX, DEFAULT_GITHUB_API_URL

logger = logging.getLogger(__name__)

_TRAILER_PREFIX = "<!-- depfix:pr"
_COMMIT_PREFIX = "depfix:"


# --- branch names and trailers ----------------------------------------------------


def manifest_ecosystem(relpaths: Iterable[str]) -> str:
    """The package ecosystem an edit set belongs to, from its manifest names."""
    relpaths = list(relpaths)
    names = {p.rsplit("/", 1)[-1] for p in relpaths}
    if names & {"package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock"}:
        return "npm"
    if names & {"Gemfile", "Gemfile.lock", "gems.rb"} or any(n.endswith(".gemspec") for n in names):
        return "bundler"
    paths = relpaths
    if (
        names & {"pyproject.toml", "Pipfile", "poetry.lock", "uv.lock", "Pipfile.lock"}
        or any(n.startswith("requirements") for n in names)
        or any("/requirements/" in f"/{p}" for p in paths)
    ):
        return "pip"
    if names & {"go.mod", "go.sum"}:
        return "gomod"
    return "deps"


def _slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", value.lstrip("@")).strip("-.") or "x"


def bump_branch_name(ecosystem: str, package: str) -> str:
    """``depfix/npm/openai``, ``depfix/npm/anthropic-ai-sdk``: one per dependency."""
    return f"{BRANCH_PREFIX}{_slug(ecosystem)}/{_slug(package)}"


def group_branch_name(ecosystem: str, group: str) -> str:
    return f"{BRANCH_PREFIX}{_slug(ecosystem)}/group-{_slug(group)}"


@dataclass(frozen=True)
class BumpMember:
    """One dependency moved by a PR."""

    package: str
    from_version: str
    to_version: str
    provider_id: str = ""


@dataclass(frozen=True)
class PrMeta:
    """What a depfix PR updates; written into and read back from its body."""

    ecosystem: str
    members: tuple[BumpMember, ...]
    group: str = ""
    code_changes: bool = False

    @property
    def is_bump(self) -> bool:
        return bool(self.members)

    def trailer(self) -> str:
        parts = [_TRAILER_PREFIX, f"eco={self.ecosystem}"]
        if self.group:
            parts.append(f"group={_slug(self.group)}")
        if self.code_changes:
            parts.append("code=1")
        for m in self.members:
            parts.append(
                f"dep={m.package}@{m.from_version or '?'}..{m.to_version}"
                + (f"@{m.provider_id}" if m.provider_id else "")
            )
        return " ".join([*parts, "-->"])

    @classmethod
    def parse(cls, body: str | None) -> PrMeta | None:
        for line in reversed((body or "").splitlines()):
            line = line.strip()
            if not line.startswith(_TRAILER_PREFIX):
                continue
            tokens = line[len(_TRAILER_PREFIX) :].removesuffix("-->").split()
            fields: dict[str, str] = {}
            members: list[BumpMember] = []
            for token in tokens:
                key, _, value = token.partition("=")
                if key == "dep":
                    match = re.fullmatch(r"(.+?)@([^@]*)\.\.([^@]+)(?:@(.+))?", value)
                    if match:
                        frm = match.group(2)
                        members.append(
                            BumpMember(
                                match.group(1),
                                "" if frm == "?" else frm,
                                match.group(3),
                                match.group(4) or "",
                            )
                        )
                else:
                    fields[key] = value
            return cls(
                ecosystem=fields.get("eco", ""),
                members=tuple(members),
                group=fields.get("group", ""),
                code_changes=fields.get("code") == "1",
            )
        return None


def with_trailer(body: str, meta: PrMeta) -> str:
    kept = [line for line in body.splitlines() if not line.strip().startswith(_TRAILER_PREFIX)]
    return "\n".join([*kept, "", meta.trailer()])


# --- version comparison -------------------------------------------------------------


def _version_tuple(text: str) -> tuple[int, ...] | None:
    match = re.search(r"\d+(?:\.\d+)*", text or "")
    return tuple(int(p) for p in match.group(0).split(".")) if match else None


def version_at_least(current: str, target: str) -> bool:
    a, b = _version_tuple(current), _version_tuple(target)
    if a is None or b is None:
        return False
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) >= b + (0,) * (width - len(b))


def declared_floor(spec: str) -> str:
    """The lowest version a declaration installs: ``^1.2`` -> ``1.2``,
    ``>=7.0,<8`` -> ``7.0``, ``~> 5.0`` -> ``5.0``, ``==9.0.0`` -> ``9.0.0``.
    Upper bounds and exclusions are ignored; ``""`` when there is none."""
    for clause in re.split(r"[,|]", spec or ""):
        match = re.match(r"^\s*(===|==|~=|~>|>=|\^|~|=|>|v)?\s*(\d+(?:\.\d+)*)", clause)
        if match:
            return match.group(2)
    return ""


# --- REST client -----------------------------------------------------------------------


@dataclass
class OpenPr:
    number: int
    head_branch: str
    base_branch: str
    title: str
    body: str
    html_url: str
    draft: bool = False
    same_repo: bool = True
    labels: tuple[str, ...] = ()
    meta: PrMeta | None = field(default=None)

    @classmethod
    def from_api(cls, item: dict) -> OpenPr:
        head = item.get("head") or {}
        base = item.get("base") or {}
        head_repo = (head.get("repo") or {}).get("full_name")
        base_repo = (base.get("repo") or {}).get("full_name")
        body = item.get("body") or ""
        return cls(
            number=int(item["number"]),
            head_branch=str(head.get("ref") or ""),
            base_branch=str(base.get("ref") or ""),
            title=str(item.get("title") or ""),
            body=body,
            html_url=str(item.get("html_url") or ""),
            draft=bool(item.get("draft")),
            same_repo=head_repo is None or head_repo == base_repo,
            labels=tuple(str(lb.get("name")) for lb in item.get("labels") or []),
            meta=PrMeta.parse(body) or _legacy_meta(str(item.get("title") or "")),
        )

    @property
    def is_depfix(self) -> bool:
        return self.same_repo and self.head_branch.startswith(BRANCH_PREFIX)


_LEGACY_TITLE = re.compile(r"^depfix: bump (\S+) from (\S+) to (\S+)$")


def _legacy_meta(title: str) -> PrMeta | None:
    """PRs opened before the trailer existed: recognise a bump by its title.
    The ecosystem is unknown (``""``) and matches any."""
    match = _LEGACY_TITLE.match(title.strip())
    if match is None:
        return None
    return PrMeta(ecosystem="", members=(BumpMember(*match.groups()),))


class PullRequests:
    """The GitHub REST calls the PR lifecycle needs, with one token."""

    def __init__(
        self,
        token: str,
        owner: str,
        repo: str,
        *,
        api_url: str = DEFAULT_GITHUB_API_URL,
        client: httpx.Client | None = None,
        http_timeout: float = 20.0,
    ) -> None:
        self.owner, self.repo = owner, repo
        self._base = f"{api_url.rstrip('/')}/repos/{owner}/{repo}"
        self._client = client or httpx.Client(timeout=http_timeout)
        self._owns = client is None
        self._headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def close(self) -> None:
        if self._owns:
            self._client.close()

    def __enter__(self) -> PullRequests:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        return self._client.request(method, f"{self._base}{path}", headers=self._headers, **kwargs)  # type: ignore[arg-type]

    def _ok(self, resp: httpx.Response) -> httpx.Response:
        if resp.status_code >= 400:
            raise GitHubAppError(
                f"GitHub API {resp.request.method} {resp.request.url.path} -> "
                f"{resp.status_code}: {resp.text[:300]}"
            )
        return resp

    # -- reads ------------------------------------------------------------------

    def list_open(self, *, base: str | None = None) -> list[OpenPr]:
        prs: list[OpenPr] = []
        params: dict[str, str | int] = {"state": "open", "per_page": 100}
        if base:
            params["base"] = base
        page = 1
        while True:
            resp = self._ok(self._request("GET", "/pulls", params={**params, "page": page}))
            items = resp.json()
            prs.extend(OpenPr.from_api(item) for item in items)
            if len(items) < 100:
                return prs
            page += 1

    def get(self, number: int) -> dict:
        return dict(self._ok(self._request("GET", f"/pulls/{number}")).json())

    def mergeable(self, number: int) -> bool | None:
        """GitHub's verdict; None while it is still computing."""
        value = self.get(number).get("mergeable")
        return None if value is None else bool(value)

    def foreign_commits(self, number: int) -> list[str]:
        """Commits on the PR that depfix didn't write (by message prefix)."""
        resp = self._ok(self._request("GET", f"/pulls/{number}/commits", params={"per_page": 100}))
        return [
            str(c.get("sha", ""))[:12]
            for c in resp.json()
            if not str((c.get("commit") or {}).get("message", "")).startswith(_COMMIT_PREFIX)
        ]

    def file_text(self, path: str, ref: str) -> tuple[str, str] | None:
        """(text, blob sha) of ``path`` at ``ref``, or None if absent."""
        resp = self._request("GET", f"/contents/{path}", params={"ref": ref})
        if resp.status_code == 404:
            return None
        data = self._ok(resp).json()
        return base64.b64decode(data["content"]).decode("utf-8"), str(data["sha"])

    def comments(self, number: int) -> list[dict]:
        out: list[dict] = []
        page = 1
        while True:
            resp = self._ok(
                self._request(
                    "GET", f"/issues/{number}/comments", params={"per_page": 100, "page": page}
                )
            )
            items = resp.json()
            out.extend(items)
            if len(items) < 100:
                return out
            page += 1

    # -- writes -----------------------------------------------------------------

    def update(self, number: int, *, title: str | None = None, body: str | None = None) -> None:
        payload = {k: v for k, v in (("title", title), ("body", body)) if v is not None}
        if payload:
            self._ok(self._request("PATCH", f"/pulls/{number}", json=payload))

    def comment(self, number: int, body: str) -> None:
        self._ok(self._request("POST", f"/issues/{number}/comments", json={"body": body}))

    def react(self, comment_id: int, content: str) -> None:
        resp = self._request(
            "POST", f"/issues/comments/{comment_id}/reactions", json={"content": content}
        )
        if resp.status_code >= 400:
            logger.debug("reaction failed: %s", resp.text[:200])

    def close_pr(self, number: int, comment: str, *, delete_branch: str | None = None) -> None:
        self.comment(number, comment)
        self._ok(self._request("PATCH", f"/pulls/{number}", json={"state": "closed"}))
        if delete_branch and delete_branch.startswith(BRANCH_PREFIX):
            resp = self._request("DELETE", f"/git/refs/heads/{delete_branch}")
            if resp.status_code >= 400 and resp.status_code != 422:
                logger.debug("could not delete %s: %s", delete_branch, resp.text[:200])

    def add_labels(self, number: int, labels: Iterable[str]) -> None:
        labels = [label for label in dict.fromkeys(labels) if label]
        if not labels:
            return
        resp = self._request("POST", f"/issues/{number}/labels", json={"labels": labels})
        if resp.status_code >= 400:
            logger.warning("labels %s not applied to #%d: %s", labels, number, resp.text[:200])

    def request_reviewers(self, number: int, reviewers: Iterable[str]) -> None:
        users = [r for r in reviewers if "/" not in r]
        teams = [r.split("/", 1)[1] for r in reviewers if "/" in r]
        if not users and not teams:
            return
        resp = self._request(
            "POST",
            f"/pulls/{number}/requested_reviewers",
            json={"reviewers": users, "team_reviewers": teams},
        )
        if resp.status_code >= 400:
            logger.warning("reviewers not requested on #%d: %s", number, resp.text[:200])

    def add_assignees(self, number: int, assignees: Iterable[str]) -> None:
        names = [a for a in assignees if a]
        if not names:
            return
        resp = self._request("POST", f"/issues/{number}/assignees", json={"assignees": names})
        if resp.status_code >= 400:
            logger.warning("assignees not added on #%d: %s", number, resp.text[:200])

    def find_open_issue(self, title: str) -> str | None:
        """URL of an open issue (not PR) with exactly this title, if any."""
        resp = self._request("GET", "/issues", params={"state": "open", "per_page": 100})
        if resp.status_code >= 400:
            return None
        for item in resp.json():
            if item.get("title") == title and "pull_request" not in item:
                return str(item.get("html_url") or "")
        return None

    def open_issue(self, title: str, body: str) -> str | None:
        """Open an issue; None when the token may not (no ``issues: write``)."""
        resp = self._request("POST", "/issues", json={"title": title, "body": body})
        if resp.status_code >= 400:
            logger.info("could not open an issue: %s", resp.text[:200])
            return None
        return str(resp.json().get("html_url") or "")

    def put_file(
        self, path: str, text: str, *, branch: str, message: str, sha: str | None
    ) -> httpx.Response:
        payload: dict[str, object] = {
            "message": message,
            "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            "branch": branch,
        }
        if sha:
            payload["sha"] = sha
        return self._request("PUT", f"/contents/{path}", json=payload)

    def ref_sha(self, branch: str) -> str:
        return str(
            self._ok(self._request("GET", f"/git/ref/heads/{branch}")).json()["object"]["sha"]
        )

    def create_branch(self, branch: str, sha: str) -> None:
        resp = self._request("POST", "/git/refs", json={"ref": f"refs/heads/{branch}", "sha": sha})
        if resp.status_code == 422:
            self._ok(
                self._request(
                    "PATCH", f"/git/refs/heads/{branch}", json={"sha": sha, "force": True}
                )
            )
            return
        self._ok(resp)

    def open(self, *, head: str, base: str, title: str, body: str) -> OpenPr:
        resp = self._request(
            "POST", "/pulls", json={"head": head, "base": base, "title": title, "body": body}
        )
        return OpenPr.from_api(self._ok(resp).json())


#: PR numbers the current process was asked to rebase or recreate (by an
#: ``@depfix`` comment). Filled by :mod:`depfix.core.pr_maintenance` before
#: the apply stage runs in the same process.
REQUESTED_REBASES: set[int] = set()
REQUESTED_RECREATES: set[int] = set()


# --- decisions -----------------------------------------------------------------------------


def should_push(
    existing: OpenPr | None,
    new: PrMeta,
    *,
    mergeable: bool | None,
    foreign_commits: list[str],
    forced: bool,
    recreate: bool = False,
) -> tuple[bool, str]:
    """Whether to (re)write a PR branch, and why. Pure, for testing."""
    if existing is None:
        return True, "new pull request"
    if recreate:
        return True, f"recreating #{existing.number} as requested"
    if foreign_commits:
        return False, (
            f"#{existing.number} has commits depfix didn't write "
            f"({', '.join(foreign_commits[:3])}); not force-pushing over them"
        )
    if forced:
        return True, f"rebase of #{existing.number} requested"
    old = existing.meta
    if old is None or {(m.package, m.to_version) for m in old.members} != {
        (m.package, m.to_version) for m in new.members
    }:
        return True, f"#{existing.number} updated to the newest version"
    if mergeable is False:
        return True, f"#{existing.number} conflicts with its base branch; rebasing"
    return False, f"#{existing.number} is already up to date"


def superseded_by(prs: Iterable[OpenPr], *, keep_branch: str, meta: PrMeta) -> list[OpenPr]:
    """Other open depfix PRs that update a dependency ``meta`` now covers."""
    packages = {(meta.ecosystem, m.package) for m in meta.members}
    out = []
    for pr in prs:
        if not pr.is_depfix or pr.head_branch == keep_branch or pr.meta is None:
            continue
        if pr.meta.code_changes:
            continue
        theirs = {(pr.meta.ecosystem or meta.ecosystem, m.package) for m in pr.meta.members}
        if theirs and theirs <= packages:
            out.append(pr)
    return out


@dataclass(frozen=True)
class StaleVerdict:
    pr: OpenPr
    reason: str


def stale_prs(prs: Iterable[OpenPr], current: dict[tuple[str, str], str]) -> list[StaleVerdict]:
    """Open bump PRs the base branch no longer needs.

    ``current`` maps (ecosystem, package) to the version the base branch has
    (resolved from a lockfile, or a declaration's floor). A package missing
    from ``current`` is no longer declared.
    """
    out: list[StaleVerdict] = []
    for pr in prs:
        if not pr.is_depfix or pr.meta is None or not pr.meta.members:
            continue
        reasons = []
        for member in pr.meta.members:
            key = (pr.meta.ecosystem, member.package)
            if key not in current:
                reasons.append(f"{member.package} is no longer a dependency")
            elif version_at_least(current[key], member.to_version):
                same = version_at_least(member.to_version, current[key])
                reasons.append(
                    f"{member.package} is already at {current[key]}"
                    + ("" if same else f", newer than this PR's {member.to_version}")
                )
            else:
                reasons = []
                break
        if reasons:
            out.append(StaleVerdict(pr, "; ".join(reasons)))
    return out
