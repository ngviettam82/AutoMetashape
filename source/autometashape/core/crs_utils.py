# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Universal CRS classification, linear unit parsing, and coordinate transform helpers."""

from __future__ import annotations

import functools
import math
import re
from typing import Any

_ANGULAR_UNIT_NAMES = frozenset(
    {
        "degree",
        "degrees",
        "deg",
        "radian",
        "radians",
        "rad",
        "grad",
        "grads",
        "gon",
        "arc-second",
        "arc-minute",
        "arcsecond",
        "arcminute",
    }
)

_KNOWN_LINEAR_UNIT_FACTORS: dict[str, float] = {
    "m": 1.0,
    "meter": 1.0,
    "meters": 1.0,
    "metre": 1.0,
    "metres": 1.0,
    "us survey foot": 1200.0 / 3937.0,
    "us_survey_foot": 1200.0 / 3937.0,
    "foot_us": 1200.0 / 3937.0,
    "survey foot": 1200.0 / 3937.0,
    "ftus": 1200.0 / 3937.0,
    "u.s. survey foot": 1200.0 / 3937.0,
    "foot (us survey)": 1200.0 / 3937.0,
    "foot": 0.3048,
    "feet": 0.3048,
    "international foot": 0.3048,
    "international_foot": 0.3048,
    "ft": 0.3048,
    "km": 1000.0,
    "kilometre": 1000.0,
    "kilometer": 1000.0,
    "kilometres": 1000.0,
    "kilometers": 1000.0,
    "cm": 0.01,
    "centimetre": 0.01,
    "centimeter": 0.01,
    "centimetres": 0.01,
    "centimeters": 0.01,
    "mm": 0.001,
    "millimetre": 0.001,
    "millimeter": 0.001,
    "millimetres": 0.001,
    "millimeters": 0.001,
}

_STRIP_NESTED_CRS_KEYWORDS = (
    "BASEGEOGCRS",
    "BASEGEODCRS",
    "GEOGRAPHICCRS",
    "GEODETICCRS",
    "GEOGCRS",
    "GEODCRS",
    "GEOGCS",
    "GEOCCS",
    "VERT_CS",
    "VERTCRS",
    "VERTICALCRS",
    "TARGETCRS",
    "ABRIDGEDTRANSFORMATION",
    "DERIVINGCONVERSION",
    "CONVERSION",
    "METHOD",
    "USAGE",
    "EXTENT",
    "VERTICALEXTENT",
    "BBOX",
)

_CLASSIFY_STRIP_KEYWORDS = (
    "TARGETCRS",
    "ABRIDGEDTRANSFORMATION",
    "DERIVINGCONVERSION",
    "CONVERSION",
    "METHOD",
    "COORDINATEOPERATION",
    "USAGE",
    "EXTENT",
    "VERTICALEXTENT",
    "BBOX",
)

_VERT_AXIS_RE = re.compile(
    r'\bAXIS\s*\[\s*"[^"]*(?:height|elevation|up)[^"]*"|\bAXIS\s*\[\s*"[^"]*"\s*,\s*(?:up|down)\b',
    re.IGNORECASE,
)

_VERT_CRS_KEYWORDS = ("VERT_CS", "VERTCRS", "VERTICALCRS")

_GEOID_CRS_MARKERS = (
    "COMPD_CS",
    "COMPOUNDCRS",
    "VERT_CS",
    "VERTCRS",
    "VERTICALCRS",
    "GEOID",
    "EGM",
    "NAVD",
    "GEOGTRAN",
)

_UNIT_BLOCK_RE = re.compile(
    r'\b(?:LENGTHUNIT|UNIT)\s*\[\s*"([^"]+)"\s*(?:,\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?))?',
    re.IGNORECASE,
)


def _crs_wkt_upper(crs: Any) -> str:
    wkt = getattr(crs, "wkt", None)
    return wkt.strip().upper() if isinstance(wkt, str) else ""


def _crs_name_upper(crs: Any) -> str:
    name = getattr(crs, "name", None)
    return name.strip().upper() if isinstance(name, str) else ""


def _scan_wkt_blocks(wkt: str, keywords: tuple[str, ...]) -> list[tuple[int, int]]:
    """Return sorted ``(start, end)`` spans of top-level WKT blocks matching ``keywords``."""
    spans: list[tuple[int, int]] = []
    idx = 0
    n_len = len(wkt)
    upper = wkt.upper()
    sorted_kw = sorted(keywords, key=len, reverse=True)
    while idx < n_len:
        matched_pos = None
        for kw in sorted_kw:
            if upper.startswith(kw, idx):
                prev_ok = idx == 0 or not (upper[idx - 1].isalnum() or upper[idx - 1] == "_")
                pos = idx + len(kw)
                while pos < n_len and wkt[pos].isspace():
                    pos += 1
                if prev_ok and pos < n_len and wkt[pos] == "[":
                    matched_pos = pos
                    break
        if matched_pos is None:
            idx += 1
            continue
        depth = 0
        pos = matched_pos
        in_quotes = False
        while pos < n_len:
            ch = wkt[pos]
            if ch == '"':
                in_quotes = not in_quotes
            elif not in_quotes:
                if ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                    if depth == 0:
                        pos += 1
                        break
            pos += 1
        spans.append((idx, pos))
        idx = pos
    return spans


def _strip_wkt_blocks(wkt: str, keywords: tuple[str, ...]) -> str:
    """Remove bracket-balanced nested WKT blocks whose header keyword matches ``keywords``."""
    spans = _scan_wkt_blocks(wkt, keywords)
    if not spans:
        return wkt
    out: list[str] = []
    last = 0
    for start, end in spans:
        out.append(wkt[last:start])
        last = end
    out.append(wkt[last:])
    return "".join(out)


def _extract_wkt_blocks(wkt: str, keywords: tuple[str, ...]) -> str:
    """Extract concatenated bracket-balanced WKT blocks matching ``keywords``."""
    spans = _scan_wkt_blocks(wkt, keywords)
    return "\n".join(wkt[start:end] for start, end in spans)


@functools.lru_cache(maxsize=256)
def _is_compound_or_geoid_strings(wkt: str, name: str) -> bool:
    if any(tok in wkt for tok in _GEOID_CRS_MARKERS):
        return True
    return any(tok in name for tok in ("GEOID", "EGM", "NAVD"))


