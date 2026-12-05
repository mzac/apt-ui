"""
SSH Manager — async SSH command execution via asyncssh.

Design notes:
- No persistent connection pool. A fresh connection is opened per command.
  The fleet is small (~20 servers) and operations are infrequent (scheduled
  checks + manual upgrades), so connection overhead is negligible compared to
  the cost of maintaining and healing a pool.
- known_hosts=None (host key verification disabled). The app operates on a
  trusted private network and managing known_hosts across a dynamic fleet
  would add operational friction without meaningful security benefit in this
  deployment model. The private key provides one-way authentication assurance.

Authentication (in priority order):
1. SSH agent — set SSH_AUTH_SOCK to the agent socket path. The key never
   leaves the agent and can remain passphrase-protected.
2. Inline private key — set SSH_PRIVATE_KEY to the PEM content. The key must
   have no passphrase. Convenient for container deployments where an agent is
   not available.

Using root directly (instead of a sudoer account) is fully supported — just
set the server's username to "root". This avoids the need for passwordless
sudo configuration entirely.
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

import asyncssh

from backend.config import SSH_PRIVATE_KEY, SSH_AUTH_SOCK

if TYPE_CHECKING:
    from backend.models import Server

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT = 15  # seconds — give up connecting after this long

DEBIAN_FRONTEND = "DEBIAN_FRONTEND=noninteractive"

# What dpkg does when a package ships a new version of a config file the admin
# has modified. Without one of these, dpkg stops at an interactive
# "What would you like to do about it?" prompt that nobody can answer (issue #83).
CONFFILE_OPTS = {
    # Use the package's declared default answer; fall back to keeping the existing
    # file if there is no default. This is the safest choice for production servers.
    "confdef_confold": '-o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold"',
    # Always keep the locally-installed config file, even if the package ships a newer one.
    "confold": '-o Dpkg::Options::="--force-confold"',
    # Always take the new config file from the package, overwriting local changes.
    "confnew": '-o Dpkg::Options::="--force-confnew"',
}
DEFAULT_CONFFILE_ACTION = "confdef_confold"


def conffile_opts(action: str | None = None) -> str:
    """apt-get `-o Dpkg::Options::=...` flags for *action* (unknown → safe default).

    Every apt-get call that can install or upgrade a package must carry these,
    not just the full upgrade — `install`, `install --only-upgrade` and
    `install -f` hit the same conffile prompt.
    """
    return CONFFILE_OPTS.get(action or DEFAULT_CONFFILE_ACTION, CONFFILE_OPTS[DEFAULT_CONFFILE_ACTION])


def dpkg_conffile_opts(action: str | None = None) -> str:
    """The same conffile policy as conffile_opts(), in raw `dpkg` flag form."""
    return conffile_opts(action).replace('-o Dpkg::Options::=', '').replace('"', '')


def sudo_prefix(server: "Server") -> str:
    """Return 'sudo ' unless the SSH user is root."""
    return "" if server.username == "root" else "sudo "


def apt_prefix(server: "Server", binary: str = "apt-get") -> str:
    """Prefix that runs *binary* as root with DEBIAN_FRONTEND=noninteractive.

    `sudo VAR=value cmd` is rejected ("sorry, you are not allowed to set the
    following environment variables") unless the matching sudoers rule carries
    the SETENV tag. SETENV is implied by `ALL`, but *not* by a narrow rule like
    `NOPASSWD: /usr/bin/apt-get` — the setup documented in the README — so the
    variable cannot be assumed to get through. Probe sudo with the same binary
    and drop the variable when it is refused; apt still runs non-interactively
    thanks to `-y` and the --force-conf* dpkg options.

    Putting the assignment *before* sudo is not an alternative: env_reset strips
    it, so the variable silently never reaches apt.
    """
    if server.username == "root":
        return f"{DEBIAN_FRONTEND} "
    probe = f"sudo -n {DEBIAN_FRONTEND} {binary} --version >/dev/null 2>&1"
    return f"sudo $({probe} && echo {DEBIAN_FRONTEND}) "


# apt, dpkg and coreutils translate their output, and apt-ui parses that output
# (`[upgradable from: …]`, "The following NEW packages…", dpkg's conffile-prompt
# error, …). A host with LANG=de_DE.UTF-8 printed `[aktualisierbar von: …]`, the
# parser matched nothing and the check reported "No pending updates" (issue #108).
# LC_ALL=C overrides LANG/LC_* and makes gettext ignore LANGUAGE. It survives
# `sudo` with env_reset because LC_* are in sudo's built-in env_check list (kept
# when the value contains no '/' or '%'), so no SETENV tag is needed.
# `export` rather than a `VAR=… cmd` assignment, so it covers every command of a
# compound line (`a && b`, `$(probe)`, pipes).
C_LOCALE_PREFIX = "export LC_ALL=C; "


def _localized(command: str, c_locale: bool) -> str:
    return C_LOCALE_PREFIX + command if c_locale else command


@dataclass
class CommandResult:
    stdout: str
    stderr: str
    exit_code: int

    @property
    def success(self) -> bool:
        return self.exit_code == 0


def _load_private_key() -> asyncssh.SSHKey | None:
    """Parse the SSH private key from the SSH_PRIVATE_KEY env var."""
    if not SSH_PRIVATE_KEY:
        return None
    try:
        return asyncssh.import_private_key(SSH_PRIVATE_KEY)
    except Exception as exc:
        logger.error("Failed to parse SSH_PRIVATE_KEY: %s", exc)
        return None


def _connect_options(server: "Server") -> dict:
    """
    Build asyncssh connection keyword arguments for a server.

    Auth priority:
      1. Per-server encrypted key (ssh_private_key_enc column) — overrides everything.
      2. SSH agent (SSH_AUTH_SOCK env var).
      3. Global inline key (SSH_PRIVATE_KEY env var).
    """
    opts: dict = {
        "host": server.hostname,
        "port": server.ssh_port,
        "username": server.username,
        "known_hosts": None,  # see module docstring
        "connect_timeout": CONNECT_TIMEOUT,
    }

    # 1. Per-server key stored encrypted in the DB
    if getattr(server, "ssh_private_key_enc", None):
        try:
            from backend.crypto import decrypt
            pem = decrypt(server.ssh_private_key_enc)
            key = asyncssh.import_private_key(pem)
            opts["client_keys"] = [key]
            return opts
        except Exception as exc:
            logger.error(
                "Failed to load per-server SSH key for %s: %s — falling back to global auth",
                server.hostname, exc,
            )

    # 2. SSH agent
    if SSH_AUTH_SOCK:
        opts["agent_path"] = SSH_AUTH_SOCK
        opts["client_keys"] = []
        return opts

    # 3. Global inline key
    key = _load_private_key()
    if key:
        opts["client_keys"] = [key]
    else:
        logger.warning(
            "No SSH auth configured for %s — connection will fail", server.hostname
        )
        opts["client_keys"] = []

    return opts


async def run_command(
    server: "Server",
    command: str,
    timeout: int = 60,
    c_locale: bool = True,
) -> CommandResult:
    """
    Open a fresh SSH connection, run *command*, return a CommandResult.

    *command* runs under LC_ALL=C (see C_LOCALE_PREFIX) so its output is the
    untranslated text apt-ui's parsers expect. Pass ``c_locale=False`` only for
    a command written by a person whose output nobody parses (hooks, the fleet
    command runner), so it keeps the host's own locale.

    Never raises — connection errors are captured as a non-zero exit_code
    with the error text in stderr.
    """
    import time
    start = time.time()
    cr: CommandResult
    try:
        async with asyncssh.connect(**_connect_options(server)) as conn:
            result = await asyncio.wait_for(
                # stdin=DEVNULL: nothing can answer an interactive prompt over
                # this channel, so hand it EOF — dpkg/debconf then fail (or take
                # the default) at once instead of hanging until the timeout.
                conn.run(_localized(command, c_locale), check=False, stdin=asyncssh.DEVNULL),
                timeout=timeout,
            )
        cr = CommandResult(
            stdout=result.stdout or "",
            stderr=result.stderr or "",
            exit_code=result.exit_status if result.exit_status is not None else 1,
        )
    except asyncio.TimeoutError:
        msg = f"Command timed out after {timeout}s"
        logger.warning("Server %s — %s", server.hostname, msg)
        cr = CommandResult(stdout="", stderr=msg, exit_code=124)
    except asyncssh.DisconnectError as exc:
        msg = f"SSH disconnected: {exc}"
        logger.warning("Server %s — %s", server.hostname, msg)
        cr = CommandResult(stdout="", stderr=msg, exit_code=255)
    except (asyncssh.ConnectionLost, OSError) as exc:
        msg = f"Connection failed: {exc}"
        logger.warning("Server %s — %s", server.hostname, msg)
        cr = CommandResult(stdout="", stderr=msg, exit_code=255)
    except Exception as exc:
        msg = f"Unexpected SSH error: {exc}"
        logger.exception("Server %s — %s", server.hostname, msg)
        cr = CommandResult(stdout="", stderr=msg, exit_code=255)

    # Audit log (issue #30) — fire-and-forget, never blocks the caller
    duration_ms = int((time.time() - start) * 1000)
    asyncio.create_task(_audit_log(server.id, command, cr, duration_ms))
    return cr


async def _audit_log(server_id: int, command: str, result: "CommandResult", duration_ms: int):
    """Append an SSH audit-log entry. Best-effort; failures are silent."""
    try:
        from backend.database import AsyncSessionLocal
        from backend.models import SshAuditLog
        from backend.actor import get_actor
        excerpt = ((result.stdout or "") + (result.stderr or ""))[:4096]
        async with AsyncSessionLocal() as db:
            db.add(SshAuditLog(
                server_id=server_id,
                command=command[:8192],
                exit_code=result.exit_code,
                output_excerpt=excerpt or None,
                duration_ms=duration_ms,
                initiated_by=get_actor(),
            ))
            await db.commit()
    except Exception as exc:
        logger.debug("SSH audit log write failed: %s", exc)


async def run_command_stream(
    server: "Server",
    command: str,
    send_fn,
    timeout: int = 3600,
    c_locale: bool = True,
) -> CommandResult:
    """
    Run *command* and stream stdout/stderr over a WebSocket in real time.

    Runs under LC_ALL=C unless ``c_locale=False`` — see run_command().

    *send_fn* is an async callable that accepts a JSON-serialisable dict,
    e.g.:  await send_fn({"type": "output", "data": line})

    Returns a CommandResult with accumulated stdout/stderr.
    """
    stdout_buf: list[str] = []
    stderr_buf: list[str] = []

    async def _drain_reader(reader, is_stderr: bool):
        async for line in reader:
            text = line if isinstance(line, str) else line.decode("utf-8", errors="replace")
            if is_stderr:
                stderr_buf.append(text)
            else:
                stdout_buf.append(text)
            await send_fn({"type": "output", "data": text})

    try:
        async with asyncssh.connect(**_connect_options(server)) as conn:
            async with conn.create_process(
                _localized(command, c_locale),
                stderr=asyncssh.STDOUT,  # merge stderr into stdout for terminal feel
                # No one can type into this stream. An open-but-silent stdin made
                # an unexpected prompt (e.g. dpkg's conffile question, issue #83)
                # hang for the whole timeout; EOF makes it fail fast and visibly.
                stdin=asyncssh.DEVNULL,
            ) as process:
                await asyncio.wait_for(
                    _drain_reader(process.stdout, is_stderr=False),
                    timeout=timeout,
                )
                await process.wait_closed()
                exit_code = process.exit_status if process.exit_status is not None else 1

        return CommandResult(
            stdout="".join(stdout_buf),
            stderr="".join(stderr_buf),
            exit_code=exit_code,
        )

    except asyncio.TimeoutError:
        msg = f"Command timed out after {timeout}s"
        await send_fn({"type": "error", "data": msg})
        return CommandResult(stdout="".join(stdout_buf), stderr=msg, exit_code=124)
    except Exception as exc:
        msg = f"SSH error: {exc}"
        await send_fn({"type": "error", "data": msg})
        logger.warning("Server %s stream error — %s", server.hostname, msg)
        return CommandResult(stdout="".join(stdout_buf), stderr=msg, exit_code=255)


async def test_connection(server: "Server") -> CommandResult:
    """Quick connectivity test — runs `echo ok` and returns the result."""
    return await run_command(server, "echo ok", timeout=CONNECT_TIMEOUT)
