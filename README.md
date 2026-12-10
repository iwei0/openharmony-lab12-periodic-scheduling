# 实验 12：OpenHarmony LiteOS-M 周期任务调度与抖动分析（最终可复现交付包）

> **课程**：高级操作系统期末大作业  
> **平台**：OpenHarmony LiteOS-M · RISC-V32 QEMU `virt`（128 MiB，RV32IMAC，QEMU 6.2.0，100 Hz 系统节拍）  
> **构建与验证状态**：`build_id=12a10004` · **9/9 阶段 PASS** · **3,840 条有效释放记录** · **`cross_check_all_ok=true`** · **20/20 轮启停 `leaked=0`**  
> **隐私与安全声明**：本交付包已全面脱敏，不包含任何私钥、口令或服务器公网 IP。

---

## 1. 核心实测结论速览

1. **相位漂移对比**：相对延时（`rel`）将执行与高优先级抢占耗时永久累积为线性相位漂移，320 次释放后轻载（$U \approx 4.2\%\text{--}4.3\%$）漂移 **38–48 ticks（0.38–0.48 s）**，重载（$U \approx 76.6\%\text{--}78.8\%$）飙升至 **584–873 ticks（5.84–8.73 s）**；绝对时刻释放（`abs`）在全部 4 组实验中末漂移严格保持 **0 ticks**。
2. **RMS 临界时刻与斜率拐点**：在 `abs_heavy` 下，`Peri50`（prio 4）320 次释放迟到恒为 0，`Peri100`（prio 5）最大迟到 2 ticks，低优先级 `Peri200`（prio 6）的 46 次 3–4 ticks（30–40 ms）抢占迟到全部集中于三任务共存的 `#1..#80`（0–16 s），`Peri50` 退出后抢占瞬即归零；`rel_heavy` 下 `Peri100`/`Peri200` 在高优先级任务退出时呈现清晰斜率折点（`3.61→1.84`、`3.55→1.83 tk/rel`），与无抢占 `Peri50`（`1.83 tk/rel`）精准收敛。
3. **生命周期与零超限**：全量 3,840 次释放 **0 overrun**；7 项非法参数用例全部被 `PERIODIC_ERROR` 拦截且 Shell 恢复正常；20 轮连续启停压测 `leaked=0`，内核 `task` 表中 `Peri50/Peri100/Peri200` 残留为空 `[]`。

---

## 2. 交付包目录结构

