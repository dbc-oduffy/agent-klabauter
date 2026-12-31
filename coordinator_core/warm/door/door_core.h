/*
 * door_core.h -- the OS-agnostic half of the warm-engine door.
 *
 * Spec backlink: state/handoffs/2026-08-21_103635_reaching-the-warm-engine.md
 *
 * WHAT THIS IS. `door.c` (the Windows door) is ~1600 lines, of which about
 * 550 touch no OS at all: the SHA-1 that reproduces Python's
 * `hashlib.sha1(...).hexdigest()[:16]`, the growable byte buffer, the
 * newline-framed JSON-RPC envelope reader, and -- the load-bearing one --
 * `is_provably_undispatched()`, the classification that decides whether a
 * post-delivery failure may be re-run cold or must refuse. This header and
 * its `.c` are that half, lifted VERBATIM so a POSIX door can be written
 * against exactly the logic that has already survived the 2026-08-19
 * double-commit incident, rather than a second derivation of it.
 *
 * NO DUPLICATION. `door.c` carries no private copies of the functions
 * declared here: it `#include`s this header, and `build.py :: _compile`
 * compiles and links `door_core.c` into the same binary. The safety
 * classification, the envelope reader, and the SHA-1 exist exactly once;
 * a change to `is_provably_undispatched`, `parse_response_envelope`, or
 * `sha1_hex16` is made in this file's `.c`, full stop.
 *
 * WHAT THIS IS NOT. Nothing here opens a handle, a socket, a file, or a
 * process. Every function operates on memory the caller owns. That is the
 * property that makes the same object file correct on both platforms, and
 * it is a constraint on future edits, not merely a description of today.
 */

#ifndef DOOR_CORE_H
#define DOOR_CORE_H

#include <stddef.h>
#include <stdio.h>
#include <string.h>


#include <stdint.h>
#define DOOR_PRIVATE_PATH_CAP 4096
/* Exact schema1 of adjacent door.private.json; memory-only strict parser. */
typedef struct {
    char fire_id[33], engine_root[DOOR_PRIVATE_PATH_CAP], engine_token[17];
    char settings_home[DOOR_PRIVATE_PATH_CAP], repo_root[DOOR_PRIVATE_PATH_CAP];
    char bindings_path[DOOR_PRIVATE_PATH_CAP], source_sha[41], script_sha256[65];
    uint32_t server_pid;
    uint64_t server_creation_time_ft;
} door_private_binding_t;
int door_parse_private_binding(const char *json, size_t len, door_private_binding_t *out);

/* Where this file reads the environment and resolves paths. A serving process answers each request
 * from that request's own environment and directory; with no host, or a NULL member, the process's
 * own are used. Set once, before any thread that calls into this file starts; `host` must outlive
 * every call. The callbacks pick the calling thread's request. Every returned pointer must stay
 * valid for the whole request. */
typedef struct {
    /* The value as the C runtime's `getenv` would give it (ANSI code page on Windows), NULL unset. */
    const char *(*getenv)(const char *name);
    /* The path to open for `path`; never NULL. An absolute or empty path comes back unchanged; a
     * relative, `\dir` or `C:dir` one is resolved against the request's cwd. `utf8` is 1 when the
     * caller decodes the bytes as UTF-8, 0 for the ANSI code page; the answer keeps that encoding.
     * POSIX paths are bytes either way. */
    const char *(*resolve_path)(const char *path, int utf8);
    /* Optional, Windows: the value as UTF-8, NULL unset. NULL member converts `getenv`'s bytes,
     * which loses characters outside the ANSI code page. */
    const char *(*getenv_utf8)(const char *name);
} door_host_t;
void door_core_set_host(const door_host_t *host);

/* =========================================================================
 * `hook-run --serve` lines: one JSON request per line in, one answer line out.
 * ========================================================================= */

/* Longest request line. A `stdin` just over DOOR_STDIN_MAX_BYTES with every byte escaped as \u00XX
 * still parses, so the door's own oversized-stdin refusal is reachable. */
#define DOOR_SERVE_LINE_MAX (8u * DOOR_STDIN_MAX_BYTES)

typedef struct {
    char *name, *value;
} door_serve_env_t;

/* All strings UTF-8 and NUL-terminated; none holds an embedded NUL. */
typedef struct {
    char *id;               /* the raw JSON token, quotes included for a string; NULL if unread */
    int argc;
    char **argv;            /* `args` only, no program name; argv[argc] is NULL */
    char *stdin_data;       /* never NULL after success; "" when absent */
    size_t stdin_len;
    int has_env;            /* 0: keep the environment serve was started with */
    size_t envc;
    door_serve_env_t *env;  /* request order; names are not de-duplicated */
    char *cwd;              /* NULL when absent */
} door_serve_request_t;

/* Parses one line (a trailing CR/LF is allowed). Returns 1 for a valid request; 0 with a short
 * reason in `*why`, `out->id` still set when it was read before the fault. Call
 * door_serve_request_free after either result. */
int door_serve_parse(const char *line, size_t len, door_serve_request_t *req, const char **why);
void door_serve_request_free(door_serve_request_t *req);


void sha1_hex16(const unsigned char *data, size_t len, char out[17]);


size_t trim_sidecar_trailing(char *buf, size_t len);


typedef struct {
    char *data;
    size_t len;
    size_t cap;
} buf_t;

int buf_init(buf_t *b, size_t initial_cap);
int buf_append(buf_t *b, const char *data, size_t len);
int buf_append_cstr(buf_t *b, const char *s);


int buf_append_json_escaped(buf_t *b, const char *s, size_t len);

/* The `--serve` answer: appends `{"id":<id>,"code":N,"out":"..","err":".."}` and a newline to `b`.
 * A NULL `out`/`err` is empty; a byte in them that is not UTF-8 becomes U+FFFD, and that stream's
 * exact bytes follow as `out_b64` or `err_b64`. Returns 0, leaving `b` as it was, when memory runs
 * out. */
int door_serve_answer(buf_t *b, const char *id, long code, const buf_t *out, const buf_t *err);


typedef struct {
    buf_t stdout_buf;
    buf_t stderr_buf;
    long exit_code;
    int have_stdout, have_stderr, have_exit_code;
    char state[16]; /* hooks.foreign_hook's `state`; "" when the result has none. */
    int queued;
} result_fields_t;

/* One hook script's result. A zeroed `out`/`err` is empty. */
typedef struct {
    long code;
    buf_t out;
    buf_t err;
} door_hook_part_t;

/* The one answer for `n` scripts of a registration, `parts` in listed order, for the hook event
 * `event`. `guard_merge_vectors.json` states the rule by example; the Python launcher reads it too.
 * One part passes through untouched. Otherwise the first part that exits 2, or exits 0 with a deny
 * or block answer, wins; a JSON output is written compact with keys in first-seen order, numbers as
 * copied, and one newline. `out->out` and `out->err` are allocated here and are the caller's to
 * `free()` on every return. Returns 0 when `n` is 0 or memory runs out. */
int door_hook_merge(const char *event, const door_hook_part_t *parts, size_t n, door_hook_part_t *out);

