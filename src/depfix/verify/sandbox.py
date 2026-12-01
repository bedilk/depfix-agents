"""Sandboxed subprocess execution for running an untrusted repo's own
install/test commands.

Everything :mod:`depfix.verify.manager` and :mod:`depfix.verify.runner`
shell out to (``npm ci``, ``npm test``, ...) is code the target repo
controls, not us -- an allowlisted environment (not a denylist), a fixed
argv (never a shell string), a process-group kill on timeout, and an
output byte cap are all here to keep a hostile ``package.json`` script
from doing much beyond wasting CPU time inside its own checkout.
"""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

#: Environment variables passed through to the sandboxed process. Everything
#: else -- credentials, tokens, cloud SDK config, etc. that happen to be set
#: in *our* process environment -- is stripped. An allowlist is used (rather
#: than denylisting known-sensitive names) because we can't enumerate every
#: secret-shaped env var a deployment might set, but we *can* enumerate the
#: handful of things `npm`/`node`/`yarn`/`pnpm` actually need to run.
ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TMPDIR",
        "TEMP",
        "TMP",
        "CI",
        "NODE_ENV",
        "NODE_OPTIONS",
        "NODE_PATH",
        "NPM_CONFIG_CACHE",
        "NPM_CONFIG_REGISTRY",
        "NPM_CONFIG_PREFIX",
        "NPM_CONFIG_USERCONFIG",
        "npm_config_cache",
        "npm_config_registry",
        "YARN_CACHE_FOLDER",
        "PNPM_HOME",
        # Windows equivalents of PATH/HOME/TEMP -- harmless no-ops on POSIX.
        "SystemRoot",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
    }
)

#: Default cap on how much combined stdout/stderr we'll buffer in memory
#: before truncating -- a runaway `console.log` loop in a repo's own test
#: script shouldn't be able to exhaust our process's memory.
DEFAULT_MAX_OUTPUT_BYTES = 2_000_000

_TRUNCATION_NOTICE = "\n...[output truncated by depfix sandbox]...\n"


@dataclass
class SandboxResult:
    """Outcome of one sandboxed subprocess run."""

    argv: tuple[str, ...]
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: float
    timed_out: bool = False
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.timed_out and not self.error and self.exit_code == 0


def _sandboxed_env(
    extra_env: dict[str, str] | None, extra_allowlist: frozenset[str] | None
) -> dict[str, str]:
    allowlist = ENV_ALLOWLIST | (extra_allowlist or frozenset())
    env = {k: v for k, v in os.environ.items() if k in allowlist}
    if extra_env:
        env.update(extra_env)
    return env


def _truncate(data: bytes, max_bytes: int) -> str:
    if len(data) <= max_bytes:
        return data.decode("utf-8", errors="replace")
    head = data[:max_bytes]
    return head.decode("utf-8", errors="replace") + _TRUNCATION_NOTICE


def _kill_process_group(proc: subprocess.Popen) -> None:
    """Kill the whole process group (not just ``proc`` itself) so a test
    runner's child processes (workers, watchers) don't survive a timeout."""
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGKILL)


#: Commands that fetch dependencies and so need the network inside a container.
#: Everything else -- tests, typecheckers, builds, the app itself -- runs with
#: no network at all.
_NETWORK_COMMANDS = {
    "npm": {"install", "ci", "i", "add", "update"},
    "yarn": {"install", "add", "up", "upgrade", ""},
    "pnpm": {"install", "i", "add", "update", "fetch"},
    "bun": {"install", "add"},
    "corepack": {"enable", "prepare", "install"},
    "pip": {"install", "download"},
    "uv": {"sync", "pip", "lock"},
    "poetry": {"install", "lock", "update"},
    "pipenv": {"install", "lock", "sync"},
    "bundle": {"install", "lock", "update"},
    "bundler": {"install", "lock", "update"},
    "gem": {"install"},
    "go": {"mod", "get"},
}


def needs_network(argv: tuple[str, ...]) -> bool:
    """Whether a sandboxed command is a dependency fetch."""
    words = [Path(a).name for a in argv]
    for i, word in enumerate(words):
        if word in ("python", "python3") or word.startswith("python3."):
            continue
        if word == "-m":
            continue
        if word in _NETWORK_COMMANDS:
            sub = next((w for w in words[i + 1 :] if not w.startswith("-")), "")
            return sub in _NETWORK_COMMANDS[word]
        if not word.startswith("-"):
            return False
    return False