def is_compound_or_geoid_crs(crs: Any) -> bool:
    """Return True when ``crs`` specifies a compound vertical/geoid/transformation CRS."""
    if crs is None:
        return False
    return _is_compound_or_geoid_strings(_crs_wkt_upper(crs), _crs_name_upper(crs))


@functools.lru_cache(maxsize=256)
def _classify_crs_strings(wkt: str, name: str, has_projcs: bool) -> str:
    stripped_upper = _strip_wkt_blocks(wkt, _CLASSIFY_STRIP_KEYWORDS) if wkt else ""
    if (
        "LOCAL_CS" in stripped_upper
        or "ENGCRS" in stripped_upper
        or "ENGINEERINGCRS" in stripped_upper
        or "LOCAL COORDINATES" in name
    ):
        return "local"
    if has_projcs or "PROJCS" in stripped_upper or "PROJCRS" in stripped_upper or "PROJECTEDCRS" in stripped_upper:
        return "projected"
    is_wkt_geocentric = bool(re.search(r"\bGEOCCS\s*\[", stripped_upper)) or (
        (
            "GEODCRS" in stripped_upper
            or "GEODETICCRS" in stripped_upper
            or "GEOGCRS" in stripped_upper
            or "GEOGRAPHICCRS" in stripped_upper
        )
        and bool(re.search(r'\bCS\s*\[\s*"?CARTESIAN"?\s*,\s*3\b', stripped_upper))
    )
    has_non_geocentric_wkt = (
        "GEOGCS" in stripped_upper
        or "GEOGCRS" in stripped_upper
        or "GEOGRAPHICCRS" in stripped_upper
        or "PROJCS" in stripped_upper
        or "PROJCRS" in stripped_upper
        or "PROJECTEDCRS" in stripped_upper
    )
    if is_wkt_geocentric or ("GEOCENTRIC" in name and not has_non_geocentric_wkt):
        return "geocentric"
    if (
        "GEOGCS" in stripped_upper
        or "GEOGCRS" in stripped_upper
        or "GEOGRAPHICCRS" in stripped_upper
        or "GEODCRS" in stripped_upper
        or "GEODETICCRS" in stripped_upper
    ):
        return "geographic"
    if "LOCAL" in name or "ENGINEERING" in name:
        return "local"
    return "geographic"


def classify_crs(crs: Any) -> str:
    """Classify a CRS as ``'local'``, ``'projected'``, ``'geocentric'``, or ``'geographic'``."""
    if crs is None:
        return "local"
    wkt = _crs_wkt_upper(crs)
    name = _crs_name_upper(crs)
    raw_projcs = getattr(crs, "projcs", None)
    has_projcs = bool(raw_projcs) and not hasattr(raw_projcs, "assert_called")
    return _classify_crs_strings(wkt, name, has_projcs)


def _parse_unit_matches(candidates: list[re.Match[str]]) -> float | None:
    """Extract last valid linear unit factor (in meters) from matched WKT unit blocks."""
    for match in reversed(candidates):
        raw_name = match.group(1).strip().lower()
        norm_name = re.sub(r"\s+", " ", raw_name)
        if norm_name in _ANGULAR_UNIT_NAMES:
            continue
        raw_factor = match.group(2)
        if raw_factor is not None:
            try:
                factor = float(raw_factor)
                if math.isfinite(factor) and factor > 0.0:
                    return factor
            except ValueError:
                pass
        if norm_name in _KNOWN_LINEAR_UNIT_FACTORS:
            return _KNOWN_LINEAR_UNIT_FACTORS[norm_name]
        if raw_name in _KNOWN_LINEAR_UNIT_FACTORS:
            return _KNOWN_LINEAR_UNIT_FACTORS[raw_name]
    return None


@functools.lru_cache(maxsize=256)
def _linear_unit_from_wkt(wkt_raw: str) -> float:
    stripped = _strip_wkt_blocks(wkt_raw, _STRIP_NESTED_CRS_KEYWORDS)
    candidates = list(_UNIT_BLOCK_RE.finditer(stripped))
    if not candidates:
        candidates = list(_UNIT_BLOCK_RE.finditer(wkt_raw))
    parsed = _parse_unit_matches(candidates)
    return parsed if parsed is not None else 1.0


def crs_linear_unit_to_meters(crs: Any) -> float:
    """Return horizontal linear unit scale factor to meters for ``crs`` (default ``1.0``)."""
    if crs is None:
        return 1.0
    wkt_raw = getattr(crs, "wkt", None)
    if not isinstance(wkt_raw, str) or not wkt_raw.strip():
        return 1.0
    return _linear_unit_from_wkt(wkt_raw)


@functools.lru_cache(maxsize=256)
def _vertical_unit_from_wkt(wkt_raw: str, kind: str, horiz_unit: float) -> float:
    if isinstance(wkt_raw, str) and wkt_raw.strip():
        crs_src = (
            _extract_wkt_blocks(wkt_raw, ("SOURCECRS",))
            if re.match(r"^\s*BOUNDCRS\s*\[", wkt_raw, re.IGNORECASE)
            else wkt_raw
        )
        vert_wkt = _extract_wkt_blocks(crs_src, _VERT_CRS_KEYWORDS)
        if vert_wkt:
            vert_clean = _strip_wkt_blocks(
                vert_wkt,
                ("USAGE", "EXTENT", "VERTICALEXTENT", "BBOX", "CONVERSION", "METHOD"),
            )
            matches = list(_UNIT_BLOCK_RE.finditer(vert_clean))
            if not matches:
                matches = list(_UNIT_BLOCK_RE.finditer(vert_wkt))
            parsed = _parse_unit_matches(matches)
            if parsed is not None:
                return parsed
        stripped_axis = _strip_wkt_blocks(crs_src, _STRIP_NESTED_CRS_KEYWORDS)
        if not re.sub(r"\bSOURCECRS\s*\[\s*\]", "", stripped_axis, flags=re.IGNORECASE).strip():
            stripped_axis = _strip_wkt_blocks(
                crs_src,
                ("USAGE", "EXTENT", "VERTICALEXTENT", "BBOX", "CONVERSION", "METHOD"),
            )
        if stripped_axis:
            for s_idx, e_idx in _scan_wkt_blocks(stripped_axis, ("AXIS",)):
                block = stripped_axis[s_idx:e_idx]
                if _VERT_AXIS_RE.search(block):
                    parsed_ax = _parse_unit_matches(list(_UNIT_BLOCK_RE.finditer(block)))
                    if parsed_ax is not None:
                        return parsed_ax
    if kind in ("projected", "local"):
        return horiz_unit
    return 1.0


