"""
Update checker — runs apt commands over SSH and stores results.

Apt list --upgradable output format:
  libssl3/jammy-security 3.0.2-0ubuntu1.14 amd64 [upgradable from: 3.0.2-0ubuntu1.12]
  some-pkg/jammy-updates,jammy-security 1.2.3 amd64 [upgradable from: 1.2.2]
  phased-pkg/jammy-updates 1.0 amd64 [upgradable from: 0.9] (50%)
"""

import asyncio
import json
import logging
import re
import shlex
from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models import Server, ServerStats, ServerTag, Tag, UpdateCheck
from backend.ssh_manager import apt_prefix, run_command, sudo_prefix

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

# Matches: name/repo[,repo...] version arch [upgradable from: old_ver] [(phased%)]
# Commands run under LC_ALL=C (ssh_manager.C_LOCALE_PREFIX), but the bracket
# label is matched loosely anyway — `[aktualisierbar von: …]`, `[pouvant être mis
# à jour depuis : …]` — so a host where the locale override doesn't take still
# lists its updates instead of silently reporting none (issue #108). The label
# never contains ':'; the version after it may (epochs: `1:2.3-4`).
_APT_LINE_RE = re.compile(
    r"^(?P<name>[^/]+)/(?P<repos>\S+)\s+(?P<new_ver>\S+)\s+\S+\s+\[[^\]:]+:\s*(?P<old_ver>[^\]]+)\]"
    r"(?:\s+\((?P<phased>\d+)%\))?"
)

# Kernel package patterns for Debian/Ubuntu (new installs pulled in by meta-packages)
_KERNEL_PKG_RE = re.compile(
    r"^linux-(image|headers|modules|modules-extra|tools|buildinfo|libc-dev|source|doc)-\d"
)


def _parse_dist_upgrade_dry_run(output: str) -> tuple[list[str], list[str]]:
    """Parse 'apt-get dist-upgrade --dry-run' output.

    Returns:
        new_packages  — names of packages that will be freshly installed
                        (e.g. new kernel version pulled in by linux-generic upgrade)
        kept_back     — names of packages that apt-get upgrade leaves untouched
                        because they have new dependencies (require dist-upgrade)
    """
    new_packages: list[str] = []
    kept_back: list[str] = []

    # Scan for both sections in one pass
    section: str | None = None
    for line in output.splitlines():
        if "The following NEW packages will be installed:" in line:
            section = "new"
            continue
        if "The following packages have been kept back:" in line:
            section = "kept"
            continue
        if section:
            if line.startswith("  "):
                if section == "new":
                    new_packages.extend(line.split())
                else:
                    kept_back.extend(line.split())
            else:
                section = None
    return new_packages, kept_back


def _parse_autoremove_packages(output: str) -> list[str]:
    """Extract package names from apt-get --dry-run autoremove output."""
    packages = []
    in_section = False
    for line in output.splitlines():
        if "The following packages will be REMOVED:" in line:
            in_section = True
            continue
        if in_section:
            if line.startswith("  "):
                packages.extend(line.split())
            else:
                in_section = False
    return packages


def _parse_apt_cache_show(output: str) -> dict[str, str]:
    """Parse `apt-cache show` output, returning {package_name: short_description}."""
    descriptions: dict[str, str] = {}
    current_pkg: str | None = None
    for line in output.splitlines():
        if line.startswith("Package: "):
            current_pkg = line[9:].strip()
        elif line.startswith("Description") and ": " in line and current_pkg:
            desc = line[line.index(": ") + 2:].strip()
            if desc and current_pkg not in descriptions:
                descriptions[current_pkg] = desc
    return descriptions


def _parse_apt_upgradable(output: str) -> list[dict]:
    """Parse `apt list --upgradable` output into a list of package dicts."""
    packages = []
    for line in output.splitlines():
        line = line.strip()
        if not line or line.startswith("Listing..."):
            continue
        m = _APT_LINE_RE.match(line)
        if not m:
            continue
        repos_raw = m.group("repos")
        repos = repos_raw.split(",")
        is_security = any(
            "-security" in r or "/updates" in r for r in repos
        )
        packages.append({
            "name": m.group("name"),
            "current_version": m.group("old_ver").strip(),
            "available_version": m.group("new_ver"),
            "repository": repos[0],
            "is_security": is_security,
            "is_phased": m.group("phased") is not None,
        })
    return packages


