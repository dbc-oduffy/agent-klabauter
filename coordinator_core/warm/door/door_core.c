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

static int parse_json_int(cursor_t *c, long *out) {
    skip_ws(c);
    const char *start = c->p;
    if (c->p < c->end && *c->p == '-') c->p++;
    while (c->p < c->end && *c->p >= '0' && *c->p <= '9') c->p++;
    if (c->p == start) return 0;
    *out = strtol(start, NULL, 10);
    return 1;
}


static int parse_result_object(cursor_t *c, result_fields_t *rf) {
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
        }
        free(key.data);
        if (!matched) {
            if (!skip_json_value(c)) return 0;
        }
    }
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
        if (strstr(line, want_session) && strstr(line, want_kind)) count++;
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
static int build_failure_envelope(buf_t *out, const char *detail, const char *event_name,
                                  const door_fail_note_t *note, int allowed) {
    buf_t text;
    if (!buf_init(&text, 512)) return 0;
    int kind = door_hook_failure_kind(detail);
    int ok = build_failure_text(&text, kind, allowed, note);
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
            if (stat(probe, &st) == 0) { ok = buf_append(out, cwd.data, n) && buf_append(out, "", 1); break; }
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
    return mkdir(path, mode) == 0 || errno == EEXIST;
}

/* The id of a pending `<id>.json` in `dir` whose payload asks what `key` names; 1 found. */
static int spool_pending_duplicate(const char *dir, const char *key, char out_id[17]) {
    DIR *d = opendir(dir);
    if (!d) return 0;
    int found = 0;
    struct dirent *e;
    while (!found && (e = readdir(d)) != NULL) {
        if (strlen(e->d_name) != 16 + 5 || memcmp(e->d_name + 16, ".json", 6) != 0) continue;
        char path[4096 + 96];
        snprintf(path, sizeof path, "%s/%s", dir, e->d_name);
        FILE *fh = fopen(path, "rb");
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
    int fd = open(path, O_WRONLY | O_CREAT | O_EXCL, 0600);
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
        unlink(path);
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
                if (PC_STAT(path, &st) == 0) ctx->git_state = 1;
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
    return n > 0 && (size_t)n < sizeof p && stat(p, &st) == 0;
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
    const char *base = getenv("CLAUDE_HOME");
    if (!base || !base[0]) base = getenv("USERPROFILE");
    if (!base || !base[0]) base = getenv("HOME");
    const char *sh = getenv("COORDINATOR_SETTINGS_HOME");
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
    const char *dir = getenv(PC_STATE_DIR_ENV);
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
    FILE *f = fopen(ptr, "rb");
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
    if (PC_STAT(path, &st) != 0) return 0;
    double age = difftime(time(NULL), st.st_mtime);
    if (age < 0 || age > PC_VERDICT_MAX_AGE_S) return 0;
    if (st.st_size <= 0 || st.st_size > PC_VERDICT_MAX_BYTES) return 0;

    FILE *f = fopen(path, "rb");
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
 * class (DR-310 scope: push/PR to a remote, p4 submit/shelve, branch/stash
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

static int di_command_is_irreversible(const char *cmd, size_t len) {
    return di_walk(cmd, len, 0, di_shape_segment, 0);
}

/* NATIVE GUARD LEG -- deny cases of three state-free Python guards, run when no
 * warm verdict is reachable. Each matcher mirrors one guard's deny predicate:
 * `bash_guards/block_empty_source_push.py`, `block_worktree_creation.py`,
 * `guard_uncapped_pytest_plugin.py`. Not a row of the shape table above: that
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

typedef struct {
    const char *name;
    di_seg_fn match;
    int ps_dialect;
    const char *needle;
    const char *needle2;
    const char *override_env;
    const char *reason;
} door_native_guard_row_t;

static const door_native_guard_row_t door_native_guard_rows[] = {
    { "block-empty-source-push", dg_push_deny, 0, "push", NULL, "COORDINATOR_OVERRIDE_PUSH_DELETE",
      "BLOCKED by block-empty-source-push: `git push` can delete a remote ref (--delete, an empty or "
      "unresolved source). Push an explicit 40-char sha or branch name." },
    { "block-worktree-creation", dg_worktree_deny, 1, "worktree", NULL, NULL,
      "BLOCKED by block-worktree-creation: git worktree creation is banned fleet-wide. "
      "Use `git worktree list`, `remove` or `prune`." },
    { "guard-uncapped-pytest-plugin", dg_pytest_deny, 0, "pytest", "py.test", NULL,
      "BLOCKED by guard-uncapped-pytest-plugin: `pytest -p` loads an ad-hoc plugin with no process cap. "
      "Use `scoped-pytest --allow <target> -- <pytest args>`." },
};

static int dg_override_set(const char *env_s, const char *env_e, const char *name) {
    if (!env_s) {
        const char *v = getenv(name);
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

int door_native_guard_verdict(const char *payload, size_t plen, char *reason, size_t rcap) {
    if (reason && rcap) reason[0] = '\0';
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
    for (size_t k = 0; k < sizeof door_native_guard_rows / sizeof door_native_guard_rows[0] && !r; k++) {
        const door_native_guard_row_t *row = &door_native_guard_rows[k];
        if (!cmd.len || !(dg_has(cmd.data, cmd.len, row->needle) ||
                          (row->needle2 && dg_has(cmd.data, cmd.len, row->needle2))))
            continue;
        int mode = (ps && row->ps_dialect) ? DI_MODE_PS : DI_MODE_BASH;
        if (!di_walk(cmd.data, cmd.len, mode, row->match, 0)) continue;
        if (row->override_env && dg_override_set(env_s, env_e, row->override_env)) continue;
        r = 1;
        if (reason && rcap) snprintf(reason, rcap, "%s", row->reason);
    }
out:
    free(key.data); free(tool.data); free(event.data); free(cmd.data);
    return r;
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
    { "guard-runaway-spawn", "PreToolUse", "Bash|PowerShell", "command", "python&.py|nohup|setsid|disown|start-process|start&/b|git&gc|git&repack|owned-launch:", "" },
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
    buf_t event, tool, agent_id;
    int event_str, tool_str, agent_id_str;
    const char *ti_s, *ti_e;
} wa_payload_t;

static char wa_lc(char ch) {
    return (ch >= 'A' && ch <= 'Z') ? (char)(ch + 32) : ch;
}

static void wa_free(wa_payload_t *p) {
    free(p->event.data); free(p->tool.data); free(p->agent_id.data);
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
    int init = buf_init(&p->event, 16) + buf_init(&p->tool, 16) + buf_init(&p->agent_id, 16);
    if (init != 3) return 0;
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
    if (PC_STAT(path, &st) == 0) return (st.st_mode & S_IFMT) == S_IFDIR ? 2 : 1;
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
        unsigned long attrs = GetFileAttributesA(tmp);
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

#ifdef _WIN32
__declspec(dllimport) int __stdcall MultiByteToWideChar(unsigned, unsigned long, const char *, int, wchar_t *, int);
__declspec(dllimport) int __stdcall WideCharToMultiByte(unsigned, unsigned long, const wchar_t *, int, char *, int,
                                                        const char *, int *);
__declspec(dllimport) void *__stdcall CreateFileW(const wchar_t *, unsigned long, unsigned long, void *,
                                                  unsigned long, unsigned long, void *);
__declspec(dllimport) unsigned long __stdcall GetFinalPathNameByHandleW(void *, wchar_t *, unsigned long,
                                                                        unsigned long);
__declspec(dllimport) unsigned long __stdcall GetLastError(void);
__declspec(dllimport) int __stdcall CloseHandle(void *);
#endif

/* 1 with the resolved path in `dst`, 0 when `path` plainly does not exist, -1 on any other failure. */
static int wa_real_path(const char *path, char *dst, size_t cap) {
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
    FILE *f = fopen(file, "rb");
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
    const char *sh = getenv("COORDINATOR_SETTINGS_HOME");
    int w;
    if (sh && sh[0]) {
        w = snprintf(homes[1], sizeof homes[1], "%s", sh);
    } else {
        const char *base = getenv("CLAUDE_HOME");
#ifdef _WIN32
        if (!base || !base[0]) base = getenv("USERPROFILE");
#endif
        if (!base || !base[0]) base = getenv("HOME");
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

/* 1 when the named probe proves the script could not apply; an unknown probe or any error is 0. */
static int wa_probe_cannot_apply(const char *probe, const wa_payload_t *p) {
    if (!*probe) return 0;
    if (strcmp(probe, "em-only") == 0) return p->agent_id_str && p->agent_id.len > 0;
    if (strcmp(probe, "split-dir") == 0) return wa_probe_split_dir(p);
    if (strcmp(probe, "external-workspace") == 0) return wa_probe_external_workspace(p);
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

int door_when_applies(const char *legs, const char *payload, size_t len) {
    const size_t nrows = sizeof door_leg_rules / sizeof door_leg_rules[0];
    if (!legs || !*legs || !payload || len == 0 || len > DOOR_STDIN_MAX_BYTES) return 1;
    for (const char *l = legs;;) {
        const char *comma = strchr(l, ',');
        size_t ln = comma ? (size_t)(comma - l) : strlen(l);
        int known = 0;
        for (size_t k = 0; k < nrows && !known; k++)
            known = ln && wa_list_has(door_leg_rules[k].leg, l, ln);
        if (!known) return 1;
        if (!comma) break;
        l = comma + 1;
    }
    wa_payload_t p;
    int r = 1, doubt = 0;
    if (!wa_parse(payload, len, &p) || !p.event_str || !p.tool_str || p.tool.len > WA_TOOL_MAX_BYTES) goto out;
    r = 0;
    for (const char *l = legs; !r && !doubt;) {
        const char *comma = strchr(l, ',');
        size_t ln = comma ? (size_t)(comma - l) : strlen(l);
        for (size_t k = 0; k < nrows && !r && !doubt; k++) {
            const door_leg_rule_t *row = &door_leg_rules[k];
            if (wa_list_has(row->leg, l, ln) && wa_row_could_apply(row, &p, &doubt))
                r = 1;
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

int door_payload_irreversible_command(const char *payload, size_t plen, char *dst, size_t cap) {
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
    const char *ti_s = NULL, *ti_e = NULL, *vs, *ve;
    int pr;
    while ((pr = pc_obj_next(&c, &key, &vs, &ve)) == 1) {
        cursor_t sub = { vs, ve };
        if (pc_key_is(&key, "tool_name") && *vs == '"') {
            tool.len = 0;
            if (!parse_json_string(&sub, &tool)) goto out;
        } else if (pc_key_is(&key, "hook_event_name") && *vs == '"') {
            event.len = 0;
            if (!parse_json_string(&sub, &event)) goto out;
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
                r = di_command_is_irreversible(cmd.data, cmd.len);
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

void door_irreversible_unchecked_reason(char *dst, size_t cap, const char *detail, const char *command) {
    snprintf(dst, cap,
             "coordinator-door: irreversible-shaped command allowed UNCHECKED, no engine verdict (%s): %s",
             (detail && *detail) ? detail : "no detail",
             (command && *command) ? command : "(command not captured)");
}
