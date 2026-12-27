# OmenTop

bpytop-style terminal dashboard and control for HP OMEN/Victus fan, CPU and GPU
performance on Linux. One Python file, standard library only (curses).

![OmenTop preview](omentop_preview.png)

It drives the same Linux sysfs interfaces OmenCore's Linux backend uses, on
this board exposed by the in-kernel `hp-wmi`, `amdgpu` and `amd-pstate` drivers.

Built and tested on a Victus by HP 16-e0xxx (board 8934, Ryzen 5 5600H with
Radeon Graphics, Radeon RX 5500M) on kernel 6.12.34. Paths are discovered at
runtime, so other hp-wmi laptops exposing the same files work too.

## Controls

| Key   | Setting               | sysfs attribute                                   | Firmware / driver              |
|-------|-----------------------|---------------------------------------------------|--------------------------------|
| `1-4` | HP profile (`cool quiet balanced performance`) | `/sys/firmware/acpi/platform_profile` | `hp-wmi` WMI thermal profile (0x4c) |
| `f`   | Fan mode toggle (`auto`/`max`) | `hp-wmi/hwmon/hwmon*/pwm1_enable` (0=max, 2=auto) | `hp-wmi` WMI fan speed max     |
| `e`   | CPU preference (EPP) cycle | `cpufreq/policy*/energy_performance_preference` | `amd-pstate-epp`             |
| `b`   | CPU boost toggle      | `cpufreq/boost`                                   | `amd-pstate`                   |
| `g`   | GPU level cycle (`auto high low`) | `<dgpu>/power_dpm_force_performance_level` | `amdgpu`                |
| `m`   | GPU mode cycle        | `<dgpu>/pp_power_profile_mode`                    | `amdgpu`                       |
| `r`   | Restore settings captured at startup | all of the above                     | explicit, never automatic      |
| `q`   | Quit                  |                                                   |                                |

Telemetry read each refresh: `k10temp` CPU temp, `amdgpu` edge/junction/mem
temps and power, `hp` hwmon fan1/fan2 RPM, `nvme` temp, battery/AC state, and
per-core CPU usage/frequency from `/proc/stat` and `cpufreq`.

```mermaid
flowchart LR
    TUI[omentop] --> PP[/firmware/acpi/platform_profile/] --> HPW[hp-wmi] --> FW[HP firmware WMI]
    TUI --> PWM[hp hwmon pwm1_enable] --> HPW
    TUI --> CPU[cpufreq EPP / boost] --> AP[amd-pstate]
    TUI --> GPU[power_dpm_force_performance_level / pp_power_profile_mode] --> AMD[amdgpu]
```

## What this board exposes (and what it does not)

- Profile control is the real HP performance mode (the same WMI thermal profile
  Omen Gaming Hub switches): `performance`, `balanced`, `quiet`, `cool`.
- Fan control is firmware-level: `pwm1_enable=0` is fan max, `pwm1_enable=2` is
  the BIOS automatic curve. `hp-wmi` does not expose a PWM duty file or a
  per-fan target, and `ec_sys` is not built into this distribution kernel
  (`CONFIG_ACPI_EC_DEBUGFS=n`), so there is no manual fan curve on this setup.
- Fan RPM (`fan1_input`, `fan2_input`) is read-only telemetry.
- GPU: DPM level and power profile mode are writable. Overdrive/undervolt
  (`pp_od_clk_voltage`) is not exposed by the stock `ppfeaturemask`.

## Requirements

- Linux with `hp-wmi` loaded and `amd-pstate` / `amdgpu` as present.
- Python 3.10+ with `curses` from the standard library. No third-party packages.

## Install

```sh
make install          # installs /usr/local/bin/omentop (PREFIX ?= /usr/local)
make check            # py_compile + ruff + ty
```

Or run `./omentop.py` directly.

## Nix

`package.nix` is the derivation, `flake.nix` exposes `packages.default`,
`overlays.default` and a smoke check. With flakes, in a NixOS configuration:

```nix
{
  inputs.omentop.url = "github:theBestPatate/OmenTop";

  # in the module:
  nixpkgs.overlays = [ inputs.omentop.overlays.default ];
  environment.systemPackages = [ pkgs.omentop ];
}
```

Without the overlay:

```nix
environment.systemPackages = [
  inputs.omentop.packages.${pkgs.stdenv.hostPlatform.system}.default
];
```

Ad hoc: `nix profile install github:theBestPatate/OmenTop`. Without flakes:
`nix-build -E 'with import <nixpkgs> {}; callPackage ./package.nix {}'`.

## Usage

```sh
omentop                       # interactive TUI (monitor as user, sudo prompt on first change)
omentop --ascii               # ASCII glyphs only
omentop --status              # one-shot text summary
omentop --set profile=performance
omentop --set fan=max --set boost=off
omentop --set epp=power --set gpu-dpm=high --set gpu-mode=3D_FULL_SCREEN
```

`--set` accepts: `profile`, `fan` (`auto|max`), `epp`, `boost` (`on|off`),
`gpu-dpm` (`auto|high|low`), `gpu-mode` (profile name or index).

Writes touch root-owned sysfs attributes. The TUI stays read-only when started
as a normal user and escalates through `sudo` on the first change (it suspends
curses for the password prompt). `--set` needs root or sudo.

## Behaviour

- Every write is validated against the choice lists read from sysfs first, then
  read back; mismatches are reported in the message line.
- Fan off (`pwm1_enable=3`) is never written; only `0` (max) and `2` (auto).
- `r` restores the state captured when the TUI started; exiting does not change
  hardware back automatically.
- Nothing is persisted and no daemon runs; settings last until reboot or the
  next firmware/user change.

## Interface references

Interface paths and semantics were taken from:

- OmenCore Linux backend: `src/OmenCore.Linux/Hardware/LinuxSysfsPathMap.cs`,
  `LinuxEcController.cs`, `LinuxCapabilityClassifier.cs`, and
  `docs/3.6.2-LINUX-CAPABILITY-MATRIX.md` in
  <https://github.com/theantipopau/omencore> (interface knowledge only, no code).
- Linux 6.12 `drivers/platform/x86/hp/hp-wmi.c` (platform_profile choices,
  `pwm1_enable` mapping 0=max / 2=auto, fan tachometers) and the amdgpu sysfs
  documentation for `power_dpm_force_performance_level` and
  `pp_power_profile_mode`.

## Thanks

Thanks to the OmenCore project (<https://github.com/theantipopau/omencore>)
for documenting the HP OMEN/Victus Linux interfaces and sharing the path map
this tool follows.
