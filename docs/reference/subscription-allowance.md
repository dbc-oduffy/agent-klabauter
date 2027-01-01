# Subscription allowance: the log, and choosing a login by it

`subscription-allowance` reads what is left of every model subscription on this box (Claude, Codex, Agy, Muse, Grok,
Mistral Vibe) and logs it. The launchers use the log to start Codex or Grok under one of several logins.

`agent-klabauter install` provides `subscription-allowance`. No scheduled job of the OS asks: the resident server's
clock runs `allowance.sample`, which asks a login only when somebody used it since its last answer and that
answer is older than 20 minutes. Asking starts no model turn and uses no allowance.

| Command | Does |
|---|---|
| `sample` | read every login now and log it |
| `status` | newest reading of each login |
| `logins` | the login list as JSON, families that are not in the file included |
| `pick FAMILY [--login NAME\|auto]` | the login a launch should take, as JSON; reads the log only, a few ms |
| `login add FAMILY NAME [--home PATH]` | list another login and prepare its home (default `~/.<cli>-NAME`) |
| `login sync FAMILY NAME` | renew the coordinator's hooks, rules and MCP servers in that home |
| `login default FAMILY NAME\|auto\|none` | the login a launch takes when none is named |
| `login remove FAMILY NAME` | take it off the list; the home and its sign-in stay |

An error exits 2 with one line on stderr.

Each run looks for the CLIs on the PATH, then in the vendors' own folders and the installed Node versions (fnm's default
first, then newest first), so a Node upgrade needs no new setup. A CLI that was read in the last 7 days and is gone is
logged as `unknown`, "its CLI is no longer found". After that, a family that is not in `logins.json` is left out.

## Several logins

    subscription-allowance login add codex work
    CODEX_HOME="$HOME/.codex-work" codex login     # once; `login add` prints this line
    codex-coordinator --login work
    codex-coordinator --login auto                 # the login with most left
    subscription-allowance login default codex auto

`grok-coordinator` takes the same option. A login is a home folder of its own, selected by `CODEX_HOME` or `GROK_HOME`, so
using one never signs another out, and sessions under different logins run side by side. Sign-in files are never copied:
their refresh tokens work once. Past sessions stay in the home they were started in, so resume one under its own login.

- Without `--login` and without a default, a launch is unchanged. `CODEX_HOME` or `GROK_HOME` set by the caller beats the
  default, and `--login` beats both.
- A login asked for by name that is unknown or signed out stops the launch. A default that cannot be used is reported and
  the CLI starts under its own login.
- `auto` compares the fullest window of each login. Readings older than 6 hours count as unknown and come after known room;
  a used-up login comes last until its reset; a signed-out one is never taken.
- Claude logins can be listed, logged and picked too, but no launcher option uses them.

## Files, under `<settings home>/subscriptions/`

Only the program writes them, each in one step, so a reader never meets half a file. Change `logins.json` through the
commands. New fields may be added within a schema number; ignore those you do not know.

**`allowance-YYYY-MM.jsonl`**: one line per login and window at every sample.

| Field | Meaning |
|---|---|
| `schema`, `at` | `1`; UTC time of the reading |
| `family`, `login` | e.g. `codex`, `main` |
| `account` | first 12 hex digits of a SHA-256 of the account id; no name or address is logged |
| `plan`, `cli_version` | as the vendor reports them, or null |
| `status` | `ok`, or `unknown` when the read failed or the window was not reported |
| `window`, `window_minutes`, `scope` | the window; `scope` names the model it is limited to, null for the whole login |
| `used_percent` | 0 to 100, **null when unknown, never 0** |
| `resets_at`, `started` | UTC reset time or null; false while the window has not begun to run |
| `free_resets` | full resets the vendor lets this login use, or null |
| `error`, `read_ms` | why it is unknown; how long the read took |

**`latest.json`**: `{"schema", "at", "logins": [...]}`, one entry per login with its `home` and `windows`. `status`, `error`
and `read_at` are the last attempt's; `windows` and `windows_read_at` the last successful one's. Check `windows_read_at`.

**`logins.json`**: `{"schema": 1, "families": {"codex": {"default": null, "logins": [{"name": "main", "home": "~/.codex"}]}}}`.

## `pick`, for other tools

    {"schema": 1, "family": "codex", "login": "work", "home": "/Users/me/.codex-work",
     "env": {"name": "CODEX_HOME", "value": "/Users/me/.codex-work"},
     "reason": "auto: 90% left", "candidates": [{"login": "main", "says": "10% left"}, ...]}

`env` null: change nothing. `env.value` null: **unset** the variable, the login is the CLI's own. Do not set it to the default
folder instead: Claude then looks for another Keychain entry on macOS.

Source: `crates/agent-klabauter-allowance` (Rust); the programs are in `coordinator_core/subscriptions/prebuilt/`, rebuilt with
`python3 -m coordinator_core.subscriptions.build`. Launcher side: `coordinator_core/subscriptions/login_choice.py`. Job:
`coordinator_core/install/allowance_scheduler.py`.
