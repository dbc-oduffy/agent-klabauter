/*
 * door_posix.c -- the macOS/POSIX twin of door.c: the native fast path to
 * an already-running warm engine.
 *
 * Spec backlink: state/handoffs/2026-08-21_103635_reaching-the-warm-engine.md
 *
 * ===================== READ THIS FIRST: VERIFIED ON macOS =================
 * Built and run on macOS (arm64) on 2026-08-22: `door_core_selftest`
 * passes, this file compiles clean under `-Wall -Wextra -std=c11`, and the
 * POSIX read-deadline test suite passes 7/7. Numbers still cited from a
 * Windows measurement of door.c are labeled as such where they appear --
 * kept because the budget they justify is an ENGINE budget (a Python-side
 * constant) rather than a hardware one. See README-posix.md for the build
 * command, what was run, and what remains unmeasured.
 * =========================================================================
 *
 * WHAT THIS IS. The same relay door.c is: argv in, one JSON-RPC line to a
 * resident warm server, its stdout/stderr/exit_code back out, no
 * interpreter start and no imports on the way. It does not parse the CLI
 * surface, does not know any op's semantics, and does not implement
 * retry/backoff/spawn logic -- it relays argv to `invoke.from_argv` and
 * lets the server, which already owns argparse, do the translation.
 *
 * THE SAFETY PROPERTY, unchanged from door.c and the reason most of this
 * file is plumbing rather than socket I/O: this is a fast path ONLY. On any
 * doubt BEFORE the request is delivered -- no resolvable engine root,
 * unreadable stamp, socket absent, connect refused, socket directory not
 * private, short write, anything unanticipated -- it falls through to the
 * original argv against the existing Python entrypoint, unchanged, so
 * behaviour can never regress, only speed changes. A fallback is normal
 * operation, not an error, so the ordinary fallback path prints nothing.
 *
 * AND THE HARD LINE THAT OUTRANKS IT: once the request has been fully
 * written to the socket, this door NEVER falls through again. The server
 * may already be executing it, and re-running a mutation cold is the
 * 2026-08-19 double-commit defect. Every post-delivery failure emits the
 * `-32004` "warm dispatch indeterminate" envelope on stdout and exits
 * nonzero. The single exception is `is_provably_undispatched()`
 * (door_core.h), whose semantics are shared with door.c verbatim rather
 * than re-derived here.
 *
 * ---------------------------------------------------------------------
 * TRANSPORT -- what replaces the Windows named pipe, and why.
 *
 * Windows: `\\.\pipe\coordinator-core.<sid>.<clone-hash>.<token>`, ACL'd by
 * an SDDL string granting only SYSTEM, Administrators and the calling
 * user's SID. The IDENTITY is IN THE NAME, and the kernel enforces the ACL
 * on connect.
 *
 * POSIX: a `SOCK_STREAM` Unix domain socket at
 *   <runtime-base>/coordinator/warm/<clone-hash>/<engine-token>.sock
 * and the identity is NOT in the name -- it is enforced on the CONTAINING
 * DIRECTORY, which must be a directory, owned by `getuid()`, with no group
 * or other permission bits set (mode & 0077 == 0). That directory is the
 * security boundary, not the socket file's own mode: macOS and the BSDs do
 * not reliably enforce a Unix-socket file's permission bits on `connect()`,
 * so a door that checked only the socket's mode would be checking nothing
 * on its primary target platform. `dir_is_private()` below is therefore the
 * analog of the SDDL ACL, and a directory that fails it is pre-delivery
 * doubt like any other -- fall through, never connect.
 *
 * <runtime-base> mirrors `warm/breadcrumb.py :: _runtime_base()` EXACTLY as
 * that function is written today -- `$COORDINATOR_WARM_RUNTIME_BASE`
 * (stripped of leading/trailing whitespace, same as Python's `.strip()`)
 * if set and non-empty after stripping, else `$LOCALAPPDATA` (never set on
 * POSIX, honoured anyway so the two implementations are the same
 * function), else `$HOME/.cache`. The `<clone-hash>` component is
 * `svc_dir()`'s own, same derivation. This is deliberately NOT a second
 * scheme invented for the door: the server writes its breadcrumb under
 * that path today, and a door that guessed differently would connect to
 * nothing forever while looking healthy.
 *
 * `$XDG_RUNTIME_DIR` IS DELIBERATELY NOT A CANDIDATE, ON EITHER SIDE. See
 * `_runtime_base()`'s docstring: this is a two-implementation agreement,
 * the binder (Python) and the door (C) must derive the SAME path, and a
 * path they disagree about raises NO ERROR ANYWHERE -- the door finds
 * nothing, falls through to cold dispatch forever, and every surface stays
 * green while the warm engine is silently unreachable. PM-locked
 * 2026-08-21. It is a contract, not a preference: an XDG branch added on
 * one side only is exactly the failure this file exists to avoid, so
 * changing it means changing both halves in one move, never one alone.
 *
 * SOCKET PATH LENGTH is a hard, silent POSIX limit: `sun_path` is 104 bytes
 * on macOS and 108 on Linux, and a too-long path does not error usefully,
 * it truncates. `socket_path_for()` refuses (fall through) rather than
 * connecting to a truncated name.
 *
 * ---------------------------------------------------------------------
 * WHAT WAS DELETED RATHER THAN PORTED, and why that is not a gap:
 *   - `quote_arg_w()` (~49 lines of Windows command-line quoting). POSIX
 *     `posix_spawnp` takes an argv ARRAY. There is no command line to build
 *     and therefore no quoting bug to port.
 *   - `wide_to_utf8` / `utf8_to_wide`. POSIX argv, env, and paths are
 *     already UTF-8 bytes; the conversion layer does not exist here.
 *   - `current_user_sid_w()`. Replaced by `getuid()` -- but note where it
 *     went: on Windows the SID is a NAME component, on POSIX the uid is a
 *     directory OWNERSHIP check. Same boundary, different enforcement
 *     point, which is why the socket path carries no uid.
 */

/* Feature-test macros, ahead of every include (must precede the first
 * system header in the translation unit, including headers pulled in by
 * door_core.h/door_env_set.h). Without one, glibc under `-std=c11` hides
 * CLOCK_MONOTONIC (needs POSIX.1b, >=199309L) and O_CLOEXEC (needs
 * POSIX.1-2008, >=200809L) even though both are used below -- this file
 * built clean on macOS, where Apple's headers are not gated the same way,
 * and was never compiled against glibc's strict-conformance path. 200809L
 * covers both. _DARWIN_C_SOURCE keeps macOS's BSD extensions visible
 * alongside it; glibc ignores the macro it doesn't recognize. */
#ifndef _POSIX_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#endif
#ifndef _DARWIN_C_SOURCE
#define _DARWIN_C_SOURCE
#endif
/* `realpath()` (used by `resolve_engine_root()` to canonicalise a LITERAL
 * symlink root fresh on every invocation) is a glibc `__USE_MISC` /
 * `__USE_XOPEN2K8` declaration -- `_POSIX_C_SOURCE=200809L` alone does not
 * set either without `_XOPEN_SOURCE` also defined, and this file already
 * relies on plain `_POSIX_C_SOURCE` above. `_DEFAULT_SOURCE` sets
 * `__USE_MISC` unconditionally and is a no-op on macOS, where realpath is
 * always declared. */
#ifndef _DEFAULT_SOURCE
#define _DEFAULT_SOURCE
#endif
/* `hook_engine_alive()` takes the SO_PEERCRED branch on Linux (the macro comes
 * from <asm/socket.h> regardless of feature macros), but glibc declares
 * `struct ucred` only under `_GNU_SOURCE`; without it the door does not
 * compile on Linux at all. */
#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif

#include "door_core.h"
#include "door_env_set.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <pthread.h>
#include <setjmp.h>
#include <signal.h>
#include <stdarg.h>
#include <stddef.h>
#include <spawn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <time.h>
#include <unistd.h>

#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <sys/wait.h>

#if defined(__APPLE__)
#include <mach-o/dyld.h>
#include <libproc.h>
#include <sys/proc.h>
#endif

extern char **environ;

#ifndef PATH_MAX
#define PATH_MAX 4096
#endif

/* ---- baked at build time by build_posix.py (placeholder substitution).
 * An unresolvable engine root makes `fall_through()` REFUSE loudly rather
 * than guess. */
#ifndef PYTHON_BIN
#define PYTHON_BIN "__PYTHON_BIN__"
#endif

/* Everything one call writes. Code reaches a member by the `g_` name defined
 * over it where that state is documented. A thread that serves a call must be
 * given the call's context: a new thread otherwise sees the one-shot one. */
typedef struct door_call {
    struct door_serve_io *serve; /* NULL in one-shot: every wrapper makes the original call */
    char own_basename[PATH_MAX];
    int own_basename_ok;
    char rung_note[3][PATH_MAX + 96];
    int connect_no_server;
    int connect_wedged;
    int door_hook_mode;
    int relay_mode;
    const char *relay_payload;
    size_t relay_payload_len;
    int door_advisory;
    const char *hook_payload;
    size_t hook_payload_len;
    char hook_op[128];
    int hook_read_total_ms;
    int hook_sign_ms;
    long long hook_read_started_ms;
    long long call_started_ms;
    const char *leg;
    int submission_kind;
    long long leg_started_ms;
    volatile sig_atomic_t wd_delivered;
    volatile sig_atomic_t wd_reply_read;
    volatile sig_atomic_t wd_child_phase;
    volatile pid_t wd_child;
    volatile sig_atomic_t wd_child_is_group;
    volatile unsigned wd_budget_s;
    const char *wd_delete_answer;
    const char *wd_loss_answer;
    const char *wd_loss_line;
    int log_for_deadline;
    char fail_log_path[PATH_MAX + 32];
    char looked_in[PATH_MAX];
    int fail_logged[DOOR_FAIL_COUNT];
    int fail_open_denied;
    char svc_dir[PATH_MAX];
    int submit_deny_off;
    int precheck_armed;
    buf_t precheck_env;
    int no_verdict;
    int engine_named;
    int native_lost;
} door_call_t;

static door_call_t door_call_one_shot = {
    .leg = "-",
    .submission_kind = DOOR_SUBMISSION_NONE,
};

static __thread door_call_t *door_call_current = &door_call_one_shot;

static door_call_t *door_call(void) { return door_call_current; }

#define DOOR_NORETURN __attribute__((noreturn))

/* BEGIN door call wrappers
 *
 * Every call that reads or writes process-wide state goes through here: the
 * macros at the end of the block reroute the original names. Outside a serve
 * request each wrapper makes the original call. A new kind of such call needs
 * a wrapper here, not a direct call below.
 *
 * A serve request has one acting thread at a time, its `turn`: 0 the request,
 * then one more for each deadline that passed. That mirrors the one-shot door,
 * where an alarm handler stops what it interrupts. A thread whose turn has
 * passed ends at its next wrapped call. */

#define DOOR_TURNS 3
#define DOOR_TIMER DOOR_TURNS
#define DOOR_SERVE_FDS 32
/* Direct starts one request can have running at once, beside each other. */
#define DOOR_BESIDE_MAX 16
#define DOOR_ACT_SETTLE_MS 500
#define DOOR_NUDGE_MS 20
#define DOOR_THREAD_STACK (8u << 20)

struct door_serve_block {
    struct door_serve_block *next;
    union { void *p; long long l; double d; } data[];
};

typedef struct {
    struct door_serve_io *io;
    void (*run)(void);
    pthread_t id;
    int alive;
} door_serve_worker_t;

/* What one `--serve` request has in place of its own process. Read or changed
 * under `lock` once its threads run. */
typedef struct door_serve_io {
    pthread_mutex_t lock;
    pthread_cond_t wake;
    door_call_t *call;
    char **env;             /* `NAME=value`, NULL-terminated; every string and array owned */
    size_t envc, env_cap;
    const char *cwd;        /* absolute, owned */
    const char *in;         /* borrowed */
    size_t in_len, in_off;
    buf_t out, err;
    const char *lost;       /* why there is no answer to give, else NULL */
    struct door_serve_block *owned;
    int fds[DOOR_SERVE_FDS], fdc;
    pid_t child;            /* started and not yet reaped, else 0 */
    int child_is_group;
    pid_t beside[DOOR_BESIDE_MAX]; /* children on files, each its own group; 0 when free */
    int beside_next;        /* the next spawn is one of them */
    int capture[2], feed;   /* our ends of that child's streams, -1 when closed */
    unsigned child_std;     /* standard streams the next child's file actions name */
    long long deadline_ms;  /* the pending alarm, 0 for none */
    void (*on_alarm)(int);
    int turn, claimed, claimer;
    int acting;             /* spool writes in progress */
    int threads;
    door_serve_worker_t worker[DOOR_TURNS + 1];
    unsigned long seq;
    void (*answer)(struct door_serve_io *, long);
    void (*release)(struct door_serve_io *);
} door_serve_io_t;

static __thread int door_turn;
static __thread jmp_buf *door_thread_base;
/* Held while a descriptor exists that is not yet close-on-exec, and while a child starts. */
static pthread_mutex_t door_spawn_lock = PTHREAD_MUTEX_INITIALIZER;
/* The serve image's own path, "" in one-shot. Written before any request starts. */
static char door_serve_image[PATH_MAX];

static door_serve_io_t *door_io(void) { return door_call()->serve; }
static long long monotonic_ms(void);

/* Call under the lock. */
static int door_may_act(const door_serve_io_t *io) { return !io->claimed && door_turn >= io->turn; }

DOOR_NORETURN static void door_thread_end(void) { longjmp(*door_thread_base, 1); }

/* Takes the lock, or ends a thread whose turn has passed. */
static void door_act_lock(door_serve_io_t *io) {
    pthread_mutex_lock(&io->lock);
    if (door_may_act(io)) return;
    pthread_mutex_unlock(&io->lock);
    door_thread_end();
}

static void door_check(void) {
    door_serve_io_t *io = door_io();
    if (!io) return;
    door_act_lock(io);
    pthread_mutex_unlock(&io->lock);
}

/* A write of several steps, which a deadline waits for a moment rather than cut in half. */
static void door_act_begin(void) {
    door_serve_io_t *io = door_io();
    if (!io) return;
    door_act_lock(io);
    io->acting++;
    pthread_mutex_unlock(&io->lock);
}

static void door_act_end(void) {
    door_serve_io_t *io = door_io();
    if (!io) return;
    pthread_mutex_lock(&io->lock);
    io->acting--;
    pthread_cond_broadcast(&io->wake);
    pthread_mutex_unlock(&io->lock);
}

/* `ms` below 0 waits without limit. Call under the lock. */
static void door_cond_wait(pthread_cond_t *cond, pthread_mutex_t *lock, long long ms) {
    struct timespec t;
    if (ms < 0) { pthread_cond_wait(cond, lock); return; }
#ifdef __APPLE__
    t.tv_sec = (time_t)(ms / 1000);
    t.tv_nsec = (long)(ms % 1000) * 1000000L;
    pthread_cond_timedwait_relative_np(cond, lock, &t);
#else
    long long at = monotonic_ms() + ms;
    t.tv_sec = (time_t)(at / 1000);
    t.tv_nsec = (long)(at % 1000) * 1000000L;
    pthread_cond_timedwait(cond, lock, &t);
#endif
}

static int door_cond_init(pthread_cond_t *cond) {
#ifdef __APPLE__
    return pthread_cond_init(cond, NULL) == 0;
#else
    pthread_condattr_t attr;
    if (pthread_condattr_init(&attr) != 0) return 0;
    int ok = pthread_condattr_setclock(&attr, CLOCK_MONOTONIC) == 0 && pthread_cond_init(cond, &attr) == 0;
    pthread_condattr_destroy(&attr);
    return ok;
#endif
}

static void *door_serve_own(door_serve_io_t *io, size_t n) {
    struct door_serve_block *b = (struct door_serve_block *)malloc(sizeof *b + n);
    if (!b) return NULL;
    pthread_mutex_lock(&io->lock);
    b->next = io->owned;
    io->owned = b;
    pthread_mutex_unlock(&io->lock);
    return b->data;
}

/* 1 iff `p` was handed out by door_serve_own and is now freed. */
static int door_serve_disown(door_serve_io_t *io, void *p) {
    struct door_serve_block *found = NULL;
    pthread_mutex_lock(&io->lock);
    for (struct door_serve_block **at = &io->owned; *at; at = &(*at)->next) {
        if ((void *)(*at)->data != p) continue;
        found = *at;
        *at = found->next;
        break;
    }
    pthread_mutex_unlock(&io->lock);
    free(found);
    return found != NULL;
}

/* A request frees at its end what the one-shot door leaves to process exit. */
static void *door_malloc(size_t n) { return door_io() ? door_serve_own(door_io(), n) : malloc(n); }

static void *door_calloc(size_t count, size_t size) {
    if (!door_io()) return calloc(count, size);
    void *p = door_serve_own(door_io(), count * size);
    if (p) memset(p, 0, count * size);
    return p;
}

/* `p` may also come from door_core.c. The payload is still read after the one-shot door is
 * done with it, so it goes with the request. */
static void door_free(void *p) {
    door_serve_io_t *io = door_io();
    if (io && p && (p == door_call()->hook_payload || p == door_call()->relay_payload ||
                    door_serve_disown(io, p))) {
        return;
    }
    free(p);
}

/* ---- environment and directory */

static char ***door_environ(void) { return door_io() ? &door_io()->env : &environ; }

static char *door_getenv(const char *name) {
    door_serve_io_t *io = door_io();
    if (!io) return getenv(name);
    size_t n = strlen(name);
    char *value = NULL;
    pthread_mutex_lock(&io->lock);
    for (size_t i = 0; i < io->envc && !value; i++) {
        if (strncmp(io->env[i], name, n) == 0 && io->env[i][n] == '=') value = io->env[i] + n + 1;
    }
    pthread_mutex_unlock(&io->lock);
    return value;
}

static int door_serve_env_push(door_serve_io_t *io, char *entry) {
    if (io->envc + 1 >= io->env_cap) {
        size_t cap = io->env_cap ? io->env_cap * 2 : 128;
        char **grown = (char **)door_serve_own(io, cap * sizeof *grown);
        if (!grown) return 0;
        if (io->envc) memcpy(grown, io->env, io->envc * sizeof *grown);
        io->env = grown;
        io->env_cap = cap;
    }
    io->env[io->envc++] = entry;
    io->env[io->envc] = NULL;
    return 1;
}

static int door_setenv(const char *name, const char *value, int overwrite) {
    door_serve_io_t *io = door_io();
    if (!io) return setenv(name, value, overwrite);
    size_t n = strlen(name), need = n + strlen(value) + 2;
    char *entry = (char *)door_serve_own(io, need);
    if (!entry) { errno = ENOMEM; return -1; }
    snprintf(entry, need, "%s=%s", name, value);
    for (size_t i = 0; i < io->envc; i++) {
        if (strncmp(io->env[i], entry, n + 1) != 0) continue;
        if (overwrite) io->env[i] = entry;
        return 0;
    }
    return door_serve_env_push(io, entry) ? 0 : -1;
}

static char *door_getcwd(char *out, size_t cap) {
    door_serve_io_t *io = door_io();
    if (!io) return getcwd(out, cap);
    size_t n = strlen(io->cwd) + 1;
    if (n > cap) { errno = ERANGE; return NULL; }
    return (char *)memcpy(out, io->cwd, n);
}

/* The path to open for `path`: a relative one is under the request's directory. */
static const char *door_path(const char *path) {
    door_serve_io_t *io = door_io();
    if (!io || path[0] == '/' || path[0] == '\0') return path;
    size_t need = strlen(io->cwd) + strlen(path) + 2;
    char *full = (char *)door_serve_own(io, need);
    if (!full) return "";
    snprintf(full, need, "%s/%s", io->cwd, path);
    return full;
}

static int door_stat(const char *path, struct stat *st) { return stat(door_path(path), st); }
static int door_lstat(const char *path, struct stat *st) { return lstat(door_path(path), st); }
static int door_access(const char *path, int mode) { return access(door_path(path), mode); }
static DIR *door_opendir(const char *path) { return opendir(door_path(path)); }
static char *door_realpath(const char *path, char *out) { return realpath(door_path(path), out); }

static int door_mkdir(const char *path, mode_t mode) {
    door_check();
    return mkdir(door_path(path), mode);
}

/* The image is read once: after a release replaces the file, the link names a deleted one. */
static ssize_t door_readlink(const char *path, char *out, size_t cap) {
    if (!door_io() || strcmp(path, "/proc/self/exe") != 0) return readlink(door_path(path), out, cap);
    size_t n = strlen(door_serve_image);
    if (n > cap) n = cap;
    memcpy(out, door_serve_image, n);
    return (ssize_t)n;
}

#ifdef __APPLE__
static int door_NSGetExecutablePath(char *out, uint32_t *size) {
    if (!door_io()) return _NSGetExecutablePath(out, size);
    size_t n = strlen(door_serve_image) + 1;
    if (n > *size) return -1;
    memcpy(out, door_serve_image, n);
    return 0;
}

static int door_proc_pidpath(int pid, void *out, uint32_t size) {
    if (!door_io()) return proc_pidpath(pid, out, size);
    return snprintf((char *)out, size, "%s", door_serve_image);
}
#endif

/* ---- descriptors */

static int door_fd_keep(door_serve_io_t *io, int fd) {
    if (fd < 0) return fd;
    pthread_mutex_lock(&io->lock);
    if (io->fdc < DOOR_SERVE_FDS) io->fds[io->fdc++] = fd;
    pthread_mutex_unlock(&io->lock);
    return fd;
}

static int door_close(int fd) {
    door_serve_io_t *io = door_io();
    if (io) {
        pthread_mutex_lock(&io->lock);
        for (int i = 0; i < io->fdc; i++) {
            if (io->fds[i] == fd) { io->fds[i] = io->fds[--io->fdc]; break; }
        }
        pthread_mutex_unlock(&io->lock);
    }
    return close(fd);
}

static int door_open(const char *path, int flags, ...) {
    mode_t mode = 0;
    if (flags & O_CREAT) {
        va_list args;
        va_start(args, flags);
        mode = (mode_t)va_arg(args, int);
        va_end(args);
    }
    door_serve_io_t *io = door_io();
    if (!io) return open(path, flags, mode);
    const char *full = door_path(path);
    door_act_lock(io);
    int fd = open(full, flags | O_CLOEXEC, mode);
    pthread_mutex_unlock(&io->lock);
    return door_fd_keep(io, fd);
}

static int door_socket(int domain, int type, int protocol) {
    door_serve_io_t *io = door_io();
    if (!io) return socket(domain, type, protocol);
    door_check();
    pthread_mutex_lock(&door_spawn_lock);
    int fd = socket(domain, type, protocol);
    if (fd >= 0) (void)fcntl(fd, F_SETFD, FD_CLOEXEC);
    pthread_mutex_unlock(&door_spawn_lock);
    return door_fd_keep(io, fd);
}

static int door_pipe(int ends[2]) {
    door_serve_io_t *io = door_io();
    if (!io) return pipe(ends);
    door_check();
    pthread_mutex_lock(&door_spawn_lock);
    int rc = pipe(ends);
    if (rc == 0) {
        (void)fcntl(ends[0], F_SETFD, FD_CLOEXEC);
        (void)fcntl(ends[1], F_SETFD, FD_CLOEXEC);
    }
    pthread_mutex_unlock(&door_spawn_lock);
    if (rc != 0) return rc;
    door_fd_keep(io, ends[0]);
    door_fd_keep(io, ends[1]);
    return 0;
}

static int door_connect(int fd, const struct sockaddr *addr, socklen_t len) {
    door_check();
    return connect(fd, addr, len);
}

/* `fd` does not block, so the check and the send are one step. */
static ssize_t door_send(int fd, const void *data, size_t len, int flags) {
    door_serve_io_t *io = door_io();
    if (!io) return send(fd, data, len, flags);
    door_act_lock(io);
    ssize_t n = send(fd, data, len, flags);
    int error = errno;
    pthread_mutex_unlock(&io->lock);
    errno = error;
    return n;
}

static ssize_t door_recv(int fd, void *out, size_t cap, int flags) {
    door_check();
    return recv(fd, out, cap, flags);
}

/* ---- standard streams, and those of a child */

/* Call under the lock. */
static void door_stream_put(door_serve_io_t *io, int fd, const char *data, size_t len) {
    if (!buf_append(fd == STDERR_FILENO ? &io->err : &io->out, data, len)) io->lost = "out of memory";
}

/* Takes what the child has written so far. Call under the lock. */
static void door_capture_take(door_serve_io_t *io) {
    char chunk[4096];
    for (int i = 0; i < 2; i++) {
        while (io->capture[i] >= 0) {
            ssize_t n = read(io->capture[i], chunk, sizeof chunk);
            if (n > 0) { door_stream_put(io, STDOUT_FILENO + i, chunk, (size_t)n); continue; }
            if (n < 0 && errno == EINTR) continue;
            if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) break;
            close(io->capture[i]);
            io->capture[i] = -1;
        }
    }
}

/* Writes what the child will take of the request's stdin. Call under the lock. */
static void door_feed_some(door_serve_io_t *io) {
    while (io->feed >= 0) {
        size_t left = io->in_len - io->in_off;
        ssize_t n = left ? write(io->feed, io->in + io->in_off, left) : -1;
        if (n > 0) { io->in_off += (size_t)n; continue; }
        if (left && n < 0 && errno == EINTR) continue;
        if (left && n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) return;
        close(io->feed);
        io->feed = -1;
    }
}

/* The child has ended: a grandchild that holds its pipes open is not waited for. */
static void door_capture_end(door_serve_io_t *io) {
    pthread_mutex_lock(&io->lock);
    if (door_may_act(io)) {
        door_capture_take(io);
        for (int i = 0; i < 2; i++) {
            if (io->capture[i] >= 0) close(io->capture[i]);
            io->capture[i] = -1;
        }
        if (io->feed >= 0) close(io->feed);
        io->feed = -1;
    }
    pthread_mutex_unlock(&io->lock);
}

/* poll() on `want` (may be NULL), serving the child's streams meanwhile. With no `want`, returns 1
 * as soon as one of those moved. */
static int door_pump(struct pollfd *want, int timeout_ms) {
    door_serve_io_t *io = door_io();
    long long until = monotonic_ms() + timeout_ms;
    for (;;) {
        struct pollfd all[4];
        memset(all, 0, sizeof all);
        all[0].fd = want ? want->fd : -1;
        all[0].events = want ? want->events : 0;
        door_act_lock(io);
        for (int i = 0; i < 2; i++) { all[1 + i].fd = io->capture[i]; all[1 + i].events = POLLIN; }
        all[3].fd = io->feed;
        all[3].events = POLLOUT;
        pthread_mutex_unlock(&io->lock);
        long long left = timeout_ms < 0 ? -1 : until - monotonic_ms();
        if (timeout_ms >= 0 && left < 0) left = 0;
        int ready = poll(all, 4, (int)left);
        if (ready <= 0) return ready;
        door_act_lock(io);
        if (all[1].revents || all[2].revents) door_capture_take(io);
        if (all[3].revents) door_feed_some(io);
        pthread_mutex_unlock(&io->lock);
        if (!want) return 1;
        if (all[0].revents) { want->revents = all[0].revents; return 1; }
    }
}

static int door_nanosleep(const struct timespec *t, struct timespec *rest) {
    door_check();
    return nanosleep(t, rest);
}

static int door_poll(struct pollfd *fds, nfds_t count, int timeout_ms) {
    if (!door_io()) return poll(fds, count, timeout_ms);
    if (count == 1) return door_pump(fds, timeout_ms);
    struct timespec t = {timeout_ms / 1000, (long)(timeout_ms % 1000) * 1000000L};
    return door_nanosleep(&t, NULL);
}

static ssize_t door_read(int fd, void *out, size_t cap) {
    door_serve_io_t *io = door_io();
    if (!io) return read(fd, out, cap);
    door_act_lock(io);
    size_t n = io->in_len - io->in_off;
    if (n > cap) n = cap;
    if (fd == STDIN_FILENO) {
        memcpy(out, io->in + io->in_off, n);
        io->in_off += n;
    }
    pthread_mutex_unlock(&io->lock);
    return fd == STDIN_FILENO ? (ssize_t)n : read(fd, out, cap);
}

DOOR_NORETURN static void door_exit_now(int code);

static ssize_t door_write(int fd, const void *data, size_t len) {
    door_serve_io_t *io = door_io();
    if (!io) return write(fd, data, len);
    if (fd == STDOUT_FILENO || fd == STDERR_FILENO) {
        door_act_lock(io);
        door_stream_put(io, fd, (const char *)data, len);
        int lost = io->lost != NULL;
        pthread_mutex_unlock(&io->lock);
        if (lost) door_exit_now(1);
        return (ssize_t)len;
    }
    struct stat st;
    if (fstat(fd, &st) == 0 && S_ISFIFO(st.st_mode)) {
        /* A pipe with room takes PIPE_BUF bytes without blocking, so none of this waits under the lock. */
        struct pollfd room = {.fd = fd, .events = POLLOUT};
        if (door_pump(&room, -1) < 0) return -1;
        if (len > PIPE_BUF) len = PIPE_BUF;
    }
    door_act_lock(io);
    ssize_t n = write(fd, data, len);
    int error = errno;
    pthread_mutex_unlock(&io->lock);
    errno = error;
    return n;
}

__attribute__((format(printf, 2, 3))) static int door_fprintf(FILE *stream, const char *format, ...) {
    va_list args;
    va_start(args, format);
    if (!door_io()) {
        int n = vfprintf(stream, format, args);
        va_end(args);
        return n;
    }
    char *text = NULL;
    int n = vasprintf(&text, format, args);
    va_end(args);
    if (n < 0) return n;
    door_write(STDERR_FILENO, text, (size_t)n);
    free(text);
    return n;
}

static int door_fputs(const char *text, FILE *stream) {
    if (!door_io()) return fputs(text, stream);
    door_write(STDERR_FILENO, text, strlen(text));
    return 0;
}

static int door_isatty(int fd) { return door_io() ? 0 : isatty(fd); }

/* ---- children. The caller sets close-on-exec on nothing: every descriptor here already is. */

static int door_spawn_actions_init(posix_spawn_file_actions_t *actions) {
    if (door_io()) door_io()->child_std = 0;
    return posix_spawn_file_actions_init(actions);
}

static int door_spawn_actions_adddup2(posix_spawn_file_actions_t *actions, int fd, int to) {
    if (door_io() && to >= 0 && to <= 2) door_io()->child_std |= 1u << to;
    return posix_spawn_file_actions_adddup2(actions, fd, to);
}

/* The program `file` names for this request, as execvp finds it: 0 and `out`, or an errno. */
static int door_find_program(const char *file, char *out, size_t cap) {
    const char *cwd = door_io()->cwd;
    if (strchr(file, '/')) {
        int n = snprintf(out, cap, "%s%s%s", file[0] == '/' ? "" : cwd, file[0] == '/' ? "" : "/", file);
        return n > 0 && (size_t)n < cap ? 0 : ENAMETOOLONG;
    }
    const char *dir = door_getenv("PATH");
    int denied = 0;
    if (!dir) dir = "/bin:/usr/bin";
    for (int last = 0; !last;) {
        size_t len = strcspn(dir, ":");
        int absolute = dir[0] == '/';
        int n = snprintf(out, cap, "%s%s%.*s/%s", absolute ? "" : cwd, absolute || !len ? "" : "/", (int)len, dir, file);
        struct stat st;
        if (n > 0 && (size_t)n < cap && stat(out, &st) == 0 && S_ISREG(st.st_mode)) {
            if (access(out, X_OK) == 0) return 0;
            denied = 1;
        }
        last = dir[len] == '\0';
        dir += len + 1;
    }
    return denied ? EACCES : ENOENT;
}

/* Waits for a child nobody else waits for, so it leaves no zombie in a process that stays. */
static void *door_reap_detached(void *pid) {
    while (waitpid((pid_t)(intptr_t)pid, NULL, 0) < 0 && errno == EINTR) {}
    return NULL;
}

static int door_thread_start(pthread_t *id, void *(*run)(void *), void *arg) {
    pthread_attr_t attr;
    if (pthread_attr_init(&attr) != 0) return 0;
    int ok = pthread_attr_setstacksize(&attr, DOOR_THREAD_STACK) == 0 &&
             pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED) == 0 &&
             pthread_create(id, &attr, run, arg) == 0;
    pthread_attr_destroy(&attr);
    return ok;
}

/* `<image> --serve-start-detached server|restart`: the process between serve and an engine. */
#define DOOR_START_DETACHED_ARG "--serve-start-detached"

/* The index of `pid` among the children running beside each other (0 finds a free one), or -1. */
static int door_beside_find(const door_serve_io_t *io, pid_t pid) {
    for (int i = 0; i < DOOR_BESIDE_MAX; i++) {
        if (io->beside[i] == pid) return i;
    }
    return -1;
}

/* In serve the child gets the request's directory, and a pipe for each standard stream its file
 * actions do not name. One that names all three is an engine start, unless it is marked as running
 * beside others on files. Serve is never an engine's parent, because Claude Code ends serve's whole
 * process tree: a go-between starts it and exits. */