async def _gather_stats(server: Server) -> dict:
    """Gather server stats in parallel: uptime, kernel, disk, packages, apt cache age, cpu, mem."""
    commands = {
        "uptime": "cat /proc/uptime",
        "kernel": "uname -r",
        "disk": "df -P / | awk 'NR==2{print $5}'",
        "pkg_count": "dpkg --list 2>/dev/null | grep -c '^ii'",
        "apt_cache": "stat -c %Y /var/cache/apt/pkgcache.bin 2>/dev/null || echo ''",
        # Detect OS: PBS (proxmox-backup-manager) → PMG (pmgversion) → PVE (pveversion,
        # else the pve-manager package) → Armbian → os-release → lsb_release.
        # Proxmox products are identified only from their own packages, never from
        # a `-pve` kernel: an LXC container shares the host's kernel, so `uname -r`
        # inside a plain Debian container on a PVE host reports `…-pve` and the
        # container was labelled "Proxmox VE (7.0.14-30-pve)" — with the *kernel*
        # major matched against the PVE 7 EOL date and pveupgrade offered on a box
        # that doesn't have it (issue #101).
        "os_info": (
            "if command -v proxmox-backup-manager > /dev/null 2>&1; then "
            "  ver=$(proxmox-backup-manager version 2>/dev/null | awk '/proxmox-backup-server/ {print $2; exit}'); "
            "  if [ -z \"$ver\" ]; then ver=$(dpkg-query -W -f='${Version}' proxmox-backup-server 2>/dev/null); fi; "
            "  echo \"Proxmox Backup Server ${ver}\"; "
            "elif command -v pmgversion > /dev/null 2>&1; then "
            "  ver=$(pmgversion 2>/dev/null | cut -d/ -f2); "
            "  echo \"Proxmox Mail Gateway ${ver}\"; "
            "elif command -v pveversion > /dev/null 2>&1; then "
            "  ver=$(pveversion 2>/dev/null | cut -d/ -f2); "
            "  echo \"Proxmox VE ${ver}\"; "
            # (only an *installed* package — `rc`, removed with configs left, still has a version)
            "elif ver=$(dpkg-query -W -f='${db:Status-Abbrev}${Version}' pve-manager 2>/dev/null | sed -n 's/^ii *//p') && [ -n \"$ver\" ]; then "
            "  echo \"Proxmox VE ${ver}\"; "
            "elif [ -f /etc/armbian-release ]; then "
            "  . /etc/armbian-release 2>/dev/null; "
            "  echo \"Armbian ${VERSION} ${IMAGE_TYPE} (${BOARD_NAME})\"; "
            "elif [ -f /etc/os-release ]; then "
            "  . /etc/os-release 2>/dev/null; "
            "  echo \"${PRETTY_NAME}\"; "
            "else "
            "  lsb_release -ds 2>/dev/null || uname -o 2>/dev/null || echo Unknown; "
            "fi"
        ),
        # Virtualisation type: none=bare-metal, kvm/vmware/…=VM, lxc/docker=container
        # systemd-detect-virt exits 1 on bare-metal ("none") — force exit 0 so the
        # fallback doesn't append a second line of output.
        "virt": "systemd-detect-virt 2>/dev/null; true",
        "cpu": "nproc 2>/dev/null || grep -c '^processor' /proc/cpuinfo 2>/dev/null || echo ''",
        "mem": "free -m 2>/dev/null | awk '/^Mem:/{print $2}' || awk '/^MemTotal:/{printf \"%d\", $2/1024}' /proc/meminfo 2>/dev/null || echo ''",
        # All IPs on the server — used to detect if this machine is the Docker host
        "host_ips": "hostname -I 2>/dev/null || ip addr show | grep -oP 'inet \\K[0-9.]+' | tr '\\n' ' ' || echo ''",
        # mtime of /lib/modules/<running-kernel> — close approximation of kernel install date
        "kernel_install_date": "stat -c %Y /lib/modules/$(uname -r) 2>/dev/null || echo ''",
        # Snapshot capability detection (issue #35) — BTRFS/ZFS root or LXC container
        "snapshot_capability": (
            "fs=$(stat -f -c %T / 2>/dev/null || echo unknown); "
            "if [ \"$fs\" = btrfs ]; then echo btrfs; "
            "elif [ \"$fs\" = zfs ]; then echo zfs; "
            "elif [ -f /.dockerenv ] || systemd-detect-virt 2>/dev/null | grep -qE '^(lxc|docker)$'; then echo container; "
            "else echo none; fi"
        ),
        # Root filesystem mode (issue #86): 'ro' when / is mounted read-only,
        # 'overlay' for a RAM-backed overlay root (Raspberry Pi OS overlay file
        # system, Ubuntu overlayroot) where package changes vanish at reboot,
        # else 'rw'. Docker/podman containers also run on an overlay root, but
        # their writable layer persists, so they are not flagged as overlay.
        # `set --` splits findmnt's space-padded columns without a subshell.
        "root_fs_mode": (
            "line=$(findmnt -n -o FSTYPE,OPTIONS / 2>/dev/null | tail -n 1); "
            "[ -n \"$line\" ] || line=$(awk '$2==\"/\"{t=$3\" \"$4} END{print t}' /proc/mounts 2>/dev/null); "
            "set -- $line; "
            "if printf ',%s,' \"$2\" | grep -q ',ro,'; then echo ro; "
            "elif [ \"$1\" = overlay ] && [ ! -f /.dockerenv ] && [ ! -f /run/.containerenv ]; then echo overlay; "
            "elif [ -n \"$1\" ]; then echo rw; "
            "else echo unknown; fi"
        ),
        # Config drift (issue #62) — unmerged conffiles left by past upgrades.
        # These (.dpkg-dist/.ucf-dist/.dpkg-new under /etc) are the most common
        # post-patch breakage cause and are cheap to find. Emit the TRUE (uncapped)
        # count on line 1, then up to 200 sorted paths — so the count/badge stay
        # accurate on hosts with >200 drifted files while the stored list is bounded.
        "drift": (
            "d=$(find /etc \\( -name '*.dpkg-dist' -o -name '*.ucf-dist' -o -name '*.dpkg-new' \\) "
            "2>/dev/null | sort); "
            "printf '%s\\n' \"$(printf '%s\\n' \"$d\" | grep -c .)\"; "
            "printf '%s\\n' \"$d\" | head -n 200"
        ),
        # /boot disk usage (separate partition on most distros — kernel buildup fills it)
        "boot_disk": "df -P -BM /boot 2>/dev/null | awk 'NR==2{gsub(\"M\",\"\",$2); gsub(\"M\",\"\",$4); print $2\" \"$4}' || echo ''",
        # Detect apt HTTP proxy (apt-cacher-ng or similar).
        # `apt-config dump` is the authoritative source; fall back to grepping conf files.
        "apt_proxy": (
            "proxy=$(apt-config dump Acquire::http::Proxy 2>/dev/null | "
            "  sed -n 's/Acquire::http::Proxy \"\\(.*\\)\";/\\1/p' | head -1); "
            "if [ -z \"$proxy\" ]; then "
            "  proxy=$(grep -rh 'Acquire::http::Proxy' /etc/apt/apt.conf /etc/apt/apt.conf.d/ 2>/dev/null | "
            "    grep -v '^[[:space:]]*#' | sed 's/.*\"\\(.*\\)\".*/\\1/' | head -1); "
            "fi; "
            "echo \"$proxy\""
        ),
        # Detect unattended-upgrades state: not_installed / disabled / enabled
        "auto_sec": (
            "if ! dpkg -l unattended-upgrades 2>/dev/null | grep -q '^ii'; then "
            "  echo not_installed; "
            "elif grep -qE '^APT::Periodic::Unattended-Upgrade \"[1-9]' "
            "  /etc/apt/apt.conf.d/20auto-upgrades 2>/dev/null; then "
            "  echo enabled; "
            "else "
            "  echo disabled; "
            "fi"
        ),
        # EEPROM firmware check (Raspberry Pi 4 / Pi 400 / CM4 / Pi 5 only).
        # Reads the model string from the device tree (strips NUL bytes) or cpuinfo,
        # then only runs rpi-eeprom-update on EEPROM-capable models.
        # Outputs the full rpi-eeprom-update text followed by EEPROM_EXIT:<code>.
        # Exit codes: 0=up_to_date  1=update_available  2=error  3=frozen
        "eeprom": (
            "model=$(cat /proc/device-tree/model 2>/dev/null | tr -d '\\0' || "
            "  grep '^Model' /proc/cpuinfo 2>/dev/null | sed 's/.*: //'); "
            "if echo \"$model\" | grep -qE 'Raspberry Pi (4|400|5)|Compute Module 4'; then "
            "  if command -v rpi-eeprom-update > /dev/null 2>&1; then "
            "    sudo rpi-eeprom-update 2>&1; "
            "    echo \"EEPROM_EXIT:$?\"; "
            "  else "
            "    echo 'EEPROM_EXIT:not_available'; "
            "  fi; "
            "else "
            "  echo 'EEPROM_EXIT:not_applicable'; "
            "fi"
        ),
    }
    tasks = {k: run_command(server, v, timeout=30) for k, v in commands.items()}
    results = {k: await t for k, t in tasks.items()}

    uptime_seconds = None
    raw = results["uptime"].stdout.strip()
    if raw:
        try:
            uptime_seconds = int(float(raw.split()[0]))
        except (ValueError, IndexError):
            pass

    kernel_version = results["kernel"].stdout.strip() or None

    disk_usage_percent = None
    raw_disk = results["disk"].stdout.strip().rstrip("%")
    if raw_disk:
        try:
            disk_usage_percent = float(raw_disk)
        except ValueError:
            pass

    total_packages = None
    raw_pkg = results["pkg_count"].stdout.strip()
    if raw_pkg:
        try:
            total_packages = int(raw_pkg)
        except ValueError:
            pass

    last_apt_update = None
    raw_cache = results["apt_cache"].stdout.strip()
    if raw_cache:
        try:
            last_apt_update = datetime.utcfromtimestamp(int(raw_cache))
        except (ValueError, OSError):
            pass

    os_info = results["os_info"].stdout.strip().splitlines()
    os_info_str = os_info[0] if os_info else None

    cpu_count = None
    raw_cpu = results["cpu"].stdout.strip()
    if raw_cpu:
        try:
            cpu_count = int(raw_cpu)
        except ValueError:
            pass

    mem_total_mb = None
    raw_mem = results["mem"].stdout.strip()
    if raw_mem:
        try:
            mem_total_mb = int(raw_mem)
        except ValueError:
            pass

    # Virt type: map systemd-detect-virt output to a friendly label.
    # The command exits 1 on bare-metal but still prints "none" — we use ; true so
    # stdout is always just the first line of output (or empty if not installed).
    virt_raw = results["virt"].stdout.strip().splitlines()[0].lower() if results.get("virt") and results["virt"].stdout.strip() else ""
    if virt_raw == "none":
        virt_type = "bare-metal"
    elif virt_raw in ("lxc", "lxc-libvirt", "openvz", "docker", "podman", "container-other"):
        virt_type = f"container ({virt_raw})"
    elif virt_raw in ("", "unknown"):
        virt_type = None
    else:
        virt_type = f"vm ({virt_raw})"

    auto_sec_raw = results["auto_sec"].stdout.strip().splitlines()[0].lower() if results.get("auto_sec") and results["auto_sec"].stdout.strip() else ""
    auto_security_updates = auto_sec_raw if auto_sec_raw in ("not_installed", "disabled", "enabled") else None

    # EEPROM firmware check (Pi 4 / Pi 400 / CM4 / Pi 5 only)
    eeprom_update_available = None
    eeprom_current_version = None
    eeprom_latest_version = None
    eeprom_raw = results.get("eeprom")
    if eeprom_raw and eeprom_raw.stdout:
        output = eeprom_raw.stdout
        exit_match = re.search(r'EEPROM_EXIT:(\S+)', output)
        exit_val = exit_match.group(1) if exit_match else None
        _exit_map = {"0": "up_to_date", "1": "update_available", "2": "error", "3": "frozen"}
        eeprom_update_available = _exit_map.get(exit_val)  # None if not_applicable / not_available
        if eeprom_update_available in ("up_to_date", "update_available", "frozen"):
            cur = re.search(r'CURRENT:.*?\((\d+)\)', output)
            lat = re.search(r'LATEST:.*?\((\d+)\)', output)
            if cur:
                eeprom_current_version = cur.group(1)
            if lat:
                eeprom_latest_version = lat.group(1)

    # Parse IPs from `hostname -I` (space-separated) into a JSON list
    host_ips_raw = results.get("host_ips")
    host_ips_json = None
    if host_ips_raw and host_ips_raw.stdout.strip():
        ips = [ip for ip in host_ips_raw.stdout.strip().split() if ip]
        if ips:
            host_ips_json = json.dumps(ips)

    # apt HTTP proxy URL (e.g. http://192.168.1.10:3142/ for apt-cacher-ng)
    apt_proxy_raw = results.get("apt_proxy")
    apt_proxy = apt_proxy_raw.stdout.strip() if apt_proxy_raw and apt_proxy_raw.stdout.strip() else None

    # Kernel install date — mtime of /lib/modules/<running-kernel> as a unix timestamp
    kernel_install_date = None
    kid_raw = results.get("kernel_install_date")
    if kid_raw and kid_raw.stdout.strip():
        try:
            kernel_install_date = datetime.utcfromtimestamp(int(kid_raw.stdout.strip()))
        except (ValueError, OSError):
            pass

    # /boot disk usage — "<total_mb> <free_mb>" or empty if /boot isn't a partition
    boot_total_mb = None
    boot_free_mb = None
    boot_raw = results.get("boot_disk")
    if boot_raw and boot_raw.stdout.strip():
        parts = boot_raw.stdout.strip().split()
        if len(parts) == 2:
            try:
                boot_total_mb = int(parts[0])
                boot_free_mb = int(parts[1])
            except ValueError:
                pass

    snap_raw = results.get("snapshot_capability")
    snapshot_capability = (snap_raw.stdout.strip() if snap_raw and snap_raw.stdout.strip() else None) or None
    if snapshot_capability not in ("btrfs", "zfs", "container", "none"):
        snapshot_capability = None

    fs_raw = results.get("root_fs_mode")
    root_fs_mode = fs_raw.stdout.strip() if fs_raw and fs_raw.success else None
    if root_fs_mode not in ("rw", "ro", "overlay"):
        root_fs_mode = None

    # Line 1 is the true (uncapped) count; remaining lines are up to 200 paths.
    drift_raw = results.get("drift")
    drift_files: list[str] = []
    drift_count = None
    if drift_raw and drift_raw.stdout:
        _lines = drift_raw.stdout.splitlines()
        if _lines:
            _first = _lines[0].strip()
            drift_count = int(_first) if _first.isdigit() else None
            drift_files = [ln.strip() for ln in _lines[1:] if ln.strip()]
            if drift_count is None:  # unexpected output shape — fall back to list length
                drift_count = len(drift_files)

    return {
        "uptime_seconds": uptime_seconds,
        "kernel_version": kernel_version,
        "disk_usage_percent": disk_usage_percent,
        "total_packages": total_packages,
        "last_apt_update": last_apt_update,
        "os_info": os_info_str,
        "cpu_count": cpu_count,
        "mem_total_mb": mem_total_mb,
        "virt_type": virt_type,
        "auto_security_updates": auto_security_updates,
        "eeprom_update_available": eeprom_update_available,
        "eeprom_current_version": eeprom_current_version,
        "eeprom_latest_version": eeprom_latest_version,
        "host_ips": host_ips_json,
        "apt_proxy": apt_proxy,
        "kernel_install_date": kernel_install_date,
        "boot_total_mb": boot_total_mb,
        "boot_free_mb": boot_free_mb,
        "snapshot_capability": snapshot_capability,
        "root_fs_mode": root_fs_mode,
        "drift_count": drift_count,
        "drift_files": json.dumps(drift_files) if drift_files else None,
    }


