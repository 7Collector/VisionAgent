from __future__ import annotations

from abc import ABC, abstractmethod
from enum import Enum

from pydantic import BaseModel

# The second platform seam, beside DeviceDriver: everything an audit needs
# from the device that isn't "act on the UI" -- performance counters, crash
# logs, display density, and the closed set of test conditions (dark mode,
# font scale, ...). Same rule as DeviceDriver: a closed set of named
# operations, never a pass-through command. An iOS driver implements this
# too, or raises NotImplementedError for what the platform can't do; audit
# code treats NotImplementedError as "skip this signal", never as a failure.


class DeviceCondition(str, Enum):
    """A device-wide condition an audit can run under. Each value maps to a
    fixed, platform-specific set of settings changes inside the driver --
    callers can only ever pick from this enum, never pass raw settings."""

    DEFAULT = "default"
    DARK_MODE = "dark_mode"
    FONT_LARGE = "font_large"  # font scale 1.3
    FONT_HUGE = "font_huge"  # font scale 2.0
    SMALL_SCREEN = "small_screen"  # e.g. 720x1280 @ 320dpi
    TABLET = "tablet"  # e.g. 1600x2560 @ 320dpi
    RTL = "rtl"  # forced right-to-left layout, no translations needed
    LOCALE_DE = "locale_de"  # long German strings (per-app locale)
    LOCALE_AR = "locale_ar"  # Arabic, RTL script (per-app locale)
    SLOW_NETWORK = "slow_network"  # emulator only
    LOW_MEMORY = "low_memory"  # "don't keep activities" + trim-memory pressure


class ConditionUnsupported(RuntimeError):
    """Raised by apply_condition when this device can't honour a condition
    (e.g. SLOW_NETWORK on a physical device). The audit skips that condition
    and records why, rather than failing the whole run."""


class FrameStats(BaseModel):
    """Rendering stats for a window of time (Android: `dumpsys gfxinfo`)."""

    total_frames: int = 0
    janky_frames: int = 0
    p50_ms: float | None = None
    p90_ms: float | None = None
    p95_ms: float | None = None
    p99_ms: float | None = None

    @property
    def jank_ratio(self) -> float:
        return self.janky_frames / self.total_frames if self.total_frames else 0.0


class MemorySample(BaseModel):
    timestamp: float
    total_pss_kb: int


class CrashKind(str, Enum):
    CRASH = "crash"
    ANR = "anr"
    NATIVE_CRASH = "native_crash"


class CrashEvent(BaseModel):
    kind: CrashKind
    package: str
    timestamp: float
    headline: str  # e.g. "java.lang.NullPointerException: ..." or "ANR in pkg (reason)"
    log_excerpt: str = ""  # bounded, a few dozen lines at most


class DeviceDiagnostics(ABC):
    @abstractmethod
    def density_dpi(self) -> int:
        """Current display density, so pixel bounds convert to dp
        (dp = px * 160 / dpi)."""

    @abstractmethod
    def cold_start_ms(self, package: str) -> int | None:
        """Force-stops then launches the app, returning the platform's
        reported launch time in ms (None if it couldn't be measured). Leaves
        the app running in the foreground."""

    @abstractmethod
    def reset_frame_stats(self, package: str) -> None: ...

    @abstractmethod
    def frame_stats(self, package: str) -> FrameStats:
        """Stats accumulated since the last reset_frame_stats."""

    @abstractmethod
    def memory_sample(self, package: str) -> MemorySample | None: ...

    @abstractmethod
    def drain_crashes(self, package: str) -> list[CrashEvent]:
        """Crashes/ANRs for `package` not returned by a previous call --
        idempotent polling, safe to call after every action. Must not clear
        the device's log buffers."""

    @abstractmethod
    def apply_condition(self, condition: DeviceCondition, package: str) -> None:
        """Puts the device into `condition`, remembering whatever it changes
        so restore_conditions() can put it back. Raises ConditionUnsupported
        if this device can't do it. The caller relaunches the app afterwards."""

    @abstractmethod
    def restore_conditions(self, package: str) -> None:
        """Undoes every apply_condition since the last restore. Must be safe
        to call when nothing was applied, and must never raise -- it runs in
        finally blocks."""

    @abstractmethod
    def memory_pressure(self, package: str) -> None:
        """Signals critical memory pressure to the app once (Android:
        `am send-trim-memory <pkg> RUNNING_CRITICAL`). Used by LOW_MEMORY."""
