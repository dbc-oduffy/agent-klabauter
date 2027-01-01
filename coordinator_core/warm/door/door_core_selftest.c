/*
 * door_core_selftest.c -- a self-checking exercise of door_core.c's entire
 * exported surface. `make selftest && ./door_core_selftest`.
 *
 * WHY THIS EXISTS, AND WHY IT IS C RATHER THAN PYTEST. `door_posix.c` was
 * authored on a machine that cannot compile or run it, so the first thing a
 * Mac user needs is not the door -- it is a way to find out whether the
 * SHARED CORE, the half carrying the SHA-1 that must match Python's and the
 * safety classification that decides whether a delivered request may be
 * re-run, behaves identically on their toolchain. That question is about
 * compiled C on their box, so the check has to be compiled C on their box.
 * It needs no server, no engine, no Python, and no network: run it before
 * anything else, and if it fails, stop -- nothing downstream can be trusted.
 *
 * SELF-CHECKING, not eyeball-checking. Every expectation below is asserted
 * against a literal. The SHA-1 vectors are the published ones for
 * SHA1("") and SHA1("abc") truncated to 16 hex chars exactly as
 * `hashlib.sha1(...).hexdigest()[:16]` does -- so a passing run proves the
 * byte-identity property `warm/skew.py :: compute_client_token` and
 * `warm/election.py :: pipe_name` depend on, without needing a Python
 * interpreter present to compare against.
 *
 * Exit 0 = every check passed. Exit 1 = at least one failed, with the
 * failing check named on stdout.
 */

#define _DEFAULT_SOURCE
#define _DARWIN_C_SOURCE
#include "door_core.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#ifndef _WIN32
#include <unistd.h>
#else
#include <fcntl.h>
#include <io.h>
#endif

static int failures = 0;
static int checks = 0;

static void check_str(const char *what, const char *got, const char *want) {
    checks++;
    if (strcmp(got, want) != 0) {
        failures++;
        printf("FAIL %-32s got %s want %s\n", what, got, want);
    }
}

static void check_int(const char *what, long got, long want) {
    checks++;
    if (got != want) {
        failures++;
        printf("FAIL %-32s got %ld want %ld\n", what, got, want);
    }
}

static void check_hash(const char *what, const char *data, const char *want) {
    char out[17];
    sha1_hex16((const unsigned char *)data, strlen(data), out);
    check_str(what, out, want);
}


static void check_envelope(const char *what, const char *json,
                           int want_success, int want_have_error,
                           long want_code, long want_exit,
                           const char *want_stdout) {
    result_fields_t rf;
    int have_error = 0;
    long code = 0;
    int ok = parse_response_envelope(json, strlen(json), &rf, &have_error, &code);

    char label[128];
    snprintf(label, sizeof(label), "%s/success", what);
    check_int(label, ok, want_success);
    snprintf(label, sizeof(label), "%s/have_error", what);
    check_int(label, have_error, want_have_error);
    if (want_have_error) {
        snprintf(label, sizeof(label), "%s/code", what);
        check_int(label, code, want_code);
    }
    if (want_success) {
        snprintf(label, sizeof(label), "%s/exit_code", what);
        check_int(label, rf.exit_code, want_exit);
        snprintf(label, sizeof(label), "%s/stdout", what);
        checks++;
        if (rf.stdout_buf.len != strlen(want_stdout) ||
            memcmp(rf.stdout_buf.data, want_stdout, rf.stdout_buf.len) != 0) {
            failures++;
            printf("FAIL %-32s got %.*s want %s\n", label,
                   (int)rf.stdout_buf.len, rf.stdout_buf.data, want_stdout);
        }
    }
    
    free(rf.stdout_buf.data);
    free(rf.stderr_buf.data);
}

static void check_result_state(const char *what, const char *json, const char *want) {
    result_fields_t rf;
    int have_error = 0;
    long code = 0;
    parse_response_envelope(json, strlen(json), &rf, &have_error, &code);
    check_str(what, rf.state, want);
    free(rf.stdout_buf.data);
    free(rf.stderr_buf.data);
}

/* Not in door_core.h (outside this change's footprint); defined in door_core.c. */
int door_repo_root_search_precheck_payload(const char *payload, size_t plen, buf_t *out);

/* `--precheck <cwd>`: reads a Bash command from stdin, prints `0` or `1` plus the envelope.
 * `--precheck-payload`: the same for a whole PreToolUse payload. Driven by
 * test_hook_mode_repo_root_precheck.py over the shared shape fixture. */
static int run_precheck_mode(int payload_mode, const char *cwd) {
    buf_t in, out;
    if (!buf_init(&in, 1024) || !buf_init(&out, 1024)) return 2;
    char chunk[1024];
    size_t got;
    while ((got = fread(chunk, 1, sizeof(chunk), stdin)) > 0) {
        if (!buf_append(&in, chunk, got)) return 2;
    }
    int r = payload_mode ? door_repo_root_search_precheck_payload(in.data, in.len, &out)
                         : door_repo_root_search_precheck(in.data, in.len, cwd, &out);
    printf("%d\n", r);
    if (r == 1) fwrite(out.data, 1, out.len, stdout);
    return r < 0 ? 2 : 0;
}

/* `--native-guard`: reads a whole PreToolUse payload from stdin, prints `0`/`1` and the reason. */
static int run_native_guard_mode(void) {
    buf_t in;
    if (!buf_init(&in, 1024)) return 2;
    char chunk[1024], reason[512];
    size_t got;
    while ((got = fread(chunk, 1, sizeof(chunk), stdin)) > 0) {
        if (!buf_append(&in, chunk, got)) return 2;
    }
    int r = door_native_guard_verdict(in.data, in.len, reason, sizeof reason);
    printf("%d\n%s\n", r, reason);
    free(in.data);
    return 0;
}

/* `--work-loss`: payloads from stdin, one per line; prints `<state> <form>` for each, for a delete a tab and the refusal behind it. */
static int run_work_loss_mode(void) {
    static char line[1 << 18];
    while (fgets(line, sizeof line, stdin)) {
        char form[32], text[DOOR_WORK_LOSS_TEXT];
        int r = door_work_loss_without_verdict(line, strlen(line), DOOR_NO_VERDICT_LATE, form, sizeof form, text, sizeof text);
        printf("%d %s%s%s\n", r, form, strcmp(form, "recursive delete") ? "" : "\t", strcmp(form, "recursive delete") ? "" : text);
    }
    return 0;
}

/* `--when-applies <legs>`: reads a whole payload from stdin, prints `0`/`1`. */
static int run_when_applies_mode(const char *legs) {
    buf_t in;
    if (!buf_init(&in, 1024)) return 2;
    char chunk[1024];
    size_t got;
    while ((got = fread(chunk, 1, sizeof(chunk), stdin)) > 0) {
        if (!buf_append(&in, chunk, got)) return 2;
    }
    printf("%d\n", door_when_applies(legs, in.data, in.len));
    free(in.data);
    return 0;
}

/* A one-file fake for door_files_t: "c.json" holds g_conditions, everything else is absent. */
static const char *g_conditions = "";

static int fake_kind(const char *path) { return strcmp(path, "c.json") == 0 ? 1 : 0; }

static int fake_read(const char *path, size_t cap, buf_t *out) {
    (void)path;
    return strlen(g_conditions) <= cap && buf_append(out, g_conditions, strlen(g_conditions));
}

static int fake_find(const char *dir, const char *pattern) {
    (void)dir; (void)pattern;
    return 0;
}

static void check_conditions(const char *label, const char *conditions, int want) {
    static const door_files_t files = { fake_kind, fake_read, fake_find };
    static const char payload[] = "{\"tool_name\":\"Bash\",\"tool_input\":{\"command\":\"ls\"}}";
    char name[160];
    snprintf(name, sizeof name, "conditions/%s", label);
    g_conditions = conditions;
    check_int(name, door_when_applies_with("@c.json", payload, sizeof payload - 1, NULL, &files), want);
}

/* One door_when_applies case on a payload that needs no file state. */
static void check_applies(const char *label, const char *legs, const char *payload, int want) {
    char name[160];
    snprintf(name, sizeof name, "applies/%s", label);
    check_int(name, door_when_applies(legs, payload, strlen(payload)), want);
}

static void check_applies_bash(const char *legs, const char *cmd, int want) {
    char payload[1024], label[160];
    snprintf(payload, sizeof payload,
             "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Bash\",\"tool_input\":{\"command\":\"%s\"}}", cmd);
    snprintf(label, sizeof label, "%.40s/%.100s", legs, cmd);
    check_applies(label, legs, payload, want);
}

/* One native-guard case: `cmd` is JSON-escaped by the caller; `tool` Bash or PowerShell. */
static void check_native(const char *tool, const char *cmd, int want) {
    char payload[1024], reason[512], label[160];
    snprintf(payload, sizeof payload,
             "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"%s\",\"tool_input\":{\"command\":\"%s\"}}",
             tool, cmd);
    snprintf(label, sizeof label, "native/%s/%.100s", tool, cmd);
    int got = door_native_guard_verdict(payload, strlen(payload), reason, sizeof reason);
    check_int(label, got, want);
    if (want) check_int("native/reason_names_guard", strstr(reason, "BLOCKED by ") != NULL, 1);
    else check_int("native/allow_reason_empty", reason[0] == '\0', 1);
}

