# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Distributed cluster batch orchestrator, monolithic runscript bundling, and failover management."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import time
import uuid
import zipfile
from typing import Any

try:
    import Metashape
except ImportError:
    Metashape = None


from autometashape.cluster.dual_share import normalize_share_path, relpath_under

# Alignment & depth quality maps for cluster tasks
ALIGN_DOWNSCALE_MAP = {
    "highest": 0,
    "high": 1,
    "medium": 2,
    "low": 4,
    "lowest": 8,
}

DEPTH_DOWNSCALE_MAP = {
    "ultra": 1,
    "high": 2,
    "medium": 4,
    "low": 8,
    "lowest": 16,
}


def _compute_utm_epsg(lon: float, lat: float) -> int:
    """Calculates standard WGS 84 / UTM Zone EPSG code via core telemetry module."""
    from autometashape.core.telemetry import compute_utm_epsg

    return compute_utm_epsg(lon, lat)


compute_utm_epsg = _compute_utm_epsg

if Metashape is not None:
    DEPTH_FILTER_MAP = {
        "mild": Metashape.FilterMode.MildFiltering,
        "moderate": Metashape.FilterMode.ModerateFiltering,
        "aggressive": Metashape.FilterMode.AggressiveFiltering,
    }
    POINT_CLOUD_FORMAT_MAP = {
        "las": (Metashape.PointCloudFormat.PointCloudFormatLAS, ".las"),
        "laz": (Metashape.PointCloudFormat.PointCloudFormatLAZ, ".laz"),
        "ply": (Metashape.PointCloudFormat.PointCloudFormatPLY, ".ply"),
        "e57": (Metashape.PointCloudFormat.PointCloudFormatE57, ".e57"),
        "xyz": (Metashape.PointCloudFormat.PointCloudFormatXYZ, ".xyz"),
    }
    TILED_MODEL_FORMAT_MAP = {
        "cesium": (Metashape.TiledModelFormat.TiledModelFormatCesium, "tileset.json"),
        "tls": (Metashape.TiledModelFormat.TiledModelFormatTLS, ".tls"),
        "slpk": (Metashape.TiledModelFormat.TiledModelFormatSLPK, ".slpk"),
        "osgb": (Metashape.TiledModelFormat.TiledModelFormatOSGB, ".zip"),
    }
    SURFACE_TYPE_MAP = {
        "arbitrary": Metashape.SurfaceType.Arbitrary,
        "heightfield": Metashape.SurfaceType.HeightField,
    }
    PRESEL_MODE_MAP = {
        "estimated": Metashape.ReferencePreselectionMode.ReferencePreselectionEstimated,
        "source": Metashape.ReferencePreselectionMode.ReferencePreselectionSource,
        "sequential": Metashape.ReferencePreselectionMode.ReferencePreselectionSequential,
    }
    SHAPES_FORMAT_MAP = {
        "shp": (Metashape.ShapesFormat.ShapesFormatSHP, ".shp"),
        "dxf": (Metashape.ShapesFormat.ShapesFormatDXF, ".dxf"),
        "geojson": (Metashape.ShapesFormat.ShapesFormatGeoJSON, ".geojson"),
        "kml": (Metashape.ShapesFormat.ShapesFormatKML, ".kml"),
    }
    TARGET_TYPE_MAP = {
        "circular12": Metashape.TargetType.CircularTarget12bit,
        "circular14": Metashape.TargetType.CircularTarget14bit,
        "circular16": Metashape.TargetType.CircularTarget16bit,
        "circular20": Metashape.TargetType.CircularTarget20bit,
        "cross": Metashape.TargetType.CrossTarget,
        "apriltag16h5": Metashape.TargetType.AprilTag16h5,
        "apriltag25h9": Metashape.TargetType.AprilTag25h9,
        "apriltag36h11": Metashape.TargetType.AprilTag36h11,
    }
else:
    DEPTH_FILTER_MAP = {"mild": 1, "moderate": 2, "aggressive": 3}
    POINT_CLOUD_FORMAT_MAP = {
        "las": (None, ".las"),
        "laz": (None, ".laz"),
        "ply": (None, ".ply"),
        "e57": (None, ".e57"),
        "xyz": (None, ".xyz"),
    }
    TILED_MODEL_FORMAT_MAP = {
        "cesium": (None, "tileset.json"),
        "tls": (None, ".tls"),
        "slpk": (None, ".slpk"),
        "osgb": (None, ".zip"),
    }
    SHAPES_FORMAT_MAP = {
        "shp": (None, ".shp"),
        "dxf": (None, ".dxf"),
        "geojson": (None, ".geojson"),
        "kml": (None, ".kml"),
    }
    TARGET_TYPE_MAP = {}
    SURFACE_TYPE_MAP = {"arbitrary": 0, "heightfield": 1}
    PRESEL_MODE_MAP = {"estimated": 1, "source": 0, "sequential": 2}


def _norm_cluster_path(p: str | None) -> str:
    """Normalize file path for case-insensitive cluster path matching."""
    if not p:
        return ""
    return p.strip().replace("\\", "/").strip("/").lower()


def _has_dense_points(chunk) -> bool:
    """Helper to safely check if chunk has dense points, resilient against Mock objects in unit tests."""
    pc = getattr(chunk, "point_cloud", None) if chunk is not None else None
    if pc is not None:
        cnt = getattr(pc, "point_count", 0)
        if isinstance(cnt, (int, float)):
            return cnt > 0
    return False


def _has_chunk_asset(chunk: Any, attr: str) -> bool:
    """Return True if chunk.<attr> is populated with a real (non-MagicMock) asset."""
    if chunk is None:
        return False
    val = getattr(chunk, attr, None)
    if val is None or type(val).__module__ == "unittest.mock":
        return False
    return True


def build_cluster_gradual_selection_tasks(
    max_reproj_error: float = 0.50,
    max_uncertainty: float = 15.0,
    pa_thresh: float = 3.0,
    min_rays: int = 2,
) -> list:
    """Builds a sequence of native CleanTiePoints and OptimizeCameras tasks for cluster workers."""
    if Metashape is None:
        return []
    tasks = []
    # Pass 1: Reconstruction Uncertainty
    t1 = Metashape.Tasks.CleanTiePoints()
    t1.criterion = Metashape.TiePoints.Criterion.ReconstructionUncertainty
    t1.threshold = max_uncertainty
    o1 = Metashape.Tasks.OptimizeCameras()
    o1.fit_f = o1.fit_cx = o1.fit_cy = True
    o1.fit_b1 = o1.fit_b2 = False
    o1.fit_k1 = o1.fit_k2 = o1.fit_k3 = True
    o1.fit_k4 = o1.fit_p1 = o1.fit_p2 = False
    o1.adaptive_fitting = False
    tasks.extend([t1, o1])

    # Pass 2: Projection Accuracy
    t2 = Metashape.Tasks.CleanTiePoints()
    t2.criterion = Metashape.TiePoints.Criterion.ProjectionAccuracy
    t2.threshold = pa_thresh
    o2 = Metashape.Tasks.OptimizeCameras()
    o2.fit_f = o2.fit_cx = o2.fit_cy = True
    o2.fit_b1 = o2.fit_b2 = False
    o2.fit_k1 = o2.fit_k2 = o2.fit_k3 = True
    o2.fit_k4 = o2.fit_p1 = o2.fit_p2 = False
    o2.adaptive_fitting = False
    tasks.extend([t2, o2])

    # Pass 3: Reprojection Error
    t3 = Metashape.Tasks.CleanTiePoints()
    t3.criterion = Metashape.TiePoints.Criterion.ReprojectionError
    t3.threshold = max_reproj_error
    o3 = Metashape.Tasks.OptimizeCameras()
    o3.fit_f = o3.fit_cx = o3.fit_cy = True
    o3.fit_b1 = o3.fit_b2 = False
    o3.fit_k1 = o3.fit_k2 = o3.fit_k3 = True
    o3.fit_k4 = False
    o3.fit_p1 = o3.fit_p2 = True
    o3.adaptive_fitting = False
    o3.tiepoint_covariance = True
    tasks.extend([t3, o3])

    # Pass 4: Multi-ray Multiplicity
    t4 = Metashape.Tasks.CleanTiePoints()
    t4.criterion = Metashape.TiePoints.Criterion.ImageCount
    t4.threshold = max(1, min_rays - 1)
    o4 = Metashape.Tasks.OptimizeCameras()
    o4.fit_f = o4.fit_cx = o4.fit_cy = True
    o4.fit_b1 = o4.fit_b2 = False
    o4.fit_k1 = o4.fit_k2 = o4.fit_k3 = True
    o4.fit_k4 = False
    o4.fit_p1 = o4.fit_p2 = True
    o4.adaptive_fitting = False
    o4.tiepoint_covariance = True
    tasks.extend([t4, o4])

    return tasks


def build_cluster_crop_task(crop_method: str = "gps-square", padding: float | None = 0.05):
    """Builds a RunScript task that executes horizontal enclosing rectangle or structure crop on the worker."""
    if Metashape is None:
        return None
    eff_padding = 0.05 if padding is None else float(padding)
    pad_str = f"{eff_padding:.4f}"
    if crop_method == "gps-square":
        code = (
            "import Metashape, math\n"
            "chunk = Metashape.app.document.chunk\n"
            "cmeta = getattr(chunk, 'meta', None)\n"
            "icp_locked = (cmeta is not None and '_autometashape_icp_merged_bounds' in cmeta "
            "and str(cmeta['_autometashape_icp_merged_bounds']).strip() == '1')\n"
            "cams = [c for c in chunk.cameras if c.transform and c.enabled]\n"
            "if not icp_locked and len(cams) >= 2:\n"
            "    tf_scale = getattr(getattr(chunk, 'transform', None), 'scale', None) or 1.0\n"
            "    chunk_scale = float(tf_scale) if (isinstance(tf_scale, (int, float)) "
            "and math.isfinite(tf_scale) and tf_scale > 0.0) else 1.0\n"
            "    dist_floor = 1000.0 / chunk_scale\n"
            "    sigma_eps = 1e-3 / chunk_scale\n"
            "    cam_crs = getattr(chunk, 'camera_crs', None) or getattr(chunk, 'crs', None)\n"
            "    crs_wkt = (getattr(cam_crs, 'wkt', '') or '').strip().upper()\n"
            "    crs_name = (getattr(cam_crs, 'name', '') or '').strip().upper()\n"
            "    is_lin = (not cam_crs or any(k in crs_wkt for k in ('PROJCS', 'PROJCRS', 'PROJECTEDCRS', 'LOCAL_CS', 'ENGCRS', 'ENGINEERINGCRS', 'GEOCCS', 'CS[CARTESIAN', 'CS[\"CARTESIAN')) or any(k in crs_name for k in ('LOCAL', 'PROJECTED', 'UTM')))\n"
            "    skip_null_island = not is_lin\n"
            "    rot = chunk.region.rot\n"
            "    rot_t = rot.t()\n"
            "    valid = [c for c in cams if not (skip_null_island and c.reference and getattr(c.reference, 'enabled', True) and c.reference.location and abs(c.reference.location.x) <= 1e-4 and abs(c.reference.location.y) <= 1e-4)]\n"
            "    if len(valid) < 2: valid = cams\n"
            "    locs = [rot_t * c.center for c in valid]\n"
            "    xs, ys, zs = [p.x for p in locs], [p.y for p in locs], [p.z for p in locs]\n"
            "    sorted_xs, sorted_ys = sorted(xs), sorted(ys)\n"
            "    med_x, med_y = sorted_xs[len(sorted_xs)//2], sorted_ys[len(sorted_ys)//2]\n"
            "    dists = [math.hypot(x - med_x, y - med_y) for x, y in zip(xs, ys)]\n"
            "    med_d = sorted(dists)[len(dists)//2]\n"
            "    devs_d = sorted([abs(d - med_d) for d in dists])\n"
            "    mad_d = devs_d[len(devs_d)//2]\n"
            "    sigma_d = 1.4826 * mad_d\n"
            "    inlier_xs, inlier_ys, inlier_zs = [], [], []\n"
            "    for x, y, z, d in zip(xs, ys, zs, dists):\n"
            "        if sigma_d > sigma_eps and (d - med_d) > max(dist_floor, 5.0 * sigma_d): continue\n"
            "        inlier_xs.append(x); inlier_ys.append(y); inlier_zs.append(z)\n"
            "    if len(inlier_xs) < 2: inlier_xs, inlier_ys, inlier_zs = xs, ys, zs\n"
            "    best_area, best_theta, best_bounds = float('inf'), 0.0, (0.0, 0.0, 0.0, 0.0)\n"
            "    for step in range(180):\n"
            "        theta = math.radians(step * 0.5)\n"
            "        cos_t, sin_t = math.cos(theta), math.sin(theta)\n"
            "        rx = [x * cos_t + y * sin_t for x, y in zip(inlier_xs, inlier_ys)]\n"
            "        ry = [-x * sin_t + y * cos_t for x, y in zip(inlier_xs, inlier_ys)]\n"
            "        min_rx, max_rx = min(rx), max(rx)\n"
            "        min_ry, max_ry = min(ry), max(ry)\n"
            "        area = (max_rx - min_rx) * (max_ry - min_ry)\n"
            "        if area < best_area:\n"
            "            best_area = area; best_theta = theta; best_bounds = (min_rx, max_rx, min_ry, max_ry)\n"
            f"    padding = {pad_str}\n"
            "    min_rx, max_rx, min_ry, max_ry = best_bounds\n"
            "    span_x = max_rx - min_rx\n"
            "    span_y = max_ry - min_ry\n"
            "    raw_pts = chunk.tie_points.points if chunk.tie_points else []\n"
            "    pt_stride = max(1, len(raw_pts) // 50000)\n"
            "    pts = [p for p in raw_pts[::pt_stride] if p.valid]\n"
            "    if pts:\n"
            "        coords = [Metashape.Vector([p.coord.x / p.coord.w, p.coord.y / p.coord.w, "
            "p.coord.z / p.coord.w]) for p in pts if abs(p.coord.w) > 1e-12]\n"
            "        pt_zs = sorted([(rot_t * v).z for v in coords])\n"
            "        if pt_zs:\n"
            "            med_pz = pt_zs[len(pt_zs) // 2]\n"
            "            devs_pz = sorted([abs(z - med_pz) for z in pt_zs])\n"
            "            mad_pz = devs_pz[len(devs_pz) // 2]\n"
            "            sigma_pz = 1.4826 * mad_pz\n"
            "            filtered_pt_zs = [z for z in pt_zs if abs(z - med_pz) <= 4.0 * sigma_pz] "
            "if sigma_pz > sigma_eps else pt_zs\n"
            "            all_zs = inlier_zs + (filtered_pt_zs if filtered_pt_zs else pt_zs)\n"
            "            med_cam_z = sorted(inlier_zs)[len(inlier_zs) // 2]\n"
            "            flight_height = abs(med_cam_z - med_pz)\n"
            "        else:\n"
            "            all_zs = list(inlier_zs)\n"
            "            flight_height = 0.0\n"
            "        min_z, max_z = min(all_zs), max(all_zs)\n"
            "        span_z = max(chunk.region.size.z, (max_z - min_z) * (1.0 + 2.0 * padding))\n"
            "        mid_z = (min_z + max_z) * 0.5\n"
            "    else:\n"
            "        orig_mid_z = (rot_t * chunk.region.center).z\n"
            "        orig_span_z = chunk.region.size.z\n"
            "        all_zs = inlier_zs + [orig_mid_z - 0.5 * orig_span_z, orig_mid_z + 0.5 * orig_span_z]\n"
            "        flight_height = max(0.0, abs((sorted(inlier_zs)[len(inlier_zs) // 2]) - orig_mid_z))\n"
            "        min_z, max_z = min(all_zs), max(all_zs)\n"
            "        span_z = max(orig_span_z, (max_z - min_z) * (1.0 + 2.0 * padding))\n"
            "        mid_z = (min_z + max_z) * 0.5\n"
            "    fov_margin = flight_height * 0.35 if flight_height > sigma_eps else 0.0\n"
            "    margin_x = max(span_x * padding, fov_margin)\n"
            "    margin_y = max(span_y * padding, fov_margin)\n"
            "    min_side = 1.0 / chunk_scale\n"
            "    side_x = max(span_x + 2.0 * margin_x, min_side)\n"
            "    side_y = max(span_y + 2.0 * margin_y, min_side)\n"
            "    span_z = max(span_z, 1e-3 / chunk_scale)\n"
            "    mid_rx = (min_rx + max_rx) * 0.5\n"
            "    mid_ry = (min_ry + max_ry) * 0.5\n"
            "    cos_t, sin_t = math.cos(best_theta), math.sin(best_theta)\n"
            "    mid_x = mid_rx * cos_t - mid_ry * sin_t\n"
            "    mid_y = mid_rx * sin_t + mid_ry * cos_t\n"
            "    Rz = Metashape.Matrix([[cos_t, -sin_t, 0.0], [sin_t, cos_t, 0.0], [0.0, 0.0, 1.0]])\n"
            "    chunk.region.rot = rot * Rz\n"
            "    chunk.region.center = rot * Metashape.Vector([mid_x, mid_y, mid_z])\n"
            "    chunk.region.size = Metashape.Vector([side_x, side_y, span_z])\n"
            "    print(f'  [Worker] Auto-Crop (Option A applied): "
            "Size=({side_x:.1f}m x {side_y:.1f}m x {span_z:.1f}m)')\n"
        )
    elif crop_method == "structure":
        code = (
            "import Metashape, math\n"
            "chunk = Metashape.app.document.chunk\n"
            "cmeta = getattr(chunk, 'meta', None)\n"
            "icp_locked = (cmeta is not None and '_autometashape_icp_merged_bounds' in cmeta "
            "and str(cmeta['_autometashape_icp_merged_bounds']).strip() == '1')\n"
            "raw_pts = chunk.tie_points.points if (not icp_locked and chunk.tie_points) else []\n"
            "pt_stride = max(1, len(raw_pts) // 50000)\n"
            "pts = [p.coord for p in raw_pts[::pt_stride] if p.valid]\n"
            "if len(pts) >= 10:\n"
            "    rot = chunk.region.rot\n"
            "    rot_t = rot.t()\n"
            "    locs = [rot_t * Metashape.Vector([p.x/p.w, p.y/p.w, p.z/p.w]) for p in pts if abs(p.w) > 1e-12]\n"
            "    if len(locs) >= 10:\n"
            "        xs = sorted([p.x for p in locs])\n"
            "        ys = sorted([p.y for p in locs])\n"
            "        zs = sorted([p.z for p in locs])\n"
            "        n = len(locs)\n"
            "        i0, i1 = int(n * 0.05), int(n * 0.95)\n"
            "        min_x, max_x = xs[i0], xs[i1]\n"
            "        min_y, max_y = ys[i0], ys[i1]\n"
            "        min_z, max_z = zs[i0], zs[i1]\n"
            "        tf_scale = getattr(getattr(chunk, 'transform', None), 'scale', None) or 1.0\n"
            "        chunk_scale = float(tf_scale) if (isinstance(tf_scale, (int, float)) "
            "and math.isfinite(tf_scale) and tf_scale > 0.0) else 1.0\n"
            "        min_dim = 1e-3 / chunk_scale\n"
            f"        padding = {pad_str}\n"
            "        dx = max((max_x - min_x) * (1.0 + padding), min_dim)\n"
            "        dy = max((max_y - min_y) * (1.0 + padding), min_dim)\n"
            "        dz = max((max_z - min_z) * (1.0 + padding * 2.0), min_dim)\n"
            "        chunk.region.center = rot * Metashape.Vector([(min_x + max_x)/2.0, (min_y + max_y)/2.0, "
            "(min_z + max_z)/2.0])\n"
            "        chunk.region.size = Metashape.Vector([dx, dy, dz])\n"
            "        print(f'  [Worker] Auto-Crop (Structure applied): Size=({dx:.1f}m, {dy:.1f}m, {dz:.1f}m)')\n"
        )
    else:
        return None

    t_crop = Metashape.Tasks.RunScript()
    t_crop.code = code
    return t_crop


