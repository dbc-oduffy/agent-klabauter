/* DO NOT EDIT — generated from coordinator_core/warm/env_forwarding.py
 * Regenerate via coordinator_core/warm/tests/test_env_forwarding_set.py
 * (or the same generator that test imports) whenever FORWARDING_SET
 * changes. A hand-edited copy of this file will be overwritten and
 * will fail the byte-pin test the moment it drifts. */
#ifndef COORDINATOR_WARM_DOOR_ENV_SET_H
#define COORDINATOR_WARM_DOOR_ENV_SET_H

/* X-macro list of forwarded env-var names. Each consumer defines
 * its own X(name) before including this file and #undefs it after:
 *
 *   #define X(name) L"" #name,
 *   static const wchar_t *const kDoorEnvSet[] = { DOOR_ENV_SET(X) };
 *   #undef X
 *
 * door_posix.c's X expands to a plain char* literal instead. See
 * those files for the actual expansion each leg uses. */
#define DOOR_ENV_SET(X) \
    X(COORDINATOR_SETTINGS_HOME) \
    X(COORDINATOR_AGENT_PROVIDER) \
    X(COORDINATOR_AGENT_ROLE) \
    X(COORDINATOR_AGENT_WORKER) \
    X(COORDINATOR_PARENT_SESSION_ID) \
    X(COORDINATOR_WORKFLOW_AGENT_TYPE) \
    X(COORDINATOR_WORKFLOW_AGENT_LABEL) \
    X(COORDINATOR_SESSION_ID) \
    X(CLAUDE_SESSION_ID) \
    X(CLAUDE_CODE_SESSION_ID) \
    X(MACHINE_LOCAL_REGISTRY_DIR) \
    X(CLAUDE_HOME) \
    X(CLAUDE_PLUGIN_ROOT) \
    X(CLAUDE_CONFIG_DIR) \
    X(MACHINE_LOCAL_IMPL) \
    X(COORDINATOR_ROOT) \
    X(COORDINATOR_CONTENT_ROOT) \
    X(CLAUDE_PROJECT_DIR) \
    X(CLAUDE_CODE_REMOTE) \
    X(COORDINATOR_JOB_MODE) \
    X(COORDINATOR_AGENT_TYPE_HOST) \
    X(CODEX_THREAD_ID) \
    X(ANTIGRAVITY_CONVERSATION_ID) \
    X(GROK_SESSION_ID) \
    X(MUSE_SESSION_ID) \
    X(CLAUDECODE) \
    X(COORDINATOR_AGENT_VENDOR) \
    X(COORDINATOR_AGENT_MODEL) \
    X(COORDINATOR_AGENT_SESSION) \
    X(COLUMNS) \
    X(NO_COLOR) \
    X(COORDINATOR_STATUSLINE_GAUGE) \
    X(CLAUDE_AUTOCOMPACT_PCT_OVERRIDE) \
    X(CLAUDE_CODE_AUTO_COMPACT_WINDOW) \
    X(AGY_AUTO_COMPACT_WINDOW) \
    X(AGY_BRAIN_DIR) \
    X(ANTIGRAVITY_APP_DATA_DIR) \
    X(GROK_HOME) \
    X(CODEX_HOME) \
    X(VIBE_SESSION_ID) \
    X(GIT_AUTHOR_NAME) \
    X(GIT_AUTHOR_EMAIL) \
    X(GIT_AUTHOR_DATE) \
    X(GIT_COMMITTER_NAME) \
    X(GIT_COMMITTER_EMAIL) \
    X(GIT_COMMITTER_DATE) \
    X(COORDINATOR_TEST_TURN)

/* Name PREFIXES forwarded from the caller's whole environment: every
 * variable whose name starts with one of these, non-empty, rides `_env`
 * under its own name. Per-session guard overrides, a namespace the guards
 * extend without telling the door. Expanded as a string literal per leg,
 * like DOOR_ENV_SET above. */
#define DOOR_ENV_PREFIXES(X) \
    X(COORDINATOR_ALLOW_) \
    X(COORDINATOR_OVERRIDE_) \
    X(COORDINATOR_PROBE_) \
    X(COORDINATOR_SCOPE_)

#endif /* COORDINATOR_WARM_DOOR_ENV_SET_H */