def _summarize_apt_update_failure(result) -> str:
    """One-line explanation of a failed `apt-get update` for UpdateCheck.warning_message."""
    if result.exit_code == 124:
        detail = "timed out"
    else:
        out = (result.stdout or "") + "\n" + (result.stderr or "")
        errors = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("E:")]
        if not errors:
            errors = [ln.strip() for ln in out.splitlines() if ln.strip()][-1:]
        detail = "; ".join(errors[:3])[:500] or f"exit code {result.exit_code}"
    return (
        f"apt-get update failed ({detail}) — this result is based on the package lists "
        "already on the host and may be out of date."
    )


def check_commands(server: Server) -> dict[str, str]:
    """The commands an update check runs on *server*, keyed by step.

    check_server() runs exactly these strings, and the server page's read-only
    "Commands" preview (issue #110) shows them, so the two can't drift apart.
    """
    sudo = sudo_prefix(server)
    return {
        "apt_update": f"{sudo}apt-get update -q 2>&1",
        "list_upgradable": "apt list --upgradable 2>/dev/null",
        "held": "apt-mark showhold 2>/dev/null",
        "reboot_required": "test -f /var/run/reboot-required && echo yes || echo no",
        "autoremove_dry_run": f"{sudo}apt-get --dry-run autoremove 2>/dev/null",
        # dist-upgrade dry-run: detects both NEW packages (e.g. new kernel version)
        # and packages that apt-get upgrade leaves "kept back" (new dependencies).
        "dist_upgrade_dry_run": f"{apt_prefix(server)}apt-get dist-upgrade --dry-run 2>/dev/null",
    }


