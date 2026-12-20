# Robot-RT 配置目录说明

配置文件全部采用标准 **JSON** 格式（零外部依赖），分为两类目录：

- `templates/`：跨工控机共享的调优模板，只描述调优意图（布局、优先级、各项优化开关与目标参数），**不包含具体主机的网卡名或 CPU 编号**。
- `hosts/`：每台工控机通过 `python3 robot_rt.py init` 生成的本机绑定配置，自包含完整参数及目标网口的稳定硬件身份（`pci_address`、`permanent_mac`、`device_path`、`vendor_id`、`device_id`）。

> **运维建议**：每台工控机的 `configs/hosts/` 下建议只保留当前生效的 1 个主机配置（如 `<hostname>.json`），避免打开 `menu` 时误选旧配置；通过 `rsync` 跨机同步代码时建议加上 `--exclude='configs/hosts/'`。

---

## 1. 内置模板对比

| 模板文件 | 布局 | 特点与适用场景 |
| --- | --- | --- |
| `ethercat-lowjitter.json` | `shared` | **推荐（实测 ≤ 1 us 级抖动）**：关 SMT/Turbo、锁定实时核基准频、全核禁深 C-state、网卡单队列+关流控+关 RX/TX 中断合并+`threaded=0`、IRQ 线程 `FIFO 95` 与 SOEM `FIFO 40` 同核、开启内核降噪（`ktimers`/`vm.stat_interval`/看门狗/`workqueue`）；预置 `cpu_isolation` 含 `irqaffinity` 与 `iommu_pt`（默认关闭，按需在菜单按 `17` 开启并重启）。 |
| `ethercat-split.json` | `split` | 通用分核基线：SOEM（FIFO 40）与网卡 IRQ/NAPI（FIFO 90）分离在两个不同 P 核，关闭 Turbo 与 RX 中断合并，启用 `irqbalance` 避让，无需重启。 |
| `ethercat-shared.json` | `shared` | 轻量同核方案：SOEM（FIFO 40）与网卡 Threaded NAPI（FIFO 45）共用同一 P 核。 |
| `ethercat-isolated.json` | `split` | 在 `ethercat-split` 基础上默认启用 `epp=performance` 与 GRUB 整核隔离（需重启）。 |

---

## 2. 常用 `optimizations` 字段速查

当需要针对特殊网卡或主机微调 `configs/hosts/<hostname>.json` 时，可参考以下常用字段（修改后记得先 `rollback` → `apply` → `boot-install`）：

| Key | 常用字段与说明 |
| --- | --- |
| `link_up` | `allow_routed: true` — 当专用 EtherCAT 网口配了静态子网 IP（非默认路由）时允许放行。 |
| `turbo` | `disabled: true` 关闭 Intel Turbo（控温且频点稳定）；若需手动锁定高于基准频的固定频点，设为 `false` 并配合 `freq_lock`。 |
| `freq_lock` | `mode: "base" \| "max"`、`scope: "rt_cpus" \| "all"`；可选指定 `min_khz` / `max_khz`（例如 `3600000` 锁定固定 3.6 GHz）。 |
| `cstate` | `max_cstate: 0`（保持 POLL，禁用 C1+）或 `1`（保留 C1，禁用 C2+）；`scope: "all"`（推荐，防止其余核进深休眠拉低 Intel Uncore/Package 频点）或 `"rt_cpus"`。若主机 BIOS 已关 C-state（`cpuidle=none`），工具会自动跳过。 |
| `nic_queues` | `combined: 1` 将多队列网卡（如 `igc`）收束为单队列；单中断驱动（如 `r8169`）自动放行。 |
| `pause` | `autoneg: false, rx: false, tx: false` 关闭流控；若 `rx/tx` 已为 `off`，工具不会强刷 `autoneg`。 |
| `coalesce` | `rx_usecs: 0`、`tx_usecs: 0`、`rx_frames: 1`、`adaptive_rx: false`。 |
| `irq_priority` | `priority: 95` 提升 `irq/<IRQ>-*` PREEMPT_RT 中断线程优先级；硬中断直通驱动（如 `r8169`）自动跳过。 |
| `napi` | `threaded: false`（`igc` 同核直通推荐）或 `threaded: true, priority: 90`（分核或 `r8169` 同核推荐）。 |
| `housekeeping` | `ktimers_priority: 85`、`vm_stat_interval: 120`、`disable_watchdog: true`、`isolate_workqueue: true`（自动避开实时核及内核既有隔离核）。 |
| `cpu_isolation` | `mode: "rt_cores" \| "custom"`、`nohz_full: true`、`rcu_nocbs: true`、`irqaffinity: true`、`iommu_pt: true`（开启 `iommu=pt` 消除 IOVA 刷新抖动）、`idle_poll: true`（仅当 `cpuidle=none` 时建议开启 `idle=poll`）。 |

---

## 3. 跨机部署与模板共享

```bash
# 1. 列出当前工作区中的模板与主机配置
python3 robot_rt.py profile list

# 2. 导出自定义模板供其他工控机使用
python3 robot_rt.py profile export ethercat-lowjitter /tmp/team-lowjitter.json

# 3. 在新工控机导入模板并生成本机硬件绑定配置
python3 robot_rt.py profile import /tmp/team-lowjitter.json
sudo python3 robot_rt.py init --template ethercat-lowjitter --overwrite

# 4. 预览 → 应用 → 核验 → 开机固化
sudo python3 robot_rt.py plan --host $(hostname)
sudo python3 robot_rt.py apply --host $(hostname)
sudo python3 robot_rt.py verify --observe 5
sudo python3 robot_rt.py boot-install --host $(hostname)
```
