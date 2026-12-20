---
name: robot-rt-deploy
description: >-
  End-to-end one-click deployment, real-time tuning, verification, and boot
  persistence for x86 EtherCAT industrial PCs using Robot-RT. Use this skill
  when the user asks to deploy, copy, tune, verify, benchmark, or roll back
  robot-rt on a remote or local Linux PREEMPT_RT industrial PC (工控机).
---
# Robot-RT 一键部署与实时调优 Skill

本 Skill 指导 Agent 以零人工踩坑、可回滚、跨机型自适应的方式，将 `robot-rt` 一键部署到目标 x86 PREEMPT_RT 工控机，完成调优、开机固化、验收测试与环境清理。

## 前置信息确认

开始前向用户确认（若用户消息已给出则直接使用，不要重复追问）：

1. **目标主机**：IP/主机名、SSH 用户名、认证方式（SSH 密钥或密码）。
2. **是否启用需重启的 GRUB 隔离**：`cpu_isolation`（`isolcpus` / `nohz_full` / `rcu_nocbs` / `irqaffinity` / `iommu=pt`，必要时 `idle=poll`）会触发重启；如用户未明确授权重启，先仅做运行时调优并汇报，再询问是否写入 GRUB 并重启。
3. **EtherCAT 专用网口**（可选）：未指定时由 `robot_rt.py probe` 自动识别无默认路由的有线 PCI 网卡。

> **安全红线**：
>
> - 严禁同步 `X86主机实时性优化记录.md`、`.git/`、`__pycache__/` 和本机 `configs/hosts/`。
> - 不要把 SSH 或 sudo 密码写入任何仓库文件或打印到文档中；使用 `ROBOT_RT_SSH_PASS` 环境变量传给辅助脚本。
> - 写入 GRUB 后重启前，**必须**检查 `/etc/default/grub.d/90-robot-rt.cfg` 与 `/boot/grub/grub.cfg` 对应实时内核条目格式正确。

---

## 一键部署标准流程（6 步闭环）

### 第 1 步：部署代码到目标工控机（二选一）

- **方式 A：Git 克隆/拉取（优先用于可联网工控机且远端已是最新代码）**：
  ```bash
  ROBOT_RT_SSH_PASS='<password>' python3 .agents/skills/robot-rt-deploy/scripts/remote_exec.py \
    --host <ip> --user <user> --cmd '
  if [ -d ~/robot-rt/.git ]; then
    cd ~/robot-rt && git pull
  else
    git clone https://githubproxy.cc/https://github.com/LweiH219/robot-rt.git ~/robot-rt
  fi
  '
  ```
- **方式 B：局域网 `rsync` 安全同步（工控机无外网，或需要同步本地未推送的新改动时）**：
  使用内置零依赖同步脚本 [sync_to_ipc.py](./scripts/sync_to_ipc.py)（自动排除 `.git`、`__pycache__`、`configs/hosts/` 与敏感笔记）：
  ```bash
  ROBOT_RT_SSH_PASS='<password>' python3 .agents/skills/robot-rt-deploy/scripts/sync_to_ipc.py \
    --host <ip> --user <user>
  ```
  （若已配置免密 SSH 密钥，省略 `ROBOT_RT_SSH_PASS` 即可；脚本支持 `--remote-dir` 指定远端路径，默认 `~/robot-rt`。）

### 第 2 步：远端环境探测与自检（只读）

使用 [remote_exec.py](./scripts/remote_exec.py) 在目标工控机执行只读检查：

```bash
ROBOT_RT_SSH_PASS='<password>' python3 .agents/skills/robot-rt-deploy/scripts/remote_exec.py \
  --host <ip> --user <user> --cmd '
cd ~/robot-rt
python3 --version
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -v | tail -n 5
python3 robot_rt.py probe
echo "=== cpuidle ==="
cat /sys/devices/system/cpu/cpuidle/current_driver 2>/dev/null || echo none
echo "=== grub & service ==="
cat /proc/cmdline
ls -la /etc/default/grub.d/ configs/hosts/ 2>/dev/null || true
systemctl list-unit-files "*robot-rt*" 2>/dev/null || true
'
```

并根据识别出的专用 EtherCAT 网口 `<iface>` 进一步确认驱动与 IOMMU 状态：

```bash
ethtool -i <iface>
sudo dmesg | grep -i "Default domain type"
sudo python3 robot_rt.py status
```

### 第 3 步：按硬件类型生成并适配主机配置

1. **如已有旧的活动事务**：先执行 `sudo python3 robot_rt.py rollback` 回滚到基线状态（确保 `smt=on`，以便后续启用 GRUB 隔离时完整识别目标物理核及其 SMT 同胞核）。
2. **基于推荐极低抖动模板初始化**：
   ```bash
   sudo python3 robot_rt.py init --template ethercat-lowjitter --name $(hostname) --iface <iface> --overwrite
   ```