/* Top-level envelope reader. A result's `stdout_b64`/`stderr_b64` win over `stdout`/`stderr`; bad
 * base64 in one makes the envelope invalid.
 *
 * Returns 1 and fills `rf` iff `json[0..len)` is a well-formed SUCCESS
 * envelope carrying all three result fields -- the fast path.
 *
 * Returns 0 for everything else, and additionally fills `*have_error_out` /
 * `*error_code_out` when the envelope carried a recognisable JSON-RPC
 * `error.code` (a malformed frame, or an error object with no `code`
 * member, leaves `*have_error_out` at 0). The caller uses that code, via
 * `is_provably_undispatched`, to decide between falling through and
 * refusing -- this function itself makes no such decision.
 *
 * `rf->stdout_buf.data` / `rf->stderr_buf.data` are allocated on EVERY
 * call, success or not, and are the caller's to `free()` on every path. */
int parse_response_envelope(
    const char *json, size_t len, result_fields_t *rf,
    int *have_error_out, long *error_code_out
);

/* `parse_response_envelope` that also captures the error object's `message`
 * string (decoded, NOT NUL-terminated) into `*error_message_out`, a buf_t the
 * caller `buf_init`s and frees; NULL captures nothing. */
int parse_response_envelope_msg(
    const char *json, size_t len, result_fields_t *rf,
    int *have_error_out, long *error_code_out, buf_t *error_message_out
);

/* ipc's caller-facing message cap (`ipc._CALLER_FACING_MESSAGE_MAX_LEN`): a
 * server message is forwarded whole up to it. */
#define DOOR_SERVER_ERROR_MESSAGE_MAX 2000
#define DOOR_SERVER_ERROR_DETAIL_CAP (DOOR_SERVER_ERROR_MESSAGE_MAX + 64)

/* Writes "server error <code>: <message>" (message bounded by
 * DOOR_SERVER_ERROR_MESSAGE_MAX; "server error <code>" when empty) into `dst`. */
void door_format_server_error_detail(char *dst, size_t cap, long code, const buf_t *message);

/* invariant: mirrors `skew.TOKEN_SKEW_REMEDY`. */
#define DOOR_TOKEN_SKEW_REMEDY "re-run the door/forwarder install so the bridge and server come from one build"

/* The fail-open log cause for a -32011 reply: the server's own message when it names token-skew,
 * else "token-skew: <remedy>", so the log class and remedy never depend on the reply's text. */
void door_format_token_skew_detail(char *dst, size_t cap, const buf_t *message);

/* =========================================================================
 * Caller-declared stdin payload -- bounded, mode-gated, shared verbatim by
 * both transport legs. Spec backlink:
 * docs/plans/2026-08-31-the-door-reads-stdin-and-the-payload-lands-flat.md
 * § C1, and the spike it rests on:
 * docs/research/spike-verdicts/2026-08-31-door-bounded-stdin-read.md.
 *
 * THE MODE GATE, AND WHY IT IS NOT AUTODETECTED. The spike measured two
 * hazards an autodetecting door would hit: (1) an unconditional stdin read
 * against a writer that never closes NEVER RETURNS -- still blocked at
 * 3.0s, measured -- which on the Bash hot path is a hang of every Bash
 * call on the box, strictly worse than the fall-through this work fixes;
 * (2) `PeekNamedPipe` returning 0 does not mean "no payload", it means
 * "the writer has not written yet", so a peek-based autodetect cannot
 * distinguish a caller that sent nothing from one whose payload is
 * microseconds behind -- and a guard that conflates those two silently
 * truncates a real payload to empty. Both platform doors therefore gate
 * the read on a CALLER DECLARATION (`DOOR_STDIN_MODE_ENV_NAME`, below),
 * never on a peek of the handle. */
#define DOOR_STDIN_MODE_ENV_NAME "COORDINATOR_DOOR_STDIN_MODE"
#define DOOR_STDIN_MODE_HOOK_VALUE "hook"

/* =========================================================================
 * The per-invocation escape hatch -- COORDINATOR_WARM. `warm/settings.py`'s
 * own docstring names this rung 1 of `is_warm_enabled`'s precedence, "the
 * per-invocation escape hatch": a falsy value ALWAYS wins, letting ONE
 * caller opt ONE invocation out of warmth. `warm/client.py ::
 * _cli_is_warm_enabled` honours it on the Python fast path; each door reads
 * its own platform environment primitive (wide on Windows, narrow on
 * POSIX) and hands the decoded value to this ONE predicate, so the two
 * doors cannot recognise a different falsy-token set than the Python
 * client does. Case-insensitive, mirroring `warm/settings.py::_FALSY` and
 * `warm/client.py::CLI_FALSY` byte-for-byte.
 * ========================================================================= */


int door_env_value_is_falsy(const char *value);

/* The folder of `coordinator_core/native/` built for this system; empty when none is. */
#if defined(_WIN32) && (defined(_M_X64) || defined(__x86_64__))
#define DOOR_NATIVE_TARGET "windows-x64"
#elif defined(__APPLE__) && defined(__aarch64__)
#define DOOR_NATIVE_TARGET "macos-arm64"
#elif defined(__linux__) && defined(__x86_64__)
#define DOOR_NATIVE_TARGET "linux-x64"
#else
#define DOOR_NATIVE_TARGET ""
#endif
#define DOOR_NATIVE_ROUTES_MAX 65536

/* 1 when this call goes to the native engine, by the release's routes.txt (`sha256 <hex>`, `route <op>`
 * and `command <name>` lines). `name` is this image's own name. Under the default name argv[1] must be
 * a routed op and every other argument one the native engine takes. Under any other name that name must
 * be a routed command; the engine finds it in argv[0], so that must say the same. Fills `digest`, the
 * installed copy's name. Anything unsure is 0, and the Python engine answers. */
int door_native_takes(const char *name, int argc, const char *const *argv, const char *routes, char digest[65]);

/* The native program answers a hook call that the server did not, before cold Python is asked: `hooks.dispatch_event`
 * only. JUDGED may be judged twice, so Python is asked when the program fails. ONCE has effects, a Workflow call that
 * submits a run among them, and the server never got it: when the program has started, nobody is asked after it. A `delivered` call, which the server may
 * have done, is only ever JUDGED, and only when door_hook_call_is_only_judged allows it. */
#define DOOR_NATIVE_HOOK_COMMAND "hook-run"
#define DOOR_NATIVE_HOOK_OP "hooks.dispatch_event"
/* The first only while Python can be asked next; else a slow first start gets the second. */
#define DOOR_NATIVE_HOOK_MS 1500
/* How a native program ended that gave no answer: by a signal or an unknown status, or with status 2, its refusal in
 * plain words on stderr, which stands only where Python cannot be asked. */
#define DOOR_NATIVE_LOST 1
#define DOOR_NATIVE_REFUSED 2
#define DOOR_NATIVE_HOOK_ONCE_MS 8000
#define DOOR_NATIVE_HOOK_NOT_ASKED 0
#define DOOR_NATIVE_HOOK_JUDGED 1
#define DOOR_NATIVE_HOOK_ONCE 2
int door_native_answers_hook(const char *op, const char *payload, size_t plen, int delivered);

/* Whether this call is the one that brings a new session the role text of an EM; a worker has another. */
int door_hook_brings_role(const char *op, const char *payload, size_t plen);

