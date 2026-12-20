"""Hardware probing, P/E + SMT-aware CPU planning, and SOEM config handoff."""

from copy import deepcopy

from .optimizations import OPTIMIZATIONS, PlanningContext, evaluate_item_status
from .profile import (
    interface_binding_from_net,
    match_interface,
    merged_optimizations,
    validate_name,
    validate_profile,
)
from .state import TuningError


def choose_cpus(topology, layout='split', soem_cpu=None, net_cpu=None):
    """Select real-time CPU(s) avoiding E-cores, CPU0, and SMT sibling contention."""
    candidates = {
        row['cpu']: row for row in topology
        if row['online'] and (row['allowed'] or row.get('isolated')) and row['siblings']
    }
    if not candidates:
        raise TuningError('未检测到可用的在线逻辑 CPU')

    def validate_explicit(cpu, label):
        row = candidates.get(cpu)
        if row is None:
            raise TuningError(f'{label} 指定的 CPU{cpu} 离线或超出可用亲和性范围')
        if row['type'] == 'E':
            raise TuningError(f'{label} 指定的 CPU{cpu} 为能效核 (E-core)，不建议用于实时控制/收包')
        return cpu

    # Prefer non-E cores; if P cores are identified, strictly pick from P cores automatically.
    # Avoid CPU0's physical core first, and prefer primary thread (min sibling) on each physical core.
    p_cpus = [cpu for cpu, row in candidates.items() if row['type'] == 'P']
    auto_pool = p_cpus if p_cpus else [cpu for cpu, row in candidates.items() if row['type'] != 'E']
    auto_pool.sort(key=lambda c: (
        0 in candidates[c]['siblings'],
        c != min(candidates[c]['siblings']),
        c,
    ))

    if layout == 'shared':
        if soem_cpu is not None and net_cpu is not None and soem_cpu != net_cpu:
            raise TuningError('同核布局 (shared) 要求 soem_cpu 与 net_cpu 相同')
        requested = soem_cpu if soem_cpu is not None else net_cpu
        if requested is not None:
            cpu = validate_explicit(requested, '同核布局')
        elif auto_pool:
            cpu = auto_pool[0]
        else:
            raise TuningError('无法自动挑选合适的非 E 核，请检查拓扑后手动指定 --soem-cpu')
        return cpu, cpu

    # Split layout: two distinct physical cores (not SMT siblings of each other)
    soem_options = [validate_explicit(soem_cpu, 'SOEM')] if soem_cpu is not None else auto_pool
    net_options = [validate_explicit(net_cpu, '网卡')] if net_cpu is not None else auto_pool
    for s_cpu in soem_options:
        s_sibs = set(candidates[s_cpu]['siblings'])
        for n_cpu in net_options:
            if n_cpu != s_cpu and n_cpu not in s_sibs:
                return s_cpu, n_cpu
    raise TuningError('分核布局 (split) 需要两个不同物理核（非 SMT 同胞），请核对拓扑或改用 shared 布局')


def recommend_interface(interfaces):
    """Auto-pick the most likely dedicated EtherCAT wired NIC (not carrying default route, no upper)."""
    dedicated = [
        nic for nic in interfaces
        if not nic['default_route'] and not nic['upper_interfaces']
    ]
    if len(dedicated) == 1:
        return dedicated[0]
    up_dedicated = [nic for nic in dedicated if nic['operstate'] == 'up']
    if len(up_dedicated) == 1:
        return up_dedicated[0]
    if len(interfaces) == 1 and not interfaces[0]['default_route']:
        return interfaces[0]
    return dedicated[0] if dedicated else (interfaces[0] if interfaces else None)


def probe(host, interface_identity=None):
    """Collect full read-only hardware, OS, topology, power and network snapshot."""
    kernel = host.kernel()
    topology = host.topology(cpu_vendor=kernel.get('cpu_vendor'))
    interfaces = host.list_wired_interfaces()
    names = host.task_names()
    online_cpus = [row['cpu'] for row in topology if row['online']]
    report = {
        'kernel': kernel,
        'topology': topology,
        'possible_cpus': host.possible_cpus(),
        'cpufreq': host.policies(),
        'cpuidle': host.cpuidle_states(online_cpus),
        'turbo': host.turbo_state(),
        'smt': host.smt_state(),
        'rt_throttling': host.rt_throttling_state(),
        'irqbalance': host.irqbalance_state(names),
        'housekeeping': host.housekeeping_state(),
        'ktimers': host.ktimers_tasks(online_cpus, names),
        'auto_updates': host.auto_updates_state(),
        'grub': host.grub_isolation_state(),
        'interfaces': interfaces,
        'interface': None,
        'napi': {},
        'irq_tasks': {},
    }
    if interface_identity:
        if isinstance(interface_identity, str):
            identity = {'name': interface_identity}
        else:
            identity = interface_identity
        matched = match_interface(identity, interfaces)
        if matched is not None:
            report['interface'] = matched
            report['napi'] = host.napi(matched['name'], names)
            report['irq_tasks'] = {
                irq: host.irq_tasks(irq, names) for irq in matched['irqs']
            }
    return report