def _make_runscript_network_task(
    code: str,
    args_str: str = "",
    gpu_support: bool = False,
    metashape_mod: Any = None,
) -> Any:
    """Wrap Python source into a ``Metashape.NetworkTask`` (with MagicMock fallback headless)."""
    eff_ms = metashape_mod if metashape_mod is not None else Metashape
    tasks_cls = getattr(eff_ms, "Tasks", None) if eff_ms is not None else None
    if tasks_cls is not None and hasattr(tasks_cls, "RunScript"):
        rs = tasks_cls.RunScript()
        rs.code = code
        if args_str and hasattr(rs, "args"):
            rs.args = args_str
        net_task = rs.toNetworkTask()
        try:
            if hasattr(net_task, "params") and isinstance(net_task.params, dict):
                net_task.params["code"] = code
                if args_str:
                    net_task.params["args"] = args_str
        except Exception:
            pass
        try:
            net_task.gpu_support = bool(gpu_support)
        except Exception:
            pass
        if not isinstance(getattr(net_task, "name", None), str):
            net_task.name = "RunScript"
        return net_task

    from unittest.mock import MagicMock

    net_task = MagicMock()
    net_task.name = "RunScript"
    net_task.gpu_support = bool(gpu_support)
    net_task.code = code
    net_task.args = args_str
    net_task.params = {"code": code}
    if args_str:
        net_task.params["args"] = args_str
    return net_task


def _build_repo_stage_runscript_task(
    stage_fn_name: str,
    payload: dict[str, Any],
    gpu_support: bool = False,
    metashape_mod: Any = None,
) -> Any:
    """Build a lightweight ``RunScript`` NetworkTask invoking ``centralized_stages.<stage_fn_name>``."""
    payload_json = json.dumps(payload, ensure_ascii=False)
    code = f"""import json, os, sys

user_profile = os.environ.get("USERPROFILE") or os.path.expanduser("~")
_repo_candidates = [
    os.environ.get("AUTOMETASHAPE_DIR", "").strip(),
    os.path.join(user_profile, "Documents", "AutoMetashape"),
    os.path.join(user_profile, "AutoMetashape"),
    os.getcwd(),
]
repo_dir = next(
    (c for c in _repo_candidates if c and os.path.isdir(os.path.join(c, "source", "autometashape"))),
    _repo_candidates[1],
)
source_dir = os.path.join(repo_dir, "source")
if not os.path.isdir(source_dir):
    raise FileNotFoundError(f"[Worker] Local AutoMetashape source dir not found: {{source_dir}}")
if source_dir not in sys.path:
    sys.path.insert(0, source_dir)
from autometashape.cluster.centralized_stages import {stage_fn_name}
_payload = json.loads({payload_json!r})
{stage_fn_name}(**_payload)
"""
    return _make_runscript_network_task(code=code, gpu_support=gpu_support, metashape_mod=metashape_mod)


def _enable_subdivide(task: Any) -> Any:
    """Explicitly enable multi-worker subdivision when supported by the Metashape task."""
    if hasattr(task, "subdivide_task"):
        try:
            task.subdivide_task = True
        except Exception:
            pass
    return task


def build_monolithic_runscript_task(
    images_dir: str,
    output_dir: str,
    project_name: str,
    preset: str = "pro",
    align_quality: str = "high",
    keypoint_limit: int | None = None,
    keypoint_limit_per_mpx: int | None = None,
    tiepoint_limit: int | None = None,
    depth_quality: str = "high",
    depth_filtering: str | None = "moderate",
    custom_faces: int | None = 2000000,
    texture_pages: int | None = 16,
    crop_method: str | None = "gps-square",
    texture_format: str = "png",
    ortho_resolution: float | None = 0.05,
    align_photos: bool = True,
    build_depth_maps: bool = True,
    build_mesh: bool = True,
    build_texture: bool = True,
    build_dem: bool | None = False,
    build_orthomosaic: bool | None = True,
    build_point_cloud: bool | None = False,
    export_obj: bool = True,
    export_glb: bool = False,
    export_fbx: bool = False,
    export_ply: bool = False,
    export_dxf: bool = False,
    export_dem: bool = False,
    export_ortho: bool = True,
    export_point_cloud: bool = False,
    point_cloud_format: str = "laz",
    export_tie_points: bool = False,
    export_report: bool = False,
    resume: bool = True,
    guided_matching: bool = True,
    local_scratch: bool = True,
    network_path: str = "",
    status_file: str | None = None,
    surface_type: str | None = None,
    rolling_shutter: bool | None = None,
    filter_tiepoints: bool | None = None,
    build_contours: bool = False,
    contour_interval: float = 1.0,
    contours_format: str = "shp",
    build_tiled_model: bool = False,
    tiled_model_format: str = "cesium",
    tile_size: int = 256,
    classify_ground: bool | None = None,
    classify_points: bool = False,
    remove_lighting: bool = False,
    delighting_color_mode: bool = False,
    calibrate_colors: bool = False,
    detect_markers: bool = False,
    target_type: str = "circular12",
    marker_tolerance: int = 50,
    import_reference: str | None = None,
    smooth_mesh: bool = False,
    smooth_strength: float = 3.0,
    decimate_mesh: int | None = None,
    exclude_folders: list[str] | tuple[str, ...] | str | None = None,
    alignment_hygiene: bool | None = None,
    icp_bridge: bool | None = None,
    adaptive_fitting: bool | None = None,
    filter_stationary_points: bool | None = None,
    reference_preselection_mode: str | None = None,
    min_quality: float | None = None,
    disable_quality_filter: bool = False,
    crop_padding: float | None = None,
    close_holes: bool | None = None,
    fill_holes: bool | None = None,
    ghosting_filter: bool | None = None,
    rebake_texture: bool = False,
    points_spacing: float | None = None,
    filter_point_confidence: int | None = None,
    ortho_cull_faces: bool | None = None,
    report_title: str | None = None,
    scratch_dir: str | None = None,
    min_scratch_free_gb: float | None = None,
    multi_chunk: str | None = None,
    chunk_align_method: str | None = None,
    ground_cell_size: float | None = None,
    ground_max_angle: float | None = None,
    ground_max_distance: float | None = None,
    photo_layout: str | None = None,
    reference_columns: str | None = None,
    reference_delimiter: str | None = None,
    reference_crs: str | None = None,
    reference_skip_rows: int | None = None,
    source_share: str | None = None,
    create_markers: bool = False,
    source_rel: str | None = None,
) -> tuple:
    """Constructs an atomic monolithic Metashape.Tasks.RunScript NetworkTask."""
    if not status_file:
        status_file = os.path.join(output_dir, "_autometashape_status.json")

    # Standard relative entry point on worker local repository
    rel_script = "scripts/metashape_reconstruction.py"
    norm_net = normalize_share_path(network_path) if network_path and network_path.strip() else ""
    norm_src = normalize_share_path(source_share) if source_share and source_share.strip() else ""

    rel_images = (
        relpath_under(images_dir, norm_net, case_insensitive=True) if norm_net else None
    ) or images_dir.replace("\\", "/")
    explicit_src_rel = (
        source_rel.strip().replace("\\", "/") if isinstance(source_rel, str) and source_rel.strip() else None
    )
    rel_source_images = explicit_src_rel or (
        relpath_under(images_dir, norm_src, case_insensitive=True) if norm_src else None
    )
    rel_output = (
        relpath_under(output_dir, norm_net, case_insensitive=True) if norm_net else None
    ) or output_dir.replace("\\", "/")
    rel_status = (
        relpath_under(status_file, norm_net, case_insensitive=True) if norm_net else None
    ) or status_file.replace("\\", "/")

    def _append_flag(args_list: list[str], flag: str, value: Any) -> None:
        val_str = str(value)
        if val_str.startswith("-"):
            args_list.append(f"{flag}={val_str}")
        else:
            args_list.extend([flag, val_str])

    worker_args: list[str] = []
    _append_flag(worker_args, "--images", rel_images)
    _append_flag(worker_args, "--output", rel_output)
    _append_flag(worker_args, "--project-name", project_name)
    _append_flag(worker_args, "--preset", preset)
    _append_flag(worker_args, "--align-quality", align_quality)
    _append_flag(worker_args, "--depth-quality", depth_quality)
    _append_flag(worker_args, "--texture-format", texture_format)
    if ortho_resolution is not None:
        _append_flag(worker_args, "--ortho-resolution", str(ortho_resolution))
    _append_flag(worker_args, "--status-file", rel_status)
    if rel_source_images:
        _append_flag(worker_args, "--source-rel", rel_source_images)

    if depth_filtering is not None:
        worker_args.extend(["--depth-filtering", depth_filtering])
    if custom_faces is not None:
        worker_args.extend(["--faces", str(custom_faces)])
    if texture_pages is not None:
        worker_args.extend(["--texture-pages", str(texture_pages)])
    if crop_method is not None:
        worker_args.extend(["--crop-method", crop_method])
    if keypoint_limit is not None:
        worker_args.extend(["--keypoint-limit", str(keypoint_limit)])
    if keypoint_limit_per_mpx is not None:
        worker_args.extend(["--keypoint-limit-per-mpx", str(keypoint_limit_per_mpx)])
    if tiepoint_limit is not None:
        worker_args.extend(["--tiepoint-limit", str(tiepoint_limit)])
    if surface_type:
        worker_args.extend(["--surface-type", surface_type])
    if rolling_shutter is True:
        worker_args.append("--rolling-shutter")
    elif rolling_shutter is False:
        worker_args.append("--no-rolling-shutter")
    if filter_tiepoints is False:
        worker_args.append("--no-filter-tiepoints")
    if alignment_hygiene is False:
        worker_args.append("--no-alignment-hygiene")
    if icp_bridge is False:
        worker_args.append("--no-icp-bridge")
    if adaptive_fitting is True:
        worker_args.append("--adaptive-fitting")
    elif adaptive_fitting is False:
        worker_args.append("--no-adaptive-fitting")
    if filter_stationary_points is False:
        worker_args.append("--no-filter-stationary")
    if reference_preselection_mode:
        worker_args.extend(["--reference-preselection-mode", reference_preselection_mode])
    if min_quality is not None:
        worker_args.extend(["--min-quality", str(min_quality)])
    if disable_quality_filter:
        worker_args.append("--no-quality-filter")
    if crop_padding is not None:
        worker_args.extend(["--crop-padding", str(crop_padding)])
    if close_holes is True:
        worker_args.append("--close-holes")
    elif close_holes is False:
        worker_args.append("--no-close-holes")
    if fill_holes is False:
        worker_args.append("--no-fill-holes")
    if ghosting_filter is False:
        worker_args.append("--no-ghosting-filter")
    if rebake_texture:
        worker_args.append("--rebake-texture")
    if points_spacing is not None:
        worker_args.extend(["--points-spacing", str(points_spacing)])
    if (
        isinstance(filter_point_confidence, int)
        and not isinstance(filter_point_confidence, bool)
        and filter_point_confidence > 0
    ):
        worker_args.extend(["--filter-point-confidence", str(filter_point_confidence)])
    if ortho_cull_faces is False:
        worker_args.append("--no-ortho-cull-faces")
    if report_title:
        _append_flag(worker_args, "--report-title", report_title)
    if multi_chunk:
        _append_flag(worker_args, "--multi-chunk", multi_chunk)
    if chunk_align_method:
        _append_flag(worker_args, "--chunk-align-method", chunk_align_method)
    if ground_cell_size is not None:
        worker_args.extend(["--ground-cell-size", str(ground_cell_size)])
    if ground_max_angle is not None:
        worker_args.extend(["--ground-max-angle", str(ground_max_angle)])
    if ground_max_distance is not None:
        worker_args.extend(["--ground-max-distance", str(ground_max_distance)])
    if photo_layout:
        _append_flag(worker_args, "--photo-layout", photo_layout)
    if reference_columns:
        _append_flag(worker_args, "--reference-columns", reference_columns)
    if reference_delimiter:
        _append_flag(worker_args, "--reference-delimiter", reference_delimiter)
    if reference_crs:
        _append_flag(worker_args, "--reference-crs", reference_crs)
    if reference_skip_rows is not None and reference_skip_rows > 0:
        worker_args.extend(["--reference-skip-rows", str(reference_skip_rows)])
    if scratch_dir:
        _append_flag(worker_args, "--scratch-dir", scratch_dir)
    if min_scratch_free_gb is not None:
        worker_args.extend(["--min-scratch-free-gb", str(min_scratch_free_gb)])
    if network_path:
        _append_flag(worker_args, "--network-path", network_path)
    if resume:
        worker_args.append("--resume")
    else:
        worker_args.append("--no-resume")

    if local_scratch:
        worker_args.append("--local-scratch-staging")
    else:
        worker_args.append("--no-local-scratch-staging")

    if not align_photos:
        worker_args.append("--no-align-photos")
    if not build_depth_maps:
        worker_args.append("--no-build-depth-maps")
    if not build_mesh:
        worker_args.append("--no-build-mesh")
    if not build_texture:
        worker_args.append("--no-build-texture")
    eff_build_dem = bool(export_dem or build_contours) if build_dem is None else bool(build_dem)
    eff_build_ortho = bool(export_ortho) if build_orthomosaic is None else bool(build_orthomosaic)
    eff_build_pc = (
        bool(
            export_point_cloud
            or classify_ground
            or classify_points
            or (
                isinstance(filter_point_confidence, int)
                and not isinstance(filter_point_confidence, bool)
                and filter_point_confidence > 0
            )
        )
        if build_point_cloud is None
        else bool(build_point_cloud)
    )
    if eff_build_dem:
        worker_args.append("--build-dem")
    else:
        worker_args.append("--no-dem")
    if eff_build_ortho:
        worker_args.append("--ortho")
    else:
        worker_args.append("--no-ortho")
    if eff_build_pc:
        worker_args.append("--build-point-cloud")
    else:
        worker_args.append("--no-point-cloud")
    if not guided_matching:
        worker_args.append("--no-guided-matching")

    if build_contours:
        worker_args.extend(
            [
                "--build-contours",
                "--contour-interval",
                str(contour_interval),
                "--contours-format",
                contours_format,
            ]
        )
    if build_tiled_model:
        worker_args.extend(
            [
                "--build-tiled-model",
                "--tiled-model-format",
                tiled_model_format,
                "--tile-size",
                str(tile_size),
            ]
        )
    if classify_ground:
        worker_args.append("--classify-ground")
    if classify_points:
        worker_args.append("--classify-points")
    if remove_lighting:
        worker_args.append("--remove-lighting")
        if delighting_color_mode:
            worker_args.append("--delighting-color-mode")
    if calibrate_colors:
        worker_args.append("--calibrate-colors")
    if detect_markers:
        worker_args.extend(
            [
                "--detect-markers",
                "--target-type",
                target_type,
                "--marker-tolerance",
                str(marker_tolerance),
            ]
        )
    if import_reference:
        rel_ref = (
            relpath_under(import_reference, norm_net, case_insensitive=True) if norm_net else None
        ) or import_reference.replace("\\", "/")
        _append_flag(worker_args, "--import-reference", rel_ref)
    if create_markers:
        worker_args.append("--create-markers")
    if smooth_mesh:
        worker_args.extend(["--smooth-mesh", "--smooth-strength", str(smooth_strength)])
    if decimate_mesh and decimate_mesh > 0:
        worker_args.extend(["--decimate-mesh", str(decimate_mesh)])

    if export_obj:
        worker_args.append("--export-obj")
    if export_glb:
        worker_args.append("--export-glb")
    if export_fbx:
        worker_args.append("--export-fbx")
    if export_ply:
        worker_args.append("--export-ply")
    if export_dxf:
        worker_args.append("--export-dxf")
    if export_tie_points:
        worker_args.append("--export-tie-points")
    if export_dem:
        worker_args.append("--export-dem")
    if export_ortho:
        worker_args.append("--export-ortho")
    if export_point_cloud:
        worker_args.append("--export-point-cloud")
        worker_args.extend(["--point-cloud-format", point_cloud_format])
    if export_report:
        worker_args.append("--export-report")

    cmd_args = subprocess.list2cmdline(worker_args)
    arg_tokens = repr(worker_args)

    excl_tokens: list[str] = []
    if exclude_folders:
        if isinstance(exclude_folders, str):
            excl_tokens = [tok.strip().lower() for tok in exclude_folders.split(",") if tok.strip()]
        else:
            for item in exclude_folders:
                excl_tokens.extend(tok.strip().lower() for tok in str(item).split(",") if tok.strip())

    if excl_tokens:
        excl_csv = ",".join(excl_tokens)
        exclude_setup_code = f"""os.environ["AUTOMETASHAPE_EXCLUDE_FOLDERS"] = {excl_csv!r}
import inspect as _am_ins
import unicodedata as _am_ud
import autometashape.core.telemetry as _am_tel
if "exclude_folders" not in _am_ins.signature(_am_tel.discover_image_subfolder_groups).parameters:
    _am_orig_disc = getattr(_am_tel, "_orig_discover_image_subfolder_groups", _am_tel.discover_image_subfolder_groups)
    _am_tel._orig_discover_image_subfolder_groups = _am_orig_disc
    def _am_filtered_disc(images_dir, output_dir=None, **_extra):
        _res = _am_orig_disc(images_dir, output_dir=output_dir)
        _raw = _am_ud.normalize("NFC", os.environ.get("AUTOMETASHAPE_EXCLUDE_FOLDERS", ""))
        _pats = tuple(p.strip().lower() for p in _raw.split(",") if p.strip())
        if not _pats:
            return _res
        _out = {{}}
        _skipped_imgs = 0
        for _g, _paths in _res.items():
            if any(p in _am_ud.normalize("NFC", _g).lower() for p in _pats):
                _skipped_imgs += len(_paths)
                continue
            _kept = []
            for _fp in _paths:
                try:
                    _rel_dir = os.path.relpath(os.path.dirname(_fp), images_dir).replace("\\\\", "/")
                except Exception:
                    _rel_dir = os.path.dirname(_fp).replace("\\\\", "/")
                _segs = [_am_ud.normalize("NFC", s).lower() for s in _rel_dir.split("/") if s and s != "."]
                if any(any(p in seg for p in _pats) for seg in _segs):
                    _skipped_imgs += 1
                    continue
                _kept.append(_fp)
            if _kept:
                _out[_g] = _kept
        if _skipped_imgs:
            print(f"  [Ingest Filter] Excluded {{_skipped_imgs}} image(s) matching {{list(_pats)}}.", flush=True)
        return _out
    _am_tel.discover_image_subfolder_groups = _am_filtered_disc
    if "autometashape.core.pipeline" in sys.modules:
        sys.modules["autometashape.core.pipeline"].discover_image_subfolder_groups = _am_filtered_disc
"""
    else:
        exclude_setup_code = 'os.environ.pop("AUTOMETASHAPE_EXCLUDE_FOLDERS", None)\n'

    bootstrap_code = f"""import os, runpy, sys

user_profile = os.environ.get("USERPROFILE") or os.path.expanduser("~")
_repo_candidates = [
    os.environ.get("AUTOMETASHAPE_DIR", "").strip(),
    os.path.join(user_profile, "Documents", "AutoMetashape"),
    os.path.join(user_profile, "AutoMetashape"),
    os.getcwd(),
]
repo_dir = next((c for c in _repo_candidates if c and os.path.isfile(os.path.join(c, "scripts", "metashape_reconstruction.py"))), _repo_candidates[1])
script_path = os.path.join(repo_dir, "scripts", "metashape_reconstruction.py")
source_dir = os.path.join(repo_dir, "source")
if not os.path.isfile(script_path):
    raise FileNotFoundError(f"[Worker] Local AutoMetashape script not found: {{script_path}}")
if source_dir not in sys.path:
    sys.path.insert(0, source_dir)
_am_prev_excl = os.environ.get("AUTOMETASHAPE_EXCLUDE_FOLDERS")
{exclude_setup_code}sys.argv = [script_path] + {arg_tokens}
try:
    runpy.run_path(script_path, run_name="__main__")
finally:
    if _am_prev_excl is None:
        os.environ.pop("AUTOMETASHAPE_EXCLUDE_FOLDERS", None)
    else:
        os.environ["AUTOMETASHAPE_EXCLUDE_FOLDERS"] = _am_prev_excl
"""

    net_task = _make_runscript_network_task(code=bootstrap_code, args_str=cmd_args, gpu_support=True)
    return net_task, rel_script, status_file