/* Python never brings the role text of the plugin, only a line that points to a page. Writes `answer` with a word
 * about it into `out`, for the session and the person, and returns 1. 0 and nothing written when the text is there,
 * when the plugin has none, or when it was not Python that answered. */
int door_add_role_notice(buf_t *out, const char *op, const char *payload, size_t plen, const char *answer, size_t len,
                         int is_python);

/* 0 for an answer that begins as a JSON object and is none: the program broke off. */
int door_native_answer_is_whole(const char *answer, size_t len);

/* 0 when the program itself says that it checked nothing and refuses nothing, or hands on such a notice of Python's:
 * Python is asked then. */
int door_native_hook_judged(const char *answer, size_t len);


#define DOOR_STDIN_MAX_BYTES (1024u * 1024u)


#define DOOR_STDIN_READ_CHUNK_BYTES 8192

typedef enum {
    DOOR_STDIN_READ_OK = 0,
    DOOR_STDIN_READ_TOO_LARGE = 1,
    DOOR_STDIN_READ_ERROR = 2,
} door_stdin_status_t;

/* One platform read call: writes up to `cap` bytes into `buf`, returning
 * the count read (0 at end-of-stream) or a negative value on a hard read
 * error. Each door supplies its own (`ReadFile` on the Windows standard-
 * input handle; `read(0, ...)` on POSIX) -- this header only describes the
 * shape, per door_core.h's own "opens no handle" constraint (see the top
 * of this file). An ordinary BLOCKING read is the correct implementation
 * on both sides: reaching this callback at all means the caller already
 * declared a payload is coming (the mode gate above), which is the one
 * case the spike's blocking hazard does not apply to. */
typedef long (*door_stdin_reader_t)(void *reader_ctx, char *buf, size_t cap);

/* Drains `reader` to end-of-stream into `out` (already `buf_init`'d by the
 * caller), refusing rather than truncating the instant the running total
 * would exceed `max_bytes`. The bound check happens BEFORE the bytes are
 * appended, on every chunk -- "enforced inside the loop" means a payload
 * exceeding the bound never has any of its excess copied into `out`, and
 * a single read of the whole payload is never attempted (the deadlock
 * hazard above).
 *
 * This function never decides WHETHER to read -- that is the mode gate,
 * resolved by each platform door from `DOOR_STDIN_MODE_ENV_NAME` before
 * this is ever called. */
door_stdin_status_t door_drain_stdin_bounded(
    door_stdin_reader_t reader, void *reader_ctx, buf_t *out, size_t max_bytes
);

/* =========================================================================
 * The stdin-bound params route -- recognised in argv, never delivered warm.
 *
 * `coordinator-invoke <op> --params-file -` reads its params payload from
 * THE CALLING PROCESS'S stdin (`coordinator_core/invoke/__main__.py`, the
 * `args.params_file == "-"` branch). The door forwards argv and cwd across
 * the wire and nothing else: it has never forwarded stdin outside hook
 * mode, so a warm-served `--params-file -` runs that branch inside a warm
 * POOL WORKER, whose `sys.stdin` is `None` (spawned via `pythonw.exe`,
 * `warm/server.py :: _suppress_pool_worker_consoles`; the companion
 * `_bind_null_std_streams` rebinds stdout and stderr only). The resulting
 * `AttributeError` escapes the handler's `(OSError, UnicodeDecodeError)`
 * catch, surfaces as a `-32603`, and reaches this door AFTER delivery --
 * where the only move left is `emit_indeterminate`, telling the caller a
 * mutation MAY have completed for a request whose params were never read.
 * Measured 2026-09-02: every route but this one succeeds against the same
 * server in the same second
 * (`state/bug-backlog/2026-09-02-warm-engine-door-returns-indeterminate-
 * for-every-op.yaml`).
 *
 * SO THIS ROUTE IS DECIDED PRE-DELIVERY. A door that recognises the flag
 * pair falls through to the cold entrypoint BEFORE dialling the transport,
 * which is the one disposition that both works and cannot be
 * indeterminate: `CreateProcessW`/`execv` hand the child THIS process's
 * own stdin, so the payload the caller wrote is the payload the CLI reads.
 * Measured cold cost of the route it replaces: 307ms end-to-end, inside
 * CLAUDE.md's 500ms brightline.
 *
 * NOT A PEEK, AND NOT A READ. This gate never touches the stdin handle --
 * it reads the caller's own argv, which is a declaration in exactly the
 * sense the mode gate above demands, and it fires before any fall-through
 * so no byte of the payload is ever consumed by a process that then hands
 * the stream to another. Relaying the payload warm (draining stdin here
 * and adding it to `params`, as hook mode does) was rejected for this
 * chunk, not overlooked: every fall-through after such a read would spawn
 * a cold child whose stdin is already drained, which trades an honest
 * error for a silently wrong payload.
 * ========================================================================= */


#define DOOR_PARAMS_FILE_FLAG "--params-file"
#define DOOR_PARAMS_FILE_STDIN_VALUE "-"

#define DOOR_PARAMS_FILE_STDIN_JOINED DOOR_PARAMS_FILE_FLAG "=" DOOR_PARAMS_FILE_STDIN_VALUE


int door_argv_declares_params_stdin(int argc, const char *const *argv);


#define DOOR_ADVISORY_FLAG "--advisory"


int door_argv_declares_advisory(int argc, const char *const *argv);

/* `--stdin-hook` declares hook mode from argv, equivalent to
 * `DOOR_STDIN_MODE_ENV_NAME=hook`, so a host that execs the door directly needs no env. It is
 * honoured only in the leading run of door flags (argv[1..], flags drawn from
 * {--stdin-hook, --advisory}); past the first non-flag it is an op argument. */
#define DOOR_STDIN_HOOK_FLAG "--stdin-hook"

int door_argv_declares_stdin_hook(int argc, const char *const *argv);

/* Length of the leading run of door flags in argv[1..]; the caller strips exactly that many
 * before forwarding argv to the engine or the cold leg. */
int door_leading_flag_count(int argc, const char *const *argv);

/* =========================================================================
 * The stdin-reading basename gate -- deliberately mirrors
 * `door_argv_declares_params_stdin` above, for the same stated reason: "so
 * the two cannot disagree about which argv shapes name the route" applies
 * verbatim to "which basenames name an entrypoint that reads stdin".
 *
 * Spec backlink: docs/plans/2026-09-12-warm-door-drops-stdin-for-every-
 * entrypoint.md § C2. Semantic source of truth is C1's derivation over the
 * resolved `.py` bodies
 * (`coordinator_core/warm/door/tests/test_stdin_reading_entrypoint_
 * population.py :: derive_stdin_reading_entrypoints`); the runtime source
 * of truth is `door_stdin_reading_basenames` in `door_core.c`.
 * `test_stdin_reading_table_parity.py` is the one hop between them -- no
 * allowlist JSON key sits in between (the earlier `stdin_reading_
 * entrypoints` allowlist key was cut: grep-confirmed zero runtime
 * consumers). The door reads no file at runtime for this gate and pays
 * nothing on the hot path.
 *
 * COMPARISON POLICY: exact byte compare (`strcmp`), on both platforms.
 * `door_entrypoint_basename()` (`door.c` / `door_posix.c`) always returns
 * the basename WITHOUT a `.exe` suffix, so no stripping happens here or at
 * any call site.
 *
 * THE ONE PLACE THE TWO DOORS CANNOT AGREE. POSIX filenames are
 * case-sensitive; Windows's are not. An exact `strcmp` is therefore the
 * SAME comparison on both platforms, but not the same OUTCOME on both
 * platforms: a forwarder invoked as `Claims-Emit.exe` yields a Windows
 * basename this table misses (`strcmp("Claims-Emit", "claims-emit") !=
 * 0`), so the gate falls through WARM -- i.e. pre-fix behaviour -- for
 * that spelling only, on Windows only. Folding the comparison
 * case-insensitively would fix that spelling at the cost of a false
 * positive no POSIX caller could ever produce (a POSIX basename is never
 * a case-variant of itself). This is named as a limit, not papered over
 * with a per-platform comparison the "shared predicate" framing above
 * would then no longer be honest about. */