static int door_spawnp(pid_t *pid, const char *file, const posix_spawn_file_actions_t *given,
                       const posix_spawnattr_t *attr, char *const argv[], char *const env[]) {
    door_serve_io_t *io = door_io();
    if (!io) return posix_spawnp(pid, file, given, attr, argv, env);
    unsigned named = given ? io->child_std : 0;
    int beside = io->beside_next, slot = beside ? door_beside_find(io, 0) : -1;
    int detached = named == 7 && !beside;
    io->child_std = 0;
    io->beside_next = 0;
    if (beside && slot < 0) return EAGAIN;
    char program[PATH_MAX];
    int rc = door_find_program(detached ? door_serve_image : file, program, sizeof program);
    if (rc != 0) return rc;
    char *through[4] = {door_serve_image, (char *)(uintptr_t)DOOR_START_DETACHED_ARG, NULL, NULL};
    if (detached) {
        through[2] = (char *)(uintptr_t)(argv[2] ? "restart" : "server");
        argv = through;
    }

    posix_spawn_file_actions_t own, *actions = (posix_spawn_file_actions_t *)(uintptr_t)given;
    if (!given) {
        if (posix_spawn_file_actions_init(&own) != 0) return ENOMEM;
        actions = &own;
    }
    int ends[3][2] = {{-1, -1}, {-1, -1}, {-1, -1}};
    for (int s = 0; s < 3 && rc == 0; s++) {
        if (named & (1u << s)) continue;
        if (door_pipe(ends[s]) != 0) { rc = errno; break; }
        rc = posix_spawn_file_actions_adddup2(actions, ends[s][s ? 1 : 0], s);
        if (rc == 0 && fcntl(ends[s][s ? 0 : 1], F_SETFL, O_NONBLOCK) != 0) rc = errno;
    }
    if (rc == 0) rc = posix_spawn_file_actions_addchdir_np(actions, io->cwd);

    if (rc == 0) {
        door_act_lock(io);
        pthread_mutex_lock(&door_spawn_lock);
        rc = posix_spawn(pid, program, actions, attr, argv, env);
        pthread_mutex_unlock(&door_spawn_lock);
        if (rc == 0 && beside) {
            io->beside[slot] = *pid;
        } else if (rc == 0 && !detached) {
            short flags = 0;
            io->child = *pid;
            io->child_is_group = attr && posix_spawnattr_getflags(attr, &flags) == 0 &&
                                 (flags & POSIX_SPAWN_SETPGROUP);
            for (int s = 0; s < 3; s++) {
                int mine = ends[s][s ? 0 : 1];
                if (mine < 0) continue;
                for (int i = 0; i < io->fdc; i++) {
                    if (io->fds[i] == mine) { io->fds[i] = io->fds[--io->fdc]; break; }
                }
                if (s) io->capture[s - 1] = mine; else io->feed = mine;
                ends[s][s ? 0 : 1] = -1;
            }
            door_feed_some(io);
        }
        pthread_mutex_unlock(&io->lock);
    }
    for (int s = 0; s < 3; s++) {
        if (ends[s][0] >= 0) door_close(ends[s][0]);
        if (ends[s][1] >= 0) door_close(ends[s][1]);
    }
    if (!given) posix_spawn_file_actions_destroy(&own);
    if (rc == 0 && detached) {
        pthread_t reaper;
        (void)door_thread_start(&reaper, door_reap_detached, (void *)(intptr_t)*pid);
    }
    return rc;
}

/* A signal goes only to this request's own child, and only until it is reaped: after that its pid
 * may be another process's. */
static int door_kill(pid_t target, int sig) {
    door_serve_io_t *io = door_io();
    if (!io || sig == 0) return kill(target, sig);
    door_act_lock(io);
    pid_t named = target < 0 ? -target : target;
    int ours = named > 0 && (named == io->child || door_beside_find(io, named) >= 0);
    int rc = -1;
    if (ours) rc = kill(target, sig);
    pthread_mutex_unlock(&io->lock);
    if (!ours) errno = ESRCH;
    return rc;
}

static pid_t door_waitpid(pid_t pid, int *status, int options) {
    door_serve_io_t *io = door_io();
    if (!io) return waitpid(pid, status, options);
    for (int nap = 1;; nap = nap < 32 ? nap * 2 : 50) {
        siginfo_t ended;
        memset(&ended, 0, sizeof ended);
        door_act_lock(io);
        int beside = pid > 0 ? door_beside_find(io, pid) : -1;
        if (io->child != pid && beside < 0) {
            pthread_mutex_unlock(&io->lock);
            errno = ECHILD;
            return -1;
        }
        int gone = waitid(P_PID, (id_t)pid, &ended, WEXITED | WNOHANG | WNOWAIT) == 0 && ended.si_pid == pid;
        if (gone) {
            /* A cut-off ends the whole group; the group id is only safe to name before the reap. */
            if (door_turn > 0 && (beside >= 0 || io->child_is_group)) kill(-pid, SIGKILL);
            while (waitpid(pid, status, 0) < 0 && errno == EINTR) {}
            if (beside >= 0) io->beside[beside] = 0;
            else io->child = 0;
        }
        pthread_mutex_unlock(&io->lock);
        if (gone) {
            if (beside < 0) door_capture_end(io);
            return pid;
        }
        if (options & WNOHANG) { (void)door_pump(NULL, 0); return 0; }
        if (door_pump(NULL, nap) > 0) nap = 1;
    }
}

/* ---- the end of a call, and its deadline */

/* Ends the request with `code`: exactly one of its threads gets to answer. */
static void door_serve_finish(door_serve_io_t *io, long code) {
    door_capture_end(io);
    pthread_mutex_lock(&io->lock);
    int mine = door_may_act(io);
    if (mine) {
        io->claimer = door_turn;
        __atomic_store_n(&io->claimed, 1, __ATOMIC_SEQ_CST);
    }
    pthread_cond_broadcast(&io->wake);
    pthread_mutex_unlock(&io->lock);
    if (mine) io->answer(io, code & 0xFF);
}

DOOR_NORETURN static void door_exit_now(int code) {
    if (!door_io()) _exit(code);
    door_serve_finish(door_io(), code);
    door_thread_end();
}

/* Ends a serve request with no answer line, on which the caller runs the one-shot door. An answer
 * would pass a call that no guard saw. Returns in one-shot. */
static void door_give_up(const char *why) {
    door_serve_io_t *io = door_io();
    if (!io) return;
    door_act_lock(io);
    if (!io->lost) io->lost = why;
    pthread_mutex_unlock(&io->lock);
    door_exit_now(1);
}

#define DOOR_LOST_GUARD "the guard could not be started"
#define DOOR_LOST_PIPES "out of pipes or threads"

static unsigned door_alarm(unsigned seconds) {
    door_serve_io_t *io = door_io();
    if (!io) return alarm(seconds);
    door_act_lock(io);
    io->deadline_ms = seconds ? monotonic_ms() + 1000LL * seconds : 0;
    pthread_cond_broadcast(&io->wake);
    pthread_mutex_unlock(&io->lock);
    return 0;
}

static int door_sigaction(int sig, const struct sigaction *act, struct sigaction *old) {
    door_serve_io_t *io = door_io();
    if (!io) return sigaction(sig, act, old);
    door_act_lock(io);
    io->on_alarm = act->sa_handler;
    pthread_mutex_unlock(&io->lock);
    return 0;
}

static int door_sigprocmask(int how, const sigset_t *set, sigset_t *old) {
    return door_io() ? 0 : sigprocmask(how, set, old);
}

typedef void (*door_sighandler_t)(int);
static door_sighandler_t door_signal(int sig, door_sighandler_t handler) {
    return door_io() ? SIG_DFL : signal(sig, handler);
}

/* Closes and frees what the request left. No thread of it runs any more. */
static void door_serve_io_free(door_serve_io_t *io) {
    for (int i = 0; i < io->fdc; i++) close(io->fds[i]);
    for (int i = 0; i < 2; i++) if (io->capture[i] >= 0) close(io->capture[i]);
    if (io->feed >= 0) close(io->feed);
    free((void *)(uintptr_t)io->call->hook_payload);
    if (io->call->relay_payload != io->call->hook_payload) free((void *)(uintptr_t)io->call->relay_payload);
    free(io->call->precheck_env.data);
    free(io->out.data);
    free(io->err.data);
    while (io->owned) {
        struct door_serve_block *next = io->owned->next;
        free(io->owned);
        io->owned = next;
    }
    pthread_cond_destroy(&io->wake);
    pthread_mutex_destroy(&io->lock);
}

static void *door_worker_main(void *arg) {
    door_serve_worker_t *worker = (door_serve_worker_t *)arg;
    door_serve_io_t *io = worker->io;
    int index = (int)(worker - io->worker);
    jmp_buf base;
    door_call_current = io->call;
    door_turn = index == DOOR_TIMER ? 0 : index;
    door_thread_base = &base;
    if (setjmp(base) == 0) worker->run();
    pthread_mutex_lock(&io->lock);
    worker->alive = 0;
    int last = --io->threads == 0;
    pthread_cond_broadcast(&io->wake);
    pthread_mutex_unlock(&io->lock);
    door_call_current = &door_call_one_shot;
    if (last) io->release(io);
    return NULL;
}

/* Call under the lock. */
static int door_worker_start(door_serve_io_t *io, int index, void (*run)(void)) {
    door_serve_worker_t *worker = &io->worker[index];
    worker->io = io;
    worker->run = run;
    worker->alive = 1;
    io->threads++;
    if (door_thread_start(&worker->id, door_worker_main, worker)) return 1;
    worker->alive = 0;
    io->threads--;
    return 0;
}

static void door_run_alarm(void) { door_io()->on_alarm(SIGALRM); }

/* What alarm() and its handler are in one-shot. When a deadline passes, the turn moves on, the
 * handler runs on the next thread, and the one it stopped is interrupted until it has ended: one
 * signal could arrive just before the call it has to break. */
static void door_timer_main(void) {
    door_serve_io_t *io = door_io();
    long long settle_until = 0;
    pthread_mutex_lock(&io->lock);
    for (;;) {
        int passed = 0;
        for (int i = 0; i < DOOR_TURNS; i++) {
            if (!io->worker[i].alive || (io->claimed ? i == io->claimer : i >= io->turn)) continue;
            pthread_kill(io->worker[i].id, SIGUSR1);
            passed = 1;
        }
        if (io->claimed && !passed) break;
        long long wait = passed ? DOOR_NUDGE_MS : -1;
        if (!io->claimed && io->deadline_ms) {
            long long now = monotonic_ms(), left = io->deadline_ms - now;
            if (left <= 0 && io->acting) {
                if (!settle_until) settle_until = now + DOOR_ACT_SETTLE_MS;
                left = settle_until - now;
            } else if (left <= 0 && settle_until) {
                /* The write ended in time: its thread gets a moment to say so. */
                io->deadline_ms = now + DOOR_ACT_SETTLE_MS;
                settle_until = 0;
                continue;
            }
            if (left <= 0) {
                settle_until = 0;
                io->deadline_ms = 0;
                io->turn++;
                if (io->turn < DOOR_TURNS && door_worker_start(io, io->turn, door_run_alarm)) continue;
                door_turn = io->turn;
                pthread_mutex_unlock(&io->lock);
                door_run_alarm();
                return;
            }
            if (wait < 0 || left < wait) wait = left;
        }
        door_cond_wait(&io->wake, &io->lock, wait);
    }
    pthread_mutex_unlock(&io->lock);
}

/* Returns only when `path` could not be started, which in serve is always: it must not replace the server. */
static int door_execv(const char *path, char *const argv[]) {
    if (!door_io()) return execv(path, argv);
    errno = ENOTSUP;
    return -1;
}

/* Returns only when `file` could not be started. In serve the program runs as a child in its own
 * process group, with the request's whole stdin, and its exit is the request's. */
static int door_execvp(const char *file, char *const argv[]) {
    door_serve_io_t *io = door_io();
    if (!io) return execvp(file, argv);
    posix_spawnattr_t attr;
    sigset_t defaults;
    sigemptyset(&defaults);
    sigaddset(&defaults, SIGPIPE);
    int rc = posix_spawnattr_init(&attr);
    if (rc != 0) { errno = rc; return -1; }
    posix_spawnattr_setsigdefault(&attr, &defaults);
    posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETPGROUP);
    pid_t pid = 0;
    rc = door_spawnp(&pid, file, NULL, &attr, argv, io->env);
    if (rc == ENOEXEC) {
        /* execvp gives a file without a `#!` line to the shell. */
        char program[PATH_MAX];
        size_t argc = 0;
        while (argv[argc]) argc++;
        char **words = (char **)door_serve_own(io, (argc + 2) * sizeof *words);
        if (words && door_find_program(file, program, sizeof program) == 0) {
            words[0] = (char *)(uintptr_t)"/bin/sh";
            words[1] = program;
            for (size_t i = 1; i <= argc; i++) words[1 + i] = argv[i];
            rc = door_spawnp(&pid, words[0], NULL, &attr, words, io->env);
        }
    }
    posix_spawnattr_destroy(&attr);
    if (rc != 0) { errno = rc; return -1; }
    int status = 0;
    if (door_waitpid(pid, &status, 0) < 0) door_exit_now(1);
    door_exit_now(WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status));
}

/* A serve process never forks and never replaces its own streams: fd 0 is the request stream. */
static pid_t door_fork(void) {
    if (!door_io()) return fork();
    errno = ENOSYS;
    return -1;
}

static int door_dup2(int fd, int to) {
    if (!door_io()) return dup2(fd, to);
    errno = EBUSY;
    return -1;
}

/* Puts stdin back at its start for the next child; 0 in one-shot, which has to refill fd 0. */
static int door_rewind_stdin(void) {
    door_serve_io_t *io = door_io();
    if (!io) return 0;
    door_act_lock(io);
    io->in_off = 0;
    pthread_mutex_unlock(&io->lock);
    return 1;
}

static const char *door_core_getenv(const char *name) { return door_getenv(name); }

static const char *door_core_path(const char *path, int utf8) {
    (void)utf8;
    door_check();
    return door_path(path);
}

static const door_host_t door_host = {door_core_getenv, door_core_path, NULL};

#undef environ
#define environ (*door_environ())
#define malloc(n) door_malloc(n)
#define calloc(count, size) door_calloc(count, size)
#define free(p) door_free(p)
#define getenv(name) door_getenv(name)
#define setenv(name, value, overwrite) door_setenv(name, value, overwrite)
#define getcwd(out, cap) door_getcwd(out, cap)
#define stat(path, st) door_stat(path, st)
#define lstat(path, st) door_lstat(path, st)
#define access(path, mode) door_access(path, mode)
#define opendir(path) door_opendir(path)
#define realpath(path, out) door_realpath(path, out)
#define mkdir(path, mode) door_mkdir(path, mode)
#define readlink(path, out, cap) door_readlink(path, out, cap)
#define _NSGetExecutablePath(out, size) door_NSGetExecutablePath(out, size)
#define proc_pidpath(pid, out, size) door_proc_pidpath(pid, out, size)
#define open(...) door_open(__VA_ARGS__)
#define close(fd) door_close(fd)
#define socket(domain, type, protocol) door_socket(domain, type, protocol)
#define pipe(ends) door_pipe(ends)
#define connect(fd, addr, len) door_connect(fd, addr, len)
#define send(fd, data, len, flags) door_send(fd, data, len, flags)
#define recv(fd, out, cap, flags) door_recv(fd, out, cap, flags)
#define poll(fds, count, timeout) door_poll(fds, count, timeout)
#define nanosleep(t, rest) door_nanosleep(t, rest)
#define read(fd, out, cap) door_read(fd, out, cap)
#define write(fd, data, len) door_write(fd, data, len)
#define fprintf(...) door_fprintf(__VA_ARGS__)
#define fputs(text, stream) door_fputs(text, stream)
#define isatty(fd) door_isatty(fd)
#define posix_spawn_file_actions_init(actions) door_spawn_actions_init(actions)
#define posix_spawn_file_actions_adddup2(actions, fd, to) door_spawn_actions_adddup2(actions, fd, to)
#define posix_spawnp(pid, file, actions, attr, argv, env) door_spawnp(pid, file, actions, attr, argv, env)
#define kill(target, sig) door_kill(target, sig)
#define waitpid(pid, status, options) door_waitpid(pid, status, options)
#define _exit(code) door_exit_now(code)
#define alarm(seconds) door_alarm(seconds)
#define sigaction(sig, act, old) door_sigaction(sig, act, old)
#define sigprocmask(how, set, old) door_sigprocmask(how, set, old)
#define signal(sig, handler) door_signal(sig, handler)
#define execvp(file, argv) door_execvp(file, argv)
#define execv(path, argv) door_execv(path, argv)
#define fork() door_fork()
#define dup2(fd, to) door_dup2(fd, to)
/* END door call wrappers */

/* Must equal door.c's `ENGINE_ROOT_SIDECAR_FILENAME` and build.py's
 * `SIDECAR_FILENAME` verbatim. Format, and the ONLY format this reader
 * accepts: exactly one line, the engine root as `build.py` wrote it --
 * `str(Path(engine_root).resolve())` -- UTF-8, no BOM. */
#define ENGINE_ROOT_SIDECAR_FILENAME "door.engine-root.txt"

/* Must equal door.c's `DOOR_DEFAULT_ENTRYPOINT_W` (minus the wide-string
 * prefix) -- the one name this file ever compares the resolved basename
 * against, used only when basename resolution itself failed. */
#define DOOR_DEFAULT_ENTRYPOINT "coordinator-invoke"

/* Debug/advanced override, checked before the sidecar. Same contract as
 * door.c's: the value is used VERBATIM and must already be
 * `Path(...).resolve()`-canonical, because this file performs no path
 * canonicalisation of its own -- that is what keeps the clone hash
 * byte-identical to `election.pipe_name`'s / `breadcrumb.svc_dir`'s own
 * computation by construction rather than by a parallel reimplementation of
 * `Path.resolve()`. */
#define ENGINE_ROOT_ENV_OVERRIDE "COORDINATOR_DOOR_ENGINE_ROOT"

/* `warm/breadcrumb.py :: RUNTIME_BASE_ENV`, same name, same precedence. */
#define RUNTIME_BASE_ENV "COORDINATOR_WARM_RUNTIME_BASE"

/* =========================================================================
 * BOUNDED I/O -- both deadlines are ENGINE budgets, not hardware numbers.
 *
 * WHY BOUNDED AT ALL. The Windows door shipped without a read deadline and
 * blocked forever against a server that ACCEPTS a connection and then never
 * answers it. Not hypothetical: a resident server on the Windows box was
 * observed with zero live worker threads, enqueueing connections nothing
 * ever dequeued, and a K=20 batched measurement produced not one result in
 * over seven minutes -- 20 processes hung. The Python client this door
 * exists to outrun has always had a deadline. A door with none is strictly
 * worse than the path it replaces. This file is bounded from its first
 * line, and must stay that way.
 *
 * WHY THE NUMBERS ARE THE SAME AS WINDOWS'. Neither deadline is calibrated
 * to a machine. Both are read off Python-side constants that are identical
 * on every platform:
 *   - 2000ms is `warm/client.py :: READ_DEADLINE_SECS`, the client's
 *     liveness probe.
 *   - 40000ms is `ipc.DISPATCH_TIMEOUT_SECS` (30s, the server's own global
 *     runaway guard, past which IT stops waiting and answers with an error
 *     envelope) plus `cc_invoke.py::_op_timeout_ceiling`'s own 10s MARGIN
 *     -- NOT a per-op wait either client actually uses. Both real clients
 *     size their own wait from the op, not from this global: cold's
 *     `_op_timeout_ceiling` is `engine_budget(op) + MARGIN` (a ceremony op
 *     is 2+2=4s, nowhere near 40), and warm's own
 *     `client.py::_mutation_deadline_for` clamps to `min(30, derived)`,
 *     with a compute-only op landing at 2s before it ever goes cold. This
 *     door cannot match either, because it deliberately never parses the
 *     method out of its own request -- see `is_provably_undispatched`'s
 *     doc comment in door_core.h for why that parse is out of scope here
 *     too. With no op name to key a per-op budget on, the server's global
 *     runaway ceiling is the only single value this door can hold that is
 *     safe for every op: firing earlier would manufacture -32004 refusals
 *     for ops the server was going to answer correctly within their own,
 *     narrower, per-op budget.
 *
 * ON THE MEASUREMENT THAT IS *NOT* IN THESE NUMBERS. On the Windows box,
 * 2026-08-21, against a healthy 30-worker server, the door's PROCESS time
 * was 2.3-12.5ms (K=20 x3, 60/60 rc=0) while its WALL CLOCK was 1.9-3.9
 * SECONDS per call. That gap is peer load plus a worker die-off defect
 * fixed separately -- it is not the environment these deadlines are
 * designed against, and tuning to either end of it would be wrong in
 * opposite directions: tuning to 12.5ms would manufacture -32004 refusals
 * for ops the server was going to answer correctly, and tuning to 3.9s
 * would encode one box's bad afternoon as a protocol constant.
 *
 * THE WRITE DEADLINE, NOW MEASURED ON macOS. The 2s WRITE deadline is a
 * liveness probe on the send path, and on a Unix socket a full send buffer
 * under heavy load is the way it could fire spuriously. Firing it is SAFE
 * by construction (a short write is pre-delivery -- see
 * `write_frame_bounded`) but it costs a fall-through, i.e. the slow path.
 * 200 consecutive calls on 2026-08-22 produced zero write-deadline fires,
 * worst wall sample 23.4ms -- comfortably inside the 2000ms budget. Sound
 * as configured; revisit only if a future run shows fall-throughs at a
 * measurable rate.
 *
 * MECHANISM: `poll()` against a single monotonic budget, NOT `SO_RCVTIMEO`.
 * `SO_RCVTIMEO` restarts its timer on every `recv()`, so a server dribbling
 * one byte at a time walks the door past the ceiling a chunk at a time --
 * exactly the failure door.c's own read loop is written to prevent. The
 * budget here spans the WHOLE line and is recomputed from
 * `CLOCK_MONOTONIC` before each wait, so a slow trickle cannot extend it.
 * ========================================================================= */

#define DOOR_WRITE_DEADLINE_MS 2000
#define DOOR_READ_DEADLINE_MS 40000

/* Hook-mode read bound; the twin of door.c's DOOR_HOOK_READ_DEADLINE_MS (see
 * there for why it sits under DoE hooks.json's `"timeout": 15`). */
#define DOOR_HOOK_READ_DEADLINE_MS 500
/* The one hook op that does real work in-line (mints and emits runs); every
 * other hook read is a guard verdict held to the 500ms bar. */
#define DOOR_HOOK_SUBMIT_READ_DEADLINE_MS 8000
/* One clock for every leg of the submit door (drain, dial, delivery, read), started at call entry; the
 * answer must be on stdout inside it. Below the harness's 12s hook timeout, which kills a door silently. */
#define DOOR_HOOK_SUBMIT_TOTAL_MS 10000


#define DOOR_RESPONSE_CEILING (16u << 20)

static long long monotonic_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}


static int remaining_ms(long long started, int total_ms) {
    long long elapsed = monotonic_ms() - started;
    if (elapsed >= (long long)total_ms) return 0;
    return (int)((long long)total_ms - elapsed);
}

/* Ms the submit op may still spend before its answer is due; INT_MAX for every other op, which keeps
 * its per-leg bounds. Defined with the hook globals below. */
static int door_hook_total_left_ms(void);

static int door_hook_clamp_to_total(int want_ms) {
    int left = door_hook_total_left_ms();
    return want_ms < left ? want_ms : left;
}


static int write_all_fd(int fd, const char *data, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = write(fd, data + off, len - off);
        if (n < 0) {
            if (errno == EINTR) continue;
            return 0;
        }
        if (n == 0) return 0;
        off += (size_t)n;
    }
    return 1;
}


/* Writes to a child's stdin and closes it. invariant: no longer than the child itself is given, for one that never reads
 * would hold us as long as it lives. */
static void feed_child(int fd, const char *data, size_t len, long long started, int budget_ms) {
    size_t off = 0;
    int flags = fcntl(fd, F_GETFL);
    if (flags >= 0) (void)fcntl(fd, F_SETFL, flags | O_NONBLOCK);
    while (off < len) {
        ssize_t n = write(fd, data + off, len - off);
        if (n > 0) { off += (size_t)n; continue; }
        if (n < 0 && errno == EINTR) continue;
        if (n == 0 || (errno != EAGAIN && errno != EWOULDBLOCK)) break;
        struct pollfd ready = {fd, POLLOUT, 0};
        int left = remaining_ms(started, budget_ms);
        if (left <= 0 || (poll(&ready, 1, left) < 0 && errno != EINTR)) break;
    }
    close(fd);
}

static char *read_whole_file(const char *path, size_t *out_len, size_t max_bytes) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return NULL;

    struct stat st;
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) ||
        st.st_size <= 0 || (size_t)st.st_size > max_bytes) {
        close(fd);
        return NULL;
    }
    size_t len = (size_t)st.st_size;
    char *buf = (char *)malloc(len + 1);
    if (!buf) { close(fd); return NULL; }

    size_t off = 0;
    while (off < len) {
        ssize_t n = read(fd, buf + off, len - off);
        if (n < 0) {
            if (errno == EINTR) continue;
            free(buf); close(fd); return NULL;
        }
        if (n == 0) break;
        off += (size_t)n;
    }
    close(fd);
    if (off != len) { free(buf); return NULL; }
    buf[len] = '\0';
    *out_len = len;
    return buf;
}

/* =========================================================================
 * Engine root resolution -- read at runtime, never baked.
 * ========================================================================= */


static int get_own_directory(char *out, size_t out_size) {
    char exe_path[PATH_MAX];

#if defined(__APPLE__)
    char raw[PATH_MAX];
    uint32_t raw_size = (uint32_t)sizeof(raw);
    if (_NSGetExecutablePath(raw, &raw_size) != 0) return 0;
    
    if (realpath(raw, exe_path) == NULL) return 0;
#else
    ssize_t n = readlink("/proc/self/exe", exe_path, sizeof(exe_path) - 1);
    if (n <= 0 || (size_t)n >= sizeof(exe_path) - 1) return 0;
    exe_path[n] = '\0';
#endif

    char *last_sep = strrchr(exe_path, '/');
    if (!last_sep) return 0;
    size_t dir_len = (size_t)(last_sep - exe_path) + 1; 
    if (dir_len >= out_size) return 0;
    memcpy(out, exe_path, dir_len);
    out[dir_len] = '\0';
    return 1;
}

/* `g_own_basename_ok` is 0 until `resolve_own_basename()` (called once, near
 * the top of `main()`) succeeds -- mirrors door.c's `g_own_basename_w`/
 * `g_own_basename_ok` pair exactly, same source-of-truth reasoning: the
 * running executable's own path via the SAME OS primitive `get_own_
 * directory()` already trusts (`_NSGetExecutablePath`+`realpath` on macOS,
 * `/proc/self/exe` on Linux), never `argv[0]` (spoofable via PATH/relative
 * lookup). On the rare failure of that primitive (genuine OS doubt),
 * `fall_through` falls back to `DOOR_DEFAULT_ENTRYPOINT` -- the pre-C0
 * hardcoded name -- so a resolution failure degrades to old behaviour
 * rather than refusing outright. */
#define g_own_basename (door_call()->own_basename)
#define g_own_basename_ok (door_call()->own_basename_ok)


static void resolve_own_basename(void) {
    char exe_path[PATH_MAX];

#if defined(__APPLE__)
    char raw[PATH_MAX];
    uint32_t raw_size = (uint32_t)sizeof(raw);
    if (_NSGetExecutablePath(raw, &raw_size) != 0) return;
    /* Seatbelt can deny traversal of an ancestor of a readable executable.
     * The kernel image path still identifies this process's executable. */
    if (realpath(raw, exe_path) == NULL &&
        proc_pidpath(getpid(), exe_path, sizeof(exe_path)) <= 0) return;
#else
    ssize_t n = readlink("/proc/self/exe", exe_path, sizeof(exe_path) - 1);
    if (n <= 0 || (size_t)n >= sizeof(exe_path) - 1) return;
    exe_path[n] = '\0';
#endif

    char *last_sep = strrchr(exe_path, '/');
    const char *name_start = last_sep ? last_sep + 1 : exe_path;
    size_t name_len = strlen(name_start);
    if (name_len == 0 || name_len >= sizeof(g_own_basename)) return;

    memcpy(g_own_basename, name_start, name_len);
    g_own_basename[name_len] = '\0';
    g_own_basename_ok = 1;
}


static const char *door_entrypoint_basename(void) {
    return g_own_basename_ok ? g_own_basename : DOOR_DEFAULT_ENTRYPOINT;
}



/* True iff `root` carries a real, non-empty `coordinator_core/_engine_stamp`
 * -- mirroring `warm.engine_root.is_engine_root`'s readable-and-non-empty
 * check. PM ruling (2026-08-21): a live op must never silently execute the
 * live working tree; the published engine, or a loud failure, are the only
 * two acceptable outcomes. This is the check that enforces it, and it is
 * used by `resolve_engine_root()` (validating the sidecar/env root). */
static int is_valid_engine_root(const char *root) {
    char stamp_path[PATH_MAX];
    int n = snprintf(stamp_path, sizeof(stamp_path),
                     "%s/coordinator_core/_engine_stamp", root);
    if (n < 0 || (size_t)n >= sizeof(stamp_path)) return 0;
    struct stat st;
    if (stat(stamp_path, &st) != 0) return 0;
    return S_ISREG(st.st_mode) && st.st_size > 0;
}

/* THE PER-INVOCATION ESCAPE HATCH -- see door_core.h's own doc comment on
 * `door_env_value_is_falsy` for the full contract. `getenv` mirrors this
 * file's other narrow env-var reads (e.g. `ENGINE_ROOT_ENV_OVERRIDE`); the
 * value is handed to the shared predicate unchanged so this door cannot
 * recognise a different falsy-token set than door.c or the Python client. */
static int door_env_warm_is_falsy(void) {
    const char *value = getenv("COORDINATOR_WARM");
    return value != NULL && door_env_value_is_falsy(value);
}


/* Per-rung verdicts of the last `resolve_engine_root()` run, in ladder order
 * (override, sidecar, pointer); `fall_through` prints them in its refusal. An
 * empty slot means that rung was never consulted. */
#define g_rung_note (door_call()->rung_note)

enum { RUNG_UNSET = 0, RUNG_ABSENT, RUNG_UNREADABLE, RUNG_REJECTED };

static void note_rung(int rung, const char *label, int why, const char *path) {
    const char *verdict;
    switch (why) {
        case RUNG_UNSET:      verdict = "unset"; break;
        case RUNG_ABSENT:     verdict = "absent"; break;
        case RUNG_UNREADABLE: verdict = "unreadable"; break;
        default:              verdict = "is not a stamped engine root"; break;
    }
    if (path != NULL) {
        snprintf(g_rung_note[rung], sizeof(g_rung_note[rung]), "%s %s %s", label, path, verdict);
    } else {
        snprintf(g_rung_note[rung], sizeof(g_rung_note[rung]), "%s %s", label, verdict);
    }
}

/* Reads and trims a small file; on NULL `*why` is RUNG_ABSENT or RUNG_UNREADABLE. */
static char *read_trimmed_file(const char *path, size_t *out_len, int *why) {
    size_t len = 0;
    char *buf = read_whole_file(path, &len, 4096);
    if (!buf) {
        *why = (access(path, F_OK) != 0 && errno == ENOENT) ? RUNG_ABSENT : RUNG_UNREADABLE;
        return NULL;
    }
    len = trim_sidecar_trailing(buf, len);
    if (len == 0) { free(buf); *why = RUNG_UNREADABLE; return NULL; }
    *out_len = len;
    return buf;
}

/* Settings home, porting the zero-spawn rungs of
 * `coordinator_core._settings_home.settings_home`: COORDINATOR_SETTINGS_HOME
 * verbatim (an override equal to <base>/<legacy> while <base>/<new> exists is
 * the stale default and resolves to <new>), else <CLAUDE_HOME or HOME>/<new>
 * when it exists, else <legacy> when it exists, else <new>. No memo: a
 * long-lived process re-resolves after a box moves. */
#define SETTINGS_DIR_NAME ".agent-coordinator-settings"
#define LEGACY_SETTINGS_DIR_NAME ".coordinator-claude-settings"

static int settings_dir_exists(const char *base, const char *name) {
    char p[4096];
    struct stat st;
    int n = snprintf(p, sizeof p, "%s/%s", base, name);
    return n > 0 && (size_t)n < sizeof p && stat(p, &st) == 0;
}

static int settings_home_path(char *out, size_t out_size) {
    const char *base = getenv("CLAUDE_HOME");
    if (!base || base[0] == '\0') base = getenv("HOME");
    const char *home = getenv("COORDINATOR_SETTINGS_HOME");
    if (home && home[0] != '\0') {
        /* Lexical compare strips trailing '/' only; the Python resolvers also collapse '//' and '/./'. */
        size_t len = strlen(home);
        while (len > 1 && home[len - 1] == '/') len--;
        if (base && base[0] != '\0' && settings_dir_exists(base, SETTINGS_DIR_NAME)) {
            char legacy[4096];
            int ln = snprintf(legacy, sizeof legacy, "%s/%s", base, LEGACY_SETTINGS_DIR_NAME);
            if (ln > 0 && (size_t)ln < sizeof legacy) {
                size_t llen = (size_t)ln;
                while (llen > 1 && legacy[llen - 1] == '/') llen--;
                if (len == llen && memcmp(home, legacy, len) == 0) {
                    int n = snprintf(out, out_size, "%s/%s", base, SETTINGS_DIR_NAME);
                    return n > 0 && (size_t)n < out_size;
                }
            }
        }
        int n = snprintf(out, out_size, "%s", home);
        return n > 0 && (size_t)n < out_size;
    }
    if (!base || base[0] == '\0') return 0;
    const char *name = SETTINGS_DIR_NAME;
    if (!settings_dir_exists(base, SETTINGS_DIR_NAME) &&
        settings_dir_exists(base, LEGACY_SETTINGS_DIR_NAME))
        name = LEGACY_SETTINGS_DIR_NAME;
    int n = snprintf(out, out_size, "%s/%s", base, name);
    return n > 0 && (size_t)n < out_size;
}

/* Takes ownership of `root`. Canonicalises it with `realpath()` on every
 * invocation (the clone-hash input must byte-match the server's resolved
 * path; a re-pointed symlink is followed without a sidecar rewrite; falls
 * open to the literal on error), then stamp-checks. A stamped root fills the outputs and
 * returns 1; otherwise frees it, records the rejection against `rung`, and
 * returns 0 so the caller falls to the next rung. */