/* `cmd` is JSON-escaped by the caller. */
static void check_work_loss(const char *tool, const char *cmd, const char *env, int want) {
    char payload[1024], label[160];
    snprintf(payload, sizeof payload,
             "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"%s\",%s\"tool_input\":{\"command\":\"%s\"}}", tool, env, cmd);
    snprintf(label, sizeof label, "work-loss/%s/%.60s%.80s", tool, env, cmd);
    check_int(label, door_work_loss_without_verdict(payload, strlen(payload), DOOR_NO_VERDICT_LATE, NULL, 0, NULL, 0), want);
}

static void print_hex(const char *label, const char *data, size_t len) {
    printf(" %s=", label);
    for (size_t i = 0; i < len; i++) printf("%02x", (unsigned char)data[i]);
}

/* Per stdin line: a request is parsed, printed hex-encoded and echoed as an answer; `!<bytes>` is
 * `out` for an answer appended after "keep". */
static int run_serve_lines_mode(void) {
#ifdef _WIN32
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
#endif
    buf_t in;
    char chunk[65536];
    size_t n;
    if (!buf_init(&in, sizeof chunk)) return 1;
    while ((n = fread(chunk, 1, sizeof chunk, stdin)) > 0)
        if (!buf_append(&in, chunk, n)) return 1;
    for (size_t at = 0; at < in.len;) {
        const char *line = in.data + at;
        const char *nl = (const char *)memchr(line, '\n', in.len - at);
        size_t len = nl ? (size_t)(nl - line) : in.len - at;
        at += len + 1;
        buf_t answer;
        if (!buf_init(&answer, 64)) return 1;
        if (len && line[0] == '!') {
            buf_t out = {(char *)line + 1, len - 1, len - 1};
            buf_append_cstr(&answer, "keep");
            int rc = door_serve_answer(&answer, "1", 0, &out, NULL);
            printf("answer %d ", rc);
            fwrite(answer.data, 1, answer.len, stdout);
            printf("\n");
        } else {
            door_serve_request_t req;
            const char *why = "";
            if (!door_serve_parse(line, len, &req, &why)) {
                printf("bad %s|%s\n", why, req.id ? req.id : "-");
            } else {
                printf("ok id=%s argc=%d", req.id, req.argc);
                for (int i = 0; i < req.argc; i++) print_hex("arg", req.argv[i], strlen(req.argv[i]));
                printf(" argv_end=%d stdin_len=%lu", req.argv[req.argc] == NULL, (unsigned long)req.stdin_len);
                if (req.stdin_len <= 4096) print_hex("stdin", req.stdin_data, req.stdin_len);
                printf(" has_env=%d", req.has_env);
                for (size_t i = 0; i < req.envc; i++) {
                    print_hex("name", req.env[i].name, strlen(req.env[i].name));
                    print_hex("value", req.env[i].value, strlen(req.env[i].value));
                }
                if (req.cwd) print_hex("cwd", req.cwd, strlen(req.cwd));
                printf("\n");
                buf_t out = {req.stdin_data, req.stdin_len, req.stdin_len};
                buf_t err = {req.cwd, req.cwd ? strlen(req.cwd) : 0, 0};
                if (!door_serve_answer(&answer, req.id, req.argc, &out, &err)) return 1;
                if (req.stdin_len <= 4096) fwrite(answer.data, 1, answer.len, stdout);
            }
            door_serve_request_free(&req);
        }
        free(answer.data);
    }
    free(in.data);
    return 0;
}

static int read_all_stdin(buf_t *in) {
#ifdef _WIN32
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
#endif
    char chunk[65536];
    size_t n;
    if (!buf_init(in, sizeof chunk)) return 0;
    while ((n = fread(chunk, 1, sizeof chunk, stdin)) > 0)
        if (!buf_append(in, chunk, n)) return 0;
    return buf_append(in, "", 1);
}

static int hex_nibble(char ch) { return ch <= '9' ? ch - '0' : ch - 'a' + 10; }

static int take_hex(const char **at, buf_t *out) {
    const char *p = *at;
    while (*p == ' ') p++;
    if (!buf_init(out, 64)) return 0;
    if (*p == '-') p++;
    while (*p && *p != ' ' && *p != '\n') {
        char byte = (char)(hex_nibble(p[0]) * 16 + hex_nibble(p[1]));
        if (!buf_append(out, &byte, 1)) return 0;
        p += 2;
    }
    *at = p;
    return 1;
}

static void print_part(const door_hook_part_t *part) {
    printf("%ld ", part->code);
    for (size_t i = 0; i < part->out.len; i++) printf("%02x", (unsigned char)part->out.data[i]);
    printf("%s ", part->out.len ? "" : "-");
    for (size_t i = 0; i < part->err.len; i++) printf("%02x", (unsigned char)part->err.data[i]);
    printf("%s\n", part->err.len ? "" : "-");
}

/* stdin: the event name, then one `code hex-out hex-err` line per part, `-` for no bytes. */
static int run_merge_mode(void) {
    buf_t in;
    if (!read_all_stdin(&in)) return 1;
    char *nl = strchr(in.data, '\n');
    if (!nl) return 1;
    *nl = '\0';
    door_hook_part_t parts[16], merged;
    size_t n = 0;
    for (const char *at = nl + 1; *at && n < 16; n++) {
        char *end;
        parts[n].code = strtol(at, &end, 10);
        at = end;
        if (!take_hex(&at, &parts[n].out) || !take_hex(&at, &parts[n].err)) return 1;
        while (*at == '\n') at++;
    }
    if (!door_hook_merge(in.data, parts, n, &merged)) return 1;
    print_part(&merged);
    for (size_t i = 0; i < n; i++) {
        free(parts[i].out.data);
        free(parts[i].err.data);
    }
    free(merged.out.data);
    free(merged.err.data);
    free(in.data);
    return 0;
}

/* stdin: one response envelope. */
static int run_envelope_mode(void) {
    buf_t in;
    if (!read_all_stdin(&in)) return 1;
    result_fields_t rf;
    int have_error = 0;
    long code = 0;
    if (parse_response_envelope(in.data, in.len - 1, &rf, &have_error, &code)) {
        door_hook_part_t part = {rf.exit_code, rf.stdout_buf, rf.stderr_buf};
        printf("ok %d ", rf.queued);
        print_part(&part);
    } else {
        printf("invalid\n");
    }
    free(rf.stdout_buf.data);
    free(rf.stderr_buf.data);
    free(in.data);
    return 0;
}