int door_basename_declares_stdin_read(const char *basename);

/* 1 only for the stdin-reading name whose payload the door drains and sends warm
 * in `params.stdin`, re-feeding the same bytes to the cold child on any fallback.
 * In that relay mode stdout carries only a rendered line, never an envelope. */
int door_basename_relays_stdin(const char *basename);

/* Relay-mode read bound, the wait before the line is rendered cold instead. */
#define DOOR_RELAY_READ_DEADLINE_MS 500

/* The invocation-level form of the gate above, which both doors call:
 * `door_basename_declares_stdin_read`, narrowed by `door_core.c ::
 * door_stdin_subcommand_scoped` to the single subcommand that reads stdin
 * for names whose stdin read lives in one handler. `argv` is the door's
 * argv with argv[0] the program (argv[1] the subcommand); an unreadable
 * argv returns 1 (cold). Unscoped names behave exactly as the basename
 * predicate. A name in `door_core.c :: door_stdin_dash_flags` (stdin read
 * only for `<flag> -`) is decided from the full argv instead: cold when the
 * argv carries `<flag> -` or has an unrenderable slot past argv[1], warm
 * otherwise. A door that renders only argv[1] therefore sends every such
 * invocation cold. */
int door_invocation_declares_stdin_read(
    const char *basename, int argc, const char *const *argv);

/* =========================================================================
 * The install-class basename gate -- checked right after the image's own
 * basename resolves, BEFORE engine-root resolution and before any transport
 * dial. PM ruling 2026-09-23: an install-class CLI (`INSTALL_CLASS = True`
 * in `coordinator/bin/<name>.py`) never dials the warm engine -- it
 * installs, re-registers, or removes it, so serving it warm would run it
 * inside the server it is replacing. A hit goes straight to the cold
 * entrypoint (`fall_through`): never `door_maybe_spawn_server`, never hook
 * mode's logic.
 *
 * Runtime source of truth is `door_install_class_basenames` in
 * `door_core.c`; semantic source of truth is each CLI's own
 * `INSTALL_CLASS = True` declaration in `coordinator/bin/`.
 * `test_install_class_table_parity.py` is the one hop between them.
 *
 * COMPARISON POLICY: exact byte compare (`strcmp`), same reasoning and the
 * same platform caveat as `door_basename_declares_stdin_read` immediately
 * above -- see that function's own comment for the Windows case-folding
 * limit, which applies here verbatim. */
int door_basename_is_install_class(const char *basename);

/* Replay-safe invocations: `<basename> <subcommand>` pairs that are
 * read-only, so a post-delivery failure may be re-run cold. Runtime source
 * of truth is `door_replay_safe_invocations` in `door_core.c`; semantic
 * source is each CLI's `REPLAY_SAFE_SUBCOMMANDS` in `coordinator/bin/`;
 * `test_replay_safe_table_parity.py` links them. Returns 1 when argv[1] is a
 * listed subcommand of `basename`; fails closed (0) on a NULL basename or an
 * argv the door cannot read. Exact `strcmp`, as above. */
int door_invocation_is_replay_safe(
    const char *basename, int argc, const char *const *argv);

/* Hook ops that re-run their guard chain cold, in verdict-only mode, after a
 * delivered call went unanswered. Source of truth is
 * `door_hook_reverdict_cold_ops` in `door_core.c`;
 * `test_hook_reverdict_cold_table_parity.py` links it to the registered ops.
 * Returns 1 for a listed op; 0 on NULL. Exact `strcmp`. */
int door_hook_op_reverdicts_cold(const char *op);

/* Returns 1 when this delivered hook call may be re-run cold for a verdict: a listed op, or
 * `hooks.dispatch_event` carrying a PreToolUse shell or file-write payload. Every other event and
 * tool is 0: PostToolUse and Stop record, and a second Workflow question could mint a second run. */
int door_hook_call_reverdicts_cold(const char *op, const char *payload, size_t plen);

/* 1 for a hook whose loss is told even on an `--advisory` line: a tool call, and what brings the role text. */
int door_hook_loss_is_told(const char *op, const char *payload, size_t plen);

/* The native program may judge a call that a server may have judged too, whatever the tool: with
 * COORDINATOR_GUARD_VERDICT_ONLY it does nothing else. All but a Workflow call, which submits a run. */
int door_hook_call_is_only_judged(const char *op, const char *payload, size_t plen);


int door_hook_event_name(const char *json, size_t len, buf_t *out);

/* Top-level string member `want` of a JSON object, appended to `out` with a trailing NUL
 * counted in `out->len`. Returns 0 when absent or not a string. */
int door_json_top_string(const char *json, size_t len, const char *want, buf_t *out);

/* Repo root for the ask spool: nearest `.git` ancestor of the payload's `cwd`, else the `cwd`.
 * Appends a NUL-terminated path to `out`; 0 when the payload has no cwd. */
int door_hook_spool_root(const char *payload, size_t len, buf_t *out);

/* The key two spool payloads share when they ask the same thing (see door_core.c); NUL-terminated
 * in `out`, 0 when the payload carries no sizing, run id or ask text. */
int door_ask_dedupe_key(const char *payload, size_t len, buf_t *out);

/* Writes `payload` as `<root>/.coordinator-local/ask-spool/<out_id>.json` (0600, O_EXCL),
 * layout pinned by docs/reference/ask-spool.md. `out_id` is set on every call that gets past
 * argument checks. Returns 1 created, 2 already spooled (the same id, or a pending entry with the same ask, whose id lands in `out_id`), 0 failed (no partial entry is left).
 * POSIX only: the Windows build returns 0 until door.c wires its own writer. This is the one
 * function in the shared core that touches the filesystem. */
int door_spool_hook_payload(const char *root, const char *payload, size_t len,
                            const char *op, const char *reason, char out_id[17]);


/* Hook-mode repo-root recursive-search pre-check: answers without the engine.
 *
 * `cmd`/`len` is the Bash `tool_input.command` (UTF-8, not NUL-terminated);
 * `cwd_utf8` is the call's cwd. Returns 1 and appends one complete
 * `hookSpecificOutput` envelope (an `updatedInput` carrying a `git grep`
 * command, plus the pinned rewrite note) to `out` when the command is in the
 * simple git-grep-mappable subset AND `cwd_utf8` holds `.git`; returns 0 with
 * `out` untouched for every other shape (the caller then relays to the engine
 * or falls through loudly), and -1 on allocation failure. Pure: one `.git`
 * stat, no walk, no spawn, no advisory.
 *
 * Source of truth is `bash_guards/rewrite_repo_root_search.py`; the shape table
 * `bash_guards/tests/fixtures/repo_root_search_shapes.json` (rows with
 * `door_ports` true) is read by this function's selftest and by the Python
 * leg tests, and a parity test fails on drift. */