```text
lab12_deliverables/
├── README.md                                                        本说明文档（环境、复现、校验与分工总览）
├── report/
│   ├── 实验12_OpenHarmony周期任务调度与抖动分析_技术报告.md             技术报告（Markdown 原稿）
│   ├── 实验12_OpenHarmony周期任务调度与抖动分析_技术报告.docx           技术报告（Word 排版成稿，正文 5–8 页 + 附录）
│   └── 实验12_OpenHarmony周期任务调度与抖动分析_汇报PPT.pptx            课堂汇报演示文稿（16:9，11 页，适配 3–5 分钟）
├── docs/
│   └── protocol_spec.md                                             Guest ⇄ Host 串口协议规范（v1.0 冻结版）
├── src/
│   ├── course_periodic/
│   │   ├── course_periodic.c                                        LiteOS-M 内核周期任务模块源码（509 行）
│   │   ├── course_periodic.h                                        模块头文件
│   │   └── BUILD.gn                                                 GN 静态库构建描述
│   ├── course_periodic.patch                                        面向 OpenHarmony 基线的增量补丁（保留 course_baseline）
│   └── linkage-proof.txt                                            OHOS_Image.map 与符号表链接证明
├── scripts/
│   ├── build.sh                                                     容器内独立构建脚本（补丁检查、洁净编译、同步 fs-storage.img 与 SHA256SUMS）
│   ├── run-qemu.sh                                                  独立 RISC-V32 QEMU virt 启动脚本（128 MiB、-snapshot、支持 --stdio）
│   ├── run_lab12_tests.py                                           QEMU 自动化测试驱动（隔离实例 + 协议校验 + CSV 导出）
│   ├── analyze_lab12.py                                             宿主机零信任独立统计重算、交叉校验与制图脚本
│   ├── build_web_data.py                                            交互仪表板数据生成器（summary/verification/stress20 + 4 组 CSV → web/data.js）
│   └── tests/
│       ├── run_all_checks.py                                        6 项离线自检统一入口（无需 QEMU）
│       ├── check_protocol_conformance.py                            C 源码 printf 格式串 ⇄ Host 解析器静态一致性校验
│       └── mock_guest.py                                            离线协议桩（仅用于脚本自测，不产出报告数据）
├── data/
│   ├── verification.json                                            9/9 阶段自动化验收总账（282.76 s）
│   ├── summary.json                                                 独立重算完整统计（cross_check_all_ok=true）
│   ├── stress20.json                                                20 轮连续启停压测明细与任务表核查结果
│   ├── csv/{rel,abs}_{light,heavy}.csv & *.meta.json                4 组 × 960 行清洗数据及元数据
│   ├── raw/phase3/                                                  全部 9 阶段原始串口字节流与 stress20 内核 task 表
│   └── tables/                                                      报告用汇总 CSV 与 Markdown 对比表（tables.md）
├── figures/
│   ├── fig1_drift.{png,svg}                                         图 1：轻/重负载累计相位漂移对比
│   ├── fig2_jitter.{png,svg}                                        图 2：迟到均值、P95 与最大值抖动对比
│   └── fig3_overrun_stress.{png,svg}                                图 3：Overrun、执行时间剖面与 20 轮启停验证
└── web/
    ├── index.html                                                   离线交互仪表板入口（纯 HTML/CSS/JS，零外链依赖）
    ├── styles.css                                                   仪表板样式（响应式、打印友好）
    ├── app.js                                                       Canvas 折线/柱状交互、悬停 tooltip、排序筛选与单位切换
    └── data.js                                                    生成数据（window.LAB12_DATA，由 build_web_data.py 生成，勿手改）
```

---

## 3. 构建、运行与独立复现指南

### 3.1 内核构建（Ubuntu 22.04 Docker 容器）

在标准 Ubuntu 22.04 Docker 构建容器（若默认 Docker Hub 网络受限，可使用 ECR Public 等公共镜像源）中基于 139 个固定 manifest 仓库与 10 项课程基线补丁集成 `src/course_periodic.patch`，可直接调用独立构建脚本 `scripts/build.sh`（支持 `--clean` 执行 `ninja -t clean`、`--apply-patch` 幂等打补丁、`--ohos-root` 与 `--dist-dir` 自定义路径）：

```bash
# 方式 A：使用独立构建脚本一键打补丁、洁净编译并生成 SHA256SUMS（推荐）
./scripts/build.sh --apply-patch default --clean --dist-dir ./dist

# 方式 B：手动逐步执行等价构建流程
source /opt/kernelbuild_riscv64_device_qemu/build-tools/build-env.sh
git -C vendor/ohemu apply /path/to/lab12_deliverables/src/course_periodic.patch
hb set -p qemu_riscv_mini_system_demo@ohemu
hb build
cp vendor/ohemu/qemu_riscv32_mini_system_demo/fs-storage.img \
   out/riscv32_virt/qemu_riscv_mini_system_demo/fs-storage.img
file out/riscv32_virt/qemu_riscv_mini_system_demo/OHOS_Image
sha256sum out/riscv32_virt/qemu_riscv_mini_system_demo/OHOS_Image
```

手动交互启动 RISC-V32 QEMU（与课程 `-M virt -m 128M -snapshot` 启动参数一致）：

```bash
# 默认交互模式（-serial mon:stdio）；追加 --stdio 可用于非交互自动化管道
./scripts/run-qemu.sh --dist-dir ./dist
```

