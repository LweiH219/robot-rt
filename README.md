# Robot-RT

面向多台 x86 机器人工控机（Intel 混合大小核 P/E、PREEMPT_RT、SOEM EtherCAT）的**一站式实时调优、核验与开机固化工具**。

- **零外部依赖**：仅使用 Python 3.10+ 标准库，离线工控机拷贝即跑，无需虚拟环境或 `pip install`。
- **跨机复用 + 硬件身份绑定**：模板描述调优意图，落地到具体工控机时自动识别 P/E 核与 SMT 拓扑并绑定 PCI 地址与永久 MAC，不跨机硬编码网卡名或 CPU 编号；兼容多队列 Intel `igc` 与单队列/硬中断直通 Realtek `r8169` 等网卡。
- **完整事务闭环**：先落盘原值快照再应用，失败自动逆序回滚，支持漂移保护回滚、被动 IRQ 投递观测、`/var/log/robot-rt/audit.jsonl` 审计日志与 systemd 开机固化。

---

## 1. 部署到新工控机

### 方式 A：Git 克隆部署（推荐，工控机可联网时）

直接使用镜像地址克隆仓库到工控机（后续更新只需 `git pull`）：

```bash
git clone https://githubproxy.cc/https://github.com/LweiH219/robot-rt.git ~/robot-rt
cd ~/robot-rt
```

> 如果工控机之前已克隆过，日常同步最新代码只需：
> ```bash
> cd ~/robot-rt && git pull
> ```

### 方式 B：局域网 `rsync` 增量同步（工控机无外网或测试本地未提交改动时）

将 `<user>` 和 `<ipc-ip>` 替换为目标工控机用户名和 IP（例如 `sentry@192.168.1.91`）；同步时排除 `.git`、`__pycache__`、`configs/hosts/` 及本地敏感笔记：

```bash
rsync -avz \
  --exclude='.git' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='configs/hosts/' \
  --exclude='X86主机实时性优化记录.md' \
  /home/liweihang/robot-rt/ <user>@<ipc-ip>:~/robot-rt/
```

### 方式 C：U 盘离线打包拷贝

```bash
# 开发机打包
tar -czf robot-rt.tar.gz \
  --exclude='.git' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='configs/hosts/' \
  --exclude='X86主机实时性优化记录.md' \
  -C /home/liweihang robot-rt

# 工控机解压
tar -xzf robot-rt.tar.gz -C ~
```

### 方式 D：Agent 一键部署（内置 Workspace Skill）

项目已内置 Antigravity / 通用 Agent 技能 [.agents/skills/robot-rt-deploy/SKILL.md](.agents/skills/robot-rt-deploy/SKILL.md)（支持 `git clone` 或零依赖 `rsync` 同步、异构网卡自适应调优及配置云端归档）。在支持 `.agents/skills/` 的 Agent 对话中直接给出目标工控机信息（例如「帮我把 robot-rt 部署到 `192.168.1.x`，用户 `xxx`，按低抖动方案调优并验证」），Agent 即可自动完成部署、调优、开机固化与验收。

部署后先在工控机上确认环境正常（只读、零副作用）：

```bash
cd ~/robot-rt
python3 --version                                              # 需 >= 3.10
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -v      # 单元测试应全部 OK
python3 robot_rt.py probe                                      # 只读探测硬件与网卡
```

---

## 2. 日常操作流程

### 方式 A：一屏交互菜单（推荐日常运维使用）

```bash
sudo python3 robot_rt.py menu
```

- 首次运行会引导选择模板与专用 EtherCAT 网口，自动避开 E 核、CPU0 和 SMT 同胞核，生成 `configs/hosts/<hostname>.json`。
- 若存在多个主机配置，菜单会自动标注 `[当前开机固化]` 并默认选中。
- 菜单内按键说明：