static int accept_candidate(char *root, size_t root_len, int rung, const char *label,
                            char **out, size_t *out_len) {
    door_call()->engine_named = 1;
    char resolved[PATH_MAX];
    if (realpath(root, resolved) != NULL) {
        size_t resolved_len = strlen(resolved);
        char *canon = (char *)malloc(resolved_len + 1);
        if (canon) {
            memcpy(canon, resolved, resolved_len + 1);
            free(root);
            root = canon;
            root_len = resolved_len;
        }
    }
    if (!is_valid_engine_root(root)) {
        note_rung(rung, label, RUNG_REJECTED, root);
        free(root);
        return 0;
    }
    *out = root;
    *out_len = root_len;
    return 1;
}

/* A file that is there but names nothing is a damaged install, not a box without an engine. */
static void note_named(const char *file) {
    struct stat st;
    if (lstat(file, &st) == 0) door_call()->engine_named = 1;
}

/* Resolves the engine root this invocation should target. Ladder, first
 * stamped candidate wins (an unstamped one falls to the next rung):
 *   1. env-var override (`ENGINE_ROOT_ENV_OVERRIDE`)
 *   2. the sidecar file next to this executable
 *   3. <settings-home>/machine-local/.agent-klabauter-root
 * No rung resolving makes `fall_through` refuse. Returns 0 with
 * `*out` unwritten when no rung yields a stamped root. */
static int resolve_engine_root(char **out, size_t *out_len) {
    door_call()->engine_named = 0;
    static const char *const labels[3] = {
        "override " ENGINE_ROOT_ENV_OVERRIDE, "sidecar", "pointer" };
    for (int i = 0; i < 3; i++) g_rung_note[i][0] = '\0';

    const char *env = getenv(ENGINE_ROOT_ENV_OVERRIDE);
    if (env && env[0] != '\0') {
        door_call()->engine_named = 1;
        size_t env_len = strlen(env);
        char *root = (char *)malloc(env_len + 1);
        if (root) {
            memcpy(root, env, env_len + 1);
            for (size_t i = 0; i < env_len; i++) if (root[i] == '\\') root[i] = '/';
            if (accept_candidate(root, env_len, 0, labels[0], out, out_len)) return 1;
        }
    } else {
        note_rung(0, labels[0], RUNG_UNSET, NULL);
    }

    char own_dir[PATH_MAX];
    char sidecar_path[PATH_MAX];
    if (get_own_directory(own_dir, sizeof(own_dir)) &&
        snprintf(sidecar_path, sizeof(sidecar_path), "%s%s", own_dir,
                 ENGINE_ROOT_SIDECAR_FILENAME) < (int)sizeof(sidecar_path)) {
        size_t len = 0;
        int why = RUNG_UNREADABLE;
        char *root = read_trimmed_file(sidecar_path, &len, &why);
        if (root) {
            if (accept_candidate(root, len, 1, labels[1], out, out_len)) return 1;
        } else {
            note_rung(1, labels[1], why, NULL);
            note_named(sidecar_path);
        }
    } else {
        note_rung(1, labels[1], RUNG_UNREADABLE, NULL);
    }

    char home[PATH_MAX];
    char pointer_path[PATH_MAX];
    if (settings_home_path(home, sizeof(home)) &&
        snprintf(pointer_path, sizeof(pointer_path), "%s/machine-local/.agent-klabauter-root",
                 home) < (int)sizeof(pointer_path)) {
        size_t len = 0;
        int why = RUNG_UNREADABLE;
        char *root = read_trimmed_file(pointer_path, &len, &why);
        if (root) {
            for (size_t i = 0; i < len; i++) if (root[i] == '\\') root[i] = '/';
            if (accept_candidate(root, len, 2, labels[2], out, out_len)) return 1;
        } else {
            note_rung(2, labels[2], why, pointer_path);
            note_named(pointer_path);
        }
    } else {
        note_rung(2, labels[2], RUNG_UNSET, NULL);
    }
    return 0;
}


/* Trims leading and trailing ASCII whitespace (space, \t, \n, \r, \f, \v)
 * from `s` in place and returns it -- the same set Python's `str.strip()`
 * treats as whitespace with no locale/argument, which is the overload
 * `_runtime_base()` calls. Mirrors it byte-for-byte so a padded or
 * whitespace-only `$COORDINATOR_WARM_RUNTIME_BASE` resolves to the SAME
 * verdict ("unset" or "this literal base") on both sides of the contract;
 * see the TRANSPORT block above for what a disagreement there costs. */
static char *strip_ascii_whitespace(char *s) {
    while (*s == ' ' || *s == '\t' || *s == '\n' || *s == '\r' ||
           *s == '\f' || *s == '\v') {
        s++;
    }
    size_t len = strlen(s);
    while (len > 0) {
        char c = s[len - 1];
        if (c == ' ' || c == '\t' || c == '\n' || c == '\r' ||
            c == '\f' || c == '\v') {
            s[--len] = '\0';
        } else {
            break;
        }
    }
    return s;
}

/* Fills `out[0..max)` with the runtime-base candidates, most-authoritative
 * first, and returns how many were written (at most one -- see the
 * TRANSPORT block: `$XDG_RUNTIME_DIR` is deliberately not a candidate on
 * either side of this contract). Kept as a fill-an-array shape rather than
 * a single-value return so a future PM-ratified change to the contract
 * (adding a real second candidate to BOTH implementations) does not need
 * to re-plumb every caller's signature. */
static int runtime_base_candidates(char out[][PATH_MAX], int max) {
    int count = 0;

    
    #define ADD_BASE(fmt, arg)                                            \
        do {                                                              \
            if (count < max) {                                            \
                int n_ = snprintf(out[count], PATH_MAX, fmt, arg);        \
                if (n_ > 0 && (size_t)n_ < PATH_MAX) count++;             \
            }                                                             \
        } while (0)

    const char *override_env = getenv(RUNTIME_BASE_ENV);
    if (override_env) {
        char override_buf[PATH_MAX];
        int n = snprintf(override_buf, sizeof(override_buf), "%s", override_env);
        if (n > 0 && (size_t)n < sizeof(override_buf)) {
            char *stripped = strip_ascii_whitespace(override_buf);
            if (stripped[0] != '\0') {
                
                ADD_BASE("%s", stripped);
                return count;
            }
        }
        
    }

    /* Rung 2: settings-home machine-local/.coordinator-warm-runtime-base
     * (breadcrumb.RUNTIME_BASE_KEY_FILE); an absolute path only. */
    char key_home[PATH_MAX];
    char key_path[PATH_MAX];
    if (settings_home_path(key_home, sizeof(key_home)) &&
        snprintf(key_path, sizeof(key_path), "%s/machine-local/.coordinator-warm-runtime-base",
                 key_home) < (int)sizeof(key_path)) {
        size_t klen = 0;
        int kwhy = 0;
        char *kroot = read_trimmed_file(key_path, &klen, &kwhy);
        if (kroot) {
            char *kstripped = strip_ascii_whitespace(kroot);
            if (kstripped[0] == '/') {
                ADD_BASE("%s", kstripped);
                free(kroot);
                return count;
            }
            free(kroot);
        }
    }

    const char *local = getenv("LOCALAPPDATA");
    if (local && local[0] != '\0') {
        ADD_BASE("%s", local);
    } else {
        const char *home = getenv("HOME");
        if (home && home[0] != '\0') ADD_BASE("%s/.cache", home);
    }

    #undef ADD_BASE
    return count;
}

/* Builds `<base>/coordinator/warm/<clone_hash>` and
 * `<base>/coordinator/warm/<clone_hash>/<token>.sock`.
 *
 * Returns 0 if either would not fit -- and `sock_size` is deliberately
 * `sizeof(((struct sockaddr_un *)0)->sun_path)`, 104 bytes on macOS and 108
 * on Linux, not PATH_MAX. Overrunning `sun_path` does not fail loudly on
 * POSIX; it silently truncates and then connects to a DIFFERENT name. A
 * refusal here is a fall-through, which is correct; a truncation would be a
 * door that quietly talks to the wrong socket. */
static int socket_path_for(const char *base, const char *clone_hash,
                           const char *token,
                           char *dir_out, size_t dir_size,
                           char *sock_out, size_t sock_size) {
    int n = snprintf(dir_out, dir_size, "%s/coordinator/warm/%s", base, clone_hash);
    if (n < 0 || (size_t)n >= dir_size) return 0;
    n = snprintf(sock_out, sock_size, "%s/%s.sock", dir_out, token);
    if (n < 0 || (size_t)n >= sock_size) return 0;
    return 1;
}

/* THE SECURITY BOUNDARY -- the analog of door.c's SDDL ACL.
 *
 * True iff `path` is a directory owned by the calling uid with no group or
 * other permission bits set. The server is responsible for CREATING it that
 * way (`mkdir(path, 0700)` followed by verifying the resulting mode, since
 * mkdir's mode argument is masked by the process umask and a requested 0700
 * is not a guaranteed 0700). This function is the client's half: refuse to
 * hand a request to a socket sitting in a directory anyone else could have
 * written the socket into.
 *
 * Checking the DIRECTORY rather than the socket file is not a shortcut. A
 * Unix domain socket's own permission bits are not reliably enforced on
 * `connect()` on macOS and the BSDs -- this door's primary target -- so a
 * socket-mode check would be checking nothing where it matters most. The
 * directory's traverse permission is enforced everywhere. */
static int dir_is_private(const char *path) {
    struct stat st;
    if (stat(path, &st) != 0) return 0;
    if (!S_ISDIR(st.st_mode)) return 0;
    if (st.st_uid != getuid()) return 0;
    if ((st.st_mode & (S_IRWXG | S_IRWXO)) != 0) return 0;
    return 1;
}


static int dir_not_substitutable(const char *path) {
    struct stat st;
    if (stat(path, &st) != 0) return 0;
    if (!S_ISDIR(st.st_mode)) return 0;
    if (st.st_uid != getuid()) return 0;
    if ((st.st_mode & (S_IWGRP | S_IWOTH)) != 0) return 0;
    return 1;
}


static int path_parent(const char *path, char *out, size_t out_size) {
    const char *last_sep = strrchr(path, '/');
    if (!last_sep || last_sep == path) return 0;
    size_t len = (size_t)(last_sep - path);
    if (len >= out_size) return 0;
    memcpy(out, path, len);
    out[len] = '\0';
    return 1;
}

/* Connects to `path`, bounded by `DOOR_WRITE_DEADLINE_MS` (the same
 * liveness question the write asks: is the server alive enough to take my
 * bytes?). Returns a nonblocking fd, or -1.
 *
 * Everything here is PRE-DELIVERY: absent socket, refused connect, stale
 * socket file left by a hard-killed server, full backlog -- all of them mean
 * exactly "fall through", with no diagnostic, per the safety property.
 *
 * `g_connect_no_server`, reset to 0 at the top of every call, is set to 1
 * iff the failure is the POSIX counterpart of `warm/client.py`'s ONLY spawn
 * trigger -- `ENOENT` (no socket file at all) or `ECONNREFUSED` (a corpse
 * file, nothing listening; see `client.py`'s own comment: "on POSIX the two
 * are one outcome wearing two shapes: no server"). Left at 0 for every
 * other failure -- a full backlog (`EAGAIN`/timeout) is a BUSY server,
 * never a spawn trigger -- and on the success path. A context field rather
 * than an added out-parameter: `connect_socket(sock_path)`'s call site is
 * pinned verbatim by `tests/test_params_file_stdin_route.py`,
 * `tests/test_warm_escape_hatch_gate.py`, and
 * `tests/test_posix_door_cold_leg_route.py` (each locates it by exact
 * substring to prove a pre-delivery gate precedes the transport), so the
 * call context, one per request in serve, carries the one bit those tests'
 * pinned call site has no room to grow a parameter for. */
#define g_connect_no_server (door_call()->connect_no_server)
/* 1 iff connect failed immediately for a reason that is neither no-server nor a full backlog:
 * an engine present but not answering. Reset with g_connect_no_server. */
#define g_connect_wedged (door_call()->connect_wedged)

static int connect_socket(const char *path) {
    g_connect_no_server = 0;
    g_connect_wedged = 0;
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    size_t path_len = strlen(path);
    if (path_len >= sizeof(addr.sun_path)) return -1;
    memcpy(addr.sun_path, path, path_len + 1);

    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return -1;

    int flags = fcntl(fd, F_GETFL, 0);
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0) {
        close(fd);
        return -1;
    }
    (void)fcntl(fd, F_SETFD, FD_CLOEXEC);

#if defined(SO_NOSIGPIPE)
    
    int on = 1;
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, sizeof(on));
#endif

    long long started = monotonic_ms();
    for (;;) {
        if (connect(fd, (struct sockaddr *)&addr, (socklen_t)sizeof(addr)) == 0) {
            return fd;
        }
        if (errno == EINTR) continue;
        
        if (errno != EINPROGRESS && errno != EALREADY) {
            if (errno == ENOENT || errno == ECONNREFUSED) {
                g_connect_no_server = 1;
            } else if (errno != EAGAIN && errno != EWOULDBLOCK) {
                g_connect_wedged = 1;
            }
            close(fd);
            return -1;
        }
        int budget = door_hook_clamp_to_total(remaining_ms(started, DOOR_WRITE_DEADLINE_MS));
        if (budget == 0) { close(fd); return -1; }

        struct pollfd pfd;
        pfd.fd = fd;
        pfd.events = POLLOUT;
        pfd.revents = 0;
        int pr = poll(&pfd, 1, budget);
        if (pr < 0) {
            if (errno == EINTR) continue;
            close(fd);
            return -1;
        }
        if (pr == 0) { close(fd); return -1; }

        int err = 0;
        socklen_t err_len = (socklen_t)sizeof(err);
        if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &err_len) != 0 || err != 0) {
            close(fd);
            return -1;
        }
        return fd;
    }
}


/* Sends the request frame under `DOOR_WRITE_DEADLINE_MS`. Returns 1 iff
 * EVERY byte was written -- which is what "delivered" means, and the only
 * return value the caller may read as having crossed the delivery line.
 *
 * A short, failed, or timed-out write leaves a truncated frame the server's
 * own `_parse_frame` cannot dispatch, so it stays safe to treat exactly like
 * never having connected at all. The verdict is taken from the BYTE COUNT,
 * not from which branch produced it. */
static int write_frame_bounded(int fd, const char *data, size_t len) {
    long long started = monotonic_ms();
    size_t off = 0;
    int send_flags = 0;
#if defined(MSG_NOSIGNAL)
    send_flags = MSG_NOSIGNAL;
#endif
    while (off < len) {
        int budget = door_hook_clamp_to_total(remaining_ms(started, DOOR_WRITE_DEADLINE_MS));
        if (budget == 0) return 0;

        struct pollfd pfd;
        pfd.fd = fd;
        pfd.events = POLLOUT;
        pfd.revents = 0;
        int pr = poll(&pfd, 1, budget);
        if (pr < 0) {
            if (errno == EINTR) continue;
            return 0;
        }
        if (pr == 0) return 0;

        ssize_t n = send(fd, data + off, len - off, send_flags);
        if (n < 0) {
            if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) continue;
            return 0;
        }
        if (n == 0) return 0;
        off += (size_t)n;
    }
    return off == len;
}


#define READ_GOT_LINE 1
#define READ_DEADLINE 0
#define READ_FAILED (-1)

/* Reads one newline-terminated line into `resp` under a SINGLE
 * `DOOR_READ_DEADLINE_MS` budget spanning the whole line -- not per
 * `recv()`, so a server dribbling one byte at a time cannot walk the door
 * past the ceiling a chunk at a time. */
static int read_line_bounded(int fd, buf_t *resp, int deadline_ms) {
    long long started = monotonic_ms();
    char chunk[4096];
    for (;;) {
        int budget = remaining_ms(started, deadline_ms);
        if (budget == 0) return READ_DEADLINE;

        struct pollfd pfd;
        pfd.fd = fd;
        pfd.events = POLLIN;
        pfd.revents = 0;
        int pr = poll(&pfd, 1, budget);
        if (pr < 0) {
            if (errno == EINTR) continue;
            return READ_FAILED;
        }
        if (pr == 0) return READ_DEADLINE;

        ssize_t n = recv(fd, chunk, sizeof(chunk), 0);
        if (n < 0) {
            if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) continue;
            return READ_FAILED;
        }
        if (n == 0) return READ_FAILED; 

        if (!buf_append(resp, chunk, (size_t)n)) return READ_FAILED;
        if (memchr(chunk, '\n', (size_t)n) != NULL) return READ_GOT_LINE;
        if (resp->len > DOOR_RESPONSE_CEILING) return READ_FAILED;
    }
}


static int env_pair_append(buf_t *pairs, const char *name, size_t name_len,
                           const char *value) {
    int ok = 1;
    ok &= buf_append_cstr(pairs, pairs->len > 0 ? ",\"" : "\"");
    ok &= buf_append_json_escaped(pairs, name, name_len);
    ok &= buf_append_cstr(pairs, "\":\"");
    ok &= buf_append_json_escaped(pairs, value, strlen(value));
    ok &= buf_append_cstr(pairs, "\"");
    return ok;
}

#define g_door_hook_mode (door_call()->door_hook_mode)

/* The twin of door.c's relay state: set once stdin has been drained for a
 * relayed name; every cold exit after that re-feeds these bytes. */
#define g_relay_mode (door_call()->relay_mode)
#define g_relay_payload (door_call()->relay_payload)
#define g_relay_payload_len (door_call()->relay_payload_len)

/* Set once in `main` from argv; the leading door flags are stripped from the argv forwarded
 * onward, so this is the only record. */
#define g_door_advisory (door_call()->door_advisory)

/* True iff the caller declared hook mode via `DOOR_STDIN_MODE_ENV_NAME`
 * (door_core.h), by VALUE, matching `DOOR_STDIN_MODE_HOOK_VALUE` exactly --
 * no third state, no partial match. */
static int door_stdin_mode_is_hook(void) {
    const char *value = getenv(DOOR_STDIN_MODE_ENV_NAME);
    return value != NULL && strcmp(value, DOOR_STDIN_MODE_HOOK_VALUE) == 0;
}

/* `door_stdin_reader_t` for POSIX standard input. Reaching this callback at
 * all means hook mode was declared -- an ordinary blocking `read()` is
 * correct here (door_core.h's own docs on why the NO-mode-declared case
 * must never reach a read call at all, not this one). `EINTR` retries in
 * place, matching this file's other read loops; `0` is true end-of-stream,
 * the same value `door_drain_stdin_bounded`'s shared loop already treats
 * as "stop" on the Windows side via `ERROR_BROKEN_PIPE`. */
static long door_stdin_read_chunk(void *reader_ctx, char *buf, size_t cap) {
    (void)reader_ctx;
    for (;;) {
        ssize_t n = read(STDIN_FILENO, buf, cap);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        return (long)n;
    }
}


#define g_hook_payload (door_call()->hook_payload)
#define g_hook_payload_len (door_call()->hook_payload_len)
#define g_hook_op (door_call()->hook_op)


#define DOOR_SUBMIT_ASK_OP "hooks.submit_engine_ask"

static int door_hook_read_deadline_ms(void) {
    return door_hook_op_is_submit(g_hook_op) ? DOOR_HOOK_SUBMIT_READ_DEADLINE_MS
                                             : DOOR_HOOK_READ_DEADLINE_MS;
}

_Static_assert(DOOR_HOOK_READ_DEADLINE_MS == DOOR_HOOK_PROBE_MS &&
               DOOR_HOOK_SUBMIT_READ_DEADLINE_MS == DOOR_HOOK_LIVE_READ_MS,
               "door_core.h hook bounds drifted from this file's macros");

/* Total ms the hook read actually allowed, set once the plan is known; 0 until then. */
#define g_hook_read_total_ms (door_call()->hook_read_total_ms)
#define g_hook_sign_ms (door_call()->hook_sign_ms)
#define g_hook_read_started_ms (door_call()->hook_read_started_ms)

/* Non-consuming: 0 only on EOF or a hard socket error. No bytes pending is "open". */
static int hook_peer_open(int fd) {
    char c;
    for (;;) {
        ssize_t n = recv(fd, &c, 1, MSG_PEEK | MSG_DONTWAIT);
        if (n > 0) return 1;
        if (n == 0) return 0;
        if (errno == EINTR) continue;
        return errno == EAGAIN || errno == EWOULDBLOCK;
    }
}

/* The process holding the other end of the socket; 0 when the system does not say. */
static pid_t hook_peer_pid(int fd) {
    pid_t peer = 0;
#if defined(__APPLE__)
    socklen_t len = sizeof peer;
    if (getsockopt(fd, 0 /* SOL_LOCAL */, 0x002 /* LOCAL_PEERPID */, &peer, &len) != 0) return 0;
#elif defined(SO_PEERCRED)
    struct ucred cred;
    socklen_t len = sizeof cred;
    if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &cred, &len) != 0) return 0;
    peer = cred.pid;
#else
    (void)fd;
#endif
    return peer;
}

/* kill(pid,0) on it. An unreadable peer pid answers 1 (peer-open alone decides). */
static int hook_engine_alive(int fd) {
    pid_t peer = hook_peer_pid(fd);
    if (peer <= 0) return 1;
    return kill(peer, 0) == 0 || errno == EPERM;
}

/* Hook-mode read: PROBE first; on expiry extend by door_hook_read_plan only while the peer is
 * open and its process alive, so a dead or closed engine fails open at the probe. */
static int read_hook_line(int fd, buf_t *resp) {
    int first = door_hook_first_read_ms(g_hook_op);
    g_hook_read_started_ms = monotonic_ms();
    g_hook_read_total_ms = first;
    if (g_hook_sign_ms) {
        g_hook_read_total_ms = g_hook_sign_ms;
        int state = read_line_bounded(fd, resp, g_hook_sign_ms);
        if (state != READ_DEADLINE || resp->len == 0) return state;
        g_hook_read_total_ms = DOOR_HOOK_LIVE_READ_MS;
        return read_line_bounded(fd, resp, DOOR_HOOK_LIVE_READ_MS - g_hook_sign_ms);
    }
    int state = read_line_bounded(fd, resp, door_hook_clamp_to_total(first));
    if (state != READ_DEADLINE) return state;
    int more = door_hook_read_plan(g_hook_op, hook_peer_open(fd), hook_engine_alive(fd));
    if (more <= 0) return READ_DEADLINE;
    g_hook_read_total_ms = first + more;
    return read_line_bounded(fd, resp, door_hook_clamp_to_total(more));
}

#define g_call_started_ms (door_call()->call_started_ms)

static int door_hook_total_left_ms(void) {
    if (!g_door_hook_mode || !door_hook_op_is_submit(g_hook_op) || !g_call_started_ms) return INT_MAX;
    return remaining_ms(g_call_started_ms, DOOR_HOOK_SUBMIT_TOTAL_MS);
}
/* The warm-call leg in flight (connect, deliver, read; "-" before the socket is touched) and when
 * it began; door_log_fail_open reports both so a freeze names its leg. */
#define g_leg (door_call()->leg)
/* DOOR_NO_VERDICT_* once a delivered hook call is known to have no verdict; a broken answer or a lost connection
 * leaves it 0, and the call is then allowed with a warning. */
#define g_no_verdict (door_call()->no_verdict)
#define g_native_lost (door_call()->native_lost)
/* `door_submission_kind` of the payload in `g_hook_payload`. */
#define g_submission_kind (door_call()->submission_kind)
static int door_wd_emit_submission(int delivered);
#define g_leg_started_ms (door_call()->leg_started_ms)
static void door_enter_leg(const char *leg) { g_leg = leg; g_leg_started_ms = monotonic_ms(); }

/* ---- Whole-call watchdog. One alarm bounds every leg before a cold child exists, then bounds the
 * child the door owns. The handler uses open/write/close/kill/waitpid/nanosleep/_exit only. A test
 * build reads its deadlines from the environment. */
#define g_wd_delivered (door_call()->wd_delivered)
#define g_wd_reply_read (door_call()->wd_reply_read)
#define g_wd_child_phase (door_call()->wd_child_phase)
#define g_wd_child (door_call()->wd_child)
#define g_wd_child_is_group (door_call()->wd_child_is_group)
#define g_wd_budget_s (door_call()->wd_budget_s)
/* invariant: made by `door_wd_prepare` before delivery and published whole, as the handler may neither judge nor
 * allocate. NULL: the handler has nothing to refuse. */
#define g_wd_delete_answer (door_call()->wd_delete_answer)
#define g_wd_loss_answer (door_call()->wd_loss_answer)
#define g_wd_loss_line (door_call()->wd_loss_line)
#define g_fail_log_path (door_call()->fail_log_path)

static unsigned door_wd_seconds(const char *test_env, unsigned production) {
#ifdef DOOR_TEST_BUILD
    const char *v = getenv(test_env);
    if (v && v[0]) {
        long n = strtol(v, NULL, 10);
        if (n > 0 && n < 100000) return (unsigned)n;
    }
#else
    (void)test_env;
#endif
    return production;
}

static void wd_put(int fd, const char *s) {
    size_t len = strlen(s);
    while (len > 0) {
        ssize_t w = write(fd, s, len);
        if (w <= 0) return;
        s += w;
        len -= (size_t)w;
    }
}

static void wd_put_uint(int fd, unsigned long v) {
    char digits[24];
    int i = (int)sizeof digits;
    digits[--i] = '\0';
    do { digits[--i] = (char)('0' + v % 10); v /= 10; } while (v > 0 && i > 0);
    wd_put(fd, digits + i);
}

static void door_wd_on_alarm(int sig) {
    (void)sig;
    const char *leg = g_leg ? g_leg : "-";
    if (g_wd_child_phase) {
        pid_t pid = g_wd_child;
        pid_t target = g_wd_child_is_group ? -pid : pid;
        int status = 0;
        kill(target, SIGTERM);
        for (unsigned i = 0; i < DOOR_COLD_CHILD_TERM_GRACE_S * 10; i++) {
            if (waitpid(pid, &status, WNOHANG) != 0) goto reaped;
            struct timespec tick = {0, 100000000L};
            nanosleep(&tick, NULL);
        }
        kill(target, SIGKILL);
        while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
reaped:
        if (g_wd_child_is_group) kill(target, SIGKILL);
        wd_put(STDERR_FILENO, "door: cold child pid ");
        wd_put_uint(STDERR_FILENO, (unsigned long)pid);
        wd_put(STDERR_FILENO, " did not exit within ");
        wd_put_uint(STDERR_FILENO, g_wd_budget_s);
        wd_put(STDERR_FILENO, "s and was stopped. The work may have partly run.\n");
        _exit(DOOR_DEADLINE_EXIT_CODE);
    }
    if (g_wd_reply_read) {
        wd_put(STDERR_FILENO, "door: stopped in the ");
        wd_put(STDERR_FILENO, leg);
        wd_put(STDERR_FILENO, " leg after ");
        wd_put_uint(STDERR_FILENO, g_wd_budget_s);
        wd_put(STDERR_FILENO, "s. The op finished; its reply was read but not fully written to stdout.\n");
        _exit(g_door_hook_mode ? 1 : DOOR_DEADLINE_EXIT_CODE);
    }
    if (g_door_hook_mode && !g_relay_mode) {
        const char *deny = __atomic_load_n(&g_wd_delete_answer, __ATOMIC_ACQUIRE), *line = NULL;
        if (!deny && g_wd_delivered) {
            deny = __atomic_load_n(&g_wd_loss_answer, __ATOMIC_ACQUIRE);
            line = __atomic_load_n(&g_wd_loss_line, __ATOMIC_ACQUIRE);
        }
        if (deny) {
            wd_put(STDOUT_FILENO, deny);
            int fd = line ? open(g_fail_log_path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0600) : -1;
            if (fd >= 0) {
                wd_put(fd, line);
                close(fd);
            }
            _exit(0);
        }
    }
    if (door_wd_emit_submission((int)g_wd_delivered)) _exit(0);
    if (g_wd_delivered) {
        if (g_relay_mode) _exit(0);
        if (g_door_hook_mode) {
            wd_put(STDERR_FILENO, "door: stopped in the ");
            wd_put(STDERR_FILENO, leg);
            wd_put(STDERR_FILENO, " leg after the request was delivered; the op may have completed.\n");
            _exit(1);
        }
        wd_put(STDOUT_FILENO, "{\"jsonrpc\":\"2.0\",\"id\":1,\"error\":{\"code\":-32004,\"message\":\""
                              DOOR_INDETERMINATE_PREFIX "door stopped in the ");
        wd_put(STDOUT_FILENO, leg);
        wd_put(STDOUT_FILENO, " leg after ");
        wd_put_uint(STDOUT_FILENO, g_wd_budget_s);
        wd_put(STDOUT_FILENO, "s; the door stopped waiting, the engine did not stop working)\"}}\n");
        _exit(1);
    }
    wd_put(STDERR_FILENO, "door: stopped in the ");
    wd_put(STDERR_FILENO, leg);
    wd_put(STDERR_FILENO, " leg after ");
    wd_put_uint(STDERR_FILENO, g_wd_budget_s);
    wd_put(STDERR_FILENO, "s. The op did not run.\n");
    _exit(g_door_hook_mode ? 1 : DOOR_DEADLINE_EXIT_CODE);
}

static void door_wd_arm(unsigned seconds) {
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = door_wd_on_alarm;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGALRM, &sa, NULL);
    g_wd_budget_s = seconds;
    alarm(seconds);
}

static void door_wd_disarm(void) {
    alarm(0);
    g_wd_child_phase = 0;
}

/* Appends one line per fail-open to <settings>/state/door-fail-open.log so a
 * stall names its cause. One O_APPEND write; every failure here is silent --
 * the log never changes the verdict. The engine's pid/start time are not
 * known to the door and are logged as "-". */
#define g_looked_in (door_call()->looked_in)
#define g_fail_logged (door_call()->fail_logged)

/* Fills `note` for a failure envelope: the log path, where the engine was sought, and whether this
 * session already saw this cause (the log's last 16KB; unreadable reads as "not a repeat"). Call
 * after door_log_fail_open(detail). */
