#include "course_periodic.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "los_sem.h"
#include "los_task.h"
#include "los_tick.h"
#include "ohos_init.h"
#include "shcmd.h"

#define PERIODIC_TASKS 3U
#define PERIODIC_MAX_COUNT 500U
#define PERIODIC_MAX_ROUNDS 100U
#define PERIODIC_STACK_SIZE 4096U
#define PERIODIC_LOAD_LIGHT_ITERS 430000U
#define PERIODIC_LOAD_HEAVY_ITERS 6900000U
#define PERIODIC_BUILD_ID 0x12a10004U
#define PERIODIC_TICK_HZ 100U
#define PERIODIC_TICK_MS 10U
#define PERIODIC_DONE_GRACE_TICKS 200U
#define PERIODIC_START_GRACE_TICKS 100U

#if LOSCFG_BASE_CORE_TICK_PER_SECOND != PERIODIC_TICK_HZ
#error course_periodic requires a 100 Hz system tick
#endif

typedef enum {
    PERIODIC_REL,
    PERIODIC_ABS,
} PeriodicMode;

typedef enum {
    PERIODIC_LIGHT,
    PERIODIC_HEAVY,
} PeriodicLoad;

typedef struct {
    CHAR *name;
    UINT32 period;
    UINT16 priority;
} PeriodicTask;

typedef struct {
    UINT32 planned;
    UINT32 actual;
    UINT32 exec;
    UINT32 skipped;
} PeriodicRow;

typedef struct {
    UINT32 taskId;
    UINT32 count;
    UINT32 error;
    BOOL owned;
} PeriodicWorker;

typedef struct {
    UINT32 base;
    UINT32 count;
    UINT32 iterations;
    UINT32 start;
    UINT32 done;
    PeriodicMode mode;
    BOOL startOwned;
    BOOL doneOwned;
    PeriodicWorker workers[PERIODIC_TASKS];
} PeriodicRun;

typedef struct {
    const CHAR *stage;
    const CHAR *message;
    UINT32 error;
} PeriodicResult;

static const PeriodicTask g_tasks[PERIODIC_TASKS] = {
    {"Peri50", 5, 4},
    {"Peri100", 10, 5},
    {"Peri200", 20, 6},
};
static const CHAR *const g_modeNames[] = {"rel", "abs"};
static const CHAR *const g_loadNames[] = {"light", "heavy"};
static PeriodicRow g_rows[PERIODIC_TASKS][PERIODIC_MAX_COUNT];
static PeriodicRun g_run;

static UINT32 PeriodicError(const CHAR *stage, UINT32 code, const CHAR *msg)
{
    printf("PERIODIC_ERROR stage=%s code=%u msg=%s\n", stage, code, msg);
    return 1;
}

static BOOL PeriodicAsciiDigit(CHAR c)
{
    return c >= '0' && c <= '9';
}

static BOOL PeriodicParseNumber(const CHAR *text, UINT32 limit, UINT32 *value)
{
    if (!PeriodicAsciiDigit(*text)) {
        return FALSE;
    }
    CHAR *end = NULL;
    errno = 0;
    long number = strtol(text, &end, 10);
    if (errno != 0 || *end != '\0' || number < 1 || number > (long)limit) {
        return FALSE;
    }
    *value = (UINT32)number;
    return TRUE;
}

static BOOL PeriodicValidId(const CHAR *id)
{
    size_t length = strlen(id);
    if (length == 0 || length > 16) {
        return FALSE;
    }
    for (size_t i = 0; i < length; ++i) {
        CHAR c = id[i];
        if (!(PeriodicAsciiDigit(c) || (c >= 'A' && c <= 'Z') ||
            (c >= 'a' && c <= 'z') || c == '_')) {
            return FALSE;
        }
    }
    return TRUE;
}

static BOOL PeriodicWithinCommandLimit(const CHAR *command, UINT32 argc, const CHAR **argv)
{
    size_t length = strlen(command);
    for (UINT32 i = 0; i < argc; ++i) {
        length += 1 + strlen(argv[i]);
    }
    return length <= 48;
}

static UINT32 PeriodicTick(VOID)
{
    return (UINT32)LOS_TickCountGet();
}

static VOID PeriodicWork(UINT32 iterations, UINT32 seed)
{
    volatile UINT32 value = seed;
    for (UINT32 i = 0; i < iterations; ++i) {
        value = value * 1664525U + 1013904223U;
    }
}

