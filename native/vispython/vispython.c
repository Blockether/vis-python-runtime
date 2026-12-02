/*
 * vis-python: the whole native boundary between the JVM and the embedded
 * CPython interpreter. Everything the JVM may call is declared here, is
 * `extern "C"`, and speaks only integers and NUL-terminated UTF-8 bytes, never a PyObject.
 *
 * Two reasons for the narrow surface. Every function the JVM downcalls has to
 * be registered for GraalVM native-image, so a bridge that exposed CPython's
 * several-thousand-symbol C-API would be unshippable. And a PyObject crossing
 * the boundary would put reference counting on the JVM side, which is exactly
 * the bookkeeping this project exists to delete.
 *
 * Strings out are UTF-8, NUL-terminated, copied into a caller-owned buffer that
 * the caller sized: no allocation crosses the boundary, so nothing here can
 * leak into a long-lived agent session. Every entry point returns the number of
 * bytes written, or a negative VIS_PY_ERR_*; on error the buffer holds the
 * human-readable reason, so one call yields both the verdict and the message.
 */
#include <Python.h>
#if PY_VERSION_HEX == 0x030e07f0 && !defined(Py_GIL_DISABLED) && !defined(Py_DEBUG) && \
    (defined(__APPLE__) || defined(__linux__))
#define VIS_PY_STACK_DIAGNOSTICS 1
#define Py_BUILD_CORE
#include "internal/pycore_interpframe.h"
#undef Py_BUILD_CORE
#if defined(__APPLE__)
#include <mach/mach.h>
#include <mach/mach_vm.h>
#else
#include <sys/uio.h>
#include <sys/syscall.h>
#endif
#else
#define VIS_PY_STACK_DIAGNOSTICS 0
#endif
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <sys/stat.h>
#if defined(_WIN32)
#include "vispython_windows.h"
#else
#include <dirent.h>
#include <pthread.h>
#include <unistd.h>
#define VIS_PY_EXPORT
#define vis_py_file_info struct stat
#define vis_py_stat_path stat
#if defined(__linux__)
#include <dlfcn.h>
#endif
#endif

#define VIS_PY_ERR_BUFFER (-1) /* caller passed no room for a result */
#define VIS_PY_ERR_INIT   (-2) /* interpreter is not running */
#define VIS_PY_ERR_PYTHON (-3) /* Python raised; buffer holds str(exception) */

#if defined(__linux__)
#define VIS_PY_STRINGIFY_INNER(value) #value
#define VIS_PY_STRINGIFY(value) VIS_PY_STRINGIFY_INNER(value)
#define VIS_PY_LIBPYTHON "libpython" VIS_PY_STRINGIFY(PY_MAJOR_VERSION) "."                          VIS_PY_STRINGIFY(PY_MINOR_VERSION) ".so.1.0"
static void *vis_py_global_libpython = NULL;
#endif
static int vis_py_started = 0;
static int vis_py_inittab = 0;

/* When an answer does not fit, the WHOLE text is kept here for one follow-up
   fetch, per thread. Asking the caller to retry with a bigger buffer is what a
   snprintf-shaped API would do, but a retry would run the block a SECOND time,
   and a block is not idempotent - so the text waits instead of the work. */
static pthread_key_t vis_py_stash_key;
static pthread_once_t vis_py_stash_once = PTHREAD_ONCE_INIT;

static void vis_py_stash_free(void *text)
{
    free(text);
}

static void vis_py_stash_key_make(void)
{
    pthread_key_create(&vis_py_stash_key, vis_py_stash_free);
}

/* Hand the stash a copy of `s`, or clear it when `s` is NULL. A stash that
   outlived its fetch would answer some later, unrelated call. */
static void vis_py_stash(const char *s)
{
    char *kept;
    pthread_once(&vis_py_stash_once, vis_py_stash_key_make);
    kept = pthread_getspecific(vis_py_stash_key);
    free(kept);
    pthread_setspecific(vis_py_stash_key, s == NULL ? NULL : strdup(s));
}

/* Copy a NUL-terminated UTF-8 string into the caller's buffer. Returns the
   FULL byte count of the string, not counting the terminator - so a return
   value of `cap` or more says the buffer holds a truncated prefix and the
   whole text is waiting in `vispython_take_result`. */
static int vis_py_copy_out(const char *s, char *out, int cap)
{
    int n;
    if (out == NULL || cap <= 0) {
        return VIS_PY_ERR_BUFFER;
    }
    n = (int)strlen(s);
    if (n > cap - 1) {
        vis_py_stash(s);
        memcpy(out, s, (size_t)(cap - 1));
        out[cap - 1] = '\0';
        return n;
    }
    vis_py_stash(NULL);
    memcpy(out, s, (size_t)n);
    out[n] = '\0';
    return n;
}

/* Drain the raised exception into the caller's buffer. Always clears it: a
   pending exception left behind poisons the next unrelated call.

   The text is `TYPE: message`, the shape a traceback's last line has, because
   the TYPE is what a host classifies on — a `SyntaxError` has to be tellable
   from a `ValueError` once the message is a plain string. */
static int vis_py_take_error(char *out, int cap)
{
    PyObject *exc = PyErr_GetRaisedException();
    PyObject *text = NULL;
    PyObject *named = NULL;
    const char *utf8 = NULL;
    int written;

    if (exc == NULL) {
        return vis_py_copy_out("Python failed without raising", out, cap);
    }
    text = PyObject_Str(exc);
    if (text != NULL && PyUnicode_GET_LENGTH(text) == 0) {
        /* `assert x` and friends raise with no message at all; the TYPE is
           then the only thing the caller can act on, so send that alone. */
        Py_DECREF(text);
        text = PyUnicode_FromString(Py_TYPE(exc)->tp_name);
    } else if (text != NULL) {
        named = PyUnicode_FromFormat("%s: %U", Py_TYPE(exc)->tp_name, text);
        if (named != NULL) {
            Py_DECREF(text);
            text = named;
        }
    }
    utf8 = (text == NULL) ? NULL : PyUnicode_AsUTF8(text);
    written = vis_py_copy_out(utf8 == NULL ? "unprintable Python exception" : utf8, out, cap);
    Py_XDECREF(text);
    Py_DECREF(exc);
    PyErr_Clear();
    return written;
}

/* --------------------------------------------------------------------------
 * Diagnostics.
 *
 * The runtime RECORDS events; it never writes a log. It is linked into a host
 * that already has a file, a rotation and a format for lines like these, so a
 * library opening its own would be deciding all three for somebody else. The
 * host PULLS with `vispython_drain_log` and files what it gets wherever its
 * own diagnostics already go.
 *
 * Pulled, never pushed, for the reason the "Guest threads" section gives: an
 * event is recorded from a pool worker, and calling out to the host from there
 * - through one pinned JVM thread, possibly under a pool lock - is the very
 * inversion that section exists to avoid. Recording costs one small mutex of
 * its own, a `vsnprintf` into a fixed slot, and nothing else: no allocation,
 * no GIL, no upcall. That mutex is a LEAF, nothing is taken while it is held,
 * so recording under any other lock stays safe.
 *
 * The ring is bounded and overwrites its OLDEST record when nobody drains,
 * because a diagnostic buffer that grows without a reader is a leak with a good
 * excuse. 1024 records of 256 bytes is a quarter of a megabyte that never grows,
 * and enough that a host draining on its own schedule loses nothing; the host
 * that owns this one drains continuously (`Interpreter.drainTo`), off the
 * interpreter's thread, since a block may hold that thread for minutes and its
 * records are exactly the ones worth having. Drops are counted and reported at
 * the head of the next drain, so a gap in the log names itself instead of lying
 * by omission.
 *
 * NEVER a guest value. An event carries counts, durations and names the HOST
 * chose; a payload, a thunk's argument, a path a block asked for and the text
 * of an exception belong to the block. This log ends up in a file people paste
 * into bug reports.
 * ------------------------------------------------------------------------ */

#define VIS_PY_LOG_SLOTS 1024
#define VIS_PY_LOG_LINE 256

#define VIS_PY_LOG_OFF 0
#define VIS_PY_LOG_WARN 1
#define VIS_PY_LOG_INFO 2
#define VIS_PY_LOG_DEBUG 3

static const char *const vis_py_log_levels[] = {"off", "warn", "info", "debug"};

static struct {
    pthread_mutex_t lock;
    char slot[VIS_PY_LOG_SLOTS][VIS_PY_LOG_LINE];
    int head;     /* the oldest record waiting */
    int count;    /* records waiting to be drained */
    int level;    /* the quietest level still recorded; OFF records nothing */
    int mirror;   /* write each record to stderr as well */
    long dropped; /* records overwritten since a drain last said so */
} vis_py_log = {PTHREAD_MUTEX_INITIALIZER, {{0}}, 0, 0, VIS_PY_LOG_OFF, 0, 0};

/* Milliseconds on a clock that only moves forward: for MEASURING, never for
   stamping, because the wall clock may step under a long call. */
