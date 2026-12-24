# Guard routes: bash-platform-conditioned-deny

## gr:multiprobe-banner

- Bash: `coordinator_core/bash_guards/guard_multiprobe_banner.py` (band platform-conditioned-deny, fail-closed)
- Purpose: BX-7, the multi-probe banner-command guard (the 40.1% shape: `docs/plans/2026-07-29-windows-viability-stop-the-spawn-storms.md` § BX-7, upstream ...
- Override: `COORDINATOR_OVERRIDE_MULTIPROBE_BANNER`
- Channels: sentinel-eligible

## gr:plumbing-and-loops

- Bash: `coordinator_core/bash_guards/guard_plumbing_and_loops.py` (band platform-conditioned-deny, fail-closed)
- Purpose: BX-8, the head/tail-plumbing and for-loop guard (`docs/plans/2026-07-29-windows- viability-stop-the-spawn-storms.md` § BX-8, upstream ...
- Override: `COORDINATOR_OVERRIDE_PLUMBING_AND_LOOPS`
- Channels: sentinel-eligible
