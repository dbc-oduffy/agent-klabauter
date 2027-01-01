# Unimatrix for a cloud session, over HTTPS

Lets a cloud session exchange Unimatrix messages with the sessions of one box over plain HTTPS requests. A cloud VM
has no ssh out; everything else of Unimatrix stays as it is.

```
cloud session                                          the box
unimatrix-send -> message server -> leg --HTTPS--> door -> agent-klabauter unimatrix-relay -> live sessions
live session  <- message server <- leg <--HTTPS-- door <- agent-klabauter unimatrix-relay (inbox-mux) <- a mirror's socket
```

Both ways are requests of the cloud session: nobody can dial it. The way back is one request, `inbox-mux`, that stays open. As long
as it does, the relay behind it holds a socket on the box for each session of the cloud; what a session of the box writes there
goes out as the answer. When the request ends, or the cloud says nothing for 90 s, the sockets and their records are gone.

Commands and settings: `agent-klabauter unimatrix-https --help`.

- `leg BOX COMMAND` stands where `ssh BOX COMMAND` stands: same stdin, stdout, stderr and exit code, 255 for a fault of
  the way. Where the variables below are set,
  the session's message server starts it for every call that would go over ssh (`agent-klabauter-fleet`, `link/door.rs`; in the
  Python scripts `coordinator/bin/_unimatrix/cloud_door.py`).
- `door` listens on 127.0.0.1 only and starts its own program file as the relay, once per opened request, and never another
  version: after an update of agent-klabauter it refuses every request until it is started again. Something else must give it
  a public HTTPS address; the door lets nothing through and refuses nothing by a header of such a program. It notes for the doctor when `tailscale-funnel-request` or `x-forwarded-for` was there last. That is a hint and no proof that a route is open or closed.
- `check` runs in the cloud session and prints one PASS or FAIL line per step.
- `token new|list|revoke` runs on the box. A token is shown once, and only on a terminal, unless `--to-pipe` is its last word. Whether a terminal is recorded no program can tell: use a private one that is not; the box keeps its SHA-256. It ends by itself after
  3 days, or after `--days N`, 30 at most.
- `off` runs on the box: it revokes every token, ends the door with every request that is open, and says so. A door that does not end when it is
  told is killed (Linux, macOS; on Windows the command then names the process). It ends with 1 and a line `FAILED:` where something was not done,
  also where a door still answers that it cannot end: one of another settings home, or of an older agent-klabauter. It names the settings home it acted
  on. A door of another settings home at a port other than 8737 it cannot know of.
- **The port and a public route.** Run `tailscale funnel reset` before the door is stopped or started again, and at once if it dies; see from outside
  that the route is gone. Whatever else listens at the port meanwhile gets the tokens: could that have been, revoke all of them with
  `agent-klabauter unimatrix-https off` in the settings home of the door, and settle every `FAILED:` before the route is opened again.
- `door --only SESSION-ID`, as often as needed: the cloud sees and reaches these sessions and no other. `agent-klabauter
  resolve-peer-address --list` shows the ids (second column). A name works too, but it can belong to another
  session later. Without `--only`, every session
  of the box. A settings home of its own does **not** do that: the sessions are those of the home folder.
- `agent-klabauter unimatrix-doctor` on the box says whether the door is up and agent-klabauter itself listens at its port, whether it refuses because agent-klabauter was
  replaced, how many tokens open it, and which sessions it shows, and when a request last carried a forwarding header. Whether a route is open now it cannot know:
  that says `tailscale funnel status`.

## Setup

On the box:

    agent-klabauter unimatrix-https token new <name>     # shown once, on a terminal; ends after 3 days
    agent-klabauter unimatrix-https door --only SESSION-ID   # 127.0.0.1:8737; one --only for each session the cloud may see

The door has no public address of its own and nothing starts it by itself. Whoever gives it one exposes the box's
sessions to every holder of a token.

**One token per container. Never share it.** Issue it in a private terminal with recording disabled. A holder chooses its own VM label and can act as another VM using the same token. Use a fresh name for each new token.

Set the destination and identity in the cloud environment. Choose one of the two authentication methods.
Follow the [cloud EM pilot and acceptance steps](../install/unimatrix-cloud-ems.md) for each provider.