static VOID *PeriodicWorkerMain(UINT32 index)
{
    PeriodicWorker *worker = &g_run.workers[index];
    UINT32 period = g_tasks[index].period;
    UINT32 result = LOS_SemPend(g_run.start, LOS_WAIT_FOREVER);

    if (result == LOS_OK) {
        UINT32 finish = g_run.base;
        for (UINT32 i = 0; i < g_run.count; ++i) {
            UINT32 planned = (g_run.mode == PERIODIC_REL) ? finish + period :
                g_run.base + (i + 1) * period;
            UINT32 now = PeriodicTick();
            /* A skipped period moves the wake-up, while planned stays on the strategy grid. */
            UINT32 next = planned;
            UINT32 skipped = 0;
            if ((INT32)(now - next) >= 0) {
                skipped = (now - next) / period + 1;
                next += skipped * period;
            }

            result = LOS_TaskDelay(next - now);
            if (result != LOS_OK) {
                break;
            }
            UINT32 actual = PeriodicTick();
            PeriodicWork(g_run.iterations, actual + index);
            finish = PeriodicTick();
            g_rows[index][i] = (PeriodicRow){planned, actual, finish - actual, skipped};
            worker->count = i + 1;
        }
    }

    worker->error = result;
    UINT32 posted = LOS_SemPost(g_run.done);
    if (posted != LOS_OK) {
        worker->error = posted;
    }
    /* LiteOS-M calls LOS_TaskDelete on return. The controller joins to reclaim the stack. */
    return NULL;
}

static UINT32 PeriodicActive(VOID)
{
    UINT32 active = 0;
    for (UINT32 i = 0; i < PERIODIC_TASKS; ++i) {
        if (g_run.workers[i].owned) {
            ++active;
        }
    }
    return active;
}

static UINT32 PeriodicCleanup(BOOL finished)
{
    UINT32 error = LOS_OK;
    for (UINT32 i = 0; i < PERIODIC_TASKS; ++i) {
        PeriodicWorker *worker = &g_run.workers[i];
        if (!worker->owned) {
            continue;
        }
        UINT32 result = finished ? LOS_TaskJoin(worker->taskId, NULL) : LOS_TaskDelete(worker->taskId);
        if (!finished && result == LOS_ERRNO_TSK_ALREADY_EXIT) {
            result = LOS_TaskJoin(worker->taskId, NULL);
        }
        if (result == LOS_OK || result == LOS_ERRNO_TSK_NOT_CREATED) {
            worker->owned = FALSE;
        } else {
            error = result;
        }
    }
    if (PeriodicActive() != 0) {
        return error;
    }

    if (g_run.doneOwned) {
        UINT32 result = LOS_SemDelete(g_run.done);
        if (result == LOS_OK) {
            g_run.doneOwned = FALSE;
        } else {
            error = result;
        }
    }
    if (g_run.startOwned) {
        UINT32 result = LOS_SemDelete(g_run.start);
        if (result == LOS_OK) {
            g_run.startOwned = FALSE;
        } else {
            error = result;
        }
    }
    return error;
}

static UINT32 PeriodicCreate(VOID)
{
    UINT32 result = LOS_SemCreate(0, &g_run.start);
    if (result != LOS_OK) {
        return result;
    }
    g_run.startOwned = TRUE;

    result = LOS_SemCreate(0, &g_run.done);
    if (result != LOS_OK) {
        return result;
    }
    g_run.doneOwned = TRUE;

    for (UINT32 i = 0; i < PERIODIC_TASKS; ++i) {
        TSK_INIT_PARAM_S params = {0};
        params.pfnTaskEntry = PeriodicWorkerMain;
        params.usTaskPrio = g_tasks[i].priority;
        params.uwArg = i;
        params.uwStackSize = PERIODIC_STACK_SIZE;
        params.pcName = g_tasks[i].name;
        params.uwResved = LOS_TASK_ATTR_JOINABLE;
        result = LOS_TaskCreate(&g_run.workers[i].taskId, &params);
        if (result != LOS_OK) {
            return result;
        }
        g_run.workers[i].owned = TRUE;
    }
    return LOS_OK;
}

static UINT32 PeriodicAwaitStart(VOID)
{
    /* The shell has priority 3. Yield until all lower-priority workers pend. */
    for (UINT32 retry = 0; retry < PERIODIC_START_GRACE_TICKS; ++retry) {
        UINT32 pending = 0;
        for (UINT32 i = 0; i < PERIODIC_TASKS; ++i) {
            UINT32 status;
            UINT32 result = LOS_TaskStatusGet(g_run.workers[i].taskId, &status);
            if (result != LOS_OK) {
                return result;
            }
            if (status & OS_TASK_STATUS_PEND) {
                ++pending;
            }
        }
        if (pending == PERIODIC_TASKS) {
            return LOS_OK;
        }
        UINT32 result = LOS_TaskDelay(1);
        if (result != LOS_OK) {
            return result;
        }
    }
    return LOS_NOK;
}

