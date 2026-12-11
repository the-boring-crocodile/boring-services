# boring-mcp-tender

Tender makes local MCP tools available through a Ferry. It opens an outbound
WebSocket to the Ferry and handles its requests on the computer it runs on.
Ferry controls the cloud client's sign-in and the tools it can see or call.
The Tender runs as the signed-in user, with the permissions of that user.

## Install

Use a private, unsynced folder in your profile for `tender.json`, the token,
any environment files and the log. Install one Tender per credential. Give
each computer its own credential. The TLS certificate presented by Ferry must
be trusted by the computer.

Download the ZIP for your platform and its matching `.sha256` from
[the Tender 0.1.0 release](https://github.com/the-boring-crocodile/boring-services/releases/tag/mcp-tender-v0.1.0).
The release has `boring-mcp-tender-0.1.0-linux-x86_64.zip` and
`boring-mcp-tender-0.1.0-windows-x86_64.zip`. On Linux, run
`sha256sum -c boring-mcp-tender-0.1.0-linux-x86_64.zip.sha256`. On Windows,
use `Get-FileHash .\boring-mcp-tender-0.1.0-windows-x86_64.zip -Algorithm SHA256`
and compare the complete digest with the downloaded checksum before unpacking.

On Windows, unpack the offline ZIP into a fresh folder. With 64-bit
Python 3.14 and PowerShell, run these commands from the unpacked folder:

```powershell
$Tender = Join-Path $env:LOCALAPPDATA 'boring-mcp-tender'
py -3.14 -m venv (Join-Path $Tender 'venv')
$Python = Join-Path $Tender 'venv\Scripts\python.exe'
& $Python -m pip install --no-index --require-hashes --find-links .\wheels -r .\wheels\requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'Tender installation failed' }
& $Python -m pip check
```

On Linux x86_64, unpack the matching offline ZIP and run the following
commands from the unpacked folder. macOS users can build and install from
this source tree with PyPI available. The release has no macOS offline ZIP.

```sh
umask 077
python3.14 -m venv "$HOME/.local/share/boring-mcp-tender"
mkdir -p "$HOME/.config/boring-mcp-tender"
"$HOME/.local/share/boring-mcp-tender/bin/python" -m pip install --no-index --require-hashes --find-links wheels -r wheels/requirements.txt
```

## Configure

Save `tender.json` and the private `token` in `%LOCALAPPDATA%\boring-mcp-tender`
on Windows or `~/.config/boring-mcp-tender/` on Linux. The supplied service
definitions read the configuration from these folders. The Ferry operator supplies
the public WSS URL, token and backend names.

```json
{
  "ferry_url": "wss://ferry.example.org/line",
  "token_file": "token",
  "backends": {
    "notes": {"url": "http://127.0.0.1:18590/mcp"},
    "freecad": {"command": "freecad-mcp", "args": [], "cwd": "."}
  }
}
```

HTTP entries use loopback Streamable HTTP. For a backend that requires credentials,
add `"headers_file": "notes-headers.json"` beside its `url`. Use a private UTF-8
JSON file such as `{"Authorization": "Bearer YOUR_BACKEND_KEY"}`. Tender reads
the file at startup and sends its headers on that backend's HTTP requests.
The Ferry device token stays separate. Set mode 0600 on Unix. On Windows,
save new credential files under the task user's private profile directory.
From that account, restrict inheritance and keep its read permission, for
example `icacls .\notes-headers.json /inheritance:r /grant:r "$($env:USERDOMAIN)\$($env:USERNAME):(R)"`.
Run `icacls .\notes-headers.json` to verify the resulting access before
starting Tender. Apply the same checks to the token and environment files.
Restart Tender after rotating the backend key. Transport and MCP headers are reserved.

For stdio, `command` is an
executable on Tender's PATH or a path. Use an absolute path if the service
does not inherit your desktop PATH. Use `args` for separate arguments.
Paths in the configuration are relative to `tender.json`. Optional `env`
maps variable names to files containing UTF-8 values, for example
`"env": {"FREECAD_MODE": "freecad-mode.txt"}`. A final newline is removed.
On Unix use mode 0600 for the token and environment files. On Windows keep
them under your profile and verify their ACL. `cmd` and batch files need an
explicit executable launcher. Keep credentials out of `args` and URLs.

Each stdio stream starts its own process. Ferry normally uses a new stream
per request. For a slow-starting server, an operator can set
`upstream.keep_warm` for that backend on [Ferry](https://github.com/the-boring-crocodile/boring-services/blob/mcp-ferry-v0.2.1/mcp-ferry/README.md#dial-in-devices).
The same process then serves successive requests until the stream ends.
Each HTTP stream also owns its session and cookies. With a matching Ferry,
a carried tool call can send a short remaining time budget to its local
HTTP backend. Ferry reserves part of that budget for the reply on the device
line. Older peers continue to handle the same wire envelope
without the local deadline. Update Tender before Ferry when both need this
behaviour.
A crashed backend is held briefly before a new stream starts it. A cancelled
or lost reply can leave a completed write.

### Run and check

Run the first command in one terminal and the second in another under the
same user account.

**Windows PowerShell**

```powershell
& "$env:LOCALAPPDATA\boring-mcp-tender\venv\Scripts\boring-mcp-tender.exe" run --config "$env:LOCALAPPDATA\boring-mcp-tender\tender.json"
& "$env:LOCALAPPDATA\boring-mcp-tender\venv\Scripts\boring-mcp-tender.exe" status --config "$env:LOCALAPPDATA\boring-mcp-tender\tender.json"
```

**Linux**

```sh
"$HOME/.local/share/boring-mcp-tender/bin/boring-mcp-tender" run --config "$HOME/.config/boring-mcp-tender/tender.json"
"$HOME/.local/share/boring-mcp-tender/bin/boring-mcp-tender" status --config "$HOME/.config/boring-mcp-tender/tender.json"
```

`connected` is the Ferry line.
An `answered` backend returned a valid response on the current line. An
`unchecked` backend still needs a call, and `failed` means the local stream
ended unexpectedly. A stale status can follow a hard stop. The status file
sits beside the configuration. Run one agent for that file.

- **Windows:** From the extracted ZIP, run `.\install\Register-Tender.ps1`
  as the same user who installed Tender. The task runs at logon with limited
  privileges. Start it now with `Start-ScheduledTask -TaskName 'Boring MCP Tender'`.
  It writes `tender.log` in the config folder. To remove autostart, stop the
  task and unregister it with that name.
- **Linux:** Copy `install/boring-mcp-tender.service` to
  `~/.config/systemd/user/`. Run `systemctl --user daemon-reload` and
  `systemctl --user enable --now boring-mcp-tender`. Read the log with
  `journalctl --user -u boring-mcp-tender`. Use `disable --now` to stop autostart.
- **macOS:** Replace every `/Users/YOU` in
  `install/org.boringpond.tender.plist` with your absolute home path and
  copy it to `~/Library/LaunchAgents/`. Load it with
  `launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/org.boringpond.tender.plist"`.
  To remove it, use `launchctl bootout "gui/$(id -u)/org.boringpond.tender"`
  then remove the plist.

### Slow calls to a Windows loopback bridge

If the backend connects to a local bridge that listens only on IPv4, use
`127.0.0.1` as the bridge host. On Windows, `localhost` can try `::1` first
and spend seconds before falling back to IPv4. That delay can recur on each
call if the backend opens a new bridge connection each time.

For `freecad-robust-mcp`, put `127.0.0.1` on one line in `freecad-host.txt`
next to `tender.json`. Set `FREECAD_SOCKET_HOST` in the FreeCAD backend's
`env`, keeping any existing entries, and restart Tender.

```json
"env": {"FREECAD_SOCKET_HOST": "freecad-host.txt"}
```

Check `tender.log` for replies taking two seconds or longer. Tender logs
the backend name and the elapsed time from forwarding a tool request to
receiving its reply. That timing covers the local backend hop.

## Grant and revoke access

Ferry offers all tools advertised by a Tender backend when its configuration
omits `tools`. For Crocodile-backed services, use the service's callers and
roles to control access. Readers may call tools the backend marks read-only.
Writers may call any offered tool. If the backend advertises a tool that can
run code, a writer can call it. Configure the local application to advertise
only capabilities you intend that service's writers to use.

To retire a computer, remove its device and matching backend configuration
on Ferry and restart it. To rotate a credential, replace the digest on
Ferry, restart Ferry, then replace the token file and restart Tender. The
device credential and the user's Ferry sign-in are independent.

Ferry transports tool calls and replies. Only bounded progress and log
notifications can travel back over the line. Legacy server requests such
as sampling, roots and elicitation get a local `Method not found` reply.
