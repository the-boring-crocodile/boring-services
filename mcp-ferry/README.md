# boring-mcp-ferry

Carries MCP servers you did not write to a Crocodile's Ponds, as ordinary
services, or straight to a person's client: a sign-in in front, the server on a
private network behind.

Most MCP servers use MCP's authorization not at all. They run over stdio, or
over HTTP with no authentication or a static secret. That suits one person on
one machine. On a shared host, any local process could use such a server. The
ferry gives each one what the Pond expects from a service:

- every call carries a token the Crocodile minted for that Pond and that
  service, checked by introspection with the role from its Crocodile grant;
- the Crocodile's grants decide which Ponds see it;
- registration and the heartbeat (the service shows as unavailable while its
  server is down; for a dial-in device, while the device's line is down).

Behind the ferry the server stays as its authors made it, in the setting it was
made for: a container on an internal network that only the ferry joins.

The ferry works without a Pond as well: its front ends then sign a person's
client (Claude on the web, say) in themselves ([Without a Pond](#without-a-pond)).

Not sure which setup fits? [GUIDE.md](GUIDE.md) starts from what you want to do
and walks through one complete setup, from a hosted AI client to a laptop.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../docs/ferry-dark.svg">
  <img alt="Ferry, someone else's MCP server behind a door: a Pond calls Ferry's Pond front end with a token the Crocodile minted, and that front end has the Crocodile check it and registers the backend as one Pond service; Claude on the web signs in at Ferry's gateway with the approval secret and gets four tools, service_list, describe, read and call. Both front ends run in one Ferry container; behind them, ha-mcp and another server that are not ours sit on private networks only the ferry joins. ha-mcp sits behind both front ends; without a Pond, only the gateway's half is needed." src="../docs/ferry.svg">
</picture>

## What crosses

Only `tools/list` and `tools/call`; that is all a Pond's worker asks for.

- The server's tools are listed as it states them, minus any the ferry's
  `tools` filter leaves out.
- A tool the server marks read-only needs the caller's `reader` role, any
  other tool `writer`. The marks are the server's own hints: configure only
  servers whose marks you accept.
- The server's answer, its own errors included, is passed on unchanged.
- Backend tool reads use the configured call deadline, or have no read
  timeout when neither the backend nor the front end sets a limit.
- One deadline per call (the backend's `timeout_seconds`, at most the Pond's
  call time), counted from the request's arrival, covers checking the tool list
  and the call. Without a Pond there is no Pond's call time: only
  `timeout_seconds` bounds a call, so set it. The tool list is cached for a minute and fetched once at a time.
- Server unreachable: refused `unavailable`. A tool-list count/page cap is
  refused `limit`; a tool-list fetch deadline is refused `timeout`. No tool
  call was sent in those cases. No time left before sending a tool call:
  refused `not_admitted`. No answer after dispatch, a broken connection or a
  protocol error remains failed: the call may have run. A broken connection uses
  unavailable; protocol and unexpected backend errors use upstream_error, with
  backend_code retained for protocol errors and effects unknown. Nothing is retried.
  A new or removed tool shows within a minute.
- Its texts (descriptions, answers) are the server's, not ours: data to check.

## Configuration

One ferry carries several backends. Each backend has its own front end, or sits
behind a gateway (below): `config/services/NAME.json`, a boring-service-kit
configuration like every service's (its URL and one authentication mode).
Towards a Pond that is mode=crocodile: the same authority supplies registration
and introspection, and its grant supplies the role. Keys carry their role;
mode=issuer assigns one role to approved clients and does not register with a
Pond. Container listener addresses belong to Compose, not these files.
`config/config.json` lists the backends:

```json
{"backends": {
  "homeassistant": {
    "service": "services/homeassistant.json",
    "upstream": {"url_file": "../credentials/homeassistant-url"},
    "tools": {"deny": ["ha_restart"]}
  }
}}
```

| Key | What |
|---|---|
| `service` | the backend's frontend configuration. At first install Compose assigns its port and fixed default-network address; a wildcard Ferry bind is refused. The public `url` names the reverse-proxied MCP endpoint. |
| `upstream.url` / `upstream.url_file` | where the ferry reaches the backend; `url_file` when the URL is itself a secret (a secret path) |
| `upstream.headers_file` | optional JSON object of HTTP headers, for a server with a static secret |
| `upstream.timeout_seconds` | optional; capped by the Pond's call time when configured. URL upstreams have no overall call deadline without either setting; device upstreams have [their own defaults](#dial-in-devices). |
| `upstream.keep_warm` | optional boolean for a device backend. Reuse one MCP stream across tool listings and calls. Defaults to false. |
| `tools.allow` / `tools.deny` | optional for URL and device backends. Omit `tools` to expose every tool the backend advertises. A filtered tool is neither listed nor callable. |

Relative paths resolve next to the file naming them. Unknown keys are refused,
so a typo cannot drop a restriction silently. Two backends with the same port,
URL or client_id are refused: each is its own service.

## Dial-in devices

A laptop can open one WebSocket to Ferry instead of Ferry connecting to a
backend URL: the laptop only connects out (HTTPS, port 443), from any network.
Configure a device listener and use `upstream.device` instead of `url` or
`url_file` (no `headers_file`). The line names the backend by its Ferry name
(`laptop` here), not the device name.

**Does the laptop qualify?** Check before you set anything up:

- It reaches Ferry's host name directly on port 443 (WebSocket over TLS). The
  agent uses no forward proxy: a network that sends all traffic through a
  proxy blocks it. From the laptop, `curl --noproxy '*' -sI https://ferry.example.org/`
  should print an HTTP status line (it shows that the host is reachable
  without a proxy; the agent's own log then shows whether the line opens).
- Tender can start a local stdio MCP server or connect to one over Streamable
  HTTP on loopback (`http://127.0.0.1:PORT/...`). For a loopback HTTP server,
  Tender can also send static authentication headers from the local backend’s private
  `headers_file`. Configure this on the device as described in the [Tender guide](../mcp-tender/README.md#configure).
- Ferry carries tools (listing and calls), not resources or prompts; the local
  server's own requests (sampling, roots, elicitation) are answered "Method not
  found" on the laptop.
- On Windows Tender runs as the signed-in user and only
  checks that the token is inside your profile, not who can read it (see
  [Tender](#tender)).

The configuration, with the laptop's backend behind its own front end
(`service`); for a laptop that is reachable only through a gateway, leave out
`service` and list the backend in the gateway instead
([GUIDE.md](GUIDE.md) shows that complete setup):

```json
{
  "dial_in": {
    "devices": {"anna": {"credential_file": "devices/anna.sha256"}}
  },
  "backends": {
    "laptop": {
      "service": "services/laptop.json",
      "upstream": {"device": "anna", "timeout_seconds": 20}
    }
  }
}
```

**Keep a slow-starting stdio backend warm.** Add `"keep_warm": true` next
to `"device": "anna"` in that backend's `upstream` on Ferry. Tender starts
the process on the first request and keeps it until the stream closes.
Ferry uses one session for that backend and serves one request at a time.
The first request includes startup, and a waiting request uses its own
deadline. After a failed or cancelled request, the next request opens a
fresh stream. A request that may have taken effect is never retried.
Disconnecting Tender or stopping Ferry closes the stream. Keep this off for
servers that need a fresh process per request.

**Where it listens.** As for the front ends, Compose owns the address in an
installed Ferry: leave out `bind` and `port`. The installer gives the device
listener the next target port after the front ends (with the one front end
above, 18521) and writes it into `compose.yaml` as the `BORING_SERVICE_LISTENERS`
entry for `/run/config/config.json`; it is published on host loopback like
the front ends' ports. Point the reverse proxy's `/line` route at that port.
Outside a container (a plain process), name `"bind"` and `"port"` in `dial_in`
instead; then Ferry refuses `BORING_SERVICE_LISTENERS`. The bind is an IP
address, never a host name or every address. Use a port in Ferry's own range
18520-18529: 18530-18539 belongs to Boring Tunnel.

**An existing installation.** `compose.yaml` is yours after the first install,
and deploys do not rewrite it. To add dial-in to an installed Ferry, add the
entry yourself: in `BORING_SERVICE_LISTENERS`,
`"/run/config/config.json": {"bind": "172.16.46.2", "port": PORT}` with a
published port no front end uses, then the `dial_in` section (without `bind`
and `port`). A deploy checks the configuration with the new image before it
switches, so a missing entry stops the deploy, not the running Ferry; a
restart with `dial_in` but no entry fails at startup and says what is missing.

Create the credential from the configuration directory (create `devices/` first):

    boring-mcp-ferry device-credential --out devices/anna.sha256

The command prints the token once for you to copy securely to the laptop. It
writes only the SHA-256 digest (one line of lowercase hex) and will not
overwrite an existing file or follow a symlink. Ferry reads the digest at
startup. The laptop connects to `wss://YOUR-HOST/line` with
`Authorization: Bearer <token>` (the scheme is case-insensitive); do not put
the token in the URL.

**In front of it.** The device listener is plain HTTP and must never be
reachable directly from the Internet. The reverse proxy **must** terminate TLS,
pass the WebSocket upgrade and the Authorization header without logging that
header, and time out clients that are slow to send their request headers.
Ferry's HTTP keep-alive and concurrency settings do not bound idle sockets that
have not sent complete headers. With Caddy, which passes WebSocket upgrades by
itself:

```
{
  servers {
    timeouts {
      read_header 10s
    }
  }
}

ferry.example.org {
  handle /line {
    reverse_proxy 127.0.0.1:18521
  }
  handle {
    reverse_proxy 127.0.0.1:18520
  }
}
```

The first route is the device line, the second the front end the AI client
signs in at (its MCP path and sign-in pages). Both share one host name; adjust
the ports to the `BORING_SERVICE_LISTENERS` entries in your `compose.yaml`.

Caddy has no limit on connections per client address of its own: set one in
the host firewall (for example nftables `ct count`) or use a proxy that has it.
The peer address Ferry logs is the proxy's, not the device's. The device
listener serves WebSocket upgrades only. Everything it refuses counts as a
refused line: a wrong or missing token, another path, a malformed upgrade, a
request too large to read (answered 431 or 414 at once), invalid HTTP (400),
and plain HTTP requests (404), including upgrades other than WebSocket. Ferry
logs the first refusal at once, with the peer's `host:port`, and the ones after
it as one count per minute (and at shutdown), not one line each.
Write IPv6 addresses without brackets (`::1`, not `[::1]`). Ferry acquires the
device socket before starting or registering any front end; a bind failure
prevents startup.

Device requests are timed from before the stream opens, including the MCP
handshake. A tool listing has 30 seconds by default, including all pages, or
the configured backend timeout if set; the front end also applies any shorter
Pond call limit. A tool call has at most 120 seconds, or less if the backend
timeout or Pond call limit is smaller. A timed-out call may have run; Ferry
does not retry it.

The newest authenticated line wins: it closes the device's older connection.
Ferry reports the backend unavailable while the device is disconnected.
"Available" for a device backend means that its line is connected, not that
the local server answers: all backends of one device show as available while
its line is up, even when one local server is stopped. To check end to end,
call a harmless read-only tool. A tool list comes from the line that is
connected; after a reconnect Ferry fetches it again.

To revoke access, remove the device and remove or reconfigure any backends that
name it, then restart Ferry. On an installed Ferry these files are in the home's
`config/` (`/opt/boring-mcp-ferry/config/config.json` and `config/devices/` by
default); edit them there and restart the container:
`sudo docker compose --env-file /opt/boring-mcp-ferry/boring-image.env -f /opt/boring-mcp-ferry/compose.yaml restart ferry`. Removing its credential file also blocks access
on restart, but Ferry will refuse to start until that configuration is fixed.

**Moving a device to another laptop.** Stop the agent on the old laptop first,
then start it on the new one. Two agents with the same token keep taking the
line from each other (the newer wins, the older reconnects). Give each laptop
that runs at the same time its own device and credential. When a laptop is
retired or lost, rotate its credential: create a new one under a new file name
(`device-credential` never overwrites one), put the digest file into the
installed `config/devices/`, point the device's `credential_file` at it, restart
Ferry as above, and give the new token to the laptop that replaces it.

<a id="device-agent"></a>

## Tender

A computer dials out using [boring-mcp-tender](../mcp-tender/README.md).
Tender supports loopback Streamable HTTP and local stdio MCP programs.
The configuration keys on Ferry and the v1 line stay compatible.
`boring-mcp-ferry device --config FILE` remains an alias during the transition.


## Gateways (optional)

As you connect more services, the client's tool list grows: source search,
drawings, browser actions, builds and warehouse tools all compete for attention.
A gateway gives the agent a smaller starting point. It sees four tools, asks
which services are available, and reads the relevant backend's tool descriptions
when it needs them. You can keep several services available without presenting
all their tools up front.

Tool definitions also consume context tokens: names, descriptions and input
schemas are text the model receives. When a client sends the whole tool list
up front, a larger list adds input tokens even before a tool is called.
Ferry can reduce that initial overhead by exposing four tools and loading a
backend's descriptions when requested. This can reduce token-based cost;
actual savings depend on the client's own tool discovery, prompt caching
and how many backends the task uses. Discovery calls and their results also
consume tokens. [Anthropic's tool-use documentation](https://platform.claude.com/docs/en/agents-and-tools/tool-use/overview#pricing)
explains how tool definitions contribute to API usage; a Copilot subscription
need not bill that usage in the same way.

The trade-off is an extra discovery step. The model must choose a service,
inspect its tools and then call one through the gateway. Direct connections
are simpler when you use only a few tools or your client handles their full
list well. A smaller initial list does not by itself prove lower total token
use or better answers; that depends on the client, model and task.

For example, pondNT can keep core and Knowledge directly available while
putting source search, Canvas and D365 tools behind Ferry. The agent can start
with its workspace and notes, then discover specialist tools as needed.

A gateway is one front end over the selected backends. Configure those
backends and name which ones it carries:

```json
{"backends": {
   "d365": {"upstream": {"url": "http://127.0.0.1:18514/mcp", "headers_file": "d365.headers.json"},
            "guide_file": "../kit/d365.md"}},
 "gateways": {"pondnt-services": {"service": "services/gateway.json", "backends": ["d365"]}}}
```

| Tool | Role | What |
|---|---|---|
| `service_list` | reader | the backends, and whether each answers now (a device backend: whether its line is connected) |
| `service_describe(service)` | reader | its tools (name, description, input schema, read_only), its MCP instructions, its `guide_file` |
| `service_read(service, tool, arguments)` | reader | a tool the backend marks read-only; refused otherwise |
| `service_call(service, tool, arguments)` | the tool's | any offered tool; reader for read-only tools, writer otherwise |

- Calls follow the passthrough contract above (filter, role, one deadline, answers and errors unchanged,
  `status: running` included, nothing retried).
- Nested `arguments` may be omitted to use an empty object. When supplied, it must be an object;
  null, arrays and other values are refused before the backend is called.
- Linux deployment checks enumerate backend frontends and gateways from the runtime configuration.
  Reach checks cover their authority URLs; smoke checks each frontend endpoint and any configured
  Pond registration. Backend availability remains the heartbeat's responsibility.
- A backend needs `service` (its own front end) only when it is not behind a gateway. It may have both:
  each front end is its own way in, with its own sign-in. For a gateway only, leave `service` out (and
  its proxy route).
- A gateway selects one mode like any frontend: crocodile, issuer
  ([Without a Pond](#without-a-pond)) or keys. Native keys runs retain the
  loopback guard; Linux deployments use the Compose exposure policy.

## Without a Pond

The ferry and a few MCP servers, used straight from a person's client (Claude on
the web, say), with no Crocodile: each front end signs its person in itself, as
any service can ([Where a service lives](../README.md#where-a-service-lives)).
One gateway carries them all under one name, one sign-in and one connector; the
client sees the four gateway tools and reads a server's tools when it needs
them. A backend may have its own front end instead, so the client sees its tools
directly, at the price of a host name, an approval secret and a connector each.
Both can be mixed, and a backend may have both: each front end is its own way
in. A Pond and a person can share a backend that way: its own front end towards
the Pond (mode=crocodile), a gateway with mode=issuer for the person.

What it needs:

- **A host name of its own**, its DNS pointing at the host, routed whole to the
  front end's port: the sign-in paths (`/authorize`, `/token`, `/revoke`,
  `/approve`, the authorization-server metadata) sit at the root of the name.
  In Caddy, before the install (the deploy checks the front end through it):

      tools-url.example.test {
          reverse_proxy 127.0.0.1:18520
      }

- **The sign-in database** in `/data/state/oauth/`, one file per front end: the
  install creates that directory, private to the ferry's account, and the kit
  refuses any other that is not.
- **The approval secret**: 32 random bytes in `credentials/`, root's and the
  service account's only. Whoever connects enters it once on the approval page;
  without it no client gets a token.
- **No Crocodile registration**: there is no Crocodile. The deploy checks the
  front end's answer (401 and its metadata) and skips the reach and
  registration checks.
- **`timeout_seconds` on each backend**: without a Pond nothing else bounds a
  call.

After downloading, verifying and unpacking the archive, prepare a protected
root-owned /root/mcp-ferry-config directory. Its config.json selects the
backend and gateway, for example:

```json
{"backends":{"homeassistant":{"upstream":{"url_file":"../credentials/homeassistant-url","timeout_seconds":60}}},
 "gateways":{"tools":{"service":"services/tools.json","backends":["homeassistant"]}}}
```

Its services/tools.json selects the own issuer and one approved-client role:

```json
{"url":"https://tools-url.example.test/mcp","mode":"issuer",
 "issuer":{"database":"/data/state/oauth/tools.db",
 "approval_secret_file":"../../credentials/tools-approval","subject":"robin","role":"writer"}}
```

Provision credentials/homeassistant-url with the backend URL and any secret
path, and credentials/tools-approval with a private approval secret. These
are explicit protected inputs; container bind and port settings stay in
Compose. Install with one command:

    sudo /root/releases/boring-mcp-ferry-VERSION/deploy --install --config-dir /root/mcp-ferry-config

The ferry then runs, and `service_list` shows the backend unavailable until its
container is in `/opt/boring-mcp-ferry/compose.yaml` (Installing, below; the
example); the next `deploy` starts it:
`sudo /root/releases/boring-$S-$V/deploy /opt/boring-mcp-ferry`.

**In Claude:** add a custom connector with `https://$H/mcp` and sign in; the
approval page asks for the secret, which you read with
`sudo cat /opt/boring-mcp-ferry/credentials/tools-approval`.

**What an approval hands over.** Every client approved with the secret acts as
the one `subject` (`robin` above), with its role, on every backend the front end
carries: `writer` may call any tool those backends offer, `reader` only those
they mark read-only. An access token lasts an hour; a client stays signed in
through its refresh token while it is used (14 days unused end it). A new
approval secret stops new approvals, not existing ones. To see and remove
approved clients (if the service home also has an operator `.env`, add
`--env-file /opt/boring-mcp-ferry/.env` before the managed env file):

    sudo docker compose --env-file /opt/boring-mcp-ferry/boring-image.env -f /opt/boring-mcp-ferry/compose.yaml exec ferry \
        boring-service-oauth --db /data/state/oauth/tools.db clients
    sudo docker compose --env-file /opt/boring-mcp-ferry/boring-image.env -f /opt/boring-mcp-ferry/compose.yaml exec ferry \
        boring-service-oauth --db /data/state/oauth/tools.db client-remove CLIENT_ID

## Installing

Follow [Installing on Linux](../README.md#installing-on-linux), with
`--config-dir` holding `config.json`, `services/` and `credentials/`. The stack
is the ferry plus one container per backend that runs on the Ferry host (a
dial-in device backend needs none); the template's comments show a backend
block. For each such backend:

1. Its container in `compose.yaml`, image pinned by digest, on its own network
   with `internal: true`, which the ferry joins; nothing published. Its
   service name is the host in the backend's URL (`http://NAME:PORT/...`);
   the network is named three times alike: under the backend, in the
   ferry's `networks:`, and at the top level with `internal: true`. Files the
   backend needs (a script, its settings) go into the home beside
   `compose.yaml`, mounted read-only;
   `cap_drop: [ALL]` (without `NET_RAW` it cannot craft packets to the ferry's
   own address on that network: the bind alone keeps out ordinary traffic only).
2. Its entry in `config.json` and, unless only a gateway carries it, its front
   end in `services/NAME.json`.
3. Towards a Pond: use the installer's --url and --callers NAME=ROLE options;
   it registers each selected frontend after typed APPLY and writes its secret
   directly into HOME/credentials. Use empty frontend JSON inputs. Without a
   Pond, use the explicit issuer configuration and approval secret above.
4. Its own secrets (an API token, the URL with a secret path) into
   `credentials/`, root's and the service account's only.

The reverse proxy routes each front end to its loopback port: one that trusts
the Crocodile by its path and its metadata path, as for any service; one with
its own sign-in by its whole host name (Without a Pond). Towards a Pond, the
ferry's container must
reach the Crocodile's public URL (introspection, registration): its network is
`172.16.46.0/24`.

## Example: ha-mcp for a Home Assistant

ha-mcp ([homeassistant-ai/ha-mcp](https://github.com/homeassistant-ai/ha-mcp))
in its HTTP mode, `ha-mcp-web`, checks nothing but its URL path. Behind the
ferry:

- its container joins the ferry's internal network and `hass-mcp`, an internal
  network that Home Assistant's stack joins as well, nothing else;
- `HOMEASSISTANT_TOKEN` belongs to a dedicated Home Assistant user without
  admin rights: Home Assistant itself is the hard limit;
- `READ_ONLY_MODE=true` to start; `HA_MCP_DISABLE_SETTINGS_UI=true` (that page
  could switch read-only mode off); `HA_MCP_DISABLE_UPDATE_CHECK=true` (it has
  no way out); a random `MCP_SECRET_PATH` anyway;
- the ferry's `upstream.url_file` holds `http://homeassistant:8086/<secret path>`.

## Limits

- One process carries every backend. A front end that cannot listen (its port
  taken) stops the ferry, so every backend; a backend that is down affects only
  its own service.
- No answer size limit of its own beyond the tool list's (at most 1000 tools):
  the container's `mem_limit` bounds what a backend can make it hold.
- Read-only marks are the backend's hints (see What crosses).
- The deploy's checks treat the stack as one: `deploy` runs `compose up -d`
  on all of it and waits for every container; a backend that will not start
  fails the deploy of all of them.
- The heartbeat is answered while the backend answers a cheap check (cached for
  one ping interval), not after a real tool call.

## Development

`python scripts/check.py --common-wheels DIR` (repository root) runs its tests
with the others.

### Device wire v1

`boring_mcp_ferry.line` owns the device wire for both peers: framing, the one
JSON-RPC serialization (`encode_message`) and the bearer token grammar. It does
not open or authenticate a WebSocket: `dial_in` (Ferry) and `device` (the
agent) do ([Dial-in devices](#dial-in-devices)).
Each text frame is one UTF-8 JSON object of at most 1 MiB, envelope included.
Lone surrogates are invalid, even as JSON escapes. Duplicate object keys are
rejected so peers cannot disagree on which value applies; checking every
object's keys adds decode time.

- `{"stream":2,"open":"backend"}`: Ferry opens the next even stream number,
  starting at 2 and never reusing a number on the line.
- `{"stream":2,"message":{...}}`: one MCP JSON-RPC message, either way.
- `{"stream":2,"end":true}`: either end retires the stream. Queued messages
  can still be read before EOF; later `message` and `end` frames for that
  number are dropped and counted (`late_frames`).

On an open stream the device may send only responses to outstanding request
IDs on that stream (exact ID, answered once) or these notifications:

- `notifications/progress`: `progressToken` (string or integer) and `progress`
  (number); `total` (number) and `message` (string) are optional.
- `notifications/message`: `level` (an MCP log level) and `data` (any JSON value).

Invalid frames (including invalid notification params), device opens and frames
for unopened streams close the line. So do device notifications over 64 KiB
and more than 1,000 late frames (`MAX_LATE_FRAMES`). This is a lifetime count
per line, not a rate limit. That's enough for v1: a line is cheap to reopen,
and the device reconnects. The receiver yields between frames.

Ferry buffers at most 64 inbound messages or 4 MiB of frame bytes per stream,
whichever limit is reached first. Overflow ends only that stream and is counted
(`overflows`); the receiver does not wait for the `end` write. A frame that
would push queued frame bytes over 16 MiB across the line closes the line.
Both byte budgets count bytes on the wire; parsed objects can take several
times more memory. Unread messages still count after their stream ends, until
read or discarded.
At 32 streams, a new open is refused as `busy` without sending a frame.

The asyncio socket owner runs `Line.run()` once with cancellable text I/O
callbacks (`receive_text` returns `None` on disconnect). It owns authentication,
any receive deadline and closing the actual socket after the line stops.
`Line.close(reason)` ends the logical line and wakes its I/O. Ferry serializes
writes and owns each write once started: canceling its caller does not interrupt
it. Canceling `Line.run()` closes the line and stops any in-flight write.
Failed writes (including failures sending a stream's `end`) and writes exceeding
the deadline (`write_timeout`, 15 seconds by default) close the line.

`Line.transport(backend)` is passed straight to an SDK `Client`; it opens one
stream for that client and ends it on exit. A failed `open` write is refused as
`unavailable`; no MCP request was sent. Sending a message over 1 MiB raises
`FrameError` and ends only that stream. After dispatch, a connection loss can
leave call effects unknown; the line never retries.