已验证的洁净构建产物证据：
- **构建标识**：`build_id = 12a10004`
- **`file` 输出**：`ELF 32-bit LSB executable, UCB RISC-V, RVC, soft-float ABI`
- **`OHOS_Image` SHA-256**：`3673766ffc03bb511142a7e632e18e1ef906dc4266f299a56efd43cf4667d1d5`
- **符号与映射证据**：见 [`src/linkage-proof.txt`](src/linkage-proof.txt)（`CoursePeriodicInit` 位于 `0x8000668a`，`__zinitcall_run_CoursePeriodicInit` 位于 `.zInit` `0x8021321c`，`.bss.g_rows` 占 `0x5dc0` = 24,000 B）。

### 3.2 自动化测试与零信任独立复算

在 `lab12_deliverables/` 目录下执行：

```bash
# 1) 离线自检（6/6 PASS，无需 QEMU，含 C 源码 ⇄ Host 解析器静态协议一致性检查）
python3 scripts/tests/run_all_checks.py

# 2) 负载标定快速探针（约 1 分钟，确认 Peri50 exec_max < 5 ticks）
python3 scripts/run_lab12_tests.py --stage calib

# 3) 全量 9 阶段自动化实验（3 次冷启动 + 4 组合 × 320 释放 + 7 负向 + 20 轮启停，总计约 283 s）
python3 scripts/run_lab12_tests.py --stage all

# 4) 从 data/csv/*.csv 独立重算统计（线性插值 pos = 1 + (n-1)p）、交叉校验并重绘全部三组图表
python3 scripts/analyze_lab12.py

# 5) 生成交互仪表板数据（summary.json + verification.json + stress20.json + 4 组 CSV → web/data.js）
python3 scripts/build_web_data.py
```

### 3.3 交互式仪表板（`web/`，100% 离线）

`web/index.html` 是基于上述真实实测数据的离线交互可视化页（漂移/迟到探索器、Rel↔Abs 对照、迟到分布柱图、可排序指标表、20 轮压测与负向验证面板等）。它仅渲染已有实测记录，**不替代 Guest 执行**。

- **本地打开**：直接双击 `lab12_deliverables/web/index.html`（`file://`）即可使用，无需任何服务器、网络或第三方库（纯原生 HTML5 + CSS3 + JavaScript + Canvas，零 CDN 依赖）。
- **GitHub Pages**：将仓库部署到 GitHub Pages 后同理可在线访问 `web/index.html`，页面不发出任何网络请求。
- **数据更新**：`web/data.js` 由 `scripts/build_web_data.py` 从 `data/summary.json`、`data/verification.json`、`data/stress20.json` 与 `data/csv/{rel,abs}_{light,heavy}.csv`（共 3,840 行）生成；仪表板无合成数据，修改数据后运行上一步骤 5 重新生成并刷新页面即可。生成器会校验行数与交叉一致性，并拒绝写入任何 IP、私钥或绝对构建路径。

---

## 4. 9/9 阶段自动化验收总览

| 阶段 | 覆盖范围 | 耗时 (s) | 关键验证结果 | 状态 |
| --- | --- | ---: | --- | :---: |
| `coldboot1..3` | 3 次独立冷启动、`periodic_info` 与 `course_baseline` 回归 | 2.45 × 3 | `build_id=12a10004`, `baseline_pass=true` | **PASS** |
| `run:rel_light` | 相对延时 × 轻载（430,000 iters）× 320 释放 × 3 任务 | 64.67 | 960 行，末漂移 38/48/47 tk，交叉校验 OK | **PASS** |
| `run:rel_heavy` | 相对延时 × 重载（6,900,000 iters）× 320 释放 × 3 任务 | 72.71 | 960 行，末漂移 584/873/851 tk，交叉校验 OK | **PASS** |
| `run:abs_light` | 绝对释放 × 轻载 × 320 释放 × 3 任务 | 64.19 | 960 行，末漂移 0/0/0 tk，交叉校验 OK | **PASS** |
| `run:abs_heavy` | 绝对释放 × 重载 × 320 释放 × 3 任务 | 64.23 | 960 行，末漂移 0/0/0 tk，交叉校验 OK | **PASS** |
| `negative` | 7 项异常参数拦截（非法 mode/load/count/run_id/rounds/缺参） | 1.27 | 7/7 `PERIODIC_ERROR` 拦截，Shell 正常恢复 | **PASS** |
| `stress:stress20` | 连续 20 轮启停压测 + 内核 `task` 表无残留检查 | 8.35 | 20/20 PASS，`leaked=0`，`leftover=[]` | **PASS** |

