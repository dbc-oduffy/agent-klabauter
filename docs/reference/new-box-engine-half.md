# Boxes the Group EM knows

A box that the Group EM grants to, counts capacity on and places runs on has a row in its registry. That is a list of its own, beside the
links for messages, which [`cross-box-sessions.md`](../wiki/cross-box-sessions.md) sets up.

| Command | Does |
|---|---|
| `agent-klabauter groupem.box_register` | writes the row `<settings home>/state/group-em/boxes/<box id>.json` and pins the keys on both sides; a pinned key is never replaced by another |
| `agent-klabauter groupem.box_roster` | the boxes, and what runs there |
| `agent-klabauter groupem.capacity_place` | finds a box with room for a job |
| `agent-klabauter groupem.box_retire` | moves the row to `retired-boxes/`; the links for messages stay |

A box id has letters, digits, `-` and `_`. A session on another box is `<box id>:<session id>`; a bare session id means this
box. **Never go by the process id:** it means nothing on another box.

## How a box is reached

The field `transport` of its row:

- none, or `fs`: its settings home is a folder on this machine, for example a share. One that is not there is never made here; the
  answer is then `box_root_unreachable`.
- `{"kind": "ssh", "host": …, "invoke": …}`: `invoke` is the full path of `coordinator-invoke` there, since a shell over ssh may
  load no PATH. `tunnel_host` is tried when `host` does not answer. `remote_shell` is `posix`, or `cmd` for Windows.

Addresses, users and key names stand in settings and in these rows only, never in code, pages or committed state.

A box that does not answer has not lost its sessions: they are held, not reported as gone, until that box itself says that they
ended.

## Rules for ssh

- **Always name the key:** `-i <key> -o IdentitiesOnly=yes`. A bare `ssh <box>` may ask the person's key agent, and a prompt opens on
  their screen. A call that would need that key is a question to the Group EM, not something to repeat.
- **A connection that ends does not end the program over there.** Whatever reads stdin has to stop at its end; after a timeout look
  for the program that was left and end it.
- Text and signatures go through stdin, not through the arguments, which every process of a box can read.

**Not proven:** two real boxes with this program, macOS and Windows.