def build_unified_cluster_pipeline_tasks(
    chunk,
    output_dir: str,
    project_name: str,
    align_photos: bool = True,
    align_quality: str = "high",
    reference_preselection_mode: str = "estimated",
    keypoint_limit: int = 50000,
    keypoint_limit_per_mpx: int = 2000,
    tiepoint_limit: int = 40000,
    filter_stationary_points: bool = True,
    guided_matching: bool = True,
    adaptive_fitting: bool = False,
    filter_tiepoints: bool = True,
    crop_method: str = "gps-square",
    crop_padding: float = 0.05,
    build_depth_maps: bool = True,
    depth_quality: str = "high",
    depth_filtering: str = "moderate",
    build_point_cloud: bool = False,
    points_spacing: float = 0.02,
    build_mesh: bool = True,
    surface_type: str = "arbitrary",
    custom_faces: int = None,
    build_texture: bool = True,
    texture_pages: int = None,
    fill_holes: bool = True,
    ghosting_filter: bool = True,
    build_dem: bool = False,
    build_orthomosaic: bool = False,
    ortho_resolution: float = 0.05,
    ortho_cull_faces: bool = True,
    build_tiled_model: bool = False,
    tile_size: int = 256,
    tiled_model_format: str = "cesium",
    export_glb: bool = False,
    export_obj: bool = False,
    export_fbx: bool = False,
    export_ply: bool = False,
    export_dxf: bool = False,
    export_tie_points: bool = False,
    export_dem: bool = False,
    export_ortho: bool = False,
    export_point_cloud: bool = False,
    point_cloud_format: str = "laz",
    export_report: bool = False,
    report_title: str = None,
    texture_format: str = "png",
    network_path: str = "",
    export_path_fn=None,
    fallback_utm_epsg: int | None = None,
    post_align_task: Any = None,
    fallback_lonlat: tuple[float, float] | None = None,
    georef_out: dict[str, Any] | None = None,
    metashape_mod: Any = None,
    classify_ground: bool = False,
    ground_cell_size: float | None = None,
    ground_max_angle: float | None = None,
    ground_max_distance: float | None = None,
    classify_points: bool = False,
    close_holes: bool = False,
    smooth_mesh: bool = False,
    smooth_strength: float = 3.0,
    decimate_mesh: int | None = None,
    calibrate_colors: bool = False,
    remove_lighting: bool = False,
    delighting_color_mode: bool = False,
    build_contours: bool = False,
    contour_interval: float = 1.0,
    contours_format: str = "shp",
    pre_align_tasks: list[Any] | None = None,
    pre_align_stages: list[tuple[str, str, str]] | None = None,
    point_cloud_filter_task: Any = None,
    skip_exports: set[str] | None = None,
) -> tuple[list, list[tuple[str, str, str]]]:
    """Assembles the complete sequence of photogrammetry pipeline tasks into a single unified batch."""
    eff_ms = metashape_mod if metashape_mod is not None else Metashape
    if eff_ms is None:
        return [], []

    from autometashape.core.crs_utils import (
        build_export_format_maps,
        build_format_model_georef,
        crs_vertical_unit_to_meters,
        describe_model_georef,
        is_georeferenced_crs,
        select_metric_projection,
        select_model_target_crs,
        select_point_cloud_export_crs,
    )

    tasks = []
    stage_info = []
    eff_skip_exports = set(skip_exports or ())
    eff_pc_map, eff_tm_map, eff_sh_map = build_export_format_maps(eff_ms)

    def get_exp_path(f: str) -> str:
        if export_path_fn:
            return export_path_fn(f)
        return os.path.abspath(f).replace("\\", "/")

    # 1. Feature Matching & Camera Alignment
    if align_photos:
        if pre_align_tasks:
            for idx_pa, pa_task in enumerate(pre_align_tasks):
                tasks.append(pa_task)
                st_entry = (
                    pre_align_stages[idx_pa]
                    if (pre_align_stages and idx_pa < len(pre_align_stages))
                    else ("AnalyzeImages", "ingest", "Evaluating Photo Sharpness Quality")
                )
                stage_info.append(st_entry)

        align_downscale = ALIGN_DOWNSCALE_MAP.get((align_quality or "high").lower(), 1)
        presel_mode_enum = PRESEL_MODE_MAP.get(
            (reference_preselection_mode or "estimated").lower(),
            eff_ms.ReferencePreselectionMode.ReferencePreselectionEstimated,
        )

        t_match = eff_ms.Tasks.MatchPhotos()
        _enable_subdivide(t_match)
        t_match.downscale = align_downscale
        t_match.generic_preselection = True
        t_match.reference_preselection = True
        t_match.reference_preselection_mode = presel_mode_enum
        t_match.keypoint_limit = keypoint_limit or 50000
        t_match.keypoint_limit_per_mpx = keypoint_limit_per_mpx or 2000
        t_match.tiepoint_limit = tiepoint_limit or 40000
        t_match.mask_tiepoints = False
        t_match.filter_stationary_points = filter_stationary_points
        t_match.guided_matching = guided_matching
        tasks.append(t_match)
        stage_info.append(("MatchPhotos", "match", "GPU Feature Matching"))

        t_align = eff_ms.Tasks.AlignCameras()
        _enable_subdivide(t_align)
        t_align.adaptive_fitting = adaptive_fitting
        tasks.append(t_align)
        stage_info.append(("AlignCameras", "align", "Camera Alignment & Bundle Adjustment"))

        if post_align_task is not None:
            tasks.append(post_align_task)
            stage_info.append(
                ("RunScript", "align", "Post-Alignment Hygiene, ICP Bridge, Gradual Selection & Auto-Crop")
            )
        elif filter_tiepoints:
            clean_tasks = build_cluster_gradual_selection_tasks()
            for ct in clean_tasks:
                tasks.append(ct)
                t_type = "CleanTiePoints" if hasattr(ct, "criterion") else "OptimizeCameras"
                stage_info.append((t_type, "align", "Gradual Selection Tie-Point Cleaning & Camera Optimization"))

    # Auto-Crop Bounding Box
    if align_photos and post_align_task is None and crop_method in ("gps-square", "structure"):
        t_crop = build_cluster_crop_task(crop_method, padding=crop_padding)
        if t_crop:
            tasks.append(t_crop)
            stage_info.append(("RunScript", "align", f"Auto-Crop Bounding Box ({crop_method})"))

    # 2. Multi-View Stereo Depth Maps
    if build_depth_maps:
        eff_depth_quality = depth_quality or "high"
        depth_downscale = DEPTH_DOWNSCALE_MAP.get(eff_depth_quality.lower(), 2)
        filter_mode_arg = DEPTH_FILTER_MAP.get(
            (depth_filtering or "moderate").lower(), eff_ms.FilterMode.ModerateFiltering
        )
        t_d = eff_ms.Tasks.BuildDepthMaps()
        _enable_subdivide(t_d)
        t_d.downscale = depth_downscale
        t_d.filter_mode = filter_mode_arg
        t_d.reuse_depth = False
        tasks.append(t_d)
        stage_info.append(("BuildDepthMaps", "depth", f"GPU MVS Depth Maps ({eff_depth_quality.capitalize()})"))

    has_pc_asset = build_point_cloud or _has_dense_points(chunk)
    has_model_asset = build_mesh or _has_chunk_asset(chunk, "model")
    tasks_ns = getattr(eff_ms, "Tasks", None)

    # 3. Dense Point Cloud & Classification
    if build_point_cloud:
        t_p = eff_ms.Tasks.BuildPointCloud()
        _enable_subdivide(t_p)
        t_p.source_data = eff_ms.DataSource.DepthMapsData
        t_p.point_colors = True
        t_p.point_confidence = True
        t_p.uniform_sampling = True
        t_p.points_spacing = points_spacing or 0.02
        t_p.keep_depth = True
        tasks.append(t_p)
        stage_info.append(("BuildPointCloud", "point_cloud", "Generating Dense Point Cloud"))

    if has_pc_asset:
        if point_cloud_filter_task is not None:
            tasks.append(point_cloud_filter_task)
            stage_info.append(("RunScript", "point_cloud", "Pruning Low-Confidence Dense Points"))
        cg_cls = getattr(tasks_ns, "ClassifyGroundPoints", None) if tasks_ns is not None else None
        if classify_ground and cg_cls is not None:
            t_cg = cg_cls()
            t_cg.cell_size = float(ground_cell_size if ground_cell_size is not None else 12.0)
            t_cg.max_angle = float(ground_max_angle if ground_max_angle is not None else 28.0)
            t_cg.max_distance = float(ground_max_distance if ground_max_distance is not None else 0.3)
            tasks.append(t_cg)
            stage_info.append(("ClassifyGroundPoints", "point_cloud", "Classifying Bare-Earth Ground Points"))
        cp_cls = getattr(tasks_ns, "ClassifyPoints", None) if tasks_ns is not None else None
        if classify_points and cp_cls is not None:
            t_cp = cp_cls()
            _enable_subdivide(t_cp)
            tasks.append(t_cp)
            stage_info.append(("ClassifyPoints", "point_cloud", "Classifying Dense Point Cloud Classes"))

    # 4. Surface Mesh Model & Post-Processing
    if build_mesh:
        surf_enum = SURFACE_TYPE_MAP.get((surface_type or "arbitrary").lower(), eff_ms.SurfaceType.Arbitrary)
        if custom_faces and custom_faces > 0:
            face_count_arg = eff_ms.FaceCount.CustomFaceCount
            face_count_custom_arg = custom_faces
        else:
            face_count_arg = eff_ms.FaceCount.MediumFaceCount
            face_count_custom_arg = 200000

        t_m = eff_ms.Tasks.BuildModel()
        _enable_subdivide(t_m)
        t_m.surface_type = surf_enum
        t_m.source_data = eff_ms.DataSource.DepthMapsData
        t_m.interpolation = eff_ms.Interpolation.EnabledInterpolation
        t_m.face_count = face_count_arg
        t_m.face_count_custom = face_count_custom_arg
        t_m.vertex_colors = True
        t_m.vertex_confidence = True
        t_m.replace_asset = True
        tasks.append(t_m)
        stage_info.append(("BuildModel", "mesh", f"Surface Meshing ({face_count_custom_arg:,} faces)"))

    if has_model_asset:
        ch_cls = getattr(tasks_ns, "CloseHoles", None) if tasks_ns is not None else None
        if close_holes and ch_cls is not None:
            t_ch = ch_cls()
            t_ch.level = 30
            tasks.append(t_ch)
            stage_info.append(("CloseHoles", "mesh", "Closing Planar Holes on Surface Mesh"))
        sm_cls = getattr(tasks_ns, "SmoothModel", None) if tasks_ns is not None else None
        if smooth_mesh and sm_cls is not None:
            t_sm = sm_cls()
            t_sm.strength = float(smooth_strength or 3.0)
            t_sm.fix_borders = True
            t_sm.preserve_edges = True
            t_sm.replace_asset = True
            tasks.append(t_sm)
            stage_info.append(("SmoothModel", "mesh", "Smoothing Surface Mesh Geometry"))
        dm_cls = getattr(tasks_ns, "DecimateModel", None) if tasks_ns is not None else None
        if decimate_mesh and int(decimate_mesh) > 0 and dm_cls is not None:
            t_dc = dm_cls()
            t_dc.face_count = int(decimate_mesh)
            t_dc.replace_asset = True
            tasks.append(t_dc)
            stage_info.append(("DecimateModel", "mesh", f"Decimating Surface Mesh ({int(decimate_mesh):,} faces)"))

    # 5. Texture Atlas Parameterization, Mosaic Blending & Radiometry
    if build_texture:
        cc_cls = getattr(tasks_ns, "CalibrateColors", None) if tasks_ns is not None else None
        if calibrate_colors and cc_cls is not None:
            t_cc = cc_cls()
            t_cc.source_data = eff_ms.DataSource.ModelData
            t_cc.white_balance = True
            tasks.append(t_cc)
            stage_info.append(("CalibrateColors", "texture", "Calibrating Camera White Balance & Exposure"))

        eff_pages = texture_pages or 16

        t_uv = eff_ms.Tasks.BuildUV()
        t_uv.mapping_mode = eff_ms.MappingMode.GenericMapping
        t_uv.page_count = eff_pages
        t_uv.texture_size = 8192
        tasks.append(t_uv)
        stage_info.append(("BuildUV", "texture", f"Texture UV Parameterization ({eff_pages} pages)"))

        t_tex = eff_ms.Tasks.BuildTexture()
        t_tex.blending_mode = eff_ms.BlendingMode.MosaicBlending
        t_tex.texture_size = 8192
        t_tex.fill_holes = fill_holes
        t_tex.ghosting_filter = ghosting_filter
        tasks.append(t_tex)
        stage_info.append(("BuildTexture", "texture", f"Baking {eff_pages}x 8K Texture Atlas"))

    if has_model_asset:
        rl_cls = getattr(tasks_ns, "RemoveLighting", None) if tasks_ns is not None else None
        if remove_lighting and rl_cls is not None:
            t_rl = rl_cls()
            t_rl.color_mode = bool(delighting_color_mode)
            tasks.append(t_rl)
            stage_info.append(("RemoveLighting", "texture", "Delighting Texture Atlas"))

    # Geodesy / Projection Setup for DEM, Ortho, Tiled Model & Export
    stub_chunk = False
    if chunk is not None and fallback_utm_epsg is not None:
        stub_cams = getattr(chunk, "cameras", None)
        try:
            stub_chunk = stub_cams is not None and len(stub_cams) == 0
        except TypeError:
            stub_chunk = False

    dem_proj, dem_crs, _ = select_metric_projection(
        chunk,
        asset_label="DEM",
        metashape_mod=eff_ms,
        preserve_vertical=True,
        fallback_utm_epsg=fallback_utm_epsg,
        stub_chunk=stub_chunk,
        require_aligned_cameras=False,
    )
    proj, target_crs, ortho_is_metric = select_metric_projection(
        chunk,
        asset_label="Orthomosaic",
        metashape_mod=eff_ms,
        preserve_vertical=False,
        fallback_utm_epsg=fallback_utm_epsg,
        stub_chunk=stub_chunk,
        require_aligned_cameras=False,
    )
    eff_ortho_res = float(ortho_resolution) if (ortho_resolution and ortho_resolution > 0 and ortho_is_metric) else 0.0
    pc_export_crs = select_point_cloud_export_crs(
        chunk,
        asset_label="Point Cloud",
        metashape_mod=eff_ms,
        fallback_utm_epsg=fallback_utm_epsg,
        stub_chunk=stub_chunk,
    )
    model_crs = select_model_target_crs(
        chunk,
        metashape_mod=eff_ms,
        fallback_utm_epsg=fallback_utm_epsg,
        stub_chunk=stub_chunk,
        require_aligned_cameras=False,
    )

    # 6. LOD 3D Tiled Model
    if build_tiled_model:
        t_tl = eff_ms.Tasks.BuildTiledModel()
        _enable_subdivide(t_tl)
        t_tl.tile_size = tile_size or 256
        t_tl.source_data = eff_ms.DataSource.DepthMapsData
        t_tl.replace_asset = True
        tasks.append(t_tl)
        stage_info.append(("BuildTiledModel", "tiled_model", f"Building 3D Tiled Model ({tile_size}px tiles)"))

    has_tiled_asset = build_tiled_model or _has_chunk_asset(chunk, "tiled_model")
    if (build_tiled_model or (has_tiled_asset and tiled_model_format)) and "tiled_model" not in eff_skip_exports:
        if build_tiled_model:
            tiled_fmt_key = (tiled_model_format or "cesium").lower()
            default_tm = eff_tm_map.get("cesium", (None, "tileset.json"))
            tiled_fmt, tiled_ext = eff_tm_map.get(tiled_fmt_key, default_tm)
            if tiled_ext == "tileset.json":
                tiled_dir = os.path.join(output_dir, f"{project_name}_tiled_model")
                os.makedirs(tiled_dir, exist_ok=True)
                tiled_out = os.path.join(tiled_dir, "tileset.json")
            else:
                tiled_out = os.path.join(output_dir, f"{project_name}_tiled_model{tiled_ext}")
            t_etl = eff_ms.Tasks.ExportTiledModel()
            t_etl.format = tiled_fmt
            if tiled_fmt_key == "cesium" and (
                is_georeferenced_crs(getattr(chunk, "crs", None)) or is_georeferenced_crs(target_crs)
            ):
                try:
                    t_etl.crs = eff_ms.CoordinateSystem("EPSG::4326")
                except Exception:
                    pass
            t_etl.path = get_exp_path(tiled_out)
            tasks.append(t_etl)
            stage_info.append(
                ("ExportTiledModel", "export", f"Exporting 3D Tiled Model ({(tiled_model_format or 'cesium').upper()})")
            )

    text_model_georef = build_format_model_georef(
        chunk, model_crs, "obj", fallback_lonlat=fallback_lonlat, metashape_mod=eff_ms
    )
    shifted_model_georef = build_format_model_georef(
        chunk, model_crs, "glb", fallback_lonlat=fallback_lonlat, metashape_mod=eff_ms
    )

    def _apply_georef(task: Any, georef_kw: dict[str, Any], with_xml: bool) -> Any:
        if georef_kw.get("crs") is not None:
            task.crs = georef_kw["crs"]
            if georef_kw.get("shift") is not None:
                task.shift = georef_kw["shift"]
            if with_xml and hasattr(task, "save_metadata_xml"):
                task.save_metadata_xml = True
        return task

    # 7. Digital Elevation Model (DEM) & Contours
    if build_dem:
        if has_pc_asset:
            dem_source = eff_ms.DataSource.PointCloudData
        elif build_depth_maps or _has_chunk_asset(chunk, "depth_maps"):
            dem_source = eff_ms.DataSource.DepthMapsData
        elif has_model_asset:
            dem_source = eff_ms.DataSource.ModelData
        else:
            dem_source = eff_ms.DataSource.DepthMapsData
        t_dm = eff_ms.Tasks.BuildDem()
        _enable_subdivide(t_dm)
        t_dm.source_data = dem_source
        t_dm.interpolation = eff_ms.Interpolation.EnabledInterpolation
        t_dm.replace_asset = True
        if dem_crs:
            t_dm.projection = dem_proj
        tasks.append(t_dm)
        stage_info.append(("BuildDem", "dem", "Building Digital Elevation Model (DEM/DSM)"))

    has_dem_asset = build_dem or _has_chunk_asset(chunk, "elevation")
    if build_contours and has_dem_asset and "contours" not in eff_skip_exports:
        bc_cls = getattr(tasks_ns, "BuildContours", None) if tasks_ns is not None else None
        es_cls = getattr(tasks_ns, "ExportShapes", None) if tasks_ns is not None else None
        if bc_cls is not None and es_cls is not None:
            vert_crs = dem_crs or (getattr(chunk, "crs", None) if chunk is not None else None)
            vert_unit_m = crs_vertical_unit_to_meters(vert_crs)
            eff_c_int = float(contour_interval or 1.0)
            interval_crs = (eff_c_int / vert_unit_m) if (vert_unit_m > 0.0 and eff_c_int > 0.0) else eff_c_int
            t_bc = bc_cls()
            t_bc.source_data = eff_ms.DataSource.ElevationData
            t_bc.interval = interval_crs
            t_bc.prevent_intersections = True
            tasks.append(t_bc)
            stage_info.append(("BuildContours", "dem", f"Generating Topographic Contours ({eff_c_int}m interval)"))

            default_sh = eff_sh_map.get("shp", (None, ".shp"))
            sh_fmt, sh_ext = eff_sh_map.get((contours_format or "shp").lower(), default_sh)
            cnt_out = os.path.join(output_dir, f"{project_name}_contours{sh_ext}")
            t_es = es_cls()
            t_es.format = sh_fmt
            t_es.save_polylines = True
            t_es.save_elevation = True
            t_es.save_attributes = True
            t_es.path = get_exp_path(cnt_out)
            tasks.append(t_es)
            stage_info.append(
                ("ExportShapes", "export", f"Exporting Contour Shapes ({(contours_format or 'shp').upper()})")
            )

    # 8. True Orthomosaic
    if build_orthomosaic:
        t_om = eff_ms.Tasks.BuildOrthomosaic()
        _enable_subdivide(t_om)
        t_om.surface_data = eff_ms.DataSource.ElevationData if has_dem_asset else eff_ms.DataSource.ModelData
        t_om.replace_asset = True
        t_om.blending_mode = eff_ms.BlendingMode.MosaicBlending
        t_om.fill_holes = fill_holes
        t_om.ghosting_filter = ghosting_filter
        t_om.cull_faces = ortho_cull_faces
        if target_crs:
            t_om.projection = proj
        if eff_ortho_res > 0:
            t_om.resolution = eff_ortho_res
        tasks.append(t_om)
        stage_info.append(("BuildOrthomosaic", "ortho", "Generating Orthomosaic"))

    # 9. Deliverables Export
    glb_out = os.path.join(output_dir, f"{project_name}.glb")
    obj_out = os.path.join(output_dir, f"{project_name}.obj")
    fbx_out = os.path.join(output_dir, f"{project_name}.fbx")
    ply_out = os.path.join(output_dir, f"{project_name}_mesh.ply")
    dxf_out = os.path.join(output_dir, f"{project_name}.dxf")
    dem_out = os.path.join(output_dir, f"{project_name}_dem.tif")
    ortho_out = os.path.join(output_dir, f"{project_name}_orthomosaic.tif")
    rep_out = os.path.join(output_dir, f"{project_name}_report.pdf")

    tex_fmt = texture_format if texture_format else "png"
    fmt_lower = tex_fmt.lower()
    if fmt_lower in ("tiff", "tif"):
        tex_image_fmt = eff_ms.ImageFormat.ImageFormatTIFF
    elif fmt_lower in ("jpg", "jpeg"):
        tex_image_fmt = eff_ms.ImageFormat.ImageFormatJPEG
    else:
        tex_image_fmt = eff_ms.ImageFormat.ImageFormatPNG

    has_tex_asset = build_texture or (
        (not build_mesh) and _has_chunk_asset(chunk, "model") and bool(getattr(chunk.model, "textures", None))
    )
    has_ortho_asset = build_orthomosaic or _has_chunk_asset(chunk, "orthomosaic")
    exported_model_fmts: list[str] = []

    if export_obj and has_model_asset and "obj" not in eff_skip_exports:
        t_obj = _apply_georef(eff_ms.Tasks.ExportModel(), text_model_georef, with_xml=True)
        t_obj.format = eff_ms.ModelFormat.ModelFormatOBJ
        t_obj.texture_format = tex_image_fmt
        t_obj.save_texture = has_tex_asset
        t_obj.save_normals = True
        t_obj.save_colors = not has_tex_asset
        t_obj.path = get_exp_path(obj_out)
        tasks.append(t_obj)
        stage_info.append(("ExportModel", "export", f"Exporting Wavefront OBJ + {fmt_lower.upper()} Atlas"))
        exported_model_fmts.append("obj")

    if export_glb and has_model_asset and "glb" not in eff_skip_exports:
        t_glb = _apply_georef(eff_ms.Tasks.ExportModel(), shifted_model_georef, with_xml=False)
        t_glb.format = eff_ms.ModelFormat.ModelFormatGLTF
        t_glb.save_texture = has_tex_asset
        t_glb.embed_texture = has_tex_asset
        t_glb.save_normals = True
        t_glb.save_colors = True
        t_glb.path = get_exp_path(glb_out)
        tasks.append(t_glb)
        stage_info.append(("ExportModel", "export", "Exporting Binary glTF (.glb)"))
        exported_model_fmts.append("glb")

    if export_fbx and has_model_asset and "fbx" not in eff_skip_exports:
        t_fbx = _apply_georef(eff_ms.Tasks.ExportModel(), shifted_model_georef, with_xml=False)
        t_fbx.format = eff_ms.ModelFormat.ModelFormatFBX
        t_fbx.save_texture = has_tex_asset
        t_fbx.save_normals = True
        t_fbx.save_colors = True
        t_fbx.path = get_exp_path(fbx_out)
        tasks.append(t_fbx)
        stage_info.append(("ExportModel", "export", "Exporting Autodesk FBX"))
        exported_model_fmts.append("fbx")

    if export_ply and has_model_asset and "ply" not in eff_skip_exports:
        t_ply = _apply_georef(eff_ms.Tasks.ExportModel(), text_model_georef, with_xml=True)
        t_ply.format = eff_ms.ModelFormat.ModelFormatPLY
        t_ply.save_normals = True
        t_ply.save_colors = True
        t_ply.path = get_exp_path(ply_out)
        tasks.append(t_ply)
        stage_info.append(("ExportModel", "export", "Exporting Stanford PLY Mesh"))
        exported_model_fmts.append("ply")

    if export_dxf and has_model_asset and "dxf" not in eff_skip_exports:
        t_dxf = _apply_georef(eff_ms.Tasks.ExportModel(), text_model_georef, with_xml=True)
        t_dxf.format = eff_ms.ModelFormat.ModelFormatDXF
        t_dxf.save_normals = True
        t_dxf.path = get_exp_path(dxf_out)
        tasks.append(t_dxf)
        stage_info.append(("ExportModel", "export", "Exporting AutoCAD DXF Mesh"))
        exported_model_fmts.append("dxf")

    if georef_out is not None and exported_model_fmts:
        base_g = text_model_georef or shifted_model_georef
        if base_g.get("crs") is not None:
            georef_out.update(
                describe_model_georef(
                    base_g,
                    shifted_georef=shifted_model_georef if shifted_model_georef.get("crs") is not None else None,
                    exported_formats=exported_model_fmts,
                )
            )

    if export_tie_points and "tie_points" not in eff_skip_exports:
        tp_out = os.path.join(output_dir, f"{project_name}_tie_points.ply")
        t_tp = eff_ms.Tasks.ExportPointCloud()
        _enable_subdivide(t_tp)
        t_tp.format = eff_ms.PointCloudFormat.PointCloudFormatPLY
        t_tp.source_data = eff_ms.DataSource.TiePointsData
        if pc_export_crs is not None:
            t_tp.crs = pc_export_crs
        t_tp.path = get_exp_path(tp_out)
        tasks.append(t_tp)
        stage_info.append(("ExportPointCloud", "export", "Exporting Sparse Tie Points (PLY)"))

    if export_dem and has_dem_asset and "dem" not in eff_skip_exports:
        t_dem = eff_ms.Tasks.ExportRaster()
        t_dem.source_data = eff_ms.DataSource.ElevationData
        t_dem.image_format = eff_ms.ImageFormat.ImageFormatTIFF
        comp = eff_ms.ImageCompression()
        comp.tiff_compression = eff_ms.ImageCompression.TiffCompression.TiffCompressionLZW
        comp.tiff_big = True
        t_dem.image_compression = comp
        t_dem.save_world = True
        if dem_crs:
            t_dem.projection = dem_proj
        t_dem.path = get_exp_path(dem_out)
        tasks.append(t_dem)
        stage_info.append(("ExportRaster", "export", "Exporting GeoTIFF Elevation Model (DEM)"))

    if export_ortho and has_ortho_asset and "ortho" not in eff_skip_exports:
        t_ortho = eff_ms.Tasks.ExportRaster()
        t_ortho.source_data = eff_ms.DataSource.OrthomosaicData
        t_ortho.image_format = eff_ms.ImageFormat.ImageFormatTIFF
        comp = eff_ms.ImageCompression()
        comp.tiff_compression = eff_ms.ImageCompression.TiffCompression.TiffCompressionLZW
        comp.tiff_big = True
        t_ortho.image_compression = comp
        t_ortho.save_world = True
        t_ortho.save_alpha = True
        if target_crs:
            t_ortho.projection = proj
        if eff_ortho_res > 0:
            t_ortho.resolution = eff_ortho_res
        t_ortho.path = get_exp_path(ortho_out)
        tasks.append(t_ortho)
        stage_info.append(("ExportRaster", "export", "Exporting GeoTIFF Orthomosaic"))

    if export_point_cloud and has_pc_asset and "point_cloud" not in eff_skip_exports:
        pc_format_ext = point_cloud_format.lower() if point_cloud_format else "laz"
        default_pc = eff_pc_map.get("laz", (None, ".laz"))
        pc_fmt, pc_ext = eff_pc_map.get(pc_format_ext, default_pc)
        pc_out = os.path.join(output_dir, f"{project_name}_point_cloud{pc_ext}")
        t_pc = eff_ms.Tasks.ExportPointCloud()
        _enable_subdivide(t_pc)
        t_pc.format = pc_fmt
        t_pc.source_data = eff_ms.DataSource.PointCloudData
        t_pc.save_point_color = True
        t_pc.save_point_normal = True
        t_pc.save_point_confidence = True
        t_pc.save_point_classification = True
        if pc_export_crs is not None:
            t_pc.crs = pc_export_crs
        t_pc.path = get_exp_path(pc_out)
        tasks.append(t_pc)
        stage_info.append(("ExportPointCloud", "export", f"Exporting Dense Point Cloud ({pc_format_ext.upper()})"))

    if export_report and "report" not in eff_skip_exports:
        t_rep = eff_ms.Tasks.ExportReport()
        t_rep.title = report_title or "AutoMetashape Processing & Calibration Report"
        t_rep.path = get_exp_path(rep_out)
        tasks.append(t_rep)
        stage_info.append(("ExportReport", "export", "Exporting Calibration & Quality PDF Report"))

    return tasks, stage_info


