import asyncio
import io
import ipaddress
import json
import logging
import re
import shlex
import socket
from urllib.parse import urlparse

import asyncssh
import httpx
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.auth import get_current_user, ws_authenticate, require_admin
from backend.actor import set_actor
from backend.config import ENABLE_TERMINAL
from backend.database import get_db, AsyncSessionLocal
from backend.eol_data import is_proxmox_ve
from backend.models import Server, ScheduleConfig, UpdateCheck, User
from backend.schemas import PackageSearchResult, UpgradeRequest
from backend.ssh_manager import _connect_options, apt_prefix, conffile_opts, dpkg_conffile_opts, run_command, sudo_prefix
from backend.timeutil import utc_iso
from backend.upgrade_manager import UPGRADE_ACTIONS, _PACKAGE_NAME_RE, upgrade_server, upgrade_packages_selective
from backend import task_queue

router = APIRouter(tags=["upgrades"])


async def _get_server(server_id: int, db: AsyncSession) -> Server:
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if server is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server not found")
    return server


# ---------------------------------------------------------------------------
# Package search
# ---------------------------------------------------------------------------

def _parse_apt_cache_show(output: str) -> dict[str, dict]:
    """Parse apt-cache show output into a dict keyed by package name."""
    packages: dict[str, dict] = {}
    current: dict = {}
    current_name = ""
    for line in output.splitlines():
        if line.startswith("Package: "):
            if current_name:
                packages[current_name] = current
            current_name = line[len("Package: "):].strip()
            current = {"name": current_name}
        elif line.startswith("Version: ") and current_name:
            current["version"] = line[len("Version: "):].strip()
        elif line.startswith("Description: ") and current_name and "description" not in current:
            current["description"] = line[len("Description: "):].strip()
        elif line.startswith("Installed-Size: ") and current_name:
            try:
                current["installed_size"] = int(line[len("Installed-Size: "):].strip()) * 1024
            except ValueError:
                current["installed_size"] = 0
        elif line.startswith("Size: ") and current_name:
            try:
                current["download_size"] = int(line[len("Size: "):].strip())
            except ValueError:
                current["download_size"] = 0
        elif line.startswith("Section: ") and current_name:
            current["section"] = line[len("Section: "):].strip()
    if current_name:
        packages[current_name] = current
    return packages


async def _ws_refuse_if_readonly_root(websocket: WebSocket, db: AsyncSession, server: Server, what: str) -> bool:
    """Send an error and close *websocket* if *server*'s root filesystem is read-only
    or an overlay (issue #86). Returns True when the caller must stop."""
    from backend.fs_guard import root_fs_block_reason
    block = await root_fs_block_reason(db, server)
    if block is None:
        return False
    await websocket.send_json({"type": "error", "data": f"{what} {block}."})
    await websocket.close()
    return True


async def _ws_refuse_if_window_blocked(
    websocket: WebSocket, db: AsyncSession, server_id: int, user: User, params: dict, what: str,
) -> bool:
    """Send an error and close *websocket* if *server_id* is inside a maintenance
    (deny) window. An admin may pass ``override_window`` — the same contract as
    ws_upgrade. Returns True when the caller must stop."""
    from backend.routers.maintenance import window_block_reason
    override = bool(params.get("override_window", False)) and user.is_admin
    block = await window_block_reason(db, server_id, override=override)
    if block is None:
        return False
    await websocket.send_json({"type": "error", "data": f"{what} blocked: {block}"})
    await websocket.close()
    return True


@router.get("/api/servers/{server_id}/packages/search", response_model=list[PackageSearchResult])
async def search_packages(
    server_id: int,
    q: str = Query(..., min_length=1),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_user),
):
    server = await _get_server(server_id, db)

    safe_q = shlex.quote(q)
    # Search package names and get top 20
    search_result = await run_command(
        server,
        f"apt-cache search --names-only -- {safe_q} 2>/dev/null | head -20 | awk '{{print $1}}'",
        timeout=30,
    )
    pkg_names = [n.strip() for n in search_result.stdout.splitlines() if n.strip()]
    if not pkg_names:
        return []

    # Get details for all matched packages at once
    pkg_list = " ".join(shlex.quote(p) for p in pkg_names[:20])
    show_result = await run_command(
        server,
        f"apt-cache show -- {pkg_list} 2>/dev/null",
        timeout=30,
    )
    details = _parse_apt_cache_show(show_result.stdout)

    # Check which are installed
    dpkg_result = await run_command(
        server,
        f"dpkg -l {pkg_list} 2>/dev/null | awk '/^ii/{{print $2}}'",
        timeout=30,
    )
    installed_set = set(dpkg_result.stdout.split())

    results = []
    for name in pkg_names:
        d = details.get(name, {})
        results.append(PackageSearchResult(
            name=name,
            description=d.get("description", ""),
            installed_size=d.get("installed_size", 0),
            download_size=d.get("download_size", 0),
            version=d.get("version", ""),
            section=d.get("section", ""),
            is_installed=name in installed_set,
        ))
    return results


# ---------------------------------------------------------------------------
# WebSocket — package install
# ---------------------------------------------------------------------------

@router.websocket("/api/ws/install/{server_id}")
async def ws_install(websocket: WebSocket, server_id: int):
    await websocket.accept()

    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=True)
        if user is None:
            return
        set_actor(user.username)

        server_result = await db.execute(select(Server).where(Server.id == server_id))
        server = server_result.scalar_one_or_none()
        if server is None:
            await websocket.send_json({"type": "error", "data": "Server not found"})
            await websocket.close()
            return
        if await _ws_refuse_if_readonly_root(websocket, db, server, "Install"):
            return

        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
            params = json.loads(raw)
        except Exception:
            params = {}

        packages: list[str] = params.get("packages", [])
        if not packages:
            await websocket.send_json({"type": "error", "data": "No packages specified"})
            await websocket.close()
            return

        # Sanitise package names
        safe_packages = [p for p in packages if isinstance(p, str) and _PACKAGE_NAME_RE.fullmatch(p)]
        if not safe_packages:
            await websocket.send_json({"type": "error", "data": "No valid package names"})
            await websocket.close()
            return

        await websocket.send_json({"type": "status", "data": "connecting"})

        pkg_str = " ".join(safe_packages)
        cmd = f"{apt_prefix(server)}apt-get install -y {conffile_opts()} {pkg_str}"

        async def send_fn(msg: dict):
            try:
                await websocket.send_json(msg)
            except Exception:
                pass

        try:
            from backend.ssh_manager import run_command_stream
            await send_fn({"type": "status", "data": "running_install"})
            result = await run_command_stream(server, cmd, send_fn)
            success = result.exit_code == 0
            await send_fn({"type": "complete", "data": {"success": success, "packages": safe_packages}})

            # Trigger a background check to refresh state
            from backend.update_checker import check_server
            from backend.database import AsyncSessionLocal as ASL

            async def _bg():
                async with ASL() as bg_db:
                    from sqlalchemy import select as _sel
                    srv = (await bg_db.execute(_sel(Server).where(Server.id == server_id))).scalar_one_or_none()
                    if srv:
                        await check_server(srv, bg_db)

            asyncio.create_task(_bg())
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            await send_fn({"type": "error", "data": str(exc)})
        finally:
            try:
                await websocket.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# WebSocket — auto security updates (enable / disable unattended-upgrades)
# ---------------------------------------------------------------------------

@router.websocket("/api/ws/auto-security-updates/{server_id}")
async def ws_auto_security_updates(websocket: WebSocket, server_id: int):
    await websocket.accept()

    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=True)
        if user is None:
            return
        set_actor(user.username)

        server_result = await db.execute(select(Server).where(Server.id == server_id))
        server = server_result.scalar_one_or_none()
        if server is None:
            await websocket.send_json({"type": "error", "data": "Server not found"})
            await websocket.close()
            return
        if await _ws_refuse_if_readonly_root(websocket, db, server, "Changing automatic security updates"):
            return

        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
            params = json.loads(raw)
        except Exception:
            params = {}

        enable: bool = params.get("enable", True)
        sudo = sudo_prefix(server)

        if enable:
            cmd = (
                f"{apt_prefix(server)}apt-get install -y {conffile_opts()} unattended-upgrades; "
                f"printf 'APT::Periodic::Update-Package-Lists \"1\";\\nAPT::Periodic::Unattended-Upgrade \"1\";\\n' "
                f"| {sudo}tee /etc/apt/apt.conf.d/20auto-upgrades"
            )
        else:
            cmd = (
                f"printf 'APT::Periodic::Update-Package-Lists \"1\";\\nAPT::Periodic::Unattended-Upgrade \"0\";\\n' "
                f"| {sudo}tee /etc/apt/apt.conf.d/20auto-upgrades"
            )

        async def send_fn(msg: dict):
            try:
                await websocket.send_json(msg)
            except Exception:
                pass

        try:
            from backend.ssh_manager import run_command_stream
            await send_fn({"type": "status", "data": "connecting"})
            result = await run_command_stream(server, cmd, send_fn)
            success = result.exit_code == 0
            new_val = "enabled" if enable else "disabled"

            if success:
                # Persist the new state to the latest stats row
                from backend.models import ServerStats
                from sqlalchemy import select as _sel
                stats_res = await db.execute(
                    _sel(ServerStats)
                    .where(ServerStats.server_id == server_id)
                    .order_by(ServerStats.recorded_at.desc())
                    .limit(1)
                )
                stats_row = stats_res.scalar_one_or_none()
                if stats_row:
                    stats_row.auto_security_updates = new_val
                    await db.commit()

            await send_fn({"type": "complete", "data": {"success": success, "auto_security_updates": new_val if success else None}})
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            await send_fn({"type": "error", "data": str(exc)})
        finally:
            try:
                await websocket.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# WebSocket — apt proxy (enable / disable apt HTTP proxy config)
# ---------------------------------------------------------------------------

