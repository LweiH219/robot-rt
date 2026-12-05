# Robot-RT 2.0

Robot-RT detects Linux robot-host capabilities, manages reusable YAML tuning profiles, applies explicitly selected host settings, and persists a validated snapshot for boot. It is Python 3.10+ with a keyboard-first `curses` TUI. Runtime dependency is `ruamel.yaml`, used for safe YAML parsing and comment-preserving profile edits.

## Architecture

```text
                    ┌────────────────────────────┐
                    │       robotrt              │
                    │    curses TUI / CLI        │
                    └─────────────┬──────────────┘
                                  │
                 ┌────────────────▼─────────────────┐
                 │ Configuration Manager            │
                 │ safe YAML · schema · merge       │
                 │ source tracking · live validation│
                 └────────────────┬─────────────────┘
                                  │
              ┌───────────────────┼──────────────────┐
              │                   │                  │
       CPU / power detect     PCI NIC / IRQ      Apply / verify
       sysfs and procfs       sysfs identity     sysfs / procfs
              │                   │                  │
              └───────────────────┼──────────────────┘
                                  │
                 ┌────────────────▼─────────────────┐
                 │ Generic + Host YAML profiles     │
                 │ Inventory / Resolved snapshots   │
                 │ /etc/robotrt/active.yaml         │
                 └──────────────────────────────────┘
```

The application does not inspect or manage SOEM. It does not include a latency test, benchmark, score, or monitoring feature.

## Install and start

```bash
python3 -m pip install -r requirements.txt
python3 robot_rt.py
```

From a source checkout, the default workspace is the repository's `configs/` directory. After installation, the default is `~/.config/robot-rt/configs/`, seeded with the installed generic templates on first use. Select another team workspace with `--workspace /path/to/configs`. Use `←`/`→` to switch Overview, CPU, Power, and Profiles. The TUI detects CPU/NUMA/SMT and wired NIC/IRQ details without writing system state.

The Profiles page lists generic and host profiles. `c` creates a profile, `g` edits Governor, `t` edits the Turbo preference, `u` sets host-specific Governor CPUs, `n` binds a detected NIC to a host role, and `i` sets that role's IRQ CPU list. `m` imports a profile, `e` exports one, `Enter` shows its YAML or merged result, and `p` previews, `a` applies, and `s` persists the selected host profile. Editing changes YAML only. Generic edits affect profiles that reference it after those hosts explicitly validate and apply the change.

The TUI is not intended to be run as root for browsing or editing. Apply, persistence, and install require administrator privileges. When the program is installed, start it with `robotrt`.

## Configure multiple NUCs

The `configs/` workspace contains `generic/`, `hosts/`, `inventory/`, and `resolved/`. `configs/hosts/example.yaml` has placeholder PCI and MAC identifiers and is not a real NUC profile. Copy it or create a new host profile, then bind the actual wired interface before previewing or applying.

```bash
python3 robot_rt.py --workspace configs config list
python3 robot_rt.py --workspace configs config new generic team-baseline
python3 robot_rt.py --workspace configs config set generic/team-baseline.yaml tuning.power.governor performance
python3 robot_rt.py --workspace configs config new host nuc-01 --extends generic/team-baseline.yaml
python3 robot_rt.py --workspace configs config bind hosts/nuc-01.yaml ethercat enp2s0
python3 robot_rt.py --workspace configs config set hosts/nuc-01.yaml tuning.irq.interfaces.ethercat.affinity.cpus 6
python3 robot_rt.py --workspace configs detect --inventory configs/inventory/nuc-01.yaml
python3 robot_rt.py --workspace configs config validate
python3 robot_rt.py --workspace configs config resolve hosts/nuc-01.yaml
python3 robot_rt.py --workspace configs config diff hosts/nuc-01.yaml
python3 robot_rt.py --workspace configs preview --profile hosts/nuc-01.yaml
sudo python3 robot_rt.py --workspace configs apply --profile hosts/nuc-01.yaml
```

`config resolve` writes a live-validated merged snapshot under `configs/resolved/` by default. Inventory is descriptive and is never used as the source of current capability checks. The resolved snapshot includes the hardware inventory and dynamically discovered IRQ numbers for review. Active persistence stores only the resolved policy and stable hardware binding, then discovers IRQs again at boot.

A host profile extends one generic profile. Host mappings recursively override generic mappings, while sequences replace as a whole. Omitted fields and `preserve` remain unmanaged. `false`, `0`, and empty sequences retain their meaning. `null`, duplicate YAML keys, unknown schema fields, unsupported schema versions, and invalid CPU lists are rejected. YAML profile edits preserve comments and quoting.

## Apply, persist, restore

Software installation and configuration persistence are separate operations.

