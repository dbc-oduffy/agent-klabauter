/*
 * door_core.c -- see door_core.h for what this is, what it is not, and the
 * named duplication follow-up against door.c.
 *
 * EVERY function below was lifted VERBATIM from `door.c` (2026-08-21), with
 * exactly three mechanical changes and no logic changes at all:
 *   1. `static` dropped from the handful of symbols door_core.h exports.
 *   2. `emit_indeterminate()` was split -- the envelope TEXT construction is
 *      here as `build_indeterminate_envelope()`; the write of those bytes to
 *      a handle/fd stays in each platform file, since that is the only part
 *      of it that was ever OS-specific.
 *   3. `#include <windows.h>` replaced by the ISO C headers the code
 *      actually uses. Nothing here referenced a Windows type.
 *
 * Verbatim means verbatim. This logic has an incident trail behind its
 * exact shape; do not "improve" it here. If a fix is genuinely needed, it
 * is needed in door.c too (see door_core.h's duplication note).
 */

#ifndef _WIN32
#ifndef _DEFAULT_SOURCE
#define _DEFAULT_SOURCE
#endif
#ifndef _DARWIN_C_SOURCE
#define _DARWIN_C_SOURCE
#endif
#endif

#include "door_core.h"

#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#ifndef _WIN32
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <unistd.h>
#endif


/* Every environment read and every path opened or looked up in this file goes through these two. */
static const door_host_t *dc_host;

void door_core_set_host(const door_host_t *host) { dc_host = host; }

static const char *dc_getenv(const char *name) {
    return dc_host && dc_host->getenv ? dc_host->getenv(name) : getenv(name);
}

static const char *dc_path(const char *path, int utf8) {
    return dc_host && dc_host->resolve_path ? dc_host->resolve_path(path, utf8) : path;
}

/* invariant: close-on-exec, or a child of another serve request inherits the file. */
static FILE *dc_open_read(const char *path) {
#ifdef _WIN32
    return fopen(path, "rb");
#else
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    FILE *f = fd >= 0 ? fdopen(fd, "rb") : NULL;
    if (fd >= 0 && !f) close(fd);
    return f;
#endif
}

typedef struct {
    uint32_t state[5];
    uint64_t bitlen;
    unsigned char buf[64];
    size_t buflen;
} sha1_ctx;

static uint32_t sha1_rol(uint32_t v, int bits) {
    return (v << bits) | (v >> (32 - bits));
}

static void sha1_block(sha1_ctx *ctx, const unsigned char *p) {
    uint32_t w[80];
    int i;
    for (i = 0; i < 16; i++) {
        w[i] = ((uint32_t)p[i * 4] << 24) | ((uint32_t)p[i * 4 + 1] << 16) |
               ((uint32_t)p[i * 4 + 2] << 8) | (uint32_t)p[i * 4 + 3];
    }
    for (i = 16; i < 80; i++) {
        w[i] = sha1_rol(w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16], 1);
    }

    uint32_t a = ctx->state[0], b = ctx->state[1], c = ctx->state[2];
    uint32_t d = ctx->state[3], e = ctx->state[4];

    for (i = 0; i < 80; i++) {
        uint32_t f, k;
        if (i < 20) { f = (b & c) | ((~b) & d); k = 0x5A827999u; }
        else if (i < 40) { f = b ^ c ^ d; k = 0x6ED9EBA1u; }
        else if (i < 60) { f = (b & c) | (b & d) | (c & d); k = 0x8F1BBCDCu; }
        else { f = b ^ c ^ d; k = 0xCA62C1D6u; }
        uint32_t tmp = sha1_rol(a, 5) + f + e + k + w[i];
        e = d; d = c; c = sha1_rol(b, 30); b = a; a = tmp;
    }

    ctx->state[0] += a; ctx->state[1] += b; ctx->state[2] += c;
    ctx->state[3] += d; ctx->state[4] += e;
}

static void sha1_init(sha1_ctx *ctx) {
    ctx->state[0] = 0x67452301u; ctx->state[1] = 0xEFCDAB89u;
    ctx->state[2] = 0x98BADCFEu; ctx->state[3] = 0x10325476u;
    ctx->state[4] = 0xC3D2E1F0u;
    ctx->bitlen = 0;
    ctx->buflen = 0;
}

static void sha1_update(sha1_ctx *ctx, const unsigned char *data, size_t len) {
    ctx->bitlen += (uint64_t)len * 8;
    while (len > 0) {
        size_t take = 64 - ctx->buflen;
        if (take > len) take = len;
        memcpy(ctx->buf + ctx->buflen, data, take);
        ctx->buflen += take;
        data += take;
        len -= take;
        if (ctx->buflen == 64) {
            sha1_block(ctx, ctx->buf);
            ctx->buflen = 0;
        }
    }
}

static void sha1_final(sha1_ctx *ctx, unsigned char out[20]) {
    unsigned char pad = 0x80;
    uint64_t bitlen = ctx->bitlen;
    sha1_update(ctx, &pad, 1);
    unsigned char zero = 0;
    while (ctx->buflen != 56) sha1_update(ctx, &zero, 1);
    unsigned char lenbuf[8];
    for (int i = 0; i < 8; i++) lenbuf[i] = (unsigned char)(bitlen >> (56 - 8 * i));
    
    memcpy(ctx->buf + ctx->buflen, lenbuf, 8);
    sha1_block(ctx, ctx->buf);
    for (int i = 0; i < 5; i++) {
        out[i * 4] = (unsigned char)(ctx->state[i] >> 24);
        out[i * 4 + 1] = (unsigned char)(ctx->state[i] >> 16);
        out[i * 4 + 2] = (unsigned char)(ctx->state[i] >> 8);
        out[i * 4 + 3] = (unsigned char)(ctx->state[i]);
    }
}

void sha1_hex16(const unsigned char *data, size_t len, char out[17]) {
    static const char *hexd = "0123456789abcdef";
    sha1_ctx ctx;
    unsigned char digest[20];
    sha1_init(&ctx);
    sha1_update(&ctx, data, len);
    sha1_final(&ctx, digest);
    for (int i = 0; i < 8; i++) {
        out[i * 2] = hexd[(digest[i] >> 4) & 0xF];
        out[i * 2 + 1] = hexd[digest[i] & 0xF];
    }
    out[16] = '\0';
}


size_t trim_sidecar_trailing(char *buf, size_t len) {
    while (len > 0 &&
           (buf[len - 1] == '\n' || buf[len - 1] == '\r' ||
            buf[len - 1] == ' ' || buf[len - 1] == '\t')) {
        buf[--len] = '\0';
    }
    return len;
}


int door_env_value_is_falsy(const char *value) {
    if (!value) return 0;
    size_t len = strlen(value);
    if (len == 0 || len >= 8) return 0;
    char lower[8];
    for (size_t i = 0; i < len; i++) {
        char c = value[i];
        lower[i] = (c >= 'A' && c <= 'Z') ? (char)(c - 'A' + 'a') : c;
    }
    lower[len] = '\0';
    return strcmp(lower, "0") == 0 || strcmp(lower, "false") == 0 ||
           strcmp(lower, "no") == 0 || strcmp(lower, "off") == 0;
}


static const char *door_line_value(const char **cursor, const char *key, size_t *len) {
    size_t key_len = strlen(key);
    while (**cursor) {
        const char *line = *cursor;
        size_t n = strcspn(line, "\r\n");
        *cursor = line + n;
        *cursor += strspn(*cursor, "\r\n");
        if (n > key_len && strncmp(line, key, key_len) == 0) {
            *len = n - key_len;
            return line + key_len;
        }
    }
    return NULL;
}

static int door_argv0_is(const char *argv0, const char *name) {
    const char *own = argv0;
    for (const char *c = argv0; *c; c++) if (*c == '/' || *c == '\\') own = c + 1;
    size_t len = strlen(name);
    if (strncmp(own, name, len) != 0) return 0;
    const char *rest = own + len;
    return !*rest || strcmp(rest, ".exe") == 0 || strcmp(rest, ".EXE") == 0;
}

int door_native_takes(const char *name, int argc, const char *const *argv, const char *routes, char digest[65]) {
    if (!name || !routes || !argv || argc < 1 || !argv[0]) return 0;
    int command = strcmp(name, "coordinator-invoke") != 0;
    if (command ? !door_argv0_is(argv[0], name) : argc < 2 || !argv[1]) return 0;
    int params = 0;
    for (int i = 2; !command && i < argc; i++) {
        const char *arg = argv[i];
        if (!arg) return 0;
        if (strcmp(arg, "--bare") == 0) continue;
        if (strcmp(arg, "--repo") == 0 || strcmp(arg, DOOR_PARAMS_FILE_FLAG) == 0) {
            if (++i >= argc) return 0;
        } else if (arg[0] == '-' || params++) {
            return 0;
        }
    }
    size_t len = 0;
    const char *cursor = routes;
    const char *value = door_line_value(&cursor, "sha256 ", &len);
    if (!value || len != 64 || strspn(value, "0123456789abcdef") != 64) return 0;
    memcpy(digest, value, 64);
    digest[64] = '\0';
    cursor = routes;
    const char *wanted = command ? name : argv[1];
    while ((value = door_line_value(&cursor, command ? "command " : "route ", &len)) != NULL) {
        if (strlen(wanted) == len && memcmp(wanted, value, len) == 0) return 1;
    }
    return 0;
}

static int door_hook_is_before_a_tool(const char *payload, size_t plen);

/* A hook list from before `hooks.dispatch_event` names one check a row. The native program knows these names and answers each
 * by itself. `hooks.foreign_hook*` runs somebody else's script, and a submission is taken by its own row: neither is asked. */
static int door_hook_is_old_check(const char *op, const char *payload, size_t plen) {
    static const char start[] = "hooks.", foreign[] = "hooks.foreign_hook";
    const char *name = op + (sizeof start - 1);
    if (strncmp(op, start, sizeof start - 1) != 0 || !*name ||
        name[strspn(name, "abcdefghijklmnopqrstuvwxyz0123456789_")] || strncmp(op, foreign, sizeof foreign - 1) == 0) return 0;
    return !door_hook_op_is_submit(op) && door_hook_is_before_a_tool(payload, plen);
}

int door_native_answers_hook(const char *op, const char *payload, size_t plen, int delivered) {
    if (!op || !payload) return DOOR_NATIVE_HOOK_NOT_ASKED;
    if (strcmp(op, DOOR_NATIVE_HOOK_OP) != 0) {
        return door_hook_is_old_check(op, payload, plen) && (!delivered || door_hook_call_is_only_judged(op, payload, plen))
                   ? DOOR_NATIVE_HOOK_JUDGED : DOOR_NATIVE_HOOK_NOT_ASKED;
    }
    if (door_hook_call_is_only_judged(op, payload, plen)) return DOOR_NATIVE_HOOK_JUDGED;
    buf_t event = {0};
    int has_event = !delivered && buf_init(&event, 32) && door_hook_event_name(payload, plen, &event) && event.data[0];
    free(event.data);
    return has_event ? DOOR_NATIVE_HOOK_ONCE : DOOR_NATIVE_HOOK_NOT_ASKED;
}

/* Equal but for case and the blanks around `text`. */
static int dc_same_word(const char *text, const char *word) {
    while (*text == ' ' || *text == '\t') text++;
    for (; *word; text++, word++) {
        char c = *text >= 'A' && *text <= 'Z' ? (char)(*text + 32) : *text;
        char w = *word >= 'A' && *word <= 'Z' ? (char)(*word + 32) : *word;
        if (c != w) return 0;
    }
    while (*text == ' ' || *text == '\t') text++;
    return !*text;
}

/* The native program's own rule: who.rs :: of_hook. */
static int door_hook_is_workers(const char *payload, size_t plen) {
    static const char *const no[] = {"", "0", "false", "no"};
    static const char *const roles[] = {"worker", "reviewer", "subagent", "workflow-agent", "agent"};
    const char *marked = dc_getenv("COORDINATOR_AGENT_WORKER");
    int is_marked = marked != NULL;
    for (size_t i = 0; is_marked && i < sizeof no / sizeof no[0]; i++) is_marked = !dc_same_word(marked, no[i]);
    if (is_marked) return 1;
    const char *role = dc_getenv("COORDINATOR_AGENT_ROLE");
    for (size_t i = 0; role && i < sizeof roles / sizeof roles[0]; i++) if (dc_same_word(role, roles[i])) return 1;
    buf_t id = {0};
    if (!buf_init(&id, 64)) return 0;
    int is_workers = door_json_top_string(payload, plen, "agent_id", &id) && id.len > 1;
    id.len = 0;
    const char *parent = dc_getenv("COORDINATOR_PARENT_SESSION_ID");
    if (!is_workers && parent && parent[0]) {
        is_workers = !(door_json_top_string(payload, plen, "session_id", &id) && dc_same_word(parent, id.data));
    }
    free(id.data);
    return is_workers;
}

int door_hook_brings_role(const char *op, const char *payload, size_t plen) {
    buf_t event = {0};
    int is_start = op && payload && strcmp(op, DOOR_NATIVE_HOOK_OP) == 0 && buf_init(&event, 32) &&
                   door_hook_event_name(payload, plen, &event) && strcmp(event.data, "SessionStart") == 0;
    free(event.data);
    return is_start && !door_hook_is_workers(payload, plen);
}

static int door_holds(const char *text, size_t len, const char *word) {
    size_t n = strlen(word);
    for (size_t i = 0; i + n <= len; i++) if (memcmp(text + i, word, n) == 0) return 1;
    return 0;
}

#define DOOR_ROLE_HEADING "## Your Role"
/* trap: the native program writes the line that points to the page too, and not every role text has the heading. */
#define DOOR_ROLE_PYTHON_LINE "You are the EM for this session."

/* Where the text of the string member `name` begins, at whatever depth: a quote inside a string is escaped, so
 * nothing in a text looks like this. NULL when there is none. */
static const char *door_string_starts(const char *text, size_t len, const char *name) {
    size_t n = strlen(name);
    for (size_t i = 0; i + n + 4 < len; i++) {
        if (text[i] != '"' || memcmp(text + i + 1, name, n) != 0 || text[i + 1 + n] != '"') continue;
        size_t at = i + n + 2;
        while (at < len && (text[at] == ' ' || text[at] == ':')) at++;
        if (at < len && text[at] == '"') return text + at + 1;
    }
    return NULL;
}

int door_add_role_notice(buf_t *out, const char *op, const char *payload, size_t plen, const char *answer, size_t len,
                         int is_python) {
    if (!door_hook_brings_role(op, payload, plen) || door_holds(answer, len, DOOR_ROLE_HEADING)) return 0;
    if (!is_python && !door_holds(answer, len, DOOR_ROLE_PYTHON_LINE)) return 0;
    const char *plugin = dc_getenv("CLAUDE_PLUGIN_ROOT");
    char path[4096], text[4600];
    struct stat st;
    int n = snprintf(path, sizeof path, "%s/snippets/agent-role-em.md", plugin ? plugin : "");
    if (!plugin || !plugin[0] || n < 0 || n >= (int)sizeof path || stat(dc_path(path, 0), &st) != 0) return 0;
    snprintf(text, sizeof text,
             "coordinator: this session has NO role text, because the native program did not answer its start. "
             "Read %s. Why: python -m coordinator_core.install.native_engine status\n\n", path);
    const char *start = memchr(answer, '{', len);
    if (!start) return 0;
    const char *said[2] = {door_string_starts(answer, len, "systemMessage"),
                           door_string_starts(answer, len, "additionalContext")};
    if (!said[1] && door_holds(answer, len, "\"hookSpecificOutput\"")) return 0;
    const char *end = answer + len, *next = start + 1;
    while (next < end && (*next == ' ' || *next == '\n' || *next == '\r' || *next == '\t')) next++;
    int ok = buf_append(out, answer, (size_t)(start + 1 - answer));
    if (!said[0]) {
        ok &= buf_append_cstr(out, "\"systemMessage\": \"") && buf_append_json_escaped(out, text, strlen(text) - 2) &&
              buf_append_cstr(out, "\"");
    }
    if (!said[1]) {
        ok &= buf_append_cstr(out, said[0] ? "" : ", ") &&
              buf_append_cstr(out, "\"hookSpecificOutput\": {\"hookEventName\": \"SessionStart\", \"additionalContext\": \"") &&
              buf_append_json_escaped(out, text, strlen(text)) && buf_append_cstr(out, "\"}");
    }
    if (!(said[0] && said[1]) && next < end && *next != '}') ok &= buf_append_cstr(out, ", ");
    const char *from = start + 1;
    int is_context_first = said[0] && said[1] && said[1] < said[0];
    for (int i = 0; i < 2; i++) {
        const char *at = said[is_context_first ? 1 - i : i];
        if (!at) continue;
        ok &= buf_append(out, from, (size_t)(at - from)) && buf_append_json_escaped(out, text, strlen(text));
        from = at;
    }
    return ok && buf_append(out, from, (size_t)(end - from));
}

int door_native_hook_judged(const char *answer, size_t len) {
    buf_t said = {(char *)answer, len, len};
    if (door_cold_reply_unjudged(&said)) return 0;
    return !door_holds(answer, len, "Not checked:") || door_holds(answer, len, "\"permissionDecision\": \"deny\"");
}

int buf_init(buf_t *b, size_t initial_cap) {
    b->data = (char *)malloc(initial_cap);
    if (!b->data) return 0;
    b->len = 0;
    b->cap = initial_cap;
    return 1;
}

static int buf_reserve(buf_t *b, size_t extra) {
    if (b->len + extra <= b->cap) return 1;
    size_t new_cap = b->cap * 2;
    while (new_cap < b->len + extra) new_cap *= 2;
    char *grown = (char *)realloc(b->data, new_cap);
    if (!grown) return 0;
    b->data = grown;
    b->cap = new_cap;
    return 1;
}

int buf_append(buf_t *b, const char *data, size_t len) {
    if (!buf_reserve(b, len)) return 0;
    memcpy(b->data + b->len, data, len);
    b->len += len;
    return 1;
}

int buf_append_cstr(buf_t *b, const char *s) {
    return buf_append(b, s, strlen(s));
}

int buf_append_json_escaped(buf_t *b, const char *s, size_t len) {
    for (size_t i = 0; i < len; i++) {
        unsigned char c = (unsigned char)s[i];
        switch (c) {
            case '"': if (!buf_append_cstr(b, "\\\"")) return 0; break;
            case '\\': if (!buf_append_cstr(b, "\\\\")) return 0; break;
            case '\n': if (!buf_append_cstr(b, "\\n")) return 0; break;
            case '\r': if (!buf_append_cstr(b, "\\r")) return 0; break;
            case '\t': if (!buf_append_cstr(b, "\\t")) return 0; break;
            default:
                if (c < 0x20) {
                    char esc[8];
                    snprintf(esc, sizeof(esc), "\\u%04x", c);
                    if (!buf_append_cstr(b, esc)) return 0;
                } else {
                    if (!buf_append(b, (const char *)&c, 1)) return 0;
                }
        }
    }
    return 1;
}


typedef struct { const char *p, *end; } cursor_t;

static void skip_ws(cursor_t *c) {
    while (c->p < c->end && (*c->p == ' ' || *c->p == '\t' || *c->p == '\n' || *c->p == '\r')) c->p++;
}

/* Parses a JSON string starting at `c->p` (which must point at the opening
 * quote). On success advances `c->p` past the closing quote and, if `out`
 * is non-NULL, appends the UNESCAPED UTF-8 content to `out`. Returns 0 on
 * any malformed input. */
static int parse_json_string(cursor_t *c, buf_t *out) {
    if (c->p >= c->end || *c->p != '"') return 0;
    c->p++;
    while (c->p < c->end && *c->p != '"') {
        unsigned char ch = (unsigned char)*c->p;
        if (ch == '\\') {
            c->p++;
            if (c->p >= c->end) return 0;
            char esc = *c->p;
            char lit;
            switch (esc) {
                case '"': lit = '"'; break;
                case '\\': lit = '\\'; break;
                case '/': lit = '/'; break;
                case 'n': lit = '\n'; break;
                case 't': lit = '\t'; break;
                case 'r': lit = '\r'; break;
                case 'b': lit = '\b'; break;
                case 'f': lit = '\f'; break;
                case 'u': {
                    if (c->p + 4 >= c->end) return 0;
                    char hex[5] = { c->p[1], c->p[2], c->p[3], c->p[4], 0 };
                    unsigned int cp = (unsigned int)strtoul(hex, NULL, 16);
                    c->p += 4;
                    
                    if (cp >= 0xD800 && cp <= 0xDBFF &&
                        c->p + 6 < c->end && c->p[1] == '\\' && c->p[2] == 'u') {
                        char hex2[5] = { c->p[3], c->p[4], c->p[5], c->p[6], 0 };
                        unsigned int low = (unsigned int)strtoul(hex2, NULL, 16);
                        if (low >= 0xDC00 && low <= 0xDFFF) {
                            cp = 0x10000 + ((cp - 0xD800) << 10) + (low - 0xDC00);
                            c->p += 6;
                        }
                    }
                    unsigned char u8[4];
                    int n;
                    if (cp < 0x80) { u8[0] = (unsigned char)cp; n = 1; }
                    else if (cp < 0x800) {
                        u8[0] = (unsigned char)(0xC0 | (cp >> 6));
                        u8[1] = (unsigned char)(0x80 | (cp & 0x3F));
                        n = 2;
                    } else if (cp < 0x10000) {
                        u8[0] = (unsigned char)(0xE0 | (cp >> 12));
                        u8[1] = (unsigned char)(0x80 | ((cp >> 6) & 0x3F));
                        u8[2] = (unsigned char)(0x80 | (cp & 0x3F));
                        n = 3;
                    } else {
                        u8[0] = (unsigned char)(0xF0 | (cp >> 18));
                        u8[1] = (unsigned char)(0x80 | ((cp >> 12) & 0x3F));
                        u8[2] = (unsigned char)(0x80 | ((cp >> 6) & 0x3F));
                        u8[3] = (unsigned char)(0x80 | (cp & 0x3F));
                        n = 4;
                    }
                    if (out && !buf_append(out, (const char *)u8, (size_t)n)) return 0;
                    c->p++;
                    continue;
                }
                default: return 0;
            }
            if (out && !buf_append(out, &lit, 1)) return 0;
            c->p++;
        } else {
            if (out && !buf_append(out, (const char *)&ch, 1)) return 0;
            c->p++;
        }
    }
    if (c->p >= c->end) return 0; 
    c->p++; 
    return 1;
}


static int private_decimal(const char *p, size_t n, uint64_t *out) {
    uint64_t value = 0;
    if (!n || (n > 1 && p[0] == '0')) return 0;
    for (size_t i = 0; i < n; i++) {
        if (p[i] < '0' || p[i] > '9') return 0;
        unsigned digit = (unsigned)(p[i] - '0');
        if (value > (UINT64_MAX - digit) / 10) return 0;
        value = value * 10 + digit;
    }
    *out = value;
    return 1;
}
static int private_hex(const char *p, size_t n) {
    if (strlen(p) != n) return 0;
    for (size_t i = 0; i < n; i++)
        if (!((p[i] >= '0' && p[i] <= '9') || (p[i] >= 'a' && p[i] <= 'f'))) return 0;
    return 1;
}
/* Private schema alone requires strict escapes; legacy parser behavior stays unchanged. */
static int private_u16(const char *p, unsigned *out) {
    unsigned n = 0;
    for (int i = 0; i < 4; i++) {
        unsigned char ch = (unsigned char)p[i];
        unsigned v;
        if (ch >= '0' && ch <= '9') v = ch - '0';
        else if (ch >= 'a' && ch <= 'f') v = ch - 'a' + 10;
        else if (ch >= 'A' && ch <= 'F') v = ch - 'A' + 10;
        else return 0;
        n = (n << 4) | v;
    }
    *out = n; return 1;
}
static int private_escapes(const char *p, size_t n) {
    int quoted = 0;
    for (size_t i = 0; i < n; i++) {
        unsigned char ch = (unsigned char)p[i];
        if (ch == '"') { quoted = !quoted; continue; }
        if (!quoted) continue;
        if (ch < 32) return 0;
        if (ch != '\\') continue;
        if (++i >= n) return 0;
        if (p[i] != 'u') { if (!strchr("\"\\/bfnrt", p[i])) return 0; continue; }
        unsigned cp;
        if (n - i <= 4 || !private_u16(p+i+1, &cp)) return 0;
        i += 4;
        if (cp >= 0xdc00 && cp <= 0xdfff) return 0;
        if (cp >= 0xd800 && cp <= 0xdbff) {
            unsigned low;
            if (n - i <= 6 || p[i+1] != '\\' || p[i+2] != 'u' ||
                !private_u16(p+i+3, &low) || low < 0xdc00 || low > 0xdfff) return 0;
            i += 6;
        }
    }
    return !quoted;
}
int door_parse_private_binding(const char *json, size_t len, door_private_binding_t *out) {
    static const char *keys[] = {"schema_version", "fire_id", "engine_root", "engine_token",
        "settings_home", "repo_root", "bindings_path", "server_pid", "server_creation_time_ft",
        "source_sha", "script_sha256"};
    if (!json || !out || !len || len > 65536 || !private_escapes(json, len)) return 0;
    memset(out, 0, sizeof(*out));
    cursor_t c = {json, json + len};
    skip_ws(&c);
    if (c.p == c.end || *c.p++ != '{') return 0;
    unsigned seen = 0;
    for (;;) {
        skip_ws(&c);
        buf_t key;
        if (!buf_init(&key, 64)) return 0;
        int valid = parse_json_string(&c, &key) && key.len < 64 &&
                    !memchr(key.data, 0, key.len) && buf_append(&key, "", 1);
        int field = -1;
        if (valid) for (int i = 0; i < 11; i++) if (strcmp(key.data, keys[i]) == 0) field = i;
        free(key.data);
        if (field < 0 || (seen & (1u << field))) return 0;
        seen |= 1u << field;
        skip_ws(&c);
        if (c.p == c.end || *c.p++ != ':') return 0;
        skip_ws(&c);
        if (field == 0 || field == 7) {
            const char *start = c.p;
            while (c.p < c.end && *c.p >= '0' && *c.p <= '9') c.p++;
            uint64_t number;
            if (!private_decimal(start, (size_t)(c.p - start), &number)) return 0;
            if (field == 0) { if (number != 1) return 0; }
            else { if (!number || number > UINT32_MAX) return 0; out->server_pid = (uint32_t)number; }
        } else {
            buf_t value;
            if (!buf_init(&value, 128)) return 0;
            valid = parse_json_string(&c, &value) && value.len > 0;
            for (size_t i = 0; valid && i < value.len; i++) if ((unsigned char)value.data[i] < 32) valid = 0;
            size_t n = value.len;
            if (valid) valid = buf_append(&value, "", 1);
            char *dest = NULL; size_t cap = 0;
            switch (field) {
                case 1: dest = out->fire_id; cap = sizeof out->fire_id; break;
                case 2: dest = out->engine_root; cap = sizeof out->engine_root; break;
                case 3: dest = out->engine_token; cap = sizeof out->engine_token; break;
                case 4: dest = out->settings_home; cap = sizeof out->settings_home; break;
                case 5: dest = out->repo_root; cap = sizeof out->repo_root; break;
                case 6: dest = out->bindings_path; cap = sizeof out->bindings_path; break;
                case 9: dest = out->source_sha; cap = sizeof out->source_sha; break;
                case 10: dest = out->script_sha256; cap = sizeof out->script_sha256; break;
                case 8: valid = valid && private_decimal(value.data, n, &out->server_creation_time_ft) && out->server_creation_time_ft != 0; break;
            }
            if (dest) { valid = valid && n < cap; if (valid) memcpy(dest, value.data, n + 1); }
            free(value.data);
            if (!valid) return 0;
        }
        skip_ws(&c);
        if (c.p == c.end) return 0;
        char next = *c.p++;
        if (next == '}') break;
        if (next != ',') return 0;
    }
    skip_ws(&c);
    return c.p == c.end && seen == 2047 && private_hex(out->fire_id, 32) &&
        private_hex(out->engine_token, 16) && private_hex(out->source_sha, 40) && private_hex(out->script_sha256, 64);
}


static int skip_json_value(cursor_t *c) {
    skip_ws(c);
    if (c->p >= c->end) return 0;
    char ch = *c->p;
    if (ch == '"') return parse_json_string(c, NULL);
    if (ch == '{' || ch == '[') {
        char close = (ch == '{') ? '}' : ']';
        int depth = 1;
        c->p++;
        while (c->p < c->end && depth > 0) {
            skip_ws(c);
            if (c->p >= c->end) return 0;
            if (*c->p == '"') {
                if (!parse_json_string(c, NULL)) return 0;
                continue;
            }
            if (*c->p == ch) depth++;
            else if (*c->p == close) depth--;
            c->p++;
        }
        return depth == 0;
    }
    
    while (c->p < c->end && *c->p != ',' && *c->p != '}' && *c->p != ']' &&
           *c->p != ' ' && *c->p != '\t' && *c->p != '\n' && *c->p != '\r') {
        c->p++;
    }
    return c->p > c->end ? 0 : 1;
}


/* The bytes of the UTF-8 character at `p`, 0 when there is no valid one. */
static size_t serve_utf8_char(const unsigned char *p, size_t len) {
    unsigned char ch = p[0], lo = 0x80, hi = 0xBF;
    size_t more;
    if (ch < 0x80) return 1;
    if (ch >= 0xC2 && ch <= 0xDF) more = 1;
    else if (ch >= 0xE0 && ch <= 0xEF) {
        more = 2;
        if (ch == 0xE0) lo = 0xA0;
        if (ch == 0xED) hi = 0x9F;
    } else if (ch >= 0xF0 && ch <= 0xF4) {
        more = 3;
        if (ch == 0xF0) lo = 0x90;
        if (ch == 0xF4) hi = 0x8F;
    } else return 0;
    if (len <= more || p[1] < lo || p[1] > hi) return 0;
    for (size_t k = 2; k <= more; k++)
        if (p[k] < 0x80 || p[k] > 0xBF) return 0;
    return more + 1;
}

/* The length of the valid UTF-8 at the start of `data`. */
static size_t serve_utf8_run(const char *data, size_t len) {
    size_t i = 0, n;
    while (i < len && (n = serve_utf8_char((const unsigned char *)data + i, len - i)) > 0) i += n;
    return i;
}

static int serve_utf8_ok(const char *data, size_t len) { return serve_utf8_run(data, len) == len; }

/* How many bytes one U+FFFD stands for where there is no character: the start of one that breaks off, or a byte. */
static size_t serve_utf8_broken(const unsigned char *p, size_t len) {
    char whole[4] = {(char)p[0], (char)0x80, (char)0x80, (char)0x80};
    size_t more = p[0] >= 0xF0 ? 3 : p[0] >= 0xE0 ? 2 : p[0] >= 0xC2 ? 1 : 0, n = 1;
    for (; n < more && n < len; n++) {
        whole[n] = (char)p[n];
        if (!serve_utf8_char((const unsigned char *)whole, more + 1)) break;
    }
    return n;
}

/* Each byte that is not UTF-8 becomes U+FFFD: a dropped answer would make the caller run the
 * command a second time. */
static int serve_append_text(buf_t *b, const buf_t *text) {
    for (size_t at = 0; text && at < text->len;) {
        size_t run = serve_utf8_run(text->data + at, text->len - at);
        if (run && !buf_append_json_escaped(b, text->data + at, run)) return 0;
        at += run;
        if (at < text->len && !buf_append_cstr(b, "\xEF\xBF\xBD")) return 0;
        at += at < text->len;
    }
    return 1;
}

/* Reads one strictly valid JSON string at `c->p` into a new NUL-terminated `*out` (NULL `out`:
 * check only). Returns 0 with `*why` set, owning nothing. */
static int serve_string(cursor_t *c, char **out, size_t *out_len, const char **why) {
    const char *start = c->p, *p = c->p;
    if (p >= c->end || *p != '"') { *why = "expected a string"; return 0; }
    for (p++; p < c->end && *p != '"'; p++)
        if (*p == '\\' && ++p >= c->end) break;
    if (p >= c->end) { *why = "unterminated string"; return 0; }
    size_t token = (size_t)(p + 1 - start);
    if (!private_escapes(start, token)) { *why = "bad escape or control character in a string"; return 0; }
    if (!serve_utf8_ok(start, token)) { *why = "invalid UTF-8"; return 0; }
    buf_t text;
    if (!buf_init(&text, token)) { *why = "out of memory"; return 0; }
    if (!parse_json_string(c, &text)) { free(text.data); *why = "malformed string"; return 0; }
    if (memchr(text.data, 0, text.len)) { free(text.data); *why = "NUL in a string"; return 0; }
    if (!out) { free(text.data); return 1; }
    if (!buf_append(&text, "", 1)) { free(text.data); *why = "out of memory"; return 0; }
    *out = text.data;
    if (out_len) *out_len = text.len - 1;
    return 1;
}

static int serve_digits(cursor_t *c) {
    const char *start = c->p;
    while (c->p < c->end && *c->p >= '0' && *c->p <= '9') c->p++;
    return c->p > start;
}

static int serve_number(cursor_t *c) {
    if (c->p < c->end && *c->p == '-') c->p++;
    if (c->p < c->end && *c->p == '0') c->p++;
    else if (!serve_digits(c)) return 0;
    if (c->p < c->end && *c->p == '.') { c->p++; if (!serve_digits(c)) return 0; }
    if (c->p < c->end && (*c->p == 'e' || *c->p == 'E')) {
        c->p++;
        if (c->p < c->end && (*c->p == '+' || *c->p == '-')) c->p++;
        if (!serve_digits(c)) return 0;
    }
    return 1;
}

static int serve_literal(cursor_t *c, const char *word) {
    size_t n = strlen(word);
    if ((size_t)(c->end - c->p) < n || memcmp(c->p, word, n) != 0) return 0;
    c->p += n;
    return 1;
}

static int serve_punct(cursor_t *c, char want) {
    skip_ws(c);
    if (c->p >= c->end || *c->p != want) return 0;
    c->p++;
    return 1;
}

/* After an element: 1 when another follows, 0 when `close` ended the list, -1 when malformed. */
static int serve_more(cursor_t *c, char close) {
    if (serve_punct(c, ',')) { skip_ws(c); return 1; }
    return serve_punct(c, close) ? 0 : -1;
}

/* Strict, unlike skip_json_value, which accepts input such as `{"x":[}]}`. */
static int serve_skip_value(cursor_t *c, int depth, const char **why) {
    skip_ws(c);
    *why = "malformed JSON";
    if (c->p >= c->end) return 0;
    char ch = *c->p;
    if (ch == '"') return serve_string(c, NULL, NULL, why);
    if (ch != '{' && ch != '[') {
        if (ch == 't') return serve_literal(c, "true");
        if (ch == 'f') return serve_literal(c, "false");
        if (ch == 'n') return serve_literal(c, "null");
        return serve_number(c);
    }
    if (depth >= 64) { *why = "nested too deeply"; return 0; }
    char close = ch == '{' ? '}' : ']';
    c->p++;
    if (serve_punct(c, close)) return 1;
    skip_ws(c);
    int more;
    do {
        if (ch == '{') {
            if (!serve_string(c, NULL, NULL, why)) return 0;
            if (!serve_punct(c, ':')) { *why = "malformed JSON"; return 0; }
        }
        if (!serve_skip_value(c, depth + 1, why)) return 0;
        *why = "malformed JSON";
        more = serve_more(c, close);
    } while (more > 0);
    return more == 0;
}

static int serve_read_id(cursor_t *c, door_serve_request_t *req, const char **why) {
    const char *start = c->p;
    if (c->p < c->end && *c->p == '"') {
        if (!serve_string(c, NULL, NULL, why)) return 0;
    } else {
        *why = "id is not a number or string";
        if (!serve_number(c)) return 0;
        if (c->p < c->end && !strchr(" \t\r\n,}", *c->p)) return 0;
    }
    size_t n = (size_t)(c->p - start);
    req->id = (char *)malloc(n + 1);
    if (!req->id) { *why = "out of memory"; return 0; }
    memcpy(req->id, start, n);
    req->id[n] = '\0';
    return 1;
}

static int serve_read_args(cursor_t *c, door_serve_request_t *req, const char **why) {
    if (!serve_punct(c, '[')) { *why = "args is not an array of strings"; return 0; }
    size_t cap = 8;
    req->argv = (char **)calloc(cap, sizeof *req->argv);
    if (!req->argv) { *why = "out of memory"; return 0; }
    if (serve_punct(c, ']')) return 1;
    skip_ws(c);
    int more;
    do {
        if (c->p < c->end && *c->p != '"') { *why = "args is not an array of strings"; return 0; }
        char *item;
        if (!serve_string(c, &item, NULL, why)) return 0;
        if ((size_t)req->argc + 2 > cap) {
            char **grown = (char **)realloc(req->argv, cap * 2 * sizeof *grown);
            if (!grown) { free(item); *why = "out of memory"; return 0; }
            req->argv = grown;
            cap *= 2;
        }
        req->argv[req->argc++] = item;
        req->argv[req->argc] = NULL;
        more = serve_more(c, ']');
    } while (more > 0);
    if (more < 0) *why = "malformed JSON";
    return more == 0;
}

static int serve_read_env(cursor_t *c, door_serve_request_t *req, const char **why) {
    if (!serve_punct(c, '{')) { *why = "env is not an object of strings"; return 0; }
    req->has_env = 1;
    if (serve_punct(c, '}')) return 1;
    skip_ws(c);
    size_t cap = 0;
    int more;
    do {
        if (req->envc == cap) {
            size_t want = cap ? cap * 2 : 64;
            door_serve_env_t *grown = (door_serve_env_t *)realloc(req->env, want * sizeof *grown);
            if (!grown) { *why = "out of memory"; return 0; }
            req->env = grown;
            cap = want;
        }
        char *name, *value;
        if (!serve_string(c, &name, NULL, why)) return 0;
        if (!serve_punct(c, ':')) { free(name); *why = "malformed JSON"; return 0; }
        skip_ws(c);
        if (c->p < c->end && *c->p != '"') { free(name); *why = "env is not an object of strings"; return 0; }
        if (!serve_string(c, &value, NULL, why)) { free(name); return 0; }
        req->env[req->envc].name = name;
        req->env[req->envc++].value = value;
        more = serve_more(c, '}');
    } while (more > 0);
    if (more < 0) *why = "malformed JSON";
    return more == 0;
}

int door_serve_parse(const char *line, size_t len, door_serve_request_t *req, const char **why) {
    static const char *const fields[] = {"id", "args", "stdin", "env", "cwd"};
    memset(req, 0, sizeof *req);
    while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r')) len--;
    if (len > DOOR_SERVE_LINE_MAX) { *why = "line too long"; return 0; }
    cursor_t c = {line, line + len};
    if (!serve_punct(&c, '{')) { *why = "not a JSON object"; return 0; }
    unsigned seen = 0;
    int more = !serve_punct(&c, '}');
    if (more) skip_ws(&c);
    while (more > 0) {
        char *key;
        if (!serve_string(&c, &key, NULL, why)) return 0;
        int field = -1;
        for (int i = 0; i < 5; i++) if (strcmp(key, fields[i]) == 0) field = i;
        free(key);
        if (field >= 0) {
            if (seen & (1u << field)) { *why = "duplicate field"; return 0; }
            seen |= 1u << field;
        }
        if (!serve_punct(&c, ':')) { *why = "malformed JSON"; return 0; }
        skip_ws(&c);
        int read;
        switch (field) {
            case 0: read = serve_read_id(&c, req, why); break;
            case 1: read = serve_read_args(&c, req, why); break;
            case 2:
                read = c.p < c.end && *c.p == '"';
                if (!read) *why = "stdin is not a string";
                else read = serve_string(&c, &req->stdin_data, &req->stdin_len, why);
                break;
            case 3: read = serve_read_env(&c, req, why); break;
            case 4:
                read = c.p < c.end && *c.p == '"';
                if (!read) *why = "cwd is not a string";
                else read = serve_string(&c, &req->cwd, NULL, why);
                break;
            default: read = serve_skip_value(&c, 0, why); break;
        }
        if (!read) return 0;
        more = serve_more(&c, '}');
        if (more < 0) { *why = "malformed JSON"; return 0; }
    }
    skip_ws(&c);
    if (c.p != c.end) { *why = "bytes after the request"; return 0; }
    if (!req->id) { *why = "missing id"; return 0; }
    if (!req->argv) { *why = "missing args"; return 0; }
    if (!req->stdin_data && !(req->stdin_data = (char *)calloc(1, 1))) { *why = "out of memory"; return 0; }
    return 1;
}

void door_serve_request_free(door_serve_request_t *req) {
    free(req->id);
    for (int i = 0; i < req->argc; i++) free(req->argv[i]);
    free(req->argv);
    free(req->stdin_data);
    for (size_t i = 0; i < req->envc; i++) { free(req->env[i].name); free(req->env[i].value); }
    free(req->env);
    free(req->cwd);
    memset(req, 0, sizeof *req);
}

static const char b64_alphabet[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

static int b64_append(buf_t *b, const char *data, size_t len) {
    for (size_t i = 0; i < len; i += 3) {
        size_t left = len - i;
        unsigned v = (unsigned)(unsigned char)data[i] << 16;
        if (left > 1) v |= (unsigned)(unsigned char)data[i + 1] << 8;
        if (left > 2) v |= (unsigned char)data[i + 2];
        char quad[4] = {b64_alphabet[v >> 18], b64_alphabet[(v >> 12) & 63],
                        left > 1 ? b64_alphabet[(v >> 6) & 63] : '=', left > 2 ? b64_alphabet[v & 63] : '='};
        if (!buf_append(b, quad, 4)) return 0;
    }
    return 1;
}

static int b64_decode(const char *s, size_t len, buf_t *out) {
    if (len % 4) return 0;
    for (size_t i = 0; i < len; i += 4) {
        size_t pad = 0;
        if (i + 4 == len && s[i + 3] == '=') pad = s[i + 2] == '=' ? 2 : 1;
        unsigned v = 0;
        for (size_t k = 0; k < 4; k++) {
            const char *at = k < 4 - pad ? (const char *)memchr(b64_alphabet, s[i + k], 64) : b64_alphabet;
            if (!at) return 0;
            v = (v << 6) | (unsigned)(at - b64_alphabet);
        }
        char bytes[3] = {(char)(v >> 16), (char)(v >> 8), (char)v};
        if (!buf_append(out, bytes, 3 - pad)) return 0;
    }
    return 1;
}

static int serve_append_exact(buf_t *b, const char *key, const buf_t *text) {
    if (!text || serve_utf8_ok(text->data, text->len)) return 1;
    return buf_append_cstr(b, key) && b64_append(b, text->data, text->len) && buf_append_cstr(b, "\"");
}

int door_serve_answer(buf_t *b, const char *id, long code, const buf_t *out, const buf_t *err) {
    size_t before = b->len;
    char number[48];
    snprintf(number, sizeof number, ",\"code\":%ld,\"out\":\"", code);
    if (buf_append_cstr(b, "{\"id\":") && buf_append_cstr(b, id) && buf_append_cstr(b, number) &&
        serve_append_text(b, out) && buf_append_cstr(b, "\",\"err\":\"") && serve_append_text(b, err) &&
        buf_append_cstr(b, "\"") && serve_append_exact(b, ",\"out_b64\":\"", out) &&
        serve_append_exact(b, ",\"err_b64\":\"", err) && buf_append_cstr(b, "}\n"))
        return 1;
    b->len = before;
    return 0;
}

static int parse_json_int(cursor_t *c, long *out) {
    skip_ws(c);
    const char *start = c->p;
    if (c->p < c->end && *c->p == '-') c->p++;
    while (c->p < c->end && *c->p >= '0' && *c->p <= '9') c->p++;
    if (c->p == start) return 0;
    *out = strtol(start, NULL, 10);
    return 1;
}


static int parse_result_fields(cursor_t *c, result_fields_t *rf, buf_t b64[2]) {
    skip_ws(c);
    if (c->p >= c->end || *c->p != '{') return 0;
    c->p++;
    for (;;) {
        skip_ws(c);
        if (c->p >= c->end) return 0;
        if (*c->p == '}') { c->p++; return 1; }
        if (*c->p == ',') { c->p++; continue; }
        buf_t key;
        if (!buf_init(&key, 32)) return 0;
        if (!parse_json_string(c, &key)) { free(key.data); return 0; }
        skip_ws(c);
        if (c->p >= c->end || *c->p != ':') { free(key.data); return 0; }
        c->p++;
        skip_ws(c);

        int matched = 0;
        if (key.len == 6 && memcmp(key.data, "stdout", 6) == 0) {
            if (!parse_json_string(c, &rf->stdout_buf)) { free(key.data); return 0; }
            rf->have_stdout = 1;
            matched = 1;
        } else if (key.len == 6 && memcmp(key.data, "stderr", 6) == 0) {
            if (!parse_json_string(c, &rf->stderr_buf)) { free(key.data); return 0; }
            rf->have_stderr = 1;
            matched = 1;
        } else if (key.len == 9 && memcmp(key.data, "exit_code", 9) == 0) {
            if (!parse_json_int(c, &rf->exit_code)) { free(key.data); return 0; }
            rf->have_exit_code = 1;
            matched = 1;
        } else if (key.len == 5 && memcmp(key.data, "state", 5) == 0 && c->p < c->end && *c->p == '"') {
            buf_t state;
            if (!buf_init(&state, 16) || !parse_json_string(c, &state)) { free(key.data); return 0; }
            if (state.len < sizeof rf->state) memcpy(rf->state, state.data, state.len);
            free(state.data);
            matched = 1;
        } else if (key.len == 10 && (memcmp(key.data, "stdout_b64", 10) == 0 ||
                                     memcmp(key.data, "stderr_b64", 10) == 0)) {
            buf_t *bytes = &b64[memcmp(key.data, "stderr", 6) == 0];
            buf_t text;
            if (!buf_init(&text, 256) || !parse_json_string(c, &text)) { free(key.data); return 0; }
            free(bytes->data);
            int ok = buf_init(bytes, text.len + 1) && b64_decode(text.data, text.len, bytes);
            free(text.data);
            if (!ok) { free(key.data); return 0; }
            matched = 1;
        } else if (key.len == 6 && memcmp(key.data, "queued", 6) == 0 && c->end - c->p >= 4 &&
                   memcmp(c->p, "true", 4) == 0) {
            c->p += 4;
            rf->queued = 1;
            matched = 1;
        }
        free(key.data);
        if (!matched) {
            if (!skip_json_value(c)) return 0;
        }
    }
}

static int parse_result_object(cursor_t *c, result_fields_t *rf) {
    buf_t b64[2] = {{0, 0, 0}, {0, 0, 0}};
    int ok = parse_result_fields(c, rf, b64);
    if (ok && b64[0].data) {
        free(rf->stdout_buf.data);
        rf->stdout_buf = b64[0];
        rf->have_stdout = 1;
        b64[0].data = NULL;
    }
    if (ok && b64[1].data) {
        free(rf->stderr_buf.data);
        rf->stderr_buf = b64[1];
        rf->have_stderr = 1;
        b64[1].data = NULL;
    }
    free(b64[0].data);
    free(b64[1].data);
    return ok;
}


static int parse_error_object(cursor_t *c, long *code_out, int *have_code_out, buf_t *msg_out) {
    skip_ws(c);
    if (c->p >= c->end || *c->p != '{') return 0;
    c->p++;
    for (;;) {
        skip_ws(c);
        if (c->p >= c->end) return 0;
        if (*c->p == '}') { c->p++; return 1; }
        if (*c->p == ',') { c->p++; continue; }
        buf_t key;
        if (!buf_init(&key, 16)) return 0;
        if (!parse_json_string(c, &key)) { free(key.data); return 0; }
        skip_ws(c);
        if (c->p >= c->end || *c->p != ':') { free(key.data); return 0; }
        c->p++;
        skip_ws(c);
        if (key.len == 4 && memcmp(key.data, "code", 4) == 0) {
            free(key.data);
            if (!parse_json_int(c, code_out)) return 0;
            *have_code_out = 1;
        } else if (msg_out && key.len == 7 && memcmp(key.data, "message", 7) == 0 &&
                   c->p < c->end && *c->p == '"') {
            free(key.data);
            msg_out->len = 0;
            if (!parse_json_string(c, msg_out)) return 0;
        } else {
            free(key.data);
            if (!skip_json_value(c)) return 0;
        }
    }
}

int parse_response_envelope(
    const char *json, size_t len, result_fields_t *rf,
    int *have_error_out, long *error_code_out
) {
    return parse_response_envelope_msg(json, len, rf, have_error_out, error_code_out, NULL);
}

int parse_response_envelope_msg(
    const char *json, size_t len, result_fields_t *rf,
    int *have_error_out, long *error_code_out, buf_t *error_message_out
) {
    memset(rf, 0, sizeof(*rf));
    *have_error_out = 0;
    *error_code_out = 0;
    if (!buf_init(&rf->stdout_buf, 256) || !buf_init(&rf->stderr_buf, 256)) return 0;

    cursor_t c = { json, json + len };
    skip_ws(&c);
    if (c.p >= c.end || *c.p != '{') return 0;
    c.p++;

    int saw_result = 0;
    for (;;) {
        skip_ws(&c);
        if (c.p >= c.end) return 0;
        if (*c.p == '}') break;
        if (*c.p == ',') { c.p++; continue; }

        buf_t key;
        if (!buf_init(&key, 32)) return 0;
        if (!parse_json_string(&c, &key)) { free(key.data); return 0; }
        skip_ws(&c);
        if (c.p >= c.end || *c.p != ':') { free(key.data); return 0; }
        c.p++;

        if (key.len == 5 && memcmp(key.data, "error", 5) == 0) {
            free(key.data);
            
            parse_error_object(&c, error_code_out, have_error_out, error_message_out);
            return 0;
        }
        if (key.len == 6 && memcmp(key.data, "result", 6) == 0) {
            free(key.data);
            if (!parse_result_object(&c, rf)) return 0;
            saw_result = 1;
            continue;
        }
        free(key.data);
        if (!skip_json_value(&c)) return 0;
    }

    return saw_result && rf->have_stdout && rf->have_stderr && rf->have_exit_code;
}


typedef struct merge_value {
    char kind;
    buf_t key, text;
    struct merge_value *first, *next;
} merge_value_t;

#define MERGE_DEPTH_MAX 200

static void merge_free(merge_value_t *v) {
    while (v) {
        merge_value_t *next = v->next;
        merge_free(v->first);
        free(v->key.data);
        free(v->text.data);
        free(v);
        v = next;
    }
}

static merge_value_t *merge_new(char kind) {
    merge_value_t *v = (merge_value_t *)calloc(1, sizeof *v);
    if (v) v->kind = kind;
    return v;
}

static merge_value_t *merge_string(const char *data, size_t len) {
    merge_value_t *v = merge_new('"');
    if (v && !(buf_init(&v->text, len + 1) && buf_append(&v->text, data, len))) {
        merge_free(v);
        return NULL;
    }
    return v;
}

static int merge_text_is(const buf_t *text, const char *want) {
    size_t len = strlen(want);
    return text->len == len && memcmp(text->data, want, len) == 0;
}

static merge_value_t **merge_slot(merge_value_t *object, const char *key, size_t len) {
    merge_value_t **slot = &object->first;
    while (*slot && !((*slot)->key.len == len && memcmp((*slot)->key.data, key, len) == 0)) slot = &(*slot)->next;
    return slot;
}

static merge_value_t *merge_get(merge_value_t *object, const char *key) {
    return object && object->kind == '{' ? *merge_slot(object, key, strlen(key)) : NULL;
}

static int merge_is(const merge_value_t *v, char kind, const char *want) {
    return v && v->kind == kind && merge_text_is(&v->text, want);
}

static void merge_put(merge_value_t *object, merge_value_t *v) {
    merge_value_t **slot = merge_slot(object, v->key.data, v->key.len);
    merge_value_t *old = *slot;
    v->next = old ? old->next : NULL;
    *slot = v;
    if (old) {
        old->next = NULL;
        merge_free(old);
    }
}

/* invariant: takes ownership of `v`, also when it fails. */
static int merge_set(merge_value_t *object, const char *key, merge_value_t *v) {
    if (!v) return 0;
    v->key.len = 0;
    if (!v->key.data && !buf_init(&v->key, strlen(key) + 1)) {
        merge_free(v);
        return 0;
    }
    if (!buf_append_cstr(&v->key, key)) {
        merge_free(v);
        return 0;
    }
    merge_put(object, v);
    return 1;
}

static int merge_parse_text(cursor_t *c, buf_t *out) {
    if (c->p >= c->end || *c->p != '"') return 0;
    const char *p = c->p + 1;
    for (; p < c->end && *p != '"'; p++) {
        if ((unsigned char)*p < 0x20) return 0;
        if (*p != '\\') continue;
        if (++p >= c->end) return 0;
        if (*p != 'u') {
            if (!*p || !strchr("\"\\/bfnrt", *p)) return 0;
            continue;
        }
        unsigned cp;
        if (c->end - p <= 4 || !private_u16(p + 1, &cp)) return 0;
        p += 4;
    }
    return buf_init(out, (size_t)(p - c->p) + 1) && parse_json_string(c, out);
}

static merge_value_t *merge_parse(cursor_t *c, int depth) {
    static const char *const words[] = {"true", "false", "null", "NaN", "Infinity", "-Infinity"};
    skip_ws(c);
    if (c->p >= c->end || depth > MERGE_DEPTH_MAX) return NULL;
    char ch = *c->p;
    if (ch == '"') {
        merge_value_t *v = merge_new('"');
        if (v && merge_parse_text(c, &v->text)) return v;
        merge_free(v);
        return NULL;
    }
    if (ch == '{' || ch == '[') {
        char close = ch == '{' ? '}' : ']';
        merge_value_t *v = merge_new(ch);
        if (!v) return NULL;
        c->p++;
        skip_ws(c);
        if (c->p < c->end && *c->p == close) {
            c->p++;
            return v;
        }
        merge_value_t **tail = &v->first;
        for (;;) {
            buf_t key = {0, 0, 0};
            if (ch == '{') {
                skip_ws(c);
                if (!merge_parse_text(c, &key)) { free(key.data); break; }
                skip_ws(c);
                if (c->p >= c->end || *c->p != ':') { free(key.data); break; }
                c->p++;
            }
            merge_value_t *item = merge_parse(c, depth + 1);
            if (!item) { free(key.data); break; }
            if (ch == '{') {
                item->key = key;
                merge_put(v, item);
            } else {
                *tail = item;
                tail = &item->next;
            }
            skip_ws(c);
            if (c->p >= c->end) break;
            char sep = *c->p++;
            if (sep == close) return v;
            if (sep != ',') break;
        }
        merge_free(v);
        return NULL;
    }
    const char *start = c->p;
    for (size_t i = 0; i < sizeof words / sizeof *words; i++) {
        size_t len = strlen(words[i]);
        if ((size_t)(c->end - c->p) >= len && memcmp(c->p, words[i], len) == 0) {
            c->p += len;
            break;
        }
    }
    if (c->p == start && !serve_number(c)) return NULL;
    merge_value_t *v = merge_new('v');
    if (v && buf_init(&v->text, (size_t)(c->p - start) + 1) && buf_append(&v->text, start, (size_t)(c->p - start)))
        return v;
    merge_free(v);
    return NULL;
}

static merge_value_t *merge_object(const buf_t *out) {
    if (!out->len) return NULL;
    /* trap: a script on Windows writes in the box's code page. A host reads what is no UTF-8 as replaced, and refuses all the same. */
    buf_t text = {0, 0, 0};
    int ok = buf_init(&text, out->len + 1);
    for (size_t at = 0; ok && at < out->len;) {
        size_t run = serve_utf8_run(out->data + at, out->len - at);
        ok = !run || buf_append(&text, out->data + at, run);
        at += run;
        if (ok && at < out->len) {
            ok = buf_append(&text, "\xEF\xBF\xBD", 3);
            at += serve_utf8_broken((const unsigned char *)out->data + at, out->len - at);
        }
    }
    if (!ok) {
        free(text.data);
        return NULL;
    }
    cursor_t c = {text.data, text.data + text.len};
    if (text.len >= 3 && memcmp(c.p, "\xEF\xBB\xBF", 3) == 0) c.p += 3;
    merge_value_t *v = merge_parse(&c, 0);
    skip_ws(&c);
    int is_whole = c.p == c.end;
    free(text.data);
    if (v && v->kind == '{' && is_whole) return v;
    merge_free(v);
    return NULL;
}

/* external-constraint: the Python launcher must write the same bytes, so this escapes exactly as
 * `json.dumps(s, ensure_ascii=False)` does. */
static int merge_write_text(buf_t *b, const buf_t *text) {
    if (!buf_append_cstr(b, "\"")) return 0;
    for (size_t at = 0; at < text->len;) {
        size_t n = serve_utf8_char((const unsigned char *)text->data + at, text->len - at);
        char ch = text->data[at];
        int ok;
        if (!n) ok = buf_append_cstr(b, "\xEF\xBF\xBD");
        else if (ch == '\b') ok = buf_append_cstr(b, "\\b");
        else if (ch == '\f') ok = buf_append_cstr(b, "\\f");
        else if (n == 1) ok = buf_append_json_escaped(b, &ch, 1);
        else ok = buf_append(b, text->data + at, n);
        if (!ok) return 0;
        at += n ? n : 1;
    }
    return buf_append_cstr(b, "\"");
}

static int merge_write(buf_t *b, const merge_value_t *v) {
    if (v->kind == 'v') return buf_append(b, v->text.data, v->text.len);
    if (v->kind == '"') return merge_write_text(b, &v->text);
    if (!buf_append_cstr(b, v->kind == '{' ? "{" : "[")) return 0;
    for (const merge_value_t *item = v->first; item; item = item->next) {
        if (item != v->first && !buf_append_cstr(b, ",")) return 0;
        if (v->kind == '{' && !(merge_write_text(b, &item->key) && buf_append_cstr(b, ":"))) return 0;
        if (!merge_write(b, item)) return 0;
    }
    return buf_append_cstr(b, v->kind == '{' ? "}" : "]");
}

static int merge_line(buf_t *b, const char *data, size_t len) {
    if (!len) return 1;
    if (b->len && b->data[b->len - 1] != '\n' && !buf_append_cstr(b, "\n")) return 0;
    return buf_append(b, data, len);
}

static int merge_field(buf_t *b, const merge_value_t *v) {
    return !v || v->kind != '"' || merge_line(b, v->text.data, v->text.len);
}

static int merge_piece(buf_t *b, const char *data, size_t len) {
    while (len && (data[len - 1] == '\n' || data[len - 1] == '\r')) len--;
    return merge_line(b, data, len);
}

static int merge_answer_pieces(merge_value_t *answer, buf_t *context, buf_t *message) {
    const merge_value_t *added = merge_get(merge_get(answer, "hookSpecificOutput"), "additionalContext");
    const merge_value_t *said = merge_get(answer, "systemMessage");
    return (!added || added->kind != '"' || merge_piece(context, added->text.data, added->text.len)) &&
           (!said || said->kind != '"' || merge_piece(message, said->text.data, said->text.len));
}

typedef struct {
    merge_value_t *json; /* the answer of a part that exited 0 and printed one object */
    int refuses;
} merge_part_t;

static int merge_blocks(merge_value_t *answer) {
    merge_value_t *specific = merge_get(answer, "hookSpecificOutput");
    return merge_is(merge_get(answer, "decision"), '"', "block") ||
           merge_is(merge_get(answer, "continue"), 'v', "false") ||
           merge_is(merge_get(specific, "permissionDecision"), '"', "deny") ||
           merge_is(merge_get(merge_get(specific, "decision"), "behavior"), '"', "deny");
}

static int merge_reasons(buf_t *err, merge_value_t *answer) {
    merge_value_t *specific = merge_get(answer, "hookSpecificOutput");
    merge_value_t *decision = merge_get(specific, "decision");
    if (merge_is(merge_get(specific, "permissionDecision"), '"', "deny") &&
        !merge_field(err, merge_get(specific, "permissionDecisionReason")))
        return 0;
    if (merge_is(merge_get(answer, "decision"), '"', "block") && !merge_field(err, merge_get(answer, "reason")))
        return 0;
    if (merge_is(merge_get(answer, "continue"), 'v', "false") && !merge_field(err, merge_get(answer, "stopReason")))
        return 0;
    return !merge_is(merge_get(decision, "behavior"), '"', "deny") ||
           merge_field(err, merge_get(decision, "message"));
}

static merge_value_t *merge_shift(merge_value_t *object) {
    merge_value_t *v = object->first;
    if (v) {
        object->first = v->next;
        v->next = NULL;
    }
    return v;
}

static void merge_specific(merge_value_t *base, merge_value_t *from) {
    merge_value_t *theirs = merge_get(from, "permissionDecision");
    merge_value_t *ours = merge_get(base, "permissionDecision");
    int decides = theirs != NULL;
    int wins = decides && (!ours || (merge_is(theirs, '"', "ask") && merge_is(ours, '"', "allow")));
    if (wins) {
        merge_value_t **reason = merge_slot(base, "permissionDecisionReason", strlen("permissionDecisionReason"));
        merge_value_t *old = *reason;
        if (old) {
            *reason = old->next;
            old->next = NULL;
            merge_free(old);
        }
    }
    for (merge_value_t *v; (v = merge_shift(from)) != NULL;) {
        int decision = merge_text_is(&v->key, "permissionDecision") ||
                       merge_text_is(&v->key, "permissionDecisionReason");
        int take = decides && decision ? wins
                   : merge_text_is(&v->key, "updatedInput") || !*merge_slot(base, v->key.data, v->key.len);
        if (take) merge_put(base, v);
        else merge_free(v);
    }
}

static void merge_answer(merge_value_t *base, merge_value_t *from) {
    for (merge_value_t *v; (v = merge_shift(from)) != NULL;) {
        merge_value_t *mine = *merge_slot(base, v->key.data, v->key.len);
        if (!mine) {
            merge_put(base, v);
            continue;
        }
        if (merge_text_is(&v->key, "hookSpecificOutput") && mine->kind == '{' && v->kind == '{')
            merge_specific(mine, v);
        merge_free(v);
    }
}

static int merge_refusal_text(const door_hook_part_t *parts, merge_part_t *seen, size_t n, size_t winner,
                              door_hook_part_t *out) {
    buf_t *err = &out->err;
    out->code = 2;
    if (!merge_line(err, parts[winner].err.data, parts[winner].err.len)) return 0;
    for (size_t i = 0; i < n; i++) {
        if (i == winner) continue;
        if (seen[i].json) {
            merge_value_t *specific = merge_get(seen[i].json, "hookSpecificOutput");
            if (!merge_field(err, merge_get(specific, "additionalContext")) ||
                !merge_field(err, merge_get(seen[i].json, "systemMessage")) || !merge_reasons(err, seen[i].json))
                return 0;
        } else if (!merge_line(err, parts[i].out.data, parts[i].out.len)) {
            return 0;
        }
        if (!merge_line(err, parts[i].err.data, parts[i].err.len)) return 0;
    }
    return 1;
}

static int merge_joined(const char *event, const door_hook_part_t *parts, merge_part_t *seen, size_t n,
                        size_t winner, door_hook_part_t *out, buf_t *context, buf_t *message) {
    int to_context = !strcmp(event, "UserPromptSubmit") || !strcmp(event, "SessionStart");
    size_t first = winner;
    for (size_t i = 0; first == n && i < n; i++)
        if (seen[i].json) first = i;
    merge_value_t *base = first < n ? seen[first].json : NULL;

    out->code = parts[winner < n ? winner : 0].code;
    for (size_t i = 0; winner == n && i < n; i++)
        if (parts[i].code == 0) out->code = 0;

    if (winner < n && (!merge_answer_pieces(base, context, message) ||
                       !merge_line(&out->err, parts[winner].err.data, parts[winner].err.len)))
        return 0;
    for (size_t i = 0; i < n; i++) {
        if (i == winner) continue;
        const buf_t *said = &parts[i].out;
        if (seen[i].json) {
            if (!merge_answer_pieces(seen[i].json, context, message)) return 0;
        } else if (parts[i].code != 0 || (base && !to_context)) {
            if (!merge_line(&out->err, said->data, said->len)) return 0;
        } else if (base) {
            if (!merge_piece(context, said->data, said->len)) return 0;
        } else if (!merge_line(&out->out, said->data, said->len)) {
            return 0;
        }
        if (!merge_line(&out->err, parts[i].err.data, parts[i].err.len)) return 0;
    }
    if (!base) return 1;

    for (size_t i = 0; winner == n && i < n; i++)
        if (i != first && seen[i].json) merge_answer(base, seen[i].json);
    if (context->len) {
        merge_value_t *specific = merge_get(base, "hookSpecificOutput");
        if (!specific || specific->kind != '{') {
            specific = merge_new('{');
            if (!merge_set(base, "hookSpecificOutput", specific) ||
                !merge_set(specific, "hookEventName", merge_string(event, strlen(event))))
                return 0;
        }
        if (!merge_set(specific, "additionalContext", merge_string(context->data, context->len))) return 0;
    }
    if (message->len && !merge_set(base, "systemMessage", merge_string(message->data, message->len))) return 0;
    return merge_write(&out->out, base) && buf_append_cstr(&out->out, "\n");
}

int door_native_answer_is_whole(const char *answer, size_t len) {
    size_t at = 0;
    while (at < len && strchr(" \t\r\n", answer[at]) && answer[at]) at++;
    if (at == len || answer[at] != '{') return 1;
    buf_t text = {(char *)answer, len, len};
    merge_value_t *object = merge_object(&text);
    merge_free(object);
    return object != NULL;
}

int door_reply_refuses(const char *answer, size_t len) {
    buf_t text = {(char *)answer, len, len};
    merge_value_t *object = answer && len ? merge_object(&text) : NULL;
    int refuses = object && merge_blocks(object);
    merge_free(object);
    return refuses;
}

int door_reply_is_unreadable(const char *op, const char *payload, size_t plen, const char *answer, size_t len) {
    static const char *const known[] = {"hookSpecificOutput", "systemMessage", "suppressOutput", "continue",
                                        "stopReason", "decision", "reason", "additionalContext", NULL};
    if (!answer || !len || !door_hook_call_reverdicts_cold(op, payload, plen)) return 0;
    size_t from = 0, to = len;
    while (from < to && strchr(" \t\r\n", answer[from]) && answer[from]) from++;
    while (to > from && strchr(" \t\r\n", answer[to - 1]) && answer[to - 1]) to--;
    if (from == to || (to - from == 4 && memcmp(answer + from, "null", 4) == 0)) return 0; /* a guard with nothing to say */
    buf_t text = {(char *)answer, len, len};
    merge_value_t *object = merge_object(&text);
    int is_known = object && !object->first;
    for (const char *const *k = known; object && *k && !is_known; k++) is_known = merge_get(object, *k) != NULL;
    merge_free(object);
    return !is_known;
}

int door_hook_merge(const char *event, const door_hook_part_t *parts, size_t n, door_hook_part_t *out) {
    memset(out, 0, sizeof *out);
    if (!n || !buf_init(&out->out, 256) || !buf_init(&out->err, 256)) return 0;
    if (n == 1) {
        out->code = parts[0].code;
        return (!parts[0].out.len || buf_append(&out->out, parts[0].out.data, parts[0].out.len)) &&
               (!parts[0].err.len || buf_append(&out->err, parts[0].err.data, parts[0].err.len));
    }

    merge_part_t *seen = (merge_part_t *)calloc(n, sizeof *seen);
    buf_t context = {0, 0, 0}, message = {0, 0, 0};
    int ok = seen && buf_init(&context, 64) && buf_init(&message, 64);
    size_t winner = n;
    for (size_t i = 0; ok && i < n; i++) {
        seen[i].json = parts[i].code == 0 ? merge_object(&parts[i].out) : NULL;
        seen[i].refuses = parts[i].code == 2 || (seen[i].json && merge_blocks(seen[i].json));
        if (seen[i].refuses && winner == n) winner = i;
    }
    if (ok) {
        ok = winner < n && parts[winner].code == 2
                 ? merge_refusal_text(parts, seen, n, winner, out)
                 : merge_joined(event ? event : "", parts, seen, n, winner, out, &context, &message);
    }
    for (size_t i = 0; seen && i < n; i++) merge_free(seen[i].json);
    free(seen);
    free(context.data);
    free(message.data);
    return ok;
}


door_stdin_status_t door_drain_stdin_bounded(
    door_stdin_reader_t reader, void *reader_ctx, buf_t *out, size_t max_bytes
) {
    char chunk[DOOR_STDIN_READ_CHUNK_BYTES];
    for (;;) {
        long n = reader(reader_ctx, chunk, sizeof(chunk));
        if (n < 0) return DOOR_STDIN_READ_ERROR;
        if (n == 0) return DOOR_STDIN_READ_OK; 
        
        if (out->len + (size_t)n > max_bytes) return DOOR_STDIN_READ_TOO_LARGE;
        if (!buf_append(out, chunk, (size_t)n)) return DOOR_STDIN_READ_ERROR;
    }
}


int door_argv_declares_params_stdin(int argc, const char *const *argv) {
    if (argv == NULL) return 0;
    for (int i = 1; i < argc; i++) {
        const char *arg = argv[i];
        if (arg == NULL) continue;
        if (strcmp(arg, DOOR_PARAMS_FILE_STDIN_JOINED) == 0) return 1;
        
        if (strcmp(arg, DOOR_PARAMS_FILE_FLAG) == 0 && i + 1 < argc &&
            argv[i + 1] != NULL &&
            strcmp(argv[i + 1], DOOR_PARAMS_FILE_STDIN_VALUE) == 0) {
            return 1;
        }
    }
    return 0;
}

int door_argv_declares_advisory(int argc, const char *const *argv) {
    if (argv == NULL) return 0;
    for (int i = 1; i < argc; i++) {
        const char *arg = argv[i];
        if (arg == NULL) continue;
        /* invariant: what follows `--` or the foreign-hook op belongs to the hook's own command. */
        if (strcmp(arg, "--") == 0 || strcmp(arg, "hooks.foreign_hook") == 0) break;
        if (strcmp(arg, DOOR_ADVISORY_FLAG) == 0) return 1;
    }
    return 0;
}

int door_leading_flag_count(int argc, const char *const *argv) {
    if (argv == NULL) return 0;
    int n = 0;
    for (int i = 1; i < argc; i++) {
        const char *arg = argv[i];
        if (arg == NULL) break;
        if (strcmp(arg, DOOR_STDIN_HOOK_FLAG) != 0 && strcmp(arg, DOOR_ADVISORY_FLAG) != 0) break;
        n++;
    }
    return n;
}

int door_argv_declares_stdin_hook(int argc, const char *const *argv) {
    int n = door_leading_flag_count(argc, argv);
    for (int i = 1; i <= n; i++) {
        if (strcmp(argv[i], DOOR_STDIN_HOOK_FLAG) == 0) return 1;
    }
    return 0;
}

/* =========================================================================
 * The stdin-reading basename table -- see door_core.h for the full policy
 * and cross-reference to C1's derivation. THE LIST LIVES HERE, NOT IN A
 * GENERATED HEADER: a build-time codegen step would add a generator, a
 * generated artifact, and a staleness question, to remove a `git diff` a
 * reviewer can read. `test_stdin_reading_table_parity.py` is this table's
 * anti-staleness mechanism -- keep this name and spelling exact, the
 * parity test's falsifier greps for `door_stdin_reading_basenames`.
 * ========================================================================= */
static const char *const door_stdin_reading_basenames[] = {
    "backlog-grind-assemble",
    "claims-emit",
    "coordinator-safe-commit",
    "cross-repo-memo",
    "detect-initiative-candidates",
    "distill-log-append",
    "fan-out-dispatch",
    "hook-run",
    "misc-session-and-guards",
    "normalize-snippet",
    "queue-triage",
    "session-claim-cli",
    "statusline",
    "survey-consume-gate",
    "workday-complete-backfill-anchor",
    "workday-complete-close",
};

#define DOOR_STDIN_READING_BASENAMES_COUNT \
    (sizeof(door_stdin_reading_basenames) / sizeof(door_stdin_reading_basenames[0]))

int door_basename_declares_stdin_read(const char *basename) {
    if (basename == NULL) return 0;
    for (size_t i = 0; i < DOOR_STDIN_READING_BASENAMES_COUNT; i++) {
        if (strcmp(basename, door_stdin_reading_basenames[i]) == 0) return 1;
    }
    return 0;
}

int door_basename_relays_stdin(const char *basename) {
    return basename != NULL && strcmp(basename, "statusline") == 0;
}

/* =========================================================================
 * Subcommand-scoped narrowing of the stdin-reading table. A basename in
 * `door_stdin_reading_basenames` whose stdin read lives in ONE subcommand's
 * handler (the textual scan that derives the table cannot tell) needs the
 * cold leg only for that subcommand; every other invocation of the name
 * carries no stdin need and is served warm. `door_stdin_subcommand_scoped`
 * pairs {basename, the only argv[1] that reads stdin}.
 * `test_stdin_reading_table_parity.py` pins each pair against the bin's
 * own body: the scoped subcommand's handler must be the sole stdin site.
 * A basename ABSENT here keeps the whole-name cold route.
 * ========================================================================= */
typedef struct {
    const char *basename;
    const char *subcommand;
} door_stdin_scope_t;

static const door_stdin_scope_t door_stdin_subcommand_scoped[] = {
    { "backlog-grind-assemble", "grind-row" },
    { "misc-session-and-guards", "claim-classify" },
    { "session-claim-cli", "release-artifact-bulk" },
};

#define DOOR_STDIN_SUBCOMMAND_SCOPED_COUNT     (sizeof(door_stdin_subcommand_scoped) / sizeof(door_stdin_subcommand_scoped[0]))

/* =========================================================================
 * Flag-scoped stdin need. A bin whose stdin read happens only when a named
 * flag's value is the bare `-` (`sizing_assemble._read_path_or_stdin`) is
 * absent from `door_stdin_reading_basenames` -- the read lives in the engine
 * module, not the bin body the parity derivation scans -- and needs the cold
 * leg only for an argv carrying `<flag> -`. Every other invocation is served
 * warm, so this adds no spawn to the hot path. Only flags the engine parses
 * as a separate token followed by `-` belong here (`--relayed-ask-file`
 * resolves `-` as a repo-relative path and never reads stdin).
 * `test_stdin_reading_table_parity.py` pins each pair against the engine
 * source.
 * ========================================================================= */
typedef struct {
    const char *basename;
    const char *flag;
} door_stdin_dash_flag_t;

static const door_stdin_dash_flag_t door_stdin_dash_flags[] = {
    { "sizing-assemble", "--register" },
    { "sizing-assemble", "--scout-register" },
};

#define DOOR_STDIN_DASH_FLAGS_COUNT \
    (sizeof(door_stdin_dash_flags) / sizeof(door_stdin_dash_flags[0]))

static int door_basename_has_dash_flags(const char *basename) {
    for (size_t i = 0; i < DOOR_STDIN_DASH_FLAGS_COUNT; i++) {
        if (strcmp(basename, door_stdin_dash_flags[i].basename) == 0) return 1;
    }
    return 0;
}

/* 1 when argv carries `<flag> -` for one of the basename's flags, or when
 * an argv slot the door could not render leaves that undecidable (fail
 * closed: cold). */
static int door_argv_dash_flag_declares_stdin(
    const char *basename, int argc, const char *const *argv
) {
    if (argv == NULL) return 1;
    for (int i = 1; i < argc; i++) {
        const char *arg = argv[i];
        if (arg == NULL) {
            if (i == 1) continue; /* argv[1] alone is rendered by a door that scopes by subcommand */
            return 1;
        }
        for (size_t f = 0; f < DOOR_STDIN_DASH_FLAGS_COUNT; f++) {
            if (strcmp(basename, door_stdin_dash_flags[f].basename) != 0) continue;
            if (strcmp(arg, door_stdin_dash_flags[f].flag) != 0) continue;
            if (i + 1 >= argc) continue;
            if (argv[i + 1] == NULL) return 1;
            if (strcmp(argv[i + 1], DOOR_PARAMS_FILE_STDIN_VALUE) == 0) return 1;
        }
    }
    return 0;
}

int door_invocation_declares_stdin_read(
    const char *basename, int argc, const char *const *argv
) {
    if (basename != NULL && door_basename_has_dash_flags(basename)) {
        return door_argv_dash_flag_declares_stdin(basename, argc, argv);
    }
    if (!door_basename_declares_stdin_read(basename)) return 0;
    for (size_t i = 0; i < DOOR_STDIN_SUBCOMMAND_SCOPED_COUNT; i++) {
        if (strcmp(basename, door_stdin_subcommand_scoped[i].basename) != 0) continue;
        /* Fail closed: an argv the door cannot read stays on the cold leg. */
        if (argc < 2 || argv == NULL || argv[1] == NULL) return 1;
        return strcmp(argv[1], door_stdin_subcommand_scoped[i].subcommand) == 0;
    }
    return 1;
}

/* =========================================================================
 * The install-class basename table -- see door_core.h for the full policy.
 * PM ruling 2026-09-23: install-class CLIs (`INSTALL_CLASS = True` in
 * `coordinator/bin/<name>.py`) never dial the warm engine -- they install,
 * re-register, or remove it. THE LIST LIVES HERE, NOT IN A GENERATED
 * HEADER, for the same reason `door_stdin_reading_basenames` does (see that
 * table's own comment); keep this name and spelling exact, the parity
 * test's falsifier greps for `door_install_class_basenames`.
 * ========================================================================= */
static const char *const door_install_class_basenames[] = {
    "break_glass",
    "coordinator-install",
    "coordinator-uninstall",
    "gen-settings-hooks",
    "general-work-root",
    "install-claude-author-wrapper",
    "install-meta-repo-precommit-hook",
    "install-publish-repo-precommit-hook",
    "install-sentinel-write",
    "install-shell-init-guard-seam",
    "probe-prereq",
    "refresh-plugin-live-install",
    "repo-setup-args-and-register",
    "run-platform-localize",
    "seed-marketplace-enabledplugins",
    "unimatrix-agy-hook-sessionstart",
    "unimatrix-install",
};

#define DOOR_INSTALL_CLASS_BASENAMES_COUNT \
    (sizeof(door_install_class_basenames) / sizeof(door_install_class_basenames[0]))

int door_basename_is_install_class(const char *basename) {
    if (basename == NULL) return 0;
    for (size_t i = 0; i < DOOR_INSTALL_CLASS_BASENAMES_COUNT; i++) {
        if (strcmp(basename, door_install_class_basenames[i]) == 0) return 1;
    }
    return 0;
}

/* Entrypoints declared short-running -- see door_core.h. Keep this name and spelling exact; the
 * parity test parses it textually. */
static const char *const door_short_running_basenames[] = {
    "coordinator-ceremony-hook",
    "coordinator-invoke",
};

#define DOOR_SHORT_RUNNING_BASENAMES_COUNT \
    (sizeof(door_short_running_basenames) / sizeof(door_short_running_basenames[0]))

int door_basename_is_short_running(const char *basename) {
    if (basename == NULL) return 0;
    for (size_t i = 0; i < DOOR_SHORT_RUNNING_BASENAMES_COUNT; i++) {
        if (strcmp(basename, door_short_running_basenames[i]) == 0) return 1;
    }
    return 0;
}

/* Replay-safe `<basename> <subcommand>` table -- see door_core.h. Keep this
 * name and spelling exact; the parity test parses it textually. */
static const char *const door_replay_safe_invocations[] = {
    "consolidate-assemble brief",
    "machine-local get",
    "machine-local require",
    "machine-local has",
    "machine-local path",
    "machine-local dir",
    "machine-local dump",
    "machine-local keys",
};

#define DOOR_REPLAY_SAFE_INVOCATIONS_COUNT \
    (sizeof(door_replay_safe_invocations) / sizeof(door_replay_safe_invocations[0]))

int door_invocation_is_replay_safe(
    const char *basename, int argc, const char *const *argv) {
    if (basename == NULL || argc < 2 || argv == NULL || argv[1] == NULL) return 0;
    size_t blen = strlen(basename);
    for (size_t i = 0; i < DOOR_REPLAY_SAFE_INVOCATIONS_COUNT; i++) {
        const char *entry = door_replay_safe_invocations[i];
        if (strncmp(entry, basename, blen) != 0 || entry[blen] != ' ') continue;
        if (strcmp(entry + blen + 1, argv[1]) == 0) return 1;
    }
    return 0;
}

/* Hook ops whose cold re-verdict may follow a delivered-but-unanswered call.
 * The re-verdict of a listed op runs in the guard chain's verdict-only mode
 * (COORDINATOR_GUARD_VERDICT_ONLY=1, dispatch.py `evaluate_payload_json`), so
 * a cold re-run appends no claims or fire-counter rows: the
 * DR-402 irreversible-harm membership claim at this site. Keep this name and
 * spelling exact; the parity test parses it textually. */
static const char *const door_hook_reverdict_cold_ops[] = {
    "hooks.preuse_bash_dispatch",
};

#define DOOR_HOOK_REVERDICT_COLD_OPS_COUNT \
    (sizeof(door_hook_reverdict_cold_ops) / sizeof(door_hook_reverdict_cold_ops[0]))

int door_hook_op_reverdicts_cold(const char *op) {
    if (op == NULL) return 0;
    for (size_t i = 0; i < DOOR_HOOK_REVERDICT_COLD_OPS_COUNT; i++) {
        if (strcmp(op, door_hook_reverdict_cold_ops[i]) == 0) return 1;
    }
    return 0;
}

int door_hook_event_name(const char *json, size_t len, buf_t *out) {
    return door_json_top_string(json, len, "hook_event_name", out);
}

static const char *const door_dispatch_event_reverdict_tools[] = {
    "Bash", "PowerShell", "Write", "Edit", "MultiEdit", "NotebookEdit",
};

int door_hook_loss_is_told(const char *op, const char *payload, size_t plen) {
    buf_t event = {0};
    int is_told = payload && (door_hook_brings_role(op, payload, plen) ||
                              (buf_init(&event, 32) && door_hook_event_name(payload, plen, &event) &&
                               strcmp(event.data, "PreToolUse") == 0));
    free(event.data);
    return is_told;
}

/* A tool call that no submission can be. */
static int door_hook_is_before_a_tool(const char *payload, size_t plen) {
    buf_t event = {0}, tool = {0};
    int is_judged = buf_init(&event, 32) && door_hook_event_name(payload, plen, &event) &&
                    strcmp(event.data, "PreToolUse") == 0 &&
                    !(buf_init(&tool, 32) && door_json_top_string(payload, plen, "tool_name", &tool) &&
                      strcmp(tool.data, "Workflow") == 0);
    free(event.data);
    free(tool.data);
    return is_judged;
}

int door_hook_call_is_only_judged(const char *op, const char *payload, size_t plen) {
    if (door_hook_call_reverdicts_cold(op, payload, plen)) return 1;
    return op && payload && strcmp(op, DOOR_NATIVE_HOOK_OP) == 0 && door_hook_is_before_a_tool(payload, plen);
}

int door_hook_call_reverdicts_cold(const char *op, const char *payload, size_t plen) {
    if (door_hook_op_reverdicts_cold(op)) return 1;
    if (!op || !payload || strcmp(op, "hooks.dispatch_event") != 0) return 0;
    buf_t event = {0}, tool = {0};
    int hit = 0;
    if (buf_init(&event, 16) && buf_init(&tool, 16) &&
        door_hook_event_name(payload, plen, &event) && strcmp(event.data, "PreToolUse") == 0 &&
        door_json_top_string(payload, plen, "tool_name", &tool)) {
        for (size_t i = 0; i < sizeof door_dispatch_event_reverdict_tools / sizeof *door_dispatch_event_reverdict_tools; i++) {
            if (strcmp(tool.data, door_dispatch_event_reverdict_tools[i]) == 0) { hit = 1; break; }
        }
    }
    free(event.data);
    free(tool.data);
    return hit;
}

int door_json_top_string(const char *json, size_t len, const char *want, buf_t *out) {
    size_t want_len = strlen(want);
    cursor_t c = { json, json + len };
    skip_ws(&c);
    if (c.p >= c.end || *c.p != '{') return 0;
    c.p++;
    for (;;) {
        skip_ws(&c);
        if (c.p >= c.end || *c.p == '}') return 0;
        if (*c.p == ',') { c.p++; continue; }
        buf_t key;
        if (!buf_init(&key, 32)) return 0;
        if (!parse_json_string(&c, &key)) { free(key.data); return 0; }
        int match = key.len == want_len && memcmp(key.data, want, want_len) == 0;
        free(key.data);
        skip_ws(&c);
        if (c.p >= c.end || *c.p != ':') return 0;
        c.p++;
        skip_ws(&c);
        if (match) {
            if (c.p >= c.end || *c.p != '"') return 0;
            return parse_json_string(&c, out) && buf_append(out, "", 1);
        }
        if (!skip_json_value(&c)) return 0;
    }
}

/* Cursor on the value of top-level member `want` of the JSON object at `c.p`; 0 when absent. */
static int find_member(cursor_t c, const char *want, cursor_t *value) {
    size_t want_len = strlen(want);
    skip_ws(&c);
    if (c.p >= c.end || *c.p != '{') return 0;
    c.p++;
    for (;;) {
        skip_ws(&c);
        if (c.p >= c.end || *c.p == '}') return 0;
        if (*c.p == ',') { c.p++; continue; }
        buf_t key;
        if (!buf_init(&key, 32)) return 0;
        if (!parse_json_string(&c, &key)) { free(key.data); return 0; }
        int match = key.len == want_len && memcmp(key.data, want, want_len) == 0;
        free(key.data);
        skip_ws(&c);
        if (c.p >= c.end || *c.p != ':') return 0;
        c.p++;
        skip_ws(&c);
        if (match) { *value = c; return 1; }
        if (!skip_json_value(&c)) return 0;
    }
}

static int member_string(cursor_t obj, const char *want, buf_t *out) {
    cursor_t v;
    return find_member(obj, want, &v) && v.p < v.end && *v.p == '"' && parse_json_string(&v, out);
}

static int member_equals(cursor_t obj, const char *want, const char *value, buf_t *tmp) {
    tmp->len = 0;
    return member_string(obj, want, tmp) && tmp->len == strlen(value) && memcmp(tmp->data, value, tmp->len) == 0;
}

static int names_stub(const buf_t *name, const char *stub) {
    size_t n = strlen(stub);
    if (name->len < n || memcmp(name->data + name->len - n, stub, n) != 0) return 0;
    return name->len == n || name->data[name->len - n - 1] == ':';
}

int door_submission_kind(const char *payload, size_t len) {
    if (!payload) return DOOR_SUBMISSION_NONE;
    cursor_t top = { payload, payload + len }, tool_input;
    buf_t tmp, inner;
    int b_tmp = buf_init(&tmp, 64), b_inner = buf_init(&inner, 256);
    int kind = DOOR_SUBMISSION_NONE;
    if (!(b_tmp && b_inner)) goto done;
    if (!member_equals(top, "hook_event_name", "PreToolUse", &tmp)) goto done;
    if (!member_equals(top, "tool_name", "Workflow", &tmp)) goto done;
    if (!find_member(top, "tool_input", &tool_input)) goto done;
    if (tool_input.p < tool_input.end && *tool_input.p == '"') {
        if (!parse_json_string(&tool_input, &inner)) goto done;
        tool_input.p = inner.data;
        tool_input.end = inner.data + inner.len;
    }
    tmp.len = 0;
    if (!member_string(tool_input, "name", &tmp)) goto done;
    if (names_stub(&tmp, "engine-ask")) kind = DOOR_SUBMISSION_ASK;
    else if (names_stub(&tmp, "bug-blitz")) kind = DOOR_SUBMISSION_BUG_BLITZ;
done:
    if (b_tmp) free(tmp.data);
    if (b_inner) free(inner.data);
    return kind;
}

static int is_ws(char ch) {
    return ch == ' ' || ch == '\t' || ch == '\n' || ch == '\r' || ch == '\f' || ch == '\v';
}

/* Appends the key for member `want` of `args` when it is a non-blank string: `prefix` + trimmed value. */
static int keyed_member(cursor_t args, const char *want, const char *prefix, int fold_slashes, buf_t *tmp, buf_t *out,
                        int *hit) {
    tmp->len = 0;
    *hit = 0;
    if (!member_string(args, want, tmp)) return 1;
    size_t a = 0, n = tmp->len;
    while (a < n && is_ws(tmp->data[a])) a++;
    while (n > a && is_ws(tmp->data[n - 1])) n--;
    if (fold_slashes) {
        for (size_t i = a; i < n; i++) if (tmp->data[i] == '\\') tmp->data[i] = '/';
        while (n - a >= 2 && tmp->data[a] == '.' && tmp->data[a + 1] == '/') a += 2;
    }
    if (n <= a) return 1;
    *hit = 1;
    return buf_append_cstr(out, prefix) && buf_append(out, tmp->data + a, n - a) && buf_append(out, "", 1);
}

/* Mirrors `ask_spool.record.same_ask`'s key: "sizing:<rel>" or "run:<id>" when args name one, else
 * "ask:<text>" with whitespace runs folded to one space and ASCII case folded. Trap: Python casefolds
 * Unicode, this folds ASCII only, so a non-ASCII case-only difference reads as distinct here and the
 * drain collapses it later. Appends a NUL-terminated key; 0 when the payload asks for nothing. */
int door_ask_dedupe_key(const char *payload, size_t len, buf_t *out) {
    cursor_t top = { payload, payload + len }, tool_input, args;
    if (!find_member(top, "tool_input", &tool_input) || !find_member(tool_input, "args", &args)) return 0;
    buf_t text, tmp, norm;
    int b_text = buf_init(&text, 128), b_tmp = buf_init(&tmp, 128), b_norm = buf_init(&norm, 128);
    int ok = 0;
    if (!(b_text && b_tmp && b_norm)) goto done;
    if (args.p < args.end && *args.p == '"') {
        if (!parse_json_string(&args, &text)) goto done;
    } else if (args.p < args.end && *args.p == '{') {
        int hit;
        if (!keyed_member(args, "sizing", "sizing:", 1, &tmp, out, &hit)) goto done;
        if (hit) { ok = 1; goto done; }
        if (!keyed_member(args, "resume_run_id", "run:", 0, &tmp, out, &hit)) goto done;
        if (hit) { ok = 1; goto done; }
        if (!member_string(args, "ask", &text)) goto done;
    } else {
        goto done;
    }
    {
        size_t words = 0;
        for (size_t i = 0; i < text.len;) {
            while (i < text.len && is_ws(text.data[i])) i++;
            if (i >= text.len) break;
            if (words++ && !buf_append(&norm, " ", 1)) goto done;
            while (i < text.len && !is_ws(text.data[i])) {
                char ch = text.data[i++];
                if (ch >= 'A' && ch <= 'Z') ch = (char)(ch + 32);
                if (!buf_append(&norm, &ch, 1)) goto done;
            }
        }
        ok = words && buf_append_cstr(out, "ask:") && buf_append(out, norm.data, norm.len) && buf_append(out, "", 1);
    }
done:
    if (b_text) free(text.data);
    if (b_tmp) free(tmp.data);
    if (b_norm) free(norm.data);
    return ok;
}

int door_hook_event_continues(const char *event_name) {
    return event_name && (strcmp(event_name, "Stop") == 0 || strcmp(event_name, "SubagentStop") == 0);
}

static int event_takes_context(const char *event_name) {
    return event_name && *event_name && strcmp(event_name, "SessionEnd") != 0 &&
           !door_hook_event_continues(event_name);
}

static int ci_contains(const char *hay, const char *needle) {
    size_t n = strlen(needle);
    for (; *hay; hay++) {
        size_t i = 0;
        while (i < n && hay[i]) {
            char a = hay[i], b = needle[i];
            if (a >= 'A' && a <= 'Z') a = (char)(a + 32);
            if (a != b) break;
            i++;
        }
        if (i == n) return 1;
    }
    return 0;
}

int door_hook_failure_kind(const char *detail) {
    if (!detail || !*detail) return DOOR_FAIL_OTHER;
    if (strstr(detail, "token-skew")) return DOOR_FAIL_TOKEN_SKEW;
    if (ci_contains(detail, "routing key") || ci_contains(detail, "_origin_worktree") ||
        ci_contains(detail, "not a git")) return DOOR_FAIL_NOT_GIT;
    if (strncmp(detail, "server error", 12) == 0) return DOOR_FAIL_OTHER;
    if (strstr(detail, "no cold entrypoint")) return DOOR_FAIL_NOT_FOUND;
    if (strstr(detail, "in time") || strstr(detail, "no response within") ||
        strstr(detail, "within the hook deadline")) return DOOR_FAIL_TIMEOUT;
    if (strstr(detail, "could not be started") || strstr(detail, "no verdict") ||
        strstr(detail, "connection closed") || strstr(detail, "not a well-formed")) return DOOR_FAIL_BROKEN;
    return DOOR_FAIL_OTHER;
}

const char *door_hook_failure_kind_name(int kind) {
    switch (kind) {
    case DOOR_FAIL_NOT_GIT: return "not_git";
    case DOOR_FAIL_NOT_FOUND: return "not_found";
    case DOOR_FAIL_BROKEN: return "broken";
    case DOOR_FAIL_TIMEOUT: return "timeout";
    case DOOR_FAIL_TOKEN_SKEW: return "token-skew";
    default: return "error";
    }
}

void door_hook_session_token(const char *payload, size_t len, char *dst, size_t cap) {
    buf_t sid;
    size_t w = 0;
    if (cap == 0) return;
    dst[0] = '\0';
    if (!payload || !buf_init(&sid, 64)) return;
    if (door_json_top_string(payload, len, "session_id", &sid)) {
        for (size_t i = 0; i < sid.len && sid.data[i] && w + 1 < cap; i++) {
            char c = sid.data[i];
            if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '-' || c == '_')
                dst[w++] = c;
        }
        dst[w] = '\0';
    }
    free(sid.data);
}

void door_log_op_fields(char *dst, size_t cap, const char *op, int hook_mode, int relay_mode, int under_test) {
    char name[128];
    size_t w = 0;
    for (; op && *op && w + 1 < sizeof name; op++)
        name[w++] = ((unsigned char)*op > 32 && (unsigned char)*op < 127 && *op != '=') ? *op : '_';
    name[w] = '\0';
    snprintf(dst, cap, "op=%s mode=%s test=%d", name[0] ? name : "-",
             relay_mode ? "relay" : hook_mode ? "hook" : "cli", under_test ? 1 : 0);
}

int door_hook_failure_repeats(const char *tail, size_t len, const char *session, int kind,
                              int logged_by_this_run) {
    char want_session[96], want_kind[48];
    if (!tail || !session || !*session) return 0;
    if (snprintf(want_session, sizeof want_session, " session=%s ", session) >= (int)sizeof want_session) return 0;
    snprintf(want_kind, sizeof want_kind, " kind=%s ", door_hook_failure_kind_name(kind));
    int count = 0;
    size_t i = 0;
    while (i < len) {
        const char *nl = (const char *)memchr(tail + i, '\n', len - i);
        size_t end = nl ? (size_t)(nl - tail) : len;
        size_t n = end - i;
        char *line = (char *)malloc(n + 1);
        if (!line) return 0;
        memcpy(line, tail + i, n);
        line[n] = '\0';
        /* A status line's own timeout shows no guard note, so it never makes a hook's first one a repeat. */
        if (strstr(line, want_session) && strstr(line, want_kind) && !strstr(line, " mode=relay ")) count++;
        free(line);
        i = end + 1;
    }
    return count > logged_by_this_run;
}

size_t door_log_oneline(char *dst, size_t cap, const char *src) {
    size_t w = 0;
    if (cap == 0) return 0;
    for (; src && *src && w + 2 < cap; src++) {
        if (*src == '\n' || *src == '\r') {
            dst[w++] = '\\';
            dst[w++] = *src == '\n' ? 'n' : 'r';
        } else {
            dst[w++] = *src;
        }
    }
    dst[w] = '\0';
    return w;
}

static const char *failure_short_cause(int kind) {
    switch (kind) {
    case DOOR_FAIL_NOT_GIT: return "this folder is not a git project";
    case DOOR_FAIL_NOT_FOUND: return "the engine was not found";
    case DOOR_FAIL_BROKEN: return "the engine is broken or too old";
    case DOOR_FAIL_TIMEOUT: return "the engine did not answer in time";
    default: return "the engine reported an error";
    }
}

/* The reader-facing message: what did not run, why, whether work is affected, what to do. */
static int build_failure_text(buf_t *t, int kind, int allowed, const door_fail_note_t *note) {
    const char *where = note && note->where && *note->where ? note->where : NULL;
    const char *log = note && note->log_path && *note->log_path ? note->log_path : NULL;
    int ok = 1;
    if (note && note->repeat) {
        ok &= buf_append_cstr(t, allowed ? "coordinator: guard not evaluated again, command allowed ("
                                         : "coordinator: guard did not run again (");
        ok &= buf_append_cstr(t, failure_short_cause(kind));
        ok &= buf_append_cstr(t, ")");
        if (log) {
            ok &= buf_append_cstr(t, "; details in ");
            ok &= buf_append_cstr(t, log);
        }
        ok &= buf_append_cstr(t, ".");
        return ok;
    }
    ok &= buf_append_cstr(t, allowed ? "coordinator: guard not evaluated, command allowed. "
                                     : "coordinator: guard did not run. ");
    switch (kind) {
    case DOOR_FAIL_NOT_GIT:
        ok &= buf_append_cstr(t, "This folder is not a git project, so the coordinator has nothing to check here. "
                                 "Your work is not affected. Open a git project (or run git init) to turn the guards back on.");
        break;
    case DOOR_FAIL_NOT_FOUND:
        ok &= buf_append_cstr(t, "The coordinator engine was not found");
        if (where) { ok &= buf_append_cstr(t, " (looked in "); ok &= buf_append_cstr(t, where); ok &= buf_append_cstr(t, ")"); }
        ok &= buf_append_cstr(t, ". Your work is not affected. Reinstall or update the coordinator plugin.");
        break;
    case DOOR_FAIL_BROKEN:
        ok &= buf_append_cstr(t, "The coordinator engine was found");
        if (where) { ok &= buf_append_cstr(t, " (in "); ok &= buf_append_cstr(t, where); ok &= buf_append_cstr(t, ")"); }
        ok &= buf_append_cstr(t, " but would not run; it may be broken or too old. "
                                 "Your work is not affected. Update or reinstall the coordinator plugin.");
        break;
    case DOOR_FAIL_TIMEOUT:
        ok &= buf_append_cstr(t, "The coordinator engine did not answer in time; it may be busy or stuck. "
                                 "Your work is not affected. Retry; if it keeps happening, restart the session.");
        break;
    default:
        ok &= buf_append_cstr(t, "The coordinator engine reported an error. Your work is not affected.");
        break;
    }
    if (log) {
        ok &= buf_append_cstr(t, " Details: ");
        ok &= buf_append_cstr(t, log);
        ok &= buf_append_cstr(t, ".");
    }
    return ok;
}

/* invariant: the systemMessage never carries `detail`; the context keeps it except for the
 * not-a-git cause, whose raw text is routing-key jargon. Stop and SubagentStop get no context. */
#define DOOR_UNCHECKED_GIT "work-loss allowed, "

static int build_failure_envelope(buf_t *out, const char *detail, const char *event_name,
                                  const door_fail_note_t *note, int allowed) {
    buf_t text;
    if (!buf_init(&text, 512)) return 0;
    int kind = door_hook_failure_kind(detail);
    int ok = detail && !strncmp(detail, DOOR_UNCHECKED_GIT, sizeof DOOR_UNCHECKED_GIT - 1)
             ? buf_append_cstr(&text, "Not checked: this can destroy uncommitted work, yours and that of other sessions in this folder.")
             : build_failure_text(&text, kind, allowed, note);
    if (note && note->no_role) ok &= buf_append_cstr(&text, " This session has NO role text. /clear asks for it again.");
    ok &= buf_append_cstr(out, "{\"systemMessage\":\"");
    ok &= buf_append_json_escaped(out, text.data, text.len);
    ok &= buf_append_cstr(out, "\",\"suppressOutput\":false");
    if (event_takes_context(event_name)) {
        ok &= buf_append_cstr(out, ",\"hookSpecificOutput\":{\"hookEventName\":\"");
        ok &= buf_append_json_escaped(out, event_name, strlen(event_name));
        ok &= buf_append_cstr(out, "\",\"additionalContext\":\"");
        ok &= buf_append_json_escaped(out, text.data, text.len);
        if (kind != DOOR_FAIL_NOT_GIT && !(note && note->repeat) && detail && *detail) {
            ok &= buf_append_json_escaped(out, " Detail: ", 9);
            ok &= buf_append_json_escaped(out, detail, strlen(detail));
        }
        ok &= buf_append_cstr(out, "\"}");
    }
    ok &= buf_append_cstr(out, "}\n");
    free(text.data);
    return ok;
}

int build_hook_pass_loudly_envelope(buf_t *out, const char *reason, const char *event_name,
                                    const door_fail_note_t *note) {
    return build_failure_envelope(out, reason, event_name, note, 0);
}

int build_hook_engine_failure_allow_envelope(buf_t *out, const char *detail, const char *event_name,
                                             const door_fail_note_t *note) {
    return build_failure_envelope(out, (detail && *detail) ? detail : "no detail", event_name, note, 1);
}

void door_format_server_error_detail(char *dst, size_t cap, long code, const buf_t *message) {
    size_t n = message ? message->len : 0;
    if (n > DOOR_SERVER_ERROR_MESSAGE_MAX) n = DOOR_SERVER_ERROR_MESSAGE_MAX;
    if (n == 0) {
        snprintf(dst, cap, "server error %ld", code);
        return;
    }
    snprintf(dst, cap, "server error %ld: %.*s", code, (int)n, message->data);
}

void door_format_token_skew_detail(char *dst, size_t cap, const buf_t *message) {
    size_t n = message ? message->len : 0;
    if (n > DOOR_SERVER_ERROR_MESSAGE_MAX) n = DOOR_SERVER_ERROR_MESSAGE_MAX;
    if (n > 0) {
        snprintf(dst, cap, "%.*s", (int)n, message->data);
        if (strstr(dst, "token-skew")) return;
    }
    snprintf(dst, cap, "token-skew: %s", DOOR_TOKEN_SKEW_REMEDY);
}

/* Repo root for a spool write: the nearest ancestor of the payload's `cwd`
 * holding `.git`, else `cwd` itself. Returns 0 when the payload carries no cwd. */
int door_hook_spool_root(const char *payload, size_t len, buf_t *out) {
    buf_t cwd;
    if (!buf_init(&cwd, 256)) return 0;
    if (!door_json_top_string(payload, len, "cwd", &cwd) || cwd.len < 2) {
        free(cwd.data);
        return 0;
    }
    size_t end = cwd.len - 1;
    char probe[4096 + 8];
    int ok = 0;
    if (end < 4096) {
        size_t n = end;
        for (;;) {
            struct stat st;
            memcpy(probe, cwd.data, n);
            memcpy(probe + n, "/.git", 6);
            if (stat(dc_path(probe, 0), &st) == 0) { ok = buf_append(out, cwd.data, n) && buf_append(out, "", 1); break; }
            while (n > 0 && cwd.data[n - 1] != '/' && cwd.data[n - 1] != '\\') n--;
            while (n > 1 && (cwd.data[n - 1] == '/' || cwd.data[n - 1] == '\\')) n--;
            if (n <= 1) break;
        }
        if (!ok) ok = buf_append(out, cwd.data, end) && buf_append(out, "", 1);
    }
    free(cwd.data);
    return ok;
}

#ifdef _WIN32
int door_spool_hook_payload(const char *root, const char *payload, size_t len,
                            const char *op, const char *reason, char out_id[17]) {
    (void)root; (void)payload; (void)len; (void)op; (void)reason; (void)out_id;
    return 0;
}
#else
static int spool_mkdir(const char *path, mode_t mode) {
    return mkdir(dc_path(path, 0), mode) == 0 || errno == EEXIST;
}

/* The id of a pending `<id>.json` in `dir` whose payload asks what `key` names; 1 found. */
static int spool_pending_duplicate(const char *dir, const char *key, char out_id[17]) {
    DIR *d = opendir(dc_path(dir, 0));
    if (!d) return 0;
    int found = 0;
    struct dirent *e;
    while (!found && (e = readdir(d)) != NULL) {
        if (strlen(e->d_name) != 16 + 5 || memcmp(e->d_name + 16, ".json", 6) != 0) continue;
        char path[4096 + 96];
        snprintf(path, sizeof path, "%s/%s", dir, e->d_name);
        FILE *fh = dc_open_read(dc_path(path, 0));
        if (!fh) continue;
        buf_t data;
        if (buf_init(&data, 4096)) {
            char chunk[4096];
            size_t got;
            while ((got = fread(chunk, 1, sizeof chunk, fh)) > 0 && data.len < ((size_t)1 << 20)) {
                if (!buf_append(&data, chunk, got)) break;
            }
            const char *nl = data.len ? memchr(data.data, '\n', data.len) : NULL;
            buf_t other;
            if (nl && buf_init(&other, 128)) {
                if (door_ask_dedupe_key(nl + 1, (size_t)(data.data + data.len - (nl + 1)), &other) &&
                    strcmp(other.data, key) == 0) {
                    memcpy(out_id, e->d_name, 16);
                    out_id[16] = '\0';
                    found = 1;
                }
                free(other.data);
            }
            free(data.data);
        }
        fclose(fh);
    }
    closedir(d);
    return found;
}

int door_spool_hook_payload(const char *root, const char *payload, size_t len,
                            const char *op, const char *reason, char out_id[17]) {
    out_id[0] = '\0';
    if (!root || !*root || !payload) return 0;
    buf_t session, tool, idin, body;
    int result = 0;
    int b_session = buf_init(&session, 64), b_tool = buf_init(&tool, 64);
    int b_idin = buf_init(&idin, 256), b_body = buf_init(&body, len + 512);
    if (!(b_session && b_tool && b_idin && b_body)) goto done;
    if (!door_json_top_string(payload, len, "session_id", &session)) session.len = 0;
    if (!door_json_top_string(payload, len, "tool_use_id", &tool)) tool.len = 0;
    size_t sess_n = session.len ? session.len - 1 : 0;
    size_t tool_n = tool.len ? tool.len - 1 : 0;
    if (!buf_append(&idin, session.data, sess_n)) goto done;
    if (tool_n) {
        if (!buf_append(&idin, tool.data, tool_n)) goto done;
    } else if (!buf_append(&idin, payload, len)) {
        goto done;
    }
    sha1_hex16((const unsigned char *)idin.data, idin.len, out_id);

    char header_tail[48];
    snprintf(header_tail, sizeof header_tail, ",\"spooled_at\":%lld,\"session_id\":\"", (long long)time(NULL));
    int ok = buf_append_cstr(&body, "{\"spool_id\":\"") && buf_append_cstr(&body, out_id) &&
        buf_append_cstr(&body, "\",\"op\":\"") && buf_append_json_escaped(&body, op, strlen(op)) &&
        buf_append_cstr(&body, "\",\"reason\":\"") && buf_append_json_escaped(&body, reason, strlen(reason)) &&
        buf_append_cstr(&body, "\"") && buf_append_cstr(&body, header_tail) &&
        buf_append_json_escaped(&body, session.data, sess_n) &&
        buf_append_cstr(&body, "\",\"repo_root\":\"") && buf_append_json_escaped(&body, root, strlen(root)) &&
        buf_append_cstr(&body, "\"}\n") && buf_append(&body, payload, len);
    if (!ok) goto done;

    char dir[4096 + 64], path[4096 + 96];
    size_t rn = strlen(root);
    if (rn > 4096) goto done;
    snprintf(dir, sizeof dir, "%s/.coordinator-local", root);
    if (!spool_mkdir(dir, 0755)) goto done;
    snprintf(dir, sizeof dir, "%s/.coordinator-local/ask-spool", root);
    if (!spool_mkdir(dir, 0700)) goto done;
    {
        buf_t key;
        if (buf_init(&key, 128)) {
            char other[17];
            int is_dup = door_ask_dedupe_key(payload, len, &key) && spool_pending_duplicate(dir, key.data, other);
            free(key.data);
            if (is_dup) {
                memcpy(out_id, other, 17);
                result = 2;
                goto done;
            }
        }
    }
    snprintf(path, sizeof path, "%s/%s.json", dir, out_id);
    int fd = open(dc_path(path, 0), O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
    if (fd < 0) {
        result = (errno == EEXIST) ? 2 : 0;
        goto done;
    }
    size_t off = 0;
    while (off < body.len) {
        ssize_t w = write(fd, body.data + off, body.len - off);
        if (w < 0 && errno == EINTR) continue;
        if (w <= 0) break;
        off += (size_t)w;
    }
    int closed = close(fd) == 0;
    if (off == body.len && closed) {
        result = 1;
    } else {
        unlink(dc_path(path, 0));
    }
done:
    if (b_session) free(session.data);
    if (b_tool) free(tool.data);
    if (b_idin) free(idin.data);
    if (b_body) free(body.data);
    return result;
}
#endif

int build_hook_spooled_envelope(buf_t *out, const char *spool_id, const char *event_name) {
    /* The withdraw hint trails the text; an overlong spool_id truncates it silently. */
    char text[384];
    snprintf(text, sizeof text,
             "SPOOLED as %s: do not resubmit. A run the drain leaves at stage minted starts with "
             "coordinator-invoke dispatch.minted_run '{\"run_id\":\"<run_id>\",\"action\":\"start\"}' "
             "(the run_id arrives in the drain's notice). "
             "Withdraw: coordinator-invoke ask_spool.withdraw '{\"spool_id\":\"%s\",\"reason\":\"...\"}'.",
             spool_id, spool_id);
    int ok = 1;
    ok &= buf_append_cstr(out, "{\"systemMessage\":\"coordinator: ");
    ok &= buf_append_json_escaped(out, text, strlen(text));
    ok &= buf_append_cstr(out, "\",\"suppressOutput\":false");
    if (event_takes_context(event_name)) {
        ok &= buf_append_cstr(out, ",\"hookSpecificOutput\":{\"hookEventName\":\"");
        ok &= buf_append_json_escaped(out, event_name, strlen(event_name));
        ok &= buf_append_cstr(out, "\",\"additionalContext\":\"coordinator: ");
        ok &= buf_append_json_escaped(out, text, strlen(text));
        ok &= buf_append_cstr(out, "\"");
        if (strcmp(event_name, "PreToolUse") == 0) {
            ok &= buf_append_cstr(out, ",\"permissionDecision\":\"deny\","
                                       "\"permissionDecisionReason\":\"coordinator: ");
            ok &= buf_append_json_escaped(out, text, strlen(text));
            ok &= buf_append_cstr(out, "\"");
        }
        ok &= buf_append_cstr(out, "}");
    }
    ok &= buf_append_cstr(out, "}\n");
    return ok;
}

int build_hook_deny_envelope(buf_t *out, const char *reason) {
    int ok = 1;
    ok &= buf_append_cstr(out,
        "{\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\","
        "\"permissionDecision\":\"deny\",\"permissionDecisionReason\":\"");
    ok &= buf_append_json_escaped(out, reason, strlen(reason));
    ok &= buf_append_cstr(out, "\"}}\n");
    return ok;
}


int is_provably_undispatched(long code) {
    return code == JSONRPC_PARSE_ERROR || code == JSONRPC_INVALID_REQUEST ||
           code == JSONRPC_METHOD_NOT_FOUND || code == JSONRPC_ENGINE_SKEW ||
           code == JSONRPC_ENGINE_TOKEN_SKEW || code == JSONRPC_UNTRUSTED_CALLER ||
           code == JSONRPC_UNSTAMPED_ENGINE_ROOT || code == JSONRPC_OP_SUSPENDED ||
           code == JSONRPC_ENTRYPOINT_NOT_WARM_LOADABLE ||
           code == JSONRPC_SETTINGS_HOME_MISMATCH;
}

int door_relays_server_error(long code) {
    return code == JSONRPC_WARM_DISPATCH_INDETERMINATE ||
           code == JSONRPC_POOL_NOT_STARTED;
}

int build_indeterminate_envelope(buf_t *out, const char *detail) {
    static const char *PREFIX = DOOR_INDETERMINATE_PREFIX;
    int ok = 1;
    ok &= buf_append_cstr(out,
        "{\"jsonrpc\":\"2.0\",\"id\":1,\"error\":{\"code\":-32004,\"message\":\"");
    ok &= buf_append_json_escaped(out, PREFIX, strlen(PREFIX));
    ok &= buf_append_json_escaped(out, detail, strlen(detail));
    ok &= buf_append_cstr(out, ")\"}}\n");
    return ok;
}

/* =========================================================================
 * Hook-mode repo-root recursive-search pre-check (door_core.h ::
 * door_repo_root_search_precheck). A C port of the git-grep-mappable subset
 * of `bash_guards/rewrite_repo_root_search.py :: _plan_segment` /
 * `_map_to_git_grep`, so the rewrite exists without the engine. Anything
 * outside the subset returns 0 and is left to the engine; the subset is
 * pinned by `repo_root_search_shapes.json` (rows with door_ports true).
 *
 * Trap: PRECHECK_NOTE must equal `rewrite_repo_root_search.REWRITE_NOTE`
 * byte for byte (test_hook_mode_repo_root_precheck.py).
 * ========================================================================= */
#define PRECHECK_NOTE \
    "Repo-root search rewritten to `git grep` (tracked files only); for content lookups use " \
    "the project index (project_semantic_search), for untracked paths the Grep tool."

#ifdef _WIN32
#define PC_STAT_STRUCT struct _stat
#define PC_STAT _stat
#else
#define PC_STAT_STRUCT struct stat
#define PC_STAT stat
#endif

typedef struct { char **v; size_t n, cap; } pc_toks;

static void pc_toks_free(pc_toks *t) {
    for (size_t i = 0; i < t->n; i++) free(t->v[i]);
    free(t->v);
    t->v = NULL;
    t->n = t->cap = 0;
}

static int pc_is_ws(char c) {
    return c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == '\f' || c == '\v';
}

static int pc_is_word(char c) {
    unsigned char u = (unsigned char)c;
    return (u >= '0' && u <= '9') || (u >= 'A' && u <= 'Z') || (u >= 'a' && u <= 'z') ||
           u == '_' || u >= 0x80;
}

/* `\b(?:find|rg|grep|egrep|fgrep)\b`, bytes >= 0x80 counted as word characters. */
static int pc_has_search_word(const char *s, size_t n) {
    static const char *const words[] = { "find", "rg", "grep", "egrep", "fgrep" };
    for (size_t i = 0; i < n; i++) {
        if (i > 0 && pc_is_word(s[i - 1])) continue;
        for (size_t w = 0; w < sizeof(words) / sizeof(words[0]); w++) {
            size_t wl = strlen(words[w]);
            if (i + wl <= n && memcmp(s + i, words[w], wl) == 0 &&
                (i + wl == n || !pc_is_word(s[i + wl]))) {
                return 1;
            }
        }
    }
    return 0;
}

/* Takes ownership of `cur`'s bytes; re-inits `cur`. */
static int pc_toks_push(pc_toks *t, buf_t *cur) {
    if (!buf_append(cur, "", 1)) return 0;
    if (t->n == t->cap) {
        size_t nc = t->cap ? t->cap * 2 : 8;
        char **g = (char **)realloc(t->v, nc * sizeof(char *));
        if (!g) return 0;
        t->v = g;
        t->cap = nc;
    }
    t->v[t->n++] = cur->data;
    return buf_init(cur, 32);
}

/* POSIX `shlex.split`: 1 ok, 0 unterminated quote / dangling backslash, -1 out of memory. */
static int pc_shlex_split(const char *s, size_t n, pc_toks *t) {
    buf_t cur;
    if (!buf_init(&cur, 32)) return -1;
    int in_tok = 0, ok = 1;
    size_t i = 0;
    while (i < n && ok) {
        char c = s[i];
        if (pc_is_ws(c)) {
            if (in_tok) {
                if (!pc_toks_push(t, &cur)) { free(cur.data); return -1; }
                in_tok = 0;
            }
            i++;
            continue;
        }
        in_tok = 1;
        if (c == '\'') {
            size_t j = i + 1;
            while (j < n && s[j] != '\'') j++;
            if (j >= n) { free(cur.data); return 0; }
            ok = buf_append(&cur, s + i + 1, j - i - 1);
            i = j + 1;
        } else if (c == '"') {
            i++;
            for (;;) {
                if (i >= n) { free(cur.data); return 0; }
                if (s[i] == '"') { i++; break; }
                if (s[i] == '\\') {
                    if (i + 1 >= n) { free(cur.data); return 0; }
                    if (s[i + 1] == '"' || s[i + 1] == '\\') {
                        ok = buf_append(&cur, s + i + 1, 1);
                        i += 2;
                    } else {
                        ok = buf_append(&cur, "\\", 1);
                        i++;
                    }
                } else {
                    ok = buf_append(&cur, s + i, 1);
                    i++;
                }
                if (!ok) break;
            }
        } else if (c == '\\') {
            if (i + 1 >= n) { free(cur.data); return 0; }
            ok = buf_append(&cur, s + i + 1, 1);
            i += 2;
        } else {
            ok = buf_append(&cur, &c, 1);
            i++;
        }
    }
    if (ok && in_tok) ok = pc_toks_push(t, &cur);
    if (!ok) { free(cur.data); return -1; }
    free(cur.data);
    return 1;
}

/* `shlex.quote`; 0 when the string is ASCII-safe except for bytes >= 0x80 (Python's `\w` is
 * Unicode-aware, this port is not, so whether Python quotes it is unknown). */
static int pc_quote(buf_t *out, const char *s) {
    size_t n = strlen(s);
    if (n == 0) return buf_append_cstr(out, "''") ? 1 : -1;
    int safe = 1, high = 0;
    for (size_t i = 0; i < n; i++) {
        unsigned char c = (unsigned char)s[i];
        if (c >= 0x80) { high = 1; continue; }
        if (!((c >= '0' && c <= '9') || (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') ||
              c == '_' || c == '@' || c == '%' || c == '+' || c == '=' || c == ':' ||
              c == ',' || c == '.' || c == '/' || c == '-')) {
            safe = 0;
        }
    }
    if (safe && high) return 0;
    if (safe) return buf_append(out, s, n) ? 1 : -1;
    int ok = buf_append_cstr(out, "'");
    for (size_t i = 0; i < n && ok; i++) {
        ok = s[i] == '\'' ? buf_append_cstr(out, "'\"'\"'") : buf_append(out, s + i, 1);
    }
    ok &= buf_append_cstr(out, "'");
    return ok ? 1 : -1;
}

/* Appends ` 'prefix value suffix'` (space-separated after the first) to `specs`: 1 ok, 0 not
 * quotable, -1 out of memory. */
static int pc_add_spec(buf_t *specs, const char *prefix, const char *value, size_t vlen,
                       const char *suffix) {
    buf_t spec;
    if (!buf_init(&spec, 32)) return -1;
    int ok = buf_append_cstr(&spec, prefix) && buf_append(&spec, value, vlen) &&
             buf_append_cstr(&spec, suffix) && buf_append(&spec, "", 1) &&
             (specs->len == 0 || buf_append_cstr(specs, " "));
    int q = ok ? pc_quote(specs, spec.data) : -1;
    free(spec.data);
    return q;
}

static int pc_head_is(const char *tok, const char *word) {
    const char *base = tok;
    for (const char *p = tok; *p; p++) if (*p == '/' || *p == '\\') base = p + 1;
    size_t bl = strlen(base), wl = strlen(word);
    if (bl >= 4 && (base[bl - 4] == '.') &&
        (strcmp(base + bl - 3, "exe") == 0 || strcmp(base + bl - 3, "EXE") == 0 ||
         strcmp(base + bl - 3, "cmd") == 0 || strcmp(base + bl - 3, "CMD") == 0)) {
        bl -= 4;
    }
    if (bl != wl) return 0;
    for (size_t i = 0; i < bl; i++) {
        char c = base[i];
        if (c >= 'A' && c <= 'Z') c = (char)(c - 'A' + 'a');
        if (c != word[i]) return 0;
    }
    return 1;
}

typedef struct {
    const char *cwd;
    int git_state; /* -1 unknown, 0 no `.git`, 1 has `.git` */
} pc_ctx;

static int pc_cwd_is_repo_root(pc_ctx *ctx) {
    if (ctx->git_state < 0) {
        ctx->git_state = 0;
        if (ctx->cwd && ctx->cwd[0]) {
            size_t n = strlen(ctx->cwd);
            char *path = (char *)malloc(n + 6);
            if (path) {
                memcpy(path, ctx->cwd, n);
                memcpy(path + n, "/.git", 6);
                PC_STAT_STRUCT st;
                if (PC_STAT(dc_path(path, 0), &st) == 0) ctx->git_state = 1;
                free(path);
            }
        }
    }
    return ctx->git_state;
}

/* A recursive grep per `_recursive_grep_targets`: -r/-R in a short cluster, or --recursive. */
static int pc_grep_is_recursive(char **a, size_t n) {
    int past_dd = 0;
    for (size_t i = 0; i < n; i++) {
        const char *s = a[i];
        if (strcmp(s, "--") == 0) { past_dd = 1; continue; }
        if (!past_dd && (strcmp(s, "--recursive") == 0 || strncmp(s, "--recursive=", 12) == 0 ||
                         strcmp(s, "--dereference-recursive") == 0 ||
                         strncmp(s, "--dereference-recursive=", 24) == 0)) {
            return 1;
        }
        if (s[0] == '-' && s[1] != '-' && s[1] != '\0') {
            for (const char *p = s + 1; *p; p++) if (*p == 'r' || *p == 'R') return 1;
        }
    }
    return 0;
}

/* One pipeline segment: 0 not a repo-root search (leave it), 1 rewritten into `nb`,
 * -1 a shape outside the subset (the whole pre-check yields), -2 out of memory. */
static int pc_plan(pc_ctx *ctx, const char *b, size_t n, buf_t *nb) {
    if (!pc_has_search_word(b, n)) return 0;
    pc_toks t = { NULL, 0, 0 };
    int sr = pc_shlex_split(b, n, &t);
    if (sr < 0) return -2;
    if (sr == 0) return -1;
    int rc = -1;
    if (t.n == 0) { pc_toks_free(&t); return 0; }
    const char *head = t.v[0];
    char **args = t.v + 1;
    size_t an = t.n - 1;
    if (pc_head_is(head, "find") || pc_head_is(head, "egrep") || pc_head_is(head, "fgrep")) goto done;
    int is_rg = strcmp(head, "rg") == 0;
    int is_grep = strcmp(head, "grep") == 0;
    if (!is_rg && !is_grep) {
        rc = (pc_head_is(head, "grep") || pc_head_is(head, "rg")) ? -1 : 0;
        goto done;
    }
    if (is_grep && !pc_grep_is_recursive(args, an)) { rc = 0; goto done; }
    if (memchr(b, '<', n) || memchr(b, '>', n) || memchr(b, '$', n) || memchr(b, '`', n) ||
        memchr(b, '(', n) || memchr(b, ')', n)) goto done;

    const char *ok_flags = is_rg ? "nilwF" : "nilwFErRI";
    char flags[16];
    size_t nflags = 0;
    const char **patterns = (const char **)malloc((an + 1) * sizeof(char *));
    const char **pos = (const char **)malloc((an + 1) * sizeof(char *));
    buf_t specs;
    if (!patterns || !pos || !buf_init(&specs, 64)) {
        free(patterns); free(pos);
        rc = -2;
        goto done;
    }
    size_t npat = 0, npos = 0;
    int mapped = 1, oom = 0;
    for (size_t i = 0; i < an && mapped; i++) {
        const char *a = args[i];
        if (strcmp(a, "--") == 0) {
            for (size_t k = i + 1; k < an; k++) pos[npos++] = args[k];
            break;
        }
        if (a[0] == '-' && a[1] == '-') {
            if (is_rg) { mapped = 0; break; }
            const char *eq = strchr(a, '=');
            size_t name_len = eq ? (size_t)(eq - a) : strlen(a);
            const char *value = eq ? eq + 1 : "";
            if (name_len == 9 && memcmp(a, "--include", 9) == 0 && eq && *value) {
                int q = pc_add_spec(&specs, ":(glob)**/", value, strlen(value), "");
                if (q < 0) { oom = 1; break; }
                if (q == 0) mapped = 0;
            } else if (name_len == 13 && memcmp(a, "--exclude-dir", 13) == 0 && eq && *value) {
                size_t vs = 0, ve = strlen(value);
                while (vs < ve && value[vs] == '/') vs++;
                while (ve > vs && value[ve - 1] == '/') ve--;
                int q = pc_add_spec(&specs, ":(exclude,glob)**/", value + vs, ve - vs, "/**");
                if (q < 0) { oom = 1; break; }
                if (q == 0) mapped = 0;
            } else if (strcmp(a, "--recursive") != 0) {
                mapped = 0;
            }
        } else if (a[0] == '-' && a[1] != '\0') {
            size_t cl = strlen(a + 1);
            for (size_t k = 0; k < cl && mapped; k++) {
                char ch = a[1 + k];
                if (ch == 'e') {
                    if (k != cl - 1 || i + 1 >= an) { mapped = 0; break; }
                    patterns[npat++] = args[i + 1];
                    i++;
                } else if (!strchr(ok_flags, ch)) {
                    mapped = 0;
                } else if (ch != 'r' && ch != 'R') {
                    int seen = 0;
                    for (size_t f = 0; f < nflags; f++) if (flags[f] == ch) seen = 1;
                    if (!seen && nflags < sizeof(flags) - 1) flags[nflags++] = ch;
                }
            }
        } else {
            pos[npos++] = a;
        }
    }
    size_t pos_start = 0;
    if (mapped && !oom) {
        if (npat == 0) {
            if (npos == 0) mapped = 0;
            else { patterns[npat++] = pos[0]; pos_start = 1; }
        }
    }
    if (mapped && !oom && is_rg) {
        int has_f = 0;
        for (size_t f = 0; f < nflags; f++) if (flags[f] == 'F') has_f = 1;
        if (!has_f) {
            int has_e = 0, ere = 0;
            for (size_t f = 0; f < nflags; f++) if (flags[f] == 'E') has_e = 1;
            for (size_t p = 0; p < npat; p++) {
                const char *s = patterns[p];
                for (; *s; s++) {
                    if (*s == '\\' && strchr("dDsSpPuUx", s[1]) && s[1]) mapped = 0;
                    if (strchr("|+?(){}", *s)) ere = 1;
                }
            }
            if (mapped && !has_e && ere && nflags < sizeof(flags) - 1) flags[nflags++] = 'E';
        }
    }
    size_t ntgt = npos - pos_start;
    if (mapped && !oom) {
        if (ntgt > 1) mapped = 0;
        else if (ntgt == 1 && strcmp(pos[pos_start], ".") != 0 && strcmp(pos[pos_start], "./") != 0) {
            mapped = 0;
        }
    }
    if (mapped && !oom && !pc_cwd_is_repo_root(ctx)) mapped = 0;
    if (mapped && !oom) {
        int ok = buf_append_cstr(nb, "git grep");
        if (nflags) {
            ok &= buf_append_cstr(nb, " -");
            ok &= buf_append(nb, flags, nflags);
        }
        for (size_t p = 0; p < npat && ok; p++) {
            ok &= buf_append_cstr(nb, " ");
            if (npat > 1 || patterns[p][0] == '-') ok &= buf_append_cstr(nb, "-e ");
            int q = pc_quote(nb, patterns[p]);
            if (q < 0) oom = 1;
            else if (q == 0) mapped = 0;
        }
        if (ok && specs.len > 0) {
            ok &= buf_append_cstr(nb, " -- ");
            ok &= buf_append(nb, specs.data, specs.len);
        }
        if (!ok) oom = 1;
    }
    free(patterns);
    free(pos);
    free(specs.data);
    rc = oom ? -2 : (mapped ? 1 : -1);
done:
    pc_toks_free(&t);
    return rc;
}

/* Rewrites `cmd` (CRs removed) into `newcmd`: 1 when at least one segment became a `git grep`
 * and every search segment was handled, 0 for no match or any out-of-subset shape, -1 OOM. */
static int pc_rewrite(const char *cmd_in, size_t len_in, const char *cwd, buf_t *newcmd) {
    char *cmd = (char *)malloc(len_in + 1);
    if (!cmd) return -1;
    size_t n = 0;
    for (size_t i = 0; i < len_in; i++) if (cmd_in[i] != '\r') cmd[n++] = cmd_in[i];
    cmd[n] = '\0';

    size_t k = 0;
    while (k < n && pc_is_ws(cmd[k])) k++;
    if (k + 2 < n && cmd[k] == 'c' && cmd[k + 1] == 'd' && pc_is_ws(cmd[k + 2])) {
        free(cmd);
        return 0;
    }

    pc_ctx ctx = { cwd, -1 };
    buf_t out;
    if (!buf_init(&out, n + 64)) { free(cmd); return -1; }
    size_t last = 0, start = 0, i = 0;
    char quote = 0;
    int rewrote = 0, result = 0, ok = 1;
    for (;;) {
        int boundary = 0;
        size_t span_end = i;
        if (i >= n) {
            boundary = 1;
            span_end = n;
        } else {
            char c = cmd[i];
            if (quote) {
                if (c == '\\' && quote == '"') i++;
                else if (c == quote) quote = 0;
            } else if (c == '\'' || c == '"') {
                quote = c;
            } else if (c == '\\') {
                i++;
            } else if (c == '|' || c == ';' || c == '&' || c == '\n') {
                boundary = 1;
                span_end = i;
            }
        }
        if (boundary) {
            size_t bs = start, be = span_end;
            while (bs < be && pc_is_ws(cmd[bs])) bs++;
            while (be > bs && pc_is_ws(cmd[be - 1])) be--;
            if (be > bs) {
                buf_t nb;
                if (!buf_init(&nb, 64)) { result = -1; break; }
                int pr = pc_plan(&ctx, cmd + bs, be - bs, &nb);
                if (pr == 1) {
                    ok = buf_append(&out, cmd + last, start - last) &&
                         buf_append(&out, cmd + start, bs - start) &&
                         buf_append(&out, nb.data, nb.len) &&
                         buf_append(&out, cmd + be, span_end - be);
                    last = span_end;
                    rewrote = 1;
                    if (!ok) { free(nb.data); result = -1; break; }
                }
                free(nb.data);
                if (pr == -2) { result = -1; break; }
                if (pr == -1) { result = 0; rewrote = 0; break; }
            }
            if (i >= n) break;
            start = i + 1;
        }
        i++;
    }
    if (result == 0 && rewrote) {
        if (buf_append(&out, cmd + last, n - last) && buf_append(newcmd, out.data, out.len)) result = 1;
        else result = -1;
    }
    free(out.data);
    free(cmd);
    return result;
}

static int pc_envelope(buf_t *out, const char *new_cmd, size_t new_len, const char *other_pairs,
                       size_t other_len) {
    int ok = buf_append_cstr(out,
        "{\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\",\"updatedInput\":{");
    if (other_len) {
        ok &= buf_append(out, other_pairs, other_len);
        ok &= buf_append_cstr(out, ",");
    }
    ok &= buf_append_cstr(out, "\"command\":\"");
    ok &= buf_append_json_escaped(out, new_cmd, new_len);
    ok &= buf_append_cstr(out, "\"},\"additionalContext\":\"");
    ok &= buf_append_json_escaped(out, PRECHECK_NOTE, strlen(PRECHECK_NOTE));
    ok &= buf_append_cstr(out, "\"}}\n");
    return ok;
}

static int pc_repo_served(const char *cwd);

int door_repo_root_search_precheck(const char *cmd, size_t len, const char *cwd_utf8, buf_t *out) {
    buf_t nc;
    if (!buf_init(&nc, 64)) return -1;
    int r = pc_rewrite(cmd, len, cwd_utf8, &nc);
    if (r == 1 && pc_repo_served(cwd_utf8)) r = 0;
    if (r == 1) {
        size_t mark = out->len;
        if (!pc_envelope(out, nc.data, nc.len, NULL, 0)) { out->len = mark; r = -1; }
    }
    free(nc.data);
    return r;
}

/* Next `"key": value` pair of the object `c` is inside: 1 pair (key unescaped into `key`,
 * value spans [*vs, *ve)), 0 at the closing brace, -1 malformed. */
static int pc_obj_next(cursor_t *c, buf_t *key, const char **vs, const char **ve) {
    for (;;) {
        skip_ws(c);
        if (c->p >= c->end) return -1;
        if (*c->p == '}') { c->p++; return 0; }
        if (*c->p == ',') { c->p++; continue; }
        break;
    }
    key->len = 0;
    if (!parse_json_string(c, key)) return -1;
    skip_ws(c);
    if (c->p >= c->end || *c->p != ':') return -1;
    c->p++;
    skip_ws(c);
    *vs = c->p;
    if (!skip_json_value(c)) return -1;
    *ve = c->p;
    return 1;
}

static int pc_key_is(const buf_t *key, const char *name) {
    return key->len == strlen(name) && memcmp(key->data, name, key->len) == 0;
}

/* Mirrors `_rag_serving.serves_repo` for a cwd that is a repo root (the precheck only
 * rewrites there): the per-box `rag-nudge-server.json` verdict must be fresh (<= 30 min), have
 * `"reachable": true`, and list the cwd's directory name (ASCII case-insensitive) in `sources`.
 * Any read or parse failure is "not served", so the rewrite proceeds. One stat plus one read.
 * Trap: the verdict directory is named by `$COORDINATOR_RAG_STATE_DIR`, else by the first line of
 * `<settings-home>/rag-state-dir` (written by scripts/setup.py on every install run, upgrades
 * included, or reported missing there); `_rag_serving._state_dir` must resolve the same way.
 * No codename literal may appear in this file. */
#define PC_VERDICT_MAX_AGE_S 1800
#define PC_VERDICT_MAX_BYTES 65536
#define PC_VERDICT_FILE "rag-nudge-server.json"
#define PC_STATE_DIR_ENV "COORDINATOR_RAG_STATE_DIR"
#define PC_STATE_DIR_POINTER "rag-state-dir"

#define PC_SETTINGS_DIR ".agent-coordinator-settings"
#define PC_LEGACY_SETTINGS_DIR ".coordinator-claude-settings"

static int pc_dir_exists(const char *base, const char *name) {
    char p[1024];
    struct stat st;
    int n = snprintf(p, sizeof p, "%s/%s", base, name);
    return n > 0 && (size_t)n < sizeof p && stat(dc_path(p, 0), &st) == 0;
}

/* Lexical equality ignoring trailing separators; on Windows also case and
 * the separator kind. */
static int pc_path_equal(const char *a, const char *b) {
    size_t la = strlen(a), lb = strlen(b);
    while (la > 1 && (a[la - 1] == '/' || a[la - 1] == '\\')) la--;
    while (lb > 1 && (b[lb - 1] == '/' || b[lb - 1] == '\\')) lb--;
    if (la != lb) return 0;
    for (size_t i = 0; i < la; i++) {
        char x = a[i], y = b[i];
#ifdef _WIN32
        if (x == '\\') x = '/';
        if (y == '\\') y = '/';
        if (x >= 'A' && x <= 'Z') x = (char)(x + 32);
        if (y >= 'A' && y <= 'Z') y = (char)(y + 32);
#endif
        if (x != y) return 0;
    }
    return 1;
}

/* Same rule as `coordinator_core._settings_home.settings_home`; no memo. */
static int pc_settings_home(char *dst, size_t cap) {
    const char *base = dc_getenv("CLAUDE_HOME");
    if (!base || !base[0]) base = dc_getenv("USERPROFILE");
    if (!base || !base[0]) base = dc_getenv("HOME");
    const char *sh = dc_getenv("COORDINATOR_SETTINGS_HOME");
    int n;
    if (sh && sh[0]) {
        if (base && base[0] && pc_dir_exists(base, PC_SETTINGS_DIR)) {
            char legacy[1024];
            int ln = snprintf(legacy, sizeof legacy, "%s/%s", base, PC_LEGACY_SETTINGS_DIR);
            if (ln > 0 && (size_t)ln < sizeof legacy && pc_path_equal(sh, legacy)) {
                n = snprintf(dst, cap, "%s/%s", base, PC_SETTINGS_DIR);
                return n > 0 && (size_t)n < cap;
            }
        }
        n = snprintf(dst, cap, "%s", sh);
    } else {
        if (!base || !base[0]) return 0;
        const char *name = PC_SETTINGS_DIR;
        if (!pc_dir_exists(base, PC_SETTINGS_DIR) && pc_dir_exists(base, PC_LEGACY_SETTINGS_DIR))
            name = PC_LEGACY_SETTINGS_DIR;
        n = snprintf(dst, cap, "%s/%s", base, name);
    }
    return n > 0 && (size_t)n < cap;
}

static int pc_verdict_path(char *dst, size_t cap) {
    const char *dir = dc_getenv(PC_STATE_DIR_ENV);
    int n;
    if (dir && dir[0]) {
        n = snprintf(dst, cap, "%s/" PC_VERDICT_FILE, dir);
        return n > 0 && (size_t)n < cap;
    }
    char ptr[1024];
    if (!pc_settings_home(ptr, sizeof ptr)) return 0;
    size_t used = strlen(ptr);
    n = snprintf(ptr + used, sizeof ptr - used, "/" PC_STATE_DIR_POINTER);
    if (n < 0 || (size_t)n >= sizeof ptr - used) return 0;
    FILE *f = dc_open_read(dc_path(ptr, 0));
    if (!f) return 0;
    char line[900];
    size_t got = fread(line, 1, sizeof line - 1, f);
    fclose(f);
    size_t len = 0;
    while (len < got && line[len] != '\n' && line[len] != '\r') len++;
    while (len > 0 && (line[len - 1] == ' ' || line[len - 1] == '\t')) len--;
    if (len == 0) return 0;
    n = snprintf(dst, cap, "%.*s/" PC_VERDICT_FILE, (int)len, line);
    return n > 0 && (size_t)n < cap;
}

static int pc_names_equal_ci(const char *a, size_t an, const char *b, size_t bn) {
    if (an != bn) return 0;
    for (size_t i = 0; i < an; i++) {
        char x = a[i], y = b[i];
        if (x >= 'A' && x <= 'Z') x = (char)(x - 'A' + 'a');
        if (y >= 'A' && y <= 'Z') y = (char)(y - 'A' + 'a');
        if (x != y) return 0;
    }
    return 1;
}

static int pc_repo_served(const char *cwd) {
    if (!cwd || !cwd[0]) return 0;
    size_t end = strlen(cwd);
    while (end > 1 && (cwd[end - 1] == '/' || cwd[end - 1] == '\\')) end--;
    size_t start = end;
    while (start > 0 && cwd[start - 1] != '/' && cwd[start - 1] != '\\') start--;
    if (end == start) return 0;

    char path[1024];
    if (!pc_verdict_path(path, sizeof path)) return 0;
    PC_STAT_STRUCT st;
    if (PC_STAT(dc_path(path, 0), &st) != 0) return 0;
    double age = difftime(time(NULL), st.st_mtime);
    if (age < 0 || age > PC_VERDICT_MAX_AGE_S) return 0;
    if (st.st_size <= 0 || st.st_size > PC_VERDICT_MAX_BYTES) return 0;

    FILE *f = dc_open_read(dc_path(path, 0));
    if (!f) return 0;
    size_t cap = (size_t)st.st_size;
    char *data = (char *)malloc(cap);
    size_t got = data ? fread(data, 1, cap, f) : 0;
    fclose(f);
    if (!data || got == 0) { free(data); return 0; }

    int reachable = 0, served = 0;
    buf_t key, name;
    if (!buf_init(&key, 32) || !buf_init(&name, 32)) {
        free(key.data); free(name.data); free(data);
        return 0;
    }
    cursor_t c = { data, data + got };
    skip_ws(&c);
    if (c.p < c.end && *c.p == '{') {
        c.p++;
        const char *vs, *ve;
        int pr;
        while ((pr = pc_obj_next(&c, &key, &vs, &ve)) == 1) {
            if (pc_key_is(&key, "reachable")) {
                reachable = (ve - vs == 4 && memcmp(vs, "true", 4) == 0);
            } else if (pc_key_is(&key, "sources") && *vs == '[') {
                cursor_t sub = { vs + 1, ve };
                for (;;) {
                    skip_ws(&sub);
                    if (sub.p >= sub.end || *sub.p == ']') break;
                    if (*sub.p == ',') { sub.p++; continue; }
                    if (*sub.p == '"') {
                        name.len = 0;
                        if (!parse_json_string(&sub, &name)) break;
                        if (pc_names_equal_ci(name.data, name.len, cwd + start, end - start)) served = 1;
                    } else if (!skip_json_value(&sub)) {
                        break;
                    }
                }
            }
        }
    }
    free(key.data); free(name.data); free(data);
    return reachable && served;
}

int door_repo_root_search_precheck_payload(const char *payload, size_t plen, buf_t *out) {
    cursor_t c = { payload, payload + plen };
    skip_ws(&c);
    if (c.p >= c.end || *c.p != '{') return 0;
    c.p++;
    buf_t key, tool, cwd, cmd, nc, others;
    int have = buf_init(&key, 32) + buf_init(&tool, 16) + buf_init(&cwd, 64) + buf_init(&cmd, 128) +
               buf_init(&nc, 128) + buf_init(&others, 128);
    int r = 0;
    if (have != 6) {
        if (key.data) free(key.data);
        if (tool.data) free(tool.data);
        if (cwd.data) free(cwd.data);
        if (cmd.data) free(cmd.data);
        if (nc.data) free(nc.data);
        if (others.data) free(others.data);
        return -1;
    }
    const char *ti_s = NULL, *ti_e = NULL, *vs, *ve;
    int pr;
    while ((pr = pc_obj_next(&c, &key, &vs, &ve)) == 1) {
        cursor_t sub = { vs, ve };
        if (pc_key_is(&key, "tool_name") && *vs == '"') {
            tool.len = 0;
            if (!parse_json_string(&sub, &tool)) goto out;
        } else if (pc_key_is(&key, "cwd") && *vs == '"') {
            cwd.len = 0;
            if (!parse_json_string(&sub, &cwd)) goto out;
        } else if (pc_key_is(&key, "tool_input")) {
            ti_s = vs;
            ti_e = ve;
        }
    }
    if (pr != 0 || !ti_s || *ti_s != '{' || !pc_key_is(&tool, "Bash")) goto out;
    {
        cursor_t ti = { ti_s + 1, ti_e };
        int have_cmd = 0;
        while ((pr = pc_obj_next(&ti, &key, &vs, &ve)) == 1) {
            if (pc_key_is(&key, "command")) {
                cursor_t sub = { vs, ve };
                if (*vs != '"') goto out;
                cmd.len = 0;
                if (!parse_json_string(&sub, &cmd)) goto out;
                have_cmd = 1;
            } else {
                if (others.len && !buf_append_cstr(&others, ",")) { r = -1; goto out; }
                if (!buf_append_cstr(&others, "\"") ||
                    !buf_append_json_escaped(&others, key.data, key.len) ||
                    !buf_append_cstr(&others, "\":") || !buf_append(&others, vs, (size_t)(ve - vs))) {
                    r = -1;
                    goto out;
                }
            }
        }
        if (pr != 0 || !have_cmd) goto out;
    }
    if (!buf_append(&cwd, "", 1)) { r = -1; goto out; }
    r = pc_rewrite(cmd.data, cmd.len, cwd.len > 1 ? cwd.data : NULL, &nc);
    if (r == 1 && pc_repo_served(cwd.data)) r = 0;
    if (r == 1) {
        size_t mark = out->len;
        if (!pc_envelope(out, nc.data, nc.len, others.data, others.len)) { out->len = mark; r = -1; }
    }
out:
    free(key.data); free(tool.data); free(cwd.data); free(cmd.data); free(nc.data); free(others.data);
    return r;
}

/* IRREVERSIBLE-EXTERNAL COMMAND SHAPES -- the warm-timeout leg of the
 * `_IRREVERSIBLE` matcher in `hooks/preuse_bash_dispatch.py`. DR-402's carve-out:
 * a guard that cannot run allows and says so, except an irreversible-external
 * class (DR-468 scope: push/PR to a remote, p4 submit/shelve, branch/stash
 * destruction), which is denied and retryable. The table's names equal
 * `_IRREVERSIBLE`'s names; `test_irreversible_precheck_table_parity.py` pins both
 * directions. Row: {name, tool, verb, sub}; `sub` "" means no second verb. A
 * `git branch` row's `sub` "-D" matches `-D`, or `--delete` with `--force`.
 * Tokens, not substrings: `git commit -m "git push later"` is not a push. */
typedef struct {
    const char *name;
    const char *tool;
    const char *verb;
    const char *sub;
} door_irreversible_shape_t;

static const door_irreversible_shape_t door_irreversible_command_shapes[] = {
    { "git push", "git", "push", "" },
    { "p4 submit", "p4", "submit", "" },
    { "p4 shelve", "p4", "shelve", "" },
    { "gh pr merge", "gh", "pr", "merge" },
    { "gh release create", "gh", "release", "create" },
    { "git branch -D", "git", "branch", "-D" },
    { "git stash drop", "git", "stash", "drop" },
    { "git stash clear", "git", "stash", "clear" },
};

#define DI_SHAPES_COUNT (sizeof(door_irreversible_command_shapes) / sizeof(door_irreversible_command_shapes[0]))

static int di_eq(const char *a, const char *b) { return strcmp(a, b) == 0; }

static int di_eq_ci(const char *a, const char *b) {
    for (; *a && *b; a++, b++) {
        char x = *a, y = *b;
        if (x >= 'A' && x <= 'Z') x = (char)(x - 'A' + 'a');
        if (y >= 'A' && y <= 'Z') y = (char)(y - 'A' + 'a');
        if (x != y) return 0;
    }
    return *a == *b;
}

static int di_is_assignment(const char *t) {
    if (!((*t >= 'A' && *t <= 'Z') || (*t >= 'a' && *t <= 'z') || *t == '_')) return 0;
    for (t++; *t; t++) {
        if (*t == '=') return 1;
        if (!((*t >= 'A' && *t <= 'Z') || (*t >= 'a' && *t <= 'z') || (*t >= '0' && *t <= '9') || *t == '_')) return 0;
    }
    return 0;
}

static int di_rest_has(char **tok, size_t from, size_t n, const char *want) {
    for (size_t i = from; i < n; i++) if (di_eq(tok[i], want)) return 1;
    return 0;
}

/* Tokens of one command segment (leading assignments not yet skipped). */
static int di_segment_matches(char **tok, size_t n) {
    size_t i = 0;
    while (i < n && di_is_assignment(tok[i])) i++;
    if (i >= n) return 0;
    const char *tool = tok[i++];
    const char *want_tool = NULL;
    if (di_eq(tool, "git")) want_tool = "git";
    else if (di_eq_ci(tool, "gh")) want_tool = "gh";
    else if (di_eq_ci(tool, "p4")) want_tool = "p4";
    if (!want_tool) return 0;
    if (di_eq(want_tool, "git")) {
        while (i < n && tok[i][0] == '-') {
            if ((di_eq(tok[i], "-c") || di_eq(tok[i], "-C")) && i + 1 < n) i += 2;
            else i++;
        }
    } else if (di_eq(want_tool, "p4")) {
        while (i < n && tok[i][0] == '-') {
            i++;
            if (i < n && tok[i][0] != '-' && !di_eq_ci(tok[i], "submit") && !di_eq_ci(tok[i], "shelve")) i++;
        }
    }
    if (i >= n) return 0;
    int ci = !di_eq(want_tool, "git");
    for (size_t s = 0; s < DI_SHAPES_COUNT; s++) {
        const door_irreversible_shape_t *row = &door_irreversible_command_shapes[s];
        if (!di_eq(row->tool, want_tool)) continue;
        if (!(ci ? di_eq_ci(tok[i], row->verb) : di_eq(tok[i], row->verb))) continue;
        if (row->sub[0] == '\0') return 1;
        if (di_eq(row->sub, "-D")) {
            if (di_rest_has(tok, i + 1, n, "-D")) return 1;
            if (di_rest_has(tok, i + 1, n, "--delete") && di_rest_has(tok, i + 1, n, "--force")) return 1;
            continue;
        }
        if (i + 1 < n && (ci ? di_eq_ci(tok[i + 1], row->sub) : di_eq(tok[i + 1], row->sub))) return 1;
    }
    return 0;
}

/* Splits `cmd` on `&&`, `||`, `;`, `|` (and the single `&`, newline and
 * parentheses the Python matcher also splits on) outside quotes, tokenizes
 * each segment, and asks `fn`. Mode 0 is the shape table's tokenizer, unchanged.
 * DI_MODE_BASH / DI_MODE_PS are the native guard leg's: a `$(...)` or backtick
 * substitution is walked as its own command and leaves a literal `$` or backtick
 * in the outer token; a backslash is literal unless it escapes a shell
 * metacharacter (a Windows path survives); bash drops heredoc bodies; PowerShell
 * escapes with the backtick. */
#define DI_MODE_BASH 1
#define DI_MODE_PS 2
#define DI_MAX_DEPTH 4
#define DI_HEREDOC_MAX 4
#define DI_HEREDOC_TAG_MAX 64

typedef int (*di_seg_fn)(char **tok, size_t n, int mode, int depth);

static int di_walk(const char *cmd, size_t len, int mode, di_seg_fn fn, int depth);

static size_t di_subst(const char *cmd, size_t len, size_t i, int mode, di_seg_fn fn, int depth,
                       int *found) {
    size_t from, close = len;
    if (cmd[i] == '$') {
        int d = 0;
        from = i + 2;
        for (size_t j = i + 1; j < len; j++) {
            if (cmd[j] == '(') d++;
            else if (cmd[j] == ')' && --d == 0) { close = j; break; }
        }
    } else {
        from = i + 1;
        for (size_t j = from; j < len; j++) if (cmd[j] == '`') { close = j; break; }
    }
    if (close > from && di_walk(cmd + from, close - from, mode, fn, depth + 1)) *found = 1;
    return close < len ? close : len - 1;
}

static int di_walk(const char *cmd, size_t len, int mode, di_seg_fn fn, int depth) {
    if (depth > DI_MAX_DEPTH) return 0;
    char *work = (char *)malloc(len + 2);
    char **tok = (char **)malloc(sizeof(char *) * (len + 2));
    if (!work || !tok) { free(work); free(tok); return 0; }
    size_t w = 0, nt = 0, hd_n = 0;
    int in_tok = 0, found = 0;
    char quote = 0;
    char hd[DI_HEREDOC_MAX][DI_HEREDOC_TAG_MAX];
    for (size_t i = 0; i <= len && !found; i++) {
        char ch = i < len ? cmd[i] : '\n';
        if (quote) {
            if (i >= len) { quote = 0; }
            else if (ch == quote) { quote = 0; continue; }
            else if (quote == '"' && mode && ch == '$' && i + 1 < len && cmd[i + 1] == '(') {
                work[w++] = ch;
                i = di_subst(cmd, len, i, mode, fn, depth, &found);
                continue;
            }
            else if (quote == '"' && (mode & DI_MODE_BASH) && ch == '`') {
                work[w++] = ch;
                i = di_subst(cmd, len, i, mode, fn, depth, &found);
                continue;
            }
            else if (quote == '"' && (mode & DI_MODE_PS) && ch == '`' && i + 1 < len) { work[w++] = cmd[++i]; continue; }
            else if (quote == '"' && ch == '\\' && i + 1 < len) {
                if (mode && ((mode & DI_MODE_PS) || !strchr("\"\\$`", cmd[i + 1]))) work[w++] = ch;
                else work[w++] = cmd[++i];
                continue;
            }
            else { work[w++] = ch; continue; }
        }
        if (ch == '\'' || ch == '"') {
            quote = ch;
            if (!in_tok) { tok[nt++] = work + w; in_tok = 1; }
            continue;
        }
        if ((mode & DI_MODE_PS) && ch == '`' && i + 1 < len) {
            if (!in_tok) { tok[nt++] = work + w; in_tok = 1; }
            work[w++] = cmd[++i];
            continue;
        }
        if (ch == '\\' && i + 1 < len) {
            if (!in_tok) { tok[nt++] = work + w; in_tok = 1; }
            if (mode && ((mode & DI_MODE_PS) || !strchr(" \t\n\"'\\$`;&|()<>", cmd[i + 1]))) work[w++] = ch;
            else work[w++] = cmd[++i];
            continue;
        }
        if (mode && ch == '$' && i + 1 < len && cmd[i + 1] == '(') {
            if (!in_tok) { tok[nt++] = work + w; in_tok = 1; }
            work[w++] = ch;
            i = di_subst(cmd, len, i, mode, fn, depth, &found);
            continue;
        }
        if ((mode & DI_MODE_BASH) && ch == '`') {
            if (!in_tok) { tok[nt++] = work + w; in_tok = 1; }
            work[w++] = ch;
            i = di_subst(cmd, len, i, mode, fn, depth, &found);
            continue;
        }
        if (ch == ' ' || ch == '\t' || ch == '\r') {
            if (in_tok) { work[w++] = '\0'; in_tok = 0; }
            continue;
        }
        if (ch == ';' || ch == '|' || ch == '&' || ch == '\n' || ch == '(' || ch == ')') {
            if (in_tok) { work[w++] = '\0'; in_tok = 0; }
            if (nt && fn(tok, nt, mode, depth)) found = 1;
            nt = 0;
            if (ch == '\n' && hd_n && i < len && !found) {
                size_t pos = i + 1;
                for (size_t h = 0; h < hd_n && pos < len; h++) {
                    for (;;) {
                        size_t e = pos, s;
                        while (e < len && cmd[e] != '\n') e++;
                        for (s = pos; s < e && cmd[s] == '\t'; s++) {}
                        size_t le = (e > s && cmd[e - 1] == '\r') ? e - 1 : e;
                        int hit = le - s == strlen(hd[h]) && memcmp(cmd + s, hd[h], le - s) == 0;
                        pos = e < len ? e + 1 : len;
                        if (hit || pos >= len) break;
                    }
                }
                hd_n = 0;
                i = pos - 1;
            }
            continue;
        }
        if ((mode & DI_MODE_BASH) && ch == '<' && i + 1 < len && cmd[i + 1] == '<' &&
            (i + 2 >= len || cmd[i + 2] != '<') && (i == 0 || cmd[i - 1] != '<') &&
            hd_n < DI_HEREDOC_MAX) {
            size_t j = i + 2, d = 0;
            if (j < len && cmd[j] == '-') j++;
            while (j < len && (cmd[j] == ' ' || cmd[j] == '\t')) j++;
            if (j < len && (cmd[j] == '\'' || cmd[j] == '"' || cmd[j] == '\\')) j++;
            while (j < len && d < DI_HEREDOC_TAG_MAX - 1 &&
                   ((cmd[j] >= 'A' && cmd[j] <= 'Z') || (cmd[j] >= 'a' && cmd[j] <= 'z') ||
                    (cmd[j] >= '0' && cmd[j] <= '9') || cmd[j] == '_'))
                hd[hd_n][d++] = cmd[j++];
            if (d) { hd[hd_n][d] = '\0'; hd_n++; }
        }
        if (!in_tok) { tok[nt++] = work + w; in_tok = 1; }
        work[w++] = ch;
    }
    free(work);
    free(tok);
    return found;
}

static int di_shape_segment(char **tok, size_t n, int mode, int depth) {
    (void)mode; (void)depth;
    return di_segment_matches(tok, n);
}

static int cl_command_is_irreversible(const char *cmd, size_t len, int ps);

static int di_command_is_irreversible(const char *cmd, size_t len, int ps) {
    return di_walk(cmd, len, 0, di_shape_segment, 0) || cl_command_is_irreversible(cmd, len, ps);
}

/* NATIVE GUARD LEG -- deny cases of four Python guards, run when no
 * warm verdict is reachable. Each matcher mirrors one guard's deny predicate:
 * `bash_guards/block_empty_source_push.py`, `block_worktree_creation.py`,
 * `guard_uncapped_pytest_plugin.py`, and the protected targets of `_dc_rm.py`. Not a row of the shape table above: that
 * table denies whole verbs on a cold timeout (its `git push` row over-denies an
 * unheld push); these rows deny only what the Python guard denies.
 * block-held-push and every partial or superset guard stay out. Trap: a Python
 * guard's allowlist or wrapper set changes here too. */
static int dg_ieq(const char *a, const char *b, size_t n) {
    for (size_t i = 0; i < n; i++) {
        char x = a[i], y = b[i];
        if (x >= 'A' && x <= 'Z') x = (char)(x - 'A' + 'a');
        if (y >= 'A' && y <= 'Z') y = (char)(y - 'A' + 'a');
        if (x != y) return 0;
    }
    return 1;
}

static int dg_has(const char *hay, size_t hlen, const char *needle) {
    size_t nl = strlen(needle);
    for (size_t i = 0; i + nl <= hlen; i++) if (dg_ieq(hay + i, needle, nl)) return 1;
    return 0;
}

/* `normalize_executable_basename`: last path component, trailing dots/spaces and
 * `.exe`/`.cmd` dropped, lower-cased. */
static void dg_base(const char *t, char *out, size_t cap) {
    size_t n = strlen(t), s;
    while (n && (t[n - 1] == '/' || t[n - 1] == '\\')) n--;
    for (s = n; s && t[s - 1] != '/' && t[s - 1] != '\\'; s--) {}
    while (n > s && (t[n - 1] == '.' || t[n - 1] == ' ')) n--;
    if (n - s >= 4 && (dg_ieq(t + n - 4, ".exe", 4) || dg_ieq(t + n - 4, ".cmd", 4))) n -= 4;
    size_t m = n - s;
    if (m >= cap) m = cap - 1;
    for (size_t k = 0; k < m; k++) {
        char c = t[s + k];
        out[k] = (c >= 'A' && c <= 'Z') ? (char)(c - 'A' + 'a') : c;
    }
    out[m] = '\0';
}

static int dg_in(const char *t, const char *const *set) {
    for (; *set; set++) if (di_eq(t, *set)) return 1;
    return 0;
}

typedef struct {
    const char *base;
    const char *const *taking;
    const char *const *boolean;
    int worktree_only;
} dg_wrapper_t;

static const char *const dg_none[] = { NULL };
static const char *const dg_timeout_arg[] = { "-k", "--kill-after", "-s", "--signal", NULL };
static const char *const dg_timeout_bool[] = { "--foreground", "--preserve-status", "-v", "--verbose", NULL };
static const char *const dg_nice_arg[] = { "-n", "--adjustment", NULL };
static const char *const dg_ionice_arg[] = { "-c", "--class", "-n", "--classdata", "-p", "--pid", NULL };
static const char *const dg_stdbuf_arg[] = { "-i", "--input", "-o", "--output", "-e", "--error", NULL };
static const char *const dg_sudo_arg[] = {
    "-u", "--user", "-g", "--group", "-p", "--prompt", "-r", "--role", "-t", "--type", "-C",
    "--close-from", "-T", "--command-timeout", "-U", "--other-user", "-h", "--host", "-R",
    "--chroot", "-D", "--chdir", NULL };
static const char *const dg_sudo_bool[] = {
    "-A", "--askpass", "-b", "--background", "-E", "--preserve-env", "-H", "--set-home", "-i",
    "--login", "-K", "--remove-timestamp", "-k", "--reset-timestamp", "-l", "--list", "-n",
    "--non-interactive", "-P", "--preserve-groups", "-S", "--stdin", "-s", "--shell", "-v",
    "--validate", "-B", "--bell", NULL };
static const char *const dg_doas_arg[] = { "-u", "-C", NULL };
static const char *const dg_doas_bool[] = { "-L", "-n", "-s", NULL };
static const char *const dg_setsid_bool[] = { "-c", "--ctty", "-f", "--fork", "-w", "--wait", NULL };
static const char *const dg_strace_arg[] = {
    "-e", "-o", "-p", "-s", "-E", "-u", "-a", "-b", "-I", "-P", "-O", "-S", NULL };
static const char *const dg_strace_bool[] = {
    "-f", "-ff", "-c", "-C", "-d", "-h", "-i", "-q", "-qq", "-r", "-t", "-tt", "-ttt", "-T", "-v",
    "-V", "-y", "-yy", "-z", "-Z", "-k", "-w", NULL };

static const dg_wrapper_t dg_wrappers[] = {
    { "sudo", dg_sudo_arg, dg_sudo_bool, 0 },
    { "command", dg_none, dg_none, 0 },
    { "time", dg_none, dg_none, 0 },
    { "exec", dg_none, dg_none, 0 },
    { "nice", dg_nice_arg, dg_none, 0 },
    { "nohup", dg_none, dg_none, 0 },
    { "ionice", dg_ionice_arg, dg_none, 0 },
    { "timeout", dg_timeout_arg, dg_timeout_bool, 0 },
    { "stdbuf", dg_stdbuf_arg, dg_none, 0 },
    { "setsid", dg_none, dg_setsid_bool, 0 },
    { "strace", dg_strace_arg, dg_strace_bool, 0 },
    { "doas", dg_doas_arg, dg_doas_bool, 0 },
    { "which", dg_none, dg_none, 1 },
    { "type", dg_none, dg_none, 1 },
    { "busybox", dg_none, dg_none, 1 },
};

static int dg_all_digits_dots(const char *t, int allow_dot) {
    if (!*t) return 0;
    for (; *t; t++) if (!((*t >= '0' && *t <= '9') || (allow_dot && *t == '.'))) return 0;
    return 1;
}

/* `^\d+(?:\.\d+)?[smhd]?$` */
static int dg_is_duration(const char *t) {
    size_t n = strlen(t);
    if (n && strchr("smhd", t[n - 1])) n--;
    char buf[32];
    if (n == 0 || n >= sizeof buf) return 0;
    memcpy(buf, t, n);
    buf[n] = '\0';
    if (!dg_all_digits_dots(buf, 1)) return 0;
    char *dot = strchr(buf, '.');
    return buf[0] != '.' && buf[n - 1] != '.' && (!dot || !strchr(dot + 1, '.'));
}

static size_t dg_skip_wrapper_argv(char **tok, size_t i, size_t n, const dg_wrapper_t *wr) {
    int dur = 0;
    while (i < n) {
        const char *t = tok[i];
        if (dg_in(t, wr->boolean)) { i++; continue; }
        if (t[0] == '-' && t[1] == '-' && strchr(t, '=')) { i++; continue; }
        if (dg_in(t, wr->taking)) { i += 2; continue; }
        if (strlen(t) > 2 && t[0] == '-' && t[1] != '-') {
            char flag[3] = { '-', t[1], '\0' };
            if (dg_in(flag, wr->taking)) { i++; continue; }
        }
        if (di_eq(wr->base, "timeout") && !dur && dg_is_duration(t)) { i++; dur = 1; continue; }
        if (di_eq(wr->base, "nice") && t[0] == '-' && dg_all_digits_dots(t + 1, 0)) { i++; continue; }
        break;
    }
    return i;
}

/* Index of the command-position token: grouping markers, env assignments, `env`
 * and the passthrough wrappers with their own argv peeled. */
static size_t dg_peel(char **tok, size_t n, int worktree) {
    size_t i = 0;
    while (i < n) {
        const char *t = tok[i];
        if (di_eq(t, "(") || di_eq(t, "{") || di_is_assignment(t)) { i++; continue; }
        char b[32];
        dg_base(t, b, sizeof b);
        if (di_eq(b, "env")) {
            i++;
            while (i < n && (di_is_assignment(tok[i]) || di_eq(tok[i], "-i") ||
                             di_eq(tok[i], "--ignore-environment"))) i++;
            continue;
        }
        const dg_wrapper_t *wr = NULL;
        for (size_t k = 0; k < sizeof dg_wrappers / sizeof dg_wrappers[0]; k++)
            if (di_eq(dg_wrappers[k].base, b) && (worktree || !dg_wrappers[k].worktree_only)) wr = &dg_wrappers[k];
        if (!wr) break;
        i = dg_skip_wrapper_argv(tok, i + 1, n, wr);
    }
    return i;
}

/* tok[head] is sh/bash/zsh/dash/ksh given a `-c` flag (standalone or bundled):
 * returns 1 and the payload token (NULL when the flag is last). */
static int dg_shell_c(char **tok, size_t n, size_t head, const char **payload) {
    char b[32];
    dg_base(tok[head], b, sizeof b);
    if (!(di_eq(b, "sh") || di_eq(b, "bash") || di_eq(b, "zsh") || di_eq(b, "dash") || di_eq(b, "ksh"))) return 0;
    for (size_t j = head + 1; j < n; j++) {
        const char *t = tok[j];
        int c = 0, letters = t[0] == '-' && t[1] && t[1] != '-';
        for (const char *p = t + 1; letters && *p; p++) {
            if (!((*p >= 'a' && *p <= 'z') || (*p >= 'A' && *p <= 'Z'))) letters = 0;
            if (*p == 'c') c = 1;
        }
        if (letters && c) { *payload = j + 1 < n ? tok[j + 1] : NULL; return 1; }
    }
    return 0;
}

#define DG_SHELL_C_RECURSE(SELF) \
    do { \
        const char *dg_pl = NULL; \
        if (dg_shell_c(tok, n, h, &dg_pl)) \
            return dg_pl ? di_walk(dg_pl, strlen(dg_pl), DI_MODE_BASH, SELF, depth + 1) : 0; \
    } while (0)

static const char *const dg_git_opt_arg[] = {
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--super-prefix", NULL };
static const char *const dg_push_opt_arg[] = { "-o", "--push-option", "--repo", "--receive-pack", "--exec", NULL };

static int dg_is_hex40(const char *s, size_t n) {
    if (n != 40) return 0;
    for (size_t i = 0; i < n; i++)
        if (!((s[i] >= '0' && s[i] <= '9') || (s[i] >= 'a' && s[i] <= 'f') || (s[i] >= 'A' && s[i] <= 'F'))) return 0;
    return 1;
}

/* `^-[A-Za-z]*d[A-Za-z]*$` */
static int dg_bundled_delete(const char *t) {
    if (t[0] != '-' || !t[1]) return 0;
    int d = 0;
    for (const char *p = t + 1; *p; p++) {
        if (!((*p >= 'a' && *p <= 'z') || (*p >= 'A' && *p <= 'Z'))) return 0;
        if (*p == 'd') d = 1;
    }
    return d;
}

/* `^(?:\d*|&)(?:>>?|<)&?` -- the match length, 0 when `t` is no redirection. */
static size_t dg_redirect_len(const char *t) {
    for (int amp = 0; amp < 2; amp++) {
        size_t p = 0;
        if (amp) { if (t[0] != '&') break; p = 1; }
        else while (t[p] >= '0' && t[p] <= '9') p++;
        if (t[p] == '>') { p++; if (t[p] == '>') p++; }
        else if (t[p] == '<') p++;
        else continue;
        if (t[p] == '&') p++;
        return p;
    }
    return 0;
}

static int dg_push_deny(char **tok, size_t n, int mode, int depth) {
    (void)mode;
    size_t h = dg_peel(tok, n, 0);
    if (h >= n) return 0;
    DG_SHELL_C_RECURSE(dg_push_deny);
    char b[32];
    dg_base(tok[h], b, sizeof b);
    if (!di_eq(b, "git") || h + 1 >= n) return 0;
    size_t i = h + 1;
    while (i < n && tok[i][0] == '-') i += dg_in(tok[i], dg_git_opt_arg) ? 2 : 1;
    if (i >= n || !di_eq(tok[i], "push")) return 0;
    char **args = tok + i + 1;
    size_t na = n - i - 1;
    for (size_t k = 0; k < na; k++)
        if (di_eq(args[k], "-n") || strncmp(args[k], "--dry-run", 9) == 0) return 0;
    for (size_t k = 0; k < na; k++)
        if (di_eq(args[k], "-d") || di_eq(args[k], "--delete") || dg_bundled_delete(args[k])) return 1;
    size_t npos = 0;
    for (size_t k = 0; k < na; k++) {
        const char *t = args[k];
        size_t rl = dg_redirect_len(t);
        if (rl) { if (rl == strlen(t)) k++; continue; }
        if (dg_in(t, dg_push_opt_arg)) { k++; continue; }
        if (t[0] == '-') continue;
        if (++npos == 1) continue;
        if (t[0] == '+') t++;
        const char *colon = strrchr(t, ':');
        if (!colon) continue;
        size_t sl = (size_t)(colon - t);
        if (sl == 0) return 1;
        int dyn = 0;
        for (size_t c = 0; c < sl; c++) if (t[c] == '$' || t[c] == '`') dyn = 1;
        if (dyn && !dg_is_hex40(t, sl)) return 1;
    }
    return 0;
}

static int dg_worktree_subcommand_denied(const char *second) {
    if (!second) return 0;
    return !(di_eq(second, "list") || di_eq(second, "remove") || di_eq(second, "prune"));
}

static int dg_worktree_deny(char **tok, size_t n, int mode, int depth) {
    (void)mode;
    size_t h = dg_peel(tok, n, 1);
    if (h >= n) return 0;
    DG_SHELL_C_RECURSE(dg_worktree_deny);
    char b[32];
    dg_base(tok[h], b, sizeof b);
    if (!di_eq(b, "git")) return 0;
    size_t i = h + 1;
    int ambiguous = 0;
    while (i < n) {
        const char *t = tok[i];
        if (di_eq(t, "-C") || di_eq(t, "-c") || di_eq(t, "--git-dir") || di_eq(t, "--work-tree")) { i += 2; continue; }
        if (di_eq(t, "--no-pager") || di_eq(t, "-P") || di_eq(t, "--bare") || di_eq(t, "--literal-pathspecs") ||
            di_eq(t, "--paginate") || di_eq(t, "--no-optional-locks")) { i++; continue; }
        if (t[0] == '-' && t[1] == '-' && strchr(t, '=')) { i++; continue; }
        if (t[0] == '-') ambiguous = 1;
        break;
    }
    if (ambiguous) {
        for (size_t k = 0; k < n; k++)
            if (di_eq(tok[k], "worktree")) return dg_worktree_subcommand_denied(k + 1 < n ? tok[k + 1] : NULL);
        return 0;
    }
    if (i >= n || !di_eq(tok[i], "worktree")) return 0;
    return dg_worktree_subcommand_denied(i + 1 < n ? tok[i + 1] : NULL);
}

static const char *const dg_packaged_plugins[] = {
    "xdist", "pytest_xdist", "cov", "pytest_cov", "timeout", "pytest_timeout", "pytester", "asyncio",
    "pytest_asyncio", "anyio", "mock", "pytest_mock", "randomly", "pytest_randomly", "rerunfailures",
    "pytest_rerunfailures", "benchmark", "pytest_benchmark", "hypothesis", "env", "pytest_env", "django",
    "pytest_django", "html", "pytest_html", "sugar", "pytest_sugar", "instafail", "pytest_instafail",
    "socket", "pytest_socket", "forked", "pytest_forked", "metadata", "pytest_metadata", "split",
    "pytest_split", NULL };

static int dg_is_python_head(const char *b) {
    if (di_eq(b, "py")) return 1;
    if (strncmp(b, "python", 6) != 0) return 0;
    for (b += 6; *b; b++) if (!((*b >= '0' && *b <= '9') || *b == '.')) return 0;
    return 1;
}

static int dg_pytest_deny(char **tok, size_t n, int mode, int depth) {
    (void)mode;
    size_t h = dg_peel(tok, n, 0);
    if (h >= n) return 0;
    DG_SHELL_C_RECURSE(dg_pytest_deny);
    char b[32], b2[32];
    dg_base(tok[h], b, sizeof b);
    size_t a0 = n;
    if (di_eq(b, "pytest") || di_eq(b, "py.test")) {
        a0 = h + 1;
    } else if (dg_is_python_head(b)) {
        int skip = 0;
        for (size_t j = h + 1; j < n; j++) {
            const char *t = tok[j];
            if (di_eq(t, "-m")) {
                if (j + 1 < n) {
                    dg_base(tok[j + 1], b2, sizeof b2);
                    if (di_eq(b2, "pytest")) a0 = j + 2;
                }
                break;
            }
            if (di_eq(t, "-X") || di_eq(t, "-W")) { skip = 1; continue; }
            if (skip) { skip = 0; continue; }
            if (t[0] != '-') break;
        }
    }
    for (size_t k = a0; k < n; k++) {
        const char *t = tok[k], *name = NULL;
        if (di_eq(t, "--")) break;
        if (di_eq(t, "-p")) { if (k + 1 < n) name = tok[++k]; }
        else if (strncmp(t, "-p=", 3) == 0) name = t + 3;
        else if (strncmp(t, "-p", 2) == 0 && strncmp(t, "--", 2) != 0 && t[2]) name = t + 2;
        if (!name) continue;
        size_t s = 0, e = strlen(name);
        while (s < e && (name[s] == '\'' || name[s] == '"')) s++;
        while (e > s && (name[e - 1] == '\'' || name[e - 1] == '"')) e--;
        if (e == s) continue;
        if (e - s >= 3 && strncmp(name + s, "no:", 3) == 0) continue;
        char pn[128];
        if (e - s >= sizeof pn) return 1;
        memcpy(pn, name + s, e - s);
        pn[e - s] = '\0';
        if (strncmp(pn, "no:", 3) == 0 || dg_in(pn, dg_packaged_plugins) ||
            strncmp(pn, "coordinator_core.testing.", 25) == 0) continue;
        return 1;
    }
    return 0;
}

/* RECURSIVE DELETE OF A PROTECTED DIRECTORY -- C twin of `protected_rm_target.py :: native_refusal`,
 * whose walker the engine's `destructive-rm` guard runs too. Claims DR-402's exclusion: losing a drive
 * root, home, the settings home or a repository is unrecoverable, so the door judges those targets
 * itself. A verdict on the named target, never on the missing answer: any other recursive delete, and
 * a target that cannot be read, keeps the not-checked note.
 * Invariant: refuses nothing the engine's guard allows; test_protected_delete_native_verdict.py runs
 * one table through both. Not di_walk: comments, `(cd x)` scope and Windows backslashes must read as
 * the engine reads them. No spawn; only a record folder is listed, for at most PR_WALK_MS, and of a folder directly
 * in a storage root the first entry. */
#define PR_MAX_COMMAND 65536
#define PR_MAX_DEPTH 4
#define PR_PATH 2048
#define PR_BRACES 64
#define PR_MAX_BYTES (64u << 20)

#define PR_WALK_MS 150
#define PR_INDEX_BYTES (128l << 20)

#define PR_POINTER_BYTES 1500
#define PR_REGISTRY_BYTES (1u << 20)
#define PR_MOUNTS_BYTES (16u << 20)

#ifdef _WIN32
__declspec(dllimport) unsigned long __stdcall GetFileAttributesW(const wchar_t *path);
__declspec(dllimport) unsigned int __stdcall GetDriveTypeW(const wchar_t *root);
__declspec(dllimport) unsigned long __stdcall GetEnvironmentVariableW(const wchar_t *name, wchar_t *value, unsigned long cap);
__declspec(dllimport) int __stdcall MultiByteToWideChar(unsigned int page, unsigned long flags, const char *s, int n,
                                                        wchar_t *out, int cap);
__declspec(dllimport) int __stdcall WideCharToMultiByte(unsigned int page, unsigned long flags, const wchar_t *s, int n,
                                                        char *out, int cap, const char *fallback, int *used);
__declspec(dllimport) void *__stdcall FindFirstFileW(const wchar_t *path, void *entry);
__declspec(dllimport) int __stdcall FindNextFileW(void *find, void *entry);
__declspec(dllimport) int __stdcall FindClose(void *find);
__declspec(dllimport) unsigned long long __stdcall GetTickCount64(void);
__declspec(dllimport) unsigned long __stdcall GetLastError(void);
__declspec(dllimport) void *__stdcall CreateFileW(const wchar_t *path, unsigned long access, unsigned long share, void *security,
                                                  unsigned long how, unsigned long flags, void *model);
__declspec(dllimport) unsigned long __stdcall GetFinalPathNameByHandleW(void *file, wchar_t *path, unsigned long cap,
                                                                        unsigned long flags);
__declspec(dllimport) int __stdcall CloseHandle(void *handle);
#define PR_UTF8 65001u
#endif

typedef struct pr_block { struct pr_block *next; } pr_block_t;
typedef struct { const char **w; size_t n; } pr_words_t;
/* `_Sets`, the stores and repositories among the kept (`others`: the kept without the repositories), and the same with
 * real paths for the roots on `drive`. */
typedef struct { pr_words_t listed, listed_deep, scratch, kept, others, durable, rebuildable; } pr_roots_t;
typedef struct { char drive[128]; pr_roots_t roots; } pr_real_t;
typedef struct { const char *point, *device, *root, *kind; } pr_mount_t;
#define PR_DRIVES 8
typedef struct {
    pr_block_t *blocks;
    size_t used;
    int failed;
    const char *cwd;
    char *home[2], *guard_home;
    char *reason;
    size_t rcap;
    /* Asked once per command, so a long operand list costs no memory or lookup per operand; "" when unset. */
    char settings[PR_PATH], home_key[2][PR_PATH], settings_name[7][PR_PATH], temp_key[3][PR_PATH], held_key[PR_PATH];
    pr_words_t reads[PR_MAX_DEPTH + 2]; /* sorted `_guard_reads` of each text around the removal */
    size_t nreads;
    pr_roots_t named;             /* `StorageRoots.by_name` */
    pr_real_t real[PR_DRIVES];    /* `_by_drive` */
    size_t nreal, nmounts;
    pr_mount_t *mounts;           /* Linux */
    pr_words_t no_link;           /* folders known to be no link */
    char untracked[PR_PATH]; /* what `PR_RECORDS` is about */
    long long walk_left;     /* ms, for all record folders of the command */
    struct pr_place *places;
    size_t nplaces;
    int places_known;
    int roots_known;    /* 0 not read, 1 read, -1 in doubt */
    int unjudged;       /* asking `repository_target`, not the judge */
    pr_words_t no_git;  /* folders that are no repository */
    pr_words_t build;   /* `StorageRoots.build` */
    pr_words_t repos;   /* the `repos.*` paths */
    pr_words_t remote_roots; /* `remote_roots.*`: 'D' for a trailing slash and star, else 'S', the host, "\n", the place */
    const char *remote; /* judging what ssh runs: the host, and after a blank the `-o HostName=` one */
    long long look_until; /* `pr_ms` when every `pr_holds_repository` of the command ends; 0 before the first */
    int no_judge;       /* asking `door_unverified_delete`: a dollar in single quotes is read as PR_DOLLAR */
    int lost;           /* a `cd` went where the command does not tell */
    pr_words_t bound;   /* names and values assigned in the command, in turn */
    int finds, narrowed, follows; /* judging the starts of a deleting `find`, not an `rm`: see `pr_find_starts` */
} pr_ctx_t;

#define PR_DOLLAR '\1'

static char *pr_alloc(pr_ctx_t *x, size_t n) {
    pr_block_t *b = x->used + n > PR_MAX_BYTES ? NULL : (pr_block_t *)malloc(sizeof *b + n + 1);
    if (!b) { x->failed = 1; return NULL; }
    x->used += n;
    b->next = x->blocks;
    x->blocks = b;
    ((char *)(b + 1))[0] = '\0';
    return (char *)(b + 1);
}

static char *pr_dup(pr_ctx_t *x, const char *s, size_t n) {
    char *d = pr_alloc(x, n);
    if (d) { memcpy(d, s, n); d[n] = '\0'; }
    return d;
}

/* Frees what was allocated after `mark`. */
static void pr_release(pr_ctx_t *x, pr_block_t *mark, size_t used) {
    while (x->blocks != mark) { pr_block_t *n = x->blocks->next; free(x->blocks); x->blocks = n; }
    x->used = used;
}

static void pr_push(pr_ctx_t *x, pr_words_t *v, const char *s) {
    if (!s) { x->failed = 1; return; }
    if (v->n == 0 || (v->n >= 4 && (v->n & (v->n - 1)) == 0)) {
        const char **g = (const char **)pr_alloc(x, (v->n ? 2 * v->n : 4) * sizeof *g);
        if (!g) return;
        if (v->n) memcpy(g, v->w, v->n * sizeof *g);
        v->w = g;
    }
    v->w[v->n++] = s;
}

static int pr_alpha(char c) { return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z'); }
static int pr_word(char c) { return pr_alpha(c) || (c >= '0' && c <= '9') || c == '_'; }
static int pr_sep(char c) { return c == '/' || c == '\\'; }
static int pr_starts(const char *s, const char *p) { return strncmp(s, p, strlen(p)) == 0; }
static int pr_starts_ci(const char *s, const char *p) {
    size_t n = strlen(p);
    return strlen(s) >= n && dg_ieq(s, p, n);
}
static void pr_lower(char *s) { for (; *s; s++) if (*s >= 'A' && *s <= 'Z') *s = (char)(*s + 32); }

/* `_quoted_segments`: words of each segment. 0 when a quote never closed and escapes were read. */
static int pr_segments(pr_ctx_t *x, const char *cmd, int escapes, pr_words_t **out, size_t *nseg) {
    size_t n = strlen(cmd), s = 0, w = 0, cap = 2;
    for (size_t i = 0; i < n; i++) cap += strchr("\n;&|()", cmd[i]) != NULL;
    char *buf = pr_alloc(x, 2 * n + 2), *word = NULL, quote = 0;
    pr_words_t *segs = (pr_words_t *)(void *)pr_alloc(x, cap * sizeof *segs);
    *out = segs;
    if (!buf || !segs) return 1;
    memset(&segs[0], 0, sizeof segs[0]);
    for (size_t i = 0; i < n; i++) {
        char c = cmd[i], nxt = cmd[i + 1], prev = i ? cmd[i - 1] : 0;
        char third = nxt ? cmd[i + 2] : 0;
#define PR_OPEN() do { if (!word) word = buf + w; } while (0)
        if (quote) {
            if (c == quote) quote = 0;
            else if (escapes && quote == '"' && c == '\\' && nxt == '"' && prev != ':') { buf[w++] = nxt; i++; }
            else buf[w++] = x->no_judge && quote == '\'' && c == '$' ? PR_DOLLAR : c;
        } else if (c == '"' || c == '\'') { quote = c; PR_OPEN(); }
        else if (c == '\\' && nxt == ' ' && prev != ':' && prev != ' ' && prev && third && third != '-') {
            PR_OPEN(); buf[w++] = ' '; i++;
        } else if (c == '\\' && nxt && strchr("\"';", nxt) && prev != ':') { PR_OPEN(); buf[w++] = nxt; i++; }
        else if (c == '#' && !word) { while (i + 1 < n && cmd[i + 1] != '\n') i++; }
        else if (strchr(" \t\r\n;&|()", c)) {
            if (word) { buf[w++] = '\0'; pr_push(x, &segs[s], word); word = NULL; }
            if (strchr("\n;&|()", c)) {
                if (segs[s].n || c == '(' || c == ')') {
                    if (segs[s].n && ++s >= cap) { x->failed = 1; return 1; }
                    memset(&segs[s], 0, sizeof segs[s]);
                    if (c == '(' || c == ')') pr_push(x, &segs[s], c == '(' ? "(" : ")");
                }
            }
        } else { PR_OPEN(); buf[w++] = c; }
#undef PR_OPEN
        if (x->failed) return 1;
    }
    if (quote && escapes) return 0;
    if (word) { buf[w] = '\0'; pr_push(x, &segs[s], word); }
    *nseg = s + 1;
    return 1;
}

static const char *const pr_prefixes[] = {
    "sudo", "command", "builtin", "time", "timeout", "exec", "nice", "nohup", "env", "busybox", "xargs", "doas",
    "setsid", "ionice", "stdbuf", "then", "do", "else", "if", "while", "{", "!", NULL };
static const char *const pr_shells[] = { "bash", "sh", "zsh", "dash", "ksh", NULL };
static const char *const pr_ps_hosts[] = { "powershell", "pwsh", NULL };
static const char *const pr_cd[] = { "cd", "chdir", "pushd", "set-location", "sl", "push-location", NULL };
static const char *const pr_switch_verbs[] = { "rd", "rmdir", "del", "erase", NULL };

static int pr_prefix_takes(const char *prefix, const char *flag) {
    static const char *const rows[][2] = {
        { "sudo", " -u -g -h -p -C " }, { "doas", " -u -C " }, { "env", " -u -C " }, { "nice", " -n " },
        { "ionice", " -c -n " }, { "stdbuf", " -i -o -e " }, { "timeout", " -s -k " },
        { "xargs", " -n -I -L -P -d -s -a -E " } };
    char want[5];
    if (strlen(flag) != 2) return 0;
    snprintf(want, sizeof want, " %s ", flag);
    for (size_t i = 0; i < sizeof rows / sizeof rows[0]; i++)
        if (di_eq(rows[i][0], prefix)) return strstr(rows[i][1], want) != NULL;
    return 0;
}

/* `^//?[letter](:\w+)?$`; `letter` receives it lower-cased. */
static int pr_cmd_switch(const char *t, char *letter) {
    if (*t++ != '/') return 0;
    if (*t == '/') t++;
    if (!pr_alpha(*t)) return 0;
    *letter = (char)(*t | 32);
    if (*++t == ':') { if (!pr_word(*++t)) return 0; while (pr_word(*t)) t++; }
    return *t == '\0';
}

static const char *pr_join(pr_ctx_t *x, const char *const *w, size_t n) {
    size_t len = 0, at = 0;
    for (size_t i = 0; i < n; i++) len += strlen(w[i]) + 1;
    char *d = pr_alloc(x, len);
    for (size_t i = 0; d && i < n; i++) {
        size_t l = strlen(w[i]);
        if (i) d[at++] = ' ';
        memcpy(d + at, w[i], l);
        at += l;
        d[at] = '\0';
    }
    return d;
}

/* The text a shell reads anew: its dollars count again. */
static const char *pr_read_again(pr_ctx_t *x, const char *t) {
    if (!x->no_judge || !t) return t;
    char *d = pr_dup(x, t, strlen(t));
    for (char *p = d; p && *p; p++) if (*p == PR_DOLLAR) *p = '$';
    return d;
}

/* `_verb_and_args`. */
static const char *pr_verb(pr_ctx_t *x, pr_words_t in, pr_words_t *args) {
    for (int depth = 0; depth < 8; depth++) {
        const char *wrapped = "";
        size_t i = 0;
        int again = 0;
        for (; i < in.n && !again; i++) {
            const char *p = in.w[i];
            while (*p && strchr("({`\\!", *p)) p++;
            char *w = pr_dup(x, p, strlen(p));
            if (!w) return "";
            size_t k = 0;
            for (const char *q = w; *q; q++) if (*q != '`') w[k++] = *q;
            w[k] = '\0';
            const char *base = w;
            for (const char *q = w; *q; q++) if (pr_sep(*q)) base = q + 1;
            char *name = pr_dup(x, base, strlen(base));
            if (!name) return "";
            pr_lower(name);
            size_t nl = strlen(name);
            if (nl >= 4 && di_eq(name + nl - 4, ".exe")) name[nl - 4] = '\0';
            if (!*w || dg_in(name, pr_prefixes)) { wrapped = *name ? name : "{"; continue; }
            if (di_is_assignment(w) || (*wrapped && (w[0] == '-' || dg_is_duration(w)))) {
                if (pr_prefix_takes(wrapped, w)) i++;
                continue;
            }
            args->w = in.w + i + 1;
            args->n = in.n - i - 1;
            if (!di_eq(name, "cmd") && !di_eq(name, "eval")) return name;
            if (di_eq(name, "cmd")) {
                char letter = 0;
                size_t lead = 0;
                while (lead < args->n && pr_cmd_switch(args->w[lead], &letter) && letter != 'c' && letter != 'k') lead++;
                if (lead == args->n || !pr_cmd_switch(args->w[lead], &letter) || strchr(args->w[lead], ':')) return name;
                args->w += lead + 1;
                args->n -= lead + 1;
            }
            in = *args;
            if (di_eq(name, "eval") || (in.n == 1 && strchr(in.w[0], ' '))) {
                pr_words_t *segs = NULL;
                const char *text = pr_read_again(x, pr_join(x, in.w, in.n));
                size_t ns = 0;
                if (!text) return "";
                if (!pr_segments(x, text, 1, &segs, &ns)) pr_segments(x, text, 0, &segs, &ns);
                if (x->failed) return "";
                /* trap: the twin takes the text before the first separator, here the first non-empty one. */
                size_t lead = strspn(text, " \t\r");
                if (text[lead] && strchr("\n;&|()", text[lead])) return "";
                in = segs[0];
            }
            again = 1;
        }
        if (!again) break;
    }
    args->w = NULL;
    args->n = 0;
    return "";
}

/* `_CONTENTS_GLOB_RE`. */
static int pr_glob_all(const char *s, size_t n) {
    static const char *const lits[] = { ".*", "*.*", ".[!.]*", ".[^.]*", ".??*", "..?*", "{*,.*}", "{.*,*}", NULL };
    size_t i = 0;
    if (n && s[n - 1] == '\n') n--;
    while (i < n && s[i] == '*') i++;
    if (n && i == n) return 1;
    for (const char *const *l = lits; *l; l++) if (strlen(*l) == n && memcmp(*l, s, n) == 0) return 1;
    return 0;
}

static int pr_narrows(const char *param, const char *value) {
    size_t n = strlen(value);
    while (n && value[n - 1] == ',') n--;
    return (di_eq(param, "-include") || di_eq(param, "-filter")) && !pr_glob_all(value, n);
}

static void pr_split(pr_ctx_t *x, const char *s, pr_words_t *out) {
    for (;;) {
        const char *c = strchr(s, ',');
        pr_push(x, out, pr_dup(x, s, c ? (size_t)(c - s) : strlen(s)));
        if (!c || x->failed) return;
        s = c + 1;
    }
}

/* `_brace_alternatives`; past the bound the word is dropped, never judged half-expanded. */
static void pr_braces(pr_ctx_t *x, const char *word, pr_words_t *out, int depth) {
    const char *open = NULL, *close = NULL;
    for (const char *p = word; *p && !close; p++) {
        if (*p != '{') continue;
        size_t k = strcspn(p + 1, "{}");
        if (p[1 + k] == '}' && memchr(p + 1, ',', k)) { open = p; close = p + 1 + k; }
    }
    if (!close) { pr_push(x, out, word); return; }
    if (depth > 8 || out->n > PR_BRACES) return;
    for (const char *a = open + 1; a <= close && !x->failed;) {
        size_t k = strcspn(a, ",}");
        const char *part[3];
        part[0] = pr_dup(x, word, (size_t)(open - word));
        part[1] = pr_dup(x, a, k);
        part[2] = close + 1;
        size_t l0 = (size_t)(open - word), l2 = strlen(part[2]);
        char *d = pr_alloc(x, l0 + k + l2);
        if (!d || !part[0] || !part[1]) return;
        memcpy(d, part[0], l0);
        memcpy(d + l0, part[1], k);
        memcpy(d + l0 + k, part[2], l2 + 1);
        pr_braces(x, d, out, depth + 1);
        a += k + 1;
    }
}

/* `_recursive_operands`: 1 and `out` when the removal is recursive. */
static int pr_operands(pr_ctx_t *x, const char *verb, pr_words_t args, pr_words_t *out) {
    static const char *const valued[] = { "-exclude", "-include", "-filter", "-erroraction", NULL };
    static const char *const paths[] = { "-path", "-literalpath", "-pspath", "-lp", NULL };
    int recursive = 0, literal = 0, skip = 0, narrowed = 0, is_rm = di_eq(verb, "rm"), ps = !is_rm;
    int switches = dg_in(verb, pr_switch_verbs);
    const char *param = "";
    pr_words_t raw = { NULL, 0 };
    for (size_t i = 0; i < args.n && !x->failed; i++) {
        const char *t = args.w[i], *r = t;
        if (skip) { skip = 0; narrowed |= pr_narrows(param, t); continue; }
        while (*r >= '0' && *r <= '9') r++;
        if (*r == '<' || *r == '>') { char e = t[strlen(t) - 1]; skip = e == '<' || e == '>'; continue; }
        if (!literal && di_eq(t, "--")) { literal = 1; continue; }
        if (!literal && switches && t[0] == '/') {
            /* `^(//?[sqfa](:\w*)?)+$` */
            const char *p = t;
            int s = 0;
            while (*p == '/') {
                p++;
                if (*p == '/') p++;
                char l = (char)(*p | 32);
                if (!*p || !strchr("sqfa", l)) { p = "x"; break; }
                if (l == 's') s = 1;
                if (*++p == ':') for (p++; pr_word(*p); p++) {}
            }
            if (*p == '\0') { recursive |= s; continue; }
        }
        if (literal || t[0] != '-') { pr_push(x, &raw, t); continue; }
        const char *colon = strchr(t, ':'), *value = colon ? colon + 1 : "";
        char *name = pr_dup(x, t, colon ? (size_t)(colon - t) : strlen(t));
        if (!name) return 0;
        pr_lower(name);
        size_t nl = strlen(name);
        if (di_eq_ci(value, "$false")) continue;
        if (di_eq(name, "-wi") || (nl > 2 && pr_starts("-whatif", name))) return 0;
        int cluster = is_rm && t[1] && strspn(t + 1, "rRfivdI") == strlen(t + 1);
        if (!cluster && t[1] != '-') ps = 1;
        if ((t[1] != '-' && nl > 1 && pr_starts("recurse", name + 1)) || di_eq(t, "--recursive") ||
            (cluster && strpbrk(t, "rR"))) recursive = 1;
        if (colon && nl > 1) {
            int is_path = 0;
            for (const char *const *p = paths; *p; p++) is_path |= pr_starts(*p, name);
            if (is_path) { pr_split(x, value, &raw); continue; }
        }
        param = "";
        if (!cluster && nl > 2)
            for (const char *const *p = valued; *p && !*param; p++) if (pr_starts(*p, name)) param = *p;
        if (colon) narrowed |= pr_narrows(param, value);
        skip = *param && !colon;
    }
    for (size_t i = 0; i < raw.n && !x->failed; i++) {
        pr_words_t some = { NULL, 0 };
        if (ps) pr_split(x, raw.w[i], &some);
        else pr_braces(x, raw.w[i], &some, 0);
        for (size_t k = 0; k < some.n; k++) {
            const char *o = some.w[k];
            size_t e = strlen(o), b;
            while (e && pr_sep(o[e - 1])) e--;
            for (b = e; b && !pr_sep(o[b - 1]); b--) {}
            if (!narrowed || !pr_glob_all(o + b, e - b)) pr_push(x, out, o);
        }
    }
    return recursive && !x->failed;
}

/* `_nested_command`. */
static const char *pr_nested(pr_ctx_t *x, const char *verb, pr_words_t args) {
    int shell = dg_in(verb, pr_shells), skip = 0;
    for (size_t i = 0; i < args.n; i++) {
        const char *t = args.w[i];
        size_t l = strlen(t);
        if (skip) { skip = 0; continue; }
        if (shell) {
            size_t k = 1;
            while (l && k < l && pr_alpha(t[k])) k++;
            if (l > 1 && k == l && t[0] == '-' && strchr(t, 'c')) return i + 1 < args.n ? args.w[i + 1] : NULL;
            skip = l > 1 && k == l && (t[0] == '-' || t[0] == '+') && (t[l - 1] | 32) == 'o';
            if (t[0] != '-' && t[0] != '+') return NULL;
        } else if (l > 1 && l <= 8 && dg_ieq("-command", t, l)) {
            return pr_join(x, args.w + i + 1, args.n - i - 1);
        }
    }
    return NULL;
}

/* An environment value as UTF-8, "" when unset or longer than PR_PATH. */
static char *pr_env(pr_ctx_t *x, const char *name) {
#ifdef _WIN32
    wchar_t w[PR_PATH], wn[64];
    char *d = pr_alloc(x, PR_PATH * 3);
    if (!d) return d;
    if (dc_host && (dc_host->getenv || dc_host->getenv_utf8)) {
        /* Code page 0 is the ANSI one `getenv` answers in; a value over PR_PATH fails the conversion. */
        unsigned int page = dc_host->getenv_utf8 ? PR_UTF8 : 0;
        const char *v = dc_host->getenv_utf8 ? dc_host->getenv_utf8(name) : dc_host->getenv(name);
        if (!v || !MultiByteToWideChar(page, 0, v, -1, w, PR_PATH) ||
            !WideCharToMultiByte(PR_UTF8, 0, w, -1, d, PR_PATH * 3, NULL, NULL))
            d[0] = '\0';
        return d;
    }
    if (!MultiByteToWideChar(PR_UTF8, 0, name, -1, wn, 64)) return d;
    unsigned long n = GetEnvironmentVariableW(wn, w, PR_PATH);
    if (!n || n >= PR_PATH || !WideCharToMultiByte(PR_UTF8, 0, w, -1, d, PR_PATH * 3, NULL, NULL)) d[0] = '\0';
    return d;
#else
    const char *v = dc_getenv(name);
    return pr_dup(x, v ? v : "", v ? strlen(v) : 0);
#endif
}

/* `_HOME_PREFIX_RE` replaced by the first home path. */
static const char *pr_expand_home(pr_ctx_t *x, const char *t) {
    static const char *const vars[] = { "$HOME", "$env:USERPROFILE", "$env:HOME", NULL };
    static const char *const closed[] = { "${HOME}", "${env:USERPROFILE}", "${env:HOME}", "%USERPROFILE%", NULL };
    size_t n = 0;
    if (t[0] == '~' && (!t[1] || pr_sep(t[1]))) n = 1;
    for (const char *const *v = vars; *v && !n; v++)
        if (pr_starts_ci(t, *v) && !pr_word(t[strlen(*v)])) n = strlen(*v);
    for (const char *const *v = closed; *v && !n; v++) if (pr_starts_ci(t, *v)) n = strlen(*v);
    if (!n && pr_starts_ci(t, "${HOME")) {
        const char *p = t + 6, *e = strchr(t, '}');
        if (*p == ':') p++;
        if ((*p == '?' || *p == '-') && e) n = (size_t)(e - t) + 1;
    }
    const char *home = x->home[0];
    if (!n || !*home) return t;
    char *d = pr_alloc(x, strlen(home) + strlen(t));
    if (!d) return "";
    strcpy(d, home);
    strcat(d, t + n);
    return d;
}

/* Length of a drive (`C:`) or UNC (`//host/share`) head. */
static size_t pr_head(const char *p) {
    if (pr_alpha(p[0]) && p[1] == ':') return 2;
    if (p[0] != '/' || p[1] != '/' || !p[2] || p[2] == '/') return 0;
    size_t n = 2 + strcspn(p + 2, "/");
    if (p[n] == '/' && p[n + 1] && p[n + 1] != '/') n += 1 + strcspn(p + n + 1, "/");
    return n;
}

/* Drive or UNC head kept, `.`, `..` and doubled slashes collapsed. 0 when it does not fit. */
static int pr_normal(const char *q, char *out) {
    size_t head = pr_head(q), w = head;
    if (strlen(q) >= PR_PATH - 2) return 0;
    memcpy(out, q, head);
    for (const char *s = q + head; *s;) {
        s += strspn(s, "/");
        size_t k = strcspn(s, "/");
        if (k == 2 && s[0] == '.' && s[1] == '.') { while (w > head && out[--w] != '/') {} }
        else if (k && !(k == 1 && s[0] == '.')) { out[w++] = '/'; memcpy(out + w, s, k); w += k; }
        s += k;
    }
    if (w == head && !(head && out[0] == '/')) out[w++] = '/';
    out[w] = '\0';
    return 1;
}

/* `_canonical`. 0 for a relative path with no base, or one that does not fit. */
static int pr_canonical(const char *path, const char *base, char *out) {
    char p[PR_PATH * 2];
    size_t n = strlen(path);
    if (n >= PR_PATH - 8) return 0;
    for (size_t i = 0; i <= n; i++) p[i] = path[i] == '\\' ? '/' : path[i];
    if (pr_starts(p, "//?/") || pr_starts(p, "//./")) memmove(p, p + 4, n - 3);
#ifndef _WIN32
    else if (pr_starts(path, "//")) memmove(p, p + strspn(p, "/") - 1, strlen(p + strspn(p, "/") - 1) + 1);
#endif
    size_t at = 0;
    if (pr_starts(p, "/mnt/")) at = 5;
    else if (pr_starts(p, "/cygdrive/")) at = 10;
    if (at && !(pr_alpha(p[at]) && (!p[at + 1] || p[at + 1] == '/'))) at = 0;
    if (!at && p[0] == '/' && pr_alpha(p[1]) && (!p[2]
#ifdef _WIN32
        || p[2] == '/'
#endif
        )) at = 1;
    char q[PR_PATH * 4];
    if (at) snprintf(q, sizeof q, "%c:/%s", p[at], p + at + 1);
    else if ((pr_alpha(p[0]) && p[1] == ':') || p[0] == '/') snprintf(q, sizeof q, "%s", p);
    else {
        if (!base) return 0;
        size_t bl = strlen(base);
        while (bl && base[bl - 1] == '/') bl--;
        snprintf(q, sizeof q, "%.*s/%s", (int)bl, base, p);
    }
    return pr_normal(q, out);
}

/* `_folds`: upper and lower case name the same folder there. */
static int pr_folds(const char *c) {
#if defined(_WIN32) || defined(__APPLE__)
    (void)c;
    return 1;
#else
    return c[0] != '/' || c[1] == '/';
#endif
}

/* `_path_key`, in place. */
static void pr_key(char *c) {
    int fold = pr_folds(c);
    size_t n = strlen(c);
    while (n > 1 && c[n - 1] == '/') c[--n] = '\0';
    if (fold) pr_lower(c);
}

static int pr_key_of(const char *raw, char *out) {
    if (!raw || !*raw || !pr_canonical(raw, NULL, out)) return 0;
    pr_key(out);
    return 1;
}

/* `key` equals `root` (`strict` 0) or lies above/below it: `inner` starts with `outer` + "/". */
static int pr_inside(const char *inner, const char *outer) {
    size_t n = strlen(outer);
    while (n && outer[n - 1] == '/') n--;
    return strncmp(inner, outer, n) == 0 && inner[n] == '/' && inner[n + 1];
}

static int pr_root_spelling(const char *s) {
    char c[16];
    size_t n = strlen(s), h = pr_head(s);
    /* Python's `$` also matches before one closing newline. */
    if (n && s[n - 1] == '\n') n--;
    if (h > 2) return n <= h;
    /* The drives of a Mac, read the same on every box. */
    if (n == 20 && pr_starts_ci(s, "/system/volumes/data")) return 1;
    if (n >= 8 && pr_starts_ci(s, "/volumes") && (n == 8 || (s[8] == '/' && n > 9 && !memchr(s + 9, '/', n - 9)))) return 1;
    if (n >= sizeof c) return 0;
    memcpy(c, s, n);
    c[n] = '\0';
    if (di_eq(c, "/") || (h && (n == h || (h == 2 && n == 3 && c[2] == '/')))) return 1;
    if (c[0] != '/') return 0;
    if (n == 2) return pr_alpha(c[1]);
    return (n == 6 && pr_starts_ci(c, "/mnt/") && pr_alpha(c[5])) ||
           (n == 11 && pr_starts_ci(c, "/cygdrive/") && pr_alpha(c[10]));
}

/* `_askable`: 0 for a path whose lookup could wait on a network or unknown drive. The drive type is
 * answered locally, also for a mapped letter whose server is gone. */
static int pr_askable(const char *c) {
    if (c[0] == '/' && c[1] == '/') return 0;
#ifdef _WIN32
    /* A rootless path takes the request's drive, not the process's. */
    const char *at = dc_path(c, 1);
    if ((at[0] == '\\' || at[0] == '/') && (at[1] == '\\' || at[1] == '/')) return 0;
    wchar_t root[4] = { (wchar_t)(unsigned char)at[0], L':', L'\\', 0 };
    unsigned int kind = GetDriveTypeW(pr_alpha(at[0]) && at[1] == ':' ? root : NULL);
    return kind == 2 || kind == 3 || kind == 5 || kind == 6;
#else
    return c[0] == '/';
#endif
}

enum { PR_ABSENT, PR_FILE, PR_DIR, PR_LINK };
/* What `path` itself is (never what a link points at). The caller has asked `pr_askable`. */
static int pr_stat(const char *path) {
    path = dc_path(path, 1);
#ifdef _WIN32
    wchar_t w[PR_PATH + 32];
    if (!MultiByteToWideChar(PR_UTF8, 0, path, -1, w, PR_PATH + 32)) return PR_ABSENT;
    unsigned long a = GetFileAttributesW(w);
    if (a == 0xFFFFFFFFul) return PR_ABSENT;
    if (a & 0x400ul) {
        /* Only a symlink counts, as for Python's `islink`: a junction or a cloud placeholder is a folder. */
        unsigned long entry[160] = { 0 };  /* WIN32_FIND_DATAW; [9] is dwReserved0, the reparse tag */
        void *h = FindFirstFileW(w, entry);
        if (h != (void *)(intptr_t)-1) {
            FindClose(h);
            if (entry[9] == 0xA000000Cul) return PR_LINK;
        }
    }
    return (a & 0x10ul) ? PR_DIR : PR_FILE;
#else
    struct stat st;
    if (lstat(path, &st) != 0) return PR_ABSENT;
    return S_ISLNK(st.st_mode) ? PR_LINK : S_ISDIR(st.st_mode) ? PR_DIR : PR_FILE;
#endif
}

/* `os.path.isdir`: also a link that leads to a directory. */
static int pr_is_dir(const char *path) {
    int kind = pr_stat(path);
    if (kind != PR_LINK) return kind == PR_DIR;
    path = dc_path(path, 1);
#ifdef _WIN32
    wchar_t w[PR_PATH + 32];
    if (!MultiByteToWideChar(PR_UTF8, 0, path, -1, w, PR_PATH + 32)) return 0;
    unsigned long a = GetFileAttributesW(w);
    return a != 0xFFFFFFFFul && (a & 0x10ul);
#else
    struct stat st;
    return stat(path, &st) == 0 && S_ISDIR(st.st_mode);
#endif
}

static FILE *pr_open(const char *path) {
    path = dc_path(path, 1);
#ifdef _WIN32
    wchar_t w[PR_PATH + 64];
    if (!MultiByteToWideChar(PR_UTF8, 0, path, -1, w, PR_PATH + 64)) { errno = EINVAL; return NULL; }
    return _wfopen(w, L"rb");
#else
    return dc_open_read(path);
#endif
}

static int pr_child(const char *dir, const char *name) {
    char p[PR_PATH + 32];
    size_t n = strlen(dir);
    while (n && dir[n - 1] == '/') n--;
    int k = snprintf(p, sizeof p, "%.*s/%s", (int)n, dir, name);
    return k > 0 && (size_t)k < sizeof p ? pr_stat(p) : PR_ABSENT;
}

/* `_is_repo_root`: one lookup of `<canonical>/.git`; only when it is there, whether git could read it. */
static int pr_repo_root(const char *canonical) {
    if (!pr_askable(canonical)) return 0;
    int kind = pr_child(canonical, ".git");
    if (kind == PR_DIR) return pr_child(canonical, ".git/HEAD") && pr_child(canonical, ".git/objects");
    if (kind != PR_FILE) return 0;
    char p[PR_PATH + 32], text[PR_POINTER_BYTES + 1], store[PR_PATH];
    size_t n = strlen(canonical);
    while (n && canonical[n - 1] == '/') n--;
    snprintf(p, sizeof p, "%.*s/.git", (int)n, canonical);
    FILE *f = pr_open(p);
    if (!f) return 0;
    text[fread(text, 1, PR_POINTER_BYTES, f)] = '\0';
    fclose(f);
    if (!pr_starts(text, "gitdir: ")) return 0;
    text[strcspn(text, "\n")] = '\0';
    for (n = strlen(text); n && text[n - 1] == '\r'; n--) text[n - 1] = '\0';
    return pr_canonical(text + 8, canonical, store) && pr_askable(store) && pr_child(store, "HEAD");
}

static int pr_scratch_name(const char *s, size_t k) {
    return (k == 7 && dg_ieq(s, "scratch", 7)) || (k == 4 && dg_ieq(s, "temp", 4)) || (k == 3 && dg_ieq(s, "tmp", 3));
}

static int pr_maybe_scratch(const pr_ctx_t *x, const char *canonical, const char *key) {
    for (const char *s = canonical; *s;) {
        size_t k = strcspn(s, "/");
        if (pr_scratch_name(s, k)) return 1;
        s += k + (s[k] == '/');
    }
    for (int i = 0; i < 3; i++)
        if (x->temp_key[i][0] && (di_eq(x->temp_key[i], key) || pr_inside(key, x->temp_key[i]))) return 1;
    return 0;
}

/* `_settings_paths`: the rule of `_settings_home.settings_home`. 0 when there is none. */
static int pr_settings(pr_ctx_t *x, char *out, size_t cap) {
    static const char *const vars[] = { "CLAUDE_HOME", "USERPROFILE", "HOME" };
    const char *base = "", *named = pr_env(x, "COORDINATOR_SETTINGS_HOME");
    for (size_t i = 0; i < 3 && base && !*base; i++) base = pr_env(x, vars[i]);
    if (!base || !named) return 0;
    char c[PR_PATH], legacy[PR_PATH], a[PR_PATH], b[PR_PATH];
    size_t n = strlen(base);
    int has_new = 0, has_old = 0;
    while (n && pr_sep(base[n - 1])) n--;
    if (*base && pr_canonical(base, NULL, c) && pr_askable(c)) {
        has_new = pr_child(c, PC_SETTINGS_DIR) != PR_ABSENT;
        has_old = pr_child(c, PC_LEGACY_SETTINGS_DIR) != PR_ABSENT;
    }
    if (snprintf(legacy, sizeof legacy, "%.*s/" PC_LEGACY_SETTINGS_DIR, (int)n, base) >= (int)sizeof legacy) return 0;
    int k;
    if (*named && !(*base && has_new && pr_key_of(named, a) && pr_key_of(legacy, b) && di_eq(a, b)))
        k = snprintf(out, cap, "%s", named);
    else if (!*base) return 0;
    else if (!has_new && has_old) k = snprintf(out, cap, "%s", legacy);
    else k = snprintf(out, cap, "%.*s/" PC_SETTINGS_DIR, (int)n, base);
    return k > 0 && (size_t)k < cap;
}

static int pr_ws(char c) { return c && strchr(" \t\r\n\f\v", c) != NULL; }

/* The word `[*p, end)` at or after `p`; 0 at the end of the text. */
static size_t pr_next(const char **p) {
    while (pr_ws(**p)) (*p)++;
    size_t n = 0;
    while ((*p)[n] && !pr_ws((*p)[n])) n++;
    return n;
}
static int pr_is(const char *w, size_t n, const char *lit) { return strlen(lit) == n && memcmp(w, lit, n) == 0; }
static int pr_is_any(const char *w, size_t n, const char *const *set) {
    for (; *set; set++) if (pr_is(w, n, *set)) return 1;
    return 0;
}
static int pr_assigns(const char *w, size_t n) {
    size_t k = 0;
    if (!n || !(pr_alpha(w[0]) || w[0] == '_')) return 0;
    while (k < n && pr_word(w[k])) k++;
    return k < n && w[k] == '=';
}

/* `(^|[\s({`])(/\S*\/)?rm([\s)}`]|$)` somewhere in `s`. */
static int pr_names_rm(const char *s) {
    for (const char *p = s; (p = strstr(p, "rm")) != NULL; p++) {
        if (p[2] && !pr_ws(p[2]) && !strchr(")}`", p[2])) continue;
        if (p == s || pr_ws(p[-1]) || strchr("({`", p[-1])) return 1;
        if (p[-1] != '/') continue;
        for (const char *q = p - 1; q > s && !pr_ws(q[-1]);) {
            q--;
            if (*q == '/' && (q == s || pr_ws(q[-1]) || strchr("({`", q[-1]))) return 1;
        }
    }
    return 0;
}

static char *pr_unquoted(pr_ctx_t *x, const char *s) {
    char *d = pr_dup(x, s, strlen(s)), *w = d;
    if (!d) return NULL;
    for (; *s; s++) if (*s != '\'' && *s != '"') *w++ = *s;
    *w = '\0';
    return d;
}

/* `_rm_is_rm_segment`, the engine's own test. */
static int pr_is_rm_segment(pr_ctx_t *x, const char *s) {
    static const char *const shells[] = { "bash", "sh", "zsh", "dash", NULL };
    static const char *const wrappers[] = { "sudo", "command", "time", "exec", "nice", "nohup", "env", "ionice",
                                            "timeout", "stdbuf", "which", "type", NULL };
    static const char *const lead[] = { "sudo", "command", "time", "exec", "nice", "nohup", NULL };
    for (;;) {
        while (pr_ws(*s)) s++;
        if (s[0] == '$' && s[1] == '(') s += 2;
        else if (*s && strchr("({!`\\", *s)) s++;
        else break;
    }
    const char *probe = pr_unquoted(x, s), *p = probe;
    if (!probe) return 0;
    size_t n = pr_next(&p);
    int shell_c = p == probe && pr_is(p, n, "eval");
    if (p == probe && pr_is_any(p, n, shells))
        for (const char *q = p + n; (n = pr_next(&q)) != 0 && !shell_c; q += n) {
            size_t k = 1;
            while (k < n && pr_alpha(q[k])) k++;
            shell_c = q[0] == '-' && k == n && memchr(q, 'c', n) != NULL;
        }
    if (shell_c) {
        for (p = probe; (p = strstr(p, "rm")) != NULL; p++)
            if ((p == probe || !pr_word(p[-1])) && !pr_word(p[2])) return 1;
        return 0;
    }
    p = s;
    n = pr_next(&p);
    if (pr_is_any(p, n, wrappers)) return pr_names_rm(s) || pr_names_rm(probe);
    int env = 0;
    for (p = probe; (n = pr_next(&p)) != 0; p += n) {
        if (pr_is(p, n, "rm") || (n >= 4 && p[0] == '/' && memcmp(p + n - 3, "/rm", 3) == 0)) return 1;
        if (pr_is_any(p, n, lead)) env = 0;
        else if (pr_is(p, n, "env")) env = 1;
        else if (!pr_assigns(p, n) && !(env && n > 1 && memchr(p + 1, '=', n - 1))) return 0;
    }
    return 0;
}

/* `_guard_path`: the key of `word` as the guard joins it to `base` (NULL: unknown). `/d/x` is no drive there. */
static int pr_guard_path(const char *word, const char *base, char *key) {
    char q[PR_PATH * 2];
    size_t n = strlen(word);
    if (!n || n >= PR_PATH) return 0;
#ifdef _WIN32
    int k;
    if (pr_sep(word[0]) && pr_sep(word[1])) return 0;
    if (pr_alpha(word[0]) && word[1] == ':') {
        if (!pr_sep(word[2])) return 0;
        k = snprintf(q, sizeof q, "%s", word);
    } else if (!base) return 0;
    else if (pr_sep(word[0])) k = snprintf(q, sizeof q, "%.2s%s", base, word);
    else k = snprintf(q, sizeof q, "%s/%s", base, word);
    for (char *p = q; *p; p++) if (*p == '\\') *p = '/';
#else
    if (strchr(word, '\\') || (!base && word[0] != '/')) return 0;
    int k = snprintf(q, sizeof q, "%s%s%s", word[0] == '/' ? "" : base, word[0] == '/' ? "" : "/", word);
    size_t s = strspn(q, "/");
    if (s > 1) memmove(q, q + s - 1, strlen(q + s - 1) + 1);
#endif
    if (k <= 0 || (size_t)k >= sizeof q || !pr_normal(q, key)) return 0;
    pr_key(key);
    return 1;
}

static int pr_by_text(const void *a, const void *b) { return strcmp(*(const char *const *)a, *(const char *const *)b); }

/* `&&` or `;` after blanks: the offset behind it, else 0. */
static size_t pr_and_then(const char *p) {
    size_t n = strspn(p, " \t\r\n\f\v");
    return p[n] == ';' ? n + 1 : p[n] == '&' && p[n + 1] == '&' ? n + 2 : 0;
}

/* The directory the guard resolves relative names in: `base`, or what one leading `cd` names. */
static const char *pr_guard_cwd(const char *cmd, const char *base, char *out) {
    for (;;) {
        const char *p = cmd + strspn(cmd, " \t\r\n\f\v");
        if (pr_starts(p, "export") && pr_ws(p[6])) p += 6 + strspn(p + 6, " \t\r\n\f\v");
        size_t n = 0, end;
        while (pr_word(p[n])) n++;
        if (!pr_assigns(p, n + 1)) break;
        p += n + 1;
        if (*p == '"') { n = 1 + strcspn(p + 1, "\"$`"); if (p[n] != '"') break; n++; }
        else if (*p == '\'') { n = 1 + strcspn(p + 1, "'"); if (p[n] != '\'') break; n++; }
        else n = strcspn(p, " \t\r\n\f\v;&|\"'$`");
        if (!(end = pr_and_then(p + n))) break;
        cmd = p + n + end;
    }
    cmd += strspn(cmd, " \t\r\n\f\v");
    if (!pr_starts(cmd, "cd") || !pr_ws(cmd[2])) return base;
    cmd += 2 + strspn(cmd + 2, " \t\r\n\f\v");
    size_t n;
    if (*cmd == '"' || *cmd == '\'') {
        const char *e = strchr(cmd + 1, *cmd);
        if (!e || !pr_and_then(e + 1)) return base;
        n = (size_t)(e + 1 - cmd);
    } else {
        n = strcspn(cmd, " \t\r\n\f\v\"'");
        while (n && !pr_and_then(cmd + n)) n--;
        if (!n) return base;
    }
    while (n && strchr("'\"", *cmd)) { cmd++; n--; }
    while (n && strchr("'\"", cmd[n - 1])) n--;
    if (!n) return base;
    if (memchr(cmd, '$', n)) return NULL;
    if (memchr(cmd, '*', n) || memchr(cmd, '?', n) || memchr(cmd, '`', n)) return base;
    char raw[PR_PATH];
    if (n >= sizeof raw) return NULL;
    memcpy(raw, cmd, n);
    raw[n] = '\0';
    return pr_guard_path(raw, base, out) ? out : NULL;
}

/* One word behind the verb; its key joins `out` when the guard would look at it. */
static void pr_read_word(pr_ctx_t *x, const char *w, size_t n, const char *base, pr_words_t *out) {
    char typed[PR_PATH], word[PR_PATH], key[PR_PATH];
    const char *home = x->guard_home, *user = x->guard_home;
#ifdef _WIN32
    user = x->home[1];
#endif
    size_t at = 0;
    if (w[0] == '-' || n >= sizeof typed) return;
    memcpy(typed, w, n);
    typed[n] = '\0';
    for (size_t i = 0; i < n;) {
        size_t v = !*home ? 0 : pr_starts(typed + i, "${HOME}") ? 7 : pr_starts(typed + i, "$HOME") && !pr_word(typed[i + 5]) ? 5 : 0;
        size_t add = v ? strlen(home) : 1;
        if (at + add >= sizeof word) return;
        memcpy(word + at, v ? home : typed + i, add);
        at += add;
        i += v ? v : 1;
    }
    word[at] = '\0';
    if (strpbrk(word, "$*?[")) return;
    for (const char *e = ")}"; *e; e++) {
        if (at && word[at - 1] == *e) word[--at] = '\0';
        if (n && typed[n - 1] == *e) typed[--n] = '\0';
    }
    if (typed[0] == '~') {
        if ((typed[1] && !pr_sep(typed[1])) || !*user) return;
        if (snprintf(word, sizeof word, "%s%s", user, typed + 1) >= (int)sizeof word) return;
    }
    if (pr_guard_path(word, base, key)) pr_push(x, out, pr_dup(x, key, strlen(key)));
}

static int pr_ps_bare(const char *p) {
    return pr_word(*p) || (unsigned char)*p >= 0x80 || (*p && strchr("./\\:~=%+-", *p));
}

/* `_ps_simple`: one construct the guard's PowerShell parser cannot read, anywhere, and it sees no removal at all. */
static int pr_ps_simple(const char *p) {
    static const char *const keywords[] = { "begin", "break", "catch", "class", "configuration", "continue", "data",
        "define", "do", "dynamicparam", "else", "elseif", "end", "enum", "exit", "filter", "finally", "for", "foreach",
        "from", "function", "hidden", "if", "in", "inlinescript", "parallel", "param", "process", "return", "sequence",
        "static", "switch", "throw", "trap", "try", "until", "using", "var", "while", "workflow", NULL };
    size_t words = 0;
    int joined = 0, assign = 0;
    for (const unsigned char *u = (const unsigned char *)p; *u; u++)
        if ((*u < 0x20 && *u != '\n') || (*u == 0xC2 && u[1] < 0xC0) || (*u == 0xE2 && u[1] == 0x80)) return 0;
    for (;;) {
        while (*p == ' ') p++;
        if (!*p || *p == ';' || *p == '\n') {
            if ((joined && !words) || (assign && words != 3)) return 0;
            if (!*p++) return 1;
            words = 0;
            joined = assign = 0;
            continue;
        }
        if (*p == '&' || *p == '|') {
            int two = p[1] == *p;
            if (!words || assign || (*p == '&' && !two)) return 0;
            p += 1 + two;
            words = 0;
            joined = 1;
            continue;
        }
        const char *w = p;
        if (!words && *p == '$') {
            if (joined || !pr_word(p[1]) || (p[1] >= '0' && p[1] <= '9')) return 0;
            for (p++; pr_word(*p);) p++;
            assign = 1;
        } else if (!words) {
            if ((*p >= '0' && *p <= '9') || (unsigned char)*p >= 0x80 || (!pr_word(*p) && !strchr("./\\~", *p))) return 0;
            while (pr_ps_bare(p)) p++;
            char head[16];
            size_t n = (size_t)(p - w);
            if (n < sizeof head) {
                memcpy(head, w, n);
                head[n] = '\0';
                pr_lower(head);
                if (dg_in(head, keywords)) return 0;
            }
        } else {
            if (*p == '-' && !pr_word(p[1])) return 0;
            for (;;) {
                if (*p == '"' || *p == '\'') {
                    const char *e = p + 1 + strcspn(p + 1, *p == '"' ? "\"`$" : "'");
                    if (*e != *p) return 0;
                    p = e + 1;
                } else if (*p == '$') {
                    if (!pr_word(p[1]) || (p[1] >= '0' && p[1] <= '9')) return 0;
                    for (p++; pr_word(*p);) p++;
                    if (*p == ':') return 0;
                } else if (pr_ps_bare(p)) p++;
                else break;
            }
        }
        if (*p && !strchr(" \n;&|", *p)) return 0;
        if (assign && words == 1 && (p != w + 1 || *w != '=')) return 0;
        words++;
    }
}

/* `_guard_reads`: the sorted keys of every path the engine's repository-root leg reads as a removal target. */
static void pr_guard_reads(pr_ctx_t *x, const char *cmd, pr_words_t *out) {
    static const char *const verbs[] = { "remove-item", "ri", "rd", "del", "erase", "rmdir", NULL };
    char cwd[PR_PATH], moved[PR_PATH];
    const char *base = cwd;
    out->w = NULL;
    out->n = 0;
    if (!x->cwd || strlen(x->cwd) >= sizeof cwd) return;
    strcpy(cwd, x->cwd);
#ifdef _WIN32
    if (!pr_alpha(cwd[0]) || cwd[1] != ':' || !pr_sep(cwd[2])) return;
#else
    if (cwd[0] != '/') return;
#endif
    base = pr_guard_cwd(cmd, cwd, moved);
    char *text = pr_dup(x, cmd, strlen(cmd)), quote = 0;
    int simple = pr_ps_simple(cmd);
    if (!text) return;
    /* `_separated` */
    for (char *p = text; *p; p++) {
        if (*p == '\\' && quote != '\'' && p[1]) { p++; continue; }
        if (quote) { if (*p == quote) quote = 0; }
        else if (*p == '"' || *p == '\'') quote = *p;
        else if (*p == '\n') *p = ';';
    }
    for (char *seg = text, *next; seg && !x->failed; seg = next) {
        size_t n = strcspn(seg, ";&|");
        next = seg[n] ? seg + n + 1 : NULL;
        seg[n] = '\0';
        const char *bare = pr_unquoted(x, seg), *p = bare, *cut = NULL, *resume = NULL;
        if (!bare || !(n = pr_next(&p))) continue;
        int git = 0;
        for (const char *g = bare; (g = strstr(g, "git")) != NULL && !git; g++) git = (g == bare || (!pr_word(g[-1]) && g[-1] != '.')) && pr_ws(g[3]);
        if (git) continue;
        if (pr_is_rm_segment(x, seg)) {
            /* `.*(^|\s)rm(\s|$)` once: the last such word the first line that has one reaches. */
            for (const char *line = bare; line && !cut;) {
                const char *eol = strchr(line, '\n');
                for (const char *r = line; (r = strstr(r, "rm")) != NULL && (!eol || r <= eol + 1); r++)
                    if ((r == bare || (r > line && pr_ws(r[-1]))) && (!r[2] || pr_ws(r[2]))) { cut = line; resume = r + 2; }
                line = eol ? eol + 1 : NULL;
            }
            p = bare;
        } else {
            char verb[16];
            if (!simple || n >= sizeof verb) continue;
            memcpy(verb, p, n);
            verb[n] = '\0';
            pr_lower(verb);
            if (!dg_in(verb, verbs)) continue;
            p += n;
        }
        for (; (n = pr_next(&p)) != 0 || (cut && p < resume);) {
            if (cut && p >= cut && p < resume) { p = resume; cut = NULL; continue; }
            if (!n) break;
            pr_read_word(x, p, n, base, out);
            p += n;
        }
    }
    if (out->n) qsort((void *)out->w, out->n, sizeof *out->w, pr_by_text);
}

static int pr_guard_reads_key(const pr_ctx_t *x, const char *key) {
    for (size_t i = 0; i < x->nreads; i++)
        if (x->reads[i].n && bsearch(&key, x->reads[i].w, x->reads[i].n, sizeof key, pr_by_text)) return 1;
    return 0;
}

/* `_settings_names`: the keys of the settings home under each name it goes by. */
static void pr_settings_names(pr_ctx_t *x) {
    static const char *const vars[] = { "CLAUDE_HOME", "USERPROFILE", "HOME" };
    static const char *const dirs[] = { PC_SETTINGS_DIR, PC_LEGACY_SETTINGS_DIR };
    if (!pr_key_of(pr_env(x, "COORDINATOR_SETTINGS_HOME"), x->settings_name[6])) x->settings_name[6][0] = '\0';
    for (int i = 0; i < 6; i++) {
        char raw[PR_PATH];
        const char *base = pr_env(x, vars[i / 2]);
        size_t n = base ? strlen(base) : 0;
        int given = n > 0;
        while (n && pr_sep(base[n - 1])) n--;
        int k = given ? snprintf(raw, sizeof raw, "%.*s/%s", (int)n, base, dirs[i % 2]) : 0;
        if (k <= 0 || (size_t)k >= sizeof raw || !pr_key_of(raw, x->settings_name[i])) x->settings_name[i][0] = '\0';
    }
}

/* `settings_reason`: why a delete of the settings home or of a folder directly in it is refused, else NULL. */
static const char *pr_settings_reason(const pr_ctx_t *x, const char *canonical, const char *key, int contents) {
    const char *last = strrchr(key, '/');
    size_t up = last ? (size_t)(last - key) : 0;
    int child = 0;
    for (int i = 0; i < 7; i++) {
        const char *name = x->settings_name[i];
        if (!*name) continue;
        if (di_eq(name, key)) return contents ? "empties the coordinator settings home" : "is the coordinator settings home";
        child |= up && strlen(name) == up && memcmp(name, key, up) == 0;
    }
    if (!child) return NULL;
    if (contents) return "empties a folder directly inside the coordinator settings home";
    if (pr_askable(canonical) && pr_stat(canonical) == PR_FILE) return NULL;
    return "is a folder directly inside the coordinator settings home";
}

#define PR_GIT_STORE "is part of a repository's .git"

/* What the judge compares every operand with, asked once. */
static void pr_look_around(pr_ctx_t *x) {
    static const char *const temps[] = { "TMPDIR", "TEMP", "TMP" };
    x->guard_home = pr_env(x, "HOME");
    x->home[0] = x->guard_home;
    x->home[1] = pr_env(x, "USERPROFILE");
    if (x->failed) return;
    if (!*x->home[0]) x->home[0] = x->home[1];
    for (int i = 0; i < 2; i++) if (!pr_key_of(x->home[i], x->home_key[i])) x->home_key[i][0] = '\0';
    for (int i = 0; i < 3; i++) if (!pr_key_of(pr_env(x, temps[i]), x->temp_key[i])) x->temp_key[i][0] = '\0';
    if (!pr_settings(x, x->settings, sizeof x->settings)) x->settings[0] = '\0';
    pr_settings_names(x);
    char *cur = x->held_key;
    if (!x->cwd || !pr_canonical(x->cwd, NULL, cur) || !pr_askable(cur)) { cur[0] = '\0'; return; }
    while (pr_child(cur, ".git") == PR_ABSENT) {
        char *s = strrchr(cur, '/');
        if (!s || !s[1]) { cur[0] = '\0'; return; }
        if (s == cur || s[-1] == ':') s[1] = '\0'; else *s = '\0';
    }
    pr_key(cur);
}

static int pr_at_git(const char *s, int fold) {
    return (fold ? pr_starts_ci(s, "/.git") : pr_starts(s, "/.git")) && (!s[5] || s[5] == '/');
}

/* `_in_git_store`: `canonical` is a repository's `.git` or a directory in it. The engine lets single files in it go
 * (locks, markers, caches), so a target that is no directory is left to the engine. */
static int pr_in_git_store(const char *canonical) {
    int fold = pr_folds(canonical);
    for (const char *s = strchr(canonical, '/'); s; s = strchr(s + 1, '/')) {
        if (!pr_at_git(s, fold)) continue;
        char parent[PR_PATH];
        snprintf(parent, sizeof parent, "%.*s", (int)(s - canonical), canonical);
        if (s == canonical || s[-1] == ':') { size_t n = strlen(parent); parent[n] = '/'; parent[n + 1] = '\0'; }
        if (pr_repo_root(parent)) return !s[5] || pr_is_dir(canonical);
    }
    return 0;
}

/* A RECORD FOLDER WITH A FILE GIT DOES NOT TRACK -- C twin of `_rm_untracked.py :: record_folder` and
 * `Untracked._walk(records=True)`. A verdict needs one such file by name; an index this cannot read (version 4, split,
 * sha256, a linked worktree), a folder it cannot list and a walk out of time give none. */
#define PR_RECORDS "is a record folder with an untracked file"

/* `HOMES - _REBUILDABLE_HOMES`; test_protected_delete_native_verdict.py compares them. */
static const char *const pr_record_homes[] = {
    "apm-rulings", "audits", "backlog-pass", "backlogs", "baselines", "bash-guards", "bug-backlog", "bug-queue",
    "capabilities", "completion-receipts", "cross-repo", "cross-repo-commitments", "cross-repo-declarations",
    "cross-repo-outbound", "debt-backlog", "delivery-verdicts", "distillation-log", "fact-contract-gate", "falsifiers",
    "generator-provenance", "goal-blitz", "goals", "handoffs", "health", "improvement-queue", "initiatives", "lessons",
    "measurements", "memos", "mise-inventory", "owed-legs", "parked", "pending-patches", "plan-blitz", "pm-flags",
    "pm-rulings", "post-run", "problems", "queue-grind", "records", "recovery", "red-baseline-2026-07-20", "red-set", "release", "research",
    "review-claims", "review-findings", "review-sidecars", "review-slices", "reviews", "roadmap", "rulings",
    "run-evidence", "run-watermarks", "sizings", "spawn-deletions", "spend", "stand-downs", "strategic",
    "superseding-reviews", "symbol-knowledge", "tasks", "test-lists", "test-red", "test-tiers", "tests", "warm", "warp",
    "wave-maps", "week-changelog", "workstreams", NULL };
static const char *const pr_disposable_state[] = { "mise-workflows", "scratch", "cache", NULL };
static const char *const pr_cache_dirs[] = { "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", NULL };
/* The engine asks git's ignore rules which folders of `docs` are built. Here every folder counts as built: only what
 * the engine counts there too is evidence. */
static const char *const pr_docs_output[] = { "_build", "_site", "build", "dist", ".docusaurus", ".doctrees", NULL };
static const char *const pr_record_files[] = { ".md", ".yaml", ".yml", ".json", ".jsonl", NULL };
static const char *const pr_cache_files[] = { ".pyc", ".pyo", ".ds_store", "thumbs.db", NULL };

static long long pr_ms(void) {
#ifdef _WIN32
    return (long long)GetTickCount64();
#else
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (long long)t.tv_sec * 1000 + t.tv_nsec / 1000000;
#endif
}

/* Every entry of the folder `path`, until `each` answers 1. A symlink is PR_LINK, a junction PR_ABSENT. 0 when the
 * folder could not be listed to its end. */
static int pr_entries(const char *path, int (*each)(void *, const char *, const char *, int), void *at) {
    if (strlen(path) >= PR_PATH) return 0;
#ifdef _WIN32
    wchar_t wide[PR_PATH + 34];
    unsigned long entry[160];  /* WIN32_FIND_DATAW: [0] attributes, [9] the reparse tag, [11] the name */
    int k = MultiByteToWideChar(PR_UTF8, 0, dc_path(path, 1), -1, wide, PR_PATH + 32), whole = 1;
    if (k <= 0) return 0;
    memcpy(wide + k - 1, L"\\*", 3 * sizeof *wide);
    void *h = FindFirstFileW(wide, entry);
    if (h == (void *)(intptr_t)-1) return 0;
    for (;;) {
        char name[1024];
        int kind = (entry[0] & 0x10ul) ? PR_DIR : PR_FILE;
        if (entry[0] & 0x400ul) kind = entry[9] == 0xA000000Cul ? PR_LINK : entry[9] == 0xA0000003ul ? PR_ABSENT : kind;
        if (!WideCharToMultiByte(PR_UTF8, 0, (const wchar_t *)(const void *)(entry + 11), -1, name, sizeof name, NULL, NULL)) {
            whole = 0;
            break;
        }
        if (!di_eq(name, ".") && !di_eq(name, "..") && each(at, path, name, kind)) break;
        if (!FindNextFileW(h, entry)) { whole = GetLastError() == 18; break; }  /* ERROR_NO_MORE_FILES */
    }
    FindClose(h);
    return whole;
#else
    DIR *d = opendir(path);
    if (!d) return 0;
    for (;;) {
        errno = 0;
        struct dirent *e = readdir(d);
        if (!e) break;
        if (di_eq(e->d_name, ".") || di_eq(e->d_name, "..")) continue;
        int kind = PR_ABSENT;
#ifdef DT_DIR
        kind = e->d_type == DT_DIR ? PR_DIR : e->d_type == DT_LNK ? PR_LINK : e->d_type == DT_UNKNOWN ? PR_ABSENT : PR_FILE;
#endif
        if (kind == PR_ABSENT && (kind = pr_child(path, e->d_name)) == PR_ABSENT) { errno = EIO; break; }
        if (each(at, path, e->d_name, kind)) { errno = 0; break; }
    }
    int whole = errno == 0;
    closedir(d);
    return whole;
#endif
}

/* `e.name in HOMES and e.is_dir()`: the name as the disk spells it. */
static int pr_kept_home(void *at, const char *path, const char *name, int kind) {
    char p[2 * PR_PATH];
    if (!dg_in(name, pr_record_homes) && !di_eq(name, pr_disposable_state[0])) return 0;
    if (kind != PR_DIR && (snprintf(p, sizeof p, "%s/%s", path, name) >= PR_PATH || !pr_is_dir(p))) return 0;
    return *(int *)at = 1;
}

/* `record_folder`: 1 when `canonical` is one; `root` gets the repository, `rel` points at the rest of `canonical`. */
static int pr_record_folder(const char *canonical, char *root, const char **rel) {
    const char *cut = strrchr(canonical, '/'), *name = cut ? cut + 1 : "";
    int whole = di_eq_ci(name, "state") || di_eq_ci(name, "docs"), home = 0;
    if (!whole) {
        for (const char *const *h = pr_record_homes; *h && !home; h++) home = di_eq_ci(name, *h);
        if (!home || cut - canonical < 6 || !dg_ieq(cut - 6, "/state", 6)) return 0;
        cut -= 6;
    }
    if (!pr_askable(canonical) || snprintf(root, PR_PATH, "%.*s", (int)(cut - canonical), canonical) >= PR_PATH - 1) return 0;
    if (cut == canonical || cut[-1] == ':') strcat(root, "/");
    *rel = cut + 1;
    if (pr_child(root, ".git") == PR_ABSENT) return 0;
    if (!whole) return 1;
    char p[PR_PATH + 8];
    size_t n = strlen(root);
    int kept = 0;
    while (n && root[n - 1] == '/') n--;
    snprintf(p, sizeof p, "%.*s/state", (int)n, root);
    return pr_entries(p, pr_kept_home, &kept) && kept;
}

typedef struct { char *raw; uint32_t *at, n; } pr_index_t;

static uint32_t pr_be32(const char *p) {
    const unsigned char *u = (const unsigned char *)p;
    return (uint32_t)u[0] << 24 | (uint32_t)u[1] << 16 | (uint32_t)u[2] << 8 | u[3];
}

/* Where each path stands in `<root>/.git/index`, in git's order. 0 for an index that is not there or not whole: it proves
 * nothing about a file. As strict as `git_state.py :: _parse_index_bytes`, and the order is checked for `pr_tracked`. */
static int pr_index_read(const char *root, pr_index_t *ix, long long deadline) {
    char p[PR_PATH + 32];
    size_t n = strlen(root), len = 0, o = 12;
    memset(ix, 0, sizeof *ix);
    if (pr_child(root, ".git") != PR_DIR) return 0;
    while (n && root[n - 1] == '/') n--;
    snprintf(p, sizeof p, "%.*s/.git/index", (int)n, root);
    FILE *f = pr_open(p);
    if (!f) return 0;
    long size = fseek(f, 0, SEEK_END) == 0 ? ftell(f) : -1;
    if (size >= 32 && size <= PR_INDEX_BYTES && fseek(f, 0, SEEK_SET) == 0 && (ix->raw = (char *)malloc((size_t)size)) != NULL) {
        size_t got = 1;
        while (got && len < (size_t)size && pr_ms() < deadline) {
            size_t want = (size_t)size - len;
            len += got = fread(ix->raw + len, 1, want < (1u << 20) ? want : (1u << 20), f);
        }
    }
    fclose(f);
    if (len < 32 || len != (size_t)size || memcmp(ix->raw, "DIRC", 4) != 0) return 0;
    uint32_t version = pr_be32(ix->raw + 4), count = pr_be32(ix->raw + 8);
    size_t body = len - 20;  /* the checksum ends the file */
    if ((version != 2 && version != 3) || count > body / 64) return 0;
    ix->at = (uint32_t *)malloc(((size_t)count + 1) * sizeof *ix->at);
    if (!ix->at) return 0;
    uint32_t stage = 0;
    for (uint32_t i = 0; i < count; i++) {
        if (body - o < 64 || ((i & 4095) == 0 && pr_ms() >= deadline)) return 0;
        uint32_t flags = pr_be32(ix->raw + o + 58) & 0xFFFF;
        size_t head = flags & 0x4000 ? 64 : 62;
        if (head == 64 && version < 3) return 0;
        const char *name = ix->raw + o + head, *end = (const char *)memchr(name, '\0', body - o - head);
        size_t named = end ? (size_t)(end - name) : 0, whole = (head + named + 8) & ~(size_t)7;
        if (!named || (flags & 0xFFF) != (named < 0xFFF ? named : 0xFFF) || whole > body - o) return 0;
        int order = i ? strcmp(ix->raw + ix->at[i - 1], name) : -1;
        uint32_t before = stage;
        stage = flags & 0x3000;
        if (order > 0 || (order == 0 && (!before || stage <= before))) return 0;  /* only a conflict names a path twice */
        ix->at[i] = (uint32_t)(name - ix->raw);
        o += whole;
    }
    /* Extensions fill the rest exactly. A small letter marks one git needs to read the entries: a split or sparse index. */
    while (o < body) {
        if (body - o < 8 || pr_ms() >= deadline) return 0;
        for (int k = 0; k < 4; k++) if (ix->raw[o + k] < 'A' || ix->raw[o + k] > 'Z') return 0;
        size_t size_of = pr_be32(ix->raw + o + 4);
        if (size_of > body - o - 8) return 0;
        o += 8 + size_of;
    }
    ix->n = count;
    return 1;
}

static int pr_tracked(const pr_index_t *ix, const char *rel) {
    uint32_t lo = 0, hi = ix->n;
    while (lo < hi) {
        uint32_t mid = lo + (hi - lo) / 2;
        int c = strcmp(ix->raw + ix->at[mid], rel);
        if (c == 0) return 1;
        if (c < 0) lo = mid + 1; else hi = mid;
    }
    return 0;
}

/* `_tracked_as_spelled_otherwise`, for a plain ASCII path. */
static int pr_tracked_ci(const pr_index_t *ix, const char *rel) {
    size_t n = strlen(rel) + 1;
    for (uint32_t i = 0; i < ix->n; i++) if (dg_ieq(ix->raw + ix->at[i], rel, n)) return 1;
    return 0;
}

typedef struct pr_dir { struct pr_dir *next; char rel[1]; } pr_dir_t;
typedef struct {
    pr_index_t ix;
    const char *root;
    pr_dir_t *todo;
    const char *here;
    int top, stop, docs;
    unsigned seen;
    long long deadline;
    char *found;
} pr_walk_t;

static void pr_todo(pr_walk_t *w, const char *rel) {
    size_t n = strlen(rel);
    pr_dir_t *d = (pr_dir_t *)malloc(sizeof *d + n);
    if (!d) { w->stop = 1; return; }
    memcpy(d->rel, rel, n + 1);
    d->next = w->todo;
    w->todo = d;
}

/* In any case: `name` ends in one of `list`, or, with `all`, is one. */
static int pr_ends_in(const char *name, const char *const *list, int all) {
    size_t n = strlen(name);
    for (; *list; list++) {
        size_t k = strlen(*list);
        if (n >= k && (!all || n == k) && di_eq_ci(name + n - k, *list)) return 1;
    }
    return 0;
}

/* One entry of `w->here`. PR_ABSENT stands for a junction, which nothing follows; a symlink is a file. */
static void pr_visit(pr_walk_t *w, const char *name, int kind) {
    char rel[PR_PATH];
    if ((++w->seen & 255) == 0 && pr_ms() >= w->deadline) { w->stop = 1; return; }
    if (snprintf(rel, sizeof rel, "%s/%s", w->here, name) >= (int)sizeof rel) { w->stop = 1; return; }
    if (kind == PR_ABSENT) return;
    if (!w->top && di_eq(name, ".git")) {
        snprintf(w->found, PR_PATH, "%s/", w->here);
        w->stop = 1;
        return;
    }
    if (kind == PR_DIR) {
        if (dg_in(name, pr_cache_dirs) || (di_eq_ci(w->here, "state") && dg_in(name, pr_disposable_state))) return;
        if (w->docs && pr_ends_in(name, pr_docs_output, 1)) return;
        if (!pr_tracked(&w->ix, rel)) pr_todo(w, rel);  /* a submodule is an index entry */
        return;
    }
    if (pr_tracked(&w->ix, rel)) return;
    if (pr_ends_in(name, pr_cache_files, 0) || (w->docs && !w->top && !pr_ends_in(name, pr_record_files, 0))) return;
#if defined(_WIN32) || defined(__APPLE__)
    for (const char *p = rel; *p; p++) if ((unsigned char)*p > 127) return;
    int other = pr_tracked_ci(&w->ix, rel);
    if (pr_ms() >= w->deadline) w->stop = 1;
    if (other) return;
#else
    (void)pr_tracked_ci;
#endif
    memcpy(w->found, rel, strlen(rel) + 1);
    w->stop = 1;
}

static int pr_walk_entry(void *at, const char *path, const char *name, int kind) {
    pr_walk_t *w = (pr_walk_t *)at;
    (void)path;
    pr_visit(w, name, kind);
    return w->stop;
}

static void pr_list(pr_walk_t *w) {
    char p[2 * PR_PATH];
    size_t n = strlen(w->root);
    while (n && w->root[n - 1] == '/') n--;
    snprintf(p, sizeof p, "%.*s/%s", (int)n, w->root, w->here);
    if (!pr_entries(p, pr_walk_entry, w)) w->stop = 1;
}

/* `Untracked.first(records=True)`: 1 with a file of `<root>/<rel>` git does not track in `x->untracked`. */
static int pr_untracked(pr_ctx_t *x, const char *root, const char *rel) {
    pr_walk_t w;
    long long started = pr_ms();
    memset(&w, 0, sizeof w);
    w.root = root;
    w.found = x->untracked;
    w.top = 1;
    w.docs = di_eq_ci(rel, "docs");
    w.deadline = started + x->walk_left;
    x->untracked[0] = '\0';
    if (x->walk_left > 0 && pr_index_read(root, &w.ix, w.deadline)) pr_todo(&w, rel);
    while (w.todo) {
        pr_dir_t *d = w.todo;
        w.todo = d->next;
        w.here = d->rel;
        if (!w.stop && pr_ms() < w.deadline) pr_list(&w);
        w.top = 0;
        free(d);
    }
    free(w.ix.raw);
    free(w.ix.at);
    x->walk_left -= pr_ms() - started;
    return x->untracked[0] != '\0';
}

/* STORAGE ROOTS -- C twin of `StorageRoots`, `_mounts`, `_drive` and `_mount_aliases`; the rules are
 * pinned by warm/tests/storage_root_forms.py, which runs through both. */
enum { PR_K_KEPT = 1, PR_K_SCRATCH, PR_K_DURABLE, PR_K_LIST, PR_K_STORE, PR_K_REBUILDABLE, PR_K_REPO, PR_K_REMOTE, PR_K_TOOLS,
       PR_K_KIND = 15, PR_V_BARE = 16, PR_V_LIST = 32 };
#define PR_STORAGE "a registered storage root"
typedef struct { const char *s; size_t n; } pr_span_t;

static int pr_ends(pr_span_t t, const char *tail) {
    size_t n = strlen(tail);
    return t.n > n && memcmp(t.s + t.n - n, tail, n) == 0;
}

static int pr_root_key(pr_span_t k, pr_span_t *store) {
    if (k.n > 6 && memcmp(k.s, "repos.", 6) == 0) return PR_K_REPO;
    if (k.n > 13 && memcmp(k.s, "remote_roots.", 13) == 0) {
        store->s = k.s + 13;
        store->n = k.n - 13;
        return PR_K_REMOTE;
    }
    if (k.n > 7 && memcmp(k.s, "stores.", 7) == 0) {
        store->s = k.s + 7;
        store->n = k.n - 7;
        int kind = pr_ends(*store, ".path") ? PR_K_STORE : pr_ends(*store, ".rebuildable") ? PR_K_REBUILDABLE : 0;
        store->n -= kind == PR_K_STORE ? 5 : kind ? 12 : 0;
        return kind;
    }
    int paths = k.n > 6 && memcmp(k.s, "paths.", 6) == 0;
    if (paths) { k.s += 6; k.n -= 6; }
    return pr_is(k.s, k.n, "scratch_root") ? PR_K_SCRATCH : pr_is(k.s, k.n, "build_root") ? PR_K_KEPT
         : pr_is(k.s, k.n, "durable_root") ? PR_K_DURABLE : pr_is(k.s, k.n, "tools_root") ? PR_K_TOOLS
         : paths && pr_is(k.s, k.n, "protected_roots") ? PR_K_LIST : 0;
}

/* Appends a dotted TOML key to `out`, its quotes taken off, and returns what follows `stop`; NULL when it is no key. */
static const char *pr_toml_key(const char *s, const char *e, char stop, char *out, size_t cap) {
    size_t n = strlen(out);
    for (;;) {
        while (s < e && (*s == ' ' || *s == '\t')) s++;
        const char *from = s, *to;
        if (s < e && (*s == '"' || *s == '\'')) {
            from = s + 1;
            to = (const char *)memchr(from, *s, (size_t)(e - from));
            if (!to) return NULL;
            s = to + 1;
        } else {
            while (s < e && (pr_word(*s) || *s == '-')) s++;
            to = s;
        }
        if (to == from || n + (size_t)(to - from) + 2 > cap) return NULL;
        memcpy(out + n, from, (size_t)(to - from));
        n += (size_t)(to - from);
        while (s < e && (*s == ' ' || *s == '\t')) s++;
        int more = s < e && *s == '.';
        if (more) out[n++] = '.';
        out[n] = '\0';
        if (!more) return s < e && *s == stop ? s + 1 : NULL;
        s++;
    }
}

/* How many lists are open after the line `[s, e)`, with `depth` open before it: brackets in strings and comments do not
 * count. A line in an open list is no heading and has no key. */
static int pr_list_depth(const char *s, const char *e, int depth) {
    for (; s < e && *s != '#'; s++) {
        if (*s == '"' || *s == '\'') {
            const char *p = s + 1;
            while (p < e && *p != *s) p += *s == '"' && *p == '\\' && p + 1 < e ? 2 : 1;
            if (p < e) s = p;
        } else if (*s == '[') depth++;
        else if (*s == ']' && depth) depth--;
    }
    return depth;
}

/* `_ROOT_LINE_RE` on the line `[s, e)`: the PR_K_ kind with how its value is written, 0 for any other line.
 * `head`, the table the lines stand in, ends in a dot; "?." for one that names no root, such as an array of tables.
 * `store` points into `key`. */
static int pr_root_line(const char *s, const char *e, char *head, char *key, size_t cap, pr_span_t *store, pr_span_t *value) {
    while (s < e && (*s == ' ' || *s == '\t')) s++;
    if (s < e && *s == '[') {
        head[0] = '\0';
        if (pr_toml_key(s + 1, e, ']', head, cap - 1)) strcat(head, ".");
        else memcpy(head, "?.", 3);
        return 0;
    }
    snprintf(key, cap, "%s", head);
    s = pr_toml_key(s, e, '=', key, cap);
    if (!s) return 0;
    int kind = pr_root_key((pr_span_t){ key, strlen(key) }, store);
    if (!kind) return 0;
    while (s < e && (*s == ' ' || *s == '\t')) s++;
    if (s >= e) return 0;
    value->s = s + 1;
    value->n = 0;
    if (*s == '[') return kind | PR_V_LIST;
    if (*s == '"' || *s == '\'') {
        const char *end = (const char *)memchr(s + 1, *s, (size_t)(e - s - 1));
        if (!end) return 0;
        value->n = (size_t)(end - s - 1);
        return kind;
    }
    size_t n = pr_starts(s, "true") ? 4 : pr_starts(s, "false") ? 5 : 0;
    if (!n || (size_t)(e - s) < n || (s + n < e && pr_word(s[n]))) return 0;
    value->s = s;
    value->n = n;
    return kind | PR_V_BARE;
}

/* `_named`: adds the key of the path `v`; with `any` also of one that names nothing for the other roots. */
static void pr_add_root(pr_ctx_t *x, pr_words_t *to, pr_span_t v, int any) {
    char raw[PR_PATH], key[PR_PATH];
    if (!v.n || v.n >= sizeof raw) return;
    memcpy(raw, v.s, v.n);
    raw[v.n] = '\0';
    int absolute = pr_sep(raw[0]) || (pr_alpha(raw[0]) && raw[1] == ':' && pr_sep(raw[2]));
    if (!any && (!absolute || strchr(raw, '$'))) return;
    if (pr_key_of(raw, key)) pr_push(x, to, pr_dup(x, key, strlen(key)));
}

/* An entry of `paths.protected_roots`: the folder; its first-level folders too only when it is written with a
 * trailing slash and star. Any other pattern names nothing. */
static void pr_add_protected(pr_ctx_t *x, pr_span_t v) {
    int deep = v.n > 2 && v.s[v.n - 1] == '*' && pr_sep(v.s[v.n - 2]);
    if (deep) v.n -= 2;
    if (memchr(v.s, '*', v.n) || memchr(v.s, '?', v.n)) return;
    pr_add_root(x, &x->named.listed, v, 0);
    if (deep) pr_add_root(x, &x->named.listed_deep, v, 0);
}

/* Length of the home folder that the lower-cased `k` starts with: `_HOME_RE`. */
static size_t pr_home_len(const char *k) {
    size_t at = pr_starts(k, "/system/volumes/data/") ? 20 : 0, n;
    if (pr_starts(k + at, "/home/")) n = at + 6;
    else if (pr_starts(k + at, "/users/")) n = at + 7;
    else if (pr_alpha(k[0]) && pr_starts(k + 1, ":/users/")) n = 9;
    else return pr_starts(k, "/root") && (!k[5] || k[5] == '/') ? 5 : 0;
    size_t name = strcspn(k + n, "/");
    return name ? n + name : 0;
}

/* `_drive`: Git Bash on a Windows box writes `E:/x` as `/e/x`. */
static void pr_far_drive(char *canonical) {
    if (canonical[0] != '/' || !pr_alpha(canonical[1]) || (canonical[2] && canonical[2] != '/')) return;
    if (!canonical[2]) memcpy(canonical + 2, "/", 2);
    canonical[0] = canonical[1];
    canonical[1] = ':';
}

/* `_place`: the comparison key on another box; any home folder is `~`, upper and lower case are one. */
static void pr_place(const pr_ctx_t *x, const char *canonical, char *out) {
    char key[PR_PATH];
    size_t n = strlen(canonical), home = 0;
    if (n >= sizeof key) n = sizeof key - 1;
    memcpy(key, canonical, n);
    while (n && key[n - 1] == '/') n--;
    if (!n) key[n++] = '/';
    key[n] = '\0';
    pr_lower(key);
    for (int i = 0; i < 2 && !home; i++) {
        size_t h = strlen(x->home_key[i]);
        while (h && x->home_key[i][h - 1] == '/') h--;
        if (h && h <= n && (!key[h] || key[h] == '/') && dg_ieq(key, x->home_key[i], h)) home = h;
    }
    if (!home) home = pr_home_len(key);
    if (home) { out[0] = '~'; memcpy(out + 1, key + home, n - home + 1); }
    else memcpy(out, key, n + 1);
}

/* `_Lists._add`: an entry of `remote_roots.<host>`. */
static void pr_add_remote(pr_ctx_t *x, pr_span_t host, pr_span_t v) {
    char canonical[PR_PATH], place[PR_PATH];
    int deep = v.n > 1 && v.s[v.n - 1] == '*' && pr_sep(v.s[v.n - 2]);
    if (deep) v.n -= 2;
    char *raw = v.n ? pr_dup(x, v.s, v.n) : NULL;
    if (!raw) return;
    const char *folder = pr_expand_home(x, raw);
    if (!*folder || strpbrk(folder, "*?$") || !pr_canonical(folder, NULL, canonical)) return;
    pr_far_drive(canonical);
    pr_place(x, canonical, place);
    char *entry = pr_alloc(x, host.n + strlen(place) + 2);
    if (!entry) return;
    entry[0] = deep ? 'D' : 'S';
    memcpy(entry + 1, host.s, host.n);
    entry[host.n + 1] = '\0';
    pr_lower(entry + 1);
    strcat(entry, "\n");
    strcat(entry, place);
    pr_push(x, &x->remote_roots, entry);
}

/* `_list_values`: the strings of the list that starts at `p`; of one that does not end, those before the break. With
 * `host.s` the list is that host's, else `paths.protected_roots`. */
static void pr_add_list(pr_ctx_t *x, pr_span_t host, const char *p, const char *end) {
    while (p < end) {
        if (pr_ws(*p) || *p == ',') p++;
        else if (*p == '#') while (p < end && *p != '\n') p++;
        else if (*p == '"' || *p == '\'') {
            pr_span_t v = { p + 1, 0 };
            while (v.s + v.n < end && v.s[v.n] != *p && v.s[v.n] != '\n') v.n++;
            if (v.s + v.n >= end || v.s[v.n] != *p) return;
            if (host.s) pr_add_remote(x, host, v);
            else pr_add_protected(x, v);
            p = v.s + v.n + 1;
        } else return;
    }
}

static int pr_listed(const pr_words_t *list, const char *key) {
    for (size_t i = 0; i < list->n; i++) if (di_eq(list->w[i], key)) return 1;
    return 0;
}

static void pr_add_all(pr_ctx_t *x, pr_words_t *to, const pr_words_t *from) {
    for (size_t i = 0; i < from->n; i++) pr_push(x, to, from->w[i]);
}

/* The folder of the machine registry in `dir`: 1, 0 when there is none, -1 when it may not be asked. */
static int pr_registry_dir(pr_ctx_t *x, char *dir, size_t cap) {
    char c[PR_PATH];
    const char *named = pr_env(x, "MACHINE_LOCAL_REGISTRY_DIR");
    if (!named) return -1;
    if (*named) {
        if (snprintf(dir, cap, "%s", named) >= (int)cap) return -1;
    } else {
        size_t n = strlen(x->settings);
        if (!n) return 0;
        while (n && pr_sep(x->settings[n - 1])) n--;
        if (snprintf(dir, cap, "%.*s/machine-local", (int)n, x->settings) >= (int)cap) return -1;
    }
    return pr_canonical(dir, NULL, c) && pr_askable(c) ? 1 : -1;
}

#ifdef __linux__
/* The next word of a mountinfo row, `\\040` and the like read back. */
static char *pr_mount_word(char **at) {
    char *word = *at, *w = word, *p = word;
    while (*p && *p != ' ') {
        if (p[0] == '\\' && p[1] >= '0' && p[1] <= '3' && p[2] >= '0' && p[2] <= '7' && p[3] >= '0' && p[3] <= '7') {
            *w++ = (char)((p[1] - '0') * 64 + (p[2] - '0') * 8 + (p[3] - '0'));
            p += 4;
        } else *w++ = *p++;
    }
    *at = p + (*p == ' ');
    *w = '\0';
    return word;
}

/* `_mounts`. */
static void pr_read_mounts(pr_ctx_t *x) {
    FILE *h = dc_open_read("/proc/self/mountinfo");
    size_t cap = PR_REGISTRY_BYTES, got = 0, rows = 0;
    char *text = h ? pr_alloc(x, cap) : NULL;
    /* trap: each folder link met on a Windows share is a mount of its own; 5000 of them, 2.8 MB, were seen on one box. */
    while (text && (got += fread(text + got, 1, cap - got, h)) == cap) {
        char *more = cap < PR_MOUNTS_BYTES ? pr_alloc(x, cap * 2) : NULL;
        if (more) memcpy(more, text, got);
        text = more;
        cap *= 2;
    }
    if (h) fclose(h);
    if (!text) return;
    text[got] = '\0';
    for (const char *p = text; *p; p++) rows += *p == '\n';
    x->mounts = (pr_mount_t *)(void *)pr_alloc(x, (rows + 1) * sizeof *x->mounts);
    for (char *s = text, *next; x->mounts && *s && x->nmounts <= rows; s = next) {
        next = s + strcspn(s, "\n");
        if (*next) *next++ = '\0';
        char *dash = strstr(s, " - ");
        if (!dash) continue;
        *dash = '\0';
        dash += 3;
        pr_mount_t m;
        pr_mount_word(&s);
        pr_mount_word(&s);
        m.device = pr_mount_word(&s);
        m.root = pr_mount_word(&s);
        m.point = pr_mount_word(&s);
        m.kind = pr_mount_word(&dash);
        if (*m.point) x->mounts[x->nmounts++] = m;
    }
}

/* `_mount_of`. trap: of two mounts on one mountpoint the later row is the visible one. */
static const pr_mount_t *pr_mount_of(const pr_ctx_t *x, const char *path) {
    const pr_mount_t *best = NULL;
    for (size_t i = 0; i < x->nmounts; i++) {
        const pr_mount_t *m = &x->mounts[i];
        if ((di_eq(path, m->point) || pr_inside(path, m->point)) && (!best || strlen(m->point) >= strlen(best->point))) best = m;
    }
    return best;
}
#endif

/* `_drive`: what tells the drive of `path` from others, without a lookup on it. 0 for a network or unknown one. */
static int pr_drive(const pr_ctx_t *x, const char *path, char *out, size_t cap) {
    if (!pr_askable(path)) return 0;
#ifdef __linux__
    static const char *const remote[] = { "nfs", "cifs", "smb", "fuse.", "9p", "autofs", "ceph", NULL };
    const pr_mount_t *m = pr_mount_of(x, path);
    for (const char *const *r = remote; m && *r; r++) if (pr_starts(m->kind, *r)) return 0;
    return m && snprintf(out, cap, "%s", m->device) < (int)cap;
#else
    (void)x;
    size_t n = 1;
#ifdef _WIN32
    n = 2;
#else
    if (pr_starts_ci(path, "/volumes/")) n = 9 + strcspn(path + 9, "/");
#endif
    if (snprintf(out, cap, "%.*s", (int)n, path) >= (int)cap) return 0;
    pr_lower(out);
    return 1;
#endif
}

/* `os.path.realpath` of what is there, as a canonical path; 0 when it leads nowhere. */
static int pr_real_path(const char *path, char *out) {
    if (!pr_askable(path)) return 0;
#ifdef _WIN32
    wchar_t w[PR_PATH + 32], real[PR_PATH];
    char text[PR_PATH * 3];
    if (!MultiByteToWideChar(PR_UTF8, 0, dc_path(path, 1), -1, w, PR_PATH + 32)) return 0;
    void *h = CreateFileW(w, 0, 7, NULL, 3, 0x02000000ul, NULL); /* any sharing, existing, folders too; links followed */
    if (h == (void *)(intptr_t)-1) return 0;
    unsigned long n = GetFinalPathNameByHandleW(h, real, PR_PATH, 0);
    CloseHandle(h);
    if (!n || n >= PR_PATH || !WideCharToMultiByte(PR_UTF8, 0, real, -1, text, sizeof text, NULL, NULL)) return 0;
    if (pr_starts_ci(text, "\\\\?\\UNC\\")) return 0;
    return pr_canonical(text, NULL, out);
#else
    char *real = realpath(path, NULL);
    int ok = real && pr_canonical(real, NULL, out);
    free(real);
    return ok;
#endif
}

/* `_real_key`: the key of what `key` leads to, or 0 when that is `key`. A folder many roots lie in is looked up once. */
static int pr_real_key(pr_ctx_t *x, const char *key, char *out) {
#ifndef _WIN32
    int link = 0;
    for (size_t at = 0, n = strlen(key); at < n && !link;) {
        at += 1 + strcspn(key + at + 1, "/");
        char *part = pr_dup(x, key, at);
        if (!part) return 0;
        if (pr_listed(&x->no_link, part)) continue;
        link = pr_stat(part) == PR_LINK;
        if (!link) pr_push(x, &x->no_link, part);
    }
    if (!link) return 0;
#else
    (void)x;
#endif
    if (!pr_real_path(key, out)) return 0;
    pr_key(out);
    return !di_eq(out, key);
}

static void pr_add_real(pr_ctx_t *x, pr_words_t *to, const pr_words_t *from, const char *drive) {
    char at[128], real[PR_PATH];
    pr_add_all(x, to, from);
    for (size_t i = 0; i < from->n; i++)
        if (pr_drive(x, from->w[i], at, sizeof at) && di_eq(at, drive) && pr_real_key(x, from->w[i], real))
            pr_push(x, to, pr_dup(x, real, strlen(real)));
}

/* `_with_real_paths`; NULL for more drives in one command than there is room for. */
static const pr_roots_t *pr_real_roots(pr_ctx_t *x, const char *drive) {
    for (size_t i = 0; i < x->nreal; i++) if (di_eq(x->real[i].drive, drive)) return &x->real[i].roots;
    if (x->nreal == PR_DRIVES) return NULL;
    pr_real_t *r = &x->real[x->nreal++];
    snprintf(r->drive, sizeof r->drive, "%s", drive);
    pr_add_real(x, &r->roots.listed, &x->named.listed, drive);
    pr_add_real(x, &r->roots.listed_deep, &x->named.listed_deep, drive);
    pr_add_real(x, &r->roots.scratch, &x->named.scratch, drive);
    pr_add_real(x, &r->roots.kept, &x->named.kept, drive);
    pr_add_real(x, &r->roots.others, &x->named.others, drive);
    pr_add_real(x, &r->roots.durable, &x->named.durable, drive);
    pr_add_real(x, &r->roots.rebuildable, &x->named.rebuildable, drive);
    return &r->roots;
}

/* `StorageRoots.__init__`. Read by line, not as TOML, all files before anything is judged. -1 when a file is there and
 * cannot be read: it adds no root, and for the rules of repositories a scratch root is then in doubt (allow). */
static int pr_registered_roots(pr_ctx_t *x) {
    static const char *const names[] = { "registry.toml", "registry.local.toml", "paths.toml", "paths.local.toml", NULL };
    char dir[PR_PATH], file[PR_PATH + 64];
    pr_words_t stores = { NULL, 0 }, tools = { NULL, 0 }, of = { NULL, 0 }, marks = { NULL, 0 };
    int there = pr_registry_dir(x, dir, sizeof dir), known = there < 0 ? -1 : 1;
    char *text = there > 0 ? (char *)malloc(PR_REGISTRY_BYTES + 2) : NULL;
    if (there > 0 && !text) known = -1;
    for (const char *const *f = names; *f && text; f++) {
        snprintf(file, sizeof file, "%s/%s", dir, *f);
        errno = 0;
        FILE *h = pr_open(file);
        if (!h) { if (errno != ENOENT) known = -1; continue; }
        size_t got = fread(text, 1, PR_REGISTRY_BYTES + 1, h);
        int whole = !ferror(h) && got <= PR_REGISTRY_BYTES;
        fclose(h);
        if (!whole) { known = -1; continue; }
        text[got] = '\0';
        const char *end = text + got;
        char head[512] = "", key[512];
        int lists = 0;
        for (const char *s = text, *e; s < end; s = e + 1) {
            pr_span_t store = { NULL, 0 }, v = { NULL, 0 };
            e = (const char *)memchr(s, '\n', (size_t)(end - s));
            if (!e) e = end;
            int inside = lists;
            const char *first = s;
            while (first < e && (*first == ' ' || *first == '\t')) first++;
            if (inside || first == e || *first != '[') lists = pr_list_depth(s, e, lists);
            if (inside) continue;
            int got_line = pr_root_line(s, e, head, key, sizeof key, &store, &v), kind = got_line & PR_K_KIND;
            if (kind == PR_K_REBUILDABLE) {
                char *mark = pr_dup(x, store.s - 1, store.n + 1);
                if (mark) mark[0] = pr_is(v.s, v.n, "true") ? '1' : '0';
                pr_push(x, &marks, mark);
                continue;
            }
            if ((kind == PR_K_LIST || kind == PR_K_REMOTE) && (got_line & PR_V_LIST)) pr_add_list(x, store, v.s, end);
            if (!kind || (got_line & (PR_V_LIST | PR_V_BARE))) continue;
            if (kind == PR_K_LIST) { pr_add_protected(x, v); continue; }
            if (kind == PR_K_REMOTE) { pr_add_remote(x, store, v); continue; }
            if (kind == PR_K_TOOLS) { pr_add_root(x, &tools, v, 0); continue; }
            if (kind == PR_K_REPO) pr_add_root(x, &x->repos, v, 0);
            if (kind == PR_K_SCRATCH) pr_add_root(x, &x->named.scratch, v, 1);
            if (kind == PR_K_STORE) {
                size_t had = stores.n;
                pr_add_root(x, &stores, v, 0);
                if (stores.n > had) pr_push(x, &of, pr_dup(x, store.s, store.n));
            } else pr_add_root(x, kind == PR_K_DURABLE ? &x->named.durable : &x->named.kept, v, 0);
            if (kind == PR_K_KEPT || kind == PR_K_SCRATCH) pr_add_root(x, &x->named.others, v, 0);
            if (kind == PR_K_KEPT) pr_add_root(x, &x->build, v, 0);
        }
    }
    free(text);
    if (!x->named.durable.n && x->home[0] && *x->home[0]) {
        size_t n = strlen(x->home[0]);
        while (n && pr_sep(x->home[0][n - 1])) n--;
        int k = snprintf(file, sizeof file, "%.*s/durable", (int)n, x->home[0]);
        if (k > 0 && (size_t)k < sizeof file) pr_add_root(x, &x->named.durable, (pr_span_t){ file, (size_t)k }, 1);
    }
    pr_add_all(x, &x->named.durable, &tools);
    pr_add_all(x, &x->named.kept, &x->named.durable);
    pr_add_all(x, &x->named.others, &x->named.durable);
    for (size_t i = 0; i < stores.n && i < of.n; i++) {
        int rebuildable = 0;
        for (size_t m = 0; m < marks.n; m++) if (di_eq(marks.w[m] + 1, of.w[i])) rebuildable = marks.w[m][0] == '1';
        pr_push(x, rebuildable ? &x->named.rebuildable : &x->named.kept, stores.w[i]);
        if (!rebuildable) pr_push(x, &x->named.others, stores.w[i]);
    }
#ifdef __linux__
    pr_read_mounts(x);
#endif
    return x->failed ? -1 : known;
}

static int pr_under_scratch_root(const pr_ctx_t *x, const char *key) {
    for (size_t i = 0; i < x->named.scratch.n; i++)
        if (di_eq(x->named.scratch.w[i], key) || pr_inside(key, x->named.scratch.w[i])) return 1;
    return x->roots_known < 0;
}

/* `_stands`: a folder stands at `root`. One that cannot be looked up, or only over a network, counts as standing. */
static int pr_stands(const pr_ctx_t *x, const char *root) {
    char drive[128];
    if (!pr_drive(x, root, drive, sizeof drive)) return 1;
#ifdef _WIN32
    wchar_t w[PR_PATH + 32];
    if (!MultiByteToWideChar(PR_UTF8, 0, dc_path(root, 1), -1, w, PR_PATH + 32)) return 1;
    unsigned long at = GetFileAttributesW(w);
    if (at != 0xFFFFFFFFul) return (at & 0x10ul) != 0;
    unsigned long why = GetLastError();
    return why != 2 && why != 3 && why != 15 && why != 161 && why != 267; /* what Python calls not found */
#else
    struct stat st;
    if (stat(dc_path(root, 1), &st) != 0) return errno != ENOENT && errno != ENOTDIR;
    return S_ISDIR(st.st_mode);
#endif
}

static int pr_any_entry(void *at, const char *path, const char *name, int kind) {
    (void)path; (void)name; (void)kind;
    return *(int *)at = 1;
}

/* `_holds_something`: a folder that is not empty; one that cannot be listed counts as not empty. */
static int pr_holds_something(const char *canonical) {
    int some = 0;
    return pr_is_dir(canonical) && (!pr_entries(canonical, pr_any_entry, &some) || some);
}

/* Why a delete would lose one of `kept` or a non-empty first-level folder of one of `deep`, else NULL. */
static const char *pr_loses(const pr_ctx_t *x, const pr_words_t *kept, const pr_words_t *deep, const pr_words_t *rebuildable,
                            const char *canonical, const char *key, int contents) {
    if (pr_listed(kept, key) && pr_stands(x, key)) return contents ? "empties " PR_STORAGE : "is " PR_STORAGE;
    for (size_t i = 0; i < kept->n; i++)
        if (pr_inside(kept->w[i], key) && pr_stands(x, kept->w[i]))
            return contents ? "empties a directory that contains " PR_STORAGE : "contains " PR_STORAGE;
    const char *last = strrchr(key, '/');
    size_t up = last ? (size_t)(last - key) : 0;
    int child = 0;
    for (size_t i = 0; i < deep->n && up; i++)
        child |= strlen(deep->w[i]) == up && memcmp(deep->w[i], key, up) == 0;
    if (!child || pr_listed(rebuildable, key) || !pr_askable(canonical) || !pr_holds_something(canonical)) return NULL;
    return contents ? "empties a folder directly in " PR_STORAGE : "is a folder directly in " PR_STORAGE;
}

/* `StorageRoots._judge`. A listed root holds everywhere, any other not below a scratch root. */
static const char *pr_storage_judge(const pr_ctx_t *x, const char *canonical, int contents, int repos, const pr_roots_t *r) {
    char key[PR_PATH];
    snprintf(key, sizeof key, "%s", canonical);
    pr_key(key);
    const char *why = pr_loses(x, &r->listed, &r->listed_deep, &r->rebuildable, canonical, key, contents);
    for (size_t i = 0; i < r->scratch.n && !why; i++) if (pr_inside(key, r->scratch.w[i])) return NULL;
    return why ? why : pr_loses(x, repos ? &r->kept : &r->others, &r->durable, &r->rebuildable, canonical, key, contents);
}

/* `StorageRoots.reason`: why a delete would lose a registered storage root, under the target's name or behind the links
 * in it, else NULL. Without `repos` a repository is no root. */
static const char *pr_storage_reason(pr_ctx_t *x, const char *canonical, int contents, int repos) {
    char real[PR_PATH], drive[128];
    if (!x->roots_known) x->roots_known = pr_registered_roots(x);
    int linked = pr_real_path(canonical, real) && !di_eq(real, canonical);
    const char *why = pr_storage_judge(x, canonical, contents, repos, &x->named);
    if (!why && linked) why = pr_storage_judge(x, real, contents, repos, &x->named);
    const pr_roots_t *r = !why && pr_drive(x, linked ? real : canonical, drive, sizeof drive) ? pr_real_roots(x, drive) : NULL;
    if (r) why = pr_storage_judge(x, canonical, contents, repos, r);
    if (r && !why && linked) why = pr_storage_judge(x, real, contents, repos, r);
    return why;
}

#ifdef __linux__
/* `_mount_aliases`, asking the storage rule for each other name of the folder `canonical`. */
static const char *pr_mounted_reason(pr_ctx_t *x, const char *canonical, int contents) {
    char here[PR_PATH], inside[2 * PR_PATH], name[3 * PR_PATH];
    struct stat at, other;
    if (!pr_askable(canonical) || (!contents && pr_stat(canonical) == PR_LINK) || !pr_real_path(canonical, here)) return NULL;
    const pr_mount_t *m = pr_mount_of(x, here);
    char key[PR_PATH];
    snprintf(key, sizeof key, "%s", canonical);
    pr_key(key);
    int thrown = pr_maybe_scratch(x, canonical, key);
    size_t same = 0;
    for (size_t i = 0; m && i < x->nmounts; i++) same += di_eq(x->mounts[i].device, m->device);
    if (same < 2 || stat(here, &at) != 0) return NULL;
    size_t point = strlen(m->point), root = strlen(m->root);
    while (point && m->point[point - 1] == '/') point--;
    while (root && m->root[root - 1] == '/') root--;
    if (snprintf(inside, sizeof inside, "%.*s%s", (int)root, m->root, di_eq(here, "/") ? "" : here + point) >= (int)sizeof inside) return NULL;
    for (size_t i = 0; i < x->nmounts; i++) {
        const pr_mount_t *o = &x->mounts[i];
        size_t up = strlen(o->root), to = strlen(o->point);
        while (up && o->root[up - 1] == '/') up--;
        while (to && o->point[to - 1] == '/') to--;
        if (!di_eq(o->device, m->device) || strncmp(inside, o->root, up) != 0 || (inside[up] && inside[up] != '/')) continue;
        int k = snprintf(name, sizeof name, "%.*s%s", (int)to, o->point, inside + up);
        if (k >= PR_PATH) continue;
        if (!k) strcpy(name, "/");
        if (di_eq(name, here) || stat(name, &other) != 0 || other.st_dev != at.st_dev || other.st_ino != at.st_ino) continue;
        snprintf(key, sizeof key, "%.*s", k, name);
        pr_key(key);
        const char *why = pr_storage_reason(x, name, contents, !thrown && !pr_maybe_scratch(x, name, key));
        if (why) return why;
    }
    return NULL;
}
#endif

static const char *pr_judge_name(pr_ctx_t *x, const char *canonical, int contents, int *repo_root) {
    char key[PR_PATH];
    if (pr_root_spelling(canonical)) return contents ? "empties a filesystem or drive root" : "is a filesystem or drive root";
    snprintf(key, sizeof key, "%s", canonical);
    pr_key(key);
    for (int i = 0; i < 2; i++)
        if (di_eq(x->home_key[i], key)) return contents ? "empties the home directory" : "is the home directory";
    const char *in_settings = pr_settings_reason(x, canonical, key, contents);
    if (in_settings) return in_settings;
    for (int i = 0; i < 2; i++)
        if (x->home_key[i][0] && pr_inside(x->home_key[i], key))
            return contents ? "empties a directory that contains the home directory" : "contains the home directory";
    int thrown = pr_maybe_scratch(x, canonical, key);
    const char *in_storage = pr_storage_reason(x, canonical, contents, !thrown);
    if (in_storage || thrown) return in_storage;
    int holds_repo = x->held_key[0] && pr_inside(x->held_key, key);
    int store = !x->finds && pr_in_git_store(canonical);
    int whole = !holds_repo && !store && (contents || pr_guard_reads_key(x, key)) && pr_repo_root(canonical);
    char root[PR_PATH];
    const char *rel = NULL;
    if (!holds_repo && !store && !whole && (x->finds || !pr_record_folder(canonical, root, &rel))) return NULL;
    if (pr_under_scratch_root(x, key)) return NULL;
    if (holds_repo) return contents ? "empties a directory that contains a repository" : "contains a repository";
    if (store) return PR_GIT_STORE;
    if (rel) return pr_untracked(x, root, rel) ? PR_RECORDS : NULL;
    if (contents) return "empties a repository root";
    *repo_root = 1;
    return "is the ROOT of a git repository";
}

#ifdef __linux__
struct pr_place { dev_t dev; ino_t ino; int settings; char *name; };

/* `_real_id`. */
static int pr_real_id(const char *canonical, struct pr_place *out) {
    struct stat st;
    char *real = pr_askable(canonical) ? realpath(canonical, NULL) : NULL;
    int plain = real && di_eq(real, canonical);
    free(real);
    if (!plain || stat(canonical, &st) != 0 || !S_ISDIR(st.st_mode)) return 0;
    out->dev = st.st_dev;
    out->ino = st.st_ino;
    return 1;
}

static const struct pr_place *pr_place_of(const pr_ctx_t *x, const struct pr_place *at) {
    for (size_t i = 0; i < x->nplaces; i++)
        if (x->places[i].dev == at->dev && x->places[i].ino == at->ino) return &x->places[i];
    return NULL;
}

static void pr_add_place(pr_ctx_t *x, size_t cap, const char *name, int settings) {
    struct pr_place at;
    if (x->nplaces == cap || !pr_real_id(name, &at) || pr_place_of(x, &at)) return;
    at.settings = settings;
    at.name = pr_dup(x, name, strlen(name));
    if (at.name) x->places[x->nplaces++] = at;
}

/* `_places`. The settings homes come first: `pr_other_name` asks whether a place is one. */
static void pr_find_places(pr_ctx_t *x) {
    const size_t cap = 128;
    const char *around[3] = { x->home_key[0], x->home_key[1], x->held_key };
    struct pr_place at;
    x->places_known = 1;
    x->places = (struct pr_place *)(void *)pr_alloc(x, cap * sizeof *x->places);
    if (!x->places) return;
    for (int i = 0; i < 7; i++) if (x->settings_name[i][0]) pr_add_place(x, cap, x->settings_name[i], 1);
    for (int i = 0; i < 3; i++) {
        char up[PR_PATH];
        if (!around[i][0] || !pr_real_id(around[i], &at)) continue;
        snprintf(up, sizeof up, "%s", around[i]);
        for (;;) {
            pr_add_place(x, cap, up, 0);
            char *s = strrchr(up, '/');
            if (!s || !up[1]) break;
            s[s == up] = '\0';
        }
    }
}

/* `_other_name`: 1 when `canonical` reaches a protected folder through a second mount of its drive. */
static int pr_other_name(pr_ctx_t *x, const char *canonical, char *out) {
    struct pr_place at;
    char up[PR_PATH];
    if (!x->places_known) pr_find_places(x);
    if (!x->nplaces || !pr_real_id(canonical, &at)) return 0;
    const struct pr_place *found = pr_place_of(x, &at);
    if (found) return snprintf(out, PR_PATH, "%s", found->name) < PR_PATH && !di_eq(out, canonical);
    snprintf(up, sizeof up, "%s", canonical);
    char *s = strrchr(up, '/');
    if (!s || !s[1]) return 0;
    s[s == up] = '\0';
    if (!pr_real_id(up, &at) || !(found = pr_place_of(x, &at)) || !found->settings) return 0;
    return snprintf(out, PR_PATH, "%s%s", found->name, strrchr(canonical, '/')) < PR_PATH && !di_eq(out, canonical);
}
#endif

/* The judge: why deleting `canonical` (or, with `contents`, all in it) is refused, else NULL. */
static const char *pr_judge(pr_ctx_t *x, const char *canonical, int contents, int *repo_root) {
    const char *why = pr_judge_name(x, canonical, contents, repo_root);
#ifdef __linux__
    char name[PR_PATH];
    if (!why) why = pr_mounted_reason(x, canonical, contents);
    if (!why && pr_other_name(x, canonical, name)) why = pr_judge_name(x, name, contents, repo_root);
#endif
    return why;
}

/* `_FIND_ROOT_RE`: a drive root or the home directory, as the engine's guards spell them. */
static int pr_find_root(const char *t) {
    static const char *const homes[] = { "~", "$HOME", "${HOME}", NULL };
    for (const char *const *h = homes; *h; h++) {
        const char *r = t + strlen(*h);
        if (pr_starts(t, *h) && (!*r || (*r == '/' && !r[1]))) return 1;
    }
    if (pr_alpha(t[0]) && t[1] == ':') return t[2 + strspn(t + 2, "/\\")] == '\0';
    if (t[0] != '/') return 0;
    if (pr_alpha(t[1])) t++;
    return !t[1] || (t[1] == '/' && !t[2]);
}

/* `_find_reason`. */
static const char *pr_find_reason(pr_ctx_t *x, const char *why, const char *canonical) {
    size_t n = strlen(canonical);
    if (!why && n >= 5 && pr_at_git(canonical + n - 5, pr_folds(canonical))) {
        char parent[PR_PATH];
        int root = 0;
        snprintf(parent, sizeof parent, "%.*s", (int)(n - 5), canonical);
        if (n == 5 || parent[n - 6] == ':') { parent[n - 5] = '/'; parent[n - 4] = '\0'; }
        const char *above = pr_judge(x, parent, 1, &root);
        if (above && (strstr(above, "repository") || strstr(above, PR_STORAGE))) why = "is the .git of a repository";
    }
    if (x->narrowed && why &&
        (strstr(why, "repository") || strstr(why, "a folder directly inside") || strstr(why, PR_STORAGE))) return NULL;
    return why;
}

static int pr_find_refused(pr_ctx_t *x, const char *start, const char *why) {
    if (x->reason && x->rcap)
        snprintf(x->reason, x->rcap,
                 "BLOCKED by runaway-find: this `find` deletes, and its start '%.300s' %s. Start it at a named folder "
                 "inside instead%s.", start, why, strstr(why, "repository") || strstr(why, PR_STORAGE) ? ", or narrow it with -name" : "");
    return 1;
}

/* Whether `key` is `root` or below it, by the name of `root` or its real path. */
static int pr_below(const char *key, const char *root) {
    char real[PR_PATH];
    if (!*root) return 0;
    if (di_eq(key, root) || pr_inside(key, root)) return 1;
    if (!pr_real_path(root, real)) return 0;
    pr_key(real);
    return di_eq(key, real) || pr_inside(key, real);
}

static int pr_is_git_dir(const char *folder) {
    return pr_child(folder, "HEAD") != PR_ABSENT && pr_child(folder, "objects") != PR_ABSENT && pr_child(folder, "refs") != PR_ABSENT;
}

typedef struct { size_t seen; long long until; int found; } pr_look_t;

static int pr_look_at(void *at, const char *path, const char *name, int kind) {
    pr_look_t *look = (pr_look_t *)at;
    char p[2 * PR_PATH];
    if (look->seen++ >= 4000 || pr_ms() > look->until) return 1;
    /* PR_ABSENT is a junction: several Windows programs delete through one. */
    if ((kind != PR_DIR && kind != PR_ABSENT) || snprintf(p, sizeof p, "%s/%s", path, name) >= PR_PATH) return 0;
    return look->found = pr_child(p, ".git") == PR_FILE || pr_child(p, ".git/HEAD") != PR_ABSENT || pr_is_git_dir(p);
}

/* `_holds_repository`: one lies directly in `folder`. All looks of a command share 50 ms. */
static int pr_holds_repository(pr_ctx_t *x, const char *folder) {
    if (!x->look_until) x->look_until = pr_ms() + 50;
    pr_look_t look = { 0, x->look_until, 0 };
    pr_entries(folder, pr_look_at, &look);
    return look.found;
}

static int pr_in_build_root(pr_ctx_t *x, const char *key) {
    char real[PR_PATH];
    for (size_t i = 0; i < x->build.n; i++) {
        if (pr_inside(key, x->build.w[i])) return 1;
        if (!pr_real_path(x->build.w[i], real)) continue;
        pr_key(real);
        if (pr_inside(key, real)) return 1;
    }
    return 0;
}

/* The judge of `repository_target`: 1 when `canonical` is there and lies in a git repository, 2 when a history goes with
 * it: it lies in a bare one, or holds one directly and is not below the build root; 0 also for a tool cache and anything
 * in or below a scratch or temp folder. */
static int pr_in_repository(pr_ctx_t *x, const char *canonical) {
    static const char *const caches[] = { "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", NULL };
    char at[PR_PATH], key[PR_PATH], folder[PR_PATH];
    if (!pr_real_path(canonical, at)) return 0;
    if (!x->roots_known) x->roots_known = pr_registered_roots(x);
    if (x->roots_known < 0) return 0;
    snprintf(key, sizeof key, "%s", at);
    pr_key(key);
    if (pr_maybe_scratch(x, at, key)) return 0;
    for (int i = 0; i < 3; i++) if (pr_below(key, x->temp_key[i])) return 0;
    for (size_t i = 0; i < x->named.scratch.n; i++) if (pr_below(key, x->named.scratch.w[i])) return 0;
    const char *last = strrchr(at, '/');
    if (last && dg_in(last + 1, caches) && pr_is_dir(at)) return 0;
    snprintf(folder, sizeof folder, "%s", at);
    while (!pr_listed(&x->no_git, at)) {
        if (pr_child(at, ".git") != PR_ABSENT) return 1;
        if (pr_is_git_dir(at)) return 2;
        pr_push(x, &x->no_git, pr_dup(x, at, strlen(at)));
        char *s = strrchr(at, '/');
        if (x->failed) return 0;
        if (!s || !s[1]) break;
        if (s == at || s[-1] == ':') s[1] = '\0'; else *s = '\0';
    }
    return !pr_in_build_root(x, key) && pr_holds_repository(x, folder) ? 2 : 0;
}

/* A RECURSIVE DELETE THAT ssh RUNS ON ANOTHER BOX -- C twin of `coordinator_core/remote_rm_target.py`, which says the
 * rules; both pass the table of `warm/tests/remote_delete_forms.py`.
 * invariant: no path in a remote command is looked up on this box. */
#define PR_FAR_ROOT "is a whole drive or filesystem"
#define PR_FAR_HOME "is a home folder"
#define PR_FAR_HOLDER "holds the home folders or the drives"

/* `_Lists.of`: whether the list `name` holds for `names`, one or two host names. */
static int pr_host_is(const char *names, const char *name, size_t n) {
    if (pr_is(name, n, "any")) return 1;
    for (const char *p = names; n && strlen(p) >= n; p++)
        if (memcmp(p, name, n) == 0 && (p == names || strchr("-. ", p[-1])) && (!p[n] || strchr("-. ", p[n]))) return 1;
    return 0;
}

/* `_REPO_PARENT_RE` on the place `[s, s + n)`; a bare drive counts as its root. */
static int pr_holds_repos(const char *s, size_t n) {
    if (n >= 2 && s[0] == '~' && s[1] == '/') { s += 2; n -= 2; }
    else if (n >= 2 && pr_alpha(s[0]) && s[1] == ':') {
        if (n == 2) return 1;
        s += 3;
        n -= 3;
    } else return 0;
    return pr_is(s, n, "dev") || pr_is(s, n, "x");
}

/* `_MOUNT_RE`. */
static int pr_is_mount(const char *key) {
    int media = 0;
    const char *p = NULL;
    if (pr_starts(key, "/mnt/")) p = key + 5;
    else if (pr_starts(key, "/media/")) { p = key + 7; media = 1; }
    else if (pr_starts(key, "/run/media/")) { p = key + 11; media = 1; }
    if (!p || !*p) return 0;
    const char *below = strchr(p, '/');
    return !below || (media && !strchr(below + 1, '/'));
}

/* `_reason`. */
static const char *pr_remote_reason(const pr_ctx_t *x, const char *canonical) {
    static const char *const holders[] = { "/home", "/users", "/system/volumes/data/home", "/system/volumes/data/users",
                                           "/mnt", "/media", "/run/media", NULL };
    char key[PR_PATH];
    if (pr_root_spelling(canonical)) return PR_FAR_ROOT;
    pr_place(x, canonical, key);
    if (di_eq(key, "~")) return PR_FAR_HOME;
    if (dg_in(key, holders) || (pr_alpha(key[0]) && di_eq(key + 1, ":/users"))) return PR_FAR_HOLDER;
    if (pr_is_mount(key)) return PR_FAR_ROOT;
    const char *last = strrchr(key, '/'), *name = last ? last + 1 : key;
    size_t up = last ? (size_t)(last - key) : 0;
    for (size_t i = 0; i < x->remote_roots.n; i++) {
        const char *e = x->remote_roots.w[i], *root = strchr(e, '\n') + 1;
        if (!pr_host_is(x->remote, e + 1, (size_t)(root - e) - 2)) continue;
        if (di_eq(root, key) || pr_inside(root, key) || (e[0] == 'D' && strlen(root) == up && memcmp(root, key, up) == 0))
            return "is or holds a protected folder of that box";
    }
    int git = 0;
    for (const char *s = key; *s;) {
        size_t k = strcspn(s, "/");
        if (pr_scratch_name(s, k)) return NULL;
        git |= pr_is(s, k, ".git");
        s += k + (s[k] == '/');
    }
    if (git) return PR_GIT_STORE;
    if (up == 1 && key[0] == '~' && !di_eq(name, "builds"))
        return "is a folder directly in the home folder (~/scratch, ~/builds and ~/tmp are free)";
    if (pr_holds_repos(key, strlen(key))) return "is a folder that holds repositories";
    for (size_t i = 0; i < x->repos.n && pr_holds_repos(key, up); i++) {
        const char *repo = strrchr(x->repos.w[i], '/');
        if (repo && di_eq_ci(repo + 1, name)) return "has the name of one of our repositories";
    }
    return NULL;
}

static int pr_remote_refused(pr_ctx_t *x, const char *operand, const char *why) {
    size_t host = strcspn(x->remote, " ");
    if (x->reason && x->rcap)
        snprintf(x->reason, x->rcap,
                 "BLOCKED: over ssh to '%.*s', the delete of '%.300s' %s; no guard there checks it. "
                 "Name a folder inside it, or ask a session on that box.", host > 100 ? 100 : (int)host, x->remote, operand, why);
    return 1;
}

/* One operand of a recursive removal run in `here` (NULL: unknown). */
/* `is_system` in the native engine: the folders without which a machine does not start, or which hold everybody's home. */
static int pr_is_system(const char *canonical) {
    static const char *const unix_[] = {
        "bin", "boot", "dev", "etc", "home", "lib", "lib32", "lib64", "proc", "root", "sbin", "sys", "usr", "var", "usr/bin",
        "usr/lib", "usr/lib64", "usr/libexec", "usr/local", "usr/sbin", "usr/share", "var/lib", "applications", "library",
        "private", "private/etc", "private/var", "system", "system/library", "users", NULL };
    static const char *const windows[] = { "windows", "windows/system32", "program files", "program files (x86)",
                                           "programdata", "users", NULL };
    char key[PR_PATH];
    snprintf(key, sizeof key, "%s", canonical);
    pr_lower(key);
    for (char *p = key; *p; p++) if (*p == '\\') *p = '/';
    const char *path = key + strspn(key, "/");
    if (key[0] == '/' && dg_in(path, unix_)) return 1;
    if (pr_starts(path, "mnt/")) path += 4;
    else if (pr_starts(path, "cygdrive/")) path += 9;
    if (!(path[0] >= 'a' && path[0] <= 'z')) return 0;
    if (path[1] == ':' ? path[2] != '/' : path[1] != '/' || key[0] != '/') return 0;
    return dg_in(path + (path[1] == ':' ? 3 : 2), windows);
}

static int pr_refuse_operand(pr_ctx_t *x, const char *operand, const char *here) {
    if (x->finds && pr_find_root(operand))
        return (x->remote ? pr_remote_refused : pr_find_refused)(x, operand, "is a whole drive or the home directory");
    char *shown = pr_dup(x, operand, strlen(operand));
    if (!shown) return 0;
    size_t n = strlen(shown), open = 0, shut = 0;
    while (n && shown[n - 1] == '`') shown[--n] = '\0';
    for (const char *p = shown; *p; p++) { open += *p == '{'; shut += *p == '}'; }
    while (shut > open && n && shown[n - 1] == '}') shown[--n] = '\0';
    const char *raw = pr_expand_home(x, shown);
    if (!*raw || strpbrk(raw, "$`") || raw[0] == '~') return 0;
    for (const char *p = strchr(raw, '%'); p; p = strchr(p + 1, '%')) {
        size_t k = 1;
        while (pr_word(p[k])) k++;
        if (k > 1 && p[k] == '%') return 0;
    }
    char *target = pr_dup(x, raw, strlen(raw));
    if (!target) return 0;
    n = strlen(target);
    for (size_t i = 0; i < n; i++) if (target[i] == '\\') target[i] = '/';
    int contents = 0, parts = 1;
    for (;;) {
        size_t b = n;
        while (b && target[b - 1] != '/') b--;
        if (pr_glob_all(target + b, n - b) || (contents && b == n && b)) {
            contents = 1;
            if (!b) { parts = 0; n = 0; break; }
            n = b - 1;
            continue;
        }
        if (b == n && b) {
            size_t e = b - 1, c = e;
            while (c && target[c - 1] != '/') c--;
            if (pr_glob_all(target + c, e - c)) { contents = 1; parts = c > 0; n = c ? c - 1 : 0; if (!c) break; continue; }
        }
        break;
    }
    (void)parts;
    target[n] = '\0';
    if (contents && !n) target = pr_dup(x, pr_sep(raw[0]) ? "/" : ".", 1);
    if (!target) return 0;
    const char *bare = pr_starts(target, "//?/") ? target + 4 : target;
    if (strpbrk(bare, "*?[")) return 0;
    char canonical[PR_PATH];
    if (!pr_canonical(target, here, canonical)) return 0;
    if (x->no_judge && pr_is_system(canonical)) {
        if (x->reason && x->rcap)
            snprintf(x->reason, x->rcap, "BLOCKED: recursive delete of '%.300s' %s a folder of the operating system. "
                     "Delete a named folder inside it instead.", operand, contents ? "empties" : "is");
        return 1;
    }
    if (x->remote) {
        pr_far_drive(canonical);
        const char *there = pr_remote_reason(x, canonical);
        /* `_lifted`. */
        if (there && x->finds && x->narrowed && !di_eq(there, PR_FAR_ROOT) && !di_eq(there, PR_FAR_HOME) && !di_eq(there, PR_FAR_HOLDER))
            there = NULL;
        return there && !x->failed ? pr_remote_refused(x, operand, there) : 0;
    }
    if (x->unjudged) {
        int found = pr_in_repository(x, canonical);
        if (!found || x->failed) return 0;
        if (!contents && !pr_sep(raw[strlen(raw) - 1]) && pr_stat(canonical) == PR_LINK) return 0;
        if (x->reason && x->rcap) snprintf(x->reason, x->rcap, "%c%.300s", found == 2 ? 'b' : '-', operand);
        return 1;
    }
    int repo_root = 0;
    const char *why = pr_judge(x, canonical, contents || x->finds, &repo_root);
    if (x->finds) why = pr_find_reason(x, why, canonical);
    if (!why || x->failed) return 0;
    /* `_LINK_COUNTS`: these names are needed, link or not; any other link is only unlinked. */
    static const char *const counts[] = { "is the coordinator settings home", "is a filesystem or drive root",
                                          "empties the coordinator settings home", "empties a filesystem or drive root", NULL };
    int link_counts = dg_in(why, counts);
    if (!contents && !x->follows && !link_counts && !pr_sep(raw[strlen(raw) - 1]) && pr_askable(canonical) && pr_stat(canonical) == PR_LINK) return 0;
    if (x->finds) return pr_find_refused(x, operand, why);
    if (di_eq(why, PR_GIT_STORE)) {
        if (x->reason && x->rcap)
            snprintf(x->reason, x->rcap, "BLOCKED: '%.300s' %s. Deleting it destroys history that nothing recovers.", operand, why);
        return 1;
    }
    if (di_eq(why, PR_RECORDS)) {
        if (x->reason && x->rcap)
            snprintf(x->reason, x->rcap,
                     "BLOCKED: '%.300s' is a record folder, and git does not track '%.300s' in it, so nothing can restore that "
                     "file. There may be more. Delete a named file or run folder inside it instead.", operand, x->untracked);
        return 1;
    }
    if (x->reason && x->rcap)
        snprintf(x->reason, x->rcap, "BLOCKED: %s'%.300s' %s. Delete a named folder inside it instead.",
                 repo_root ? "" : "recursive delete of ", operand, why);
    return 1;
}

/* `_heads_a_shell`: the segment starts with the shell itself, after `env` and assignments at most. */
static int pr_heads_a_shell(pr_words_t w) {
    for (size_t i = 0; i < w.n; i++) {
        const char *base = w.w[i];
        for (const char *q = base; *q; q++) if (pr_sep(*q)) base = q + 1;
        size_t n = strlen(base);
        if (n >= 4 && di_eq_ci(base + n - 4, ".exe")) n -= 4;
        if (pr_is_any(base, n, pr_shells)) return 1;
        if (!pr_is(base, n, "env") && !di_eq(w.w[i], "-i") && !di_eq(w.w[i], "--ignore-environment") &&
            !pr_assigns(w.w[i], strlen(w.w[i]))) return 0;
    }
    return 0;
}

/* Continued lines joined, in place. */
static void pr_join_lines(char *t) {
    char *w = t;
    for (char *r = t; *r; r++) {
        if (r[0] == '\r' && r[1] == '\n') continue;
        if (r[0] == '\\' && (r[1] == '\n' || (r[1] == '\r' && r[2] == '\n'))) { r += r[1] == '\r' ? 2 : 1; *w++ = ' '; continue; }
        *w++ = *r;
    }
    *w = '\0';
}

/* `_as_judged`, in place: continued lines joined, heredoc bodies dropped. */
static void pr_as_judged(char *t) {
    char *w;
    pr_join_lines(t);
    /* First pass measures: a heredoc that never closes removes nothing, as in the engine. */
    for (int write = 0; write < 2; write++) {
        const char *tag = NULL;
        size_t tn = 0;
        int tabs = 0;
        char held[1024];
        w = t;
        for (char *line = t, *next; line; line = next) {
            char *nl = strchr(line, '\n');
            size_t n = nl ? (size_t)(nl - line) : strlen(line);
            next = nl ? nl + 1 : NULL;
            if (tag) {
                size_t s = 0;
                while (tabs && s < n && line[s] == '\t') s++;
                if (n - s == tn && memcmp(line + s, tag, tn) == 0) tag = NULL;
                continue;
            }
            for (size_t i = 0; i + 2 < n && !tag; i++) {
                if (line[i] != '<' || line[i + 1] != '<') continue;
                for (int dash = line[i + 2] == '-'; dash >= 0 && !tag; dash--) {
                    size_t j = i + 2 + (size_t)dash, from = j;
                    if (j < n && (line[j] == '\'' || line[j] == '"')) {
                        const char *e = (const char *)memchr(line + j + 1, line[j], n - j - 1);
                        if (!e) continue;
                        from = j + 1;
                        tn = (size_t)(e - (line + from));
                    } else {
                        while (j < n && (pr_word(line[j]) || strchr(".+-", line[j]))) j++;
                        if (j == from) continue;
                        tn = j - from;
                    }
                    if (tn >= sizeof held) continue;
                    memcpy(held, line + from, tn);
                    tag = held;
                    tabs = dash;
                }
            }
            if (write) {
                if (line != t) *w++ = '\n';
                memmove(w, line, n);
                w += n;
            }
        }
        if (tag) return;
    }
    *w = '\0';
}

/* `protected_target`. `base` is the directory the text starts in, NULL when unknown. */
static const char *pr_base(const char *t) {
    const char *base = t;
    for (; *t; t++) if (*t == '/') base = t + 1;
    return base;
}

/* `_FIND_FLAG_RE`. */
static int pr_find_flag(const char *t) {
    return t[0] == '-' && t[1] && (t[1] == 'O' || t[1 + strspn(t + 1, "HLPEXdsx")] == '\0');
}

/* `_narrow`. */
enum { PR_NARROWED = 1, PR_EMPTY = 2, PR_FOLDER = 4 };
static int pr_narrow(int tested) {
    return (tested & PR_NARROWED) || (tested & (PR_EMPTY | PR_FOLDER)) == (PR_EMPTY | PR_FOLDER);
}

/* `_removes`. */
static int pr_removes(pr_ctx_t *x, pr_words_t w, int depth) {
    static const char *const removes[] = { "rm", "rmdir", "unlink", NULL };
    pr_words_t args = { NULL, 0 }, *segs = NULL;
    size_t ns = 0;
    if (w.n && di_eq(w.w[0], ")")) { w.w++; w.n--; }
    const char *verb = pr_verb(x, w, &args);
    if (dg_in(verb, removes)) return 1;
    const char *nested = depth < PR_MAX_DEPTH && dg_in(verb, pr_shells) ? pr_nested(x, verb, args) : NULL;
    if (!nested) return 0;
    if (!pr_segments(x, nested, 1, &segs, &ns)) pr_segments(x, nested, 0, &segs, &ns);
    for (size_t s = 0; s < ns && !x->failed; s++) if (pr_removes(x, segs[s], depth + 1)) return 1;
    return 0;
}

/* `_find_starts`: the start folders of a `find` that deletes; sets `narrowed` and `follows`. `later` holds the `n`
 * segments behind it. */
static void pr_find_starts(pr_ctx_t *x, pr_words_t given, const pr_words_t *later, size_t n, pr_words_t *out) {
    static const char *const narrows[] = {
        "-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex", "-iregex", NULL };
    static const char *const execs[] = { "-exec", "-execdir", "-ok", "-okdir", NULL };
    struct { int entry, now, all, negated; } g[8] = { { 0, 0, 1, 0 } };
    size_t at = 0, i = 0, top = 0;
    pr_words_t a = { NULL, 0 }, starts = { NULL, 0 };
    for (size_t k = 0; k < given.n; k++) pr_push(x, &a, given.w[k]);
    while (a.n && di_eq(a.w[a.n - 1], "\\") && at < n && later[at].n && strchr("()", later[at].w[0][0]) && later[at].w[0][0] &&
           !later[at].w[0][1] && !x->failed) {
        a.n--;
        for (size_t k = 0; k < later[at].n; k++) pr_push(x, &a, later[at].w[k]);
        at++;
    }
    if (x->failed) return;
    x->follows = 0;
    while (i < a.n && (di_eq(a.w[i], "-D") || pr_find_flag(a.w[i]))) {
        x->follows = di_eq(a.w[i], "-H") || di_eq(a.w[i], "-L") || (x->follows && !di_eq(a.w[i], "-P"));
        i += di_eq(a.w[i], "-D") ? 2 : 1;
    }
    for (; i < a.n && a.w[i][0] != '-' && !di_eq(a.w[i], "!") && !di_eq(a.w[i], "\\!") && !di_eq(a.w[i], "("); i++) {
        const char *r = a.w[i];
        while (*r >= '0' && *r <= '9') r++;
        if (*r != '<' && *r != '>') pr_push(x, &starts, a.w[i]);
    }
    int negated = 0, deletes = 0, narrowed = 1, prints = 0, printed = 1;
    while (i < a.n) {
        const char *t = a.w[i++];
        if (di_eq(t, "!") || di_eq(t, "\\!") || di_eq(t, "-not")) { negated = !negated; continue; }
        if (di_eq(t, "(")) {
            if (top + 1 == sizeof g / sizeof g[0]) return;
            g[top + 1].entry = g[top + 1].now = g[top].now;
            g[top + 1].all = 1;
            g[++top].negated = negated;
        } else if (di_eq(t, ")") && top) {
            int narrow = pr_narrow(g[top].now) && g[top].all && !g[top].negated;
            top--;
            if (narrow) g[top].now |= PR_NARROWED;
        } else if (di_eq(t, "-o") || di_eq(t, "-or") || di_eq(t, ",")) {
            g[top].all &= pr_narrow(g[top].now);
            g[top].now = g[top].entry;
        } else if (dg_in(t, narrows)) {
            const char *v = i < a.n ? a.w[i] : "";
            i++;
            while (*v && !pr_word(*v) && (unsigned char)*v < 128) v++;
            if (*v && !negated) g[top].now |= PR_NARROWED;
        } else if (di_eq(t, "-type")) {
            if (!negated && i < a.n && di_eq(a.w[i], "d")) g[top].now |= PR_FOLDER;
            i++;
        } else if (di_eq(t, "-empty")) {
            if (!negated) g[top].now |= PR_EMPTY;
        } else if (dg_in(t, execs)) {
            pr_words_t run = { a.w + i, 0 };
            for (; i < a.n && !di_eq(a.w[i], ";") && !di_eq(a.w[i], "+"); i++) run.n++;
            if (run.n && pr_removes(x, run, 0)) { deletes = 1; narrowed &= pr_narrow(g[top].now); }
        } else if (di_eq(t, "-delete")) {
            deletes = 1;
            narrowed &= pr_narrow(g[top].now);
        } else if (di_eq(t, "-print") || di_eq(t, "-print0")) {
            prints = 1;
            printed &= pr_narrow(g[top].now);
        } else if (di_eq(t, "-files0-from")) {
            return;
        }
        negated = 0;
    }
    while (at < n && (!later[at].n || (later[at].n == 1 && di_eq(later[at].w[0], ")")))) at++;
    if (at < n) {
        int xargs = 0;
        for (size_t k = 0; k < later[at].n; k++) xargs |= di_eq(pr_base(later[at].w[k]), "xargs");
        if (xargs && pr_removes(x, later[at], 0)) {
            deletes = 1;
            narrowed &= prints ? printed : pr_narrow(g[0].now) && g[0].all;
        }
    }
    x->narrowed = narrowed;
    if (!deletes) return;
    if (!starts.n) pr_push(x, &starts, ".");
    *out = starts;
}

static int pr_unverified(pr_ctx_t *x) {
    if (x->reason && x->rcap) snprintf(x->reason, x->rcap, "%s", DOOR_DELETE_UNVERIFIED);
    return 1;
}

/* What `name` holds, NULL when the command does not tell or tells two things. */
static const char *pr_bound(const pr_ctx_t *x, const char *name, size_t n) {
    const char *value = NULL;
    for (size_t i = 0; i + 1 < x->bound.n; i += 2) {
        if (!pr_is(name, n, x->bound.w[i])) continue;
        if (value && !di_eq(value, x->bound.w[i + 1])) return NULL;
        value = x->bound.w[i + 1];
    }
    return value && !strpbrk(value, "$` \t\r\n") ? value : NULL;
}

/* `word` with the home folder and the bound names filled in, NULL when anything is left that a shell would replace. */
static const char *pr_filled(pr_ctx_t *x, const char *word) {
    const char *t = pr_expand_home(x, word);
    if (t[0] == '~') return NULL; /* another user's home */
    pr_words_t parts = { NULL, 0 };
    size_t len = 0, at = 0;
    if (strchr(t, '`')) return NULL;
    while (*t && !x->failed) {
        const char *d = strchr(t, '$');
        size_t n = d ? (size_t)(d - t) : strlen(t);
        pr_push(x, &parts, pr_dup(x, t, n));
        if (!d) break;
        int braced = d[1] == '{';
        const char *name = d + 1 + braced, *e = name;
        while (pr_word(*e)) e++;
        const char *value = e > name ? pr_bound(x, name, (size_t)(e - name)) : NULL;
        if (!value) return NULL;
        if (braced) {
            const char *close = strchr(e, '}');
            if (*e == ':') e++;
            if (!close || (e != close && *e != '?')) return NULL;
            e = close + 1;
        }
        pr_push(x, &parts, value);
        t = e;
    }
    for (size_t i = 0; i < parts.n; i++) len += strlen(parts.w[i]);
    char *out = pr_alloc(x, len);
    if (!out || x->failed) return NULL;
    for (size_t i = 0; i < parts.n; i++) { strcpy(out + at, parts.w[i]); at += strlen(parts.w[i]); }
    for (const char *p = strchr(out, '%'); p; p = strchr(p + 1, '%')) {
        size_t k = 1;
        while (pr_word(p[k])) k++;
        if (k > 1 && p[k] == '%') return NULL;
    }
    return out;
}

/* Keeps what a segment assigns. A name that a loop or `read` fills holds "$": not to be told. */
static void pr_bind(pr_ctx_t *x, pr_words_t w) {
    static const char *const before[] = { "(", ")", "{", "!", "if", "then", "else", "elif", "do", "while", "until", "export", "local",
                                          "declare", "typeset", "readonly", NULL };
    static const char *const fills[] = { "read", "mapfile", "readarray", "getopts", "unset", NULL };
    size_t i = 0;
    while (i < w.n && (dg_in(w.w[i], before) || (i && w.w[i][0] == '-'))) i++;
    if (i + 1 < w.n && (di_eq(w.w[i], "for") || di_eq(w.w[i], "select"))) {
        pr_push(x, &x->bound, w.w[i + 1]);
        pr_push(x, &x->bound, "$");
        return;
    }
    if (i < w.n && dg_in(w.w[i], fills)) {
        for (i++; i < w.n; i++) { pr_push(x, &x->bound, w.w[i]); pr_push(x, &x->bound, "$"); }
        return;
    }
    for (size_t k = i; k < w.n; k++) if (!pr_assigns(w.w[k], strlen(w.w[k])) && !strstr(w.w[k], "+=")) return;
    for (; i < w.n; i++) {
        const char *eq = strchr(w.w[i], '=');
        int adds = eq > w.w[i] && eq[-1] == '+';
        const char *value = adds ? NULL : pr_filled(x, eq + 1);
        pr_push(x, &x->bound, pr_dup(x, w.w[i], (size_t)(eq - w.w[i]) - (size_t)adds));
        pr_push(x, &x->bound, value ? value : "$");
    }
}

static int pr_walk(pr_ctx_t *x, const char *cmd, const char *base, int depth) {
    pr_words_t *segs = NULL;
    size_t ns = 0, sp = 0, pp = 0;
    if (!pr_segments(x, cmd, 1, &segs, &ns)) pr_segments(x, cmd, 0, &segs, &ns);
    if (x->failed) return 0;
    const char **stack = (const char **)pr_alloc(x, ns * sizeof *stack), **pushed = (const char **)pr_alloc(x, ns * sizeof *pushed);
    for (size_t s = 0; s < ns && !x->failed; s++) {
        pr_words_t w = segs[s], args = { NULL, 0 };
        /* Behind `case x)` the guard sees no shell at the head. */
        int closed = w.n && di_eq(w.w[0], ")");
        if (w.n && di_eq(w.w[0], "(")) {
            stack[sp++] = base;
            w.w++; w.n--;
        } else if (w.n && di_eq(w.w[0], ")")) {
            if (sp) base = stack[--sp];
            w.w++; w.n--;
        }
        if (x->no_judge) pr_bind(x, w);
        const char *verb = pr_verb(x, w, &args), *here = base;
        size_t lead = w.n >= args.n ? w.n - args.n : (2 * w.n > args.n ? 2 * w.n - args.n : 0);
        for (size_t i = 0; i < w.n; i++)
            if ((i < lead && di_eq(w.w[i], "-C")) || pr_starts(w.w[i], "--chdir")) here = NULL;
        if (di_eq(verb, "popd") || di_eq(verb, "pop-location")) { if (pp) base = pushed[--pp]; continue; }
        if (dg_in(verb, pr_cd)) {
            if (di_eq(verb, "pushd") || di_eq(verb, "push-location")) {
                pushed[pp++] = base;
            }
            const char *dest = args.n ? "-" : "~";
            for (size_t i = 0; i < args.n; i++)
                if (!(args.w[i][0] == '-' && args.w[i][1]) && !di_eq_ci(args.w[i], "/d")) { dest = args.w[i]; break; }
            const char *raw = pr_expand_home(x, dest);
            if (x->no_judge) {
                const char *told = pr_filled(x, dest);
                if (told) raw = told;
                x->lost = !told;
            }
            char c[PR_PATH];
            base = di_eq(raw, "-") || strpbrk(raw, "$%`*?") || !pr_canonical(raw, base, c) ? NULL : pr_dup(x, c, strlen(c));
            continue;
        }
        if (dg_in(verb, pr_shells) || dg_in(verb, pr_ps_hosts)) {
            const char *nested = depth < PR_MAX_DEPTH ? pr_read_again(x, pr_nested(x, verb, args)) : NULL;
            size_t held = x->nreads;
            if (nested && *nested && !closed && !x->remote && pr_heads_a_shell(w)) {
                char *text = pr_dup(x, nested, strlen(nested));
                if (!text) return 0;
                pr_as_judged(text);
                pr_guard_reads(x, text, &x->reads[x->nreads++]);
            }
            if (nested && *nested && pr_walk(x, nested, here, depth + 1)) return 1;
            x->nreads = held;
            continue;
        }
        pr_words_t ops = { NULL, 0 };
        if (x->finds) {
            if (di_eq(verb, "find")) pr_find_starts(x, args, segs + s + 1, ns - s - 1, &ops);
        } else if ((!di_eq(verb, "rm") && !di_eq(verb, "remove-item") && !di_eq(verb, "ri") && !dg_in(verb, pr_switch_verbs)) ||
                   !pr_operands(x, verb, args, &ops)) {
            continue;
        }
        if (x->no_judge) {
            int piped = !ops.n && !di_eq(verb, "rm");
            for (size_t i = 0; i < w.n && i < lead; i++) piped |= di_eq(pr_base(w.w[i]), "xargs");
            if (piped) return pr_unverified(x);
            for (size_t i = 0; i < ops.n && !x->failed; i++) {
                const char *told = pr_filled(x, ops.w[i]);
                if (!told || (x->lost && !here && !pr_sep(told[0]) && told[1] != ':')) return !x->failed && pr_unverified(x);
                ops.w[i] = told;
            }
        }
        for (size_t i = 0; i < ops.n && !x->failed; i++) {
            pr_block_t *mark = x->blocks;
            size_t used = x->used;
            int known = x->roots_known, listed = x->places_known;
            size_t reals = x->nreal, seen = x->no_git.n;
            if (pr_refuse_operand(x, ops.w[i], here)) return !x->failed;
            if (known == x->roots_known && listed == x->places_known && reals == x->nreal && seen == x->no_git.n)
                pr_release(x, mark, used);
        }
    }
    return 0;
}

/* `_DELETE_WORD_RE`, the engine's own word gate. */
static int pr_delete_word(const char *t) {
    static const char *const verbs[] = { "remove-item", "ri", "rd", "rmdir", "del", "erase", NULL };
    for (const char *p = t; *p; p++) {
        if (p != t && pr_word(p[-1])) continue;
        if (pr_starts(p, "rm") && !pr_word(p[2])) return 1;
        for (const char *const *v = verbs; *v; v++) if (pr_starts_ci(p, *v) && !pr_word(p[strlen(*v)])) return 1;
    }
    return 0;
}

/* `_HERE_STRING_BODY_RE`, in place: a PowerShell here-string body is data. */
static void pr_drop_here_strings(char *text) {
    for (char *p = text; (p = strchr(p, '@')) != NULL; p++) {
        if ((p[1] != '"' && p[1] != '\'') || !(p[2] == '\n' || (p[2] == '\r' && p[3] == '\n'))) continue;
        char end[4] = { '\n', p[1], '@', '\0' };
        char *e = strstr(p + (p[2] == '\r' ? 4 : 3), end);
        if (!e) continue;
        *p = ' ';
        memmove(p + 1, e + 3, strlen(e + 3) + 1);
    }
}

enum { PR_ASK_DELETE, PR_ASK_FIND, PR_ASK_UNJUDGED, PR_ASK_NO_JUDGE };
static int pr_protected(const char *cmd, size_t len, const char *cwd, char *reason, size_t rcap, int ask) {
    int finds = ask == PR_ASK_FIND;
    if (len > PR_MAX_COMMAND || memchr(cmd, '\0', len)) return 0;
    pr_ctx_t x;
    memset(&x, 0, sizeof x);
    x.cwd = cwd && *cwd ? cwd : NULL;
    x.reason = reason;
    x.rcap = rcap;
    x.finds = finds;
    x.unjudged = ask == PR_ASK_UNJUDGED;
    x.no_judge = ask == PR_ASK_NO_JUDGE;
    x.walk_left = PR_WALK_MS;
    char *text = pr_dup(&x, cmd, len), base[PR_PATH];
    int r = 0;
    if (text) pr_as_judged(text);
    if (text && (finds || pr_delete_word(text))) {
        pr_look_around(&x);
        if (!x.failed) pr_guard_reads(&x, text, &x.reads[x.nreads++]);
        pr_drop_here_strings(text);
        if (!x.failed) r = pr_walk(&x, text, x.cwd && pr_canonical(x.cwd, NULL, base) ? base : NULL, 0);
    }
    pr_release(&x, NULL, 0);
    if (!r && reason && rcap) reason[0] = '\0';
    return r;
}

/* `_SSH_RE`: the word `ssh` in `[s, s + n)`. */
static int pr_ssh_word(const char *s, size_t n) {
    for (size_t i = 0; i + 3 <= n; i++)
        if (dg_ieq(s + i, "ssh", 3) && (!i || !pr_word(s[i - 1])) && (i + 3 == n || !pr_word(s[i + 3]))) return 1;
    return 0;
}

/* `_HEREDOC_RE` of `remote_rm_target` on one line: the closing word in `tag`, `tabs` for `<<-`. */
static int pr_heredoc_opens(const char *line, size_t n, pr_span_t *tag, int *tabs) {
    for (size_t i = 0; i + 2 < n; i++) {
        if (line[i] != '<' || line[i + 1] != '<' || (i && line[i - 1] == '<')) continue;
        for (int dash = line[i + 2] == '-'; dash >= 0; dash--) {
            size_t j = i + 2 + (size_t)dash;
            while (j < n && (line[j] == ' ' || line[j] == '\t')) j++;
            size_t from = j;
            if (j < n && (line[j] == '\'' || line[j] == '"')) {
                const char *e = (const char *)memchr(line + j + 1, line[j], n - j - 1);
                if (!e) continue;
                from = j + 1;
                j = (size_t)(e - line);
            } else {
                while (j < n && (pr_word(line[j]) || strchr(".+-", line[j]))) j++;
                if (j == from) continue;
            }
            *tag = (pr_span_t){ line + from, j - from };
            *tabs = dash;
            return 1;
        }
    }
    return 0;
}

/* `_heredocs`: `cmd` without its heredoc bodies; `docs` gets the line that opens each and its body. */
static const char *pr_heredocs(pr_ctx_t *x, const char *cmd, pr_words_t *docs) {
    char *kept = pr_alloc(x, strlen(cmd)), *w = kept;
    if (!kept) return "";
    for (const char *line = cmd; line;) {
        size_t n = strcspn(line, "\n");
        const char *next = line[n] ? line + n + 1 : NULL;
        pr_span_t tag = { NULL, 0 };
        int tabs = 0;
        if (w != kept || line != cmd) *w++ = '\n';
        memcpy(w, line, n);
        w += n;
        for (const char *end = pr_heredoc_opens(line, n, &tag, &tabs) ? next : NULL; end;) {
            size_t k = strcspn(end, "\n"), s = 0;
            while (tabs && s < k && end[s] == '\t') s++;
            const char *after = end[k] ? end + k + 1 : NULL;
            if (k - s == tag.n && memcmp(end + s, tag.s, tag.n) == 0) {
                pr_push(x, docs, pr_dup(x, line, n));
                pr_push(x, docs, pr_dup(x, next, end > next ? (size_t)(end - next) - 1 : 0));
                next = after;
                break;
            }
            end = after;
        }
        line = next;
    }
    *w = '\0';
    return x->failed ? "" : kept;
}

typedef struct { const char *names; pr_words_t words; const char *script; } pr_ssh_t;

/* `_ssh`: 0 when `args` name no host. */
static int pr_ssh(pr_ctx_t *x, pr_words_t args, pr_ssh_t *out) {
    pr_words_t words = { NULL, 0 };
    const char *host = NULL;
    char *address = NULL;
    size_t i;
    memset(out, 0, sizeof *out);
    for (i = 0; i < args.n; i++) {
        const char *w = args.w[i], *r = w;
        size_t n = strlen(w);
        while (*r >= '0' && *r <= '9') r++;
        if (pr_starts(w, "<<<")) out->script = w[3] ? w + 3 : i + 1 < args.n ? args.w[++i] : "";
        else if (*r == '<' || *r == '>') i += w[n - 1] == '>' || w[n - 1] == '<' || (n >= 3 && di_eq(w + n - 3, "<<-"));
        else pr_push(x, &words, w);
    }
    for (i = 0; i < words.n; i++) {
        const char *w = words.w[i];
        if (di_eq(w, "--")) {
            i++;
            if (!host && i < words.n) host = words.w[i++];
            break;
        }
        if (w[0] == '-' && w[1]) {
            size_t at = 1 + strcspn(w + 1, "BbcDEeFIiJLlmOoPpQRSWw");
            const char *v = !w[at] ? "" : w[at + 1] ? w + at + 1 : i + 1 < words.n ? words.w[i + 1] : "";
            if (w[at] == 'o' && !address && pr_starts_ci(v, "hostname") && (v[8] == '=' || v[8] == ' ')) {
                v += 9;
                while (pr_ws(*v)) v++;
                size_t k = strcspn(v, " \t\r\n\f\v");
                if (k) address = pr_dup(x, v, k);
            }
            i += w[at] && !w[at + 1];
        } else if (!host) host = w;
        else break;
    }
    if (!host || !*host || x->failed) return 0;
    out->words.w = words.w + (i < words.n ? i : words.n);
    out->words.n = i < words.n ? words.n - i : 0;
    if (pr_starts(host, "ssh://")) host += 6;
    if (strrchr(host, '@')) host = strrchr(host, '@') + 1;
    /* `:\d+/?$` */
    size_t n = strlen(host), e = n && host[n - 1] == '/' ? n - 1 : n, d = e;
    while (d && host[d - 1] >= '0' && host[d - 1] <= '9') d--;
    if (d < e && d && host[d - 1] == ':') n = d - 1;
    const char *both[2] = { pr_dup(x, host, n), address };
    char *names = both[0] ? pr_dup(x, pr_join(x, both, address ? 2 : 1), n + (address ? strlen(address) + 1 : 0)) : NULL;
    if (!names || x->failed) return 0;
    pr_lower(names);
    out->names = names;
    return 1;
}

static size_t pr_read_segments(pr_ctx_t *x, const char *text, pr_words_t **segs) {
    size_t n = 0;
    if (!pr_segments(x, text, 1, segs, &n)) pr_segments(x, text, 0, segs, &n);
    return x->failed ? 0 : n;
}

/* `_reads_script`. */
static int pr_reads_script(pr_ctx_t *x, pr_words_t words) {
    if (!words.n) return 1;
    pr_words_t *segs = NULL;
    const char *text = pr_join(x, words.w, words.n);
    size_t n = text ? pr_read_segments(x, text, &segs) : 0;
    for (size_t s = 0; s < n; s++) {
        pr_words_t args = { NULL, 0 };
        const char *verb = pr_verb(x, segs[s], &args);
        int ps = dg_in(verb, pr_ps_hosts), stdin_flag = 0, file = 0, options = 1;
        if (!ps && !dg_in(verb, pr_shells)) continue;
        const char *nested = pr_nested(x, verb, args);
        for (size_t i = 0; i < args.n; i++) {
            stdin_flag |= di_eq(args.w[i], "-s");
            file |= di_eq_ci(args.w[i], "-file");
            options &= args.w[i][0] == '-';
        }
        int none = !nested || !*nested;
        if (ps ? (none || di_eq(nested, "-")) && !file : stdin_flag || (options && none)) return 1;
    }
    return 0;
}

/* `_PIPED_RE`. */
static int pr_piped_to_ssh(const char *t) {
    for (const char *bar = t; (bar = strchr(bar, '|')) != NULL; bar++) {
        if (bar != t && bar[-1] == '|') continue;
        const char *p = bar + 1;
        if (*p == '&') p++;
        for (;;) {
            while (pr_ws(*p)) p++;
            size_t n = 0;
            while (p[n] && !pr_ws(p[n])) n++;
            for (size_t i = 0; i + 3 <= n; i++)
                if ((!i || pr_sep(p[i - 1])) && dg_ieq(p + i, "ssh", 3) && !pr_word(p[i + 3])) return 1;
            size_t k = 0;
            while (pr_word(p[k])) k++;
            if (!k || k != n || !p[n]) break;
            p += n;
        }
    }
    return 0;
}

static int pr_ssh_find(pr_ctx_t *x, const char *cmd, int depth);

/* `_on_the_other_box`: `words` and, on a line of its own, `script`, as `names` runs them. */
static int pr_ssh_there(pr_ctx_t *x, const char *names, pr_words_t words, const char *script, int depth) {
    const char *sent = pr_join(x, words.w, words.n);
    char *text = sent ? pr_alloc(x, strlen(sent) + strlen(script) + 1) : NULL, *w = text, base[PR_PATH];
    if (!text) return 0;
    for (const char *r = sent; *r; r++) *w++ = *r;
    if (*script) *w++ = '\n';
    for (const char *r = script; *r; r++) *w++ = *r;
    *w = '\0';
    w = text;
    for (const char *r = text; *r; r++) if (r[0] != '\\' || (r[1] != '$' && r[1] != '~')) *w++ = *r;
    *w = '\0';
    if (pr_ssh_find(x, text, depth + 1)) return 1;
    pr_as_judged(text);
    int asks[2] = { pr_delete_word(text), dg_has(text, strlen(text), "find") }, r = 0;
    if (x->failed || (!asks[0] && !asks[1])) return 0;
    if (!x->guard_home) pr_look_around(x);
    if (!x->failed && !x->roots_known) x->roots_known = pr_registered_roots(x);
    if (x->failed) return 0;
    pr_drop_here_strings(text);
    if (!*x->home[0] || !pr_canonical(x->home[0], NULL, base)) snprintf(base, sizeof base, "/home/unknown");
    const char *outer = x->remote;
    x->remote = names;
    for (int finds = 0; finds < 2 && !r; finds++) {
        x->finds = finds;
        if (asks[finds]) r = pr_walk(x, text, base, 0);
    }
    x->finds = 0;
    x->remote = outer;
    return r;
}

/* `_find`. */
static int pr_ssh_find(pr_ctx_t *x, const char *cmd, int depth) {
    if (depth > PR_MAX_DEPTH || x->failed || !pr_ssh_word(cmd, strlen(cmd))) return 0;
    pr_words_t docs = { NULL, 0 }, *segs = NULL, before = { NULL, 0 };
    pr_ssh_t to;
    const char *text = pr_heredocs(x, cmd, &docs);
    for (size_t i = 0; i + 1 < docs.n && !x->failed; i += 2) {
        size_t n = pr_read_segments(x, docs.w[i], &segs);
        for (size_t s = 0; s < n && !x->failed; s++) {
            pr_words_t args = { NULL, 0 };
            if (di_eq(pr_verb(x, segs[s], &args), "ssh") && pr_ssh(x, args, &to) && pr_reads_script(x, to.words) &&
                pr_ssh_there(x, to.names, to.words, docs.w[i + 1], depth)) return 1;
        }
    }
    size_t n = pr_read_segments(x, text, &segs);
    for (size_t s = 0; s < n && !x->failed; s++) {
        pr_words_t w = segs[s], args = { NULL, 0 };
        if (!w.n) continue;
        if (di_eq(w.w[0], "(") || di_eq(w.w[0], ")")) { w.w++; w.n--; }
        const char *verb = pr_verb(x, w, &args);
        if (dg_in(verb, pr_shells) || dg_in(verb, pr_ps_hosts)) {
            const char *nested = pr_nested(x, verb, args);
            if (nested && pr_ssh_find(x, nested, depth + 1)) return 1;
        } else if (di_eq(verb, "ssh") && pr_ssh(x, args, &to)) {
            const char *script = to.script;
            if (!script && before.n && pr_piped_to_ssh(text)) script = pr_join(x, before.w, before.n);
            if (!script || !*script || !pr_reads_script(x, to.words)) script = "";
            if (pr_ssh_there(x, to.names, to.words, script, depth)) return 1;
        }
        before = di_eq(verb, "echo") || di_eq(verb, "printf") ? args : (pr_words_t){ NULL, 0 };
    }
    return 0;
}

/* `remote_refusal`. */
static int pr_ssh_deny(const char *cmd, size_t len, char *reason, size_t rcap) {
    if (len > PR_MAX_COMMAND || !pr_ssh_word(cmd, len) || memchr(cmd, '\0', len)) return 0;
    pr_ctx_t x;
    memset(&x, 0, sizeof x);
    x.reason = reason;
    x.rcap = rcap;
    char *text = pr_dup(&x, cmd, len);
    if (text) pr_join_lines(text);
    int r = text && pr_ssh_find(&x, text, 0) && !x.failed;
    pr_release(&x, NULL, 0);
    if (!r && reason && rcap) reason[0] = '\0';
    return r;
}

/* `refusal`. */
static int pr_delete_deny(const char *cmd, size_t len, const char *cwd, char *reason, size_t rcap) {
    return pr_ssh_deny(cmd, len, reason, rcap) || pr_protected(cmd, len, cwd, reason, rcap, PR_ASK_DELETE);
}

/* `find_refusal`. */
static int pr_find_deny(const char *cmd, size_t len, const char *cwd, char *reason, size_t rcap) {
    return pr_protected(cmd, len, cwd, reason, rcap, PR_ASK_FIND);
}

/* Commands that destroy uncommitted work, for a call the engine took and never judged in time: the C twin of
 * coordinator_core/hooks/_unjudged_work_loss.py `form_of`. Only a guard can see what is uncommitted, and asking
 * again gets a real answer.
 * external-constraint: DR-402 lets a call proceed without a verdict except where a guard against unrecoverable
 * loss says so at its own site; this is that site, for the forms `wl_git` names and `WL_DELETE`
 * (state/apm-rulings/2026-12-23-git-reset-clean-without-verdict.md and
 * 2026-12-24-forced-checkout-without-verdict.md, 2026-12-24-recursive-delete-late-answer.md). Kept apart from
 * `door_irreversible_command_shapes`, which also denies with the engine down. */
enum { WL_HARD = 1, WL_FORCE = 2, WL_DRY = 4, WL_STAGED = 8, WL_WORKTREE = 16, WL_WHOLE = 32, WL_DISCARD = 64,
       WL_DASHES = 128 };

/* `_substituted`: the commands run inside `$(...)` or, in a POSIX shell, backticks. */
static void wl_substituted(pr_ctx_t *x, const char *t, int ps, pr_words_t *out) {
    size_t n = strlen(t);
    char escape = ps ? '`' : '\\', quote = 0;
    for (size_t i = 0; i < n && !x->failed; i++) {
        char c = t[i];
        if (quote == '\'') {
            if (c == '\'') quote = 0;
        } else if (c == escape) {
            i++;
        } else if (c == '`' || (c == '$' && t[i + 1] == '(')) {
            size_t from = i + (c == '`' ? 1 : 2), end = from;
            if (c == '`') {
                const char *e = strchr(t + from, '`');
                if (!e) return;
                end = (size_t)(e - t);
            } else {
                int depth = 1;
                char q = 0;
                for (; end < n; end++) {
                    char d = t[end];
                    if (d == '\\' && q != '\'') end++;
                    else if (q) { if (d == q) q = 0; }
                    else if (d == '"' || d == '\'') q = d;
                    else if (d == '(') depth++;
                    else if (d == ')' && !--depth) break;
                }
                if (end > n) end = n;
            }
            pr_push(x, out, pr_dup(x, t + from, end - from));
            i = end;
        } else if (c == '"') {
            quote = quote ? 0 : c;
        } else if (c == '\'' && !quote) {
            quote = c;
        } else if (c == '#' && !quote && (i == 0 || strchr(" \t\n;&|(", t[i - 1]))) {
            const char *e = strchr(t + i, '\n');
            if (!e) return;
            i = (size_t)(e - t);
        }
    }
}

/* A PowerShell here-string body is data; a backtick before a line end continues the line. In place. */
static void wl_powershell_text(char *t) {
    for (char *p = t; (p = strchr(p, '@')) != NULL; p++) {
        if (p[1] != '"' && p[1] != '\'') continue;
        char *b = p + 2 + strspn(p + 2, " \t"), end[4] = { '\n', p[1], '@', '\0' };
        if (*b == '\r') b++;
        char *e = *b == '\n' ? strstr(b + 1, end) : NULL;
        if (!e) continue;
        p[0] = p[1] = '\'';
        memmove(p + 2, e + 3, strlen(e + 3) + 1);
        p++;
    }
    char *w = t;
    for (const char *r = t; *r; r++) {
        if (r[0] == '`' && (r[1] == '\n' || (r[1] == '\r' && r[2] == '\n'))) { r += r[1] == '\r' ? 2 : 1; *w++ = ' '; }
        else if (r[0] == '`' && r[1] == '"') r++;
        else *w++ = *r;
    }
    *w = '\0';
}

/* git also takes an unambiguous start of a long option. */
static int wl_long(const char *t, size_t n, const char *name) {
    return n > 2 && n <= strlen(name) && memcmp(t, name, n) == 0;
}

/* `_flags` and `_has`: the options and the whole-tree operand given to a git subcommand; the letters of `valued`
 * take a value. */
static int wl_flags(pr_words_t a, const char *valued) {
    int got = 0, value = 0, words_only = 0;
    for (size_t i = 0; i < a.n; i++) {
        const char *t = a.w[i];
        if (value) { value = 0; continue; }
        if (!words_only && di_eq(t, "--")) { words_only = 1; got |= WL_DASHES; continue; }
        if (words_only || t[0] != '-') {
            if (t[0] == '.' && t[1 + strspn(t + 1, "/\\")] == '\0') got |= WL_WHOLE;
            continue;
        }
        size_t n = strcspn(t, ">");
        if (n > 1 && t[1] == '-') {
            size_t l = strcspn(t, "=>");
            if (wl_long(t, l, "--hard")) got |= WL_HARD;
            if (wl_long(t, l, "--force")) got |= WL_FORCE;
            if (wl_long(t, l, "--dry-run")) got |= WL_DRY;
            if (wl_long(t, l, "--staged")) got |= WL_STAGED;
            if (wl_long(t, l, "--worktree")) got |= WL_WORKTREE;
            if (wl_long(t, l, "--discard-changes")) got |= WL_DISCARD;
            value = strchr(valued, 'e') && n > 3 && n <= 9 && memcmp("--exclude", t, n) == 0;
            continue;
        }
        for (size_t k = 1; k < n; k++) {
            if (t[k] == 'f') got |= WL_FORCE;
            else if (t[k] == 'n') got |= WL_DRY;
            else if (t[k] == 'S') got |= WL_STAGED;
            else if (t[k] == 'W') got |= WL_WORKTREE;
            else if (strchr(valued, t[k])) { value = k + 1 == n; break; }
        }
    }
    return got;
}

/* Where git's subcommand stands in `a`; `a.n` when there is none. */
static size_t wl_git_sub(pr_words_t a) {
    static const char *const valued[] = {
        "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--super-prefix", "--config-env", NULL };
    size_t i = 0;
    while (i < a.n && a.w[i][0] == '-') i += dg_in(a.w[i], valued) ? 2 : 1;
    return i < a.n ? i : a.n;
}

/* A program known only when the line runs, with `push` and a sign of force behind it. */
static int cl_may_push(const char *verb, pr_words_t a) {
    static const char *const starters[] = { "start-process", "saps", "start", "iex", "invoke-expression", NULL };
    int push = di_eq(verb, "push"), force = 0; /* `$(which git) push`: the words behind the bracket stand alone */
    if (!push && !strpbrk(verb, "$`%*?") && !dg_in(verb, starters)) return 0;
    for (size_t i = 0; i < a.n; i++) {
        for (const char *t = a.w[i]; *t;) {
            t += strspn(t, " \t,'\"@()");
            size_t n = strcspn(t, " \t,'\"@()");
            push |= n == 4 && memcmp(t, "push", 4) == 0;
            force |= (n > 1 && t[0] == '+') || (n > 3 && (pr_starts(t, "--force") || pr_starts(t, "--delete") || pr_starts(t, "--mirror"))) ||
                     (n > 1 && t[0] == '-' && t[1] != '-' && memchr(t, 'f', n)) || (n == 2 && pr_starts(t, "-d"));
            t += n;
        }
    }
    return push && force;
}

/* A row of `door_irreversible_command_shapes` in any spelling, or NULL. */
static const char *cl_form(const char *verb, pr_words_t a) {
    if (cl_may_push(verb, a)) return "git push";
    if (di_eq(verb, "git")) {
        size_t i = wl_git_sub(a);
        for (size_t k = 0; k < i && k < a.n; k++)
            if (pr_starts(a.w[k], "alias.") && strstr(a.w[k], "push")) return "git push";
        if (i < a.n && di_eq(a.w[i], "$push")) return "git push"; /* `$'push'` */
        if (i >= a.n) return NULL;
        size_t l = strcspn(a.w[i], "<>");
        if (l == 4 && memcmp(a.w[i], "push", 4) == 0) return "git push";
        if (di_eq(a.w[i], "branch")) {
            int gone = 0, force = 0;
            for (size_t k = i + 1; k < a.n && !di_eq(a.w[k], "--"); k++) {
                const char *t = a.w[k];
                if (t[0] != '-') continue;
                if (t[1] == '-') {
                    gone |= wl_long(t, strlen(t), "--delete");
                    force |= wl_long(t, strlen(t), "--force") && strlen(t) > 4;
                    continue;
                }
                if (strchr(t, 'D')) return "git branch -D";
                gone |= strchr(t, 'd') != NULL;
                force |= strchr(t, 'f') != NULL;
            }
            return gone && force ? "git branch -D" : NULL;
        }
        if (di_eq(a.w[i], "stash")) {
            for (i++; i < a.n && a.w[i][0] == '-'; i++) {}
            if (i < a.n && di_eq(a.w[i], "drop")) return "git stash drop";
            if (i < a.n && di_eq(a.w[i], "clear")) return "git stash clear";
        }
        return NULL;
    }
    int gh = di_eq(verb, "gh");
    if (!gh && !di_eq(verb, "p4")) return NULL;
    static const char *const gh_valued[] = { "-R", "--repo", "--hostname", NULL };
    static const char *const p4_valued[] = {
        "-b", "-c", "-C", "-d", "-H", "-l", "-L", "-p", "-P", "-Q", "-r", "-u", "-v", "-x", "-z", "-Z", NULL };
    const char *word[2] = { "", "" };
    for (size_t i = 0, n = 0; i < a.n && n < 2; i++) {
        if (a.w[i][0] != '-') word[n++] = a.w[i];
        else if (dg_in(a.w[i], gh ? gh_valued : p4_valued)) i++;
    }
    if (gh) {
        if (di_eq_ci(word[0], "pr") && di_eq_ci(word[1], "merge")) return "gh pr merge";
        return di_eq_ci(word[0], "release") && di_eq_ci(word[1], "create") ? "gh release create" : NULL;
    }
    return di_eq_ci(word[0], "submit") ? "p4 submit" : di_eq_ci(word[0], "shelve") ? "p4 shelve" : NULL;
}

/* The name of the form `git <a>` is, or NULL. */
static const char *wl_git(const char *verb, pr_words_t a) {
    if (!di_eq(verb, "git")) return NULL;
    size_t i = wl_git_sub(a);
    if (i >= a.n) return NULL;
    const char *sub = a.w[i];
    pr_words_t rest = { a.w + i + 1, a.n - i - 1 };
    if (di_eq(sub, "reset")) return wl_flags(rest, "") & WL_HARD ? "git reset --hard" : NULL;
    if (di_eq(sub, "clean")) return (wl_flags(rest, "e") & (WL_FORCE | WL_DRY)) == WL_FORCE ? "git clean -f" : NULL;
    if (di_eq(sub, "switch")) return wl_flags(rest, "cC") & (WL_FORCE | WL_DISCARD) ? "git switch -f" : NULL;
    if (di_eq(sub, "checkout")) {
        int got = wl_flags(rest, "bB");
        if (got & WL_WHOLE) return "git checkout -- .";
        return (got & (WL_FORCE | WL_DASHES)) == WL_FORCE ? "git checkout -f" : NULL; /* `-- <paths>` is scoped */
    }
    if (di_eq(sub, "restore")) {
        int got = wl_flags(rest, "s");
        return (got & WL_WHOLE) && (!(got & WL_STAGED) || (got & WL_WORKTREE)) ? "git restore ." : NULL;
    }
    return NULL;
}

typedef const char *(*wl_form_fn)(const char *verb, pr_words_t args);
static const char *const cl_skipped[] = { ")", "(", "until", "coproc", "function", NULL };
static const char *const cl_runs_text[] = { "ssh", "su", "trap", "watch", "script", NULL };

/* `commands` and `form_of`: the first form found ends the walk. */
static void wl_walk(pr_ctx_t *x, const char *cmd, int ps, int depth, wl_form_fn form_of, const char **form) {
    if (strlen(cmd) > PR_MAX_COMMAND) return;
    char *text = pr_dup(x, cmd, strlen(cmd));
    if (!text) return;
    if (ps) wl_powershell_text(text);
    pr_as_judged(text);
    if (depth < 4) {
        pr_words_t inner = { NULL, 0 };
        wl_substituted(x, text, ps, &inner);
        for (size_t i = 0; i < inner.n && !*form && !x->failed; i++) wl_walk(x, inner.w[i], ps, depth + 1, form_of, form);
    }
    pr_words_t *segs = NULL;
    size_t ns = 0;
    if (!pr_segments(x, text, 1, &segs, &ns)) pr_segments(x, text, 0, &segs, &ns);
    for (size_t s = 0; s < ns && !*form && !x->failed; s++) {
        pr_words_t args = { NULL, 0 }, seg = segs[s];
        /* Not for the work-loss forms: their twin in Python reads no further than this. */
        const pr_words_t *last = s ? &segs[s - 1] : NULL;
        const char *cut = form_of == cl_form && last && last->n ? last->w[last->n - 1] : "";
        /* `2>&1 git push`: the reader ends a segment at the `&`. */
        if (*cut && cut[strlen(cut) - 1] == '>' && seg.n && strspn(seg.w[0], "0123456789-") == strlen(seg.w[0])) { seg.w++; seg.n--; }
        while (form_of == cl_form && seg.n) {
            const char *r = seg.w[0] + strspn(seg.w[0], "0123456789&");
            size_t skip = dg_in(seg.w[0], cl_skipped) || *r == '<' || *r == '>';
            if (!skip) break;
            if (di_eq(seg.w[0], "function") && seg.n > 1) skip = 2;
            if ((*r == '<' || *r == '>') && r[strspn(r, "<>&|")] == '\0' && seg.n > 1) skip = 2;
            seg.w += skip;
            seg.n -= skip;
        }
        const char *verb = pr_verb(x, seg, &args);
        int host = dg_in(verb, pr_ps_hosts);
        const char *nested = depth < 4 && (host || dg_in(verb, pr_shells)) ? pr_nested(x, verb, args) : NULL;
        if (nested) wl_walk(x, nested, host, depth + 1, form_of, form);
        if (!*form) *form = form_of(verb, args);
        if (form_of != cl_form || nested || depth >= 4) continue;
        /* Texts that this program, or a shell fed by a pipe, runs. */
        int shell = host || dg_in(verb, pr_shells);
        for (int of = 0; of < 2 && (shell || (!of && dg_in(verb, cl_runs_text))); of++) {
            const pr_words_t *from = of ? last : &args;
            for (size_t i = 0; from && i < from->n && !*form && !x->failed; i++)
                if (strpbrk(from->w[i], " \t\n")) wl_walk(x, from->w[i], host, depth + 1, form_of, form);
        }
        for (size_t i = 0; di_eq(verb, "find") && i < args.n && !*form; i++) {
            if (!pr_starts(args.w[i], "-exec") && !pr_starts(args.w[i], "-ok")) continue;
            pr_words_t rest = { args.w + i + 1, args.n - i - 1 }, own = { NULL, 0 };
            const char *run = pr_verb(x, rest, &own);
            *form = form_of(run, own);
        }
    }
}

/* For a command that is too long to read: whether it names a program and a verb of the closed list at all. */
static int cl_names_a_form(const char *cmd, size_t len) {
    for (size_t s = 0; s < DI_SHAPES_COUNT; s++) {
        const door_irreversible_shape_t *row = &door_irreversible_command_shapes[s];
        const char *sub = di_eq(row->sub, "-D") ? "-d" : row->sub;
        if (dg_has(cmd, len, row->tool) && dg_has(cmd, len, row->verb) && dg_has(cmd, len, sub)) return 1;
    }
    return 0;
}

static int cl_command_is_irreversible(const char *cmd, size_t len, int ps) {
    if (!(dg_has(cmd, len, "git") || dg_has(cmd, len, "gh") || dg_has(cmd, len, "p4") || dg_has(cmd, len, "push"))) return 0;
    if (len > PR_MAX_COMMAND || memchr(cmd, '\0', len)) return cl_names_a_form(cmd, len);
    const char *name = NULL;
    pr_ctx_t x;
    memset(&x, 0, sizeof x);
    char *copy = pr_dup(&x, cmd, len);
    if (copy) wl_walk(&x, copy, ps, 0, cl_form, &name);
    int unread = x.failed;
    pr_release(&x, NULL, 0);
    return name != NULL || (unread && cl_names_a_form(cmd, len));
}

typedef struct {
    const char *name;
    di_seg_fn match;
    int ps_dialect;
    const char *needle;
    const char *needle2;
    const char *override_env;
    const char *reason;
    /* A whole-command judge that writes its own reason; `match` and `reason` are then NULL. */
    int (*judge)(const char *cmd, size_t len, const char *cwd, char *reason, size_t rcap);
} door_native_guard_row_t;

static const door_native_guard_row_t door_native_guard_rows[] = {
    { "block-empty-source-push", dg_push_deny, 0, "push", NULL, "COORDINATOR_OVERRIDE_PUSH_DELETE",
      "BLOCKED by block-empty-source-push: `git push` can delete a remote ref (--delete, an empty or "
      "unresolved source). Push an explicit 40-char sha or branch name.", NULL },
    { "block-worktree-creation", dg_worktree_deny, 1, "worktree", NULL, NULL,
      "BLOCKED by block-worktree-creation: git worktree creation is banned fleet-wide. "
      "Use `git worktree list`, `remove` or `prune`.", NULL },
    { "guard-uncapped-pytest-plugin", dg_pytest_deny, 0, "pytest", "py.test", NULL,
      "BLOCKED by guard-uncapped-pytest-plugin: `pytest -p` loads an ad-hoc plugin with no process cap. "
      "Use `scoped-pytest --allow <target> -- <pytest args>`.", NULL },
    /* DR-402's exclusion (unrecoverable loss), limited to the protected targets of `pr_judge`. */
    { "destructive-rm", NULL, 1, "-", "/s", "COORDINATOR_ALLOW_RM", NULL, pr_delete_deny },
    /* The same loss by another command; the engine refuses every `find` from these places. */
    { "runaway-find", NULL, 1, "find", NULL, "COORDINATOR_ALLOW_FIND_ROOT", NULL, pr_find_deny },
};

static int dg_override_set(const char *env_s, const char *env_e, const char *name) {
    if (!env_s) {
        const char *v = dc_getenv(name);
        return v && di_eq(v, "1");
    }
    buf_t key;
    if (!buf_init(&key, 48)) return 0;
    cursor_t c = { env_s + 1, env_e };
    const char *vs, *ve;
    int set = 0;
    while (pc_obj_next(&c, &key, &vs, &ve) == 1)
        if (pc_key_is(&key, name) && ve - vs == 3 && vs[0] == '"' && vs[1] == '1') set = 1;
    free(key.data);
    return set;
}

#define WL_DELETE "recursive delete"

/* `_loss` and `_said`: 1 refused with `text` for `why`, 2 allowed by an override and counted, 0 no such command; `form`
 * receives its name. */
static int wl_judge(const char *cmd, size_t len, int ps, const char *env_s, const char *env_e, const char *cwd, int why,
                    char *form, size_t cap, char *text, size_t tcap) {
    if (len > PR_MAX_COMMAND || memchr(cmd, '\0', len)) return 0;
    int lost = why == DOOR_NO_VERDICT_WORKER_LOST;
    const char *name = NULL;
    if (dg_has(cmd, len, "git")) {
        pr_ctx_t x;
        memset(&x, 0, sizeof x);
        char *copy = pr_dup(&x, cmd, len);
        if (copy) wl_walk(&x, copy, ps, 0, wl_git, &name);
        if (x.failed) name = NULL;
        pr_release(&x, NULL, 0);
    }
    if (name) {
        if (form && cap) snprintf(form, cap, "%s", name);
        if (why == DOOR_NO_VERDICT_PROGRAM_LOST) return 2;
        int off = di_eq(name, "git clean -f")
                      ? dg_override_set(env_s, env_e, "COORDINATOR_OVERRIDE_GIT_CLEAN")
                      : dg_override_set(env_s, env_e, "COORDINATOR_OVERRIDE_GIT_REVERT") ||
                            (di_eq(name, "git reset --hard") && dg_override_set(env_s, env_e, "COORDINATOR_ALLOW_ORPHAN"));
        if (!off) {
            if (text && tcap) snprintf(text, tcap, "%s", lost ? DOOR_WORK_LOSS_WORKER_LOST : DOOR_WORK_LOSS_REFUSAL);
            return 1;
        }
    }
    if (why == DOOR_NO_VERDICT_PROGRAM_LOST) return 0;
    char target[320];
    if (!pr_protected(cmd, len, cwd, target, sizeof target, PR_ASK_UNJUDGED)) return name ? 2 : 0;
    int off = dg_override_set(env_s, env_e, "COORDINATOR_ALLOW_RM");
    if ((!off || !name) && form && cap) snprintf(form, cap, "%s", WL_DELETE);
    if (off) return 2;
    int bare = target[0] == 'b'; /* set by `pr_refuse_operand`, before the operand */
    if (text && tcap)
        snprintf(text, tcap, bare ? (lost ? DOOR_BARE_WORKER_LOST : DOOR_BARE_REFUSAL)
                                  : (lost ? DOOR_DELETE_WORKER_LOST : DOOR_DELETE_REFUSAL), target + 1);
    return 1;
}

/* Which rows `dg_payload_verdict` asks. */
enum { DG_ALL = 0, DG_JUDGES = 1, DG_WORK_LOSS = 2, DG_UNVERIFIED = 3 };

static int dg_any(const char *s, size_t n, const char *set) {
    for (size_t i = 0; i < n; i++) if (s[i] && strchr(set, s[i])) return 1;
    return 0;
}

static int dg_payload_verdict(const char *payload, size_t plen, char *reason, size_t rcap, int which, int why,
                              char *form, size_t cap) {
    if (reason && rcap) reason[0] = '\0';
    if (form && cap) form[0] = '\0';
    if (!payload) return 0;
    cursor_t c = { payload, payload + plen };
    skip_ws(&c);
    if (c.p >= c.end || *c.p != '{') return 0;
    c.p++;
    buf_t key, tool, event, cmd, cwd;
    int have = buf_init(&key, 32) + buf_init(&tool, 16) + buf_init(&event, 16) + buf_init(&cmd, 128) +
               buf_init(&cwd, 64);
    int r = 0;
    if (have != 5) {
        free(key.data); free(tool.data); free(event.data); free(cmd.data); free(cwd.data);
        return 0;
    }
    const char *ti_s = NULL, *ti_e = NULL, *env_s = NULL, *env_e = NULL, *vs, *ve;
    int pr;
    while ((pr = pc_obj_next(&c, &key, &vs, &ve)) == 1) {
        cursor_t sub = { vs, ve };
        if (pc_key_is(&key, "tool_name") && *vs == '"') {
            tool.len = 0;
            if (!parse_json_string(&sub, &tool)) goto out;
        } else if (pc_key_is(&key, "hook_event_name") && *vs == '"') {
            event.len = 0;
            if (!parse_json_string(&sub, &event)) goto out;
        } else if (pc_key_is(&key, "cwd") && *vs == '"') {
            cwd.len = 0;
            if (!parse_json_string(&sub, &cwd)) goto out;
        } else if (pc_key_is(&key, "tool_input")) {
            ti_s = vs;
            ti_e = ve;
        } else if (pc_key_is(&key, "env") && *vs == '{') {
            env_s = vs;
            env_e = ve;
        }
    }
    int ps = pc_key_is(&tool, "PowerShell");
    if (pr != 0 || !ti_s || *ti_s != '{' || !(ps || pc_key_is(&tool, "Bash"))) goto out;
    if (event.len && !pc_key_is(&event, "PreToolUse")) goto out;
    {
        cursor_t ti = { ti_s + 1, ti_e };
        while ((pr = pc_obj_next(&ti, &key, &vs, &ve)) == 1) {
            if (pc_key_is(&key, "command")) {
                cursor_t sub = { vs, ve };
                if (*vs != '"') goto out;
                cmd.len = 0;
                if (!parse_json_string(&sub, &cmd)) goto out;
                break;
            }
        }
    }
    if (!buf_append(&cwd, "", 1)) goto out;
    if (which == DG_UNVERIFIED) {
        char text[DOOR_WORK_LOSS_TEXT];
        if (cmd.len > PR_MAX_COMMAND && (dg_has(cmd.data, cmd.len, "rm -") || dg_has(cmd.data, cmd.len, "remove-item") ||
                                         dg_has(cmd.data, cmd.len, "rmdir /") || dg_has(cmd.data, cmd.len, "rd /"))) {
            if (reason && rcap) snprintf(reason, rcap, "%s", DOOR_DELETE_TOO_LONG);
            r = dg_override_set(env_s, env_e, "COORDINATOR_ALLOW_RM") ? 2 : 1;
            goto out;
        }
        if (cmd.len && dg_any(cmd.data, cmd.len, "$`%|</\\~:") &&
            pr_protected(cmd.data, cmd.len, cwd.data, reason ? reason : text, reason ? rcap : sizeof text, PR_ASK_NO_JUDGE))
            r = dg_override_set(env_s, env_e, "COORDINATOR_ALLOW_RM") ? 2 : 1;
        goto out;
    }
    if (which == DG_WORK_LOSS) {
        if (event.len && cmd.len) r = wl_judge(cmd.data, cmd.len, ps, env_s, env_e, cwd.data, why, form, cap, reason, rcap);
        goto out;
    }
    for (size_t k = 0; k < sizeof door_native_guard_rows / sizeof door_native_guard_rows[0] && !r; k++) {
        const door_native_guard_row_t *row = &door_native_guard_rows[k];
        if (which == DG_JUDGES && !row->judge) continue;
        if (!cmd.len || !(dg_has(cmd.data, cmd.len, row->needle) ||
                          (row->needle2 && dg_has(cmd.data, cmd.len, row->needle2))))
            continue;
        if (row->judge) {
            if (dg_override_set(env_s, env_e, row->override_env)) continue;
            r = row->judge(cmd.data, cmd.len, cwd.data, reason, rcap);
            continue;
        }
        int mode = (ps && row->ps_dialect) ? DI_MODE_PS : DI_MODE_BASH;
        if (!di_walk(cmd.data, cmd.len, mode, row->match, 0)) continue;
        if (row->override_env && dg_override_set(env_s, env_e, row->override_env)) continue;
        r = 1;
        if (reason && rcap) snprintf(reason, rcap, "%s", row->reason);
    }
out:
    free(key.data); free(tool.data); free(event.data); free(cmd.data); free(cwd.data);
    return r;
}

int door_native_guard_verdict(const char *payload, size_t plen, char *reason, size_t rcap) {
    return dg_payload_verdict(payload, plen, reason, rcap, DG_ALL, 0, NULL, 0);
}

int door_protected_delete_verdict(const char *payload, size_t plen, char *reason, size_t rcap) {
    return dg_payload_verdict(payload, plen, reason, rcap, DG_JUDGES, 0, NULL, 0);
}

int door_work_loss_without_verdict(const char *payload, size_t plen, int why, char *form, size_t cap,
                                   char *text, size_t tcap) {
    return dg_payload_verdict(payload, plen, text, tcap, DG_WORK_LOSS, why, form, cap);
}

int door_unverified_delete(const char *payload, size_t plen, char *text, size_t tcap) {
    return dg_payload_verdict(payload, plen, text, tcap, DG_UNVERIFIED, 0, NULL, 0);
}

int door_cold_reply_unjudged(const buf_t *out) {
    if (!out || !out->len || (!dg_has(out->data, out->len, "systemMessage") &&
                              !dg_has(out->data, out->len, "\\u"))) return 0;
    merge_value_t *answer = merge_object(out);
    if (!answer) return 0;
    merge_value_t *message = merge_get(answer, "systemMessage");
    int why = 0;
    if (message && message->kind == '"' && !merge_blocks(answer)) {
        static const struct { const char *prefix; int why; } notices[] = {
            {"coordinator: guard did not finish in time", DOOR_NO_VERDICT_LATE},
            {"coordinator: guard did not run", DOOR_NO_VERDICT_PROGRAM_LOST},
            {"coordinator: the shell guards crashed", DOOR_NO_VERDICT_PROGRAM_LOST},
        };
        for (size_t i = 0; i < sizeof notices / sizeof notices[0]; ++i) {
            size_t n = strlen(notices[i].prefix);
            if (message->text.len >= n && !memcmp(message->text.data, notices[i].prefix, n)) {
                why = notices[i].why;
                break;
            }
        }
    }
    merge_free(answer);
    return why;
}

int door_error_no_verdict(long code, const char *detail) {
    if (code == JSONRPC_WARM_DISPATCH_INDETERMINATE)
        return detail && strstr(detail, "[worker_died:") ? DOOR_NO_VERDICT_WORKER_LOST : DOOR_NO_VERDICT_LATE;
    return code == JSONRPC_POOL_NOT_STARTED ? DOOR_NO_VERDICT_LATE : 0;
}

int door_reply_says_guard_did_not_run(const char *out, size_t len) {
    static const char NOTE[] = "coordinator: guard did not run";
    const size_t n = sizeof NOTE - 1;
    for (size_t i = 0; out && i + n <= len; i++) {
        if (out[i] == 'c' && memcmp(out + i, NOTE, n) == 0) return 1;
    }
    return 0;
}

/* door_when_applies: could any named production-only leg's script act on this payload?
 * Every doubt answers 1 (start the script). Mirrors PRODUCTION_LEG_RULES in
 * coordinator_core/hooks/production_leg_ledger.py; test_production_leg_rules_parity.py pins the
 * rows equal, in order. Trap: this file publishes byte for byte, so a leg name holding a private repo
 * name is written as a `*` glob that also matches its published name. Trap: a row's field is judged only once its event and tool match, so an
 * unrelated payload with no `command` still answers 0. */
typedef struct {
    const char *leg, *events, *tools, *field, *needles, *probe;
} door_leg_rule_t;

static const door_leg_rule_t door_leg_rules[] = {
    { "guard-runaway-spawn", "PreToolUse", "Bash|PowerShell", "command", "python&.py", "python-launch" },
    { "guard-runaway-spawn", "PreToolUse", "Bash|PowerShell", "command", "nohup|setsid|disown|start-process|start&/b|git&gc|git&repack|owned-launch:", "" },
    { "guard-family-stage-prompt-preamble", "PreToolUse", "Bash|PowerShell", "command", "codex|agy|grok|vibe|muse", "" },
    { "block-unharvested-canvas-dispatch", "PreToolUse", "Workflow", "", "", "" },
    { "block-unharvested-canvas-dispatch", "PreToolUse", "Agent", "tool_input", "claude", "" },
    { "guard-loop-arming-cadence", "PreToolUse", "Skill", "tool_input", "loop", "em-only" },
    { "guard-loop-arming-cadence", "PreToolUse", "CronCreate|ScheduleWakeup", "", "", "em-only" },
    { "guard-p4-no-submit-mcp", "PreToolUse", "mcp__*submit*|mcp__*shelve*|mcp__*check*", "", "", "" },
    { "guard-p4-no-submit-mcp", "PreToolUse", "mcp__*execute_domain_tool|mcp__*execute_python_code", "tool_input", "submit|shelve|check", "" },
    { "pretooluse-config-abs-path-guard", "PreToolUse", "Write|Edit|MultiEdit", "file_path", ".toml", "" },
    { "postuse-sendmessage-unimatrix-route", "PostToolUse|PostToolUseFailure", "SendMessage", "", "", "em-only" },
    { "postuse-split-readme-autosync", "PostToolUse", "Write|Edit|MultiEdit", "file_path", ".md", "split-dir" },
    /* preuse-write-dispatch: one row per filtered plugin write guard, at least as wide as its scope. */
    /* guard-python-syntax-on-write */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "coordinator/&.py", "" },
    /* guard-oss-payload-locality */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "coordinator/&.py|coordinator/&.md", "" },
    /* nudge-plan-test-surface-tier */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "docs/plans/&.md", "" },
    /* guard-prompt-surface-citations */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "coordinator/agents/&.md|coordinator/skills/&.md|coordinator/commands/&.md|coordinator/snippets/&.md|coordinator/pipelines/&.md", "" },
    /* guard-doctrine-changelog-prose */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "coordinator/skills/&.md|coordinator/skills/&.schema.json|coordinator/agents/&.md|coordinator/agents/&.schema.json|coordinator/commands/&.md|coordinator/commands/&.schema.json|coordinator/snippets/&.md|coordinator/snippets/&.schema.json|coordinator/docs/wiki/&.md|coordinator/docs/wiki/&.schema.json|coordinator/schemas/&.md|coordinator/schemas/&.schema.json|coordinator.local.md", "" },
    /* check-claude-md-size */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "CLAUDE.md|AGENTS.md|em-operating-doctrine.md|agent-role-dispatched.md", "" },
    /* guard-test-tree-git-fixture-spawn */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "tests/&.py", "" },
    /* guard-doctrine-surface-ratio */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "coordinator/skills/&.md|coordinator/agents/&.md|coordinator/commands/&.md|coordinator/snippets/&.md|coordinator/docs/wiki/&.md", "" },
    /* guard-posix-invocation-doctrine-write */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "coordinator/skills/|coordinator/commands/|coordinator/docs/wiki/", "" },
    /* guard-handoff-summary-cap-on-write */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "state/handoffs/&.md", "" },
    /* guard-autonomous-sentinel-write */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "autonomous-run-", "" },
    /* guard-engine-mirror-write */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "/agent-", "" },
    /* guard-canvas-citation-needs-harvest */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "docs/plans/&.md", "" },
    /* guard-research-layout-write */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "docs/research/", "" },
    /* guard-decision-record-authority */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "docs/decisions/", "" },
    /* guard-state-binary-write */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "file_path", "state/", "" },
    /* guard-engine-mirror-write, external workspaces */
    { "preuse-write-dispatch", "PreToolUse", "Write|Edit|MultiEdit|NotebookEdit", "", "", "external-workspace" },
};

#define WA_PATH_CAP 4096
#define WA_TOOL_MAX_BYTES 512

#ifdef _WIN32
#define WA_IS_SEP(ch) ((ch) == '/' || (ch) == '\\')
__declspec(dllimport) unsigned long __stdcall GetFileAttributesA(const char *path);
#else
#define WA_IS_SEP(ch) ((ch) == '/')
#endif

typedef struct {
    buf_t event, tool, agent_id, cwd;
    int event_str, tool_str, agent_id_str, cwd_str;
    const char *ti_s, *ti_e;
} wa_payload_t;

static char wa_lc(char ch) {
    return (ch >= 'A' && ch <= 'Z') ? (char)(ch + 32) : ch;
}

static void wa_free(wa_payload_t *p) {
    free(p->event.data); free(p->tool.data); free(p->agent_id.data); free(p->cwd.data);
}

/* Reads a member value into `dst`: *is_str is 1 for a JSON string, 0 for any other value. 0 on a
 * malformed string. */
static int wa_str_member(const char *vs, const char *ve, buf_t *dst, int *is_str) {
    dst->len = 0;
    *is_str = 0;
    if (vs < ve && *vs == '"') {
        cursor_t sub = { vs, ve };
        if (!parse_json_string(&sub, dst)) return 0;
        *is_str = 1;
    }
    return 1;
}

/* 1 when `payload` is one JSON object (last duplicate key wins); 0 on any doubt. */
static int wa_parse(const char *payload, size_t len, wa_payload_t *p) {
    memset(p, 0, sizeof *p);
    buf_t key;
    int init = buf_init(&p->event, 16) + buf_init(&p->tool, 16) + buf_init(&p->agent_id, 16) +
               buf_init(&p->cwd, 64);
    if (init != 4) return 0;
    cursor_t c = { payload, payload + len };
    skip_ws(&c);
    if (c.p >= c.end || *c.p != '{') return 0;
    c.p++;
    if (!buf_init(&key, 32)) return 0;
    const char *vs, *ve;
    int pr, ok = 1;
    while (ok && (pr = pc_obj_next(&c, &key, &vs, &ve)) == 1) {
        if (pc_key_is(&key, "hook_event_name")) ok = wa_str_member(vs, ve, &p->event, &p->event_str);
        else if (pc_key_is(&key, "tool_name")) ok = wa_str_member(vs, ve, &p->tool, &p->tool_str);
        else if (pc_key_is(&key, "agent_id")) ok = wa_str_member(vs, ve, &p->agent_id, &p->agent_id_str);
        else if (pc_key_is(&key, "cwd")) ok = wa_str_member(vs, ve, &p->cwd, &p->cwd_str);
        else if (pc_key_is(&key, "tool_input")) { p->ti_s = vs; p->ti_e = ve; }
    }
    free(key.data);
    if (!ok || pr != 0) return 0;
    skip_ws(&c);
    return c.p == c.end;
}

/* The text a row judges: `tool_input` is its raw JSON, `command` and `file_path` the decoded string
 * member of the tool_input object (copied into `tmp`). 0 when it is missing or not a string. */
static int wa_field(const wa_payload_t *p, const char *field, buf_t *tmp, const char **s, size_t *n) {
    if (!p->ti_s || *p->ti_s != '{') return 0;
    if (strcmp(field, "tool_input") == 0) {
        *s = p->ti_s;
        *n = (size_t)(p->ti_e - p->ti_s);
        return 1;
    }
    buf_t key;
    if (!buf_init(&key, 32)) return 0;
    cursor_t c = { p->ti_s + 1, p->ti_e };
    const char *vs, *ve;
    int pr, have = 0, is_str = 0, ok = 1;
    tmp->len = 0;
    while (ok && (pr = pc_obj_next(&c, &key, &vs, &ve)) == 1) {
        if (pc_key_is(&key, field)) {
            ok = wa_str_member(vs, ve, tmp, &is_str);
            have = 1;
        }
    }
    free(key.data);
    if (!ok || pr != 0 || !have || !is_str) return 0;
    *s = tmp->data;
    *n = tmp->len;
    return 1;
}

static int wa_has(const char *t, size_t tn, const char *nd, size_t nn) {
    if (nn > tn) return 0;
    for (size_t i = 0; i + nn <= tn; i++) {
        size_t k = 0;
        while (k < nn && wa_lc(t[i + k]) == wa_lc(nd[k])) k++;
        if (k == nn) return 1;
    }
    return 0;
}

/* `a|b&c`: any alternative whose `&` parts are all present. */
static int wa_alts_match(const char *t, size_t tn, const char *needles) {
    const char *a = needles;
    for (;;) {
        const char *bar = strchr(a, '|');
        size_t al = bar ? (size_t)(bar - a) : strlen(a), off = 0;
        int all = 1;
        while (off <= al) {
            const char *part = a + off;
            size_t pl = 0;
            while (off + pl < al && part[pl] != '&') pl++;
            if (!wa_has(t, tn, part, pl)) { all = 0; break; }
            off += pl + 1;
        }
        if (all) return 1;
        if (!bar) return 0;
        a = bar + 1;
    }
}

static int wa_variant_match(const char *t, size_t tn, const char *needles, int is_command) {
    if (is_command && (wa_has(t, tn, "-enc", 4) || wa_has(t, tn, "base64", 6))) return 1;
    return wa_alts_match(t, tn, needles);
}

/* `\` to `/`, repeated `/` collapsed, `/./` reduced to `/`, as the guards' as_posix() reads a path.
 * `dst` holds at least `n` bytes; returns the length written. */
static size_t wa_posix(char *dst, const char *s, size_t n) {
    size_t m = 0;
    for (size_t i = 0; i < n; i++) {
        char ch = s[i] == '\\' ? '/' : s[i];
        if (ch == '/' && m && dst[m - 1] == '/') continue;
        if (ch == '.' && m && dst[m - 1] == '/' && i + 1 < n && (s[i + 1] == '/' || s[i + 1] == '\\')) {
            i++;
            continue;
        }
        dst[m++] = ch;
    }
    return m;
}

/* A needle is looked for in the text as it is, and again with quotes, backslashes, backticks, carets
 * and line breaks removed; a `file_path` is also read with `/` separators. An allocation failure is a
 * match. */
static int wa_text_matches(const char *field, const char *t, size_t tn, const char *needles) {
    int is_command = strcmp(field, "command") == 0;
    if (strcmp(field, "tool_input") == 0 && wa_has(t, tn, "\\u00", 4)) return 1;
    if (wa_variant_match(t, tn, needles, is_command)) return 1;
    char *s = (char *)malloc(tn + 1);
    if (!s) return 1;
    size_t m = 0;
    for (size_t i = 0; i < tn; i++) {
        char ch = t[i];
        if (ch == '"' || ch == '\'' || ch == '\\' || ch == '`' || ch == '^' || ch == '\n' || ch == '\r') continue;
        s[m++] = ch;
    }
    int r = wa_variant_match(s, m, needles, is_command);
    if (!r && strcmp(field, "file_path") == 0) r = wa_alts_match(s, wa_posix(s, t, tn), needles);
    free(s);
    return r;
}

/* `*` matches any run of characters; ASCII case is ignored. */
static int wa_glob(const char *p, size_t pn, const char *s, size_t sn) {
    while (pn) {
        if (*p == '*') {
            while (pn && *p == '*') { p++; pn--; }
            if (!pn) return 1;
            for (size_t i = 0; i <= sn; i++)
                if (wa_glob(p, pn, s + i, sn - i)) return 1;
            return 0;
        }
        if (!sn || wa_lc(*p) != wa_lc(*s)) return 0;
        p++; pn--; s++; sn--;
    }
    return sn == 0;
}

/* `list` is names joined by `|`: exact compare, or a case-insensitive glob for a name holding `*`. */
static int wa_list_has(const char *list, const char *name, size_t nn) {
    for (;;) {
        const char *bar = strchr(list, '|');
        size_t ln = bar ? (size_t)(bar - list) : strlen(list);
        if (memchr(list, '*', ln) ? wa_glob(list, ln, name, nn) : (ln == nn && memcmp(list, name, nn) == 0))
            return 1;
        if (!bar) return 0;
        list = bar + 1;
    }
}

/* 2 a directory, 1 anything else that exists, 0 plain not found, -1 any other failure. */
static int wa_kind(const char *path) {
    PC_STAT_STRUCT st;
    if (PC_STAT(dc_path(path, 0), &st) == 0) return (st.st_mode & S_IFMT) == S_IFDIR ? 2 : 1;
    return errno == ENOENT ? 0 : -1;
}

static int wa_join(char *dst, size_t cap, const char *dir, const char *name) {
    size_t n = strlen(dir);
    int w = snprintf(dst, cap, "%s%s%s", dir, (n && WA_IS_SEP(dir[n - 1])) ? "" : "/", name);
    return w > 0 && (size_t)w < cap;
}

/* The narrow Windows `stat` reports a non-ASCII or very long path as missing when it exists, and a
 * junction or symlink moves the repo the walk found; either answers "could apply". 1 when unsafe. */
static int wa_path_unsafe(const char *path) {
#ifdef _WIN32
    size_t n = strlen(path);
    if (n >= 240) return 1;
    for (size_t i = 0; i < n; i++)
        if ((unsigned char)path[i] >= 0x80) return 1;
    char tmp[WA_PATH_CAP];
    for (size_t i = 3; i <= n; i++) {
        if (i < n && !WA_IS_SEP(path[i])) continue;
        memcpy(tmp, path, i);
        tmp[i] = '\0';
        unsigned long attrs = GetFileAttributesA(dc_path(tmp, 0));
        if (attrs != 0xFFFFFFFFUL && (attrs & 0x400UL)) return 1;
    }
    return 0;
#else
    (void)path;
    return 0;
#endif
}

static int wa_path_is_absolute(const char *p) {
#ifdef _WIN32
    return WA_IS_SEP(p[0]) || (((p[0] >= 'A' && p[0] <= 'Z') || (p[0] >= 'a' && p[0] <= 'z')) && p[1] == ':');
#else
    return p[0] == '/';
#endif
}

/* split-dir: no `_preamble.md` or `README.md` beside the file, or the file is one of them. */
static int wa_probe_split_dir(const wa_payload_t *p) {
    buf_t tmp;
    const char *s;
    size_t n;
    if (!buf_init(&tmp, 64)) return 0;
    int r = 0;
    char path[WA_PATH_CAP], probe[WA_PATH_CAP + 16];
    if (!wa_field(p, "file_path", &tmp, &s, &n) || n == 0 || n >= sizeof path - 16) goto out;
    memcpy(path, s, n);
    path[n] = '\0';
    if (strlen(path) != n || !wa_path_is_absolute(path) || wa_path_unsafe(path)) goto out;
    size_t i = n;
    while (i > 0 && !WA_IS_SEP(path[i - 1])) i--;
    if (i == 0) goto out;
    const char *base = path + i;
    if (strcmp(base, "_preamble.md") == 0 || strcmp(base, "README.md") == 0) { r = 1; goto out; }
    size_t dl = i > 1 ? i - 1 : i;
    char dir[WA_PATH_CAP];
    memcpy(dir, path, dl);
    dir[dl] = '\0';
    static const char *const sibling[2] = { "_preamble.md", "README.md" };
    for (int k = 0; k < 2; k++) {
        if (!wa_join(probe, sizeof probe, dir, sibling[k])) goto out;
        int kind = wa_kind(probe);
        if (kind < 0) goto out;
        if (kind == 0) { r = 1; goto out; }
    }
out:
    free(tmp.data);
    return r;
}

/* external-workspace: the file_path lies in no folder named like a registered external workspace root.
 * The registry is read with a small TOML scanner; anything it cannot read for certain answers 0. */
#define WA_REG_CAP (1024 * 1024)
#define WA_TOML_DEPTH 8

typedef struct {
    const char *p, *end;
    const char *path; /* the normalised file_path */
    size_t path_len;
    int bad; /* set when the answer cannot be trusted, or a folder matched */
} wa_toml_t;

/* 1 with the resolved path in `dst`, 0 when `path` plainly does not exist, -1 on any other failure. */
static int wa_real_path(const char *path, char *dst, size_t cap) {
    path = dc_path(path, 1);
#ifdef _WIN32
    wchar_t w[WA_PATH_CAP], out[WA_PATH_CAP];
    if (!MultiByteToWideChar(65001 /* UTF-8 */, 8 /* reject invalid */, path, -1, w, WA_PATH_CAP)) return -1;
    /* FILE_SHARE_* all, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS (opens a directory). */
    void *h = CreateFileW(w, 0, 7, NULL, 3, 0x02000000UL, NULL);
    if (h == (void *)-1) {
        unsigned long e = GetLastError();
        return (e == 2 || e == 3) ? 0 : -1;
    }
    unsigned long got = GetFinalPathNameByHandleW(h, out, WA_PATH_CAP, 0);
    CloseHandle(h);
    if (!got || got >= WA_PATH_CAP) return -1;
    return WideCharToMultiByte(65001, 0, out, -1, dst, (int)cap, NULL, NULL) ? 1 : -1;
#else
    char *real = realpath(path, NULL);
    if (!real) return errno == ENOENT ? 0 : -1;
    size_t n = strlen(real);
    int r = n < cap ? 1 : -1;
    if (r == 1) memcpy(dst, real, n + 1);
    free(real);
    return r;
#endif
}

static int wa_has_high_byte(const char *s, size_t n) {
    for (size_t i = 0; i < n; i++)
        if ((unsigned char)s[i] >= 0x80) return 1;
    return 0;
}

/* Sets `bad` when a folder of the file_path equals the last segment of `root`. */
static void wa_toml_match_name(wa_toml_t *t, const char *root) {
    char norm[WA_PATH_CAP];
    size_t n = strlen(root);
    if (n >= sizeof norm) { t->bad = 1; return; }
    n = wa_posix(norm, root, n);
    while (n && (norm[n - 1] == '/' || (norm[n - 1] == '.' && n > 1 && norm[n - 2] == '/'))) n--;
    size_t i = n;
    while (i && norm[i - 1] != '/') i--;
    const char *name = norm + i;
    size_t nn = n - i;
    if (!nn || (nn == 2 && name[1] == ':')) return;
    if (wa_has_high_byte(name, nn) && wa_has_high_byte(t->path, t->path_len)) { t->bad = 1; return; }
    for (size_t a = 0, b = 0; b <= t->path_len; b++) {
        if (b < t->path_len && t->path[b] != '/') continue;
        if (pc_names_equal_ci(t->path + a, b - a, name, nn)) { t->bad = 1; return; }
        a = b + 1;
    }
}

static void wa_toml_root(wa_toml_t *t, const char *root) {
    if (!*root) return;
    wa_toml_match_name(t, root);
    if (t->bad) return;
    char real[WA_PATH_CAP];
    int got = wa_real_path(root, real, sizeof real);
    if (got < 0) t->bad = 1;
    else if (got) wa_toml_match_name(t, real);
}

/* Blanks, comments and, when `lines` is set, line breaks. */
static void wa_toml_skip(wa_toml_t *t, int lines) {
    while (t->p < t->end) {
        char ch = *t->p;
        if (ch == ' ' || ch == '\t' || ch == '\r' || (lines && ch == '\n')) t->p++;
        else if (ch == '#') while (t->p < t->end && *t->p != '\n') t->p++;
        else break;
    }
}

static int wa_toml_triple(const wa_toml_t *t) {
    return t->end - t->p >= 3 && (*t->p == '"' || *t->p == '\'') && t->p[1] == *t->p && t->p[2] == *t->p;
}

/* Reads a one-line quoted string into `dst` (NULL to skip it). In a double-quoted value only `\\` and
 * `\"` decode; any other escape that would be kept sets `bad`. */
static int wa_toml_quoted(wa_toml_t *t, char *dst, size_t cap) {
    char q = *t->p++;
    size_t m = 0;
    while (t->p < t->end && *t->p != q && *t->p != '\n') {
        char ch = *t->p++;
        if (q == '"' && ch == '\\') {
            if (t->p >= t->end) return 0;
            ch = *t->p++;
            if (dst && ch != '\\' && ch != '"') t->bad = 1;
        }
        if (dst) {
            if (m + 1 >= cap || !ch) { t->bad = 1; return 0; }
            dst[m++] = ch;
        }
    }
    if (t->p >= t->end || *t->p != q) return 0;
    t->p++;
    if (dst) dst[m] = '\0';
    return 1;
}

static int wa_toml_skip_triple(wa_toml_t *t) {
    char q = *t->p;
    t->p += 3;
    while (t->p < t->end) {
        if (q == '"' && *t->p == '\\') { t->p += t->end - t->p >= 2 ? 2 : 1; continue; }
        if (wa_toml_triple(t) && *t->p == q) {
            while (t->p < t->end && *t->p == q) t->p++;
            return 1;
        }
        t->p++;
    }
    return 0;
}

static int wa_toml_value(wa_toml_t *t, int counted, int is_path, int depth);

/* `key = value`. The key's segments are joined with `.`; `counted` carries down from the table. */
static int wa_toml_pair(wa_toml_t *t, int counted, int depth) {
    char key[1024];
    size_t m = 0;
    for (;;) {
        wa_toml_skip(t, 0);
        if (t->p >= t->end) return 0;
        if (*t->p == '"' || *t->p == '\'') {
            if (!wa_toml_quoted(t, key + m, sizeof key - m)) return 0;
            m += strlen(key + m);
        } else {
            size_t start = m;
            while (t->p < t->end && !strchr(" \t\r\n=.#[]{},\"'", *t->p)) {
                if (m + 2 >= sizeof key || !*t->p) return 0;
                key[m++] = *t->p++;
            }
            if (m == start) return 0;
        }
        wa_toml_skip(t, 0);
        if (t->p >= t->end || *t->p != '.') break;
        t->p++;
        if (m + 2 >= sizeof key) return 0;
        key[m++] = '.';
    }
    key[m] = '\0';
    if (t->p >= t->end || *t->p != '=') return 0;
    t->p++;
    const char *dot = strrchr(key, '.');
    return wa_toml_value(t, counted || strstr(key, "external_workspaces") != NULL,
                         strcmp(dot ? dot + 1 : key, "path") == 0, depth);
}

static int wa_toml_value(wa_toml_t *t, int counted, int is_path, int depth) {
    if (depth > WA_TOML_DEPTH) return 0;
    wa_toml_skip(t, 0);
    if (t->p >= t->end) return 0;
    char ch = *t->p;
    if (wa_toml_triple(t)) {
        if (counted && is_path) t->bad = 1;
        return wa_toml_skip_triple(t);
    }
    if (ch == '"' || ch == '\'') {
        if (!counted || !is_path) return wa_toml_quoted(t, NULL, 0);
        char root[WA_PATH_CAP];
        if (!wa_toml_quoted(t, root, sizeof root)) return 0;
        if (!t->bad) wa_toml_root(t, root);
        return 1;
    }
    if (ch == '[' || ch == '{') {
        char close = ch == '[' ? ']' : '}';
        t->p++;
        for (;;) {
            wa_toml_skip(t, 1);
            if (t->p >= t->end) return 0;
            if (*t->p == close) { t->p++; return 1; }
            if (*t->p == ',') { t->p++; continue; }
            if (ch == '[' ? !wa_toml_value(t, counted, 0, depth + 1) : !wa_toml_pair(t, counted, depth + 1))
                return 0;
        }
    }
    const char *start = t->p;
    while (t->p < t->end && !strchr(",]}#\r\n", *t->p)) t->p++;
    return t->p > start;
}

/* 1 when the whole of `text` was read and no root in it names a folder of the file_path. */
static int wa_toml_clear(const char *text, size_t n, const char *path, size_t path_len) {
    wa_toml_t t = { text, text + n, path, path_len, 0 };
    int counted = 0;
    for (;;) {
        wa_toml_skip(&t, 1);
        if (t.bad) return 0;
        if (t.p >= t.end) return 1;
        if (*t.p == '[') {
            const char *start = t.p;
            while (t.p < t.end && *t.p != '\n') t.p++;
            if (memchr(start, '\\', (size_t)(t.p - start))) return 0; /* an escape may spell the table's name */
            counted = wa_has(start, (size_t)(t.p - start), "external_workspaces", 19);
        } else if (!wa_toml_pair(&t, counted, 0)) {
            return 0;
        }
    }
}

/* 1 when `<home>/machine-local/<name>` is absent or clear. */
static int wa_registry_clear(const char *home, const char *name, const char *path, size_t path_len) {
    char file[WA_PATH_CAP];
    int n = snprintf(file, sizeof file, "%s/machine-local/%s", home, name);
    if (n <= 0 || (size_t)n >= sizeof file) return 0;
    FILE *f = dc_open_read(dc_path(file, 0));
    if (!f) {
        if (errno != ENOENT) return 0;
#ifdef _WIN32
        /* The narrow Windows API reports a path it cannot spell as missing. */
        if (n >= 240 || wa_has_high_byte(file, (size_t)n) || strchr(file, '?')) return 0;
#endif
        return 1;
    }
    int r = 0;
    char *text = (char *)malloc(WA_REG_CAP + 1);
    if (text) {
        size_t got = fread(text, 1, WA_REG_CAP + 1, f);
        if (!ferror(f) && got <= WA_REG_CAP) r = wa_toml_clear(text, got, path, path_len);
    }
    free(text);
    fclose(f);
    return r;
}

static int wa_probe_external_workspace(const wa_payload_t *p) {
    buf_t tmp;
    const char *s;
    size_t n;
    if (!buf_init(&tmp, 64)) return 0;
    int r = 0;
    char path[WA_PATH_CAP], homes[2][1024];
    if (!wa_field(p, "file_path", &tmp, &s, &n) || n == 0 || n >= sizeof path || memchr(s, '\0', n)) goto out;
    size_t path_len = wa_posix(path, s, n);

    /* The engine's settings home, and the plugin's own rule for it. */
    if (!pc_settings_home(homes[0], sizeof homes[0])) goto out;
    const char *sh = dc_getenv("COORDINATOR_SETTINGS_HOME");
    int w;
    if (sh && sh[0]) {
        w = snprintf(homes[1], sizeof homes[1], "%s", sh);
    } else {
        const char *base = dc_getenv("CLAUDE_HOME");
#ifdef _WIN32
        if (!base || !base[0]) base = dc_getenv("USERPROFILE");
#endif
        if (!base || !base[0]) base = dc_getenv("HOME");
        if (!base || !base[0]) goto out;
        w = snprintf(homes[1], sizeof homes[1], "%s/" PC_SETTINGS_DIR, base);
    }
    if (w <= 0 || (size_t)w >= sizeof homes[1]) goto out;

    static const char *const file[2] = { "registry.toml", "registry.local.toml" };
    int nhomes = strcmp(homes[0], homes[1]) == 0 ? 1 : 2;
    for (int h = 0; h < nhomes; h++)
        for (int k = 0; k < 2; k++)
            if (!wa_registry_clear(homes[h], file[k], path, path_len)) goto out;
    r = 1;
out:
    free(tmp.data);
    return r;
}

static int wa_name_is(const char *s, size_t n, const char *lower) {
    size_t i = 0;
    while (i < n && lower[i] && wa_lc(s[i]) == lower[i]) i++;
    return i == n && !lower[i];
}

static int wa_is_digit(char ch) {
    return ch >= '0' && ch <= '9';
}

static int wa_is_name_char(char ch) {
    return ch == '_' || (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') || wa_is_digit(ch);
}

/* 1 when a piece headed by `w` could launch python: an interpreter name, a wrapper or nested shell
 * that may run one, an assignment before one, or a word only the shell can expand. A non-ASCII
 * basename is 1 because the guard strips Unicode spaces that this reader does not. */
static int wa_word_may_launch_python(const char *w, size_t n) {
    static const char *const heads[] = { "env", "command", "exec", "nohup", "setsid", "time", "export",
        "bash", "sh", "pwsh", "powershell", "eval", "start", "start-process", NULL };
    if (memchr(w, '$', n) || memchr(w, '%', n)) return 1;
    size_t i = 0;
    if (n && wa_is_name_char(w[0]) && !wa_is_digit(w[0])) {
        while (i < n && wa_is_name_char(w[i])) i++;
        if (i < n && w[i] == '=') return 1;
    }
    size_t base = n;
    while (base && w[base - 1] != '/' && w[base - 1] != '\\') base--;
    w += base;
    n -= base;
    for (i = 0; i < n; i++)
        if ((unsigned char)w[i] >= 0x80) return 1;
    if (n >= 4 && wa_name_is(w + n - 4, 4, ".exe")) n -= 4;
    for (i = 0; heads[i]; i++)
        if (wa_name_is(w, n, heads[i])) return 1;
    /* python(3(.N)?)?w? */
    if (n < 6 || !wa_name_is(w, 6, "python")) return 0;
    i = 6;
    if (i < n && w[i] == '3') {
        i++;
        if (i + 1 < n && w[i] == '.' && wa_is_digit(w[i + 1]))
            for (i += 2; i < n && wa_is_digit(w[i]); i++) {}
    }
    if (i < n && wa_lc(w[i]) == 'w') i++;
    return i == n;
}

/* Reads the first word of [s, e) through quotes into `word` (at least e - s bytes). A backslash
 * escapes only a shell metacharacter; elsewhere it stays, as a directory separator. A quote left
 * open is 1. */
static int wa_piece_may_launch_python(const char *s, const char *e, char *word) {
    static const char escaped[] = " \t\"';&|()<>$`", escaped_in_quotes[] = "\"\\$`";
    size_t m = 0;
    char quote = 0;
    while (s < e && (unsigned char)*s <= ' ') s++;
    while (s < e) {
        char ch = *s++;
        if (quote) {
            if (ch == quote) { quote = 0; continue; }
            if (ch == '\\' && quote == '"' && s < e && memchr(escaped_in_quotes, *s, sizeof escaped_in_quotes - 1))
                ch = *s++;
        } else if (ch == '"' || ch == '\'') {
            quote = ch;
            continue;
        } else if (ch == ' ' || ch == '\t' || ch == '\r') {
            break;
        } else if (ch == '\\' && s < e && memchr(escaped, *s, sizeof escaped - 1)) {
            ch = *s++;
        }
        word[m++] = ch;
    }
    return quote || wa_word_may_launch_python(word, m);
}

/* python-launch: cut the command at every ; newline | & ( ) and backtick whatever the quoting, so no
 * real boundary is missed; ruled out only when no piece's first word could launch python. */
static int wa_probe_python_launch(const wa_payload_t *p) {
    static const char cuts[] = ";\n|&()`";
    buf_t tmp;
    const char *s;
    size_t n, start = 0;
    char *word = NULL;
    int r = 0;
    if (!buf_init(&tmp, 64)) return 0;
    if (!wa_field(p, "command", &tmp, &s, &n)) goto out;
    word = (char *)malloc(n + 1);
    if (!word) goto out;
    for (size_t i = 0; i <= n; i++) {
        if (i < n && !memchr(cuts, s[i], sizeof cuts - 1)) continue;
        if (wa_piece_may_launch_python(s + start, s + i, word)) goto out;
        start = i + 1;
    }
    r = 1;
out:
    free(word);
    free(tmp.data);
    return r;
}

/* 1 when the named probe proves the script could not apply; an unknown probe or any error is 0. */
static int wa_probe_cannot_apply(const char *probe, const wa_payload_t *p) {
    if (!*probe) return 0;
    if (strcmp(probe, "em-only") == 0) return p->agent_id_str && p->agent_id.len > 0;
    if (strcmp(probe, "split-dir") == 0) return wa_probe_split_dir(p);
    if (strcmp(probe, "external-workspace") == 0) return wa_probe_external_workspace(p);
    if (strcmp(probe, "python-launch") == 0) return wa_probe_python_launch(p);
    return 0;
}

static int wa_row_could_apply(const door_leg_rule_t *row, const wa_payload_t *p, int *doubt) {
    if (!wa_list_has(row->events, p->event.data, p->event.len) ||
        !wa_list_has(row->tools, p->tool.data, p->tool.len))
        return 0;
    if (*row->field) {
        buf_t tmp;
        const char *t;
        size_t tn;
        if (!buf_init(&tmp, 64)) { *doubt = 1; return 1; }
        int got = wa_field(p, row->field, &tmp, &t, &tn);
        int hit = got && wa_text_matches(row->field, t, tn, row->needles);
        free(tmp.data);
        if (!got) { *doubt = 1; return 1; }
        if (!hit) return 0;
    }
    return !wa_probe_cannot_apply(row->probe, p);
}

/* RETIRED_HOOK_OPS and RETIRED_LEGS of production_leg_ledger.py as `|` lists. Trap: this file
 * publishes byte for byte, so a name holding a private repo name is written as a `*` glob. */
static const char door_retired_hook_ops[] =
    "hooks.em_submit_injection|hooks.guard_doctrine_surface_bash_write|"
    "hooks.guard_em_prefire_survey|"
    "hooks.guard_host_subagent_bash_ban|hooks.guard_host_subagent_bash_spawn_shapes|"
    "hooks.guard_kira_verdict_routed|hooks.guard_manufactured_blocker|"
    "hooks.guard_python_syntax_on_write|hooks.guard_repo_setup_claude_home_refusal|"
    "hooks.guard_review_integrator_sidecar_intake|"
    "hooks.guard_terminal_review|hooks.nudge_em_code_dispatch|hooks.nudge_em_turn_budget|"
    "hooks.nudge_harness_directive_dispatch|hooks.nudge_improvement_queue_write|"
    "hooks.nudge_unrouted_sizing|hooks.nudge_windows_subprocess_popup|hooks.repin_cloud_engine_root|"
    "hooks.session_heartbeat|hooks.session_start_register_*_root|hooks.stop_em_report_altitude";
static const char door_retired_beside_submit[] = "hooks.em_submit_injection";
static const char door_retired_legs[] = "em-presubmit-advisory|guard-corpus-first";

int door_hook_op_is_retired(const char *op) {
    return op && *op && wa_list_has(door_retired_hook_ops, op, strlen(op));
}

int door_hook_op_is_silent(const char *op, int submission_kind) {
    return door_hook_op_is_retired(op) &&
           (submission_kind == DOOR_SUBMISSION_NONE || wa_list_has(door_retired_beside_submit, op, strlen(op)));
}

/* A caller's conditions file (`@<path>` leg): a JSON list of rows, each with `tools` and any of
 * `always`, `root_files`, `root_text`, `command_text`. Every function below answers "start" (1) on any
 * doubt, including syntax this image does not know. */
#define WA_COND_CAP (64 * 1024)
#define WA_TEXT_CAP (1024 * 1024)
#define WA_MAX_PARENTS 32

int door_name_matches(const char *pattern, const char *name) {
    return wa_glob(pattern, strlen(pattern), name, strlen(name));
}

/* Next item of a list or object whose opening bracket `c` has passed: 1 positioned at an item,
 * 0 closed by `close`, -1 malformed. */
static int wa_next(cursor_t *c, char close, int *first) {
    skip_ws(c);
    if (c->p >= c->end) return -1;
    if (*c->p == close) { c->p++; return 0; }
    if (!*first) {
        if (*c->p != ',') return -1;
        c->p++;
        skip_ws(c);
        if (c->p >= c->end || *c->p == close) return -1;
    }
    *first = 0;
    return 1;
}

/* A non-empty JSON string without NUL, NUL-terminated into `dst`; 0 otherwise. */
static int wa_cond_string(cursor_t *c, buf_t *dst) {
    skip_ws(c);
    dst->len = 0;
    if (c->p >= c->end || *c->p != '"' || !parse_json_string(c, dst)) return 0;
    size_t n = dst->len;
    if (!n || !buf_append(dst, "", 1)) return 0;
    dst->len = n;
    return strlen(dst->data) == n;
}

/* A relative `/`-separated path under the root; `*` is allowed in the last segment only when `glob`. */
static int wa_pattern_ok(const char *s, int glob) {
    const char *seg = s;
    for (const char *q = s;; q++) {
        if (*q && strchr("\\:?[]{}", *q)) return 0;
        if (*q == '*' && (!glob || q[1] == '*' || strchr(q, '/'))) return 0;
        if (*q && *q != '/') continue;
        size_t n = (size_t)(q - seg);
        if (!n || (n == 1 && seg[0] == '.') || (n == 2 && seg[0] == '.' && seg[1] == '.')) return 0;
        if (!*q) return 1;
        seg = q + 1;
    }
}

/* Cuts `dir` to its parent; 0 at the filesystem root. */
static int wa_parent(char *dir) {
    size_t n = strlen(dir);
    if (WA_IS_SEP(dir[n - 1])) return 0; /* "/" or "C:/": trailing separators are stripped elsewhere */
    while (n && !WA_IS_SEP(dir[n - 1])) n--;
    if (!n) return 0;
    while (n > 1 && WA_IS_SEP(dir[n - 1]) && dir[n - 2] != ':') n--;
    dir[n] = '\0';
    return 1;
}

typedef struct {
    const wa_payload_t *p;
    const char *project_dir;
    const door_files_t *files;
} wa_cond_t;

/* The root: the project dir, else the payload's cwd. 0 when it cannot be trusted. */
static int wa_root(const wa_cond_t *w, char *dst, size_t cap) {
    const char *r = w->project_dir;
    if (!r || !*r) {
        if (!w->p->cwd_str || !w->p->cwd.len || w->p->cwd.len >= cap) return 0;
        if (memchr(w->p->cwd.data, '\0', w->p->cwd.len)) return 0;
        memcpy(dst, w->p->cwd.data, w->p->cwd.len);
        dst[w->p->cwd.len] = '\0';
    } else {
        if (strlen(r) >= cap) return 0;
        strcpy(dst, r);
    }
    if (!wa_path_is_absolute(dst) || strstr(dst, "..") || (WA_IS_SEP(dst[0]) && WA_IS_SEP(dst[1]))) return 0;
    size_t n = strlen(dst);
    while (n > 1 && WA_IS_SEP(dst[n - 1]) && dst[n - 2] != ':') dst[--n] = '\0';
    return w->files->kind(dst) == 2;
}

/* 0 only when `dir` surely holds nothing matching `pattern`. */
static int wa_dir_holds_name(const wa_cond_t *w, const char *dir, const char *pattern) {
    char sub[WA_PATH_CAP], head[WA_PATH_CAP], path[WA_PATH_CAP];
    const char *slash = strrchr(pattern, '/'), *last = slash ? slash + 1 : pattern;
    if (slash) {
        size_t hn = (size_t)(slash - pattern);
        if (hn >= sizeof head) return 1;
        memcpy(head, pattern, hn);
        head[hn] = '\0';
        if (!wa_join(sub, sizeof sub, dir, head)) return 1;
        int k = w->files->kind(sub);
        if (k == 0) return 0;
        if (k != 2) return 1;
        dir = sub;
    }
    if (strchr(last, '*')) return w->files->find(dir, last) != 0;
    if (!wa_join(path, sizeof path, dir, last)) return 1;
    return w->files->kind(path) != 0;
}

/* 0 only when `dir/name` is surely absent or a readable file without `text`. */
static int wa_file_holds_text(const wa_cond_t *w, const char *dir, const char *name, const char *text) {
    char path[WA_PATH_CAP];
    if (!wa_join(path, sizeof path, dir, name)) return 1;
    int k = w->files->kind(path);
    if (k == 0) return 0;
    if (k != 1) return 1;
    buf_t body;
    if (!buf_init(&body, 1024)) return 1;
    int r = !w->files->read(path, WA_TEXT_CAP, &body) || memchr(body.data, '\0', body.len) != NULL ||
            wa_has(body.data, body.len, text, strlen(text));
    free(body.data);
    return r;
}

/* Looks in `root` and every parent. `name` with `text` NULL is a root_files pattern. */
static int wa_root_holds(const wa_cond_t *w, const char *root, const char *name, const char *text) {
    char dir[WA_PATH_CAP];
    strcpy(dir, root);
    for (int depth = 0; depth < WA_MAX_PARENTS; depth++) {
        if (text ? wa_file_holds_text(w, dir, name, text) : wa_dir_holds_name(w, dir, name)) return 1;
        if (!wa_parent(dir)) return 0;
    }
    return 1;
}

/* One root_files entry (a string) or root_text entry (`{"file","text"}`): 1 valid, 0 unknown syntax.
 * With `root` set, *hit reports whether the condition holds. */
static int wa_root_entry(const wa_cond_t *w, cursor_t *c, int is_text, const char *root, int *hit) {
    buf_t key, file, text;
    if (buf_init(&key, 32) + buf_init(&file, 64) + buf_init(&text, 64) != 3) return 0;
    int ok = 0;
    if (!is_text) {
        ok = wa_cond_string(c, &file) && wa_pattern_ok(file.data, 1);
    } else {
        skip_ws(c);
        if (c->p >= c->end || *c->p != '{') goto out;
        c->p++;
        int first = 1, more, have_file = 0, have_text = 0;
        while ((more = wa_next(c, '}', &first)) == 1) {
            if (!wa_cond_string(c, &key)) goto out;
            skip_ws(c);
            if (c->p >= c->end || *c->p++ != ':') goto out;
            if (strcmp(key.data, "file") == 0 && !have_file) {
                if (!wa_cond_string(c, &file) || !wa_pattern_ok(file.data, 0)) goto out;
                have_file = 1;
            } else if (strcmp(key.data, "text") == 0 && !have_text) {
                if (!wa_cond_string(c, &text) || wa_has_high_byte(text.data, text.len)) goto out;
                have_text = 1;
            } else {
                goto out;
            }
        }
        ok = more == 0 && have_file && have_text;
    }
    if (ok && root) *hit = wa_root_holds(w, root, file.data, is_text ? text.data : NULL);
out:
    free(key.data); free(file.data); free(text.data);
    return ok;
}

enum { WA_TOOLS, WA_ALWAYS, WA_ROOT_FILES, WA_ROOT_TEXT, WA_COMMAND_TEXT, WA_NKEYS };

/* Walks one condition list of a row. Validates every entry; with `judge` set, *hit is set when one
 * holds. 0 on unknown syntax or an empty list. */
static int wa_cond_list(const wa_cond_t *w, int kind, cursor_t c, int judge, const char *root,
                        const char *cmd, size_t cmd_n, int *hit) {
    skip_ws(&c);
    if (c.p >= c.end || *c.p != '[') return 0;
    c.p++;
    buf_t item;
    if (!buf_init(&item, 64)) return 0;
    int first = 1, more, count = 0, ok = 1;
    while (ok && (more = wa_next(&c, ']', &first)) == 1) {
        int holds = 0;
        count++;
        if (kind == WA_ROOT_FILES || kind == WA_ROOT_TEXT) {
            ok = wa_root_entry(w, &c, kind == WA_ROOT_TEXT, judge && !*hit ? root : NULL, &holds);
        } else {
            ok = wa_cond_string(&c, &item);
            if (ok && kind == WA_TOOLS) {
                const char *star = strchr(item.data, '*');
                if (star && star[1]) ok = 0;
                else if (star) holds = w->p->tool.len >= item.len - 1 &&
                                       memcmp(w->p->tool.data, item.data, item.len - 1) == 0;
                else holds = pc_key_is(&w->p->tool, item.data);
            } else if (ok) {
                ok = !wa_has_high_byte(item.data, item.len);
                if (ok && judge) holds = wa_has(cmd, cmd_n, item.data, item.len);
            }
        }
        if (holds) *hit = 1;
    }
    free(item.data);
    return ok && more == 0 && count > 0;
}

/* One row: 1 start (a condition holds, or a doubt), 0 the row does not ask for a start; *named is set
 * when its `tools` names the payload's tool. */
static int wa_row(const wa_cond_t *w, cursor_t *c, int *named) {
    skip_ws(c);
    if (c->p >= c->end || *c->p != '{') return 1;
    c->p++;
    cursor_t value[WA_NKEYS];
    int have[WA_NKEYS] = { 0 };
    static const char *const names[WA_NKEYS] = { "tools", "always", "root_files", "root_text", "command_text" };
    buf_t key;
    if (!buf_init(&key, 32)) return 1;
    int first = 1, more, bad = 0;
    while (!bad && (more = wa_next(c, '}', &first)) == 1) {
        int k = 0;
        bad = !wa_cond_string(c, &key);
        if (bad) break;
        while (k < WA_NKEYS && strcmp(key.data, names[k]) != 0) k++;
        skip_ws(c);
        bad = k == WA_NKEYS || have[k] || c->p >= c->end || *c->p++ != ':';
        if (bad) break;
        skip_ws(c);
        value[k].p = c->p;
        bad = !skip_json_value(c);
        value[k].end = c->p;
        have[k] = 1;
    }
    free(key.data);
    if (bad || more != 0 || !have[WA_TOOLS]) return 1;
    if (!(have[WA_ALWAYS] || have[WA_ROOT_FILES] || have[WA_ROOT_TEXT] || have[WA_COMMAND_TEXT])) return 1;

    int mine = 0, hit = 0;
    if (!wa_cond_list(w, WA_TOOLS, value[WA_TOOLS], 0, NULL, NULL, 0, &mine)) return 1;
    if (mine) *named = 1;
    if (have[WA_ALWAYS]) {
        if (value[WA_ALWAYS].end - value[WA_ALWAYS].p != 4 || memcmp(value[WA_ALWAYS].p, "true", 4) != 0) return 1;
        if (mine) return 1;
    }

    char root[WA_PATH_CAP] = "";
    if (mine && (have[WA_ROOT_FILES] || have[WA_ROOT_TEXT]) && !wa_root(w, root, sizeof root)) return 1;
    for (int k = WA_ROOT_FILES; k <= WA_ROOT_TEXT; k++)
        if (have[k] && (!wa_cond_list(w, k, value[k], mine && !hit, root, NULL, 0, &hit))) return 1;

    if (have[WA_COMMAND_TEXT]) {
        buf_t tmp;
        const char *cmd = NULL;
        size_t cmd_n = 0;
        if (!buf_init(&tmp, 64)) return 1;
        int ok = !mine || wa_field(w->p, "command", &tmp, &cmd, &cmd_n);
        if (ok) ok = wa_cond_list(w, WA_COMMAND_TEXT, value[WA_COMMAND_TEXT], mine, NULL, cmd, cmd_n, &hit);
        free(tmp.data);
        if (!ok) return 1;
    }
    return hit;
}

/* 0 only when the file at `path` is well formed, at least one row names the tool and every such row is
 * surely false. */
static int wa_conditions_could_apply(const char *path, const wa_cond_t *w) {
    if (w->files->kind(path) != 1) return 1;
    buf_t body;
    if (!buf_init(&body, 4096)) return 1;
    int r = 1;
    if (!w->files->read(path, WA_COND_CAP, &body)) goto out;
    cursor_t c = { body.data, body.data + body.len };
    if (body.len >= 3 && memcmp(c.p, "\xef\xbb\xbf", 3) == 0) c.p += 3;
    skip_ws(&c);
    if (c.p >= c.end || *c.p != '[') goto out;
    c.p++;
    int first = 1, more, named = 0;
    while ((more = wa_next(&c, ']', &first)) == 1)
        if (wa_row(w, &c, &named)) goto out;
    if (more != 0 || !named) goto out;
    skip_ws(&c);
    r = c.p != c.end;
out:
    free(body.data);
    return r;
}

int door_when_applies(const char *legs, const char *payload, size_t len) {
    return door_when_applies_with(legs, payload, len, NULL, NULL);
}

int door_when_applies_with(const char *legs, const char *payload, size_t len, const char *project_dir,
                           const door_files_t *files) {
    const size_t nrows = sizeof door_leg_rules / sizeof door_leg_rules[0];
    if (!legs || !*legs || !payload || len == 0 || len > DOOR_STDIN_MAX_BYTES) return 1;
    /* A retired leg has no rule row, so once known it matches nothing; a submission keeps it unknown. */
    int may_retire = door_submission_kind(payload, len) == DOOR_SUBMISSION_NONE;
    for (const char *l = legs;;) {
        const char *comma = strchr(l, ',');
        size_t ln = comma ? (size_t)(comma - l) : strlen(l);
        int known = (files && ln > 1 && *l == '@') || (may_retire && ln && wa_list_has(door_retired_legs, l, ln));
        for (size_t k = 0; k < nrows && !known; k++)
            known = ln && wa_list_has(door_leg_rules[k].leg, l, ln);
        if (!known) return 1;
        if (!comma) break;
        l = comma + 1;
    }
    wa_payload_t p;
    int r = 1, doubt = 0;
    if (!wa_parse(payload, len, &p) || !p.tool_str || p.tool.len > WA_TOOL_MAX_BYTES) goto out;
    r = 0;
    for (const char *l = legs; !r && !doubt;) {
        const char *comma = strchr(l, ',');
        size_t ln = comma ? (size_t)(comma - l) : strlen(l);
        if (files && *l == '@') {
            char path[WA_PATH_CAP];
            wa_cond_t w = { &p, project_dir, files };
            if (ln > sizeof path) {
                r = 1;
            } else {
                memcpy(path, l + 1, ln - 1);
                path[ln - 1] = '\0';
                r = wa_conditions_could_apply(path, &w);
            }
        } else {
            if (!p.event_str) doubt = 1;
            for (size_t k = 0; k < nrows && !r && !doubt; k++) {
                const door_leg_rule_t *row = &door_leg_rules[k];
                if (wa_list_has(row->leg, l, ln) && wa_row_could_apply(row, &p, &doubt))
                    r = 1;
            }
        }
        if (!comma) break;
        l = comma + 1;
    }
    if (doubt) r = 1;
out:
    wa_free(&p);
    return r;
}

int door_payload_is_irreversible(const char *payload, size_t plen) {
    return door_payload_irreversible_command(payload, plen, NULL, 0);
}

static int di_payload(const char *payload, size_t plen, char *dst, size_t cap, int *allowed) {
    if (dst && cap) dst[0] = '\0';
    if (!payload) return 0;
    cursor_t c = { payload, payload + plen };
    skip_ws(&c);
    if (c.p >= c.end || *c.p != '{') return 0;
    c.p++;
    buf_t key, tool, event, cmd;
    int have = buf_init(&key, 32) + buf_init(&tool, 16) + buf_init(&event, 16) + buf_init(&cmd, 128);
    int r = 0;
    if (have != 4) {
        free(key.data); free(tool.data); free(event.data); free(cmd.data);
        return 0;
    }
    const char *ti_s = NULL, *ti_e = NULL, *env_s = NULL, *env_e = NULL, *vs, *ve;
    int pr;
    while ((pr = pc_obj_next(&c, &key, &vs, &ve)) == 1) {
        cursor_t sub = { vs, ve };
        if (pc_key_is(&key, "tool_name") && *vs == '"') {
            tool.len = 0;
            if (!parse_json_string(&sub, &tool)) goto out;
        } else if (pc_key_is(&key, "hook_event_name") && *vs == '"') {
            event.len = 0;
            if (!parse_json_string(&sub, &event)) goto out;
        } else if (pc_key_is(&key, "env") && *vs == '{') {
            env_s = vs;
            env_e = ve;
        } else if (pc_key_is(&key, "tool_input")) {
            ti_s = vs;
            ti_e = ve;
        }
    }
    if (pr != 0 || !ti_s || *ti_s != '{' || !(pc_key_is(&tool, "Bash") || pc_key_is(&tool, "PowerShell")) ||
        !pc_key_is(&event, "PreToolUse")) goto out;
    {
        cursor_t ti = { ti_s + 1, ti_e };
        while ((pr = pc_obj_next(&ti, &key, &vs, &ve)) == 1) {
            if (pc_key_is(&key, "command")) {
                cursor_t sub = { vs, ve };
                if (*vs != '"') goto out;
                cmd.len = 0;
                if (!parse_json_string(&sub, &cmd)) goto out;
                r = di_command_is_irreversible(cmd.data, cmd.len, pc_key_is(&tool, "PowerShell"));
                if (r && allowed) *allowed = dg_override_set(env_s, env_e, "COORDINATOR_ALLOW_UNJUDGED");
                if (r && dst && cap) {
                    size_t keep = cmd.len < cap ? cmd.len : cap - 1;
                    for (size_t k = 0; k < keep; k++) {
                        unsigned char ch = (unsigned char)cmd.data[k];
                        dst[k] = ch < 0x20 ? ' ' : (char)ch;
                    }
                    dst[keep] = '\0';
                    if (cmd.len > keep && cap > 4) memcpy(dst + cap - 4, "...", 4);
                }
                break;
            }
        }
    }
out:
    free(key.data); free(tool.data); free(event.data); free(cmd.data);
    return r;
}

int door_payload_irreversible_command(const char *payload, size_t plen, char *dst, size_t cap) {
    return di_payload(payload, plen, dst, cap, NULL);
}

/* DR-402 and DR-468: only the fixed list protects against unrecoverable loss here.
 * An uninstalled engine has no broken guard to repair. */
int door_cold_guard_action(const char *op, const char *payload, size_t len, int named, int late, int reached,
                           const char *cause, char *message, size_t cap) {
    if (!payload || !door_hook_call_reverdicts_cold(op, payload, len)) return DOOR_COLD_OTHER;
    char command[240];
    int allowed = 0;
    if (named && di_payload(payload, len, command, sizeof command, &allowed)) {
        if (late) return DOOR_COLD_LATE;
        if (allowed) {
            snprintf(message, cap, "COORDINATOR_ALLOW_UNJUDGED used, %s", cause);
            return DOOR_COLD_WARN;
        }
        snprintf(message, cap, "DENIED: %s (%s). See state/door-fail-open.log in the settings home. "
                 "Reinstall the engine. If the repair fails, ask the Group EM.", command, cause);
        return DOOR_COLD_DENY;
    }
    char form[32];
    if (!reached && door_work_loss_without_verdict(payload, len, DOOR_NO_VERDICT_PROGRAM_LOST,
                                                    form, sizeof form, NULL, 0)) {
        snprintf(message, cap, DOOR_UNCHECKED_GIT "%s: %s", form, cause);
        return DOOR_COLD_WARN;
    }
    return DOOR_COLD_OTHER;
}

/* external-constraint: PowerShell takes a quoted path for a text, not a command, and Bash reads a backslash as an escape. */
void door_name_repair(char *message, size_t cap, const char *engine, const char *program) {
    static const char plain[] = "Reinstall the engine.";
    char *at = strstr(message, plain), after[160], root[1024];
    const char *q = strchr(engine, ' ') ? "\"" : "";
    if (!at) return;
    snprintf(after, sizeof after, "%s", at + sizeof plain - 1);
    if (snprintf(root, sizeof root, "%s", engine) >= (int)sizeof root) return;
    for (char *p = root; *p && engine[0] != '/'; p++) if (*p == '\\') *p = '/';
    snprintf(at, cap - (size_t)(at - message), "Repair: `%s%s/coordinator_core/native/" DOOR_NATIVE_TARGET "/%s%s engine-roll "
             "--repair %s%s%s`.%s", q, root, program, q, q, root, q, after);
}

int door_hook_op_is_submit(const char *op) {
    return op && (strcmp(op, DOOR_HOOK_OP_SUBMIT_ASK) == 0 ||
                  strcmp(op, DOOR_HOOK_OP_SUBMIT_BUG_BLITZ) == 0);
}

int door_hook_first_read_ms(const char *op) {
    return door_hook_op_is_submit(op) ? DOOR_HOOK_LIVE_READ_MS : DOOR_HOOK_PROBE_MS;
}

int door_hook_read_plan(const char *op, int peer_open, int engine_alive) {
    int first = door_hook_first_read_ms(op);
    if (first >= DOOR_HOOK_LIVE_READ_MS) return 0;
    if (!peer_open || !engine_alive) return 0;
    return DOOR_HOOK_LIVE_READ_MS - first;
}

int door_server_signs(const char *crumb, size_t len, unsigned long pid) {
    char own[40];
    snprintf(own, sizeof own, "\"pid\": %lu,", pid);
    return pid != 0 && door_holds(crumb, len, own) && door_holds(crumb, len, "\"signs\": true");
}

int door_hook_sign_ms(const char *op, const char *payload, size_t plen, int submission_kind) {
    if (!op || !payload || submission_kind || door_hook_op_is_submit(op)) return 0;
    return door_hook_call_is_only_judged(op, payload, plen) ? DOOR_HOOK_SIGN_DROP_MS : DOOR_HOOK_SIGN_KEEP_MS;
}

const char *door_hook_sign_member(int sign_ms) {
    return sign_ms == 0 ? "" : sign_ms == DOOR_HOOK_SIGN_DROP_MS ? ",\"_sign\":\"drop\"" : ",\"_sign\":\"keep\"";
}

void door_irreversible_unchecked_reason(char *dst, size_t cap, const char *detail, const char *command) {
    snprintf(dst, cap,
             "coordinator-door: irreversible-shaped command allowed UNCHECKED, no engine verdict (%s): %s",
             (detail && *detail) ? detail : "no detail",
             (command && *command) ? command : "(command not captured)");
}

#define DW_MAX 16
#define DW_ROUND_MS 500
#define DW_WHOLE_FILE (1024 * 1024)
#define DW_MAX_TEXT 4096
#define DW_TAIL 256
enum { DW_FILE, DW_GONE, DW_PID };

typedef struct {
    int kind;
    const char *path;
    const char *text;
    long long lines;
    unsigned long pid;
    long long seen;       /* bytes read so far of a file too large to read again every round */
    long long counted;
    unsigned long long identity[2];
    char tail[DW_TAIL];   /* the last bytes before `seen` */
    size_t tail_len;
    int absent_at_start;
} dw_condition_t;

static int dw_number(const char *s, long long max, long long *out) {
    long long v = 0;
    if (!s || !*s) return 0;
    for (; *s; s++) {
        if (*s < '0' || *s > '9') return 0;
        v = v * 10 + (*s - '0');
        if (v > max) return 0;
    }
    *out = v;
    return 1;
}

static long long dw_size(FILE *f) {
#ifdef _WIN32
    return _fseeki64(f, 0, SEEK_END) == 0 ? _ftelli64(f) : -1;
#else
    return fseeko(f, 0, SEEK_END) == 0 ? (long long)ftello(f) : -1;
#endif
}

static int dw_seek(FILE *f, long long at) {
#ifdef _WIN32
    return _fseeki64(f, at, SEEK_SET) == 0;
#else
    return fseeko(f, (off_t)at, SEEK_SET) == 0;
#endif
}

/* The file still begins with what was read: the same one, and nothing before `seen` was cut off and written anew. */
static int dw_continues(const dw_condition_t *c, FILE *f, long long size, const unsigned long long identity[2]) {
    char now[DW_TAIL];
    return c->seen && size >= c->seen && memcmp(c->identity, identity, sizeof c->identity) == 0 &&
           dw_seek(f, c->seen - (long long)c->tail_len) && fread(now, 1, c->tail_len, f) == c->tail_len &&
           memcmp(now, c->tail, c->tail_len) == 0;
}

/* A small file is read whole every round. Limit: one over DW_WHOLE_FILE that is rewritten in place with the same
 * bytes before `seen` reads as grown. */
static int dw_file_holds(dw_condition_t *c, const door_wait_host_t *host) {
    if (!c->text && !c->lines) return host->exists(host->ctx, c->path, 1) == 1;
    unsigned long long identity[2] = {0, 0};
    FILE *f = host->open_read(host->ctx, c->path, identity);
    if (!f) {
        c->seen = c->counted = 0;
        return 0;
    }
    long long size = dw_size(f);
    size_t need = c->text ? strlen(c->text) : 0, kept = 0;
    if (size <= DW_WHOLE_FILE || !dw_continues(c, f, size, identity)) c->seen = c->counted = 0;
    memcpy(c->identity, identity, sizeof c->identity);
    long long at = c->seen;
    if (need && at >= (long long)need) at -= (long long)need - 1;
    static char buf[DW_MAX_TEXT + 65536];
    int held = 0;
    if (size > 0 && dw_seek(f, at)) {
        size_t got;
        while (!held && (got = fread(buf + kept, 1, 65536, f)) > 0) {
            size_t have = kept + got;
            if (need) {
                for (const char *p = buf, *end = buf + have; (size_t)(end - p) >= need; p++) {
                    p = memchr(p, c->text[0], (size_t)(end - p) - need + 1);
                    if (!p) break;
                    if (memcmp(p, c->text, need) == 0) { held = 1; break; }
                }
                kept = have < need - 1 ? have : need - 1;
                memmove(buf, buf + have - kept, kept);
            } else {
                for (size_t i = 0; i < got; i++) c->counted += buf[i] == '\n';
                held = c->counted >= c->lines;
            }
            at += (long long)got;
        }
        c->seen = at;
        c->tail_len = at < DW_TAIL ? (size_t)at : DW_TAIL;
        if (!dw_seek(f, at - (long long)c->tail_len) || fread(c->tail, 1, c->tail_len, f) != c->tail_len) c->seen = 0;
    }
    fclose(f);
    return held;
}

static void dw_say(const door_wait_host_t *host, int is_error, const char *what, const char *detail) {
    char line[1200];
    snprintf(line, sizeof line, "wait: %s%.1000s\n", what, detail ? detail : "");
    host->say(host->ctx, is_error, line);
}

static int dw_usage(const door_wait_host_t *host, const char *what, const char *arg) {
    dw_say(host, 1, what, arg);
    host->say(host->ctx, 1,
              "usage: coordinator-invoke --wait CONDITION... [--for SECONDS, default 600]\n"
              "  --file PATH                   PATH is there\n"
              "  --file PATH --contains TEXT   PATH holds TEXT, one left from an earlier run too\n"
              "  --file PATH --lines N         PATH has at least N lines\n"
              "  --gone PATH                   PATH is no longer there\n"
              "  --pid N                       process N has ended (Git Bash: /proc/$!/winpid)\n"
              "Several conditions: the first that holds ends the wait. 0 held, 1 time over, 2 usage, 3 no such process.\n");
    return 2;
}

int door_wait(int argc, const char *const *args, const door_wait_host_t *host) {
    dw_condition_t cond[DW_MAX];
    int n = 0;
    long long limit = 600, number = 0;
    memset(cond, 0, sizeof cond);
    for (int i = 0; i < argc; i += 2) {
        const char *flag = args[i], *value = i + 1 < argc ? args[i + 1] : NULL;
        if (!value || !*value) return dw_usage(host, "a value is missing after ", flag);
        dw_condition_t *last = n && cond[n - 1].kind == DW_FILE ? &cond[n - 1] : NULL;
        if (strcmp(flag, "--for") == 0) {
            if (!dw_number(value, 86400, &limit)) return dw_usage(host, "--for takes 0 to 86400 seconds, not ", value);
        } else if (strcmp(flag, "--contains") == 0 || strcmp(flag, "--lines") == 0) {
            if (!last || last->text || last->lines) return dw_usage(host, "no --file of its own stands before ", flag);
            if (flag[2] == 'c') {
                if (strlen(value) > DW_MAX_TEXT) return dw_usage(host, "the text is too long", NULL);
                last->text = value;
            } else if (!dw_number(value, 1000000000LL, &last->lines) || !last->lines) {
                return dw_usage(host, "--lines takes a number from 1, not ", value);
            }
        } else if (n == DW_MAX) {
            return dw_usage(host, "too many conditions", NULL);
        } else if (strcmp(flag, "--file") == 0 || strcmp(flag, "--gone") == 0) {
            cond[n].kind = flag[2] == 'f' ? DW_FILE : DW_GONE;
            cond[n++].path = value;
        } else if (strcmp(flag, "--pid") == 0) {
            if (!dw_number(value, 4294967295LL, &number) || !number) return dw_usage(host, "--pid takes a process id, not ", value);
            cond[n].kind = DW_PID;
            cond[n].path = value;
            cond[n++].pid = (unsigned long)number;
        } else {
            return dw_usage(host, "unknown: ", flag);
        }
    }
    if (!n) return dw_usage(host, "nothing to wait for", NULL);

    /* trap: Git Bash's `$!` is no Windows process id, so a process that is not there must not read as ended. */
    for (int i = 0; i < n; i++) {
        if (cond[i].kind != DW_PID) continue;
        int running = host->running(host->ctx, cond[i].pid);
        if (running == 1) continue;
        dw_say(host, 1, running ? "this process cannot be watched: "
                                : "not running at the start (ended already, or in Git Bash not the Windows id, see /proc/PID/winpid): ",
               cond[i].path);
        return 3;
    }

    for (int i = 0; i < n; i++) cond[i].absent_at_start = cond[i].kind == DW_GONE && !host->exists(host->ctx, cond[i].path, 0);
    long long start = host->now_ms(host->ctx);
    for (;;) {
        /* Read before the conditions: what happens in the last round still counts. */
        long long left = start + limit * 1000 - host->now_ms(host->ctx);
        for (int i = 0; i < n; i++) {
            dw_condition_t *c = &cond[i];
            int held = c->kind == DW_FILE   ? dw_file_holds(c, host)
                       : c->kind == DW_GONE ? host->exists(host->ctx, c->path, 0) == 0
                                            : host->running(host->ctx, c->pid) == 0;
            if (!held) continue;
            dw_say(host, 0, c->kind == DW_PID ? "ended: " : c->kind == DW_GONE ? (c->absent_at_start ? "gone (was not there at the start): " : "gone: ")
                            : c->text ? "text found in " : c->lines ? "lines reached in " : "there: ", c->path);
            return 0;
        }
        if (left <= 0) {
            dw_say(host, 1, "time over, nothing held", NULL);
            return 1;
        }
        host->pause(host->ctx, left < DW_ROUND_MS ? (int)left : DW_ROUND_MS);
    }
}