def _validate_centralized_multi_chunk(multi_chunk: Any) -> None:
    """Reject multi-chunk mode in centralized execution since tasks target a single chunk key."""
    mc_norm = str(multi_chunk or "disable").strip().lower()
    if mc_norm not in ("", "none", "disable", "false", "0"):
        raise ValueError(
            f"Centralized multi-worker mode does not support --multi-chunk={multi_chunk!r} "
            "(disable multi-chunk splitting or use independent worker mode)."
        )


def build_centralized_cluster_batch_tasks(
    chunk: Any,
    images_dir: str,
    output_dir: str,
    project_name: str,
    rel_psx: str,
    network_path: str = "",
    source_share: str = "",
    source_rel: str = "",
    preset: str = "pro",
    align_quality: str = "high",
    reference_preselection_mode: str = "estimated",
    keypoint_limit: int | None = None,
    keypoint_limit_per_mpx: int | None = None,
    tiepoint_limit: int | None = None,
    filter_stationary_points: bool = True,
    guided_matching: bool = True,
    adaptive_fitting: bool = False,
    filter_tiepoints: bool = True,
    alignment_hygiene: bool = True,
    icp_bridge: bool = True,
    rolling_shutter: bool | None = None,
    min_quality: float = 0.5,
    disable_quality_filter: bool = False,
    crop_method: str | None = None,
    crop_padding: float = 0.05,
    build_depth_maps: bool = True,
    depth_quality: str = "high",
    depth_filtering: str | None = None,
    build_point_cloud: bool | None = None,
    points_spacing: float = 0.02,
    build_mesh: bool = True,
    surface_type: str = "arbitrary",
    custom_faces: int | None = None,
    build_texture: bool = True,
    texture_pages: int | None = None,
    fill_holes: bool = True,
    ghosting_filter: bool = True,
    build_dem: bool | None = None,
    build_orthomosaic: bool | None = None,
    ortho_resolution: float | None = 0.05,
    ortho_cull_faces: bool = True,
    build_tiled_model: bool = False,
    tile_size: int = 256,
    tiled_model_format: str = "cesium",
    export_obj: bool = True,
    export_glb: bool = False,
    export_fbx: bool = False,
    export_ply: bool = False,
    export_dxf: bool = False,
    export_tie_points: bool = False,
    export_dem: bool = False,
    export_ortho: bool = True,
    export_point_cloud: bool = False,
    point_cloud_format: str = "laz",
    export_report: bool = False,
    report_title: str | None = None,
    texture_format: str = "png",
    exclude_folders: str = "",
    status_file: str | None = None,
    needs_ingest: bool = True,
    needs_match_align: bool = True,
    needs_post_align: bool = True,
    survey_physics: dict[str, Any] | None = None,
    pro_plan: dict[str, Any] | None = None,
    metashape_mod: Any = None,
    multi_chunk: str = "disable",
    crs: str = "",
    photo_layout: str = "auto",
    detect_markers: bool = False,
    target_type: str = "circular12",
    marker_tolerance: int = 50,
    import_reference: str = "",
    reference_columns: str = "",
    reference_delimiter: str = "",
    reference_skip_rows: int = 0,
    reference_crs: str = "",
    create_markers: bool = False,
    filter_point_confidence: int | None = None,
    classify_ground: bool = False,
    ground_cell_size: float | None = None,
    ground_max_angle: float | None = None,
    ground_max_distance: float | None = None,
    classify_points: bool = False,
    close_holes: bool = False,
    smooth_mesh: bool = False,
    smooth_strength: float = 3.0,
    decimate_mesh: int | None = None,
    calibrate_colors: bool = False,
    remove_lighting: bool = False,
    delighting_color_mode: bool = False,
    rebake_texture: bool = False,
    build_contours: bool = False,
    contour_interval: float = 1.0,
    contours_format: str = "shp",
    skip_exports: set[str] | None = None,
    **_extra: Any,
) -> tuple[list, list[tuple[str, str, str]], str]:
    """Assemble a complete multi-worker subdivided centralized ``Metashape.NetworkTask`` chain.

    Combines worker-side ``RunScript`` hygiene/ICP/status stages with subdivided native Metashape
    ``NetworkTask`` steps so all cluster workers cooperate on compute stages and automatically
    overlap queued batches during single-node texturing/export steps.
    """
    _validate_centralized_multi_chunk(multi_chunk)
    eff_ms = metashape_mod if metashape_mod is not None else Metashape
    eff_status = status_file or os.path.join(output_dir, "_autometashape_status.json")
    if eff_ms is None:
        return [], [], eff_status

    from autometashape.core.crs_utils import is_georeferenced_crs

    rolling_shutter_explicit = rolling_shutter is not None
    eff_physics = survey_physics
    eff_plan = pro_plan
    chunk_has_georef = chunk is not None and is_georeferenced_crs(getattr(chunk, "crs", None))
    if eff_physics is None and (not chunk_has_georef) and images_dir and os.path.isdir(images_dir):
        try:
            from autometashape.core.telemetry import analyze_survey_physics

            eff_physics = (
                analyze_survey_physics(
                    images_dir,
                    output_dir=output_dir,
                    exclude_folders=exclude_folders,
                    include_radiometry=False,
                    include_overlap=False,
                )
                if exclude_folders
                else analyze_survey_physics(
                    images_dir,
                    output_dir=output_dir,
                    include_radiometry=False,
                    include_overlap=False,
                )
            )
        except Exception:
            pass
    if (preset or "pro").lower() in ("pro", "building") and eff_plan is None and isinstance(eff_physics, dict):
        try:
            from autometashape.core.telemetry import derive_pro_photogrammetry_plan

            eff_plan = derive_pro_photogrammetry_plan(eff_physics)
        except Exception:
            pass

    plan_dict = eff_plan if isinstance(eff_plan, dict) else {}
    eff_kp = keypoint_limit if keypoint_limit is not None else int(plan_dict.get("keypoint_limit", 50000))
    eff_kp_mpx = (
        keypoint_limit_per_mpx
        if keypoint_limit_per_mpx is not None
        else int(plan_dict.get("keypoint_limit_per_mpx", 2000))
    )
    eff_tp = tiepoint_limit if tiepoint_limit is not None else int(plan_dict.get("tiepoint_limit", 40000))
    eff_ortho_res = (
        float(ortho_resolution) if ortho_resolution is not None else float(plan_dict.get("ortho_resolution", 0.05))
    )
    eff_depth_filter = (
        depth_filtering if depth_filtering is not None else str(plan_dict.get("depth_filtering", "moderate"))
    )
    eff_surface_type = (
        "heightfield"
        if surface_type == "arbitrary" and plan_dict.get("surface_type") == "heightfield"
        else surface_type
    )
    eff_rs = bool(rolling_shutter) if rolling_shutter_explicit else bool(plan_dict.get("rolling_shutter", True))
    eff_crop = crop_method if crop_method is not None else str(plan_dict.get("crop_method", "gps-square"))
    eff_faces = custom_faces if custom_faces is not None else int(plan_dict.get("custom_faces", 2000000))
    eff_pages = texture_pages if texture_pages is not None else int(plan_dict.get("texture_pages", 16))
    eff_build_dem = bool(export_dem or build_contours) if build_dem is None else bool(build_dem or build_contours)
    if build_orthomosaic is not None:
        eff_build_ortho = bool(build_orthomosaic)
    elif "build_orthomosaic" in plan_dict:
        eff_build_ortho = bool(plan_dict["build_orthomosaic"])
    else:
        eff_build_ortho = bool(export_ortho)
    eff_pc_extra = bool(classify_ground or classify_points or (filter_point_confidence and filter_point_confidence > 0))
    eff_build_pc = bool(export_point_cloud or eff_pc_extra) if build_point_cloud is None else bool(build_point_cloud)

    fallback_utm_epsg = None
    if isinstance(eff_physics, dict) and eff_physics.get("utm_epsg") is not None:
        try:
            fallback_utm_epsg = int(eff_physics["utm_epsg"])
        except (TypeError, ValueError):
            fallback_utm_epsg = None

    fallback_lonlat: tuple[float, float] | None = None
    if isinstance(eff_physics, dict):
        try:
            ph_lon, ph_lat = eff_physics.get("median_lon"), eff_physics.get("median_lat")
            if ph_lon is not None and ph_lat is not None:
                fallback_lonlat = (float(ph_lon), float(ph_lat))
        except (TypeError, ValueError):
            fallback_lonlat = None
    model_georef_info: dict[str, Any] = {}

    raw_key = getattr(chunk, "key", 0) if chunk is not None else 0
    target_chunk_key = int(raw_key) if isinstance(raw_key, int) and not isinstance(raw_key, bool) else 0

    norm_net = normalize_share_path(network_path) if network_path and network_path.strip() else ""
    norm_src = normalize_share_path(source_share) if source_share and source_share.strip() else ""
    rel_images = (relpath_under(images_dir, norm_net, case_insensitive=True) if norm_net else None) or ""
    rel_output = (relpath_under(output_dir, norm_net, case_insensitive=True) if norm_net else None) or ""
    rel_status = (relpath_under(eff_status, norm_net, case_insensitive=True) if norm_net else None) or ""
    rel_reference = (
        relpath_under(import_reference, norm_net, case_insensitive=True) if (norm_net and import_reference) else None
    ) or ""
    explicit_src_rel = (
        source_rel.strip().replace("\\", "/") if isinstance(source_rel, str) and source_rel.strip() else ""
    )
    eff_source_rel = explicit_src_rel or (
        (relpath_under(images_dir, norm_src, case_insensitive=True) if norm_src else None) or ""
    )
    align_downscale = ALIGN_DOWNSCALE_MAP.get((align_quality or "high").lower(), 1)

    common_payload: dict[str, Any] = {
        "images_dir": images_dir,
        "rel_images": rel_images,
        "rel_psx": rel_psx,
        "output_dir": output_dir,
        "rel_output": rel_output,
        "network_path": network_path,
        "status_file": eff_status,
        "rel_status": rel_status,
        "target_chunk_key": target_chunk_key,
        "source_rel": eff_source_rel,
    }

    tasks_ns_c = getattr(eff_ms, "Tasks", None)
    has_analyze_task = tasks_ns_c is not None and hasattr(tasks_ns_c, "AnalyzeImages")
    use_native_analyze = bool(
        needs_ingest
        and needs_match_align
        and (not disable_quality_filter)
        and float(min_quality or 0.0) > 0.0
        and has_analyze_task
    )

    ingest_rs = None
    pre_align_tasks: list[Any] | None = None
    pre_align_stages: list[tuple[str, str, str]] | None = None
    if needs_ingest:
        ingest_payload = {
            **common_payload,
            "exclude_folders": exclude_folders,
            "min_quality": min_quality,
            "disable_quality_filter": disable_quality_filter,
            "defer_quality_filter": use_native_analyze,
            "rolling_shutter": eff_rs,
            "rolling_shutter_explicit": rolling_shutter_explicit,
            "alignment_hygiene": alignment_hygiene,
            "crs": crs,
            "photo_layout": photo_layout,
            "detect_markers": detect_markers,
            "target_type": target_type,
            "marker_tolerance": marker_tolerance,
            "import_reference": import_reference,
            "rel_reference": rel_reference,
            "reference_columns": reference_columns,
            "reference_delimiter": reference_delimiter,
            "reference_skip_rows": reference_skip_rows,
            "reference_crs": reference_crs,
            "create_markers": create_markers,
        }
        ingest_rs = _build_repo_stage_runscript_task(
            "run_centralized_ingest_stage",
            ingest_payload,
            gpu_support=False,
            metashape_mod=eff_ms,
        )
        if use_native_analyze:
            t_ai = tasks_ns_c.AnalyzeImages()
            qf_rs = _build_repo_stage_runscript_task(
                "run_centralized_quality_filter_stage",
                {**common_payload, "min_quality": min_quality},
                gpu_support=False,
                metashape_mod=eff_ms,
            )
            pre_align_tasks = [t_ai, qf_rs]
            pre_align_stages = [
                ("AnalyzeImages", "ingest", "Evaluating Photo Sharpness Quality"),
                ("RunScript", "ingest", "Applying Sharpness Quality Cutoff"),
            ]

    pc_filter_rs = None
    if filter_point_confidence is not None and int(filter_point_confidence) > 0:
        pc_filter_rs = _build_repo_stage_runscript_task(
            "run_centralized_point_cloud_filter_stage",
            {**common_payload, "min_confidence": int(filter_point_confidence)},
            gpu_support=False,
            metashape_mod=eff_ms,
        )

    post_align_rs = None
    if needs_post_align:
        post_align_payload = {
            **common_payload,
            "align_downscale": align_downscale,
            "keypoint_limit": eff_kp,
            "keypoint_limit_per_mpx": eff_kp_mpx,
            "tiepoint_limit": eff_tp,
            "filter_stationary_points": filter_stationary_points,
            "guided_matching": guided_matching,
            "adaptive_fitting": adaptive_fitting,
            "rolling_shutter": eff_rs,
            "rolling_shutter_explicit": rolling_shutter_explicit,
            "alignment_hygiene": alignment_hygiene,
            "icp_bridge": icp_bridge,
            "filter_tiepoints": filter_tiepoints,
            "crop_method": eff_crop,
            "crop_padding": crop_padding,
        }
        post_align_rs = _build_repo_stage_runscript_task(
            "run_centralized_post_align_stage",
            post_align_payload,
            gpu_support=True,
            metashape_mod=eff_ms,
        )

    def _export_path_fn(raw_file: str) -> str:
        raw_s = raw_file.strip()
        if raw_s.startswith(("\\\\", "//")):
            return "//" + raw_s.replace("\\", "/").lstrip("/")
        return os.path.abspath(raw_s).replace("\\", "/")

    raw_pipe_tasks, pipe_stages = build_unified_cluster_pipeline_tasks(
        chunk=chunk,
        output_dir=output_dir,
        project_name=project_name,
        align_photos=needs_match_align,
        align_quality=align_quality,
        reference_preselection_mode=reference_preselection_mode,
        keypoint_limit=eff_kp,
        keypoint_limit_per_mpx=eff_kp_mpx,
        tiepoint_limit=eff_tp,
        filter_stationary_points=filter_stationary_points,
        guided_matching=guided_matching,
        adaptive_fitting=adaptive_fitting,
        filter_tiepoints=filter_tiepoints,
        crop_method=eff_crop,
        crop_padding=crop_padding,
        build_depth_maps=build_depth_maps,
        depth_quality=depth_quality,
        depth_filtering=eff_depth_filter,
        build_point_cloud=eff_build_pc,
        points_spacing=points_spacing,
        build_mesh=build_mesh,
        surface_type=eff_surface_type,
        custom_faces=eff_faces,
        build_texture=build_texture or bool(rebake_texture),
        texture_pages=eff_pages,
        fill_holes=fill_holes,
        ghosting_filter=ghosting_filter,
        build_dem=eff_build_dem,
        build_orthomosaic=eff_build_ortho,
        ortho_resolution=eff_ortho_res,
        ortho_cull_faces=ortho_cull_faces,
        build_tiled_model=build_tiled_model,
        tile_size=tile_size,
        tiled_model_format=tiled_model_format,
        export_glb=export_glb,
        export_obj=export_obj,
        export_fbx=export_fbx,
        export_ply=export_ply,
        export_dxf=export_dxf,
        export_tie_points=export_tie_points,
        export_dem=export_dem,
        export_ortho=export_ortho,
        export_point_cloud=export_point_cloud,
        point_cloud_format=point_cloud_format,
        export_report=export_report,
        report_title=report_title,
        texture_format=texture_format,
        network_path=network_path,
        export_path_fn=_export_path_fn,
        fallback_utm_epsg=fallback_utm_epsg,
        post_align_task=(post_align_rs if needs_match_align else None),
        fallback_lonlat=fallback_lonlat,
        georef_out=model_georef_info,
        metashape_mod=eff_ms,
        classify_ground=classify_ground,
        ground_cell_size=ground_cell_size,
        ground_max_angle=ground_max_angle,
        ground_max_distance=ground_max_distance,
        classify_points=classify_points,
        close_holes=close_holes,
        smooth_mesh=smooth_mesh,
        smooth_strength=smooth_strength,
        decimate_mesh=decimate_mesh,
        calibrate_colors=calibrate_colors,
        remove_lighting=remove_lighting,
        delighting_color_mode=delighting_color_mode,
        build_contours=build_contours,
        contour_interval=contour_interval,
        contours_format=contours_format,
        pre_align_tasks=pre_align_tasks,
        pre_align_stages=pre_align_stages,
        point_cloud_filter_task=pc_filter_rs,
        skip_exports=skip_exports,
    )

    if not needs_match_align and post_align_rs is not None:
        raw_pipe_tasks = [post_align_rs] + list(raw_pipe_tasks)
        pipe_stages = [
            ("RunScript", "align", "Post-Alignment Hygiene, ICP Bridge, Gradual Selection & Auto-Crop")
        ] + list(pipe_stages)

    combined_raw: list[Any] = []
    combined_stages: list[tuple[str, str, str]] = []
    if ingest_rs is not None:
        combined_raw.append(ingest_rs)
        combined_stages.append(("RunScript", "ingest", "Ingesting & Normalizing Shared Survey Images"))
    combined_raw.extend(raw_pipe_tasks)
    combined_stages.extend(pipe_stages)

    if not combined_raw:
        return [], [], eff_status

    exported_fmts_list = (
        list(model_georef_info["formats"].keys()) if isinstance(model_georef_info.get("formats"), dict) else None
    )
    finalize_rs = _build_repo_stage_runscript_task(
        "run_centralized_finalize_stage",
        {
            "status_file": eff_status,
            "rel_status": rel_status,
            "network_path": network_path,
            "rel_psx": rel_psx,
            "output_dir": output_dir,
            "rel_output": rel_output,
            "project_name": project_name,
            "model_georef": model_georef_info,
            "exported_formats": exported_fmts_list,
        },
        gpu_support=False,
        metashape_mod=eff_ms,
    )
    combined_raw.append(finalize_rs)
    combined_stages.append(("RunScript", "complete", "Finalizing Cluster Status Telemetry"))

    # Capture original export paths prior to toNetworkTask(chunk) so we can guarantee
    # exact cluster-relative POSIX params["path"] even under UNC alias mismatches.
    raw_paths = [
        getattr(t, "path", None) if not isinstance(getattr(t, "path", None), dict) else None for t in combined_raw
    ]
    net_tasks: list[Any] = []

    app_settings = getattr(getattr(eff_ms, "app", None), "settings", None)
    has_np_setting = bool(norm_net and app_settings is not None and hasattr(app_settings, "network_path"))
    prev_np = getattr(app_settings, "network_path", None) if has_np_setting else None
    try:
        if has_np_setting:
            app_settings.network_path = norm_net
        for raw_t, raw_out_path in zip(combined_raw, raw_paths):
            if hasattr(raw_t, "toNetworkTask"):
                nt = raw_t.toNetworkTask(chunk) if chunk is not None else raw_t.toNetworkTask()
            else:
                nt = raw_t
            if norm_net and isinstance(raw_out_path, str) and raw_out_path.strip():
                rel_exp = relpath_under(raw_out_path, norm_net, case_insensitive=True)
                if rel_exp and hasattr(nt, "params") and isinstance(nt.params, dict):
                    nt.params["path"] = rel_exp
            net_tasks.append(nt)
    finally:
        if has_np_setting:
            try:
                app_settings.network_path = prev_np
            except Exception:
                pass

    return net_tasks, combined_stages, eff_status