int main(int argc, char **argv) {
    if (argc >= 2 && strcmp(argv[1], "--merge") == 0) return run_merge_mode();
    if (argc >= 2 && strcmp(argv[1], "--envelope") == 0) return run_envelope_mode();
    if (argc >= 2 && strcmp(argv[1], "--serve-lines") == 0) return run_serve_lines_mode();
    if (argc >= 2 && strcmp(argv[1], "--native-guard") == 0) return run_native_guard_mode();
    if (argc >= 2 && strcmp(argv[1], "--work-loss") == 0) return run_work_loss_mode();
    if (argc >= 3 && strcmp(argv[1], "--when-applies") == 0) return run_when_applies_mode(argv[2]);
    if (argc >= 3 && strcmp(argv[1], "--precheck") == 0) return run_precheck_mode(0, argv[2]);
    if (argc >= 2 && strcmp(argv[1], "--precheck-payload") == 0) return run_precheck_mode(1, NULL);

    check_hash("sha1/empty", "", "da39a3ee5e6b4b0d");
    check_hash("sha1/abc", "abc", "a9993e364706816a");
    
    check_hash("sha1/multiblock",
               "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq",
               "84983e441c3bd26e");
    

    {
        char a[] = "root\n\r \t";
        check_int("trim/mixed_trailing", (long)trim_sidecar_trailing(a, strlen(a)), 4);
        check_str("trim/mixed_trailing_bytes", a, "root");

        char b[] = "root";
        check_int("trim/no_trailing", (long)trim_sidecar_trailing(b, strlen(b)), 4);
        check_str("trim/no_trailing_bytes", b, "root");

        check_result_state("result/state",
                           "{\"result\":{\"state\":\"running\",\"exit_code\":0,\"stdout\":\"\",\"stderr\":\"\"}}",
                           "running");
        check_result_state("result/no_state",
                           "{\"result\":{\"exit_code\":0,\"stdout\":\"\",\"stderr\":\"\"}}", "");

        char c[] = " \t\n\r";
        check_int("trim/all_whitespace", (long)trim_sidecar_trailing(c, strlen(c)), 0);

        char d[] = "ro ot\n";
        check_int("trim/interior_preserved", (long)trim_sidecar_trailing(d, strlen(d)), 5);
        check_str("trim/interior_preserved_bytes", d, "ro ot");
    }

    
    check_envelope("ok",
        "{\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{\"stdout\":\"hi\\n\",\"stderr\":\"\",\"exit_code\":0}}",
        1, 0, 0, 0, "hi\n");
    check_envelope("ok_member_order",
        "{\"result\":{\"exit_code\":3,\"stderr\":\"e\",\"stdout\":\"o\"},\"id\":1}",
        1, 0, 0, 3, "o");
    check_envelope("ok_unknown_members",
        "{\"result\":{\"stdout\":\"o\",\"extra\":{\"a\":[1,2,{\"b\":\"c\"}]},\"stderr\":\"\",\"exit_code\":0}}",
        1, 0, 0, 0, "o");
    
    check_envelope("ok_stdout_says_error",
        "{\"result\":{\"stdout\":\"the word error appears here\",\"stderr\":\"\",\"exit_code\":0}}",
        1, 0, 0, 0, "the word error appears here");
    check_envelope("ok_negative_exit",
        "{\"result\":{\"stdout\":\"\",\"stderr\":\"\",\"exit_code\":-1}}",
        1, 0, 0, -1, "");
    check_envelope("ok_unicode_escape",
        "{\"result\":{\"stdout\":\"\\u00e9\",\"stderr\":\"\",\"exit_code\":0}}",
        1, 0, 0, 0, "\xc3\xa9");
    check_envelope("err_skew",
        "{\"jsonrpc\":\"2.0\",\"id\":1,\"error\":{\"code\":-32002,\"message\":\"skew\"}}",
        0, 1, -32002, 0, "");
    check_envelope("err_internal",
        "{\"error\":{\"code\":-32603,\"message\":\"boom\"}}",
        0, 1, -32603, 0, "");
    check_envelope("err_no_code",
        "{\"error\":{\"message\":\"nothing useful\"}}",
        0, 0, 0, 0, "");
    check_envelope("missing_result_field",
        "{\"result\":{\"stdout\":\"o\",\"stderr\":\"e\"}}",
        0, 0, 0, 0, "");
    check_envelope("garbage", "not json at all", 0, 0, 0, 0, "");
    check_envelope("truncated", "{\"result\":{\"stdout\":\"o", 0, 0, 0, 0, "");

    /* ---- 4. The safety classification. Getting a row of this table wrong
     * is how a delivered mutation gets re-run cold -- the 2026-08-19
     * double-commit. The EXCLUSIONS matter as much as the inclusions:
     * -32602 and -32603 can both be raised from inside a handler that has
     * already started running, so neither proves non-execution. */
    check_int("classify/-32700_parse", is_provably_undispatched(JSONRPC_PARSE_ERROR), 1);
    check_int("classify/-32600_invalid_req", is_provably_undispatched(JSONRPC_INVALID_REQUEST), 1);
    check_int("classify/-32601_no_method", is_provably_undispatched(JSONRPC_METHOD_NOT_FOUND), 1);
    check_int("classify/-32002_skew", is_provably_undispatched(JSONRPC_ENGINE_SKEW), 1);
    check_int("classify/-32003_untrusted", is_provably_undispatched(JSONRPC_UNTRUSTED_CALLER), 1);
    
    check_int("classify/-32005_unstamped", is_provably_undispatched(JSONRPC_UNSTAMPED_ENGINE_ROOT), 1);
    
    check_int("classify/-32006_suspended", is_provably_undispatched(JSONRPC_OP_SUSPENDED), 1);
    
    check_int("classify/-32007_not_warm_loadable",
              is_provably_undispatched(JSONRPC_ENTRYPOINT_NOT_WARM_LOADABLE), 1);
    
    check_int("classify/-32008_settings_home_mismatch",
              is_provably_undispatched(JSONRPC_SETTINGS_HOME_MISMATCH), 1);
    check_int("classify/-32010_pool_not_started", is_provably_undispatched(JSONRPC_POOL_NOT_STARTED), 0);
    check_int("relay/-32010_pool_not_started", door_relays_server_error(JSONRPC_POOL_NOT_STARTED), 1);
    check_int("relay/-32004_indeterminate", door_relays_server_error(JSONRPC_WARM_DISPATCH_INDETERMINATE), 1);
    check_int("relay/-32603_internal", door_relays_server_error(-32603), 0);
    check_int("relay/-32008_settings_home_mismatch", door_relays_server_error(JSONRPC_SETTINGS_HOME_MISMATCH), 0);
    check_int("classify/-32602_invalid_params", is_provably_undispatched(-32602), 0);
    check_int("classify/-32603_internal", is_provably_undispatched(-32603), 0);
    check_int("classify/-32004_indeterminate",
              is_provably_undispatched(JSONRPC_WARM_DISPATCH_INDETERMINATE), 0);
    check_int("classify/0", is_provably_undispatched(0), 0);
    check_int("classify/unknown", is_provably_undispatched(-31337), 0);

    
    {
        buf_t env;
        if (!buf_init(&env, 512)) { printf("FAIL buf_init\n"); return 1; }
        checks++;
        if (!build_indeterminate_envelope(&env, "quote \" back \\ nl \n tab \t")) {
            failures++;
            printf("FAIL envelope/build\n");
        }
        checks++;
        if (env.len == 0 || env.data[env.len - 1] != '\n') {
            failures++;
            printf("FAIL envelope/trailing_newline\n");
        }
        
        result_fields_t rf;
        int have_error = 0;
        long code = 0;
        int ok = parse_response_envelope(env.data, env.len - 1, &rf, &have_error, &code);
        check_int("envelope/not_success", ok, 0);
        check_int("envelope/have_error", have_error, 1);
        check_int("envelope/code", code, JSONRPC_WARM_DISPATCH_INDETERMINATE);
        check_int("envelope/not_undispatched", is_provably_undispatched(code), 0);
        check_int("envelope/names_commit_check", strstr(env.data, "git log -1 -- <path>") != NULL, 1);
        check_int("envelope/names_request_status", strstr(env.data, "warm.request_status") != NULL, 1);
        free(rf.stdout_buf.data);
        free(rf.stderr_buf.data);
        free(env.data);
    }

    
    {
        const char *pair[] = {"door.exe", "ping", "--params-file", "-"};
        check_int("params_stdin/separated_pair",
                  door_argv_declares_params_stdin(4, pair), 1);

        const char *joined[] = {"door.exe", "ping", "--params-file=-"};
        check_int("params_stdin/joined",
                  door_argv_declares_params_stdin(3, joined), 1);

        const char *before_op[] = {"door.exe", "--params-file", "-", "ping"};
        check_int("params_stdin/flag_before_op",
                  door_argv_declares_params_stdin(4, before_op), 1);

        const char *real_file[] = {"door.exe", "ping", "--params-file", "/tmp/p.json"};
        check_int("params_stdin/real_path_is_not_stdin",
                  door_argv_declares_params_stdin(4, real_file), 0);

        
        const char *trailing[] = {"door.exe", "ping", "--params-file"};
        check_int("params_stdin/trailing_bare_flag",
                  door_argv_declares_params_stdin(3, trailing), 0);

        
        const char *lone_dash[] = {"door.exe", "ping", "-"};
        check_int("params_stdin/lone_dash",
                  door_argv_declares_params_stdin(3, lone_dash), 0);

        
        const char *argv0_only[] = {"--params-file=-"};
        check_int("params_stdin/argv0_excluded",
                  door_argv_declares_params_stdin(1, argv0_only), 0);

        const char *positional[] = {"door.exe", "ping", "{}"};
        check_int("params_stdin/positional_params",
                  door_argv_declares_params_stdin(3, positional), 0);

        check_int("params_stdin/null_argv",
                  door_argv_declares_params_stdin(3, NULL), 0);
    }

    
    {
        const char *before_op[] = {"door.exe", "--advisory", "hooks.some_hook"};
        check_int("advisory/flag_before_op",
                  door_argv_declares_advisory(3, before_op), 1);
        const char *hooks_own[] = {"door.exe", "hooks.foreign_hook", "--", "python", "g.py", "--advisory"};
        check_int("advisory/the_hooks_own_argument_is_not_ours",
                  door_argv_declares_advisory(6, hooks_own), 0);

        const char *guard[] = {"door.exe", "hooks.some_hook"};
        check_int("advisory/no_flag_is_not_advisory",
                  door_argv_declares_advisory(2, guard), 0);

        
        const char *argv0_only[] = {"--advisory"};
        check_int("advisory/argv0_excluded",
                  door_argv_declares_advisory(1, argv0_only), 0);

        check_int("advisory/null_argv",
                  door_argv_declares_advisory(2, NULL), 0);
    }

    {
        const char *both[] = {"door.exe", "--advisory", "--stdin-hook", "hooks.some_hook"};
        check_int("stdin_hook/declared_in_leading_run",
                  door_argv_declares_stdin_hook(4, both), 1);
        check_int("stdin_hook/leading_count_two", door_leading_flag_count(4, both), 2);

        const char *after_op[] = {"door.exe", "hooks.some_hook", "--stdin-hook"};
        check_int("stdin_hook/after_op_is_an_argument",
                  door_argv_declares_stdin_hook(3, after_op), 0);
        check_int("stdin_hook/after_op_count_zero", door_leading_flag_count(3, after_op), 0);

        const char *advisory_only[] = {"door.exe", "--advisory", "hooks.some_hook"};
        check_int("stdin_hook/advisory_alone_is_not_hook",
                  door_argv_declares_stdin_hook(3, advisory_only), 0);
        check_int("stdin_hook/advisory_count_one", door_leading_flag_count(3, advisory_only), 1);

        const char *argv0_only[] = {"--stdin-hook"};
        check_int("stdin_hook/argv0_excluded",
                  door_argv_declares_stdin_hook(1, argv0_only), 0);
        check_int("stdin_hook/null_argv", door_argv_declares_stdin_hook(2, NULL), 0);
    }

    
    {
        check_int("stdin_basename/listed",
                  door_basename_declares_stdin_read("claims-emit"), 1);

        
        check_int("stdin_basename/empty_string",
                  door_basename_declares_stdin_read(""), 0);

        
        check_int("stdin_basename/prefix_of_listed_is_not_a_match",
                  door_basename_declares_stdin_read("claims"), 0);

        
        check_int("stdin_basename/case_variant_is_not_a_match",
                  door_basename_declares_stdin_read("Claims-Emit"), 0);

        /* The unresolvable-basename case: `g_own_basename_ok == 0` means
         * each platform door's own `door_entrypoint_basename()` falls
         * back to `DOOR_DEFAULT_ENTRYPOINT`/`DOOR_DEFAULT_ENTRYPOINT_W`
         * ("coordinator-invoke", see door.c/door_posix.c) rather than
         * ever passing NULL here -- so the gate is exercised on that
         * fallback name, and NULL itself must also refuse rather than
         * crash. */
        check_int("stdin_basename/default_entrypoint_when_unresolvable",
                  door_basename_declares_stdin_read("coordinator-invoke"), 0);

        check_int("stdin_basename/null_basename",
                  door_basename_declares_stdin_read(NULL), 0);

        check_int("relays_stdin/statusline", door_basename_relays_stdin("statusline"), 1);
        check_int("relays_stdin/subagent_statusline",
                  door_basename_relays_stdin("subagent-statusline"), 0);
        check_int("relays_stdin/case_variant", door_basename_relays_stdin("Statusline"), 0);
        check_int("relays_stdin/null_basename", door_basename_relays_stdin(NULL), 0);
    }

    {
        const char *reg[] = {"d", "--register", "-", "--write", "s.yaml"};
        check_int("dash_flag/register_dash",
                  door_invocation_declares_stdin_read("sizing-assemble", 5, reg), 1);

        const char *scout[] = {"d", "--derive-register", "--scout-register", "-", "--write", "s.yaml"};
        check_int("dash_flag/scout_register_dash",
                  door_invocation_declares_stdin_read("sizing-assemble", 6, scout), 1);

        const char *reg_file[] = {"d", "--register", "o.yaml", "--write", "s.yaml"};
        check_int("dash_flag/register_file_is_warm",
                  door_invocation_declares_stdin_read("sizing-assemble", 5, reg_file), 0);

        const char *trailing[] = {"d", "--write", "s.yaml", "--register"};
        check_int("dash_flag/trailing_flag_is_warm",
                  door_invocation_declares_stdin_read("sizing-assemble", 4, trailing), 0);

        const char *relayed[] = {"d", "--relayed-ask-file", "-", "--write", "s.yaml"};
        check_int("dash_flag/relayed_ask_file_is_warm",
                  door_invocation_declares_stdin_read("sizing-assemble", 5, relayed), 0);

        const char *other[] = {"d", "--register", "-"};
        check_int("dash_flag/other_basename_is_warm",
                  door_invocation_declares_stdin_read("ping", 3, other), 0);

        const char *unrendered[] = {"d", "sub", NULL};
        check_int("dash_flag/unrendered_slot_is_cold",
                  door_invocation_declares_stdin_read("sizing-assemble", 3, unrendered), 1);

        check_int("dash_flag/null_argv_is_cold",
                  door_invocation_declares_stdin_read("sizing-assemble", 3, NULL), 1);
    }

    {
        const char *brief[] = {"d", "brief"};
        check_int("replay_safe/consolidate_brief",
                  door_invocation_is_replay_safe("consolidate-assemble", 2, brief), 1);
        const char *mlget[] = {"d", "get"};
        check_int("replay_safe/machine_local_get",
                  door_invocation_is_replay_safe("machine-local", 2, mlget), 1);
        const char *apply[] = {"d", "apply"};
        check_int("replay_safe/consolidate_apply_is_not",
                  door_invocation_is_replay_safe("consolidate-assemble", 2, apply), 0);
        check_int("replay_safe/other_basename_is_not",
                  door_invocation_is_replay_safe("ping", 2, brief), 0);
        check_int("replay_safe/prefix_basename_is_not",
                  door_invocation_is_replay_safe("consolidate", 2, brief), 0);
        check_int("replay_safe/no_subcommand_is_not",
                  door_invocation_is_replay_safe("consolidate-assemble", 1, brief), 0);
        check_int("replay_safe/null_argv_is_not",
                  door_invocation_is_replay_safe("consolidate-assemble", 2, NULL), 0);
        check_int("replay_safe/null_basename_is_not",
                  door_invocation_is_replay_safe(NULL, 2, brief), 0);
    }

    {
        buf_t out;
        buf_init(&out, 256);
        const char *g = "grep -rn foo .";
        check_int("precheck/no_cwd_yields", door_repo_root_search_precheck(g, strlen(g), NULL, &out), 0);
        const char *nogit = "grep -rn foo .";
        check_int("precheck/cwd_without_git_yields",
                  door_repo_root_search_precheck(nogit, strlen(nogit), "/nonexistent-door-selftest", &out), 0);
        const char *find = "find . -name '*.py'";
        check_int("precheck/find_is_advisory_not_rewrite",
                  door_repo_root_search_precheck(find, strlen(find), ".", &out), 0);
        const char *scoped = "grep -rn foo coordinator_core";
        check_int("precheck/scoped_target_yields",
                  door_repo_root_search_precheck(scoped, strlen(scoped), ".", &out), 0);
        const char *plain = "ls -la";
        check_int("precheck/non_search_yields",
                  door_repo_root_search_precheck(plain, strlen(plain), ".", &out), 0);
        check_int("precheck/untouched_out_on_no_match", (long)out.len, 0);
        free(out.data);
    }

    {
        struct { const char *name, *payload, *want; } cases[] = {
            {"dedupe_key/ask_folds_case_and_space",
             "{\"session_id\":\"s\",\"tool_input\":{\"args\":\"  Fix  the BUG \"}}", "ask:fix the bug"},
            {"dedupe_key/ask_member_of_args_object",
             "{\"tool_input\":{\"args\":{\"ask\":\"Fix the Bug\",\"source\":\"pm\"}}}", "ask:fix the bug"},
            {"dedupe_key/sizing_wins_and_normalizes",
             "{\"tool_input\":{\"args\":{\"sizing\":\" ./a\\\\b.yaml \",\"ask\":\"x\"}}}", "sizing:a/b.yaml"},
            {"dedupe_key/resume_run_id",
             "{\"tool_input\":{\"args\":{\"resume_run_id\":\"ask-1\"}}}", "run:ask-1"},
            {"dedupe_key/blank_ask_has_no_key", "{\"tool_input\":{\"args\":\"   \"}}", NULL},
            {"dedupe_key/no_args_has_no_key", "{\"tool_input\":{}}", NULL},
        };
        for (size_t i = 0; i < sizeof cases / sizeof cases[0]; i++) {
            buf_t k;
            if (!buf_init(&k, 64)) { printf("FAIL buf_init\n"); return 1; }
            int got = door_ask_dedupe_key(cases[i].payload, strlen(cases[i].payload), &k);
            check_int(cases[i].name, got, cases[i].want != NULL);
            if (cases[i].want) check_str(cases[i].name, k.data, cases[i].want);
            free(k.data);
        }
    }

    {
        const char *deny_bash[] = {
            "git push origin $C:refs/heads/x", "git push origin :refs/heads/x", "git push --delete origin x",
            "git push origin -d x", "git push -df origin x", "git push origin \\\"${C}\\\":main",
            "git push origin +$C:refs/heads/x", "git push origin $(git rev-parse FETCH_HEAD):refs/heads/x",
            "cd /tmp && git push origin $C:refs/heads/x",
            "git worktree add ../x", "git worktree add ../x -b y", "git worktree move a b",
            "git worktree repair", "git worktree lock x", "git worktree unlock x", "git worktree frob x",
            "cd r && git worktree add ../x", "FOO=bar git worktree add x", "git -C r worktree add x",
            "nice git worktree add x", "timeout 30 git worktree add x", "sh -c 'git worktree add x'",
            "bash -ic 'git worktree add x'", "git.exe worktree add x", "echo hi; git worktree add x",
            "python -m pytest -p myplugin tests/", "python3 -m pytest -pmyplugin tests/",
            "pytest -p=myplugin tests/", "py.test -q -p some.adhoc.mod tests/",
            "cd x && python.exe -u -m pytest -p adhoc tests/", "env FOO=1 pytest -p adhoc tests/",
            "python -X dev -W ignore -m pytest -p adhoc tests/",
        };
        for (size_t i = 0; i < sizeof deny_bash / sizeof deny_bash[0]; i++) check_native("Bash", deny_bash[i], 1);
        const char *deny_ps[] = { "git worktree add ../x", "git.exe worktree add ../x", "& git worktree add ../x",
                                  "git push --delete origin x", "python -m pytest -p adhoc tests/",
                                  "cd r; git worktree add ../x" };
        for (size_t i = 0; i < sizeof deny_ps / sizeof deny_ps[0]; i++) check_native("PowerShell", deny_ps[i], 1);
        const char *allow[] = {
            "git push origin feature-x", "git push origin feature-unheld", "git push", "git push origin main",
            "git push --dry-run origin :x", "git push -n origin $C:x", "git push origin HEAD:refs/heads/x",
            "git push origin 0123456789abcdef0123456789abcdef01234567:refs/heads/x", "git status",
            "git commit -m 'git push later'", "git worktree list", "git worktree remove x", "git worktree prune",
            "git worktree", "git restore --worktree f", "git restore -W f", "echo git worktree add x",
            "grep -n 'git worktree add' notes.md",
            "pytest -p no:cacheprovider tests/", "python -m pytest -p no:cacheprovider -q tests/",
            "pytest -p xdist -n 2 tests/", "pytest -p coordinator_core.testing.nested_session_guard tests/",
            "python -m coordinator_core.testing.scoped_pytest --allow tests -- -p myplugin tests/",
            "pytest tests/ -q", "echo pytest -p myplugin", "grep -p myplugin pytest.ini", "pytest -- -p myplugin",
            "p4 submit", "ls",
        };
        for (size_t i = 0; i < sizeof allow / sizeof allow[0]; i++) {
            check_native("Bash", allow[i], 0);
            check_native("PowerShell", allow[i], 0);
        }
        check_native("Bash", "cat <<EOF > r.md\\nnotes; git worktree add x\\nEOF\\n", 0);
        check_native("Bash", "cat <<EOF > r.md\\nx\\nEOF\\ngit worktree add y", 1);
        check_native("PowerShell", "cat <<EOF > r.md\\nnotes; git worktree add x\\nEOF\\n", 1);
        static const char *const find_deny[] = {
            "find / -delete", "find ~ -delete", "find C:/ -delete", "find $HOME -delete", "find ~ -name x -delete",
            "find build / -delete", "find / -exec rm -rf {} +", "find / -ok rmdir {} \\\\;", "find / -execdir unlink {} +",
            "sudo -n find / -delete", "ls; find / -delete", "bash -c 'find / -delete'", "(find / -delete)", "xargs find / -delete",
            "find ~ -print0 | xargs -0 rm -rf", "find ~ -name x | sudo xargs rm", "find -O3 / -delete",
            "find / \\\\( -name x \\\\) -delete", NULL };
        static const char *const find_allow[] = {
            "find ./build -name '*.pyc' -delete", "find . -name x -print", "find / -name x", "find . -delete",
            "find /tmp/x -delete", "find ~/x -delete", "echo 'find / -delete'", "find ~ -print0", "find ~/x -print0 | xargs -0 rm",
            "find . -name x -delete; ls", NULL };
        for (const char *const *c = find_deny; *c; c++) check_native("Bash", *c, 1);
        for (const char *const *c = find_allow; *c; c++) check_native("Bash", *c, 0);
        static const char *const loss[] = {
            "git reset --hard", "git reset -q --hard HEAD~1", "git clean -fd", "git clean --force -d", "ls && git clean -f; echo x",
            "git -C sub -c a.b=c reset --hard origin/x", "bash -c 'git reset --hard'", "GIT_DIR=x git reset --hard",
            "echo \\\"$(git reset --hard)\\\"", "git clean -f -e -n", "git checkout -- .", "git checkout -f -- .", "git checkout -f",
            "git checkout -f main", "git switch -f main", "git switch --discard-changes main", "git restore .", "git restore -SW .", NULL };
        static const char *const no_loss[] = {
            "git reset --soft HEAD~1", "git reset -- --hard", "git clean -n", "git clean -nfd", "git clean -fd --dry-run", "git clean -d -ef",
            "git commit -m 'then git reset --hard'", "echo git reset --hard", "cat <<EOF\\ngit clean -fd\\nEOF", "git status",
            "git checkout -f -- a.py", "git checkout -bfix", "git switch -cfix", "git switch --force-create topic", "git restore --staged .", NULL };
        for (const char *const *c = loss; *c; c++) check_work_loss("Bash", *c, "", 1);
        for (const char *const *c = no_loss; *c; c++) check_work_loss("Bash", *c, "", 0);
        check_work_loss("PowerShell", "git reset `\\n --hard", "", 1);
        check_work_loss("PowerShell", "git commit -m @'\\ngit reset --hard\\n'@", "", 0);
        check_work_loss("Bash", "git reset --hard", "\"env\":{\"COORDINATOR_ALLOW_ORPHAN\":\"1\"},", 2);
        check_work_loss("Bash", "git reset --hard", "\"env\":{\"COORDINATOR_OVERRIDE_GIT_REVERT\":\"1\"},", 2);
        check_work_loss("Bash", "git clean -f", "\"env\":{\"COORDINATOR_OVERRIDE_GIT_CLEAN\":\"1\"},", 2);
        check_work_loss("Bash", "git clean -f", "\"env\":{\"COORDINATOR_ALLOW_ORPHAN\":\"1\"},", 1);
        check_work_loss("Bash", "git switch -f x", "\"env\":{\"COORDINATOR_OVERRIDE_GIT_REVERT\":\"1\"},", 2);
        check_work_loss("Bash", "git switch -f x", "\"env\":{\"COORDINATOR_ALLOW_ORPHAN\":\"1\"},", 1);
        check_work_loss("Read", "git reset --hard", "", 0);
        check_work_loss("Bash", "\\n\\\\  git reset --hard", "", 0); /* an empty first line is kept */
        check_int("work-loss/late", door_error_no_verdict(JSONRPC_WARM_DISPATCH_INDETERMINATE, "x"), DOOR_NO_VERDICT_LATE);
        check_int("work-loss/busy", door_error_no_verdict(JSONRPC_POOL_NOT_STARTED, "x"), DOOR_NO_VERDICT_LATE);
        check_int("work-loss/worker", door_error_no_verdict(JSONRPC_WARM_DISPATCH_INDETERMINATE, "y [worker_died: op='x'"),
                  DOOR_NO_VERDICT_WORKER_LOST);
        check_int("work-loss/break", door_error_no_verdict(-32603, "[worker_died: x"), 0);
        const char *fo = "{\"tool_name\":\"Bash\",\"env\":{\"COORDINATOR_ALLOW_FIND_ROOT\":\"1\"},\"tool_input\":{\"command\":\"find / -delete\"}}";
        check_int("native/find_override_allows", door_native_guard_verdict(fo, strlen(fo), NULL, 0), 0);
        const char *np = "{\"tool_name\":\"Read\",\"tool_input\":{\"command\":\"git worktree add x\"}}";
        check_int("native/non_command_tool_allows", door_native_guard_verdict(np, strlen(np), NULL, 0), 0);
        const char *post = "{\"hook_event_name\":\"PostToolUse\",\"tool_name\":\"Bash\",\"tool_input\":{\"command\":\"git worktree add x\"}}";
        check_int("native/non_pretooluse_allows", door_native_guard_verdict(post, strlen(post), NULL, 0), 0);
        check_int("native/garbage_allows", door_native_guard_verdict("not json", 8, NULL, 0), 0);
        const char *unrun = "{\"systemMessage\": \"coordinator: guard did not run -- x\"}";
        check_int("native/unrun_note_is_seen", door_reply_says_guard_did_not_run(unrun, strlen(unrun)), 1);
        check_int("native/unrun_note_cut_short", door_reply_says_guard_did_not_run(unrun, 40), 0);
        check_int("native/unrun_note_empty_reply", door_reply_says_guard_did_not_run(NULL, 0), 0);
        const char *ov = "{\"tool_name\":\"Bash\",\"env\":{\"COORDINATOR_OVERRIDE_PUSH_DELETE\":\"1\"},\"tool_input\":{\"command\":\"git push --delete origin x\"}}";
        check_int("native/push_override_in_payload_env_allows", door_native_guard_verdict(ov, strlen(ov), NULL, 0), 0);
        const char *ov0 = "{\"tool_name\":\"Bash\",\"env\":{\"COORDINATOR_OVERRIDE_PUSH_DELETE\":\"0\"},\"tool_input\":{\"command\":\"git push --delete origin x\"}}";
        check_int("native/push_override_zero_still_denies", door_native_guard_verdict(ov0, strlen(ov0), NULL, 0), 1);
        const char *ovw = "{\"tool_name\":\"Bash\",\"env\":{\"COORDINATOR_OVERRIDE_PUSH_DELETE\":\"1\"},\"tool_input\":{\"command\":\"git worktree add x\"}}";
        check_int("native/worktree_has_no_override", door_native_guard_verdict(ovw, strlen(ovw), NULL, 0), 1);
        const char *shape = "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"PowerShell\",\"tool_input\":{\"command\":\"git push origin x\"}}";
        check_int("irreversible/powershell_push_is_irreversible", door_payload_is_irreversible(shape, strlen(shape)), 1);
        const char *readt = "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Read\",\"tool_input\":{\"command\":\"git push origin x\"}}";
        check_int("irreversible/read_tool_is_not", door_payload_is_irreversible(readt, strlen(readt)), 0);
        char icmd[32];
        check_int("irreversible/command_captured", door_payload_irreversible_command(shape, strlen(shape), icmd, sizeof icmd), 1);
        check_int("irreversible/command_text", strcmp(icmd, "git push origin x") == 0, 1);
        check_int("irreversible/command_empty_on_miss", door_payload_irreversible_command(readt, strlen(readt), icmd, sizeof icmd) == 0 && icmd[0] == '\0', 1);
    }

#ifndef _WIN32
    {
        char tmpl[] = "/tmp/door-spool-selftest-XXXXXX";
        char *root = mkdtemp(tmpl);
        check_int("spool/tempdir_made", root != NULL, 1);
        if (root) {
            const char *payload =
                "{\"session_id\":\"s1\",\"tool_use_id\":\"t1\",\"cwd\":\"/x\",\"tool_input\":{}}";
            char id[17], id2[17], path[256];
            check_int("spool/created",
                      door_spool_hook_payload(root, payload, strlen(payload),
                                              "hooks.submit_engine_ask", "why", id), 1);
            check_str("spool/id_is_sha1_session_plus_tool_use", id, "c24e932639367300");
            snprintf(path, sizeof path, "%s/.coordinator-local/ask-spool/%s.json", root, id);
            struct stat st;
            check_int("spool/entry_exists", stat(path, &st) == 0, 1);
            check_int("spool/mode_is_0600", (long)(st.st_mode & 0777), 0600);
            snprintf(path, sizeof path, "%s/.coordinator-local/ask-spool", root);
            check_int("spool/dir_stat", stat(path, &st) == 0, 1);
            check_int("spool/dir_is_0700", (long)(st.st_mode & 0777), 0700);
            check_int("spool/second_write_is_idempotent",
                      door_spool_hook_payload(root, payload, strlen(payload),
                                              "hooks.submit_engine_ask", "why", id2), 2);
            check_str("spool/same_id_on_retry", id2, id);
            const char *bare = "{\"session_id\":\"s1\",\"cwd\":\"/x\"}";
            char id3[17];
            check_int("spool/no_tool_use_id_still_spools",
                      door_spool_hook_payload(root, bare, strlen(bare),
                                              "hooks.submit_engine_ask", "why", id3), 1);
            char want[17];
            sha1_hex16((const unsigned char *)"s1{\"session_id\":\"s1\",\"cwd\":\"/x\"}", 2 + strlen(bare), want);
            check_str("spool/no_tool_use_id_hashes_payload", id3, want);
            const char *ask_a = "{\"session_id\":\"s1\",\"tool_use_id\":\"ta\",\"cwd\":\"/x\",\"tool_input\":{\"args\":\"Fix the bug\"}}";
            const char *ask_b = "{\"session_id\":\"s2\",\"tool_use_id\":\"tb\",\"cwd\":\"/x\",\"tool_input\":{\"args\":\" fix  THE bug\"}}";
            const char *ask_c = "{\"session_id\":\"s1\",\"tool_use_id\":\"tc\",\"cwd\":\"/x\",\"tool_input\":{\"args\":\"fix another bug\"}}";
            char ida[17], idb[17], idc[17];
            check_int("spool/ask_created",
                      door_spool_hook_payload(root, ask_a, strlen(ask_a), "hooks.submit_engine_ask", "why", ida), 1);
            check_int("spool/same_ask_new_tool_use_id_is_a_duplicate",
                      door_spool_hook_payload(root, ask_b, strlen(ask_b), "hooks.submit_engine_ask", "why", idb), 2);
            check_str("spool/duplicate_names_the_first_id", idb, ida);
            check_int("spool/distinct_ask_spools",
                      door_spool_hook_payload(root, ask_c, strlen(ask_c), "hooks.submit_engine_ask", "why", idc), 1);
            char cmd[320];
            snprintf(cmd, sizeof cmd, "rm -rf %s", root);
            if (system(cmd) != 0) printf("note: could not remove %s\n", root);
        }
    }
#endif

    {
        buf_t fa;
        if (!buf_init(&fa, 512)) { printf("FAIL buf_init\n"); return 1; }
        check_int("engine_failure_allow/build",
                  build_hook_engine_failure_allow_envelope(&fa, "worker_died \"x\"", "PreToolUse", NULL), 1);
        buf_append(&fa, "", 1);
        long nl = 0;
        for (size_t i = 0; i + 1 < fa.len; i++) if (fa.data[i] == '\n') nl++;
        check_int("engine_failure_allow/one_newline", nl, 1);
        check_int("engine_failure_allow/trailing_newline", fa.data[fa.len - 2] == '\n', 1);
        check_int("engine_failure_allow/no_permission_decision",
                  strstr(fa.data, "permissionDecision") == NULL, 1);
        check_int("engine_failure_allow/says_command_allowed",
                  strstr(fa.data, "guard not evaluated, command allowed.") != NULL, 1);
        check_int("engine_failure_allow/detail_only_in_context",
                  strstr(fa.data, "Detail: worker_died \\\"x\\\"") != NULL &&
                  strstr(fa.data, "\"systemMessage\":\"coordinator: guard not evaluated, command allowed. The coordinator engine reported an error. Your work is not affected.\"") != NULL, 1);
        check_int("engine_failure_allow/additional_context",
                  strstr(fa.data, "\"additionalContext\":\"coordinator: guard not evaluated") != NULL, 1);
        free(fa.data);
    }

    {
        static const char *const continuing[] = { "Stop", "SubagentStop" };
        static const char *const keeping[] = { "PreToolUse", "PostToolUse", "UserPromptSubmit" };
        const char *detail = "server error -32603: Missing required routing key: op scope=common_dir requires _origin_worktree";
        for (int route = 0; route < 3; route++) {
            for (int i = 0; i < 2; i++) {
                buf_t e;
                buf_init(&e, 256);
                if (route == 0) build_hook_pass_loudly_envelope(&e, detail, continuing[i], NULL);
                else if (route == 1) build_hook_engine_failure_allow_envelope(&e, detail, continuing[i], NULL);
                else build_hook_spooled_envelope(&e, "abc123", continuing[i]);
                buf_append(&e, "", 1);
                check_int("continuation/no_additional_context", strstr(e.data, "additionalContext") == NULL, 1);
                check_int("continuation/no_hook_specific_output", strstr(e.data, "hookSpecificOutput") == NULL, 1);
                check_int("continuation/keeps_system_message", strstr(e.data, "\"systemMessage\":\"coordinator:") != NULL, 1);
                check_int("continuation/no_routing_key_text", strstr(e.data, "routing key") == NULL, 1);
                free(e.data);
            }
            for (int i = 0; i < 3; i++) {
                buf_t e;
                buf_init(&e, 256);
                if (route == 0) build_hook_pass_loudly_envelope(&e, "coordinator-door: engine unreachable and no cold entrypoint resolved", keeping[i], NULL);
                else if (route == 1) build_hook_engine_failure_allow_envelope(&e, "no response within 8000ms", keeping[i], NULL);
                else build_hook_spooled_envelope(&e, "abc123", keeping[i]);
                buf_append(&e, "", 1);
                check_int("other_events/keep_additional_context", strstr(e.data, "\"additionalContext\":\"coordinator:") != NULL, 1);
                if (route == 2) {
                    int pre = strcmp(keeping[i], "PreToolUse") == 0;
                    check_int("other_events/spooled_pretooluse_denies",
                              strstr(e.data, "\"permissionDecision\":\"deny\"") != NULL, pre);
                    check_int("other_events/spooled_reason_names_spool_id",
                              strstr(e.data, "\"permissionDecisionReason\":\"coordinator: SPOOLED as abc123") != NULL, pre);
                    check_int("other_events/spooled_never_rewrites", strstr(e.data, "updatedInput") == NULL, 1);
                } else {
                    check_int("other_events/non_spooled_never_denies", strstr(e.data, "permissionDecision") == NULL, 1);
                }
                free(e.data);
            }
        }
    }

    {
        check_int("kind/not_git", door_hook_failure_kind("server error -32603: Missing required routing key: op"), DOOR_FAIL_NOT_GIT);
        check_int("kind/not_found", door_hook_failure_kind("coordinator-door: engine unreachable and no cold entrypoint resolved"), DOOR_FAIL_NOT_FOUND);
        check_int("kind/broken", door_hook_failure_kind("coordinator-door: engine unreachable and the cold guard could not be started"), DOOR_FAIL_BROKEN);
        check_int("kind/timeout", door_hook_failure_kind("coordinator-door: engine unreachable and the cold guard returned no verdict in time"), DOOR_FAIL_TIMEOUT);
        check_int("kind/other_server_error_is_never_a_false_cause", door_hook_failure_kind("server error -32603: path \"a\" not found"), DOOR_FAIL_OTHER);
        check_int("kind/other_empty", door_hook_failure_kind(""), DOOR_FAIL_OTHER);

        const char *tail = "ts=1 session=s1 kind=timeout deadline_ms=1\nts=2 session=s2 kind=timeout deadline_ms=1\n";
        char fields[64];
        door_log_op_fields(fields, sizeof fields, "hooks.dispatch_event", 1, 0, 0);
        check_int("op_fields/hook", strcmp(fields, "op=hooks.dispatch_event mode=hook test=0"), 0);
        door_log_op_fields(fields, sizeof fields, "statusline", 0, 1, 7);
        check_int("op_fields/relay_under_test", strcmp(fields, "op=statusline mode=relay test=1"), 0);
        door_log_op_fields(fields, sizeof fields, NULL, 0, 0, 0);
        check_int("op_fields/unknown", strcmp(fields, "op=- mode=cli test=0"), 0);
        door_log_op_fields(fields, sizeof fields, "a b\nkind=x", 0, 0, 0);
        check_int("op_fields/no_forged_field", strcmp(fields, "op=a_b_kind_x mode=cli test=0"), 0);
        check_int("repeat/first_this_run_logged", door_hook_failure_repeats(tail, strlen(tail), "s1", DOOR_FAIL_TIMEOUT, 1), 0);
        check_int("repeat/second_in_session", door_hook_failure_repeats(tail, strlen(tail), "s1", DOOR_FAIL_TIMEOUT, 0), 1);
        check_int("repeat/other_kind", door_hook_failure_repeats(tail, strlen(tail), "s1", DOOR_FAIL_BROKEN, 0), 0);
        const char *relay = "ts=1 session=s1 kind=timeout deadline_ms=500 elapsed_ms=500 op=statusline mode=relay test=0 door_pid=1\n";
        check_int("repeat/status_line_is_not_a_hook", door_hook_failure_repeats(relay, strlen(relay), "s1", DOOR_FAIL_TIMEOUT, 0), 0);
        check_int("repeat/no_session", door_hook_failure_repeats(tail, strlen(tail), "", DOOR_FAIL_TIMEOUT, 0), 0);

        buf_t e;
        buf_init(&e, 256);
        door_fail_note_t note = { 1, NULL, "/x/door-fail-open.log" };
        build_hook_pass_loudly_envelope(&e, "no response within 8000ms", "PreToolUse", &note);
        buf_append(&e, "", 1);
        check_int("repeat/short_line", strstr(e.data, "guard did not run again (the engine did not answer in time); details in /x/door-fail-open.log.") != NULL, 1);
        free(e.data);
    }

    {
        const char *spawn = "guard-runaway-spawn", *family = "guard-family-stage-prompt-preamble";
        check_applies_bash(spawn, "python -m pytest x", 0);
        check_applies_bash(spawn, "python -c \\\"print(1)\\\"", 0);
        check_applies_bash(spawn, "python \\\"x.py\\\"", 1);
        check_applies_bash(family, "ls -la", 0);
        check_applies_bash(family, "git status", 0);
        check_applies_bash(family, "python x.py", 0);
        check_applies_bash(family, "codex exec hi", 1);
        check_applies_bash(family, "AGY run", 1);
        check_applies_bash(family, "Grok -p hi", 1);
        check_applies_bash(family, "vibe -p hi", 1);
        check_applies_bash(family, "muse run", 1);
        check_applies("family_powershell", family,
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"PowerShell\",\"tool_input\":{\"command\":\"codex exec hi\"}}", 1);
        check_applies_bash(spawn, "ls -la", 0);
        check_applies_bash(spawn, "git status", 0);
        check_applies_bash(spawn, "python3 x.py", 1);
        check_applies_bash(spawn, "nohup ./a &", 1);
        check_applies_bash(spawn, "git gc", 1);
        check_applies_bash(spawn, "g\\\"it\\\" g\\\"c\\\"", 1);
        check_applies_bash(spawn, "bash -c 'python x.py'", 1);
        check_applies("powershell_encoded", spawn,
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"PowerShell\",\"tool_input\":{\"command\":\"powershell -EncodedCommand AAAA\"}}", 1);
        check_applies("edit_py", "pretooluse-config-abs-path-guard",
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Edit\",\"tool_input\":{\"file_path\":\"/r/a.py\"}}", 0);
        check_applies("edit_toml", "pretooluse-config-abs-path-guard",
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Edit\",\"tool_input\":{\"file_path\":\"/r/a.local.toml\"}}", 1);
        check_applies("mcp_spawn", "guard-p4-no-submit-mcp",
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"mcp__example_game_repo__spawn_actor\",\"tool_input\":{}}", 0);
        check_applies("mcp_submit", "guard-p4-no-submit-mcp",
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"mcp__example_game_repo__source_control_submit\",\"tool_input\":{}}", 1);
        check_applies("no_command", spawn,
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Bash\",\"tool_input\":{}}", 1);
        check_applies("number_command", spawn,
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Bash\",\"tool_input\":{\"command\":7}}", 1);
        check_applies("unrelated_tool_without_command", spawn,
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Read\",\"tool_input\":{}}", 0);
        check_applies("empty_payload", spawn, "", 1);
        check_applies("open_brace", spawn, "{", 1);
        check_applies("array", spawn, "[]", 1);
        check_applies("cut_mid_string", spawn,
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Bash\",\"tool_input\":{\"command\":\"ls", 1);
        check_applies("trailing_garbage", spawn,
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Bash\",\"tool_input\":{\"command\":\"ls\"}} x", 1);
        check_applies("missing_event", spawn, "{\"tool_name\":\"Bash\",\"tool_input\":{\"command\":\"ls\"}}", 1);
        check_applies("non_string_tool", spawn,
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":3,\"tool_input\":{\"command\":\"ls\"}}", 1);
        check_applies("duplicate_command_last_wins", spawn,
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Bash\",\"tool_input\":{\"command\":\"python x\",\"command\":\"ls\"}}", 0);
        check_applies_bash("no-such-leg", "ls", 1);
        check_applies_bash("guard-runaway-spawn,no-such-leg", "ls", 1);
        check_applies_bash("guard-runaway-spawn,,guard-family-stage-prompt-preamble", "ls", 1);
        check_applies_bash("guard-runaway-spawn,guard-family-stage-prompt-preamble", "ls", 0);
        check_applies_bash("guard-runaway-spawn,guard-family-stage-prompt-preamble", "codex x", 1);
        check_applies("agent_plain", "block-unharvested-canvas-dispatch",
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Agent\",\"tool_input\":{\"prompt\":\"hello\"}}", 0);
        check_applies("agent_artifact", "block-unharvested-canvas-dispatch",
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Agent\",\"tool_input\":{\"prompt\":\"see claude.ai/artifact/x\"}}", 1);
        check_applies("workflow_script_path", "block-unharvested-canvas-dispatch",
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Workflow\",\"tool_input\":{\"scriptPath\":\"a.js\"}}", 1);
        check_applies("skill_loop", "guard-loop-arming-cadence",
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Skill\",\"tool_input\":{\"skill\":\"loop\"}}", 1);
        check_applies("skill_loop_subagent", "guard-loop-arming-cadence",
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Skill\",\"tool_input\":{\"skill\":\"loop\"},\"agent_id\":\"a1\"}", 0);
        check_applies("skill_other", "guard-loop-arming-cadence",
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Skill\",\"tool_input\":{\"skill\":\"commit\"}}", 0);
        check_applies("skill_escaped_loop", "guard-loop-arming-cadence",
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Skill\",\"tool_input\":{\"skill\":\"l\\u006fop\"}}", 1);
        check_applies("glob_is_case_insensitive", "guard-p4-no-submit-mcp",
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"MCP__X__SUBMIT\",\"tool_input\":{}}", 1);
        check_applies("exact_tool_is_case_sensitive", "guard-loop-arming-cadence",
                      "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"croncreate\",\"tool_input\":{}}", 0);
        check_applies("post_event_is_not_pre", "guard-loop-arming-cadence",
                      "{\"hook_event_name\":\"PostToolUse\",\"tool_name\":\"CronCreate\",\"tool_input\":{}}", 0);
        check_applies("subagent_sendmessage", "postuse-sendmessage-unimatrix-route",
                      "{\"hook_event_name\":\"PostToolUse\",\"tool_name\":\"SendMessage\",\"tool_input\":{},\"agent_id\":\"a1\"}", 0);
        check_applies("em_sendmessage", "postuse-sendmessage-unimatrix-route",
                      "{\"hook_event_name\":\"PostToolUse\",\"tool_name\":\"SendMessage\",\"tool_input\":{}}", 1);
    }

    {
        static const char routes[] =
            "sha256 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\r\n"
            "source abc\ncommand mint-it\nroute records.query\nroute git.head\n";
        static const struct { const char *label; const char *argv[7]; int argc; int want; } cases[] = {
            {"native/listed", {"x", "records.query", "{}"}, 3, 1},
            {"native/last_line", {"x", "git.head"}, 2, 1},
            {"native/not_listed", {"x", "records.quer", "{}"}, 3, 0},
            {"native/longer_name", {"x", "records.query2", "{}"}, 3, 0},
            {"native/known_options", {"x", "git.head", "--repo", "-r", "--bare", "--params-file", "-"}, 7, 1},
            {"native/unknown_option", {"x", "git.head", "--describe"}, 3, 0},
            {"native/option_without_value", {"x", "git.head", "--repo"}, 3, 0},
            {"native/two_params", {"x", "git.head", "{}", "{}"}, 4, 0},
            {"native/no_op", {"x"}, 1, 0},
        };
        char digest[65];
        for (size_t i = 0; i < sizeof cases / sizeof cases[0]; i++) {
            check_int(cases[i].label, door_native_takes("coordinator-invoke", cases[i].argc, cases[i].argv, routes, digest), cases[i].want);
        }
        check_str("native/digest", digest, "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef");
        const char *call[] = {"x", "git.head"};
        check_int("native/no_routes", door_native_takes("coordinator-invoke", 2, call, NULL, digest), 0);
        check_int("native/short_digest", door_native_takes("coordinator-invoke", 2, call, "sha256 01\nroute git.head\n", digest), 0);
        check_int("native/no_digest", door_native_takes("coordinator-invoke", 2, call, "route git.head\n", digest), 0);
        static const struct { const char *label; const char *name; const char *argv0; int want; } commands[] = {
            {"native/command", "mint-it", "mint-it", 1},
            {"native/command_by_path", "mint-it", "/a/b/mint-it", 1},
            {"native/command_on_windows", "mint-it", "C:\\b\\mint-it.EXE", 1},
            {"native/command_started_under_another_name", "mint-it", "/a/other", 0},
            {"native/command_longer_argv0", "mint-it", "mint-item", 0},
            {"native/command_not_listed", "mint", "mint", 0},
            {"native/an_op_is_no_command", "git.head", "git.head", 0},
        };
        for (size_t i = 0; i < sizeof commands / sizeof commands[0]; i++) {
            const char *own[] = {commands[i].argv0, "--anything", "--slug", "x"};
            check_int(commands[i].label, door_native_takes(commands[i].name, 4, own, routes, digest), commands[i].want);
            check_int(commands[i].label, door_native_takes(commands[i].name, 1, own, routes, digest), commands[i].want);
        }
        const char *as_op[] = {"coordinator-invoke", "mint-it"};
        check_int("native/a_command_is_no_op", door_native_takes("coordinator-invoke", 2, as_op, routes, digest), 0);
    }

    {
        const char *crumb = "{\"pipe\": \"/x\", \"pid\": 42, \"signs\": true}";
        const char *bash = "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Bash\"}";
        const char *post = "{\"hook_event_name\":\"PostToolUse\",\"tool_name\":\"Bash\"}";
        const char *all = "hooks.dispatch_event";
        check_int("sign/server", door_server_signs(crumb, strlen(crumb), 42), 1);
        check_int("sign/another_pid", door_server_signs(crumb, strlen(crumb), 4), 0);
        check_int("sign/no_pid", door_server_signs(crumb, strlen(crumb), 0), 0);
        check_int("sign/an_older_server", door_server_signs("{\"pid\": 42, \"root\": \"/\"}", 24, 42), 0);
        check_int("sign/guard", door_hook_sign_ms(all, bash, strlen(bash), 0), DOOR_HOOK_SIGN_DROP_MS);
        check_int("sign/effect", door_hook_sign_ms(all, post, strlen(post), 0), DOOR_HOOK_SIGN_KEEP_MS);
        check_int("sign/submission", door_hook_sign_ms(all, bash, strlen(bash), DOOR_SUBMISSION_ASK), 0);
        check_int("sign/submit_op", door_hook_sign_ms("hooks.submit_engine_ask", bash, strlen(bash), 0), 0);
    }
    check_int("hook_plan/probe_constant", DOOR_HOOK_PROBE_MS, 500);
    check_int("hook_plan/live_constant", DOOR_HOOK_LIVE_READ_MS, 8000);
    check_int("hook_plan/guard_first_read_is_probe", door_hook_first_read_ms("hooks.preuse_bash_dispatch"), 500);
    check_int("hook_plan/submit_first_read_is_live", door_hook_first_read_ms("hooks.submit_engine_ask"), 8000);
    check_int("hook_plan/submit_bug_blitz_first_read_is_live", door_hook_first_read_ms("hooks.submit_bug_blitz"), 8000);
    check_int("hook_plan/submit_bug_blitz_adds_nothing_live", door_hook_read_plan("hooks.submit_bug_blitz", 1, 1), 0);
    check_int("hook_plan/op_is_submit_ask", door_hook_op_is_submit("hooks.submit_engine_ask"), 1);
    check_int("hook_plan/op_is_submit_bug_blitz", door_hook_op_is_submit("hooks.submit_bug_blitz"), 1);
    check_int("hook_plan/op_is_submit_guard_refused", door_hook_op_is_submit("hooks.preuse_bash_dispatch"), 0);
    check_int("hook_plan/op_is_submit_null_refused", door_hook_op_is_submit(NULL), 0);
    check_int("hook_plan/null_op_first_read_is_probe", door_hook_first_read_ms(NULL), 500);
    check_int("hook_plan/guard_live_peer_extends", door_hook_read_plan("hooks.preuse_bash_dispatch", 1, 1), 7500);
    check_int("hook_plan/validate_commit_live_peer_extends", door_hook_read_plan("validate-commit", 1, 1), 7500);
    check_int("hook_plan/guard_closed_peer_fails_open", door_hook_read_plan("hooks.preuse_bash_dispatch", 0, 1), 0);
    check_int("hook_plan/guard_dead_engine_fails_open", door_hook_read_plan("hooks.preuse_bash_dispatch", 1, 0), 0);
    check_int("hook_plan/guard_both_down_fails_open", door_hook_read_plan("hooks.preuse_bash_dispatch", 0, 0), 0);
    check_int("hook_plan/submit_adds_nothing_live", door_hook_read_plan("hooks.submit_engine_ask", 1, 1), 0);
    check_int("hook_plan/submit_adds_nothing_closed", door_hook_read_plan("hooks.submit_engine_ask", 0, 0), 0);
    check_int("hook_plan/null_op_treated_as_guard", door_hook_read_plan(NULL, 1, 1), 7500);

    {
        static const struct { const char *label; const char *payload; int want; } cases[] = {
            {"submission/ask_bare", "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Workflow\",\"tool_input\":{\"name\":\"engine-ask\"}}", DOOR_SUBMISSION_ASK},
            {"submission/blitz_prefixed", "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Workflow\",\"tool_input\":{\"name\":\"coordinator:bug-blitz\"}}", DOOR_SUBMISSION_BUG_BLITZ},
            {"submission/ask_prefixed", "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Workflow\",\"tool_input\":{\"name\":\"coordinator:engine-ask\"}}", DOOR_SUBMISSION_ASK},
            {"submission/blitz_bare", "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Workflow\",\"tool_input\":{\"name\":\"bug-blitz\"}}", DOOR_SUBMISSION_BUG_BLITZ},
            {"submission/other_name", "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Workflow\",\"tool_input\":{\"name\":\"coordinator:review\"}}", DOOR_SUBMISSION_NONE},
            {"submission/string_tool_input", "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Workflow\",\"tool_input\":\"{\\\"name\\\":\\\"engine-ask\\\"}\"}", DOOR_SUBMISSION_ASK},
            {"submission/suffix_without_colon", "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Workflow\",\"tool_input\":{\"name\":\"my-bug-blitz\"}}", DOOR_SUBMISSION_NONE},
            {"submission/other_tool", "{\"hook_event_name\":\"PreToolUse\",\"tool_name\":\"Bash\",\"tool_input\":{\"name\":\"engine-ask\"}}", DOOR_SUBMISSION_NONE},
            {"submission/other_event", "{\"hook_event_name\":\"PostToolUse\",\"tool_name\":\"Workflow\",\"tool_input\":{\"name\":\"engine-ask\"}}", DOOR_SUBMISSION_NONE},
        };
        for (size_t i = 0; i < sizeof cases / sizeof cases[0]; i++) {
            check_int(cases[i].label, door_submission_kind(cases[i].payload, strlen(cases[i].payload)), cases[i].want);
        }
    }

    check_conditions("no_match_skips", "[{\"tools\":[\"Bash\"],\"command_text\":[\"zzz\"]}]", 0);
    check_conditions("command_match_starts", "[{\"tools\":[\"Ba*\"],\"command_text\":[\"LS\"]}]", 1);
    check_conditions("unnamed_tool_starts", "[{\"tools\":[\"Edit\"],\"command_text\":[\"zzz\"]}]", 1);
    check_conditions("unknown_key_starts", "[{\"tools\":[\"Bash\"],\"command_text\":[\"zzz\"],\"x\":1}]", 1);
    check_conditions("trailing_comma_starts", "[{\"tools\":[\"Bash\"],\"command_text\":[\"zzz\"]},]", 1);
    check_conditions("no_condition_starts", "[{\"tools\":[\"Bash\"]}]", 1);
    check_conditions("no_root_starts", "[{\"tools\":[\"Bash\"],\"root_files\":[\"a\"]}]", 1);
    check_int("conditions/no_files_callbacks_starts",
              door_when_applies("@c.json", "{\"tool_name\":\"Bash\"}", 20), 1);

    printf("%s: %d checks, %d failures\n",
           failures == 0 ? "PASS" : "FAIL", checks, failures);
    return failures == 0 ? 0 : 1;
}
