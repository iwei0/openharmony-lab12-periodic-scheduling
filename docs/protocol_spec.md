# Lab 12 串口协议规范（Guest `course_periodic` ⇄ Host 测试脚本）

版本：v1.0（Phase 1B 冻结版）
适用范围：OpenHarmony LiteOS-M，RISC-V32 QEMU virt，128 MiB，tick 100 Hz。

本文档是 **Guest 侧实现（Phase 2）** 与 **Host 侧测试/分析脚本（本阶段）** 之间唯一的事实来源。
双方任何一方不得单方面更改字段、顺序、单位或标记；如需变更，先改本文档并同步 `scripts/run_lab12_tests.py` 的解析器与 `scripts/analyze_lab12.py` 的重算逻辑。

---

## 1. 物理通道与帧格式

| 项目 | 约定 |
| --- | --- |
| 通道 | QEMU `-serial stdio`（Host 侧通过子进程 stdin/stdout 交互） |
| 编码 | ASCII，可打印字符，UTF-8 兼容 |
| 行结束 | Host 发送命令以 **单个 CR (`\r`, 0x0D)** 结尾 |
| 回显 | Shell 会回显输入行，解析器只匹配结构化标记，不依赖回显内容 |
| 提示符 | 命令完成后回到 `OHOS # ` |
| 命令长度 | LiteOS-M Shell 命令缓冲区 64 B。**所有命令 ≤ 48 字节**（含结尾 `\r` 之外的字符），超出即拒绝 |
| 输出约束 | 运行期（采集阶段）**禁止逐条打印**；所有记录先进 RAM 缓冲，结束后一次性 dump |

命令参数以单个空格分隔，区分大小写，全部小写。

---

## 2. 时间基准与计时口径

- tick 频率 `tick_hz = 100`，`tick_ms = 10`。所有 tick 值为 `LOS_TickCountGet()` 的 32 位无符号值（dump 时转为无符号十进制）。
- **`base_tick`（全局锚点）**：三个周期任务以「创建后立即阻塞在启动信号量上」的方式初始化；主控在三个任务全部创建完成后读取一次 `LOS_TickCountGet()` 作为 `base_tick`，随后连续 `LOS_SemPost` 三次释放三个任务。
  - 该约定保证三个任务**同一 tick 起跑**，否则绝对模式首个释放会因创建先后产生伪迟到/伪 overrun。
- **理想释放网格**：对周期为 `P` 的任务，第 `k` 次释放（`k = 1..count`）的理想时刻恒为
  `ideal_tick(k) = base_tick + k * P`。
  该网格在两种策略下**定义相同**，因此漂移可直接横向比较。

---

## 3. 任务、优先级与负载

| task_id | 周期 | period_ticks | 优先级（RMS） | 任务名（`pcName`） |
| ---: | ---: | ---: | ---: | --- |
| 1 | 50 ms | 5 | 最高，`prio = 4` | `Peri50` |
| 2 | 100 ms | 10 | 中，`prio = 5` | `Peri100` |
| 3 | 200 ms | 20 | 最低，`prio = 6` | `Peri200` |

- LiteOS-M 中**数值越小优先级越高**，因此报告字段为 `prio_dir=lower_is_higher`。
- 任务名固定为上表，Host 侧在压力测试后用 `task` 命令检索这三个名字，作为「无残留」的独立证据。
- 栈大小 4096 B，每个任务独立。

### 3.1 负载剖面（light / heavy）

负载是**有界**的纯计算循环，不做系统调用、不打印：

| 名称 | 目标单次执行时间 | 设计总利用率 U |
| --- | --- | --- |
| `light` | 0 ~ 1 tick（< 10 ms） | ≈ 5 % |
| `heavy` | 2 ~ 3 ticks（20 ~ 30 ms） | ≈ 70 ~ 85 % |

`U = Σ(exec/period)`。`heavy` 必须 **小于 50 ms 任务周期**（即 exec ≤ 4 ticks），否则视为配置错误（会导致 50 ms 任务必然 overrun，掩盖策略差异）。
具体迭代次数由 Phase 2 用编译期常量给定（如 `PERIODIC_LOAD_LIGHT_ITERS` / `PERIODIC_LOAD_HEAVY_ITERS`），Host 侧不硬编码该值，而以 `exec_ticks` 实测统计（`analyze_lab12.py` 输出 `exec_mean/exec_max`）反推标定是否达标。

