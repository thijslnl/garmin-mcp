"""The athlete's own settings from ``config.yaml``.

Everything is optional. Without thresholds the zones use
:data:`DEFAULT_RUN_LTHR`, and IF, TSS and power zones stay empty without an FTP.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import yaml

from garmin_mcp import settings

DEFAULT_MAX_HR = 190
DEFAULT_RUN_LTHR = 160
# Cycling threshold heart rate is usually 5-10 bpm below running.
BIKE_LTHR_OFFSET = 8
# Lower bound of Z2..Z5 as a fraction of the threshold heart rate.
DEFAULT_ZONE_PCT = [0.80, 0.89, 0.95, 1.00]


@dataclass
class Config:
    max_hr: int | None = None
    run_lthr: int = DEFAULT_RUN_LTHR
    run_lthr_is_default: bool = True
    bike_lthr: int = DEFAULT_RUN_LTHR - BIKE_LTHR_OFFSET
    bike_lthr_is_estimated: bool = True
    ftp: float | None = None
    zone_pct: list[float] = field(default_factory=lambda: list(DEFAULT_ZONE_PCT))
    notes: dict = field(default_factory=dict)
    races: list[dict] = field(default_factory=list)

    def hr_bounds(self, sport: str) -> list[int] | None:
        """Lower bounds of Z2..Z5, or None for sports without heart rate zones.

        Swimming gets none on purpose: wrist heart rate under water is unreliable.
        """
        lthr = {"running": self.run_lthr, "cycling": self.bike_lthr}.get(sport)
        return [round(lthr * p) for p in self.zone_pct] if lthr else None


def load_config() -> Config:
    raw = {}
    if settings.CONFIG_PATH.exists():
        raw = yaml.safe_load(settings.CONFIG_PATH.read_text(encoding="utf-8")) or {}
    a = raw.get("athlete") or {}
    pct = a.get("hr_zone_pct") or DEFAULT_ZONE_PCT
    if len(pct) != 4 or list(pct) != sorted(pct):
        raise ValueError("athlete.hr_zone_pct needs four ascending fractions (Z2..Z5)")
    run = int(a.get("run_lthr") or DEFAULT_RUN_LTHR)
    return Config(
        max_hr=int(a["max_hr"]) if a.get("max_hr") else None,
        run_lthr=run, run_lthr_is_default=not a.get("run_lthr"),
        bike_lthr=int(a.get("bike_lthr") or run - BIKE_LTHR_OFFSET),
        bike_lthr_is_estimated=not a.get("bike_lthr"),
        ftp=float(a["ftp"]) if a.get("ftp") else None,
        zone_pct=[float(p) for p in pct],
        notes={k: v for k, v in (raw.get("notes") or {}).items() if v},
        races=sorted(raw.get("races") or [],
                     key=lambda r: (r.get("date") is None, str(r.get("date") or ""))))
