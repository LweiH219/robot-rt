"""Zero-dependency JSON templates and hardware-bound host profiles."""

from copy import deepcopy
import json
from pathlib import Path
import re

from .state import TuningError, atomic_write, cpu_set

SCHEMA_VERSION = 1
VALID_LAYOUTS = {'split', 'shared'}
VALID_OPT_KEYS = {
    'link_up', 'governor', 'turbo', 'freq_lock', 'cstate',
    'nic_queues', 'pause', 'coalesce', 'irq', 'irq_priority', 'napi',
    'epp', 'smt', 'rt_throttling', 'irqbalance', 'housekeeping', 'auto_updates', 'cpu_isolation',
}
IDENTITY_FIELDS = ('pci_address', 'permanent_mac', 'device_path', 'vendor_id', 'device_id')


def default_optimizations():
    return {
        'link_up': {'enabled': True},
        'governor': {'enabled': True, 'value': 'performance', 'scope': 'rt_cpus'},
        'turbo': {'enabled': True, 'disabled': True},
        'freq_lock': {'enabled': False, 'mode': 'base', 'scope': 'rt_cpus'},
        'cstate': {'enabled': False, 'max_cstate': 0, 'scope': 'rt_cpus'},
        'nic_queues': {'enabled': False, 'combined': 1},
        'pause': {'enabled': False, 'autoneg': False, 'rx': False, 'tx': False},
        'coalesce': {'enabled': True, 'rx_usecs': 0, 'rx_frames': 1, 'adaptive_rx': False},
        'irq': {'enabled': True},
        'irq_priority': {'enabled': False, 'priority': 95},
        'napi': {'enabled': True, 'threaded': True},
        'epp': {'enabled': False, 'value': 'performance'},
        'smt': {'enabled': False, 'enabled_state': False},
        'rt_throttling': {'enabled': False, 'runtime_us': -1},
        'irqbalance': {'enabled': True},
        'housekeeping': {
            'enabled': False,
            'ktimers_priority': 85,
            'vm_stat_interval': 120,
            'disable_watchdog': True,
            'isolate_workqueue': True,
        },
        'auto_updates': {
            'enabled': False,
            'disable_apt': True,
            'disable_livepatch': True,
        },
        'cpu_isolation': {
            'enabled': False,
            'mode': 'rt_cores',
            'nohz_full': True,
            'rcu_nocbs': True,
            'irqaffinity': True,
            'iommu_pt': False,
        },
    }


def validate_name(name):
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', name) or name in {'.', '..'}:
        raise TuningError('配置名称只允许字母、数字、点、下划线和连字符，且不能为 . 或 ..')
    return name


def load_json(path):
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise TuningError(f'无法读取配置文件 {path}: {exc}') from exc
    if not isinstance(data, dict):
        raise TuningError(f'{path}: 配置文件根节点必须为 JSON 对象')
    return data


def save_json(path, data, mode=0o644):
    text = json.dumps(data, ensure_ascii=False, indent=2) + '\n'
    atomic_write(Path(path), text, mode=mode, preserve_mode=False)


def _check_bool(value, where):
    if type(value) is not bool:
        raise TuningError(f'{where} 必须为布尔值 (true/false)')


def _check_int(value, where, *, minimum=None, maximum=None):
    if type(value) is not int:
        raise TuningError(f'{where} 必须为整数')
    if minimum is not None and value < minimum:
        raise TuningError(f'{where} 不能小于 {minimum}')
    if maximum is not None and value > maximum:
        raise TuningError(f'{where} 不能大于 {maximum}')


def _check_unknown(mapping, allowed, where):
    extra = set(mapping) - set(allowed)
    if extra:
        raise TuningError(f'{where} 包含未知字段: {", ".join(sorted(map(str, extra)))}')