static void door_fail_note_fill(door_fail_note_t *note, const char *detail) {
    note->repeat = 0;
    note->no_role = door_hook_brings_role(g_hook_op, g_hook_payload, g_hook_payload_len);
    note->where = g_looked_in[0] ? g_looked_in : NULL;
    note->log_path = g_fail_log_path[0] ? g_fail_log_path : NULL;
    if (!g_fail_log_path[0] || !g_hook_payload) return;
    char session[72];
    door_hook_session_token(g_hook_payload, g_hook_payload_len, session, sizeof session);
    if (!session[0]) return;
    int fd = open(g_fail_log_path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return;
    off_t size = lseek(fd, 0, SEEK_END);
    off_t from = size > 16384 ? size - 16384 : 0;
    char tail[16384];
    ssize_t got = pread(fd, tail, sizeof tail, from);
    close(fd);
    if (got <= 0) return;
    int kind = door_hook_failure_kind(detail);
    note->repeat = door_hook_failure_repeats(tail, (size_t)got, session, kind, g_fail_logged[kind]);
}

/* Set by a caller that is about to DENY an irreversible-shaped payload: the fail-open line is
 * still classed irreversible, but the "allowed UNCHECKED" stderr warning would be false. */
#define g_fail_open_denied (door_call()->fail_open_denied)
/* 1 while `door_log_fail_open` makes the line for `door_wd_on_alarm` instead of appending one: it then tells the
 * moment the whole-call deadline passes. */
#define g_log_for_deadline (door_call()->log_for_deadline)

static void door_log_fail_open(const char *cause) {
    char home[PATH_MAX];
    if (!settings_home_path(home, sizeof home)) return;
    char path[PATH_MAX + 32];
    if (snprintf(path, sizeof path, "%s/state", home) >= (int)sizeof path) return;
    (void)mkdir(path, 0700);
    if (snprintf(path, sizeof path, "%s/state/door-fail-open.log", home) >= (int)sizeof path) return;
    snprintf(g_fail_log_path, sizeof g_fail_log_path, "%s", path);
    int fd = g_log_for_deadline ? -1 : open(path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0600);
    if (fd < 0 && !g_log_for_deadline) return;
    /* First line of <settings>/state/warm-stall-dir.txt (written by the engine); "unknown" if absent or empty. */
    char stall_dir[384] = "unknown";
    if (snprintf(path, sizeof path, "%s/state/warm-stall-dir.txt", home) < (int)sizeof path) {
        int pfd = open(path, O_RDONLY | O_CLOEXEC);
        if (pfd >= 0) {
            char raw[sizeof stall_dir];
            ssize_t got = read(pfd, raw, sizeof raw - 1);
            close(pfd);
            if (got > 0) {
                size_t len = 0;
                while (len < (size_t)got && raw[len] != '\n' && raw[len] != '\r') len++;
                if (len > 0) { memcpy(stall_dir, raw, len); stall_dir[len] = '\0'; }
            }
        }
    }
    long long elapsed = g_call_started_ms ? monotonic_ms() - g_call_started_ms : 0;
    long long leg_ms = g_leg_started_ms ? monotonic_ms() - g_leg_started_ms : 0;
    time_t now = time(NULL);
    if (g_log_for_deadline) {
        now += (time_t)(g_wd_budget_s - elapsed / 1000);
        elapsed = g_wd_budget_s * 1000LL;
        leg_ms = 0;
    }
    struct tm tmv;
    char ts[32] = "-";
    if (gmtime_r(&now, &tmv)) strftime(ts, sizeof ts, "%Y-%m-%dT%H:%M:%SZ", &tmv);
    char session[72];
    if (g_hook_payload) door_hook_session_token(g_hook_payload, g_hook_payload_len, session, sizeof session);
    else door_hook_session_token(g_relay_payload, g_relay_payload_len, session, sizeof session);
    const char *current_test = getenv(DOOR_TEST_ENV_CURRENT);
    const char *suite = getenv(DOOR_TEST_ENV_SUITE);
    char op_fields[192];
    door_log_op_fields(op_fields, sizeof op_fields,
                       g_hook_op[0] ? g_hook_op : g_own_basename_ok ? g_own_basename : NULL, g_door_hook_mode,
                       g_relay_mode, (current_test && *current_test) || (suite && *suite));
    int kind = door_hook_failure_kind(cause);
    if (!g_log_for_deadline) g_fail_logged[kind]++;
    /* class= is irreversible when the payload is an irreversible-shaped Bash/PowerShell call. */
    char irr_command[240];
    irr_command[0] = '\0';
    int irreversible = g_hook_payload &&
                       door_payload_irreversible_command(g_hook_payload, g_hook_payload_len,
                                                         irr_command, sizeof irr_command);
    /* detail= carries the whole cause when cause= clips it at 160. */
    char whole[DOOR_SERVER_ERROR_DETAIL_CAP * 2 + 16];
    char detail_field[sizeof whole + 16] = "";
    door_log_oneline(whole, sizeof whole, cause ? cause : "-");
    if (strlen(whole) > 160) snprintf(detail_field, sizeof detail_field, "detail=%s ", whole);
    char line[sizeof detail_field + 1200];
    int n = snprintf(line, sizeof line,
                     "ts=%s session=%s kind=%s deadline_ms=%d elapsed_ms=%lld %s door_pid=%ld class=%s leg=%s leg_ms=%lld %scause=%.160s stall_dir=%.380s\n",
                     ts, session[0] ? session : "-", door_hook_failure_kind_name(kind),
                     !g_door_hook_mode
                         ? (g_relay_mode ? DOOR_RELAY_READ_DEADLINE_MS : DOOR_READ_DEADLINE_MS)
                         : g_hook_read_total_ms ? g_hook_read_total_ms : door_hook_read_deadline_ms(),
                     elapsed, op_fields, (long)getpid(),
                     irreversible ? "irreversible" : "recoverable", g_log_for_deadline ? "deadline" : g_leg, leg_ms,
                     detail_field, whole, stall_dir);
    if (n > 0) {
        if ((size_t)n >= sizeof line) { n = (int)sizeof line - 1; line[n - 1] = '\n'; }
        if (g_log_for_deadline) {
            char *kept = (char *)malloc((size_t)n + 1);
            if (kept) {
                memcpy(kept, line, (size_t)n);
                kept[n] = '\0';
                __atomic_store_n(&g_wd_loss_line, kept, __ATOMIC_RELEASE);
            }
            return;
        }
        write_all_fd(fd, line, (size_t)n);
    }
    if (g_log_for_deadline) return;
    close(fd);
    if (irreversible && !g_fail_open_denied) {
        char warning[640];
        door_irreversible_unchecked_reason(warning, sizeof warning, whole,
                                           irr_command[0] ? irr_command : NULL);
        fprintf(stderr, "%s\n", warning);
    }
}

#define g_svc_dir (door_call()->svc_dir)

/* Appends one `hook_timeout` row to <svc dir>/degrade.jsonl per cold-leg kill, in the shape of
 * telemetry.py :: record_degrade; read back by telemetry.py :: door_cold_leg_kill_rows.
 * The svc dir is the connect-leg's private socket dir, so it already exists when set.
 * Twin of door.c's; every failure is silent -- the row never changes the verdict or a spawn. */
static void door_log_cold_leg_kill(int irreversible_shaped) {
    if (!g_svc_dir[0]) return;
    char path[PATH_MAX + 32];
    if (snprintf(path, sizeof path, "%s/degrade.jsonl", g_svc_dir) >= (int)sizeof path) return;
    int fd = open(path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0600);
    if (fd < 0) return;
    time_t now = time(NULL);
    struct tm tmv;
    char ts[32] = "-";
    if (gmtime_r(&now, &tmv)) strftime(ts, sizeof ts, "%Y-%m-%dT%H:%M:%SZ", &tmv);
    char line[192];
    int n = snprintf(line, sizeof line,
                     "{\"ts\": \"%s\", \"kind\": \"hook_timeout\", "
                     "\"cause\": \"door.cold_leg_kill: irreversible_shaped=%s\"}\n",
                     ts, irreversible_shaped ? "true" : "false");
    if (n > 0 && (size_t)n < sizeof line) write_all_fd(fd, line, (size_t)n);
    close(fd);
}

/* An engine-ask submission the engine could not take is kept on disk, no engine call.
 * 1 = spooled (id in `id`), 0 = not an ask or the write failed. */
static int hook_op_is_submit_ask(void) {
    return strcmp(g_hook_op, DOOR_SUBMIT_ASK_OP) == 0 || g_submission_kind == DOOR_SUBMISSION_ASK;
}

static int hook_op_is_submit_bug_blitz(void) {
    return strcmp(g_hook_op, DOOR_HOOK_OP_SUBMIT_BUG_BLITZ) == 0 ||
           g_submission_kind == DOOR_SUBMISSION_BUG_BLITZ;
}

static int spool_submit_ask(const char *reason, char id[17]) {
    if (!g_hook_payload || !hook_op_is_submit_ask()) return 0;
    buf_t root;
    if (!buf_init(&root, 256)) return 0;
    int got = door_hook_spool_root(g_hook_payload, g_hook_payload_len, &root);
    door_act_begin();
    int r = got ? door_spool_hook_payload(root.data, g_hook_payload, g_hook_payload_len,
                                          DOOR_SUBMIT_ASK_OP, reason, id) : 0;
    door_act_end();
    free(root.data);
    if (r == 0) fprintf(stderr, "door: could not spool the ask\n");
    return r != 0;
}

/* Set on a path where an unanswered ask is never denied: `--advisory` before delivery, or an exit
 * code with no output. The watchdog never denies at all. */
#define g_submit_deny_off (door_call()->submit_deny_off)

/* An unanswered ask is denied only when the call named the submit op itself. A payload recognised
 * on any other route is told the same text. */
static int submit_ask_may_deny(void) {
    return !g_submit_deny_off && strcmp(g_hook_op, DOOR_SUBMIT_ASK_OP) == 0;
}

/* A submit-ask the engine did not take and the spool did not keep is answered with a PreToolUse
 * deny naming NOT SPOOLED, so the engine-ask stub never runs and a retry is known safe (authority:
 * the registered `submit-engine-ask` guard class in coordinator_core/deny_registry.py): static
 * bytes, no heap, so no allocation failure can leave stdout empty. */
#define DOOR_SUBMIT_UNSPOOLED_ADVISORY \
    "{\"systemMessage\":\"coordinator: NOT SPOOLED: the engine gave no answer and the ask could not be spooled; " \
    "nothing was minted - list recent runs under state/warp, then re-submit if none.\",\"suppressOutput\":false," \
    "\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\",\"permissionDecision\":\"deny\"," \
    "\"permissionDecisionReason\":\"coordinator: NOT SPOOLED: the engine gave no answer and the ask could " \
    "not be spooled; nothing was minted - list recent runs under state/warp, then re-submit if none.\"}}\n"

/* The NOT SPOOLED text without a deny. */
#define DOOR_SUBMIT_UNSPOOLED_TOLD \
    "{\"systemMessage\":\"coordinator: NOT SPOOLED: the engine gave no answer and the ask could not be spooled; " \
    "nothing was minted - list recent runs under state/warp, then re-submit if none.\",\"suppressOutput\":false," \
    "\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\"," \
    "\"additionalContext\":\"coordinator: NOT SPOOLED: the engine gave no answer and the ask could " \
    "not be spooled; nothing was minted - list recent runs under state/warp, then re-submit if none.\"}}\n"

static void emit_submit_unspooled_advisory(void) {
    if (submit_ask_may_deny()) {
        write_all_fd(STDOUT_FILENO, DOOR_SUBMIT_UNSPOOLED_ADVISORY, sizeof DOOR_SUBMIT_UNSPOOLED_ADVISORY - 1);
    } else {
        write_all_fd(STDOUT_FILENO, DOOR_SUBMIT_UNSPOOLED_TOLD, sizeof DOOR_SUBMIT_UNSPOOLED_TOLD - 1);
    }
}

/* A bug-blitz submit the engine gave no answer for: the op may have minted rows, so the remedy is
 * an identical re-submit. Static bytes, recoverable (never a deny). */
#define DOOR_SUBMIT_BUG_BLITZ_ADVISORY \
    "{\"systemMessage\":\"coordinator: the engine gave no answer in time for the bug-blitz submit; " \
    "rows may be minted under state/scratch/bug-blitz - re-submit the identical call from the same session, it reuses an unfired mint, else it mints afresh.\"," \
    "\"suppressOutput\":false,\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\"," \
    "\"additionalContext\":\"coordinator: the engine gave no answer in time for the bug-blitz submit; " \
    "rows may be minted under state/scratch/bug-blitz - re-submit the identical call from the same session, it reuses an unfired mint, else it mints afresh.\"}}\n"

static void emit_submit_bug_blitz_advisory(void) {
    write_all_fd(STDOUT_FILENO, DOOR_SUBMIT_BUG_BLITZ_ADVISORY, sizeof DOOR_SUBMIT_BUG_BLITZ_ADVISORY - 1);
}

/* An ask delivered to an engine that never answered: the run may already be minted. */
#define DOOR_SUBMIT_CUT_OFF_ADVISORY \
    "{\"systemMessage\":\"coordinator: the engine gave no answer for the engine-ask submit; list recent runs " \
    "under state/warp before re-submitting.\",\"suppressOutput\":false," \
    "\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\"," \
    "\"additionalContext\":\"coordinator: the engine gave no answer for the engine-ask submit; " \
    "the run may be minted - list recent runs under state/warp before re-submitting.\"}}\n"

/* A spooled ask whose spooled envelope could not be built: stack-only deny naming the spool id. */
#define DOOR_SUBMIT_SPOOLED_ADVISORY \
    "{\"systemMessage\":\"coordinator: SPOOLED as %s: do not resubmit.\"," \
    "\"suppressOutput\":false,\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\"," \
    "\"permissionDecision\":\"deny\",\"permissionDecisionReason\":\"coordinator: SPOOLED as %s: " \
    "do not resubmit.\"}}\n"

/* The SPOOLED text without a deny. */
#define DOOR_SUBMIT_SPOOLED_TOLD \
    "{\"systemMessage\":\"coordinator: SPOOLED as %s: do not resubmit.\"," \
    "\"suppressOutput\":false,\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\"," \
    "\"additionalContext\":\"coordinator: SPOOLED as %s: do not resubmit.\"}}\n"

static void emit_submit_spooled_advisory(const char *id) {
    char line[384];
    int n = submit_ask_may_deny()
        ? snprintf(line, sizeof line, DOOR_SUBMIT_SPOOLED_ADVISORY, id, id)
        : snprintf(line, sizeof line, DOOR_SUBMIT_SPOOLED_TOLD, id, id);
    if (n <= 0 || (size_t)n >= sizeof line) return;
    write_all_fd(STDOUT_FILENO, line, (size_t)n);
}

/* Cuts the deny members `build_hook_spooled_envelope` writes last inside hookSpecificOutput. */
static void drop_submit_deny(buf_t *out) {
    static const char cut[] = ",\"permissionDecision\":";
    size_t n = sizeof cut - 1;
    for (size_t i = 0; i + n <= out->len; i++) {
        if (memcmp(out->data + i, cut, n) != 0) continue;
        out->len = i;
        buf_append_cstr(out, "}}\n");
        return;
    }
}

/* Longest the watchdog waits for its spool write before answering without it. */
#define DOOR_WD_SPOOL_WAIT_S 1

/* The spool write did not return: a second alarm answers and exits. */
static void door_wd_spool_overran(int sig) {
    (void)sig;
    emit_submit_unspooled_advisory();
    _exit(0);
}

/* The watchdog's answer for a submission, never a deny; 0 when the call is not one. An ask that was
 * not delivered is spooled first. The spool is not async-signal-safe, so a second alarm bounds it. */
static int door_wd_emit_submission(int delivered) {
    if (!g_door_hook_mode) return 0;
    if (hook_op_is_submit_bug_blitz()) {
        emit_submit_bug_blitz_advisory();
        return 1;
    }
    if (!hook_op_is_submit_ask()) return 0;
    g_submit_deny_off = 1;
    if (delivered) {
        write_all_fd(STDOUT_FILENO, DOOR_SUBMIT_CUT_OFF_ADVISORY, sizeof DOOR_SUBMIT_CUT_OFF_ADVISORY - 1);
        return 1;
    }
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = door_wd_spool_overran;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGALRM, &sa, NULL);
    sigset_t alarm_only;
    sigemptyset(&alarm_only);
    sigaddset(&alarm_only, SIGALRM);
    sigprocmask(SIG_UNBLOCK, &alarm_only, NULL);
    alarm(DOOR_WD_SPOOL_WAIT_S);
    char id[17] = "";
    int spooled = spool_submit_ask("coordinator-door: stopped before the ask was delivered", id);
    alarm(0);
    if (spooled) emit_submit_spooled_advisory(id);
    else emit_submit_unspooled_advisory();
    return 1;
}

static int emit_hook_pass_loudly(const char *reason) {
    door_log_fail_open(reason);
    buf_t event, out;
    const char *event_name = NULL;
    char spool_id[17] = "";
    int have_event = buf_init(&event, 32);
    if (have_event && g_hook_payload &&
        door_hook_event_name(g_hook_payload, g_hook_payload_len, &event)) {
        event_name = event.data;
    }
    int spooled = spool_submit_ask(reason, spool_id);
    if (!spooled && hook_op_is_submit_ask()) {
        if (have_event) free(event.data);
        emit_submit_unspooled_advisory();
        return 0;
    }
    if (!spooled && hook_op_is_submit_bug_blitz()) {
        if (have_event) free(event.data);
        emit_submit_bug_blitz_advisory();
        return 0;
    }
    door_fail_note_t note;
    door_fail_note_fill(&note, reason);
    int built = buf_init(&out, 1024) &&
        (spooled ? build_hook_spooled_envelope(&out, spool_id, event_name)
                 : build_hook_pass_loudly_envelope(&out, reason, event_name, &note));
    if (built && spooled && !submit_ask_may_deny()) drop_submit_deny(&out);
    if (have_event) free(event.data);
    if (!built) {
        if (spooled) emit_submit_spooled_advisory(spool_id);
        else fprintf(stderr, "door: guard did not run: %s\n", reason);
        free(out.data);
        return 0;
    }
    write_all_fd(STDOUT_FILENO, out.data, out.len);
    free(out.data);
    return 0;
}

static int emit_hook_deny(const char *reason);

/* An irreversible-shaped payload no verdict covered: denied, naming detail and command.
 * Callers log the engine-friction row. */
static int emit_hook_irreversible_unchecked(const char *detail) {
    char command[240], reason[640];
    door_payload_irreversible_command(g_hook_payload, g_hook_payload_len, command, sizeof command);
    snprintf(reason, sizeof reason,
             "coordinator-door: irreversible-shaped command DENIED, no engine verdict (%s): %s; retry once the engine answers",
             (detail && *detail) ? detail : "no detail",
             command[0] ? command : "(command not captured)");
    return emit_hook_deny(reason);
}


/* HOOK-MODE REPO-ROOT PRE-CHECK, entrypoint `hooks.preuse_bash_dispatch` only;
 * the twin of door.c's block of the same name (see there). Declared here, not
 * in door_core.h. */
int door_repo_root_search_precheck_payload(const char *payload, size_t plen, buf_t *out);

#define DOOR_PRECHECK_ENTRYPOINT "hooks.preuse_bash_dispatch"
#define g_precheck_armed (door_call()->precheck_armed)
#define g_precheck_env (door_call()->precheck_env)

static void hook_precheck_prepare(void) {
    g_precheck_env.len = 0;
    if (!g_hook_payload || !buf_init(&g_precheck_env, 1024)) return;
    if (door_repo_root_search_precheck_payload(g_hook_payload, g_hook_payload_len, &g_precheck_env) != 1) {
        g_precheck_env.len = 0;
    }
}

/* `door_work_loss_without_verdict` of this call: 0 unless a guard question ran out of time. */
static int work_loss_state(char *form, size_t cap, char *text, size_t tcap) {
    if (!g_no_verdict || !g_door_hook_mode || g_door_advisory || !g_hook_payload ||
        !door_hook_call_reverdicts_cold(g_hook_op, g_hook_payload, g_hook_payload_len)) return 0;
    int state = door_work_loss_without_verdict(g_hook_payload, g_hook_payload_len, g_no_verdict, form, cap, text, tcap);
    if (state == 1) return 1;
    int unverified = door_unverified_delete(g_hook_payload, g_hook_payload_len, text, tcap);
    if (unverified == 1 || !state) state = unverified;
    if (state && state == unverified && form && cap && (state == 1 || !form[0])) snprintf(form, cap, "delete, target unknown");
    return state;
}

/* `work_loss_state`, with the line that counts it. */
static int work_loss_logged(char *text, size_t tcap) {
    char form[32] = "", cause[120];
    int state = work_loss_state(form, sizeof form, text, tcap);
    if (!state) return 0;
    snprintf(cause, sizeof cause, "work-loss %s, %s: %s", state == 1 ? "refused" : "allowed",
             g_no_verdict == DOOR_NO_VERDICT_PROGRAM_LOST ? "no judge could answer"
             : g_no_verdict == DOOR_NO_VERDICT_WORKER_LOST ? "the guard's worker died" : "no guard verdict in time", form);
    if (state == 1) g_fail_open_denied = 1;
    door_log_fail_open(cause);
    return state;
}

static void door_wd_publish(const char **answer, const char *reason) {
    buf_t deny;
    if (buf_init(&deny, 512) && build_hook_deny_envelope(&deny, reason) && buf_append(&deny, "", 1)) {
        __atomic_store_n(answer, deny.data, __ATOMIC_RELEASE);
    }
}

/* What `door_wd_on_alarm` says for a call it has to end. */
static void door_wd_prepare(void) {
    char delete_reason[640], loss_text[DOOR_WORK_LOSS_TEXT];
    if (!g_door_hook_mode || !g_hook_payload) return;
    g_no_verdict = DOOR_NO_VERDICT_LATE;
    if (work_loss_state(NULL, 0, loss_text, sizeof loss_text) == 1) {
        g_log_for_deadline = 1;
        work_loss_logged(NULL, 0);
        g_log_for_deadline = 0;
        g_fail_open_denied = 0;
        door_wd_publish(&g_wd_loss_answer, loss_text);
    }
    g_no_verdict = 0;
    if (door_protected_delete_verdict(g_hook_payload, g_hook_payload_len, delete_reason, sizeof delete_reason)) {
        door_wd_publish(&g_wd_delete_answer, delete_reason);
    }
}

/* 1 when the call was refused here; an allowed work-loss command only leaves its log line. */
static int emit_work_loss_refusal(int *rc) {
    char text[DOOR_WORK_LOSS_TEXT];
    if (work_loss_logged(text, sizeof text) != 1) return 0;
    *rc = emit_hook_deny(text);
    return 1;
}

static int emit_precheck_if_matched(void) {
    if (!g_precheck_armed || g_precheck_env.len == 0) return 0;
    /* trap: the rewrite is an allow, and nobody has judged what else stands in the command. */
    if (door_payload_is_irreversible(g_hook_payload, g_hook_payload_len) ||
        door_work_loss_without_verdict(g_hook_payload, g_hook_payload_len, DOOR_NO_VERDICT_LATE, NULL, 0, NULL, 0) == 1 ||
        door_unverified_delete(g_hook_payload, g_hook_payload_len, NULL, 0) == 1) return 0;
    write_all_fd(STDOUT_FILENO, g_precheck_env.data, g_precheck_env.len);
    return 1;
}

static int emit_hook_deny(const char *reason) {
    buf_t out;
    if (!buf_init(&out, 512) || !build_hook_deny_envelope(&out, reason)) {
        fprintf(stderr, "door: hook-mode deny (could not build the envelope)\n");
        free(out.data);
        return g_door_advisory ? 0 : 2;
    }
    write_all_fd(STDOUT_FILENO, out.data, out.len);
    free(out.data);
    return 0;
}


static int emit_indeterminate(const char *detail) {
    buf_t out;
    if (!buf_init(&out, 512)) return 1;
    if (build_indeterminate_envelope(&out, detail)) {
        write_all_fd(STDOUT_FILENO, out.data, out.len);
    }
    free(out.data);
    return 1;
}

/* One-line allow advisory for a post-delivery engine failure of a
 * non-irreversible payload; never carries a permissionDecision. */
static int door_engine_failure_allow_envelope(buf_t *out, const char *detail, const char *event_name) {
    door_fail_note_t note;
    door_fail_note_fill(&note, detail);
    return build_hook_engine_failure_allow_envelope(out, detail, event_name, &note);
}

/* Hook mode, any post-delivery engine failure of a non-irreversible payload:
 * an engine-ask is spooled; everything else is allowed with the one-line
 * advisory. The twin of door.c's. */
static int emit_hook_post_delivery(const char *full_detail) {
    int refused_rc = 0;
    if (!g_no_verdict) g_no_verdict = DOOR_NO_VERDICT_PROGRAM_LOST;
    if (emit_work_loss_refusal(&refused_rc)) return refused_rc;
    if (hook_op_is_submit_bug_blitz()) {
        emit_submit_bug_blitz_advisory();
        return 0;
    }
    buf_t event, out;
    const char *detail = full_detail ? full_detail : "";
    const char *event_name = NULL;
    int have_event = buf_init(&event, 32);
    if (have_event && g_hook_payload &&
        door_hook_event_name(g_hook_payload, g_hook_payload_len, &event)) {
        event_name = event.data;
    }
    char spool_id[17] = "";
    int spooled = spool_submit_ask("coordinator-door: engine gave no answer in time", spool_id);
    if (!spooled && hook_op_is_submit_ask()) {
        if (have_event) free(event.data);
        emit_submit_unspooled_advisory();
        return 0;
    }
    int built = buf_init(&out, 1024) &&
        (spooled ? build_hook_spooled_envelope(&out, spool_id, event_name)
                 : door_engine_failure_allow_envelope(&out, detail, event_name));
    if (built && spooled && !submit_ask_may_deny()) drop_submit_deny(&out);
    if (have_event) free(event.data);
    if (!built) {
        if (spooled) {
            emit_submit_spooled_advisory(spool_id);
            free(out.data);
            return 0;
        }
        fprintf(stderr, "door: engine gave no answer in time: %s\n", g_hook_op);
        free(out.data);
        return 1;
    }
    write_all_fd(STDOUT_FILENO, out.data, out.len);
    free(out.data);
    return 0;
}

static int fall_through(int argc, char **argv, const char *engine_root);
static int
hook_fall_through(int argc, char **argv, const char *engine_root,
                  int budget_ms, const char *post_detail);

static int hook_native_leg(const char *engine_root, int verdict_only);

/* Every post-delivery failure of the warm read; the twin of door.c's. */
static int emit_post_delivery_failure(const char *detail, int argc, char **argv,
                                      const char *engine_root) {
    g_fail_open_denied = g_door_hook_mode && !g_door_advisory && g_hook_payload &&
                         door_payload_is_irreversible(g_hook_payload, g_hook_payload_len);
    door_log_fail_open(detail);
    if (engine_root) snprintf(g_looked_in, sizeof g_looked_in, "%s", engine_root);
    /* A repeat render is harmless, so relay mode goes cold rather than refusing. */
    if (g_relay_mode) return fall_through(argc, argv, engine_root);
    if (g_door_hook_mode && !g_door_advisory && g_hook_payload) {
        char delete_reason[640];
        if (door_protected_delete_verdict(g_hook_payload, g_hook_payload_len, delete_reason, sizeof delete_reason)) {
            return emit_hook_deny(delete_reason);
        }
    }
    if (g_door_hook_mode && !g_door_advisory && g_hook_payload &&
        door_payload_is_irreversible(g_hook_payload, g_hook_payload_len)) {
        int native = hook_native_leg(engine_root, 1);
        if (native) return native == DOOR_NATIVE_REFUSED ? 2 : 0;
        if (g_native_lost == DOOR_NATIVE_REFUSED) return 2;
        door_log_cold_leg_kill(1);
        return emit_hook_irreversible_unchecked(detail);
    }
    if (g_precheck_armed && emit_precheck_if_matched()) return 0;
    if (g_door_hook_mode && !g_door_advisory && door_hook_call_is_only_judged(g_hook_op, g_hook_payload, g_hook_payload_len)) {
        int budget = remaining_ms(g_call_started_ms, DOOR_HOOK_LIVE_READ_MS);
        if (budget > 0) {
            door_log_fail_open("re-verdict cold after a delivered call with no usable answer");
            return hook_fall_through(argc, argv, engine_root, budget, detail);
        }
    }
    if (g_door_hook_mode) return emit_hook_post_delivery(detail);
    if (door_invocation_is_replay_safe(door_entrypoint_basename(), argc, (const char *const *)argv)) {
        fprintf(stderr,
                "[door] %s %s got no usable warm response (%s); re-running cold once (replay-safe)\n",
                door_entrypoint_basename(), argv[1], detail);
        return fall_through(argc, argv, engine_root);
    }
    return emit_indeterminate(detail);
}


/* Spawns `{PYTHON_BIN} {engine_root}/coordinator/bin/coordinator-invoke.py
 * <argv[1:]>` and propagates its exit code. A SCRIPT PATH, deliberately
 * never a bare `-m coordinator_core.invoke`: that script's own
 * `cc_invoke.require_dispatch_engine_on_path()` resolves the engine from
 * WHERE THE SCRIPT ITSELF LIVES (self-location-first), whereas a bare `-m`
 * resolves through the ambient editable-install pin and silently executes a
 * live working tree.
 *
 * `posix_spawnp`, not `posix_spawn`, so a `PYTHON_BIN` of `python3` (the
 * Makefile's default when no path was baked) resolves through PATH while an
 * absolute baked path still works unchanged.
 *
 * Prints nothing on the ordinary fallback route -- a fallback IS normal
 * operation. The two messages this function can print are the genuinely
 * fatal cases: no engine it can name at all, and no interpreter it can
 * launch at all. */
/* Ends a non-hook failure text with the log pointer; call after door_log_fail_open(detail),
 * which is where the rung notes, paths and errno go. Hook mode prints its own text. */
static void door_print_log_pointer(void) {
    if (g_fail_log_path[0]) fputs("Detail: <settings-home>/state/door-fail-open.log\n", stderr);
}

/* Resolves the cold entrypoint `fall_through` spawns into `script_path`
 * (`PATH_MAX` bytes): `<engine>/coordinator/bin/<own basename>.py`, or the
 * extensionless sibling. Returns 0 on success; on failure prints the one
 * diagnostic naming why and returns 1. Shared by both fall-through legs so
 * a hook-mode fall-through can never resolve a different CLI than an
 * ordinary one. */
static int resolve_fallback_script(const char *engine_root, char *script_path) {
    /* Pre-resolution cold legs (escape hatch, install-class, no argv) arrive
     * with no root: climb the ladder here so they reach this machine's
     * pointer. Freed by process exit. */
    char *ladder_root = NULL;
    size_t ladder_len = 0;
    if (engine_root == NULL && resolve_engine_root(&ladder_root, &ladder_len)) {
        engine_root = ladder_root;
    }

    /* `engine_root`, when supplied, was already validated by
     * `resolve_engine_root()`. PM ruling (2026-08-21): a live op must
     * execute the published engine or fail loudly, NEVER degrade to "spawn
     * whatever Python can import". No resolved root refuses outright --
     * no spawn at all. */
    if (engine_root == NULL) {
        const char *notes[3];
        for (int i = 0; i < 3; i++) {
            notes[i] = g_rung_note[i][0] ? g_rung_note[i] : "not consulted";
        }
        if (g_door_hook_mode) {
            fprintf(stderr,
                "door: no stamped engine root: %s; %s; %s. Write the "
                ENGINE_ROOT_SIDECAR_FILENAME " sidecar beside this executable "
                "(coordinator_core/install/door_install.py) or set %s.\n",
                notes[0], notes[1], notes[2], ENGINE_ROOT_ENV_OVERRIDE);
            return 1;
        }
        char detail[3 * (PATH_MAX + 96) + 64];
        snprintf(detail, sizeof detail, "no stamped engine root: %s; %s; %s",
                 notes[0], notes[1], notes[2]);
        door_log_fail_open(detail);
        fprintf(stderr,
            "door: %s did not run because the coordinator engine was not found "
            "(looked at: " ENGINE_ROOT_ENV_OVERRIDE ", the engine-root sidecar beside "
            "this executable and the settings-home pointer file).\n"
            "The work did not run.\n"
            "Run `python3 <engine repo>/scripts/setup.py` (cloud: "
            "`python3 <engine repo>/scripts/cloud_setup.py`), or set "
            ENGINE_ROOT_ENV_OVERRIDE " to the engine folder.\n",
            door_entrypoint_basename());
        door_print_log_pointer();
        return 1;
    }
    const char *root = engine_root;

    /* THE NAME-AWARE COLD LEG, TWO-CANDIDATE, `.py` FIRST -- parity with
     * door.c's own cold leg and with the Python-side `_resolve_entrypoint_
     * script` (coordinator_core/ops/invoke_from_argv.py). Resolves against
     * THIS image's own basename (`door_entrypoint_basename()`), never the
     * hardcoded `coordinator-invoke.py` literal this file used before
     * (finding 3): on POSIX `named_forwarder_path` places the installed
     * image AT the bare name, so any of the twelve installed there would
     * otherwise overwrite the working extensionless script and fall through
     * into `coordinator-invoke.py`'s argument grammar with no refusal --
     * silent mis-dispatch. For a door installed under the default name this
     * is byte-identical to the pre-C0 path (BACKWARD COMPATIBILITY IS AN
     * AC). For any other name with neither candidate present, FAIL CLOSED:
     * refuse outright, no process spawned, rather than substituting a
     * different CLI's grammar. */
    const char *entrypoint_basename = door_entrypoint_basename();

    int n = snprintf(script_path, PATH_MAX,
                     "%s/coordinator/bin/%s.py", root, entrypoint_basename);
    if (n < 0 || (size_t)n >= PATH_MAX) return 1;

    char extensionless_path[PATH_MAX];
    int ext_n = snprintf(extensionless_path, sizeof(extensionless_path),
                          "%s/coordinator/bin/%s", root, entrypoint_basename);
    if (ext_n < 0 || (size_t)ext_n >= sizeof(extensionless_path)) return 1;

    struct stat script_st;
    int py_ok = (stat(script_path, &script_st) == 0) && S_ISREG(script_st.st_mode);
    if (!py_ok) {
        struct stat ext_st;
        int ext_ok = (stat(extensionless_path, &ext_st) == 0) && S_ISREG(ext_st.st_mode);
        if (ext_ok) {
            memcpy(script_path, extensionless_path, PATH_MAX);
        } else {
            if (g_door_hook_mode) {
                fprintf(stderr,
                    "door: this image is named %s, and no matching coordinator/bin "
                    "CLI exists at %s or %s -- refusing to fall through to a "
                    "different CLI's argument grammar rather than mis-dispatching "
                    "silently. Remediation: install a coordinator/bin/%s.py (or "
                    "extensionless coordinator/bin/%s) for this name, or reinstall "
                    "the door under a name that already has one.\n",
                    entrypoint_basename, script_path, extensionless_path,
                    entrypoint_basename, entrypoint_basename);
                return 1;
            }
            char detail[2 * PATH_MAX + 256];
            snprintf(detail, sizeof detail,
                     "no matching coordinator/bin CLI for image %s at %s or %s",
                     entrypoint_basename, script_path, extensionless_path);
            door_log_fail_open(detail);
            fprintf(stderr,
                "door: %s did not run because the engine has no CLI of that name.\n"
                "The work did not run.\n"
                "Install coordinator/bin/%s.py for this name, or reinstall the door "
                "under a name that already has one.\n",
                entrypoint_basename, entrypoint_basename);
            door_print_log_pointer();
            return 1;
        }
    }

    return 0;
}


/* HOOK MODE'S FALL-THROUGH: run the guard cold, never skip it.
 *
 * Every `fall_through` call site is pre-delivery or provably undispatched,
 * so nothing has evaluated this hook yet. Denying there turned a dead or
 * idle-demoted engine into a wall around every Bash call until some other
 * process happened to respawn it. Instead the same entrypoint runs cold
 * (`hook-run.py`, ~0.2s process time) with the payload on its stdin, and
 * its verdict is relayed; the cold leg also asks for the engine back, so
 * only the first call of an outage pays that.
 *
 * PASSES LOUDLY on anything that is not a verdict. The child's stdout is
 * captured, not inherited: a nonzero exit or an empty stdout means the guard
 * did not answer, which gets `emit_hook_pass_loudly` -- never a deny (the
 * engine being down is no reason to wall off Bash) and never a silent pass
 * (an unrun guard must not read as one that allowed). */

#define DOOR_SPAWN_DEBOUNCE_SECS 2.0

/* PUBLISH DRAIN GATE -- mirrors `warm/breadcrumb.py :: publish_marker_held` /
 * `wait_for_publish_release`. While `<svc_dir>/publish.marker` is fresh
 * (mtime within `PUBLISH_MARKER_MAX_AGE_SECS`) this door spawns no warm
 * server and queues behind it for at most `DOOR_DRAIN_WAIT_MS`
 * (`breadcrumb.DRAIN_WAIT_SECS`), then retries the socket once. Stat only: no
 * spawn, no unlink, no holder-pid probe. Any error reads "not held". */
#define DOOR_PUBLISH_MARKER_MAX_AGE_SECS 3600.0
#define DOOR_DRAIN_WAIT_MS 500
#define DOOR_DRAIN_POLL_MS 20

/* RESTART GATE -- `<svc_dir>/restart.marker` (`warm/handover.py ::
 * RESTART_MARKER_NAME`), a zero-byte file the handover holds across the pair
 * swap. Fresh (mtime within `DOOR_RESTART_MARKER_MAX_AGE_SECS`) means a
 * successor is about to listen: a missing-socket caller queues for at most
 * `DOOR_RESTART_WAIT_MS` (clamped by `door_hook_clamp_to_total`), spawns
 * nothing meanwhile, and retries the socket once on release. */