| 按键          | 功能                                                                                            |
| ------------- | ----------------------------------------------------------------------------------------------- |
| `1`–`18` | 切换对应优化项开关（实时显示 `已符合` / `已生效` / `待调整` / `待重启生效` / `阻塞`） |
| `p`         | 预览全部底层变更、阻塞项/注意事项及 SOEM `master_config.yaml` 配置片段                        |
| `a`         | 事务式应用（本次启动生效；若启用第 18 项 `cpu_isolation` 会同步更新 GRUB）                    |
| `v 5`       | 回读核验并被动观测 5 秒网卡 IRQ 投递是否全部落在目标核                                          |
| `r`         | 按逆序安全回滚本次启动的运行时变更                                                              |
| `b`         | 安装/更新 systemd 开机固化服务（修改配置后记得按 `b` 同步到开机固化）                         |
| `u`         | 停用并卸载开机固化服务（可选同时清理受控 GRUB 隔离文件）                                        |
| `c`         | 修改布局（`split`/`shared`）、绑核 CPU、优先级、绑定网卡或高级参数                          |
| `q`         | 退出菜单                                                                                        |

### 方式 B：脚本化 CLI（适合批量部署，均支持 `--json`）

```bash
# 1. 只读探测本机内核、拓扑、电源、网卡与 GRUB 状态
python3 robot_rt.py probe

# 2. 基于模板按本机硬件自动生成主机配置（推荐极低抖动模板 ethercat-lowjitter）
sudo python3 robot_rt.py init --template ethercat-lowjitter --overwrite

# 3. 预览待执行变更与阻塞检查（存在阻塞时返回码 2）
sudo python3 robot_rt.py plan --host $(hostname)

# 4. 事务式应用到本机
sudo python3 robot_rt.py apply --host $(hostname)

# 5. 回读核验 + 被动观测 5 秒网卡 IRQ 逐核计数增量
sudo python3 robot_rt.py verify --observe 5

# 6. 固化为开机自动应用（重启后按 PCI/MAC 自动重新识别网口与 IRQ）
sudo python3 robot_rt.py boot-install --host $(hostname)
```

> **如果启用了第 18 项 `cpu_isolation`（GRUB 内核隔离）**：
>
> 1. 建议先在 `smt=on` 状态下执行 `apply`（保证 GRUB 完整隔离目标物理核及其 SMT 同胞核，如 `2-3`），再执行 `boot-install`。
> 2. 重启工控机（`sudo reboot`）使内核参数生效；开机后 `robot-rt-boot.service` 会自动完成全部运行时调优。
> 3. 重启后执行 `sudo python3 robot_rt.py status` 和 `sudo python3 robot_rt.py verify --observe 5` 确认全部生效。

### 常用查看、回滚与卸载命令

```bash
# 查看当前活动事务、开机固化与 GRUB 隔离状态（需 sudo 读取 /run/robot-rt 与 /etc/robot-rt）
sudo python3 robot_rt.py status
sudo python3 robot_rt.py boot-status
systemctl status robot-rt-boot.service --no-pager

# 安全回滚本次启动的运行时变更（若某项曾被外部修改会提示冲突；强制恢复加 --force）
sudo python3 robot_rt.py rollback

# 查看最近 30 条操作审计日志
sudo python3 robot_rt.py history --limit 30

# 彻底卸载开机固化服务（加 --include-grub 同时删除受控 GRUB 文件并执行 update-grub）
sudo python3 robot_rt.py boot-remove --include-grub
```

---

## 3. 模板选型与不同工控机调优指南

内置 4 套模板（位于 `configs/templates/`，详细字段说明见 [configs/README.md](configs/README.md)）：

| 模板                           | 布局               | 适用场景                                                                                                                     | 需重启                                            |
| ------------------------------ | ------------------ | ---------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------- |
| `ethercat-lowjitter`（推荐） | `shared`（同核） | **追求亚微秒级（≤ 1 us）抖动**：关 SMT/Turbo、锁频、禁深 C-state、网卡单队列+关流控+关合并、`IRQ FIFO 95`、内核降噪 | 可选（开启第 17 项 `cpu_isolation` 达最佳稳态） |
| `ethercat-split`             | `split`（分核）  | 通用稳妥分核基线：SOEM 与网卡 IRQ/NAPI 分离在两个不同 P 核                                                                   | 否                                                |
| `ethercat-shared`            | `shared`（同核） | 轻量同核方案（核心数紧张时使用）                                                                                             | 否                                                |
| `ethercat-isolated`          | `split`（分核）  | 在 `ethercat-split` 基础上默认启用 EPP 与 GRUB 整核隔离                                                                    | 是                                                |

### 两类典型硬件平台的实测最佳实践