def crs_vertical_unit_to_meters(crs: Any) -> float:
    """Return vertical linear unit scale factor to meters for ``crs`` (default ``1.0``)."""
    if crs is None:
        return 1.0
    wkt_raw = getattr(crs, "wkt", None)
    kind = classify_crs(crs)
    horiz_unit = crs_linear_unit_to_meters(crs) if kind in ("projected", "local") else 1.0
    return _vertical_unit_from_wkt(wkt_raw if isinstance(wkt_raw, str) else "", kind, horiz_unit)


def is_linear_crs(crs: Any) -> bool:
    """Return True if ``crs`` is a projected or local linear Cartesian coordinate system."""
    if crs is None:
        return False
    return classify_crs(crs) in ("projected", "local")


def is_local_or_engineering_crs(crs: Any) -> bool:
    """Return True if ``crs`` is None or a local/engineering coordinate system."""
    return crs is None or classify_crs(crs) == "local"


def is_georeferenced_crs(crs: Any) -> bool:
    """Return True if ``crs`` is geographic, projected, or geocentric."""
    return crs is not None and classify_crs(crs) in ("projected", "geographic", "geocentric")


def _is_valid_override_crs(crs_obj: Any) -> bool:
    """Return True when a chunk CRS override is genuinely populated (ignoring bare MagicMock attributes)."""
    if crs_obj is None:
        return False
    if hasattr(crs_obj, "assert_called"):
        return isinstance(getattr(crs_obj, "wkt", None), str)
    return True


def get_camera_crs(chunk: Any) -> Any:
    """Return CRS governing ``camera.reference.location`` (``chunk.camera_crs`` or ``chunk.crs``)."""
    if chunk is None:
        return None
    cam_crs = getattr(chunk, "camera_crs", None)
    if _is_valid_override_crs(cam_crs):
        return cam_crs
    return getattr(chunk, "crs", None)


def get_marker_crs(chunk: Any) -> Any:
    """Return CRS governing ``marker.reference.location`` (``chunk.marker_crs`` or ``chunk.crs``)."""
    if chunk is None:
        return None
    marker_crs = getattr(chunk, "marker_crs", None)
    if _is_valid_override_crs(marker_crs):
        return marker_crs
    return getattr(chunk, "crs", None)


def compute_metric_epsg(lon: float, lat: float) -> int:
    """Return WGS 84 UTM or Polar Stereographic (UPS) metric EPSG code for ``(lon, lat)``."""
    if not (math.isfinite(lon) and math.isfinite(lat)):
        raise ValueError(f"Non-finite coordinates for metric EPSG calculation: lon={lon!r}, lat={lat!r}")
    if lat > 84.0:
        return 32661
    if lat < -80.0:
        return 32761
    lon_f = float(lon)
    if lon_f > 180.0 or lon_f < -180.0:
        lon_f = ((lon_f + 180.0) % 360.0) - 180.0
    zone = 60 if lon_f >= 180.0 else int(math.floor((lon_f + 180.0) / 6.0)) + 1
    zone = max(1, min(zone, 60))
    return 32600 + zone if lat >= 0.0 else 32700 + zone


def _median_scalar(vals: list[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    m = len(s) // 2
    return s[m] if (len(s) % 2 == 1) else 0.5 * (s[m - 1] + s[m])


def _ecef_enu_basis(
    ref_xyz: tuple[float, float, float],
) -> tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]] | None:
    rx, ry, rz = ref_xyz
    r = math.sqrt(rx * rx + ry * ry + rz * rz)
    if r <= 1000.0:
        return None
    ux, uy, uz = rx / r, ry / r, rz / r
    h = math.hypot(rx, ry)
    if h > 1e-6:
        ex, ey, ez = -ry / h, rx / h, 0.0
    else:
        ex, ey, ez = 0.0, 1.0, 0.0
    # North = Up x East
    nx = uy * ez - uz * ey
    ny = uz * ex - ux * ez
    nz = ux * ey - uy * ex
    return (ex, ey, ez), (nx, ny, nz), (ux, uy, uz)