#define DOOR_RESTART_MARKER_MAX_AGE_SECS 10.0
#define DOOR_RESTART_WAIT_MS 10000

/* DEAD-ENGINE NON-HOOK COLD LEG. After RESPAWN ON MISS the cold child is
 * handed `DOOR_COLD_BOOT_WAIT_ENV=DOOR_COLD_BOOT_WAIT_SECS`: it answers the
 * op at once, loudly, instead of sleeping for the booting server. Billed
 * budget of that wait: 0 (`warm/invoke/warm_miss.py :: WARM_BOOT_WAIT_SECS`).
 * A caller-set value wins (setenv overwrite=0). */
#define DOOR_COLD_BOOT_WAIT_ENV "COORDINATOR_WARM_BOOT_WAIT_SECS"
#define DOOR_COLD_BOOT_WAIT_SECS "0"

static int door_marker_fresh(const char *svc_dir, const char *name, double max_age) {
    char marker[PATH_MAX];
    int n = snprintf(marker, sizeof(marker), "%s/%s", svc_dir, name);
    if (n < 0 || (size_t)n >= sizeof(marker)) return 0;
    struct stat st;
    if (stat(marker, &st) != 0) return 0;
    double age = difftime(time(NULL), st.st_mtime);
    return age > -max_age && age < max_age;
}

static int door_publish_marker_held(const char *svc_dir) {
    return door_marker_fresh(svc_dir, "publish.marker", DOOR_PUBLISH_MARKER_MAX_AGE_SECS);
}

static int door_restart_marker_held(const char *svc_dir) {
    return door_marker_fresh(svc_dir, "restart.marker", DOOR_RESTART_MARKER_MAX_AGE_SECS);
}

/* 1 iff publish.marker or restart.marker was held on entry and both released within the wait
 * budget (the caller retries the socket once); 0 if neither held or still held at deadline. */
static int door_drain_publish_hold(const char *svc_dir) {
    int publish = door_publish_marker_held(svc_dir);
    int restart = door_restart_marker_held(svc_dir);
    if (!publish && !restart) return 0;
    long long started = monotonic_ms();
    int wait_ms = door_hook_clamp_to_total(restart ? DOOR_RESTART_WAIT_MS : DOOR_DRAIN_WAIT_MS);
    for (;;) {
        (void)poll(NULL, 0, DOOR_DRAIN_POLL_MS);
        if (!door_publish_marker_held(svc_dir) && !door_restart_marker_held(svc_dir)) return 1;
        if (monotonic_ms() - started >= wait_ms) return 0;
    }
}

static int door_claim_spawn_stamp(const char *svc_dir, int spawn_if_unstampable);
static void door_spawn_detached_python(const char *engine_root, const char *script,
                                       const char *extra_arg, int new_session);

static void door_maybe_spawn_server(const char *engine_root, const char *svc_dir) {
    if (!door_claim_spawn_stamp(svc_dir, 1)) return;
    char server_script[PATH_MAX];
    if (snprintf(server_script, sizeof(server_script),
                 "%s/coordinator_core/warm/server.py", engine_root) < 0) {
        return;
    }
    door_spawn_detached_python(engine_root, server_script, NULL, 0);
}

/* 1 iff this call claimed the boot stamp: no publish hold and no stamp younger than the debounce.
 * One stamp serves the server spawn and the restart spawn, so one of them is in flight per root.
 * A stamp that cannot be written (svc dir or lock file unavailable) returns spawn_if_unstampable: the
 * server spawn goes ahead unstamped, since a dead engine left dead is worse than a debounce miss. */
static int door_claim_spawn_stamp(const char *svc_dir, int spawn_if_unstampable) {
    if (door_publish_marker_held(svc_dir) || door_restart_marker_held(svc_dir)) return 0;
    char lock_path[PATH_MAX];
    if (snprintf(lock_path, sizeof(lock_path), "%s/warm.json.boot.lock", svc_dir) < 0) {
        return 0;
    }

    int fd = open(lock_path, O_CREAT | O_RDWR, 0600);
    if (fd < 0) return spawn_if_unstampable;

    /* Stamp lives at byte offset 1, matching `breadcrumb.py ::
     * _CLAIM_STAMP_OFFSET` (byte 0 is a lock byte this door never takes) --
     * a Python `try_claim_boot` reader of this same file parses it
     * identically. */
    char stamp_buf[32];
    memset(stamp_buf, 0, sizeof(stamp_buf));
    /* `lseek` + `read`/`write` rather than `pread`/`pwrite` -- this file
     * defines no `_POSIX_C_SOURCE`/`_XOPEN_SOURCE` feature-test macro, and
     * `pread`/`pwrite`'s declaration is conditional on one under glibc; the
     * seek-then-io pair needs neither and is what the rest of this door
     * already uses (`lseek` for other offset-based reads in this file). */
    ssize_t got = -1;
    if (lseek(fd, 1, SEEK_SET) != (off_t)-1) {
        got = read(fd, stamp_buf, sizeof(stamp_buf) - 1);
    }

    double now = (double)time(NULL);
    double stamp = -1.0;
    if (got > 0) stamp = strtod(stamp_buf, NULL);
    double age = now - stamp;
    if (stamp > 0.0 && age > -DOOR_SPAWN_DEBOUNCE_SECS && age < DOOR_SPAWN_DEBOUNCE_SECS) {

        close(fd);
        return 0;
    }

    char new_stamp[32];
    int stamp_len = snprintf(new_stamp, sizeof(new_stamp), "%.3f\n", now);
    if (stamp_len > 0 && lseek(fd, 1, SEEK_SET) != (off_t)-1) {
        ssize_t wrote = write(fd, new_stamp, (size_t)stamp_len);
        (void)wrote;
    }
    close(fd);
    return 1;
}

/* Spawns `PYTHON_BIN <script> [extra_arg]` with stdio on /dev/null and PYTHONPATH=<engine_root>
 * prepended; `new_session` also detaches it (new session, or process group where SETSID is absent). Never waits. */
static void door_spawn_detached_python(const char *engine_root, const char *script,
                                       const char *extra_arg, int new_session) {

    /* PYTHONPATH=<engine_root>, PREPENDED ahead of this process's own
     * environment -- mirrors `ops/ceremony/detached_spawn.py ::
     * _child_env`'s own fix for the same defect class door.c's twin
     * describes: a script spawned by resolved path alone (no `-m`) would
     * otherwise resolve `coordinator_core` via whichever finder answers
     * first, which on a box with an ambient editable install is the LIVE
     * working tree, not this validated engine root (DR-315 s2). */
    size_t env_count = 0;
    for (char **p = environ; p && *p; p++) env_count++;
    char **child_env = (char **)calloc(env_count + 2, sizeof(char *));
    char *pythonpath_entry = NULL;
    if (child_env) {
        size_t pp_len = strlen("PYTHONPATH=") + strlen(engine_root) + 1;
        pythonpath_entry = (char *)malloc(pp_len);
        if (pythonpath_entry) {
            snprintf(pythonpath_entry, pp_len, "PYTHONPATH=%s", engine_root);
            child_env[0] = pythonpath_entry;
            for (size_t i = 0; i < env_count; i++) child_env[1 + i] = environ[i];
            child_env[1 + env_count] = NULL;
        } else {
            free(child_env);
            child_env = NULL;
        }
    }

    char *spawn_argv[4];
    spawn_argv[0] = (char *)PYTHON_BIN;
    spawn_argv[1] = (char *)script;
    spawn_argv[2] = (char *)extra_arg;
    spawn_argv[3] = NULL;

    posix_spawnattr_t sattr;
    int sattr_ok = 0;
    if (new_session && posix_spawnattr_init(&sattr) == 0) {
#ifdef POSIX_SPAWN_SETSID
        sattr_ok = posix_spawnattr_setflags(&sattr, POSIX_SPAWN_SETSID) == 0;
#else
        sattr_ok = posix_spawnattr_setpgroup(&sattr, 0) == 0 &&
                   posix_spawnattr_setflags(&sattr, POSIX_SPAWN_SETPGROUP) == 0;
#endif
        if (!sattr_ok) posix_spawnattr_destroy(&sattr);
    }

    posix_spawn_file_actions_t actions;
    int actions_ok = posix_spawn_file_actions_init(&actions) == 0;
    if (actions_ok) {
        int devnull = open("/dev/null", O_RDWR);
        if (devnull >= 0) {
            posix_spawn_file_actions_adddup2(&actions, devnull, STDIN_FILENO);
            posix_spawn_file_actions_adddup2(&actions, devnull, STDOUT_FILENO);
            posix_spawn_file_actions_adddup2(&actions, devnull, STDERR_FILENO);
            
            posix_spawn_file_actions_addclose(&actions, devnull);
        }
    }

    pid_t pid = 0;
    posix_spawnp(&pid, PYTHON_BIN, actions_ok ? &actions : NULL, sattr_ok ? &sattr : NULL,
                 spawn_argv, child_env ? child_env : environ);
    if (actions_ok) posix_spawn_file_actions_destroy(&actions);
    if (sattr_ok) posix_spawnattr_destroy(&sattr);

    free(pythonpath_entry);
    free(child_env);
}

/* Make-before-break restart (`warm-engine-stop.py --restart`) of a dead or wedged engine, in a new
 * session. An engine root without the script spawns nothing. */
static void door_restart_engine_async(const char *engine_root) {
    if (!engine_root || !g_svc_dir[0]) return;
    char script[PATH_MAX];
    if (snprintf(script, sizeof script, "%s/coordinator/bin/warm-engine-stop.py", engine_root) >=
        (int)sizeof script) {
        return;
    }
    if (access(script, F_OK) != 0) return;
    if (!door_claim_spawn_stamp(g_svc_dir, 0)) return;
    door_spawn_detached_python(engine_root, script, "--restart", 1);
}

/* The installed native program when `argv` under `name` is routed to it and it is on. */
static int door_native_program(const char *name, int argc, const char *const *argv, const char *engine_root,
                               char path[PATH_MAX]) {
    char digest[65], home[PATH_MAX];
    size_t len = 0;
    if (DOOR_NATIVE_TARGET[0] == '\0' || !engine_root) return 0;
    const char *setting = getenv("COORDINATOR_NATIVE");
    if (setting && door_env_value_is_falsy(setting)) return 0;
    if (snprintf(path, PATH_MAX, "%s/coordinator_core/native/" DOOR_NATIVE_TARGET "/routes.txt",
                 engine_root) >= PATH_MAX) return 0;
    char *routes = read_whole_file(path, &len, DOOR_NATIVE_ROUTES_MAX);
    int takes = routes && door_native_takes(name, argc, argv, routes, digest);
    free(routes);
    if (!takes || !settings_home_path(home, sizeof home)) return 0;
    if (snprintf(path, PATH_MAX, "%s/native/DISABLED", home) >= PATH_MAX || access(path, F_OK) == 0) return 0;
    return snprintf(path, PATH_MAX, "%s/native/%s/engine", home, digest) < PATH_MAX;
}

/* 1 when this hook call is done: the native program's answer is on stdout, or an event that may happen only once
 * got none and says so. 0 changes nothing: cold Python is asked next, with its whole budget. */
static void write_start_answer(const char *answer, size_t len, int is_python) {
    buf_t told;
    int have = buf_init(&told, len + 1024);
    int is_told = have && g_door_hook_mode &&
                  door_add_role_notice(&told, g_hook_op, g_hook_payload, g_hook_payload_len, answer, len, is_python);
    write_all_fd(STDOUT_FILENO, is_told ? told.data : answer, is_told ? told.len : len);
    if (have) free(told.data);
}

/* A server asked with DROP that gave no sign does nothing once we hung up: the native program then counts, too. */
static int server_let_it_go(void) {
    return g_no_verdict == DOOR_NO_VERDICT_LATE && g_hook_sign_ms == DOOR_HOOK_SIGN_DROP_MS &&
           g_hook_read_total_ms == g_hook_sign_ms;
}

static int python_can_answer(const char *engine_root) {
    char script[PATH_MAX];
    if (strchr(PYTHON_BIN, '/') && access(PYTHON_BIN, X_OK) != 0) return 0;
    for (int i = 0; i < 2; i++) {
        int n = snprintf(script, sizeof script, "%s/coordinator/bin/%s%s", engine_root, door_entrypoint_basename(), i ? "" : ".py");
        if (n > 0 && n < (int)sizeof script && access(script, R_OK) == 0) return 1;
    }
    return 0;
}

static int hook_native_leg(const char *engine_root, int delivered) {
    static const char *const name[] = {DOOR_NATIVE_HOOK_COMMAND};
    char path[PATH_MAX];
    int kind = door_native_answers_hook(g_hook_op, g_hook_payload, g_hook_payload_len, delivered);
    if (kind == DOOR_NATIVE_HOOK_NOT_ASKED ||
        !door_native_program(DOOR_NATIVE_HOOK_COMMAND, 1, name, engine_root, path)) return 0;
    if (access(path, X_OK) != 0) {
        if (access(path, F_OK) == 0 || !python_can_answer(engine_root)) g_native_lost = DOOR_NATIVE_LOST;
        return 0;
    }
    int in_pipe[2], out_pipe[2];
    if (pipe(in_pipe) != 0) return 0;
    if (pipe(out_pipe) != 0) {
        close(in_pipe[0]);
        close(in_pipe[1]);
        return 0;
    }
    if (delivered && !server_let_it_go()) setenv("COORDINATOR_GUARD_VERDICT_ONLY", "1", 1);
    int most = kind == DOOR_NATIVE_HOOK_ONCE || !python_can_answer(engine_root) ? DOOR_NATIVE_HOOK_ONCE_MS : DOOR_NATIVE_HOOK_MS;
    char *child[] = {path, (char *)DOOR_NATIVE_HOOK_COMMAND, (char *)"--stdin-hook", g_hook_op, NULL};
    long long started = monotonic_ms();
    pid_t pid = 0;
    int rc = -1;
    posix_spawn_file_actions_t actions;
    if (posix_spawn_file_actions_init(&actions) == 0) {
        posix_spawn_file_actions_adddup2(&actions, in_pipe[0], STDIN_FILENO);
        posix_spawn_file_actions_adddup2(&actions, out_pipe[1], STDOUT_FILENO);
        posix_spawn_file_actions_addclose(&actions, in_pipe[1]);
        posix_spawn_file_actions_addclose(&actions, out_pipe[0]);
        door_wd_disarm();
        rc = posix_spawnp(&pid, path, &actions, NULL, child, environ);
        posix_spawn_file_actions_destroy(&actions);
    }
    close(in_pipe[0]);
    close(out_pipe[1]);
    if (rc == 0) feed_child(in_pipe[1], g_hook_payload, g_hook_payload_len, started, most);
    else close(in_pipe[1]);
    buf_t answer;
    int whole = 0, kept = buf_init(&answer, 4096);
    while (rc == 0 && kept) {
        char chunk[4096];
        struct pollfd ready = {out_pipe[0], POLLIN, 0};
        int left = remaining_ms(started, most);
        int state = left > 0 ? poll(&ready, 1, left) : 0;
        if (state < 0 && errno == EINTR) continue;
        if (state <= 0) break;
        ssize_t got = read(out_pipe[0], chunk, sizeof chunk);
        if (got < 0 && errno == EINTR) continue;
        if (got == 0) whole = 1;
        if (got <= 0) break;
        kept = buf_append(&answer, chunk, (size_t)got);
    }
    close(out_pipe[0]);
    int status = 0, judged = 0, is_refused = 0;
    if (rc == 0) {
        if (!whole) kill(pid, SIGKILL);
        while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
        is_refused = whole && WIFEXITED(status) && WEXITSTATUS(status) == 2;
        judged = whole && kept && WIFEXITED(status) && WEXITSTATUS(status) == 0 &&
                 door_native_answer_is_whole(answer.data, answer.len) &&
                 !door_reply_is_unreadable(g_hook_op, g_hook_payload, g_hook_payload_len, answer.data, answer.len) &&
                 (kind == DOOR_NATIVE_HOOK_ONCE || door_native_hook_judged(answer.data, answer.len));
        if (whole && kept && !is_refused && door_reply_refuses(answer.data, answer.len)) judged = 1;
    }
    if (judged && answer.len) write_all_fd(STDOUT_FILENO, answer.data, answer.len);
    if (kept) free(answer.data);
    if (!judged) g_native_lost = is_refused ? DOOR_NATIVE_REFUSED : DOOR_NATIVE_LOST;
    if (g_native_lost == DOOR_NATIVE_REFUSED && kind == DOOR_NATIVE_HOOK_ONCE) return DOOR_NATIVE_REFUSED;
    if (!judged && rc == 0 && kind == DOOR_NATIVE_HOOK_ONCE) {
        door_log_fail_open("the native program did not finish this event; it is not done a second time");
        if (!g_door_advisory || door_hook_loss_is_told(g_hook_op, g_hook_payload, g_hook_payload_len)) emit_hook_post_delivery("coordinator-door: the native program did not finish this event");
        return 1;
    }
    if (!judged) {
        int denied = g_fail_open_denied;
        g_fail_open_denied = 1; /* nothing is allowed yet */
        door_log_fail_open("the native program did not judge this hook call; cold Python is asked");
        g_fail_open_denied = denied;
    }
    return judged;
}

/* `budget_ms` bounds the cold child's run. `post_detail` is NULL on the
 * pre-delivery path; non-NULL marks the post-delivery re-verdict of a delivered
 * call: the child then runs in the guard chain's verdict-only mode
 * (COORDINATOR_GUARD_VERDICT_ONLY=1, so a re-run appends no bookkeeping) and
 * every no-verdict exit reports the post-delivery cause instead. */
/* A cold helper can fail with no process, no answer, or an explicit notice.
 * Return -1 only to keep the helper's own notice for an ordinary command. */
static int emit_cold_guard_failure(const char *detail, const char *post_detail, int advisory, int late, int notice) {
    if (g_native_lost == DOOR_NATIVE_REFUSED) return 2;
    if (advisory) {
        door_log_fail_open("advisory hook: cold guard path gave no verdict");
        return 0;
    }
    int named = door_call()->engine_named;
    const char *cause = detail;
    if (!cause) {
        if (!named) cause = "no engine named and no cold entrypoint resolved";
        else if (g_looked_in[0]) cause = "no cold entrypoint in the named engine";
        else cause = "no cold entrypoint: the named engine is missing or unstamped";
    }
    char message[2048], both[240];
    if (g_native_lost) {
        snprintf(both, sizeof both, "the native program could not be started or gave no verdict%s%s", detail ? ", " : "",
                 detail ? detail : "");
        cause = both;
    }
    int action = door_cold_guard_action(g_hook_op, g_hook_payload, g_hook_payload_len, named, late,
                                        post_detail && g_no_verdict, cause, message, sizeof message);
    char program[PATH_MAX];
    if (action == DOOR_COLD_DENY && g_native_lost && g_looked_in[0] &&
        snprintf(program, sizeof program, "%s/coordinator_core/native/" DOOR_NATIVE_TARGET "/engine", g_looked_in) < PATH_MAX &&
        access(program, X_OK) == 0) door_name_repair(message, sizeof message, g_looked_in, "engine");
    if (action == DOOR_COLD_DENY || action == DOOR_COLD_LATE) {
        g_fail_open_denied = 1;
        door_log_fail_open(cause);
        return action == DOOR_COLD_LATE ? emit_hook_irreversible_unchecked(cause) : emit_hook_deny(message);
    }
    if (action == DOOR_COLD_WARN) return emit_hook_pass_loudly(message);
    if (named && door_hook_call_reverdicts_cold(g_hook_op, g_hook_payload, g_hook_payload_len) &&
        door_unverified_delete(g_hook_payload, g_hook_payload_len, message, sizeof message) == 1) {
        g_fail_open_denied = 1;
        door_log_fail_open("work-loss refused, no judge could answer: delete, target unknown");
        return emit_hook_deny(message);
    }
    if (notice) {
        if (late && post_detail) {
            int refused_rc = 0;
            if (emit_work_loss_refusal(&refused_rc)) return refused_rc;
        }
        return -1;
    }
    if (post_detail) return emit_hook_post_delivery(post_detail);
    return emit_hook_pass_loudly(late ? "coordinator-door: engine unreachable and the cold guard returned no verdict in time" : cause);
}

static int hook_fall_through(int argc, char **argv, const char *engine_root,
                             int budget_ms, const char *post_detail) {
    /* A submission the engine may already hold must not be made again. */
    int may_give_up = !(post_detail && (g_submission_kind || door_hook_op_is_submit(g_hook_op)));
    if (!post_detail && g_hook_payload) {
        char native_reason[640];
        if (door_native_guard_verdict(g_hook_payload, g_hook_payload_len, native_reason,
                                      sizeof native_reason)) {
            return emit_hook_deny(native_reason);
        }
    }
    if (emit_precheck_if_matched()) return 0;

    (void)argc;
    /* A submission is never advisory: silence would run the bare stub. */
    int advisory = g_door_advisory && !g_submission_kind;
    if (g_door_advisory && !post_detail) g_submit_deny_off = 1;
    if (budget_ms > door_hook_read_deadline_ms()) budget_ms = door_hook_read_deadline_ms();
    /* Cold Python needs 1.5 s for a session's start, and without it the session has no role text. */
    if (!post_detail && door_hook_brings_role(g_hook_op, g_hook_payload, g_hook_payload_len)) budget_ms = DOOR_NATIVE_HOOK_ONCE_MS;
    if (engine_root) snprintf(g_looked_in, sizeof g_looked_in, "%s", engine_root);
    int native = hook_native_leg(engine_root, post_detail != NULL);
    if (native) return native == DOOR_NATIVE_REFUSED ? 2 : 0;
    if (g_native_lost == DOOR_NATIVE_REFUSED && !python_can_answer(engine_root)) return 2;
    /* What Python's own list does not name, it does not judge a second time. */
    if (post_detail && !door_hook_call_reverdicts_cold(g_hook_op, g_hook_payload, g_hook_payload_len)) {
        return g_native_lost == DOOR_NATIVE_REFUSED ? 2 : emit_hook_post_delivery(post_detail);
    }

    char script_path[PATH_MAX];
    if (resolve_fallback_script(engine_root, script_path) != 0) {
        if (may_give_up) door_give_up(DOOR_LOST_GUARD);
        return emit_cold_guard_failure(NULL, post_detail, advisory, 0, 0);
    }
    if (post_detail) setenv("COORDINATOR_GUARD_VERDICT_ONLY", "1", 1);

    int in_pipe[2], out_pipe[2];
    if (pipe(in_pipe) != 0) {
        if (may_give_up) door_give_up(DOOR_LOST_PIPES);
        return emit_cold_guard_failure("cold guard could not be started, helper setup failed", post_detail, advisory, 0, 0);
    }
    if (pipe(out_pipe) != 0) {
        close(in_pipe[0]);
        close(in_pipe[1]);
        if (may_give_up) door_give_up(DOOR_LOST_PIPES);
        return emit_cold_guard_failure("cold guard could not be started, helper setup failed", post_detail, advisory, 0, 0);
    }

    int spawn_argc = 2 + (argc > 1 ? argc - 1 : 0);
    char **spawn_argv = (char **)calloc((size_t)spawn_argc + 1, sizeof(char *));
    posix_spawn_file_actions_t actions;
    int actions_ok = spawn_argv != NULL && posix_spawn_file_actions_init(&actions) == 0;
    int rc = -1;
    int hook_child_is_group = 0;
    pid_t pid = 0;
    if (actions_ok) {
        spawn_argv[0] = (char *)PYTHON_BIN;
        spawn_argv[1] = script_path;
        for (int i = 1; i < argc; i++) spawn_argv[1 + i] = argv[i];
        spawn_argv[spawn_argc] = NULL;
        posix_spawn_file_actions_adddup2(&actions, in_pipe[0], STDIN_FILENO);
        posix_spawn_file_actions_adddup2(&actions, out_pipe[1], STDOUT_FILENO);
        posix_spawn_file_actions_addclose(&actions, in_pipe[1]);
        posix_spawn_file_actions_addclose(&actions, out_pipe[0]);
        door_wd_disarm();
        posix_spawnattr_t gattr;
        int gattr_ok = posix_spawnattr_init(&gattr) == 0;
        if (gattr_ok && !(posix_spawnattr_setpgroup(&gattr, 0) == 0 &&
                          posix_spawnattr_setflags(&gattr, POSIX_SPAWN_SETPGROUP) == 0)) {
            posix_spawnattr_destroy(&gattr);
            gattr_ok = 0;
        }
        rc = posix_spawnp(&pid, PYTHON_BIN, &actions, gattr_ok ? &gattr : NULL, spawn_argv, environ);
        if (gattr_ok) posix_spawnattr_destroy(&gattr);
        hook_child_is_group = gattr_ok && rc == 0;
        posix_spawn_file_actions_destroy(&actions);
    }
    free(spawn_argv);
    close(in_pipe[0]);
    close(out_pipe[1]);
    if (rc != 0) {
        close(in_pipe[1]);
        close(out_pipe[0]);
        if (may_give_up) door_give_up(DOOR_LOST_GUARD);
        return emit_cold_guard_failure("cold guard failed, Python could not be started", post_detail, advisory, 0, 0);
    }

    long long cold_started = monotonic_ms();
    feed_child(in_pipe[1], g_hook_payload, g_hook_payload_len, cold_started, budget_ms);

    buf_t verdict;
    int verdict_ok = buf_init(&verdict, 4096);
    char chunk[4096];
    int cold_timed_out = 0;
    for (;;) {
        int budget = remaining_ms(cold_started, budget_ms);
        if (budget == 0) { cold_timed_out = 1; break; }
        struct pollfd pfd;
        pfd.fd = out_pipe[0];
        pfd.events = POLLIN;
        pfd.revents = 0;
        int pr = poll(&pfd, 1, budget);
        if (pr < 0 && errno == EINTR) continue;
        if (pr == 0) { cold_timed_out = 1; break; }
        if (pr < 0) break;
        ssize_t got = read(out_pipe[0], chunk, sizeof(chunk));
        if (got > 0) {
            if (verdict_ok) verdict_ok = buf_append(&verdict, chunk, (size_t)got);
            continue;
        }
        if (got < 0 && errno == EINTR) continue;
        break;
    }
    close(out_pipe[0]);

    int status = 0;
    if (cold_timed_out) {
        kill(hook_child_is_group ? -pid : pid, SIGKILL);
        if (verdict_ok) free(verdict.data);
        while (waitpid(pid, &status, 0) < 0) {
            if (errno != EINTR) break;
        }
        int irreversible = g_hook_payload &&
                           door_payload_is_irreversible(g_hook_payload, g_hook_payload_len);
        door_log_cold_leg_kill(irreversible);
        door_restart_engine_async(engine_root);
        if (advisory) { door_log_fail_open("cold guard returned no verdict in time"); return 0; }
        return emit_cold_guard_failure("cold guard gave no verdict within the hook deadline",
                                       post_detail, 0, 1, 0);
    }
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) break;
    }

    if (!verdict_ok && may_give_up) door_give_up("out of memory");
    int answered = verdict_ok && ((WIFEXITED(status) && WEXITSTATUS(status) == 0) || door_reply_refuses(verdict.data, verdict.len));
    size_t i = 0;
    while (answered && i < verdict.len && (verdict.data[i] == ' ' || verdict.data[i] == '\n' ||
                                           verdict.data[i] == '\r' || verdict.data[i] == '\t')) {
        i++;
    }
    if (!answered || i == verdict.len) {
        if (verdict_ok) free(verdict.data);
        char why[120] = "cold guard returned no verdict";
        if (WIFEXITED(status) && WEXITSTATUS(status))
            snprintf(why, sizeof why, "cold guard returned no verdict, helper exited with code %d", WEXITSTATUS(status));
        else if (WIFSIGNALED(status))
            snprintf(why, sizeof why, "cold guard returned no verdict, helper ended on signal %d", WTERMSIG(status));
        return emit_cold_guard_failure(why, post_detail, advisory, 0, 0);
    }
    int missed = door_cold_reply_unjudged(&verdict);
    if (!missed && !advisory && door_reply_is_unreadable(g_hook_op, g_hook_payload, g_hook_payload_len, verdict.data, verdict.len)) {
        free(verdict.data);
        return emit_cold_guard_failure("cold guard's answer cannot be read", post_detail, 0, 0, 0);
    }
    if (missed) {
        int late = missed == DOOR_NO_VERDICT_LATE;
        int rc = emit_cold_guard_failure(late ? "cold guard gave no verdict within the hook deadline"
                                               : "cold guard reported it did not run or crashed",
                                         post_detail, advisory, late, 1);
        if (rc >= 0) {
            free(verdict.data);
            return rc;
        }
    }
    write_start_answer(verdict.data, verdict.len, 1);
    free(verdict.data);
    return 0;
}

static int fall_through(int argc, char **argv, const char *engine_root) {
    if (g_door_hook_mode) {
        return hook_fall_through(argc, argv, engine_root, door_hook_read_deadline_ms(), NULL);
    }

    char script_path[PATH_MAX];
    if (resolve_fallback_script(engine_root, script_path) != 0) return 1;

    
    int spawn_argc = 2 + (argc > 1 ? argc - 1 : 0);
    char **spawn_argv = (char **)calloc((size_t)spawn_argc + 1, sizeof(char *));
    if (!spawn_argv) return 1;
    spawn_argv[0] = (char *)PYTHON_BIN;
    spawn_argv[1] = script_path;
    for (int i = 1; i < argc; i++) spawn_argv[1 + i] = argv[i];
    spawn_argv[spawn_argc] = NULL;

    /* RESET SIGPIPE FOR THE CHILD. `main()` sets SIG_IGN so a vanished
     * server cannot kill THIS process mid-write -- but an ignored
     * disposition is INHERITED ACROSS exec, and handing it to the Python
     * entrypoint would silently change that entrypoint's behaviour
     * (`door ... | head` would raise BrokenPipeError inside Python instead
     * of the interpreter dying quietly, exactly as it does today when the
     * cold path is invoked directly). The fallback must run the SAME
     * entrypoint under the SAME conditions as a cold caller -- that is the
     * whole premise of "behaviour can never regress, only speed changes" --
     * so the disposition is reset in the child, not left leaking out of an
     * implementation detail of the fast path.
     *
     * WHERE THIS RESET CAN FAIL, AND WHY THAT DOES NOT REFUSE THE SPAWN.
     * `posix_spawnattr_init`/`_setsigdefault`/`_setflags` document ENOMEM as
     * their only failure. On that path `attrp` stays NULL and the child
     * inherits SIG_IGN -- the invariant above genuinely does not hold, and
     * this says so rather than implying otherwise. Spawning anyway is still
     * the right trade, and NOT the same case as `spawn_argv`'s `calloc`
     * above: a failed `calloc` means there is no argv, so no spawn is
     * possible at all; a failed `attr` means the spawn is entirely possible
     * and only the SIGPIPE disposition is degraded. Refusing here would convert
     * a runnable op into a silent `exit 1` under memory pressure, which is
     * strictly worse than a subtly different SIGPIPE disposition -- and
     * violates this section's own rule that the fallback must never fail to
     * at least TRY. If memory really is that tight, `posix_spawnp` fails on
     * its own a few lines down and says so loudly with exit 127, which beats
     * an unexplained 1. */
    posix_spawnattr_t attr;
    posix_spawnattr_t *attrp = NULL;
    sigset_t default_signals;
    int attr_inited = (posix_spawnattr_init(&attr) == 0);
    int child_is_group = 0;
    if (attr_inited) {
        sigemptyset(&default_signals);
        sigaddset(&default_signals, SIGPIPE);
        short flags = POSIX_SPAWN_SETSIGDEF;
        if (posix_spawnattr_setsigdefault(&attr, &default_signals) == 0) {
            /* trap: a child in its own group is a background group to a tty and takes SIGTTIN. */
            if (!isatty(STDIN_FILENO) && posix_spawnattr_setpgroup(&attr, 0) == 0) {
                flags |= POSIX_SPAWN_SETPGROUP;
                child_is_group = 1;
            }
            if (posix_spawnattr_setflags(&attr, flags) == 0) {
                attrp = &attr;
            } else {
                child_is_group = 0;
            }
        }
    }

    /* Stdin is already drained in relay mode: the child reads it from a pipe.
     * It closes the write end, or it never sees EOF. */
    int relay_pipe[2] = {-1, -1};
    posix_spawn_file_actions_t relay_actions;
    int relay_actions_ok = 0;
    if (g_relay_mode) {
        if (pipe(relay_pipe) == 0 && posix_spawn_file_actions_init(&relay_actions) == 0) {
            relay_actions_ok =
                posix_spawn_file_actions_adddup2(&relay_actions, relay_pipe[0], STDIN_FILENO) == 0 &&
                posix_spawn_file_actions_addclose(&relay_actions, relay_pipe[0]) == 0 &&
                posix_spawn_file_actions_addclose(&relay_actions, relay_pipe[1]) == 0;
            if (!relay_actions_ok) posix_spawn_file_actions_destroy(&relay_actions);
        }
        if (!relay_actions_ok) {
            door_give_up(DOOR_LOST_PIPES);
            door_log_fail_open("could not create the cold child's stdin pipe");
            if (relay_pipe[0] >= 0) { close(relay_pipe[0]); close(relay_pipe[1]); }
            if (attr_inited) posix_spawnattr_destroy(&attr);
            free(spawn_argv);
            return 1;
        }
    }

    pid_t pid = 0;
    door_wd_disarm();
    int rc = posix_spawnp(&pid, PYTHON_BIN, relay_actions_ok ? &relay_actions : NULL, attrp,
                          spawn_argv, environ);
    if (attr_inited) posix_spawnattr_destroy(&attr);
    free(spawn_argv);
    if (relay_actions_ok) {
        posix_spawn_file_actions_destroy(&relay_actions);
        close(relay_pipe[0]);
        /* After the spawn: a payload larger than the pipe buffer needs a reader.
         * A child that exits early fails this write (SIGPIPE is ignored here),
         * which is not an error. */
        if (rc == 0 && g_relay_payload_len > 0) {
            (void)write_all_fd(relay_pipe[1], g_relay_payload, g_relay_payload_len);
        }
        close(relay_pipe[1]);
    }
    if (rc != 0) {
        door_give_up(DOOR_LOST_GUARD);
        char detail[2 * PATH_MAX + 256];
        snprintf(detail, sizeof detail, "could not launch the fallback (python=%s, script=%s): %s",
                 PYTHON_BIN, script_path, strerror(rc));
        door_log_fail_open(detail);
        fprintf(stderr,
                "door: %s did not run because the Python interpreter could not be started.\n"
                "The work did not run.\n"
                "Put python3 on PATH or reinstall the door with `python3 <engine repo>/scripts/setup.py`.\n",
                door_entrypoint_basename());
        door_print_log_pointer();
        return 127;
    }

    int status = 0;
    g_wd_child = pid;
    g_wd_child_is_group = (attrp != NULL && child_is_group) ? 1 : 0;
    g_wd_child_phase = 1;
    if (door_cold_route_is_short(door_entrypoint_basename(), argc, argc > 1 ? argv[1] : NULL)) {
        door_wd_arm(door_wd_seconds("COORDINATOR_DOOR_TEST_CHILD_S", DOOR_COLD_CHILD_DEADLINE_S));
    }
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) return 1;
    }
    door_wd_disarm();
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
    return 1;
}