1. **Intel 多队列网卡（如 `igc` I225/I226）+ 开启 ACPI C-state**
   - 直接使用 `ethercat-lowjitter` 模板即可：
     - `layout: "shared"`（SOEM 与网卡 IRQ 同核，彻底消除跨核 L3 缓存与 socket 锁争用）
     - `nic_queues.combined = 1`、`napi.threaded = false`、`irq_priority.priority = 95`
     - `cstate.scope = "all"`、`max_cstate = 0`（防止其他核进 C1E/C2/C3 触发 Intel Package/Uncore 降频）
     - 开启 `cpu_isolation`（含 `irqaffinity: true`、`iommu_pt: true`）并重启。
2. **Realtek 单队列网卡（如 `r8169`）+ BIOS 已关闭 C-state（`cpuidle=none`）**
   - `robot-rt` 会自动跳过不支持的单队列调整、无 `cpuidle` 目录与 `r8169` 硬中断直通（`IRQF_NO_THREAD`）的 IRQ 线程提权，不会报错阻塞。
   - 建议在生成的 `configs/hosts/<hostname>.json` 中做三项针对性微调（详见 [configs/README.md](configs/README.md)）：
     - `napi`: `{"enabled": true, "threaded": true, "priority": 90}`（`r8169` 无独立 IRQ 线程，用高优 Threaded NAPI 避免 `ksoftirqd` 饥饿）
     - `cpu_isolation.idle_poll = true`（当 `cpuidle=none` 时避免内核退回 x86 `HLT`）
     - 若基础主频较低，可设 `turbo.disabled = false` 并用 `freq_lock.min_khz` / `max_khz` 锁定固定高频（例如 `3600000` kHz），兼顾低延迟与恒定频率。

---

## 4. 实时性测试与核验

### 4.1 核对主站绑核与优先级（非常重要）

**务必按 `plan` 输出的 `soem_cpu` 和 `soem_priority` 启动 EtherCAT 主站**，避免在分核模式下误把主站绑到 `net_cpu` 与 NAPI 抢核：

```bash
# 查看当前主机配置对应的 SOEM 参数片段
sudo python3 robot_rt.py plan --host $(hostname)

# 示例：若配置为 SOEM CPU2 / FIFO 40，启动测试命令为：
sudo taskset -c 2 chrt -f 40 ./build/ecat2can_master <iface> looplat 1 3 30 1000 0
```

> 建议实时控制程序进程内调用 `mlockall(MCL_CURRENT | MCL_FUTURE)`，防止冷启动或长跑时发生缺页尖刺。
> 若在 Docker / VS Code DevContainer 中开发并运行实时控制节点，请务必按 [docs/DEVCONTAINER_RT_GUIDE.md](docs/DEVCONTAINER_RT_GUIDE.md) 检查 `devcontainer.json` 的 `runArgs`（`--network=host`、`--ipc=host`、`--ulimit=rtprio=99`、`--ulimit=memlock=-1:-1`，且**不要**给全容器加 `--cpuset-cpus=2`）。

### 4.2 系统侧快速核验命令

```bash
# 1. robot-rt 回读 + 被动 IRQ 观测（确认网卡中断 100% 落在目标核）
sudo python3 robot_rt.py verify --observe 5

# 2. 检查内核启动参数、实际隔离核与 IOMMU Passthrough 模式
cat /proc/cmdline
cat /sys/devices/system/cpu/isolated
sudo dmesg | grep -i "Default domain type"

# 3. 检查开机自启服务是否正常完成
systemctl status robot-rt-boot.service --no-pager

# 4. 纯 OS 定时唤醒延迟核验（需安装 rt-tests）
sudo cyclictest -m -t 1 -p 80 -a 2 -i 1000 -D 10s -q
```

---

## 5. 支持的 18 项实时调优