static long long vis_py_now_ms(void)
{
    struct timespec now;

    clock_gettime(CLOCK_MONOTONIC, &now);
    return (long long)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

/* The name a session is recorded under. Host-chosen, never guest text. */
static const char *vis_py_session_name(const char *module_name)
{
    return (module_name == NULL || module_name[0] == '\0') ? "__main__" : module_name;
}

/* Record one event as a JSON object; `fields` renders the pairs after the
   event name and may be NULL. The level is read without the lock on purpose: a
   racing policy change costs one record, and paying a mutex for every event
   the level would discard is the wrong trade. */
static void vis_py_record(int level, const char *event, const char *fields, ...)
{
    char body[VIS_PY_LOG_LINE];
    struct timespec now;
    va_list args;
    int slot;

    if (level > vis_py_log.level) {
        return;
    }
    body[0] = '\0';
    if (fields != NULL) {
        va_start(args, fields);
        vsnprintf(body, sizeof body, fields, args);
        va_end(args);
    }
    clock_gettime(CLOCK_REALTIME, &now);
    pthread_mutex_lock(&vis_py_log.lock);
    slot = (vis_py_log.head + vis_py_log.count) % VIS_PY_LOG_SLOTS;
    if (vis_py_log.count == VIS_PY_LOG_SLOTS) {
        vis_py_log.head = (vis_py_log.head + 1) % VIS_PY_LOG_SLOTS;
        vis_py_log.dropped++;
    } else {
        vis_py_log.count++;
    }
    snprintf(vis_py_log.slot[slot], VIS_PY_LOG_LINE,
             "{\"ts\":%lld,\"level\":\"%s\",\"event\":\"%s\"%s%s}",
             (long long)now.tv_sec * 1000 + now.tv_nsec / 1000000, vis_py_log_levels[level],
             event, body[0] == '\0' ? "" : ",", body);
    if (vis_py_log.mirror) {
        fprintf(stderr, "%s\n", vis_py_log.slot[slot]);
    }
    pthread_mutex_unlock(&vis_py_log.lock);
}
/* --------------------------------------------------------------------------
 * Guest threads.
 *
 * Concurrency in the sandbox is threads, not an event loop: `gather` hands the
 * runtime zero-argument thunks, and the ones that OVERLAP are the ones that
 * release the GIL - a host call, a socket, a subprocess, an extension doing
 * its work in C. Bytecode never overlaps, and no pool anywhere changes that.
 *
 * The pool is HERE, in C, for the one thing Python cannot do to itself: a
 * bound the guest is unable to raise. A pool in `vis_runtime` is a module
 * global a block can resize, rebind or walk straight past with
 * `threading.Thread`, while a budget checked from the audit hook counts EVERY
 * thread the interpreter has, whoever started it, and refuses the one that
 * would cross the line.
 *
 * Three numbers, all the host's through `vispython_threads`:
 *   cap     - live threads the process may have at once, guest and pool alike,
 *             shared by every session, because sessions share the interpreter.
 *             -1 is NO cap, for the process the EXTENSIONS run in: that one is
 *             trusted and unconfined, so a budget it must never reach would
 *             only cost a walk of the thread list on every start.
 *   workers - threads the pool runs. The default is how a pool for BLOCKING
 *             work is sized: 32, four wide gathers at once. These threads
 *             spend their lives waiting on the host rather than competing
 *             for a core, so counting cores would bound the wrong thing.
 *   quota   - tasks ONE `par` call may have running at once, so one session's
 *             wide `gather` cannot take the pool away from the others.
 * ------------------------------------------------------------------------ */

#define VIS_PY_WORKERS_MAX 64
#define VIS_PY_WORKERS 32
#define VIS_PY_CALLER_RUNS_MS 50
#define VIS_PY_THREAD_CAP 100
#define VIS_PY_PAR_QUOTA 8
#define VIS_PY_SESSION_NAME 128

/* A block owns one entry budget, shared with its native gather workers. The
   GIL protects the counter and references; each gather batch holds one while
   its workers spend from it. Host/bootstrap calls outside run_block do not
   spend a guest block's budget. */
#define VIS_PY_SCAN_ENTRIES 10000

typedef struct {
    Py_ssize_t remaining;
    unsigned int references;
    int noted; /* the block's output already says that its walks are partial */
} vis_py_scan_budget;

static _Thread_local vis_py_scan_budget *vis_py_scan_current = NULL;

static void vis_py_scan_release(vis_py_scan_budget *budget)
{
    if (budget != NULL && --budget->references == 0) free(budget);
}

static void vis_py_run_push(const char *session, const char *call);
static const char *vis_py_current_call(void);
static void vis_py_run_pop(void);
static const char *vis_py_current_session(void);

/* The events CPython raises when a thread starts: `threading.Thread.start()`
   and a bare `_thread.start_new_thread` alike. */
static const char *const vis_py_thread_events[] = {
    "_thread.start_new_thread", "_thread.start_joinable_thread", NULL};

static int vis_py_thread_cap = VIS_PY_THREAD_CAP;
static int vis_py_worker_setting = 0; /* 0 = size from the machine */
static int vis_py_par_quota = VIS_PY_PAR_QUOTA;

/* One `par` call's work, owned by that call until every thunk in it has
   settled. A thunk that fails leaves its siblings running and `par` raises only
   once the whole batch is done: nothing can cancel a thunk mid-call, so raising
   first let a sibling's write land AFTER the block had seen the error. An
   interrupt - a BaseException that is not an Exception - STOPS the batch
   instead, because a block being unwound must not start new work. The host's
   interrupt of the thread waiting in `par` stops it the same way, and reaches
   the threads running its thunks as well. */
typedef struct vis_py_batch vis_py_batch;

typedef struct vis_py_task {
    PyObject *thunk;
    PyObject *value;
    PyObject *error;
    vis_py_batch *batch;
    int finished;
    unsigned long runner; /* the thread running the thunk, 0 while none is */
    struct vis_py_task *next;
} vis_py_task;

struct vis_py_batch {
    PyObject *thunks; /* the sequence every thunk is borrowed from */
    vis_py_task *task;
    char session[VIS_PY_SESSION_NAME];
    const char *call; /* borrowed until all of this batch's thunks have returned */
    vis_py_scan_budget *scan_budget;
    int count;
    int done;        /* tasks finished, run or stopped */
    int outstanding; /* tasks queued or running, still touching this batch */
    int stopped;     /* interrupted: no other task of it starts */
    PyObject *interrupt; /* exception class sent by the host to the batch owner */
    unsigned long owner; /* the thread whose `par` this is */
    vis_py_batch *next;  /* the next batch a `par` still waits on */
};

/* Drop everything a batch still owns. Needs the GIL: the values and failures
   its thunks left behind are Python objects like any other. */
static void vis_py_batch_free(vis_py_batch *batch)
{
    int i;

    for (i = 0; i < batch->count; i++) {
        Py_XDECREF(batch->task[i].value);
        Py_XDECREF(batch->task[i].error);
    }
    Py_XDECREF(batch->thunks);
    Py_XDECREF(batch->interrupt);
    vis_py_scan_release(batch->scan_budget);
    free(batch->task);
    free(batch);
}

static struct {
    pthread_mutex_t lock;
    pthread_cond_t work;     /* a task was queued */
    pthread_cond_t finished; /* a task finished */
    pthread_t worker[VIS_PY_WORKERS_MAX];
    vis_py_task *head;
    vis_py_task *tail;
    vis_py_batch *batches; /* every batch a `par` still waits on */
    int running; /* workers created */
    int idle;    /* workers waiting for a task, holding no thread state */
    int started;
    int queued; /* tasks waiting for a worker to claim them */
} vis_py_pool = {PTHREAD_MUTEX_INITIALIZER,
                 PTHREAD_COND_INITIALIZER,
                 PTHREAD_COND_INITIALIZER,
                 {0},
                 NULL,
                 NULL,
                 NULL,
                 0,
                 0,
                 0,
                 0};

static pthread_key_t vis_py_worker_key;
static pthread_once_t vis_py_worker_once = PTHREAD_ONCE_INIT;

static void vis_py_worker_key_make(void)
{
    pthread_key_create(&vis_py_worker_key, NULL);
}

/* Whether THIS thread is a pool worker. A `gather` inside a `gather` child runs
   sequentially: the outer children hold the pool, so submitting to it from one
   of them is exactly how a bounded pool deadlocks. */
static int vis_py_in_worker(void)
{
    pthread_once(&vis_py_worker_once, vis_py_worker_key_make);
    return pthread_getspecific(vis_py_worker_key) != NULL;
}

/* How many workers the pool should run, never more than the cap allows. */
static int vis_py_worker_target(void)
{
    int workers = vis_py_worker_setting;

    if (workers <= 0) {
        workers = VIS_PY_WORKERS;
    }
    if (workers > VIS_PY_WORKERS_MAX) {
        workers = VIS_PY_WORKERS_MAX;
    }
    if (vis_py_thread_cap > 0 && workers > vis_py_thread_cap) {
        workers = vis_py_thread_cap;
    }
    return workers < 1 ? 1 : workers;
}

/* Threads alive in this interpreter. A thread the guest started holds a thread
   state for its whole life and so does a worker RUNNING a task; a worker
   waiting for work holds none, so it is counted by hand. Needs the GIL. */
static int vis_py_live_threads(void)
{
    PyThreadState *state;
    int live = 0;
    int idle;

    for (state = PyInterpreterState_ThreadHead(PyInterpreterState_Get()); state != NULL;
         state = PyThreadState_Next(state)) {
        live++;
    }
    pthread_mutex_lock(&vis_py_pool.lock);
    idle = vis_py_pool.idle;
    pthread_mutex_unlock(&vis_py_pool.lock);
    return live + idle;
}

/* The verdict the audit hook needs: -1, with the reason raised, when one more
   thread would cross the cap. An uncapped process pays nothing here, not even
   the walk. */
static int vis_py_thread_refused(void)
{
    char refusal[128];

    if (vis_py_thread_cap < 0 || vis_py_live_threads() < vis_py_thread_cap) {
        return 0;
    }
    snprintf(refusal, sizeof refusal,
             "the sandbox may run %d threads at once and they are all taken",
             vis_py_thread_cap);
    PyErr_SetString(PyExc_RuntimeError, refusal);
    vis_py_record(VIS_PY_LOG_WARN, "thread_refused", "\"cap\":%d", vis_py_thread_cap);
    return -1;
}

/* Whether a thunk's failure STOPS its batch. An interrupt - a BaseException
   that is not an Exception, such as KeyboardInterrupt or SystemExit - does: the
   block it landed in is being unwound. An ordinary exception leaves the
   siblings running. Needs the GIL. */
static int vis_py_stops_batch(PyObject *error)
{
    return error != NULL && !PyErr_GivenExceptionMatches(error, PyExc_Exception);
}

/* Run one claimed task on THIS thread, which holds the GIL, and record how it
   ended. A task of a stopped batch is not started at all: the interrupt that
   stops a batch is recorded holding the GIL too, so a thunk either got the
   interpreter before it or never runs. A running thunk names its thread, which
   is where the host's interrupt has to raise to stop it. */
static void vis_py_task_run(vis_py_task *task)
{
    vis_py_batch *batch = task->batch;
    vis_py_scan_budget *previous = vis_py_scan_current;
    PyObject *value = NULL;
    PyObject *error = NULL;
    int stopped;

    pthread_mutex_lock(&vis_py_pool.lock);
    stopped = batch->stopped;
    if (!stopped) {
        task->runner = PyThread_get_thread_ident();
    }
    pthread_mutex_unlock(&vis_py_pool.lock);
    if (!stopped) {
        vis_py_scan_current = batch->scan_budget;
        vis_py_run_push(batch->session, batch->call);
        value = PyObject_CallNoArgs(task->thunk);
        error = (value == NULL) ? PyErr_GetRaisedException() : NULL;
        vis_py_run_pop();
        vis_py_scan_current = previous;
        stopped = vis_py_stops_batch(error);
    }

    pthread_mutex_lock(&vis_py_pool.lock);
    task->runner = 0;
    task->value = value;
    task->error = error;
    task->finished = 1;
    if (stopped) {
        batch->stopped = 1;
    }
    batch->done++;
    batch->outstanding--;
    pthread_cond_broadcast(&vis_py_pool.finished);
    pthread_mutex_unlock(&vis_py_pool.lock);
}

static void *vis_py_worker_main(void *arg)
{
    vis_py_task *task;
    PyGILState_STATE gil;

    (void)arg;
    pthread_once(&vis_py_worker_once, vis_py_worker_key_make);
    pthread_setspecific(vis_py_worker_key, &vis_py_pool);
#if defined(__APPLE__)
    pthread_setname_np("vis-par");
#endif
    for (;;) {
        pthread_mutex_lock(&vis_py_pool.lock);
        while (vis_py_pool.head == NULL) {
            vis_py_pool.idle++;
            pthread_cond_wait(&vis_py_pool.work, &vis_py_pool.lock);
            vis_py_pool.idle--;
        }
        task = vis_py_pool.head;
        vis_py_pool.head = task->next;
        if (vis_py_pool.head == NULL) {
            vis_py_pool.tail = NULL;
        }
        vis_py_pool.queued--;
        pthread_mutex_unlock(&vis_py_pool.lock);

        /* The pool lock is never taken while WAITING for the GIL, only while
           already holding it, so a worker and a `par` cannot hold one and want
           the other. Recording the task is the last this worker does with its
           batch: the `par` that owns it frees it once the GIL comes back. */
        gil = PyGILState_Ensure();
        vis_py_task_run(task);
        PyGILState_Release(gil);
    }
}

/* Start the workers, once, when the first `par` needs them: a session that
   never gathers pays for no thread at all. Needs the GIL; answers -1 with the
   reason raised when the machine gave none. */
static int vis_py_pool_start(void)
{
    int wanted;
    int made = 0;

    pthread_mutex_lock(&vis_py_pool.lock);
    if (vis_py_pool.started) {
        pthread_mutex_unlock(&vis_py_pool.lock);
        return 0;
    }
    wanted = vis_py_worker_target();
    while (made < wanted &&
           pthread_create(&vis_py_pool.worker[made], NULL, vis_py_worker_main, NULL) == 0) {
        made++;
    }
    vis_py_pool.running = made;
    vis_py_pool.started = made > 0;
    pthread_mutex_unlock(&vis_py_pool.lock);
    vis_py_record(VIS_PY_LOG_INFO, "pool_start", "\"workers\":%d", made);
    if (made == 0) {
        PyErr_SetString(PyExc_RuntimeError, "no worker thread could be started");
        return -1;
    }
    return 0;
}

/* --------------------------------------------------------------------------
 * Confinement.
 *
 * CPython opens files with the process's credentials, so an audit hook (PEP 578)
 * enforces the sandbox before the interpreter starts. Guest code cannot remove
 * the hook, so every filesystem path reaches this boundary.
 *
 * The policy is C state the HOST sets over the ABI and the guest cannot reach:
 * two lists of canonical roots, one readable and one writable — a writable root
 * is readable too. No roots means unconfined, which is what a checkout's own
 * suite runs as until a test asks to be confined.
 * ------------------------------------------------------------------------ */

#define VIS_PY_MAX_ROOTS 64

typedef struct {
    char *item[VIS_PY_MAX_ROOTS];
    int count;
} vis_py_roots;

static vis_py_roots vis_py_read_roots;
static vis_py_roots vis_py_write_roots;
static int vis_py_confined = 0;

/* What the policy STORES - the two root lists and the two refusal sentences -
   is read and written under this lock. The policy is set by the HOST, on
   whatever thread the host runs on, and read by the audit hook, on whatever
   thread the guest runs on: without the lock a host replacing a policy frees the
   very strings a hook is comparing, and a `strcmp` against a freed root is
   exactly the crash that got reported (macOS arm64, two sessions confining at
   once).

   The two FLAGS - confined and network - are read unlocked on the hook's first
   line, which runs for every audited event in the process and is meant to cost a
   load and a branch. A word-sized flag cannot tear, so an unlocked read answers
   either the policy before a swap or the policy after it, and the hook holds the
   lock for the comparison that actually reads memory the swap frees.

   The lock is never held across a call into Python. A hook already holds the GIL
   when it takes this lock, so a host that took the lock and then reached for the
   GIL would close a cycle; `vispython_confine` therefore builds the whole next
   policy - interpreter roots and all - into locals FIRST and only then takes the
   lock to swap it in. Lock order is GIL, then this. */
static pthread_mutex_t vis_py_policy_lock = PTHREAD_MUTEX_INITIALIZER;

/* Whether the guest may reach the network AT ALL. This is a CAPABILITY, not part
   of confinement: a session whose host granted no egress must not resolve a name
   or dial an address, and that is a different question from which directories it
   may read. WHICH hosts a session with egress may reach is decided by the host's
   proxy, which sees the request; a guard written in Python is advice the block it
   guards can rebind. */
static int vis_py_net_allowed = 1;

/* Where CPython writes the bytecode it compiles, set at startup and remembered
   here so confinement can keep it writable. The artifact ships no `__pycache__`
   - bytecode is per-machine cache, not artifact weight - so the interpreter
   compiles what it imports and puts it under this prefix instead of next to a
   source file it must not touch. */
static char vis_py_pycache_prefix[PATH_MAX];

/* The sentence a confined guest reads when it reaches for a process. A host
   that already words this its own way sets it over `vispython_confine` and so
   keeps wording it once; the library answers with its own when none is given. */
static char vis_py_process_refusal[512];

#define VIS_PY_PROCESS_REFUSAL \
    "vis sandbox: starting a process is refused here - every process this " \
    "product runs is started by the host"

#define VIS_PY_NATIVE_REFUSAL \
    "vis sandbox: reaching a native symbol through ctypes is refused here - an " \
    "extension module the interpreter imports is native code the host chose, " \
    "and this is not"

#define VIS_PY_NETWORK_REFUSAL \
    "vis sandbox: the network is off for this session - no address can be " \
    "resolved and no connection opened from here"

/* The sentence a guest reads when it reaches for a network it was not given,
   worded by the host for the same reason the process refusal is. */
static char vis_py_network_refusal[512];

static void vis_py_roots_clear(vis_py_roots *roots)
{
    int i;
    for (i = 0; i < roots->count; i++) {
        free(roots->item[i]);
        roots->item[i] = NULL;
    }
    roots->count = 0;
}

/* Resolve `path` to an absolute, symlink-free path even when it does not exist
   yet: `realpath` answers only for what is already there, so the deepest
   existing ancestor is resolved and the missing tail appended. Lexical
   normalization alone would let a symlink INSIDE a root point anywhere. */
static int vis_py_canonical(const char *path, char *out, size_t cap)
{
#if defined(_WIN32)
    return vis_py_win_canonical(path, out, cap);
#else
    char work[PATH_MAX];
    char tail[PATH_MAX];
    char resolved[PATH_MAX];
    size_t tail_len = 0;
    int written;

    if (path == NULL || path[0] == '\0') {
        return 0;
    }
    if (path[0] == '/') {
        if (strlen(path) >= sizeof work) {
            return 0;
        }
        strcpy(work, path);
    } else {
        char cwd[PATH_MAX];
        if (getcwd(cwd, sizeof cwd) == NULL) {
            return 0;
        }
        if (snprintf(work, sizeof work, "%s/%s", cwd, path) >= (int)sizeof work) {
            return 0;
        }
    }
    tail[0] = '\0';
    for (;;) {
        char *slash;
        size_t piece_len;

        if (realpath(work, resolved) != NULL) {
            break;
        }
        slash = strrchr(work, '/');
        if (slash == NULL) {
            return 0;
        }
        piece_len = strlen(slash + 1);
        if (piece_len + tail_len + 2 >= sizeof tail) {
            return 0;
        }
        if (tail_len == 0) {
            memmove(tail, slash + 1, piece_len + 1);
        } else {
            memmove(tail + piece_len + 1, tail, tail_len + 1);
            memcpy(tail, slash + 1, piece_len);
            tail[piece_len] = '/';
        }
        tail_len = strlen(tail);
        if (slash == work) {
            /* the parent is the filesystem root, which always resolves */
            if (realpath("/", resolved) == NULL) {
                return 0;
            }
            break;
        }
        *slash = '\0';
    }
    if (tail_len == 0) {
        if (strlen(resolved) >= cap) {
            return 0;
        }
        strcpy(out, resolved);
        return 1;
    }
    written = snprintf(out, cap, "%s%s%s", resolved, resolved[1] == '\0' ? "" : "/", tail);
    return (written > 0 && (size_t)written < cap) ? 1 : 0;
#endif
}

/* Whether `path`, already canonical, is one of `roots` or lives under one. */
static int vis_py_under(const char *path, const vis_py_roots *roots)
{
    int i;
    for (i = 0; i < roots->count; i++) {
        const char *root = roots->item[i];
        size_t n = strlen(root);
        if (strncmp(path, root, n) != 0) {
            continue;
        }
        if (path[n] == '\0' || path[n] == '/' || (n > 0 && root[n - 1] == '/')) {
            return 1;
        }
    }
    return 0;
}

/* Add one root, canonicalized. A path that will not resolve is DROPPED rather
   than trusted: a root nobody can resolve would otherwise widen the policy by
   accident. */
static void vis_py_roots_add(vis_py_roots *roots, const char *path)
{
    char canon[PATH_MAX];
    char *kept;
    int i;

    if (path == NULL || path[0] == '\0' || roots->count >= VIS_PY_MAX_ROOTS) {
        return;
    }
    if (!vis_py_canonical(path, canon, sizeof canon)) {
        return;
    }
    for (i = 0; i < roots->count; i++) {
        if (strcmp(roots->item[i], canon) == 0) {
            return;
        }
    }
    kept = strdup(canon);
    if (kept != NULL) {
        roots->item[roots->count++] = kept;
    }
}

/* Replace `roots` with the newline-separated `spec`. */
static void vis_py_roots_set(vis_py_roots *roots, const char *spec)
{
    vis_py_roots_clear(roots);
    while (spec != NULL && *spec != '\0' && roots->count < VIS_PY_MAX_ROOTS) {
        const char *end = strchr(spec, '\n');
        size_t n = (end == NULL) ? strlen(spec) : (size_t)(end - spec);
        if (n > 0 && n < PATH_MAX) {
            char one[PATH_MAX];
            memcpy(one, spec, n);
            one[n] = '\0';
            vis_py_roots_add(roots, one);
        }
        if (end == NULL) {
            break;
        }
        spec = end + 1;
    }
}

/* The path an audit argument names, or 0 when it names none: a descriptor is an
   int, a mode is an int, and `os.utime`'s times are a tuple. */
static int vis_py_arg_path(PyObject *arg, char *out, size_t cap)
{
    PyObject *fspath;
    const char *utf8;

    if (arg == NULL || arg == Py_None || PyLong_Check(arg) || PyBool_Check(arg)) {
        return 0;
    }
    fspath = PyOS_FSPath(arg);
    if (fspath == NULL) {
        PyErr_Clear();
        return 0;
    }
    utf8 = PyBytes_Check(fspath) ? PyBytes_AsString(fspath) : PyUnicode_AsUTF8(fspath);
    if (utf8 == NULL || strlen(utf8) >= cap) {
        PyErr_Clear();
        Py_DECREF(fspath);
        return -1;
    }
    strcpy(out, utf8);
    Py_DECREF(fspath);
    return 1;
}

static int vis_py_refuse(const char *event, const char *path, int writing)
{
    PyErr_Format(PyExc_PermissionError,
                 "vis sandbox: %s of %s is outside the %s roots",
                 event, path, writing ? "writable" : "readable");
    vis_py_record(VIS_PY_LOG_WARN, "confine_refused", "\"op\":\"%s\",\"writing\":%d", event,
                  writing);
    return -1;
}

/* Check ONE argument. A path that cannot be canonicalized is refused, because
   an unresolvable path is exactly what an escape attempt looks like. */
static int vis_py_check(const char *event, PyObject *arg, int writing)
{
    char raw[PATH_MAX];
    char canon[PATH_MAX];
    int allowed;
    int path_status;

    path_status = vis_py_arg_path(arg, raw, sizeof raw);
    if (path_status == 0) return 0;
    if (path_status < 0) return vis_py_refuse(event, "<invalid path>", writing);
    if (!vis_py_canonical(raw, canon, sizeof canon)) {
        return vis_py_refuse(event, raw, writing);
    }
    /* Both lists are read in ONE hold: a host swapping the policy between the two
       questions could otherwise answer them from different policies. Refusing
       happens after the unlock, because `vis_py_refuse` raises in Python. */
    pthread_mutex_lock(&vis_py_policy_lock);
    allowed = vis_py_under(canon, &vis_py_write_roots)
              || (!writing && vis_py_under(canon, &vis_py_read_roots));
    pthread_mutex_unlock(&vis_py_policy_lock);
    if (!allowed) {
        return vis_py_refuse(event, canon, writing);
    }
    return 0;
}

/* Whether an `open` event is opening for WRITING. `builtins.open` reports its
   mode string and `os.open` reports None plus the raw flags, so both are read:
   the flags are the truth, the mode is what a reader recognizes. */
static int vis_py_open_writes(PyObject *mode, PyObject *flags)
{
    const char *text;

    if (mode != NULL && PyUnicode_Check(mode)) {
        text = PyUnicode_AsUTF8(mode);
        if (text == NULL) {
            PyErr_Clear();
        } else if (strpbrk(text, "wax+") != NULL) {
            return 1;
        }
    }
    if (flags != NULL && PyLong_Check(flags)) {
        long bits = PyLong_AsLong(flags);
        if (bits == -1 && PyErr_Occurred()) {
            PyErr_Clear();
            return 1;
        }
        if ((bits & (O_WRONLY | O_RDWR | O_CREAT | O_TRUNC | O_APPEND)) != 0) {
            return 1;
        }
    }
    return 0;
}

static const char *const vis_py_write_events[] = {
    "os.chmod",  "os.chown",  "os.link",           "os.mkdir",         "os.remove",
    "os.removexattr", "os.rename", "os.rmdir",     "os.setxattr",      "os.symlink",
    "os.truncate", "os.utime", "shutil.copyfile",  "shutil.copymode",  "shutil.copystat",
    "shutil.move", "shutil.rmtree", "shutil.unpack_archive", NULL};

static const char *const vis_py_read_events[] = {
    "os.chdir", "os.getxattr", "os.listdir", "os.scandir",
    "glob.glob", "pathlib.Path.glob", NULL};

/* The process surface. CPython raises these events itself, so refusing them
   here needs no Python module replaced and survives a block that rebinds one:
   `subprocess.run`, `subprocess.check_output` and `os.popen` all reach
   `subprocess.Popen`, and `os.system` is its own event. */
static const char *const vis_py_process_events[] = {
    "os.system", "os.exec",     "os.fork",         "os.forkpty", "os.posix_spawn",
    "os.spawn",  "os.startfile", "subprocess.Popen", "pty.spawn",  NULL};

/* Native code the host did NOT choose. Opening a library is left alone,
   because `import ctypes` opens one itself and a package that merely imports
   ctypes has to keep working; what is refused is reaching a SYMBOL, which is
   the step that turns a handle into a call into libc. An extension module the
   interpreter imports from its own tree raises none of these, so a real wheel
   is unaffected. */
static const char *const vis_py_native_events[] = {
    "ctypes.dlsym", "ctypes.dlsym/handle", "ctypes.call_function", NULL};

/* Every audited step from "make a socket" to "send a datagram". Refusing the
   lookups as well as the dial is deliberate: a session with no egress should not
   learn an address either, and `socket.__new__` is what makes a raw socket
   refusable before it has an address at all. */
static const char *const vis_py_network_events[] = {
    "socket.__new__",       "socket.bind",         "socket.connect",
    "socket.getaddrinfo",   "socket.gethostbyname", "socket.gethostbyaddr",
    "socket.sendto",        NULL};

/* The refusal sentence to raise: the host's wording when it set one, else the
   library's. Copied out under the policy lock, because the host may be rewording
   it on another thread while this hook reads it. */
static void vis_py_refusal(const char *chosen, const char *fallback, char *out, size_t cap)
{
    pthread_mutex_lock(&vis_py_policy_lock);
    snprintf(out, cap, "%s", chosen[0] != '\0' ? chosen : fallback);
    pthread_mutex_unlock(&vis_py_policy_lock);
}

static int vis_py_event_in(const char *event, const char *const *events)
{
    int i;
    for (i = 0; events[i] != NULL; i++) {
        if (strcmp(event, events[i]) == 0) {
            return 1;
        }
    }
    return 0;
}

/* The hook itself. Runs for EVERY audited event in the process, so the
   unconfined answer is the first line and costs a load and a branch. */
static int vis_py_audit(const char *event, PyObject *args, void *userdata)
{
    Py_ssize_t count;
    Py_ssize_t i;
    int writing;
    char refusal[512];

    (void)userdata;
    /* The thread budget is not part of confinement - it bounds the PROCESS - so
       it answers whether a filesystem policy is in force or not. */
    if (event != NULL && vis_py_event_in(event, vis_py_thread_events)) {
        return vis_py_thread_refused();
    }
    /* Network is the process's capability too, so like the thread budget it is
       answered whether a filesystem policy is in force or not. */
    if (event != NULL && !vis_py_net_allowed && vis_py_event_in(event, vis_py_network_events)) {
        vis_py_refusal(vis_py_network_refusal, VIS_PY_NETWORK_REFUSAL, refusal, sizeof refusal);
        PyErr_SetString(PyExc_PermissionError, refusal);
        return -1;
    }
    if (!vis_py_confined || event == NULL || args == NULL || !PyTuple_Check(args)) {
        return 0;
    }
#if defined(_WIN32)
    if (strncmp(event, "_winapi.", 8) == 0 || strncmp(event, "winreg.", 7) == 0) {
        PyErr_SetString(PyExc_PermissionError,
                        "vis sandbox: direct Windows handles and registry access are refused");
        return -1;
    }
#endif
    if (vis_py_event_in(event, vis_py_process_events)) {
        vis_py_refusal(vis_py_process_refusal, VIS_PY_PROCESS_REFUSAL, refusal, sizeof refusal);
        PyErr_SetString(PyExc_RuntimeError, refusal);
        return -1;
    }
    if (vis_py_event_in(event, vis_py_native_events)) {
        PyErr_SetString(PyExc_RuntimeError, VIS_PY_NATIVE_REFUSAL);
        return -1;
    }
    count = PyTuple_GET_SIZE(args);
    if (count < 1) {
        return 0;
    }
    if (strcmp(event, "open") == 0) {
        writing = vis_py_open_writes(count > 1 ? PyTuple_GET_ITEM(args, 1) : NULL,
                                     count > 2 ? PyTuple_GET_ITEM(args, 2) : NULL);
        return vis_py_check(event, PyTuple_GET_ITEM(args, 0), writing);
    }
    writing = vis_py_event_in(event, vis_py_write_events);
    if (!writing && !vis_py_event_in(event, vis_py_read_events)) {
        return 0;
    }
    for (i = 0; i < count; i++) {
        if (vis_py_check(event, PyTuple_GET_ITEM(args, i), writing) != 0) {
            return -1;
        }
    }
    return 0;
}

/* --------------------------------------------------------------------------
 * Directory traversal. Audit events see only the opening of a directory, not
 * its entries. Guard the native iterator slot AND its explicit __next__
 * descriptor, so pathlib, glob, walk and cached aliases all spend the same
 * budget. A spent budget ends each directory as if it had no more entries, so
 * a walker returns what it found; one note in the block output says so.
 * ------------------------------------------------------------------------ */

static iternextfunc vis_py_scandir_original_next;
typedef PyObject *(*vis_py_fastcall)(PyObject *, PyObject *const *, Py_ssize_t, PyObject *);
static vis_py_fastcall vis_py_scandir_original;
static vis_py_fastcall vis_py_listdir_original;
static PyMethodDef vis_py_listdir_guard_def;

/* The budget stops runaway searches before the watchdog. Bulk file operations
   are not searches (Vis #362): entries that shutil (rmtree, copytree, move)
   or pytest enumerate do not spend it, at any depth of the current stack. */
static int vis_py_scan_exempt_module(PyObject *name)
{
    const char *text;

    if (!PyUnicode_Check(name)) return 0;
    text = PyUnicode_AsUTF8(name);
    if (text == NULL) {
        PyErr_Clear();
        return 0;
    }
    return strcmp(text, "shutil") == 0 || strcmp(text, "pytest") == 0 ||
           strcmp(text, "_pytest") == 0 || strncmp(text, "_pytest.", 8) == 0;
}

static int vis_py_scan_exempt(void)
{
    PyFrameObject *frame = PyThreadState_GetFrame(PyThreadState_Get());
    int exempt = 0;

    while (frame != NULL && !exempt) {
        PyObject *globals = PyFrame_GetGlobals(frame), *name = NULL;
        PyFrameObject *back;

        if (globals != NULL && PyDict_Check(globals)) {
            if (PyDict_GetItemStringRef(globals, "__name__", &name) < 0) PyErr_Clear();
            if (name != NULL) exempt = vis_py_scan_exempt_module(name);
        }
        Py_XDECREF(name);
        Py_XDECREF(globals);
        back = PyFrame_GetBack(frame);
        Py_DECREF(frame);
        frame = back;
    }
    Py_XDECREF(frame);
    return exempt;
}

static PyObject *vis_py_scandir_next(PyObject *iterator)
{
    PyObject *entry = vis_py_scandir_original_next(iterator);
    PyObject *path, *closed;

    /* Fetch once past the budget to distinguish exhaustion from an exactly
       full scan. Never return that entry or count matches instead of visits. */
    if (entry == NULL || vis_py_scan_current == NULL || vis_py_scan_exempt()) return entry;
    if (vis_py_scan_current->remaining > 0) {
        vis_py_scan_current->remaining--;
        return entry;
    }
    path = PyObject_GetAttrString(entry, "path");
    Py_DECREF(entry);
    closed = PyObject_CallMethod(iterator, "close", NULL);
    Py_XDECREF(closed);
    PyErr_Clear();
    if (!vis_py_scan_current->noted) {
        vis_py_scan_current->noted = 1;
        if (path != NULL) {
            PySys_FormatStdout("\n[vis] Directory walks stopped after %d entries in this block, "
                               "at the directory that contains %R. The results are partial: "
                               "narrow the path or use grep.\n",
                               VIS_PY_SCAN_ENTRIES, path);
        } else {
            PySys_FormatStdout("\n[vis] Directory walks stopped after %d entries in this block. "
                               "The results are partial: narrow the path or use grep.\n",
                               VIS_PY_SCAN_ENTRIES);
        }
        PyErr_Clear();
    }
    Py_XDECREF(path);
    return NULL;
}

/* listdir is eager. Use the same native scandir primitive while a block is
   active rather than allocating an unbounded list before checking its size.
   Keep CPython's original implementation for host/bootstrap calls. */
static PyObject *vis_py_listdir(PyObject *self, PyObject *const *args,
                               Py_ssize_t nargs, PyObject *kwnames)
{
    PyObject *path = Py_None, *iterator, *entries, *entry, *name, *closed, *error;
    Py_ssize_t keywords = kwnames == NULL ? 0 : PyTuple_GET_SIZE(kwnames);

    if (vis_py_scan_current == NULL || nargs + keywords > 1 ||
        (keywords == 1 && PyUnicode_CompareWithASCIIString(
            PyTuple_GET_ITEM(kwnames, 0), "path") != 0)) {
        return vis_py_listdir_original(self, args, nargs, kwnames);
    }
    if (nargs + keywords == 1) path = args[0];
    if (PySys_Audit("os.listdir", "O", path) < 0) return NULL;
    iterator = vis_py_scandir_original(self, args, nargs, kwnames);
    if (iterator == NULL) return NULL;
    entries = PyList_New(0);
    if (entries != NULL) {
        while ((entry = vis_py_scandir_next(iterator)) != NULL) {
            name = PyObject_GetAttrString(entry, "name");
            Py_DECREF(entry);
            if (name == NULL) break;
            int status = PyList_Append(entries, name);
            Py_DECREF(name);
            if (status < 0) break;
        }
    }
    error = PyErr_GetRaisedException();
    closed = PyObject_CallMethod(iterator, "close", NULL);
    Py_XDECREF(closed);
    Py_DECREF(iterator);
    if (error != NULL) PyErr_SetRaisedException(error);
    if (PyErr_Occurred()) Py_CLEAR(entries);
    return entries;
}

/* Install before accepting guest code. No CPython-private iterator layout is
   assumed; reject an unexpected callable/slot ABI instead of running unguarded. */
static int vis_py_install_scan_guard(const char *home)
{
    PyObject *module = NULL, *scandir = NULL, *listdir = NULL;
    PyObject *iterator = NULL, *path = NULL, *descriptor, *closed;
    PyTypeObject *type;
    int status = -1;

#if defined(_WIN32)
    module = PyImport_ImportModule("nt");
#else
    module = PyImport_ImportModule("posix");
#endif
    if (module == NULL) goto done;
    scandir = PyObject_GetAttrString(module, "scandir");
    listdir = PyObject_GetAttrString(module, "listdir");
    if (scandir == NULL || listdir == NULL) goto done;
    if (!PyCFunction_Check(scandir) || !PyCFunction_Check(listdir) ||
        PyCFunction_GET_FLAGS(scandir) != (METH_FASTCALL | METH_KEYWORDS) ||
        PyCFunction_GET_FLAGS(listdir) != (METH_FASTCALL | METH_KEYWORDS)) {
        PyErr_SetString(PyExc_RuntimeError, "unexpected directory enumeration ABI");
        goto done;
    }
    path = PyUnicode_DecodeFSDefault(home != NULL && home[0] != '\0' ? home : ".");
    if (path == NULL) goto done;
    iterator = PyObject_CallOneArg(scandir, path);
    if (iterator == NULL) goto done;
    type = Py_TYPE(iterator);
    descriptor = PyDict_GetItemString(type->tp_dict, "__next__");
    if (type->tp_iternext == NULL || descriptor == NULL ||
        Py_TYPE(descriptor) != &PyWrapperDescr_Type || PyDescr_TYPE(descriptor) != type ||
        ((PyWrapperDescrObject *)descriptor)->d_wrapped != (void *)type->tp_iternext) {
        PyErr_SetString(PyExc_RuntimeError, "unexpected directory iterator ABI");
        goto done;
    }
    closed = PyObject_CallMethod(iterator, "close", NULL);
    if (closed == NULL) goto done;
    Py_DECREF(closed);
    vis_py_scandir_original_next = type->tp_iternext;
    ((PyWrapperDescrObject *)descriptor)->d_wrapped = (void *)vis_py_scandir_next;
    type->tp_iternext = vis_py_scandir_next;
    PyType_Modified(type);
    vis_py_scandir_original = (vis_py_fastcall)(void (*)(void))PyCFunction_GET_FUNCTION(scandir);
    vis_py_listdir_original = (vis_py_fastcall)(void (*)(void))PyCFunction_GET_FUNCTION(listdir);
    vis_py_listdir_guard_def = *((PyCFunctionObject *)listdir)->m_ml;
    vis_py_listdir_guard_def.ml_meth = (PyCFunction)(void (*)(void))vis_py_listdir;
    ((PyCFunctionObject *)listdir)->m_ml = &vis_py_listdir_guard_def;
    status = 0;
done:
    Py_XDECREF(iterator);
    Py_XDECREF(path);
    Py_XDECREF(listdir);
    Py_XDECREF(scandir);
    Py_XDECREF(module);
    return status;
}

#if defined(_WIN32)
/* CPython's WindowsConsoleIO bypasses the open audit event. Guard both type
   construction and the existing __init__ descriptor, including cached bound
   wrappers. Never expose the original initializer to Python. */
static initproc vis_py_windows_console_original_init;
static const char *vis_py_windows_console_guard_error;

static int vis_py_windows_console_init(PyObject *self, PyObject *args, PyObject *kwargs)
{
    if (vis_py_confined) {
        PyErr_SetString(PyExc_PermissionError, "vis sandbox: Windows console access is forbidden");
        return -1;
    }
    return vis_py_windows_console_original_init(self, args, kwargs);
}

/* Called with the GIL held, before the runtime accepts guest code. Site
   customization must not have created subclasses with a copied, unguarded slot. */
static const char *vis_py_install_windows_console_guard(void)
{
    PyObject *module;
    PyObject *object;
    PyObject *descriptor;
    PyObject *subclasses;
    PyTypeObject *type;

    module = PyImport_ImportModule("_io");
    if (module == NULL) {
        return "Windows console guard could not import _io";
    }
    object = PyObject_GetAttrString(module, "_WindowsConsoleIO");
    Py_DECREF(module);
    if (object == NULL) {
        return "Windows console guard could not find _WindowsConsoleIO";
    }
    type = (PyTypeObject *)object;
    if (!PyType_Check(object) || strcmp(type->tp_name, "_io._WindowsConsoleIO") != 0 ||
        !(type->tp_flags & Py_TPFLAGS_IMMUTABLETYPE) || type->tp_init == NULL) {
        Py_DECREF(object);
        return "Windows console guard found an unexpected console type";
    }
    descriptor = PyDict_GetItemString(type->tp_dict, "__init__");
    if (descriptor == NULL || Py_TYPE(descriptor) != &PyWrapperDescr_Type ||
        PyDescr_TYPE(descriptor) != type ||
        ((PyWrapperDescrObject *)descriptor)->d_wrapped != (void *)type->tp_init) {
        Py_DECREF(object);
        return "Windows console guard found an unexpected initializer";
    }
    subclasses = PyObject_CallMethod(object, "__subclasses__", NULL);
    if (subclasses == NULL || !PyList_Check(subclasses) || PyList_GET_SIZE(subclasses) != 0) {
        Py_XDECREF(subclasses);
        Py_DECREF(object);
        return "Windows console guard refuses pre-existing console subclasses";
    }
    Py_DECREF(subclasses);
    vis_py_windows_console_original_init = type->tp_init;
    ((PyWrapperDescrObject *)descriptor)->d_wrapped = (void *)vis_py_windows_console_init;
    type->tp_init = vis_py_windows_console_init;
    PyType_Modified(type);
    Py_DECREF(object);
    return NULL;
}
#endif

/* --------------------------------------------------------------------------
 * Host callables.
 *
 * A sandbox tool such as `grep` is host code exposed through one registered
 * function pointer and one builtin module. The guest sees an ordinary Python
 * callable; only JSON text crosses the boundary.
 *
 * The pointer is invoked as
 * `int (*)(const char *name, const char *payload, char *out, int cap)` and
 * answers the byte length its reply NEEDS: it writes the reply NUL-terminated
 * when that fits and writes nothing when it does not, so an answer larger than
 * the buffer costs one retry instead of an allocation crossing the boundary.
 * A negative return is a failure whose reason the host left in the buffer, and
 * that text becomes the Python exception.
 *
 * Only text crosses. What the payload and the reply MEAN is the runtime's
 * (`vis_runtime.install_tool` encodes JSON), never this file's: a boundary that
 * knows a dialect has to be changed whenever the dialect grows a case.
 *
 * The GIL is RELEASED around a host call. It is blocking work in another
 * language, and holding the lock would stop every other guest thread for as
 * long as the host takes.
 * ------------------------------------------------------------------------ */

#define VIS_PY_HOST_BUFFER 65536

/* A NULL output buffer tells the host to discard an abandoned reply. */
typedef int (*vis_py_host_fn)(const char *session, const char *call, const char *name, const char *payload,
                              char *out, int cap);

typedef struct {
    vis_py_host_fn call;
    int discard_reply;
} vis_py_host_binding;

static pthread_mutex_t vis_py_host_lock = PTHREAD_MUTEX_INITIALIZER;
static vis_py_host_binding vis_py_host = {NULL, 0};

/* --------------------------------------------------------------------------
 * WHO IS CALLING.
 *
 * The host binds a tool PER SESSION, so every upcall has to say whose it is -
 * and the guest must not be the one saying it. Two answers were tried and one
 * of them is measurably wrong, so both are written down here.
 *
 * NOT the envelope: `vis_runtime.host_call` is an ordinary function and the
 * session in its payload is JSON the GUEST writes. A block that named a
 * neighbouring session was served the neighbour's tools - three lines, and a
 * confined block read through them a file its own policy had refused it.
 *
 * NOT the calling frame either, which is the subtler one. A session is a module
 * in `sys.modules`, so ANY session can take another's globals dict and
 * `exec(code, dict)` into it: the running frame then belongs to the victim, and
 * an identity taken from frames answers with the victim. Measured, same three
 * lines, against the frame-walking version of this file.
 *
 * What cannot be forged is what the RUNTIME is executing. The host asks this
 * library to run code in a named session; that name is pushed here for the
 * duration of the call and popped after it, per thread, and a host call reads
 * the top of that stack. `exec` into a foreign dict does not change what the
 * runtime was asked to run, so the block stays the block. Nesting is ordinary:
 * a block calls a tool, the host runs an extension's Python inside that call,
 * and the extension's own upcalls see the extension until it returns.
 *
 * A thread the GUEST started has an empty stack and is attributed to nobody,
 * which the host answers as a refusal rather than a guess.
 * ------------------------------------------------------------------------ */

#define VIS_PY_RUN_DEPTH 32
#define VIS_PY_TRUSTED_MAX 64

typedef struct {
    char name[VIS_PY_SESSION_NAME];
    const char *call;
} vis_py_run_entry;

static _Thread_local vis_py_run_entry vis_py_run_stack[VIS_PY_RUN_DEPTH];
static _Thread_local int vis_py_run_depth = 0;

/* The sessions the HOST marked trusted: extension code, which is the user's own
   and runs at the host's trust level. Only `vispython_trust` writes this, and
   only the host can call it - it is not reachable from Python at all. */
static char vis_py_trusted[VIS_PY_TRUSTED_MAX][VIS_PY_SESSION_NAME];
static pthread_mutex_t vis_py_trust_lock = PTHREAD_MUTEX_INITIALIZER;

static void vis_py_run_push(const char *session, const char *call)
{
    if (vis_py_run_depth >= VIS_PY_RUN_DEPTH) {
        vis_py_run_depth++; /* counted, so the pop stays balanced */
        return;
    }
    snprintf(vis_py_run_stack[vis_py_run_depth].name, VIS_PY_SESSION_NAME, "%s",
             session == NULL ? "" : session);
    vis_py_run_stack[vis_py_run_depth].call = call;
    vis_py_run_depth++;
}

static void vis_py_run_pop(void)
{
    if (vis_py_run_depth > 0) {
        vis_py_run_depth--;
    }
}

/* The session this thread is running code for, or NULL for a thread the runtime
   was never asked to run anything on. */
static const char *vis_py_current_session(void)
{
    int top = vis_py_run_depth - 1;

    if (top < 0 || top >= VIS_PY_RUN_DEPTH) {
        return NULL;
    }
    return vis_py_run_stack[top].name[0] == '\0' ? NULL : vis_py_run_stack[top].name;
}

static const char *vis_py_current_call(void)
{
    int top = vis_py_run_depth - 1;
    return top >= 0 && top < VIS_PY_RUN_DEPTH ? vis_py_run_stack[top].call : NULL;
}

static int vis_py_session_trusted(const char *session)
{
    int trusted = 0;
    int i;

    if (session == NULL || session[0] == '\0') {
        return 0;
    }
    pthread_mutex_lock(&vis_py_trust_lock);
    for (i = 0; i < VIS_PY_TRUSTED_MAX; i++) {
        if (strcmp(vis_py_trusted[i], session) == 0) {
            trusted = 1;
            break;
        }
    }
    pthread_mutex_unlock(&vis_py_trust_lock);
    return trusted;
}

/* An interrupted callback can return an error from the host. Deliver the
   pending interrupt HERE, before the reply becomes a Python RuntimeError.
   Otherwise Python starts unwinding for the wrong exception, then the async
   exception can land inside the caller's except or finally suite. */
static int vis_py_raise_callback_interrupt(PyThreadState *state)
{
    PyObject *exception = state->async_exc;

    if (exception == NULL) {
        return 0;
    }
    Py_INCREF(exception);
    PyThreadState_SetAsyncExc(PyThread_get_thread_ident(), NULL);
    PyErr_SetNone(exception);
    Py_DECREF(exception);
    return 1;
}

/* `_vis_host.call(name, payload)` -> the host's reply as `str`. */
static PyObject *vis_py_host_call(PyObject *self, PyObject *args)
{
    const char *name = NULL;
    const char *payload = NULL;
    const char *session = NULL;
    const char *call;
    vis_py_host_binding binding;
    vis_py_host_fn host;
    PyThreadState *save;
    char *buffer;
    char *grown;
    PyObject *answer;
    int cap = VIS_PY_HOST_BUFFER;
    int needed;

    (void)self;
    if (!PyArg_ParseTuple(args, "ss", &name, &payload)) {
        return NULL;
    }
    pthread_mutex_lock(&vis_py_host_lock);
    binding = vis_py_host;
    pthread_mutex_unlock(&vis_py_host_lock);
    host = binding.call;
    if (host == NULL) {
        PyErr_SetString(PyExc_RuntimeError, "no host is bound to this interpreter");
        return NULL;
    }
    buffer = (char *)malloc((size_t)cap);
    if (buffer == NULL) {
        return PyErr_NoMemory();
    }
    session = vis_py_current_session();
    if (session == NULL) {
        session = "";
    }
    call = vis_py_current_call();
    if (call == NULL) {
        call = "";
    }
    save = PyEval_SaveThread();
    needed = host(session, call, name, payload, buffer, cap);
    PyEval_RestoreThread(save);
    if (vis_py_raise_callback_interrupt(save)) {
        goto abort_reply;
    }
    if (needed >= cap) {
        grown = needed == INT_MAX ? NULL : (char *)realloc(buffer, (size_t)needed + 1);
        if (grown == NULL) {
            PyErr_NoMemory();
            goto abort_reply;
        }
        buffer = grown;
        cap = needed + 1;
        save = PyEval_SaveThread();
        needed = host(session, call, name, payload, buffer, cap);
        PyEval_RestoreThread(save);
        if (vis_py_raise_callback_interrupt(save)) {
            goto abort_reply;
        }
        if (needed >= cap) {
            PyErr_SetString(PyExc_RuntimeError, "host reply grew between calls");
            goto abort_reply;
        }
    }
    if (needed < 0) {
        buffer[cap - 1] = '\0';
        PyErr_SetString(PyExc_RuntimeError, buffer[0] == '\0' ? "host call failed" : buffer);
        free(buffer);
        return NULL;
    }
    answer = PyUnicode_FromStringAndSize(buffer, (Py_ssize_t)needed);
    free(buffer);
    return answer;

abort_reply:
    if (binding.discard_reply && needed >= cap) {
        /* Java cached a reply for a retry that will not happen. */
        save = PyEval_SaveThread();
        host(session, call, name, payload, NULL, 0);
        PyEval_RestoreThread(save);
    }
    free(buffer);
    return NULL;
}

/* Call every thunk on THIS thread, in order: the answer when there are fewer
   than two of them, or when the caller is itself a worker. Failures follow the
   pool's rule: after an ordinary one the rest still run and the first by
   position is raised at the end, while an interrupt stops right there. */
static PyObject *vis_py_par_inline(PyObject *thunks, Py_ssize_t count)
{
    PyObject *values = PyList_New(count);
    PyObject *failure = NULL;
    PyObject *value;
    PyObject *error;
    Py_ssize_t i;

    if (values == NULL) {
        return NULL;
    }
    for (i = 0; i < count; i++) {
        value = PyObject_CallNoArgs(PySequence_Fast_GET_ITEM(thunks, i));
        if (value == NULL) {
            error = PyErr_GetRaisedException();
            if (vis_py_stops_batch(error)) {
                Py_XDECREF(failure);
                failure = error;
                break;
            }
            if (failure == NULL) {
                failure = error;
            } else {
                Py_XDECREF(error);
            }
            value = Py_NewRef(Py_None);
        }
        PyList_SET_ITEM(values, i, value);
    }
    if (failure != NULL) {
        Py_DECREF(values);
        PyErr_SetRaisedException(failure);
        return NULL;
    }
    return values;
}

/* Take a task back OFF the queue, if no worker has claimed it yet. The pool
   lock must be held. */
static int vis_py_unqueue(vis_py_task *task)
{
    vis_py_task *node = vis_py_pool.head;
    vis_py_task *prev = NULL;

    while (node != NULL && node != task) {
        prev = node;
        node = node->next;
    }
    if (node == NULL) {
        return 0;
    }
    if (prev == NULL) {
        vis_py_pool.head = node->next;
    } else {
        prev->next = node->next;
    }
    if (vis_py_pool.tail == node) {
        vis_py_pool.tail = prev;
    }
    node->next = NULL;
    vis_py_pool.queued--;
    return 1;
}

/* `milliseconds` from now, the way pthread_cond_timedwait wants it. */
static void vis_py_deadline(struct timespec *when, long milliseconds)
{
    clock_gettime(CLOCK_REALTIME, when);
    when->tv_nsec += milliseconds * 1000000L;
    when->tv_sec += when->tv_nsec / 1000000000L;
    when->tv_nsec %= 1000000000L;
}

/* `_vis_host.par(thunks)` -> their values IN ORDER. Every thunk runs even when
   one fails, and `par` raises only after the whole batch has settled: the FIRST
   failure by position, or the first interrupt, which also stops the thunks that
   have not started. Raising at once would be quicker and wrong to use: nothing
   can cancel a thunk mid-call, so a sibling kept running into a batch nobody
   read, and its write landed after the block had already seen the error. */
static PyObject *vis_py_par(PyObject *self, PyObject *args)
{
    PyObject *sequence = NULL;
    PyObject *thunks;
    PyObject *values = NULL;
    PyObject *failure = NULL;
    vis_py_batch *batch;
    vis_py_batch **link;
    PyThreadState *save;
    Py_ssize_t count;
    Py_ssize_t i;
    Py_ssize_t chosen = -1;
    PyObject *error;
    const char *session;
    struct timespec deadline;
    int submitted = 0;
    int saturated = 0;
    int stopped = 0;
    int interrupted;
    int settled;
    int claimed;
    int waited;
    int queued;
    int quota;

    (void)self;
    if (!PyArg_ParseTuple(args, "O", &sequence)) {
        return NULL;
    }
    thunks = PySequence_Fast(sequence, "par() wants a sequence of thunks");
    if (thunks == NULL) {
        return NULL;
    }
    count = PySequence_Fast_GET_SIZE(thunks);
    if (count < 2 || vis_py_in_worker()) {
        values = vis_py_par_inline(thunks, count);
        Py_DECREF(thunks);
        return values;
    }
    if (vis_py_pool_start() != 0) {
        Py_DECREF(thunks);
        return NULL;
    }
    batch = (vis_py_batch *)calloc(1, sizeof *batch);
    if (batch != NULL) {
        batch->task = (vis_py_task *)calloc((size_t)count, sizeof *batch->task);
    }
    if (batch == NULL || batch->task == NULL) {
        free(batch);
        Py_DECREF(thunks);
        return PyErr_NoMemory();
    }
    batch->thunks = thunks; /* the batch owns the sequence from here on */
    batch->scan_budget = vis_py_scan_current;
    batch->call = vis_py_current_call();
    if (batch->scan_budget != NULL) batch->scan_budget->references++;
    session = vis_py_current_session();
    snprintf(batch->session, sizeof batch->session, "%s", session == NULL ? "" : session);
    batch->count = (int)count;
    for (i = 0; i < count; i++) {
        batch->task[i].thunk = PySequence_Fast_GET_ITEM(thunks, i);
        batch->task[i].batch = batch;
    }
    /* Until it settles, the batch is where the host's interrupt finds the
       thunks this thread is waiting on. */
    batch->owner = PyThread_get_thread_ident();
    pthread_mutex_lock(&vis_py_pool.lock);
    batch->next = vis_py_pool.batches;
    vis_py_pool.batches = batch;
    pthread_mutex_unlock(&vis_py_pool.lock);
    quota = vis_py_par_quota < 1 ? 1 : vis_py_par_quota;
    for (i = 0; i < count; i++) {
        pthread_mutex_lock(&vis_py_pool.lock);
        stopped = batch->stopped;
        while (!stopped && submitted < (int)count && submitted - batch->done < quota) {
            if (vis_py_pool.tail == NULL) {
                vis_py_pool.head = &batch->task[submitted];
            } else {
                vis_py_pool.tail->next = &batch->task[submitted];
            }
            vis_py_pool.tail = &batch->task[submitted];
            batch->outstanding++;
            vis_py_pool.queued++;
            submitted++;
            pthread_cond_signal(&vis_py_pool.work);
        }
        pthread_mutex_unlock(&vis_py_pool.lock);
        if (stopped) {
            break;
        }

        /* The GIL goes back while this call waits, or no worker could run.
           And the wait has a floor: a task nobody has claimed after a moment is
           one the CALLER runs itself. The pool is bounded and shared, so a
           gather that arrives when every worker is busy has to make progress on
           the thread it already owns instead of waiting for one to come free -
           slower than overlapping, which is the honest answer, and never a
           stall. */
        claimed = 0;
        waited = 0;
        save = PyEval_SaveThread();
        pthread_mutex_lock(&vis_py_pool.lock);
        /* That floor is paid ONCE per gather, not once per thunk. A pool that
           left the first task sitting and still has nobody idle will do the
           same to the rest, so the caller takes them straight away; an idle
           worker means the pool came back, and then the wait is worth it again
           for the overlap. */
        if (saturated && vis_py_pool.idle == 0 && vis_py_unqueue(&batch->task[i])) {
            claimed = 1;
        }
        while (!claimed && !batch->task[i].finished && !batch->stopped) {
            vis_py_deadline(&deadline, VIS_PY_CALLER_RUNS_MS);
            if (pthread_cond_timedwait(&vis_py_pool.finished, &vis_py_pool.lock, &deadline) ==
                    ETIMEDOUT &&
                vis_py_unqueue(&batch->task[i])) {
                claimed = 1;
                saturated = 1;
                waited = 1;
            }
        }
        queued = vis_py_pool.queued;
        pthread_mutex_unlock(&vis_py_pool.lock);
        PyEval_RestoreThread(save);

        if (claimed) {
            vis_py_record(VIS_PY_LOG_INFO, "caller_runs",
                          "\"task\":%d,\"of\":%d,\"queued\":%d,\"waited_ms\":%d", (int)i,
                          (int)count, queued, waited ? VIS_PY_CALLER_RUNS_MS : 0);
            vis_py_task_run(&batch->task[i]);
        }
    }

    /* Only an interrupt ends that loop early. What it left queued goes back
       unstarted and what is still running is waited for, so no thunk of this
       batch runs on once `par` answers, and the batch is the call's to free. */
    pthread_mutex_lock(&vis_py_pool.lock);
    settled = batch->outstanding == 0;
    pthread_mutex_unlock(&vis_py_pool.lock);
    if (!settled) {
        save = PyEval_SaveThread();
        pthread_mutex_lock(&vis_py_pool.lock);
        if (batch->stopped) {
            for (i = 0; i < submitted; i++) {
                if (!batch->task[i].finished && vis_py_unqueue(&batch->task[i])) {
                    batch->task[i].finished = 1;
                    batch->done++;
                    batch->outstanding--;
                }
            }
        }
        while (batch->outstanding > 0) {
            pthread_cond_wait(&vis_py_pool.finished, &vis_py_pool.lock);
        }
        pthread_mutex_unlock(&vis_py_pool.lock);
        PyEval_RestoreThread(save);
    }

    /* Settled, so the host's interrupt has nothing left to reach here. */
    pthread_mutex_lock(&vis_py_pool.lock);
    for (link = &vis_py_pool.batches; *link != NULL; link = &(*link)->next) {
        if (*link == batch) {
            *link = batch->next;
            break;
        }
    }
    interrupted = batch->interrupt != NULL;
    pthread_mutex_unlock(&vis_py_pool.lock);

    /* The first interrupt wins outright, because the block it landed in is
       being unwound; otherwise the first failure by position is raised. */
    for (i = 0; i < count; i++) {
        error = batch->task[i].error;
        if (error == NULL) {
            continue;
        }
        if (vis_py_stops_batch(error)) {
            chosen = i;
            break;
        }
        if (chosen < 0) {
            chosen = i;
        }
    }
    if (interrupted) {
        /* The host's interrupt is pending on THIS thread too, and would land a
           second time in whatever caught the one raised here. It is raised
           once: a thunk's own, or a fresh one when every running thunk had
           returned before it could land. */
        PyThreadState_SetAsyncExc(batch->owner, NULL);
        if (chosen >= 0 && !vis_py_stops_batch(batch->task[chosen].error)) {
            chosen = -1;
        }
    }
    if (chosen >= 0) {
        failure = batch->task[chosen].error;
        batch->task[chosen].error = NULL; /* raised below, no longer the batch's */
    } else if (interrupted) {
        PyErr_SetNone(batch->interrupt);
        failure = PyErr_GetRaisedException();
    } else {
        values = PyList_New(count);
        if (values != NULL) {
            for (i = 0; i < count; i++) {
                PyList_SET_ITEM(values, i, batch->task[i].value);
                batch->task[i].value = NULL; /* the list owns it now */
            }
        }
    }
    vis_py_batch_free(batch);
    if (failure != NULL) {
        PyErr_SetRaisedException(failure);
        return NULL;
    }
    return values;
}

/* `_vis_host.threads()` -> the policy in force and what is alive under it. */
static PyObject *vis_py_threads(PyObject *self, PyObject *args)
{
    (void)self;
    (void)args;
    return Py_BuildValue("{s:i,s:i,s:i,s:i,s:i,s:i}", "cap", vis_py_thread_cap, "workers",
                         vis_py_worker_target(), "quota", vis_py_par_quota, "live",
                         vis_py_live_threads(), "idle", vis_py_pool.idle, "queued",
                         vis_py_pool.queued);
}
/* --------------------------------------------------------------------------
 * The TRUSTED filesystem, in C.
 *
 * Confinement is for the model's code. An extension is the user's OWN code, at
 * the host's trust level, and the files it owns are not the session's:
 * `~/.config/gh`, a cache, a checkout it maintains. Under a jail the audit hook
 * refuses those paths to Python - correctly, it cannot tell whose Python it is -
 * so a trusted session reaches them through these doors instead, which do the
 * I/O in C where no hook stands. It is the filesystem counterpart of `shell`:
 * a capability someone was GIVEN, not a policy everybody in the process
 * inherits, and nothing here widens the roots for anyone.
 *
 * The guard is the run stack, for the reason written above it: what the runtime
 * was ASKED to run cannot be forged from inside Python, while a name, a frame or
 * an envelope can. A block that reaches these functions - and it can, they are a
 * module like any other - is refused, because the session the runtime is running
 * is the block's.
 *
 * Text is not assumed: `read` answers bytes and `write` takes bytes or str, so a
 * PNG survives the crossing that JSON could not carry.
 * ------------------------------------------------------------------------ */

static int vis_py_fs_allowed(void)
{
    const char *session = vis_py_current_session();

    if (vis_py_session_trusted(session)) {
        return 1;
    }
    PyErr_SetString(PyExc_PermissionError,
                    "vis sandbox: the host filesystem is for extension code, which the host "
                    "trusts; this session is not trusted here. Read and write what the session's "
                    "roots hold with ordinary `open`, and ask the host for anything else.");
    return 0;
}

/* `_vis_fs.read(path)` -> bytes */
static PyObject *vis_py_fs_read(PyObject *self, PyObject *args)
{
    const char *path = NULL;
    FILE *file;
    char *buffer = NULL;
    size_t size = 0;
    size_t room = 65536;
    PyObject *answer;

    (void)self;
    if (!vis_py_fs_allowed() || !PyArg_ParseTuple(args, "s", &path)) {
        return NULL;
    }
    file = fopen(path, "rb");
    if (file == NULL) {
        return PyErr_SetFromErrnoWithFilename(PyExc_OSError, path);
    }
    buffer = (char *)malloc(room);
    if (buffer == NULL) {
        fclose(file);
        return PyErr_NoMemory();
    }
    for (;;) {
        size_t got;
        if (size == room) {
            char *grown = (char *)realloc(buffer, room * 2);
            if (grown == NULL) {
                free(buffer);
                fclose(file);
                return PyErr_NoMemory();
            }
            buffer = grown;
            room *= 2;
        }
        got = fread(buffer + size, 1, room - size, file);
        size += got;
        if (got == 0) {
            break;
        }
    }
    if (ferror(file)) {
        free(buffer);
        fclose(file);
        return PyErr_SetFromErrnoWithFilename(PyExc_OSError, path);
    }
    fclose(file);
    answer = PyBytes_FromStringAndSize(buffer, (Py_ssize_t)size);
    free(buffer);
    return answer;
}

/* `_vis_fs.write(path, data, append=0)` -> the number of bytes written */
static PyObject *vis_py_fs_write(PyObject *self, PyObject *args)
{
    const char *path = NULL;
    PyObject *data = NULL;
    int append = 0;
    const char *bytes = NULL;
    Py_ssize_t length = 0;
    FILE *file;
    size_t wrote;

    (void)self;
    if (!vis_py_fs_allowed() || !PyArg_ParseTuple(args, "sO|p", &path, &data, &append)) {
        return NULL;
    }
    if (PyBytes_Check(data)) {
        bytes = PyBytes_AS_STRING(data);
        length = PyBytes_GET_SIZE(data);
    } else if (PyUnicode_Check(data)) {
        bytes = PyUnicode_AsUTF8AndSize(data, &length);
        if (bytes == NULL) {
            return NULL;
        }
    } else {
        PyErr_SetString(PyExc_TypeError, "write takes str or bytes");
        return NULL;
    }
    file = fopen(path, append ? "ab" : "wb");
    if (file == NULL) {
        return PyErr_SetFromErrnoWithFilename(PyExc_OSError, path);
    }
    wrote = fwrite(bytes, 1, (size_t)length, file);
    if (fclose(file) != 0 || wrote != (size_t)length) {
        return PyErr_SetFromErrnoWithFilename(PyExc_OSError, path);
    }
    return PyLong_FromSsize_t((Py_ssize_t)wrote);
}

/* `_vis_fs.list(path)` -> the entry NAMES, sorted by the platform's readdir
   order left as it comes: a caller that wants an order sorts it in Python. */
static PyObject *vis_py_fs_list(PyObject *self, PyObject *args)
{
    const char *path = NULL;
    DIR *dir;
    struct dirent *entry;
    PyObject *names;

    (void)self;
    if (!vis_py_fs_allowed() || !PyArg_ParseTuple(args, "s", &path)) {
        return NULL;
    }
    dir = opendir(path);
    if (dir == NULL) {
        return PyErr_SetFromErrnoWithFilename(PyExc_OSError, path);
    }
    names = PyList_New(0);
    if (names == NULL) {
        closedir(dir);
        return NULL;
    }
    while ((entry = readdir(dir)) != NULL) {
        PyObject *name;
        if (strcmp(entry->d_name, ".") == 0 || strcmp(entry->d_name, "..") == 0) {
            continue;
        }
        name = PyUnicode_DecodeFSDefault(entry->d_name);
        if (name == NULL || PyList_Append(names, name) != 0) {
            Py_XDECREF(name);
            Py_DECREF(names);
            closedir(dir);
            return NULL;
        }
        Py_DECREF(name);
    }
    closedir(dir);
    return names;
}

/* The bytes of `from` into `to`, answering how many. Shared by `copy` and by
   `move` when the two paths sit on different filesystems. */
static int vis_py_fs_copy_bytes(const char *from, const char *to, size_t *copied)
{
    FILE *in;
    FILE *out;
    char chunk[65536];
    size_t got;
    vis_py_file_info info;

    in = fopen(from, "rb");
    if (in == NULL) {
        PyErr_SetFromErrnoWithFilename(PyExc_OSError, from);
        return -1;
    }
    out = fopen(to, "wb");
    if (out == NULL) {
        fclose(in);
        PyErr_SetFromErrnoWithFilename(PyExc_OSError, to);
        return -1;
    }
    *copied = 0;
    while ((got = fread(chunk, 1, sizeof chunk, in)) > 0) {
        if (fwrite(chunk, 1, got, out) != got) {
            fclose(in);
            fclose(out);
            PyErr_SetFromErrnoWithFilename(PyExc_OSError, to);
            return -1;
        }
        *copied += got;
    }
    if (ferror(in)) {
        fclose(in);
        fclose(out);
        PyErr_SetFromErrnoWithFilename(PyExc_OSError, from);
        return -1;
    }
    fclose(in);
    if (fclose(out) != 0) {
        PyErr_SetFromErrnoWithFilename(PyExc_OSError, to);
        return -1;
    }
    /* The mode travels with the bytes: a copied script that lost its execute bit
       is a file that no longer does what the original did. */
    if (vis_py_stat_path(from, &info) == 0) {
        chmod(to, info.st_mode & 07777);
    }
    return 0;
}

/* `_vis_fs.copy(src, dst)` -> bytes copied */
static PyObject *vis_py_fs_copy(PyObject *self, PyObject *args)
{
    const char *from = NULL;
    const char *to = NULL;
    size_t copied = 0;

    (void)self;
    if (!vis_py_fs_allowed() || !PyArg_ParseTuple(args, "ss", &from, &to)) {
        return NULL;
    }
    if (vis_py_fs_copy_bytes(from, to, &copied) != 0) {
        return NULL;
    }
    return PyLong_FromSsize_t((Py_ssize_t)copied);
}

/* `_vis_fs.move(src, dst)` -> None. `rename` first, because a move inside one
   filesystem must stay atomic; a cross-device move falls back to copy + remove,
   which is what every tool does and the only thing POSIX offers. */
static PyObject *vis_py_fs_move(PyObject *self, PyObject *args)
{
    const char *from = NULL;
    const char *to = NULL;
    size_t copied = 0;

    (void)self;
    if (!vis_py_fs_allowed() || !PyArg_ParseTuple(args, "ss", &from, &to)) {
        return NULL;
    }
    if (rename(from, to) == 0) {
        Py_RETURN_NONE;
    }
    if (errno != EXDEV) {
        return PyErr_SetFromErrnoWithFilename(PyExc_OSError, from);
    }
    if (vis_py_fs_copy_bytes(from, to, &copied) != 0) {
        return NULL;
    }
    if (unlink(from) != 0) {
        return PyErr_SetFromErrnoWithFilename(PyExc_OSError, from);
    }
    Py_RETURN_NONE;
}

/* `_vis_fs.remove(path)` -> True when something was removed. A directory is
   removed only when it is empty, because a recursive delete behind a door this
   quiet is how an extension loses somebody's work to one wrong string. */
static PyObject *vis_py_fs_remove(PyObject *self, PyObject *args)
{
    const char *path = NULL;
    vis_py_file_info info;

    (void)self;
    if (!vis_py_fs_allowed() || !PyArg_ParseTuple(args, "s", &path)) {
        return NULL;
    }
    if (vis_py_stat_path(path, &info) != 0) {
        Py_RETURN_FALSE;
    }
    if (S_ISDIR(info.st_mode)) {
        if (rmdir(path) != 0) {
            return PyErr_SetFromErrnoWithFilename(PyExc_OSError, path);
        }
        Py_RETURN_TRUE;
    }
    if (unlink(path) != 0) {
        return PyErr_SetFromErrnoWithFilename(PyExc_OSError, path);
    }
    Py_RETURN_TRUE;
}

/* `_vis_fs.mkdir(path)` -> True when it had to be made. Every parent too: a
   door that writes a file into a directory the extension has not made yet is
   the common case, not the exception. */
static PyObject *vis_py_fs_mkdir(PyObject *self, PyObject *args)
{
    const char *path = NULL;
    char work[PATH_MAX];
    size_t i;
    int made = 0;

    (void)self;
    if (!vis_py_fs_allowed() || !PyArg_ParseTuple(args, "s", &path)) {
        return NULL;
    }
    if (strlen(path) >= sizeof work) {
        PyErr_SetString(PyExc_ValueError, "path too long");
        return NULL;
    }
    snprintf(work, sizeof work, "%s", path);
#if defined(_WIN32)
    for (i = 0; work[i] != '\0'; i++) if (work[i] == '\\') work[i] = '/';
#endif
    for (i = 1; work[i] != '\0'; i++) {
        if (work[i] != '/'
#if defined(_WIN32)
            || (i == 2 && work[1] == ':')
#endif
        ) {
            continue;
        }
        work[i] = '\0';
        if (mkdir(work, 0777) == 0) {
            made = 1;
        } else if (errno != EEXIST) {
            return PyErr_SetFromErrnoWithFilename(PyExc_OSError, work);
        }
        work[i] = '/';
    }
    if (mkdir(work, 0777) == 0) {
        made = 1;
    } else if (errno != EEXIST) {
        return PyErr_SetFromErrnoWithFilename(PyExc_OSError, work);
    }
    return PyBool_FromLong(made);
}

/* `_vis_fs.stat(path)` -> {"kind", "size", "mtime"} or None when there is
   nothing there. The one question every caller asks before the others. */
static PyObject *vis_py_fs_stat(PyObject *self, PyObject *args)
{
    const char *path = NULL;
    vis_py_file_info info;

    (void)self;
    if (!vis_py_fs_allowed() || !PyArg_ParseTuple(args, "s", &path)) {
        return NULL;
    }
    if (vis_py_stat_path(path, &info) != 0) {
        Py_RETURN_NONE;
    }
    return Py_BuildValue("{s:s,s:n,s:d}", "kind",
                         S_ISDIR(info.st_mode) ? "directory"
                                               : (S_ISREG(info.st_mode) ? "file" : "other"),
                         "size", (Py_ssize_t)info.st_size, "mtime", (double)info.st_mtime);
}

static PyMethodDef vis_py_fs_methods[] = {
    {"read", vis_py_fs_read, METH_VARARGS, "read(path) -> bytes"},
    {"write", vis_py_fs_write, METH_VARARGS, "write(path, data, append=False) -> int"},
    {"list", vis_py_fs_list, METH_VARARGS, "list(path) -> list[str]"},
    {"copy", vis_py_fs_copy, METH_VARARGS, "copy(src, dst) -> int"},
    {"move", vis_py_fs_move, METH_VARARGS, "move(src, dst) -> None"},
    {"remove", vis_py_fs_remove, METH_VARARGS, "remove(path) -> bool"},
    {"mkdir", vis_py_fs_mkdir, METH_VARARGS, "mkdir(path) -> bool"},
    {"stat", vis_py_fs_stat, METH_VARARGS, "stat(path) -> dict | None"},
    {NULL, NULL, 0, NULL}
};

static struct PyModuleDef vis_py_fs_module = {
    PyModuleDef_HEAD_INIT,
    "_vis_fs",
    "The filesystem a TRUSTED session reaches, performed in C.",
    -1,
    vis_py_fs_methods,
    NULL,
    NULL,
    NULL,
    NULL
};

static PyObject *vis_py_fs_init(void)
{
    return PyModule_Create(&vis_py_fs_module);
}

static PyMethodDef vis_py_host_methods[] = {
    {"call", vis_py_host_call, METH_VARARGS,
     "call(name, payload) -> str: run the host callable `name` over a text payload."},
    {"par", vis_py_par, METH_VARARGS,
     "par(thunks) -> list: run zero-argument thunks on the host's worker pool."},
    {"threads", vis_py_threads, METH_NOARGS,
     "threads() -> dict: the thread policy in force and what is alive under it."},
#if defined(_WIN32)
    {"wakeup_pipe", vis_py_win_wakeup_pipe, METH_NOARGS,
     "wakeup_pipe() -> (read_handle, write_fd): create a local IOCP wakeup pipe."},
#endif
    {NULL, NULL, 0, NULL}
};

static struct PyModuleDef vis_py_host_module = {
    PyModuleDef_HEAD_INIT,
    "_vis_host",
    "The one door from the sandbox back to the host that started it.",
    -1,
    vis_py_host_methods,
    NULL,
    NULL,
    NULL,
    NULL
};

static PyObject *vis_py_host_init(void)
{
    return PyModule_Create(&vis_py_host_module);
}

/* Bind the callable every `_vis_host.call` reaches; NULL unbinds, after which a
   guest calling a tool is told there is no host rather than crashing. The host
   may rebind at will: the pointer is read per call. Returns 0. */
static int vis_py_bind_host(void *fn, int discard_reply)
{
    vis_py_host_fn host;

    /* A cast from `void *` to a function pointer is not ISO C; copying the
       bytes is, and the JVM has no other way to hand over an upcall stub. */
    memcpy(&host, &fn, sizeof host);
    pthread_mutex_lock(&vis_py_host_lock);
    vis_py_host = (vis_py_host_binding){host, discard_reply};
    pthread_mutex_unlock(&vis_py_host_lock);
    return 0;
}

VIS_PY_EXPORT int vispython_host(void *fn)
{
    return vis_py_bind_host(fn, 0);
}

/* Opt in to the discard notification without sending it to old hosts. */
VIS_PY_EXPORT int vispython_host_with_discard(void *fn)
{
    return vis_py_bind_host(fn, 1);
}

/* The interpreter's own installation, added to the READABLE roots whenever a
   policy comes into force: `sys.prefix`, `sys.base_prefix`, `sys.exec_prefix`
   and every absolute `sys.path` entry - the vendored stdlib, the shipped
   Python and whatever directory the host appended for installed packages.

   Imports pass through the same audit hook as guest reads, so the interpreter's
   own roots must remain readable. The runtime derives them at confine time, after
   the host has appended its package directory to `sys.path`. */
static void vis_py_add_interpreter_roots(vis_py_roots *roots)
{
    static const char *const names[] = {"prefix", "base_prefix", "exec_prefix", NULL};
    PyGILState_STATE gil;
    PyObject *sys;
    PyObject *value;
    PyObject *entry;
    Py_ssize_t count;
    Py_ssize_t i;
    int n;

    if (!Py_IsInitialized()) {
        return;
    }
    gil = PyGILState_Ensure();
    sys = PyImport_ImportModule("sys");
    if (sys == NULL) {
        PyErr_Clear();
        PyGILState_Release(gil);
        return;
    }
    for (n = 0; names[n] != NULL; n++) {
        value = PyObject_GetAttrString(sys, names[n]);
        if (value == NULL) {
            PyErr_Clear();
            continue;
        }
        if (PyUnicode_Check(value)) {
            vis_py_roots_add(roots, PyUnicode_AsUTF8(value));
        }
        Py_DECREF(value);
    }
    value = PyObject_GetAttrString(sys, "path");
    if (value == NULL) {
        PyErr_Clear();
    } else {
        if (PyList_Check(value)) {
            count = PyList_GET_SIZE(value);
            for (i = 0; i < count; i++) {
                entry = PyList_GET_ITEM(value, i);
                /* An entry that is not absolute is the process's working
                   directory, which belongs to the host and not to the
                   interpreter. */
                if (entry != NULL && PyUnicode_Check(entry)) {
                    const char *text = PyUnicode_AsUTF8(entry);
                    if (text != NULL && (text[0] == '/'
#if defined(_WIN32)
                        || (strlen(text) >= 3 && text[1] == ':' &&
                            (text[2] == '\\' || text[2] == '/'))
#endif
                    )) {
                        vis_py_roots_add(roots, text);
                    }
                }
            }
        }
        Py_DECREF(value);
    }
    Py_DECREF(sys);
    PyGILState_Release(gil);
}
/* The character devices a confined guest still reaches. They carry no
   information about the machine and hold no state a guest could read back:
   `/dev/null` is the bit bucket the standard library opens on its own (pytest's
   capture, `subprocess.DEVNULL`, `os.devnull`), `/dev/zero` answers zeroes, and
   the random devices answer entropy the guest can already get from
   `os.urandom`. Refusing them does not narrow the sandbox, it only breaks
   ordinary Python - measured: `pytest` cannot start global capture without
   `/dev/null` and dies in its own plugin manager. Null is writable as well,
   because discarding output is what it is for. */
static void vis_py_add_device_roots(vis_py_roots *read_roots, vis_py_roots *write_roots)
{
#if !defined(_WIN32)
    static const char *const readable[] = {"/dev/null", "/dev/zero", "/dev/urandom", "/dev/random",
                                           NULL};
    int i;

    for (i = 0; readable[i] != NULL; i++) {
        vis_py_roots_add(read_roots, readable[i]);
    }
    vis_py_roots_add(write_roots, "/dev/null");
#else
    /* DOS devices are not filesystem roots; no device alias is granted implicitly. */
    (void)read_roots;
    (void)write_roots;
#endif
}

/* Confine the interpreter to `read_roots` and `write_roots`, each a
   newline-separated list of paths, and shut the process surface and `ctypes`
   for as long as that policy is in force. Replaces whatever was in force; two
   empty lists LIFT the confinement, which only the host can ask for, because
   only the host can call this. `refusal` is the sentence the guest reads when
   it reaches for a process; empty keeps the library's own. Answers the policy
   in force, so a caller can log what it actually got after unresolvable roots
   were dropped. Two things the INTERPRETER owns are added for as long as a
   policy is in force, because a host cannot be expected to know them and a
   policy without them refuses the interpreter's own next import: the bytecode
   cache prefix given at startup, writable because it is cache and not guest
   data, and the installation itself - `sys.prefix`, `sys.base_prefix`,
   `sys.exec_prefix` and every absolute `sys.path` entry - readable. Both are
   counted in the answer. */
VIS_PY_EXPORT int vispython_confine(const char *read_roots, const char *write_roots, const char *refusal,
                       char *out, int cap)
{
    /* The next policy, assembled entirely off to the side: nothing here is
       reachable by a hook until the swap below, so the interpreter's own roots
       can be read under the GIL without this thread holding the policy lock. */
    vis_py_roots next_read = {{0}, 0};
    vis_py_roots next_write = {{0}, 0};
    vis_py_roots old_read;
    vis_py_roots old_write;
    char summary[64];
    int confined;

    vis_py_roots_set(&next_read, read_roots);
    vis_py_roots_set(&next_write, write_roots);
    /* Invalid requested roots must fail closed, never lift the previous policy. */
    confined = (read_roots != NULL && read_roots[0] != '\0')
               || (write_roots != NULL && write_roots[0] != '\0');
    if (confined) {
        vis_py_roots_add(&next_write, vis_py_pycache_prefix);
        vis_py_add_interpreter_roots(&next_read);
        vis_py_add_device_roots(&next_read, &next_write);
    }
    snprintf(summary, sizeof summary, "%d %d", next_read.count, next_write.count);

    pthread_mutex_lock(&vis_py_policy_lock);
    old_read = vis_py_read_roots;
    old_write = vis_py_write_roots;
    vis_py_read_roots = next_read;
    vis_py_write_roots = next_write;
    vis_py_confined = confined;
    snprintf(vis_py_process_refusal, sizeof vis_py_process_refusal, "%s",
             refusal != NULL ? refusal : "");
    pthread_mutex_unlock(&vis_py_policy_lock);

    /* The strings the swap displaced are unreachable now, so freeing them cannot
       race a hook that was mid-comparison when the swap happened. */
    vis_py_roots_clear(&old_read);
    vis_py_roots_clear(&old_write);
    return vis_py_copy_out(summary, out, cap);
}

/* Set whether the guest may reach the network: `policy` is 1 to allow and 0 to
   refuse every socket, name lookup and connection from the same audit hook that
   answers confinement. `refusal` is the sentence the guest reads; empty keeps the
   library's own. Answers the flag in force.

   What this decides is the CAPABILITY, never a domain policy: a host that lets a
   session out decides WHERE at its proxy, which sees the request and can say no
   to one URL. Here there is nothing to see yet - only whether a socket may exist. */
/* Mark `session` as running code the HOST trusts, or take that back with a
   policy of 0. Only the host can call this - it is an export, unreachable from
   Python - and it is what `_vis_fs` asks about: a trusted session reaches the
   filesystem in C, past the confinement that is there for the model's code.

   Trust is per SESSION and never per thread or per call, because a session is
   the thing a host knows: extension namespaces are trusted, the sandbox's are
   not, and no code can move itself from one to the other. Answers how many
   sessions are trusted now. */
VIS_PY_EXPORT int vispython_trust(const char *session, const char *policy, char *out, int cap)
{
    char summary[16];
    int want = 1;
    int slot = -1;
    int count = 0;
    int i;

    if (session == NULL || session[0] == '\0' || strlen(session) >= VIS_PY_SESSION_NAME) {
        vis_py_copy_out("a trust policy needs a session name", out, cap);
        return VIS_PY_ERR_INIT;
    }
    if (policy != NULL && sscanf(policy, "%d", &want) != 1) {
        want = 1;
    }
    pthread_mutex_lock(&vis_py_trust_lock);
    for (i = 0; i < VIS_PY_TRUSTED_MAX; i++) {
        if (strcmp(vis_py_trusted[i], session) == 0) {
            slot = i;
            break;
        }
        if (slot < 0 && vis_py_trusted[i][0] == '\0') {
            slot = i;
        }
    }
    if (slot >= 0) {
        if (want) {
            snprintf(vis_py_trusted[slot], VIS_PY_SESSION_NAME, "%s", session);
        } else if (strcmp(vis_py_trusted[slot], session) == 0) {
            vis_py_trusted[slot][0] = '\0';
        }
    }
    for (i = 0; i < VIS_PY_TRUSTED_MAX; i++) {
        if (vis_py_trusted[i][0] != '\0') {
            count++;
        }
    }
    pthread_mutex_unlock(&vis_py_trust_lock);
    if (slot < 0) {
        vis_py_copy_out("no room for another trusted session", out, cap);
        return VIS_PY_ERR_INIT;
    }
    snprintf(summary, sizeof summary, "%d", count);
    return vis_py_copy_out(summary, out, cap);
}

VIS_PY_EXPORT int vispython_network(const char *policy, const char *refusal, char *out, int cap)
{
    int want = 1;
    char summary[8];

    pthread_mutex_lock(&vis_py_policy_lock);
    if (policy != NULL && sscanf(policy, "%d", &want) == 1) {
        vis_py_net_allowed = (want != 0);
    }
    if (refusal != NULL) {
        snprintf(vis_py_network_refusal, sizeof vis_py_network_refusal, "%s", refusal);
    }
    pthread_mutex_unlock(&vis_py_policy_lock);
    snprintf(summary, sizeof summary, "%d", vis_py_net_allowed);
    return vis_py_copy_out(summary, out, cap);
}

/* Set the thread policy: `policy` is up to three integers - cap, workers,
   quota - separated by spaces, where 0 or a missing number keeps what is in
   force. Answers the three in force, so a caller can log what it got.

   `cap` is the hard one: it counts every thread the interpreter has, so a guest
   that starts its own is refused by the same budget the pool spends from, and
   every session shares it because every session shares the interpreter. A cap
   of -1 lifts it entirely - the one configuration for a process that is not the
   sandbox's, where the code is the host's own and confinement is off.
   `workers` sizes the pool when it FIRST runs; a later change is for the next
   process, because resizing a pool with work in it is a way to lose a task. */
VIS_PY_EXPORT int vispython_threads(const char *policy, char *out, int cap)
{
    int want_cap = 0;
    int want_workers = 0;
    int want_quota = 0;
    int matched;
    char summary[64];

    if (policy != NULL) {
        matched = sscanf(policy, "%d %d %d", &want_cap, &want_workers, &want_quota);
        (void)matched;
    }
    if (want_cap != 0) {
        vis_py_thread_cap = want_cap;
    }
    if (want_workers > 0) {
        vis_py_worker_setting = want_workers;
    }
    if (want_quota > 0) {
        vis_py_par_quota = want_quota;
    }
    snprintf(summary, sizeof summary, "%d %d %d", vis_py_thread_cap, vis_py_worker_target(),
             vis_py_par_quota);
    return vis_py_copy_out(summary, out, cap);
}

/* Set what is recorded: `policy` is a level name - off, warn, info, debug -
   and optionally 1 to MIRROR every record to stderr as it happens. Mirroring
   is for running this library with no host to drain it, which is how its own
   suite and `pip` use it; a host that drains leaves it at 0 and keeps its
   diagnostics in the one file it already has. The policy is total: a level
   given without the flag turns mirroring off. Answers the policy in force. */
VIS_PY_EXPORT int vispython_logging(const char *policy, char *out, int cap)
{
    char want[16];
    char summary[32];
    int mirror = 0;
    int i;

    want[0] = '\0';
    if (policy != NULL && sscanf(policy, "%15s %d", want, &mirror) >= 1) {
        for (i = 0; i <= VIS_PY_LOG_DEBUG; i++) {
            if (strcmp(want, vis_py_log_levels[i]) == 0) {
                vis_py_log.level = i;
            }
        }
        vis_py_log.mirror = (mirror != 0);
    }
    snprintf(summary, sizeof summary, "%s %d", vis_py_log_levels[vis_py_log.level],
             vis_py_log.mirror);
    return vis_py_copy_out(summary, out, cap);
}

/* Take the answer a previous call on THIS thread could not fit. The call
   reports the length it needed, so the host allocates that much and asks once;
   the text is handed over and dropped. Answers 0 with an empty buffer when
   nothing is waiting, which is the normal case. */
VIS_PY_EXPORT int vispython_take_result(char *out, int cap)
{
    char *kept;
    int n;

    if (out == NULL || cap <= 0) {
        return VIS_PY_ERR_BUFFER;
    }
    pthread_once(&vis_py_stash_once, vis_py_stash_key_make);
    kept = pthread_getspecific(vis_py_stash_key);
    if (kept == NULL) {
        out[0] = '\0';
        return 0;
    }
    n = (int)strlen(kept);
    if (n > cap - 1) {
        return VIS_PY_ERR_BUFFER;
    }
    memcpy(out, kept, (size_t)n);
    out[n] = '\0';
    pthread_setspecific(vis_py_stash_key, NULL);
    free(kept);
    return n;
}
/* Take what has been recorded since the last call: NDJSON, one object per
   line, oldest first. Answers what FITS the buffer and leaves the rest, so a
   host drains in a loop until the answer is empty. Records lost to a full ring
   are reported first, as an event of their own, because the gap matters more
   than the lines around it. */
VIS_PY_EXPORT int vispython_drain_log(char *out, int cap)
{
    const char *line;
    int written = 0;
    int n;

    if (out == NULL || cap <= 0) {
        return VIS_PY_ERR_BUFFER;
    }
    pthread_mutex_lock(&vis_py_log.lock);
    if (vis_py_log.dropped > 0 && cap > VIS_PY_LOG_LINE) {
        written = snprintf(out, (size_t)cap,
                           "{\"level\":\"warn\",\"event\":\"log_dropped\",\"records\":%ld}\n",
                           vis_py_log.dropped);
        vis_py_log.dropped = 0;
    }
    while (vis_py_log.count > 0) {
        line = vis_py_log.slot[vis_py_log.head];
        n = (int)strlen(line);
        if (written + n + 2 > cap) {
            break;
        }
        memcpy(out + written, line, (size_t)n);
        written += n;
        out[written++] = '\n';
        vis_py_log.head = (vis_py_log.head + 1) % VIS_PY_LOG_SLOTS;
        vis_py_log.count--;
    }
    pthread_mutex_unlock(&vis_py_log.lock);
    out[written] = '\0';
    return written;
}

/* Private stack artifacts are separate from the payload-free diagnostic ring.
   Sample only the pinned CPython layouts; every guest address is copied through
   the kernel, without acquiring the GIL or installing/delivering signals. The
   snapshot may be incomplete during frame/thread teardown, but cannot dereference
   their freed memory. Other interpreter layouts report unsupported-build. */
#if VIS_PY_STACK_DIAGNOSTICS
static pthread_mutex_t vis_py_stack_lock = PTHREAD_MUTEX_INITIALIZER;
static int vis_py_stack_fd = -1;
static PyInterpreterState *vis_py_stack_interp = NULL;
static struct stat vis_py_stack_identity;

static int vis_py_stack_owned(void)
{
    struct stat current;
    return vis_py_stack_fd >= 0 && fstat(vis_py_stack_fd, &current) == 0 &&
        S_ISREG(current.st_mode) && current.st_dev == vis_py_stack_identity.st_dev &&
        current.st_ino == vis_py_stack_identity.st_ino;
}

static int vis_py_stack_write(const char *text)
{
    size_t left = strlen(text);
    while (left > 0) {
        ssize_t n = write(vis_py_stack_fd, text, left);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return -1;
        text += n;
        left -= (size_t)n;
    }
    return 0;
}

/* No conversion API, reference counting or guest code. Every sampled address
   is copied by the kernel before access: another thread can unmap a frame while
   diagnostics run, and freed-memory byte patterns alone cannot prevent a crash. */
static int vis_py_stack_read(const void *address, void *out, size_t size)
{
    if (address == NULL || size > UINTPTR_MAX - (uintptr_t)address) return 0;
#if defined(__APPLE__)
    mach_vm_size_t copied = 0;
    return mach_vm_read_overwrite(mach_task_self(), (mach_vm_address_t)address, size,
                                 (mach_vm_address_t)out, &copied) == KERN_SUCCESS && copied == size;
#else
    struct iovec local = {out, size}, remote = {(void *)address, size};
    return syscall(SYS_process_vm_readv, getpid(), &local, 1, &remote, 1, 0) == (ssize_t)size;
#endif
}

static void vis_py_stack_name(PyObject *value, char out[1001])
{
    PyUnicodeObject text;
    Py_UCS4 characters[100];
    size_t used = 0;
    strcpy(out, "???");
    if (!vis_py_stack_read(value, &text, sizeof text) || Py_TYPE(&text) != &PyUnicode_Type)
        return;
    PyASCIIObject *ascii = &text._base._base;
    Py_ssize_t length = ascii->length;
    int kind = ascii->state.kind;
    if (length < 0 || (kind != 1 && kind != 2 && kind != 4)) return;
    if (length > 100) length = 100;
    const void *data = ascii->state.compact
        ? (const void *)((uintptr_t)value + (ascii->state.ascii ? sizeof(PyASCIIObject)
                                                              : sizeof(PyCompactUnicodeObject)))
        : text.data.any;
    if (!vis_py_stack_read(data, characters, (size_t)length * (size_t)kind)) return;
    for (Py_ssize_t i = 0; i < length; i++) {
        Py_UCS4 ch = PyUnicode_READ(kind, characters, i);
        if (ch >= 32 && ch <= 126 && ch != '\\' && ch != '"') {
            out[used++] = (char)ch;
        } else {
            used += (size_t)snprintf(out + used, 1001 - used, "\\U%08x", (unsigned)ch);
        }
    }
    out[used] = '\0';
}

static int vis_py_stack_dump(void)
{
    PyThreadState *thread = PyInterpreterState_ThreadHead(vis_py_stack_interp);
    unsigned threads = 0;
    if (vis_py_stack_write("Python stack samples (most recent frame first; definition lines, not current lines)\n") < 0)
        return -1;
    while (thread != NULL && threads++ < 64) {
        char line[2200];
        PyThreadState state;
        if (!vis_py_stack_read(thread, &state, sizeof state) || state.interp != vis_py_stack_interp)
            return vis_py_stack_write("<unavailable thread state>\n");
        _PyInterpreterFrame *frame = state.current_frame;
        snprintf(line, sizeof line, "Thread 0x%lx:\n", state.thread_id);
        if (vis_py_stack_write(line) < 0) return -1;
        unsigned depth = 0;
        while (frame != NULL && depth++ < 64) {
            _PyInterpreterFrame sample;
            PyCodeObject code;
            if (!vis_py_stack_read(frame, &sample, offsetof(_PyInterpreterFrame, localsplus))) {
                if (vis_py_stack_write("  <unavailable frame>\n") < 0) return -1;
                break;
            }
            if (sample.owner != FRAME_OWNED_BY_INTERPRETER) {
                if (sample.owner < FRAME_OWNED_BY_THREAD || sample.owner >= FRAME_OWNED_BY_INTERPRETER ||
                    PyStackRef_IsTaggedInt(sample.f_executable)) {
                    if (vis_py_stack_write("  <invalid frame>\n") < 0) return -1;
                    break;
                }
                PyObject *executable = PyStackRef_AsPyObjectBorrow(sample.f_executable);
                if (!vis_py_stack_read(executable, &code, offsetof(PyCodeObject, co_code_adaptive)) ||
                    Py_TYPE(&code) != &PyCode_Type) {
                    if (vis_py_stack_write("  <unavailable code>\n") < 0) return -1;
                    break;
                }
                char filename[1001], name[1001];
                uintptr_t bytecode = (uintptr_t)executable + offsetof(PyCodeObject, co_code_adaptive);
                uintptr_t instruction = (uintptr_t)sample.instr_ptr;
                int offset = instruction >= bytecode && instruction - bytecode <= INT_MAX
                    ? (int)(instruction - bytecode) : -1;
                vis_py_stack_name(code.co_filename, filename);
                vis_py_stack_name(code.co_name, name);
                snprintf(line, sizeof line, "  File \"%s\", defined line %d, bytecode offset %d in %s\n",
                         filename, code.co_firstlineno, offset, name);
                if (vis_py_stack_write(line) < 0) return -1;
            }
            frame = sample.previous;
        }
        if (frame != NULL && depth > 64 && vis_py_stack_write("  <frames truncated>\n") < 0)
            return -1;
        thread = state.next;
    }
    if (thread != NULL && vis_py_stack_write("<threads truncated>\n") < 0) return -1;
    return 0;
}
#endif

/* Configure once before confinement. Empty path closes the retained descriptor.
   O_EXCL refuses an existing file/symlink; no guest filesystem grant is added. */
VIS_PY_EXPORT int vispython_stack_diagnostics(const char *path, char *out, int cap)
{
#if VIS_PY_STACK_DIAGNOSTICS
    const char *result;
    int probe;
    if (pthread_mutex_trylock(&vis_py_stack_lock) != 0)
        return vis_py_copy_out("busy", out, cap);
    if (path == NULL || path[0] == '\0') {
        if (vis_py_stack_owned()) close(vis_py_stack_fd);
        vis_py_stack_fd = -1;
        vis_py_stack_interp = NULL;
        result = "unavailable not-configured";
    } else if (!vis_py_started) {
        result = "unavailable not-initialized";
    } else if (vis_py_confined) {
        result = "unavailable already-confined";
    } else if (vis_py_stack_fd >= 0) {
        result = "unavailable already-configured";
    } else if (path[0] != '/') {
        result = "unavailable absolute-path-required";
    } else if (!vis_py_stack_read(&vis_py_started, &probe, sizeof probe)) {
        result = "unavailable memory-read-failed";
    } else {
        vis_py_stack_fd = open(path, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
        if (vis_py_stack_fd < 0) {
            result = "unavailable open-failed";
        } else if (fstat(vis_py_stack_fd, &vis_py_stack_identity) != 0) {
            close(vis_py_stack_fd);
            vis_py_stack_fd = -1;
            result = "unavailable open-failed";
        } else {
            vis_py_stack_interp = PyInterpreterState_Main();
            result = "ready";
        }
    }
    pthread_mutex_unlock(&vis_py_stack_lock);
    return vis_py_copy_out(result, out, cap);
#else
    (void)path;
    return vis_py_copy_out("unavailable unsupported-build", out, cap);
#endif
}

/* All work is independent of the GIL. The host must bound disk/control waits
   and may retire the worker if collection stalls. Each request replaces, rather
   than appends to, the private artifact. It contains names, never locals/source. */
VIS_PY_EXPORT int vispython_dump_stacks(char *out, int cap)
{
#if VIS_PY_STACK_DIAGNOSTICS
    const char *result;
    int probe;
    if (pthread_mutex_trylock(&vis_py_stack_lock) != 0)
        return vis_py_copy_out("busy", out, cap);
    if (vis_py_stack_fd < 0) {
        result = "unavailable not-configured";
    } else if (!vis_py_stack_owned()) {
        vis_py_stack_fd = -1;
        result = "unavailable descriptor-replaced";
    } else if (!vis_py_stack_read(&vis_py_started, &probe, sizeof probe)) {
        result = "unavailable memory-read-failed";
    } else if (ftruncate(vis_py_stack_fd, 0) != 0 || lseek(vis_py_stack_fd, 0, SEEK_SET) < 0 ||
               vis_py_stack_dump() != 0) {
        result = "failed write-failed";
    } else {
        result = "written";
    }
    pthread_mutex_unlock(&vis_py_stack_lock);
    return vis_py_copy_out(result, out, cap);
#else
    return vis_py_copy_out("unavailable unsupported-build", out, cap);
#endif
}

/* Start the interpreter, rooted at `home` when one is given.

   `home` is a VENDORED CPython tree — the directory holding `lib/python3.14/`.
   Passing one is what makes an installation self-contained: without it CPython
   resolves its standard library from whatever interpreter the machine happens
   to have, so a laptop with no Python, or with the wrong one, decides whether
   the sandbox runs at all. NULL or empty keeps CPython's own search, which is
   what a source checkout built against a system interpreter wants.
   `executable` names that interpreter's own launcher, not the embedding JVM or
   native image. NULL or empty keeps CPython's default executable discovery.
   `pycache_prefix` is where compiled bytecode goes: NULL or empty leaves
   CPython's default, which writes a `__pycache__` beside every source file it
   imports - wrong for a shipped tree that is read-only and shared, and the
   reason the artifact carries no bytecode at all.

   Idempotent, so a caller that cannot cheaply know whether a sibling already
   started it does not have to. Returns 0, or VIS_PY_ERR_INIT with the reason in
   `out`. */
VIS_PY_EXPORT int vispython_initialize(const char *home, const char *executable, const char *pycache_prefix,
                         char *out, int cap)
{
    PyConfig config;
    PyStatus status;

    if (vis_py_started) {
        return 0;
    }
#if defined(_WIN32)
    if (vis_py_windows_console_guard_error != NULL) {
        vis_py_copy_out(vis_py_windows_console_guard_error, out, cap);
        return VIS_PY_ERR_INIT;
    }
#endif
#if defined(__linux__)
    /* FFM loads this cdylib RTLD_LOCAL. Binary extension modules intentionally leave
       CPython C-API references unresolved and expect the embedding process to export
       them globally, so promote the already-loaded adjacent libpython before import. */
    if (vis_py_global_libpython == NULL) {
        vis_py_global_libpython = dlopen(VIS_PY_LIBPYTHON, RTLD_NOW | RTLD_GLOBAL);
        if (vis_py_global_libpython == NULL) {
            vis_py_copy_out(dlerror(), out, cap);
            return VIS_PY_ERR_INIT;
        }
    }
#endif
    if (!vis_py_inittab && PyImport_AppendInittab("_vis_fs", vis_py_fs_init) != 0) {
        vis_py_copy_out("PyImport_AppendInittab refused _vis_fs", out, cap);
        return VIS_PY_ERR_INIT;
    }
    if (!vis_py_inittab && PyImport_AppendInittab("_vis_host", vis_py_host_init) != 0) {
        vis_py_copy_out("PyImport_AppendInittab refused _vis_host", out, cap);
        return VIS_PY_ERR_INIT;
    }
    vis_py_inittab = 1;
    if (PySys_AddAuditHook(vis_py_audit, NULL) != 0) {
        vis_py_copy_out("PySys_AddAuditHook was refused", out, cap);
        return VIS_PY_ERR_INIT;
    }
    snprintf(vis_py_pycache_prefix, sizeof vis_py_pycache_prefix, "%s",
             pycache_prefix != NULL ? pycache_prefix : "");
    if ((home == NULL || home[0] == '\0') && (executable == NULL || executable[0] == '\0') &&
        vis_py_pycache_prefix[0] == '\0') {
        Py_InitializeEx(0);
    } else {
        PyConfig_InitPythonConfig(&config);
        /* Match Py_InitializeEx(0): an embedded interpreter must not take the
           host process's signal handlers away from the JVM. */
        config.install_signal_handlers = 0;
        status = PyStatus_Ok();
        if (home != NULL && home[0] != '\0') {
            status = PyConfig_SetBytesString(&config, &config.home, home);
        }
        if (!PyStatus_Exception(status) && executable != NULL && executable[0] != '\0') {
            status = PyConfig_SetBytesString(&config, &config.executable, executable);
            if (!PyStatus_Exception(status)) {
                status = PyConfig_SetBytesString(&config, &config.base_executable, executable);
            }
        }
        if (!PyStatus_Exception(status) && vis_py_pycache_prefix[0] != '\0') {
            status = PyConfig_SetBytesString(&config, &config.pycache_prefix,
                                             vis_py_pycache_prefix);
        }
        if (!PyStatus_Exception(status)) {
            status = Py_InitializeFromConfig(&config);
        }
        PyConfig_Clear(&config);
        if (PyStatus_Exception(status)) {
            vis_py_copy_out(status.err_msg == NULL ? "Py_InitializeFromConfig failed" : status.err_msg,
                            out, cap);
            return VIS_PY_ERR_INIT;
        }
    }
    if (!Py_IsInitialized()) {
        vis_py_copy_out("the interpreter did not start", out, cap);
        return VIS_PY_ERR_INIT;
    }
    if (vis_py_install_scan_guard(home) != 0) {
        vis_py_take_error(out, cap);
        (void)PyEval_SaveThread();
        return VIS_PY_ERR_INIT;
    }
#if defined(_WIN32)
    vis_py_windows_console_guard_error = vis_py_install_windows_console_guard();
    if (vis_py_windows_console_guard_error != NULL) {
        vis_py_copy_out(vis_py_windows_console_guard_error, out, cap);
        PyErr_Clear();
        (void)PyEval_SaveThread();
        return VIS_PY_ERR_INIT;
    }
#endif
    vis_py_started = 1;
    vis_py_record(VIS_PY_LOG_INFO, "init", "\"cap\":%d,\"workers\":%d", vis_py_thread_cap,
                  vis_py_worker_target());
    /* Hand the GIL back. `Py_InitializeEx` leaves it HELD by the thread that
       started the interpreter; keeping it that way would force every entry point
       onto that one thread, and a host upcall parking it would stall every other
       session. So initialization ends here and each entry point takes the GIL
       for itself - the ordinary embedding shape. */
    (void)PyEval_SaveThread();
    return 0;
}

/* The running interpreter's version string, e.g. "3.14.6 (main, ...)". */
VIS_PY_EXPORT int vispython_version(char *out, int cap)
{
    if (!vis_py_started) {
        return VIS_PY_ERR_INIT;
    }
    return vis_py_copy_out(Py_GetVersion(), out, cap);
}

/* Resolve the module a call runs in. An empty or NULL name means `__main__`;
   any other name is created on first use, which is how the host gets one
   isolated namespace per sandbox SESSION out of a single interpreter. Sessions
   are module namespaces, not sub-interpreters: they share imported modules (so
   the second session pays nothing to import json) while keeping their own
   globals. Returns a borrowed dict, or NULL with the error taken. */
static PyObject *vis_py_namespace(const char *module_name, char *out, int cap)
{
    PyObject *module, *globals;
    const char *name = (module_name == NULL || module_name[0] == '\0') ? "__main__" : module_name;

    module = PyImport_AddModule(name);
    if (module == NULL) {
        vis_py_take_error(out, cap);
        return NULL;
    }
    globals = PyModule_GetDict(module);
    if (PyDict_GetItemString(globals, "__builtins__") == NULL) {
        if (PyDict_SetItemString(globals, "__builtins__", PyEval_GetBuiltins()) != 0) {
            vis_py_take_error(out, cap);
            return NULL;
        }
    }
    return globals;
}

/* Evaluate `code` as an EXPRESSION in `module_name` and write str(result).
   Statements belong in vispython_exec; keeping the two apart is what lets the
   JVM side stay free of Py_eval_input / Py_file_input constants. */
static int vis_py_eval_locked(const char *module_name, const char *code, char *out, int cap)
{
    PyObject *globals, *result, *text;
    const char *utf8;
    int written;
    globals = vis_py_namespace(module_name, out, cap);
    if (globals == NULL) {
        return VIS_PY_ERR_PYTHON;
    }
    result = PyRun_String(code, Py_eval_input, globals, globals);
    if (result == NULL) {
        vis_py_take_error(out, cap);
        return VIS_PY_ERR_PYTHON;
    }
    text = PyObject_Str(result);
    utf8 = (text == NULL) ? NULL : PyUnicode_AsUTF8(text);
    written = vis_py_copy_out(utf8 == NULL ? "" : utf8, out, cap);
    Py_XDECREF(text);
    Py_DECREF(result);
    return written;
}

/* Run `code` as a module body in `module_name`, for its side effects. */
static int vis_py_exec_locked(const char *module_name, const char *code, char *out, int cap)
{
    PyObject *globals, *result;
    globals = vis_py_namespace(module_name, out, cap);
    if (globals == NULL) {
        return VIS_PY_ERR_PYTHON;
    }
    result = PyRun_String(code, Py_file_input, globals, globals);
    if (result == NULL) {
        vis_py_take_error(out, cap);
        return VIS_PY_ERR_PYTHON;
    }
    Py_DECREF(result);
    return 0;
}

/* Active run and run-block calls, most recent first, under the GIL. An
   interrupt that reaches the interpreter after a call leaves must not arm its
   thread for the next call. Entries live on the calling C stack. */
typedef struct vis_py_active_call {
    unsigned long ident;
    int legacy; /* eligible for an interrupt without a target */
    struct vis_py_active_call *next;
} vis_py_active_call;

static vis_py_active_call *vis_py_calls = NULL;

static void vis_py_call_enter(vis_py_active_call *call, int legacy)
{
    call->ident = PyThread_get_thread_ident();
    call->legacy = legacy;
    call->next = vis_py_calls;
    vis_py_calls = call;
}

static void vis_py_call_leave(vis_py_active_call *call)
{
    vis_py_active_call **link;

    for (link = &vis_py_calls; *link != NULL; link = &(*link)->next) {
        if (*link == call) {
            *link = call->next;
            break;
        }
    }
    PyThreadState_SetAsyncExc(call->ident, NULL);
}

/* Stop every batch `owner` waits on and name the threads running its thunks,
   `owner` aside. Needs the GIL, which a thunk holds when it starts, so each
   thunk is either named here or finds its batch stopped and never starts. The
   broadcast wakes the `par` waiting on the batch: it runs no Python while it
   waits, so it would not see the exception raised in its own thread. */
static int vis_py_interrupt_batches(unsigned long owner, PyObject *exc,
                                    unsigned long *runner, int cap)
{
    vis_py_batch *batch;
    unsigned long thread;
    int named = 0;
    int i;

    pthread_mutex_lock(&vis_py_pool.lock);
    for (batch = vis_py_pool.batches; batch != NULL; batch = batch->next) {
        if (batch->owner != owner) {
            continue;
        }
        batch->stopped = 1;
        if (batch->interrupt == NULL) {
            batch->interrupt = Py_NewRef(exc);
        }
        for (i = 0; i < batch->count; i++) {
            thread = batch->task[i].runner;
            if (thread != 0 && thread != owner && named < cap) {
                runner[named++] = thread;
            }
        }
    }
    pthread_cond_broadcast(&vis_py_pool.finished);
    pthread_mutex_unlock(&vis_py_pool.lock);
    return named;
}

/* Raise in thread `target` and in each thread that runs a thunk of a batch
   it waits on. A legacy interrupt selects the most recent active call. */
static int vis_py_interrupt_target(unsigned long target, int latest, int cancel,
                                   char *out, int cap)
{
    PyGILState_STATE gil = PyGILState_Ensure();
    vis_py_active_call *call;
    PyObject *module;
    PyObject *exc;
    unsigned long runner[VIS_PY_WORKERS_MAX];
    int runners = 0;
    int landed = 0;
    int i;

    if (cancel) {
        module = PyImport_ImportModule("asyncio.exceptions");
        exc = module == NULL ? NULL : PyObject_GetAttrString(module, "CancelledError");
        Py_XDECREF(module);
        if (exc == NULL) {
            vis_py_take_error(out, cap);
            PyGILState_Release(gil);
            return VIS_PY_ERR_PYTHON;
        }
        if (!PyExceptionClass_Check(exc)) {
            Py_DECREF(exc);
            vis_py_copy_out("asyncio.CancelledError is not an exception class", out, cap);
            PyGILState_Release(gil);
            return VIS_PY_ERR_PYTHON;
        }
    } else {
        exc = Py_NewRef(PyExc_KeyboardInterrupt);
    }
    for (call = vis_py_calls; call != NULL; call = call->next) {
        if (latest ? call->legacy : call->ident == target) {
            landed = PyThreadState_SetAsyncExc(call->ident, exc);
            runners = vis_py_interrupt_batches(call->ident, exc, runner, VIS_PY_WORKERS_MAX);
            for (i = 0; i < runners; i++) {
                PyThreadState_SetAsyncExc(runner[i], exc);
            }
            break;
        }
    }
    Py_DECREF(exc);
    PyGILState_Release(gil);
    vis_py_record(VIS_PY_LOG_WARN, "interrupt", "\"threads\":%d,\"thunks\":%d", landed, runners);
    return vis_py_copy_out(landed > 0 ? "1" : "0", out, cap);
}

/* Raise `KeyboardInterrupt` in the thread running guest code, answering "1" when
   a thread state took it and "0" when there was nothing to interrupt.

   The one way OUT of a runaway block. `Thread.interrupt` cannot reach guest
   code, and the host's own worker future only cancels the JAVA side: the block
   keeps burning a core until the process dies. CPython delivers an async
   exception at a bytecode boundary, so a spinning `while True:` unwinds, its
   `finally` blocks run and the session stays usable - while a thread blocked in
   a host call or inside C sees it only when it returns, which is why the caller
   treats "0", and a block that keeps running, as the interpreter it can no
   longer reach.

   A block waiting in `par` is such a thread, and its batch would settle only
   when the slowest thunk did. So the interrupt also stops every batch that
   thread waits on - nothing of it starts any more - and raises in each thread
   running one of its thunks, which unwind the same way.

   Called from ANY thread, and never from the one it interrupts: it takes the GIL
   the running block keeps dropping at its switch interval. */
VIS_PY_EXPORT int vispython_interrupt(char *out, int cap)
{
    if (!vis_py_started) {
        return VIS_PY_ERR_INIT;
    }
    return vis_py_interrupt_target(0, 1, 0, out, cap);
}

/* The interpreter thread ident of the CALLING thread, as decimal text. A host
   that runs several calls at once keeps it per call, so it can later stop ONE
   call with `vispython_interrupt_thread`. It needs no GIL. */
VIS_PY_EXPORT int vispython_thread(char *out, int cap)
{
    char text[32];

    snprintf(text, sizeof text, "%lu", PyThread_get_thread_ident());
    return vis_py_copy_out(text, out, cap);
}

/* `vispython_interrupt` for the ONE thread `ident` (from `vispython_thread`),
   not for the last thread that started a run. `cancel` raises CancelledError;
   `interrupt` raises KeyboardInterrupt. Answers "1" when a thread state took
   the exception. The caller must make sure that `ident` still runs the call
   it means to stop. */
VIS_PY_EXPORT int vispython_interrupt_thread(const char *ident, const char *kind,
                                            char *out, int cap)
{
    if (!vis_py_started) {
        return VIS_PY_ERR_INIT;
    }
    if (strcmp(kind, "cancel") != 0 && strcmp(kind, "interrupt") != 0) {
        vis_py_copy_out("interrupt kind must be cancel or interrupt", out, cap);
        return VIS_PY_ERR_PYTHON;
    }
    return vis_py_interrupt_target(strtoul(ident, NULL, 10), 0,
                                   strcmp(kind, "cancel") == 0, out, cap);
}

/* Run `code` the way the sandbox does: statements execute, and the value of a
   trailing EXPRESSION is what comes back. The split is Python's own `ast` work,
   so it lives in `vis_runtime.run`. The value comes back as JSON text, because
   the ABI carries strings and the host reads data, not a repr; this function
   only hands the source over as a Python string, never as interpolated text. */
static int vis_py_run_locked(const char *module_name, const char *code, char *out, int cap)
{
    vis_py_active_call call;
    PyObject *globals, *runtime, *result, *text;
    const char *utf8;
    long long began;
    int written;
    began = vis_py_now_ms();
    globals = vis_py_namespace(module_name, out, cap);
    if (globals == NULL) {
        return VIS_PY_ERR_PYTHON;
    }
    runtime = PyImport_ImportModule("vis_runtime");
    if (runtime == NULL) {
        vis_py_take_error(out, cap);
        return VIS_PY_ERR_PYTHON;
    }
    vis_py_call_enter(&call, 1);
    result = PyObject_CallMethod(runtime, "run_json", "sO", code, globals);
    vis_py_call_leave(&call);
    Py_DECREF(runtime);
    if (result == NULL) {
        vis_py_take_error(out, cap);
        vis_py_record(VIS_PY_LOG_WARN, "run_failed", "\"session\":\"%s\",\"ms\":%lld",
                      vis_py_session_name(module_name), vis_py_now_ms() - began);
        return VIS_PY_ERR_PYTHON;
    }
    text = PyObject_Str(result);
    utf8 = (text == NULL) ? NULL : PyUnicode_AsUTF8(text);
    written = vis_py_copy_out(utf8 == NULL ? "" : utf8, out, cap);
    Py_XDECREF(text);
    Py_DECREF(result);
    vis_py_record(VIS_PY_LOG_DEBUG, "run", "\"session\":\"%s\",\"ms\":%lld",
                  vis_py_session_name(module_name), vis_py_now_ms() - began);
    return written;
}

/* Run `code` as a sandbox BLOCK: the runtime's own `__vis_run_async__` under
   captured stdout, with the reapers at the boundary. Policy is Python's
   (`vis_runtime.run_block`); this only carries the source over and brings the
   JSON object — stdout and error — back. */
static int vis_py_run_block_locked(const char *module_name, const char *code, char *out, int cap)
{
    vis_py_active_call call;
    PyObject *globals, *runtime, *result, *text;
    const char *utf8;
    long long began;
    int written;
    began = vis_py_now_ms();
    globals = vis_py_namespace(module_name, out, cap);
    if (globals == NULL) {
        return VIS_PY_ERR_PYTHON;
    }
    runtime = PyImport_ImportModule("vis_runtime");
    if (runtime == NULL) {
        vis_py_take_error(out, cap);
        return VIS_PY_ERR_PYTHON;
    }
    vis_py_call_enter(&call, 1);
    result = PyObject_CallMethod(runtime, "run_block_json", "sO", code, globals);
    vis_py_call_leave(&call);
    Py_DECREF(runtime);
    if (result == NULL) {
        vis_py_take_error(out, cap);
        vis_py_record(VIS_PY_LOG_WARN, "block_failed", "\"session\":\"%s\",\"ms\":%lld",
                      vis_py_session_name(module_name), vis_py_now_ms() - began);
        return VIS_PY_ERR_PYTHON;
    }
    text = PyObject_Str(result);
    utf8 = (text == NULL) ? NULL : PyUnicode_AsUTF8(text);
    written = vis_py_copy_out(utf8 == NULL ? "" : utf8, out, cap);
    Py_XDECREF(text);
    Py_DECREF(result);
    vis_py_record(VIS_PY_LOG_INFO, "block", "\"session\":\"%s\",\"ms\":%lld,\"bytes\":%d",
                  vis_py_session_name(module_name), vis_py_now_ms() - began,
                  code == NULL ? 0 : (int)strlen(code));
    return written;
}

/* The four entry points that RUN Python code. Each takes and releases the
   GIL on its caller. The call id is borrowed for this downcall only: all pool
   thunks finish before it returns. The `_locked` bodies need the GIL. */
VIS_PY_EXPORT int vispython_eval(const char *module_name, const char *code, const char *call_id,
                                  char *out, int cap)
{
    vis_py_active_call call;
    PyGILState_STATE gil;
    int status;

    if (!vis_py_started) {
        return VIS_PY_ERR_INIT;
    }
    gil = PyGILState_Ensure();
    vis_py_run_push(module_name, call_id);
    vis_py_call_enter(&call, 0);
    status = vis_py_eval_locked(module_name, code, out, cap);
    vis_py_call_leave(&call);
    vis_py_run_pop();
    PyGILState_Release(gil);
    return status;
}

VIS_PY_EXPORT int vispython_exec(const char *module_name, const char *code, const char *call_id,
                                  char *out, int cap)
{
    vis_py_active_call call;
    PyGILState_STATE gil;
    int status;

    if (!vis_py_started) {
        return VIS_PY_ERR_INIT;
    }
    gil = PyGILState_Ensure();
    vis_py_run_push(module_name, call_id);
    vis_py_call_enter(&call, 0);
    status = vis_py_exec_locked(module_name, code, out, cap);
    vis_py_call_leave(&call);
    vis_py_run_pop();
    PyGILState_Release(gil);
    return status;
}

VIS_PY_EXPORT int vispython_run(const char *module_name, const char *code, const char *call_id,
                                 char *out, int cap)
{
    PyGILState_STATE gil;
    int status;

    if (!vis_py_started) {
        return VIS_PY_ERR_INIT;
    }
    gil = PyGILState_Ensure();
    vis_py_run_push(module_name, call_id);
    status = vis_py_run_locked(module_name, code, out, cap);
    vis_py_run_pop();
    PyGILState_Release(gil);
    return status;
}

VIS_PY_EXPORT int vispython_run_block(const char *module_name, const char *code, const char *call_id,
                                       char *out, int cap)
{
    PyGILState_STATE gil;
    int status;
    vis_py_scan_budget *previous;

    if (!vis_py_started) {
        return VIS_PY_ERR_INIT;
    }
    gil = PyGILState_Ensure();
    previous = vis_py_scan_current;
    if (previous == NULL) {
        vis_py_scan_current = calloc(1, sizeof *vis_py_scan_current);
        if (vis_py_scan_current == NULL) {
            PyErr_NoMemory();
            vis_py_take_error(out, cap);
            PyGILState_Release(gil);
            return VIS_PY_ERR_PYTHON;
        }
        vis_py_scan_current->remaining = VIS_PY_SCAN_ENTRIES;
        vis_py_scan_current->references = 1;
    }
    vis_py_run_push(module_name, call_id);
    status = vis_py_run_block_locked(module_name, code, out, cap);
    vis_py_run_pop();
    if (previous == NULL) vis_py_scan_release(vis_py_scan_current);
    vis_py_scan_current = previous;
    PyGILState_Release(gil);
    return status;
}

