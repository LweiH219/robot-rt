# Robot RT

用于在机器人 MiniPC 上规划、应用和回滚 EtherCAT 主机实时性配置。需要 Python 3.10+ 和 `ip`，调整网卡中断合并时还需要 `ethtool`。工具负责主机侧 IRQ、NAPI、网卡与电源设置。SOEM 参数由操作者填入 SOEM 端配置文件。

| 命令 | 用途 |
| --- | --- |
| `menu` | 交互勾选优化、看预览，再选择仅本次应用或开机部署 |
| `probe` | 只读探测内核、CPU 拓扑、电源策略和目标网口 |
| `plan` | 只读预览当前值、目标值、阻塞原因和 SOEM 建议配置 |
| `apply` | 重新探测，保存原值，逐项应用和回读 |
| `verify` | 核验主机当前配置，可选被动观察目标网卡 IRQ 投递 |
| `status` | 查看当前事务和待恢复项 |
| `rollback` | 以应用的相反顺序恢复原值，回读确认 |
| `history` | 查询审计记录，通过事务 ID 关联整次操作 |
| `boot-install` / `boot-remove` | 安装并启用、或卸载开机配置 |
| `boot-status` | 查看持久化文件和启用状态 |

非交互命令支持 `--json`。`probe`、`plan`、`boot-status` 和菜单预览无需 root。实机上用 `sudo` 进入菜单即可确认应用或安装。

## 在 WSL 预览

```bash
python3 robot_rt.py probe --iface eth0
python3 robot_rt.py menu --iface eth0 --soem-cpu 0
python3 robot_rt.py plan --iface eth0 --layout shared --soem-cpu 0 --keep-coalesce
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest -v
```

在 WSL 上，`plan` 可以打印候选和阻塞项，存在阻塞项时返回 2。当前 WSL 网卡缺少目标 PCI IRQ，`apply` 需要原生 PREEMPT_RT Linux。单元测试使用临时目录模拟 sysfs、IRQ 和线程状态。

## 在 MiniPC 上部署

先用 `probe` 核对目标主机。下例使用记录中 M9 PRO 的 `enp2s0`、CPU4 和 CPU6。菜单打开时只读探测，逐项显示「已符合」「待调整」或「无法核验」。五项默认勾选，`[x]` 表示纳入方案，已符合的设置在应用时会跳过。输入编号切换，`a` 全选，`n` 全清，回车刷新并预览，`q` 退出。预览显示原值、目标值、写入位置和 SOEM 建议配置。开机应用在预览后单独选择并确认。

```bash
sudo python3 robot_rt.py menu --iface enp2s0 --layout split --soem-cpu 4 --net-cpu 6
```

需要自动化调用时可以直接执行以下命令。

```bash
python3 robot_rt.py probe --iface enp2s0

python3 robot_rt.py plan --iface enp2s0 --layout shared --soem-cpu 4
python3 robot_rt.py plan --iface enp2s0 --layout split --soem-cpu 4 --net-cpu 6
```

`plan` 末尾会给出 `bus_name`、`thread_cpu` 和 `thread_priority` 的 YAML 片段。将选定方案的片段填入 SOEM 端配置文件。主机工具不需要知道 SOEM 的进程、线程 ID 或配置文件路径。

停止 SOEM 主站及目标网口上的控制任务后，使用与预览相同的参数应用配置，再核验主机。

```bash
sudo python3 robot_rt.py apply --iface enp2s0 --layout split --soem-cpu 4 --net-cpu 6
sudo python3 robot_rt.py verify
sudo python3 robot_rt.py status
```

- `shared` 将网卡和 SOEM 放在同一个逻辑 CPU。`split` 使用两个不同物理核。自动选核使用 Linux 混合 PMU 导出的 `cpu_core` 和 `cpu_atom` CPU 集合。拓扑已知但核型无法识别时，由用户核对并通过 `--soem-cpu`、`--net-cpu` 指定。已识别的 E 核会被排除。
- 默认 SOEM FIFO 40，同核 NAPI FIFO 45，分核 NAPI FIFO 90。45 是首版的同核试验值。想单独比较布局时，两组显式传入相同的 `--napi-priority`。比较 SOEM FIFO 20 时传 `--soem-priority 20`。IRQ 的优先级保留原值，同核会检查目标 IRQ 的实际线程优先级。
- 主机设置包含目标 CPU 对应策略的 `performance`、全机 Intel `no_turbo=1`，以及专用网口的 RX 中断合并关闭。RX 合并设置包含 `rx-usecs=0`，驱动报告帧数阈值大于 1 时同时设 `rx-frames=1`。`--keep-governor`、`--keep-turbo`、`--keep-coalesce`、`--keep-irq`、`--keep-napi` 分别跳过对应项。当前网卡后端使用 PCI MSI/MSI-X 和可识别的 threaded NAPI 线程，受管 IRQ 无法按计划迁移时应用会失败并回滚。同核只选 IRQ 或 NAPI 其中一项时，请根据实际收包路径确认 SOEM 调度参数。
- 工具检查目标网口是否承载普通 IP 路由或被网桥、bond、VLAN 等上层接口使用。运行中的 `irqbalance` 由现有系统配置负责。已排除目标 IRQ 后，可以用 `--irqbalance-configured` 告知工具。使用旧 `robot-rt-profile.service` 的主机按下方迁移步骤操作。