int door_repo_root_search_precheck(const char *cmd, size_t len, const char *cwd_utf8, buf_t *out);


/* Why a hook-mode guard did not run; one plain message per kind. */
enum {
    DOOR_FAIL_OTHER = 0,
    DOOR_FAIL_NOT_GIT,
    DOOR_FAIL_NOT_FOUND,
    DOOR_FAIL_BROKEN,
    DOOR_FAIL_TIMEOUT,
    DOOR_FAIL_TOKEN_SKEW,
    DOOR_FAIL_COUNT
};

/* Caller-supplied facts for a failure envelope; every member optional. `repeat`: the same cause
 * already showed this session, so the message is one short line. `where`: the engine root the door
 * looked in. `log_path`: the door-fail-open.log that holds the raw detail. `no_role`: this was the call that brings
 * a session its role text. */
typedef struct {
    int repeat;
    const char *where;
    const char *log_path;
    int no_role;
} door_fail_note_t;

/* 1 for the events whose additionalContext starts a new model turn (Stop, SubagentStop). The
 * Python twin is `warm/hook_http.py :: _CONTINUATION_EVENTS`; hook-run.py inlines it. */
int door_hook_event_continues(const char *event_name);

/* The kind a failure `detail` fits (DOOR_FAIL_*); DOOR_FAIL_OTHER when none, never a false cause. */
int door_hook_failure_kind(const char *detail);
const char *door_hook_failure_kind_name(int kind);

/* Env vars that mark a process started by our test harness: pytest sets the first while a test runs,
 * the suite's conftest.py sets the second for its whole run. Both are inherited. */
#define DOOR_TEST_ENV_CURRENT "PYTEST_CURRENT_TEST"
#define DOOR_TEST_ENV_SUITE "COORDINATOR_PYTEST_ALLOW_UNSTAMPED_DISPATCH"

/* A fail-open line's "op=O mode=M test=T". mode: "hook" (a safety hook), "relay" (the status line; no
 * guard is involved) or "cli". `op` is the hook op, else the entrypoint's name; NULL or "" reads "-". */
void door_log_op_fields(char *dst, size_t cap, const char *op, int hook_mode, int relay_mode, int under_test);

/* `payload`'s session_id reduced to [A-Za-z0-9_-] (max cap-1 chars) in `dst`; "" when absent. */
void door_hook_session_token(const char *payload, size_t len, char *dst, size_t cap);

/* 1 when the log `tail` already holds more lines for (`session`, `kind`) than this process wrote
 * (`logged_by_this_run`), i.e. the cause already showed once this session. 0 when `session` is empty. */
int door_hook_failure_repeats(const char *tail, size_t len, const char *session, int kind,
                              int logged_by_this_run);

/* Copies `src` to `dst` (cap bytes, NUL-terminated) with newlines written as \n so a log line stays
 * one line; the rest is kept whole. Returns the bytes written. */
size_t door_log_oneline(char *dst, size_t cap, const char *src);

/* Hook-mode pass when a guard could not run: ONE output line. The systemMessage names one cause in
 * plain words and never carries `reason`; the model-facing additionalContext (not for SessionEnd,
 * Stop or SubagentStop) may carry `reason`, never the routing-key text. `note` may be NULL. */
int build_hook_pass_loudly_envelope(buf_t *out, const char *reason, const char *event_name,
                                    const door_fail_note_t *note);

/* Hook-mode allow when the engine failed (worker_died, no answer in time) and the command is not
 * irreversible: ONE output line, same shape as the pass-loudly envelope with "command allowed".
 * Never carries a permissionDecision. `detail` is JSON-escaped; NULL/empty reads "no detail". */
int build_hook_engine_failure_allow_envelope(buf_t *out, const char *detail, const char *event_name,
                                             const door_fail_note_t *note);

/* Hook-mode answer after the ask was written to the spool: names `spool_id`. On PreToolUse it is
 * a deny ("coordinator: SPOOLED as <id>...") so the engine-ask stub never runs after a spool; the
 * authority is the registered `submit-engine-ask` guard class in coordinator_core/deny_registry.py.
 * Other events keep the systemMessage/additionalContext shape with no permissionDecision. */
int build_hook_spooled_envelope(buf_t *out, const char *spool_id, const char *event_name);


int build_hook_deny_envelope(buf_t *out, const char *reason);

/* 1 when `payload` is a PreToolUse Bash or PowerShell call whose `tool_input.command`
 * has a segment running an irreversible-external verb (`door_irreversible_command_shapes`
 * in door_core.c); 0 for anything else, including an unparseable payload. */
int door_payload_is_irreversible(const char *payload, size_t plen);

/* 1 when `payload` (a Bash or PowerShell PreToolUse call) hits a deny case of
 * block-empty-source-push, block-worktree-creation, guard-uncapped-pytest-plugin, destructive-rm or runaway-find
 * (`door_native_guard_rows` in door_core.c); `reason` (when `rcap` > 0) is then the
 * deny text naming the guard, else "". 0 for an allow, an unparseable payload, a
 * non-command tool, or an override the guard honours. No allocation beyond the
 * command's own tokens, no spawn; only the `destructive-rm` row looks at file attributes. */
int door_native_guard_verdict(const char *payload, size_t plen, char *reason, size_t rcap);

/* The `destructive-rm` and `runaway-find` rows alone, for a call the engine took and never answered: 1 with the deny text
 * when the payload recursively deletes a drive root, home, the settings home, a repository or a folder
 * holding one. Reads env and a few file attributes; no spawn, no directory listing. */
int door_protected_delete_verdict(const char *payload, size_t plen, char *reason, size_t rcap);

/* For a call the engine took and gave no verdict on in time: 1 when a PreToolUse Bash or PowerShell command runs
 * one of the git forms that destroy uncommitted work (`wl_git`) or recursively deletes something in a git repository or a bare one,
 * 2 when it passes and is only counted, by an override or, for the git forms, as _PROGRAM_LOST, else 0. `why` is a DOOR_NO_VERDICT_*. `form`
 * receives the command's name, `text` the refusal. For a delete it looks at file attributes and the machine registry;
 * no spawn. */
#define DOOR_WORK_LOSS_REFUSAL "The guard gave no verdict in time; this can destroy uncommitted work. Run it again."
#define DOOR_WORK_LOSS_WORKER_LOST     "The guard's worker stopped before it gave a verdict; this can destroy uncommitted work. Run it again."
#define DOOR_DELETE_REFUSAL \
    "The guard gave no verdict in time on '%.300s', which is inside a git repository; untracked files there cannot be " \
    "restored. Run it again. If you named many folders, name fewer per command."
#define DOOR_DELETE_WORKER_LOST \
    "The guard's worker stopped before it gave a verdict on '%.300s', which is inside a git repository; untracked files " \
    "there cannot be restored. Run it again."
