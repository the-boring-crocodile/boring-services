"""boring-mcp-ferry as a process.

    boring-mcp-ferry http --config <config.json> [--state-dir DIR] [--no-call-log]
    boring-mcp-ferry device-credential --out FILE
    boring-mcp-ferry device --config <device.json>

Starts one front end per backend that has a `service`, and one per gateway (each
on its own port, as its ServiceConfig says) in one process, with each one's
registration watchdog. A backend that
is down does not stop the ferry: its service shows as unavailable. A bad
configuration stops it before anything listens (exit status 2, the reason on
stderr). If configured, a separate device listener serves /line. SIGTERM
stops every listener.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import secrets
import sys
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, TypeVar

from boring_service_kit.calllog import CallLog
from boring_service_kit.http import ServiceConfig, ServiceInfo
from boring_service_kit.pond import run
from boring_service_kit.tools import default_state_dir

from boring_mcp_tender.agent import main as tender_main
from .config import Backend, ConfigError, DialIn, Ferry, Gateway, _every_address, dial_in_listener, read
from .dial_in import DialInEndpoint
from .ferry import ArrivalGate, Carried, DialInUpstream, HealthGate, Upstream, front, gateway_front


@dataclass
class Front:
    """One front end (a backend's own, or a gateway): its name, how it is put on the network, its ASGI app."""
    name: str
    config: ServiceConfig
    server: Any
    app: Any


Config = TypeVar("Config")


def _where(spec: Backend | Gateway) -> str:
    group = "backends" if isinstance(spec, Backend) else "gateways"
    return f"{group}.{spec.name}.service"


def _read_services(ferry: Ferry, loader: Callable[[Path], Config]) -> list[tuple[Backend | Gateway, Config]]:
    configured = []
    for spec in ferry.frontends:
        assert spec.service is not None
        try:
            config = loader(spec.service)
        except (OSError, ValueError) as error:
            raise ConfigError(f"{_where(spec)}: {error}") from None
        configured.append((spec, config))
    return configured


def _check_frontends(configured: list[tuple[Backend | Gateway, ServiceInfo]], dial_in: DialIn | None) -> None:
    """The same frontend constraints for read-only checks and runtime preparation."""
    identities: dict[str, dict[str | int, str]] = {"port": {}, "URL": {}, "client_id": {}}
    for spec, config in configured:
        if _every_address(config.bind):
            raise ConfigError(f"{_where(spec)}: bind the ferry's own address on its default network (172.16.46.2 in the "
                              "template), or loopback, not every address: the backends share the ferry's other "
                              "networks and must not reach its front ends")
        for what, key in (("port", config.port), ("URL", config.url), ("client_id", config.client_id)):
            if key is None:
                continue
            seen = identities[what]
            if key in seen:
                raise ConfigError(f"{seen[key]} and {spec.name} have the same {what}: each front end is its own service "
                                  "(its own service-add, URL and port)")
            seen[key] = spec.name
    if dial_in is not None and dial_in.port in identities["port"]:
        raise ConfigError(f"dial_in and {identities['port'][dial_in.port]} have the same port")


def _read(path: Path) -> Ferry:
    """The configuration with the device listener's address resolved, as validation and startup see it."""
    ferry = read(path)
    if ferry.dial_in is None:
        return ferry
    bind, port = dial_in_listener(ferry.dial_in, path)
    return replace(ferry, dial_in=replace(ferry.dial_in, bind=bind, port=port))


def validate(path: Path) -> None:
    """Read configuration and frontend metadata without creating runtime state or clients."""
    ferry = _read(path)
    _check_frontends(_read_services(ferry, ServiceConfig.inspect), ferry.dial_in)


def prepare(path: Path, state_dir: Path | None, log_calls: bool
            ) -> tuple[list[Front], list[Upstream], DialInEndpoint | None]:
    """Every listener and the upstreams they share, checked before anything listens."""
    ferry = _read(path)
    configured = _read_services(ferry, ServiceConfig)
    _check_frontends([(spec, config.info()) for spec, config in configured], ferry.dial_in)
    dial_in = DialInEndpoint(ferry.dial_in) if ferry.dial_in is not None else None
    upstreams: dict[str, Upstream] = {}
    for backend in ferry.backends:
        if backend.device is None:
            upstreams[backend.name] = Upstream(backend)
        else:
            assert dial_in is not None
            upstreams[backend.name] = DialInUpstream(backend, dial_in)
    prepared: list[Front] = []
    def calls(name: str) -> CallLog:
        return CallLog((state_dir or default_state_dir("boring-mcp-ferry")) / f"{name}-calls.jsonl"
                       if log_calls else None)

    by_name = {backend.name: backend for backend in ferry.backends}
    for spec, config in configured:
        backend_front = isinstance(spec, Backend)
        if backend_front:
            server = front(spec, upstreams[spec.name], config, calls(spec.name))
            # Only a front end that registers with a Pond answers the heartbeat with its backend's
            # state: that answer comes before the token check, and without a Pond nobody needs it.
            app = (HealthGate(config.app(server), upstreams[spec.name]) if config.watchdog is not None
                   else ArrivalGate(config.app(server)))
        else:
            # Like a backend's front end, a gateway signs callers in as its ServiceConfig says.
            carried = {name: Carried(by_name[name], upstreams[name], config.call_limit) for name in spec.backends}
            server = gateway_front(spec, carried, config, calls(spec.name))
            app = ArrivalGate(config.app(server))
        prepared.append(Front(spec.name, config, server, app))
    return prepared, list(upstreams.values()), dial_in


async def serve(fronts: list[Front], upstreams: list[Upstream], dial_in: DialInEndpoint | None) -> None:
    """Every listener until the process is told to stop. Each uvicorn restores the
    previous SIGTERM handler when it stops and raises the signal again, so one SIGTERM
    stops them all in turn (tested)."""
    try:
        with ExitStack() as sockets:
            device_server = device_task = None
            if dial_in is not None:
                # Keep the socket rather than probing and risking a second bind after registration.
                listener = await dial_in.bind()
                sockets.callback(listener.close)
                device_server = dial_in.server()
                device_task = asyncio.ensure_future(device_server.serve(sockets=[listener]))
            listeners = [run(f.app, f.config.watchdog, f.config.bind, f.config.port) for f in fronts]
            try:
                await asyncio.gather(*listeners, *([device_task] if device_task else []))
            finally:
                # gather does not stop the others when one fails (a front end that cannot bind):
                # the device listener stops accepting before its refusal count is closed below.
                if device_server is not None and device_task is not None:
                    device_server.should_exit = True
                    await asyncio.gather(device_task, return_exceptions=True)
    finally:
        if dial_in is not None:
            dial_in.close()
        for upstream in upstreams:
            await upstream.close()


def quiet_http_logs() -> None:
    """The HTTP clients log every request's URL at INFO, and the SDK's client a redirect's target
    at WARNING; a backend's URL can hold its secret path. The ferry's own messages redact it."""
    for noisy in ("httpx2", "httpcore2", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("mcp.client").setLevel(logging.ERROR)


def _configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    quiet_http_logs()


def device_credential(out: Path) -> None:
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    # Exclusive creation (also refuses a symlink); never put the token on disk.
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="ascii", closefd=False) as file:
                file.write(digest + "\n")
        finally:
            os.close(fd)
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    print(token)
    print("Copy this token to the laptop; it will not be shown again.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="boring-mcp-ferry", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    http = commands.add_parser("http", help="every backend's front end over HTTP, configured by --config")
    http.add_argument("--config", type=Path, required=True, help="the ferry's configuration (config.json)")
    http.add_argument("--state-dir", type=Path)
    http.add_argument("--no-call-log", action="store_true")
    credential = commands.add_parser("device-credential", help="create a credential for a dial-in device")
    credential.add_argument("--out", type=Path, required=True, help="new file to hold the credential hash")
    laptop = commands.add_parser("device", help="connect to Ferry and relay to local MCP servers")
    laptop.add_argument("--config", type=Path, required=True, help="the laptop's configuration (device.json)")
    args = parser.parse_args(argv)
    if args.command == "device-credential":
        try:
            device_credential(args.out)
        except FileExistsError:
            credential.exit(2, "device-credential: output file already exists; not overwritten\n")
        except OSError as error:
            credential.exit(2, f"device-credential: cannot create credential file ({type(error).__name__})\n")
        return
    try:
        if args.command == "device":
            tender_main(["run", "--config", str(args.config)])
            return
        prepared, upstreams, dial_in = prepare(args.config, args.state_dir, not args.no_call_log)
        _configure_logging()
        for f in prepared:
            logging.getLogger("boring_mcp_ferry").info("carrying %s at %s (port %d)", f.name, f.config.url,
                                                       f.config.port)
        asyncio.run(serve(prepared, upstreams, dial_in))
    except ConfigError as error:
        print(json.dumps({"status": "refused", "code": "invalid_request", "message": str(error)}), file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":  # pragma: no cover
    main()
