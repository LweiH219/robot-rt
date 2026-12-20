# Robot-RT

面向多台 x86 机器人工控机（Intel 混合大小核 P/E、PREEMPT_RT、SOEM EtherCAT）的**一站式实时调优、核验与开机固化工具**。

- **零外部依赖**：仅使用 Python 3.10+ 标准库，离线工控机拷贝即跑，无需虚拟环境或 `pip install`。
- **跨机复用 + 硬件身份绑定**：模板描述调优意图，落地到具体工控机时自动识别 P/E 核与 SMT 拓扑并绑定 PCI 地址与永久 MAC，不跨机硬编码网卡名或 CPU 编号。
- **完整事务闭环**：先落盘原值快照再应用，失败自动逆序回滚，支持漂移保护回滚、被动 IRQ 投递观测、`/var/log/robot-rt/audit.jsonl` 审计日志与 systemd 开机固化。

## 1. 快速上手（4 步闭环）

### 方式 A：轻量级一屏交互菜单（推荐）

```bash
sudo python3 robot_rt.py menu
```

首次运行会引导选择模板（如 `ethercat-lowjitter` 或 `ethercat-split`）与专用 EtherCAT 网口，自动避开 E 核、CPU0 和 SMT 同胞核生成本机配置 `configs/hosts/<hostname>.json`。菜单内支持：
- 输入 `1`–`17` 切换每项优化开关（实时显示 `已符合` / `待调整` / `待重启生效` / `阻塞`）
- `p` 预览所有底层变更与 SOEM `master_config.yaml` 建议配置片段
- `a` 事务应用、`v 5` 核验并被动观测 5 秒 IRQ 投递、`r` 安全回滚
- `b` 开机固化（安装/更新 systemd 服务）、`u` 卸载固化（可选清理 GRUB 隔离）

### 方式 B：脚本化 CLI（全部核心命令支持 `--json`）

```bash
# 1. 只读探测本机内核、拓扑、电源、网卡与 GRUB 状态
python3 robot_rt.py probe

# 2. 基于模板按本机硬件自动生成主机配置，并输出 SOEM 参数片段
python3 robot_rt.py init --template ethercat-split

# 3. 预览待执行变更与阻塞检查（存在阻塞时返回码 2）
python3 robot_rt.py plan --host <hostname>

# 4. 事务式应用到本机（本次启动生效；若启用 cpu_isolation 则同步更新 GRUB）
sudo python3 robot_rt.py apply --host <hostname>

# 5. 回读核验 + 被动观测 5 秒网卡 IRQ 逐核计数增量
sudo python3 robot_rt.py verify --observe 5

# 6. 确认稳定后固化为开机自动应用（重启后按 PCI/MAC 自动重新识别网口与 IRQ）
sudo python3 robot_rt.py boot-install --host <hostname>
```

### 回滚、状态与卸载

```bash
python3 robot_rt.py status
sudo python3 robot_rt.py rollback          # 仅恢复未被外部修改的项；强行恢复加 --force
sudo python3 robot_rt.py history --limit 30
python3 robot_rt.py boot-status
sudo python3 robot_rt.py boot-remove       # 停用并卸载开机服务；加 --include-grub 同时清理 GRUB 隔离
```

## 2. 支持的 17 项实时调优