async def check_server(
    server: Server,
    db: AsyncSession,
    skip_apt_update: bool = False,
) -> UpdateCheck:
    """
    Run an update check on *server*, persist the result, return the UpdateCheck row.

    When skip_apt_update=True the ``apt-get update`` step is skipped and the
    existing local apt cache on the remote server is used directly.  This is
    faster but may not reflect the very latest package versions from upstream
    repositories.
    """
    logger.info(
        "%s updates on %s (%s)",
        "Refreshing (no apt-get update)" if skip_apt_update else "Checking",
        server.name,
        server.hostname,
    )

    stats_task = _gather_stats(server)
    cmds = check_commands(server)

    if skip_apt_update:
        # Skip apt-get update — just gather stats, then query the local cache
        stats = await stats_task
        # Use a dummy success result so the rest of the function proceeds normally
        from backend.ssh_manager import CommandResult
        apt_update_result = CommandResult(stdout="", stderr="", exit_code=0, success=True)
    else:
        # Run apt update concurrently with stats collection
        apt_update_task = run_command(server, cmds["apt_update"], timeout=120)
        apt_update_result, stats = await asyncio.gather(apt_update_task, stats_task)

    if not apt_update_result.success and apt_update_result.exit_code == 255:
        # SSH connection failure
        check = UpdateCheck(
            server_id=server.id,
            checked_at=datetime.utcnow(),
            status="error",
            error_message=apt_update_result.stderr or "SSH connection failed",
            packages_available=0,
            security_packages=0,
            regular_packages=0,
            held_packages=0,
        )
        db.add(check)
        await db.commit()
        await db.refresh(check)
        return check

    # Any other apt-get update failure (read-only root, broken sources, DNS, ...)
    # used to be ignored silently, so the check "succeeded" against whatever
    # package lists were already on disk — possibly months stale (issue #86).
    # Keep the result, but carry a warning the UI can show.
    warnings: list[str] = []
    if not apt_update_result.success:
        warnings.append(_summarize_apt_update_failure(apt_update_result))

    # Parallel: list upgradable, held packages, reboot required, autoremove dry-run,
    # and upgrade dry-run (to detect new packages pulled in as dependencies, e.g. new kernels)
    list_task = run_command(server, cmds["list_upgradable"], timeout=60)
    held_task = run_command(server, cmds["held"], timeout=30)
    reboot_task = run_command(server, cmds["reboot_required"], timeout=10)
    autoremove_task = run_command(server, cmds["autoremove_dry_run"], timeout=60)
    upgrade_dry_task = run_command(server, cmds["dist_upgrade_dry_run"], timeout=60)

    list_result, held_result, reboot_result, autoremove_result, upgrade_dry_result = await asyncio.gather(
        list_task, held_task, reboot_task, autoremove_task, upgrade_dry_task
    )

    packages = _parse_apt_upgradable(list_result.stdout)

    # Append new packages (not yet installed) discovered from the upgrade dry-run.
    # These are pulled in as dependencies of upgraded meta-packages (e.g. new kernel
    # version triggered by upgrading linux-generic) and don't appear in apt list --upgradable.
    if not upgrade_dry_result.success and upgrade_dry_result.exit_code != 255:
        warnings.append(
            "The dist-upgrade dry-run failed, so new dependency packages (e.g. a new kernel) "
            "and kept-back packages may be missing from this result."
        )
    if upgrade_dry_result.success:
        new_pkg_names, kept_back_names = _parse_dist_upgrade_dry_run(upgrade_dry_result.stdout)
        # Mark kept-back packages in the upgradable list so the UI can flag them
        kept_back_set = set(kept_back_names)
        for p in packages:
            if p["name"] in kept_back_set:
                p["needs_dist_upgrade"] = True
        # Append new packages (pulled in as deps by dist-upgrade)
        for pkg_name in new_pkg_names:
            packages.append({
                "name": pkg_name,
                "current_version": "",
                "available_version": "",
                "repository": "",
                "is_security": False,
                "is_phased": False,
                "is_new": True,
                "is_kernel": bool(_KERNEL_PKG_RE.match(pkg_name)),
            })

    security_count = sum(1 for p in packages if p["is_security"])
    regular_count = sum(1 for p in packages if not p.get("is_new") and not p["is_security"])

    held_list = [h.strip() for h in held_result.stdout.splitlines() if h.strip()] if held_result.success else []
    reboot_required = reboot_result.stdout.strip() == "yes"
    autoremove_packages = _parse_autoremove_packages(autoremove_result.stdout) if autoremove_result.success else []

    # Fetch short descriptions for all packages (upgradable + new); one SSH call
    if packages:
        # These names were parsed out of the host's own apt output, so a hostile
        # repo could plant shell metacharacters in them — quote before reuse.
        pkg_names = " ".join(shlex.quote(p["name"]) for p in packages[:150])  # cap at 150 packages
        desc_result = await run_command(
            server,
            f"apt-cache show --no-all-versions -- {pkg_names} 2>/dev/null",
            timeout=30,
        )
        descriptions = _parse_apt_cache_show(desc_result.stdout)
        for p in packages:
            p["description"] = descriptions.get(p["name"], "")

    # Annotate with CVE matches (issue #37) — best-effort, never fails the check
    try:
        from backend.cve_matcher import lookup as cve_lookup
        for p in packages:
            usns = cve_lookup(p["name"])
            if usns:
                # Flatten into a small structure for the UI
                p["cves"] = [
                    {
                        "usn": u["usn"],
                        "url": u["url"],
                        "severity": u.get("severity", "unknown"),
                        "ids": u.get("cves", []),
                        "fixed_version": u.get("fixed_version", ""),
                    }
                    for u in usns
                ]
    except Exception as exc:
        logger.debug("CVE annotation skipped: %s", exc)

    # Update os_info on server if we got fresh data
    if stats.get("os_info") and not server.os_info:
        server.os_info = stats["os_info"]

    check = UpdateCheck(
        server_id=server.id,
        checked_at=datetime.utcnow(),
        status="success",
        warning_message=" ".join(warnings) or None,
        packages_available=sum(1 for p in packages if not p.get("is_new")),
        security_packages=security_count,
        regular_packages=regular_count,
        held_packages=len(held_list),
        held_packages_list=json.dumps(held_list),
        autoremove_count=len(autoremove_packages),
        autoremove_packages=json.dumps(autoremove_packages) if autoremove_packages else None,
        reboot_required=reboot_required,
        raw_output=list_result.stdout[:1_000_000],  # cap at 1MB
        packages_json=json.dumps(packages),
    )
    db.add(check)

    # Refresh server os_info if we got a better value
    if stats.get("os_info") and stats["os_info"] != server.os_info:
        server.os_info = stats["os_info"]

    # Upsert server stats
    stat_row = ServerStats(
        server_id=server.id,
        recorded_at=datetime.utcnow(),
        uptime_seconds=stats["uptime_seconds"],
        kernel_version=stats["kernel_version"],
        disk_usage_percent=stats["disk_usage_percent"],
        total_packages=stats["total_packages"],
        last_apt_update=stats["last_apt_update"],
        cpu_count=stats.get("cpu_count"),
        mem_total_mb=stats.get("mem_total_mb"),
        virt_type=stats.get("virt_type"),
        auto_security_updates=stats.get("auto_security_updates"),
        eeprom_update_available=stats.get("eeprom_update_available"),
        eeprom_current_version=stats.get("eeprom_current_version"),
        eeprom_latest_version=stats.get("eeprom_latest_version"),
        host_ips=stats.get("host_ips"),
        apt_proxy=stats.get("apt_proxy"),
        kernel_install_date=stats.get("kernel_install_date"),
        boot_total_mb=stats.get("boot_total_mb"),
        boot_free_mb=stats.get("boot_free_mb"),
        snapshot_capability=stats.get("snapshot_capability"),
        root_fs_mode=stats.get("root_fs_mode"),
        drift_count=stats.get("drift_count"),
        drift_files=stats.get("drift_files"),
    )
    db.add(stat_row)

    await db.commit()
    await db.refresh(check)

    # Auto-tag based on OS / virt type if enabled
    await _auto_tag_server(server, stats, db)
    await db.commit()

    logger.info(
        "Check complete on %s: %d updates (%d security)",
        server.name, len(packages), security_count,
    )
    return check


