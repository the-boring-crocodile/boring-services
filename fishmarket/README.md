# Boring Fishmarket

Fishmarket transfers one file between an agent and a person's browser. By
default, the sender gives the recipient a URL and a separate transfer token.
An operator can enable single-link delivery with `--unsafe-url-auth`. That
link carries the token in its fragment. Anyone holding it can act first.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../docs/fishmarket-dark.svg">
  <img alt="The agent receives transfer receipts over MCP. The helper and the browser exchange file bytes with Fishmarket over HTTPS. One browser can claim an outbound file and retry until its deadline. For inbound files the helper verifies a saved copy before acknowledging collection." src="../docs/fishmarket.svg">
</picture>

## Why

The agent's workspace and the person's browser may be on different machines.
A chat attachment does not necessarily reach the machine where the file is
needed, and sending megabytes through tool results is wasteful. Files still
have to move: a release bundle to a Windows machine
that cannot reach the Pond's host, a log or an export from a person's laptop
into a Pond, a zip of results back. Fishmarket is the market stall between
them. And as at any good fish stall, there is a strict no-returns policy on fish.

## How it works

The MCP tools carry only receipts; the bytes use separate HTTP endpoints
(HTTPS at the public URL), streamed by a
small helper (`boring-fishmarket-transfer`) that reads and writes its own
local files and never asks the server to read a path or fetch a URL.

- **Agent to person.** Anna deposits revision C of a plan. Fishmarket checks
  the uploaded bytes against the helper's size and SHA-256. Anna sends that
  revision's URL and token to the customer, who opens the page, pastes the
  token and clicks Download. The first
  browser to claim the file can retry or resume until the deadline on the
  page. Only the customer can confirm that they saved the plan.
- **Person to agent.** The agent creates an upload slot with a size limit.
  The person chooses a file and uploads it. The collecting helper verifies
  size and SHA-256, saves the file without overwriting an existing file,
  then acknowledges collection so Fishmarket can remove its copy.
  An agent inside a Pond can read with a `collection_receipt` token for ten
  minutes from issue or until transfer expiry, whichever comes first.
  A new receipt replaces that token and acknowledgement ends it.
- Every transfer expires (24 hours by default), and its owner can revoke it at
  any time. One process with one private state folder; SQLite keeps the
  bookkeeping.

## Details

Runs independently on Linux/Windows; no Pond required. Service-kit supplies
OAuth/access-key verification and reader/writer permissions. No file bytes in MCP.

## Use