def build_host_profile(host, template, *, name=None, iface=None, soem_cpu=None, net_cpu=None,
                       layout=None, soem_priority=None, napi_priority=None):
    """Instantiate a concrete hardware-bound host profile from a reusable template."""
    report = probe(host)
    chosen_layout = layout or template.get('layout', 'split')
    s_cpu, n_cpu = choose_cpus(report['topology'], chosen_layout, soem_cpu, net_cpu)

    if iface:
        nic = match_interface({'name': iface}, report['interfaces'])
    else:
        nic = recommend_interface(report['interfaces'])
    if nic is None:
        raise TuningError('未检测到可用的 PCI 有线网卡，请检查网卡或手动指定 --iface')

    host_name = validate_name(name or report['kernel']['host'].split('.')[0] or 'robot-host')
    s_prio = soem_priority if soem_priority is not None else template.get('soem_priority', 40)
    default_napi = 45 if chosen_layout == 'shared' else 90
    n_prio = napi_priority if napi_priority is not None else template.get('napi_priority', default_napi)

    profile = {
        'schema_version': 1,
        'kind': 'host',
        'name': host_name,
        'template': template['name'],
        'description': f"基于模板 {template['name']} 在 {report['kernel']['host']} 上生成",
        'layout': chosen_layout,
        'soem_cpu': s_cpu,
        'net_cpu': n_cpu,
        'soem_priority': s_prio,
        'napi_priority': n_prio,
        'interface': interface_binding_from_net(nic),
        'optimizations': deepcopy(merged_optimizations(template)),
    }
    return validate_profile(profile)


def soem_yaml_snippet(plan):
    """Render ready-to-paste SOEM master_config.yaml snippet matching this host plan."""
    soem = plan['soem']
    return (
        f"bus_name: \"{soem['bus_name']}\"\n"
        f"thread_cpu: {soem['thread_cpu']}\n"
        f"thread_priority: {soem['thread_priority']}\n"
        f"communicate_rate: 1000\n"
    )


def create_plan(host, profile, *, allow_non_rt=False):
    """Build a complete, auditable execution plan for a host profile."""
    validate_profile(profile)
    if profile['kind'] != 'host':
        raise TuningError('规划与执行需要本机绑定配置 (kind=host)，请先用 init 绑定本机硬件')

    opts = merged_optimizations(profile)
    iface_identity = profile.get('interface')
    report = probe(host, interface_identity=iface_identity)
    layout = profile.get('layout', 'split')
    soem_cpu, net_cpu = choose_cpus(
        report['topology'],
        layout=layout,
        soem_cpu=profile.get('soem_cpu'),
        net_cpu=profile.get('net_cpu'),
    )
    soem_prio = profile.get('soem_priority', 40)
    default_napi = 45 if layout == 'shared' else 90
    napi_prio = opts['napi'].get('priority') or profile.get('napi_priority') or default_napi
    napi_threaded = opts['napi'].get('threaded', True)
    irq_prio = opts['irq_priority'].get('priority', 95)

    selected = [opt for opt in OPTIMIZATIONS if opts[opt.key].get('enabled', False)]
    net = report['interface']
    plan = {
        'profile_name': profile['name'],
        'iface': net['name'] if net else (iface_identity.get('name') if iface_identity else None),
        'interface_binding': deepcopy(iface_identity),
        'ifindex': net['ifindex'] if net else None,
        'device': net['device'] if net else None,
        'pci_address': net['pci_address'] if net else None,
        'layout': layout,
        'net_cpu': net_cpu,
        'napi_priority': napi_prio,
        'napi_threaded': napi_threaded,
        'irq_priority': irq_prio,
        'soem': {
            'bus_name': net['name'] if net else (iface_identity.get('name') if iface_identity else ''),
            'thread_cpu': soem_cpu,
            'thread_priority': soem_prio,
        },
        'selected': [opt.key for opt in selected],
        'blockers': [],
        'warnings': [],
        'changes': [],
        'napi_threads': [],
        'item_status': {},
        'isolation_cpus': [],
        'irqs_will_rebind': False,
    }
    ctx = PlanningContext(host=host, report=report, profile=profile, opts=opts, plan=plan)

    if not selected:
        ctx.block('至少需要启用一项优化')

    if not allow_non_rt and (report['kernel']['wsl'] or not report['kernel']['preempt_rt']):
        ctx.block('应用实时调优需要原生 PREEMPT_RT Linux 内核')

    if host.legacy_service_running():
        ctx.block('检测到旧服务 robot-rt-profile.service 正在运行，请先停用并迁移')

    needs_net = any(opt.net for opt in selected)
    if needs_net:
        if not net:
            ctx.block('配置启用了网卡优化，但未检测到匹配的绑定网口')
        else:
            if net['upper_interfaces']:
                ctx.block(f"网口 {net['name']} 存在上层接口 ({', '.join(net['upper_interfaces'])})，请使用专用 EtherCAT 网口")
            routes = host.routes(net['name'])
            if routes and not opts['link_up'].get('allow_routed'):
                ctx.block(f"网口 {net['name']} 承载普通 IP 路由 ({', '.join(routes)})，请使用专用 EtherCAT 网口")
            if 'napi' in plan['selected'] and napi_threaded:
                plan['napi_threads'] = [
                    {'tid': tid, **info}
                    for tid in report['napi']
                    if (info := host.task_info(tid)) is not None
                ]

    if layout == 'shared' and napi_threaded and ({'irq', 'napi'} & set(plan['selected'])) and not ({'irq', 'napi'} <= set(plan['selected'])):
        ctx.warn('同核布局仅启用了 IRQ 或 NAPI 其中一项，请确认收包路径的优先级顺序')

    for opt in selected:
        start_c = len(plan['changes'])
        start_b = len(plan['blockers'])
        opt.configure(ctx)
        plan['item_status'][opt.key] = evaluate_item_status(
            ctx, opt, plan['changes'][start_c:], plan['blockers'][start_b:]
        )

    return plan, report