def validate_optimizations(opts, where='optimizations'):
    if not isinstance(opts, dict):
        raise TuningError(f'{where} 必须为对象')
    _check_unknown(opts, VALID_OPT_KEYS, where)
    for key, cfg in opts.items():
        if not isinstance(cfg, dict):
            raise TuningError(f'{where}.{key} 必须为对象')
        if 'enabled' in cfg:
            _check_bool(cfg['enabled'], f'{where}.{key}.enabled')
        if key == 'link_up':
            _check_unknown(cfg, {'enabled', 'allow_routed'}, f'{where}.{key}')
            if 'allow_routed' in cfg:
                _check_bool(cfg['allow_routed'], f'{where}.{key}.allow_routed')
        elif key == 'governor':
            _check_unknown(cfg, {'enabled', 'value', 'scope', 'cpus'}, f'{where}.{key}')
            if 'value' in cfg and (not isinstance(cfg['value'], str) or not cfg['value']):
                raise TuningError(f'{where}.governor.value 必须为非空字符串')
            if 'scope' in cfg and cfg['scope'] not in {'rt_cpus', 'all', 'custom'}:
                raise TuningError(f'{where}.governor.scope 必须为 rt_cpus、all 或 custom')
            if 'cpus' in cfg:
                try:
                    cpu_set(cfg['cpus'])
                except ValueError as exc:
                    raise TuningError(f'{where}.governor.cpus: {exc}') from exc
        elif key == 'turbo':
            _check_unknown(cfg, {'enabled', 'disabled'}, f'{where}.{key}')
            if 'disabled' in cfg:
                _check_bool(cfg['disabled'], f'{where}.turbo.disabled')
        elif key == 'freq_lock':
            _check_unknown(cfg, {'enabled', 'mode', 'scope', 'cpus', 'min_khz', 'max_khz'}, f'{where}.{key}')
            if 'mode' in cfg and cfg['mode'] not in {'base', 'max'}:
                raise TuningError(f'{where}.freq_lock.mode 必须为 base 或 max')
            if 'scope' in cfg and cfg['scope'] not in {'rt_cpus', 'all', 'custom'}:
                raise TuningError(f'{where}.freq_lock.scope 必须为 rt_cpus、all 或 custom')
            if 'cpus' in cfg:
                try:
                    cpu_set(cfg['cpus'])
                except ValueError as exc:
                    raise TuningError(f'{where}.freq_lock.cpus: {exc}') from exc
            if 'min_khz' in cfg and cfg['min_khz'] is not None:
                _check_int(cfg['min_khz'], f'{where}.freq_lock.min_khz', minimum=100000)
            if 'max_khz' in cfg and cfg['max_khz'] is not None:
                _check_int(cfg['max_khz'], f'{where}.freq_lock.max_khz', minimum=100000)
        elif key == 'cstate':
            _check_unknown(cfg, {'enabled', 'max_cstate', 'scope', 'cpus'}, f'{where}.{key}')
            if 'max_cstate' in cfg:
                _check_int(cfg['max_cstate'], f'{where}.cstate.max_cstate', minimum=0, maximum=16)
            if 'scope' in cfg and cfg['scope'] not in {'rt_cpus', 'all', 'custom'}:
                raise TuningError(f'{where}.cstate.scope 必须为 rt_cpus、all 或 custom')
            if 'cpus' in cfg:
                try:
                    cpu_set(cfg['cpus'])
                except ValueError as exc:
                    raise TuningError(f'{where}.cstate.cpus: {exc}') from exc
        elif key == 'nic_queues':
            _check_unknown(cfg, {'enabled', 'combined'}, f'{where}.{key}')
            if 'combined' in cfg:
                _check_int(cfg['combined'], f'{where}.nic_queues.combined', minimum=1, maximum=128)
        elif key == 'pause':
            _check_unknown(cfg, {'enabled', 'autoneg', 'rx', 'tx'}, f'{where}.{key}')
            for field in ('autoneg', 'rx', 'tx'):
                if field in cfg:
                    _check_bool(cfg[field], f'{where}.pause.{field}')
        elif key == 'coalesce':
            _check_unknown(cfg, {'enabled', 'rx_usecs', 'tx_usecs', 'rx_frames', 'adaptive_rx'}, f'{where}.{key}')
            if 'rx_usecs' in cfg:
                _check_int(cfg['rx_usecs'], f'{where}.coalesce.rx_usecs', minimum=0)
            if 'tx_usecs' in cfg:
                _check_int(cfg['tx_usecs'], f'{where}.coalesce.tx_usecs', minimum=0)
            if 'rx_frames' in cfg:
                _check_int(cfg['rx_frames'], f'{where}.coalesce.rx_frames', minimum=0)
            if 'adaptive_rx' in cfg:
                _check_bool(cfg['adaptive_rx'], f'{where}.coalesce.adaptive_rx')
        elif key == 'irq':
            _check_unknown(cfg, {'enabled', 'cpus'}, f'{where}.{key}')
            if 'cpus' in cfg:
                try:
                    if not cpu_set(cfg['cpus']):
                        raise ValueError('不能为空')
                except ValueError as exc:
                    raise TuningError(f'{where}.irq.cpus: {exc}') from exc
        elif key == 'irq_priority':
            _check_unknown(cfg, {'enabled', 'priority'}, f'{where}.{key}')
            if 'priority' in cfg:
                _check_int(cfg['priority'], f'{where}.irq_priority.priority', minimum=1, maximum=99)
        elif key == 'napi':
            _check_unknown(cfg, {'enabled', 'priority', 'threaded'}, f'{where}.{key}')
            if 'priority' in cfg:
                _check_int(cfg['priority'], f'{where}.napi.priority', minimum=1, maximum=99)
            if 'threaded' in cfg:
                _check_bool(cfg['threaded'], f'{where}.napi.threaded')
        elif key == 'housekeeping':
            _check_unknown(
                cfg,
                {'enabled', 'ktimers_priority', 'vm_stat_interval', 'disable_watchdog', 'isolate_workqueue'},
                f'{where}.{key}',
            )
            if 'ktimers_priority' in cfg and cfg['ktimers_priority'] is not None:
                _check_int(cfg['ktimers_priority'], f'{where}.housekeeping.ktimers_priority', minimum=1, maximum=99)
            if 'vm_stat_interval' in cfg and cfg['vm_stat_interval'] is not None:
                _check_int(cfg['vm_stat_interval'], f'{where}.housekeeping.vm_stat_interval', minimum=1, maximum=3600)
            if 'disable_watchdog' in cfg:
                _check_bool(cfg['disable_watchdog'], f'{where}.housekeeping.disable_watchdog')
            if 'isolate_workqueue' in cfg:
                _check_bool(cfg['isolate_workqueue'], f'{where}.housekeeping.isolate_workqueue')
        elif key == 'auto_updates':
            _check_unknown(cfg, {'enabled', 'disable_apt', 'disable_livepatch'}, f'{where}.{key}')
            if 'disable_apt' in cfg:
                _check_bool(cfg['disable_apt'], f'{where}.auto_updates.disable_apt')
            if 'disable_livepatch' in cfg:
                _check_bool(cfg['disable_livepatch'], f'{where}.auto_updates.disable_livepatch')
        elif key == 'epp':
            _check_unknown(cfg, {'enabled', 'value', 'scope'}, f'{where}.{key}')
            if 'value' in cfg and (not isinstance(cfg['value'], str) or not cfg['value']):
                raise TuningError(f'{where}.epp.value 必须为非空字符串')
            if 'scope' in cfg and cfg['scope'] not in {'rt_cpus', 'all'}:
                raise TuningError(f'{where}.epp.scope 必须为 rt_cpus 或 all')
        elif key == 'smt':
            _check_unknown(cfg, {'enabled', 'enabled_state'}, f'{where}.{key}')
            if 'enabled_state' in cfg:
                _check_bool(cfg['enabled_state'], f'{where}.smt.enabled_state')
        elif key == 'rt_throttling':
            _check_unknown(cfg, {'enabled', 'runtime_us'}, f'{where}.{key}')
            if 'runtime_us' in cfg:
                _check_int(cfg['runtime_us'], f'{where}.rt_throttling.runtime_us', minimum=-1)
        elif key == 'irqbalance':
            _check_unknown(cfg, {'enabled', 'configured_externally'}, f'{where}.{key}')
            if 'configured_externally' in cfg:
                _check_bool(cfg['configured_externally'], f'{where}.irqbalance.configured_externally')
        elif key == 'cpu_isolation':
            _check_unknown(
                cfg,
                {'enabled', 'mode', 'cpus', 'nohz_full', 'rcu_nocbs', 'irqaffinity', 'iommu_pt', 'idle_poll'},
                f'{where}.{key}',
            )
            if 'mode' in cfg and cfg['mode'] not in {'rt_cores', 'custom'}:
                raise TuningError(f'{where}.cpu_isolation.mode 必须为 rt_cores 或 custom')
            if 'cpus' in cfg:
                try:
                    if not cpu_set(cfg['cpus']):
                        raise ValueError('不能为空')
                except ValueError as exc:
                    raise TuningError(f'{where}.cpu_isolation.cpus: {exc}') from exc
            if 'nohz_full' in cfg:
                _check_bool(cfg['nohz_full'], f'{where}.cpu_isolation.nohz_full')
            if 'rcu_nocbs' in cfg:
                _check_bool(cfg['rcu_nocbs'], f'{where}.cpu_isolation.rcu_nocbs')
            if 'irqaffinity' in cfg:
                _check_bool(cfg['irqaffinity'], f'{where}.cpu_isolation.irqaffinity')
            if 'iommu_pt' in cfg:
                _check_bool(cfg['iommu_pt'], f'{where}.cpu_isolation.iommu_pt')
            if 'idle_poll' in cfg:
                _check_bool(cfg['idle_poll'], f'{where}.cpu_isolation.idle_poll')


