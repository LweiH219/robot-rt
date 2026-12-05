"""Safe, comment-preserving YAML profile management."""

from copy import deepcopy
from io import StringIO
from pathlib import Path
import re

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from .app import TuningError, cpu_set

SCHEMA_VERSION = 1
TOP_LEVEL = {'schema_version', 'kind', 'metadata', 'extends', 'bindings', 'tuning'}
GENERIC = {'power': {'governor', 'turbo', 'epp', 'cpus'}, 'cpu': {'smt'}, 'kernel': {'preempt_rt'},
           'scheduler': {'rt_throttling'}, 'irq': {'irqbalance', 'interfaces'}, 'network': {'interfaces'}}


def yaml_codec():
    codec = YAML()
    codec.preserve_quotes = True
    codec.allow_duplicate_keys = False
    codec.default_flow_style = False
    return codec


def read_yaml(path):
    path = Path(path)
    try:
        with path.open() as stream:
            data = yaml_codec().load(stream)
    except (OSError, UnicodeError, YAMLError) as exc:
        raise TuningError(f'Cannot read YAML {path}: {exc}') from exc
    if not isinstance(data, dict):
        raise TuningError(f'{path}: document must be a YAML mapping')
    return data


def write_yaml(path, data):
    path = Path(path)
    stream = StringIO()
    yaml_codec().dump(data, stream)
    from .app import atomic_write
    atomic_write(path, stream.getvalue())


def write_yaml_private(path, data):
    stream = StringIO()
    yaml_codec().dump(data, stream)
    from .app import atomic_write
    atomic_write(path, stream.getvalue(), 0o600, preserve_mode=False)


