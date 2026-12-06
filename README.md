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

## Model Retirements

LLM providers switch old models off on a fixed date, and after that date every request to them fails. `depfix models` finds the model IDs in your code and config that are retired or about to be, shows the date, and points them at the replacement the provider names.

```bash
depfix models --path ./your-app                        # list retired and retiring model IDs
depfix models --path ./your-app --within 60 --check    # CI: fail if anything retires within 60 days
depfix models --path ./your-app --fix                  # rewrite each ID to the provider's replacement
depfix models --path ./your-app --fix --eval-cmd "pytest tests/evals"
```

With `--eval-cmd`, depfix runs your command before and after the rewrite. If it passed on the old models and fails on the new ones, every edit is reverted.

The list covers Anthropic and OpenAI (157 model IDs) and is transcribed from their official deprecation pages; each entry carries its source URL. When a provider offers a choice of replacements, depfix reports the usage and leaves the choice to you. Amazon Bedrock and Vertex AI model IDs are not flagged, because those platforms set their own retirement dates.

### Your own regression tasks

Model updates change behaviour without warning. Keep a small file of your own tasks and run it on every model change:

```yaml
# .depfix/model-tasks.yaml
tasks:
  - id: extract-invoice
    prompt: "Extract the total from: Invoice 4471, total due 1,250.00 EUR. Reply as JSON."
    checks:
      - json_valid
      - json_has: total
  - id: refuses-politely
    prompt: "What is our refund policy?"
    checks:
      - contains: 30 days
      - max_chars: 400
```

```bash
depfix regress --tasks .depfix/model-tasks.yaml --run-cmd "python ask.py" --record            # store today's answers
depfix regress --tasks .depfix/model-tasks.yaml --run-cmd "python ask.py" --model new-model   # compare a new model
depfix models --fix --tasks .depfix/model-tasks.yaml --run-cmd "python ask.py"                # migrate, revert on regression
```

`--run-cmd` is your own application: it reads a prompt on standard input and prints the answer, and the model to use arrives in `DEPFIX_MODEL`. A task regresses when it passed on the baseline and fails now; tasks that already failed are reported separately. Checks are `contains`, `not_contains`, `regex`, `equals`, `json_valid`, `json_has`, `max_chars` and `min_chars`. No LLM judges the answers.

## Agent Tool Drift

The tools an AI agent calls (MCP servers, function definitions) are an API with no version number. When a tool is removed or gains a required parameter, the agent fails at run time. `depfix tools` locks the tool definitions next to your code and reports breaking changes against the lock.

```bash
depfix tools snapshot --from tools.json --server github-mcp     # write .depfix/tools.lock.json
depfix tools diff --new tools-today.json --path . --check       # CI: fail on breaking drift
depfix tools diff --new tools-today.json --update               # accept the new definitions
```

The input is a JSON file: an MCP `tools/list` result, or an OpenAI or Anthropic `tools` array.

Or read the tools from a running MCP server:

```bash
depfix tools snapshot --mcp-cmd "npx -y @acme/mcp-server"                   # local server on stdio
depfix tools diff --mcp-url https://mcp.acme.com/mcp --check                # remote server (token in MCP_TOKEN)
```

| Breaking | Not breaking |
|----------|--------------|
| Tool removed or renamed | Tool added |
| Parameter removed | Optional parameter added |
| Parameter became required | Parameter became optional |
| Parameter type changed | Type widened (`string` to `string or null`) |
| Enum value removed | Enum value added, description changed |

`--path` lists where your repo mentions the broken tools. `--emit-changes DIR` writes each breaking change as a `--change-file` JSON for `depfix run`.

## PR Evidence

"Tests pass" in a pull request is a claim. `depfix evidence` checks it for any PR, whether a person, an AI agent or depfix wrote it. It exports the base commit and the head commit into clean folders, runs the repo's own test suite on both, and reports the difference.

```bash
depfix evidence --base origin/main                      # test HEAD against its merge-base with main
depfix evidence --base origin/main --comment-pr 42      # also post the report on PR #42
```

| Verdict | Meaning |
|---------|---------|
| PASS | The suite ran on both commits and nothing got worse |
| UNPROVEN | Nothing broke, but tests were removed or skipped, no tests ran, or changed lines were never executed |
| FAIL | A test that passed on base fails on head (exit code 1) |

Tests that already failed on base are not blamed on the change. Changed-line execution is measured for JavaScript and TypeScript; for Python, Go and Ruby the report says it was not measured. The command runs the repo's test suite, so use it on code you are willing to execute.

### Project rules

Agents are given rules and sometimes ignore them. Put the rules that can be checked mechanically in a file, and a broken rule becomes a FAIL in the evidence report:

```yaml
# .depfix/rules.yaml
forbid_paths: ["migrations/*", "*.lock"]     # files the change must not touch
forbid_added: ["console\\.log", "TODO"]        # patterns that must not appear in added lines
require_tests_changed: true                  # a source change needs a test change
max_files_changed: 30
```

```bash
depfix evidence --base origin/main --rules .depfix/rules.yaml
```

## Replay: Agent to Code

Teams replace a repeated agent task with an ordinary script to cut cost. `depfix replay` proves the script behaves like the agent before you switch: it feeds recorded agent runs to the script and compares the answers.

```bash
depfix replay --runs agent-runs.jsonl --cmd "python classify.py"
depfix replay --runs agent-runs.jsonl --cmd "python classify.py" --ignore-field trace_id --tolerance 0.01 --threshold 0.95
```

Each line of the runs file is `{"id": ..., "input": ..., "output": ...}` taken from the agent's logs. The script reads one input on standard input and prints its answer. JSON answers are compared by content (key order never matters); `--ignore-field` skips fields such as timestamps. The report gives the match rate and names every run where the script differs, which are the inputs to keep sending to the agent. Exit code 1 when the match rate is below `--threshold` (default: every run must match).

## Built by

**Bedil Karimov** and **Tohir Saidzoda**. Contributions need a signed [CLA](CLA.md); see [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[depfix Source Available License](LICENSE): free for non-commercial use; commercial use needs a separate license.