def container_argv(
    argv: tuple[str, ...],
    *,
    cwd: Path,
    env: dict[str, str],
    image: str,
    runtime: str,
    mount: Path,
    timeout: float,
    name: str = "",
) -> tuple[str, ...]:
    """Wrap ``argv`` in a locked-down, throwaway container.

    The job directory is mounted at the same absolute path, so paths depfix
    computed on the host (a virtualenv's python, a lockfile) still resolve.
    Binaries outside it are called by name and come from the image.
    """
    name = name or f"depfix-sandbox-{uuid.uuid4().hex[:12]}"
    mount = mount.resolve()
    cwd = cwd.resolve()
    if not cwd.is_relative_to(mount):
        mount = cwd
    program = argv[0]
    if Path(program).is_absolute() and not Path(program).resolve().is_relative_to(mount):
        program = Path(program).name
    wrapped = [
        runtime,
        "run",
        "--rm",
        "--init",
        f"--name={name}",
        f"--network={'bridge' if needs_network(argv) else 'none'}",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=512",
        "--memory=4g",
        "--cpus=2",
        f"--stop-timeout={max(1, int(timeout))}",
        "--user",
        f"{os.getuid()}:{os.getgid()}" if hasattr(os, "getuid") else "1000:1000",
        "-v",
        f"{mount}:{mount}",
        "-w",
        str(cwd),
        "-e",
        f"HOME={mount}",
    ]
    for key, value in env.items():
        if key not in ("HOME", "PATH"):
            wrapped += ["-e", f"{key}={value}"]
    return (*wrapped, image, program, *argv[1:])


def run_sandboxed(
    argv: list[str] | tuple[str, ...],
    *,
    cwd: str | Path,
    timeout: float,
    extra_env: dict[str, str] | None = None,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    extra_allowlist: frozenset[str] | None = None,
    container_image: str = "",
    container_runtime: str = "docker",
) -> SandboxResult:
    """Run ``argv`` (a fixed arg list, never a shell string) inside ``cwd``
    with an allowlisted environment, killing the whole process group if it
    exceeds ``timeout`` seconds.

    ``extra_allowlist`` widens the pass-through env for one call -- how a
    non-npm ecosystem admits its own tooling vars (``VIRTUAL_ENV``,
    ``PIP_*``, ...; see ``EcosystemSpec.env_allowlist_extra``) without the
    base allowlist growing a union of every ecosystem's needs.

    If ``container_image`` (or ``SANDBOX_CONTAINER_IMAGE``) is set, the
    command runs in a throwaway container of that image instead (see
    :func:`container_argv`): no capabilities, no privilege escalation,
    resource limits, and no network unless it is a dependency install.
    """
    argv = tuple(argv)
    env = _sandboxed_env(extra_env, extra_allowlist)

    container_image = container_image or os.environ.get("SANDBOX_CONTAINER_IMAGE", "")
    container_name = ""
    if container_image:
        container_runtime = os.environ.get("SANDBOX_CONTAINER_RUNTIME", container_runtime)
        container_name = f"depfix-sandbox-{uuid.uuid4().hex[:12]}"
        argv = container_argv(
            argv,
            cwd=Path(cwd),
            env=env,
            image=container_image,
            runtime=container_runtime,
            mount=Path(os.environ.get("DEPFIX_SANDBOX_MOUNT") or cwd),
            timeout=timeout,
            name=container_name,
        )

    start = time.monotonic() * 1000.0
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd) if not container_image else None,
            env=env if not container_image else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,  # own process group, for killpg on timeout
        )
    except OSError as exc:
        return SandboxResult(
            argv=argv,
            exit_code=-1,
            stdout="",
            stderr="",
            duration_ms=time.monotonic() * 1000.0 - start,
            error=f"could not start {argv[0]}: {exc}",
        )

    try:
        raw_stdout, raw_stderr = proc.communicate(timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        if container_name:
            # Killing the CLI does not stop the container it started.
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(  # nosec B603 - fixed argv
                    [container_runtime, "kill", container_name],
                    capture_output=True,
                    timeout=30,
                )
        raw_stdout, raw_stderr = proc.communicate()
        timed_out = True

    duration_ms = time.monotonic() * 1000.0 - start
    return SandboxResult(
        argv=argv,
        exit_code=proc.returncode if proc.returncode is not None else -1,
        stdout=_truncate(raw_stdout, max_output_bytes),
        stderr=_truncate(raw_stderr, max_output_bytes),
        duration_ms=duration_ms,
        timed_out=timed_out,
    )
