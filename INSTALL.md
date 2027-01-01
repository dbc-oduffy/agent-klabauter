# Install

Agent-klabauter is the control-plane engine for repositories whose engineering work is done by AI agents: one program,
`agent-klabauter`. It needs no interpreter and no package manager, and its installer is part of it.

**It is not a plugin, and not usable alone.** Its counterpart is
[agent-coordinator](https://github.com/dbc-oduffy/agent-coordinator), which has the doctrine and the skills. Most of the
plugin's operations fail without this engine, and this engine has nothing to control without the plugin.

## What you need

| | Needed for |
|---|---|
| Linux x64 (glibc 2.28 or newer), macOS 15 or newer on Apple silicon, or Windows x64 | the program. There is none for Intel Macs, ARM Linux or Alpine |
| A clone of agent-coordinator | doctrine, skills and hook wiring. Without it `install` leaves those parts out, says so and ends with status 1 |
| git | both clones; your own hooks and signing. On a new Mac: `xcode-select --install` |
| One or more agent hosts: Claude Code, Codex, Agy, Vibe, Muse, Grok | the sessions. `install` sets up each one that it finds, and installs none |

On Windows, Smart App Control refuses programs that are not signed; `install` warns where it is on.

## Release channels

- **`main`** — the release channel. A plain clone lands on it; install from it.
- **`candidate`** — public, and our nightly. Anyone may follow it; most users should stay on `main`.

## Before you install: what it changes and deletes

**It deletes none of your files by age unless you ask for it.** Automatic tidying is off until the setting `native.tidy` is `yes`, and
even then it works only on a machine set up to develop the engine or the plugin, and in a repository only if the settings name it. What the engine
removes without that is its own: copies of the program that nobody runs, temporary files, tokens and locks of runs that are over, and
compiled output in build folders that it manages, once they are above their size limit.

**It writes private text into your repositories:** what you type goes into `.coordinator-local/` of the repository, and in a
repository that our settings name as `repos.<name>`, Claude's memory files beyond the fifth move from `~/.claude` into its `state/lessons/`.
git does not ignore either. Before you commit with
`git add -A` or push, look for both, or put `.coordinator-local/` and `state/lessons/` into `.gitignore`.

`install --check` lists every change that `install` makes, and makes none. That is several hundred lines, most of them commands in
one folder. These reach beyond this program:

| What | Change |
|---|---|
| git, for all your repositories (`~/.gitconfig`) | `core.autocrlf` false where it was true or not set; `core.checkStat` minimal, whatever it was; `init.defaultBranch` main, if you have none. On Windows also `core.longpaths`, and `git help` no longer opens a browser |
| Your shell files | our folder on the PATH. In bash and zsh no single file above 8 GB; in bash a pattern that matches nothing is an error (`failglob`) |
| Claude Code, for every session | rules in `~/.claude/CLAUDE.md` and `~/.claude/rules`, if you have none; a `rules/context7.md` is taken out; our status line, with yours inside it; agent teams and Claude in Chrome off; messages from your other sessions accepted |
| Codex, Agy, Grok, Vibe, Muse, each where it is | our hooks and rules; in Agy and Grok our status line; in Agy leave to run some of our commands without asking. Codex, Agy and Vibe also get the address of a search server that is not released yet and that they cannot reach |
| Muse, also when you start plain `muse` | high reasoning effort, workflows and helpers by themselves; and where our hooks for it are written, **it asks nothing any more**, unless you have set a permission profile |

`install` changes none of your repositories, unless you name one in our settings as `repos.<name>`: that one gets settings for git's
upkeep, and the claude.ai connectors are off in it. `uninstall` takes these changes back.

## Install

1. **Clone both repositories** side by side, into a folder that stays: agent-coordinator is used from there.

   ```
   git clone https://github.com/dbc-oduffy/agent-klabauter
   git clone https://github.com/dbc-oduffy/agent-coordinator
   ```
2. **Find the program** of your system, seen from that folder:

   | System | `<program>` |
   |---|---|
   | Linux | `agent-klabauter/coordinator_core/native/linux-x64/engine` |
   | macOS | `agent-klabauter/coordinator_core/native/macos-arm64/engine` |
   | Windows | `agent-klabauter\coordinator_core\native\windows-x64\engine.exe` |
3. **Look first:** `<program> install --check --content agent-coordinator`. Status 1 means that there is something to do.
4. **Your Claude Code sessions stay.** `install` deletes none and leaves `cleanupPeriodDays` as you have it; without one, Claude
   Code itself deletes them after 30 days. An earlier installer of ours set it to 2 days; `install` tells you if it is still so. The plugin's `/cruft-sweep` deletes sessions when you run it: those of 48 hours, or
   above 250 MB.
5. **Install:** `<program> install --content agent-coordinator`. It puts the program into `<settings home>/bin` as
   `agent-klabauter` and sets up every host on the machine. The settings home is `.agent-coordinator-settings` in your home folder.

   **At a terminal it asks one question,** whether sessions may start with the permission checks of the agent programs off, and
   waits a minute and a half. The Enter key alone says no. `--handbrake no` or `--handbrake yes` answers it beforehand.
6. **Open a new terminal and check:** `agent-klabauter install --check`, then `agent-klabauter doctor`. Both end with status 0.

`install` writes the hooks of Codex, Agy, Grok, Vibe and Muse for every one that is on the machine.
**After you add one of them, run `install` again before you use `vibe-coordinator` or `muse-coordinator`:** both start their host
so that it asks nothing, and without hooks nothing stands between it and your machine.

**A shell other than bash or zsh:** put `<settings home>/bin` on its PATH yourself. On Windows open a new window.

**A host that comes later:** `install` sets up what is there when it runs. After you have installed Claude Code or another host,
run `agent-klabauter install` once more. Moved the clone of agent-coordinator? Then with `--content <its new folder>`.

**An agent** does the same, with `--handbrake` only if the person has said which; without a terminal nothing is asked, and a line
that begins with `sessions:` says that the answer is missing. `--json` gives the result as data. If something asks for your name
or how you like to work, that is agent-coordinator's own install, not this one.

**Reading its lines:** `add`, `change`, `remove`; `theirs` is something of yours that stays; `in-the-way` is something of
somebody else's where ours should be; `broken` comes with its reason; `left as it is, because …` was left out. The last line counts
them. Status 0: all is as it should be. 1: something is in the way, broken or left out. 2: the command was not understood, or
`--content` is not the plugin. A second run changes nothing, and a run that was cut short is mended by running it again.

## Start a session

Sign in to your host first, as its maker says. Then, in the folder of a git repository of yours: `claude-coordinator`,
`codex-coordinator`, `agy-coordinator`, `vibe-coordinator`, `muse-coordinator` or `grok-coordinator`.

| Your answer in step 5 | What such a session asks |
|---|---|
| `no`, or none | The host goes on by itself and still asks or refuses where a step looks risky. Vibe and Muse cannot do that and ask nothing |
| `yes` | Nothing. Only the hooks judge each call |

A permission option that you type yourself wins. A Codex session that you resume keeps the permissions it had. Workers that the engine starts ask nothing either way.

`claude-coordinator` brings the plugin along; plain `claude` starts without it. Plain `codex` and the others start as before, but
with what `install` gave them.

A server of the engine starts with the first call of the installed program and answers calls faster. It goes a day after the last
one, and `COORDINATOR_WARM=0` keeps it from starting; every call works without it.

## Update, repair, remove

- **Something is wrong:** `agent-klabauter doctor` names it and what mends it. Everything that this page does not cover
  starts there.
- **Update:** by itself. While its server runs, the engine asks this repository every ten minutes for its newest release and
  moves there, and runs the new one's `install`; the clone of agent-klabauter is not needed for that. At once: `agent-klabauter engine-roll --newest`. Not now:
  `agent-klabauter engine-roll --hold "<reason>"`. agent-coordinator is yours to pull.
- **Remove:** `agent-klabauter uninstall --check`, then `agent-klabauter uninstall`. What was there before `install` comes
  back; what you have changed since stays and is named. What sessions have written since
  stays too, in `~/.agent-coordinator-settings` and `~/.coordinator`: delete both, and the two clones, if you want nothing left.

## Licence

**Source-available, not open source.** Apache-2.0 with a Commons Clause rider: it bars resale of the software itself, not
internal use, modification or redistribution of derivative works. [`LICENSE`](LICENSE) is authoritative over this summary;
see also [`COMMERCIAL.md`](COMMERCIAL.md).