@router.websocket("/api/ws/apt-proxy/{server_id}")
async def ws_apt_proxy(websocket: WebSocket, server_id: int):
    await websocket.accept()

    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=True)
        if user is None:
            return
        set_actor(user.username)

        server_result = await db.execute(select(Server).where(Server.id == server_id))
        server = server_result.scalar_one_or_none()
        if server is None:
            await websocket.send_json({"type": "error", "data": "Server not found"})
            await websocket.close()
            return
        if await _ws_refuse_if_readonly_root(websocket, db, server, "Changing the apt proxy"):
            return

        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
            params = json.loads(raw)
        except Exception:
            params = {}

        enable: bool = params.get("enable", True)
        proxy_url = params.get("proxy_url", "")
        # mode: "manual" (write URL to 01proxy) or "auto" (install auto-apt-proxy package)
        mode: str = params.get("mode", "manual")
        sudo = sudo_prefix(server)
        conf_file = "/etc/apt/apt.conf.d/01proxy"

        if not enable:
            # Disable: remove manual config file and uninstall auto-apt-proxy if present
            cmd = (
                f"{sudo}rm -f {conf_file}; "
                f"if dpkg -l auto-apt-proxy 2>/dev/null | grep -q '^ii'; then "
                f"  {apt_prefix(server)}apt-get remove -y auto-apt-proxy 2>&1; "
                f"fi; "
                f"echo 'apt proxy configuration removed'"
            )
        elif mode == "auto":
            # Install auto-apt-proxy — discovers proxy via DNS SRV/_apt_proxy._tcp or WPAD
            cmd = (
                f"{apt_prefix(server)}apt-get install -y {conffile_opts()} auto-apt-proxy 2>&1; "
                f"{sudo}rm -f {conf_file}"  # remove any manual config that would override auto
            )
        else:
            # Manual: write the proxy URL to the conventional 01proxy file.
            # The URL lands inside a shell command *and* inside an apt.conf string,
            # so only a plain http(s)://host[:port][/] is accepted — no quotes,
            # spaces, semicolons or anything else that could break out of either.
            if not isinstance(proxy_url, str) or not re.fullmatch(
                r"https?://[A-Za-z0-9.\-]+(:[0-9]{1,5})?/?|https?://\[[0-9A-Fa-f:]+\](:[0-9]{1,5})?/?",
                proxy_url,
            ):
                await websocket.send_json({
                    "type": "error",
                    "data": "Invalid proxy URL — expected http(s)://host[:port]",
                })
                await websocket.close()
                return
            conf_line = shlex.quote('Acquire::http::Proxy "' + proxy_url + '";')
            cmd = (
                f"if dpkg -l auto-apt-proxy 2>/dev/null | grep -q '^ii'; then "
                f"  {apt_prefix(server)}apt-get remove -y auto-apt-proxy 2>&1; "
                f"fi; "
                f"printf '%s\\n' {conf_line} "
                f"| {sudo}tee {conf_file}"
            )

        async def send_fn(msg: dict):
            try:
                await websocket.send_json(msg)
            except Exception:
                pass

        try:
            from backend.ssh_manager import run_command_stream
            await send_fn({"type": "status", "data": "connecting"})
            result = await run_command_stream(server, cmd, send_fn)
            success = result.exit_code == 0
            if not enable:
                new_val = None
            elif mode == "auto":
                new_val = "auto-apt-proxy" if success else None
            else:
                new_val = proxy_url if (proxy_url and success) else None

            if success:
                # Persist the new proxy value to the latest stats row
                from backend.models import ServerStats
                from sqlalchemy import select as _sel
                stats_res = await db.execute(
                    _sel(ServerStats)
                    .where(ServerStats.server_id == server_id)
                    .order_by(ServerStats.recorded_at.desc())
                    .limit(1)
                )
                stats_row = stats_res.scalar_one_or_none()
                if stats_row:
                    stats_row.apt_proxy = new_val
                    await db.commit()

            await send_fn({"type": "complete", "data": {"success": success, "apt_proxy": new_val}})
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            await send_fn({"type": "error", "data": str(exc)})
        finally:
            try:
                await websocket.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# EEPROM firmware update (Raspberry Pi 4 / Pi 400 / CM4 / Pi 5)
# ---------------------------------------------------------------------------

@router.websocket("/api/ws/eeprom-update/{server_id}")
async def ws_eeprom_update(websocket: WebSocket, server_id: int):
    """Stage an EEPROM firmware update via `rpi-eeprom-update -a`.
    The update is applied on next reboot — no immediate system change.
    """
    await websocket.accept()

    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=True)
        if user is None:
            return
        set_actor(user.username)

        server_result = await db.execute(select(Server).where(Server.id == server_id))
        server = server_result.scalar_one_or_none()
        if server is None:
            await websocket.send_json({"type": "error", "data": "Server not found"})
            await websocket.close()
            return
        if await _ws_refuse_if_readonly_root(websocket, db, server, "EEPROM update"):
            return

        sudo = sudo_prefix(server)
        cmd = f"{sudo}rpi-eeprom-update -a"

        async def send_fn(msg: dict):
            try:
                await websocket.send_json(msg)
            except Exception:
                pass

        try:
            from backend.ssh_manager import run_command_stream
            await send_fn({"type": "status", "data": "connecting"})
            result = await run_command_stream(server, cmd, send_fn)
            success = result.exit_code == 0

            if success:
                # Mark the update as staged in the latest stats row.
                # The EEPROM is not actually updated until the Pi reboots.
                from backend.models import ServerStats
                from sqlalchemy import select as _sel
                stats_res = await db.execute(
                    _sel(ServerStats)
                    .where(ServerStats.server_id == server_id)
                    .order_by(ServerStats.recorded_at.desc())
                    .limit(1)
                )
                stats_row = stats_res.scalar_one_or_none()
                if stats_row:
                    stats_row.eeprom_update_available = "update_staged"
                    await db.commit()

            await send_fn({"type": "complete", "data": {"success": success}})
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            await send_fn({"type": "error", "data": str(exc)})
        finally:
            try:
                await websocket.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Proxmox VE upgrade — runs pveupgrade (wrapper around apt dist-upgrade with
# PVE-specific pre/post hooks) instead of plain apt-get upgrade.
# ---------------------------------------------------------------------------

@router.websocket("/api/ws/pveupgrade/{server_id}")
async def ws_pveupgrade(websocket: WebSocket, server_id: int):
    """Run pveupgrade on a Proxmox VE node, streaming output live."""
    await websocket.accept()

    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=True)
        if user is None:
            return
        set_actor(user.username)

        server_result = await db.execute(select(Server).where(Server.id == server_id))
        server = server_result.scalar_one_or_none()
        if server is None:
            await websocket.send_json({"type": "error", "data": "Server not found"})
            await websocket.close()
            return
        # Only offered for Proxmox VE nodes, so refuse it for anything else too —
        # an LXC container on a PVE host used to be misdetected as one and the
        # run died on a missing `pveupgrade` (issue #101).
        if not is_proxmox_ve(server.os_info):
            await websocket.send_json({
                "type": "error",
                "data": "pveupgrade is only available on Proxmox VE nodes. Run a check to refresh "
                        "this server's OS detection, then use a normal upgrade.",
            })
            await websocket.close()
            return
        if await _ws_refuse_if_readonly_root(websocket, db, server, "Upgrade"):
            return
        if await _ws_refuse_if_window_blocked(websocket, db, server_id, user, {}, "Upgrade"):
            return

        async def send_fn(msg: dict):
            try:
                await websocket.send_json(msg)
            except Exception:
                pass

        try:
            from backend.ssh_manager import run_command_stream

            await send_fn({"type": "status", "data": "connecting"})

            # First ensure apt cache is fresh
            await send_fn({"type": "status", "data": "updating_apt"})
            await run_command_stream(
                server,
                f"{apt_prefix(server)}apt-get update -q",
                send_fn,
                timeout=120,
            )

            # Run pveupgrade non-interactively
            await send_fn({"type": "status", "data": "upgrading"})
            result = await run_command_stream(
                server,
                f"{apt_prefix(server)}pveupgrade --force 2>&1",
                send_fn,
                timeout=600,
            )
            success = result.exit_code == 0

            await send_fn({"type": "complete", "data": {"success": success}})

            if success:
                from backend.update_checker import check_server
                from backend.database import AsyncSessionLocal as ASL

                async def _bg():
                    async with ASL() as bg_db:
                        from sqlalchemy import select as _sel
                        srv = (await bg_db.execute(_sel(Server).where(Server.id == server_id))).scalar_one_or_none()
                        if srv:
                            await check_server(srv, bg_db)

                asyncio.create_task(_bg())

        except WebSocketDisconnect:
            pass
        except Exception as exc:
            await send_fn({"type": "error", "data": str(exc)})
        finally:
            try:
                await websocket.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Dry-run preview — shows what would be upgraded without actually upgrading
# ---------------------------------------------------------------------------

@router.websocket("/api/ws/dry-run/{server_id}")
async def ws_dry_run(websocket: WebSocket, server_id: int):
    """Run apt-get upgrade/dist-upgrade --dry-run and stream the output."""
    await websocket.accept()

    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=False)
        if user is None:
            return
        set_actor(user.username)

        server_result = await db.execute(select(Server).where(Server.id == server_id))
        server = server_result.scalar_one_or_none()
        if server is None:
            await websocket.send_json({"type": "error", "data": "Server not found"})
            await websocket.close()
            return

    try:
        params = await websocket.receive_json()
    except Exception:
        await websocket.close()
        return

    action = params.get("action", "upgrade")
    if action not in ("upgrade", "dist-upgrade"):
        action = "upgrade"

    allow_phased = params.get("allow_phased", False)
    phased_flag = " -o APT::Get::Always-Include-Phased-Updates=true" if allow_phased else ""
    cmd = f"{apt_prefix(server)}apt-get {action} --dry-run{phased_flag} 2>&1"

    async def send_fn(msg: dict):
        try:
            await websocket.send_json(msg)
        except Exception:
            pass

    try:
        from backend.ssh_manager import run_command_stream
        await send_fn({"type": "status", "data": "running_dry_run"})
        result = await run_command_stream(server, cmd, send_fn)
        await send_fn({"type": "complete", "data": {"success": result.exit_code == 0}})
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        await send_fn({"type": "error", "data": str(exc)})
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# REST trigger endpoints (return immediately, upgrade runs in background)
# ---------------------------------------------------------------------------