def circular_median_lon(lons: list[float]) -> float:
    """Compute antimeridian-safe circular median longitude in degrees."""
    if not lons:
        return 0.0
    sin_sum = sum(math.sin(math.radians(v)) for v in lons)
    cos_sum = sum(math.cos(math.radians(v)) for v in lons)
    if abs(sin_sum) > 1e-12 or abs(cos_sum) > 1e-12:
        mean_lon = math.degrees(math.atan2(sin_sum, cos_sum))
        unwrapped = sorted(((v - mean_lon + 180.0) % 360.0) - 180.0 for v in lons)
        med_off = unwrapped[len(unwrapped) // 2]
        return ((mean_lon + med_off + 180.0) % 360.0) - 180.0
    s_lons = sorted(lons)
    return float(s_lons[len(s_lons) // 2])


def project_pts_to_local_enu_m(
    crs: Any,
    pts_xyz: list[tuple[float, float, float]],
) -> tuple[dict[str, Any], list[tuple[float, float, float]]]:
    """Project coordinates in ``crs`` into local tangent ``(East, North, Up)`` meters."""
    if not pts_xyz:
        return {}, []
    kind = classify_crs(crs)
    if kind == "geocentric":
        mx = _median_scalar([p[0] for p in pts_xyz])
        my = _median_scalar([p[1] for p in pts_xyz])
        mz = _median_scalar([p[2] for p in pts_xyz])
        basis = _ecef_enu_basis((mx, my, mz))
        if basis is None:
            return {"kind": "geocentric", "ref": (mx, my, mz), "basis": None}, [
                (p[0] - mx, p[1] - my, p[2] - mz) for p in pts_xyz
            ]
        e_hat, n_hat, u_hat = basis
        out = []
        for x, y, z in pts_xyz:
            dx, dy, dz = x - mx, y - my, z - mz
            out.append(
                (
                    dx * e_hat[0] + dy * e_hat[1] + dz * e_hat[2],
                    dx * n_hat[0] + dy * n_hat[1] + dz * n_hat[2],
                    dx * u_hat[0] + dy * u_hat[1] + dz * u_hat[2],
                )
            )
        return {"kind": "geocentric", "ref": (mx, my, mz), "basis": basis}, out

    if kind in ("projected", "local"):
        h_scale = crs_linear_unit_to_meters(crs) if crs is not None else 1.0
        v_scale = crs_vertical_unit_to_meters(crs) if crs is not None else 1.0
        rx = _median_scalar([p[0] for p in pts_xyz])
        ry = _median_scalar([p[1] for p in pts_xyz])
        rz = _median_scalar([p[2] for p in pts_xyz])
        return {"kind": kind, "ref": (rx, ry, rz), "h_scale": h_scale, "v_scale": v_scale}, [
            ((p[0] - rx) * h_scale, (p[1] - ry) * h_scale, (p[2] - rz) * v_scale) for p in pts_xyz
        ]

    v_scale = crs_vertical_unit_to_meters(crs) if crs is not None else 1.0
    rx = circular_median_lon([p[0] for p in pts_xyz])
    ry = _median_scalar([p[1] for p in pts_xyz])
    rz = _median_scalar([p[2] for p in pts_xyz])
    cos_lat = max(1e-3, math.cos(math.radians(ry)))
    out_geo = [
        (
            (((p[0] - rx + 180.0) % 360.0) - 180.0) * 111320.0 * cos_lat,
            (p[1] - ry) * 111320.0,
            (p[2] - rz) * v_scale,
        )
        for p in pts_xyz
    ]
    return {"kind": "geographic", "ref": (rx, ry, rz), "cos_lat": cos_lat, "v_scale": v_scale}, out_geo


def delta_to_local_enu_m(
    crs: Any,
    est_xyz: tuple[float, float, float],
    ref_xyz: tuple[float, float, float],
) -> tuple[float, float, float] | None:
    """Convert ``est_xyz - ref_xyz`` in ``crs`` into local ``(dE_m, dN_m, dU_m)`` meters."""
    if not all(math.isfinite(v) for v in (*est_xyz, *ref_xyz)):
        return None
    ex, ey, ez = est_xyz
    rx, ry, rz = ref_xyz
    kind = classify_crs(crs)
    if kind == "geocentric":
        dx, dy, dz = ex - rx, ey - ry, ez - rz
        basis = _ecef_enu_basis(ref_xyz)
        if basis is None:
            return (dx, dy, dz)
        e_hat, n_hat, u_hat = basis
        return (
            dx * e_hat[0] + dy * e_hat[1] + dz * e_hat[2],
            dx * n_hat[0] + dy * n_hat[1] + dz * n_hat[2],
            dx * u_hat[0] + dy * u_hat[1] + dz * u_hat[2],
        )
    if kind in ("projected", "local"):
        h_scale = crs_linear_unit_to_meters(crs) if crs is not None else 1.0
        v_scale = crs_vertical_unit_to_meters(crs) if crs is not None else 1.0
        return ((ex - rx) * h_scale, (ey - ry) * h_scale, (ez - rz) * v_scale)

    v_scale = crs_vertical_unit_to_meters(crs) if crs is not None else 1.0
    cos_lat = max(1e-3, math.cos(math.radians(ry)))
    dlon = ((ex - rx + 180.0) % 360.0) - 180.0
    de = dlon * 111320.0 * cos_lat
    dn = (ey - ry) * 111320.0
    du = (ez - rz) * v_scale
    if not (math.isfinite(de) and math.isfinite(dn) and math.isfinite(du)):
        return None
    return (de, dn, du)


def transform_wgs84_location_to_crs(
    loc_xyz: tuple[float, float, float],
    target_crs: Any,
    metashape_mod: Any = None,
) -> tuple[float, float, float] | None:
    """Transform a ``(lon, lat, alt)`` WGS 84 coordinate into ``target_crs``, or return None."""
    if target_crs is None or is_local_or_engineering_crs(target_crs):
        return None
    if not loc_xyz or len(loc_xyz) < 3:
        return None
    try:
        x_in, y_in, z_in = float(loc_xyz[0]), float(loc_xyz[1]), float(loc_xyz[2])
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(x_in) and math.isfinite(y_in) and math.isfinite(z_in)):
        return None

    wkt_upper = _crs_wkt_upper(target_crs)
    if (
        "BOUNDCRS" not in wkt_upper
        and classify_crs(target_crs) == "geographic"
        and not is_compound_or_geoid_crs(target_crs)
        and abs(crs_vertical_unit_to_meters(target_crs) - 1.0) <= 1e-9
    ):
        stripped_wkt = _strip_wkt_blocks(wkt_upper, _CLASSIFY_STRIP_KEYWORDS)
        if "4326" in stripped_wkt or "WGS 84" in stripped_wkt or "WGS_1984" in stripped_wkt or not wkt_upper:
            return (x_in, y_in, z_in)

    ms = metashape_mod
    if ms is None:
        try:
            import Metashape as ms_mod

            ms = ms_mod
        except ImportError:
            ms = None
    if ms is None or not hasattr(ms, "CoordinateSystem") or not hasattr(ms, "Vector"):
        return None

    try:
        wgs84_crs = ms.CoordinateSystem("EPSG::4326")
        transformed = ms.CoordinateSystem.transform(ms.Vector([x_in, y_in, z_in]), wgs84_crs, target_crs)
        tx, ty, tz = float(transformed.x), float(transformed.y), float(transformed.z)
        if not (math.isfinite(tx) and math.isfinite(ty) and math.isfinite(tz)):
            return None
        return (tx, ty, tz)
    except Exception:
        return None


def _is_valid_metric_epsg(epsg_int: int) -> bool:
    """Return True if ``epsg_int`` is a valid WGS 84 UTM zone or Polar Stereographic EPSG code."""
    return (32601 <= epsg_int <= 32660) or (32701 <= epsg_int <= 32760) or epsg_int in (32661, 32761)


def _extract_wgs84_lonlat_points(
    chunk: Any,
    ms: Any,
    require_aligned_cameras: bool = True,
) -> tuple[list[float], list[float]]:
    """Extract outlier-free ``(lon, lat)`` samples from cameras, markers, or estimated camera centers."""
    cam_crs = get_camera_crs(chunk)
    marker_crs = get_marker_crs(chunk)
    try:
        wgs84 = ms.CoordinateSystem("EPSG::4326") if ms is not None and hasattr(ms, "CoordinateSystem") else None
    except Exception:
        wgs84 = None

    lons: list[float] = []
    lats: list[float] = []
    cam_kind = classify_crs(cam_crs) if cam_crs is not None else "geographic"

    def _convert_point(pt_in: Any, src_crs: Any, src_kind: str) -> tuple[float, float] | None:
        pt = pt_in
        if src_kind in ("projected", "geocentric"):
            if wgs84 is None or ms is None or not hasattr(ms, "CoordinateSystem"):
                return None
            try:
                pt = ms.CoordinateSystem.transform(pt_in, src_crs, wgs84)
            except Exception:
                return None
            if pt is None:
                return None
        elif wgs84 is not None and src_crs is not None and ms is not None and hasattr(ms, "CoordinateSystem"):
            try:
                cand = ms.CoordinateSystem.transform(pt_in, src_crs, wgs84)
                if (
                    cand is not None
                    and isinstance(getattr(cand, "x", None), (int, float))
                    and isinstance(getattr(cand, "y", None), (int, float))
                ):
                    pt = cand
            except Exception:
                pt = pt_in
        try:
            lon = float(pt.x)
            lat = float(pt.y)
        except (AttributeError, TypeError, ValueError):
            return None
        if (
            math.isfinite(lon)
            and math.isfinite(lat)
            and -180.0 <= lon <= 180.0
            and -90.0 <= lat <= 90.0
            and (abs(lat) > 0.001 or abs(lon) > 0.001)
        ):
            return (lon, lat)
        return None

    if cam_kind != "local":
        for cam in getattr(chunk, "cameras", None) or []:
            ref = getattr(cam, "reference", None)
            loc = getattr(ref, "location", None) if ref is not None else None
            if loc is None or not getattr(ref, "enabled", True):
                continue
            if require_aligned_cameras and not (getattr(cam, "transform", None) and getattr(cam, "enabled", True)):
                continue
            conv = _convert_point(loc, cam_crs, cam_kind)
            if conv is not None:
                lons.append(conv[0])
                lats.append(conv[1])

    if not lons:
        marker_kind = classify_crs(marker_crs) if marker_crs is not None else "geographic"
        if marker_kind != "local":
            for marker in getattr(chunk, "markers", None) or []:
                mref = getattr(marker, "reference", None)
                mloc = getattr(mref, "location", None) if mref is not None else None
                if mloc is None or not getattr(mref, "enabled", True):
                    continue
                conv = _convert_point(mloc, marker_crs, marker_kind)
                if conv is not None:
                    lons.append(conv[0])
                    lats.append(conv[1])

    if not lons:
        mat = getattr(getattr(chunk, "transform", None), "matrix", None)
        if mat is not None and wgs84 is not None:
            try:
                for cam in getattr(chunk, "cameras", None) or []:
                    if (
                        getattr(cam, "transform", None)
                        and getattr(cam, "enabled", True)
                        and getattr(cam, "center", None) is not None
                    ):
                        pt = wgs84.project(mat.mulp(cam.center))
                        lon, lat = float(pt.x), float(pt.y)
                        if math.isfinite(lon) and math.isfinite(lat) and abs(lon) <= 180.0 and abs(lat) <= 90.0:
                            lons.append(lon)
                            lats.append(lat)
            except Exception:
                pass

    return lons, lats


def select_metric_projection(
    chunk: Any,
    asset_label: str = "",
    metashape_mod: Any = None,
    preserve_vertical: bool = False,
    fallback_utm_epsg: int | None = None,
    stub_chunk: bool = False,
    require_aligned_cameras: bool = True,
    log_selection: bool = False,
) -> tuple[Any, Any, bool]:
    """Select a projected metric OrthoProjection for DEM, Orthomosaic, Point Cloud, or Model export.

    Returns ``(proj, target_crs, is_metric)``. Uses circular antimeridian-safe median longitude and
    median latitude across enabled GPS cameras (falling back to enabled GCP markers and estimated
    camera centers), preserves projected or local chunks, and substitutes ``fallback_utm_epsg`` on
    empty stub chunks or missing/geographic CRSs.
    """
    ms = metashape_mod
    if ms is None:
        try:
            import Metashape as ms_mod

            ms = ms_mod
        except ImportError:
            ms = None
    proj_cls = getattr(ms, "OrthoProjection", None) if ms is not None else None
    proj = proj_cls() if proj_cls is not None else None
    raw_crs = getattr(chunk, "crs", None) if chunk is not None else None
    target_crs = raw_crs
    if (
        raw_crs
        and classify_crs(raw_crs) in ("geographic", "geocentric")
        and not (preserve_vertical and is_compound_or_geoid_crs(raw_crs))
    ):
        lons, lats = _extract_wgs84_lonlat_points(chunk, ms, require_aligned_cameras=require_aligned_cameras)
        if lons and lats:
            lats.sort()
            med_lat = lats[len(lats) // 2]
            med_lon = circular_median_lon(lons)
            utm_epsg = compute_metric_epsg(med_lon, med_lat)
            try:
                target_crs = ms.CoordinateSystem(f"EPSG::{utm_epsg}")
                if log_selection:
                    print(
                        f"  [Geodesy] Selected Projected Metric CRS: {getattr(target_crs, 'name', utm_epsg)} "
                        f"(EPSG:{utm_epsg}) for {asset_label} metric scale.",
                        flush=True,
                    )
            except Exception:
                target_crs = raw_crs

    if (
        fallback_utm_epsg is not None
        and not isinstance(fallback_utm_epsg, bool)
        and ms is not None
        and hasattr(ms, "CoordinateSystem")
        and (
            target_crs is None
            or (stub_chunk and classify_crs(target_crs) == "local")
            or (
                classify_crs(target_crs) in ("geographic", "geocentric")
                and not (preserve_vertical and is_compound_or_geoid_crs(target_crs))
            )
        )
    ):
        try:
            epsg_int = int(fallback_utm_epsg)
            if _is_valid_metric_epsg(epsg_int):
                target_crs = ms.CoordinateSystem(f"EPSG::{epsg_int}")
        except Exception:
            pass

    if target_crs and proj is not None:
        try:
            proj.crs = target_crs
        except Exception:
            pass
    return proj, target_crs, bool(target_crs is not None and is_linear_crs(target_crs))


def select_model_target_crs(
    chunk: Any,
    metashape_mod: Any = None,
    fallback_utm_epsg: int | None = None,
    stub_chunk: bool = False,
    require_aligned_cameras: bool = True,
    log_selection: bool = False,
) -> Any:
    """Resolve a projected linear CRS suitable for 3D mesh export (projecting compound geographic+geoid CRSs)."""
    _proj, target_crs, is_metric = select_metric_projection(
        chunk,
        asset_label="Model",
        metashape_mod=metashape_mod,
        preserve_vertical=True,
        fallback_utm_epsg=fallback_utm_epsg,
        stub_chunk=stub_chunk,
        require_aligned_cameras=require_aligned_cameras,
        log_selection=log_selection,
    )
    if target_crs is not None and not is_local_or_engineering_crs(target_crs) and not is_metric:
        # Compound geographic + vertical/geoid CRS (e.g. WGS 84 + EGM96) is non-linear; project horizontally to UTM.
        _proj2, proj_crs, proj_metric = select_metric_projection(
            chunk,
            asset_label="Model",
            metashape_mod=metashape_mod,
            preserve_vertical=False,
            fallback_utm_epsg=fallback_utm_epsg,
            stub_chunk=stub_chunk,
            require_aligned_cameras=require_aligned_cameras,
            log_selection=log_selection,
        )
        if proj_metric and proj_crs is not None and not is_local_or_engineering_crs(proj_crs):
            return proj_crs
    return target_crs


def select_point_cloud_export_crs(
    chunk: Any,
    asset_label: str = "Point Cloud",
    metashape_mod: Any = None,
    fallback_utm_epsg: int | None = None,
    stub_chunk: bool = False,
) -> Any:
    """Select a projected metric CRS when exporting point clouds from a geographic chunk CRS."""
    cur_crs = getattr(chunk, "crs", None) if chunk is not None else None
    if cur_crs is None:
        if stub_chunk and fallback_utm_epsg is not None:
            _p, target_crs, is_metric = select_metric_projection(
                chunk,
                asset_label=asset_label,
                metashape_mod=metashape_mod,
                preserve_vertical=False,
                fallback_utm_epsg=fallback_utm_epsg,
                stub_chunk=True,
                require_aligned_cameras=False,
            )
            return target_crs if is_metric else None
        return None
    if stub_chunk and fallback_utm_epsg is not None and is_local_or_engineering_crs(cur_crs):
        _p, target_crs, is_metric = select_metric_projection(
            chunk,
            asset_label=asset_label,
            metashape_mod=metashape_mod,
            preserve_vertical=False,
            fallback_utm_epsg=fallback_utm_epsg,
            stub_chunk=True,
            require_aligned_cameras=False,
        )
        return target_crs if is_metric else None
    if (
        classify_crs(cur_crs) == "projected"
        or is_local_or_engineering_crs(cur_crs)
        or is_compound_or_geoid_crs(cur_crs)
    ):
        return None
    _p, target_crs, is_metric = select_metric_projection(
        chunk,
        asset_label=asset_label,
        metashape_mod=metashape_mod,
        preserve_vertical=False,
        fallback_utm_epsg=fallback_utm_epsg,
        stub_chunk=stub_chunk,
    )
    if is_metric and target_crs is not None and target_crs is not cur_crs and classify_crs(target_crs) == "projected":
        return target_crs
    return None


def build_model_export_georef(
    chunk: Any,
    target_crs: Any,
    fallback_lonlat: tuple[float, float] | None = None,
    metashape_mod: Any = None,
    shift_step_m: float = 100.0,
    apply_shift: bool = True,
    require_shift: bool = False,
) -> dict[str, Any]:
    """Build ``exportModel`` ``crs``/``shift`` kwargs so exported meshes carry true projected coordinates.

    Returns ``{}`` when ``target_crs`` is missing, local/engineering, or non-linear (the mesh then keeps
    Metashape's local coordinates). When ``apply_shift=False`` (ASCII text formats like OBJ/DXF/PLY),
    returns ``{"crs": target_crs}`` with true unshifted UTM coordinates. When ``apply_shift=True``
    (float32 binary formats like GLB/FBX), computes a horizontal ``shift`` rounded to ``shift_step_m``
    from aligned region center, ``fallback_lonlat``, or chunk GPS priors; if ``require_shift=True`` and
    no valid shift can be computed, returns ``{}`` to prevent float32 quantization jitter.
    """
    if target_crs is None or is_local_or_engineering_crs(target_crs) or not is_linear_crs(target_crs):
        return {}
    out: dict[str, Any] = {"crs": target_crs}
    if not apply_shift:
        return out

    ms = metashape_mod
    if ms is None:
        try:
            import Metashape as ms_mod

            ms = ms_mod
        except ImportError:
            ms = None
    if ms is None or not hasattr(ms, "Vector"):
        return {} if require_shift else out

    cx: float | None = None
    cy: float | None = None
    # Empty or unaligned chunks have an identity transform and (0,0,0) center; do not project Earth center.
    stub_cams = getattr(chunk, "cameras", None) if chunk is not None else None
    try:
        cams_list = list(stub_cams) if stub_cams is not None else None
    except TypeError:
        cams_list = None
    if cams_list is not None:
        chunk_is_stub = len(cams_list) == 0 or not any(getattr(c, "transform", None) is not None for c in cams_list)
    else:
        chunk_is_stub = False
    try:
        matrix = getattr(getattr(chunk, "transform", None), "matrix", None)
        region = getattr(chunk, "region", None)
        if (
            not chunk_is_stub
            and matrix is not None
            and region is not None
            and getattr(region, "center", None) is not None
        ):
            projected = target_crs.project(matrix.mulp(region.center))
            px, py = float(projected.x), float(projected.y)
            if math.isfinite(px) and math.isfinite(py):
                cx, cy = px, py
    except Exception:
        cx = cy = None

    eff_lonlat = fallback_lonlat
    if cx is None and eff_lonlat is None and chunk is not None:
        lons, lats = _extract_wgs84_lonlat_points(chunk, ms, require_aligned_cameras=False)
        if lons and lats:
            lats.sort()
            eff_lonlat = (circular_median_lon(lons), float(lats[len(lats) // 2]))

    if cx is None and eff_lonlat is not None:
        located = transform_wgs84_location_to_crs(
            (float(eff_lonlat[0]), float(eff_lonlat[1]), 0.0), target_crs, metashape_mod=ms
        )
        if located is not None:
            cx, cy = located[0], located[1]

    if cx is not None and cy is not None and shift_step_m > 0.0:
        try:
            out["shift"] = ms.Vector(
                [round(cx / shift_step_m) * shift_step_m, round(cy / shift_step_m) * shift_step_m, 0.0]
            )
        except Exception:
            pass

    if require_shift and "shift" not in out:
        return {}
    return out


_UNSHIFTED_TEXT_MODEL_FORMATS = frozenset({"obj", "dxf", "ply"})
_SHIFTED_FLOAT32_MODEL_FORMATS = frozenset({"glb", "gltf", "fbx"})


def build_format_model_georef(
    chunk: Any,
    target_crs: Any,
    fmt_key: str,
    fallback_lonlat: tuple[float, float] | None = None,
    metashape_mod: Any = None,
    shift_step_m: float = 100.0,
) -> dict[str, Any]:
    """Build format-aware ``exportModel`` kwargs (unshifted UTM for OBJ/DXF/PLY, shifted for GLB/FBX)."""
    key = str(fmt_key or "").strip().lower().lstrip(".")
    if key in _UNSHIFTED_TEXT_MODEL_FORMATS:
        return build_model_export_georef(
            chunk,
            target_crs,
            fallback_lonlat=fallback_lonlat,
            metashape_mod=metashape_mod,
            shift_step_m=shift_step_m,
            apply_shift=False,
            require_shift=False,
        )
    if key in _SHIFTED_FLOAT32_MODEL_FORMATS:
        return build_model_export_georef(
            chunk,
            target_crs,
            fallback_lonlat=fallback_lonlat,
            metashape_mod=metashape_mod,
            shift_step_m=shift_step_m,
            apply_shift=True,
            require_shift=True,
        )
    return build_model_export_georef(
        chunk,
        target_crs,
        fallback_lonlat=fallback_lonlat,
        metashape_mod=metashape_mod,
        shift_step_m=shift_step_m,
    )


def _format_rule_entry(fmt_key: str, shift_xyz: list[float] | None) -> dict[str, Any]:
    """Describe per-format coordinate frame and vertex-to-world equation."""
    key = fmt_key.strip().lower().lstrip(".")
    if key in _UNSHIFTED_TEXT_MODEL_FORMATS:
        return {
            "shifted": False,
            "shift": None,
            "axes": "Z-up (Easting, Northing, Elevation)",
            "vertex_to_world": "world_xyz = model_xyz",
        }
    if key in ("glb", "gltf"):
        if shift_xyz is not None:
            return {
                "shifted": True,
                "shift": shift_xyz,
                "gltf_y_up": True,
                "axes": "Y-up (glTF)",
                "vertex_to_world": (
                    "world_E = model_x + shift[0]; world_N = -model_z + shift[1]; world_Z = model_y + shift[2]"
                ),
            }
        return {
            "shifted": False,
            "georeferenced": False,
            "gltf_y_up": True,
            "axes": "Y-up (glTF)",
            "vertex_to_world": "Local coordinates fallback (shift unavailable)",
        }
    if shift_xyz is not None:
        return {
            "shifted": True,
            "shift": shift_xyz,
            "axes": "Z-up",
            "vertex_to_world": "world_xyz = model_xyz + shift",
        }
    return {
        "shifted": False,
        "georeferenced": False,
        "axes": "Z-up",
        "vertex_to_world": "Local coordinates fallback (shift unavailable)",
    }


def _extract_shift_xyz(georef: Any) -> list[float] | None:
    if not isinstance(georef, dict):
        return None
    shift = georef.get("shift")
    if shift is None:
        return None
    try:
        return [float(shift[0]), float(shift[1]), float(shift[2])]
    except Exception:
        return None


def describe_model_georef(
    georef: dict[str, Any],
    shifted_georef: dict[str, Any] | None = None,
    exported_formats: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Return a JSON-serializable description (WKT, authority, shift, per-format rules) of model georef."""
    base = georef if isinstance(georef, dict) and georef.get("crs") is not None else shifted_georef
    crs = base.get("crs") if isinstance(base, dict) else None
    if crs is None:
        return {}
    shift_xyz = _extract_shift_xyz(shifted_georef) if shifted_georef else _extract_shift_xyz(georef)
    wkt = getattr(crs, "wkt", "")
    authority = getattr(crs, "authority", "")
    name = getattr(crs, "name", "")
    info: dict[str, Any] = {
        "crs_name": name if isinstance(name, str) else "",
        "crs_authority": authority if isinstance(authority, str) else "",
        "crs_wkt": wkt if isinstance(wkt, str) else "",
        "shift": shift_xyz,
    }
    if exported_formats:
        fmt_rules: dict[str, dict[str, Any]] = {}
        for raw_fmt in exported_formats:
            k = str(raw_fmt or "").strip().lower().lstrip(".")
            if k:
                fmt_rules[k] = _format_rule_entry(k, shift_xyz)
        if fmt_rules:
            info["formats"] = fmt_rules
    return info


def write_model_georef_sidecar(
    output_dir: str,
    project_name: str,
    georef: dict[str, Any],
    exported_formats: list[str] | tuple[str, ...] | None = None,
    shifted_georef: dict[str, Any] | None = None,
) -> list[str]:
    """Write ``<project>_model_georef.json`` and ``<project>.prj`` next to exported meshes."""
    import json
    import os

    if isinstance(georef, dict) and "crs_wkt" in georef:
        info = dict(georef)
        if exported_formats and "formats" not in info:
            s_xyz = _extract_shift_xyz(info)
            info["formats"] = {
                str(raw_f).strip().lower().lstrip("."): _format_rule_entry(str(raw_f), s_xyz)
                for raw_f in exported_formats
                if str(raw_f or "").strip()
            }
    else:
        info = describe_model_georef(georef, shifted_georef=shifted_georef, exported_formats=exported_formats)
    if not info or not output_dir or not project_name:
        return []

    written: list[str] = []
    os.makedirs(output_dir, exist_ok=True)
    formats_map = info.get("formats") if isinstance(info.get("formats"), dict) else {}
    shift = info.get("shift")
    if formats_map:
        unshifted_keys = [k for k, v in formats_map.items() if isinstance(v, dict) and not v.get("shifted")]
        shifted_keys = [k for k, v in formats_map.items() if isinstance(v, dict) and v.get("shifted")]
        if unshifted_keys and not shifted_keys:
            eff_shift = None
            v2w = "world_xyz = model_xyz"
            vert_desc = "Z is height in the vertical datum of crs_wkt (WGS 84 ellipsoidal height unless compound)"
        elif shifted_keys and not unshifted_keys:
            eff_shift = shift
            if list(formats_map.keys()) == ["glb"] or list(formats_map.keys()) == ["gltf"]:
                v2w = "world_E = model_x + shift[0]; world_N = -model_z + shift[1]; world_Z = model_y + shift[2]"
                vert_desc = "Y in glTF is Z-up height in the vertical datum of crs_wkt"
            else:
                v2w = "world_xyz = model_xyz + shift" if shift else "world_xyz = model_xyz"
                vert_desc = "Z is height in the vertical datum of crs_wkt (WGS 84 ellipsoidal height unless compound)"
        else:
            eff_shift = shift
            v2w = (
                "See per-format rules in 'formats': OBJ/DXF/PLY use unshifted world_xyz; "
                "GLB/FBX subtract 'shift' (GLB uses Y-up axes)"
            )
            vert_desc = "Z-up for OBJ/DXF/PLY/FBX; Y-up for GLB in vertical datum of crs_wkt"
    else:
        eff_shift = shift
        v2w = "world_xyz = model_xyz + shift" if shift else "world_xyz = model_xyz"
        vert_desc = "Z is height in the vertical datum of crs_wkt (WGS 84 ellipsoidal height unless compound)"

    payload = {
        **info,
        "shift": eff_shift,
        "vertex_to_world": v2w,
        "vertical": vert_desc,
    }
    json_path = os.path.join(output_dir, f"{project_name}_model_georef.json")
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
    written.append(json_path)

    wkt = info.get("crs_wkt")
    write_prj = (
        isinstance(wkt, str)
        and bool(wkt.strip())
        and (not formats_map or any(k in _UNSHIFTED_TEXT_MODEL_FORMATS for k in formats_map))
    )
    if write_prj:
        prj_path = os.path.join(output_dir, f"{project_name}.prj")
        with open(prj_path, "w", encoding="utf-8") as fh:
            fh.write(wkt.strip())
        written.append(prj_path)
    return written


def read_model_georef_for_import(model_path: str, metashape_mod: Any = None) -> dict[str, Any]:
    """Read companion ``_model_georef.json`` or ``.prj`` next to ``model_path`` for ``chunk.importModel``."""
    import json
    import os

    if not model_path or not isinstance(model_path, str):
        return {}
    ms = metashape_mod
    if ms is None:
        try:
            import Metashape as ms_mod

            ms = ms_mod
        except ImportError:
            ms = None
    if ms is None or not hasattr(ms, "CoordinateSystem"):
        return {}

    parent = os.path.dirname(model_path)
    stem, ext = os.path.splitext(os.path.basename(model_path))
    fmt_key = ext.lower().lstrip(".")
    base_candidates = [stem]
    if stem.lower().endswith("_mesh"):
        base_candidates.append(stem[:-5])

    wkt_str = ""
    shift_xyz: list[float] | None = None

    for cand_stem in base_candidates:
        json_path = os.path.join(parent, f"{cand_stem}_model_georef.json")
        if os.path.isfile(json_path):
            try:
                with open(json_path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    wkt_str = str(data.get("crs_wkt") or "").strip()
                    formats = data.get("formats") if isinstance(data.get("formats"), dict) else {}
                    fmt_entry = formats.get(fmt_key) if isinstance(formats.get(fmt_key), dict) else None
                    if fmt_entry is not None:
                        if fmt_entry.get("georeferenced") is False:
                            return {}
                        if fmt_entry.get("shifted") and isinstance(fmt_entry.get("shift"), (list, tuple)):
                            shift_xyz = [float(v) for v in fmt_entry["shift"][:3]]
                    elif fmt_key in _SHIFTED_FLOAT32_MODEL_FORMATS and isinstance(data.get("shift"), (list, tuple)):
                        shift_xyz = [float(v) for v in data["shift"][:3]]
                    break
            except Exception:
                pass

    if not wkt_str:
        for cand_stem in base_candidates:
            for prj_name in (f"{cand_stem}.prj", f"{cand_stem}_model.prj"):
                prj_path = os.path.join(parent, prj_name)
                if os.path.isfile(prj_path):
                    try:
                        with open(prj_path, "r", encoding="utf-8") as fh:
                            wkt_str = fh.read().strip()
                        if wkt_str:
                            break
                    except OSError:
                        pass
            if wkt_str:
                break

    if not wkt_str:
        return {}

    try:
        crs_obj = ms.CoordinateSystem(wkt_str)
    except Exception:
        return {}
    out: dict[str, Any] = {"crs": crs_obj}
    if shift_xyz is not None and len(shift_xyz) == 3 and hasattr(ms, "Vector"):
        out["shift"] = ms.Vector(shift_xyz)
    return out


def build_export_format_maps(ms: Any) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build ``(POINT_CLOUD_FORMAT_MAP, TILED_MODEL_FORMAT_MAP, SHAPES_FORMAT_MAP)`` for ``ms``."""
    pc_cls = getattr(ms, "PointCloudFormat", None) if ms is not None else None
    tm_cls = getattr(ms, "TiledModelFormat", None) if ms is not None else None
    sh_cls = getattr(ms, "ShapesFormat", None) if ms is not None else None
    point_cloud_map = {
        "las": (getattr(pc_cls, "PointCloudFormatLAS", None), ".las"),
        "laz": (getattr(pc_cls, "PointCloudFormatLAZ", None), ".laz"),
        "ply": (getattr(pc_cls, "PointCloudFormatPLY", None), ".ply"),
        "e57": (getattr(pc_cls, "PointCloudFormatE57", None), ".e57"),
        "xyz": (getattr(pc_cls, "PointCloudFormatXYZ", None), ".xyz"),
    }
    tiled_map = {
        "cesium": (getattr(tm_cls, "TiledModelFormatCesium", None), "tileset.json"),
        "tls": (getattr(tm_cls, "TiledModelFormatTLS", None), ".tls"),
        "slpk": (getattr(tm_cls, "TiledModelFormatSLPK", None), ".slpk"),
        "osgb": (getattr(tm_cls, "TiledModelFormatOSGB", None), ".zip"),
    }
    shapes_map = {
        "shp": (getattr(sh_cls, "ShapesFormatSHP", None), ".shp"),
        "dxf": (getattr(sh_cls, "ShapesFormatDXF", None), ".dxf"),
        "geojson": (getattr(sh_cls, "ShapesFormatGeoJSON", None), ".geojson"),
        "kml": (getattr(sh_cls, "ShapesFormatKML", None), ".kml"),
    }
    return point_cloud_map, tiled_map, shapes_map
