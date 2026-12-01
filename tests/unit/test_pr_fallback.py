"""When a workflow token may push but not open pull requests."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from depfix.gh.fallback import compare_link, report_pr_not_allowed
from depfix.gh.lifecycle import PullRequests
from depfix.gh.pr import PullRequestsNotAllowed, open_pull_request

_REFUSAL = {"message": "GitHub Actions is not permitted to create or approve pull requests."}


def test_refusal_is_recognised() -> None:
    transport = httpx.MockTransport(lambda r: httpx.Response(403, json=_REFUSAL))
    with httpx.Client(transport=transport) as client, pytest.raises(PullRequestsNotAllowed):
        open_pull_request(
            owner="o",
            repo="r",
            token="t",
            head_branch="depfix/npm/x",
            base_branch="main",
            title="t",
            body="b",
            client=client,
        )


@pytest.mark.parametrize("issues_allowed", [True, False])
def test_link_in_summary_annotation_and_issue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    issues_allowed: bool,
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    posted: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        posted.append(json.loads(request.content))
        if not issues_allowed:
            return httpx.Response(403, json={"message": "Resource not accessible by integration"})
        return httpx.Response(201, json={"html_url": "https://github.com/o/r/issues/9"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        prs = PullRequests("t", "o", "r", client=client)
        pr = report_pr_not_allowed(
            prs,
            owner="o",
            name="r",
            branch="depfix/npm/openai",
            base="main",
            title="depfix: bump openai from 6 to 7",
            api_url="https://api.github.com",
        )

    link = "https://github.com/o/r/compare/main...depfix/npm/openai?expand=1"
    assert compare_link("https://api.github.com", "o", "r", "main", "depfix/npm/openai") == link
    assert link in summary.read_text()
    assert "::warning" in capsys.readouterr().out
    assert posted and posted[0]["title"].endswith("(needs a pull request)")
    assert pr.number == 0
    assert pr.html_url == ("https://github.com/o/r/issues/9" if issues_allowed else link)