3. **按网卡驱动与 C-state 类型微调**（详细参数与实测依据见 [hardware_profiles.md](./references/hardware_profiles.md)）：
   - **Intel 多队列网卡（如 `igc`）+ ACPI C-state**：默认 `ethercat-lowjitter` 即可（`layout=shared`、`nic_queues.combined=1`、`napi.threaded=false`、`irq_priority=95`、`cstate.scope="all"`、`turbo.disabled=true`）。
   - **Realtek `r8169` 等 `IRQF_NO_THREAD` 单队列网卡**：将 `napi` 改为 `{"enabled": true, "threaded": true, "priority": 90}`（无独立 `irq/*` 线程，必须靠高优 Threaded NAPI 避免 `ksoftirqd` 饥饿）。
   - **BIOS 已禁用 C-state（`cpuidle=none`）**：若开启 GRUB 隔离，建议加 `"idle_poll": true`（防止内核退回 x86 `HLT` 导致 ~5 us 唤醒和 C1E 波动）；若基础主频偏低（如 ≤ 2.4 GHz），可设 `turbo.disabled=false` 并用 `freq_lock.min_khz/max_khz` 锁固定高频（如 `3600000`）。
   - **专用网口带静态子网 IP 路由（非默认路由）**：确认无业务冲突后在 `optimizations.link_up` 中设 `"allow_routed": true`。
   - **启用 GRUB 深度隔离（用户同意重启时）**：设 `optimizations.cpu_isolation.enabled = true`（保留 `irqaffinity: true`、`iommu_pt: true`）。

### 第 4 步：预览、事务应用与开机固化

```bash
cd ~/robot-rt
sudo python3 robot_rt.py plan --host $(hostname)    # 必须 0 个阻塞项（返回码 0）
sudo python3 robot_rt.py apply --host $(hostname)
sudo python3 robot_rt.py boot-install --host $(hostname)
```

若启用了 `cpu_isolation` 且更新了 GRUB，**重启前必须核验**：

```bash
cat /etc/default/grub.d/90-robot-rt.cfg
sudo grep -m 2 "vmlinuz-$(uname -r)" /boot/grub/grub.cfg
```

确认 `grub.cfg` 启动行完整包含 `isolcpus=... nohz_full=... rcu_nocbs=... irqaffinity=... iommu=pt` 后再重启。

### 第 5 步：重启后冷启动自启与全项绿灯核验

重启恢复连接后执行验收：

```bash
cat /proc/cmdline
cat /sys/devices/system/cpu/isolated
sudo dmesg | grep -i "Default domain type"          # 期望 Passthrough
systemctl status robot-rt-boot.service --no-pager   # 期望 active (exited), status=0/SUCCESS
cd ~/robot-rt
sudo python3 robot_rt.py status
sudo python3 robot_rt.py verify --observe 5         # 期望 核验结果: 通过
```

确认菜单/计划中所有已启用项状态均为 `已符合` 或 `已生效` 且 `blockers` 为空。

### 第 6 步：实时性压测与目录收尾清理

1. **按配置的 `soem_cpu` 和 `soem_priority` 执行压测**（切勿绑错核或用更低优先级）：
   - 若工控机存在 `~/Master_demo/build/ecat2can_master` 且接有从站回环：
     ```bash
     cd ~/Master_demo
     sudo taskset -c <soem_cpu> chrt -f <soem_priority> ./build/ecat2can_master <iface> looplat 1 3 30 1000 0
     ```
   - 若无从站，使用 `cyclictest` 验证主机 OS 唤醒抖动：
     ```bash
     sudo cyclictest -m -t 1 -p 80 -a <soem_cpu> -i 1000 -D 10s -q
     ```
2. **云端配置归档（备份优化完毕的主机配置到仓库 `configs/hosts/`）**：
   - 将工控机上验收通过的 `~/robot-rt/configs/hosts/<hostname>.json` 拉回本地仓库的 `configs/hosts/<hostname>.json`（确保文件只含 PCI/MAC 硬件身份和调优参数，无任何密码或临时字段）：
     ```bash
     ROBOT_RT_SSH_PASS='<password>' python3 .agents/skills/robot-rt-deploy/scripts/remote_exec.py \
       --host <ip> --user <user> --cmd 'cat ~/robot-rt/configs/hosts/$(hostname).json' \
       > configs/hosts/<hostname>.json
     ```
   - 提示用户按需提交并推送到 Git 云端备份（`git add configs/hosts/<hostname>.json && git commit -m "Backup <hostname> RT profile" && git push origin main`）；除非用户明确要求，不要擅自执行 `git push`。
3. **检查目标机业务 DevContainer 配置（可选）**：
   - 若目标工控机存在业务仓库 `.devcontainer/devcontainer.json`，可对照 [docs/DEVCONTAINER_RT_GUIDE.md](../../../docs/DEVCONTAINER_RT_GUIDE.md) 核查是否已配置 `--network=host`、`--ipc=host`、`--ulimit=rtprio=99`、`--ulimit=memlock=-1:-1`（且未误设 `--cpuset-cpus=2`），发现缺失时提醒用户或经确认后代为补齐。
4. **清理临时残留与权限**：
   - 删除 `/tmp` 下测试产生的 CSV/脚本；
   - 清理 `~/robot-rt` 内 `sudo` 产生的 `__pycache__` 并恢复属主：
     ```bash
     sudo rm -rf ~/robot-rt/__pycache__ ~/robot-rt/robot_rt_tool/__pycache__
     sudo chown -R <user>:<user> ~/robot-rt
     ```
   - 若工控机本地存在已废弃的旧主机配置（非本机、非云端备份），清理前需向用户确认。

---

## 回滚与卸载速查

- **仅回滚本次启动运行时改动**：`sudo python3 robot_rt.py rollback`
- **停用并彻底卸载开机固化与 GRUB 隔离**：`sudo python3 robot_rt.py boot-remove --include-grub`（重启后解除内核隔离）
