# 异构工控机实时调优参考手册

本文档沉淀两类已实机压测验证的 x86 PREEMPT_RT 硬件组合调优方案，供 Agent 在第 3 步按实际硬件自适应调整主机配置时参考。

---

## 1. Intel 多队列网卡（`igc` I225/I226 等）+ 开启 ACPI C-state

**典型特征**：
- `ethtool -i <iface>` 显示 `driver: igc`（或支持 `ethtool -L combined` 与独立 `irq/<IRQ>-*` PREEMPT_RT 线程的 Intel 网卡）
- `/sys/devices/system/cpu/cpuidle/current_driver` 为 `acpi_idle` 或 `intel_idle`（存在 `state0..state3`）

**推荐配置**（直接基于 `ethercat-lowjitter` 模板，按需开启 `cpu_isolation`）：
- `layout`: `"shared"`（SOEM FIFO 40 与单队列 NIC IRQ FIFO 95 位于同一 P 核，消除跨核 L3 缓存弹跳与 SOEM `ppoll(50us)` / NAPI 锁竞争）
- `smt`: `enabled=true, enabled_state=false`
- `turbo`: `enabled=true, disabled=true`
- `freq_lock`: `enabled=true, mode="base", scope="rt_cpus"`（防止空闲降至 400 MHz）
- `cstate`: `enabled=true, max_cstate=0, scope="all"`（**关键**：不能只禁单核，否则其他核进 C1E/C2/C3 会导致 Intel Package/Uncore 降频，引入约 +13 us 双峰抖动）
- `nic_queues`: `enabled=true, combined=1`（减少多队列中断与缓存抖动，触发自动重绑新 IRQ）
- `pause`: `enabled=true, autoneg=false, rx=false, tx=false`
- `coalesce`: `enabled=true, rx_usecs=0, tx_usecs=0, rx_frames=1, adaptive_rx=false`
- `irq_priority`: `enabled=true, priority=95`
- `napi`: `enabled=true, threaded=false`（在 PREEMPT_RT 上由高优 `irq/*` 线程直接跑 NAPI，免去一次线程切换）
- `housekeeping`: `enabled=true`（`ktimers_priority=85`、`vm_stat_interval=120`、`disable_watchdog=true`、`isolate_workqueue=true`）
- `cpu_isolation`（重启生效）：`enabled=true, mode="rt_cores", nohz_full=true, rcu_nocbs=true, irqaffinity=true, iommu_pt=true, idle_poll=false`

**预期验收指标**：
- OS 唤醒抖动 σ ≤ 0.2 us，纯 EtherCAT RTT σ ≤ 0.5 us
- 30 s 1 kHz CAN 回环 `looplat` 抖动 σ ≈ **0.8–1.0 us**，99.9%+ 集中在主档，零丢帧

---

## 2. Realtek 单队列网卡（`r8169`）+ BIOS 禁 C-state（`cpuidle=none`）

**典型特征**：
- `ethtool -i <iface>` 显示 `driver: r8169`（单中断、`ethtool -l` 报 `Operation not supported`、驱动采用 `IRQF_NO_THREAD` 无独立 `irq/<IRQ>-*` 线程、`ethtool -a` 在 `RX/TX=off` 时保持 `Autonegotiate=on`）
- `/sys/devices/system/cpu/cpuidle/current_driver` 为 `none`（BIOS 关闭了 ACPI C-state，但 Linux 默认 `default_idle()` 仍会执行 x86 `HLT`，引入约 4–5 us 唤醒与 C1E 波动）

**推荐微调项**（在 `ethercat-lowjitter` 生成的 `configs/hosts/<hostname>.json` 基础上修改）：
1. **`napi` 改为启用高优 Threaded NAPI**：
   ```json
   "napi": { "enabled": true, "threaded": true, "priority": 90 }
   ```
   （同步设置顶层 `"napi_priority": 90`；因 `r8169` 无独立 IRQ 线程，若 `threaded=false` 收包会落入低优先级 `ksoftirqd` 被 SOEM 抢占）
2. **启用 GRUB `idle=poll`**（应对 `cpuidle=none` 退回 `HLT`）：
   ```json
   "cpu_isolation": {
     "enabled": true,
     "mode": "rt_cores",
     "nohz_full": true,
     "rcu_nocbs": true,
     "irqaffinity": true,
     "iommu_pt": true,
     "idle_poll": true
   }
   ```
3. **如基础主频偏低（≤ 2.4 GHz）导致单次 EtherCAT RTT 接近 ~60 us 踩中 CAN 6/7 拍轮询边界**：
   ```json
   "turbo": { "enabled": true, "disabled": false },
   "freq_lock": { "enabled": true, "mode": "base", "scope": "rt_cpus", "min_khz": 3600000, "max_khz": 3600000 }
   ```
   （固定 3.6 GHz 兼顾恒频零漂移、低温 ~51–57°C 与 ~56 us 单次往返）
4. **若专用网口配了静态子网 IP（如 `192.168.100.x/24`，非默认路由）**：
   ```json
   "link_up": { "enabled": true, "allow_routed": true }
   ```

**预期验收指标**：
- 纯 EtherCAT RTT σ ≈ **0.25 us**，OS 唤醒 σ ≈ **0.14–0.25 us**
- 30 s 1 kHz CAN 回环 `looplat` 抖动 σ ≈ **0.9–1.3 us**，零丢帧

---

## 3. 常见异常速查

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `plan` 报 `网口承载普通 IP 路由` | 专用口有静态网段 IP（非默认路由） | 确认非管理口后在 `link_up` 加 `"allow_routed": true` |
| `apply` 报 `当前启动已有活动事务` | 本次启动已有 `robot-rt` 应用快照 | 先 `sudo python3 robot_rt.py rollback` 再 `apply` |
| 重启前写 GRUB 仅隔离了单线程 `2` 而非 `2-3` | 写入时 `smt` 已经处于 `off` | 先 `rollback` 使 `smt=on` 暴露同胞核，再 `apply` + `boot-install` |
| `looplat` 抖动远高于预期（如 5–10 us） | 绑核/优先级与配置不匹配，或 `6 × RTT` 踩在 CAN 回声边界 | 核对 `taskset -c <soem_cpu> chrt -f <soem_priority>`，并用 `probe` 看 `exchanges` 分布与 `first_ecat_us` |
| 重启后 `robot-rt-boot.service` 仍应用旧配置 | 修改 `configs/hosts/<host>.json` 后未重新固化 | 执行 `sudo python3 robot_rt.py boot-install --host <host>` 同步到 `/etc/robot-rt/boot-profile.json` |