def materialize_and_build_centralized_batch_tasks(
    psx_path: str,
    images_dir: str,
    output_dir: str,
    project_name: str,
    rel_psx: str,
    network_path: str = "",
    source_share: str = "",
    source_rel: str = "",
    resume: bool = False,
    preset: str = "pro",
    texture_pages: int | None = None,
    build_depth_maps: bool = True,
    build_point_cloud: bool | None = None,
    build_mesh: bool = True,
    build_texture: bool = True,
    build_dem: bool | None = None,
    build_orthomosaic: bool | None = None,
    build_tiled_model: bool = False,
    tiled_model_format: str = "cesium",
    export_obj: bool = True,
    export_glb: bool = False,
    export_fbx: bool = False,
    export_ply: bool = False,
    export_dxf: bool = False,
    export_tie_points: bool = False,
    export_dem: bool = False,
    export_ortho: bool = True,
    export_point_cloud: bool = False,
    point_cloud_format: str = "laz",
    export_report: bool = False,
    align_photos: bool = True,
    metashape_mod: Any = None,
    **kwargs: Any,
) -> tuple[list, list[tuple[str, str, str]], str]:
    """Materialize stub or inspect checkpoint ``.psx``, build centralized tasks, and clear lock."""
    _validate_centralized_multi_chunk(kwargs.get("multi_chunk", "disable"))
    eff_ms = metashape_mod if metashape_mod is not None else Metashape
    eff_status = kwargs.get("status_file") or os.path.join(output_dir, "_autometashape_status.json")
    if eff_ms is None:
        raise RuntimeError("Metashape Python module is not loaded. Must run via metashape.exe -r.")

    import shutil

    from autometashape.cluster.staging import get_psx_files_dir
    from autometashape.core.crs_utils import build_export_format_maps
    from autometashape.core.pipeline import (
        _get_chunk_meta,
        _get_model_texture_page_count,
        _has_complete_depth_maps,
        _has_valid_mesh,
        resolve_checkpoint_chunk,
    )

    def _chunk_op_done(ch_obj: Any, flag_key: str) -> bool:
        return _get_chunk_meta(ch_obj, flag_key) == "1"

    def _materialize_fresh_psx(active_doc: Any) -> tuple[Any, Any]:
        files_dir = get_psx_files_dir(psx_path)
        if os.path.isdir(files_dir):
            shutil.rmtree(files_dir, ignore_errors=True)
        if os.path.isfile(psx_path):
            try:
                os.remove(psx_path)
            except OSError:
                pass
        fresh_chunk = active_doc.addChunk()
        fresh_chunk.label = "Production_Reconstruction"
        print(f"  [MATERIALIZE] Saving centralized project stub to shared disk: {psx_path}...", flush=True)
        active_doc.save(psx_path)
        if not os.path.isfile(psx_path):
            raise IOError(
                f"[FATAL ERROR] Project file was not created on disk: {psx_path}. "
                "Aborting dispatch to protect workers from missing-file crashes."
            )
        chunks_list = list(getattr(active_doc, "chunks", None) or [])
        live = getattr(active_doc, "chunk", None) or (chunks_list[0] if chunks_list else fresh_chunk)
        return active_doc, live

    doc = eff_ms.Document()
    try:
        needs_ingest = True
        needs_match_align = bool(align_photos)
        needs_post_align = bool(align_photos)
        u_depth = bool(build_depth_maps)
        req_pc_post = bool(
            kwargs.get("classify_ground")
            or kwargs.get("classify_points")
            or (kwargs.get("filter_point_confidence") and int(kwargs["filter_point_confidence"]) > 0)
        )
        eff_req_pc = bool(export_point_cloud or req_pc_post) if build_point_cloud is None else bool(build_point_cloud)
        u_pc = build_point_cloud
        u_mesh = bool(build_mesh)
        u_tex = bool(build_texture or kwargs.get("rebake_texture"))
        u_tiled = bool(build_tiled_model)
        eff_req_dem = (
            bool(export_dem or kwargs.get("build_contours"))
            if build_dem is None
            else bool(build_dem or kwargs.get("build_contours"))
        )
        u_dem = build_dem
        u_ortho = build_orthomosaic
        skip_exports: set[str] = set()

        opened_valid_resume = False
        if resume and os.path.isfile(psx_path):
            print(f"\n[CHECKPOINT] Verifying existing centralized project archive: {psx_path}...", flush=True)
            try:
                try:
                    doc.open(psx_path, read_only=True, ignore_lock=True)
                except TypeError:
                    doc.open(psx_path)
                chunks_all = list(getattr(doc, "chunks", None) or [])
                orphan_icp = [c for c in chunks_all if str(getattr(c, "label", "") or "").startswith("_ICP_")]
                if orphan_icp and hasattr(doc, "remove"):
                    try:
                        doc.remove(orphan_icp)
                        chunks_all = list(getattr(doc, "chunks", None) or [])
                    except Exception:
                        pass
                live_chunk, aligned_count, can_resume = resolve_checkpoint_chunk(doc)
                if live_chunk is None:
                    if not chunks_all:
                        try:
                            doc.clear()
                        except Exception:
                            pass
                        doc = eff_ms.Document()
                        doc, live_chunk = _materialize_fresh_psx(doc)
                        can_resume = False
                        aligned_count = 0
                    else:
                        live_chunk = getattr(doc, "chunk", None) or chunks_all[0]
                opened_valid_resume = True
            except Exception as exc_open:
                print(
                    f"  [Resume Guard] Failed to open existing centralized archive '{psx_path}' ({exc_open}); "
                    "re-initializing cleanly.",
                    flush=True,
                )
                try:
                    doc.clear()
                except Exception:
                    pass
                doc = eff_ms.Document()
                doc, live_chunk = _materialize_fresh_psx(doc)
                can_resume = False
                aligned_count = 0

            if opened_valid_resume:
                print(
                    f"[OK] Checkpoint verified with {len(getattr(doc, 'chunks', []) or [])} chunk(s), "
                    f"{aligned_count} aligned cameras.",
                    flush=True,
                )
            cams = list(getattr(live_chunk, "cameras", None) or [])
            ingest_done = _chunk_op_done(live_chunk, "_autometashape_ingest_finalized")
            needs_ingest = len(cams) == 0 or (not can_resume and not ingest_done)
            if can_resume:
                needs_match_align = False
                align_fin = _chunk_op_done(live_chunk, "_autometashape_alignment_finalized")
                needs_post_align = not align_fin
                has_depth, _ = _has_complete_depth_maps(live_chunk)
                has_pc = _has_dense_points(live_chunk)
                has_mesh = _has_valid_mesh(live_chunk)
                target_pages = texture_pages if texture_pages is not None else 16
                baked_pages = _get_model_texture_page_count(getattr(live_chunk, "model", None))
                has_tex = has_mesh and (baked_pages == target_pages) and not bool(kwargs.get("rebake_texture"))
                has_dem_asset = getattr(live_chunk, "elevation", None) is not None
                has_ortho_asset = getattr(live_chunk, "orthomosaic", None) is not None
                has_tiled_asset = getattr(live_chunk, "tiled_model", None) is not None

                u_depth = bool(build_depth_maps) and not has_depth
                u_pc = bool(eff_req_pc and not has_pc)
                u_mesh = bool(build_mesh) and not has_mesh
                u_tex = (
                    bool(build_texture or kwargs.get("rebake_texture"))
                    and (bool(build_mesh) or has_mesh)
                    and not has_tex
                )
                u_tiled = bool(build_tiled_model) and not has_tiled_asset
                u_dem = bool(eff_req_dem and not has_dem_asset)
                if build_orthomosaic is not None:
                    u_ortho = bool(build_orthomosaic) and not has_ortho_asset
                elif has_ortho_asset:
                    u_ortho = False

                pending_mesh_post = bool(
                    (kwargs.get("close_holes") and not _chunk_op_done(live_chunk, "_autometashape_done_close_holes"))
                    or (kwargs.get("smooth_mesh") and not _chunk_op_done(live_chunk, "_autometashape_done_smooth_mesh"))
                    or (
                        kwargs.get("decimate_mesh")
                        and int(kwargs["decimate_mesh"]) > 0
                        and not _chunk_op_done(live_chunk, "_autometashape_done_decimate_mesh")
                    )
                    or (
                        kwargs.get("remove_lighting")
                        and not _chunk_op_done(live_chunk, "_autometashape_done_remove_lighting")
                    )
                )
                pending_pc_post = bool(
                    (
                        kwargs.get("filter_point_confidence")
                        and int(kwargs["filter_point_confidence"]) > 0
                        and not _chunk_op_done(live_chunk, "_autometashape_done_pc_conf")
                    )
                    or (
                        kwargs.get("classify_ground")
                        and not _chunk_op_done(live_chunk, "_autometashape_done_classify_ground")
                    )
                    or (
                        kwargs.get("classify_points")
                        and not _chunk_op_done(live_chunk, "_autometashape_done_classify_points")
                    )
                )

                # Skip re-exporting deliverables already verified intact when their source assets are unchanged
                if output_dir and os.path.isdir(output_dir):
                    try:
                        from autometashape.core.verification import (
                            verify_geotiff,
                            verify_glb_model,
                            verify_obj_model,
                            verify_pdf_report,
                            verify_point_cloud,
                            verify_tiled_model,
                        )

                        if has_mesh and (not u_mesh) and (not u_tex) and (not pending_mesh_post):
                            if export_obj and verify_obj_model(os.path.join(output_dir, f"{project_name}.obj"))[0]:
                                skip_exports.add("obj")
                            if export_glb and verify_glb_model(os.path.join(output_dir, f"{project_name}.glb"))[0]:
                                skip_exports.add("glb")
                            for fk, fname in (
                                ("fbx", f"{project_name}.fbx") if export_fbx else ("", ""),
                                ("ply", f"{project_name}_mesh.ply") if export_ply else ("", ""),
                                ("dxf", f"{project_name}.dxf") if export_dxf else ("", ""),
                            ):
                                if fk:
                                    fp = os.path.join(output_dir, fname)
                                    if os.path.isfile(fp) and os.path.getsize(fp) > 0:
                                        skip_exports.add(fk)
                        if export_dem and has_dem_asset and (not u_dem):
                            if verify_geotiff(
                                os.path.join(output_dir, f"{project_name}_dem.tif"), require_spatial=False
                            )[0]:
                                skip_exports.add("dem")
                        if export_ortho and has_ortho_asset and (not u_ortho):
                            if verify_geotiff(
                                os.path.join(output_dir, f"{project_name}_orthomosaic.tif"), require_spatial=False
                            )[0]:
                                skip_exports.add("ortho")
                        if export_point_cloud and has_pc and (not u_pc) and (not pending_pc_post):
                            eff_pc_map, _, _ = build_export_format_maps(eff_ms)
                            _, pc_ext_v = eff_pc_map.get(
                                (point_cloud_format or "laz").lower(), eff_pc_map.get("laz", (None, ".laz"))
                            )
                            if verify_point_cloud(os.path.join(output_dir, f"{project_name}_point_cloud{pc_ext_v}"))[0]:
                                skip_exports.add("point_cloud")
                        if build_tiled_model and has_tiled_asset and (not u_tiled):
                            _, eff_tm_map, _ = build_export_format_maps(eff_ms)
                            _, tm_ext_v = eff_tm_map.get(
                                (tiled_model_format or "cesium").lower(),
                                eff_tm_map.get("cesium", (None, "tileset.json")),
                            )
                            tm_path_v = (
                                os.path.join(output_dir, f"{project_name}_tiled_model", "tileset.json")
                                if tm_ext_v == "tileset.json"
                                else os.path.join(output_dir, f"{project_name}_tiled_model{tm_ext_v}")
                            )
                            if verify_tiled_model(tm_path_v)[0]:
                                skip_exports.add("tiled_model")
                        if export_report and (not needs_match_align) and (not u_depth) and (not u_mesh) and (not u_tex):
                            if verify_pdf_report(os.path.join(output_dir, f"{project_name}_report.pdf"))[0]:
                                skip_exports.add("report")
                    except Exception:
                        pass
        else:
            doc, live_chunk = _materialize_fresh_psx(doc)

        return build_centralized_cluster_batch_tasks(
            chunk=live_chunk,
            images_dir=images_dir,
            output_dir=output_dir,
            project_name=project_name,
            rel_psx=rel_psx,
            network_path=network_path,
            source_share=source_share,
            source_rel=source_rel,
            preset=preset,
            texture_pages=texture_pages,
            build_depth_maps=u_depth,
            build_point_cloud=u_pc,
            build_mesh=u_mesh,
            build_texture=u_tex,
            build_dem=u_dem,
            build_orthomosaic=u_ortho,
            build_tiled_model=u_tiled,
            tiled_model_format=tiled_model_format,
            export_obj=export_obj,
            export_glb=export_glb,
            export_fbx=export_fbx,
            export_ply=export_ply,
            export_dxf=export_dxf,
            export_tie_points=export_tie_points,
            export_dem=export_dem,
            export_ortho=export_ortho,
            export_point_cloud=export_point_cloud,
            point_cloud_format=point_cloud_format,
            export_report=export_report,
            needs_ingest=needs_ingest,
            needs_match_align=needs_match_align,
            needs_post_align=needs_post_align,
            metashape_mod=eff_ms,
            skip_exports=skip_exports,
            **kwargs,
        )
    finally:
        if hasattr(doc, "clear"):
            try:
                doc.clear()
            except Exception:
                pass
    return [], [], eff_status


