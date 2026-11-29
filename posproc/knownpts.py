"""Compare post-processed image stops (marks) with surveyed known points.

Known points file: CSV with a header row and columns name, lat_deg, lon_deg, height_m
(WGS84 / ITRF2020 latitude and longitude in decimal degrees, ellipsoidal height in metres - the
same frame as the processed positions). Other columns are ignored. Points in a projected system
(state plane, feet) must be converted first; that is not done here.

Each mark is compared with the nearest known point within MAX_DISTANCE_M of its mean
post-processed position (the POS reference point). Whether the reference point should sit on
the known point depends on how the truck was parked; the report shows the difference, it does
not judge it.
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from pathlib import Path

MAX_DISTANCE_M = 30.0
EARTH_R_M = 6378137.0
COLUMNS = ("name", "lat_deg", "lon_deg", "height_m")


class KnownPointsError(ValueError):
    pass


@dataclass
class KnownPoint:
    name: str
    lat: float
    lon: float
    h: float


def load(path: Path) -> list[KnownPoint]:
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            cols = {c.strip().lower(): c for c in (reader.fieldnames or [])}
            missing = [c for c in COLUMNS if c not in cols]
            if missing:
                raise KnownPointsError(f"{Path(path).name}: needs columns {', '.join(COLUMNS)} "
                                       f"(missing {', '.join(missing)}).")
            out = []
            for n, row in enumerate(reader, start=2):
                try:
                    out.append(KnownPoint(row[cols["name"]].strip(), float(row[cols["lat_deg"]]),
                                          float(row[cols["lon_deg"]]), float(row[cols["height_m"]])))
                except (TypeError, ValueError) as exc:
                    raise KnownPointsError(f"{Path(path).name} line {n}: {exc}") from exc
    except OSError as exc:
        raise KnownPointsError(f"Cannot read the known points file: {exc}") from exc
    return out


def _neu(lat, lon, h, p: KnownPoint):
    n = math.radians(lat - p.lat) * EARTH_R_M
    e = math.radians(lon - p.lon) * EARTH_R_M * math.cos(math.radians(p.lat))
    return n, e, h - p.h


def compare(marks, points: list[KnownPoint], max_distance_m: float = MAX_DISTANCE_M) -> list[dict]:
    """[{"mark", "point", "north", "east", "up", "horizontal", "quality"}] for marks near a point.
    marks: marklog.MarkUpdate (uses .label, .mean_llh, .quality)."""
    out = []
    for m in marks:
        if not m.mean_llh or not points:
            continue
        lat, lon, h = m.mean_llh
        best = min(points, key=lambda p: math.hypot(*_neu(lat, lon, h, p)[:2]))
        n, e, u = _neu(lat, lon, h, best)
        hz = math.hypot(n, e)
        if hz <= max_distance_m:
            out.append({"mark": m.label, "point": best.name, "north": n, "east": e, "up": u,
                        "horizontal": hz, "quality": m.quality})
    return out