_OS_TAG_COLOR = "#06b6d4"   # cyan — auto-generated OS tags
_VIRT_TAG_COLOR = "#8b5cf6"  # purple — auto-generated virt tags

# What an auto-generated tag of each kind can look like. Used only to recognise
# assignments made before server_tags.auto_kind existed (NULL there), so a host
# upgraded from Ubuntu 22.04 to 24.04 loses its stale "Ubuntu 22.04" tag.
_LEGACY_AUTO_TAG_RE = {
    "os": re.compile(
        r"(ubuntu|debian|raspbian|raspberry\s*pi\s*os|proxmox|armbian|linux\s+mint|pop!_os|kali|devuan)\b.*\d.*",
        re.IGNORECASE,
    ),
    "virt": re.compile(r"(bare-metal|vm \(.+\)|container \(.+\))"),
}


def os_tag_name(os_info: str) -> str:
    """The auto OS tag for an os_info string:
    "Ubuntu 22.04.3 LTS" → "Ubuntu 22.04", "Debian GNU/Linux 12 (bookworm)" → "Debian 12 (bookworm)"."""
    simplified = re.sub(r"\s+LTS$", "", os_info, flags=re.IGNORECASE)
    simplified = re.sub(r"\s+GNU/Linux", "", simplified)
    # Drop only a *third* version component (x.y.z → x.y). This used to strip
    # any trailing ".N", so "Ubuntu 24.04 LTS" became "Ubuntu 24" until the
    # first point release renamed it "Ubuntu 24.04" — two tags for one release.
    simplified = re.sub(r"(\d+\.\d+)\.\d+$", r"\1", simplified)
    return simplified.strip()