在台架上运行已有物理 CAN 回环工具时，可在另一终端被动查看 IRQ 的逐 CPU 计数增量。

```bash
sudo python3 robot_rt.py verify --observe 5
```

验收以原有物理回环程序的 WKC、未匹配帧和业务截止期数据为准，固定周期与无限速模式分别比较。

停止主站后运行以下命令恢复本次应用前的值。

```bash
sudo python3 robot_rt.py rollback
sudo python3 robot_rt.py history --limit 30
```

## 变更记录与恢复

- `/run/robot-rt/tool/state.json` 保存本次启动的活动事务和恢复原值。写入系统参数之前先保存原值。应用失败自动尝试恢复。若进程被强制终止，或部分项恢复失败，用 `status` 查看待恢复项，再执行 `rollback`。
- `/var/log/robot-rt/audit.jsonl` 在回滚和重启后继续保留，记录 UTC 时间、操作者 UID、事务 ID、原值、目标值、回读结果及恢复结果。`history --json` 可供自动处理。日志路径不可写时应用会停止，回滚仍会尝试恢复主机配置。

## 开机应用与持久化文件

菜单里的优化项写入运行时状态。只有选择开机应用或执行 `boot-install` 才会安装以下文件，并启用从下次开机起执行的 systemd 服务。

| 文件 | 用途 |
| --- | --- |
| `/usr/local/lib/robot-rt/boot/robot_rt.py` | systemd 执行的 Python 入口 |
| `/usr/local/lib/robot-rt/boot/robot_rt_tool/` | 与入口一起安装的程序模块 |
| `/etc/robot-rt/boot-profile.json` | 选定优化项、接口和 CPU/优先级参数 |
| `/etc/systemd/system/robot-rt-boot.service` | 开机应用及服务停止时的恢复入口 |
| `/etc/systemd/system/multi-user.target.wants/robot-rt-boot.service` | systemd 启用链接 |

服务启动时重新探测 IRQ 和 NAPI 线程，并核对网口设备路径。专用网口需要由系统原有网络配置在服务执行前置为 UP，使驱动完成 IRQ 注册。若机器人主站也由 systemd 启动，在主站单元中加 `Requires=robot-rt-boot.service` 和 `After=robot-rt-boot.service`。使用 `journalctl -u robot-rt-boot.service -b` 查看启动结果。

从旧实时服务迁移时，先停止主站，再停止旧服务并取消开机启动。即使旧服务当前没有运行，`boot-install` 也会检查其启用状态。

```bash
sudo systemctl disable --now robot-rt-profile.service
```

```bash
sudo python3 robot_rt.py boot-install --iface enp2s0 --layout split --soem-cpu 4 --net-cpu 6
python3 robot_rt.py boot-status
sudo python3 robot_rt.py boot-remove
```

先停止主站再卸载。`boot-remove` 等待服务停止并确认其活动事务已恢复，然后禁用服务并清理安装文件。停止等待超时或恢复失败时会保留安装文件，可查看 `systemctl status robot-rt-boot.service` 后重试。要更新已安装的版本，可用新版源码的 `boot-remove` 卸载当前版本，再从新版源码安装。手动 `apply` 产生的事务继续用 `rollback` 恢复。

## 代码结构与新增优化项

| 模块 | 职责 |
| --- | --- |
| `robot_rt.py`、`robot_rt_tool/cli.py` | 入口、参数解析和命令分发 |
| `robot_rt_tool/terminal.py` | 交互菜单与预览输出 |
| `robot_rt_tool/optimizations.py` | 优化项定义、主机探测和规划 |
| `robot_rt_tool/linux.py`、`changes.py` | Linux 读写与单项改动的读取、写入、比较 |
| `robot_rt_tool/transaction.py`、`state.py` | 应用、核验、回滚及审计记录 |
| `robot_rt_tool/boot.py` | 开机配置重放、systemd 安装和卸载 |

新增优化时，在 `optimizations.py` 添加规划函数并注册到 `OPTIMIZATIONS`，填写显示名与写入位置。菜单、`--keep-<key>` 和开机配置会从登记的同一个 key 读取。现有文件、IRQ、网卡和线程改动可复用事务流程。引入新的写入类型时，在 `changes.py` 补齐读取、写入、核验所需的操作，并覆盖恢复路径。

## Git

源码、测试和说明使用 Git 管理。原始调试记录含登录凭据，保留为本地参考并由 `.gitignore` 排除。运行状态与审计日志按上述路径存放在项目外。