@router.post("/api/servers/{server_id}/upgrade")
async def start_upgrade(
    server_id: int,
    body: UpgradeRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    server = await _get_server(server_id, db)
    from backend.fs_guard import root_fs_block_reason
    block = await root_fs_block_reason(db, server)
    if block:
        raise HTTPException(status_code=409, detail=f"Upgrade {block}.")
    # Same maintenance-window gate as the WebSocket path — otherwise a freeze
    # window could be sidestepped just by calling this endpoint instead.
    from backend.routers.maintenance import window_block_reason
    window_block = await window_block_reason(db, server_id)
    if window_block:
        raise HTTPException(status_code=409, detail=f"Upgrade blocked: {window_block}")
    cfg_res = await db.execute(select(ScheduleConfig).where(ScheduleConfig.id == 1))
    cfg = cfg_res.scalar_one_or_none()
    run_apt_update = cfg.run_apt_update_before_upgrade if cfg else False

    # Task row (issue #62) — this endpoint is fire-and-forget with no attached
    # WebSocket, so without a Task there was previously no durable record at all
    # of "an upgrade is running" between the 202-style response and the next
    # history poll. actor/username captured now, before the background task runs.
    task = await task_queue.create_task(
        db, "upgrade", server_id=server_id,
        label=f"Upgrade {server.name} ({body.action})",
        initiated_by=user.username, progress_total=1,
    )
    task_id = task.id
    actor = user.username
    server_name = server.name

    async def _run():
        set_actor(actor)
        async with AsyncSessionLocal() as tdb:
            await task_queue.start_task(tdb, task_id)
        try:
            # Fresh session — the request-scoped `db` above closes once this
            # endpoint returns, before this background task gets to run it.
            async with AsyncSessionLocal() as udb:
                srv = await udb.get(Server, server_id)
                if srv is None:
                    async with AsyncSessionLocal() as tdb2:
                        await task_queue.finish_task(tdb2, task_id, "error", detail="Server not found")
                    return
                history = await upgrade_server(
                    srv, udb, action=body.action, allow_phased=body.allow_phased,
                    conffile_action=body.conffile_action, run_apt_update=run_apt_update,
                )
            async with AsyncSessionLocal() as tdb2:
                if history.log_output:
                    await task_queue.append_task_log(tdb2, task_id, history.log_output)
                await task_queue.update_task_progress(tdb2, task_id, done=1)
                final_status = "success" if history.status == "success" else "error"
                await task_queue.finish_task(
                    tdb2, task_id, final_status,
                    detail=None if final_status == "success" else f"Upgrade failed on {server_name} — see log",
                )
        except Exception as exc:
            logging.getLogger(__name__).exception("Background upgrade task %d failed", task_id)
            async with AsyncSessionLocal() as tdb2:
                await task_queue.finish_task(tdb2, task_id, "error", detail=str(exc))

    # Fire and forget — client connects via WebSocket for live output; the Task
    # row is the durable fallback for a client that reloads instead.
    asyncio.create_task(_run())
    return {"detail": "Upgrade started", "server_id": server_id, "task_id": task_id}


@router.post("/api/servers/upgrade-all")
async def start_upgrade_all(
    body: UpgradeRequest,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    cfg_res = await db.execute(select(ScheduleConfig).where(ScheduleConfig.id == 1))
    cfg = cfg_res.scalar_one_or_none()
    concurrency = cfg.upgrade_concurrency if cfg else 5
    run_apt_update = cfg.run_apt_update_before_upgrade if cfg else False

    srv_res = await db.execute(select(Server).where(Server.is_enabled == True))
    servers = srv_res.scalars().all()

    # Only servers with pending updates, skipping read-only / overlay roots (issue #86)
    from backend.fs_guard import root_fs_block_reason
    to_upgrade = []
    for s in servers:
        chk_res = await db.execute(
            select(UpdateCheck)
            .where(UpdateCheck.server_id == s.id)
            .order_by(UpdateCheck.checked_at.desc())
            .limit(1)
        )
        chk = chk_res.scalar_one_or_none()
        if chk and chk.status == "success" and chk.packages_available > 0:
            if await root_fs_block_reason(db, s):
                continue
            from backend.routers.maintenance import window_block_reason
            if await window_block_reason(db, s.id):
                continue  # inside a maintenance (deny) window — same gate as the WS path
            to_upgrade.append(s)

    semaphore = asyncio.Semaphore(concurrency)

    async def _do(server: Server):
        async with semaphore:
            async with AsyncSessionLocal() as session:
                await upgrade_server(
                    server, session,
                    action=body.action,
                    allow_phased=body.allow_phased,
                    conffile_action=body.conffile_action,
                    run_apt_update=run_apt_update,
                )

    asyncio.create_task(asyncio.gather(*[_do(s) for s in to_upgrade]))
    return {"detail": "Upgrade-all started", "servers": [s.id for s in to_upgrade]}


# ---------------------------------------------------------------------------
# WebSocket — single server
# ---------------------------------------------------------------------------

@router.websocket("/api/ws/upgrade/{server_id}")
async def ws_upgrade(websocket: WebSocket, server_id: int):
    await websocket.accept()

    # Auth via cookie
    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=True)
        if user is None:
            return
        set_actor(user.username)

        server = await db.execute(select(Server).where(Server.id == server_id))
        server = server.scalar_one_or_none()
        if server is None:
            await websocket.send_json({"type": "error", "data": "Server not found"})
            await websocket.close()
            return
        if await _ws_refuse_if_readonly_root(websocket, db, server, "Upgrade"):
            return

        # Read upgrade params from first message
        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
            params = json.loads(raw)
        except Exception:
            params = {}

        action = params.get("action", "upgrade")
        if action not in UPGRADE_ACTIONS:
            await websocket.send_json({"type": "error", "data": "Invalid upgrade action"})
            await websocket.close()
            return
        allow_phased = params.get("allow_phased", False)
        conffile_action = params.get("conffile_action")  # None → configured policy (upgrade_manager)
        reboot_if_required = params.get("reboot_if_required", False)
        override_window = bool(params.get("override_window", False))
        # "Queue for next window opening" (issue #62) — opt-in, default False so
        # the existing block-with-error behaviour is unchanged unless a client
        # explicitly asks for it.
        queue_for_window = bool(params.get("queue_for_window", False))

        # Maintenance-window gate (admins may override)
        from backend.routers.maintenance import window_block_reason
        block = await window_block_reason(db, server_id, override=override_window and user.is_admin)
        if block:
            if queue_for_window:
                try:
                    from backend import rollout as rollout_mod
                    queued = await rollout_mod.queue_server_for_next_window(
                        db, server, action=action, allow_phased=allow_phased,
                        conffile_action=conffile_action, initiated_by=user.username,
                    )
                except Exception:
                    logging.getLogger(__name__).exception(
                        "queue_server_for_next_window failed for %s", server.name
                    )
                    queued = None
                if queued is not None:
                    _, qstep = queued
                    await websocket.send_json({
                        "type": "queued",
                        "data": f"Upgrade {block}. Queued for the next window opening at {utc_iso(qstep.scheduled_at)}.",
                        "rollout_id": qstep.rollout_id,
                    })
                    await websocket.close()
                    return
            await websocket.send_json({"type": "error", "data": f"Upgrade {block}. An admin can override."})
            await websocket.close()
            return

        cfg_res = await db.execute(select(ScheduleConfig).where(ScheduleConfig.id == 1))
        cfg = cfg_res.scalar_one_or_none()
        run_apt_update = cfg.run_apt_update_before_upgrade if cfg else False

        # Task row (issue #62) — durable record of this run so a client that
        # reloads mid-upgrade can re-attach via GET /api/tasks/{id} instead of
        # only ever seeing "stream ended" on the dropped socket.
        task = await task_queue.create_task(
            db, "upgrade", server_id=server_id,
            label=f"Upgrade {server.name} ({action})",
            initiated_by=user.username, progress_total=1,
        )
        task_id = task.id
        await task_queue.start_task(db, task_id)

        # Informational only — the Task row exists regardless. This send sits BEFORE
    # the try/finally that finalises the task, so letting a disconnected client
    # raise here would strand the task as permanently 'running' (and leak the log
    # flusher), which is exactly what the reconciler then has to clean up.
    try:
        await websocket.send_json({"type": "task", "data": {"task_id": task_id}})
    except Exception:
        pass
        await websocket.send_json({"type": "status", "data": "connecting"})

        log_writer = task_queue.TaskLogWriter(task_id)
        log_writer.start()

        async def send_fn(msg: dict):
            log_writer.write(task_queue.format_task_log_line(msg))
            try:
                await websocket.send_json(msg)
            except Exception:
                pass

        history = None
        try:
            history = await upgrade_server(
                server, db,
                action=action,
                allow_phased=allow_phased,
                conffile_action=conffile_action,
                send_fn=send_fn,
                run_apt_update=run_apt_update,
                reboot_if_required=reboot_if_required,
            )
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            await send_fn({"type": "error", "data": str(exc)})
        finally:
            await log_writer.close()
            final_status = "success" if history is not None and history.status == "success" else "error"
            final_detail = None if final_status == "success" else (
                "Client disconnected before the upgrade finished" if history is None else "Upgrade failed — see log"
            )
            async with AsyncSessionLocal() as tdb:
                await task_queue.update_task_progress(tdb, task_id, done=1)
                await task_queue.finish_task(tdb, task_id, final_status, detail=final_detail)
            try:
                await websocket.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# WebSocket — selective upgrade (specific packages)
# ---------------------------------------------------------------------------

@router.websocket("/api/ws/upgrade-selective/{server_id}")
async def ws_upgrade_selective(websocket: WebSocket, server_id: int):
    await websocket.accept()

    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=True)
        if user is None:
            return
        set_actor(user.username)

        server_result = await db.execute(select(Server).where(Server.id == server_id))
        server = server_result.scalar_one_or_none()
        if server is None:
            await websocket.send_json({"type": "error", "data": "Server not found"})
            await websocket.close()
            return
        if await _ws_refuse_if_readonly_root(websocket, db, server, "Upgrade"):
            return

        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
            params = json.loads(raw)
        except Exception:
            params = {}

        packages = params.get("packages", [])
        allow_phased = params.get("allow_phased", False)

        if not packages:
            await websocket.send_json({"type": "error", "data": "No packages specified"})
            await websocket.close()
            return
        if await _ws_refuse_if_window_blocked(websocket, db, server_id, user, params, "Upgrade"):
            return

        cfg_res = await db.execute(select(ScheduleConfig).where(ScheduleConfig.id == 1))
        cfg = cfg_res.scalar_one_or_none()
        run_apt_update = cfg.run_apt_update_before_upgrade if cfg else False
        conffile_action = params.get("conffile_action") or (cfg.conffile_action if cfg else None) or "confdef_confold"

        await websocket.send_json({"type": "status", "data": "connecting"})

        async def send_fn(msg: dict):
            try:
                await websocket.send_json(msg)
            except Exception:
                pass

        try:
            await upgrade_packages_selective(
                server, db,
                packages=packages,
                allow_phased=allow_phased,
                send_fn=send_fn,
                run_apt_update=run_apt_update,
                conffile_action=conffile_action,
            )
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            await send_fn({"type": "error", "data": str(exc)})
        finally:
            try:
                await websocket.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# WebSocket — upgrade-all (multiplexed)
