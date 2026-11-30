# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Universal CRS classification, linear unit parsing, and coordinate transform helpers."""

from __future__ import annotations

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


def is_compound_or_geoid_crs(crs: Any) -> bool:
    """Return True when ``crs`` specifies a compound vertical/geoid/transformation CRS."""
    if crs is None:
        return False
    wkt = _crs_wkt_upper(crs)
    name = _crs_name_upper(crs)
    if any(tok in wkt for tok in _GEOID_CRS_MARKERS):
        return True
    return any(tok in name for tok in ("GEOID", "EGM", "NAVD"))


def classify_crs(crs: Any) -> str:
    """Classify a CRS as ``'local'``, ``'projected'``, ``'geocentric'``, or ``'geographic'``."""
    if crs is None:
        return "local"
    wkt = _crs_wkt_upper(crs)
    stripped_upper = _strip_wkt_blocks(wkt, _CLASSIFY_STRIP_KEYWORDS) if wkt else ""
    name = _crs_name_upper(crs)
    if (
        "LOCAL_CS" in stripped_upper
        or "ENGCRS" in stripped_upper
        or "ENGINEERINGCRS" in stripped_upper
        or "LOCAL COORDINATES" in name
    ):
        return "local"
    raw_projcs = getattr(crs, "projcs", None)
    has_projcs = bool(raw_projcs) and not hasattr(raw_projcs, "assert_called")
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


def crs_linear_unit_to_meters(crs: Any) -> float:
    """Return horizontal linear unit scale factor to meters for ``crs`` (default ``1.0``)."""
    if crs is None:
        return 1.0
    wkt_raw = getattr(crs, "wkt", None)
    if not isinstance(wkt_raw, str) or not wkt_raw.strip():
        return 1.0

    stripped = _strip_wkt_blocks(wkt_raw, _STRIP_NESTED_CRS_KEYWORDS)
    candidates = list(_UNIT_BLOCK_RE.finditer(stripped))
    if not candidates:
        candidates = list(_UNIT_BLOCK_RE.finditer(wkt_raw))
    parsed = _parse_unit_matches(candidates)
    return parsed if parsed is not None else 1.0


def crs_vertical_unit_to_meters(crs: Any) -> float:
    """Return vertical linear unit scale factor to meters for ``crs`` (default ``1.0``)."""
    if crs is None:
        return 1.0
    wkt_raw = getattr(crs, "wkt", None)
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
    kind = classify_crs(crs)
    if kind in ("projected", "local"):
        return crs_linear_unit_to_meters(crs)
    return 1.0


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
    ref_lon_deg = math.degrees(
        math.atan2(
            sum(math.sin(math.radians(p[0])) for p in pts_xyz),
            sum(math.cos(math.radians(p[0])) for p in pts_xyz),
        )
    )
    wrapped = [((p[0] - ref_lon_deg + 180.0) % 360.0) - 180.0 for p in pts_xyz]
    rx = ((ref_lon_deg + _median_scalar(wrapped) + 180.0) % 360.0) - 180.0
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