#define DOOR_BARE_REFUSAL \
    "The guard gave no verdict in time on '%.300s', which holds the history of a git repository; it cannot be restored. " \
    "Run it again."
#define DOOR_BARE_WORKER_LOST \
    "The guard's worker stopped before it gave a verdict on '%.300s', which holds the history of a git repository; it cannot " \
    "be restored. Run it again."
#define DOOR_WORK_LOSS_TEXT 640
#define DOOR_DELETE_TOO_LONG "No guard is running, and a command this long cannot be checked. Please run its delete on its own."
#define DOOR_DELETE_UNVERIFIED "No guard is running, and the target of this recursive delete cannot be verified. Please write the path out."
/* For a call no judge can answer: 1 when a recursive delete names its target through a variable, a substitution or a pipe and
 * the target is protected or cannot be told from the command alone, 2 when COORDINATOR_ALLOW_RM allows it, else 0. */
int door_unverified_delete(const char *payload, size_t plen, char *text, size_t tcap);
int door_work_loss_without_verdict(const char *payload, size_t plen, int why, char *form, size_t cap,
                                   char *text, size_t tcap);

/* Why a question has no verdict: its budget ran out or every worker was busy, its worker died, or neither a server, the
 * native program nor Python could judge it. `door_error_no_verdict` answers for a delivered one where asking again can
 * get a verdict, and 0 for any other engine error: that is a break, and a retry would meet it again. */
enum { DOOR_NO_VERDICT_LATE = 1, DOOR_NO_VERDICT_WORKER_LOST = 2, DOOR_NO_VERDICT_PROGRAM_LOST = 3 };
/* Only the start of the cold helper's systemMessage counts. A real denial always stands. */
int door_cold_reply_unjudged(const buf_t *out);
/* 1 for an answer to a call that needs a verdict when it is no whole JSON object of a form the host knows: the host
 * ignores such a text, a refusal in it too. */
int door_reply_refuses(const char *answer, size_t len);
int door_reply_is_unreadable(const char *op, const char *payload, size_t plen, const char *answer, size_t len);
enum { DOOR_COLD_OTHER, DOOR_COLD_LATE, DOOR_COLD_WARN, DOOR_COLD_DENY };
int door_cold_guard_action(const char *op, const char *payload, size_t len, int named, int late, int reached,
                           const char *cause, char *message, size_t cap);
/* In a refusal by `door_cold_guard_action`: the command that puts the native program back, in place of "Reinstall the engine". */
void door_name_repair(char *message, size_t cap, const char *engine, const char *program);
int door_error_no_verdict(long code, const char *detail);

/* 1 when a hook reply's stdout carries the "coordinator: guard did not run" note of hook-run.py or
 * hook_http.py. A caller only judges the delete natively on it, so a false match never loosens a verdict. */
int door_reply_says_guard_did_not_run(const char *out, size_t len);


/* 0 when no leg named in `legs` (a comma list of production-only leg names) could act on `payload`
 * (rows: `door_leg_rules` in door_core.c); 1 otherwise, and on any doubt: an empty, truncated or
 * non-object payload, a payload over DOOR_STDIN_MAX_BYTES, a missing or non-string event, tool or
 * judged field, an unknown leg, no memory. Reads env and, for the EM and split-directory probes, a few
 * files; spawns nothing and never touches an engine. */
int door_when_applies(const char *legs, const char *payload, size_t len);

/* The file access a caller's conditions file needs; door.c and door_posix.c supply it. Paths are
 * UTF-8. */
typedef struct {
    int (*kind)(const char *path); /* 2 directory, 1 other, 0 plainly not found, -1 doubt */
    int (*read)(const char *path, size_t cap, buf_t *out); /* 1 the whole regular file was appended */
    int (*find)(const char *dir, const char *pattern); /* 1 an entry matches, 0 none, -1 doubt */
} door_files_t;

/* door_when_applies with `@<path>` legs answered from the JSON conditions file at `path`, the root
 * being `project_dir` (else the payload's cwd) and its parents. With `files` NULL such a leg is unknown. */
int door_when_applies_with(const char *legs, const char *payload, size_t len, const char *project_dir,
                           const door_files_t *files);

/* 1 when file `name` matches `pattern`, `*` matching any run of characters, ASCII case ignored. */
int door_name_matches(const char *pattern, const char *name);

/* Same match as door_payload_is_irreversible; on a match `dst` (when `cap` > 0) receives the
 * command with control characters as spaces, cut with a trailing "..." when it does not fit.
 * `dst` is "" on no match. */
int door_payload_irreversible_command(const char *payload, size_t plen, char *dst, size_t cap);

/* The warning for such a command allowed without a verdict (a guard that cannot run allows and
 * says so); `detail` is why no verdict arrived, `command` the unchecked command. */
void door_irreversible_unchecked_reason(char *dst, size_t cap, const char *detail, const char *command);


#define JSONRPC_PARSE_ERROR (-32700)
#define JSONRPC_INVALID_REQUEST (-32600)
#define JSONRPC_METHOD_NOT_FOUND (-32601)
#define JSONRPC_ENGINE_SKEW (-32002)
#define JSONRPC_UNTRUSTED_CALLER (-32003)
#define JSONRPC_UNSTAMPED_ENGINE_ROOT (-32005)
#define JSONRPC_OP_SUSPENDED (-32006)
#define JSONRPC_ENTRYPOINT_NOT_WARM_LOADABLE (-32007)
#define JSONRPC_SETTINGS_HOME_MISMATCH (-32008)
/* Mirrors `coordinator_core.ipc.POOL_NOT_STARTED_ERROR`. */
#define JSONRPC_POOL_NOT_STARTED (-32010)
/* Mirrors `coordinator_core.warm.client.ENGINE_TOKEN_SKEW`: the server answered before dispatch
 * because the client token derives from a different identity record. */
#define JSONRPC_ENGINE_TOKEN_SKEW (-32011)
/* Mirrors `coordinator_core.warm.client.WARM_DISPATCH_INDETERMINATE` --
 * same code, same meaning ("delivered, no usable answer, do not re-run"). */
#define JSONRPC_WARM_DISPATCH_INDETERMINATE (-32004)