# ---------------------------------------------------------------------------

@router.websocket("/api/ws/upgrade-all")
async def ws_upgrade_all(websocket: WebSocket):
    await websocket.accept()

    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=True)
        if user is None:
            return
        set_actor(user.username)

        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
            params = json.loads(raw)
        except Exception:
            params = {}

        action = params.get("action", "upgrade")
        if action not in UPGRADE_ACTIONS:
            await websocket.send_json({"type": "error", "data": "Invalid upgrade action"})
            await websocket.close()
            return
        allow_phased = params.get("allow_phased", False)
        conffile_action = params.get("conffile_action")  # None → configured policy (upgrade_manager)
        reboot_if_required = params.get("reboot_if_required", False)
        # Optional explicit target set (e.g. the dashboard's active filter). When omitted
        # we fall back to every enabled server, preserving the original behaviour.
        explicit_ids = params.get("server_ids") or None
        override_window = bool(params.get("override_window", False)) and user.is_admin
        # "Queue for next window opening" (issue #62) — opt-in, default False so
        # a window-blocked server is skipped exactly as before unless a client
        # explicitly asks to queue it instead.
        queue_for_window = bool(params.get("queue_for_window", False))

        cfg_res = await db.execute(select(ScheduleConfig).where(ScheduleConfig.id == 1))
        cfg = cfg_res.scalar_one_or_none()
        concurrency = cfg.upgrade_concurrency if cfg else 5
        run_apt_update = cfg.run_apt_update_before_upgrade if cfg else False

        # When an explicit target set is given, load those servers *including* the
        # disabled ones so we can report a skip for each — the client is waiting on a
        # terminal message for every id it sent. Without an explicit set the target is
        # "every enabled server", so disabled hosts were never in scope.
        srv_query = select(Server)
        if explicit_ids:
            srv_query = srv_query.where(Server.id.in_(explicit_ids))
        else:
            srv_query = srv_query.where(Server.is_enabled == True)
        srv_res = await db.execute(srv_query)
        servers = srv_res.scalars().all()

        async def _send_skipped(
            server_id: int, server_name: str | None, reason: str, *,
            cancelled: bool = False, queued_until: str | None = None, rollout_id: int | None = None,
        ) -> None:
            try:
                data = f"Skipped — {reason}."
                if queued_until:
                    data = f"Skipped — {reason}; queued for the next window opening at {queued_until}."
                payload = {"type": "skipped", "server_id": server_id,
                           "server_name": server_name,
                           "data": data}
                if cancelled:
                    payload["cancelled"] = True
                if queued_until:
                    payload["queued_until"] = queued_until
                    payload["rollout_id"] = rollout_id
                await websocket.send_json(payload)
            except Exception:
                pass

        if explicit_ids:
            found = {s.id for s in servers}
            for missing in dict.fromkeys(explicit_ids):
                if missing not in found:
                    await _send_skipped(missing, None, "Server not found")

        from backend.routers.maintenance import window_block_reason
        from backend.fs_guard import root_fs_block_reason
        to_upgrade = []
        for s in servers:
            if not s.is_enabled:
                await _send_skipped(s.id, s.name, "Server is disabled")
                continue
            chk_res = await db.execute(
                select(UpdateCheck)
                .where(UpdateCheck.server_id == s.id)
                .order_by(UpdateCheck.checked_at.desc())
                .limit(1)
            )
            chk = chk_res.scalar_one_or_none()
            if not (chk and chk.status == "success" and chk.packages_available > 0):
                await _send_skipped(
                    s.id, s.name,
                    "No pending updates from the last check" if chk and chk.status == "success"
                    else "No successful update check yet",
                )
                continue
            # Read-only / overlay root (issue #86): checked before the window so a
            # host that can never be upgraded in place isn't queued for a window.
            fs_block = await root_fs_block_reason(db, s)
            if fs_block:
                await _send_skipped(s.id, s.name, fs_block)
                continue
            block = await window_block_reason(db, s.id, override=override_window)
            if block:
                if queue_for_window:
                    try:
                        from backend import rollout as rollout_mod
                        queued = await rollout_mod.queue_server_for_next_window(
                            db, s, action=action, allow_phased=allow_phased,
                            conffile_action=conffile_action, initiated_by=user.username,
                        )
                    except Exception:
                        logging.getLogger(__name__).exception(
                            "queue_server_for_next_window failed for %s", s.name
                        )
                        queued = None
                    if queued is not None:
                        _, qstep = queued
                        await _send_skipped(s.id, s.name, block, queued_until=utc_iso(qstep.scheduled_at), rollout_id=qstep.rollout_id)
                        continue
                await _send_skipped(s.id, s.name, block)
                continue
            to_upgrade.append(s)

        # Task row (issue #62) — durable record of this fleet run, independent of
        # the WebSocket. Created with the final to_upgrade count as progress_total
        # so a reconnecting client can compute "N of M done" from GET /api/tasks/{id}.
        task = await task_queue.create_task(
            db, "upgrade_all", label=f"Upgrade fleet ({action})",
            initiated_by=user.username, progress_total=len(to_upgrade),
        )
        task_id = task.id
        await task_queue.start_task(db, task_id)

    # Informational only — the Task row exists regardless. This send sits BEFORE
    # the try/finally that finalises the task, so letting a disconnected client
    # raise here would strand the task as permanently 'running' (and leak the log
    # flusher), which is exactly what the reconciler then has to clean up.
    try:
        await websocket.send_json({"type": "task", "data": {"task_id": task_id}})
    except Exception:
        pass

    semaphore = asyncio.Semaphore(concurrency)
    histories: list = []
    log_writer = task_queue.TaskLogWriter(task_id)
    log_writer.start()

    # Graceful stop (issue #62). The client can send {"action":"cancel"} at any
    # point over this same socket. Semantics: stop after the in-flight server
    # completes — never kill a half-finished apt transaction (that's how you get
    # a broken dpkg state) — so cancel_event is only consulted by a server task
    # right after it acquires the semaphore, before upgrade_server() (and the
    # real _upgrade_locks lock it takes internally) is ever called. A background
    # listener task is used rather than racing it against the gather() below with
    # asyncio.wait(FIRST_COMPLETED): we specifically do NOT want the listener
    # finishing (e.g. on disconnect) to cancel in-flight work, only to flag
    # not-yet-started work to skip itself.
    cancel_event = asyncio.Event()
    cancel_actor = user.username

    async def _mark_task_cancel_requested():
        try:
            async with AsyncSessionLocal() as tdb:
                await task_queue.request_cancel(tdb, task_id)
        except Exception:
            pass

    async def _listen_for_cancel():
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if msg.get("action") == "cancel" and not cancel_event.is_set():
                    cancel_event.set()
                    logging.getLogger(__name__).info(
                        "Upgrade-all cancelled by %s (%d server(s) targeted)",
                        cancel_actor, len(to_upgrade),
                    )
                    asyncio.create_task(_mark_task_cancel_requested())
                    try:
                        await websocket.send_json({"type": "status", "data": "cancelling"})
                    except Exception:
                        pass
        except WebSocketDisconnect:
            pass
        except Exception:
            pass

    listener_task = asyncio.create_task(_listen_for_cancel())
    # Also honor POST /api/tasks/{id}/cancel from a client that no longer holds
    # this socket (e.g. it reloaded and re-attached by task id) — same cancel_event.
    cancel_watcher = task_queue.watch_task_cancel(task_id, cancel_event)

    async def _do_tracked(server: Server):
        async with semaphore:
            if cancel_event.is_set():
                await _send_skipped(server.id, server.name, "Cancelled by admin", cancelled=True)
                return
            async with AsyncSessionLocal() as session:
                async def send_fn(msg: dict):
                    msg["server_id"] = server.id
                    msg["server_name"] = server.name
                    log_writer.write(task_queue.format_task_log_line(msg))
                    try:
                        await websocket.send_json(msg)
                    except Exception:
                        pass

                h = await upgrade_server(
                    server, session,
                    action=action,
                    allow_phased=allow_phased,
                    conffile_action=conffile_action,
                    send_fn=send_fn,
                    skip_notify=True,  # suppress per-server emails
                    run_apt_update=run_apt_update,
                    reboot_if_required=reboot_if_required,
                )
                histories.append((server, h))
                try:
                    async with AsyncSessionLocal() as pdb:
                        await task_queue.increment_task_progress(pdb, task_id)
                except Exception:
                    pass

    try:
        await asyncio.gather(*[_do_tracked(s) for s in to_upgrade], return_exceptions=True)
    except WebSocketDisconnect:
        pass
    finally:
        listener_task.cancel()
        cancel_watcher.cancel()
        try:
            await listener_task
        except (asyncio.CancelledError, Exception):
            pass
        try:
            await cancel_watcher
        except (asyncio.CancelledError, Exception):
            pass
        if cancel_event.is_set():
            # Fleet-level terminal message so the client can distinguish a
            # deliberate stop from a normal completion or a dropped connection.
            try:
                await websocket.send_json({"type": "complete", "data": {"cancelled": True}})
            except Exception:
                pass

        # Task row terminal status (issue #62) — mirrors the histories list
        # already built up for the summary notification below.
        await log_writer.close()
        success_count = sum(1 for _, h in histories if h.status == "success")
        error_count = sum(1 for _, h in histories if h.status == "error")
        skipped_count = max(0, len(to_upgrade) - len(histories))
        if cancel_event.is_set():
            task_final_status = "cancelled"
        elif error_count > 0:
            task_final_status = "error"
        else:
            task_final_status = "success"
        task_detail = (
            f"{success_count} succeeded, {error_count} failed, {skipped_count} skipped "
            f"(of {len(to_upgrade)} targeted)"
        )
        try:
            async with AsyncSessionLocal() as tdb:
                await task_queue.finish_task(tdb, task_id, task_final_status, detail=task_detail)
        except Exception:
            logging.getLogger(__name__).warning("Could not finalize task %s for upgrade-all", task_id)

        # Send one summary email/telegram for the whole batch
        try:
            from backend.models import NotificationConfig
            from backend.notifier import notify_upgrade_all_complete
            from sqlalchemy import select as _select
            async with AsyncSessionLocal() as ndb:
                cfg_res = await ndb.execute(_select(NotificationConfig).where(NotificationConfig.id == 1))
                cfg = cfg_res.scalar_one_or_none()
                if cfg and histories:
                    await notify_upgrade_all_complete(cfg, histories)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Upgrade-all notification failed: %s", exc)
        try:
            await websocket.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# WebSocket — interactive SSH shell
