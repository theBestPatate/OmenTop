#!/usr/bin/env python3
"""OmenTop - bpytop-style terminal monitor and control for HP OMEN/Victus laptops.

Controls and telemetry come from the same Linux sysfs interfaces OmenCore's
Linux backend talks to:

  /sys/firmware/acpi/platform_profile      HP performance profile (hp-wmi WMI)
  /sys/devices/platform/hp-wmi/hwmon/*     fan tachometers + pwm1_enable (auto/max)
  /sys/devices/system/cpu/cpufreq/policy*  amd-pstate EPP / governor / boost
  /sys/bus/pci/devices/<gpu>/...           amdgpu DPM level + power profile mode
  /sys/class/hwmon/*                       k10temp, amdgpu, nvme, hp, BAT0

Single file, standard library only.
"""

from __future__ import annotations

import argparse
import curses
import locale
import os
import re
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

VERSION = "0.1.0"
SYS = Path("/sys")

DPM_VALUES = ("auto", "high", "low")
FAN_VALUES = {"auto": "2", "max": "0"}
BOOST_VALUES = {"on": "1", "1": "1", "true": "1", "off": "0", "0": "0", "false": "0"}
BOOST_LABELS = {1: "on", 0: "off"}
PWM_LABELS = {0: "max", 2: "auto"}
MAX_FAN_RPM = 5500
HISTORY_KEYS = ("cpu_temp", "cpu_use", "gpu_power", "fan1")
HISTORY_LEN = 240


# --- sysfs helpers ---------------------------------------------------------
def opt(path: Path) -> Path | None:
    return path if path.exists() else None