/* True iff `code` is a JSON-RPC error the door can PROVE fired before the
 * server ever invoked an op handler -- i.e. the delivered request
 * demonstrably had no chance to mutate anything, so falling through and
 * re-running it cold cannot double-execute it. Sources, read from
 * `coordinator_core/ipc.py` and `warm/server.py`:
 *
 *   -32700 PARSE_ERROR / -32600 INVALID_REQUEST: raised by
 *     `server.py::_parse_frame`, which runs BEFORE `dispatch()` is ever
 *     called.
 *   -32601 METHOD_NOT_FOUND: `ipc.py`'s registry-miss branch returns
 *     immediately on `get_op_handler(method) is None` -- no handler was
 *     looked up, let alone invoked.
 *   -32002 ENGINE_SKEW: `skew.evict_on_skew` responds and closes the
 *     listener BEFORE any dispatch.
 *   -32003 UNTRUSTED_CALLER_ERROR: `server.py::_serve_line` returns at its
 *     `if client_token is None:` branch, strictly before any dispatch. A
 *     correctly-built door never produces this; it is handled anyway,
 *     because "our own caller can't trigger this" is not the same claim as
 *     "no caller can".
 *   -32005 UNSTAMPED_ENGINE_ROOT_ERROR: `ipc.py::dispatch_message`'s stamp
 *     gate is that function's FIRST statement -- earlier than the
 *     `import time`, any telemetry, or the `await _dispatch_message_impl`
 *     that would eventually raise -32601 or -32006. A failed stamp check
 *     returns `_unstamped_dispatch_refusal(...)` immediately, so this is
 *     strictly stronger proof of non-dispatch than either code already on
 *     this list. `dispatch_message`'s own docstring states a refused
 *     dispatch never ran and gets no telemetry row -- "those measure real
 *     invocations, and a refusal is not one."
 *
 *     ADDED 2026-08-22. Before this entry, the door converted a real -32005
 *     into its own -32004 envelope: an operator was told "the op may have
 *     COMPLETED, reconcile against real state" about a request that
 *     provably never reached a handler, while the remediation the server
 *     actually sent ("dispatch via coordinator-invoke, or pass
 *     --allow-unstamped-dispatch") never reached them. Falling through
 *     re-runs it cold, where the same stamp gate answers correctly.
 *
 *   -32006 OP_SUSPENDED_ERROR: `ipc.py::_dispatch_message_impl` returns on
 *     `op_budget_suspension.is_suspended(method)` immediately BEFORE the
 *     registry lookup that produces -32601 -- so it is strictly stronger
 *     proof of non-dispatch than a code already on this list, reached one
 *     branch earlier in the same function.
 *
 *     ADDED 2026-08-21, MEASURED NOT ASSUMED. Serving a real -32006 to the
 *     real binary showed the door discarding the server's refusal envelope
 *     and emitting its own -32004 instead: an operator whose
 *     `ceremony.scoped_git_commit` was refused before anything ran was told
 *     "the op may have COMPLETED, reconcile against real state" -- the most
 *     alarming sentence this door can produce, about the op where a false
 *     "maybe it committed" costs the most to unwind, while the actual
 *     reason (suspended, and the bar to reinstate it) never reached them at
 *     all. Falling through re-runs it cold, where the SAME refusal fires
 *     from the same shared `_dispatch_message_impl` and the real message
 *     reaches the operator.
 *
 *   -32007 ENTRYPOINT_NOT_WARM_LOADABLE_ERROR: `ops/invoke_from_argv.py ::
 *     _resolve_entrypoint_script` raises `EntrypointNotWarmLoadableError` on
 *     its FIRST statement -- an allowlist membership test -- strictly before
 *     `_load_entrypoint_main` imports the target module body and before that
 *     CLI's own `main(argv)` is called. No module body was executed, so
 *     nothing could have mutated; this is proof of non-dispatch of the same
 *     class as -32601, one layer in.
 *
 *     ADDED 2026-08-29 (PM ruling: one native entrypoint per platform, and
 *     that entrypoint is the door). This entry is what makes the ruling
 *     implementable. The warm-load allowlist answers "may this CLI's module
 *     body be imported into the shared ~50-session server?" -- an
 *     OPTIMIZATION question. Without this code its refusal arrived as a
 *     blanket -32603, which `is_provably_undispatched` rightly rejects, so
 *     the door emitted -32004 and the invocation FAILED rather than running
 *     cold. A non-allowlisted name therefore could not use the door at all,
 *     and the generator kept it on a `.cmd` + interpreter trampoline -- the
 *     ~46ms-per-call second entrypoint the ruling deletes. With -32007 the
 *     allowlist stops doubling as an entrypoint-existence boundary: every
 *     `coordinator/bin` name carries the one native image, warm-serves when
 *     vetted, and falls through to its own cold CLI when not.
 *
 *     NOTE the deliberate asymmetry inside that same resolver: a MISSING
 *     `coordinator/bin/<name>.py` keeps raising a plain `ValueError`/-32603
 *     and is NOT fall-through-able. That is a broken install rather than a
 *     warm-loadability verdict, and spending an interpreter start to
 *     rediscover the same absence buys nothing.
 *
 *   -32008 SETTINGS_HOME_MISMATCH: `warm/server.py :: _run_dispatch` compares
 *     the request's carried `_settings_home` claim against its own resolution,
 *     gated on `isolated == False`, strictly BEFORE it opens per-request state
 *     or calls a handler. No handler was reached, so nothing could have
 *     mutated -- the same class of proof as -32002, and for the same
 *     structural reason: the refusing branch and the dispatching branch are
 *     the two arms of one `if` in one function. (Moved here from
 *     `_serve_line` by docs/plans/2026-08-31-the-settings-home-crosses-the-
 *     warm-boundary.md § C2, so the same guarantee also covers the
 *     `BrokenProcessPool` fallback and the default `dispatch=` leg, neither
 *     of which `_serve_line`'s prior placement reached.)
 *
 *     THIS ONE IS ALSO THE CORRECTIVE ACTION, not merely a safe abandon.
 *     The server refuses because it resolved its settings home once, at
 *     spawn time, and cannot serve the home this caller named. The cold leg
 *     runs `coordinator_core.invoke` in THIS process's own environment,
 *     where `settings_home()` resolves exactly the home the caller named --
 *     so falling through does not just avoid a wrong answer, it produces
 *     the right one. A 0 here would instead emit -32004 and fail the
 *     invocation outright, which is the worse of the two available
 *     answers and the one this row exists to prevent.
 *     Backlog: state/bug-backlog/2026-08-29-the-warm-server-answers-against-
 *     its-spaw-f1bcc4154ca4.yaml (P0).
 *
 * DELIBERATELY EXCLUDES -32602 INVALID_PARAMS: `ipc.py`'s
 * `_handler_exception_error` ALSO emits it for a
 * `CallerFacingValidationError` raised from INSIDE a handler already
 * running, so it does not prove non-execution. DELIBERATELY EXCLUDES
 * -32603 INTERNAL_ERROR for the same reason -- it is the catch-all for an
 * exception that escaped a handler already in flight.
 *
 * `_op_may_mutate` (`warm/client.py`) is NOT available here and could not
 * be applied even if it were: the door never parses the method name out of
 * its own request, so it cannot look an op up in that table. This function
 * is the door's entire safety net for the distinction, and stays
 * conservative on every code it does not positively recognise. */
int is_provably_undispatched(long code);

/* invariant: -32010 is relayed, never in `is_provably_undispatched` -- that
 * predicate cold re-runs, one engine start per refused op on a saturated box. */
int door_relays_server_error(long code);

/* Builds the `-32004` "warm dispatch indeterminate" envelope into `out`
 * (which the caller must `buf_init` first), appending a trailing newline.
 * Returns 1 on success.
 *
 * THE INVARIANT THIS EXISTS TO HOLD -- mirrors
 * `warm.client._try_warm_dispatch_inner`: once a request has been fully
 * WRITTEN to the transport, the server may already be executing it, and
 * re-running it cold through the Python fallback can DOUBLE-EXECUTE a
 * mutation. 2026-08-19 incident: a `git commit` outran a client deadline,
 * the client went cold, the cold engine committed nothing (paths were
 * already committed by the warm server, still finishing), and the operator
 * was told "no commit landed" about a commit that existed, under a
 * different Commit-Token because the second execution minted its own.
 *
 * Writing the bytes is the platform file's job (a HANDLE on Windows, fd 1
 * on POSIX); building them is not, so the operator-facing text cannot
 * drift between the two doors. */