#ifdef __APPLE__
/* A launcher-selected submit never falls through to another engine. Only the
 * command and its cwd cross this socket. The host has its own launch identity. */
static int issued_host_submit(const char *address, int argc, char **argv) {
    char dir[PATH_MAX], cwd[PATH_MAX];
    if (argc != 4 || strcmp(argv[2], DOOR_PARAMS_FILE_FLAG) != 0 ||
        strcmp(argv[3], ".coordinator-local/em-submit.json") != 0 ||
        address[0] != '/' || !path_parent(address, dir, sizeof(dir)) ||
        !dir_is_private(dir) || !getcwd(cwd, sizeof(cwd))) {
        fputs("host submit requires its issued socket and canonical params file\n", stderr);
        return 1;
    }
    int fd = connect_socket(address);
    uid_t uid;
    gid_t gid;
    if (fd < 0 || getpeereid(fd, &uid, &gid) != 0 || uid != getuid()) {
        if (fd >= 0) close(fd);
        fputs("issued host submit endpoint unavailable\n", stderr);
        return 1;
    }
    buf_t frame = {0}, response = {0};
    int rc = 1;
    if (buf_init(&frame, 256) && buf_init(&response, 4096) &&
        buf_append_cstr(&frame, "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"invoke.from_argv\","
                             "\"params\":{\"argv\":[\"engine_ask.submit\",\"" DOOR_PARAMS_FILE_FLAG "\","
                             "\".coordinator-local/em-submit.json\"],\"cwd\":\"") &&
        buf_append_json_escaped(&frame, cwd, strlen(cwd)) &&
        buf_append_cstr(&frame, "\"}}\n") && write_frame_bounded(fd, frame.data, frame.len) &&
        read_line_bounded(fd, &response, DOOR_READ_DEADLINE_MS) == READ_GOT_LINE) {
        result_fields_t fields;
        int have_error;
        long error_code;
        if (parse_response_envelope(response.data, response.len, &fields, &have_error, &error_code)) {
            write_all_fd(STDOUT_FILENO, fields.stdout_buf.data, fields.stdout_buf.len);
            write_all_fd(STDERR_FILENO, fields.stderr_buf.data, fields.stderr_buf.len);
            rc = (int)fields.exit_code;
        } else {
            fputs("invalid host submit reply; reconcile the original request\n", stderr);
        }
        free(fields.stdout_buf.data);
        free(fields.stderr_buf.data);
    } else {
        fputs("host submit outcome unconfirmed; reconcile the original request\n", stderr);
    }
    free(frame.data);
    free(response.data);
    close(fd);
    return rc;
}
#endif

/* The engine token of the stamp at `stamp_path`; 0 when it cannot be read.
 * invariant: mirrors skew.compute_client_token -- the token hashes `_engine_source_head`; the
 * `_engine_stamp` presence probe stays in is_valid_engine_root. */
static int door_engine_token(const char *stamp_path, char engine_token[17]) {
    size_t stamp_len = 0;
    door_enter_leg("stamp-read");
    char *stamp_bytes = read_whole_file(stamp_path, &stamp_len, 1u << 20);
    if (!stamp_bytes) return 0;
    buf_t token_input;
    if (!buf_init(&token_input, stamp_len + 16) ||
        !buf_append_cstr(&token_input, "engine-stamp:") ||
        !buf_append(&token_input, stamp_bytes, stamp_len)) {
        free(token_input.data);
        free(stamp_bytes);
        return 0;
    }
    free(stamp_bytes);
    sha1_hex16((const unsigned char *)token_input.data, token_input.len, engine_token);
    free(token_input.data);
    return 1;
}

/* A socket to the engine, or -1. `chosen_dir`/`chosen_sock` are "" when no usable service
 * directory was found. */
static int door_connect_engine(const char *clone_hash, const char *engine_token, char *chosen_dir,
                               char *chosen_sock) {
    char bases[2][PATH_MAX];
    int base_count = runtime_base_candidates(bases, 2);
    int fd = -1;
    chosen_dir[0] = '\0';
    chosen_sock[0] = '\0';
    for (int i = 0; i < base_count && fd < 0; i++) {
        char sock_dir[PATH_MAX];
        char sock_path[sizeof(((struct sockaddr_un *)0)->sun_path)];
        if (!socket_path_for(bases[i], clone_hash, engine_token,
                             sock_dir, sizeof(sock_dir),
                             sock_path, sizeof(sock_path))) {
            continue;
        }
        char warm_dir[PATH_MAX];
        if (!path_parent(sock_dir, warm_dir, sizeof(warm_dir))) continue;
        if (!dir_not_substitutable(warm_dir)) continue;
        if (!dir_is_private(sock_dir)) continue;
        snprintf(chosen_dir, PATH_MAX, "%s", sock_dir);
        snprintf(chosen_sock, sizeof(((struct sockaddr_un *)0)->sun_path), "%s", sock_path);
        fd = connect_socket(sock_path);
    }
    return fd;
}

/* ---- hooks.foreign_hook: another plugin's script. The engine's host runs it, or this door starts it
 * itself; every path that is not a delivered answer starts it, and no other door rule answers this
 * op. The twin of door.c's. */
#define DOOR_FOREIGN_HOOK_OP "hooks.foreign_hook"
#define DOOR_FOREIGN_REPLY_MS 5000
#define DOOR_FOREIGN_POLL_FIRST_MS 50
#define DOOR_FOREIGN_POLL_MAX_MS 500

typedef struct {
    int argc;
    char **words;
    char **env;    /* the caller's environment as this door received it, NULL-terminated */
    buf_t payload; /* stdin read so far */
    int at_eof;    /* 0: more stdin is still unread */
    const char *extra; /* bytes read after `payload` that it could not hold */
    size_t extra_len;
    int guard;         /* a `--repeatable` line: each script is sent as a guard */
} door_foreign_t;

#define DOOR_GUARD_REPEATABLE "--repeatable"
#define DOOR_GUARD_CONNECT_MS 60
#define DOOR_GUARD_REPLY_MS 500
#define DOOR_GUARD_POLL_MAX_MS 100
/* After a refusal the rest get until this long after the launcher started, or LAST_MS, if later. */
#define DOOR_GUARD_ALL_MS 2000
#define DOOR_GUARD_LAST_MS 100
#define DOOR_GUARD_OUTPUT_MAX (16u << 20)
/* How often a direct start is looked at while it runs. */
#define DOOR_GUARD_TICK_MS 10
/* invariant: only a row of 4 s or more is hosted, so this is within a third of its timeout. */
#define DOOR_GUARD_HEDGE_MS 1000

enum { DOOR_ASK_NOT_SENT, DOOR_ASK_CUT, DOOR_ASK_REPLIED };

static const char *door_foreign_script(const door_foreign_t *f) {
    if (f->argc > 2 && strcmp(f->words[0], "--") == 0) return f->words[2];
    return f->argc > 0 && strcmp(f->words[0], "--") != 0 ? f->words[0] : NULL;
}

/* 1 iff the command is `<script>` or `-- python[N[.N]] <script> [args]`. Only that form is hosted. */
static int door_foreign_plain(const door_foreign_t *f) {
    if (f->argc < 1) return 0;
    if (strcmp(f->words[0], "--") != 0) return f->words[0][0] != '-';
    if (f->argc < 3 || f->words[2][0] == '-') return 0;
    const char *slash = strrchr(f->words[1], '/');
    const char *base = slash ? slash + 1 : f->words[1];
    if (strncmp(base, "python", 6) != 0) return 0;
    return base[6 + strspn(base + 6, "0123456789.")] == '\0';
}

/* `python3`, else `python`, from PATH. */
static int door_foreign_interpreter(char *out, size_t cap) {
    static const char *const names[] = { "python3", "python" };
    const char *path = getenv("PATH");
    for (int n = 0; path && n < 2; n++) {
        for (const char *dir = path; *dir;) {
            const char *end = strchr(dir, ':');
            size_t len = end ? (size_t)(end - dir) : strlen(dir);
            int w = len ? snprintf(out, cap, "%.*s/%s", (int)len, dir, names[n]) : -1;
            if (w > 0 && (size_t)w < cap && access(out, X_OK) == 0) return 1;
            dir += len + (end ? 1 : 0);
        }
    }
    return 0;
}

static int door_foreign_feed(int fd, const door_foreign_t *f) {
    if (!write_all_fd(fd, f->payload.data, f->payload.len) || !write_all_fd(fd, f->extra, f->extra_len)) {
        return 0;
    }
    char chunk[8192];
    for (int at_eof = f->at_eof; !at_eof;) {
        long n = door_stdin_read_chunk(NULL, chunk, sizeof chunk);
        if (n <= 0) break;
        if (!write_all_fd(fd, chunk, (size_t)n)) return 0;
    }
    return 1;
}

/* Puts every byte of the caller's stdin back on fd 0: a pipe fed by a detached writer, else an
 * unlinked file, else whatever is still unread. */
static void door_foreign_refeed(const door_foreign_t *f) {
    if (door_rewind_stdin()) return;
    int ends[2];
    if (pipe(ends) == 0) {
        pid_t child = fork();
        if (child == 0) {
            if (fork() == 0) {
                signal(SIGPIPE, SIG_DFL);
                close(ends[0]);
                close(STDOUT_FILENO);
                close(STDERR_FILENO);
                (void)door_foreign_feed(ends[1], f);
            }
            _exit(0);
        }
        close(ends[1]);
        if (child > 0) {
            (void)waitpid(child, NULL, 0);
            (void)dup2(ends[0], STDIN_FILENO);
            close(ends[0]);
            return;
        }
        close(ends[0]);
    }
    FILE *file = tmpfile();
    if (file && door_foreign_feed(fileno(file), f) && lseek(fileno(file), 0, SEEK_SET) == 0) {
        (void)dup2(fileno(file), STDIN_FILENO);
    } else {
        fputs("coordinator-door: hook stdin could not be replayed whole\n", stderr);
    }
}

/* Replaces this door with the registration's command as written: same environment, working
 * directory, streams and SIGPIPE disposition a shell start has. Returns only on failure. A missing
 * script ends as the interpreter ends it. No time limit: the harness stops the hook. */
static int door_foreign_start(door_foreign_t *f) {
    door_wd_disarm();
    int first = f->argc > 0 && strcmp(f->words[0], "--") == 0;
    if (f->argc <= first) {
        fputs("coordinator-door: hooks.foreign_hook needs a script\n", stderr);
        return 1;
    }
    char **argv = (char **)malloc(((size_t)f->argc + 2) * sizeof(char *));
    char interpreter[PATH_MAX];
    int failed = 127;
    if (argv) {
        int n = 0;
        if (first) {
            for (int i = 1; i < f->argc; i++) argv[n++] = f->words[i];
        } else {
            argv[n++] = door_foreign_interpreter(interpreter, sizeof interpreter)
                            ? interpreter : (char *)PYTHON_BIN;
            argv[n++] = f->words[0];
        }
        argv[n] = NULL;
        door_foreign_refeed(f);
        environ = f->env;
        signal(SIGPIPE, SIG_DFL);
        execvp(argv[0], argv);
        failed = errno == ENOENT ? 127 : 126;
    }
    free(argv);
    door_give_up(DOOR_LOST_GUARD);
    fprintf(stderr, "coordinator-door: hook %s could not be started\n", f->words[first]);
    return f->guard ? 1 : failed;
}

/* The request: the ticket, the command words and the caller's whole environment, for this op only. */
static int door_foreign_request(const door_foreign_t *f, const char *ticket, const char *engine_token,
                                buf_t *req) {
    int ok = buf_init(req, 8192) &&
        buf_append_cstr(req, "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"hooks.foreign_hook\",\"params\":{\"ticket\":\"") &&
        buf_append_cstr(req, ticket) && buf_append_cstr(req, "\",\"words\":[");
    for (int i = 0; i < f->argc && ok; i++) {
        ok = buf_append_cstr(req, i ? ",\"" : "\"") &&
             buf_append_json_escaped(req, f->words[i], strlen(f->words[i])) && buf_append_cstr(req, "\"");
    }

    buf_t pairs;
    ok = ok && buf_init(&pairs, 4096);
    for (char **entry = f->env; ok && *entry; entry++) {
        const char *eq = strchr(*entry, '=');
        if (eq == NULL || eq == *entry) continue;
        ok = env_pair_append(&pairs, *entry, (size_t)(eq - *entry), eq + 1);
    }
    ok = ok && buf_append_cstr(req, "],\"env\":{") && buf_append(req, pairs.data, pairs.len) &&
         buf_append_cstr(req, "},\"cwd\":\"");

    char cwd[PATH_MAX];
    ok = ok && getcwd(cwd, sizeof cwd) != NULL && buf_append_json_escaped(req, cwd, strlen(cwd)) &&
         buf_append_cstr(req, "\",\"stdin\":\"") &&
         buf_append_json_escaped(req, f->payload.data, f->payload.len) &&
         buf_append_cstr(req, f->guard ? "\",\"guard\":true" : "\"") &&
         buf_append_cstr(req, "},\"_engine_token\":\"") && buf_append_cstr(req, engine_token) &&
         buf_append_cstr(req, "\"");

    const char *home = getenv("COORDINATOR_SETTINGS_HOME");
    if (ok && home && home[0]) {
        buf_t claim;
        ok = buf_init(&claim, 256) &&
             env_pair_append(&claim, "COORDINATOR_SETTINGS_HOME",
                             strlen("COORDINATOR_SETTINGS_HOME"), home) &&
             buf_append_cstr(req, ",\"_env\":{") && buf_append(req, claim.data, claim.len) &&
             buf_append_cstr(req, "}");
    }
    char tail[64];
    snprintf(tail, sizeof tail, ",\"_caller\":{\"pid\":\"%ld\"}}\n", (long)getpid());
    return ok && buf_append_cstr(req, tail);
}

/* One request on its own connection. */
static int door_foreign_ask(const char *clone_hash, const char *engine_token, const buf_t *req,
                            buf_t *resp, char *chosen_dir) {
    char chosen_sock[sizeof(((struct sockaddr_un *)0)->sun_path)];
    door_wd_arm(door_wd_seconds("COORDINATOR_DOOR_TEST_CALL_S", DOOR_CALL_DEADLINE_S));
    door_enter_leg("connect");
    g_connect_no_server = 0;
    int fd = door_connect_engine(clone_hash, engine_token, chosen_dir, chosen_sock);
    if (fd < 0) return DOOR_ASK_NOT_SENT;
    door_enter_leg("deliver");
    if (!write_frame_bounded(fd, req->data, req->len)) {
        close(fd);
        return DOOR_ASK_NOT_SENT;
    }
    door_enter_leg("read");
    resp->len = 0;
    int got = read_line_bounded(fd, resp, DOOR_FOREIGN_REPLY_MS);
    close(fd);
    return got == READ_GOT_LINE ? DOOR_ASK_REPLIED : DOOR_ASK_CUT;
}

static int door_foreign_lost(const door_foreign_t *f) {
    const char *script = door_foreign_script(f);
    fprintf(stderr, "coordinator-door: hook %s gave no verdict: its host was lost\n",
            script ? script : "(none)");
    return 1;
}

/* How many scripts a `--repeatable` line names: `<script> --repeatable`, or several paths ending
 * in `.py` before the word. 0: not a guard line. */
static int door_guard_count(const door_foreign_t *f) {
    int n = f->argc - 1;
    if (n < 1 || strcmp(f->words[n], DOOR_GUARD_REPEATABLE) != 0) return 0;
    for (int i = 0; i < n; i++) {
        const char *word = f->words[i];
        size_t len = strlen(word);
        if (word[0] == '-') return 0;
        if (n > 1 && (len < 3 || strcasecmp(word + len - 3, ".py") != 0)) return 0;
    }
    return n;
}

enum { DOOR_GUARD_UNSENT, DOOR_GUARD_HOSTED, DOOR_GUARD_CHILD, DOOR_GUARD_IN };
enum { DOOR_GUARD_DONE, DOOR_GUARD_RUNNING, DOOR_GUARD_DIRECT, DOOR_GUARD_NO_HOST };

typedef struct {
    int where;
    const char *script;
    buf_t req;
    pid_t child;  /* a direct start */
    int out, err; /* the files that take its output, -1 when none */
    door_hook_part_t part;
    int live;           /* a direct start not yet reaped */
    int hosted;         /* a host may still answer, also beside a direct start */
    long long asked_at; /* 0 once no direct start is owed beside the host */
} door_guard_t;

typedef struct {
    const char *root, *clone_hash, *engine_token;
} door_guard_host_t;

/* One guard request on its own connection; 0 when no whole reply line came in the limits. */
static int door_guard_ask(const door_guard_host_t *host, const buf_t *req, buf_t *resp) {
    char chosen_dir[PATH_MAX];
    char chosen_sock[sizeof(((struct sockaddr_un *)0)->sun_path)];
    door_enter_leg("connect");
    long long started = monotonic_ms();
    int fd;
    for (;;) {
        g_connect_no_server = 0;
        g_connect_wedged = 0;
        fd = door_connect_engine(host->clone_hash, host->engine_token, chosen_dir, chosen_sock);
        /* Neither flag with a chosen directory: a full backlog, worth another try. */
        if (fd >= 0 || g_connect_no_server || g_connect_wedged || !chosen_dir[0] ||
            remaining_ms(started, DOOR_GUARD_CONNECT_MS) == 0) {
            break;
        }
        struct timespec nap = { 0, 5000000L };
        nanosleep(&nap, NULL);
    }
    if (fd < 0) {
        if (g_connect_no_server && chosen_dir[0]) door_maybe_spawn_server(host->root, chosen_dir);
        return 0;
    }
    int flags = 0;
#if defined(MSG_NOSIGNAL)
    flags = MSG_NOSIGNAL;
#endif
    door_enter_leg("deliver");
    started = monotonic_ms();
    size_t off = 0;
    while (off < req->len) {
        int budget = remaining_ms(started, DOOR_GUARD_REPLY_MS);
        if (budget == 0) break;
        struct pollfd pfd = { .fd = fd, .events = POLLOUT };
        int ready = poll(&pfd, 1, budget);
        if (ready < 0 && errno == EINTR) continue;
        if (ready <= 0) break;
        ssize_t n = send(fd, req->data + off, req->len - off, flags);
        if (n < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)) continue;
        if (n <= 0) break;
        off += (size_t)n;
    }
    door_enter_leg("read");
    resp->len = 0;
    int left = remaining_ms(started, DOOR_GUARD_REPLY_MS);
    int replied = off == req->len && left > 0 && read_line_bounded(fd, resp, left) == READ_GOT_LINE;
    close(fd);
    return replied;
}

/* The script's part is one stderr line about it. */
static void door_guard_note(door_guard_t *g, const char *what) {
    char line[PATH_MAX + 128];
    int len = snprintf(line, sizeof line, "coordinator-door: hook %s %s\n", g->script, what);
    if (len < 0) len = 0;
    if ((size_t)len >= sizeof line) len = (int)sizeof line - 1;
    g->part.code = 1;
    g->part.out.len = 0;
    g->part.err.len = 0;
    if (g->part.err.data || buf_init(&g->part.err, 256)) buf_append(&g->part.err, line, (size_t)len);
    g->where = DOOR_GUARD_IN;
}

/* Sends or polls one script. */
static int door_guard_reply(const door_guard_host_t *host, door_guard_t *g, buf_t *resp) {
    if (!door_guard_ask(host, &g->req, resp)) return DOOR_GUARD_NO_HOST;
    char *nl = (char *)memchr(resp->data, '\n', resp->len);
    result_fields_t rf;
    int have_error = 0;
    long code = 0;
    int verdict = DOOR_GUARD_NO_HOST;
    if (parse_response_envelope(resp->data, nl ? (size_t)(nl - resp->data) : resp->len, &rf, &have_error,
                                &code)) {
        if (strcmp(rf.state, "done") == 0) {
            g->part.code = rf.exit_code;
            g->part.out = rf.stdout_buf;
            g->part.err = rf.stderr_buf;
            g->where = DOOR_GUARD_IN;
            return DOOR_GUARD_DONE;
        }
        if (strcmp(rf.state, "running") == 0) {
            verdict = DOOR_GUARD_RUNNING;
        } else if (strcmp(rf.state, "overdue") == 0) {
            door_guard_note(g, "ran past its time limit");
            verdict = DOOR_GUARD_DONE;
        } else if (strcmp(rf.state, "lost") == 0 || (strcmp(rf.state, "not_started") == 0 && !rf.queued)) {
            verdict = DOOR_GUARD_DIRECT;
        }
    }
    free(rf.stdout_buf.data);
    free(rf.stderr_buf.data);
    return verdict;
}

/* A nameless file holding `len` bytes of `data` then `more`, at its start; -1 when none can be made. */
static int door_guard_file(const char *data, size_t len, const char *more, size_t more_len) {
    FILE *file = tmpfile();
    if (!file) return -1;
    int fd = fcntl(fileno(file), F_DUPFD_CLOEXEC, 3);
    fclose(file);
    if (door_io()) (void)door_fd_keep(door_io(), fd);
    if (fd >= 0 && (!write_all_fd(fd, data, len) || !write_all_fd(fd, more, more_len) ||
                    lseek(fd, 0, SEEK_SET) != 0)) {
        close(fd);
        return -1;
    }
    return fd;
}

/* Starts a script beside the others: stdin, stdout and stderr are files, so no child waits on
 * another's full pipe. 0 when it cannot be started. */
static int door_guard_start(const door_foreign_t *f, door_guard_t *g) {
    char interpreter[PATH_MAX];
    char *program = door_foreign_interpreter(interpreter, sizeof interpreter) ? interpreter : (char *)PYTHON_BIN;
    char *argv[] = { program, (char *)(uintptr_t)g->script, NULL };
    int in = door_guard_file(f->payload.data, f->payload.len, f->extra, f->extra_len);
    g->out = door_guard_file(NULL, 0, NULL, 0);
    g->err = door_guard_file(NULL, 0, NULL, 0);

    posix_spawnattr_t attr;
    posix_spawn_file_actions_t actions;
    int started = 0;
    if (in >= 0 && g->out >= 0 && g->err >= 0 && posix_spawnattr_init(&attr) == 0) {
        sigset_t defaults;
        sigemptyset(&defaults);
        sigaddset(&defaults, SIGPIPE);
        posix_spawnattr_setsigdefault(&attr, &defaults);
        /* A group of its own only in serve: a one-shot child ends with the door's group. */
        posix_spawnattr_setflags(&attr, door_io() ? POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETPGROUP
                                                  : POSIX_SPAWN_SETSIGDEF);
        if (posix_spawn_file_actions_init(&actions) == 0) {
            if (posix_spawn_file_actions_adddup2(&actions, in, STDIN_FILENO) == 0 &&
                posix_spawn_file_actions_adddup2(&actions, g->out, STDOUT_FILENO) == 0 &&
                posix_spawn_file_actions_adddup2(&actions, g->err, STDERR_FILENO) == 0) {
                if (door_io()) door_io()->beside_next = 1;
                started = posix_spawnp(&g->child, program, &actions, &attr, argv, f->env) == 0;
            }
            posix_spawn_file_actions_destroy(&actions);
        }
        posix_spawnattr_destroy(&attr);
    }
    if (in >= 0) close(in);
    if (started) {
        g->where = DOOR_GUARD_CHILD;
        g->live = 1;
    }
    return started;
}

/* Ends a direct start that is still running and reaps it. */
static void door_guard_end(door_guard_t *g) {
    int status = 0;
    kill(door_io() ? -g->child : g->child, SIGKILL);
    while (waitpid(g->child, &status, 0) < 0 && errno == EINTR) {}
    g->live = 0;
}

static void door_guard_read(int fd, buf_t *to, size_t max) {
    char chunk[4096];
    if (!buf_init(to, 256) || lseek(fd, 0, SEEK_SET) != 0) return;
    while (to->len <= max) {
        ssize_t n = read(fd, chunk, sizeof chunk);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0 || !buf_append(to, chunk, (size_t)n)) break;
    }
}

/* Takes the answer of a direct start that has exited. */
static void door_guard_collect(door_guard_t *g, size_t max) {
    int status = 0;
    if (g->where != DOOR_GUARD_CHILD || waitpid(g->child, &status, WNOHANG) != g->child) return;
    g->live = 0;
    g->part.code = WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
    door_guard_read(g->out, &g->part.out, max);
    door_guard_read(g->err, &g->part.err, max);
    g->where = DOOR_GUARD_IN;
    /* A cut answer may have held a deny: the script failed. Exit 2 refuses whatever was cut. */
    if (g->part.code != 2 && (g->part.out.len > max || g->part.err.len > max)) {
        door_guard_note(g, "wrote more than 16 MiB; its output was cut and it gave no verdict");
    }
}

/* 1 iff the part refuses by door_hook_merge's own rule: merged ahead of an exit-2 part it wins. */
static int door_guard_refuses(const char *event, const door_hook_part_t *part) {
    if (part->code == 2) return 1;
    if (part->code != 0) return 0;
    door_hook_part_t pair[2], out;
    memset(pair, 0, sizeof pair);
    pair[0] = *part;
    pair[1].code = 2;
    int refuses = door_hook_merge(event, pair, 2, &out) && out.code == 0;
    free(out.out.data);
    free(out.err.data);
    return refuses;
}

/* Collects what has arrived and notes the first refusal. 1 while a script is still out. */
static int door_guard_settle(door_guard_t *all, int n, const char *event, long long *refused_at) {
    int out = 0;
    for (int i = 0; i < n; i++) {
        /* One script is passed on whole, as a direct start of it would be. */
        door_guard_collect(&all[i], n > 1 ? DOOR_GUARD_OUTPUT_MAX : SIZE_MAX);
        if (all[i].where != DOOR_GUARD_IN) out = 1;
        else if (!*refused_at && door_guard_refuses(event, &all[i].part)) *refused_at = monotonic_ms();
    }
    return out;
}

static int door_guard_late(long long refused_at) {
    if (!refused_at) return 0;
    long long until = g_call_started_ms + DOOR_GUARD_ALL_MS;
    if (refused_at + DOOR_GUARD_LAST_MS > until) until = refused_at + DOOR_GUARD_LAST_MS;
    return monotonic_ms() >= until;
}

/* A guard that cannot be started beside the others. In serve the request ends with no answer, so
 * what already runs is ended first. */
static void door_guard_lost(door_guard_t *all, int n, door_guard_t *g) {
    if (door_io()) {
        for (int i = 0; i < n; i++) {
            if (all[i].live) door_guard_end(&all[i]);
        }
    }
    door_give_up(DOOR_LOST_GUARD);
    door_guard_note(g, "could not be started");
}

/* Starts directly, beside its host, each script with no final answer HEDGE_MS after it was asked. */
static void door_guard_hedge(const door_foreign_t *f, door_guard_t *all, int n) {
    for (int i = 0; i < n; i++) {
        door_guard_t *g = &all[i];
        if (g->where != DOOR_GUARD_HOSTED || !g->asked_at ||
            monotonic_ms() - g->asked_at < DOOR_GUARD_HEDGE_MS) continue;
        g->asked_at = 0;
        (void)door_guard_start(f, g); /* on failure the host may still answer */
    }
}

/* A `--repeatable` line. A script runs in a host or is started here, and may do both. */
static int door_guard_run(door_foreign_t *f, int n) {
    char **scripts = f->words;
    f->guard = 1;
    f->argc = 1;
    door_wd_disarm();
    signal(SIGCHLD, SIG_DFL); /* an inherited SIG_IGN would leave no exit code to collect */
    while (n > 1 && !f->at_eof) {
        char chunk[8192];
        long got = door_stdin_read_chunk(NULL, chunk, sizeof chunk);
        if (got <= 0) f->at_eof = 1;
        else if (!buf_append(&f->payload, chunk, (size_t)got)) break;
    }

    buf_t resp;
    door_guard_t *all = (door_guard_t *)calloc((size_t)n, sizeof *all);
    if (!all || (n > 1 && !f->at_eof) || !buf_init(&resp, 4096)) {
        door_give_up(DOOR_LOST_GUARD);
        fputs("coordinator-door: hooks.foreign_hook guards could not be started\n", stderr);
        return 1;
    }

    char *root = NULL;
    size_t root_len = 0;
    char stamp_path[PATH_MAX];
    char engine_token[17], clone_hash[17];
    int ask = f->at_eof && f->payload.len <= DOOR_STDIN_MAX_BYTES && !door_env_warm_is_falsy();
    if (ask) {
        resolve_own_basename();
        door_enter_leg("root-resolve");
        ask = resolve_engine_root(&root, &root_len);
        if (ask) {
            int w = snprintf(stamp_path, sizeof stamp_path, "%s/coordinator_core/_engine_source_head", root);
            ask = w >= 0 && (size_t)w < sizeof stamp_path && door_engine_token(stamp_path, engine_token);
        }
        if (ask) sha1_hex16((const unsigned char *)root, root_len, clone_hash);
    }
    door_guard_host_t host = { root, clone_hash, engine_token };

    buf_t event;
    memset(&event, 0, sizeof event);
    if (!buf_init(&event, 64) ||
        !door_json_top_string(f->payload.data, f->payload.len, "hook_event_name", &event)) {
        event.len = 0;
    }
    const char *event_name = event.len ? event.data : "";

    long long refused_at = 0;
    for (int i = 0; i < n; i++) {
        all[i].script = scripts[i];
        all[i].out = all[i].err = -1;
    }
    for (int i = 0; i < n; i++) {
        door_guard_t *g = &all[i];
        door_guard_settle(all, n, event_name, &refused_at);
        if (door_guard_late(refused_at)) break;
        door_guard_hedge(f, all, n);
        int verdict = DOOR_GUARD_DIRECT;
        if (ask) {
            struct timespec now;
            clock_gettime(CLOCK_REALTIME, &now);
            char ticket[33];
            snprintf(ticket, sizeof ticket, "%08lx%08lx%016llx", (unsigned long)getpid(),
                     (unsigned long)now.tv_sec,
                     ((unsigned long long)now.tv_nsec + (unsigned long long)i) ^
                         ((unsigned long long)(door_io() ? (long long)door_io()->seq : monotonic_ms()) << 32));
            f->words = &scripts[i];
            if (door_foreign_request(f, ticket, engine_token, &g->req)) {
                g->asked_at = monotonic_ms();
                verdict = door_guard_reply(&host, g, &resp);
            }
        }
        if (verdict == DOOR_GUARD_RUNNING) {
            g->where = DOOR_GUARD_HOSTED;
            g->hosted = 1;
        }
        if (verdict == DOOR_GUARD_NO_HOST) ask = 0;
        if (verdict == DOOR_GUARD_DIRECT || verdict == DOOR_GUARD_NO_HOST) {
            f->words = &scripts[i];
            if (n == 1) return door_foreign_start(f);
            if (!door_guard_start(f, g)) door_guard_lost(all, n, g);
        }
    }

    int pause = DOOR_FOREIGN_POLL_FIRST_MS;
    while (door_guard_settle(all, n, event_name, &refused_at) && !door_guard_late(refused_at)) {
        long long until = monotonic_ms() + pause;
        do {
            struct timespec nap = { 0, DOOR_GUARD_TICK_MS * 1000000L };
            nanosleep(&nap, NULL);
        } while (monotonic_ms() < until && door_guard_settle(all, n, event_name, &refused_at) &&
                 !door_guard_late(refused_at));
        pause = pause * 2 > DOOR_GUARD_POLL_MAX_MS ? DOOR_GUARD_POLL_MAX_MS : pause * 2;
        door_guard_hedge(f, all, n);
        for (int i = 0; i < n && !door_guard_late(refused_at); i++) {
            if (all[i].where == DOOR_GUARD_IN || !all[i].hosted) continue;
            int verdict = door_guard_reply(&host, &all[i], &resp);
            if (verdict == DOOR_GUARD_DIRECT || verdict == DOOR_GUARD_NO_HOST) {
                all[i].hosted = 0;
                if (all[i].where != DOOR_GUARD_HOSTED) continue; /* already started beside it */
                f->words = &scripts[i];
                if (n == 1) return door_foreign_start(f);
                if (!door_guard_start(f, &all[i])) door_guard_lost(all, n, &all[i]);
            }
        }
    }

    door_hook_part_t *parts = (door_hook_part_t *)calloc((size_t)n, sizeof *parts);
    for (int i = 0; i < n; i++) {
        door_guard_t *g = &all[i];
        if (g->live) door_guard_end(g); /* also the direct start a host answered first */
        if (g->where != DOOR_GUARD_IN) {
            door_guard_note(g, "was cut short after a refusal");
        }
        if (parts) parts[i] = g->part;
    }
    door_hook_part_t merged;
    memset(&merged, 0, sizeof merged);
    int rc = 1;
    if (parts && door_hook_merge(event_name, parts, (size_t)n, &merged)) {
        (void)write_all_fd(STDOUT_FILENO, merged.out.data, merged.out.len);
        (void)write_all_fd(STDERR_FILENO, merged.err.data, merged.err.len);
        rc = (int)merged.code;
    } else {
        door_give_up("out of memory");
        fputs("coordinator-door: hooks.foreign_hook answers could not be merged\n", stderr);
        rc = refused_at ? 2 : 1;
    }
    free(merged.out.data);
    free(merged.err.data);
    for (int i = 0; i < n; i++) {
        if (all[i].out >= 0) close(all[i].out);
        if (all[i].err >= 0) close(all[i].err);
        free(all[i].part.out.data);
        free(all[i].part.err.data);
        free(all[i].req.data);
    }
    free(parts);
    free(all);
    free(event.data);
    free(resp.data);
    return rc;
}

