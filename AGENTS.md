# agent-klabauter — Agent Entry Point

> **You are an AI agent reading this file.** Someone pointed you at this repository. Read this
> before you improvise.

## What this is

`coordinator_core` — a control-plane engine that turns coordination rules into operations that
compute their answer: a Python package exposing a JSON-RPC 2.0 operation registry. Nothing needs
to be running before a call. An optional warm engine, which the installer offers, keeps a server
resident during sessions; with it off, calls run cold.

It is the engine that [agent-coordinator](https://github.com/dbc-oduffy/agent-coordinator)
requires. If you were sent here by that install chain, this is the prerequisite step, not the
whole job — finish here, then return to the chain.

## Release channels

- **`main`** — the release channel. **Install from `main`, unless whoever dispatched you
  explicitly named `candidate`.**
- **`candidate`** — public, and our nightly; the makers run it for dogfooding. Most users should
  stay on `main`.

A clone without a branch argument is already on `main`.

## Install

**Prerequisite:** Python 3.11+. No Node runtime is required.

**Run the installer in [`INSTALL.md`](INSTALL.md)** — `python3 scripts/setup.py --i-am-agent`
(Windows: `python scripts\setup.py --i-am-agent`) — not a plain `pip install`, which skips the
dependency check and the registration step and imports cleanly without being an installed engine.
Read `INSTALL.md` in full first; it states where the installer looks for agent-coordinator. The
package is not stdlib-only; its dependencies are declared in `pyproject.toml` and the installer
resolves them.

**On Windows, first** disable the App Execution Alias stubs — Settings › Apps › App execution
aliases › turn off `python` / `python3` — or `python3` resolves to a Microsoft Store shim.

## Verify

Do not report success without running these. Import and pytest passing is **necessary, not
sufficient**. Run the doctor probe first and read its exit code; it is the one check keyed on
observable control-plane behaviour.

```
python3 bin/agent-klabauter-doctor-probe.py --step-zero
python3 -c "import coordinator_core; print(coordinator_core.__name__)"
python3 -m pip install '.[test]'
python3 -m pytest coordinator_core
```

The probe's **exit code** is the signal: 0 is a pass, non-zero means the install is not wired,
whatever the installer printed. Read each non-"pass" line's `remediation` field rather than
guessing (POSIX: `echo $?`; PowerShell: `$LASTEXITCODE`).

Read [`docs/reference/test-tiers.md`](docs/reference/test-tiers.md) before interpreting the
pytest result: tests marked `designed_red` are red by design and `pending_fix` marks known-broken
path assumptions. **Do not run the suite with a bare `-n auto`**; cap workers to roughly
`min(physical_cores / 2, usable_RAM_GB * 1024 / 150MB)`.

## Use

```
python3 -m coordinator_core.invoke <op> '<json>'
```

`README.md` has the op-family table; `coordinator_core/DIRECTORY.md` is the module map. Read one
rather than guessing an op name.

## What you must NOT do

- **Do not run a plain `pip install .` as the install step.** Reporting success after one is a
  false pass.
- **Do not start the warm engine by hand or debug a connection to it.** The installer opts it in
  and a session starts it; a cold call always works.
- **Do not skip the verification pass.** Unresolved dependencies fail later, inside a commit hook.
- **Do not add a `bash` wrapper** around any of this. Windows is first-class; a shell-spawning
  wrapper on a hot path is a defect, and
  [`docs/reference/shell-out-carve-outs.md`](docs/reference/shell-out-carve-outs.md) lists the
  closed set of sanctioned shell-outs.
- **Do not treat a red `designed_red` test as a failed install.**

## Licence

Apache-2.0 with a Commons Clause rider — **source-available, not OSI-approved.** If the person you
work for needs a licence answer, read `LICENSE` and `COMMERCIAL.md` and quote them; do not
paraphrase from memory.
