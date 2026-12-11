"""The ferry's configuration: which backends it carries, and how it reaches each.

    {"backends": {
        "homeassistant": {
            "service": "services/homeassistant.json",
            "upstream": {"url_file": "../credentials/homeassistant-url",
                         "headers_file": "../credentials/homeassistant-headers.json",
                         "timeout_seconds": 20},
            "tools": {"deny": ["ha_restart"]}
        },
        "d365": {"upstream": {"url": "http://127.0.0.1:18514/mcp", "headers_file": "d365.headers.json"},
                 "guide_file": "../kit/d365.md"}
    },
     "gateways": {"pondnt-services": {"service": "services/gateway.json", "backends": ["d365"]}}}

- `service`: the backend's front end, a boring-service-kit ServiceConfig file
  (its URL and port, how it signs callers in, `access`). Towards a Pond: the
  Crocodile by introspection (`oauth`) and `pond` registration. Without a
  Pond: its own sign-in (`issuer`) for a person's client, or access keys.
  One per backend: its own URL, port and token audience.
- `upstream`: where the ferry reaches the backend, an internal URL that only
  the ferry can reach. `url` inline, or `url_file` when the URL itself is a
  secret (a server whose only protection is a secret path). `headers_file`: a
  JSON object of HTTP headers for a server with a static secret. Instead of a
  URL and headers, `device` names a laptop in `dial_in.devices`.
  `timeout_seconds`: optional; capped by the Pond's call time when configured.
  URL upstreams have no overall call deadline without either setting; device
  upstreams have their own defaults (see the README).
  `keep_warm`: optional boolean for device upstreams; reuse one MCP session.
- `tools`: optional `allow` or `deny` for either upstream type. Omit it to
  offer every tool the upstream lists; a filtered tool is neither listed nor callable.
- `service` is optional when a gateway carries the backend: a backend has its
  own front end (`service`), sits behind one or more gateways, or both.
- `guide_file`: optional text a gateway's `service_describe` returns with the
  backend's tools (e.g. a kit page), read when the ferry starts; one that
  cannot be read is left out with a warning (the gateway still starts).

`gateways` (optional): one front end each (`service`, a ServiceConfig file),
offering four tools over the backends it names (`backends`): service_list,
service_describe, service_read and service_call.

`dial_in` (optional): a separate listener for devices connecting to `/line`,
with a `devices` map of names to `credential_file` paths. Outside a container
it names its `bind` and `port`; in a container both are left out and come from
Compose, like the front ends' (`dial_in_listener`).

Relative files resolve next to the configuration file. Unknown keys are
refused, so a typo cannot silently drop a restriction.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
import re
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\Z")  # the Pond's service names
KEYS = {"backends", "gateways", "dial_in"}
BACKEND_KEYS = {"service", "upstream", "tools", "guide_file"}
GATEWAY_KEYS = {"service", "backends"}
GUIDE_CHARS = 64 * 1024
UPSTREAM_KEYS = {"url", "url_file", "device", "headers_file", "timeout_seconds", "keep_warm"}
CREDENTIAL = re.compile(r"[0-9a-f]{64}(?:\r?\n)?")
HEADER_NAME = re.compile(r"[A-Za-z0-9-]{1,64}\Z")
FORBIDDEN_HEADERS = {"host", "content-length", "content-type", "accept", "mcp-protocol-version",
                     "mcp-session-id", "mcp-method", "transfer-encoding", "connection"}


TextReader = Callable[[Path, str], str]


def _read_text(path: Path, encoding: str) -> str:
    return path.read_text(encoding=encoding)


class ConfigError(ValueError):
    """The configuration is not usable; the ferry does not start."""


@dataclass(frozen=True)
class Backend:
    name: str
    service: Path | None        # its own front end's ServiceConfig file; None: only behind gateways
    url: str | None             # internal, never shown to callers; None for a device
    headers: dict[str, str]
    timeout_seconds: float | None
    allow: frozenset[str] | None
    deny: frozenset[str]
    guide: str | None = None    # the guide_file's text, for a gateway's service_describe
    device: str | None = None
    keep_warm: bool = False

    def offers(self, tool: str) -> bool:
        """Whether this ferry passes a tool of this backend on."""
        if tool in self.deny:
            return False
        return self.allow is None or tool in self.allow


def _file(config: Path, value: Any, what: str) -> Path:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{what} must be a path")
    path = Path(value)
    return path if path.is_absolute() else config.resolve().parent / path


def _url(value: str, where: str) -> str:
    parts = urlsplit(value)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password
            or parts.query or parts.fragment):
        raise ConfigError(f"{where}: an absolute http(s) URL without credentials, query or fragment")
    return value


def _upstream(config: Path, name: str, spec: Any, read_text: TextReader,
              dial_in: DialIn | None) -> tuple[str | None, dict[str, str], float | None, str | None, bool]:
    where = f"backends.{name}.upstream"
    if (not isinstance(spec, dict) or set(spec) - UPSTREAM_KEYS
            or len(spec.keys() & {"url", "url_file", "device"}) != 1):
        raise ConfigError(f"{where}: exactly one of url, url_file or device, optional timeout_seconds "
                          "and headers_file for URLs or keep_warm for devices")
    timeout = spec.get("timeout_seconds")
    if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                or not math.isfinite(timeout) or timeout <= 0):
        raise ConfigError(f"{where}.timeout_seconds must be a positive number of seconds")
    timeout = None if timeout is None else float(timeout)
    if "device" in spec:
        device = spec["device"]
        if not isinstance(device, str) or dial_in is None or device not in dial_in.devices:
            raise ConfigError(f"{where}.device: unknown device; choose a name in dial_in.devices")
        if "headers_file" in spec:
            raise ConfigError(f"{where}: headers_file is only for URL upstreams")
        keep_warm = spec.get("keep_warm", False)
        if not isinstance(keep_warm, bool):
            raise ConfigError(f"{where}.keep_warm: expected a boolean")
        return None, {}, timeout, device, keep_warm
    if "keep_warm" in spec:
        raise ConfigError(f"{where}.keep_warm: only for device upstreams")
    if "url" in spec:
        if not isinstance(spec["url"], str):
            raise ConfigError(f"{where}.url must be a URL")
        url = spec["url"]
    else:
        try:
            url = read_text(_file(config, spec["url_file"], f"{where}.url_file"), "utf-8").strip()
        except OSError as error:
            raise ConfigError(f"{where}.url_file cannot be read ({type(error).__name__})") from None
    url = _url(url, where)
    headers: dict[str, str] = {}
    if "headers_file" in spec:
        try:
            data = json.loads(read_text(_file(config, spec["headers_file"], f"{where}.headers_file"), "utf-8"))
        except (OSError, ValueError) as error:
            raise ConfigError(f"{where}.headers_file is not readable JSON ({type(error).__name__})") from None
        if (not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items())
                or not all(HEADER_NAME.fullmatch(k) and k.lower() not in FORBIDDEN_HEADERS for k in data)
                or any("\r" in v or "\n" in v for v in data.values())):
            raise ConfigError(f"{where}.headers_file: a JSON object of header names to text values "
                              "(no transport headers such as Host or Mcp-Session-Id)")
        headers = dict(data)
    return url, headers, timeout, None, False


def _tools(name: str, spec: Any) -> tuple[frozenset[str] | None, frozenset[str]]:
    where = f"backends.{name}.tools"
    if spec is None:
        return None, frozenset()
    if (not isinstance(spec, dict) or len(spec) != 1 or set(spec) - {"allow", "deny"}
            or not isinstance(next(iter(spec.values())), list)
            or not all(isinstance(t, str) and t for t in next(iter(spec.values())))):
        raise ConfigError(f"{where}: exactly one of allow or deny, a list of tool names")
    names = frozenset(next(iter(spec.values())))
    return (names, frozenset()) if "allow" in spec else (None, names)


@dataclass(frozen=True)
class Gateway:
    name: str
    service: Path               # its ServiceConfig file
    backends: tuple[str, ...]   # the backends it offers, in this order


@dataclass(frozen=True)
class DialIn:
    bind: str | None            # None in a container: Compose assigns it (dial_in_listener)
    port: int | None
    devices: dict[str, str] = field(repr=False)  # device name -> credential digest


def _every_address(bind: str) -> bool:
    """Whether `bind` listens on every address, however it is spelled."""
    if not bind.strip():
        return True
    try:
        return ipaddress.ip_address(bind.strip("[]")).is_unspecified
    except ValueError:
        pass
    try:  # the short IPv4 spellings the resolver also takes ("0", "0.0")
        return socket.inet_aton(bind) == bytes(4)
    except OSError:
        return False  # a host name: the kit resolves it to its addresses


def _listener(bind: Any, port: Any, where: str) -> tuple[str, int]:
    # An IP literal only: a host name is resolved when the socket binds, so it could
    # stand for every address (0.0.0.0.nip.io) after this check.
    try:
        address = ipaddress.ip_address(bind.strip("[]")) if isinstance(bind, str) else None
    except ValueError:
        address = None
    if address is None or address.is_unspecified:
        raise ConfigError(f"{where} bind: an IP address (the ferry's own address or loopback), "
                          "not a host name and not every address")
    if "[" in bind or "]" in bind:
        raise ConfigError(f"{where} bind: an IPv6 address without brackets (for example, ::1)")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ConfigError(f"{where} port: an integer in 1..65535")
    return bind, port


def dial_in_listener(dial_in: DialIn, config: Path, environ: Mapping[str, str] = os.environ) -> tuple[str, int]:
    """Where the device listener binds, by the front ends' rule (boring-service-kit ServiceConfig):
    in a container (BORING_SERVICE_CONTAINER=1) Compose owns addresses and ports, and the
    installer gives dial-in its own entry in BORING_SERVICE_LISTENERS, keyed by the absolute
    path of this configuration file; outside one the configuration names them."""
    raw = environ.get("BORING_SERVICE_LISTENERS")
    if environ.get("BORING_SERVICE_CONTAINER") == "1":
        if dial_in.bind is not None or dial_in.port is not None:
            raise ConfigError("dial_in bind and port are replaced by Compose environment BORING_SERVICE_LISTENERS")
        try:
            listeners = json.loads(raw or "{}")
        except ValueError:
            listeners = None
        if not isinstance(listeners, dict):
            raise ConfigError("BORING_SERVICE_LISTENERS must be a JSON object keyed by absolute config path")
        entry = listeners.get(str(config.resolve()))
        if not isinstance(entry, dict) or set(entry) != {"bind", "port"}:
            raise ConfigError(f"BORING_SERVICE_LISTENERS needs a dial-in address for {config.resolve()} "
                              "(the installer adds it when dial_in is configured)")
        return _listener(entry["bind"], entry["port"], "BORING_SERVICE_LISTENERS dial-in")
    if raw is not None:
        raise ConfigError("BORING_SERVICE_LISTENERS requires BORING_SERVICE_CONTAINER=1")
    if dial_in.bind is None or dial_in.port is None:
        raise ConfigError("dial_in requires bind and port outside a container")
    return dial_in.bind, dial_in.port


def _dial_in(config: Path, spec: Any, read_text: TextReader) -> DialIn:
    if not isinstance(spec, dict) or set(spec) not in ({"bind", "port", "devices"}, {"devices"}):
        raise ConfigError("dial_in requires devices, and bind and port together (left out in a container)")
    bind, port = _listener(spec["bind"], spec["port"], "dial_in") if "bind" in spec else (None, None)
    devices = spec["devices"]
    if not isinstance(devices, dict):
        raise ConfigError("dial_in.devices must be a map of device names to credential files")
    digests: dict[str, str] = {}
    seen: set[str] = set()
    for name, device in devices.items():
        if not NAME.fullmatch(name):
            raise ConfigError("dial_in.devices names must use lowercase letters, digits and hyphens")
        where = f"dial_in.devices.{name}"
        if not isinstance(device, dict) or set(device) != {"credential_file"}:
            raise ConfigError(f"{where}: expected a credential_file")
        path = _file(config, device["credential_file"], f"{where}.credential_file")
        try:
            text = read_text(path, "utf-8")
        except (OSError, ValueError) as error:
            raise ConfigError(f"{where}.credential_file cannot be read ({type(error).__name__})") from None
        if not CREDENTIAL.fullmatch(text):
            raise ConfigError(f"{where}.credential_file: expected one line of 64 lowercase hex digits")
        digest = text[:64]
        if digest in seen:
            raise ConfigError(f"{where}: two devices have the same credential")
        seen.add(digest)
        digests[name] = digest
    return DialIn(bind, port, digests)


@dataclass(frozen=True)
class Ferry:
    backends: list[Backend]
    gateways: list[Gateway]
    dial_in: DialIn | None = None

    @property
    def frontends(self) -> list[Backend | Gateway]:
        """Configured listeners in runtime order; gateway-only backends have no listener."""
        return [b for b in self.backends if b.service is not None] + list(self.gateways)


def _guide(config: Path, name: str, value: Any, read_text: TextReader) -> str | None:
    """The guide's text. A guide that cannot be read is left out with a warning: a renamed handbook page
    must not keep the whole gateway, and every backend behind it, from starting."""
    where = f"backends.{name}.guide_file"
    try:
        text = read_text(_file(config, value, where), "utf-8-sig")
    except OSError as error:
        logging.getLogger(__name__).warning("%s cannot be read (%s); serving without a guide", where,
                                            type(error).__name__)
        return None
    if len(text) > GUIDE_CHARS:
        raise ConfigError(f"{where}: at most {GUIDE_CHARS} characters")
    return text


def read(path: Path, *, read_text: TextReader = _read_text) -> Ferry:
    """Parse with the caller's file reader; runtime defaults to normal Path reads.

    A root installer supplies its own checked reader. Its admission refusals
    propagate, including for an optional guide; normal missing-guide warnings stay.
    """
    try:
        data = json.loads(read_text(path, "utf-8"))
    except (OSError, ValueError) as error:
        raise ConfigError(f"{path} is not readable JSON ({type(error).__name__})") from None
    if (not isinstance(data, dict) or "backends" not in data or set(data) - KEYS
            or not isinstance(data["backends"], dict) or not data["backends"]):
        raise ConfigError("the configuration is {\"backends\": {NAME: {...}, ...}, \"gateways\": {...}} with at "
                          "least one backend; gateways and dial_in optional")
    dial_in = _dial_in(path, data["dial_in"], read_text) if "dial_in" in data else None
    backends = []
    for name, spec in data["backends"].items():
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ConfigError(f"backend name {name!r}: lowercase letters, digits and hyphens, as Pond services")
        if not isinstance(spec, dict) or "upstream" not in spec or set(spec) - BACKEND_KEYS:
            raise ConfigError(f"backends.{name}: upstream, optional service, tools and guide_file")
        url, headers, timeout, device, keep_warm = _upstream(path, name, spec["upstream"], read_text, dial_in)
        allow, deny = _tools(name, spec.get("tools"))
        service = _file(path, spec["service"], f"backends.{name}.service") if "service" in spec else None
        guide = _guide(path, name, spec["guide_file"], read_text) if "guide_file" in spec else None
        backends.append(Backend(name, service, url, headers, timeout, allow, deny, guide, device, keep_warm))
    gateways = []
    spec_all = data.get("gateways", {})
    if not isinstance(spec_all, dict):
        raise ConfigError("gateways is {NAME: {\"service\": ..., \"backends\": [...]}}")
    known = {b.name for b in backends}
    for name, spec in spec_all.items():
        if not isinstance(name, str) or not NAME.fullmatch(name) or name in known:
            raise ConfigError(f"gateway name {name!r}: lowercase letters, digits and hyphens, not a backend's name")
        if (not isinstance(spec, dict) or set(spec) != GATEWAY_KEYS or not isinstance(spec["backends"], list)
                or not spec["backends"] or not all(isinstance(b, str) for b in spec["backends"])
                or len(set(spec["backends"])) != len(spec["backends"])):
            raise ConfigError(f"gateways.{name}: service and backends (a list of backend names, each once)")
        unknown = [b for b in spec["backends"] if b not in known]
        if unknown:
            raise ConfigError(f"gateways.{name}: no backend {unknown[0]!r}")
        gateways.append(Gateway(name, _file(path, spec["service"], f"gateways.{name}.service"),
                                tuple(spec["backends"])))
    served = {b for g in gateways for b in g.backends}
    for backend in backends:
        if backend.service is None and backend.name not in served:
            raise ConfigError(f"backends.{backend.name}: neither a service of its own nor a gateway carries it")
    return Ferry(backends, gateways, dial_in)