def merge(base, overlay):
    result = deepcopy(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def _unknown_keys(data, allowed, where):
    unknown = set(data) - set(allowed)
    if unknown:
        raise TuningError(f'{where}: unknown field(s): {", ".join(sorted(map(str, unknown)))}')


def _reject_null(value, where):
    if value is None:
        raise TuningError(f'{where}: null has no defined configuration meaning, use preserve or omit the field')
    if isinstance(value, dict):
        for key, item in value.items():
            _reject_null(item, f'{where}.{key}')
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_null(item, f'{where}[{index}]')


def validate_profile(profile, path='<profile>'):
    _reject_null(profile, str(path))
    if not isinstance(profile, dict):
        raise TuningError(f'{path}: document must be a YAML mapping')
    _unknown_keys(profile, TOP_LEVEL, path)
    if type(profile.get('schema_version')) is not int or profile.get('schema_version') != SCHEMA_VERSION:
        raise TuningError(f'{path}: schema_version must be {SCHEMA_VERSION}')
    kind = profile.get('kind')
    if not isinstance(kind, str) or kind not in {'generic', 'host'}:
        raise TuningError(f'{path}: kind must be generic or host')
    metadata = profile.get('metadata', {})
    if not isinstance(metadata, dict) or not isinstance(metadata.get('name'), str) or not metadata['name']:
        raise TuningError(f'{path}: metadata.name is required')
    _unknown_keys(metadata, {'name', 'description'}, f'{path}: metadata')
    if 'description' in metadata and not isinstance(metadata['description'], str):
        raise TuningError(f'{path}: metadata.description must be a string')
    tuning = profile.get('tuning', {})
    if not isinstance(tuning, dict):
        raise TuningError(f'{path}: tuning must be a mapping')
    if kind == 'generic' and any(key in profile for key in ('extends', 'bindings')):
        raise TuningError(f'{path}: generic profiles cannot extend or bind host hardware')
    if kind == 'generic' and isinstance(tuning.get('power', {}), dict) and 'cpus' in tuning.get('power', {}):
        raise TuningError(f'{path}: logical CPU IDs belong in host-specific configuration')
    if kind == 'host':
        if not isinstance(profile.get('extends'), str) or not profile['extends']:
            raise TuningError(f'{path}: host profile requires extends pointing to a generic profile')
        bindings = profile.get('bindings', {})
        if not isinstance(bindings, dict):
            raise TuningError(f'{path}: bindings must be a mapping')
        _unknown_keys(bindings, {'interfaces'}, f'{path}: bindings')
        interfaces = bindings.get('interfaces', {})
        if not isinstance(interfaces, dict):
            raise TuningError(f'{path}: bindings.interfaces must be a mapping')
        for role, identity in interfaces.items():
            if not isinstance(role, str) or not role:
                raise TuningError(f'{path}: interface role names must be non-empty strings')
            if not isinstance(identity, dict):
                raise TuningError(f'{path}: interface binding {role} must be a mapping')
            _unknown_keys(identity, {'permanent_mac', 'pci_address', 'device_path', 'vendor_id', 'device_id'},
                          f'{path}: bindings.interfaces.{role}')
            if not any(identity.get(field) for field in ('permanent_mac', 'pci_address', 'device_path')):
                raise TuningError(f'{path}: interface {role} needs permanent_mac, pci_address or device_path')
            if any(field in identity and not isinstance(identity[field], str) for field in
                   ('permanent_mac', 'pci_address', 'device_path', 'vendor_id', 'device_id')):
                raise TuningError(f'{path}: interface {role} identity values must be strings')
            if identity.get('permanent_mac') and not re.fullmatch(
                    r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', identity['permanent_mac']):
                raise TuningError(f'{path}: interface {role} has an invalid permanent_mac')
            if identity.get('pci_address') and not re.fullmatch(
                    r'[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]', identity['pci_address']):
                raise TuningError(f'{path}: interface {role} has an invalid pci_address')
    _reject_null(tuning, f'{path}: tuning')
    for section, values in tuning.items():
        if section not in GENERIC or not isinstance(values, dict):
            raise TuningError(f'{path}: unsupported tuning section {section!r}')
        _unknown_keys(values, GENERIC[section], f'{path}: tuning.{section}')
        if any(value is None for value in values.values()):
            raise TuningError(f'{path}: null is not a valid tuning value in {section}')
        if section == 'power':
            if 'governor' in values and (not isinstance(values['governor'], str) or not values['governor']):
                raise TuningError(f'{path}: power.governor must be a non-empty string')
            if 'turbo' in values and (not isinstance(values['turbo'], str) or
                                      values['turbo'] not in {'preserve', 'enabled', 'disabled'}):
                raise TuningError(f'{path}: power.turbo must be preserve, enabled or disabled')
            if 'epp' in values and not (values['epp'] == 'preserve' or
                                        isinstance(values['epp'], str) and values['epp']):
                raise TuningError(f'{path}: power.epp must be preserve or a non-empty string')
            if 'cpus' in values:
                _validate_cpu_value(values['cpus'], f'{path}: power.cpus')
        if section == 'cpu' and 'smt' in values and not (values['smt'] == 'preserve' or type(values['smt']) is bool):
            raise TuningError(f'{path}: cpu.smt must be preserve or a boolean')
        if section == 'cpu' and 'isolation' in values:
            _unknown_keys(values['isolation'], {'cpus'}, f'{path}: tuning.cpu.isolation')
            if values['isolation'].get('cpus', 'preserve') != 'preserve':
                _validate_cpu_value(values['isolation']['cpus'], f'{path}: cpu.isolation.cpus')
        if section == 'kernel' and 'preempt_rt' in values and not (
                values['preempt_rt'] == 'preserve' or type(values['preempt_rt']) is bool):
            raise TuningError(f'{path}: kernel.preempt_rt must be preserve or a boolean')
        if section == 'scheduler' and 'rt_throttling' in values and not (
                values['rt_throttling'] == 'preserve' or type(values['rt_throttling']) is bool):
            raise TuningError(f'{path}: scheduler.rt_throttling must be preserve or a boolean')
        if section == 'irq' and 'irqbalance' in values and not (
                values['irqbalance'] == 'preserve' or type(values['irqbalance']) is bool):
            raise TuningError(f'{path}: irq.irqbalance must be preserve or a boolean')
        if section in {'irq', 'network'} and 'interfaces' in values:
            if not isinstance(values['interfaces'], dict):
                raise TuningError(f'{path}: tuning.{section}.interfaces must be a mapping')
            for role, options in values['interfaces'].items():
                if not isinstance(role, str) or not role:
                    raise TuningError(f'{path}: interface role names must be non-empty strings')
                if not isinstance(options, dict):
                    raise TuningError(f'{path}: {section} interface {role} must be a mapping')
                allowed = {'affinity'} if section == 'irq' else {'coalesce', 'threaded_napi'}
                _unknown_keys(options, allowed, f'{path}: tuning.{section}.interfaces.{role}')
                if 'affinity' in options:
                    affinity = options['affinity']
                    if not isinstance(affinity, dict):
                        raise TuningError(f'{path}: affinity {role} must be a mapping')
                    _unknown_keys(affinity, {'mode', 'cpus'}, f'{path}: affinity {role}')
                    if affinity.get('mode') != 'all':
                        raise TuningError(f'{path}: only device-level IRQ affinity mode all is supported')
                    if affinity.get('cpus', 'preserve') != 'preserve':
                        _validate_cpu_value(affinity['cpus'], f'{path}: irq affinity {role}.cpus')
                if section == 'network' and 'coalesce' in options:
                    coalesce = options['coalesce']
                    if not isinstance(coalesce, dict):
                        raise TuningError(f'{path}: network coalesce {role} must be a mapping')
                    _unknown_keys(coalesce, {'adaptive_rx', 'rx_usecs', 'rx_frames'},
                                  f'{path}: network coalesce {role}')
                    for key in ('adaptive_rx',):
                        if key in coalesce and type(coalesce[key]) is not bool:
                            raise TuningError(f'{path}: {key} must be a boolean')
                    for key in ('rx_usecs', 'rx_frames'):
                        if key in coalesce and (type(coalesce[key]) is not int or coalesce[key] < 0):
                            raise TuningError(f'{path}: {key} must be a non-negative integer')
                if section == 'network' and 'threaded_napi' in options and not (
                        options['threaded_napi'] == 'preserve' or type(options['threaded_napi']) is bool):
                    raise TuningError(f'{path}: threaded_napi must be preserve or a boolean')
    return profile


def _validate_cpu_value(value, where):
    if isinstance(value, list) and any(type(cpu) is not int or cpu < 0 for cpu in value):
        raise TuningError(f'{where}: CPU IDs must be non-negative integers')
    if not isinstance(value, (str, list)):
        raise TuningError(f'{where}: expected a CPU list string or integer sequence')
    try:
        cpus = cpu_set(value)
    except (ValueError, OverflowError) as exc:
        raise TuningError(f'{where}: {exc}') from exc
    if any(cpu < 0 or cpu > 65535 for cpu in cpus):
        raise TuningError(f'{where}: CPU IDs must be between 0 and 65535')


class ConfigurationManager:
    def __init__(self, workspace):
        self.workspace = Path(workspace).resolve()

    def profiles(self):
        return {'generic': sorted(path for suffix in ('yaml', 'yml')
                                  for path in (self.workspace / 'generic').glob(f'*.{suffix}')),
                'hosts': sorted(path for suffix in ('yaml', 'yml')
                                for path in (self.workspace / 'hosts').glob(f'*.{suffix}'))}

    def ensure_workspace_path(self, path):
        path = Path(path)
        if not path.is_absolute():
            path = self.workspace / path
        path = path.resolve()
        if self.workspace not in path.parents:
            raise TuningError(f'Profile files must be inside workspace {self.workspace}')
        return path

    def resolve(self, host_path):
        host_path = self.ensure_workspace_path(host_path)
        host = validate_profile(read_yaml(host_path), host_path)
        if host['kind'] != 'host':
            raise TuningError(f'{host_path}: expected kind: host')
        generic_path = (self.workspace / host['extends']).resolve()
        if self.workspace not in generic_path.parents:
            raise TuningError('Generic profile reference escapes the selected workspace')
        generic = validate_profile(read_yaml(generic_path), generic_path)
        if generic['kind'] != 'generic':
            raise TuningError(f'{generic_path}: expected kind: generic')
        merged = merge(generic.get('tuning', {}), host.get('tuning', {}))
        sources = {}

        def record_sources(value, base, override, prefix):
            for key, item in value.items():
                path = f'{prefix}.{key}'
                base_item = base.get(key) if isinstance(base, dict) else None
                override_item = override.get(key) if isinstance(override, dict) else None
                if isinstance(item, dict):
                    record_sources(item, base_item or {}, override_item or {}, path)
                else:
                    sources[path] = 'Host' if key in (override or {}) else 'Generic'

        record_sources(merged, generic.get('tuning', {}), host.get('tuning', {}), 'tuning')
        return {'schema_version': SCHEMA_VERSION, 'kind': 'resolved',
                'metadata': {'name': host['metadata']['name'], 'generic': generic['metadata']['name']},
                'bindings': deepcopy(host.get('bindings', {})), 'tuning': merged,
                'sources': sources, 'source_files': {'generic': str(generic_path), 'host': str(host_path)}}

    def validate_workspace(self):
        profiles = self.profiles()
        errors = []
        for paths in profiles.values():
            for path in paths:
                try:
                    profile = validate_profile(read_yaml(path), path)
                    if profile['kind'] == 'host':
                        self.resolve(path)
                except (TuningError, ValueError, TypeError) as exc:
                    errors.append(str(exc))
        return {'generic': len(profiles['generic']), 'hosts': len(profiles['hosts']), 'errors': errors}
