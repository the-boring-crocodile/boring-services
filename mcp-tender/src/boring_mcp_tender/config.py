"""Tender's strict local configuration and file-backed environment."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .wire import BEARER, CALL_BUDGET_HEADER, _unique_keys

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\Z")
TRANSPORT_HEADERS = {
    "accept", "accept-encoding", "connection", "content-length", "content-type", "expect",
    "host", "keep-alive", "last-event-id", "origin", CALL_BUDGET_HEADER, "te", "trailer", "transfer-encoding", "upgrade",
}
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*\Z")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class HttpBackend:
    url: str
    headers: dict[str, str] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class Stdio:
    command: str
    args: tuple[str, ...]
    cwd: Path
    env_files: dict[str, Path]


@dataclass(frozen=True)
class TenderConfig:
    ferry_url: str
    token: str = field(repr=False)
    backends: dict[str, HttpBackend | Stdio]


def _path(config: Path, value: Any, where: str) -> Path:
    if not _string(value) or not value:
        raise ConfigError(f"{where}: expected a nonempty file path")
    return config.resolve().parent / value


def _string(value: Any) -> bool:
    return isinstance(value, str) and "\0" not in value


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _url(value: Any, where: str, *, ferry: bool = False) -> str:
    requirement = ("a wss:// URL (ws:// only on loopback)" if ferry else "an http(s) URL on loopback")
    try:
        if (isinstance(value, str) and not any(ch.isspace() or ord(ch) < 32 for ch in value)
                and not any(ch in value for ch in "\\?#")):
            parts = urlsplit(value)
            host, port = parts.hostname, parts.port
            if host and port != 0 and parts.username is None:
                if ferry and (parts.scheme == "wss" or (parts.scheme == "ws" and _loopback(host))):
                    return value
                if not ferry and parts.scheme in ("http", "https") and _loopback(host):
                    return value
    except ValueError:
        pass
    raise ConfigError(f"{where}: expected {requirement}, without credentials, query or fragment")


def _private(path: Path, mode: int, windows: bool = os.name == "nt") -> bool:
    """POSIX: no group or other bits on the opened file. Windows has no such bits (st_mode
    always shows them), and its ACLs are not read here: there the token must sit in the
    person's own profile folder, which only that person (and administrators) can read."""
    if windows:
        try:
            path.resolve().relative_to(Path.home().resolve())
        except ValueError:
            return False
        return True
    return not mode & 0o077


def private_value(path: Path, where: str) -> bytes:
    try:
        # Check the opened file, and avoid waiting on a FIFO on POSIX.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as file:
            mode = os.fstat(file.fileno()).st_mode
            if not stat.S_ISREG(mode) or not _private(path, mode):
                raise ConfigError(f"{where} permissions: use a private regular file (chmod 600; "
                                  "on Windows a file in your own profile folder)")
            data = file.read(8193)
    except ConfigError:
        raise
    except (OSError, ValueError):
        raise ConfigError(f"{where} cannot be read") from None
    if len(data) > 8192:
        raise ConfigError(f"{where} exceeds 8192 bytes")
    return data.removesuffix(b"\r\n") if data.endswith(b"\r\n") else data.removesuffix(b"\n")


def _token(path: Path) -> str:
    token = private_value(path, "token_file")
    if not BEARER.fullmatch(b"Bearer " + token):
        raise ConfigError("token_file must contain one line with a bearer token")
    return token.decode("ascii")


def _headers(path: Path, where: str) -> dict[str, str]:
    raw = private_value(path, where)
    try:
        headers = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_keys)
    except ValueError:
        raise ConfigError(f"{where}: expected a UTF-8 JSON object") from None
    if not isinstance(headers, dict):
        raise ConfigError(f"{where}: expected an object of credential headers")
    seen: set[str] = set()
    for name, value in headers.items():
        key = name.lower()
        if (not re.fullmatch(r"[a-zA-Z0-9-]+", name) or key in seen or key in TRANSPORT_HEADERS
                or key.startswith(("mcp-", "proxy-", "sec-"))):
            raise ConfigError(f"{where}: invalid, duplicate or reserved header name")
        if (not isinstance(value, str) or not re.fullmatch(r"[ -~]+", value)
                or value != value.strip()):
            raise ConfigError(f"{where}: expected nonempty printable ASCII header values")
        seen.add(key)
    return headers


def read(path: Path) -> TenderConfig:
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    except (OSError, ValueError) as error:
        raise ConfigError(f"Tender config is not readable JSON ({type(error).__name__})") from None
    if not isinstance(data, dict) or set(data) != {"ferry_url", "token_file", "backends"}:
        raise ConfigError("Tender config requires ferry_url, token_file and backends")
    ferry_url = _url(data["ferry_url"], "ferry_url", ferry=True)
    backends = data["backends"]
    if not isinstance(backends, dict) or not backends:
        raise ConfigError("backends must be a nonempty map of backend names to URLs")
    local: dict[str, HttpBackend | Stdio] = {}
    for name, spec in backends.items():
        if not NAME.fullmatch(name) or not isinstance(spec, dict):
            raise ConfigError("backends require lowercase Ferry names and objects")
        where = f"backends.{name}"
        if "url" in spec:
            if set(spec) - {"url", "headers_file"}:
                raise ConfigError(f"{where}: expected url and optional headers_file")
            url = _url(spec["url"], f"{where}.url")
            headers = {}
            if "headers_file" in spec:
                label = f"{where}.headers_file"
                headers = _headers(_path(path, spec["headers_file"], label), label)
            local[name] = HttpBackend(url, headers)
        else:
            local[name] = _stdio(path, spec, where)
    return TenderConfig(ferry_url, _token(_path(path, data["token_file"], "token_file")), local)


def _stdio(path: Path, spec: dict, where: str) -> Stdio:
    command, args, env = spec.get("command"), spec.get("args", []), spec.get("env", {})
    if set(spec) - {"command", "args", "cwd", "env"} or not _string(command) or not command:
        raise ConfigError(f"{where}: expected a loopback url or a stdio command with optional args, cwd and env")
    if not isinstance(args, list) or not all(_string(arg) for arg in args):
        raise ConfigError(f"{where}.args: expected a list of strings")
    if not isinstance(env, dict) or not all(ENV_NAME.fullmatch(key) for key in env):
        raise ConfigError(f"{where}.env: expected environment names mapped to private files")
    if os.name == "nt" and len({name.upper() for name in env}) != len(env):
        raise ConfigError(f"{where}.env: duplicate Windows environment names")
    cwd = _path(path, spec.get("cwd", "."), f"{where}.cwd")
    if "/" in command or "\\" in command:
        command = str(_path(path, command, f"{where}.command"))
    return Stdio(command, tuple(args), cwd,
                 {key: _path(path, value, f"{where}.env.{key}") for key, value in env.items()})
