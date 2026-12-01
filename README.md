# depfix

**Dependabot for APIs.** When a provider ships a breaking change, depfix scans your codebase, finds every affected call-site, generates verified fixes, and opens a pull request.

[![PyPI version](https://img.shields.io/pypi/v/depfix-ai.svg)](https://pypi.org/project/depfix-ai/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-Source%20Available-orange.svg)](LICENSE)

```bash
pip install depfix-ai
```

> **See depfix in action:** [depfix-demo](https://github.com/bedilk/depfix-demo) — an OpenAI v3 app with realistic call sites and a depfix migration PR showing the exact diff.

---

## The Problem

Over 30% of service downtime traces back to external API/package changes going unnoticed. Breaking changes ship without warning. Changelogs don't get read. Teams discover the breakage in production.

**Dependabot bumps version numbers. depfix fixes your code.**

```
[ Traditional Dependency Bumper ]
  package.json: openai@3.x  -->  openai@4.x  --> Runtime errors everywhere

[ depfix ]
  1. Detects the breaking change from provider feeds
  2. Scans your codebase for every affected call-site
  3. Generates LLM-verified code fixes
  4. Runs your test suite before and after
  5. Opens a ready-to-merge PR
```

## How It Works

```
watch --> scan --> plan --> apply --> PR
```

| Step | What Happens |
|------|-------------|
| **Watch** | Polls 27+ provider feeds (npm, PyPI, GitHub releases, OpenAPI diffs) for new versions and classified breaking changes |
| **Scan** | Clones your repo, traces imports to actual API usage, finds every call-site with confidence scoring (HIGH/MEDIUM/LOW) |
| **Plan** | Matches breaking changes to detected call-sites, generates LLM-written fixes, runs your test suite to verify each fix |
| **Apply** | Applies verified fixes, composes version bump + API migration into one PR |

## Quick Start

### Installation

```bash
pip install depfix-ai
```

> **Note:** The PyPI package name is `depfix-ai`. The CLI command is `depfix`.

### Basic Usage

```bash
# Quick drift report — no setup required
depfix report --path ./your-app

# Initialize local database and provider feeds
depfix init

# Scan a repo for breaking changes against a specific provider
depfix scan --repo your-org/your-app --provider openai

# Generate a fix plan (no PR yet)
depfix plan your-org/your-app --provider stripe

# Apply fixes and open a PR
depfix apply your-org/your-app --provider sentry
```

### Full Pipeline (Single Command)

```bash
# Run the full pipeline: scan + plan + apply
bash scripts/test_pipeline.sh openai:your-org/your-app
```

## Supported Providers

27+ providers out of the box. depfix auto-discovers new providers from npm, PyPI, and RubyGems.

| Category | Providers |
|----------|-----------|
| **AI/ML** | OpenAI, Anthropic, Google Cloud AI, LangChain, Vercel AI SDK |
| **Payments** | Stripe |
| **Auth** | Clerk, Supabase, Auth0 |
| **Databases** | MongoDB, Redis, PostgreSQL, MySQL, Prisma, Elasticsearch |
| **Observability** | Sentry, PostHog, Datadog, New Relic |
| **Messaging** | Twilio, SendGrid, Slack, Discord |
| **Cloud** | AWS S3, Firebase, Google Cloud, Cloudflare |
| **Other** | Algolia, Kafka, RabbitMQ, Astro, Octokit |

## Supported Ecosystems

| Ecosystem | Scan | Fix | Verify |
|-----------|:----:|:---:|:------:|
| JavaScript / TypeScript (npm) | Yes | Yes | Yes |
| Python (PyPI) | Yes | Yes | Yes |
| Ruby (RubyGems) | Yes | Yes | Yes |
| Go | Yes | -- | -- |
| Java, Kotlin, Rust, PHP, C#, Swift | Yes | -- | -- |

## What Makes depfix Different

- **Call-site detection, not just version numbers.** depfix traces imports to actual API usage across your codebase. It finds the exact lines that break.
- **Verified fixes.** Every generated fix runs your test suite before and after. Broken fixes never reach a PR.
- **Deterministic where possible.** OpenAPI diffs and semver comparisons don't need an LLM. Only actual code rewrites use one.
- **Version drift + API migration in one PR.** depfix composes package.json version bumps with code-level fixes into a single, reviewable pull request.
- **Honest confidence scoring.** Every finding has a confidence level (HIGH/MEDIUM/LOW). depfix doesn't guess.

## Forced Migrations

Most dependency changes can wait. Some cannot. depfix marks a change as **forced** when staying put stops working:

| Why forced | How depfix knows |
|------------|------------------|
| Security advisory | The change comes from an advisory feed |
| Removed from the provider's live API | An OpenAPI diff shows an HTTP operation, field or parameter was removed |
| Announced sunset date | The release notes or changelog state a date ("will be removed on 2027-01-15") |

`depfix scan` lists forced migrations that affect your repo first, with the deadline and days left. `plan` and `apply` process them before optional changes, earliest deadline first, and the PR body states the deadline.

```bash
depfix scan --repo org/app --provider stripe --forced-only   # show only what cannot be skipped
depfix plan org/app --provider stripe --forced-only          # fix only what cannot be skipped
```

Detection is deterministic: no LLM call and no extra setup.

## GitHub Action

Add to `.github/workflows/depfix.yml`:

```yaml
name: depfix
on:
  schedule:
    - cron: '0 8 * * 1'
  workflow_dispatch:
permissions:
  contents: write
  pull-requests: write
jobs:
  depfix:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: bedilk/depfix-action@v0.3.3
```

Then enable **Settings → Actions → General → Allow GitHub Actions to create and approve pull requests**. No API key, secret or GitHub App is needed: model calls go through the depfix LLM service, which accepts the workflow's own token, with a daily limit per repository.

Each run detects the tracked SDKs in your manifests, scans for drift and affected call sites, and opens one pull request per upgrade. Set `provider: openai,stripe` to restrict it, or `dry-run: 'true'` to plan without opening PRs.

What each pull request contains:

| Situation | Pull request |
|---|---|
| Newer release, no breaking change touches your code | Version bump in `package.json`, `requirements*.txt` / `pyproject.toml` / `Pipfile`, or `Gemfile` / `*.gemspec`, ready for review (a draft if depfix's own checks were inconclusive) |
| Major version step | Same bump, opened as a draft |
| Breaking change affects your code | Bump plus code changes, opened as a draft |
| Some code changes could not be written | Bump plus whatever was rewritten, as a draft that lists the remaining changes |

Bumps keep your declaration style: `>=1.0,<2` becomes `>=2.3.0,<3`, `~> 5.0` becomes `~> 8.3`, `^1.2` becomes `^1.4.3`. A release younger than 72 hours is skipped until it ages (`VERSION_COOLDOWN_HOURS`).

### Keeping pull requests current

Like Dependabot, depfix manages its pull requests after opening them:

- **One PR per dependency.** A bump lives on `depfix/<ecosystem>/<dependency>`. When a newer release comes out, that PR is updated instead of a second one being opened, and older depfix PRs for the same dependency are closed as superseded.
- **Rebased when needed.** A PR that conflicts with its base branch is rebased on the next run. A PR someone else has pushed commits to is never overwritten (use `@depfix recreate` to force it).
- **Closed when obsolete.** A PR whose dependency the base branch already has at that version or newer, or no longer uses, is closed.

Comment on a depfix PR to control it. Only people with write access can run commands; ignore rules are written to `.depfix.yml` (or proposed in a PR if the branch is protected).

| Comment | Effect |
|---|---|
| `@depfix rebase` | Rebase the PR on the next run |
| `@depfix recreate` | Rebuild the PR, discarding edits made to it |
| `@depfix ignore this version` | Never propose this version; close the PR |
| `@depfix ignore this major version` | Skip this major line |
| `@depfix ignore this dependency` | Stop updating this dependency |
| `@depfix ignore this provider` | Stop all updates for this provider |

Commands are picked up on the next scheduled or manual run. To act on them immediately, add this trigger to the workflow's `on:`, and `if: github.event_name != 'issue_comment' || startsWith(github.event.comment.body, '@depfix')` to the job:

```yaml
  issue_comment:
    types: [created]
```

`.depfix.yml` also takes `schedule`, `labels`, `reviewers`, `assignees` and `groups`; see [.depfix.yml.example](.depfix.yml.example).

The same run is available locally as `depfix ci --repo OWNER/NAME` with `GITHUB_TOKEN` set.

### Hosted GitHub App

The same run can be offered as an installable GitHub App, with no workflow file: `depfix serve` receives webhooks, `depfix scheduler` polls registries once for every tenant, and `depfix worker` runs each repository's job with a single-repository token and sandboxed installs and tests. See [docs/hosted.md](docs/hosted.md).

### Hosting the LLM service

The service the Action calls is defined in `infra/llm-proxy/` (Terraform) and `proxy/handler.py`. To run your own, apply it with your AWS credentials and pass its URL as the Action's `llm-service-url` input:

```bash
cd infra/llm-proxy && terraform init && terraform apply
```

Terraform state stays on the machine that applies it; it is git-ignored because it records the AWS account.

## CLI Reference

```bash
depfix report --path ./your-app                    # zero-config drift report (no LLM, no DB)
depfix init                                        # set up local database and integrations
depfix watch --once                                # poll feeds for new changes
depfix scan --repo org/app --provider stripe       # find affected call-sites
depfix plan org/app --provider stripe              # generate verified fixes
depfix apply org/app --provider stripe             # open a PR with the fixes
depfix eval --no-llm                               # run deterministic test corpus
```

## Configuration

All config is via environment variables or `.env` file:

| Variable | Purpose |
|----------|---------|
| `GOOGLE_API_KEY` | Google Generative AI key (for Gemini) |
| `LLM_PROVIDER` | `gemini`, `bedrock`, or `ollama` |
| `GITHUB_APP_ID` | GitHub App for remote repo scanning |
| `GITHUB_APP_PRIVATE_KEY` | Private key for the GitHub App |
| `DATABASE_URL` | SQLite (default) or Postgres connection string |

See [.env.example](.env.example) for the full list.

### Telemetry (opt-in)

Telemetry is off by default. Set `DEPFIX_TELEMETRY=true` to send one anonymous usage event per command: counts of repos scanned, call sites found, drift detected, fixes applied and PRs opened. Repo names are sent only as truncated SHA-256 hashes; no source code, file paths, hostnames or tokens are sent.

## Self-Hosted

```bash
git clone https://github.com/bedilk/depfix-agents
cd depfix-agents
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env  # edit with your keys
depfix init
```

Docker:

```bash
docker compose up -d --build
docker compose exec app depfix scan --repo org/app --provider openai
```

## Testing

```bash
make test        # 893 unit tests, no network, no LLM
make lint        # ruff check + format
make typecheck   # mypy strict
make eval        # deterministic eval corpus (CI gate, 91%+)
```

## Architecture

```
src/depfix/
  cli.py              # CLI entry point (watch, scan, plan, apply)
  orchestrator/       # Pipeline runner, policy engine, upgrade plans
  scanners/           # Call-site detection, version applicability
  fixers/             # LLM-powered code rewriting
  classify/           # Breaking change classification from spec diffs
  core/               # Domain models, agent, change feeds
  storage/            # SQLAlchemy schema, migrations
  gh/                 # GitHub App integration, PR creation
```

## Built By

**Bedil Karimov** and **Tohir Saidzoda**

We spent a year working with 50+ API vendors. The pattern was consistent: API communication is broken. Breaking changes ship with little warning. Useful features quietly launch and go unnoticed.

The infrastructure for automated code changes exists now. What was missing is the application layer connecting API providers to their customers' codebases. That's depfix.

## License

Source Available - see [LICENSE](LICENSE) for details.