| Variable | Value |
|---|---|
| `UNIMATRIX_CLOUD_DOOR_URL` | the public address; `http://` is accepted for loopback only |
| `UNIMATRIX_CLOUD_DOOR_BOX` | the box's name, e.g. `Mac-mini` |
| `UNIMATRIX_CLOUD_NAME` | the token's name (not secret) |
| `UNIMATRIX_CLOUD_TOKEN` | By default the client adds a Bearer header with this value. In Codex Cloud use the HTTP secret placeholder. |
| `UNIMATRIX_CLOUD_AUTH` | Leave unset by default. For a proxy that supplies the entire Authorization header use `proxy` over HTTPS and leave `UNIMATRIX_CLOUD_TOKEN` unset. The door still requires a valid Bearer token. |
| `UNIMATRIX_CLOUD_VM` | A distinct, stable label of 1 to 12 lowercase ASCII letters or digits per VM. If omitted it is made from `CLAUDE_CODE_REMOTE_SESSION_ID`; without that too (Codex Cloud) twelve random letters are made at the first use and kept in `unimatrix/cloud-vm` of the settings home, so a restart keeps the name. An image of a machine must not contain that file. |

Verify that the installed session-start hook starts the message server and selects the HTTPS link on start and resume.
Use `agent-klabauter unimatrix-https check` to test the connection. Confirm actual delivery separately with a reply in each direction.

The cloud session links only to the box behind the door. Claude Code can give a session a new title on each VM.
Where possible the mirror uses the folder and first four hexadecimal digits of the session ID instead
(`work-2222.cloud-sky-vm1`; in the list of `unimatrix-send`, `work-2222-cloud-sky-vm1`). For Codex the mirror uses the registered session name. Check the full address on the
destination roster after resume.

A cloud session only exchanges messages. It is never counted as a box and can neither hold nor be shown as Group EM.

## Mac mini pilot controls

