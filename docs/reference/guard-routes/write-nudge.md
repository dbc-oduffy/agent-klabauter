# Guard routes: write-nudge

## gr:nudge-em-code-dispatch

- Write: `coordinator_core/write_guards/nudge_em_code_dispatch.py`
- Purpose: write guard over live-run ownership and the size stage.
- Override: none found in the module
- Channels: write plane; mechanics in guard-override-keys.md

## gr:nudge-peer-notice-unread

- Write: `coordinator_core/write_guards/nudge_peer_notice_unread.py`
- Purpose: advisory guard.
- Override: none found in the module
- Channels: write plane; mechanics in guard-override-keys.md

## gr:nudge-scratch-needed-file

- Write: `coordinator_core/write_guards/nudge_scratch_needed_file.py`
- Purpose: Advisory guard: a Write/Edit/MultiEdit adds a read of a needed file from a scratch folder.
- Override: none found in the module
- Channels: write plane; mechanics in guard-override-keys.md
