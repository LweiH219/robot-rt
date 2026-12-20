# DevContainer / Docker 实时控制配置指南

本文档说明在已通过 `robot-rt` 完成宿主机实时调优（含 `isolcpus=managed_irq,domain,<rt_cpus>`）的工控机上，如何正确配置 `.devcontainer/devcontainer.json`（或 `docker run` 参数），既让容器内的 EtherCAT / `ros2_control` 主站享受亚微秒级实时性，又避免容器内的 VS Code Server、`clangd`、编译与普通 ROS 2 节点干扰实时核。

> **为什么不把 `devcontainer.json` 做成 `robot-rt` 的系统级优化项？**
> `robot-rt` 的 18 项优化作用于宿主机内核与 systemd 开机固化，而 `devcontainer.json` 属于各业务代码仓库的版本受控文件（且修改后需在 VS Code 中执行 **Rebuild Container** 生效），更适合按本指南在业务仓库中一次性配置好并随业务仓库管理。

---

## 1. 先理解一个核心机制（避免最大误区）

当宿主机已生效 `isolcpus=managed_irq,domain,2-3`（以隔离 CPU 2 及其 SMT 同胞核 3 为例）时：

- Linux 调度器已经将 CPU 2 移出通用负载均衡域，因此**容器内所有普通进程（VS Code Server、`clangd`、`colcon build`、普通 ROS 2 节点）默认不会自动调度到 CPU 2**；
- 只要 Docker 容器**不限制** `--cpuset-cpus`（默认继承全部在线核），容器内的实时主站程序就可以通过 `taskset -c 2 chrt -f 40` 或 C++ `pthread_setaffinity_np({2})` 显式绑上 CPU 2。

> **千万不要做的事**：**不要**给整个开发容器加 `--cpuset-cpus=2`！否则 `clangd`、编译器和所有普通 ROS 2 节点都会被强行塞进 CPU 2，直接毁掉实时性。

---

## 2. 按使用场景选择配置

先通过 `sudo python3 robot_rt.py plan --host $(hostname)` 查清本机的三个关键参数（例如 `sentry` 为 `enp46s0` / CPU `2` / FIFO `40`，`tide` 为 `enp3s0` / CPU `2` / FIFO `40`）。

### 场景 A：一体化容器（在 DevContainer 内开发，同时也在该容器内运行实时主站/控制节点）

**不要加 `--cpuset-cpus`**。确认 `devcontainer.json` 包含以下关键配置：

```jsonc
{
  "runArgs": [
    "--network=host",
    "--ipc=host",
    "--privileged",
    "--ulimit=rtprio=99",
    "--ulimit=memlock=-1:-1"
  ],
  "containerEnv": {
    "ECAT_IFACE": "enp46s0",
    "ECAT_RT_CPU": "2",
    "ECAT_RT_PRIO": "40"
  },
  "customizations": {
    "vscode": {
      "settings": {
        "clangd.arguments": ["-j=4"]
      }
    }
  }
}
```

各项作用说明：
- `--network=host`：直通宿主机网卡，容器内可直接访问 EtherCAT 专用口（`enp46s0` / `enp3s0`）。
- `--ipc=host`：共享宿主机 IPC 命名空间，提升 ROS 2 进程间/跨容器共享内存通信性能。
- `--ulimit=rtprio=99`：允许容器内进程（含非 root 用户）设置 `SCHED_FIFO` 实时优先级（Docker 默认 `0`，会导致非 root 用户 `chrt` 失败）。
- `--ulimit=memlock=-1:-1`：解除锁内存上限（Docker 默认仅 **8 MB**，调用 `mlockall(MCL_CURRENT | MCL_FUTURE)` 时极易报 `ENOMEM`）。
- `--privileged`（或最小权限替代）：打开 EtherCAT 原始套接字和创建测试用 `vcan` 所需；若生产环境希望收敛权限，可替换为：
  ```jsonc
  "--cap-add=NET_RAW",
  "--cap-add=NET_ADMIN",
  "--cap-add=SYS_NICE",
  "--cap-add=IPC_LOCK"
  ```
- `"clangd.arguments": ["-j=4"]`：限制 C++ 语言服务器后台索引线程数，避免写代码时把非实时管理核吃满造成卡顿。

### 场景 B：纯非实时容器（只跑视觉/规划/算法，EtherCAT 主站在宿主机或另一独立容器运行）

在 `runArgs` 中显式加上非实时核集合，从 cgroup 层彻底禁止容器内任何进程碰实时核 CPU 2：

```jsonc
  "runArgs": [
    "--network=host",
    "--ipc=host",
    "--cpuset-cpus=0,4,6,8-15"
  ]
```

> 可在宿主机运行 `cat /sys/devices/system/cpu/online` 去掉实时核（如 `2`）得到本机对应的 `--cpuset-cpus` 列表。

---

## 3. 修改后生效与容器内自检

修改 `devcontainer.json` 后，在 VS Code 命令面板执行 **Dev Containers: Rebuild Container** 使新 `runArgs` 与 `containerEnv` 生效，然后在容器终端执行以下 4 步自检：

```bash
# 1. 检查 RT 优先级与锁内存上限（期望 rtprio=99, memlock=unlimited）
ulimit -r -l

# 2. 检查能否成功绑到实时核 CPU 2 并切到 SCHED_FIFO 40（普通用户无需 sudo）
taskset -c "${ECAT_RT_CPU:-2}" chrt -f "${ECAT_RT_PRIO:-40}" \
  bash -c 'echo "CPU=$(ps -o psr= -p $$ | tr -d " ")"; chrt -p $$'

# 3. 检查专用 EtherCAT 网口在容器内可见且为 UP
ip -br link show dev "${ECAT_IFACE:-enp46s0}"

# 4. 检查本机 robot-rt 隔离核状态（期望看到 2-3）
cat /sys/devices/system/cpu/isolated
```

---

## 4. 容器内运行实时程序与回环测试的常见注意事项

1. **主站绑核与优先级必须与 `robot-rt` 主机配置一致**：
   - 优先在主站配置文件（如 `master_config.yaml`）中写入 `bus_name`、`thread_cpu: 2`、`thread_priority: 40`；
   - 实时控制进程内建议调用 `mlockall(MCL_CURRENT | MCL_FUTURE)`，防止冷启动缺页引入百微秒尖刺；
   - `thread_priority` 须**低于**宿主机网卡中断/NAPI 优先级（`sentry` IRQ 为 `FIFO 95`，`tide` NAPI 为 `FIFO 90`）。
2. **容器内非 root 用户执行需创建 `vcan` 的测试脚本时**：
   - 如 `ros2 run loop_test bridge_physical_loop` 会调用 `ip link add ... type vcan`，容器内普通用户直接运行会报 `RTNETLINK answers: Operation not permitted`，需用 `sudo` 并重新 `source` ROS 环境：
     ```bash
     sudo bash -c '
     source /opt/ros/jazzy/setup.bash
     source /workspaces/<your_ws>/install/setup.bash
     ros2 run loop_test bridge_physical_loop \
       --bus-name enp46s0 --tx-channel 1 --rx-channel 3 \
       --communicate-rate 4000 \
       --master-priority 40 --master-cpu 2 \
       --client-priority 50 --client-cpu 4 \
       --duration 10 --load-frames 7
     '
     ```
   - 若宿主机尚未加载 `vcan` 模块，在宿主机执行一次 `sudo modprobe vcan` 即可。
3. **编译限流**：在容器内执行 `colcon build` 时建议加 `--parallel-workers 4`（或 `6`），避免编译占满所有管理核导致 SSH / 桌面卡顿。