CLUSTER_TICKETS_REL_DIR = ".cluster/tickets"


def _slugify_ticket_name(project_name: str) -> str:
    """Convert a project name into an ASCII filesystem-safe slug for hidden cluster tickets."""
    import unicodedata

    normalized = unicodedata.normalize("NFKD", str(project_name or "project").strip())
    cleaned = "".join(ch if (ch.isascii() and (ch.isalnum() or ch in ("-", "_"))) else "_" for ch in normalized)
    return (cleaned.strip("_") or "project")[:80]


def resolve_batch_canonical_path(batch_path: str | None, shared_root: str = "") -> str:
    """Resolve a cluster batch path to its canonical project path (unwrapping hidden ``.cluster/tickets/``)."""
    raw = str(batch_path or "").strip()
    if not raw:
        return ""
    norm = raw.replace("\\", "/")
    low = norm.lower()
    if (low.startswith(f"{CLUSTER_TICKETS_REL_DIR}/") or f"/{CLUSTER_TICKETS_REL_DIR}/" in low) and shared_root:
        stem = os.path.splitext(os.path.basename(norm))[0]
        rel_dir = os.path.dirname(norm.lstrip("/"))
        meta_candidates = [os.path.join(shared_root, CLUSTER_TICKETS_REL_DIR, f"{stem}.ticket.json")]
        if rel_dir:
            meta_candidates.insert(0, os.path.join(shared_root, rel_dir, f"{stem}.ticket.json"))
        for meta_p in meta_candidates:
            if os.path.isfile(meta_p):
                try:
                    with open(meta_p, "r", encoding="utf-8") as mf:
                        meta = json.load(mf)
                    canon = str(meta.get("canonical_rel_psx") or "").strip()
                    if canon:
                        return canon
                    rel_out = str(meta.get("rel_output_dir") or "").replace("\\", "/").strip("/")
                    pname = str(meta.get("project_name") or "").strip()
                    if rel_out and pname:
                        return f"{rel_out}/{pname}.psx"
                except Exception:
                    pass
    return raw