def read_text(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        return path.read_text().strip()
    except OSError:
        return None


def read_int(path: Path | None) -> int | None:
    text = read_text(path)
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def read_scaled(path: Path | None, divisor: float) -> float | None:
    value = read_int(path)
    return None if value is None else value / divisor


def temp_c(path: Path | None) -> float | None:
    value = read_int(path)
    if value is None or value <= 0:
        return None
    return value / 1000.0


def split_words(text: str | None) -> list[str]:
    return text.split() if text else []


def write_sysfs(path: Path, value: str) -> None:
    """Write one value to a sysfs attribute. Raises PermissionError when not root."""
    with open(path, "w") as fh:
        fh.write(value + "\n")


def pwm_mode(value: int | None) -> str:
    return "?" if value is None else PWM_LABELS.get(value, str(value))


def on_off(flag: bool | None) -> str:
    return "?" if flag is None else ("on" if flag else "off")


def unicode_locale() -> bool:
    return "utf" in locale.getpreferredencoding().lower()


# --- Hardware discovery ----------------------------------------------------

PROFILE_CANDIDATES = (
    "firmware/acpi/platform_profile",
    "devices/platform/hp-wmi/thermal_profile",
    "devices/platform/hp-wmi/thermal-profile",
    "devices/platform/hp-wmi/platform_profile",
    "devices/platform/hp-wmi/performance_profile",
)
PROFILE_CHOICE_CANDIDATES = (
    "firmware/acpi/platform_profile_choices",
    "devices/platform/hp-wmi/thermal_profile_choices",
    "devices/platform/hp-wmi/thermal-profile-choices",
    "devices/platform/hp-wmi/platform_profile_choices",
    "devices/platform/hp-wmi/performance_profile_choices",
)


@dataclass
class Gpu:
    pci: Path
    hwmon: Path
    temp_edge: Path | None
    temp_junction: Path | None
    temp_mem: Path | None
    power: Path | None
    sclk_state: Path | None
    mclk_state: Path | None
    sclk_now: Path | None
    busy: Path | None
    vram_used: Path | None
    vram_total: Path | None
    dpm_level: Path | None
    profile_mode: Path | None


@dataclass
class Hw:
    cpu_temp: Path | None = None
    igpu_temp: Path | None = None
    nvme_temp: Path | None = None
    dgpu: Gpu | None = None
    fan_inputs: list[Path] = field(default_factory=list)
    pwm_enable: Path | None = None
    profile: Path | None = None
    profile_choices: Path | None = None
    policies: list[Path] = field(default_factory=list)
    cpu_boost: Path | None = None
    battery: Path | None = None
    ac: Path | None = None
    model: str = "?"
    board: str = "?"
    cpu_model: str = "?"
    kernel: str = "?"


def _find_first(root: Path, candidates: tuple[str, ...]) -> Path | None:
    return next((p for p in (root / rel for rel in candidates) if p.exists()), None)


def _find_amd_gpus(hwmons: list[Path]) -> list[Gpu]:
    gpus: list[Gpu] = []
    for hwmon in hwmons:
        pci = (hwmon / "device").resolve()
        if not (pci / "vendor").exists():
            continue
        temps: dict[str, Path] = {}
        for inp in sorted(hwmon.glob("temp*_input")):
            label = (
                read_text(inp.with_name(inp.name.replace("_input", "_label"))) or "edge"
            )
            temps.setdefault(label.lower(), inp)
        gpus.append(
            Gpu(
                pci=pci,
                hwmon=hwmon,
                temp_edge=temps.get("edge"),
                temp_junction=temps.get("junction"),
                temp_mem=temps.get("mem"),
                power=opt(hwmon / "power1_average") or opt(hwmon / "power1_input"),
                sclk_state=opt(pci / "pp_dpm_sclk"),
                mclk_state=opt(pci / "pp_dpm_mclk"),
                sclk_now=opt(hwmon / "freq1_input"),
                busy=opt(pci / "gpu_busy_percent"),
                vram_used=opt(pci / "mem_info_vram_used"),
                vram_total=opt(pci / "mem_info_vram_total"),
                dpm_level=opt(pci / "power_dpm_force_performance_level"),
                profile_mode=opt(pci / "pp_power_profile_mode"),
            )
        )
    return gpus


def _read_cpu_model() -> str:
    try:
        text = Path("/proc/cpuinfo").read_text()
    except OSError:
        return "?"
    return next(
        (
            line.split(":", 1)[1].strip()
            for line in text.splitlines()
            if line.startswith("model name")
        ),
        "?",
    )


def discover(root: Path = SYS) -> Hw:
    hw = Hw(
        model=read_text(root / "class/dmi/id/product_name") or "?",
        board=read_text(root / "class/dmi/id/board_name") or "?",
        cpu_model=_read_cpu_model(),
        kernel=os.uname().release,
        profile=_find_first(root, PROFILE_CANDIDATES),
        profile_choices=_find_first(root, PROFILE_CHOICE_CANDIDATES),
    )

    amd_hwmons: list[Path] = []
    for hwmon in sorted((root / "class/hwmon").glob("hwmon*")):
        match read_text(hwmon / "name"):
            case "k10temp" | "zenpower":
                hw.cpu_temp = opt(hwmon / "temp1_input")
            case "nvme":
                hw.nvme_temp = opt(hwmon / "temp1_input")
            case "hp":
                hw.fan_inputs = sorted(hwmon.glob("fan*_input"))
                hw.pwm_enable = opt(hwmon / "pwm1_enable")
            case "amdgpu":
                amd_hwmons.append(hwmon)

    gpus = _find_amd_gpus(amd_hwmons)
    if gpus:
        gpus.sort(key=lambda gpu: read_int(gpu.vram_total) or 0, reverse=True)
        hw.dgpu = gpus[0]
        if len(gpus) > 1:
            hw.igpu_temp = gpus[1].temp_edge

    cfreq = root / "devices/system/cpu/cpufreq"
    hw.policies = [
        p
        for p in sorted(cfreq.glob("policy*"))
        if (p / "energy_performance_preference").exists()
    ]
    hw.cpu_boost = opt(cfreq / "boost") or opt(
        root / "devices/system/cpu/cpu0/cpufreq/boost"
    )

    for ps in sorted((root / "class/power_supply").glob("*")):
        match read_text(ps / "type"):
            case "Battery" if hw.battery is None:
                hw.battery = ps
            case "Mains" if hw.ac is None:
                hw.ac = ps
    return hw


# --- Parsing ---------------------------------------------------------------

DPM_RE = re.compile(r"(\d+)\s*mhz", re.IGNORECASE)
MODE_RE = re.compile(r"^\s*(\d+)\s+([A-Za-z0-9_]+)(\*)?\s*:", re.MULTILINE)


def read_cpu_times() -> tuple[tuple[int, int] | None, list[tuple[int, int]]]:
    try:
        text = Path("/proc/stat").read_text()
    except OSError:
        return None, []
    all_pair: tuple[int, int] | None = None
    cores: list[tuple[int, int]] = []
    for line in text.splitlines():
        if not line.startswith("cpu"):
            continue
        parts = line.split()
        try:
            nums = [int(x) for x in parts[1:]]
        except ValueError:
            continue
        if len(nums) < 4:
            continue
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        pair = (sum(nums), idle)
        if parts[0] == "cpu":
            all_pair = pair
        elif parts[0][3:].isdigit():
            cores.append(pair)
    return all_pair, cores


def pair_pct(pair: tuple[int, int]) -> float:
    total, idle = pair
    if total <= 0:
        return 0.0
    return max(0.0, min(100.0, 100.0 * (1.0 - idle / total)))


def delta_pct(prev: tuple[int, int], cur: tuple[int, int]) -> float:
    dt = cur[0] - prev[0]
    di = cur[1] - prev[1]
    if dt <= 0:
        return 0.0
    return max(0.0, min(100.0, 100.0 * (1.0 - di / dt)))


def read_proc_metrics() -> tuple[tuple[float, float, float], float]:
    try:
        parts = Path("/proc/loadavg").read_text().split()
        load = (float(parts[0]), float(parts[1]), float(parts[2]))
    except (OSError, ValueError, IndexError):
        load = (0.0, 0.0, 0.0)
    try:
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        uptime = 0.0
    return load, uptime


def parse_dpm_state(text: str | None) -> str | None:
    current = next((line for line in (text or "").splitlines() if "*" in line), None)
    if current is None:
        return None
    token = current.split(":", 1)[-1].replace("*", "").strip()
    match = DPM_RE.search(token)
    return f"{match.group(1)} MHz" if match else token or None


def parse_gpu_modes(text: str | None) -> tuple[list[tuple[int, str]], int | None]:
    modes: list[tuple[int, str]] = []
    current: int | None = None
    for match in MODE_RE.finditer(text or ""):
        idx = int(match.group(1))
        modes.append((idx, match.group(2)))
        if match.group(3):
            current = idx
    return modes, current


# --- state sampling --------------------------------------------------------


@dataclass
class State:
    hw: Hw

    cpu_temp: float | None = None
    igpu_temp: float | None = None
    nvme_temp: float | None = None
    cpu_use: float = 0.0
    cpu_cores: list[float] = field(default_factory=list)
    cpu_freq_avg: float | None = None
    cpu_freq_max: float | None = None
    loadavg: tuple[float, float, float] = (0.0, 0.0, 0.0)
    uptime: float = 0.0
    fans: list[int] = field(default_factory=list)
    fan_mode: str = "?"
    profile: str | None = None
    profile_choices: list[str] = field(default_factory=list)
    epp: str | None = None
    epp_choices: list[str] = field(default_factory=list)
    governor: str | None = None
    boost: bool | None = None
    ac_online: bool | None = None
    batt_capacity: int | None = None
    batt_status: str | None = None
    batt_energy_wh: float | None = None
    batt_voltage: float | None = None
    gpu_edge: float | None = None
    gpu_junction: float | None = None
    gpu_mem: float | None = None
    gpu_power: float | None = None
    gpu_busy: int | None = None
    gpu_vram_used: int | None = None
    gpu_vram_total: int | None = None
    gpu_sclk: str | None = None
    gpu_mclk: str | None = None
    gpu_dpm: str | None = None
    gpu_modes: list[tuple[int, str]] = field(default_factory=list)
    gpu_mode: str | None = None
    gpu_mode_idx: int | None = None

    prev_all: tuple[int, int] | None = field(default=None, init=False, repr=False)
    prev_cores: list[tuple[int, int]] = field(
        default_factory=list, init=False, repr=False
    )
    hist: dict[str, deque[float]] = field(init=False, repr=False)
    initial: list[tuple[str, str]] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        self.hist = {key: deque(maxlen=HISTORY_LEN) for key in HISTORY_KEYS}
        self.sample()
        self.initial = self._capture_initial()

    def sample(self) -> None:
        self._sample_cpu()
        self._sample_cpu_policy()
        self._sample_power()
        self._sample_gpu()
        self._record_history()

    def _sample_cpu(self) -> None:
        hw = self.hw
        all_pair, core_pairs = read_cpu_times()
        if all_pair is not None:
            if self.prev_all is None:
                self.cpu_use = pair_pct(all_pair)
                self.cpu_cores = [pair_pct(pair) for pair in core_pairs]
            else:
                self.cpu_use = delta_pct(self.prev_all, all_pair)
                if len(core_pairs) == len(self.prev_cores):
                    self.cpu_cores = [
                        delta_pct(a, b) for a, b in zip(self.prev_cores, core_pairs)
                    ]
                else:
                    self.cpu_cores = [pair_pct(pair) for pair in core_pairs]
            self.prev_all = all_pair
            self.prev_cores = core_pairs

        self.cpu_temp = temp_c(hw.cpu_temp)
        self.igpu_temp = temp_c(hw.igpu_temp)
        self.nvme_temp = temp_c(hw.nvme_temp)
        freqs = [
            khz / 1_000_000.0
            for p in hw.policies
            if (khz := read_int(p / "scaling_cur_freq"))
        ]
        self.cpu_freq_avg = sum(freqs) / len(freqs) if freqs else None
        self.cpu_freq_max = max(freqs) if freqs else None
        self.loadavg, self.uptime = read_proc_metrics()
        self.fans = [read_int(path) or 0 for path in hw.fan_inputs]
        self.fan_mode = pwm_mode(read_int(hw.pwm_enable))

    def _sample_cpu_policy(self) -> None:
        hw = self.hw
        self.profile = read_text(hw.profile)
        self.profile_choices = split_words(read_text(hw.profile_choices))
        if hw.policies:
            first = hw.policies[0]
            self.epp = read_text(first / "energy_performance_preference")
            self.epp_choices = split_words(
                read_text(first / "energy_performance_available_preferences")
            )
            self.governor = read_text(first / "scaling_governor")
        boost = read_int(hw.cpu_boost)
        self.boost = None if boost is None else bool(boost)

    def _sample_power(self) -> None:
        hw = self.hw
        if hw.ac is not None:
            online = read_int(hw.ac / "online")
            self.ac_online = None if online is None else bool(online)
        if hw.battery is not None:
            self.batt_capacity = read_int(hw.battery / "capacity")
            self.batt_status = read_text(hw.battery / "status")
            self.batt_energy_wh = read_scaled(hw.battery / "energy_now", 1_000_000.0)
            self.batt_voltage = read_scaled(hw.battery / "voltage_now", 1_000_000.0)

    def _sample_gpu(self) -> None:
        gpu = self.hw.dgpu
        if gpu is None:
            return
        self.gpu_edge = temp_c(gpu.temp_edge)
        self.gpu_junction = temp_c(gpu.temp_junction)
        self.gpu_mem = temp_c(gpu.temp_mem)
        self.gpu_power = read_scaled(gpu.power, 1_000_000.0)
        self.gpu_busy = read_int(gpu.busy)
        self.gpu_vram_used = read_int(gpu.vram_used)
        self.gpu_vram_total = read_int(gpu.vram_total)
        self.gpu_sclk = parse_dpm_state(read_text(gpu.sclk_state))
        if self.gpu_sclk is None:
            hz = read_int(gpu.sclk_now)
            self.gpu_sclk = f"{hz // 1_000_000} MHz" if hz else None
        self.gpu_mclk = parse_dpm_state(read_text(gpu.mclk_state))
        self.gpu_dpm = read_text(gpu.dpm_level)
        self.gpu_modes, self.gpu_mode_idx = parse_gpu_modes(read_text(gpu.profile_mode))
        self.gpu_mode = next(
            (n for idx, n in self.gpu_modes if idx == self.gpu_mode_idx), None
        )

    def _record_history(self) -> None:
        values = {
            "cpu_temp": self.cpu_temp,
            "cpu_use": self.cpu_use if self.cpu_cores else None,
            "gpu_power": self.gpu_power,
            "fan1": self.fans[0] if self.fans else None,
        }
        for key, value in values.items():
            if value is not None:
                self.hist[key].append(float(value))

    def _capture_initial(self) -> list[tuple[str, str]]:
        candidates = (
            ("profile", self.profile if self.profile in self.profile_choices else None),
            ("fan", self.fan_mode if self.fan_mode in FAN_VALUES else None),
            ("epp", self.epp if self.epp in self.epp_choices else None),
            ("boost", on_off(self.boost) if self.boost is not None else None),
            ("gpu-dpm", self.gpu_dpm if self.gpu_dpm in DPM_VALUES else None),
            (
                "gpu-mode",
                str(self.gpu_mode_idx) if self.gpu_mode_idx is not None else None,
            ),
        )
        return [(key, value) for key, value in candidates if value is not None]


# --- Control writes --------------------------------------------------------


class SettingError(Exception):
    """A setting was rejected before or while writing; the message is user-facing."""


def _readback(label: str, wanted: str, got: str | None) -> str:
    return (
        f"{label}: {wanted}" if got == wanted else f"{label}: {wanted} (readback {got})"
    )


def _write_choice(path: Path, value: str, choices: list[str], label: str) -> str:
    if value not in choices:
        raise SettingError(f"{label}: must be one of " + " ".join(choices))
    write_sysfs(path, value)
    return _readback(label, value, read_text(path))


def _set_profile(hw: Hw, value: str) -> str:
    if hw.profile is None or hw.profile_choices is None:
        raise SettingError("hp profile: no platform_profile interface")
    return _write_choice(
        hw.profile, value, split_words(read_text(hw.profile_choices)), "hp profile"
    )


def _set_fan(hw: Hw, value: str) -> str:
    path, raw = hw.pwm_enable, FAN_VALUES.get(value)
    if path is None:
        raise SettingError("fan mode: no hp-wmi hwmon pwm1_enable")
    if raw is None:
        raise SettingError("fan mode: must be auto or max")
    write_sysfs(path, raw)
    return f"fan mode: {pwm_mode(read_int(path))}"


def _set_epp(hw: Hw, value: str) -> str:
    if not hw.policies:
        raise SettingError("cpu pref: no cpufreq policy directories")
    first = hw.policies[0]
    choices = split_words(read_text(first / "energy_performance_available_preferences"))
    if value not in choices:
        raise SettingError("cpu pref: must be one of " + " ".join(choices))
    for policy in hw.policies:
        path = policy / "energy_performance_preference"
        if path.exists():
            write_sysfs(path, value)
    return _readback(
        "cpu pref", value, read_text(first / "energy_performance_preference")
    )


def _set_boost(hw: Hw, value: str) -> str:
    path, raw = hw.cpu_boost, BOOST_VALUES.get(value)
    if path is None:
        raise SettingError("boost: no cpufreq boost attribute")
    if raw is None:
        raise SettingError("boost: must be on or off")
    write_sysfs(path, raw)
    readback = read_int(path)
    return f"boost: {BOOST_LABELS.get(readback, str(readback))}"


def _set_gpu_dpm(hw: Hw, value: str) -> str:
    path = hw.dgpu.dpm_level if hw.dgpu else None
    if path is None:
        raise SettingError("gpu level: no amdgpu DPM level interface")
    return _write_choice(path, value, list(DPM_VALUES), "gpu level")


def _set_gpu_mode(hw: Hw, value: str) -> str:
    path = hw.dgpu.profile_mode if hw.dgpu else None
    if path is None:
        raise SettingError("gpu mode: no amdgpu power profile interface")
    modes, _ = parse_gpu_modes(read_text(path))
    if not modes:
        raise SettingError("gpu mode: driver does not expose a profile table")
    by_name = {name.lower(): idx for idx, name in modes}
    lowered = value.lower()
    if lowered in by_name:
        target = by_name[lowered]
    elif lowered.isdigit() and int(lowered) in {idx for idx, _ in modes}:
        target = int(lowered)
    else:
        raise SettingError(
            "gpu mode: must be one of " + " ".join(name for _, name in modes)
        )
    write_sysfs(path, str(target))
    current = parse_gpu_modes(read_text(path))[1]
    name = next((n for idx, n in modes if idx == current), str(target))
    return f"gpu mode: {name}"


SETTERS: dict[str, Callable[[Hw, str], str]] = {
    "profile": _set_profile,
    "fan": _set_fan,
    "epp": _set_epp,
    "boost": _set_boost,
    "gpu-dpm": _set_gpu_dpm,
    "gpu-mode": _set_gpu_mode,
}


def _apply(hw: Hw, changes: list[tuple[str, str]]) -> tuple[bool, str]:
    messages: list[str] = []
    for key, value in changes:
        setter = SETTERS.get(key)
        if setter is None:
            return False, f"unknown setting: {key} (valid: {', '.join(SETTERS)})"
        try:
            messages.append(setter(hw, value))
        except SettingError as exc:
            return False, str(exc)
    return True, "; ".join(messages)


def apply_changes(hw: Hw, changes: list[tuple[str, str]]) -> tuple[bool, str]:
    """Apply settings. A PermissionError propagates so callers can escalate."""
    try:
        return _apply(hw, changes)
    except PermissionError:
        raise
    except OSError as exc:
        return False, str(exc)


def self_command(changes: list[tuple[str, str]]) -> list[str]:
    cmd = [sys.executable, os.path.realpath(__file__)]
    for key, value in changes:
        cmd += ["--set", f"{key}={value}"]
    return cmd


def _last_line(text: str | None, fallback: str) -> str:
    lines = (text or "").strip().splitlines()
    return lines[-1] if lines else fallback


def apply_with_privilege(
    hw: Hw, changes: list[tuple[str, str]], stdscr: curses.window | None = None
) -> tuple[bool, str]:
    """Apply changes in-process, escalating through sudo when the sysfs write is denied."""
    try:
        return apply_changes(hw, changes)
    except PermissionError:
        pass
    cmd = self_command(changes)
    try:
        result = subprocess.run(
            ["sudo", "-n", *cmd], capture_output=True, text=True, check=True
        )
    except FileNotFoundError:
        return False, "permission denied (no sudo available)"
    if result.returncode == 0:
        return True, result.stdout.strip() or "ok"
    if result.returncode != 1 or "password is required" not in (result.stderr or ""):
        return False, _last_line(result.stderr, "permission denied")
    if stdscr is None:
        return False, "permission denied (run as root or with sudo)"
    curses.def_prog_mode()
    curses.endwin()
    try:
        result = subprocess.run(
            ["sudo", *cmd], capture_output=True, text=True, check=True
        )
    finally:
        curses.reset_prog_mode()
        stdscr.clearok(True)
        stdscr.refresh()
    if result.returncode == 0:
        return True, result.stdout.strip() or "ok"
    return False, _last_line(result.stderr, "sudo failed")


# --- Terminal rendering ----------------------------------------------------


@dataclass(frozen=True)
class Glyphs:
    unicode: bool
    h: str
    v: str
    tl: str
    tr: str
    bl: str
    br: str
    bar_full: str
    bar_empty: str
    deg: str

    @classmethod
    def make(cls, unicode_ok: bool) -> Glyphs:
        return GLYPHS_UNICODE if unicode_ok else GLYPHS_ASCII


GLYPHS_UNICODE = Glyphs(
    True,
    "\u2500",
    "\u2502",
    "\u256d",
    "\u256e",
    "\u2570",
    "\u256f",
    "\u2588",
    "\u2591",
    "\u00b0C",
)
GLYPHS_ASCII = Glyphs(False, "-", "|", "+", "+", "+", "+", "#", ".", "C")


@dataclass(frozen=True)
class Palette:
    border: int
    title: int
    label: int
    value: int
    good: int
    warn: int
    bad: int
    accent: int
    sel: int
    header: int

    @classmethod
    def mono(cls) -> Palette:
        bold, reverse = curses.A_BOLD, curses.A_REVERSE
        return cls(
            0,
            bold,
            curses.A_DIM,
            0,
            0,
            bold,
            bold,
            bold,
            reverse | bold,
            reverse | bold,
        )


# (pair number, foreground, background) for curses.init_pair
COLOR_PAIRS = (
    (1, curses.COLOR_CYAN, -1),
    (2, curses.COLOR_WHITE, -1),
    (3, curses.COLOR_GREEN, -1),
    (4, curses.COLOR_YELLOW, -1),
    (5, curses.COLOR_RED, -1),
    (6, curses.COLOR_MAGENTA, -1),
    (8, curses.COLOR_BLACK, curses.COLOR_CYAN),
)


def init_palette() -> Palette:
    if not curses.has_colors():
        return Palette.mono()
    try:
        curses.start_color()
        with suppress(curses.error):
            curses.use_default_colors()
        for pair in COLOR_PAIRS:
            curses.init_pair(*pair)
    except curses.error:
        return Palette.mono()
    cp, bold = curses.color_pair, curses.A_BOLD
    return Palette(
        cp(1),
        cp(1) | bold,
        curses.A_DIM,
        cp(2),
        cp(3),
        cp(4) | bold,
        cp(5) | bold,
        cp(6) | bold,
        cp(8) | bold,
        cp(8) | bold,
    )


def level_attr(pal: Palette, value: float | None, warn: float, bad: float) -> int:
    if value is None:
        return pal.value
    return pal.bad if value >= bad else pal.warn if value >= warn else pal.good


def temp_cpu_attr(pal: Palette, temp: float | None) -> int:
    return level_attr(pal, temp, 78.0, 90.0)


def temp_gpu_attr(pal: Palette, temp: float | None) -> int:
    return level_attr(pal, temp, 70.0, 85.0)


def load_attr(pal: Palette, pct: float) -> int:
    return level_attr(pal, pct, 50.0, 85.0)


class Canvas:
    def __init__(self, win: curses.window, glyphs: Glyphs, pal: Palette):
        self.win = win
        self.g = glyphs
        self.pal = pal
        self.h, self.w = win.getmaxyx()

    def put(
        self, y: int, x: int, text: str, attr: int = 0, x_end: int | None = None
    ) -> None:
        if not text or y < 0 or y >= self.h or x < 0 or x >= self.w:
            return
        limit = min(len(text), (self.w if x_end is None else min(self.w, x_end)) - x)
        if limit > 0:
            with suppress(curses.error):
                self.win.addnstr(y, x, text[:limit], limit, attr)


@dataclass
class Rect:
    y: int
    x: int
    h: int
    w: int


def compute_layout(rows: int, cols: int) -> dict[str, Rect] | None:
    if cols < 76 or rows < 22:
        return None
    body = rows - 3
    left = (cols - 1) // 2
    right = cols - 1 - left
    upper = body // 2
    lower = body - upper
    return {
        "header": Rect(0, 0, 1, cols),
        "cpu": Rect(1, 0, upper, left),
        "gpu": Rect(1, left + 1, upper, right),
        "fans": Rect(1 + upper, 0, lower, left),
        "power": Rect(1 + upper, left + 1, lower, right),
        "footer": Rect(rows - 2, 0, 2, cols),
    }


def draw_box(cv: Canvas, r: Rect, title: str) -> None:
    if r.h < 2 or r.w < 4:
        return
    g, pal = cv.g, cv.pal
    cv.put(r.y, r.x, g.tl + g.h * (r.w - 2) + g.tr, pal.border)
    for yy in range(r.y + 1, r.y + r.h - 1):
        cv.put(yy, r.x, g.v, pal.border)
        cv.put(yy, r.x + r.w - 1, g.v, pal.border)
    cv.put(r.y + r.h - 1, r.x, g.bl + g.h * (r.w - 2) + g.br, pal.border)
    if title:
        cv.put(r.y, r.x + 2, f" {title} ", pal.title)


def bar_str(frac: float, width: int, g: Glyphs) -> str:
    if width <= 0:
        return ""
    filled = round(max(0.0, min(1.0, frac)) * width)
    return g.bar_full * filled + g.bar_empty * (width - filled)


# (left dot, right dot) bit masks for each of the 4 braille rows
BRAILLE_BITS = ((0x01, 0x08), (0x02, 0x10), (0x04, 0x20), (0x40, 0x80))


def _normalized(
    values: list[float], cols: int, vmin: float, vmax: float
) -> list[float | None]:
    """Clamped 0..1 sample per column, holding the last value across gaps."""
    vals = values[-cols:]
    pad = cols - len(vals)
    span = (vmax - vmin) or 1.0
    out: list[float | None] = []
    last: float | None = None
    for col in range(cols):
        v = vals[col - pad] if col >= pad else None
        if v is not None:
            last = v
        out.append(None if last is None else (max(vmin, min(vmax, last)) - vmin) / span)
    return out


def _ascii_graph(
    values: list[float], width: int, height: int, vmin: float, vmax: float, g: Glyphs
) -> list[str]:
    grid = [[" "] * width for _ in range(height)]
    for col, frac in enumerate(_normalized(values, width, vmin, vmax)):
        if frac is not None:
            for row in range(height - round(frac * height), height):
                grid[row][col] = g.bar_full
    return ["".join(row) for row in grid]


def graph_lines(
    values: list[float], width: int, height: int, vmin: float, vmax: float, g: Glyphs
) -> list[str]:
    if width <= 0 or height <= 0:
        return []
    if not values:
        return [" " * width for _ in range(height)]
    if not g.unicode:
        return _ascii_graph(values, width, height, vmin, vmax, g)
    cols, rows = width * 2, height * 4
    grid = [[False] * cols for _ in range(rows)]
    for col, frac in enumerate(_normalized(values, cols, vmin, vmax)):
        if frac is not None:
            top = rows - 1 - round(frac * (rows - 1))
            for row in range(top, rows):
                grid[row][col] = True
    lines: list[str] = []
    for cy in range(height):
        chars: list[str] = []
        for cx in range(width):
            bits = 0
            for dr, (left_bit, right_bit) in enumerate(BRAILLE_BITS):
                row = grid[cy * 4 + dr]
                bits |= (left_bit if row[cx * 2] else 0) | (
                    right_bit if row[cx * 2 + 1] else 0
                )
            chars.append(chr(0x2800 + bits) if bits else " ")
        lines.append("".join(chars))
    return lines


def fmt_uptime(seconds: float) -> str:
    secs = int(seconds)
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    return f"{days}d {hours:02d}:{rem // 60:02d}"


@dataclass
class Panel:
    """Interior geometry of one boxed panel, plus clipped drawing helpers."""

    cv: Canvas
    ix: int
    iy: int
    iw: int
    graph_h: int
    text_h: int
    ctl_y: int
    graph_y: int
    valid: bool

    @classmethod
    def open(
        cls, cv: Canvas, r: Rect, title: str, graph2_at: int, graph1_at: int
    ) -> Panel:
        draw_box(cv, r, title)
        ix, iy, iw, ih = r.x + 1, r.y + 1, r.w - 2, r.h - 2
        graph_h = 2 if ih >= graph2_at else 1 if ih >= graph1_at else 0
        text_h = max(0, ih - graph_h - 1)
        return cls(
            cv,
            ix,
            iy,
            iw,
            graph_h,
            text_h,
            iy + text_h,
            iy + ih - graph_h,
            iw >= 8 and ih >= 1,
        )

    @property
    def text_end(self) -> int:
        return self.iy + self.text_h

    def put(self, y: int, x: int, text: str, attr: int = 0) -> None:
        self.cv.put(y, x, text, attr, x_end=self.ix + self.iw)

    def line(self, y: int, text: str, attr: int = 0) -> None:
        self.put(y, self.ix, text, attr)

    def field(self, y: int, label: str, value: str, attr: int) -> None:
        """Dim label followed by a colored value at len(label)."""
        self.line(y, label, self.cv.pal.label)
        self.put(y, self.ix + len(label), value, attr)

    def right(self, y: int, text: str, attr: int, min_width: int = 0) -> None:
        if len(text) + min_width <= self.iw:
            self.put(y, self.ix + self.iw - len(text), text, attr)

    def bar(self, y: int, x: int, frac: float, width: int, attr: int) -> None:
        self.put(y, x, "[" + bar_str(frac, width, self.cv.g) + "]", attr)

    def ctl(self, text: str, attr: int) -> None:
        if self.text_h >= 1 and self.ctl_y < self.graph_y:
            self.put(self.ctl_y, self.ix, text, attr)

    def graph(
        self, values: list[float], vmin: float, vmax: float, attr: int, label: str = ""
    ) -> None:
        x, width = self.ix, self.iw
        if label and self.graph_h > 0 and width > len(label) + 6:
            self.put(self.graph_y, self.ix, label, self.cv.pal.label)
            x, width = self.ix + len(label) + 2, self.iw - len(label) - 2
        lines = graph_lines(values, width, self.graph_h, vmin, vmax, self.cv.g)
        for i, line in enumerate(lines):
            self.put(self.graph_y + i, x, line, attr)


def _vram_text(st: State) -> str:
    used_mib = (st.gpu_vram_used or 0) / 1048576.0
    total_gib = (st.gpu_vram_total or 0) / 1073741824.0
    used = f"{used_mib:.0f} MiB" if used_mib < 1024 else f"{used_mib / 1024:.1f} GiB"
    return f"vram {used} / {total_gib:.1f} GiB"


def _join(*parts: str | None) -> str:
    return "  ".join(part for part in parts if part)


def _join_fit(parts: tuple[str | None, ...], width: int) -> str:
    items = [part for part in parts if part]
    while items and len("  ".join(items)) > width:
        items.pop()
    return "  ".join(items)


def _power_parts(st: State) -> tuple[str | None, str | None, str | None, str | None]:
    ac = (
        None
        if st.ac_online is None
        else ("ac connected" if st.ac_online else "ac disconnected")
    )
    battery = f"battery {st.batt_capacity}%" if st.batt_capacity is not None else None
    if battery and st.batt_status:
        battery += f" {st.batt_status.lower()}"
    energy = f"{st.batt_energy_wh:.1f} Wh" if st.batt_energy_wh is not None else None
    voltage = f"{st.batt_voltage:.1f} V" if st.batt_voltage is not None else None
    return ac, battery, energy, voltage


def _extras(g: Glyphs, *items: tuple[str, float | None]) -> str:
    return _join(
        *(f"{label} {value:.0f}{g.deg}" for label, value in items if value is not None)
    )


def _fit(full: str, short: str, width: int) -> str:
    return full if len(full) <= width else short


def draw_header(cv: Canvas, st: State) -> None:
    power = None
    if st.ac_online is not None:
        power = "AC" if st.ac_online else "BAT"
        power += f" {st.batt_capacity}%" if st.batt_capacity is not None else ""
    hw = st.hw
    parts = [
        p
        for p in (
            f"OMENTOP {VERSION}",
            hw.model,
            f"board {hw.board}",
            f"up {fmt_uptime(st.uptime)}",
            power,
            f"linux {hw.kernel}",
        )
        if p
    ]
    text = " " + " | ".join(parts)
    for count in range(len(parts), 0, -1):
        text = " " + " | ".join(parts[:count])
        if len(text) <= cv.w - 1:
            break
    cv.put(0, 0, text.ljust(cv.w), cv.pal.header)


def draw_cpu(cv: Canvas, r: Rect, st: State) -> None:
    p = Panel.open(cv, r, "cpu", 10, 5)
    if not p.valid:
        return
    pal, g = cv.pal, cv.g
    y = p.iy

    temp = st.cpu_temp
    attr = temp_cpu_attr(pal, temp)
    p.field(
        y, "temp ", f"{temp:5.1f}{g.deg}" if temp is not None else f"  -- {g.deg}", attr
    )
    bar_w = min(18, max(4, p.iw - (34 if p.iw >= 56 else 16)))
    p.bar(
        y, p.ix + 13, ((temp if temp is not None else 30.0) - 30.0) / 70.0, bar_w, attr
    )
    extra = _extras(g, ("igpu", st.igpu_temp))
    if extra and p.iw >= 50:
        p.right(y, extra, pal.label, min_width=2)
    y += 1

    if y < p.text_end:
        avg = f"{st.cpu_freq_avg:.2f} GHz" if st.cpu_freq_avg is not None else ""
        p.field(y, "freq ", avg, pal.value)
        if st.cpu_freq_avg is not None and st.cpu_freq_max is not None:
            p.put(y, p.ix + 15, f"max {st.cpu_freq_max:.2f}", pal.label)
        if p.iw >= 34:
            p.put(y, p.ix + 24, f"usage {st.cpu_use:3.0f}%", load_attr(pal, st.cpu_use))
        if p.iw >= 54:
            load = f"load {st.loadavg[0]:.2f} {st.loadavg[1]:.2f}"
            p.right(y, load, pal.label, min_width=2)
        y += 1

    rows = max(0, p.text_end - y)
    per_row = max(1, p.iw // 12)
    for idx, pct in enumerate(st.cpu_cores[: rows * per_row]):
        row, col = divmod(idx, per_row)
        cx = p.ix + col * 12
        if cx + 12 > p.ix + p.iw:
            continue
        attr = load_attr(pal, pct)
        p.put(y + row, cx, f"c{idx:02d}", pal.label)
        p.put(y + row, cx + 4, f"{pct:3.0f}%" + bar_str(pct / 100.0, 3, g), attr)

    epp, boost = st.epp or "?", on_off(st.boost)
    p.ctl(
        _fit(f"cpu pref {epp}  boost {boost}", f"pref {epp}  boost {boost}", p.iw),
        pal.value,
    )

    vals = list(st.hist["cpu_temp"])
    p.graph(vals, 30.0, 100.0, temp_cpu_attr(pal, vals[-1] if vals else None), "temp")


def draw_gpu(cv: Canvas, r: Rect, st: State) -> None:
    p = Panel.open(cv, r, "gpu", 10, 5)
    if not p.valid:
        return
    pal, g = cv.pal, cv.g
    y = p.iy

    edge = st.gpu_edge
    p.field(
        y,
        "temp ",
        f"{edge:5.1f}{g.deg}" if edge is not None else f"  -- {g.deg}",
        temp_gpu_attr(pal, edge),
    )
    extra = _extras(g, ("hotspot", st.gpu_junction), ("mem", st.gpu_mem))
    if extra and len(extra) + 14 <= p.iw:
        p.put(y, p.ix + 14, extra, pal.label)
    y += 1

    if y < p.text_end:
        busy = st.gpu_busy
        p.field(y, "usage ", f"{busy:3d}%" if busy is not None else " --%", pal.value)
        bw = min(16, max(4, p.iw - 24))
        if busy is not None and bw >= 4:
            p.bar(y, p.ix + 13, busy / 100.0, bw, pal.good)
        y += 1

    if y < p.text_end:
        power = st.gpu_power
        p.field(
            y,
            "power ",
            f"{power:5.1f} W" if power is not None else "  --  W",
            pal.accent,
        )
        if st.gpu_vram_total and st.gpu_vram_used is not None and p.iw >= 48:
            p.right(y, _vram_text(st), pal.value)
        y += 1

    if y < p.text_end:
        clk = _join(
            f"core {st.gpu_sclk}" if st.gpu_sclk else None,
            f"mem {st.gpu_mclk}" if st.gpu_mclk else None,
        )
        p.field(y, "clock ", clk or "-", pal.value)
        y += 1

    if (
        y < p.text_end
        and st.gpu_vram_total
        and st.gpu_vram_used is not None
        and p.iw < 48
    ):
        p.line(y, _vram_text(st), pal.value)

    dpm, mode = st.gpu_dpm or "?", st.gpu_mode or "?"
    p.ctl(f"level {dpm}  mode {mode}", pal.value)
    p.graph(list(st.hist["gpu_power"]), 0.0, 65.0, pal.accent, "power")


def draw_fans(cv: Canvas, r: Rect, st: State) -> None:
    p = Panel.open(cv, r, "fans", 6, 4)
    if not p.valid:
        return
    pal = cv.pal
    bar_attr = pal.accent if st.fan_mode == "max" else pal.value
    for i in range(2):
        y = p.iy + i
        if y >= p.text_end:
            break
        rpm = st.fans[i] if i < len(st.fans) else None
        p.field(
            y,
            f"fan{i + 1} ",
            f"{rpm:5d} RPM" if rpm is not None else "   -- RPM",
            pal.value,
        )
        if rpm is not None:
            bw = min(22, max(4, p.iw - 20))
            if bw >= 4:
                p.bar(y, p.ix + 15, rpm / MAX_FAN_RPM, bw, bar_attr)
    target = "auto" if st.fan_mode == "max" else "max"
    p.ctl(f"mode  {st.fan_mode}  (f: set {target})", bar_attr)
    attr = pal.accent if st.fan_mode == "max" else pal.good
    p.graph(list(st.hist["fan1"]), 0.0, MAX_FAN_RPM, attr, "fan1")


def draw_power(cv: Canvas, r: Rect, st: State) -> None:
    p = Panel.open(cv, r, "power", 8, 5)
    if not p.valid:
        return
    pal, g = cv.pal, cv.g
    y = p.iy
    p.field(y, "hp profile ", st.profile or "?", pal.accent)
    y += 1

    x, wrapped = p.ix, 0
    for i, choice in enumerate(st.profile_choices):
        token = f" {i + 1} {choice} "
        if x + len(token) > p.ix + p.iw:
            if wrapped:
                break
            y, x, wrapped = y + 1, p.ix, 1
        p.put(y, x, token, pal.sel if choice == st.profile else pal.value)
        x += len(token)
    if st.profile_choices:
        y += 1

    power_txt = _join_fit(_power_parts(st), p.iw)
    if power_txt and y < p.graph_y:
        p.line(y, power_txt, pal.label)
        y += 1
    if y < p.graph_y and st.nvme_temp is not None:
        p.line(y, f"nvme {st.nvme_temp:.0f}{g.deg}", pal.value)

    vals = list(st.hist["cpu_use"])
    p.graph(vals, 0.0, 100.0, load_attr(pal, vals[-1] if vals else 0.0), "usage")


PANEL_DRAWERS: tuple[tuple[str, Callable[[Canvas, Rect, State], None]], ...] = (
    ("cpu", draw_cpu),
    ("gpu", draw_gpu),
    ("fans", draw_fans),
    ("power", draw_power),
)


def draw_screen(
    win: curses.window,
    st: State,
    pal: Palette,
    g: Glyphs,
    message: str,
    message_attr: int,
) -> None:
    win.erase()
    cv = Canvas(win, g, pal)
    layout = compute_layout(cv.h, cv.w)
    if layout is None:
        cv.put(
            0,
            0,
            f"OmenTop: terminal too small ({cv.w}x{cv.h}); need at least 76x22",
            pal.warn,
        )
        win.refresh()
        return
    draw_header(cv, st)
    for name, draw in PANEL_DRAWERS:
        draw(cv, layout[name], st)
    keys = "1-4 hp profile  f fan mode  e cpu pref  b cpu boost  g gpu level  m gpu mode  r restore  q quit"
    if len(keys) > cv.w - 1:
        keys = "1-4 profile  f fan  e cpu pref  b boost  g level  m mode  r restore  q quit"
    footer = layout["footer"]
    cv.put(footer.y, 0, keys, pal.label)
    cv.put(footer.y + 1, 0, message, message_attr)
    win.refresh()


# --- key handling ----------------------------------------------------------


def cycle(options: list[str], current: str | None) -> str:
    if not options:
        return current or ""
    if current not in options:
        return options[0]
    return options[(options.index(current) + 1) % len(options)]


Change = list[tuple[str, str]] | None


def _cycle_dpm(st: State) -> Change:
    if st.gpu_dpm is None and st.hw.dgpu is None:
        return None
    return [("gpu-dpm", cycle(list(DPM_VALUES), st.gpu_dpm))]


def _cycle_gpu_mode(st: State) -> Change:
    modes = [(idx, name) for idx, name in st.gpu_modes if name != "CUSTOM"]
    if not modes:
        return None
    ids = [idx for idx, _ in modes]
    pos = ids.index(st.gpu_mode_idx) if st.gpu_mode_idx in ids else -1
    return [("gpu-mode", str(modes[(pos + 1) % len(modes)][0]))]


KEY_ACTIONS: dict[str, Callable[[State], Change]] = {
    "f": lambda st: [("fan", "auto" if st.fan_mode == "max" else "max")],
    "e": lambda st: (
        [("epp", cycle(st.epp_choices, st.epp))] if st.epp_choices else None
    ),
    "b": lambda st: (
        None if st.boost is None else [("boost", "off" if st.boost else "on")]
    ),
    "g": _cycle_dpm,
    "m": _cycle_gpu_mode,
    "r": lambda st: list(st.initial) or None,
}


def handle_key(ch: int, st: State) -> Change:
    if ord("1") <= ch <= ord("9"):
        idx = ch - ord("1")
        return (
            [("profile", st.profile_choices[idx])]
            if idx < len(st.profile_choices)
            else None
        )
    action = KEY_ACTIONS.get(chr(ch).lower()) if 0 <= ch < 128 else None
    return action(st) if action else None


# --- CLI -------------------------------------------------------------------


def parse_sets(items: list[str]) -> list[tuple[str, str]]:
    changes: list[tuple[str, str]] = []
    for item in items:
        if "=" not in item:
            raise SystemExit(f"omentop: --set expects KEY=VALUE, got {item!r}")
        key, value = item.split("=", 1)
        changes.append((key.strip(), value.strip()))
    return changes


def print_status(st: State) -> None:
    hw = st.hw
    deg = "\u00b0C" if unicode_locale() else "C"
    print(f"OmenTop {VERSION}  {hw.model} (board {hw.board})  kernel {hw.kernel}")
    print(f"cpu      {hw.cpu_model}")
    choices = "  [" + " ".join(st.profile_choices) + "]" if st.profile_choices else ""
    print(f"hp profile  {st.profile or '?'}{choices}")
    print(
        "cpu     "
        + _join(
            f"temp {st.cpu_temp:.1f}{deg}" if st.cpu_temp is not None else None,
            f"avg {st.cpu_freq_avg:.2f} GHz" if st.cpu_freq_avg is not None else None,
            f"usage {st.cpu_use:.1f}%",
            f"cpu pref {st.epp}" if st.epp else None,
            f"boost {on_off(st.boost)}" if st.boost is not None else None,
            f"governor {st.governor}" if st.governor else None,
        )
    )
    if hw.dgpu is not None:
        clocks = (
            f"core {st.gpu_sclk or '?'} / mem {st.gpu_mclk or '?'}"
            if st.gpu_sclk or st.gpu_mclk
            else None
        )
        print(
            "gpu     "
            + _join(
                f"temp {st.gpu_edge:.1f}{deg}" if st.gpu_edge is not None else None,
                f"hotspot {st.gpu_junction:.1f}{deg}"
                if st.gpu_junction is not None
                else None,
                f"vram {st.gpu_mem:.1f}{deg}" if st.gpu_mem is not None else None,
                f"usage {st.gpu_busy}%" if st.gpu_busy is not None else None,
                f"power {st.gpu_power:.1f} W" if st.gpu_power is not None else None,
                _vram_text(st) if st.gpu_vram_total else None,
                f"clock {clocks}" if clocks else None,
                f"level {st.gpu_dpm}" if st.gpu_dpm else None,
                f"mode {st.gpu_mode}" if st.gpu_mode else None,
            )
        )
    print(
        "fans    "
        + _join(
            *(f"fan{i + 1} {rpm} RPM" for i, rpm in enumerate(st.fans)),
            f"mode {st.fan_mode}",
        )
    )
    power_txt = _join(*_power_parts(st))
    if power_txt:
        print("power   " + power_txt)


def run_tui(hw: Hw, args: argparse.Namespace) -> int:
    st = State(hw)
    glyphs = Glyphs.make(not args.ascii and unicode_locale())
    stdscr = None
    try:
        stdscr = curses.initscr()
        curses.noecho()
        curses.cbreak()
        stdscr.keypad(True)
        with suppress(curses.error):
            curses.curs_set(0)
        stdscr.timeout(200)
        pal = init_palette()
        message = (
            "root: changes apply immediately"
            if os.geteuid() == 0
            else "read-only: a change asks for sudo"
        )
        message_attr = pal.label
        next_sample = time.monotonic() + args.interval
        while True:
            now = time.monotonic()
            if now >= next_sample:
                st.sample()
                next_sample = now + args.interval
            draw_screen(stdscr, st, pal, glyphs, message, message_attr)
            ch = stdscr.getch()
            if ch in (-1, curses.KEY_RESIZE):
                continue
            if ch in (ord("q"), ord("Q")):
                break
            changes = handle_key(ch, st)
            if not changes:
                continue
            ok, detail = apply_with_privilege(hw, changes, stdscr)
            st.sample()
            if ok and changes == st.initial:
                detail = "restored startup settings"
            message, message_attr = detail, pal.good if ok else pal.bad
        return 0
    finally:
        if stdscr is not None:
            with suppress(curses.error):
                curses.curs_set(1)
            curses.endwin()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="omentop",
        description="bpytop-style TUI for HP OMEN/Victus fan, CPU and GPU control on Linux.",
    )
    parser.add_argument("--version", action="version", version=f"omentop {VERSION}")
    parser.add_argument(
        "--ascii",
        action="store_true",
        help="ASCII glyphs only (no box drawing/braille)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=0.5,
        help="refresh interval in seconds (default 0.5)",
    )
    parser.add_argument(
        "--status", action="store_true", help="print one-shot status and exit"
    )
    parser.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="apply a setting and exit: profile, fan, epp, boost, gpu-dpm, gpu-mode",
    )
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval must be positive")

    hw = discover()
    changes = parse_sets(args.set)
    if changes:
        try:
            ok, message = apply_changes(hw, changes)
        except PermissionError:
            print(
                "omentop: permission denied: run as root (e.g. sudo omentop --set ...)",
                file=sys.stderr,
            )
            return 1
        print(message)
        return 0 if ok else 1
    if args.status:
        print_status(State(hw))
        return 0
    try:
        return run_tui(hw, args)
    except KeyboardInterrupt:
        return 130
    except curses.error as exc:
        print(f"omentop: curses error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