static UINT32 PeriodicMeasure(VOID)
{
    UINT32 result = PeriodicAwaitStart();
    if (result != LOS_OK) {
        return result;
    }
    LOS_TaskLock();
    g_run.base = PeriodicTick();
    for (UINT32 i = 0; i < PERIODIC_TASKS; ++i) {
        result = LOS_SemPost(g_run.start);
        if (result != LOS_OK) {
            break;
        }
    }
    LOS_TaskUnlock();
    if (result != LOS_OK) {
        return result;
    }

    /* Permit scheduling interference while bounding wait on a broken worker. */
    UINT32 timeout = 2 * g_run.count * g_tasks[PERIODIC_TASKS - 1].period + PERIODIC_DONE_GRACE_TICKS;
    for (UINT32 i = 0; i < PERIODIC_TASKS; ++i) {
        result = LOS_SemPend(g_run.done, timeout);
        if (result != LOS_OK) {
            return result;
        }
    }
    return LOS_OK;
}

static PeriodicResult PeriodicExecute(PeriodicMode mode, PeriodicLoad load, UINT32 count)
{
    UINT32 result = PeriodicCleanup(FALSE);
    if (result != LOS_OK) {
        return (PeriodicResult){"run", "previous_cleanup", result};
    }
    memset(&g_run, 0, sizeof(g_run));
    g_run.mode = mode;
    g_run.count = count;
    g_run.iterations = (load == PERIODIC_LIGHT) ? PERIODIC_LOAD_LIGHT_ITERS : PERIODIC_LOAD_HEAVY_ITERS;

    PeriodicResult status = {"create", "resource", PeriodicCreate()};
    BOOL finished = FALSE;
    if (status.error == LOS_OK) {
        status = (PeriodicResult){"run", "measure", PeriodicMeasure()};
        finished = status.error == LOS_OK;
    }

    result = PeriodicCleanup(finished);
    if (result != LOS_OK) {
        return (PeriodicResult){"run", "cleanup", result};
    }
    if (finished) {
        for (UINT32 i = 0; i < PERIODIC_TASKS; ++i) {
            const PeriodicWorker *worker = &g_run.workers[i];
            if (worker->error != LOS_OK) {
                return (PeriodicResult){"run", "worker", worker->error};
            }
            if (worker->count != count) {
                return (PeriodicResult){"dump", "row_count", 1};
            }
        }
    }
    return status;
}

static UINT32 PeriodicInfo(UINT32 argc, const CHAR **argv)
{
    (void)argv;
    if (argc != 0) {
        return PeriodicError("parse", 1, "arguments");
    }
    printf("PERIODIC_INFO build_id=%08x tick_hz=100 tick_ms=10 prio_dir=lower_is_higher\n", PERIODIC_BUILD_ID);
    for (UINT32 i = 0; i < PERIODIC_TASKS; ++i) {
        const PeriodicTask *task = &g_tasks[i];
        printf("PERIODIC_TASK task_id=%u period_ms=%u period_ticks=%u prio=%u name=%s\n",
            i + 1, task->period * PERIODIC_TICK_MS, task->period, (UINT32)task->priority, task->name);
    }
    printf("PERIODIC_INFO_END status=PASS\n");
    return 0;
}

static VOID PeriodicDump(const CHAR *id, PeriodicMode mode, PeriodicLoad load, UINT32 count)
{
    UINT32 overruns[PERIODIC_TASKS] = {0};
    INT32 minLate[PERIODIC_TASKS] = {0};
    INT32 maxLate[PERIODIC_TASKS] = {0};
    INT32 finalDrift[PERIODIC_TASKS] = {0};

    printf("PERIODIC_BEGIN run_id=%s mode=%s load=%s count=%u tick_hz=100 base_tick=%u\n",
        id, g_modeNames[mode], g_loadNames[load], count, g_run.base);
    for (UINT32 i = 0; i < PERIODIC_TASKS; ++i) {
        UINT32 period = g_tasks[i].period;
        for (UINT32 j = 0; j < count; ++j) {
            const PeriodicRow *row = &g_rows[i][j];
            UINT32 seq = j + 1;
            INT32 late = (INT32)(row->actual - row->planned);
            INT32 drift = (INT32)(row->actual - (g_run.base + seq * period));
            overruns[i] += row->skipped;
            if (j == 0 || late < minLate[i]) {
                minLate[i] = late;
            }
            if (j == 0 || late > maxLate[i]) {
                maxLate[i] = late;
            }
            finalDrift[i] = drift;
            printf("PERIODIC_ROW,%u,%u,%u,%u,%u,%u,%d,%d,%u\n",
                i + 1, period, seq, row->planned, row->actual, row->exec, late, drift, row->skipped);
        }
    }
    for (UINT32 i = 0; i < PERIODIC_TASKS; ++i) {
        printf("PERIODIC_SUMMARY,%u,%u,%u,%d,%d,%d\n",
            i + 1, count, overruns[i], minLate[i], maxLate[i], finalDrift[i]);
    }
    printf("PERIODIC_END run_id=%s tasks_active=0 status=PASS\n", id);
}