# ---------------------------------------------------------------------------

@router.websocket("/api/ws/shell/{server_id}")
async def ws_shell(websocket: WebSocket, server_id: int):
    await websocket.accept()

    if not ENABLE_TERMINAL:
        await websocket.send_json({"type": "error", "data": "Terminal access is disabled. Set ENABLE_TERMINAL=true in your environment."})
        await websocket.close(code=1008)
        return

    # Auth via cookie
    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=True)
        if user is None:
            return
        # Admin-only: this is an interactive shell on the remote host, almost always as
        # root. Authenticating alone is not enough — without this check every read-only
        # account could bypass the entire permission model by simply opening a shell.
        if not user.is_admin:
            await websocket.send_json({"type": "error", "data": "Terminal access requires an administrator account."})
            await websocket.close(code=1008)
            return
        set_actor(user.username)

        server_result = await db.execute(select(Server).where(Server.id == server_id))
        server = server_result.scalar_one_or_none()
        if server is None:
            await websocket.send_json({"type": "error", "data": "Server not found"})
            await websocket.close()
            return

    # Read first message for terminal size
    try:
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
        size_params = json.loads(raw)
        cols = int(size_params.get("cols", 80))
        rows = int(size_params.get("rows", 24))
    except Exception:
        cols, rows = 80, 24

    try:
        async with asyncssh.connect(**_connect_options(server)) as conn:
            process = await conn.create_process(
                term_type="xterm-256color",
                term_size=(cols, rows),
                encoding=None,
            )

            async def ssh_to_ws():
                """Read chunks from SSH stdout and send to WebSocket."""
                try:
                    while True:
                        data = await process.stdout.read(4096)
                        if not data:
                            break
                        text = data.decode("utf-8", errors="replace")
                        await websocket.send_json({"type": "output", "data": text})
                except Exception:
                    pass

            async def ws_to_ssh():
                """Receive WebSocket messages and forward to SSH stdin."""
                try:
                    while True:
                        raw_msg = await websocket.receive_text()
                        msg = json.loads(raw_msg)
                        if msg.get("type") == "input":
                            process.stdin.write(msg["data"].encode())
                        elif msg.get("type") == "resize":
                            new_cols = int(msg.get("cols", cols))
                            new_rows = int(msg.get("rows", rows))
                            process.change_terminal_size(new_cols, new_rows)
                except WebSocketDisconnect:
                    pass
                except Exception:
                    pass

            done, pending = await asyncio.wait(
                [
                    asyncio.create_task(ssh_to_ws()),
                    asyncio.create_task(ws_to_ssh()),
                ],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            process.close()

    except Exception as exc:
        try:
            await websocket.send_json({"type": "error", "data": str(exc)})
        except Exception:
            pass
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# WebSocket — template apply
# ---------------------------------------------------------------------------

@router.websocket("/api/ws/template-apply/{template_id}")
async def ws_template_apply(websocket: WebSocket, template_id: int):
    await websocket.accept()

    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=True)
        if user is None:
            return
        set_actor(user.username)

        from backend.models import Template, TemplatePackage
        template_result = await db.execute(select(Template).where(Template.id == template_id))
        template = template_result.scalar_one_or_none()
        if template is None:
            await websocket.send_json({"type": "error", "data": "Template not found"})
            await websocket.close()
            return

        await db.refresh(template, ["packages"])

        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
            params = json.loads(raw)
        except Exception:
            params = {}

        server_ids: list[int] = params.get("server_ids", [])
        if not server_ids:
            await websocket.send_json({"type": "error", "data": "No servers specified"})
            await websocket.close()
            return

        pkg_names = [p.package_name for p in template.packages]
        if not pkg_names:
            await websocket.send_json({"type": "error", "data": "Template has no packages"})
            await websocket.close()
            return

        # Validate package names to prevent shell injection (CWE-78)
        from backend.upgrade_manager import _validate_package_names
        try:
            _validate_package_names(pkg_names)
        except ValueError as exc:
            await websocket.send_json({"type": "error", "data": str(exc)})
            await websocket.close()
            return

        servers_result = await db.execute(
            select(Server).where(Server.id.in_(server_ids), Server.is_enabled == True)
        )
        servers = servers_result.scalars().all()

        cfg_res = await db.execute(select(ScheduleConfig).where(ScheduleConfig.id == 1))
        cfg = cfg_res.scalar_one_or_none()
        concurrency = cfg.upgrade_concurrency if cfg else 5
        actor = user.username
        template_name = template.name

    pkg_str = " ".join(pkg_names)
    semaphore = asyncio.Semaphore(max(1, concurrency))

    from datetime import datetime
    from backend.routers.maintenance import window_block_reason
    from backend.fs_guard import root_fs_block_reason
    from backend.upgrade_manager import _get_lock
    from backend.models import UpdateHistory

    async def _apply_to_server(server: Server):
        async def send_fn(msg: dict):
            msg["server_id"] = server.id
            msg["server_name"] = server.name
            try:
                await websocket.send_json(msg)
            except Exception:
                pass

        async with semaphore:
            # Respect maintenance windows — don't push a template install into a freeze.
            async with AsyncSessionLocal() as wdb:
                # Read-only / overlay root first (issue #86): no window makes it installable.
                block = await root_fs_block_reason(wdb, server)
                # Full block check, not the deny-only helper: allow-only windows
                # block by *not* being open, which get_active_window_for_server
                # cannot express.
                if block is None:
                    block = await window_block_reason(wdb, server.id)
            if block is not None:
                await send_fn({"type": "skipped", "data": f"Skipped — {block}"})
                # Record the skip in history so it's visible/auditable.
                try:
                    async with AsyncSessionLocal() as sdb:
                        sdb.add(UpdateHistory(
                            server_id=server.id, status="skipped",
                            action=f"template:{template_name}", initiated_by=actor,
                            completed_at=datetime.utcnow(),
                            log_output=f"Skipped — {block}",
                        ))
                        await sdb.commit()
                except Exception:
                    pass
                return

            cmd = f"{apt_prefix(server)}apt-get install -y {conffile_opts()} {pkg_str}"

            # Serialize with upgrades/other template applies on the same server.
            async with _get_lock(server.id):
                async with AsyncSessionLocal() as hdb:
                    history = UpdateHistory(
                        server_id=server.id, status="running",
                        action=f"template:{template_name}", initiated_by=actor,
                    )
                    hdb.add(history)
                    await hdb.commit()
                    await hdb.refresh(history)
                    history_id = history.id

                success = False
                log_output = ""
                try:
                    from backend.ssh_manager import run_command_stream as _stream
                    await send_fn({"type": "status", "data": "connecting"})
                    result = await _stream(server, cmd, send_fn)
                    success = result.exit_code == 0
                    log_output = getattr(result, "output", "") or ""
                    await send_fn({"type": "complete", "data": {"success": success, "packages": pkg_names}})
                except Exception as exc:
                    await send_fn({"type": "error", "data": str(exc)})
                    log_output = str(exc)
                finally:
                    try:
                        async with AsyncSessionLocal() as hdb:
                            h = await hdb.get(UpdateHistory, history_id)
                            if h is not None:
                                h.status = "success" if success else "error"
                                h.completed_at = datetime.utcnow()
                                h.packages_upgraded = json.dumps([{"name": n} for n in pkg_names]) if success else None
                                h.log_output = log_output[:1_000_000] if log_output else None
                                await hdb.commit()
                    except Exception:
                        pass

    try:
        await asyncio.gather(*[_apply_to_server(s) for s in servers], return_exceptions=True)
    except WebSocketDisconnect:
        pass
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# WebSocket — autoremove
# ---------------------------------------------------------------------------

@router.websocket("/api/ws/apt-update/{server_id}")
async def ws_apt_update(websocket: WebSocket, server_id: int):
    """Run `sudo apt-get update` on the server and stream the output."""
    await websocket.accept()

    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=False)
        if user is None:
            return
        set_actor(user.username)

        server_result = await db.execute(select(Server).where(Server.id == server_id))
        server = server_result.scalar_one_or_none()
        if server is None:
            await websocket.send_json({"type": "error", "data": "Server not found"})
            await websocket.close()
            return

        await websocket.send_json({"type": "status", "data": "connecting"})

        async def send_fn(msg: dict):
            try:
                await websocket.send_json(msg)
            except Exception:
                pass

        try:
            conn_opts = _connect_options(server)
            async with asyncssh.connect(**conn_opts) as conn:
                await send_fn({"type": "status", "data": "running"})
                async with conn.create_process(
                    f"{apt_prefix(server)}apt-get update",
                    stderr=asyncssh.STDOUT,
                ) as proc:
                    async for line in proc.stdout:
                        await send_fn({"type": "output", "data": line})
                    await proc.wait_closed()
                    exit_code = proc.exit_status if proc.exit_status is not None else 1
                await send_fn({
                    "type": "complete",
                    "data": {"success": exit_code == 0, "exit_code": exit_code},
                })
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            await send_fn({"type": "error", "data": str(exc)})
        finally:
            try:
                await websocket.close()
            except Exception:
                pass


@router.websocket("/api/ws/autoremove/{server_id}")
async def ws_autoremove(websocket: WebSocket, server_id: int):
    await websocket.accept()

    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=True)
        if user is None:
            return
        set_actor(user.username)

        server_result = await db.execute(select(Server).where(Server.id == server_id))
        server = server_result.scalar_one_or_none()
        if server is None:
            await websocket.send_json({"type": "error", "data": "Server not found"})
            await websocket.close()
            return
        if await _ws_refuse_if_readonly_root(websocket, db, server, "Autoremove"):
            return

        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
            params = json.loads(raw)
        except Exception:
            params = {}

        packages = params.get("packages", None)  # None = all, [] = all too

        await websocket.send_json({"type": "status", "data": "connecting"})

        async def send_fn(msg: dict):
            try:
                await websocket.send_json(msg)
            except Exception:
                pass

        try:
            from backend.upgrade_manager import run_autoremove
            await run_autoremove(
                server, db,
                packages=packages if packages else None,
                send_fn=send_fn,
            )
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            await send_fn({"type": "error", "data": str(exc)})
        finally:
            try:
                await websocket.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# WebSocket — autoremove-all (multiplexed)