Choose [agent-to-person or person-to-agent](#how-it-works), then use the helper
below. [MCP tools](#mcp-tools) lists permissions; [Lifecycle and limits](#lifecycle-and-limits)
explains expiry and recovery. Fishmarket is a handover, not an archive: keep the
source file until the recipient has confirmed it arrived.

See [Linux installation](https://github.com/the-boring-crocodile/boring-services/blob/fishmarket-v0.2.1/README.md#installing-on-linux)
for `--edge-network` and `--unsafe-url-auth`. For a native installation use
[CONFIGURATION](../docs/CONFIGURATION.md), then run
`boring-fishmarket --config config.json --state-dir state`. Its public
URL is the browser base plus `/mcp`; HTTPS, or HTTP on loopback for tests.

The helper streams from/to its own local filesystem, never asks the server to
read local paths or fetch arbitrary URLs. Put the service bearer/access key in
a private token file, then (with the Pond family's
[example site](https://github.com/the-boring-crocodile/boring-pond/blob/main/docs/example-site.md)):

```text
boring-fishmarket-transfer --url https://crocodile-url.example.test/fishmarket/mcp --token-file token.txt deposit file.zip
boring-fishmarket-transfer --url https://crocodile-url.example.test/fishmarket/mcp --token-file token.txt upload-link --max-bytes 104857600
boring-fishmarket-transfer --url https://crocodile-url.example.test/fishmarket/mcp --token-file token.txt ready
boring-fishmarket-transfer --url https://crocodile-url.example.test/fishmarket/mcp --token-file token.txt collect TRANSFER_ID received.zip
boring-fishmarket-transfer --url https://crocodile-url.example.test/fishmarket/mcp --token-file token.txt ack TRANSFER_ID received.zip
```

The helper prints the allocated transfer ID to stderr before uploading. The final
JSON receipt goes to stdout. If the receipt is lost, use `list` to check the ID.
For a ready deposit, run `open-download TRANSFER_ID` with the same connection
options. This issues a new link for the existing file and invalidates the previous
download token. A transfer already claimed by a browser keeps its existing claim.

Without the helper, as an agent inside a Pond: call `collection_receipt`, then
fetch `download_url` with its token into a new destination, compare the local
size and SHA-256 with the receipt, and only then acknowledge through MCP.
For example, in a new empty working directory:

```text
curl -fL -H "X-Fishmarket-Token: TOKEN" -o received.zip DOWNLOAD_URL
wc -c < received.zip
sha256sum received.zip
```

Give the receipt's clean `url` plus the separate `token` to the intended person.
With `--unsafe-url-auth` (opt-in, as Canvas) receipts also carry `open_url`, the
link with the token in its fragment; anyone holding it before claim can win. Do not put either
capability in notes or logs. ZIP folders yourself; nothing is unpacked here.

Upload and download links open separate pages showing only the relevant action.
The page direction is carried by /upload/ID or /download/ID; rendering never
looks up private transfer state, even for unknown IDs.

Clicking Download establishes an HttpOnly cookie and then claims the transfer.
GET/HEAD previews leave the transfer ready. The browser uses Web Locks to
coordinate cookie setup across tabs. The claiming browser can retry the whole
file or a byte range until the deadline shown on the page. A different browser
cannot take over that claim. Once the deadline passes, reads stop and cleanup
removes the payload after active readers release it.

Upload completes only after the entire declared body arrives. Its capability
is then consumed. A ready inbound file stays until its creator or an explicitly
granted collector saves, verifies and acknowledges it. Collection uses a local
temporary file (fsynced), SHA256/size verification and atomic hard-link
publication without overwrite; on Linux the destination directory is then
fsynced, so the new name survives a crash, before the ack lets the service
delete its copy. If that flush fails nothing is acknowledged and the remote
copy stays (`AcknowledgementWithheld`); `ack` flushes the same way. The
service likewise fsyncs its payload directory after renaming an upload into
place and before marking it ready. A lost ack leaves the local file published:
run `ack TRANSFER_ID FILE` with the verified local file. Filesystems without hard-link support
refuse publication and retain the remote file. On Windows the helper acknowledges collection after creating the NTFS hard link
and reports `directory_flushed: false`. A successful collection leaves the new
file with the private destination folder’s inherited permissions. The directory
entry can still be lost if the machine loses power before NTFS persists it.

## MCP tools

| Tool | Permission and purpose |
|---|---|
| create_transfer | Writer; upload slot or exact-size/digest outbound deposit |
| open_download | Owner writer; issue/rotate a ready outbound link |
| transfer_status | Reader; owned or explicitly granted transfer |
| list_transfers | Reader; up to 100 owned receipts, recovering lost responses |
| list_ready | Reader; up to 100 inbound files the caller may collect |
| collection_receipt | Reader; authorized byte endpoint and verification receipt |
| acknowledge | Authorized reader; verified inbound collection, idempotent retry |
| grant_collector | Owner writer; one exact verified author, grant/revoke |
| revoke_transfer | Owner writer; invalidate and remove transfer |

Removing a collector grant invalidates the current collection token for that
transfer. Remaining authorized collectors can request a fresh receipt. An
active read stops at its next authorization check. Bytes already delivered
remain with the recipient.

`acknowledge` needs reader access only, and only the transfer's creator or a
granted collector may call it: collecting ends with the acknowledgement, so a
collector with reader access can finish its own collection; the tool is still
marked as a write because it deletes the service's copy.

Verified author is normally JSON `[issuer,subject]`, never an ownership argument.
A grant does not enroll someone into service access. Lists are bounded to 100.
Owner recovery lists show active work first, then terminal history, oldest first
within each group. Ready lists are oldest first. No pagination in this milestone. Revoke abandoned pending
slots after lost creation receipts; their original upload tokens are not recovered
from hashes. Ready download links can be rotated. Discovery carries no private
readiness: existing Pond heartbeat is unauthenticated availability only, and
does not wake a model. Poll authenticated `list_ready` when appropriate.

## Lifecycle and limits

Upload length bounds use the shared limit cause. If streaming has begun, the
outcome is failed/limit and no file is published; inspect the transfer before retrying.

Defaults: 24h from creation, 2 GiB per file, 10 GiB total live/reserved bytes.
Upload slots reserve their maximum before receiving bytes; completed files use
actual size. Empty files work. Claims replace the original deadline with their
retry deadline. The default window is ten minutes or one second per MiB,
whichever is longer. Uploads use the same size-based window, bounded by the
original transfer expiry. Status/polling/retries never extend expiry.

One ASGI process, private SQLite metadata and opaque-ID payloads. Process lock
rejects a second writer. Startup removes interrupted/unpublished partials and
resets interrupted upload slots for retry; it fails visibly for missing published
files. In-process sweep every five seconds, plus operation/startup checks. Failed
deletion retains quota and logs the transfer ID and error category. The service
retries cleanup. Once the files are gone, it can release the reservation.
Terminal receipts are eligible for pruning 24 hours after original expiry.
Exclude this temporary runtime state from backups.

Fishmarket can hold **4,096 transfer records**, including retained terminal
receipts. If creation reports `transfer metadata capacity reached`, check
receipt retention and pending cleanup even when disk space is free.
`temporary storage quota reached` refers to the separate byte limit.

Transfer tokens are hashed at rest. For single-link delivery, the page reads
the token from the fragment and clears the fragment before the user acts.
Cookies are HttpOnly, SameSite=Strict, scoped to the service prefix and Secure
on HTTPS.
The fragment parameter is named `this-is-unsafe-dont-do-this-auth`, matching
Canvas's explicit warning. Existing `#token=` links remain readable by the
browser page during this change, but new links use the warning name.
Origin checks protect mutations; no CORS. Downloads are attachments; filename is
display-only. No access logs, tool argument logs, uploaded HTML previews or extraction.
Payload contents, display metadata and hashes remain private runtime state.