def cleanup_stale_dispatch_tickets(
    shared_root: str,
    max_age_hours: float = 168.0,
    protected_paths: set[str] | None = None,
) -> int:
    """Prune old unreferenced ephemeral ticket files under ``<shared_root>/.cluster/tickets/``."""
    if not shared_root:
        return 0
    tickets_dir = os.path.join(shared_root, ".cluster", "tickets")
    if not os.path.isdir(tickets_dir):
        return 0
    protected_stems: set[str] = set()
    for p in protected_paths or set():
        base = os.path.basename(str(p or "").replace("\\", "/"))
        if base:
            protected_stems.add(os.path.splitext(base)[0].lower())
    cutoff = time.time() - max(0.0, max_age_hours) * 3600.0
    removed = 0
    try:
        import shutil

        grouped: dict[str, list[str]] = {}
        for entry in os.listdir(tickets_dir):
            stem = entry[:-12] if entry.lower().endswith(".ticket.json") else os.path.splitext(entry)[0]
            if stem.lower() in protected_stems:
                continue
            grouped.setdefault(stem.lower(), []).append(os.path.join(tickets_dir, entry))

        for _stem_l, paths in grouped.items():
            try:
                newest_mtime = max(os.path.getmtime(p) for p in paths)
            except OSError:
                continue
            if newest_mtime > cutoff:
                continue
            for full in paths:
                try:
                    if os.path.isdir(full):
                        shutil.rmtree(full, ignore_errors=True)
                    else:
                        os.remove(full)
                    if not os.path.exists(full):
                        removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return removed


def create_hidden_dispatch_ticket(
    shared_root: str,
    project_name: str,
    rel_output_dir: str = "",
    canonical_rel_psx: str = "",
    protected_paths: set[str] | None = None,
) -> str:
    """Materialize a minimal hidden scheduler ticket under ``.cluster/tickets/`` (never in ``Result/``).

    Used ONLY when explicitly opted in via ``allow_hidden_ticket=True`` for ``RunScript``-only
    batches. Keeps the user's deliverables directory spotless with a single canonical
    ``<project>.psx`` while writing a tiny ``.ticket.json`` metadata sidecar so
    ``cluster_monitor.py`` still verifies the real Result directory accurately.

    Returns:
        Cluster-relative POSIX path to the hidden ticket ``.psx`` (e.g. ``.cluster/tickets/<slug>_<ts>_<pid>_<rand>.psx``).
    """
    cleanup_stale_dispatch_tickets(shared_root, protected_paths=protected_paths)
    tickets_dir = os.path.join(shared_root, ".cluster", "tickets")
    os.makedirs(tickets_dir, exist_ok=True)
    from autometashape.ipc.protocol import mark_path_hidden

    mark_path_hidden(os.path.dirname(tickets_dir))
    slug = _slugify_ticket_name(project_name)
    stem = f"{slug}_{int(time.time() * 1000)}_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    psx_path = os.path.join(tickets_dir, f"{stem}.psx")
    files_dir = os.path.join(tickets_dir, f"{stem}.files")
    os.makedirs(files_dir, exist_ok=True)
    project_zip = os.path.join(files_dir, "project.zip")

    materialized = False
    if Metashape is not None and hasattr(Metashape, "Document"):
        stub_doc = Metashape.Document()
        try:
            stub_doc.addChunk().label = "Dispatch_Ticket"
            stub_doc.save(psx_path)
            materialized = os.path.isfile(psx_path)
        except Exception:
            materialized = False
        finally:
            try:
                stub_doc.clear()
            except Exception:
                pass

    if not materialized:
        with open(psx_path, "w", encoding="utf-8") as fh:
            fh.write(
                f'<?xml version="1.0" encoding="UTF-8"?>\n<document version="1.2.0" path="{stem}.files/project.zip"/>\n'
            )
        chunk_dir = os.path.join(files_dir, "0")
        os.makedirs(chunk_dir, exist_ok=True)
        with zipfile.ZipFile(os.path.join(chunk_dir, "chunk.zip"), "w", compression=zipfile.ZIP_DEFLATED) as zc:
            zc.writestr("doc.xml", '<?xml version="1.0" encoding="UTF-8"?>\n<chunk version="1.2.0"/>\n')
        with zipfile.ZipFile(project_zip, "w", compression=zipfile.ZIP_DEFLATED) as zp:
            zp.writestr(
                "doc.xml",
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<document version="1.2.0">\n'
                '  <chunks next_id="1" active_id="0">\n'
                '    <chunk id="0" path="0/chunk.zip"/>\n'
                "  </chunks>\n"
                "</document>\n",
            )

    meta_path = os.path.join(tickets_dir, f"{stem}.ticket.json")
    try:
        with open(meta_path, "w", encoding="utf-8") as mf:
            json.dump(
                {
                    "project_name": project_name,
                    "rel_output_dir": rel_output_dir.replace("\\", "/").strip("/"),
                    "canonical_rel_psx": canonical_rel_psx.replace("\\", "/").lstrip("/"),
                    "created_at": time.time(),
                },
                mf,
                indent=2,
            )
    except OSError:
        pass

    return f"{CLUSTER_TICKETS_REL_DIR}/{stem}.psx"


def _safe_abort_batch(net_client, batch_id: int, is_paused: bool = False) -> None:
    """Unpause (if needed) and abort a cluster batch without freezing the Metashape scheduler."""
    if is_paused and hasattr(net_client, "setBatchPaused"):
        try:
            net_client.setBatchPaused(batch_id, False)
        except Exception:
            pass
    try:
        net_client.abortBatch(batch_id)
    except Exception:
        pass


def _extract_batch_state(obj) -> str:
    raw = obj.get("state") if isinstance(obj, dict) else getattr(obj, "state", "")
    return str(raw or "").strip().lower()


def _extract_batch_paused(obj) -> bool:
    return bool(isinstance(obj, dict) and obj.get("paused")) or _extract_batch_state(obj) == "paused"


_ACTIVE_BATCH_STATES = frozenset({"active", "inprogress", "running", "submitted", "pending", "queued", "paused"})


def _find_blocking_batch_id(net_client, rel_psx: str) -> int | None:
    """Return active blocking int batch_id for ``rel_psx`` via ``findBatch``, or ``None`` if free."""
    if not hasattr(net_client, "findBatch"):
        return None
    try:
        fb_id = net_client.findBatch(rel_psx)
        if isinstance(fb_id, int) and not isinstance(fb_id, bool) and fb_id >= 0:
            return fb_id
    except Exception:
        pass
    return None


def _collect_task_dicts(container: Any) -> list[dict]:
    """Collect both singular ``task`` and plural ``tasks`` dicts from a batchInfo object."""
    if not isinstance(container, dict):
        return []
    out: list[dict] = []
    single_t = container.get("task")
    if isinstance(single_t, dict):
        out.append(single_t)
    plural_t = container.get("tasks")
    if isinstance(plural_t, list):
        out.extend(t for t in plural_t if isinstance(t, dict))
    return out


def _reap_holding_workers(net_client, batch_ids: set[int], shared_root: str) -> list[str]:
    """Dispatch watchdog abort signals to any online worker still executing a batch in ``batch_ids``."""
    if not batch_ids or not shared_root or not os.path.isdir(shared_root):
        return []
    reaped_hosts: list[str] = []
    try:
        from autometashape.cluster.abort import dispatch_abort_signal
        from autometashape.cluster.hardware import normalize_rpc_list_response

        holding_worker_ids: set[int] = set()
        if hasattr(net_client, "batchInfo"):
            for bid in batch_ids:
                try:
                    info = net_client.batchInfo(bid)
                    for t in _collect_task_dicts(info):
                        t_state = str(t.get("state") or "").strip().lower()
                        if t_state in ("completed", "finished"):
                            continue
                        if t.get("worker_id") is not None:
                            holding_worker_ids.add(t["worker_id"])
                except Exception:
                    pass

        raw_w = net_client.workerList() if hasattr(net_client, "workerList") else {}
        workers = normalize_rpc_list_response(raw_w, "workers")
        seen_nodes: set[str] = set()
        for w in workers:
            w_state = str(w.get("state") if isinstance(w, dict) else getattr(w, "state", "") or "").strip().lower()
            if w_state in ("offline", "disconnected"):
                continue
            wid = w.get("worker_id")
            w_bid = w.get("batch_id")
            hname = str(w.get("hostname") or "").strip()
            if not hname:
                continue
            if (w_bid in batch_ids) or (wid in holding_worker_ids and (w_bid is None or w_bid in batch_ids)):
                key = hname.lower()
                if key not in seen_nodes:
                    seen_nodes.add(key)
                    try:
                        dispatch_abort_signal(
                            node_name=hname,
                            batch_id=w_bid if w_bid is not None else next(iter(batch_ids)),
                            shared_root=shared_root,
                        )
                        reaped_hosts.append(hname)
                    except Exception:
                        pass
    except Exception:
        pass
    return reaped_hosts


def clear_stale_project_lock(shared_root: str, rel_psx: str) -> tuple[bool, str]:
    """Safely remove a leftover ``<project>.files/lock`` ONLY after verifying no live process holds it.

    Returns ``(cleared_or_absent, message)``. Raises ``RuntimeError`` on WinError 32 / PermissionError
    or active POSIX ``flock`` contention when another process holds the lock file.
    """
    if not rel_psx:
        return True, ""
    if os.path.isabs(rel_psx) or rel_psx.startswith(("\\\\", "//")):
        abs_psx = os.path.normpath(rel_psx)
    else:
        if not shared_root or not os.path.isdir(shared_root):
            return True, ""
        clean_rel = rel_psx.strip().replace("\\", "/").lstrip("/")
        if not clean_rel or ".." in clean_rel.split("/"):
            return True, ""
        abs_psx = os.path.join(shared_root, *clean_rel.split("/"))
    from autometashape.cluster.staging import get_psx_files_dir

    lock_file = os.path.join(get_psx_files_dir(abs_psx), "lock")
    if not os.path.isfile(lock_file):
        return True, ""

    if sys.platform != "win32":
        try:
            import fcntl

            opened_rw = True
            try:
                fd = os.open(lock_file, os.O_RDWR)
            except FileNotFoundError:
                return True, ""
            except OSError as open_err:
                if getattr(open_err, "errno", None) in (errno.EACCES, errno.EPERM, errno.EROFS):
                    try:
                        fd = os.open(lock_file, os.O_RDONLY)
                    except FileNotFoundError:
                        return True, ""
                    opened_rw = False
                else:
                    raise
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if hasattr(fcntl, "lockf"):
                        lockf_mode = fcntl.LOCK_EX if opened_rw else getattr(fcntl, "LOCK_SH", fcntl.LOCK_EX)
                        fcntl.lockf(fd, lockf_mode | fcntl.LOCK_NB)
                except OSError as lock_err:
                    raise RuntimeError(
                        f"Project lock '{lock_file}' is still actively held or unverifiable ({lock_err}); "
                        "refusing to unlink live lock."
                    ) from lock_err
                try:
                    os.remove(lock_file)
                    print(f"  [Cluster] Cleared stale project lock after batch release: {lock_file}", flush=True)
                    return True, lock_file
                except FileNotFoundError:
                    return True, ""
                except OSError as exc:
                    raise RuntimeError(
                        f"Project lock '{lock_file}' is still actively held by a running process ({exc}); "
                        "refusing to force-dispatch a duplicate batch on the same project."
                    ) from exc
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass
        except ImportError:
            pass

    try:
        os.remove(lock_file)
        print(f"  [Cluster] Cleared stale project lock after batch release: {lock_file}", flush=True)
        return True, lock_file
    except FileNotFoundError:
        return True, ""
    except OSError as exc:
        raise RuntimeError(
            f"Project lock '{lock_file}' is still actively held by a running process ({exc}); "
            "refusing to force-dispatch a duplicate batch on the same project."
        ) from exc