```bash
sudo python3 robot_rt.py install
sudo robotrt --workspace /path/to/configs persist --profile /path/to/configs/hosts/nuc-01.yaml
robotrt --workspace /path/to/configs status --profile /path/to/configs/hosts/nuc-01.yaml
sudo robotrt restore
sudo robotrt uninstall
```

`install` places the launcher and runtime modules under `/usr/local` and seeds installed profile templates without overwriting existing files. The installed TUI uses a per-user workspace by default, so normal users can edit profiles without root access. `persist` validates the selected host profile against live detection and writes a root-owned snapshot at `/etc/robotrt/active.yaml`, retaining the previous snapshot as `active.yaml.bak`. It enables a systemd oneshot that re-detects the selected NIC and IRQ at boot, with a bounded retry while the device registers its interrupts. It does not change GRUB or reboot the host.

`apply` changes the current system and reads values back. IRQ application verifies both requested and effective affinity and reports if the effective mask is constrained. If a later write fails, earlier changes in that apply operation are restored. Original values are kept in a root-only `/run/robotrt/runtime.yaml` journal for this boot. `robotrt rollback` restores only values that still match Robot-RT’s last requested value and reports drift conflicts without overwriting external changes. `restore` performs that rollback before removing persistence. The runtime journal naturally expires at reboot. `persist` does not immediately apply runtime changes. If another profile is already persisted, `preview` and `apply` report that it will still be restored on the next boot until explicitly replaced or restored.

`restore` first rolls back this boot’s Robot-RT runtime changes, then disables the boot unit and removes the active snapshot. It retains the program installation and prior snapshot backup. `uninstall` removes the program and requires persistence to be restored first.

## CLI reference

```text
robotrt detect [--inventory FILE]
robotrt status [--profile HOST.yaml]
robotrt config list
robotrt config new generic|host NAME [--extends GENERIC.yaml]
robotrt config show PROFILE.yaml
robotrt config validate [PROFILE.yaml]
robotrt config resolve HOST.yaml [--output FILE]
robotrt config diff HOST.yaml
robotrt config set PROFILE.yaml tuning.path value
robotrt config bind HOST.yaml ROLE INTERFACE
robotrt config import FILE.yaml configs/hosts/NAME.yaml
robotrt config export PROFILE.yaml FILE.yaml
robotrt config migrate-json OLD.json NAME
robotrt preview --profile HOST.yaml
robotrt apply --profile HOST.yaml [--dry-run]
robotrt persist --profile HOST.yaml
robotrt rollback
robotrt restore
```

Global `--workspace` selects a configuration workspace. Apply requires an explicit host profile. Configuration import validates YAML and profile inheritance. `config migrate-json` converts the previous Robot-RT v1 desired-state JSON fields to a host profile. Old JSON did not contain stable NIC identity, so network bindings must be set separately.

## Implemented scope and limitations

- Host detection reads OS/kernel details, PREEMPT_RT indicator, CPU model/vendor, online and allowed logical CPUs, SMT siblings, package/core IDs, NUMA node links, Intel hybrid core type when exported by sysfs, kernel CPU isolation, CPUFreq drivers/policies/governors, Turbo controls, wired NIC identity, driver/firmware, link state, queues, default-route status, device-associated MSI/MSI-X IRQs, requested/effective masks, and irqbalance process status.
- Governor applies to the host-selected online CPUs only and only where CPUFreq policies expose the requested value. Host profiles may choose a CPU list. Intel Turbo is controlled through `intel_pstate/no_turbo` when present. AMD capability is detected but AMD Turbo writes are not implemented.
- IRQ affinity supports all manageable MSI/MSI-X IRQs owned by a uniquely matched host-bound NIC. IRQ IDs are discovered from the device's sysfs `msi_irqs` directory at apply time and again after boot. Managed or shared IRQs are rejected when positively identified. Where kernel debugfs cannot verify shared ownership, preview reports that uncertainty. RX/TX queue-to-IRQ mapping is not inferred from interrupt label strings.
- Default-route NIC bindings produce a management-traffic warning. Robot-RT does not disable irqbalance and reports when it is running because it may override affinity later.
- CPU isolation, bootloader parameters, EPP, SMT writes, network coalescing, threaded NAPI, scheduler, memory, service, and firmware changes are not applied in this release. Profiles requesting these settings fail validation at preview/apply instead of silently skipping them. PREEMPT_RT is informational and does not block unrelated tuning.
- No real four-NUC inventory is included. `configs/hosts/example.yaml` is an explicitly marked template.

## Development checks

```bash
python3 -m pip install -r requirements.txt
python3 -m unittest discover -v
```

The suite uses temporary directories and simulated hardware. The current host is WSL2, so physical Intel NUC IRQ and boot persistence behavior has not been verified on target hardware.
