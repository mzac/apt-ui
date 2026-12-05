"""
Upgrade execution — runs apt-get upgrade/dist-upgrade over SSH with live WebSocket streaming.

Prerequisites on remote servers:
  - The SSH user must have passwordless sudo configured.
    Example /etc/sudoers.d/apt-ui:
      deploy ALL=(ALL) NOPASSWD: /usr/bin/apt-get

    Adding the SETENV tag lets apt-ui pass DEBIAN_FRONTEND=noninteractive through
    sudo, which suppresses debconf prompts during the upgrade:
      deploy ALL=(ALL) NOPASSWD:SETENV: /usr/bin/apt-get
    Without it the upgrade still runs — see ssh_manager.apt_prefix().
"""

import asyncio
import ipaddress
import json
import logging
import re
import socket
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy import select

from backend.models import Server, UpdateCheck, UpdateHistory, ScheduleConfig
from backend.ssh_manager import (
    CONFFILE_OPTS, DEFAULT_CONFFILE_ACTION, apt_prefix, conffile_opts, run_command,
    run_command_stream, sudo_prefix,
)
from backend.update_checker import check_server
from backend.actor import get_actor

logger = logging.getLogger(__name__)

# In-memory lock per server_id to prevent concurrent upgrades on the same host
_upgrade_locks: dict[int, asyncio.Lock] = {}
# Tracks server IDs with an upgrade in progress for fail-fast detection.
# Using a set alongside the lock avoids the check-then-acquire race where two
# requests could both see lock.locked()==False and queue serially.
_upgrade_running: set[int] = set()


def _get_lock(server_id: int) -> asyncio.Lock:
    return _upgrade_locks.setdefault(server_id, asyncio.Lock())


# Debian/Ubuntu package names must start with an alphanumeric and contain only
# lowercase letters, digits, and `.+-`. Anchored to prevent shell metacharacters.
# Always test with .fullmatch(): with .match(), `$` also matches *before* a
# trailing newline, so "vim\n" passed validation and — since names are joined
# into one command line — split it into extra shell commands.
_PACKAGE_NAME_RE = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9.+\-]*')

# The only apt-get verbs an upgrade may run. `action` reaches this module from
# request bodies and from persisted rollout steps, and is interpolated into the
# command line, so it is checked here at the single choke point rather than
# trusting every caller to have done it.
UPGRADE_ACTIONS = ("upgrade", "dist-upgrade")


def validate_upgrade_action(action: str) -> str:
    if action not in UPGRADE_ACTIONS:
        raise ValueError(f"Invalid upgrade action: {action!r}")
    return action


async def _load_hooks(server_id: int, phase: str, db: AsyncSession):
    """Return enabled hooks (global + per-server) for *phase*, ordered by sort_order.

    Issue #29 — global hooks (server_id=NULL) run on every server; per-server
    hooks add to that. They run sequentially in sort_order, with global hooks
    interleaved by sort_order.
    """
    from backend.models import UpgradeHook
    res = await db.execute(
        select(UpgradeHook).where(
            UpgradeHook.enabled == True,
            UpgradeHook.phase == phase,
            (UpgradeHook.server_id == server_id) | (UpgradeHook.server_id.is_(None)),
        ).order_by(UpgradeHook.sort_order, UpgradeHook.id)
    )
    return list(res.scalars().all())


# Cloud metadata services that are *not* in a link-local range (those are
# covered by is_link_local below: 169.254.169.254 for AWS/GCP/Azure/DO/OpenStack,
# 169.254.170.2 for ECS task credentials, fe80::/10).
_HOOK_BLOCKED_IPS = frozenset(ipaddress.ip_address(a) for a in (
    "100.100.100.200",   # Alibaba Cloud
    "192.0.0.192",       # Oracle Cloud (classic)
    "fd00:ec2::254",     # AWS IMDS over IPv6
    "fd20:ce::254",      # GCP metadata over IPv6
))