> **边界提示**：本实验运行于 100 Hz（10 ms/tick）单核 QEMU 指令仿真环境，测得毫秒数值仅用于同环境下的策略横向对比与调度机理验证，**不得作为真实硬件 WCET 或硬实时保证**。

---

## 5. 核心产物 SHA-256 校验摘要

| 文件路径 | 大小 (B) | SHA-256 |
| --- | ---: | --- |
| `OHOS_Image`（容器洁净构建，`build_id=12a10004`） | — | `3673766ffc03bb511142a7e632e18e1ef906dc4266f299a56efd43cf4667d1d5` |
| `src/course_periodic/course_periodic.c` | 15,157 | `5df03ed2bd75ac109eeddfdee2a8c084c2b0285e5a96a40c85c118631650a584` |
| `src/course_periodic.patch` | 17,622 | `b63bbd38e477fe31328c29905e5c5ed8cf72293ad2b40da0c25571d3ca421357` |
| `src/linkage-proof.txt` | 6,513 | `e371760b506931546afbb71283c735d0c33c28573d6b0abc43c2868562d9252b` |
| `docs/protocol_spec.md` | 13,754 | `742e280b2703fd6be58cec050824d353d4d4140b167bb74ed53e2fe3dde85395` |
| `scripts/run_lab12_tests.py` | 54,227 | `71cdd33a2352c99deb20fd22cc6665a57f8e44f316460decbffe5567382eb930` |
| `scripts/analyze_lab12.py` | 40,412 | `ffab760e756f3584ddc1d145f71b9b6c2a62beed89d148d215d35718b8a42da4` |
| `data/verification.json` | 6,785 | `be88545b555f40d405eaa4a8efb40c8e5f3c36af57a8f7aeb10f8b5a6b78a1c6` |
| `data/summary.json` | 16,613 | `33f25a258a461f69435a463a575f2df6a4542943df85b89315168a64e379695a` |
| `data/stress20.json` | 1,801 | `abaa8fdcd5194c0c3687ac4d5978d9d4c4efcf4630cd429d7f6f3cabed55cd4c` |

---

## 6. 小组成员与等权分工（33.3% × 3）

| 姓名 | 学号 | 贡献占比 | 核心分工 |
| --- | --- | :---: | --- |
| **王威威** | 2026E8015082024 | 33.3% | OpenHarmony RISC-V32 Docker 构建环境搭建、固定 manifest 源码同步与补丁集成、`course_periodic` 内核周期任务模块开发与双档负载标定 |
| **薛章磊** | 2026E8015082026 | 33.3% | 串口/CSV 通信协议设计、QEMU 自动化测试驱动（`run_lab12_tests.py`）、20 轮启停压测与独立统计重算及可视化绘图（`analyze_lab12.py`） |
| **马麟** | 2026E8015082021 | 33.3% | RMS 实时调度与抖动理论建模、异常与边界用例验收核查、可复现交付包整理与技术报告及课堂汇报 PPT 撰写 |

### 透明 AI 辅助使用声明

团队在本次实验中合理借助 AI 助手完成了测试与分析脚本脚手架搭建、排错线索梳理及文档结构化排版；所有 LiteOS-M 内核 API 核验、Ubuntu 22.04 容器内洁净编译、镜像链接与 SHA-256 校验、QEMU 真实串口采集（3,840 行数据 + 20 轮启停压测）及宿主机独立统计复算均由小组成员独立执行并逐项验证。