# ---------------------------------------------------------------------------

@router.websocket("/api/ws/autoremove-all")
async def ws_autoremove_all(websocket: WebSocket):
    await websocket.accept()

    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=True)
        if user is None:
            return
        set_actor(user.username)

        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
            params = json.loads(raw)
        except Exception:
            params = {}
        # Optional explicit target set (the dashboard's active filter); omitted = all enabled.
        explicit_ids = params.get("server_ids") or None

        cfg_res = await db.execute(select(ScheduleConfig).where(ScheduleConfig.id == 1))
        cfg = cfg_res.scalar_one_or_none()
        concurrency = cfg.upgrade_concurrency if cfg else 5

        srv_query = select(Server).where(Server.is_enabled == True)
        if explicit_ids:
            srv_query = srv_query.where(Server.id.in_(explicit_ids))
        srv_res = await db.execute(srv_query)
        servers = srv_res.scalars().all()

        from backend.fs_guard import root_fs_block_reason
        to_clean = []
        fs_skipped: list[tuple[Server, str]] = []  # read-only / overlay roots (issue #86)
        for s in servers:
            chk_res = await db.execute(
                select(UpdateCheck)
                .where(UpdateCheck.server_id == s.id)
                .order_by(UpdateCheck.checked_at.desc())
                .limit(1)
            )
            chk = chk_res.scalar_one_or_none()
            if chk and (chk.autoremove_count or 0) > 0:
                fs_block = await root_fs_block_reason(db, s)
                if fs_block:
                    fs_skipped.append((s, fs_block))
                    continue
                to_clean.append(s)

        # Task row (issue #62) — durable record of this fleet run.
        task = await task_queue.create_task(
            db, "autoremove_all", label="Autoremove fleet",
            initiated_by=user.username, progress_total=len(to_clean),
        )
        task_id = task.id
        await task_queue.start_task(db, task_id)

    # Informational only — the Task row exists regardless. This send sits BEFORE
    # the try/finally that finalises the task, so letting a disconnected client
    # raise here would strand the task as permanently 'running' (and leak the log
    # flusher), which is exactly what the reconciler then has to clean up.
    try:
        await websocket.send_json({"type": "task", "data": {"task_id": task_id}})
    except Exception:
        pass

    semaphore = asyncio.Semaphore(concurrency)
    log_writer = task_queue.TaskLogWriter(task_id)
    log_writer.start()
    histories: list = []

    # Graceful stop (issue #62) — same pattern as ws_upgrade_all: a server task
    # only checks cancel_event right after acquiring the semaphore, before
    # run_autoremove() (and the real _upgrade_locks lock it takes internally) is
    # called, so an in-flight autoremove always finishes and the lock is never
    # bypassed. A background listener (not a FIRST_COMPLETED race) so a finished
    # listener never cancels in-flight work.
    cancel_event = asyncio.Event()
    cancel_actor = user.username

    async def _send_skipped(server_id: int, server_name: str | None, reason: str, *, cancelled: bool = False) -> None:
        try:
            payload = {"type": "skipped", "server_id": server_id, "server_name": server_name,
                       "data": f"Skipped — {reason}."}
            if cancelled:
                payload["cancelled"] = True
            await websocket.send_json(payload)
        except Exception:
            pass

    for srv, reason in fs_skipped:
        await _send_skipped(srv.id, srv.name, reason)

    async def _mark_task_cancel_requested():
        try:
            async with AsyncSessionLocal() as tdb:
                await task_queue.request_cancel(tdb, task_id)
        except Exception:
            pass

    async def _listen_for_cancel():
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if msg.get("action") == "cancel" and not cancel_event.is_set():
                    cancel_event.set()
                    logging.getLogger(__name__).info(
                        "Autoremove-all cancelled by %s (%d server(s) targeted)",
                        cancel_actor, len(to_clean),
                    )
                    asyncio.create_task(_mark_task_cancel_requested())
                    try:
                        await websocket.send_json({"type": "status", "data": "cancelling"})
                    except Exception:
                        pass
        except WebSocketDisconnect:
            pass
        except Exception:
            pass

    listener_task = asyncio.create_task(_listen_for_cancel())
    cancel_watcher = task_queue.watch_task_cancel(task_id, cancel_event)

    async def _do(server: Server):
        async with semaphore:
            if cancel_event.is_set():
                await _send_skipped(server.id, server.name, "Cancelled by admin", cancelled=True)
                return
            async with AsyncSessionLocal() as session:
                async def send_fn(msg: dict):
                    msg["server_id"] = server.id
                    msg["server_name"] = server.name
                    log_writer.write(task_queue.format_task_log_line(msg))
                    try:
                        await websocket.send_json(msg)
                    except Exception:
                        pass

                from backend.upgrade_manager import run_autoremove
                h = await run_autoremove(server, session, packages=None, send_fn=send_fn)
                histories.append((server, h))
                try:
                    async with AsyncSessionLocal() as pdb:
                        await task_queue.increment_task_progress(pdb, task_id)
                except Exception:
                    pass

    try:
        await asyncio.gather(*[_do(s) for s in to_clean])
    except WebSocketDisconnect:
        pass
    finally:
        listener_task.cancel()
        cancel_watcher.cancel()
        try:
            await listener_task
        except (asyncio.CancelledError, Exception):
            pass
        try:
            await cancel_watcher
        except (asyncio.CancelledError, Exception):
            pass
        if cancel_event.is_set():
            try:
                await websocket.send_json({"type": "complete", "data": {"cancelled": True}})
            except Exception:
                pass

        await log_writer.close()
        success_count = sum(1 for _, h in histories if h.status == "success")
        error_count = sum(1 for _, h in histories if h.status == "error")
        skipped_count = max(0, len(to_clean) - len(histories))
        if cancel_event.is_set():
            task_final_status = "cancelled"
        elif error_count > 0:
            task_final_status = "error"
        else:
            task_final_status = "success"
        task_detail = (
            f"{success_count} succeeded, {error_count} failed, {skipped_count} skipped "
            f"(of {len(to_clean)} targeted)"
        )
        try:
            async with AsyncSessionLocal() as tdb:
                await task_queue.finish_task(tdb, task_id, task_final_status, detail=task_detail)
        except Exception:
            logging.getLogger(__name__).warning("Could not finalize task %s for autoremove-all", task_id)

        try:
            await websocket.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# WebSocket — rolling reboot orchestration (issue #56)
# ---------------------------------------------------------------------------

async def _tcp_reachable(host: str, port: int, timeout: float = 3.0) -> bool:
    """Best-effort TCP connect — mirrors the helper used by `_job_ping_all`."""
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout
        )
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return True
    except Exception:
        return False


async def _group_servers_by_ring(servers: list[Server], db: AsyncSession) -> dict[str, list[Server]]:
    """Group *servers* by their ``ring:*`` tag (alphabetical), defaulting to
    ``ring:default`` when no ring tag is present.

    Thin wrapper around ``backend.rollout.group_servers_by_ring`` — the single
    shared implementation (issue #62) that replaced this function's own inline
    grouping and the near-identical copy that used to live in
    ``backend/scheduler.py``'s auto-upgrade staged-rollout job (issue #41).
    Rebooting doesn't have an ``order:N`` dependency-ordering concept the way
    upgrades do, so order-tag sorting is left off here.
    """
    from backend.rollout import group_servers_by_ring
    return await group_servers_by_ring(db, servers, apply_order_tag=False)