def hook_ip_block_reason(ip_text: str) -> str | None:
    """Why an http hook may not connect to this address, or None if it may.

    Private (RFC 1918) and loopback targets are deliberately allowed: the whole
    point of an http hook is to poke a load balancer or alert silencer on the
    same LAN. What is refused is the address space that hands out credentials
    — link-local and the cloud metadata endpoints — plus addresses that are
    never a legitimate destination.
    """
    try:
        ip = ipaddress.ip_address(ip_text.split("%", 1)[0])  # drop any IPv6 zone id
    except ValueError:
        return "unparseable address"
    # Unwrap v4-in-v6 forms so ::ffff:169.254.169.254 doesn't slip through.
    if ip.version == 6:
        ip = ip.ipv4_mapped or ip.sixtofour or ip
    if ip.is_link_local or ip in _HOOK_BLOCKED_IPS:
        return f"{ip} is a link-local / cloud metadata address"
    if ip.is_unspecified or ip.is_multicast:
        return f"{ip} is not a valid destination"
    return None


async def _resolve_hook_target(hostname: str) -> tuple[str | None, str]:
    """Resolve an http hook's host and vet *every* address it maps to.

    Returns (ip_to_connect_to, "") or (None, reason). The old filter compared
    the hostname string against two literals, so any other name or encoding
    pointing at the metadata service (a DNS record, `169.254.169.254.nip.io`,
    decimal `2852039166`, `[::ffff:a9fe:a9fe]`) walked straight past it.
    """
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            hostname, None, type=socket.SOCK_STREAM,
        )
    except (socket.gaierror, UnicodeError):
        return None, "hostname could not be resolved"
    addrs = list(dict.fromkeys(info[4][0] for info in infos))
    if not addrs:
        return None, "hostname could not be resolved"
    for addr in addrs:
        reason = hook_ip_block_reason(addr)
        if reason:
            return None, reason
    return addrs[0].split("%", 1)[0], ""