### 3.2 标定闸门（Host 强制，Phase 3 前必做）

`run_lab12_tests.py --stage calib` 用 `abs/light` 与 `abs/heavy` 各 20 次释放快速探针，
在 ~1 分钟内回答「这组负载常量值不值得跑 4 小时全量」：

| 判据 | 处理 |
| --- | --- |
| 任一任务 `exec_max >= period_ticks` | **FAIL**：该任务必然 overdue，策略对比退化 |
| 总利用率 `U_heavy < 0.25` | WARN：策略差异可能被 tick 量化淹没 |
| `U_light > 0.35` | WARN：轻负载过重 |
| 重负载探针出现 overrun | WARN：说明常量偏大 |

标定通过时，脚本按线性外推给出目标利用率的建议迭代次数：

```
suggested_iters = current_iters * (target_U * mean_period / measured_mean_exec)
```

> 为什么用 `abs` 探针：绝对模式的释放时刻不累积执行时间，能把「负载」与「相对策略自身的漂移」分离，得到干净的 `exec` 估计。

---

## 4. 释放策略与超时（overrun）规则

对第 `k` 次释放：

### 4.1 相对延时（`rel`）

任务体执行完毕后调用 `LOS_TaskDelay(P)`。因此

```
planned_tick(1) = base_tick + P
planned_tick(k) = actual_tick(k-1) + exec_ticks(k-1) + P     (k ≥ 2)
```

**漂移必然累积**：每次释放残留 `exec` 个 tick 的相位误差，`drift(k) ≈ (k-1) * exec_mean`。这是该策略的核心缺陷，也是实验要量化的现象。

### 4.2 绝对时刻释放（`abs`）

```
planned_tick(k) = base_tick + k * P
```

到点前 `LOS_TaskDelay(planned_tick(k) - now)`；漂移不累积。

### 4.3 overrun（周期超时）处理——统一规则，禁止忙等

设下一释放计划时刻为 `next`，当前 tick 为 `now`：

```c
if (now < next) {
    delay = next - now;          /* 正常等待 */
    overrun = 0;
} else {
    /* 已经错过 next：统计跳过的完整周期数，直接跳到未来最近的边界 */
    skipped  = (now - next) / P + 1;
    overrun_count += skipped;
    next += skipped * P;
    delay = next - now;          /* 永远 > 0，不会忙等 */
    overrun = skipped;
}
LOS_TaskDelay(delay);            /* delay >= 1 */
```

- **不允许** `while (now < next) {}` 式自旋；不允许一次补齐多个错过的释放（重放等价于突发负载，会污染后续测量）。
- `overrun` 记入**该次释放所在行**（即被跳过周期数归属到随后那一次真实释放）。正常情况为 0。
- 绝对模式下若 `heavy` 负载使 `exec > P`，overrun 会连续出现——这是有效观测结果，不是错误。

### 4.4 派生量的唯一定义

| 字段 | 定义 | 单位 |
| --- | --- | --- |
| `lateness_ticks` | `actual_tick - planned_tick`（可负，正常 ≥ 0） | tick |
| `drift_ticks` | `actual_tick - (base_tick + seq * period_ticks)` | tick |
| `exec_ticks` | 任务体起止 `LOS_TickCountGet()` 之差 | tick |

`lateness` 衡量**调度抖动**（相对本策略自己的计划），`drift` 衡量**相对理想网格的累计相位偏移**。二者在 `rel` 模式下会分道扬镳，这正是实验的对比点。

---

## 5. 命令与线格式

### 5.1 `periodic_info`

命令（13 B）：`periodic_info`

输出（一次运行固定 5 行）：

```
PERIODIC_INFO build_id=%08x tick_hz=100 tick_ms=10 prio_dir=lower_is_higher
PERIODIC_TASK task_id=1 period_ms=50 period_ticks=5 prio=4 name=Peri50
PERIODIC_TASK task_id=2 period_ms=100 period_ticks=10 prio=5 name=Peri100
PERIODIC_TASK task_id=3 period_ms=200 period_ticks=20 prio=6 name=Peri200
PERIODIC_INFO_END status=PASS
```

