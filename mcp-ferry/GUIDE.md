# Which Ferry setup do I need?

The examples use invented names. The laptop recipe needs a Ferry with dial-in
(`boring-mcp-ferry device` and `device-credential`, from 0.2.1). The full reference is the
[README](README.md).

Ferry lets an MCP client call tools on a server elsewhere. Start with **who should be able to call which server**. Then decide which end can open a network connection. Choosing a gateway and choosing dial-in are independent decisions.

| I want to… | Set it up this way | How to tell it works |
|---|---|---|
| Give one Pond access to one third-party server | Give the backend its own Crocodile-mode front end, register it, grant the intended Pond a role, and give Ferry a reachable HTTP upstream. A Home Assistant MCP container on a private backend network is an example. | From the granted Pond, describe the service and run one harmless read. Check that a Pond outside the grant cannot use it. |
| Use a few familiar tools directly from a hosted client | Give that backend its own issuer front end and connector. The client sees the backend's offered tool names directly. | Sign in to that connector and call the expected tool by its own name. |
| Reach several servers with one connector | Put the selected backend names in a gateway. For a hosted client use an issuer. For a Pond use Crocodile mode and a Pond grant. For a configured local client use keys within the documented exposure policy. | The client sees four gateway tools. List the services, describe one and read one tool. |
| Use the tools on a laptop or temporary dev box behind NAT | Run the device agent beside the local HTTP MCP server. It connects out to Ferry. Put the device-backed backend behind a dedicated front end or a gateway. | The agent connects. A harmless tool returns something specific to that machine. Stop the agent and observe the disconnection. |
| Share an office backend and keep one device personal | Give each audience its own gateway and access configuration. For example Anna's gateway selects the office backend and Anna's notes. Ben's selects the office backend and Ben's notes. Use separate issuer hostnames, approval secrets, subjects and state for those two gateways. The same backend can also have a separately granted Pond front end. | Through each person's connector, check the service names, the results and refusal of the other person's backend name. Check the Pond independently. |
| Let two administrators operate independent personal Ferries on one host | Use separately administered instances with isolated state, credentials, listeners and backend access. The stock installer and Compose template set up one stack per host; a second one is set up by hand. | Check independence of the front ends, files **and** backend transports. Two Unix users alone do not isolate unauthenticated services on a shared loopback interface. |

A dedicated front end is convenient for a small set of tools. A gateway starts the client with `service_list`, `service_describe`, `service_read` and `service_call`. A URL upstream can sit behind either. So can a device upstream. A gateway and a device can exist without any Pond.

### One complete trip from a browser client to a laptop

Suppose Anna runs a notes MCP server on her laptop. It already provides a harmless tool named `list_notes` over streamable HTTP on loopback. She wants to read those notes from a hosted client while travelling. She administers the laptop and trusts the operator of the public Ferry.

**Make two routes on the public host.** The client's connector URL is `https://tools.example.org/mcp` (no trailing slash). The *device agent* connects to `wss://tools.example.org/line`. The laptop opens that connection, and Ferry sends requests back down it. The hosted client never needs the laptop's address.

For a single gateway, the default first-install layout assigns gateway port 18520 and device port 18521. Confirm the actual ports in the generated Compose listeners. For this example the Caddy site block is:

```caddyfile
tools.example.org {
    handle /line {
        reverse_proxy 127.0.0.1:18521
    }
    handle {
        reverse_proxy 127.0.0.1:18520
    }
}
```

The fallback also carries OAuth discovery, approval and token requests. Configure a request-header timeout at the **first public proxy**, terminate TLS there, keep the device listener private, preserve the WebSocket upgrade and Authorization header, exclude that header from logs, and apply the documented connection limits at the edge. The site block above only illustrates the routing. A company network must permit a direct WebSocket TLS connection to the chosen host. This agent disables automatic forward-proxy use.

**Configure Ferry.** In the protected installer input directory create `services/`, `devices/` and `credentials/`. Save the following as `config.json`:

```json
{
  "dial_in": {
    "devices": {
      "anna": {
        "credential_file": "devices/anna.sha256"
      }
    }
  },
  "backends": {
    "notes": {
      "upstream": {
        "device": "anna",
        "timeout_seconds": 30
      }
    }
  },
  "gateways": {
    "tools": {
      "service": "services/tools.json",
      "backends": [
        "notes"
      ]
    }
  }
}
```