| 作用域 | Key | 优化项 | 底层机制与核验 |
| --- | --- | --- | --- |
| 运行时 | `smt` | SMT 超线程控制 | `/sys/devices/system/cpu/smt/control`（若关闭会自动拦住位于非主同胞线程上的目标核） |
| 运行时 | `link_up` | 专用网口 UP 保障 | `ip link set dev <iface> up`，确保驱动先完成 MSI/MSI-X IRQ 注册 |
| 运行时 | `irqbalance` | `irqbalance` CPU 避让 | 自动向 `/etc/default/irqbalance` 写入 `IRQBALANCE_BANNED_CPULIST`（含同胞核）并重载服务 |
| 运行时 | `governor` | CPU 调频策略 | `cpufreq/policy*/scaling_governor`（默认针对实时核或全核设为 `performance`） |
| 运行时 | `epp` | Intel EPP 能效偏好 | `cpufreq/policy*/energy_performance_preference` |
| 运行时 | `turbo` | Intel Turbo 开关 | `/sys/devices/system/cpu/intel_pstate/no_turbo`（推荐关闭控温） |
| 运行时 | `freq_lock` | CPU 最低频率锁定 | `cpufreq/policy*/scaling_min_freq` 锁定基准频率（避免空闲降频到 400 MHz） |
| 运行时 | `cstate` | 禁用 CPU 深度 C-state | `cpu*/cpuidle/state*/disable`（默认 `max_cstate=0` 保持 POLL，消除百微秒级唤醒尖刺） |
| 运行时 | `rt_throttling` | RT 调度带宽上限 | `/proc/sys/kernel/sched_rt_runtime_us`（默认不改，显式启用时附告警） |
| 运行时 | `nic_queues` | 网卡合并队列数控制 | `ethtool -L <iface> combined 1`（单队列避免多队列中断与缓存抖动，自动重绑新 IRQ） |
| 运行时 | `pause` | 关闭网卡流控 (Pause) | `ethtool -A <iface> autoneg off rx off tx off` |
| 运行时 | `coalesce` | 关闭网卡中断合并 | `ethtool -C <iface> rx-usecs 0 [tx-usecs 0] [rx-frames 1] [adaptive-rx off]` |
| 运行时 | `irq` | 网卡 IRQ 绑核 | `/proc/irq/<IRQ>/smp_affinity_list` + `effective_affinity_list` 子集语义核验，拒绝受管/共享 IRQ |
| 运行时 | `irq_priority` | 网卡 IRQ 线程 FIFO 优先级 | 提升 `irq/<IRQ>-*` PREEMPT_RT 中断线程至高优先级（如 `FIFO 95`） |
| 运行时 | `napi` | Threaded NAPI 开关与调度 | `/sys/class/net/<iface>/threaded`（支持 `threaded=true` 绑核或 `threaded=false` 同核零切换直通） |
| 运行时 | `housekeeping` | 内核实时降噪 | `ktimers/<cpu>` 提至 `FIFO 85`、`vm.stat_interval=120`、关看门狗、非绑定 `workqueue`/`writeback` 移出实时核 |
| **需重启** | `cpu_isolation` | GRUB 内核 CPU 隔离 | 写入独立受控文件 `/etc/default/grub.d/90-robot-rt.cfg`（`isolcpus` / `nohz_full` / `rcu_nocbs`）并执行 `update-grub` |

## 3. 多台工控机配置共享

详见 [configs/README.md](configs/README.md)。常用命令：

```bash
python3 robot_rt.py profile list
python3 robot_rt.py profile export ethercat-split /tmp/team-split.json
python3 robot_rt.py profile import /tmp/team-split.json
```

## 4. 代码架构与测试

| 模块 | 职责 |
| --- | --- |
| `robot_rt.py`、`robot_rt_tool/cli.py` | 入口与脚本化 CLI（支持 `--json`） |
| `robot_rt_tool/menu.py` | 纯标准库一屏中文交互菜单 |
| `robot_rt_tool/profile.py` | 零依赖 JSON 模板与本机硬件绑定配置校验 |
| `robot_rt_tool/planner.py` | 硬件探测、P/E+SMT 智能选核与 SOEM 配置片段生成 |
| `robot_rt_tool/optimizations.py` | 11 项优化的统一注册表与实时合规状态评估 |
| `robot_rt_tool/changes.py`、`linux.py` | Linux sysfs/procfs/ethtool/irqbalance/GRUB 读写原语 |
| `robot_rt_tool/transaction.py`、`state.py` | 事务应用、被动 IRQ 核验、漂移保护回滚与审计日志 |
| `robot_rt_tool/boot.py` | systemd 开机固化（`ExecStart` 重放 + `ExecStop` 自动回滚） |

运行单元测试（零外部依赖，使用临时目录模拟 sysfs/procfs/GRUB/systemd）：

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -v
```