- `build_id`：8 位十六进制小写，编译期常量，用于确认被测镜像与报告记录一致。
- Host 校验：`tick_hz==100`、三行 `PERIODIC_TASK`、优先级单调（id 越大 prio 越大）、`status=PASS`。

### 5.2 `periodic_run <mode> <load> <count> <run_id>`

| 参数 | 取值 | 说明 |
| --- | --- | --- |
| `mode` | `rel` \| `abs` | 释放策略 |
| `load` | `light` \| `heavy` | 负载剖面 |
| `count` | 1..500，实验要求 ≥ 300（本实验固定 **320**） | **每个任务**的释放次数 |
| `run_id` | `[A-Za-z0-9_]{1,16}` | Host 侧标识，回显于 BEGIN/END |

合法示例（均 ≤ 48 B）：

```
periodic_run rel light 320 rel_light      (37 B)
periodic_run abs heavy 320 abs_heavy      (37 B)
```

行为：
1. 创建三个任务（阻塞在启动信号量上），记录 `base_tick`，放行；
2. 运行至**三个任务各自**完成 `count` 次释放（总记录数 `3*count`）；
3. 三个任务自行退出前 `LOS_SemPost` 完成信号量；Shell 命令任务等待完成信号量；
4. 停止并**删除**三个任务，删除全部信号量/互斥量，确认 `tasks_active == 0`；
5. 一次性 dump 全部记录（此间不得插入任何调试打印）。

输出：

```
PERIODIC_BEGIN run_id=<id> mode=<rel|abs> load=<light|heavy> count=<N> tick_hz=100 base_tick=<T0>
PERIODIC_ROW,<task_id>,<period_ticks>,<seq>,<planned_tick>,<actual_tick>,<exec_ticks>,<lateness_ticks>,<drift_ticks>,<overrun>
... 共 3*N 行，按 task_id 升序、seq 升序 ...
PERIODIC_SUMMARY,<task_id>,<count>,<overruns>,<min_late>,<max_late>,<final_drift>
... 共 3 行 ...
PERIODIC_END run_id=<id> tasks_active=0 status=PASS
```

`PERIODIC_SUMMARY` 字段：该任务的释放数、overrun 总数（各行 `overrun` 之和）、`lateness` 最小/最大值、最后一次释放的 `drift`。

失败路径（单行，且**不**输出 BEGIN）：

```
PERIODIC_ERROR stage=<parse|create|run|dump> code=<int> msg=<无空格短串>
```

约束：
- 单进程只允许一个 `periodic_run` 在执行（Host 每次用全新 QEMU 实例，天然满足）；
- 记录写入 RAM 环形/线性缓冲：`3 * 320 * 24 B ≈ 23 KB`，128 MiB 下安全；缓冲上限按 `count ≤ 500` 计算（3*500*24 ≈ 36 KB）；
- 若 `count` 越界或缓冲不足，返回 `PERIODIC_ERROR stage=parse code=...`，不得部分 dump。

### 5.3 `periodic_stress <rounds> <run_id>`

| 参数 | 取值 |
| --- | --- |
| `rounds` | 1..100，实验固定 **20** |
| `run_id` | 同上 |

每轮：创建三个周期任务 → 各自至少完成 2 次释放（验证确实在跑）→ 停止 → `LOS_TaskDelete` → 删除信号量 → 校验活动任务数为 0。轮间不重建镜像、不重启 Shell。

输出：

```
PERIODIC_STRESS_ROUND,<round>,<status>,<active_after>
... 共 R 行。status ∈ PASS|FAIL。active_after = 本轮清理后仍存活的周期任务数（必须 0）
PERIODIC_STRESS_END run_id=<id> rounds=<R> leaked=<L> status=<PASS|FAIL>
```

`leaked` 为全程累计泄漏（所有轮 `active_after` 之和），**必须为 0**。
运行期不得打印每轮细节以外的内容；每轮一行是允许的（20 行，量级可忽略）。

### 5.4 错误与超时