static UINT32 PeriodicRunCommand(UINT32 argc, const CHAR **argv)
{
    UINT32 count;
    if (argc != 4 || !PeriodicWithinCommandLimit("periodic_run", argc, argv)) {
        return PeriodicError("parse", 1, "arguments");
    }
    if (strcmp(argv[0], "rel") != 0 && strcmp(argv[0], "abs") != 0) {
        return PeriodicError("parse", 2, "mode");
    }
    if (strcmp(argv[1], "light") != 0 && strcmp(argv[1], "heavy") != 0) {
        return PeriodicError("parse", 3, "load");
    }
    if (!PeriodicParseNumber(argv[2], PERIODIC_MAX_COUNT, &count)) {
        return PeriodicError("parse", 4, "count");
    }
    if (!PeriodicValidId(argv[3])) {
        return PeriodicError("parse", 5, "run_id");
    }

    PeriodicMode mode = strcmp(argv[0], "abs") == 0 ? PERIODIC_ABS : PERIODIC_REL;
    PeriodicLoad load = strcmp(argv[1], "heavy") == 0 ? PERIODIC_HEAVY : PERIODIC_LIGHT;
    PeriodicResult status = PeriodicExecute(mode, load, count);
    if (status.error != LOS_OK) {
        return PeriodicError(status.stage, status.error, status.message);
    }
    PeriodicDump(argv[3], mode, load, count);
    return 0;
}

static UINT32 PeriodicStress(UINT32 argc, const CHAR **argv)
{
    UINT32 rounds;
    if (argc != 2 || !PeriodicWithinCommandLimit("periodic_stress", argc, argv)) {
        return PeriodicError("parse", 1, "arguments");
    }
    if (!PeriodicParseNumber(argv[0], PERIODIC_MAX_ROUNDS, &rounds)) {
        return PeriodicError("parse", 4, "rounds");
    }
    if (!PeriodicValidId(argv[1])) {
        return PeriodicError("parse", 5, "run_id");
    }

    UINT32 leaked = 0;
    BOOL passed = TRUE;
    for (UINT32 round = 1; round <= rounds; ++round) {
        PeriodicResult result = PeriodicExecute(PERIODIC_ABS, PERIODIC_LIGHT, 2);
        UINT32 active = PeriodicActive();
        BOOL ok = result.error == LOS_OK && active == 0;
        leaked += active;
        passed = passed && ok;
        printf("PERIODIC_STRESS_ROUND,%u,%s,%u\n", round, ok ? "PASS" : "FAIL", active);
    }
    printf("PERIODIC_STRESS_END run_id=%s rounds=%u leaked=%u status=%s\n",
        argv[1], rounds, leaked, passed ? "PASS" : "FAIL");
    return passed ? 0 : 1;
}

static VOID *PeriodicRegister(UINT32 arg)
{
    (void)arg;
    UINT32 result = OsShellInit();
    if (result == LOS_OK) {
        result = osCmdReg(CMD_TYPE_EX, "periodic_info", XARGS, PeriodicInfo);
    }
    if (result == LOS_OK) {
        result = osCmdReg(CMD_TYPE_EX, "periodic_run", XARGS, PeriodicRunCommand);
    }
    if (result == LOS_OK) {
        result = osCmdReg(CMD_TYPE_EX, "periodic_stress", XARGS, PeriodicStress);
    }
    if (result != LOS_OK) {
        PeriodicError("create", result, "shell_registration");
    }
    return NULL;
}

VOID CoursePeriodicInit(VOID)
{
    TSK_INIT_PARAM_S params = {0};
    UINT32 taskId;
    params.pfnTaskEntry = PeriodicRegister;
    params.usTaskPrio = 2;
    params.uwStackSize = PERIODIC_STACK_SIZE;
    params.pcName = "PeriodicInit";
    UINT32 result = LOS_TaskCreate(&taskId, &params);
    if (result != LOS_OK) {
        PeriodicError("create", result, "init_task");
    }
}

SYS_RUN(CoursePeriodicInit);