int build_indeterminate_envelope(buf_t *out, const char *detail);

/* The -32004 message text before its parenthesised detail. No character needs JSON escaping, so
 * an async-signal-safe writer can emit it verbatim. */
#define DOOR_INDETERMINATE_PREFIX \
    "warm dispatch indeterminate: door delivered this request to the " \
    "warm engine and did not get back a response it could prove was " \
    "safe to re-run. The op may have COMPLETED. Reconcile against " \
    "real state before re-running; the door will not re-execute a " \
    "delivered request. To tell whether it landed: for a commit, run " \
    "`git log -1 -- <path>` and `git status` and look for your commit; " \
    "for any other op, call warm.request_status. ("

/* Whole-call bounds, seconds. CALL covers every leg before a cold child exists; COLD_CHILD
 * applies only to explicitly short cold routes.
 * GRACE is the SIGTERM-to-SIGKILL interval on expiry. A test build overrides them from the
 * environment (door_posix.c, DOOR_TEST_BUILD only). */
#define DOOR_CALL_DEADLINE_S 60
#define DOOR_COLD_CHILD_DEADLINE_S 600
#define DOOR_COLD_CHILD_TERM_GRACE_S 5
#define DOOR_DEADLINE_EXIT_CODE 124

/* 1 when `basename` is a candidate for a short cold route, as declared in door_core.c. */
int door_basename_is_short_running(const char *basename);

/* Consult the first argument passed to the cold Python entrypoint. Hook run mode can execute
 * a configured command, and invoke dispatches arbitrary ops. */
static inline int door_cold_route_is_short(const char *basename, int argc, const char *arg) {
    if (!arg || !door_basename_is_short_running(basename)) return 0;
    if (strcmp(basename, "coordinator-invoke") == 0) {
        return argc == 2 && strcmp(arg, "ping") == 0;
    }
    return strcmp(basename, "coordinator-ceremony-hook") == 0 &&
           strcmp(arg, "--check") == 0;
}

/* Hook-mode read bounds shared by both twins. PROBE is the first-line wait that answers "is the
 * engine still there"; LIVE is the total bound for an engine that is connected and alive but has
 * not yet answered (under the DoE hooks.json 15s hook timeout). Also the submit-ask total bound. */
#define DOOR_HOOK_PROBE_MS 500
#define DOOR_HOOK_LIVE_READ_MS 8000

#define DOOR_HOOK_OP_SUBMIT_ASK "hooks.submit_engine_ask"
#define DOOR_HOOK_OP_SUBMIT_BUG_BLITZ "hooks.submit_bug_blitz"

enum { DOOR_SUBMISSION_NONE = 0, DOOR_SUBMISSION_ASK = 1, DOOR_SUBMISSION_BUG_BLITZ = 2 };

/* Which submission a hook payload is, whatever op carries it: a PreToolUse Workflow call whose
 * tool_input.name is "engine-ask" or "bug-blitz", bare or after a "<plugin>:" prefix. tool_input
 * may be an object or a JSON string. Mirrors `preuse_workflow_dispatch._submission_op`. */
int door_submission_kind(const char *payload, size_t len);

/* 1 when `op` is a removed hook op (RETIRED_HOOK_OPS): the door answers it with nothing and dials
 * no engine, unless the payload is a submission. 0 for every other op and for NULL. Pure. */
int door_hook_op_is_retired(const char *op);

/* 1 when `op` is retired and the payload is no submission, or `op` only stood beside the op that takes
 * the submission (RETIRED_BESIDE_SUBMIT). `submission_kind` is a DOOR_SUBMISSION_* value. Pure. */
int door_hook_op_is_silent(const char *op, int submission_kind);

/* 1 for the hook ops that mint and emit a run in-line (hooks.submit_engine_ask,
 * hooks.submit_bug_blitz); 0 for every other op and for NULL. Pure; no I/O. */
int door_hook_op_is_submit(const char *op);

/* First-read bound in ms for a hook op: LIVE for a submit op (in-line work), PROBE for every
 * other op. Pure; no I/O. */
int door_hook_first_read_ms(const char *op);

/* Called once the first read expired with no line. Returns the ADDITIONAL ms to keep reading, or
 * 0 = fail open now. Guard ops extend (LIVE - PROBE) only while the peer is still open (no EOF,
 * no read error) AND the engine pid answers; a dead or hung-closed engine returns 0. The submit
 * op returns 0: its first read is already LIVE. Pure; the twins supply the two platform probes. */
int door_hook_read_plan(const char *op, int peer_open, int engine_alive);

/* A server that puts `"signs": true` beside its pid in `<svc_dir>/warm.json` answers a request that carries
 * `_sign` with one space as soon as it has read it, before the work and before the line. No such byte in time
 * means that the server stands still, however alive its process looks.
 * DROP: the call may be judged twice (door_hook_call_is_only_judged), so somebody else is asked early, and a
 *       server that cannot deliver its sign any more does nothing.
 * KEEP: nobody else is asked. A server that wakes later still does the work. */
#define DOOR_CRUMB_NAME "warm.json"
#define DOOR_HOOK_SIGN_DROP_MS 300
#define DOOR_HOOK_SIGN_KEEP_MS 1500

/* 1 when `crumb` was written by the server with this pid and says that it signs. */
int door_server_signs(const char *crumb, size_t len, unsigned long pid);

/* How long to wait for the sign, or 0 for a call that asks for none: a submission waits as ever. */
int door_hook_sign_ms(const char *op, const char *payload, size_t plen, int submission_kind);

/* The member of the request that asks for it, for what door_hook_sign_ms gave. */
const char *door_hook_sign_member(int sign_ms);

/* `coordinator-invoke --wait CONDITION... [--for SECONDS]`: one process for a whole wait, in place of a shell
 * loop that starts a `sleep` and a test program every round. It dials no engine. Ends with the first condition
 * that holds. `args` begins after `--wait`. Returns 0 held, 1 time over, 2 bad arguments, 3 a `--pid` that was
 * not running at the start. */
#define DOOR_WAIT_ARG "--wait"
#define DOOR_WAIT_NAME "coordinator-invoke"
typedef struct {
    void *ctx;
    /* NULL: not there; never blocks a rename or delete. `identity` tells one file from another under its name. */
    FILE *(*open_read)(void *ctx, const char *path, unsigned long long identity[2]);
    /* 1 yes, 0 no, -1 cannot be told; `follow` asks for what a link leads to, else for the link itself. */
    int (*exists)(void *ctx, const char *path, int follow);
    int (*running)(void *ctx, unsigned long pid);     /* 1 yes, 0 no, -1 cannot be told */
    long long (*now_ms)(void *ctx);
    void (*pause)(void *ctx, int ms);
    void (*say)(void *ctx, int is_error, const char *line);
} door_wait_host_t;
int door_wait(int argc, const char *const *args, const door_wait_host_t *host);

#endif /* DOOR_CORE_H */
