"""One subprocess and one MCP stdio session per Ferry stream."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import anyio
from mcp_types import JSONRPCMessage, jsonrpc_message_adapter

from .config import ConfigError, Stdio, private_value
from .wire import MAX_FRAME

log = logging.getLogger(__name__)
STDERR_SAMPLE = 4096
BASE_ENV = {
    "APPDATA", "COMMONPROGRAMFILES", "HOME", "HOMEDRIVE", "HOMEPATH", "LANG", "LC_ALL", "LC_CTYPE",
    "LOCALAPPDATA", "LOGNAME", "PATH", "PATHEXT", "PROGRAMDATA", "PROGRAMFILES", "SYSTEMDRIVE",
    "SYSTEMROOT", "TEMP", "TMP", "TMPDIR", "USER", "USERNAME", "USERPROFILE", "WINDIR", "XDG_CONFIG_HOME",
    "XDG_DATA_HOME", "XDG_RUNTIME_DIR",
}


def _environment(spec: Stdio) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key in BASE_ENV}
    for key, path in spec.env_files.items():
        try:
            value = private_value(path, f"env.{key}").decode("utf-8")
        except UnicodeError:
            raise ConfigError(f"env.{key}: expected UTF-8") from None
        if "\0" in value:
            raise ConfigError(f"env.{key}: a NUL is not valid in an environment value")
        env[key.upper() if os.name == "nt" else key] = value
    return env


async def _start(spec: Stdio) -> asyncio.subprocess.Process:
    env = _environment(spec)
    # Resolve before spawning so cwd only controls the server's working directory.
    command = shutil.which(spec.command, path=env.get("PATH", os.defpath))
    if command is None:
        raise ConfigError("stdio executable not found")
    args = (os.path.abspath(command), *spec.args)
    if os.name == "nt":
        if args[0].lower().endswith((".bat", ".cmd")):
            raise ConfigError("stdio requires an executable on Windows; select its interpreter explicitly")
        python = Path(sys.executable)
        if python.name.lower() == "pythonw.exe":
            python = python.with_name("python.exe")
        return await asyncio.create_subprocess_exec(
            str(python), "-I", "-m", "boring_mcp_tender._windows_child", *args,
            cwd=spec.cwd, env=env, creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=MAX_FRAME,
        )
    return await asyncio.create_subprocess_exec(
        *args, cwd=spec.cwd, env=env, start_new_session=True,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        limit=MAX_FRAME,
    )


class StdioSession:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process

    async def send(self, message: JSONRPCMessage) -> None:
        assert self.process.stdin is not None
        raw = message.model_dump(mode="json", by_alias=True, exclude_none=True)
        self.process.stdin.write(json.dumps(raw, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n")
        await self.process.stdin.drain()

    async def messages(self) -> AsyncIterator[JSONRPCMessage]:
        assert self.process.stdout is not None
        while line := await self.process.stdout.readline():
            if len(line) > MAX_FRAME:
                raise ValueError("stdio frame too large")
            yield jsonrpc_message_adapter.validate_json(line)


async def _stderr(reader: asyncio.StreamReader, backend: str) -> None:
    remaining = STDERR_SAMPLE
    seen = 0
    try:
        while chunk := await reader.read(4096):
            seen += len(chunk)
            if remaining and log.isEnabledFor(logging.DEBUG):
                sample = chunk[:remaining].decode("utf-8", "replace")
                # repr keeps control characters and continuation lines out of the log format.
                log.debug("stdio stderr %s: %r", backend, sample)
                remaining -= min(remaining, len(chunk))
    finally:
        if seen:
            log.info("stdio stderr %s: %d bytes", backend, seen)


async def _discard(reader: asyncio.StreamReader) -> None:
    while await reader.read(8192):
        pass


async def _stop(process: asyncio.subprocess.Process) -> None:
    if os.name == "nt":
        # The child wrapper owns the Job Object. Killing it closes the handle.
        with suppress(ProcessLookupError):
            process.kill()
    else:
        # Kill the group even when the leader has already exited.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None
    process.stdin.close()
    # Proactor and selector transports can wait for the pipes even after process exit.
    with anyio.fail_after(5, shield=True):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(_discard, process.stdout)
            tasks.start_soon(_discard, process.stderr)
            await process.wait()


@asynccontextmanager
async def open_stdio(spec: Stdio, name: str) -> AsyncIterator[StdioSession]:
    with anyio.CancelScope(shield=True):
        process = await _start(spec)
    try:
        assert process.stderr is not None
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(_stderr, process.stderr, name)
            try:
                yield StdioSession(process)
            finally:
                tasks.cancel_scope.cancel()
    finally:
        await _stop(process)