static int door_foreign_hook_main(int argc, char **words) {
    door_foreign_t f;
    memset(&f, 0, sizeof f);
    f.argc = argc;
    f.words = words;
    size_t count = 0;
    while (environ[count]) count++;
    f.env = (char **)malloc((count + 1) * sizeof(char *));
    if (!f.env || !buf_init(&f.payload, 4096)) {
        door_give_up("out of memory");
        fputs("coordinator-door: hooks.foreign_hook: out of memory\n", stderr);
        return 1;
    }
    memcpy(f.env, environ, (count + 1) * sizeof(char *));
    door_enter_leg("stdin");
    char chunk[8192];
    while (f.payload.len <= DOOR_STDIN_MAX_BYTES) {
        long n = door_stdin_read_chunk(NULL, chunk, sizeof chunk);
        if (n < 0) break;
        if (n == 0) { f.at_eof = 1; break; }
        if (!buf_append(&f.payload, chunk, (size_t)n)) {
            f.extra = chunk;
            f.extra_len = (size_t)n;
            /* A direct start runs one script; the rest of a guard line must not pass unseen. */
            if (!g_door_advisory && door_guard_count(&f) > 1) {
                door_give_up(DOOR_LOST_GUARD);
                fputs("coordinator-door: hooks.foreign_hook guards could not be started\n", stderr);
                return 1;
            }
            return door_foreign_start(&f);
        }
    }
    /* invariant: a host can be lost after the script started. So a hook that may block reaches one
     * only when its line says it may run twice (--repeatable), and is started here on any doubt. */
    int guards = g_door_advisory ? 0 : door_guard_count(&f);
    if (guards) return door_guard_run(&f, guards);
    if (!g_door_advisory || !door_foreign_plain(&f) || !f.at_eof || f.payload.len > DOOR_STDIN_MAX_BYTES || argc < 1 ||
        door_env_warm_is_falsy()) {
        return door_foreign_start(&f);
    }

    resolve_own_basename();
    door_enter_leg("root-resolve");
    char *root = NULL;
    size_t root_len = 0;
    if (!resolve_engine_root(&root, &root_len)) return door_foreign_start(&f);

    char stamp_path[PATH_MAX];
    char engine_token[17], clone_hash[17];
    int n = snprintf(stamp_path, sizeof stamp_path, "%s/coordinator_core/_engine_source_head", root);
    if (n < 0 || (size_t)n >= sizeof stamp_path || !door_engine_token(stamp_path, engine_token)) {
        return door_foreign_start(&f);
    }
    sha1_hex16((const unsigned char *)root, root_len, clone_hash);

    char ticket[33];
    struct timespec now;
    clock_gettime(CLOCK_REALTIME, &now);
    snprintf(ticket, sizeof ticket, "%08lx%08lx%016llx", (unsigned long)getpid(),
             (unsigned long)now.tv_sec,
             (unsigned long long)now.tv_nsec ^
                 ((unsigned long long)(door_io() ? (long long)door_io()->seq : monotonic_ms()) << 32));
    buf_t req, resp;
    if (!door_foreign_request(&f, ticket, engine_token, &req) || !buf_init(&resp, 4096)) {
        return door_foreign_start(&f);
    }

    int may_have_started = 0, cut = 0;
    int pause = DOOR_FOREIGN_POLL_FIRST_MS;
    for (;;) {
        char chosen_dir[PATH_MAX];
        int sent = door_foreign_ask(clone_hash, engine_token, &req, &resp, chosen_dir);
        if (sent == DOOR_ASK_NOT_SENT) {
            if (!may_have_started) {
                if (g_connect_no_server && chosen_dir[0]) {
                    door_maybe_spawn_server(root, chosen_dir);
                }
                return door_foreign_start(&f);
            }
            if (!g_connect_wedged) return door_foreign_lost(&f);
        } else if (sent == DOOR_ASK_CUT) {
            if (cut++) return door_foreign_lost(&f);
            may_have_started = 1;
            continue;
        } else {
            char *nl = (char *)memchr(resp.data, '\n', resp.len);
            result_fields_t rf;
            int have_error = 0;
            long code = 0;
            if (parse_response_envelope(resp.data, nl ? (size_t)(nl - resp.data) : resp.len, &rf,
                                        &have_error, &code)) {
                if (strcmp(rf.state, "done") == 0) {
                    door_wd_disarm();
                    (void)write_all_fd(STDOUT_FILENO, rf.stdout_buf.data, rf.stdout_buf.len);
                    (void)write_all_fd(STDERR_FILENO, rf.stderr_buf.data, rf.stderr_buf.len);
                    return (int)rf.exit_code;
                }
                int not_started = strcmp(rf.state, "not_started") == 0;
                int running = strcmp(rf.state, "running") == 0;
                int held = strcmp(rf.state, "held") == 0; /* busy engine: this ask ran nothing */
                free(rf.stdout_buf.data);
                free(rf.stderr_buf.data);
                if (not_started || (held && !may_have_started)) return door_foreign_start(&f);
                if (!running && !held) return door_foreign_lost(&f);
                may_have_started = 1;
                cut = 0;
            } else {
                free(rf.stdout_buf.data);
                free(rf.stderr_buf.data);
                if (have_error && is_provably_undispatched(code)) {
                    return may_have_started ? door_foreign_lost(&f) : door_foreign_start(&f);
                }
                if (cut++) return door_foreign_lost(&f);
                may_have_started = 1;
                continue;
            }
        }
        door_wd_disarm();
        struct timespec nap = { pause / 1000, (long)(pause % 1000) * 1000000L };
        nanosleep(&nap, NULL);
        pause = pause * 2 > DOOR_FOREIGN_POLL_MAX_MS ? DOOR_FOREIGN_POLL_MAX_MS : pause * 2;
    }
}

#define DOOR_WHEN_APPLIES_PREFIX "--when-applies="

#define DOOR_DIR_ENTRIES_MAX 200000

/* The door_files_t callbacks. */
static int door_file_kind(const char *path) {
    struct stat st;
    if (stat(path, &st) == 0) return S_ISDIR(st.st_mode) ? 2 : 1;
    return errno == ENOENT ? 0 : -1;
}

/* O_NONBLOCK: a FIFO at a listed path must not hang the call. */
static int door_file_read(const char *path, size_t cap, buf_t *out) {
    int fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) return 0;
    struct stat st;
    int ok = fstat(fd, &st) == 0 && S_ISREG(st.st_mode);
    char chunk[4096];
    while (ok) {
        ssize_t n = read(fd, chunk, sizeof chunk);
        if (n == 0) break;
        if (n < 0) ok = errno == EINTR;
        else ok = out->len + (size_t)n <= cap && buf_append(out, chunk, (size_t)n);
    }
    close(fd);
    return ok;
}

static int door_file_find(const char *dir, const char *pattern) {
    DIR *d = opendir(dir);
    if (!d) return -1;
    int r = 0;
    for (long seen = 0; !r; seen++) {
        errno = 0;
        struct dirent *e = readdir(d);
        if (!e) {
            if (errno) r = -1;
            break;
        }
        if (seen >= DOOR_DIR_ENTRIES_MAX) r = -1;
        else if (strcmp(e->d_name, ".") && strcmp(e->d_name, "..") && door_name_matches(pattern, e->d_name)) r = 1;
    }
    closedir(d);
    return r;
}

static const door_files_t door_files = { door_file_kind, door_file_read, door_file_find };

/* `--when-applies=<legs> -- <command> [args]`: starts the command with the original stdin bytes only when
 * door_when_applies says a named leg could apply. Resolves no engine root and dials nothing. Returns the
 * command's exit status (128+signal when killed), 0 for a skipped payload, 1 for a malformed argv. */
static int door_when_applies_main(int argc, char **argv) {
    const char *legs = argv[1] + (sizeof(DOOR_WHEN_APPLIES_PREFIX) - 1);
    if (argc < 4 || strcmp(argv[2], "--") != 0) {
        fputs("coordinator-door: --when-applies needs `-- <command>` after it\n", stderr);
        return 1;
    }
    char **cmd = argv + 3;

    buf_t payload;
    int have_buf = buf_init(&payload, 4096);
    int complete = have_buf;
    int at_eof = 0;
    char chunk[8192];
    while (have_buf && payload.len < DOOR_STDIN_MAX_BYTES) {
        long n = door_stdin_read_chunk(NULL, chunk, sizeof chunk);
        if (n < 0) { complete = 0; break; }
        if (n == 0) { at_eof = 1; break; }
        if (!buf_append(&payload, chunk, (size_t)n)) { complete = 0; break; }
    }
    if (!at_eof) complete = 0;

    if (complete && !door_when_applies_with(legs, payload.data, payload.len, getenv("CLAUDE_PROJECT_DIR"),
                                            &door_files)) {
        free(payload.data);
        return 0;
    }
    if (have_buf) {
        g_hook_payload = payload.data;
        g_hook_payload_len = payload.len;
        g_submission_kind = door_submission_kind(payload.data, payload.len);
    }

    int in_pipe[2];
    pid_t pid = 0;
    int rc = -1;
    if (pipe(in_pipe) == 0) {
        posix_spawn_file_actions_t actions;
        posix_spawnattr_t attr;
        int actions_ok = posix_spawn_file_actions_init(&actions) == 0;
        int attr_ok = posix_spawnattr_init(&attr) == 0;
        if (actions_ok) {
            posix_spawn_file_actions_adddup2(&actions, in_pipe[0], STDIN_FILENO);
            posix_spawn_file_actions_addclose(&actions, in_pipe[0]);
            posix_spawn_file_actions_addclose(&actions, in_pipe[1]);
        }
        if (attr_ok) {
            sigset_t default_signals;
            sigemptyset(&default_signals);
            sigaddset(&default_signals, SIGPIPE);
            if (posix_spawnattr_setsigdefault(&attr, &default_signals) != 0 ||
                posix_spawnattr_setflags(&attr, door_io() ? POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETPGROUP
                                                          : POSIX_SPAWN_SETSIGDEF) != 0) {
                posix_spawnattr_destroy(&attr);
                attr_ok = 0;
            }
        }
        if (actions_ok) {
            door_wd_disarm();
            rc = posix_spawnp(&pid, cmd[0], &actions, attr_ok ? &attr : NULL, cmd, environ);
            posix_spawn_file_actions_destroy(&actions);
        }
        if (attr_ok) posix_spawnattr_destroy(&attr);
        close(in_pipe[0]);
        if (rc != 0) close(in_pipe[1]);
    }
    if (rc != 0) {
        door_give_up(DOOR_LOST_GUARD);
        return emit_hook_pass_loudly("coordinator-door: the --when-applies command could not be started");
    }

    int writing = 1;
    if (have_buf && payload.len > 0) writing = write_all_fd(in_pipe[1], payload.data, payload.len);
    while (writing && !at_eof) {
        long n = door_stdin_read_chunk(NULL, chunk, sizeof chunk);
        if (n <= 0) break;
        writing = write_all_fd(in_pipe[1], chunk, (size_t)n);
    }
    close(in_pipe[1]);

    int status = 0;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) return 1;
    }
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
    return 1;
}

static int door_call_main(int argc, char **argv);

/* ---- `hook-run --serve`: one process, one request per stdin line, one answer line each. A request
 * runs door_call_main on its own thread with its own context. No answer line is the caller's signal
 * to run the one-shot door instead, so every way to fail here writes none. README.md has the
 * contract. */
#define DOOR_SERVE_IN_FLIGHT_MAX 32
/* How long the requests in flight get once stdin has ended: the call limit and a cold guard's.
 * A foreign hook has no limit of its own. */
#define DOOR_SERVE_END_WAIT_MS 75000
#define DOOR_SERVE_LAST_LINE_MS 2000
#define DOOR_SERVE_NOFILE 4096

typedef struct {
    pthread_mutex_t lock, out_lock;
    pthread_cond_t left;    /* `in_flight` went down */
    unsigned long seq;
    int in_flight;          /* accepted, neither answered nor dropped */
    struct door_serve_job *jobs;
    char **env;             /* what serve itself was started with */
    char cwd[PATH_MAX];
    struct stat identity;
    int have_identity;
    int replaced;           /* this image was: every later request is dropped */
} door_serve_state_t;

typedef struct door_serve_job {
    door_call_t call;
    door_serve_io_t io;
    door_serve_request_t req;
    char **argv;
    struct door_serve_job *next; /* in door_serve.jobs, under its lock */
} door_serve_job_t;

static door_serve_state_t door_serve;

static door_serve_job_t *door_serve_job_of(door_serve_io_t *io) {
    return (door_serve_job_t *)(void *)((char *)io - offsetof(door_serve_job_t, io));
}

static int door_serve_load(const int *value) { return __atomic_load_n(value, __ATOMIC_SEQ_CST); }

/* No heap and no lock: a crashed request may hold them. */
static void door_serve_drop(const char *id, const char *why) {
    char line[512];
    int n = snprintf(line, sizeof line, "hook-run --serve: dropped %.200s: %.200s\n", id ? id : "-", why);
    if (n > 0) write_all_fd(STDERR_FILENO, line, (size_t)n);
}

static void door_serve_left(void) {
    __atomic_sub_fetch(&door_serve.in_flight, 1, __ATOMIC_SEQ_CST);
    pthread_mutex_lock(&door_serve.lock);
    pthread_cond_broadcast(&door_serve.left);
    pthread_mutex_unlock(&door_serve.lock);
}

static int door_serve_put(const char *data, size_t len) {
    while (len > 0) {
        ssize_t n = write(STDOUT_FILENO, data, len);
        if (n > 0) { data += n; len -= (size_t)n; continue; }
        if (n < 0 && errno == EINTR) continue;
        if (n == 0 || (errno != EAGAIN && errno != EWOULDBLOCK)) return 0;
        struct pollfd room = {.fd = STDOUT_FILENO, .events = POLLOUT};
        (void)poll(&room, 1, -1);
    }
    return 1;
}

/* Runs on the thread that ended the request, whose own calls are still the request's. */
static void door_serve_deliver(door_serve_io_t *io, long code) {
    door_serve_job_t *job = door_serve_job_of(io);
    door_call_current = &door_call_one_shot;
    buf_t line = {0};
    if (!io->lost && buf_init(&line, io->out.len + io->err.len + 256) &&
        door_serve_answer(&line, job->req.id, code, &io->out, &io->err)) {
        pthread_mutex_lock(&door_serve.out_lock);
        /* Part of a line would run into the next answer. */
        if (!door_serve_put(line.data, line.len)) _exit(1);
        pthread_mutex_unlock(&door_serve.out_lock);
    } else {
        door_serve_drop(job->req.id, io->lost ? io->lost : "out of memory");
    }
    free(line.data);
    door_call_current = &job->call;
    door_serve_left();
}

static void door_serve_job_free(door_serve_job_t *job) {
    free(job->argv);
    door_serve_request_free(&job->req);
    free(job);
}

static void door_serve_release(door_serve_io_t *io) {
    pthread_mutex_lock(&door_serve.lock);
    for (door_serve_job_t **at = &door_serve.jobs; *at; at = &(*at)->next) {
        if (*at == door_serve_job_of(io)) { *at = (*at)->next; break; }
    }
    pthread_mutex_unlock(&door_serve.lock);
    door_serve_io_free(io);
    door_serve_job_free(door_serve_job_of(io));
}

static void door_serve_run(void) {
    door_serve_job_t *job = door_serve_job_of(door_io());
#ifdef DOOR_TEST_BUILD
    if (getenv("COORDINATOR_DOOR_TEST_CRASH")) raise(SIGSEGV);
#endif
    _exit(door_call_main(job->req.argc + 1, job->argv));
}

/* Fills in `job` from its parsed request. NULL, or why it cannot run. */
static const char *door_serve_prepare(door_serve_job_t *job) {
    door_serve_request_t *req = &job->req;
    door_serve_io_t *io = &job->io;
    char cwd[PATH_MAX];
    struct stat st;
    if (req->cwd && (req->cwd[0] != '/' || realpath(req->cwd, cwd) == NULL || stat(cwd, &st) != 0 ||
                     !S_ISDIR(st.st_mode))) {
        return "its cwd is not an absolute existing directory";
    }
    for (size_t i = 0; i < req->envc; i++) {
        if (!req->env[i].name[0] || strchr(req->env[i].name, '=')) return "its env has a name no process can have";
    }

    job->argv = (char **)calloc((size_t)req->argc + 2, sizeof *job->argv);
    if (!job->argv || !buf_init(&io->out, 1024) || !buf_init(&io->err, 256)) return "out of memory";
    job->argv[0] = door_serve_image;
    for (int i = 0; i < req->argc; i++) job->argv[1 + i] = req->argv[i];

    const char *dir = req->cwd ? cwd : door_serve.cwd;
    char *own = (char *)door_serve_own(io, strlen(dir) + 1);
    if (!own) return "out of memory";
    io->cwd = strcpy(own, dir);
    for (size_t i = 0; req->has_env ? i < req->envc : door_serve.env[i] != NULL; i++) {
        const char *name = req->has_env ? req->env[i].name : door_serve.env[i];
        size_t need = strlen(name) + (req->has_env ? strlen(req->env[i].value) + 2 : 1);
        char *entry = (char *)door_serve_own(io, need);
        if (!entry) return "out of memory";
        if (req->has_env) snprintf(entry, need, "%s=%s", name, req->env[i].value);
        else memcpy(entry, name, need);
        if (!door_serve_env_push(io, entry)) return "out of memory";
    }
    if (!io->env && !(io->env = (char **)door_serve_own(io, sizeof *io->env))) return "out of memory";
    io->env[io->envc] = NULL;
    io->in = req->stdin_data;
    io->in_len = req->stdin_len;
    return NULL;
}

/* 1 iff this image's path is missing or names another file. A path that cannot be read now is
 * asked again next time. */
static int door_serve_replaced(void) {
    struct stat now, *was = &door_serve.identity;
    if (stat(door_serve_image, &now) != 0) return errno == ENOENT || errno == ENOTDIR;
#ifdef __APPLE__
#define DOOR_MTIM st_mtimespec
#else
#define DOOR_MTIM st_mtim
#endif
    return door_serve.have_identity &&
           (now.st_dev != was->st_dev || now.st_ino != was->st_ino || now.st_size != was->st_size ||
            now.DOOR_MTIM.tv_sec != was->DOOR_MTIM.tv_sec || now.DOOR_MTIM.tv_nsec != was->DOOR_MTIM.tv_nsec);
}

static void door_serve_accept(const char *text, size_t len) {
    door_serve_job_t *job = (door_serve_job_t *)calloc(1, sizeof *job);
    if (!job) { door_serve_drop(NULL, "out of memory"); return; }
    door_serve_io_t *io = &job->io;
    job->call.leg = "-";
    job->call.submission_kind = DOOR_SUBMISSION_NONE;
    job->call.serve = io;
    io->call = &job->call;
    io->capture[0] = io->capture[1] = io->feed = -1;
    io->seq = ++door_serve.seq;
    io->answer = door_serve_deliver;
    io->release = door_serve_release;
    if (pthread_mutex_init(&io->lock, NULL) != 0 || !door_cond_init(&io->wake)) {
        door_serve_drop(NULL, "out of memory");
        free(job);
        return;
    }
    const char *why = NULL;
    if (door_serve_parse(text, len, &job->req, &why)) {
        why = door_serve.replaced ? "this launcher was replaced" : door_serve_prepare(job);
    }
    else if (!why) why = "not a request";
    if (why) {
        door_serve_drop(job->req.id, why);
        door_serve_release(io);
        return;
    }

    if (door_serve_load(&door_serve.in_flight) >= DOOR_SERVE_IN_FLIGHT_MAX) {
        door_serve_drop(job->req.id, "32 requests are already in flight");
        door_serve_release(io);
        return;
    }
    __atomic_add_fetch(&door_serve.in_flight, 1, __ATOMIC_SEQ_CST);
    pthread_mutex_lock(&door_serve.lock);
    job->next = door_serve.jobs;
    door_serve.jobs = job;
    pthread_mutex_unlock(&door_serve.lock);
    pthread_mutex_lock(&io->lock);
    int timed = door_worker_start(io, DOOR_TIMER, door_timer_main);
    int started = timed && door_worker_start(io, 0, door_serve_run);
    if (!started) {
        /* The timer thread, when there is one, sees the claim and frees the request. */
        io->claimed = 1;
        io->claimer = -1;
        door_serve_drop(job->req.id, DOOR_LOST_PIPES);
        pthread_cond_broadcast(&io->wake);
    }
    pthread_mutex_unlock(&io->lock);
    if (started) return;
    door_serve_left();
    if (!timed) door_serve_release(io);
}

/* A fault leaves the process's memory in doubt, so nothing more is answered from it. */
static void door_serve_fault(int sig) {
    door_serve_io_t *io = door_io();
    (void)sig;
    door_call_current = &door_call_one_shot;
    door_serve_drop(io ? door_serve_job_of(io)->req.id : NULL, "the request crashed");
    _exit(1);
}

/* Ends serve with 0 when nothing is in flight, or at the limit. A request that is over it gets no
 * answer line, and its command is ended: the caller may run it again. */
static void door_serve_end(void) {
    long long limit = DOOR_SERVE_END_WAIT_MS;
#ifdef DOOR_TEST_BUILD
    const char *shorter = getenv("COORDINATOR_DOOR_TEST_END_WAIT_MS");
    if (shorter) limit = strtol(shorter, NULL, 10);
#endif
    long long until = monotonic_ms() + limit;
    pthread_mutex_lock(&door_serve.lock);
    while (door_serve_load(&door_serve.in_flight) > 0 && monotonic_ms() < until) {
        door_cond_wait(&door_serve.left, &door_serve.lock, 100);
    }
    for (door_serve_job_t *job = door_serve.jobs; job; job = job->next) {
        door_serve_io_t *io = &job->io;
        pthread_mutex_lock(&io->lock);
        if (!io->claimed) {
            /* The claim comes first, or the ended command's exit code becomes the answer. */
            io->claimed = 1;
            io->claimer = -1;
            door_serve_drop(job->req.id, "the input ended before it finished");
            if (io->child > 0) kill(io->child_is_group ? -io->child : io->child, SIGKILL);
            for (int i = 0; i < DOOR_BESIDE_MAX; i++) {
                if (io->beside[i] > 0) kill(-io->beside[i], SIGKILL);
            }
        }
        pthread_mutex_unlock(&io->lock);
    }
    /* An answer being written now is finished first, unless nobody reads it. */
    for (int i = 0; i < DOOR_SERVE_LAST_LINE_MS / 10 && pthread_mutex_trylock(&door_serve.out_lock) != 0; i++) {
        struct timespec nap = {0, 10 * 1000000L};
        (void)nanosleep(&nap, NULL);
    }
    _exit(0);
}

static void door_serve_nudged(int sig) { (void)sig; }

/* One read of the request stream; 0 at its end, or once this image was replaced and nothing is in
 * flight or waiting to be read. */
static size_t door_serve_read(char *chunk, size_t cap) {
    for (;;) {
        if (!door_serve.replaced) door_serve.replaced = door_serve_replaced();
        struct pollfd in = {.fd = STDIN_FILENO, .events = POLLIN};
        int ready = poll(&in, 1, door_serve.replaced ? 100 : 1000);
        if (ready == 0 && door_serve.replaced && door_serve_load(&door_serve.in_flight) == 0) return 0;
        if (ready == 0 || (ready < 0 && errno == EINTR)) continue;
        if (!door_serve.replaced) door_serve.replaced = door_serve_replaced();
        ssize_t got = ready < 0 ? -1 : read(STDIN_FILENO, chunk, cap);
        if (got < 0 && (errno == EINTR || errno == EAGAIN)) continue;
        return got > 0 ? (size_t)got : 0;
    }
}

/* This image's canonical path, as resolve_own_basename finds it. */
static int door_serve_find_image(void) {
#ifdef __APPLE__
    char raw[PATH_MAX];
    uint32_t size = sizeof raw;
    if (_NSGetExecutablePath(raw, &size) != 0 || realpath(raw, door_serve_image) == NULL) return 0;
#else
    ssize_t n = readlink("/proc/self/exe", door_serve_image, sizeof door_serve_image - 1);
    if (n <= 0) return 0;
    door_serve_image[n] = '\0';
#endif
    door_serve.have_identity = stat(door_serve_image, &door_serve.identity) == 0;
    return 1;
}

static int door_serve_start(void) {
    /* A free slot among 0-2 would be handed out as an engine connection. */
    int fd;
    do fd = open("/dev/null", O_RDWR); while (fd >= 0 && fd <= STDERR_FILENO);
    if (fd < 0) return 0;
    close(fd);
    if (pthread_mutex_init(&door_serve.lock, NULL) != 0 || pthread_mutex_init(&door_serve.out_lock, NULL) != 0 ||
        !door_cond_init(&door_serve.left) || getcwd(door_serve.cwd, sizeof door_serve.cwd) == NULL || !door_serve_find_image()) {
        return 0;
    }
    /* All requests share one descriptor table; macOS starts a process with room for 256. */
    struct rlimit files;
    if (getrlimit(RLIMIT_NOFILE, &files) == 0 && files.rlim_cur < DOOR_SERVE_NOFILE) {
        files.rlim_cur = files.rlim_max < DOOR_SERVE_NOFILE ? files.rlim_max : DOOR_SERVE_NOFILE;
        (void)setrlimit(RLIMIT_NOFILE, &files);
    }
    door_serve.env = environ;
    door_core_set_host(&door_host);
    struct sigaction act;
    memset(&act, 0, sizeof act);
    act.sa_handler = door_serve_nudged; /* no SA_RESTART: it is there to break a wait */
    if (sigaction(SIGUSR1, &act, NULL) != 0) return 0;
    static const int faults[] = {SIGSEGV, SIGBUS, SIGFPE, SIGILL, SIGABRT};
    act.sa_handler = door_serve_fault;
    for (size_t i = 0; i < sizeof faults / sizeof faults[0]; i++) {
        if (sigaction(faults[i], &act, NULL) != 0) return 0;
    }
    return 1;
}

static int door_serve_main(void) {
    char *chunk = (char *)malloc(65536);
    buf_t text;
    if (!chunk || !buf_init(&text, 65536) || !door_serve_start()) return 1;

    int skipping = 0; /* inside a line that was over the cap */
    size_t got;
    while ((got = door_serve_read(chunk, 65536)) > 0) {
        const char *at = chunk, *end = chunk + got;
        while (at < end) {
            const char *nl = (const char *)memchr(at, '\n', (size_t)(end - at));
            size_t n = (size_t)((nl ? nl : end) - at);
            if (!skipping && (text.len + n > DOOR_SERVE_LINE_MAX || !buf_append(&text, at, n))) {
                door_serve_drop(NULL, "the line is over the size cap");
                skipping = 1;
            }
            at += n + (nl ? 1 : 0);
            if (!nl) break;
            if (!skipping) door_serve_accept(text.data, text.len);
            skipping = 0;
            text.len = 0;
        }
    }
    if (!skipping && text.len) door_serve_drop(NULL, "the line has no end");
    free(chunk);
    free(text.data);
    door_serve_end();
    return 0;
}

/* invariant: takes no command. `hook-run` is a name callers may run freely, and a command started
 * here would escape every check on that command. Serve passes the request's env and directory, so
 * the engine root resolves as it did for the request. */
static int door_go_between(int argc, char **argv) {
    int restart = argc == 3 && strcmp(argv[2], "restart") == 0;
    if (!restart && (argc != 3 || strcmp(argv[2], "server") != 0)) {
        fputs("hook-run: " DOOR_START_DETACHED_ARG " takes only server or restart\n", stderr);
        return 2;
    }
    char *root = NULL;
    size_t root_len = 0;
    char script[PATH_MAX];
    if (!resolve_engine_root(&root, &root_len)) return 1;
    int n = snprintf(script, sizeof script, "%s/%s", root,
                     restart ? "coordinator/bin/warm-engine-stop.py" : "coordinator_core/warm/server.py");
    if (n > 0 && (size_t)n < sizeof script) {
        door_spawn_detached_python(root, script, restart ? "--restart" : NULL, 1);
    }
    free(root);
    return 0;
}

static FILE *wait_open_read(void *ctx, const char *path, unsigned long long identity[2]) {
    (void)ctx;
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NONBLOCK);
    struct stat st;
    if (fd >= 0 && fstat(fd, &st) == 0) {
        identity[0] = (unsigned long long)st.st_dev;
        identity[1] = (unsigned long long)st.st_ino;
    }
    FILE *f = fd >= 0 ? fdopen(fd, "rb") : NULL;
    if (fd >= 0 && !f) close(fd);
    return f;
}

static int wait_exists(void *ctx, const char *path, int follow) {
    struct stat st;
    (void)ctx;
    if ((follow ? stat(path, &st) : lstat(path, &st)) == 0) return 1;
    return errno == ENOENT || errno == ENOTDIR ? 0 : -1;
}

static int wait_running(void *ctx, unsigned long pid) {
    (void)ctx;
    if (pid > INT_MAX) return 0;
    if (kill((pid_t)pid, 0) != 0) return errno == EPERM;
    /* One that ended and was not collected by its parent still answers the signal. */
#ifdef __APPLE__
    struct proc_bsdinfo info;
    return proc_pidinfo((int)pid, PROC_PIDTBSDINFO, 1, &info, sizeof info) != (int)sizeof info || info.pbi_status != SZOMB;
#else
    char path[64], stat_line[512];
    snprintf(path, sizeof path, "/proc/%lu/stat", pid);
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    ssize_t got = fd >= 0 ? read(fd, stat_line, sizeof stat_line - 1) : 0;
    if (fd >= 0) close(fd);
    stat_line[got > 0 ? got : 0] = '\0';
    const char *after_name = strrchr(stat_line, ')');
    return !(after_name && after_name[1] == ' ' && after_name[2] == 'Z');
#endif
}

static long long wait_now_ms(void *ctx) { (void)ctx; return (long long)monotonic_ms(); }

static void wait_pause(void *ctx, int ms) {
    struct timespec ts = {ms / 1000, (long)(ms % 1000) * 1000000L};
    (void)ctx;
    nanosleep(&ts, NULL);
}

static void wait_say(void *ctx, int is_error, const char *line) {
    (void)ctx;
    fputs(line, is_error ? stderr : stdout);
}

int main(int argc, char **argv) {
    signal(SIGPIPE, SIG_IGN);
    if (argc >= 2 && strcmp(argv[1], DOOR_WAIT_ARG) == 0) {
        resolve_own_basename();
        if (g_own_basename_ok && strcmp(g_own_basename, DOOR_WAIT_NAME) == 0) {
            const door_wait_host_t host = {NULL, wait_open_read, wait_exists, wait_running,
                                           wait_now_ms, wait_pause, wait_say};
            return door_wait(argc - 2, (const char *const *)argv + 2, &host);
        }
    }
    int serve = argc == 2 && strcmp(argv[1], "--serve") == 0;
    int go_between = argc >= 2 && strcmp(argv[1], DOOR_START_DETACHED_ARG) == 0;
    if (serve || go_between) {
        resolve_own_basename();
        if (g_own_basename_ok && strcmp(g_own_basename, "hook-run") == 0) {
            if (serve) return door_serve_main();
            return door_go_between(argc, argv);
        }
    }
    return door_call_main(argc, argv);
}

/* Becomes the native engine when it takes this call: same process, no second start. Returns only when
 * the Python engine is to answer. */
static void door_try_native(int argc, char **argv, const char *engine_root) {
    char path[PATH_MAX];
    if (door_io() || g_door_hook_mode || g_door_advisory || !g_own_basename_ok ||
        !door_native_program(door_entrypoint_basename(), argc, (const char *const *)argv, engine_root, path)) return;
    /* trap: exec keeps the alarm and an ignored SIGPIPE; the native engine sets its own deadlines. */
    door_wd_disarm();
    signal(SIGPIPE, SIG_DFL);
    execv(path, argv);
    int why = errno;
    signal(SIGPIPE, SIG_IGN);
    door_wd_arm(door_wd_seconds("COORDINATOR_DOOR_TEST_CALL_S", DOOR_CALL_DEADLINE_S));
    if (why != ENOENT) {
        fprintf(stderr, "door: the native engine did not start (%s); the Python engine answers.\n", strerror(why));
    }
}

/* Whether the server behind `fd` gives a sign (door_core.h :: DOOR_CRUMB_NAME). */
static int hook_server_signs(int fd) {
    char path[PATH_MAX];
    size_t len = 0;
    if (!g_svc_dir[0] || snprintf(path, sizeof path, "%s/" DOOR_CRUMB_NAME, g_svc_dir) >= (int)sizeof path) return 0;
    char *crumb = read_whole_file(path, &len, 4096);
    int signs = crumb && door_server_signs(crumb, len, (unsigned long)hook_peer_pid(fd));
    free(crumb);
    return signs;
}