async def _auto_tag_server(server: Server, stats: dict, db: AsyncSession) -> None:
    """
    Keep the automatic OS / virtualisation tags in step with what the host
    reports, when the corresponding schedule_config flags are enabled.

    Each enabled kind holds exactly one auto tag per server: the current one is
    assigned (marked with ``server_tags.auto_kind``) and any other auto tag of
    the same kind is removed — before, tags were only ever added, so a host
    upgraded from Ubuntu 22.04 to 24.04 carried both. Tags a person assigned
    (``auto_kind`` NULL) are left alone, except pre-``auto_kind`` assignments
    that are recognisably an earlier auto tag of that kind.
    The Tag rows themselves are kept even when no server uses them any more.
    """
    try:
        from backend.models import ScheduleConfig
        cfg_res = await db.execute(sa.select(ScheduleConfig).where(ScheduleConfig.id == 1))
        cfg = cfg_res.scalar_one_or_none()
        if not cfg:
            return

        wanted: list[tuple[str, str, str]] = []  # (kind, name, color)
        if cfg.auto_tag_os and stats.get("os_info"):
            name = os_tag_name(stats["os_info"])
            if name:
                wanted.append(("os", name, _OS_TAG_COLOR))
        if cfg.auto_tag_virt and stats.get("virt_type"):
            wanted.append(("virt", stats["virt_type"], _VIRT_TAG_COLOR))

        # The names come from the host's own output. `ring:*` decides a server's
        # place in staged rollouts, so a host must not be able to tag itself into
        # (or out of) a ring by reporting a crafted OS / virt string.
        wanted = [
            (k, n, c) for k, n, c in wanted
            if not n.lower().startswith("ring:") and len(n) <= 64
        ]

        for kind, tag_name, tag_color in wanted:
            # Ensure tag exists
            await db.execute(
                sa.text("INSERT OR IGNORE INTO tags (name, color, sort_order) VALUES (:n, :c, 0)"),
                {"n": tag_name, "c": tag_color},
            )
            tid_row = (await db.execute(
                sa.text("SELECT id FROM tags WHERE name = :n"), {"n": tag_name}
            )).fetchone()
            if not tid_row:
                continue
            tag_id = tid_row[0]

            # Drop this kind's previous auto tag(s) from the server.
            rows = (await db.execute(
                sa.text(
                    "SELECT st.tag_id, st.auto_kind, t.name FROM server_tags st "
                    "JOIN tags t ON t.id = st.tag_id "
                    "WHERE st.server_id = :s AND st.tag_id != :t "
                    "AND (st.auto_kind = :k OR st.auto_kind IS NULL)"
                ),
                {"s": server.id, "t": tag_id, "k": kind},
            )).fetchall()
            stale = [
                r[0] for r in rows
                if r[1] == kind or _LEGACY_AUTO_TAG_RE[kind].fullmatch(r[2] or "")
            ]
            for old_tag_id in stale:
                await db.execute(
                    sa.text("DELETE FROM server_tags WHERE server_id = :s AND tag_id = :t"),
                    {"s": server.id, "t": old_tag_id},
                )
            if stale:
                logger.info("auto-tag: replaced %d stale %s tag(s) on %s with '%s'",
                            len(stale), kind, server.name, tag_name)

            # Assign the current one. An existing unmarked assignment of the same
            # tag (made before auto_kind existed) is adopted as automatic.
            await db.execute(
                sa.text(
                    "INSERT INTO server_tags (server_id, tag_id, auto_kind) VALUES (:s, :t, :k) "
                    "ON CONFLICT(server_id, tag_id) DO UPDATE SET auto_kind = excluded.auto_kind "
                    "WHERE server_tags.auto_kind IS NULL"
                ),
                {"s": server.id, "t": tag_id, "k": kind},
            )
    except Exception as exc:
        logger.warning("auto_tag_server failed for %s: %s", server.name, exc)


async def check_all_servers(
    servers: list[Server],
    db: AsyncSession,
    concurrency: int = 5,
    progress_callback=None,
    skip_apt_update: bool = False,
):
    """Check all enabled servers with a concurrency limit.

    progress_callback: optional async callable(server, status) called on start/finish.
    skip_apt_update: when True, skip ``apt-get update`` and use the local apt cache.
    """
    semaphore = asyncio.Semaphore(concurrency)
    results = {}

    async def _check(s: Server):
        async with semaphore:
            if progress_callback:
                await progress_callback(s, "running")
            try:
                # Each server gets its own session — sharing one AsyncSession
                # across concurrent coroutines causes silent write failures.
                from backend.database import AsyncSessionLocal
                async with AsyncSessionLocal() as server_db:
                    results[s.id] = await check_server(s, server_db, skip_apt_update=skip_apt_update)
                status = results[s.id].status
            except Exception as exc:
                logger.error("Error checking %s: %s", s.name, exc)
                status = "error"
            if progress_callback:
                await progress_callback(s, status)

    await asyncio.gather(*[_check(s) for s in servers if s.is_enabled])
    return results