| 编号 | 作用域           | Key               | 优化项                    | 底层机制与核验                                                                                                                                                                 |
| ---: | ---------------- | ----------------- | ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
|    1 | 运行时           | `smt`           | SMT 超线程控制            | `/sys/devices/system/cpu/smt/control`（若关闭会自动拦住位于非主同胞线程上的目标核）                                                                                          |
|    2 | 运行时           | `link_up`       | 专用网口 UP 保障          | `ip link set dev <iface> up`，确保驱动先完成 MSI/MSI-X IRQ 注册                                                                                                              |
|    3 | 运行时           | `irqbalance`    | `irqbalance` CPU 避让   | 自动向 `/etc/default/irqbalance` 写入 `IRQBALANCE_BANNED_CPULIST`（含同胞核）并重载服务                                                                                    |
|    4 | 运行时           | `turbo`         | Intel Turbo 开关          | `/sys/devices/system/cpu/intel_pstate/no_turbo`（推荐关闭控温；或配合 `freq_lock` 锁固定频）                                                                               |
|    5 | 运行时           | `freq_lock`     | CPU 最低频率锁定          | `cpufreq/policy*/scaling_min_freq`（可选 `max_khz`）锁定恒定频率，避免空闲降频到 400 MHz                                                                                   |
|    6 | 运行时           | `epp`           | Intel EPP 能效偏好        | `cpufreq/policy*/energy_performance_preference`                                                                                                                              |
|    7 | 运行时           | `governor`      | CPU 调频策略              | `cpufreq/policy*/scaling_governor`（默认设为 `performance`）                                                                                                               |
|    8 | 运行时           | `cstate`        | 禁用 CPU 深度 C-state     | `cpu*/cpuidle/state*/disable`（`scope="all"` + `max_cstate=0` 保持 POLL，消除百微秒唤醒与 Uncore 降频）                                                                  |
|    9 | 运行时           | `rt_throttling` | RT 调度带宽上限           | `/proc/sys/kernel/sched_rt_runtime_us`（默认不改，显式启用时附告警）                                                                                                         |
|   10 | 运行时           | `nic_queues`    | 网卡合并队列数控制        | `ethtool -L <iface> combined 1`（单队列减少中断与缓存抖动，自动重绑新 IRQ；单中断网卡自动放行）                                                                              |
|   11 | 运行时           | `pause`         | 关闭网卡流控 (Pause)      | `ethtool -A <iface> autoneg off rx off tx off`（若 `RX/TX` 已为 `off` 则免刷 `autoneg`）                                                                               |
|   12 | 运行时           | `coalesce`      | 关闭网卡中断合并          | `ethtool -C <iface> rx-usecs 0 [tx-usecs 0] [rx-frames 1] [adaptive-rx off]`                                                                                                 |
|   13 | 运行时           | `irq`           | 网卡 IRQ 绑核             | `/proc/irq/<IRQ>/smp_affinity_list` + `effective_affinity_list` 子集语义核验，拒绝受管/共享 IRQ                                                                            |
|   14 | 运行时           | `irq_priority`  | 网卡 IRQ 线程 FIFO 优先级 | 提升 `irq/<IRQ>-*` PREEMPT_RT 中断线程至高优先级（默认 `FIFO 95`；`IRQF_NO_THREAD` 驱动自动跳过）                                                                        |
|   15 | 运行时           | `napi`          | Threaded NAPI 开关与调度  | `/sys/class/net/<iface>/threaded`（支持 `threaded=true` 绑核提权或 `threaded=false` 同核直通）                                                                           |
|   16 | 运行时           | `housekeeping`  | 内核实时降噪              | `ktimers/<cpu>` 提至 `FIFO 85`、`vm.stat_interval=120`、关看门狗、非绑定 `workqueue`/`writeback` 移出实时核与隔离核                                                  |
|   17 | 运行时           | `auto_updates`  | 关闭自动升级与 Livepatch  | 关闭 `20auto-upgrades`、`unattended-upgrades`、`apt-daily*.timer` 与 `canonical-livepatch`，防止后台静默升级内核或触发重启                                                 |
|   18 | **需重启** | `cpu_isolation` | GRUB 内核 CPU 隔离        | 写入受控文件 `/etc/default/grub.d/90-robot-rt.cfg`（`isolcpus` / `nohz_full` / `rcu_nocbs` / 可选 `irqaffinity`、`iommu=pt`、`idle=poll`）并执行 `update-grub` |

---

## 6. 常见问题与排查

- **`网口 <iface> 承载普通 IP 路由 (...)` 阻塞**：
  - 若确认该口确为专用 EtherCAT 口（只是手动配了静态网段、并非系统默认路由），在该主机配置 `configs/hosts/<hostname>.json` 的 `optimizations.link_up` 中增加 `"allow_routed": true` 即可放行。