@router.websocket("/api/ws/reboot-all")
async def ws_reboot_all(websocket: WebSocket):
    """Rolling reboot across the fleet (issue #56).

    - Servers are processed grouped by ``ring:*`` tag in alphabetical order
      (``ring:default`` for untagged), mirroring the staged-rollout helper
      shared with auto-upgrade.
    - Within each ring, servers are rebooted in batches of ``reboot_batch_size``.
      After each batch we wait ``reboot_batch_wait_minutes`` before the next
      batch (skipped after the final batch of the final ring).
    - For every server we stream phase updates: ``rebooting`` → ``waiting`` →
      ``back`` (or ``failed`` on timeout / SSH error).
    - The rollout aborts before promoting to the next batch if any server in
      the just-completed batch failed to come back, or if its most recent
      ``update_history`` row is in the ``error`` state.
    """
    await websocket.accept()
    logger_local = logging.getLogger(__name__)

    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=True)
        if user is None:
            return
        set_actor(user.username)

        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
            params = json.loads(raw)
        except Exception:
            params = {}

        explicit_ids = params.get("server_ids") or None

        cfg_res = await db.execute(select(ScheduleConfig).where(ScheduleConfig.id == 1))
        cfg = cfg_res.scalar_one_or_none()
        upgrade_concurrency = cfg.upgrade_concurrency if cfg else 5
        # Fall back to upgrade_concurrency if reboot_batch_size hasn't been set
        batch_size = (cfg.reboot_batch_size if cfg and cfg.reboot_batch_size else upgrade_concurrency) or 3
        if batch_size < 1:
            batch_size = 1
        batch_wait_seconds = max(0, (cfg.reboot_batch_wait_minutes if cfg else 5)) * 60
        reboot_timeout_seconds = max(60, (cfg.reboot_timeout_minutes if cfg else 10) * 60)

        async def _send_skipped(server_id: int, server_name: str | None, reason: str, *, cancelled: bool = False) -> None:
            """Terminal, non-failure message so the client can account for every
            server it targeted instead of reporting 'stream ended early'."""
            try:
                payload = {"type": "skipped", "server_id": server_id,
                           "server_name": server_name, "phase": "skipped",
                           "data": f"Skipped — {reason}."}
                if cancelled:
                    payload["cancelled"] = True
                await websocket.send_json(payload)
            except Exception:
                pass

        # Default target set: all enabled servers with reboot_required=True
        if explicit_ids:
            # Load the disabled ones too so each gets an explicit skip message.
            srv_res = await db.execute(select(Server).where(Server.id.in_(explicit_ids)))
            found = list(srv_res.scalars().all())
            found_ids = {s.id for s in found}
            for missing in dict.fromkeys(explicit_ids):
                if missing not in found_ids:
                    await _send_skipped(missing, None, "Server not found")
            servers = []
            for s in found:
                if not s.is_enabled:
                    await _send_skipped(s.id, s.name, "Server is disabled")
                    continue
                servers.append(s)
        else:
            srv_res = await db.execute(select(Server))
            all_servers = list(srv_res.scalars().all())
            # Filter to enabled servers whose latest check has reboot_required=True
            servers = []
            for s in all_servers:
                if not s.is_enabled:
                    await _send_skipped(s.id, s.name, "Server is disabled")
                    continue
                chk_res = await db.execute(
                    select(UpdateCheck)
                    .where(UpdateCheck.server_id == s.id)
                    .order_by(UpdateCheck.checked_at.desc())
                    .limit(1)
                )
                chk = chk_res.scalar_one_or_none()
                if chk and chk.reboot_required:
                    servers.append(s)
                else:
                    await _send_skipped(s.id, s.name, "No reboot required")

        # Maintenance windows apply to reboots too (the single-server reboot already
        # checks); an admin can pass override_window, as with upgrade-all.
        from backend.routers.maintenance import window_block_reason
        override_window = bool(params.get("override_window", False)) and user.is_admin
        allowed = []
        for s in servers:
            block = await window_block_reason(db, s.id, override=override_window)
            if block:
                await _send_skipped(s.id, s.name, block)
            else:
                allowed.append(s)
        servers = allowed

        if not servers:
            await websocket.send_json({
                "type": "complete",
                "data": {"success": True, "message": "No servers require reboot"},
            })
            await websocket.close()
            return

        rings = await _group_servers_by_ring(servers, db)

        # Task row (issue #62) — durable record of this rolling reboot.
        task = await task_queue.create_task(
            db, "reboot_all", label="Rolling reboot",
            initiated_by=user.username, progress_total=len(servers),
        )
        task_id = task.id
        await task_queue.start_task(db, task_id)

    ring_names = sorted(rings.keys())
    log_writer = task_queue.TaskLogWriter(task_id)
    log_writer.start()
    done_count = 0

    async def send(msg: dict):
        log_writer.write(task_queue.format_task_log_line(msg))
        try:
            await websocket.send_json(msg)
        except Exception:
            pass

    # Informational only — the Task row exists regardless. This send sits BEFORE
    # the try/finally that finalises the task, so letting a disconnected client
    # raise here would strand the task as permanently 'running' (and leak the log
    # flusher), which is exactly what the reconciler then has to clean up.
    try:
        await websocket.send_json({"type": "task", "data": {"task_id": task_id}})
    except Exception:
        pass

    # Graceful stop (issue #62). Reuses the existing ring-failure abort path
    # (aborted flag / "abort" message) rather than adding a parallel one — a
    # cancel just supplies reason="cancelled" instead of "history_errors" /
    # "reboot_timeout". Servers already dispatched via asyncio.gather() for the
    # current batch always finish (killing a reboot mid-flight is pointless
    # anyway); cancel_event is only consulted before starting the next batch/ring,
    # and interrupts the inter-batch wait early. A background listener (not an
    # asyncio.wait(FIRST_COMPLETED) race) so a finished listener never itself
    # aborts in-flight work.
    cancel_event = asyncio.Event()
    cancel_actor = user.username

    async def _mark_task_cancel_requested():
        try:
            async with AsyncSessionLocal() as tdb:
                await task_queue.request_cancel(tdb, task_id)
        except Exception:
            pass

    async def _listen_for_cancel():
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if msg.get("action") == "cancel" and not cancel_event.is_set():
                    cancel_event.set()
                    logger_local.info(
                        "Rolling reboot cancelled by %s (%d server(s) targeted)",
                        cancel_actor, len(servers),
                    )
                    asyncio.create_task(_mark_task_cancel_requested())
                    try:
                        await websocket.send_json({"type": "status", "data": "cancelling"})
                    except Exception:
                        pass
        except WebSocketDisconnect:
            pass
        except Exception:
            pass

    listener_task = asyncio.create_task(_listen_for_cancel())
    cancel_watcher = task_queue.watch_task_cancel(task_id, cancel_event)

    await send({
        "type": "plan",
        "data": {
            "rings": [
                {"name": rn, "servers": [{"id": s.id, "name": s.name} for s in rings[rn]]}
                for rn in ring_names
            ],
            "batch_size": batch_size,
            "batch_wait_minutes": batch_wait_seconds // 60,
            "reboot_timeout_minutes": reboot_timeout_seconds // 60,
        },
    })

    aborted = False
    abort_reason: str | None = None

    async def _reboot_one(server: Server):
        """Trigger reboot via SSH and stream the per-server phases."""
        await send({"server_id": server.id, "server_name": server.name, "type": "status", "phase": "rebooting"})
        sudo = sudo_prefix(server)
        try:
            # Same pattern as POST /api/servers/{id}/reboot — exit 255 is normal
            # because SSH drops as the server reboots.
            result = await run_command(server, f"{sudo}reboot", timeout=15)
            if result.exit_code not in (0, 255):
                await send({
                    "server_id": server.id,
                    "server_name": server.name,
                    "type": "error",
                    "data": result.stderr or "Reboot command failed",
                })
                await send({"server_id": server.id, "server_name": server.name, "type": "complete",
                            "data": {"success": False, "phase": "failed"}})
                return False
        except Exception as exc:
            await send({"server_id": server.id, "server_name": server.name, "type": "error",
                        "data": f"reboot SSH error: {exc}"})
            await send({"server_id": server.id, "server_name": server.name, "type": "complete",
                        "data": {"success": False, "phase": "failed"}})
            return False

        # Schedule the post-reboot check (same as the per-server REST endpoint)
        try:
            from backend.scheduler import schedule_reboot_check
            schedule_reboot_check(server.id)
        except Exception as exc:
            logger_local.warning("Could not schedule post-reboot check for %s: %s", server.name, exc)

        # Poll TCP-reachability up to the configured timeout. Wait a small
        # initial delay so we don't catch the server before sshd shuts down.
        await send({"server_id": server.id, "server_name": server.name, "type": "status", "phase": "waiting"})
        await asyncio.sleep(15)
        deadline = asyncio.get_event_loop().time() + reboot_timeout_seconds
        poll_interval = 10
        while asyncio.get_event_loop().time() < deadline:
            if await _tcp_reachable(server.hostname, server.ssh_port, timeout=3.0):
                await send({"server_id": server.id, "server_name": server.name,
                            "type": "status", "phase": "back"})
                await send({"server_id": server.id, "server_name": server.name,
                            "type": "complete", "data": {"success": True, "phase": "back"}})
                return True
            await asyncio.sleep(poll_interval)

        await send({"server_id": server.id, "server_name": server.name,
                    "type": "status", "phase": "failed"})
        await send({"server_id": server.id, "server_name": server.name,
                    "type": "complete", "data": {"success": False, "phase": "failed"}})
        return False

    async def _check_recent_history_errors(server_ids: list[int]) -> bool:
        """Return True if any of *server_ids* has a recent error in update_history."""
        from backend.models import UpdateHistory
        from datetime import datetime, timedelta, timezone as _tz
        if not server_ids:
            return False
        try:
            async with AsyncSessionLocal() as ndb:
                # Use a generous window — covers the upgrade that triggered the reboot.
                cutoff = datetime.now(_tz.utc).replace(tzinfo=None) - timedelta(hours=2)
                res = await ndb.execute(
                    select(UpdateHistory).where(
                        UpdateHistory.server_id.in_(server_ids),
                        UpdateHistory.started_at >= cutoff,
                        UpdateHistory.status == "error",
                    )
                )
                return len(list(res.scalars().all())) > 0
        except Exception:
            return False

    # Tracks servers already handed to asyncio.gather() for a batch — used to report
    # every not-yet-dispatched server as cancelled+skipped if the run is stopped.
    processed_ids: set[int] = set()

    try:
        for ring_idx, ring_name in enumerate(ring_names):
            if aborted:
                break
            if cancel_event.is_set():
                aborted = True
                abort_reason = "cancelled"
                await send({"type": "abort", "data": {"ring": ring_name, "reason": "cancelled"}})
                break
            ring_servers = rings[ring_name]
            await send({"type": "ring_start", "data": {
                "name": ring_name,
                "server_count": len(ring_servers),
                "ring_index": ring_idx,
                "ring_total": len(ring_names),
            }})

            # Process this ring in batches of batch_size
            for batch_start in range(0, len(ring_servers), batch_size):
                if aborted:
                    break
                if cancel_event.is_set():
                    aborted = True
                    abort_reason = "cancelled"
                    await send({"type": "abort", "data": {"ring": ring_name, "reason": "cancelled"}})
                    break
                batch = ring_servers[batch_start:batch_start + batch_size]
                processed_ids.update(s.id for s in batch)
                await send({"type": "batch_start", "data": {
                    "ring": ring_name,
                    "size": len(batch),
                    "server_ids": [s.id for s in batch],
                }})

                results = await asyncio.gather(*[_reboot_one(s) for s in batch])
                batch_failed = not all(results)

                # Inspect update_history for errors on the just-rebooted servers
                history_failed = await _check_recent_history_errors([s.id for s in batch])

                done_count += len(batch)
                try:
                    async with AsyncSessionLocal() as pdb:
                        await task_queue.update_task_progress(pdb, task_id, done=done_count)
                except Exception:
                    pass

                if batch_failed or history_failed:
                    abort_reason = (
                        "history_errors" if history_failed and not batch_failed
                        else ("reboot_timeout" if batch_failed and not history_failed
                              else "reboot_timeout_and_history_errors")
                    )
                    await send({"type": "abort", "data": {"ring": ring_name, "reason": abort_reason}})
                    aborted = True
                    break

                # Wait between batches — skip after the very last batch of the
                # very last ring.
                last_batch = (batch_start + batch_size) >= len(ring_servers)
                last_ring = ring_idx == len(ring_names) - 1
                if not (last_batch and last_ring) and batch_wait_seconds > 0:
                    await send({"type": "batch_wait", "data": {"seconds": batch_wait_seconds}})
                    # Cancellable wait: a cancel during the inter-batch pause stops the
                    # rollout immediately instead of sleeping out the full delay. The
                    # cancel_event check at the top of the next loop iteration does the
                    # actual abort/skip bookkeeping.
                    try:
                        await asyncio.wait_for(cancel_event.wait(), timeout=batch_wait_seconds)
                    except asyncio.TimeoutError:
                        pass

        if cancel_event.is_set():
            # Every server not yet handed to a batch — report it the same way the
            # pre-filter skips (disabled / no reboot required / not found) do.
            remaining = [s for rn in ring_names for s in rings[rn] if s.id not in processed_ids]
            for s in remaining:
                await _send_skipped(s.id, s.name, "Cancelled by admin", cancelled=True)

        await send({"type": "complete", "data": {"success": not aborted, "aborted": aborted}})

    except WebSocketDisconnect:
        aborted = True
        abort_reason = abort_reason or "disconnected"
    except Exception as exc:
        aborted = True
        abort_reason = abort_reason or "error"
        await send({"type": "error", "data": str(exc)})
    finally:
        listener_task.cancel()
        cancel_watcher.cancel()
        try:
            await listener_task
        except (asyncio.CancelledError, Exception):
            pass
        try:
            await cancel_watcher
        except (asyncio.CancelledError, Exception):
            pass

        await log_writer.close()
        if abort_reason == "cancelled":
            task_final_status = "cancelled"
        elif aborted:
            task_final_status = "error"
        else:
            task_final_status = "success"
        task_detail = (
            f"Completed {done_count} of {len(servers)} targeted server(s)"
            if not aborted else f"Aborted ({abort_reason}) after {done_count} of {len(servers)} server(s)"
        )
        try:
            async with AsyncSessionLocal() as tdb:
                await task_queue.finish_task(tdb, task_id, task_final_status, detail=task_detail)
        except Exception:
            logger_local.warning("Could not finalize task %s for reboot-all", task_id)

        try:
            await websocket.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# .deb file installation — URL validation
