"""What depfix does when it may push a branch but not open a pull request.

A workflow's ``GITHUB_TOKEN`` can't open pull requests until the repository
turns on Settings -> Actions -> General -> "Allow GitHub Actions to create and
approve pull requests". Instead of failing, depfix leaves the branch pushed and
points people at it:

* a one-click "create pull request" link in the run's summary and as a
  warning annotation on the run;
* an issue with the same link, when the token may open issues.
"""

from __future__ import annotations

import logging
import os

from depfix.gh.lifecycle import PullRequests
from depfix.gh.models import PullRequest

logger = logging.getLogger(__name__)

SETTING = "Settings → Actions → General → Allow GitHub Actions to create and approve pull requests"


def web_url(api_url: str) -> str:
    api_url = api_url.rstrip("/")
    if api_url in ("https://api.github.com", ""):
        return "https://github.com"
    return api_url.removesuffix("/api/v3")


def compare_link(api_url: str, owner: str, name: str, base: str, branch: str) -> str:
    return f"{web_url(api_url)}/{owner}/{name}/compare/{base}...{branch}?expand=1"


def report_pr_not_allowed(
    prs: PullRequests,
    *,
    owner: str,
    name: str,
    branch: str,
    base: str,
    title: str,
    api_url: str,
) -> PullRequest:
    link = compare_link(api_url, owner, name, base, branch)
    message = (
        f"depfix pushed `{branch}` but GitHub doesn't allow this workflow to open pull "
        f"requests. Create it in one click: {link}\n\nTo let depfix open them itself, "
        f"enable {SETTING}."
    )
    # A warning annotation shows on the workflow run page.
    print(f"::warning title=depfix could not open a pull request::{title}: {link}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as fh:
                fh.write(f"### {title}\n\n{message}\n\n")
        except OSError:
            logger.debug("could not write the step summary", exc_info=True)
    issue_title = f"{title} (needs a pull request)"
    issue = prs.find_open_issue(issue_title) or prs.open_issue(
        issue_title, message + "\n\nClose this issue once the pull request is open."
    )
    logger.warning("pull requests not allowed for %s/%s; branch %s pushed", owner, name, branch)
    return PullRequest(
        number=0,
        html_url=issue or link,
        head_branch=branch,
        base_branch=base,
        already_existed=False,
    )