- **`当前启动已有活动事务 (...)，请先执行 verify 或 rollback`**：
  - `robot-rt` 每次应用都会维护事务快照；修改配置重新应用前，先执行 `sudo python3 robot_rt.py rollback` 再 `apply`。
- **修改配置后重启发现仍是旧配置**：
  - `apply` 只作用于当前启动（及 GRUB 文件），开机自启读取的是 `/etc/robot-rt/boot-profile.json`；每次修改 `configs/hosts/<hostname>.json` 后，记得再执行一次 `sudo python3 robot_rt.py boot-install --host <hostname>`（或在菜单里按 `b`）。
- **普通用户执行 `status` / `verify` / `history` 报 `Permission denied`**：
  - 运行状态与固化配置含严格权限（`0600`），请加 `sudo` 执行。
- **关键受控文件路径一览**：
  - `/etc/robot-rt/boot-profile.json`：开机固化生效的主机配置副本
  - `/usr/local/lib/robot-rt/boot/` 与 `/usr/local/bin/robot-rt`：开机固化安装的零依赖运行副本与快捷命令
  - `/etc/systemd/system/robot-rt-boot.service`：systemd 开机自启单元
  - `/etc/default/grub.d/90-robot-rt.cfg`：受控 GRUB 隔离片段（卸载加 `--include-grub` 自动删除）
  - `/run/robot-rt/state.json`：本次启动的活动事务回滚快照
  - `/var/log/robot-rt/audit.jsonl`：全量 JSONL 审计日志

---

## 7. 多台工控机配置云端备份与代码架构

详见 [configs/README.md](configs/README.md)。每台工控机优化验收通过后，建议将 `configs/hosts/<hostname>.json` 提交到 Git 仓库云端备份（文件仅含 PCI/MAC 硬件身份与实时调优参数，不含任何登录密码）：

```bash
# 方式 1：从工控机拉回开发机再提交推送
scp <user>@<ipc-ip>:~/robot-rt/configs/hosts/<hostname>.json ./configs/hosts/
git add configs/hosts/<hostname>.json
git commit -m "Backup tuned host profile for <hostname>"
git push origin main

# 方式 2：若工控机本身是通过 git clone 部署且有推送权限，也可直接在工控机提交
cd ~/robot-rt && git add configs/hosts/$(hostname).json && git commit -m "Backup $(hostname) profile" && git push
```

> 当 `configs/hosts/` 中备份了多台工控机配置时：`menu` 会自动匹配本机主机名或 `[当前开机固化]` 标记；在新工控机上首次打开 `menu` 时会默认选中 `0. 从模板新建本机配置`，不会误加载其他工控机的备份。

常用配置管理命令：

```bash
python3 robot_rt.py profile list
python3 robot_rt.py profile show ethercat-lowjitter
python3 robot_rt.py profile export ethercat-lowjitter /tmp/team-lowjitter.json
python3 robot_rt.py profile import /tmp/team-lowjitter.json
```

| 模块                                           | 职责                                                           |
| ---------------------------------------------- | -------------------------------------------------------------- |
| `robot_rt.py`、`robot_rt_tool/cli.py`      | 入口与脚本化 CLI（支持 `--json`）                            |
| `robot_rt_tool/menu.py`                      | 纯标准库一屏中文交互菜单                                       |
| `robot_rt_tool/profile.py`                   | 零依赖 JSON 模板与本机硬件绑定配置校验                         |
| `robot_rt_tool/planner.py`                   | 硬件探测、P/E+SMT 智能选核与 SOEM 配置片段生成                 |
| `robot_rt_tool/optimizations.py`             | 18 项优化的统一注册表与实时合规状态评估                        |
| `robot_rt_tool/changes.py`、`linux.py`     | Linux sysfs/procfs/ethtool/irqbalance/GRUB 读写原语            |
| `robot_rt_tool/transaction.py`、`state.py` | 事务应用、异步回读收敛、被动 IRQ 核验、漂移保护回滚与审计日志  |
| `robot_rt_tool/boot.py`                      | systemd 开机固化（`ExecStart` 重放 + `ExecStop` 自动回滚） |

运行单元测试（零外部依赖，使用临时目录模拟 sysfs/procfs/GRUB/systemd）：

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -v
```