# ---------------------------------------------------------------------------

class DebUrlRequest(BaseModel):
    url: str


@router.post("/api/servers/{server_id}/validate-deb-url")
async def validate_deb_url(
    server_id: int,
    body: DebUrlRequest,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    """HEAD-request the URL from the dashboard container to validate it is a .deb file.

    Admin-only: it makes the server issue an outbound request to a caller-supplied
    URL, and it is the entry point of the admin-only .deb install flow.
    """
    url = body.url.strip()
    if not url.lower().startswith(("http://", "https://")):
        return {"valid": False, "error": "URL must start with http:// or https://"}

    # SSRF protection: resolve the hostname and block private/loopback/link-local ranges
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        if not hostname:
            return {"valid": False, "error": "Invalid URL: could not parse hostname"}
        resolved_ip = socket.gethostbyname(hostname)
        ip_obj = ipaddress.ip_address(resolved_ip)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
            return {"valid": False, "error": "URL hostname resolves to a private or reserved address"}
    except socket.gaierror:
        return {"valid": False, "error": "URL hostname could not be resolved"}
    except Exception:
        return {"valid": False, "error": "Invalid URL"}

    # Reconstruct the URL from parsed + validated components so the request
    # target is never derived directly from the raw user-supplied string.
    # This breaks the CodeQL taint chain and prevents any parser-confusion
    # attacks where urlparse() and the HTTP client disagree on the host.
    port_part = f":{parsed.port}" if parsed.port else ""
    safe_url = f"{parsed.scheme}://{resolved_ip}{port_part}{parsed.path}"
    if parsed.query:
        safe_url += f"?{parsed.query}"

    try:
        # follow_redirects=False: redirects could point to a private IP, bypassing the check above.
        # Host header is set to the original hostname so the server responds correctly.
        async with httpx.AsyncClient(follow_redirects=False, timeout=10) as client:
            resp = await client.head(safe_url, headers={"Host": hostname})
    except httpx.TimeoutException:
        return {"valid": False, "error": "Request timed out"}
    except httpx.RequestError:
        return {"valid": False, "error": "Request failed: could not connect to host"}
    except Exception:
        logging.getLogger(__name__).exception("Unexpected error validating deb URL")
        return {"valid": False, "error": "Request failed"}

    if resp.status_code in (301, 302, 303, 307, 308):
        return {"valid": False, "error": "URL redirects — please use the final direct download URL"}
    if resp.status_code != 200:
        return {"valid": False, "error": f"Server returned HTTP {resp.status_code}"}

    content_type = resp.headers.get("content-type", "")
    is_deb = (
        "debian" in content_type
        or "octet-stream" in content_type
        or url.lower().split("?")[0].endswith(".deb")
    )
    if not is_deb:
        return {"valid": False, "error": f"URL does not appear to be a .deb file (Content-Type: {content_type})"}

    filename = url.split("/")[-1].split("?")[0] or "package.deb"
    filename = re.sub(r"[^a-zA-Z0-9._\-+]", "_", filename)
    if not filename.endswith(".deb"):
        filename += ".deb"

    content_length = resp.headers.get("content-length")
    return {
        "valid": True,
        "filename": filename,
        "content_length": int(content_length) if content_length else None,
    }


# ---------------------------------------------------------------------------
# .deb file installation — file upload (SCP to remote /tmp/)
# ---------------------------------------------------------------------------

@router.post("/api/servers/{server_id}/upload-deb")
async def upload_deb(
    server_id: int,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_admin),
):
    """Receive a .deb file and copy it to /tmp/ on the target server via SFTP.

    Admin-only: staging a .deb is the first half of installing one, whose
    maintainer scripts run as root on the target.
    """
    server = await _get_server(server_id, db)

    if not (file.filename or "").lower().endswith(".deb"):
        raise HTTPException(status_code=400, detail="File must be a .deb package")

    # Check the size before reading: the upload is spooled to disk, and reading an
    # oversized one into memory first is what the limit is meant to prevent.
    max_bytes = 500 * 1024 * 1024
    if file.size is not None and file.size > max_bytes:
        raise HTTPException(status_code=400, detail="File too large (max 500 MB)")
    contents = await file.read(max_bytes + 1)
    if len(contents) > max_bytes:
        raise HTTPException(status_code=400, detail="File too large (max 500 MB)")

    safe_name = re.sub(r"[^a-zA-Z0-9._\-+]", "_", file.filename or "package.deb")
    if not safe_name.endswith(".deb"):
        safe_name += ".deb"
    remote_path = f"/tmp/{safe_name}"

    try:
        async with asyncssh.connect(**_connect_options(server)) as conn:
            async with conn.start_sftp_client() as sftp:
                await sftp.putfo(io.BytesIO(contents), remote_path)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"SFTP upload failed: {exc}")

    return {"remote_path": remote_path, "filename": safe_name, "size": len(contents)}


# ---------------------------------------------------------------------------
# .deb file installation — WebSocket (download URL or install pre-uploaded)
# ---------------------------------------------------------------------------

@router.websocket("/api/ws/install-deb/{server_id}")
async def ws_install_deb(websocket: WebSocket, server_id: int):
    await websocket.accept()

    async with AsyncSessionLocal() as db:
        user = await ws_authenticate(websocket, db, admin=True)
        if user is None:
            return
        # Admin-only: a .deb's maintainer scripts run as root, so installing one is
        # arbitrary remote code execution. Authenticating alone would let any
        # read-only account install a crafted package and take over every host.
        if not user.is_admin:
            await websocket.send_json({"type": "error", "data": "Installing packages requires an administrator account."})
            await websocket.close(code=1008)
            return
        set_actor(user.username)

        server_result = await db.execute(select(Server).where(Server.id == server_id))
        server = server_result.scalar_one_or_none()
        if server is None:
            await websocket.send_json({"type": "error", "data": "Server not found"})
            await websocket.close()
            return
        if await _ws_refuse_if_readonly_root(websocket, db, server, "Install"):
            return

        try:
            raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
            params = json.loads(raw)
        except Exception:
            params = {}

        async def send_fn(msg: dict):
            try:
                await websocket.send_json(msg)
            except Exception:
                pass

        source = params.get("source", "url")  # "url" | "remote"

        try:
            from backend.ssh_manager import run_command_stream

            if source == "url":
                url = params.get("url", "").strip()
                if not url.lower().startswith(("http://", "https://")):
                    await send_fn({"type": "error", "data": "Invalid URL"})
                    await websocket.close()
                    return

                filename = url.split("/")[-1].split("?")[0] or "package.deb"
                filename = re.sub(r"[^a-zA-Z0-9._\-+]", "_", filename)
                if not filename.endswith(".deb"):
                    filename += ".deb"
                remote_path = shlex.quote(f"/tmp/{filename}")

                await send_fn({"type": "status", "data": "downloading"})
                dl_cmd = f"wget -O {remote_path} {shlex.quote(url)}"
                dl_result = await run_command_stream(server, dl_cmd, send_fn, timeout=300)
                if dl_result.exit_code != 0:
                    await send_fn({"type": "complete", "data": {"success": False, "error": "Download failed"}})
                    return

            elif source == "remote":
                path = params.get("path", "")
                if not re.fullmatch(r"/tmp/[a-zA-Z0-9._\-+]+\.deb", path):
                    await send_fn({"type": "error", "data": "Invalid remote path"})
                    await websocket.close()
                    return
                remote_path = shlex.quote(path)

            else:
                await send_fn({"type": "error", "data": "Invalid source"})
                await websocket.close()
                return

            # Install with dpkg
            await send_fn({"type": "status", "data": "installing"})
            install_cmd = f"{apt_prefix(server, 'dpkg')}dpkg {dpkg_conffile_opts()} -i {remote_path}"
            await run_command_stream(server, install_cmd, send_fn, timeout=300)

            # Fix any missing dependencies
            await send_fn({"type": "status", "data": "fixing_deps"})
            fix_cmd = f"{apt_prefix(server)}apt-get install -f -y {conffile_opts()}"
            fix_result = await run_command_stream(server, fix_cmd, send_fn, timeout=300)

            # Clean up temp file
            await run_command(server, f"rm -f {remote_path}", timeout=10)

            success = fix_result.exit_code == 0
            await send_fn({"type": "complete", "data": {"success": success}})

            if success:
                from backend.update_checker import check_server
                from backend.database import AsyncSessionLocal as ASL

                async def _bg():
                    async with ASL() as bg_db:
                        from sqlalchemy import select as _sel
                        srv = (await bg_db.execute(_sel(Server).where(Server.id == server_id))).scalar_one_or_none()
                        if srv:
                            await check_server(srv, bg_db)

                asyncio.create_task(_bg())

        except WebSocketDisconnect:
            pass
        except Exception as exc:
            await send_fn({"type": "error", "data": str(exc)})
        finally:
            try:
                await websocket.close()
            except Exception:
                pass