/* One call, from its arguments to its exit code. */
static int door_call_main(int argc, char **argv) {
    door_enter_leg("start");
    door_wd_arm(door_wd_seconds("COORDINATOR_DOOR_TEST_CALL_S", DOOR_CALL_DEADLINE_S));


    {
        int n = door_leading_flag_count(argc, (const char *const *)argv);
        int flag_stdin_hook = door_argv_declares_stdin_hook(argc, (const char *const *)argv);
        g_door_advisory = door_argv_declares_advisory(argc, (const char *const *)argv);
        if (n > 0) {
            for (int i = 1; i + n < argc; i++) argv[i] = argv[i + n];
            argc -= n;
            argv[argc] = NULL;
        }
        g_door_hook_mode = flag_stdin_hook || door_stdin_mode_is_hook();
    }
    g_call_started_ms = monotonic_ms();

    if (argc > 1 && strncmp(argv[1], DOOR_WHEN_APPLIES_PREFIX, sizeof(DOOR_WHEN_APPLIES_PREFIX) - 1) == 0) {
        return door_when_applies_main(argc, argv);
    }

    /* THE READ ITSELF, gated on the flag above and nowhere else -- an
     * ordinary caller (mode not declared) never reaches this block, so its
     * cost and its blocking hazard are both zero for every existing
     * invocation. Read before engine-root resolution because it depends on
     * none of it, and so a caller who declared hook mode gets a decided
     * verdict even when the engine root cannot be resolved -- that failure
     * reaches `hook_fall_through`, which passes loudly when no cold leg resolves.
     *
     * From this point to the request-build site further below, every
     * pre-delivery fall-through call site frees its own intermediate
     * allocations but not `stdin_payload.data` -- if one fires while
     * `have_stdin_payload` is still set, those bytes (at most
     * `DOOR_STDIN_MAX_BYTES`, one allocation) are reclaimed by the process
     * exit that immediately follows every one of those returns. */
    if (g_door_hook_mode && argc >= 2 && strcmp(argv[1], DOOR_FOREIGN_HOOK_OP) == 0) {
        return door_foreign_hook_main(argc - 2, argv + 2);
    }

    buf_t stdin_payload;
    int have_stdin_payload = 0;
    if (g_door_hook_mode) {
        if (!buf_init(&stdin_payload, 4096)) {
            return emit_hook_deny("coordinator-door: out of memory reading stdin");
        }
        door_enter_leg("stdin");
        door_stdin_status_t stdin_status = door_drain_stdin_bounded(
            door_stdin_read_chunk, NULL, &stdin_payload, DOOR_STDIN_MAX_BYTES);
        if (stdin_status != DOOR_STDIN_READ_OK) {
            free(stdin_payload.data);
            return emit_hook_deny(
                stdin_status == DOOR_STDIN_READ_TOO_LARGE
                    ? "coordinator-door: stdin payload exceeded the bound; refusing"
                    : "coordinator-door: stdin read failed; refusing");
        }
        have_stdin_payload = 1;
        g_hook_payload = stdin_payload.data;
        g_hook_payload_len = stdin_payload.len;
        g_submission_kind = door_submission_kind(stdin_payload.data, stdin_payload.len);
    }

    
    if (g_door_hook_mode && argc >= 2) {
        size_t n = 0;
        for (const char *c = argv[1]; *c && n < sizeof g_hook_op - 1; c++) {
            g_hook_op[n++] = (*c > 31 && *c < 127 && *c != '"' && *c != '\\') ? *c : '?';
        }
        g_hook_op[n] = '\0';
    }
    /* A protected delete is still judged below: retiring an op must not drop that refusal. */
    char retired_reason[640];
    if (g_door_hook_mode && door_hook_op_is_silent(g_hook_op, g_submission_kind) &&
        !(g_hook_payload && door_protected_delete_verdict(g_hook_payload, g_hook_payload_len, retired_reason,
                                                          sizeof retired_reason))) {
        if (have_stdin_payload) free(stdin_payload.data);
        return 0;
    }
    door_wd_prepare();
    if (g_door_hook_mode && argc >= 2 && strcmp(argv[1], DOOR_PRECHECK_ENTRYPOINT) == 0) {
        g_precheck_armed = 1;
        hook_precheck_prepare();
    }

    resolve_own_basename();

#ifdef __APPLE__
    const char *issued_socket = getenv("COORDINATOR_HOST_SUBMIT_SOCKET");
    if (issued_socket && !g_door_hook_mode && argc >= 2  &&
        strcmp(argv[1], "engine_ask.submit") == 0) {
        if (!g_own_basename_ok || strcmp(door_entrypoint_basename(), DOOR_DEFAULT_ENTRYPOINT) != 0) {
            fputs("issued submit requires the verified coordinator-invoke image\n", stderr);
            return 1;
        }
        return issued_host_submit(issued_socket, argc, argv);
    }
#endif

    /* ---- -2. THE INSTALL-CLASS GATE (door_core.h ::
     * door_basename_is_install_class) -- checked immediately after this
     * image's own basename resolves, before engine-root resolution and
     * before the socket dial, matching door.c's own twin gate exactly. An
     * install-class CLI never reaches `door_maybe_spawn_server` or hook
     * mode's logic; it falls straight to the cold entrypoint. `NULL` is
     * passed for the engine root -- this gate fires before
     * `resolve_engine_root` has run, matching every other pre-resolution
     * fall-through in this file.
     *
     * `!g_own_basename_ok` takes the cold leg UNCONDITIONALLY too, the same
     * fail direction 0b below uses and for the same reason: an unresolved
     * image name means `door_entrypoint_basename()` would answer for the
     * pre-C0 default instead of the name actually invoked, which this door
     * cannot prove is not install-class. */
    if (!g_own_basename_ok || door_basename_is_install_class(door_entrypoint_basename())) {
        return fall_through(argc, argv, NULL);
    }


    /* ---- -1. THE PER-INVOCATION ESCAPE HATCH (COORDINATOR_WARM) -- checked
     * before engine-root resolution and before the socket dial, matching the
     * Python client's own precedence (warm/client.py ::
     * _cli_is_warm_enabled) and door.c's twin gate. Hook mode is excluded:
     * that caller's fall-through is a deny envelope, not a cold spawn. NULL
     * is passed for the engine root, matching every other pre-resolution
     * fall-through in this file -- this gate fires before
     * `resolve_engine_root` has run. */
    if (!g_door_hook_mode && door_env_warm_is_falsy()) {
        return fall_through(argc, argv, NULL);
    }

    /* ---- 0. engine root -- resolved at runtime, never baked for socket
     * derivation. On failure `engine_root` stays NULL, which `fall_through`
     * re-climbs and refuses on if nothing resolves. Kept ALIVE for the whole function: every fall-through exit
     * needs it to build the correct script path. */
    char *engine_root = NULL;
    size_t engine_root_len = 0;
    door_enter_leg("root-resolve");
    if (!resolve_engine_root(&engine_root, &engine_root_len)) {
        return fall_through(argc, argv, NULL);
    }

    door_try_native(argc, argv, engine_root);

    /* ---- 0a. THE STDIN-BOUND PARAMS ROUTE IS DECIDED HERE, PRE-DELIVERY
     * (door_core.h :: door_argv_declares_params_stdin -- the shared
     * predicate, so this door and `door.c` cannot disagree about which
     * argv shapes name the route). Placed after the engine root resolves
     * so the cold leg it takes uses the SAME validated root every other
     * fall-through in this function does. Hook mode is excluded: that
     * caller's stdin is already drained above, and its disposition on
     * every fall-through is a deny envelope, not a cold spawn. */
    if (!g_door_hook_mode &&
        door_argv_declares_params_stdin(argc, (const char *const *)argv)) {
        int rc = fall_through(argc, argv, engine_root);
        free(engine_root);
        return rc;
    }

    /* ---- 0b. THE STDIN-READING ENTRYPOINT ROUTE IS DECIDED HERE, ALSO
     * PRE-DELIVERY (door_core.h :: door_basename_declares_stdin_read -- the
     * shared table, so this door and `door.c` cannot disagree about which
     * installed NAMES read stdin, matching door.c's own wiring exactly).
     * Same placement rationale as 0a: after the engine root resolves, and
     * excluding hook mode.
     *
     * FAIL DIRECTION IS THE OPPOSITE OF 0a's. `g_own_basename_ok == 0` means
     * `resolve_own_basename()` could not resolve THIS running image's own
     * name (see that function's comment) -- `door_entrypoint_basename()`
     * would then answer for `DOOR_DEFAULT_ENTRYPOINT`, the pre-C0 literal,
     * not the name actually invoked. Asking the table about the wrong name
     * is silently unsafe here, in a way it is not for 0a's argv-shaped gate:
     * an unresolvable basename says nothing about whether argv named stdin,
     * but it says everything about whether this predicate is being asked
     * about the right entrypoint at all. So an unresolved basename takes the
     * COLD leg UNCONDITIONALLY -- one slow cold spawn beats a guaranteed
     * pool-worker crash for a forwarder this door cannot even name.
     *
     * The gate itself is one condition, no handle-kind conjunct (EM-selected
     * option (a), coordinator:apm finding 2) -- the declared name, exactly
     * as `door.c`'s twin gate reads it. */
    /* A relayed name is the exception to the gate below: its stdin is drained
     * here, after every gate that leaves it untouched for Python, and sent warm
     * in `params.stdin`. A drain error prints nothing. */
    int relays_stdin = !g_door_hook_mode && g_own_basename_ok &&
                       door_basename_relays_stdin(door_entrypoint_basename());
    if (relays_stdin) {
        door_enter_leg("stdin");
        if (!buf_init(&stdin_payload, 4096) ||
            door_drain_stdin_bounded(door_stdin_read_chunk, NULL, &stdin_payload,
                                     DOOR_STDIN_MAX_BYTES) != DOOR_STDIN_READ_OK) {
            door_log_fail_open("stdin could not be read for the relay");
            free(engine_root);
            return 0;
        }
        have_stdin_payload = 1;
        g_relay_mode = 1;
        g_relay_payload = stdin_payload.data;
        g_relay_payload_len = stdin_payload.len;
    }

    if (!g_door_hook_mode && !relays_stdin &&
        (!g_own_basename_ok ||
         door_invocation_declares_stdin_read(
             door_entrypoint_basename(), argc, (const char *const *)argv))) {
        int rc = fall_through(argc, argv, engine_root);
        free(engine_root);
        return rc;
    }

    /* ---- 1. identity. Windows puts the SID in the pipe NAME; POSIX
     * enforces the uid as OWNERSHIP of the socket directory (see
     * `dir_is_private`), which is why nothing uid-shaped goes into the path
     * built below. `getuid()` cannot fail. */

    
    /* invariant: mirrors skew.compute_client_token -- the token hashes `_engine_source_head`;
     * the `_engine_stamp` presence probe stays in is_valid_engine_root. */
    char stamp_path[PATH_MAX];
    int n = snprintf(stamp_path, sizeof(stamp_path),
                     "%s/coordinator_core/_engine_source_head", engine_root);
    if (n < 0 || (size_t)n >= sizeof(stamp_path)) {
        int rc = fall_through(argc, argv, engine_root);
        free(engine_root);
        return rc;
    }
    char engine_token[17];
    if (!door_engine_token(stamp_path, engine_token)) {
        int rc = fall_through(argc, argv, engine_root);
        free(engine_root);
        return rc;
    }

    
    char clone_hash[17];
    sha1_hex16((const unsigned char *)engine_root, engine_root_len, clone_hash);

    /* ---- 4. socket path, and 5. connect -- no retry, no wait: absent,
     * refused, or non-private all mean "fall through", per the safety
     * property. `runtime_base_candidates` yields at most one base today
     * (see the TRANSPORT block); the array-of-candidates shape is kept
     * rather than collapsed to a single value so this loop does not need
     * to change if the contract it mirrors ever ratifies a second one. */
    char chosen_dir[PATH_MAX];
    char chosen_sock[sizeof(((struct sockaddr_un *)0)->sun_path)];
    door_enter_leg("connect");
    int fd = door_connect_engine(clone_hash, engine_token, chosen_dir, chosen_sock);
    /* No service directory yet is also "no server": create it so this miss can respawn and record.
     * `unmade_dir` names one that could not be created; the miss still respawns. */
    char unmade_dir[PATH_MAX];
    unmade_dir[0] = '\0';
    char bases[2][PATH_MAX];
    if (fd < 0 && chosen_dir[0] == '\0' && runtime_base_candidates(bases, 2) > 0) {
        char sock_dir[PATH_MAX];
        char sock_path[sizeof(((struct sockaddr_un *)0)->sun_path)];
        char warm_dir[PATH_MAX];
        char coordinator_dir[PATH_MAX];
        struct stat st;
        if (socket_path_for(bases[0], clone_hash, engine_token, sock_dir, sizeof(sock_dir),
                            sock_path, sizeof(sock_path)) &&
            path_parent(sock_dir, warm_dir, sizeof(warm_dir)) &&
            path_parent(warm_dir, coordinator_dir, sizeof(coordinator_dir)) &&
            lstat(sock_dir, &st) != 0) {
            (void)mkdir(coordinator_dir, 0700);
            (void)mkdir(warm_dir, 0700);
            (void)mkdir(sock_dir, 0700);
            g_connect_no_server = 1;
            if (dir_not_substitutable(warm_dir) && dir_is_private(sock_dir)) {
                snprintf(chosen_dir, sizeof(chosen_dir), "%s", sock_dir);
                snprintf(chosen_sock, sizeof(chosen_sock), "%s", sock_path);
            } else if (lstat(sock_dir, &st) != 0) {
                snprintf(unmade_dir, sizeof(unmade_dir), "%s", sock_dir);
            }
        }
    }
    if (fd < 0 && g_connect_no_server && chosen_dir[0] != '\0' &&
        door_drain_publish_hold(chosen_dir)) {
        fd = connect_socket(chosen_sock);
    }
    snprintf(g_svc_dir, sizeof g_svc_dir, "%s", chosen_dir);
    if (fd < 0) {
        /* RESPAWN ON MISS -- the no-server branch only. `g_connect_no_server`
         * is set only for `ENOENT`/`ECONNREFUSED` (`connect_socket`'s own
         * docstring), the POSIX counterpart of `warm/client.py`'s only
         * spawn trigger; a full backlog or any other failure never sets it,
         * matching the anti-storm table's "never spawn on busy". Runs in
         * BOTH hook and normal mode, before the loud pass / cold
         * fall-through below, and never changes this call's own verdict or
         * exit code. */
        if (g_connect_no_server && (chosen_dir[0] != '\0' || unmade_dir[0] != '\0')) {
            door_maybe_spawn_server(engine_root, chosen_dir[0] != '\0' ? chosen_dir : unmade_dir);
        } else if (g_door_hook_mode && g_connect_wedged && chosen_dir[0] != '\0') {
            /* Engine present but not answering; a full backlog never restarts. */
            door_restart_engine_async(engine_root);
        }
        /* No usable service directory (`chosen_dir` empty) is also a
         * no-server fall-through: no engine to wait for. */
        if (!g_door_hook_mode &&
            (g_connect_no_server || chosen_dir[0] == '\0')) {
            (void)setenv(DOOR_COLD_BOOT_WAIT_ENV,
                         DOOR_COLD_BOOT_WAIT_SECS, 0);
        }
        int rc = fall_through(argc, argv, engine_root);
        free(engine_root);
        return rc;
    }

    door_enter_leg("deliver");
    buf_t req;
    if (!buf_init(&req, 4096)) {
        close(fd);
        int rc = fall_through(argc, argv, engine_root);
        free(engine_root);
        return rc;
    }
    int req_ok = 1;
    req_ok &= buf_append_cstr(&req,
        "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"invoke.from_argv\",\"params\":{\"argv\":[");
    for (int i = 1; i < argc && req_ok; i++) {
        if (i > 1) req_ok &= buf_append_cstr(&req, ",");
        req_ok &= buf_append_cstr(&req, "\"");
        req_ok &= buf_append_json_escaped(&req, argv[i], strlen(argv[i]));
        req_ok &= buf_append_cstr(&req, "\"");
    }
    req_ok &= buf_append_cstr(&req, "],\"cwd\":\"");
    if (req_ok) {
        char cwd[PATH_MAX];
        if (getcwd(cwd, sizeof(cwd)) == NULL) {
            req_ok = 0;
        } else {
            req_ok &= buf_append_json_escaped(&req, cwd, strlen(cwd));
        }
    }
    req_ok &= buf_append_cstr(&req, "\"");

    /* THE DRAINED STDIN PAYLOAD, hook mode or relay mode. Inside `params`, sibling of
     * `argv`/`cwd` above -- an OP ARGUMENT, never transport metadata,
     * mirroring exactly where door.c places the same field. */
    if (req_ok && have_stdin_payload) {
        req_ok &= buf_append_cstr(&req, ",\"stdin\":\"");
        if (req_ok) {
            req_ok &= buf_append_json_escaped(
                &req, stdin_payload.data, stdin_payload.len);
        }
        req_ok &= buf_append_cstr(&req, "\"");
    }
    /* `stdin_payload.data` is NOT freed here: `hook_fall_through` still
     * needs it if the delivery below fails, and the process exit that follows
     * every return reclaims it (at most `DOOR_STDIN_MAX_BYTES`). */

    /* ADDITIVE, NOT ALWAYS PRESENT (C0) -- the POSIX half of the field
     * `door.c` appends at the same point in the same request; see that
     * file's block for the full rationale, including why it lives INSIDE
     * `params` (`ops/invoke_from_argv.py :: _invoke_from_argv` reads
     * `params["entrypoint"]`; at envelope level it is silently unread and
     * every renamed image runs `coordinator-invoke`'s argument grammar
     * instead of its own).
     *
     * This half was missing until 2026-09-02, and the same disagreement
     * door.c's block describes reappeared here in its cross-leg form: the
     * COLD leg was name-aware (`fall_through` reads
     * `door_entrypoint_basename()` directly), the WARM leg was not, so
     * every one of the 372 hardlinked names dispatched the coordinator-
     * invoke grammar whenever a warm server was up -- which is always.
     * Omitted when this image's resolved name is the default, so a
     * single-name install produces a byte-identical request to before.
     * Keep this append BEFORE the `}` that closes `params`. */
    if (req_ok) {
        const char *entrypoint_basename = door_entrypoint_basename();
        if (strcmp(entrypoint_basename, DOOR_DEFAULT_ENTRYPOINT) != 0) {
            req_ok &= buf_append_cstr(&req, ",\"entrypoint\":\"");
            req_ok &= buf_append_json_escaped(
                &req, entrypoint_basename, strlen(entrypoint_basename));
            req_ok &= buf_append_cstr(&req, "\"");
        }
    }

    req_ok &= buf_append_cstr(&req, "},\"_engine_token\":\"");
    req_ok &= buf_append_cstr(&req, engine_token);
    req_ok &= buf_append_cstr(&req, "\"");

    /* ADDITIVE, DECLARED-SET FORWARDING (2026-09-02) -- one generic loop
     * over `door_env_set.h`'s `DOOR_ENV_SET` table, replacing the two
     * hand-written blocks this file used to carry here: the
     * `COORDINATOR_SETTINGS_HOME` single-name stamp (2026-08-29) and the
     * `session_env_precedence` walk (2026-08-30). Both facts are now just
     * entries on the one declared set (`coordinator_core/warm/
     * env_forwarding.py`), and this file has no per-name code left to keep
     * in lockstep with its Windows sibling (`door.c`) -- the whole point of
     * widening the two doors together rather than one at a time (see that
     * file's own comment on why a POSIX-only or Windows-only change ships a
     * boundary that behaves differently per host).
     *
     * Spec: docs/plans/2026-09-01-the-warm-door-forwards-a-declared-env-set.md
     * chunk C3. Envelope level, sibling of `_engine_token`/`_caller`:
     * transport metadata the server pops before dispatch
     * (`warm/entry_seam.py`), never an op param.
     *
     * NO MODE DISPATCH HAPPENS HERE. `refuse` (`COORDINATOR_SETTINGS_HOME`),
     * `override` (the session-id triple), and `borrow` (everything else,
     * e.g. `MACHINE_LOCAL_REGISTRY_DIR`) are Python-side concerns resolved
     * at the one server seam (`warm/entry_seam.py`, chunk C4). This door
     * only reports which of the declared names resolved in ITS caller's
     * environment and to what raw value -- exactly the same "declare, don't
     * interpret" split the pre-existing `_settings_home` block already
     * followed.
     *
     * Unset or empty is OMITTED, never sent as "" -- the server reads
     * absence as "this caller has no opinion" on that name and serves
     * unchanged, which is every ordinary call and matches the two blocks
     * this replaces byte-for-byte on the plain path (no override set
     * anywhere emits no `_env` key at all). The RAW value crosses for every
     * resolved name; validating or interpreting any of them here would be a
     * second resolver -- see `warm/entry_seam.py` for the one place that
     * validation belongs. */
    if (req_ok) {
        
        buf_t env_pairs;
        req_ok &= buf_init(&env_pairs, 256);

        #define X(name) #name,
        static const char *const kDoorEnvSet[] = { DOOR_ENV_SET(X) };
        #undef X
        const size_t door_env_set_count =
            sizeof(kDoorEnvSet) / sizeof(kDoorEnvSet[0]);

        for (size_t i = 0; req_ok && i < door_env_set_count; i++) {
            const char *value = getenv(kDoorEnvSet[i]);
            if (value == NULL || value[0] == '\0') continue;
            req_ok &= env_pair_append(&env_pairs, kDoorEnvSet[i],
                                      strlen(kDoorEnvSet[i]), value);
        }

        /* PREFIX RULE -- `DOOR_ENV_PREFIXES`, the per-session guard override
         * namespace (`env_forwarding.CALLER_PREFIXES`). Walked off `environ`
         * because the names are not known in advance: a guard adds a key and
         * the door must carry it with no rebuild. Same omit-empty contract
         * as the declared names; no declared name matches a prefix (pinned
         * Python-side), so no name is sent twice.
         *
         * Review: coordinator-code-reviewer -- this leg carries the name's
         * case as-is (POSIX env names are case-sensitive); door.c's Windows
         * walk upper-cases the name before it crosses, since Windows env
         * names are case-insensitive there. Guard code reading these names
         * is expected to use the canonical SCREAMING_SNAKE spelling, but
         * that convention is unenforced -- a mixed-case override name set on
         * this leg keeps its case, unlike the Windows leg. */
        #define X(prefix) #prefix,
        static const char *const kDoorEnvPrefixes[] = { DOOR_ENV_PREFIXES(X) };
        #undef X
        const size_t door_env_prefix_count =
            sizeof(kDoorEnvPrefixes) / sizeof(kDoorEnvPrefixes[0]);

        for (char **entry = environ; req_ok && entry && *entry; entry++) {
            const char *eq = strchr(*entry, '=');
            if (eq == NULL || eq == *entry || eq[1] == '\0') continue;
            size_t name_len = (size_t)(eq - *entry);
            for (size_t p = 0; p < door_env_prefix_count; p++) {
                size_t plen = strlen(kDoorEnvPrefixes[p]);
                if (name_len > plen && strncmp(*entry, kDoorEnvPrefixes[p], plen) == 0) {
                    req_ok &= env_pair_append(&env_pairs, *entry, name_len, eq + 1);
                    break;
                }
            }
        }

        if (req_ok && env_pairs.len > 0) {
            req_ok &= buf_append_cstr(&req, ",\"_env\":{");
            req_ok &= buf_append(&req, env_pairs.data, env_pairs.len);
            req_ok &= buf_append_cstr(&req, "}");
        }
        free(env_pairs.data);
    }

    /* `_caller.pid` -- NOT a forwarded name (`CLAUDE_PID` is deliberately
     * off `DOOR_ENV_SET`, derived from `getpid()` per `env_forwarding.py`'s
     * own docstring), so it stays its own field rather than folding into
     * the loop above. This is the whole of what `_caller` carries now that
     * the session-id triple moved onto the declared set as `override`-mode
     * entries in `_env`. */
    /* A submission's emit waits for the pid it is given to exit, and a serve process does not. */
    if (req_ok && door_io() && (g_submission_kind || door_hook_op_is_submit(g_hook_op))) {
        req_ok &= buf_append_cstr(&req, ",\"_caller\":{}");
    } else if (req_ok) {
        char pid_buf[32];
        snprintf(pid_buf, sizeof(pid_buf), "%ld", (long)getpid());
        req_ok &= buf_append_cstr(&req, ",\"_caller\":{\"pid\":\"");
        req_ok &= buf_append_cstr(&req, pid_buf);
        req_ok &= buf_append_cstr(&req, "\"}");
    }

    g_hook_sign_ms = g_door_hook_mode && hook_server_signs(fd)
                         ? door_hook_sign_ms(g_hook_op, g_hook_payload, g_hook_payload_len, g_submission_kind) : 0;
    req_ok &= buf_append_cstr(&req, door_hook_sign_member(g_hook_sign_ms));
    req_ok &= buf_append_cstr(&req, "}\n");

    if (!req_ok) {
        
        free(req.data);
        close(fd);
        int rc = fall_through(argc, argv, engine_root);
        free(engine_root);
        return rc;
    }

    /* ---- 7. write the request -- THE DELIVERY LINE ----
     * `write_frame_bounded` returning 1 means every byte left this process
     * into the socket. From that point on the server may already be
     * executing the request, and this door's safety invariant applies: never
     * fall through again, except for the specific error codes
     * `is_provably_undispatched` recognises as proof the op never ran. A
     * write failure, partial write, or write-deadline expiry is the one
     * exception and stays pre-delivery -- a truncated frame is one the
     * server's own `_parse_frame` cannot dispatch. */
    g_wd_delivered = 1;
    int delivered = write_frame_bounded(fd, req.data, req.len);
    free(req.data);
    if (!delivered) {
        g_wd_delivered = 0;
        close(fd);
        int rc = fall_through(argc, argv, engine_root);
        free(engine_root);
        return rc;
    }

    /* ---- 8. read one newline-terminated line back ----
     * Every failure from here on is POST-DELIVERY: `emit_indeterminate`,
     * never a fall-through. */
    buf_t resp;
    if (!buf_init(&resp, 4096)) {
        close(fd);
        int rc = emit_post_delivery_failure("out of memory reading the response",
                                            argc, argv, engine_root);
        free(engine_root);
        return rc;
    }
    door_enter_leg("read");
    int read_state = g_door_hook_mode ? read_hook_line(fd, &resp)
                                      : read_line_bounded(fd, &resp, g_relay_mode
                                                                        ? DOOR_RELAY_READ_DEADLINE_MS
                                                                        : DOOR_READ_DEADLINE_MS);
    close(fd);

    if (read_state != READ_GOT_LINE) {
        free(resp.data);
        if (read_state == READ_FAILED) {
            int rc = emit_post_delivery_failure(
                "connection closed or read failed after delivery", argc, argv, engine_root);
            free(engine_root);
            return rc;
        }

        char detail[160];
        if (door_hook_total_left_ms() == 0 && g_hook_read_total_ms > 0 &&
            remaining_ms(g_hook_read_started_ms, g_hook_read_total_ms) > 0) {
            snprintf(detail, sizeof(detail),
                     "no response within the %ums submit budget -- the door stopped "
                     "waiting, the engine did not stop working",
                     (unsigned)DOOR_HOOK_SUBMIT_TOTAL_MS);
        } else {
            snprintf(detail, sizeof(detail),
                     "no response within %ums of delivery -- the door stopped "
                     "waiting, the engine did not stop working",
                     (unsigned)(g_door_hook_mode ? g_hook_read_total_ms
                                : g_relay_mode ? DOOR_RELAY_READ_DEADLINE_MS
                                               : DOOR_READ_DEADLINE_MS));
        }
        g_no_verdict = DOOR_NO_VERDICT_LATE;
        int rc = emit_post_delivery_failure(detail, argc, argv, engine_root);
        free(engine_root);
        return rc;
    }

    {
        size_t line_len = resp.len;
        char *nl = (char *)memchr(resp.data, '\n', resp.len);
        if (nl) line_len = (size_t)(nl - resp.data);

        result_fields_t rf;
        int have_error = 0;
        long error_code = 0;
        buf_t error_message = {0};
        int have_error_message = buf_init(&error_message, 128);
        int success = parse_response_envelope_msg(resp.data, line_len, &rf,
                                                  &have_error, &error_code,
                                                  have_error_message ? &error_message : NULL);
        if (success || !have_error || !is_provably_undispatched(error_code)) {
            g_wd_reply_read = 1;
            door_enter_leg("stdout-write");
        }
        if (!success && have_error && door_relays_server_error(error_code) &&
            !(error_code == JSONRPC_POOL_NOT_STARTED &&
              door_invocation_is_replay_safe(door_entrypoint_basename(), argc,
                                             (const char *const *)argv)) &&
            !g_precheck_armed && !g_door_hook_mode && !g_relay_mode) {
            write_all_fd(STDOUT_FILENO, resp.data, line_len);
            write_all_fd(STDOUT_FILENO, "\n", 1);
            free(resp.data);
            free(rf.stdout_buf.data);
            free(rf.stderr_buf.data);
            free(error_message.data);
            free(engine_root);
            return 1;
        }
        free(resp.data);

        /* A failed render reaches here as a success envelope with no line. */
        if (success && g_relay_mode && rf.exit_code != 0 && rf.stdout_buf.len == 0) {
            free(rf.stdout_buf.data);
            free(rf.stderr_buf.data);
            free(error_message.data);
            int rc = fall_through(argc, argv, engine_root);
            free(engine_root);
            return rc;
        }

        int is_judged = success && g_door_hook_mode && !g_door_advisory && !g_relay_mode && !g_submission_kind && g_hook_payload &&
                        rf.exit_code != 2 && door_hook_call_reverdicts_cold(g_hook_op, g_hook_payload, g_hook_payload_len);
        /* external-constraint: the host reads a refusal only at status 0. */
        if (is_judged && rf.exit_code != 0 && door_reply_refuses(rf.stdout_buf.data, rf.stdout_buf.len)) rf.exit_code = 0;
        int is_broken = is_judged && (rf.exit_code != 0 || door_reply_is_unreadable(g_hook_op, g_hook_payload, g_hook_payload_len,
                                                                                    rf.stdout_buf.data, rf.stdout_buf.len));
        /* A reply that failed and printed nothing, or says its guard did not run, is no verdict; exit 2 already blocks. */
        if (success && g_door_hook_mode && !g_door_advisory && !g_relay_mode && g_hook_payload && rf.exit_code != 2 &&
            ((rf.exit_code != 0 && rf.stdout_buf.len == 0) ||
             door_reply_says_guard_did_not_run(rf.stdout_buf.data, rf.stdout_buf.len) ||
             door_cold_reply_unjudged(&rf.stdout_buf) || is_broken)) {
            char delete_reason[640];
            if (door_protected_delete_verdict(g_hook_payload, g_hook_payload_len, delete_reason, sizeof delete_reason)) {
                free(rf.stdout_buf.data);
                free(rf.stderr_buf.data);
                free(error_message.data);
                free(engine_root);
                return emit_hook_deny(delete_reason);
            }
            int missed = rf.stdout_buf.len ? door_cold_reply_unjudged(&rf.stdout_buf) : DOOR_NO_VERDICT_PROGRAM_LOST;
            if (!missed && is_broken) missed = DOOR_NO_VERDICT_PROGRAM_LOST;
            if (missed) {
                int late = missed == DOOR_NO_VERDICT_LATE;
                if (late) g_no_verdict = missed;
                int rc = emit_cold_guard_failure("the engine answered without a verdict",
                                                 is_broken ? "the engine answered without a verdict" : "", 0, late, !is_broken);
                if (rc >= 0) {
                    free(rf.stdout_buf.data);
                    free(rf.stderr_buf.data);
                    free(error_message.data);
                    free(engine_root);
                    return rc;
                }
            }
        }
        /* A submission answered by a bare failing exit code has no verdict. */
        if (success && g_door_hook_mode && !rf.stdout_buf.len && rf.exit_code != 0 && rf.exit_code != 2 &&
            (hook_op_is_submit_ask() || hook_op_is_submit_bug_blitz())) {
            free(rf.stdout_buf.data);
            free(rf.stderr_buf.data);
            free(error_message.data);
            g_submit_deny_off = 1;
            int rc = emit_hook_post_delivery("engine answered with no verdict");
            free(engine_root);
            return rc;
        }

        if (success) {
            free(error_message.data);
            free(engine_root);
            if (rf.stdout_buf.len) write_start_answer(rf.stdout_buf.data, rf.stdout_buf.len, 0);
            if (rf.stderr_buf.len) write_all_fd(STDERR_FILENO, rf.stderr_buf.data, rf.stderr_buf.len);
            free(rf.stdout_buf.data);
            free(rf.stderr_buf.data);
            return (int)rf.exit_code;
        }
        free(rf.stdout_buf.data);
        free(rf.stderr_buf.data);

        if (have_error && is_provably_undispatched(error_code)) {
            if (error_code == JSONRPC_ENGINE_TOKEN_SKEW) {
                char skew_detail[DOOR_SERVER_ERROR_DETAIL_CAP];
                int denied = g_fail_open_denied;
                door_format_token_skew_detail(skew_detail, sizeof skew_detail,
                                              error_message.data ? &error_message : NULL);
                g_fail_open_denied = 1;
                door_log_fail_open(skew_detail);
                g_fail_open_denied = denied;
            }
            free(error_message.data);
            int rc = fall_through(argc, argv, engine_root);
            free(engine_root);
            return rc;
        }
        char server_detail[DOOR_SERVER_ERROR_DETAIL_CAP];
        if (have_error) {
            door_format_server_error_detail(server_detail, sizeof server_detail, error_code,
                                            error_message.data ? &error_message : NULL);
            g_no_verdict = door_error_no_verdict(error_code, server_detail);
        }
        int rc = emit_post_delivery_failure(
            have_error
                ? server_detail
                : "response was not a well-formed success or recognised error envelope",
            argc, argv, engine_root);
        free(error_message.data);
        free(engine_root);
        return rc;
    }
}
