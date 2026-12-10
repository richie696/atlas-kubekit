# SPDX-License-Identifier: MIT
"""Install the private M1 exporter as an owned user systemd service."""
import os
from pathlib import Path
import pwd
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile

from ..adapters.private_wsgi_server import validate_private_bind
from ..adapters.prometheus_wsgi import is_valid_bearer_token


_MARKER = "# Atlas KubeKit managed protection metrics exporter"
_UNIT = "atlas-kubekit-protection-metrics.service"
_TOKEN_NAME = "prometheus-bearer-token"
_SAFE = frozenset(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./:-")


def _escape(value):
    parts = []
    for byte in str(value).encode("utf-8"):
        if byte in _SAFE:
            parts.append(chr(byte))
        elif byte == 0x25:
            parts.append("%%")
        elif byte == 0x24:
            parts.append("$$")
        else:
            parts.append("\\x" + format(byte, "02x"))
    return "".join(parts)


def _quote(value):
    return '"' + _escape(value) + '"'


def render_unit(paths, *, bind_address, port=9811, python=sys.executable,
                module_root=None, token_path):
    bind_address, port = validate_private_bind(bind_address, port)
    root = Path(module_root or Path(__file__).resolve().parents[3]).absolute()
    args = [python, "-m", "scripts.operations.protection.metrics_service",
            "--bind-address", bind_address, "--port", str(port)]
    for option, key in (("--policy-dir", "policy_directory"),
                        ("--protection-history-dir", "history_directory"),
                        ("--profile-dir", "profile_directory")):
        args.extend((option, str(Path(paths[key]).absolute())))
    return "\n".join((
        _MARKER,
        "[Unit]",
        "Description=Atlas KubeKit private protection metrics exporter",
        "After=network.target",
        "",
        "[Service]",
        "Type=simple",
        "WorkingDirectory=" + _escape(root),
        "ExecStart=" + " ".join(_quote(arg) for arg in args),
        "LoadCredential=" + _escape(_TOKEN_NAME + ":" + str(Path(token_path).absolute())),
        "Environment=PYTHONDONTWRITEBYTECODE=1",
        "Restart=on-failure",
        "RestartSec=5s",
        "UMask=0077",
        "NoNewPrivileges=true",
        "PrivateTmp=true",
        "RestrictAddressFamilies=AF_UNIX AF_INET",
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
        raise ValueError("metrics service directory must be private and user-owned")
    return path


def _ensure_private_tree(path, *, home):
    path = Path(path).absolute()
    home = Path(home).absolute()
    try:
        relative = path.relative_to(home)
    except ValueError:
        raise ValueError("metrics credential directory must be inside the user home") from None
    current = home
    home_info = current.lstat()
    if (not stat.S_ISDIR(home_info.st_mode) or home_info.st_uid != os.geteuid()
            or stat.S_IMODE(home_info.st_mode) & 0o022):
        raise ValueError("metrics service home must be user-owned and not writable by others")
    for index, part in enumerate(relative.parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            current.mkdir(mode=0o700, parents=False)
            info = current.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o022
                or (index == len(relative.parts) - 1
                    and stat.S_IMODE(info.st_mode) & 0o077)):
            raise ValueError("metrics service directory must be private and user-owned")
    return path


def _write_token(path):
    path = Path(path)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(descriptor)
        with os.fdopen(descriptor, "rb") as stream:
            raw = stream.read(258)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077 or info.st_nlink != 1
                or len(raw) > 257):
            raise ValueError("metrics credential must be a private owned file")
        try:
            value = raw.decode("ascii")
        except UnicodeError:
            raise ValueError("metrics credential is invalid") from None
        if not is_valid_bearer_token(value):
            raise ValueError("metrics credential is invalid")
        return False
    except FileNotFoundError:
        token = secrets.token_urlsafe(48)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="ascii") as stream:
                stream.write(token)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return True


def read_private_token(path):
    """Read the existing bearer token from an owner-only file without following links."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(descriptor)
        with os.fdopen(descriptor, "rb") as stream:
            raw = stream.read(258)
    except OSError:
        raise ValueError("metrics credential is unavailable") from None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077 or info.st_nlink != 1
            or len(raw) > 257):
        raise ValueError("metrics credential is invalid")
    try:
        value = raw.decode("ascii")
    except UnicodeError:
        raise ValueError("metrics credential is invalid") from None
    from ..adapters.prometheus_wsgi import is_valid_bearer_token
    if not is_valid_bearer_token(value):
        raise ValueError("metrics credential is invalid")
    return value


def _systemctl(runner, *args):
    if not shutil.which("systemctl"):
        raise ValueError("systemd user manager is unavailable")
    return runner(["systemctl", "--user", *args], check=False,
                  capture_output=True, text=True).returncode == 0


def _ensure_linger(runner):
    if not shutil.which("loginctl"):
        raise ValueError("systemd user manager is unavailable")
    user = pwd.getpwuid(os.geteuid()).pw_name
    query = runner(["loginctl", "show-user", user, "--property=Linger", "--value"],
                   check=False, capture_output=True, text=True)
    if query.returncode == 0 and query.stdout.strip() == "yes":
        return
    if not shutil.which("sudo") or runner(
            ["sudo", "-n", "loginctl", "enable-linger", user], check=False,
            capture_output=True, text=True).returncode != 0:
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
                or stat.S_IMODE(info.st_mode) & 0o077 or info.st_nlink != 1):
            raise ValueError("metrics systemd unit is not an owned private file")
        previous = path.read_text()
        if _MARKER not in previous:
            raise ValueError("refusing to replace a foreign metrics systemd unit")
    except FileNotFoundError:
        pass
    descriptor, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return previous


def _existing_managed_unit(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077 or info.st_nlink != 1):
        raise ValueError("metrics systemd unit is not an owned private file")
    content = path.read_text()
    if _MARKER not in content:
        raise ValueError("refusing to replace a foreign metrics systemd unit")
    return content


def install(paths, *, bind_address, port=9811, home=None, python=sys.executable,
            module_root=None, runner=subprocess.run):
    bind_address, port = validate_private_bind(bind_address, port)
    base = Path(home or Path.home()).absolute()
    if not shutil.which("systemctl"):
        raise ValueError("systemd user manager is unavailable")
    unit_directory = _private_directory(base / ".config/systemd/user", create=True)
    unit_path = unit_directory / _UNIT
    _existing_managed_unit(unit_path)
    token_directory = _ensure_private_tree(
        base / ".local/state/atlas-kubekit/monitoring", home=base)
    token_path = token_directory / _TOKEN_NAME
    _write_token(token_path)
    _ensure_linger(runner)
    active = _systemctl(runner, "is-active", _UNIT)
    previous = _write_unit(unit_path, render_unit(
        paths, bind_address=bind_address, port=port, python=python,
        module_root=module_root, token_path=token_path,
    ))
    try:
        if not _systemctl(runner, "daemon-reload"):
            raise ValueError("systemd could not reload the metrics exporter unit")
        if active:
            started = _systemctl(runner, "enable", _UNIT)
            restarted = _systemctl(runner, "restart", _UNIT)
        else:
            started = _systemctl(runner, "enable", "--now", _UNIT)
            restarted = True
        if not started or not restarted or not _systemctl(runner, "is-active", _UNIT):
            raise ValueError("systemd metrics exporter did not become active")
    except BaseException:
        if previous is None:
            unit_path.unlink(missing_ok=True)
        else:
            _write_unit(unit_path, previous)
        _systemctl(runner, "daemon-reload")
        if active:
            _systemctl(runner, "restart", _UNIT)
        raise
    return {"unit": str(unit_path), "token_file": str(token_path), "active": True}


def status(*, runner=subprocess.run):
    return _systemctl(runner, "is-active", _UNIT)


def remove(*, home=None, runner=subprocess.run):
    base = Path(home or Path.home())
    unit_directory = _private_directory(base / ".config/systemd/user")
    unit_path = unit_directory / _UNIT
    info = unit_path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077 or info.st_nlink != 1
            or _MARKER not in unit_path.read_text()):
        raise ValueError("refusing to remove a foreign metrics systemd unit")
    if not _systemctl(runner, "disable", "--now", _UNIT):
        raise ValueError("systemd could not stop the metrics exporter")
    unit_path.unlink()
    if not _systemctl(runner, "daemon-reload"):
        raise ValueError("systemd could not reload user units")
    return {"unit": str(unit_path)}