def _wait_for_batch_path_release(
    net_client,
    rel_psx: str,
    blocking_ids: set[int],
    timeout_s: float = 30.0,
    shared_root: str = "",
    allow_reap: bool = False,
) -> int | None:
    """Deterministically wait for Metashape Server to release ``rel_psx`` (``findBatch(rel_psx) is None``).

    On Metashape Server 2.2.2, aborted RunScript batches stay keyed in RAM only until the worker's
    TCP connection closes. When ``allow_reap=True`` and ``rel_psx`` remains held after 2s, dispatches
    the watchdog abort signal to close the stuck worker's TCP socket cleanly (~2-4s).

    Returns ``None`` once ``rel_psx`` is free, or the still-blocking ``batch_id`` if timeout expires.
    """
    blocker = _find_blocking_batch_id(net_client, rel_psx)
    if blocker is None:
        return None
    t_start = time.time()
    deadline = t_start + max(0.0, float(timeout_s))
    next_reap_idx = 0
    reap_offsets = (2.0, 12.0)
    while True:
        blocker = _find_blocking_batch_id(net_client, rel_psx)
        if blocker is None:
            return None
        blocking_ids.add(blocker)
        now = time.time()
        if now >= deadline:
            return blocker
        if allow_reap and shared_root and next_reap_idx < len(reap_offsets):
            if now >= t_start + reap_offsets[next_reap_idx]:
                reaped = _reap_holding_workers(net_client, blocking_ids, shared_root)
                next_reap_idx += 1
                if reaped:
                    print(
                        f"  [Cluster] Dispatched watchdog reap to worker(s) {', '.join(reaped)} "
                        f"to release '{rel_psx}' (batch #{blocker})...",
                        flush=True,
                    )
        time.sleep(0.5)


def safe_create_cluster_batch(
    net_client: Metashape.NetworkClient,
    rel_psx: str,
    net_tasks: list,
    worker_limit: int | None = 1,
    force_fresh: bool = True,
    priority: int | None = None,
    start_paused: bool = False,
    shared_root: str = "",
    ticket_project_name: str = "",
    ticket_rel_output_dir: str = "",
    allow_hidden_ticket: bool = False,
    release_timeout: float = 30.0,
) -> tuple[int, bool]:
    """Safely creates a cluster batch on the exact canonical ``rel_psx`` path.

    Preserves operator-paused batches when ``force_fresh=False``. On ``force_fresh=True`` or
    stale/errored batch replacement, deterministically aborts, optionally reaps stuck workers
    holding the TCP lock, polls ``findBatch(rel_psx) is None``, and clears any stale project
    ``.files/lock`` before dispatching — preventing silent ``.cluster/tickets/`` name mismatches.
    """
    if net_client is None:
        raise ValueError("NetworkClient is not connected or None")

    norm_target = _norm_cluster_path(rel_psx)
    done_states = ("completed", "finished")
    terminal_states = ("completed", "finished", "failed", "aborted", "cancelled")
    aborted_ids: set[int] = set()

    fb_id = _find_blocking_batch_id(net_client, rel_psx)
    if fb_id is not None:
        try:
            fb_info = net_client.batchInfo(fb_id)
            fb_state = _extract_batch_state(fb_info)
            fb_err_cnt = int((fb_info.get("error_count") if isinstance(fb_info, dict) else 0) or 0)
            fb_aborted = bool(isinstance(fb_info, dict) and (fb_info.get("failed") or fb_info.get("aborted")))
            fb_paused = _extract_batch_paused(fb_info)
            fb_healthy_active = fb_state in _ACTIVE_BATCH_STATES and not fb_aborted and fb_err_cnt == 0
            if not force_fresh and fb_healthy_active:
                print(
                    f"  [Cluster] Attaching to active batch #{fb_id} via findBatch for '{rel_psx}' ({fb_state}).",
                    flush=True,
                )
                return fb_id, True
            elif fb_state not in done_states and (
                (force_fresh and fb_state != "aborted") or (fb_state not in terminal_states and not fb_aborted)
            ):
                _safe_abort_batch(net_client, fb_id, is_paused=fb_paused)
                aborted_ids.add(fb_id)
            elif fb_state in ("aborted", "failed", "cancelled") or fb_aborted:
                aborted_ids.add(fb_id)
        except Exception:
            pass

    known_batch_paths: set[str] = set()
    try:
        raw_b = net_client.batchList()
        batches = (
            raw_b.get("batches", []) if isinstance(raw_b, dict) else (raw_b if isinstance(raw_b, (list, tuple)) else [])
        )
        for b in batches:
            b_path = b.get("path") if isinstance(b, dict) else getattr(b, "path", None)
            if b_path:
                known_batch_paths.add(str(b_path))
            canon_b_path = resolve_batch_canonical_path(b_path, shared_root)
            if _norm_cluster_path(b_path) == norm_target or _norm_cluster_path(canon_b_path) == norm_target:
                b_id = b.get("batch_id") if isinstance(b, dict) else getattr(b, "id", getattr(b, "batch_id", None))
                b_state = _extract_batch_state(b)
                b_err_cnt = int((b.get("error_count") if isinstance(b, dict) else 0) or 0)
                b_aborted = bool(isinstance(b, dict) and (b.get("failed") or b.get("aborted")))
                b_paused = _extract_batch_paused(b)
                b_healthy_active = b_state in _ACTIVE_BATCH_STATES and not b_aborted and b_err_cnt == 0
                if not force_fresh and b_healthy_active:
                    print(f"  [Cluster] Attaching to active batch #{b_id} for '{rel_psx}' ({b_state}).", flush=True)
                    return b_id, True
                elif (
                    b_id is not None
                    and b_state not in done_states
                    and ((force_fresh and b_state != "aborted") or (b_state not in terminal_states and not b_aborted))
                ):
                    _safe_abort_batch(net_client, b_id, is_paused=b_paused)
                    aborted_ids.add(b_id)
                elif b_id is not None and (b_state in ("aborted", "failed", "cancelled") or b_aborted):
                    aborted_ids.add(b_id)
    except Exception as e_pre:
        print(f"  [Cluster] Note: Pre-dispatch batch check: {e_pre}", flush=True)

    if aborted_ids:
        blocker = _wait_for_batch_path_release(
            net_client,
            rel_psx,
            aborted_ids,
            timeout_s=release_timeout,
            shared_root=shared_root,
            allow_reap=force_fresh,
        )
        if blocker is None and shared_root:
            clear_stale_project_lock(shared_root, rel_psx)
    elif force_fresh and shared_root:
        clear_stale_project_lock(shared_root, rel_psx)

    try:
        batch_id = net_client.createBatch(rel_psx, net_tasks)
    except Exception as e_create:
        if "duplicate batch" in str(e_create).lower():
            try:
                raw_b = net_client.batchList()
                batches = (
                    raw_b.get("batches", [])
                    if isinstance(raw_b, dict)
                    else (raw_b if isinstance(raw_b, (list, tuple)) else [])
                )
                matched_batches: list[tuple[int, str, bool, bool]] = []
                for b in batches:
                    b_path = b.get("path") if isinstance(b, dict) else getattr(b, "path", None)
                    if b_path:
                        known_batch_paths.add(str(b_path))
                    canon_b_path = resolve_batch_canonical_path(b_path, shared_root)
                    if _norm_cluster_path(b_path) == norm_target or _norm_cluster_path(canon_b_path) == norm_target:
                        b_id = (
                            b.get("batch_id") if isinstance(b, dict) else getattr(b, "id", getattr(b, "batch_id", None))
                        )
                        if b_id is None:
                            continue
                        b_state = _extract_batch_state(b)
                        b_err_cnt = int((b.get("error_count") if isinstance(b, dict) else 0) or 0)
                        b_aborted = bool(isinstance(b, dict) and (b.get("failed") or b.get("aborted")))
                        b_paused = _extract_batch_paused(b)
                        b_healthy = b_state in _ACTIVE_BATCH_STATES and not b_aborted and b_err_cnt == 0
                        matched_batches.append((int(b_id), b_state, b_paused, b_healthy))

                fb_retry = _find_blocking_batch_id(net_client, rel_psx)
                if not force_fresh:
                    for b_id, b_state, _b_paused, b_healthy in matched_batches:
                        if b_healthy:
                            print(
                                f"  [Cluster] Attaching to active batch #{b_id} after duplicate check "
                                f"for '{rel_psx}' ({b_state}).",
                                flush=True,
                            )
                            return b_id, True
                    if fb_retry is not None:
                        fb_healthy = True
                        fb_state = "active"
                        if hasattr(net_client, "batchInfo"):
                            try:
                                fb_info = net_client.batchInfo(fb_retry)
                                fb_state = _extract_batch_state(fb_info)
                                fb_err_cnt = int((fb_info.get("error_count") if isinstance(fb_info, dict) else 0) or 0)
                                fb_aborted = bool(
                                    isinstance(fb_info, dict) and (fb_info.get("failed") or fb_info.get("aborted"))
                                )
                                fb_healthy = fb_state in _ACTIVE_BATCH_STATES and not fb_aborted and fb_err_cnt == 0
                            except Exception:
                                fb_healthy = True
                        if fb_healthy:
                            print(
                                f"  [Cluster] Attaching to blocking active batch #{fb_retry} "
                                f"for '{rel_psx}' ({fb_state}).",
                                flush=True,
                            )
                            return fb_retry, True

                for b_id, b_state, b_paused, _b_healthy in matched_batches:
                    if b_state not in done_states:
                        _safe_abort_batch(net_client, b_id, is_paused=b_paused)
                        aborted_ids.add(b_id)
                if fb_retry is not None and fb_retry not in aborted_ids:
                    _safe_abort_batch(net_client, fb_retry, is_paused=True)
                    aborted_ids.add(fb_retry)

                still_blocked = _wait_for_batch_path_release(
                    net_client,
                    rel_psx,
                    aborted_ids,
                    timeout_s=release_timeout,
                    shared_root=shared_root,
                    allow_reap=force_fresh,
                )
                if still_blocked is None and shared_root:
                    clear_stale_project_lock(shared_root, rel_psx)
                elif still_blocked is None and not hasattr(net_client, "findBatch"):
                    time.sleep(0.5)

                try:
                    batch_id = net_client.createBatch(rel_psx, net_tasks)
                except Exception as e_retry_dup:
                    all_runscript = bool(net_tasks) and all(
                        str(getattr(t, "name", "") or "") == "RunScript" for t in net_tasks
                    )
                    if (
                        "duplicate batch" in str(e_retry_dup).lower()
                        and allow_hidden_ticket
                        and all_runscript
                        and shared_root
                        and os.path.isdir(shared_root)
                    ):
                        proj_label = ticket_project_name or os.path.splitext(os.path.basename(rel_psx))[0]
                        rel_out = ticket_rel_output_dir or os.path.dirname(rel_psx.replace("\\", "/"))
                        ticket_rel = create_hidden_dispatch_ticket(
                            shared_root=shared_root,
                            project_name=proj_label,
                            rel_output_dir=rel_out,
                            canonical_rel_psx=rel_psx,
                            protected_paths=known_batch_paths,
                        )
                        print(
                            f"  [Cluster Recovery] Server still holds '{rel_psx}'; "
                            f"dispatching via opt-in hidden ticket '{ticket_rel}'.",
                            flush=True,
                        )
                        batch_id = net_client.createBatch(ticket_rel, net_tasks)
                    elif "duplicate batch" in str(e_retry_dup).lower():
                        blocker_id = _find_blocking_batch_id(net_client, rel_psx) or (
                            max(aborted_ids) if aborted_ids else None
                        )
                        raise RuntimeError(
                            f"Cannot create canonical batch for '{rel_psx}': Metashape Server still holds "
                            f"batch #{blocker_id} after waiting {release_timeout:.0f}s. Refusing to rename to "
                            ".cluster/tickets/. Reap the worker holding that batch (scripts/cluster_abort.py) "
                            "and re-submit."
                        ) from e_retry_dup
                    else:
                        raise e_retry_dup
            except Exception as e_retry:
                raise e_retry
        else:
            raise e_create

    # Configure priority and worker limits BEFORE unpausing so idle workers never claim at wrong priority
    if priority is not None and hasattr(net_client, "setBatchPriority"):
        for attempt in range(3):
            try:
                net_client.setBatchPriority(batch_id, priority)
                break
            except Exception:
                if attempt < 2:
                    time.sleep(0.25)
    if worker_limit is not None and worker_limit > 0 and hasattr(net_client, "setBatchWorkerLimit"):
        for attempt in range(3):
            try:
                net_client.setBatchWorkerLimit(batch_id, worker_limit)
                break
            except Exception:
                if attempt < 2:
                    time.sleep(0.25)
    if hasattr(net_client, "setBatchPaused"):
        pause_err: Exception | None = None
        for attempt in range(3):
            try:
                net_client.setBatchPaused(batch_id, bool(start_paused))
                pause_err = None
                break
            except Exception as exc:
                pause_err = exc
                if attempt < 2:
                    time.sleep(0.25)
        if pause_err is not None:
            _safe_abort_batch(net_client, batch_id, is_paused=True)
            raise RuntimeError(
                f"Created batch #{batch_id} for '{rel_psx}' but failed to set paused={bool(start_paused)}: {pause_err}"
            ) from pause_err

    return batch_id, False


def evaluate_cluster_batch_info(b_info: dict) -> tuple[str, bool, str]:
    """Evaluates Metashape batchInfo dict and determines status, success flag, and error message.

    Metashape NetworkClient.batchInfo() can report state='completed' even when the batch
    was aborted or encountered errors (e.g. workitems failed). This function inspects
    all failure signals (failed, aborted, error_count, task errors) to prevent false-positive
    completion traps.

    Args:
        b_info: Dictionary returned by Metashape.NetworkClient.batchInfo(batch_id).

    Returns:
        tuple (status_str, is_success, error_description):
            status_str: 'completed', 'failed', 'aborted', or 'inprogress'
            is_success: True if genuinely completed with 0 errors, False otherwise
            error_description: Consolidated error message if failed/aborted, else empty string
    """
    if not isinstance(b_info, dict):
        return "failed", False, "Invalid batchInfo structure received from cluster server"

    def _normalize_task_errors(raw: Any) -> list[Any]:
        if raw is None:
            return []
        if isinstance(raw, str):
            return [raw] if raw.strip() else []
        if isinstance(raw, dict):
            return [raw] if raw else []
        if isinstance(raw, (list, tuple, set)):
            return [x for x in raw if x is not None and (not isinstance(x, str) or x.strip())]
        return [str(raw)] if raw else []

    state = str(b_info.get("state") or "").lower()
    tasks_info = _collect_task_dicts(b_info)

    has_failed = bool(
        state in ("failed", "aborted", "cancelled")
        or b_info.get("failed")
        or b_info.get("aborted")
        or int(b_info.get("error_count") or 0) > 0
        or any(
            str(t.get("state") or "").lower() in ("failed", "aborted", "cancelled")
            or t.get("failed")
            or t.get("aborted")
            or bool(_normalize_task_errors(t.get("errors")))
            for t in tasks_info
        )
    )

    if has_failed:
        err_msgs = []
        seen_msgs = set()

        def _add_msg(msg: str) -> None:
            cleaned = msg.strip()
            if cleaned and cleaned not in seen_msgs:
                seen_msgs.add(cleaned)
                err_msgs.append(cleaned)

        last_err = b_info.get("last_error")
        if isinstance(last_err, dict) and last_err.get("message"):
            _add_msg(str(last_err["message"]))
        elif isinstance(last_err, str) and last_err.strip():
            _add_msg(last_err)
        for t in tasks_info:
            for err in _normalize_task_errors(t.get("errors")):
                if isinstance(err, dict):
                    _add_msg(str(err.get("message") or err.get("type") or err))
                else:
                    _add_msg(str(err))
        resolved_state = "aborted" if (state in ("aborted", "cancelled") or b_info.get("aborted")) else "failed"
        err_str = "; ".join(err_msgs) if err_msgs else f"Batch {resolved_state} on cluster node"
        return resolved_state, False, err_str

    if state in ("completed", "finished"):
        return "completed", True, ""

    return state or "inprogress", False, ""