def validate_profile(data, where='<profile>'):
    if not isinstance(data, dict):
        raise TuningError(f'{where}: 配置必须为对象')
    if data.get('schema_version') != SCHEMA_VERSION or type(data.get('schema_version')) is not int:
        raise TuningError(f'{where}: schema_version 必须为 {SCHEMA_VERSION}')
    kind = data.get('kind')
    if kind not in {'template', 'host'}:
        raise TuningError(f'{where}: kind 必须为 template 或 host')
    validate_name(data.get('name'))
    if 'description' in data and not isinstance(data['description'], str):
        raise TuningError(f'{where}: description 必须为字符串')
    layout = data.get('layout', 'split')
    if layout not in VALID_LAYOUTS:
        raise TuningError(f'{where}: layout 必须为 split 或 shared')
    if 'soem_priority' in data:
        _check_int(data['soem_priority'], f'{where}.soem_priority', minimum=1, maximum=99)
    if 'napi_priority' in data:
        _check_int(data['napi_priority'], f'{where}.napi_priority', minimum=1, maximum=99)

    if kind == 'template':
        _check_unknown(
            data,
            {'schema_version', 'kind', 'name', 'description', 'layout',
             'soem_priority', 'napi_priority', 'optimizations'},
            where,
        )
    else:
        _check_unknown(
            data,
            {'schema_version', 'kind', 'name', 'description', 'template', 'layout',
             'soem_cpu', 'net_cpu', 'soem_priority', 'napi_priority', 'interface', 'optimizations'},
            where,
        )
        if 'template' in data and not isinstance(data['template'], str):
            raise TuningError(f'{where}.template 必须为字符串')
        for field in ('soem_cpu', 'net_cpu'):
            if field in data and data[field] is not None:
                _check_int(data[field], f'{where}.{field}', minimum=0, maximum=65535)
        iface = data.get('interface')
        if iface is not None:
            if not isinstance(iface, dict):
                raise TuningError(f'{where}.interface 必须为对象')
            _check_unknown(iface, {'name', *IDENTITY_FIELDS}, f'{where}.interface')
            if not any(iface.get(k) for k in ('name', 'pci_address', 'permanent_mac', 'device_path')):
                raise TuningError(f'{where}.interface 至少需要提供 name、pci_address、permanent_mac 或 device_path')
            if iface.get('permanent_mac') and not re.fullmatch(r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', iface['permanent_mac']):
                raise TuningError(f'{where}.interface.permanent_mac 格式无效')
            if iface.get('pci_address') and not re.fullmatch(
                r'[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]', iface['pci_address']
            ):
                raise TuningError(f'{where}.interface.pci_address 格式无效')

    if 'optimizations' in data:
        validate_optimizations(data['optimizations'], f'{where}.optimizations')
    return data


def merged_optimizations(profile):
    """Fill defaults for any optimization keys omitted by a template or host profile."""
    result = default_optimizations()
    for key, value in profile.get('optimizations', {}).items():
        if key in result:
            result[key].update(deepcopy(value))
    return result


def match_interface(identity, interfaces):
    """Resolve a host interface binding to a unique live interface.

    Prioritizes stable hardware identity (pci_address, permanent_mac, device_path,
    vendor_id, device_id) over volatile kernel interface names.
    """
    if not identity:
        return None
    hw_fields = [(field, identity[field]) for field in IDENTITY_FIELDS if identity.get(field)]
    if hw_fields:
        matches = []
        for nic in interfaces:
            ok = True
            for field, expected in hw_fields:
                key = 'device' if field == 'device_path' else field
                actual = nic.get(key)
                if actual is None or str(actual).lower() != str(expected).lower():
                    ok = False
                    break
            if ok:
                matches.append(nic)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = ', '.join(nic['name'] for nic in matches)
            raise TuningError(f'硬件身份同时匹配到多张网卡 ({names})，请补充更精确的 PCI/MAC 绑定')
        # If hardware identity didn't match anything, fail closed instead of guessing by name
        desc = ', '.join(f'{k}={v}' for k, v in hw_fields)
        raise TuningError(f'未检测到匹配硬件身份 ({desc}) 的有线网卡，请检查接线或重新绑定')

    name = identity.get('name')
    if name:
        for nic in interfaces:
            if nic['name'] == name:
                return nic
        raise TuningError(f'未检测到名为 {name!r} 的有线网卡')
    return None


def interface_binding_from_net(net_info):
    """Build a stable hardware identity dict from Linux.net() output."""
    binding = {'name': net_info['name']}
    mapping = {
        'pci_address': 'pci_address',
        'permanent_mac': 'permanent_mac',
        'device_path': 'device',
        'vendor_id': 'vendor_id',
        'device_id': 'device_id',
    }
    for target, source in mapping.items():
        if net_info.get(source):
            binding[target] = net_info[source]
    return binding


class ProfileManager:
    """Manage configs/templates/*.json and configs/hosts/*.json inside a workspace."""

    def __init__(self, workspace):
        self.workspace = Path(workspace).resolve()

    @property
    def templates_dir(self):
        return self.workspace / 'templates'

    @property
    def hosts_dir(self):
        return self.workspace / 'hosts'

    def list_profiles(self):
        templates = sorted(self.templates_dir.glob('*.json')) if self.templates_dir.is_dir() else []
        hosts = sorted(self.hosts_dir.glob('*.json')) if self.hosts_dir.is_dir() else []
        return {'templates': templates, 'hosts': hosts}

    def resolve_path(self, ref, kind=None):
        """Resolve a profile reference by path, relative path, or bare name."""
        path = Path(ref)
        if path.is_file():
            return path.resolve()
        candidate = (self.workspace / path).resolve()
        if candidate.is_file():
            return candidate
        name = str(ref)
        if not name.endswith('.json'):
            name = f'{name}.json'
        dirs = (
            [self.templates_dir] if kind == 'template'
            else [self.hosts_dir] if kind == 'host'
            else [self.hosts_dir, self.templates_dir]
        )
        for directory in dirs:
            hit = directory / name
            if hit.is_file():
                return hit.resolve()
        raise TuningError(f'找不到配置文件: {ref}')

    def load(self, ref, kind=None):
        path = self.resolve_path(ref, kind=kind)
        data = validate_profile(load_json(path), str(path))
        if kind and data['kind'] != kind:
            raise TuningError(f'{path}: 期望配置类型 {kind}，实际为 {data["kind"]}')
        return path, data

    def save(self, data, overwrite=True):
        validate_profile(data)
        directory = self.templates_dir if data['kind'] == 'template' else self.hosts_dir
        path = directory / f"{data['name']}.json"
        if path.exists() and not overwrite:
            raise TuningError(f'配置文件已存在: {path}')
        save_json(path, data)
        return path

    def export_profile(self, ref, output_path):
        _, data = self.load(ref)
        out = Path(output_path)
        save_json(out, data)
        return out

    def import_profile(self, source_path, overwrite=False):
        data = validate_profile(load_json(source_path), str(source_path))
        return self.save(data, overwrite=overwrite)
