# The hosted depfix GitHub App

The hosted App is the Dependabot experience: a repository owner clicks
**Install**, picks repositories, and depfix pull requests start arriving. No
workflow file, no secrets. Each run is the same `depfix ci` the GitHub Action
runs, executed on your infrastructure.

## Pieces

```
GitHub ──webhooks──▶ depfix serve ──▶ Postgres (installations, repos, job queue, spend)
                                          ▲              │
                   depfix scheduler ──────┘              ▼
                   (registry polling, sweep)       depfix worker ×N
                                                        │  one job = one repository
                                                        ▼
                                  depfix ci  ──▶ sandbox containers (installs, tests)
                                      │
                                      └──▶ depfix LLM service (infra/llm-proxy)
```

| Process | What it does |
|---|---|
| `depfix serve` | Receives GitHub webhooks on `POST /webhooks/github`; `GET /healthz` for the load balancer. Verifies every delivery's HMAC signature, ignores redeliveries, and only records bookkeeping and queues jobs. |
| `depfix scheduler` | Every 15 minutes: looks up the latest version of every SDK any installed repository uses, **once for all tenants**, and queues only the repositories that use a package that moved. Also queues any repository that hasn't run in `HOSTED_SWEEP_HOURS`. |
| `depfix worker` | Claims jobs (Postgres `FOR UPDATE SKIP LOCKED`, one running job per repository), and runs `depfix ci` for that repository. Run as many as you like. |

Events used:

| Event | Effect |
|---|---|
| `installation`, `installation_repositories` | Remember which repositories the App may touch; queue a first run for each new one; forget removed ones and cancel their jobs. |
| `push` to the default branch touching a manifest or `.depfix.yml` | Queue an update run: stale PRs close, new updates are planned. |
| `issue_comment` with an `@depfix` command on a PR | Queue a run ahead of everything else. |
| `pull_request` closed on a `depfix/` branch | Queue a tidy-up run. |

A burst of events for one repository collapses into one queued job.

## Isolation

A job runs untrusted code: the repository's dependency installs and test
suite. The boundaries:

- **The App's private key never leaves the worker.** Each job gets an
  installation token scoped to its one repository, with only `contents` and
  `pull_requests` write. It expires within the hour.
- **Each job has its own throwaway directory** as `HOME`, with its own SQLite
  database, plans and clones; it is deleted when the job ends. The shared
  Postgres credentials are not passed to the job.
- **Repository code only runs in sandbox containers** (`SANDBOX_CONTAINER_IMAGE`,
  built from `docker/runner.Dockerfile`), one per command:
  - dependency installs (`npm ci`, `pip install`, `bundle install`, ...) get
    network; **tests, typecheckers and everything else run with
    `--network=none`**;
  - `--cap-drop=ALL`, `--security-opt=no-new-privileges`, a non-root user,
    512 processes, 4 GB of memory, 2 CPUs, and a hard timeout after which
    the container is killed;
  - the environment is an allowlist; no token or key is passed in.
- A repository's server is never started (`SMOKE_ALWAYS_RUN=false`).

What this does not cover: the worker reaches Docker through its socket, which
is root-equivalent on that host, so run workers on hosts that do nothing else.
For stronger isolation, point `SANDBOX_CONTAINER_RUNTIME` at gVisor's `runsc`
or run each job in its own VM.

## Budgets

Model spend is capped per installation per calendar month
(`HOSTED_MONTHLY_BUDGET_USD`, default $5; per-installation override in
`app_installation.monthly_budget_usd`). Before each job the worker passes the
remaining budget to `depfix ci --max-cost`; afterwards it records what the run
spent. An installation that has used its budget still gets comment commands,
rebases and stale-PR cleanup, which need no model, but no new code fixes until
the month turns over. The LLM service applies its own per-repository and
global daily caps on top.

There is no billing integration yet: budgets are limits, not invoices.

## Register the App

1. **GitHub → Settings → Developer settings → GitHub Apps → New GitHub App**, or
   use [the manifest](github-app-manifest.json) for one-click registration.
2. Repository permissions: **Contents: read and write**, **Pull requests:
   read and write**, **Metadata: read**. Nothing else.
3. Subscribe to events: **Push**, **Pull request**, **Issue comment**
   (installation events are always sent).
4. Webhook URL: `https://<your host>/webhooks/github`. Generate a webhook
   secret and keep it for `GITHUB_WEBHOOK_SECRET`.
5. Generate a private key and store it where the worker can read it
   (`GITHUB_APP_PRIVATE_KEY_PATH`). Only the worker needs it; `serve` and
   `scheduler` don't.

## Run it

```bash
cp .env.hosted.example .env.hosted       # App id, key path, webhook secret, LLM service URL
docker build -t depfix:local .
docker build -t depfix-hosted -f docker/hosted.Dockerfile .
docker build -t depfix-runner -f docker/runner.Dockerfile .
sudo mkdir -p /var/lib/depfix/jobs && sudo chown 1001:1001 /var/lib/depfix/jobs
DOCKER_GID=$(stat -c %g /var/run/docker.sock) docker compose --profile hosted up -d
```

Put `depfix serve` (port 8080) behind TLS. The first `serve`, `worker` or
`scheduler` start migrates the database.

Useful one-offs:

```bash
depfix scheduler --once      # one polling tick, prints what it queued
depfix worker --once         # run one job in the foreground
```

## Not built yet

- A management UI and per-installation settings beyond the budget column.
- Billing.
- Multi-region or autoscaling deployment templates; `docker-compose.yml` runs
  everything on one host.
