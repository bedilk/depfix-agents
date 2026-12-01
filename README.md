# depfix

**Dependabot for APIs.** depfix keeps the SDKs your code uses (OpenAI, Stripe, Sentry and dozens more) up to date. It opens a pull request for each new version and, when a version breaks your code, rewrites the affected lines and checks them with your own tests.

[![PyPI version](https://img.shields.io/pypi/v/depfix-ai.svg)](https://pypi.org/project/depfix-ai/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-Source%20Available-orange.svg)](LICENSE)

## Use it

1. Add this file to your repository as `.github/workflows/depfix.yml`:

   ```yaml
   name: depfix
   on:
     schedule:
       - cron: '0 8 * * 1'   # when depfix runs; this is every Monday at 8am UTC
     workflow_dispatch:      # also lets you run it from the Actions tab

   permissions:
     contents: write
     pull-requests: write

   jobs:
     depfix:
       runs-on: ubuntu-latest
       steps:
         - uses: actions/checkout@v4
         - uses: bedilk/depfix-action@v1
   ```

2. Turn on **Settings → Actions → General → Allow GitHub Actions to create and approve pull requests**.

3. That's it. On your schedule, GitHub runs depfix on your repository and it opens pull requests. You review and merge them like any other PR.

No API key or secret is needed. If you skip step 2, depfix still runs and puts a one-click "create pull request" link on the run page.

**Shortcuts**
- Steps 1 and 2 in one command, with the [GitHub CLI](https://cli.github.com): `gh extension install bedilk/gh-depfix`, then `gh depfix enable` (or `gh depfix enable --org my-org` for every repository in an organization).
- Preview locally without opening any PRs: `pip install depfix-ai`, then `depfix ci --repo OWNER/NAME --dry-run` with `GITHUB_TOKEN` set.

## What you get

**Pull requests**
- One PR per dependency, for npm, PyPI and RubyGems. Your version style is kept: `>=7.0,<8` becomes `>=17.1.0,<18`.
- When a new version breaks code you use, the PR also rewrites those lines, tested against your own test suite.
- Plain bumps open ready for review. Major versions and code changes open as drafts.
- New releases wait 72 hours before depfix proposes them.
- Changes you can't skip (security advisories, removed APIs, announced sunset dates) come first, with the deadline in the PR.

**Kept up to date**
- A newer release updates the existing PR instead of opening another.
- A PR that conflicts is rebased. A PR someone else pushed to is never overwritten.
- A PR is closed when you upgrade by other means or drop the dependency.

**Comment on a depfix PR**

| Comment | Effect |
|---|---|
| `@depfix rebase` | Rebase on the next run |
| `@depfix recreate` | Rebuild it, discarding edits |
| `@depfix ignore this version` | Never propose this version |
| `@depfix ignore this major version` | Skip this major line |
| `@depfix ignore this dependency` | Stop updating it |
| `@depfix ignore this provider` | Stop all its updates |

Commands run on the next workflow run. Ignores are saved to `.depfix.yml`.

**Configure with `.depfix.yml`** (optional): `schedule`, `labels`, `reviewers`, `assignees`, `groups` (several dependencies in one PR), `ignore`, `draft_pr` and more. See [.depfix.yml.example](.depfix.yml.example).

## Supported

| Ecosystem | Version bumps | Code fixes |
|---|:---:|:---:|
| JavaScript / TypeScript (npm) | Yes | Yes |
| Python (PyPI) | Yes | Yes |
| Ruby (RubyGems) | Yes | Yes |
| Go, Java, Kotlin, Rust, PHP, C#, Swift | Scan only | -- |

40 providers, including OpenAI, Anthropic, Stripe, Sentry, Twilio, Supabase, Clerk, MongoDB, Redis, Prisma, Slack, Firebase and Cloudflare. They are listed in [providers.yaml](providers.yaml).

## How it works

```
watch → scan → plan → apply
```

1. **Watch** registries, release notes and API specs for new versions and breaking changes.
2. **Scan** your code for every line that uses the changed API.
3. **Plan** the version bump and any code rewrite, and run your tests before and after. Edits that break tests are dropped.
4. **Apply**: open or update the pull request.

Only code rewrites use a model, and upstream text is passed to it as data, never as instructions. Everything else is deterministic.

## Ways to run it

| How | Where it runs | Docs |
|---|---|---|
| GitHub Action (above) | Your repository's CI | [depfix-action](https://github.com/bedilk/depfix-action), [gh-depfix](https://github.com/bedilk/gh-depfix) |
| CLI | Your machine | `depfix --help` |
| Hosted GitHub App | A server you run; users install the App, no workflow file | [docs/hosted.md](docs/hosted.md) |
| LLM service the Action calls | AWS Lambda | [infra/llm-proxy](infra/llm-proxy) |

Main CLI commands:

```bash
depfix ci --repo org/app                     # everything, as the Action runs it
depfix scan --repo org/app --provider stripe # what changed upstream, and what it touches
depfix plan org/app --provider stripe        # build and test the change; no PR
depfix apply org/app --provider stripe       # open the PR from that plan
```

Development: `pip install -e ".[dev]"`, then `make test`, `make lint`, `make typecheck`. Telemetry is off unless you set `DEPFIX_TELEMETRY=true`.

## Built by

**Bedil Karimov** and **Tohir Saidzoda**. Contributions need a signed [CLA](CLA.md); see [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[depfix Source Available License](LICENSE): free for non-commercial use; commercial use needs a separate license.
