# Robot-RT 配置目录说明

采用标准 **JSON** 格式（零外部依赖），分为两类目录：

- `templates/`：跨工控机共享的调优模板，只描述策略意图（布局、优先级、各项优化开关与目标参数），**不包含具体主机的网卡名或 CPU 编号**。
  - `ethercat-split.json`：推荐分核方案（SOEM 与网卡 IRQ/NAPI 分离在两个不同 P 核，关闭 Turbo 与 RX 中断合并，启用 Threaded NAPI FIFO 90 与 `irqbalance` 避让）。
  - `ethercat-shared.json`：同核方案（SOEM FIFO 40 与网卡 NAPI FIFO 45 共用同一 P 核）。
  - `ethercat-isolated.json`：深度隔离方案（在 `ethercat-split` 基础上开启 EPP 与 GRUB 整核隔离，自动包含 SMT 同胞核，需重启生效）。
  - `ethercat-lowjitter.json`：极低抖动同核方案（关闭 SMT/Turbo、锁定实时核基准频率、全核禁深度 C-state、网卡单队列+关流控+关中断合并+`threaded=0`、IRQ 线程 FIFO 95 同核免跨核锁竞争，并启用内核降噪 `ktimers`/看门狗/`workqueue`）。
- `hosts/`：每台工控机通过 `python3 robot_rt.py init` 生成的本机配置文件，自包含完整参数以及目标网口的稳定硬件身份（`pci_address`、`permanent_mac`、`device_path`）。

## 跨机部署流程

1. 将仓库或导出的模板拷贝到新工控机。
2. 在新工控机执行 `python3 robot_rt.py init --template ethercat-split`，自动按该机真实拓扑选核并绑定专用有线网卡。
3. 使用 `plan` → `sudo apply` → `sudo verify --observe 5` 验证后再执行 `sudo boot-install` 固化。