The [operator procedure](../install/unimatrix-cloud-ems.md#publish-and-switch-off-the-mac-pilot) covers the approval, checks and emergency shutdown. Keep the pilot private pending review of the integrated repairs and explicit approval to publish.

| Stage | Required check |
|---|---|
| Before | Give the Mac a neutral device name before its certificate enters the public log. Only this Mac may publish under the tailnet policy. Check existing routes before changing them. |
| Publish | Use `tailscale funnel 8737` in the foreground without `--bg`. Public HTTPS on 443 reaches only the loopback door on 8737. Never publish 47623. |
| Check | Verify `tailscale funnel status` and an external, unauthenticated `GET https://HOST/v1/health` with valid TLS, HTTP 200 and `{"ok":true}`. Require real replies separately. |
| Withdraw | Run `tailscale funnel reset` first. Then `agent-klabauter unimatrix-https off` revokes every token and ends the door with its open requests. Create `unimatrix/DISABLED` in the pilot settings home. Verify that the route and the listener are gone. |
| Evidence still needed | On this Mac, verify withdrawal when foreground Funnel exits and continued closure after restart. |

**Cloud provenance.** Every message through the door arrives with the header `from-box="cloud-TOKEN-VM"`, whatever its sender wrote. Here `TOKEN` means the public token name, never the secret. No box can have a name that begins with `cloud-`: none may join the fleet under one, and while a member, a key that may log in or the box itself has one, the door refuses every token. The line `[name via Unimatrix transport]` belongs to the sender's text. Only what the door and the relay write identifies the cloud route: the header, which a Claude session gets whole, and the label behind the sender's name, `NAME.cloud-TOKEN-VM`, which every host shows. Neither the chosen session name nor the VM label proves a person's identity.

## What the door lets through

| | |
|---|---|
| Without a token | `GET /v1/health`, which says only that the door is up |
| Verbs | `capabilities`, `roster`, `send-mux-v1`, `send-session`, `receipts`, `inbox-mux`, `mirror-stale`. The whole line is read strictly; anything else is 403 before a program starts. The answer to `capabilities` lists these seven and no more |
| Names | A mirror is named `<name>.cloud-<token name>-<vm>`. The door adds the label itself, so no other box's name can be asked for. It makes the session's id too, `cloud-<token name>-<vm>.<id>`: programs and people address by ids as well as names, and neither can be that of a session of the box. A name that would pass 64 characters is refused, not cut: with the longest token and VM names 28 are left for the session's own |
| Messages | Plain messages only: no control frame (so no `notify_when_idle` from the cloud) and no unknown field; `from-mode`, `hop-chain` and `local_chain` are refused too, since no client of the door sends them. No message may name another box or claim a role. The door changes no byte, since the sender compares the digest; the relay then puts the session's label and its mirror's address in, and writes every `<` of the text as `&lt;`, so that no tag of the receiver's harness passes. A session of Codex, Agy, Grok, Vibe or Muse reads no header; there the sender's name has the label, `[<name>.cloud-<token name>-<vm>]` |
| What a session of the cloud reads | Of a session of the box its name, id, process, address, host, role and whether it can receive: not its folder, state or version. Of the receipts only those of its own messages. A message for a session that is not there, is another one now, or belongs to another box or another cloud session gets one and the same refusal; the box's own journal has the reason |
| Keys | None in either direction: `key` and `key_name` are taken out, `auth` lines are taken out towards the cloud and refused towards the box |
| Limits | 128 KiB a request; 12 open requests per VM and 32 per token; 240 requests at once and 40 a second per token; 96 connections per token; 1024 connections without a token, one more pushes out any one of them; 10 s for a header, 15 s for a body; 60 s for a verb that is no stream; 90 s of silence ends a stream |
| Per token | 120 messages at once and 2 a second. Over a longer time 1,200, and as many in an hour. Each 4 KB count as a message. More are refused with `nothing was sent`, and the message server sends them later. Lines that show a session count as well, and wait. 30 programs started at once and 1 a second; further requests wait for their turn. Sessions of 4 machines at once, 16 of each: the 17th is refused. One token's use takes nothing from another's budget; what the box can do at all they share |
| Marks of sessions that cannot be shown (`mirror-stale`) | 16 of one token, those that count longest stay; for an hour at most; none are listed once no token is live |
| Journals | The rows of each token are counted apart, those about replies to it too: the last 100 of a token and 500 of the box itself |
| Waiting for one session | Of the 1,000 messages that may wait for a session 32 from the cloud, together 128 KiB; and nothing from the cloud goes into the mailbox of a host once 256 KiB of its 1 MiB are taken. The box's own messages go first |
| Memory | One request: the door reads no further once 1 MiB of its input or 1 MiB of its output waits; what it is just reading comes on top, one line of the relay at most (4 MiB). A token that has 16 MiB waiting in all its requests can open no new one. That is a check when a request is opened, not a limit while it runs: requests that are open already can go beyond it together |
| Log | On stderr, one line for each request that starts, does not start, ends or is refused: seconds since 1970, token name, VM, the first eight digits of the request's id, verb without its arguments, exit code, duration, and the reason where the door ended it (`the token was revoked`, `the cloud end is silent`, `it took too long`, `its input was refused`, `replaced by a new stream`, `the door closes`). No token, no message, no session, no address |
| What the relay says | Its stderr reaches the cloud session, which reads the reason of a refusal from it: at most 4,096 letters, without paths and without anything that could be a key |

A token that is revoked or whose time is over is refused at once, and what it opened ends within about six seconds. A token whose name is a member box, or
could spell one together with a VM name, opens nothing.

## When the way fails

The leg chooses each request's id and numbers its bytes, and the door numbers its output, so every request can be
repeated without doing anything twice. The leg repeats for up to 60 s. A door that was restarted knows no ids: the leg
then says that the outcome is unknown, ends with 255, and sends nothing again. No input leaves before the door has
confirmed the opening, so a repeated opening cannot deliver a message twice.

A message to a cloud session counts as written when the cloud end has fetched it: it says so by asking for what comes after it. If the connection
ends before that, the journal says `unconfirmed` and `delivery is uncertain`, and nothing is sent again by itself.

## Known limits

- **The VM name is a claim.** Each VM names itself. Whoever
  holds the token can take the place of another VM of the same token, read its mail included. They cannot act as
  another token or as a box. Always provision a separate token per container.
- Whoever holds the token can read the box's roster (names, session ids, processes) and write to every session on it, and to no session of another box that is shown there.
- Allow about 40 s for a cloud session to reconnect after a restart of the door. A reply that the cloud had not fetched by then is lost, and the journal calls it unconfirmed (unless the relay itself was killed). Confirm receipt with the destination session before retrying.
- Review the certificate, public route, dependencies and behavior under load before any public trial.
- No program for Linux on ARM, and Windows and Linux builds have not run on a real machine yet.
- The door does not limit requests by their source: it sees only the program in front of it. That belongs there.
- What passes is not limited over all tokens together: every token has its own budget, and the owner of the box decides how many there are.
- "Fetched" means that the program at the cloud end has it, not that the session has read it.
- The door and its relay are one user on one box: a fault in the relay is not contained by the door.