- Guest 侧任何断言失败必须输出 `PERIODIC_ERROR` 或 `status=FAIL` 后**仍恢复一致状态**（删除已建资源），使 Shell 可继续使用；
- Host 侧超时视为失败，但仍会保存已捕获的原始串口日志用于诊断。

---

## 6. Host 侧产物约定

| 路径 | 内容 |
| --- | --- |
| `data/raw/<run_id>.log` | 该次测试完整原始串口字节流（含回显） |
| `data/csv/<run_id>.csv` | 仅 `PERIODIC_ROW`，含表头，供独立重算 |
| `data/csv/<run_id>.meta.json` | `run_id/mode/load/count/tick_hz/base_tick`、来源日志、Guest 自报的 SUMMARY、校验结论 |
| `data/verification.json` | 全部阶段（冷启动/4 组合/压力）的通过与否、耗时、计数、警告 |
| `data/stress20.json` | 20 轮明细与应用侧 `task` 无残留检查结果 |
| `data/summary.json` | `analyze_lab12.py` 独立重算的统计 |
| `data/tables/*.csv` / `tables.md` | 报告用表格 |
| `figures/*.png` / `*.svg` | 三组图 |

CSV 表头固定为：

```
task_id,period_ticks,seq,planned_tick,actual_tick,exec_ticks,lateness_ticks,drift_ticks,overrun
```

`analyze_lab12.py` **不信任** Guest 的 `lateness/drift/SUMMARY`：它会用 `planned_tick`/`actual_tick`/`base_tick`/`period_ticks` 全部重算，并把与 Guest 自报值的差异写进 `verification.json` 的 `cross_check`。

---

## 7. 一致性自检（Host 强制）

`run_lab12_tests.py` 对每次 `periodic_run` 执行以下断言，任一失败即判该组合 FAIL：

1. `BEGIN` 与 `END` 的 `run_id` 一致；`END.tasks_active == 0`；`END.status == PASS`；
2. 恰好 3 个 `task_id`，且为 `{1,2,3}`；
3. 每个任务的 `seq` 恰为 `1..count`，无缺号、无重号、严格递增；
4. `period_ticks × 10 == period_ms`（`task_id` 映射见第 3 节）；
5. 重算 `lateness = actual - planned`、`drift = actual - (base + seq*period)`，与 Guest 字段**逐一相等**；
6. 重算 `overrun` 之和、`min/max lateness`、`final_drift`，与 `PERIODIC_SUMMARY` 相等；
7. 每个任务 `actual_tick` 单调不减；
8. 若 `count < 300`，标记为 `below_requirement`（实验中不会出现）。

第 5、6 条同时是**对 Guest 实现的单元测试**：Guest 若算错派生量，Host 独立重算会立刻暴露。

此外 `scripts/tests/check_protocol_conformance.py` 在**不启动 QEMU** 的情况下，
从 `src/course_periodic/course_periodic.c` 提取真实 `printf` 格式串，逐条喂给上述解析器，
确保 Guest 与 Host 之间不存在「格式串漂移」（这类问题否则只会在构建机上表现为莫名超时）。
它同时验证：

- `PERIODIC_ROW` 前 6 个字段为 `%u`、`lateness/drift` 为 `%d`、`overrun` 为 `%u`；
- `PERIODIC_SUMMARY` 为 `u,u,u,d,d,d`；
- 最坏情况命令（`periodic_run rel light 500 <16字符>` = 44 B）仍在 48 B 预算内；
- 将 C 的释放循环逐行移植后：`delay >= 1` 恒成立（无忙等），跳过的释放总数与
  「最小未来网格点」一致（不补放、不突发）。

---

## 8. 已知边界（写入报告）

- QEMU 为单核指令级仿真，`LOS_TaskDelay` 的唤醒精度受仿真调度与宿主负载影响，**不能**当作真实硬件最坏响应时间；本实验只做**同环境相对比较**。
- tick 量化 10 ms：`lateness` 的 1 tick 即 10 ms，因此小于 10 ms 的差异在原始数据中不可分辨，只能在统计上体现（均值/分位数）。
- 串口 dump 发生在采集结束之后，不进入被测时间窗，因此不影响抖动统计。
