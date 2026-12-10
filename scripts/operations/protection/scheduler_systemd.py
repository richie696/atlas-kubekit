# SPDX-License-Identifier: MIT
"""Manage the local user's persistent P3 scheduler systemd service."""
import os
from pathlib import Path
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile

_MARKER = "# Atlas KubeKit managed backup scheduler"
_UNIT = "atlas-kubekit-backup-scheduler.service"
_SAFE = frozenset(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./:-")


def _systemd_escape(value):
    encoded = str(value).encode("utf-8")
    parts = []
    for byte in encoded:
        if byte in _SAFE:
            parts.append(chr(byte))
        elif byte == 0x25:
            parts.append("%%")
        elif byte == 0x24:
            parts.append("$$")
        else:
            parts.append("\\x" + format(byte, "02x"))
    return "".join(parts)


def _systemd_quote(value):
    return '"' + _systemd_escape(value) + '"'


def render_unit(paths, *, python=sys.executable, module_root=None, interval_seconds=5):
    root = Path(module_root or Path(__file__).resolve().parents[3]).absolute()
    service = [python, "-m", "scripts.operations.protection.scheduler_service"]
    for option, key in (("--policy-dir", "policy_directory"),
                        ("--protection-history-dir", "history_directory"),
                        ("--profile-dir", "profile_directory"),
                        ("--protection-artifact-dir", "artifact_directory"),
                        ("--schedule-dir", "schedule_directory")):
        service.extend((option, str(Path(paths[key]).absolute())))
    service.extend(("--kubeconfig", str(Path(paths.get("kubeconfig", "/etc/kubernetes/admin.conf")).absolute())))
    for option, key in (("--control-target", "control_target"),
                        ("--ssh-identity", "ssh_identity"),
                        ("--ssh-config", "ssh_config")):
        if paths.get(key):
            service.extend((option, str(paths[key])))
    service.extend(("--interval-seconds", str(interval_seconds)))
    return "\n".join((
        _MARKER,
        "[Unit]",
        "Description=Atlas KubeKit durable backup scheduler",
        "After=network.target",
        "",
        "[Service]",
        "Type=simple",
        "WorkingDirectory=" + _systemd_escape(root),
        "ExecStart=" + " ".join(_systemd_quote(arg) for arg in service),
        "Environment=PYTHONDONTWRITEBYTECODE=1",
        "Restart=on-failure",
        "RestartSec=5s",
        # A PostgreSQL backup can spend up to an hour in pg_dump and another
        # hour encrypting the artifact. Let an in-flight occurrence finish
        # before systemd escalates the graceful SIGTERM to SIGKILL.
        "TimeoutStopSec=2h 15min",
        "UMask=0077",
        "NoNewPrivileges=true",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ))


def _private_directory(path, *, create=False):
    path = Path(path)
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise ValueError("scheduler directory must be private and user-owned")
    return path


def _systemctl(runner, *args):
    if not shutil.which("systemctl"):
        raise ValueError("systemd user manager is unavailable")
    result = runner(["systemctl", "--user", *args], check=False,
                    capture_output=True, text=True)
    return result.returncode == 0


def _ensure_linger(runner):
    if not shutil.which("loginctl"):
        raise ValueError("systemd user manager is unavailable")
    user = pwd.getpwuid(os.geteuid()).pw_name
    query = runner(["loginctl", "show-user", user, "--property=Linger", "--value"],
                   check=False, capture_output=True, text=True)
    if query.returncode == 0 and query.stdout.strip() == "yes":
        return
    if not shutil.which("sudo"):
        raise ValueError("enable user lingering with: sudo loginctl enable-linger " + user)
    result = runner(["sudo", "-n", "loginctl", "enable-linger", user],
                    check=False, capture_output=True, text=True)
    if result.returncode != 0:
        raise ValueError("enable user lingering with: sudo loginctl enable-linger " + user)
    verified = runner(["loginctl", "show-user", user, "--property=Linger", "--value"],
                      check=False, capture_output=True, text=True)
    if verified.returncode != 0 or verified.stdout.strip() != "yes":
        raise ValueError("enable user lingering with: sudo loginctl enable-linger " + user)


def _write_unit(path, content):
    previous = None
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise ValueError("scheduler unit is not an owned private file")
        previous = path.read_text()
        if _MARKER not in previous:
            raise ValueError("refusing to replace a foreign scheduler unit")
    except FileNotFoundError:
        pass
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    return previous


def install(paths, *, home=None, python=sys.executable, module_root=None,
            interval_seconds=5, runner=subprocess.run):
    if type(interval_seconds) is not int or not 1 <= interval_seconds <= 3600:
        raise ValueError("invalid scheduler polling interval")
    if not shutil.which("systemctl"):
        raise ValueError("systemd user manager is unavailable")
    _ensure_linger(runner)
    base = Path(home or Path.home())
    unit_directory = _private_directory(base / ".config/systemd/user", create=True)
    unit_path = unit_directory / _UNIT
    active = _systemctl(runner, "is-active", _UNIT)
    enabled = _systemctl(runner, "is-enabled", _UNIT)
    previous = _write_unit(unit_path, render_unit(
        paths, python=python, module_root=module_root,
        interval_seconds=interval_seconds,
    ))
    try:
        if not _systemctl(runner, "daemon-reload"):
            raise ValueError("systemd could not reload the backup scheduler unit")
        if active:
            started = _systemctl(runner, "enable", _UNIT)
            restarted = _systemctl(runner, "restart", _UNIT)
        else:
            started = _systemctl(runner, "enable", "--now", _UNIT)
            restarted = True
        if not started or not restarted:
            raise ValueError("systemd could not start the backup scheduler")
        if not _systemctl(runner, "is-active", _UNIT):
            raise ValueError("systemd backup scheduler did not become active")
    except BaseException:
        if previous is None:
            unit_path.unlink(missing_ok=True)
        else:
            _write_unit(unit_path, previous)
        _systemctl(runner, "daemon-reload")
        if enabled:
            _systemctl(runner, "enable", _UNIT)
        if active:
            _systemctl(runner, "restart", _UNIT)
        raise
    return {"unit": str(unit_path), "active": True}


def status(*, runner=subprocess.run):
    return _systemctl(runner, "is-active", _UNIT)


def remove(*, home=None, runner=subprocess.run):
    base = Path(home or Path.home())
    unit_directory = _private_directory(base / ".config/systemd/user")
    unit_path = unit_directory / _UNIT
    info = unit_path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or _MARKER not in unit_path.read_text()):
        raise ValueError("refusing to remove a foreign scheduler unit")
    if not _systemctl(runner, "disable", "--now", _UNIT):
        raise ValueError("systemd could not stop the backup scheduler")
    unit_path.unlink()
    if not _systemctl(runner, "daemon-reload"):
        raise ValueError("systemd could not reload user units")
    return {"unit": str(unit_path)}