Save `services/tools.json` as:

```json
{
  "url": "https://tools.example.org/mcp",
  "mode": "issuer",
  "issuer": {
    "database": "/data/state/oauth/tools.db",
    "approval_secret_file": "../../credentials/tools-approval",
    "subject": "anna",
    "role": "reader"
  }
}
```

Provision a private random approval secret in `credentials/tools-approval` as described in the Ferry installation reference. Using the Ferry CLI, run `boring-mcp-ferry device-credential --out devices/anna.sha256` from the installer input directory. Transfer its one-time output privately to Anna. The digest stays with Ferry. The approval secret is for the human signing a client in. The device token is for the laptop. They serve different purposes.

For a new Linux installation use the release archive's `deploy --check --install --config-dir /root/mcp-ferry-config` and then `deploy --install --config-dir /root/mcp-ferry-config` as the installer administrator, substituting your protected directory. On an existing install the operator owns Compose. Follow the README's existing-install procedure to add the device listener before switching. A device backend does not need a backend container on the Ferry host.

**Configure the laptop.** Install the agent using the README's platform instructions ([Tender](../mcp-tender/README.md)). The same guide covers autostart for Linux, Windows and macOS. Save this as `device.json`:

```json
{
  "ferry_url": "wss://tools.example.org/line",
  "token_file": "token",
  "backends": {
    "notes": {
      "url": "http://127.0.0.1:18590/mcp"
    }
  }
}
```

Put the one-time device token on one line in the adjacent `token` file. Use a private regular file, owner-only on Linux. On Windows use a private, unsynced profile directory and verify the file's effective read permissions. The agent checks profile location on Windows. It does not inspect the ACL. Start the local notes server, then run `boring-mcp-tender run --config device.json`. Ferry knows the device as `anna` by its token; the laptop's files never name it. The name `notes` identifies the backend and must agree on both machines.

**Make the first call.** Add the HTTPS connector URL to the hosted client and sign in. Ask it to list services, describe `notes`, then call `service_read` for `list_notes` with `{}`. Use a known harmless note to confirm which machine answered. The backend offers every tool its notes server advertises, including `list_notes`. The gateway advertises four tools even for a reader. The caller's role governs which backend tools the caller can run.

**When the result surprises you:**

| What you see | What to check |
|---|---|
| Agent connected, service listed as available, first tool fails | For a device, “available” means the line is connected. Confirm that the local MCP server is running, the agent's backend name matches, and the server accepts streamable HTTP on the configured loopback URL. A description can be cached for up to a minute. |
| Laptop is offline | The hosted gateway can still answer and show the device service unavailable. A clean disconnect is visible promptly. A silent network loss takes up to about 40 seconds to notice (a ping every 20 seconds, 20 seconds for its answer). |
| The device line repeatedly gets replaced | Check if someone started two agents with the same device token. Stop the old agent before moving the device identity. Give different devices different credentials. |
| A write failed after dispatch | Check the target system for its outcome before deciding whether to repeat it. A timeout or lost reply can leave a completed write on the laptop. Ferry does not replay the call. |
| A client should lose access | Remove that approved OAuth client using the issuer reference, or change its Pond grant, as appropriate. Changing an issuer's approval secret alone leaves existing approvals in place. |
| A laptop is lost or retired | Remove or rotate that device's digest with a consistent backend configuration and restart Ferry. Restart the intended device agent with the replacement token when rotating. This is separate from revoking a person's connector. |

**Which backends qualify?** URL upstreams support streamable HTTP and optional static headers on the Ferry host. Tender accepts **loopback HTTP(S) URLs** and **stdio commands**. For a loopback service that requires a bearer or another static header, configure the private `headers_file` on that backend in the device’s Tender configuration. For stdio, configure the executable and its arguments. See the [Tender guide](../mcp-tender/README.md#configure).

**Which machine is trusted?** The device token identifies a line. It says nothing about which human signed in to a gateway. Everyone approved at the same issuer front end shares its configured subject, role and backend selection. Role checks use the backend's own read-only hints. Configure backend allowlists to keep the offered surface narrow. The laptop itself trusts the configured Ferry operator with every tool of every listed local backend. Put the real permission boundary in the backend and its operating-system account when it matters.

The configuration files above pass Ferry's own checks. The notes setup is a worked example.