async def _run_hook(server: Server, hook, send_fn) -> int:
    """Execute a pre/post hook. Returns an exit code (0 = success).

    'shell' hooks run over SSH (default). 'http' hooks POST a small JSON payload to
    the URL in hook.command — useful for draining a load balancer or silencing alerts
    from apt-ui itself (the box being patched is about to reboot). issue #62.
    """
    if getattr(hook, "hook_type", "shell") == "http":
        import httpx
        from urllib.parse import urlparse
        url = (hook.command or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            if send_fn:
                await send_fn({"type": "output", "data": f"  http hook '{hook.name}': invalid URL\n"})
            return 1
        try:
            port = parsed.port
        except ValueError:
            port = -1
        pinned_ip, reason = (None, "invalid port") if port == -1 else await _resolve_hook_target(parsed.hostname)
        if pinned_ip is None:
            if send_fn:
                await send_fn({"type": "output", "data": f"  http hook '{hook.name}': blocked — {reason}\n"})
            return 1
        try:
            # Connect to the address that was just vetted rather than letting
            # httpx resolve the name a second time (DNS rebinding). The original
            # name still goes out as Host and as the TLS SNI / certificate name.
            # Redirects are not followed (httpx default), so a 30x can't bounce
            # the request to a blocked address either.
            host_header = parsed.hostname if ":" not in parsed.hostname else f"[{parsed.hostname}]"
            if port:
                host_header = f"{host_header}:{port}"
            pinned_url = httpx.URL(url).copy_with(host=pinned_ip)
            async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
                resp = await client.post(
                    pinned_url,
                    headers={"Host": host_header},
                    extensions={"sni_hostname": parsed.hostname},
                    json={
                        "hook": hook.name, "phase": hook.phase,
                        "server": server.name, "hostname": server.hostname,
                    },
                )
            if send_fn:
                await send_fn({"type": "output", "data": f"  http hook '{hook.name}' → {resp.status_code}\n"})
            return 0 if resp.is_success else 1
        except Exception as exc:
            if send_fn:
                await send_fn({"type": "output", "data": f"  http hook '{hook.name}' failed: {exc}\n"})
            return 1
    # A person's own script: keep the host's locale (nothing parses its output).
    hr = await run_command_stream(server, hook.command, send_fn, timeout=600, c_locale=False)
    return hr.exit_code


# stdin is closed on every SSH command, so a prompt apt-ui didn't pre-answer
# makes dpkg bail with one of these instead of hanging (issue #83).
_PROMPT_EOF_RE = re.compile(r"end of file on stdin at conffile prompt|EOF on stdin at conffile prompt", re.I)
_PROMPT_EOF_MSG = (
    "dpkg stopped at an interactive config-file prompt. Choose a 'Config file handling' "
    "policy in Settings → Preferences → Upgrade Behaviour, then run the upgrade again (or resolve it with "
    "`sudo dpkg --configure -a` on the host)."
)


def _validate_package_names(packages: list[str]) -> list[str]:
    """Return *packages* unchanged if all names are valid; raise ValueError otherwise.

    Used to guard against shell injection when package names are interpolated
    into apt-get commands. Invalid names include any with shell metacharacters
    (spaces, semicolons, quotes, etc.).
    """
    invalid = [p for p in packages if not isinstance(p, str) or not _PACKAGE_NAME_RE.fullmatch(p)]
    if invalid:
        raise ValueError(f"Invalid package name(s): {', '.join(invalid[:5])}")
    return packages


def _build_upgrade_command(server, action: str, allow_phased: bool, conffile_action: str = "confdef_confold") -> str:
    validate_upgrade_action(action)
    base = f"{apt_prefix(server)}apt-get {action} -y {conffile_opts(conffile_action)}"
    if allow_phased:
        base += " -o APT::Get::Always-Include-Phased-Updates=true"
    return base


async def resolve_conffile_action(db: AsyncSession, requested: str | None) -> str:
    """The conffile policy an upgrade should use: *requested* if it is a known
    policy, else the one configured in Settings → Schedule, else the default.

    The manual Upgrade / Upgrade All buttons, the REST endpoints and /api/v1
    send no policy, and used to fall back to the built-in default while the
    scheduled auto-upgrade honoured the setting — so with `confnew`
    configured, a manual upgrade kept modified config files that the
    scheduled one replaced. Resolving it here gives every path the setting.
    """
    if requested in CONFFILE_OPTS:
        return requested
    cfg = (await db.execute(select(ScheduleConfig).where(ScheduleConfig.id == 1))).scalar_one_or_none()
    configured = cfg.conffile_action if cfg else None
    return configured if configured in CONFFILE_OPTS else DEFAULT_CONFFILE_ACTION


# The builders below are shared by the code that runs a command and the
# read-only "Commands" preview on the server page (issue #110), so the preview
# always shows what would really run. Package names are validated here; only
# the preview passes `_placeholder=True` to print a "<package> …" stand-in.

def build_selective_command(server, packages: list[str], allow_phased: bool = False,
                            conffile_action: str = "confdef_confold", *,
                            _placeholder: bool = False) -> str:
    """`apt-get install --only-upgrade` for *packages*."""
    pkg_list = "<package> …" if _placeholder else " ".join(_validate_package_names(packages))
    cmd = f"{apt_prefix(server)}apt-get install --only-upgrade -y {conffile_opts(conffile_action)} {pkg_list}"
    if allow_phased:
        cmd += " -o APT::Get::Always-Include-Phased-Updates=true"
    return cmd


def build_autoremove_command(server, packages: list[str] | None = None, *,
                             _placeholder: bool = False) -> str:
    """`apt-get autoremove`, or `apt-get remove` of the given *packages*."""
    if packages or _placeholder:
        pkg_list = "<package> …" if _placeholder else " ".join(_validate_package_names(packages))
        return f"{apt_prefix(server)}apt-get remove -y {conffile_opts()} {pkg_list}"
    return f"{apt_prefix(server)}apt-get autoremove -y {conffile_opts()}"


async def _skip_if_readonly_root(
    server: Server, db: AsyncSession, action: str, allow_phased: bool, initiated_by: str | None, send_fn,
) -> UpdateHistory | None:
    """Last-line guard for a read-only / overlay root (issue #86).

    The entry points (WebSockets, REST, /api/v1, auto-upgrade) refuse these hosts
    up front; this catches work that was planned earlier and runs later — rollout
    rings and window-queued upgrades — against a host that has since been
    detected as read-only. Recorded as 'skipped' (not 'error') so it doesn't
    fail a rollout ring or fire failure notifications on every run.
    """
    from backend.fs_guard import root_fs_block_reason
    block = await root_fs_block_reason(db, server)
    if block is None:
        return None
    msg = f"Skipped — {block}."
    if send_fn:
        await send_fn({"type": "skipped", "data": msg})
    history = UpdateHistory(
        server_id=server.id,
        started_at=datetime.utcnow(),
        completed_at=datetime.utcnow(),
        status="skipped",
        action=action,
        phased_updates=allow_phased,
        log_output=msg,
        initiated_by=(initiated_by or get_actor()),
    )
    db.add(history)
    await db.commit()
    await db.refresh(history)
    logger.info("Skipping %s on %s: %s", action, server.name, block)
    return history


async def upgrade_server(
    server: Server,
    db: AsyncSession,
    action: str = "upgrade",
    allow_phased: bool = False,
    conffile_action: str | None = None,  # None → the configured policy
    initiated_by: str | None = None,
    send_fn=None,
    skip_notify: bool = False,
    run_apt_update: bool = False,
    reboot_if_required: bool = False,
) -> UpdateHistory:
    """
    Run apt-get upgrade (or dist-upgrade) on *server*.

    If *send_fn* is provided, streams output over WebSocket in real time.
    Always creates an UpdateHistory record.
    """
    validate_upgrade_action(action)
    conffile_action = await resolve_conffile_action(db, conffile_action)
    skipped = await _skip_if_readonly_root(server, db, action, allow_phased, initiated_by, send_fn)
    if skipped is not None:
        return skipped
    lock = _get_lock(server.id)
    # Fail fast (atomic in single-threaded asyncio: no await between check and add)
    if server.id in _upgrade_running:
        msg = f"An upgrade is already running on {server.name}"
        if send_fn:
            await send_fn({"type": "error", "data": msg})
        history = UpdateHistory(
            server_id=server.id,
            started_at=datetime.utcnow(),
            completed_at=datetime.utcnow(),
            status="error",
            action=action,
            phased_updates=allow_phased,
            log_output=msg,
            initiated_by=(initiated_by or get_actor()),
        )
        db.add(history)
        await db.commit()
        await db.refresh(history)
        return history
    _upgrade_running.add(server.id)

    try:
        async with lock:
            history = UpdateHistory(
                server_id=server.id,
                started_at=datetime.utcnow(),
                status="running",
                action=action,
                phased_updates=allow_phased,
                initiated_by=(initiated_by or get_actor()),
            )
            db.add(history)
            await db.commit()
            await db.refresh(history)

            log_chunks: list[str] = []

            async def _send(msg: dict):
                line = msg.get("data", "")
                log_chunks.append(line)
                if send_fn:
                    await send_fn(msg)

            try:
                # Step 0: pre-upgrade hooks (issue #29)
                pre_hooks = await _load_hooks(server.id, "pre", db)
                if pre_hooks:
                    for hook in pre_hooks:
                        if send_fn:
                            await send_fn({"type": "output", "data": f"\n→ pre-hook: {hook.name}\n"})
                        rc = await _run_hook(server, hook, _send)
                        if rc != 0:
                            raise RuntimeError(f"Pre-hook '{hook.name}' failed (exit {rc}); aborting upgrade")

                # Step 0.5: pre-upgrade snapshot (issue #62) — timeshift restore point
                _cfg = (await db.execute(select(ScheduleConfig).where(ScheduleConfig.id == 1))).scalar_one_or_none()
                if _cfg and getattr(_cfg, "snapshot_before_upgrade", False):
                    snap = await _create_pre_upgrade_snapshot(server, _send)
                    if snap:
                        history.snapshot_name = snap
                        await db.commit()

                # Step 1: apt-get update (optional, controlled by preferences)
                if run_apt_update:
                    if send_fn:
                        await send_fn({"type": "status", "data": "running_update"})
                    update_cmd = f"{sudo_prefix(server)}apt-get update -q"
                    if send_fn:
                        update_result = await run_command_stream(server, update_cmd, _send)
                    else:
                        update_result = await run_command(server, update_cmd, timeout=120)
                        log_chunks.append(update_result.stdout)
                        log_chunks.append(update_result.stderr)
                    if update_result.exit_code == 255:
                        raise RuntimeError(update_result.stderr or "SSH connection failed")

                # Step 2: apt-get upgrade / dist-upgrade
                upgrade_cmd = _build_upgrade_command(server, action, allow_phased, conffile_action)
                if send_fn:
                    await send_fn({"type": "status", "data": "running_upgrade"})
                    upgrade_result = await run_command_stream(server, upgrade_cmd, _send, timeout=3600)
                else:
                    upgrade_result = await run_command(server, upgrade_cmd, timeout=3600)
                    log_chunks.append(upgrade_result.stdout)
                    log_chunks.append(upgrade_result.stderr)

                # Check for common error conditions
                combined_output = "".join(log_chunks)
                if "sudo: a password is required" in combined_output:
                    raise RuntimeError(
                        "Sudo requires a password. Configure passwordless sudo for this user."
                    )
                if _PROMPT_EOF_RE.search(combined_output):
                    raise RuntimeError(_PROMPT_EOF_MSG)
                if "Could not get lock" in combined_output:
                    raise RuntimeError(
                        "apt lock is held by another process. Try again later."
                    )

                success = upgrade_result.exit_code == 0

                # Parse upgraded package list from output and enrich with version info
                pkg_names = _parse_upgraded_packages(combined_output)
                packages_upgraded = await _enrich_packages_with_versions(pkg_names, server.id, db)

                history.completed_at = datetime.utcnow()
                history.status = "success" if success else "error"
                history.packages_upgraded = json.dumps(packages_upgraded)
                history.log_output = combined_output[:1_000_000]

                if send_fn:
                    await send_fn({
                        "type": "complete",
                        "data": {
                            "success": success,
                            "packages_upgraded": len(packages_upgraded),
                        },
                    })

            except Exception as exc:
                error_msg = str(exc)
                history.completed_at = datetime.utcnow()
                history.status = "error"
                history.log_output = ("".join(log_chunks) + f"\n\nError: {error_msg}")[:1_000_000]
                if send_fn:
                    await send_fn({"type": "error", "data": error_msg})
                logger.error("Upgrade failed on %s: %s", server.name, error_msg)
            finally:
                # Post-upgrade hooks always run, success or failure (issue #29)
                try:
                    post_hooks = await _load_hooks(server.id, "post", db)
                    for hook in post_hooks:
                        if send_fn:
                            await send_fn({"type": "output", "data": f"\n→ post-hook: {hook.name}\n"})
                        try:
                            await _run_hook(server, hook, _send)
                        except Exception as hexc:
                            logger.warning("Post-hook '%s' on %s raised: %s", hook.name, server.name, hexc)
                            if send_fn:
                                await send_fn({"type": "output", "data": f"  (post-hook error: {hexc})\n"})
                except Exception as exc:
                    logger.warning("Loading post-hooks failed on %s: %s", server.name, exc)
                history.log_output = "".join(log_chunks)[:1_000_000]
                await db.commit()
                await db.refresh(history)

            # Auto-reboot if requested AND upgrade succeeded AND reboot is required
            rebooted = False
            if reboot_if_required and history.status == "success":
                try:
                    rb_check = await run_command(
                        server,
                        "test -f /var/run/reboot-required && echo yes || echo no",
                        timeout=10,
                    )
                    if rb_check.stdout.strip() == "yes":
                        if send_fn:
                            await send_fn({"type": "status", "data": "rebooting"})
                        # Schedule reboot in 1 minute so the SSH command can return cleanly
                        await run_command(
                            server,
                            f"{sudo_prefix(server)}shutdown -r +1 'apt-ui auto-reboot after upgrade'",
                            timeout=10,
                        )
                        rebooted = True
                        # Schedule the post-reboot check job
                        try:
                            from backend.scheduler import schedule_reboot_check
                            schedule_reboot_check(server.id, delay_seconds=120)
                        except Exception as exc:
                            logger.warning("Could not schedule post-reboot check for %s: %s", server.name, exc)
                        if send_fn:
                            await send_fn({
                                "type": "output",
                                "data": "\n→ Server is rebooting (apt-ui auto-reboot). Re-check will run automatically.\n",
                            })
                except Exception as exc:
                    logger.warning("Auto-reboot failed on %s: %s", server.name, exc)

            # Re-check updates after upgrade — skip if we rebooted, the scheduled check handles it
            if not rebooted:
                try:
                    await check_server(server, db)
                except Exception as exc:
                    logger.warning("Post-upgrade check failed on %s: %s", server.name, exc)

            # Fire notifications (suppressed when called from upgrade-all batch)
            if not skip_notify:
                try:
                    from backend.database import AsyncSessionLocal
                    from backend.models import NotificationConfig
                    from backend.notifier import notify_upgrade_complete

                    async with AsyncSessionLocal() as ndb:
                        cfg_res = await ndb.execute(select(NotificationConfig).where(NotificationConfig.id == 1))
                        cfg = cfg_res.scalar_one_or_none()
                        if cfg:
                            await notify_upgrade_complete(cfg, server, history)
                except Exception as exc:
                    logger.warning("Upgrade notification failed: %s", exc)

            return history
    finally:
        _upgrade_running.discard(server.id)


async def upgrade_packages_selective(
    server: Server,
    db: AsyncSession,
    packages: list[str],
    allow_phased: bool = False,
    initiated_by: str | None = None,
    send_fn=None,
    run_apt_update: bool = False,
    conffile_action: str | None = None,  # None → the configured policy
) -> UpdateHistory:
    """
    Upgrade only the specified *packages* using apt-get install --only-upgrade.
    Uses the same lock, history, and notification machinery as upgrade_server.
    """
    if not packages:
        raise ValueError("No packages specified")
    # Validate package names to prevent shell injection (CWE-78)
    _validate_package_names(packages)
    conffile_action = await resolve_conffile_action(db, conffile_action)

    skipped = await _skip_if_readonly_root(server, db, "selective", allow_phased, initiated_by, send_fn)
    if skipped is not None:
        return skipped
    lock = _get_lock(server.id)
    if server.id in _upgrade_running:
        msg = f"An upgrade is already running on {server.name}"
        if send_fn:
            await send_fn({"type": "error", "data": msg})
        history = UpdateHistory(
            server_id=server.id,
            started_at=datetime.utcnow(),
            completed_at=datetime.utcnow(),
            status="error",
            action="selective",
            phased_updates=allow_phased,
            log_output=msg,
            initiated_by=(initiated_by or get_actor()),
        )
        db.add(history)
        await db.commit()
        await db.refresh(history)
        return history
    _upgrade_running.add(server.id)

    try:
        async with lock:
            history = UpdateHistory(
                server_id=server.id,
                started_at=datetime.utcnow(),
                status="running",
                action="selective",
                phased_updates=allow_phased,
                initiated_by=(initiated_by or get_actor()),
            )
            db.add(history)
            await db.commit()
            await db.refresh(history)

            log_chunks: list[str] = []

            async def _send(msg: dict):
                log_chunks.append(msg.get("data", ""))
                if send_fn:
                    await send_fn(msg)

            try:
                if run_apt_update:
                    if send_fn:
                        await send_fn({"type": "status", "data": "running_update"})
                    update_result = await run_command_stream(server, f"{sudo_prefix(server)}apt-get update -q", _send)
                    if update_result.exit_code == 255:
                        raise RuntimeError(update_result.stderr or "SSH connection failed")

                cmd = build_selective_command(server, packages, allow_phased, conffile_action)

                if send_fn:
                    await send_fn({"type": "status", "data": "running_upgrade"})

                upgrade_result = await run_command_stream(server, cmd, _send, timeout=3600)

                combined_output = "".join(log_chunks)
                if "sudo: a password is required" in combined_output:
                    raise RuntimeError("Sudo requires a password. Configure passwordless sudo for this user.")
                if _PROMPT_EOF_RE.search(combined_output):
                    raise RuntimeError(_PROMPT_EOF_MSG)
                if "Could not get lock" in combined_output:
                    raise RuntimeError("apt lock is held by another process. Try again later.")

                success = upgrade_result.exit_code == 0
                pkg_names = _parse_upgraded_packages(combined_output)
                packages_upgraded = await _enrich_packages_with_versions(pkg_names, server.id, db)

                history.completed_at = datetime.utcnow()
                history.status = "success" if success else "error"
                history.packages_upgraded = json.dumps(packages_upgraded)
                history.log_output = combined_output[:1_000_000]

                if send_fn:
                    await send_fn({
                        "type": "complete",
                        "data": {"success": success, "packages_upgraded": len(packages_upgraded)},
                    })

            except Exception as exc:
                error_msg = str(exc)
                history.completed_at = datetime.utcnow()
                history.status = "error"
                history.log_output = ("".join(log_chunks) + f"\n\nError: {error_msg}")[:1_000_000]
                if send_fn:
                    await send_fn({"type": "error", "data": error_msg})
                logger.error("Selective upgrade failed on %s: %s", server.name, error_msg)
            finally:
                await db.commit()
                await db.refresh(history)

            try:
                await check_server(server, db)
            except Exception as exc:
                logger.warning("Post-upgrade check failed on %s: %s", server.name, exc)

            try:
                from backend.database import AsyncSessionLocal
                from backend.models import NotificationConfig
                from backend.notifier import notify_upgrade_complete

                async with AsyncSessionLocal() as ndb:
                    cfg_res = await ndb.execute(select(NotificationConfig).where(NotificationConfig.id == 1))
                    cfg = cfg_res.scalar_one_or_none()
                    if cfg:
                        await notify_upgrade_complete(cfg, server, history)
            except Exception as exc:
                logger.warning("Upgrade notification failed: %s", exc)

            return history
    finally:
        _upgrade_running.discard(server.id)


async def run_autoremove(
    server: Server,
    db: AsyncSession,
    packages: list[str] | None = None,
    initiated_by: str | None = None,
    send_fn=None,
) -> UpdateHistory:
    """
    Run apt-get autoremove (all) or apt-get remove (specific packages).
    Uses the same lock and history machinery as upgrade_server.
    packages=None means remove all autoremovable packages.
    """
    # Validate package names to prevent shell injection (CWE-78)
    if packages:
        _validate_package_names(packages)

    skipped = await _skip_if_readonly_root(server, db, "autoremove", False, initiated_by, send_fn)
    if skipped is not None:
        return skipped
    lock = _get_lock(server.id)
    if server.id in _upgrade_running:
        msg = f"An upgrade is already running on {server.name}"
        if send_fn:
            await send_fn({"type": "error", "data": msg})
        history = UpdateHistory(
            server_id=server.id,
            started_at=datetime.utcnow(),
            completed_at=datetime.utcnow(),
            status="error",
            action="autoremove",
            phased_updates=False,
            log_output=msg,
            initiated_by=(initiated_by or get_actor()),
        )
        db.add(history)
        await db.commit()
        await db.refresh(history)
        return history
    _upgrade_running.add(server.id)

    try:
        async with lock:
            history = UpdateHistory(
                server_id=server.id,
                started_at=datetime.utcnow(),
                status="running",
                action="autoremove",
                phased_updates=False,
                initiated_by=(initiated_by or get_actor()),
            )
            db.add(history)
            await db.commit()
            await db.refresh(history)

            log_chunks: list[str] = []

            async def _send(msg: dict):
                log_chunks.append(msg.get("data", ""))
                if send_fn:
                    await send_fn(msg)

            try:
                if send_fn:
                    await send_fn({"type": "status", "data": "running_autoremove"})

                cmd = build_autoremove_command(server, packages)

                result = await run_command_stream(server, cmd, _send, timeout=600)

                combined = "".join(log_chunks)
                if "sudo: a password is required" in combined:
                    raise RuntimeError("Sudo requires a password. Configure passwordless sudo for this user.")
                if "Could not get lock" in combined:
                    raise RuntimeError("apt lock is held by another process. Try again later.")

                success = result.exit_code == 0
                history.completed_at = datetime.utcnow()
                history.status = "success" if success else "error"
                history.log_output = combined[:1_000_000]

                if send_fn:
                    await send_fn({"type": "complete", "data": {"success": success}})

            except Exception as exc:
                error_msg = str(exc)
                history.completed_at = datetime.utcnow()
                history.status = "error"
                history.log_output = ("".join(log_chunks) + f"\n\nError: {error_msg}")[:1_000_000]
                if send_fn:
                    await send_fn({"type": "error", "data": error_msg})
                logger.error("Autoremove failed on %s: %s", server.name, error_msg)
            finally:
                await db.commit()
                await db.refresh(history)

            try:
                await check_server(server, db)
            except Exception as exc:
                logger.warning("Post-autoremove check failed on %s: %s", server.name, exc)

            return history
    finally:
        _upgrade_running.discard(server.id)


def _parse_upgraded_packages(output: str) -> list[str]:
    """Extract package names from 'The following packages will be upgraded:' section."""
    packages = []
    in_section = False
    for line in output.splitlines():
        if "The following packages will be upgraded:" in line:
            in_section = True
            continue
        if in_section:
            if line.startswith(" "):
                packages.extend(line.split())
            else:
                in_section = False
    return packages


_SNAP_NAME_RE = re.compile(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}")


async def _create_pre_upgrade_snapshot(server: Server, send_fn) -> str | None:
    """Create a pre-upgrade timeshift snapshot (best-effort). Returns its name or None.

    timeshift is used (rather than raw btrfs/zfs subvolume ops) because it handles
    the bootloader and restore flow safely across distros. No-op if not installed.
    """
    sudo = sudo_prefix(server)
    chk = await run_command(server, "command -v timeshift", timeout=15)
    if chk.exit_code != 0:
        if send_fn:
            await send_fn({"type": "output", "data": "\n→ snapshot: timeshift not installed; skipping\n"})
        return None
    if send_fn:
        await send_fn({"type": "output", "data": "\n→ snapshot: creating pre-upgrade timeshift snapshot…\n"})
    res = await run_command(server, f"{sudo}timeshift --create --scripted --comments 'apt-ui pre-upgrade'", timeout=900)
    out = (res.stdout or "") + (res.stderr or "")
    if res.exit_code != 0:
        if send_fn:
            await send_fn({"type": "output", "data": "→ snapshot: creation failed; continuing without it\n"})
        return None
    names = _SNAP_NAME_RE.findall(out)
    if not names:
        lst = await run_command(server, f"{sudo}timeshift --list", timeout=60)
        names = _SNAP_NAME_RE.findall(lst.stdout or "")
    name = names[-1] if names else None
    if name and send_fn:
        await send_fn({"type": "output", "data": f"→ snapshot: created {name}\n"})
    return name


async def restore_snapshot(server: Server, snapshot_name: str) -> "CommandResult":
    """Restore a timeshift snapshot (admin-gated, dangerous — typically reboots)."""
    if not _SNAP_NAME_RE.fullmatch(snapshot_name):
        raise ValueError("Invalid snapshot name")
    sudo = sudo_prefix(server)
    return await run_command(
        server, f"{sudo}timeshift --restore --snapshot '{snapshot_name}' --scripted --yes",
        timeout=900,
    )


async def _enrich_packages_with_versions(
    names: list[str], server_id: int, db: AsyncSession
) -> list[dict]:
    """
    Look up version info from the latest successful UpdateCheck and return
    a list of dicts with name/from_version/to_version for each upgraded package.
    Falls back to name-only entries when version data is unavailable.
    """
    version_map: dict[str, dict] = {}
    try:
        result = await db.execute(
            select(UpdateCheck)
            .where(UpdateCheck.server_id == server_id, UpdateCheck.status == "success")
            .order_by(UpdateCheck.checked_at.desc())
            .limit(1)
        )
        last_check = result.scalar_one_or_none()
        if last_check and last_check.packages_json:
            for p in json.loads(last_check.packages_json):
                version_map[p["name"]] = {
                    "from_version": p.get("current_version", ""),
                    "to_version": p.get("available_version", ""),
                    # Carry the classification flags so the digest and Stats series can
                    # use ground truth instead of re-deriving from package names.
                    "is_security": bool(p.get("is_security")),
                    "is_kernel": bool(p.get("is_kernel")),
                    "is_new": bool(p.get("is_new")),
                }
    except Exception:
        pass

    enriched = []
    for name in names:
        entry: dict = {"name": name}
        if name in version_map:
            entry["from_version"] = version_map[name]["from_version"]
            entry["to_version"] = version_map[name]["to_version"]
            entry["is_security"] = version_map[name]["is_security"]
            entry["is_kernel"] = version_map[name]["is_kernel"]
            entry["is_new"] = version_map[name]["is_new"]
        enriched.append(entry)
    return enriched
