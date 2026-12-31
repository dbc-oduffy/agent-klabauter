# Guard routes: stop-park

## gr:refuse-needless-park

- Native: `crates/agent-klabauter-hosts/src/parts/stopping/mod.rs` (Stop, once per stop; workers are exempt)
- Purpose: refuses a stop whose final message leaves work waiting on the PM.
- Instead: ask coordinator:apm or a peer and go on.
- Waiting on the PM: a `PM-hands:` line names what only the PM can do, a login, licence or spend,
  or a ruling (direction, scope, priority) the APM left open; a ruling line names the APM.
- Kill switch: `COORDINATOR_HOOK_STOP_REFUSE_FALSE_PM_PARK_DISABLED=1`
