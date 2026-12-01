# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Zero-Neural Multi-Island Open3D ICP Bridge & Portable Offline Runtime Provisioner.

Runs inside Agisoft Metashape's bundled Python 3.9+ environment with zero third-party
dependencies. When disconnected overlapping camera islands or unaligned close-range flights exist,
auto-provisions the lightweight portable CPU Python 3.11 + Open3D runtime from the shared cluster
NAS into ``%LOCALAPPDATA%\\AutoMetashape\\bridge_runtime_v*`` once per worker, registers each
island independently via ``icp_worker.py``, enforces a strict Pre-MVS Quality Gate, converts
shifted-UTM Sim(3) transforms into exact ECEF matrices in pure Python, and merges passing islands
via ``mergeChunks(merge_tiepoints=False)``.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from typing import Any

from autometashape.core.alignment_hygiene import (
    _build_tie_point_graph_and_islands,
    _camera_altitude_with_frame,
    _compute_block_bounds_enu,
    _evaluate_island_rigidity,
    _is_metric_crs,
    _median,
    _parse_float,
    _read_z0_applied_map,
    _symmetric_bounds_overlap_ratio,
    _write_z0_applied_map,
    build_tie_point_islands,
    compute_block_backbone_score,
    normalize_flight_takeoff_z0,
    optimize_cameras_no_k4,
    sanitize_camera_gps,
)
from autometashape.core.crs_utils import (
    _is_valid_override_crs,
    classify_crs,
    compute_metric_epsg,
    crs_linear_unit_to_meters,
    crs_vertical_unit_to_meters,
    get_camera_crs,
    is_local_or_engineering_crs,
    transform_wgs84_location_to_crs,
)
from autometashape.core.sim3_math import fit_sim3_umeyama_3d
from autometashape.core.sim3_math import jacobi_eig_sym3 as _jacobi_eig_sym3  # noqa: F401
from autometashape.core.sim3_math import mat3_det as _mat3_det  # noqa: F401
from autometashape.core.sim3_math import mat3_mul as _mat3_mul  # noqa: F401
from autometashape.core.sim3_math import mat3_t as _mat3_t  # noqa: F401
from autometashape.core.sim3_math import mat3_vec as _mat3_vec  # noqa: F401
from autometashape.core.sim3_math import svd3 as _svd3  # noqa: F401
from autometashape.core.telemetry import classify_sensor_shutter, parse_xmp_telemetry

try:
    import Metashape
except ImportError:
    Metashape = None

_ICP_WORKER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icp_worker.py")
_DEFAULT_RUNTIME_DIRNAME = "bridge_runtime"
_DEFAULT_RUNTIME_SUBPATH = os.path.join(".cluster", "bridge_runtime")


def convert_utm_transform_to_ecef(
    t_utm_4x4: list[list[float]],
    utm_crs: Any,
    shift_xyz: tuple[float, float, float],
    probe_span_m: float = 20.0,
) -> tuple[list[list[float]], float]:
    """Convert a shifted-UTM 4x4 Sim(3) transform into an exact ECEF 4x4 Sim(3) matrix."""
    s = max(2.0, min(200.0, float(probe_span_m))) / 20.0
    probes = (
        (0.0, 0.0, 0.0),
        (20.0 * s, 0.0, 0.0),
        (0.0, 20.0 * s, 0.0),
        (0.0, 0.0, 20.0 * s),
        (-15.0 * s, 15.0 * s, -5.0 * s),
        (15.0 * s, -15.0 * s, 10.0 * s),
    )
    sx, sy, sz = shift_xyz
    src_ecef: list[tuple[float, float, float]] = []
    dst_ecef: list[tuple[float, float, float]] = []

    for px, py, pz in probes:
        tx = t_utm_4x4[0][0] * px + t_utm_4x4[0][1] * py + t_utm_4x4[0][2] * pz + t_utm_4x4[0][3]
        ty = t_utm_4x4[1][0] * px + t_utm_4x4[1][1] * py + t_utm_4x4[1][2] * pz + t_utm_4x4[1][3]
        tz = t_utm_4x4[2][0] * px + t_utm_4x4[2][1] * py + t_utm_4x4[2][2] * pz + t_utm_4x4[2][3]
        if Metashape is not None and hasattr(Metashape, "Vector"):
            p_src = utm_crs.unproject(Metashape.Vector([px + sx, py + sy, pz + sz]))
            p_dst = utm_crs.unproject(Metashape.Vector([tx + sx, ty + sy, tz + sz]))
        else:
            p_src = utm_crs.unproject((px + sx, py + sy, pz + sz))
            p_dst = utm_crs.unproject((tx + sx, ty + sy, tz + sz))
        src_ecef.append((float(p_src[0]), float(p_src[1]), float(p_src[2])))
        dst_ecef.append((float(p_dst[0]), float(p_dst[1]), float(p_dst[2])))

    t_ecef, _sc, max_err_m = fit_sim3_umeyama_3d(src_ecef, dst_ecef, with_scale=True)
    return t_ecef, max_err_m * 1000.0


# ---------------------------------------------------------------------------
# Pre-MVS Quality Gate
# ---------------------------------------------------------------------------


def evaluate_icp_quality_gate(
    metrics: dict[str, Any],
    max_abs_k4: float = 0.0,
    min_fitness_15cm: float = 0.35,
    max_median_15cm_m: float = 0.10,
    min_scale: float = 0.90,
    max_scale: float = 1.10,
    max_tilt_deg: float = 5.0,
    max_yaw_deg: float = 45.0,
    max_allowed_k4: float = 0.05,
    require_transform: bool = False,
    stage0_spacing_m: float = 0.04,
    min_normal_eig_ratio: float = 0.0,
) -> tuple[bool, list[str]]:
    """Evaluate strict Pre-MVS acceptance thresholds for a registered secondary island."""
    reasons: list[str] = []
    if not isinstance(metrics, dict) or not metrics.get("ok", False):
        reason = metrics.get("reason", "unknown") if isinstance(metrics, dict) else "invalid_payload"
        reasons.append(f"worker_failed:{reason}")
        return False, reasons

    def _safe_finite(val: Any) -> float | None:
        if val is None or isinstance(val, bool):
            return None
        try:
            f = float(val)
            return f if math.isfinite(f) else None
        except (ValueError, TypeError):
            return None

    fitness = _safe_finite(metrics.get("fitness_15cm"))
    med_err = _safe_finite(metrics.get("median_15cm_m"))
    scale = _safe_finite(metrics.get("scale"))
    tilt_deg = _safe_finite(metrics.get("tilt_deg", metrics.get("rotation_deg")))
    k4_val = _safe_finite(max_abs_k4)
    spacing_f = _safe_finite(stage0_spacing_m)
    eff_max_median = (
        max(max_median_15cm_m, 1.5 * spacing_f) if (spacing_f is not None and spacing_f > 0.05) else max_median_15cm_m
    )

    partial_ok = False
    if fitness is None:
        reasons.append("fitness_15cm=non_finite")
    elif fitness < min_fitness_15cm:
        has_partial_fields = all(
            k in metrics for k in ("overlap_fitness_15cm", "overlap_fraction", "inlier_count_15cm")
        )
        if has_partial_fields:
            ov_fit = _safe_finite(metrics.get("overlap_fitness_15cm"))
            ov_frac = _safe_finite(metrics.get("overlap_fraction"))
            inl_cnt = _safe_finite(metrics.get("inlier_count_15cm"))
            if ov_fit is None or ov_frac is None or inl_cnt is None:
                reasons.append("overlap_metrics=non_finite")
            elif ov_fit >= max(0.45, min_fitness_15cm) and ov_frac >= 0.15 and inl_cnt >= 1000.0:
                partial_ok = True
        if not partial_ok:
            reasons.append(f"fitness_15cm={fitness * 100:.1f}% < {min_fitness_15cm * 100:.0f}%")

    if "normal_consistent_fitness_15cm" in metrics:
        n_fit = _safe_finite(metrics.get("normal_consistent_fitness_15cm"))
        if n_fit is None:
            reasons.append("normal_consistent_fitness_15cm=non_finite")
        elif (not partial_ok) and n_fit < 0.50 * min_fitness_15cm:
            reasons.append(f"normal_inconsistent_fit({n_fit * 100:.1f}%)")
        elif partial_ok and (fitness is None or fitness <= 0.0 or n_fit < 0.50 * fitness):
            reasons.append(f"normal_inconsistent_fit({n_fit * 100:.1f}%)")

    if "reverse_fitness_15cm" in metrics:
        rev_fit = _safe_finite(metrics.get("reverse_fitness_15cm"))
        if rev_fit is None:
            reasons.append("reverse_fitness_15cm=non_finite")
        elif rev_fit < 0.15:
            reasons.append(f"reverse_fitness_low({rev_fit * 100:.1f}%)")

    if "normal_min_eig_ratio" in metrics:
        eig_ratio = _safe_finite(metrics.get("normal_min_eig_ratio"))
        if eig_ratio is None:
            reasons.append("normal_min_eig_ratio=non_finite")
        elif min_normal_eig_ratio > 0.0 and eig_ratio < min_normal_eig_ratio:
            reasons.append(f"normal_min_eig_ratio={eig_ratio:.4f} < {min_normal_eig_ratio:.4f}")
        elif eig_ratio < 0.005:
            reasons.append(f"planar_degenerate_overlap(normal_min_eig_ratio={eig_ratio:.4f})")

    if "z_observability" in metrics:
        z_obs = _safe_finite(metrics.get("z_observability"))
        h_inl = _safe_finite(metrics.get("horiz_inlier_count", 0))
        if z_obs is None:
            reasons.append("z_observability=non_finite")
        elif z_obs < 0.025 and (h_inl is None or h_inl < 30.0):
            reasons.append(f"z_unobservable(z_obs={z_obs:.4f},horiz_inliers={int(h_inl or 0)})")

    if "horiz_overlap_count" in metrics and "horiz_dz_abs_median_m" in metrics:
        h_ov = _safe_finite(metrics.get("horiz_overlap_count"))
        h_dz = _safe_finite(metrics.get("horiz_dz_abs_median_m"))
        if h_ov is None or h_dz is None:
            reasons.append("horiz_z_metrics=non_finite")
        elif h_ov >= 50.0 and h_dz > max(0.15, 1.8 * eff_max_median):
            reasons.append(f"horiz_z_mismatch(dZ_med={h_dz * 100:.1f}cm,n={int(h_ov)})")

    if "hessian_6dof_cond" in metrics:
        cond6 = _safe_finite(metrics.get("hessian_6dof_cond"))
        if cond6 is None:
            reasons.append("hessian_6dof_cond=non_finite")
        elif cond6 > 2500.0:
            reasons.append(f"ill_conditioned_6dof(cond={cond6:.1f})")

    if med_err is None:
        reasons.append("median_15cm=non_finite")
    elif med_err > eff_max_median:
        reasons.append(f"median_15cm={med_err * 100:.2f}cm > {eff_max_median * 100:.0f}cm")

    if scale is None:
        reasons.append("scale=non_finite")
    elif not (min_scale <= scale <= max_scale):
        reasons.append(f"scale={scale:.4f} outside [{min_scale:.2f}, {max_scale:.2f}]")

    if tilt_deg is None:
        reasons.append("tilt=non_finite")
    elif tilt_deg > max_tilt_deg:
        reasons.append(f"tilt={tilt_deg:.2f}deg > {max_tilt_deg:.1f}deg")

    if "yaw_deg" in metrics:
        yaw_val = _safe_finite(metrics.get("yaw_deg"))
        if yaw_val is None:
            reasons.append("yaw_deg=non_finite")
        elif abs(yaw_val) > max_yaw_deg:
            reasons.append(f"|yaw|={abs(yaw_val):.2f}deg > {max_yaw_deg:.1f}deg")

    if k4_val is None:
        reasons.append("|k4|=non_finite")
    elif abs(k4_val) >= max_allowed_k4:
        reasons.append(f"|k4|={abs(k4_val):.4f} >= {max_allowed_k4:.2f}")

    t_enu = metrics.get("T_enu")
    if t_enu is None:
        if require_transform:
            reasons.append("T_enu=missing")
    else:
        t_valid = (
            isinstance(t_enu, (list, tuple))
            and len(t_enu) == 4
            and all(
                isinstance(row, (list, tuple)) and len(row) == 4 and all(_safe_finite(x) is not None for x in row)
                for row in t_enu
            )
        )
        if not t_valid:
            reasons.append("T_enu=non_finite_or_malformed")

    return len(reasons) == 0, reasons


# ---------------------------------------------------------------------------
# Portable Offline Open3D Runtime Discovery & Auto-Provisioning
# ---------------------------------------------------------------------------


def _extract_unc_share_root(path: str | None) -> str | None:
    """Extract ``\\\\HOST\\Share`` from a UNC path, or ``None`` if not a UNC path."""
    if not path:
        return None
    norm = path.strip().replace("/", "\\")
    match = re.match(r"^(\\\\[^\\]+\\[^\\]+)", norm)
    return match.group(1) if match else None


def _candidate_bundle_dirs(
    network_path: str = "",
    images_dir: str = "",
    output_dir: str = "",
) -> list[str]:
    """Return ordered candidate directories that may host ``manifest.json`` + runtime zip."""
    candidates: list[str] = []
    env_dir = os.environ.get("AUTOMETASHAPE_BRIDGE_RUNTIME_DIR", "").strip()
    if env_dir:
        candidates.append(env_dir)

    roots: list[str] = []
    if network_path and network_path.strip():
        roots.append(network_path.strip())
    if Metashape is not None and hasattr(Metashape, "app") and hasattr(Metashape.app, "settings"):
        try:
            ms_net = str(getattr(Metashape.app.settings, "network_path", "") or "").strip()
            if ms_net:
                roots.append(ms_net)
        except Exception:
            pass
    for p in (images_dir, output_dir):
        share = _extract_unc_share_root(p)
        if share:
            roots.append(share)

    seen: set[str] = set()
    for root in roots:
        sub = os.path.join(root, _DEFAULT_RUNTIME_SUBPATH)
        key = os.path.normpath(sub).lower()
        if key not in seen:
            seen.add(key)
            candidates.append(sub)
    return candidates


def _local_runtime_base_dir() -> str:
    """Return per-worker local cache directory outside both repo and local scratch staging."""
    override = os.environ.get("AUTOMETASHAPE_BRIDGE_CACHE_DIR", "").strip()
    if override:
        return override
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return os.path.join(local_app, "AutoMetashape")
    return os.path.join(os.path.expanduser("~"), ".cache", "AutoMetashape")


def _clean_bridge_env() -> dict[str, str]:
    """Build an isolated subprocess environment that ignores Metashape Python and host DLL paths."""
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONPATH", "PYTHONHOME")}
    path_key = next((k for k in env if k.upper() == "PATH"), None)
    if path_key:
        filtered = [
            seg
            for seg in env[path_key].split(os.pathsep)
            if seg and not any(tok in seg.lower() for tok in ("agisoft", "metashape pro", "metashape-pro"))
        ]
        env[path_key] = os.pathsep.join(filtered)
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONUTF8"] = "1"
    return env


def _cleanup_stale_icp_temp_dirs(max_age_hours: float = 24.0, temp_root: str | None = None) -> int:
    """Purge orphaned ``autometashape_icp_*`` temp folders left behind by hard-killed workers."""
    root = temp_root or tempfile.gettempdir()
    if not os.path.isdir(root):
        return 0
    cutoff = time.time() - max(0.0, max_age_hours) * 3600.0
    removed = 0
    try:
        for entry in os.listdir(root):
            if not entry.startswith("autometashape_icp_"):
                continue
            full = os.path.join(root, entry)
            if not os.path.isdir(full):
                continue
            try:
                if os.path.getmtime(full) <= cutoff:
                    shutil.rmtree(full, ignore_errors=True)
                    if not os.path.exists(full):
                        removed += 1
            except OSError:
                pass
    except OSError:
        pass
    return removed


def _verify_bridge_python(python_exe: str, timeout_s: float = 30.0) -> bool:
    """Verify that ``python_exe`` can import Open3D, SciPy cKDTree, and NumPy cleanly."""
    if not python_exe or not os.path.isfile(python_exe):
        return False
    try:
        res = subprocess.run(
            [
                python_exe,
                "-s",
                "-c",
                "import numpy, open3d; from scipy.spatial import cKDTree; print(open3d.__version__)",
            ],
            env=_clean_bridge_env(),
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        return res.returncode == 0
    except Exception:
        return False


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_contained_relpath(base_dir: str, rel_path: str) -> str | None:
    """Resolve ``rel_path`` strictly beneath ``base_dir`` without allowing path traversal."""
    if not rel_path or not isinstance(rel_path, str):
        return None
    clean_rel = rel_path.strip().replace("\\", "/")
    if not clean_rel or clean_rel.startswith("/") or os.path.isabs(clean_rel):
        return None
    drive, _ = os.path.splitdrive(clean_rel)
    if drive:
        return None
    parts = [p for p in clean_rel.split("/") if p]
    if not parts or any(p == ".." for p in parts):
        return None
    real_base = os.path.realpath(base_dir)
    real_target = os.path.realpath(os.path.join(real_base, *parts))
    try:
        if os.path.commonpath([real_base, real_target]) != real_base:
            return None
    except ValueError:
        return None
    return real_target


def _safe_extract_zip(
    zip_path: str,
    stage_dir: str,
    max_files: int = 100000,
    max_bytes: int = 8 * 1024 * 1024 * 1024,
) -> None:
    """Extract a ZIP archive into ``stage_dir`` rejecting Zip Slip, symlinks, and zip bombs."""
    real_stage = os.path.realpath(stage_dir)
    total_files = 0
    total_bytes = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise ValueError(f"Refusing to extract symlink member from archive: {info.filename}")
            member_path = _resolve_contained_relpath(real_stage, info.filename)
            if member_path is None:
                raise ValueError(f"Refusing to extract unsafe archive member path: {info.filename}")
            if info.is_dir():
                os.makedirs(member_path, exist_ok=True)
                continue
            total_files += 1
            total_bytes += max(0, int(info.file_size))
            if total_files > max_files or total_bytes > max_bytes:
                raise ValueError(f"Archive exceeds extraction safety limit ({total_files} files, {total_bytes} bytes)")
            os.makedirs(os.path.dirname(member_path), exist_ok=True)
            with zf.open(info, "r") as src, open(member_path, "wb") as dst:
                shutil.copyfileobj(src, dst)


def ensure_bridge_runtime(
    network_path: str = "",
    images_dir: str = "",
    output_dir: str = "",
) -> str | None:
    """Locate or auto-provision the isolated portable Python 3.11 + Open3D executable.

    Provisioning unpacks ``<share>\\.cluster\\bridge_runtime\\bridge_runtime_win_amd64_v1.zip``
    once into ``%LOCALAPPDATA%\\AutoMetashape\\bridge_runtime_v<version>_<sha8>`` (outside repo
    and outside local NVMe scratch staging). Requires zero system Python, zero admin rights, and
    zero internet access on worker nodes.
    """
    # 1. Explicit environment override
    env_py = os.environ.get("AUTOMETASHAPE_BRIDGE_PYTHON", "").strip()
    if env_py and _verify_bridge_python(env_py):
        return env_py

    cache_base = _local_runtime_base_dir()
    allow_unverified = os.environ.get("AUTOMETASHAPE_ALLOW_UNVERIFIED_BRIDGE", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )

    # 2. Check shared NAS bundle manifest and auto-provision into local cache if needed
    inspected_manifest_shas: set[str] = set()
    saw_invalid_manifest = False
    for bundle_dir in _candidate_bundle_dirs(network_path, images_dir, output_dir):
        manifest_path = os.path.join(bundle_dir, "manifest.json")
        if not os.path.isfile(manifest_path):
            continue
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                manifest = json.load(f)
            if not isinstance(manifest, dict):
                raise ValueError("manifest root must be a JSON object")
            version = str(manifest.get("version", "1.0.0")).strip()
            filename = str(manifest.get("filename", "")).strip()
            py_rel = str(manifest.get("python_relpath", "python.exe")).strip()
            expected_sha = str(manifest.get("sha256", "")).strip().lower()
        except Exception as exc:
            saw_invalid_manifest = True
            print(f"  [ICP Runtime] Warning: unreadable manifest at {manifest_path}: {exc}", flush=True)
            continue

        if expected_sha and not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            saw_invalid_manifest = True
            print(f"  [ICP Runtime] [WARNING] Invalid sha256 format in {manifest_path}; skipping.", flush=True)
            continue
        if not expected_sha and not allow_unverified:
            saw_invalid_manifest = True
            print(
                f"  [ICP Runtime] [WARNING] Refusing unverified runtime manifest without sha256 at {manifest_path} "
                "(set AUTOMETASHAPE_ALLOW_UNVERIFIED_BRIDGE=1 to override).",
                flush=True,
            )
            continue
        if expected_sha:
            inspected_manifest_shas.add(expected_sha)

        zip_path = _resolve_contained_relpath(bundle_dir, filename)
        if zip_path is None:
            print(f"  [ICP Runtime] [WARNING] Unsafe archive filename in {manifest_path}: {filename!r}", flush=True)
            continue

        safe_ver = re.sub(r"[^0-9A-Za-z._-]", "_", version)
        sha_suffix = f"_{expected_sha[:8]}" if expected_sha else ""
        target_dir = os.path.join(cache_base, f"{_DEFAULT_RUNTIME_DIRNAME}_v{safe_ver}{sha_suffix}")
        target_py = _resolve_contained_relpath(target_dir, py_rel)
        if target_py is None:
            print(f"  [ICP Runtime] [WARNING] Unsafe python_relpath in {manifest_path}: {py_rel!r}", flush=True)
            continue

        def _marker_matches(runtime_dir: str, exp_sha: str = expected_sha) -> bool:
            if not exp_sha:
                return allow_unverified
            m_file = os.path.join(runtime_dir, ".provisioned_sha256")
            if not os.path.isfile(m_file):
                return False
            try:
                with open(m_file, "r", encoding="utf-8") as mf:
                    return mf.read().strip().lower() == exp_sha
            except OSError:
                return False

        if os.path.isfile(target_py) and _marker_matches(target_dir) and _verify_bridge_python(target_py):
            return target_py

        if not os.path.isfile(zip_path):
            continue

        print(
            f"  [ICP Runtime] Auto-provisioning portable Open3D runtime v{version} from {zip_path} "
            f"into {target_dir} (one-time per worker)...",
            flush=True,
        )
        t_prov = time.time()
        os.makedirs(cache_base, exist_ok=True)
        stage_dir = os.path.join(cache_base, f".staging_bridge_{os.getpid()}_{int(time.time() * 1000)}")
        try:
            if expected_sha:
                actual_sha = _sha256_file(zip_path).lower()
                if actual_sha != expected_sha:
                    print(
                        f"  [ICP Runtime] [WARNING] Checksum mismatch on {zip_path}: "
                        f"expected {expected_sha[:12]}..., got {actual_sha[:12]}...",
                        flush=True,
                    )
                    continue

            os.makedirs(stage_dir, exist_ok=True)
            _safe_extract_zip(zip_path, stage_dir)

            staged_py = _resolve_contained_relpath(stage_dir, py_rel)
            if staged_py is None or not _verify_bridge_python(staged_py):
                print("  [ICP Runtime] [WARNING] Extracted runtime failed Open3D smoke check.", flush=True)
                shutil.rmtree(stage_dir, ignore_errors=True)
                continue

            if expected_sha:
                with open(os.path.join(stage_dir, ".provisioned_sha256"), "w", encoding="utf-8") as mf:
                    mf.write(expected_sha)

            if os.path.isdir(target_dir):
                # Another concurrent worker may have finished installing the exact same verified version
                if _marker_matches(target_dir) and _verify_bridge_python(target_py):
                    shutil.rmtree(stage_dir, ignore_errors=True)
                    return target_py
                shutil.rmtree(target_dir, ignore_errors=True)

            try:
                os.replace(stage_dir, target_dir)
            except OSError:
                if _marker_matches(target_dir) and _verify_bridge_python(target_py):
                    shutil.rmtree(stage_dir, ignore_errors=True)
                    return target_py
                raise

            print(
                f"  [ICP Runtime] [OK] Provisioned portable Open3D runtime v{version} in {time.time() - t_prov:.1f}s.",
                flush=True,
            )
            return target_py
        except Exception as exc:
            print(f"  [ICP Runtime] [WARNING] Provisioning failed ({exc}).", flush=True)
            shutil.rmtree(stage_dir, ignore_errors=True)

    # 3. Fallback: already-cached verified runtime in local cache_base (must pass SHA-256 marker verification)
    if os.path.isdir(cache_base) and (not saw_invalid_manifest or inspected_manifest_shas or allow_unverified):
        for entry in sorted(os.listdir(cache_base), reverse=True):
            if entry.startswith(f"{_DEFAULT_RUNTIME_DIRNAME}_v"):
                rt_dir = os.path.join(cache_base, entry)
                if not allow_unverified:
                    m_file = os.path.join(rt_dir, ".provisioned_sha256")
                    if not os.path.isfile(m_file):
                        continue
                    try:
                        with open(m_file, "r", encoding="utf-8") as mf:
                            cached_sha = mf.read().strip().lower()
                    except OSError:
                        continue
                    if not re.fullmatch(r"[0-9a-f]{64}", cached_sha):
                        continue
                    if inspected_manifest_shas and cached_sha not in inspected_manifest_shas:
                        continue
                for py_sub in ("python.exe", os.path.join("bin", "python3"), os.path.join("bin", "python")):
                    cand = os.path.join(rt_dir, py_sub)
                    if _verify_bridge_python(cand):
                        return cand

    # 4. Developer / standalone workstation fallback (.agents/bridge_venv or system Python with Open3D)
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    for dev_py in (
        os.path.join(repo_root, ".agents", "bridge_venv", "Scripts", "python.exe"),
        os.path.join(repo_root, ".agents", "bridge_venv", "bin", "python3"),
        os.path.join(repo_root, ".agents", "bridge_venv", "bin", "python"),
    ):
        if _verify_bridge_python(dev_py):
            return dev_py

    for cmd_name in ("python3", "python"):
        sys_py = shutil.which(cmd_name)
        if sys_py and "agisoft" not in sys_py.lower() and "metashape" not in sys_py.lower():
            if _verify_bridge_python(sys_py):
                return sys_py

    return None


# ---------------------------------------------------------------------------
# Stage-4 Multi-Island Zero-Neural ICP Orchestration
# ---------------------------------------------------------------------------


def _max_chunk_abs_k4(chunk: Any) -> float:
    sensors = getattr(chunk, "sensors", None) or []
    vals = []
    for s in sensors:
        cal = getattr(s, "calibration", None)
        if cal is not None:
            try:
                vals.append(abs(float(getattr(cal, "k4", 0.0))))
            except (TypeError, ValueError):
                pass
    return max(vals) if vals else 0.0


def _clear_stage0_dense_assets(chunk: Any) -> None:
    """Clear temporary Stage-0 downscale=4 depth maps and point cloud before High MVS."""
    for attr in ("depth_maps", "point_cloud"):
        try:
            if getattr(chunk, attr, None) is not None:
                setattr(chunk, attr, None)
        except Exception:
            pass


def _adaptive_stage0_spacing(chunk: Any, base_spacing: float = 0.04) -> float:
    """Scale Stage-0 point spacing smoothly above 400 m site spans to bound peak RAM on large blocks."""
    try:
        t_mat = getattr(getattr(chunk, "transform", None), "matrix", None)
        if t_mat is None:
            return base_spacing
        coords = []
        for cam in getattr(chunk, "cameras", None) or []:
            if not getattr(cam, "transform", None) or not getattr(cam, "enabled", True):
                continue
            ctr = getattr(cam, "center", None)
            if ctr is None:
                continue
            pos = t_mat.mulp(ctr)
            coords.append((float(pos.x), float(pos.y), float(pos.z)))
        if len(coords) < 2:
            return base_spacing
        dx = max(c[0] for c in coords) - min(c[0] for c in coords)
        dy = max(c[1] for c in coords) - min(c[1] for c in coords)
        dz = max(c[2] for c in coords) - min(c[2] for c in coords)
        span = math.sqrt(dx * dx + dy * dy + dz * dz)
        if span <= 400.0:
            return base_spacing
        return min(0.12, base_spacing + (span - 400.0) / 800.0 * 0.08)
    except Exception:
        return base_spacing


def _build_stage0_cloud(chunk: Any, points_spacing: float = 0.04) -> bool:
    """Build fast downscale=4 uniform-sampled dense cloud purely for ICP registration.

    Using ``uniform_sampling=True, points_spacing=0.04`` cuts PLY size and Open3D peak memory by
    5-10x on large multi-building projects (critical on 32 GB RAM cluster workers) with zero
    accuracy loss because ``icp_worker.py`` downsamples to 5 cm voxels before registration.
    """
    try:
        chunk.buildDepthMaps(
            downscale=4,
            filter_mode=Metashape.FilterMode.ModerateFiltering,
            reuse_depth=False,
        )
        try:
            chunk.buildPointCloud(
                source_data=Metashape.DataSource.DepthMapsData,
                point_colors=True,
                point_confidence=False,
                uniform_sampling=True,
                points_spacing=float(points_spacing),
                keep_depth=False,
            )
        except (TypeError, NameError):
            chunk.buildPointCloud(
                source_data=Metashape.DataSource.DepthMapsData,
                point_colors=True,
                point_confidence=False,
                keep_depth=False,
            )
        pc = getattr(chunk, "point_cloud", None)
        return pc is not None and getattr(pc, "point_count", 0) >= 200
    except Exception as exc:
        print(f"  [ICP Bridge] Stage-0 dense cloud failed on '{chunk.label}': {exc}", flush=True)
        return False


def _compute_island_utm_frame(
    island_chunk: Any,
    main_chunk: Any,
) -> tuple[Any, tuple[float, float, float], int] | None:
    """Compute a local shifted UTM or Polar UPS CRS centered on ``island_chunk`` aligned cameras."""
    aligned = [c for c in island_chunk.cameras if c.transform and c.enabled]
    if not aligned or island_chunk.transform is None or island_chunk.transform.matrix is None:
        return None
    main_crs = getattr(main_chunk, "crs", None)
    if main_crs is None or is_local_or_engineering_crs(main_crs):
        return None
    t_isl = island_chunk.transform.matrix
    ecefs = [t_isl.mulp(c.center) for c in aligned]
    n = len(ecefs)
    origin_ecef = Metashape.Vector(
        [
            sum(p.x for p in ecefs) / n,
            sum(p.y for p in ecefs) / n,
            sum(p.z for p in ecefs) / n,
        ]
    )
    try:
        # Always project ECEF via EPSG::4326 so projected main_chunk CRS (e.g. UTM/VN-2000) never corrupts lon/lat
        wgs84 = Metashape.CoordinateSystem("EPSG::4326")
        origin_wgs = wgs84.project(origin_ecef)
        epsg = compute_metric_epsg(float(origin_wgs.x), float(origin_wgs.y))
        utm_crs = Metashape.CoordinateSystem(f"EPSG::{epsg}")
        origin_utm = utm_crs.project(origin_ecef)
        shift_xyz = (
            round(float(origin_utm.x) / 100.0) * 100.0,
            round(float(origin_utm.y) / 100.0) * 100.0,
            round(float(origin_utm.z) / 200.0) * 200.0,
        )
        return utm_crs, shift_xyz, epsg
    except Exception:
        return None


def _merge_chunks_preserve_poses(doc: Any, chunk_keys: list[int]) -> Any:
    """Merge chunks with merge_tiepoints=False (safe when zero cross-chunk SIFT pairs exist)."""
    doc.mergeChunks(chunks=chunk_keys, merge_tiepoints=False)
    return doc.chunks[-1]


def _camera_stable_identity(cam: Any) -> tuple[str, Any]:
    """Return a path-based stable camera identity immune to key renumbering across chunk.copy()."""
    photo = getattr(cam, "photo", None)
    path = getattr(photo, "path", "") if photo is not None else ""
    if path:
        return ("path", os.path.normcase(os.path.abspath(path)))
    return ("key", int(cam.key))


def _isolate_coherent_sub_islands(
    chunk: Any,
    label_prefix: str,
    temp_chunks: list[Any],
    min_cams: int = 12,
    edge_min: int = 15,
) -> list[tuple[str, Any]]:
    """Enforce single coherent tie-point island integrity on an ICP candidate chunk.

    Prevents detached internal fragments created during independent rescue alignment (e.g. a
    32-camera rescue chunk shattering into ``[19, 8, 5]`` with zero shared tie tracks) from
    corrupting the Stage-0 dense cloud or leaking shifted ghost cameras into ``mergeChunks()``.

    - Strips unaligned/disabled cameras and any internal sub-island smaller than ``min_cams``.
    - Splits multiple sizable (``>= min_cams``) disconnected internal sub-islands into isolated
      candidate chunks so each undergoes its own Sim(3) ICP registration and Pre-MVS Quality Gate.
    - Leaves tie-point-less chunks (e.g. lightweight mock chunks in unit tests) untouched.
    """
    tp = getattr(chunk, "tie_points", None)
    raw_pts = getattr(tp, "points", None) if tp is not None else None
    projs = getattr(tp, "projections", None) if tp is not None else None
    if tp is None or not raw_pts or projs is None:
        return [(label_prefix, chunk)]

    islands = build_tie_point_islands(
        chunk,
        edge_min=edge_min,
        cut_weak_hinges=True,
        min_bridge_cams=min_cams,
    )
    valid_islands = [comp for comp in islands if len(comp) >= min_cams]
    if not valid_islands:
        print(
            f"  [ICP Bridge] {label_prefix} shattered into sub-threshold fragments "
            f"{[len(x) for x in islands]} (< {min_cams} cams) — skipping.",
            flush=True,
        )
        return []

    by_key = {c.key: c for c in chunk.cameras}
    if len(islands) == 1:
        keep_keys = set(valid_islands[0])
        stale_cams = [c for c in chunk.cameras if c.key not in keep_keys]
        if stale_cams:
            chunk.remove(stale_cams)
        return [(label_prefix, chunk)]

    pruned_frag_cams = sum(len(x) for x in islands if len(x) < min_cams)
    print(
        f"  [ICP Bridge] {label_prefix} split internally into {[len(x) for x in islands]}; "
        f"isolating {len(valid_islands)} coherent sub-island(s) (>={min_cams} cams) and "
        f"pruning {pruned_frag_cams} detached fragment camera(s).",
        flush=True,
    )

    isolated: list[tuple[str, Any]] = []

    # Copy out secondary sizable (>= min_cams) internal sub-islands BEFORE pruning the primary chunk
    for sub_idx, comp in enumerate(valid_islands[1:], 2):
        keep_ids = {_camera_stable_identity(by_key[k]) for k in comp if k in by_key}
        sub_ch = chunk.copy()
        sub_ch.label = f"{chunk.label}_sub{sub_idx}"
        temp_chunks.append(sub_ch)
        rm_sub = [c for c in sub_ch.cameras if _camera_stable_identity(c) not in keep_ids]
        if rm_sub:
            sub_ch.remove(rm_sub)
        if hasattr(sub_ch, "updateTransform"):
            try:
                sub_ch.updateTransform()
            except Exception:
                pass
        try:
            optimize_cameras_no_k4(sub_ch, tiepoint_covariance=True)
        except Exception as exc:
            print(f"  [ICP Bridge] {label_prefix}_sub{sub_idx} optimization note: {exc}", flush=True)
        for _fn in ("updateTransform", "resetRegion"):
            if hasattr(sub_ch, _fn):
                try:
                    getattr(sub_ch, _fn)()
                except Exception:
                    pass
        isolated.append((f"{label_prefix}_sub{sub_idx}", sub_ch))

    # Prune primary chunk down to strictly valid_islands[0] (removes secondary blocks, <min_cams
    # rogue fragments, and unaligned/disabled cameras) and re-optimize cleanly
    primary_keys = set(valid_islands[0])
    rm_primary = [c for c in chunk.cameras if c.key not in primary_keys]
    if rm_primary:
        chunk.remove(rm_primary)
    if hasattr(chunk, "updateTransform"):
        try:
            chunk.updateTransform()
        except Exception:
            pass
    try:
        optimize_cameras_no_k4(chunk, tiepoint_covariance=True)
    except Exception as exc:
        print(f"  [ICP Bridge] {label_prefix} post-prune optimization note: {exc}", flush=True)
    for _fn in ("updateTransform", "resetRegion"):
        if hasattr(chunk, _fn):
            try:
                getattr(chunk, _fn)()
            except Exception:
                pass

    primary_label = f"{label_prefix}_sub1" if len(valid_islands) > 1 else label_prefix
    return [(primary_label, chunk)] + isolated


def _should_disable_island_rolling_shutter(chunk_obj: Any, global_rolling_shutter: bool) -> bool:
    """Return True for close-range orbits (<25m AGL) where RS collapses scale; False for high-altitude surveys."""
    if not global_rolling_shutter:
        return True
    cam_crs = get_camera_crs(chunk_obj)
    cam_vert_m = crs_vertical_unit_to_meters(cam_crs)
    cam_is_geocentric = cam_crs is not None and classify_crs(cam_crs) == "geocentric"
    agl_vals: list[float] = []
    msl_vals: list[float] = []
    for c in getattr(chunk_obj, "cameras", None) or []:
        res = _camera_altitude_with_frame(c, vert_unit_m=cam_vert_m, is_geocentric=cam_is_geocentric)
        if res is None:
            continue
        alt, frame = res
        if frame == "agl":
            agl_vals.append(alt)
        else:
            msl_vals.append(alt)
    if agl_vals:
        return _median(agl_vals) < 25.0
    if msl_vals:
        # Never compare raw MSL elevation to 25m; estimate height above tie-point ground if available
        pts_obj = getattr(getattr(chunk_obj, "tie_points", None), "points", None)
        crs = cam_crs if (cam_crs is not None and hasattr(cam_crs, "project")) else getattr(chunk_obj, "crs", None)
        t_mat = getattr(getattr(chunk_obj, "transform", None), "matrix", None)
        if pts_obj and crs is not None and t_mat is not None and hasattr(crs, "project"):
            try:
                tie_is_geocentric = classify_crs(crs) == "geocentric"
                vert_scale = crs_vertical_unit_to_meters(crs)
                n_pts = len(pts_obj) if hasattr(pts_obj, "__len__") else 0
                if n_pts > 0 and hasattr(pts_obj, "__getitem__"):
                    step = max(1, n_pts // 500)
                    sample_iter = (pts_obj[idx] for idx in range(0, n_pts, step))
                else:
                    sample_iter = itertools.islice(pts_obj, 0, 50000, 100)
                tie_zs: list[float] = []
                for pt in sample_iter:
                    if not getattr(pt, "valid", True):
                        continue
                    coord = getattr(pt, "coord", None)
                    w = float(getattr(coord, "w", 1.0))
                    if coord is None or abs(w) <= 1e-12:
                        continue
                    p_local = Metashape.Vector([coord.x / w, coord.y / w, coord.z / w])
                    p_crs = crs.project(t_mat.mulp(p_local))
                    if tie_is_geocentric:
                        px, py, pz = float(p_crs.x), float(p_crs.y), float(p_crs.z)
                        if math.isfinite(px) and math.isfinite(py) and math.isfinite(pz):
                            tie_zs.append(math.sqrt(px * px + py * py + pz * pz) - 6371000.0)
                    else:
                        pz = float(p_crs.z) * vert_scale
                        if math.isfinite(pz):
                            tie_zs.append(pz)
                    if len(tie_zs) >= 500:
                        break
                if len(tie_zs) >= 20:
                    rel_h = _median(msl_vals) - _median(tie_zs)
                    return rel_h < 25.0
            except Exception:
                pass
        return True
    return True


def _extract_island_meta_str(meta_obj: Any, key: str) -> str:
    if meta_obj is None:
        return ""
    try:
        val = meta_obj.get(key) if hasattr(meta_obj, "get") else meta_obj[key]
    except Exception:
        return ""
    return val.strip() if isinstance(val, str) else ""


def _apply_island_rolling_shutter_policy(chunk_obj: Any, global_rolling_shutter: bool) -> None:
    if Metashape is None or not hasattr(Metashape, "Shutter"):
        return
    shutter_model = getattr(Metashape.Shutter, "Model", None)
    if shutter_model is None:
        return
    dis_val = getattr(shutter_model, "Disabled", None)
    reg_val = getattr(shutter_model, "Regularized", None)
    sensors = list(getattr(chunk_obj, "sensors", None) or [])
    if not sensors:
        return
    if _should_disable_island_rolling_shutter(chunk_obj, global_rolling_shutter):
        for sensor in sensors:
            try:
                sensor.rolling_shutter = dis_val
            except Exception:
                pass
        return

    sensor_cam_map: dict[Any, Any] = {}
    for cam in getattr(chunk_obj, "cameras", None) or []:
        c_sensor = getattr(cam, "sensor", None)
        if c_sensor is None:
            continue
        s_key = getattr(c_sensor, "key", None)
        if s_key is None:
            s_key = id(c_sensor)
        if s_key not in sensor_cam_map:
            sensor_cam_map[s_key] = cam

    for sensor in sensors:
        s_key = getattr(sensor, "key", None)
        if s_key is None:
            s_key = id(sensor)
        cam = sensor_cam_map.get(s_key)
        s_meta = getattr(sensor, "meta", None)
        cam_photo = getattr(cam, "photo", None) if cam is not None else None
        cam_meta = getattr(cam_photo, "meta", None) if cam_photo is not None else None
        make = _extract_island_meta_str(s_meta, "Exif/Make") or _extract_island_meta_str(cam_meta, "Exif/Make")
        model = _extract_island_meta_str(s_meta, "Exif/Model") or _extract_island_meta_str(cam_meta, "Exif/Model")
        xmp_shutter = (
            _extract_island_meta_str(s_meta, "DJI/ShutterType")
            or _extract_island_meta_str(cam_meta, "DJI/ShutterType")
            or None
        )
        cam_path = getattr(cam_photo, "path", None) if cam_photo is not None else None
        if not xmp_shutter and isinstance(cam_path, str) and os.path.isfile(cam_path):
            xmp_shutter = parse_xmp_telemetry(cam_path).get("shutter_type")
        raw_label = getattr(sensor, "label", None)
        s_label = raw_label.strip() if isinstance(raw_label, str) else ""
        if make or model or xmp_shutter or s_label:
            is_rolling = (
                classify_sensor_shutter(make=make, model=model, xmp_shutter=xmp_shutter, label=s_label) == "rolling"
            )
        else:
            is_rolling = bool(global_rolling_shutter)
        try:
            sensor.rolling_shutter = reg_val if is_rolling else dis_val
        except Exception:
            pass


def _set_cam_ref_vec(c_ref: Any, attr: str, xyz: tuple[float, float, float]) -> None:
    try:
        if Metashape is not None and hasattr(Metashape, "Vector"):
            setattr(c_ref, attr, Metashape.Vector([float(xyz[0]), float(xyz[1]), float(xyz[2])]))
        else:
            setattr(c_ref, attr, (float(xyz[0]), float(xyz[1]), float(xyz[2])))
    except Exception:
        pass


def _compute_island_probe_span(chunk: Any) -> float:
    """Compute representative UTM->ECEF probe span in meters from island camera footprint."""
    try:
        t_mat = getattr(getattr(chunk, "transform", None), "matrix", None)
        if t_mat is None:
            return 20.0
        coords = []
        for cam in getattr(chunk, "cameras", None) or []:
            if not getattr(cam, "transform", None) or not getattr(cam, "enabled", True):
                continue
            ctr = getattr(cam, "center", None)
            if ctr is None:
                continue
            p = t_mat.mulp(ctr)
            coords.append((float(p.x), float(p.y), float(p.z)))
        if len(coords) < 2:
            return 20.0
        dx = max(c[0] for c in coords) - min(c[0] for c in coords)
        dy = max(c[1] for c in coords) - min(c[1] for c in coords)
        dz = max(c[2] for c in coords) - min(c[2] for c in coords)
        return max(20.0, min(200.0, 0.25 * math.sqrt(dx * dx + dy * dy + dz * dz)))
    except Exception:
        return 20.0


def _lock_tiny_island_intrinsics_from_main(target_ch: Any, main_ch: Any) -> int:
    """Lock calibration on tiny (<30 cam) island sensors matching a >=30-cam calibrated main sensor."""
    main_cams = getattr(main_ch, "cameras", None) or []
    tgt_cams = getattr(target_ch, "cameras", None) or []
    if len(main_cams) < 30 or not (0 < len(tgt_cams) < 30):
        return 0

    def _sig(s: Any) -> tuple[Any, Any, str, float]:
        fl = _parse_float(getattr(s, "focal_length", None))
        return (
            getattr(s, "width", None),
            getattr(s, "height", None),
            str(getattr(s, "model", None) or "").strip(),
            round(fl, 2) if fl is not None else 0.0,
        )

    main_sensors: dict[tuple[Any, Any, str, float], Any] = {}
    for s in getattr(main_ch, "sensors", None) or []:
        if getattr(s, "calibration", None) is not None:
            main_sensors[_sig(s)] = s.calibration

    locked = 0
    for ts in getattr(target_ch, "sensors", None) or []:
        if getattr(ts, "fixed", False):
            continue
        m_cal = main_sensors.get(_sig(ts))
        t_cal = getattr(ts, "calibration", None)
        if m_cal is None or t_cal is None:
            continue
        try:
            for attr in ("f", "cx", "cy", "k1", "k2", "k3", "k4", "p1", "p2", "b1", "b2"):
                if hasattr(m_cal, attr) and hasattr(t_cal, attr):
                    setattr(t_cal, attr, getattr(m_cal, attr))
            ts.calibration = t_cal
            ts.fixed = True
            locked += 1
        except Exception:
            pass
    return locked


def bridge_disconnected_islands(
    doc: Any,
    chunk: Any,
    audit_result: dict[str, Any],
    unaligned_groups: list[list[int]] | None = None,
    anchor_z0: float | None = None,
    network_path: str = "",
    images_dir: str = "",
    output_dir: str = "",
    psx_out: str = "",
    align_downscale: int = 1,
    rolling_shutter: bool = True,
    filter_stationary_points: bool = True,
    guided_matching: bool = True,
    icp_timeout_s: float = 300.0,
    scratch_root: str = "",
    keypoint_limit: int = 60000,
    keypoint_limit_per_mpx: int = 0,
    tiepoint_limit: int | None = None,
    min_island_cams: int = 12,
    run_gradual_selection: bool = False,
    adaptive_fitting: bool = False,
    save_after_merge: bool = True,
) -> tuple[Any, dict[str, Any]]:
    """Register disconnected overlapping islands and unaligned close-range clusters via CPU Open3D ICP.

    Zero-overhead fast path: returns immediately when no bridge candidates or unaligned overlapping
    groups exist. Temporary PLY exports live strictly in ``tempfile.mkdtemp`` outside
    ``output_dir`` / ``local_staging_dir`` and are always cleaned up in a ``finally:`` block.
    """
    bridge_candidates: list[list[int]] = list(audit_result.get("bridge_candidates") or [])
    rescue_groups: list[list[int]] = list(unaligned_groups or [])

    if not bridge_candidates and not rescue_groups:
        return chunk, {"triggered": False, "accepted": 0, "rejected": 0}

    eff_min_cams = max(3, int(min_island_cams))
    total_candidates = len(bridge_candidates) + len(rescue_groups)

    # Pre-check georeferenced CRS BEFORE provisioning Open3D runtime or saving/building Stage-0 MVS clouds;
    # on unreferenced / LOCAL_CS / ENGCRS chunks, still quarantine overlapping aligned candidates to prevent ghosts.
    orig_crs = getattr(chunk, "crs", None)
    is_explicit_local = orig_crs is not None and is_local_or_engineering_crs(orig_crs)
    if is_explicit_local or (orig_crs is None and _compute_island_utm_frame(chunk, chunk) is None):
        by_key = {c.key: c for c in getattr(chunk, "cameras", None) or []}
        quarantined_cnt = 0
        for comp in bridge_candidates:
            for k in comp:
                cam = by_key.get(k)
                if cam is not None:
                    cam.transform = None
                    cam.enabled = False
                    if getattr(cam, "reference", None) is not None:
                        cam.reference.enabled = False
                    quarantined_cnt += 1
        if quarantined_cnt:
            try:
                optimize_cameras_no_k4(chunk, tiepoint_covariance=True)
            except Exception:
                pass
        print(
            "  [ICP Bridge] Chunk has no georeferenced CRS (LOCAL_CS/ENGCRS/unreferenced); "
            f"skipping Stage-4 ICP bridge (quarantined {quarantined_cnt} overlapping cam(s)).",
            flush=True,
        )
        return chunk, {
            "triggered": False,
            "accepted": 0,
            "rejected": total_candidates,
            "reason": "no_georef_crs",
            "quarantined_cameras": quarantined_cnt,
        }

    print(
        f"\n[ICP Bridge] Triggered for {total_candidates} disconnected overlapping island(s) "
        f"({len(bridge_candidates)} aligned + {len(rescue_groups)} unaligned rescue group(s)).",
        flush=True,
    )

    bridge_py = ensure_bridge_runtime(
        network_path=network_path,
        images_dir=images_dir,
        output_dir=output_dir,
    )
    if not bridge_py:
        print(
            "  [ICP Bridge] [WARNING] Portable Open3D runtime not available. Quarantining "
            "unbridged overlapping islands to prevent double-surface ghosting.",
            flush=True,
        )
        by_key = {c.key: c for c in chunk.cameras}
        quarantined_cnt = 0
        for comp in bridge_candidates:
            for k in comp:
                cam = by_key.get(k)
                if cam is not None:
                    cam.transform = None
                    cam.enabled = False
                    if getattr(cam, "reference", None) is not None:
                        cam.reference.enabled = False
                    quarantined_cnt += 1
        if quarantined_cnt:
            try:
                optimize_cameras_no_k4(chunk, tiepoint_covariance=True)
            except Exception:
                pass
        return chunk, {
            "triggered": True,
            "runtime_missing": True,
            "accepted": 0,
            "rejected": total_candidates,
            "quarantined_cameras": quarantined_cnt,
        }

    _cam_identity = _camera_stable_identity

    # Capture stable path-based identities & projected/calibrated GPS priors BEFORE doc.save()
    pre_by_key = {c.key: c for c in chunk.cameras}
    orig_cam_refs_by_path: dict[
        str, tuple[tuple[float, float, float] | None, bool, tuple[float, float, float] | None]
    ] = {}
    for c in chunk.cameras:
        c_path = getattr(getattr(c, "photo", None), "path", "") or ""
        c_ref = getattr(c, "reference", None)
        if not c_path or c_ref is None:
            continue
        norm_p = os.path.normcase(os.path.abspath(c_path))
        loc = getattr(c_ref, "location", None)
        loc_xyz = None
        if loc is not None:
            try:
                loc_xyz = (float(loc.x), float(loc.y), float(loc.z))
            except Exception:
                loc_xyz = None
        acc = getattr(c_ref, "accuracy", None)
        acc_xyz = None
        if acc is not None:
            try:
                acc_xyz = (float(acc.x), float(acc.y), float(acc.z))
            except Exception:
                acc_xyz = None
        orig_cam_refs_by_path[norm_p] = (loc_xyz, bool(getattr(c_ref, "enabled", True)), acc_xyz)

    main_keep_keys: set[int] = set(audit_result.get("main_island") or [])
    main_keep_ids = {_cam_identity(pre_by_key[k]) for k in main_keep_keys if k in pre_by_key}
    distant_comp_ids: list[set[tuple[str, Any]]] = [
        {_cam_identity(pre_by_key[k]) for k in dist_comp if k in pre_by_key}
        for dist_comp in (audit_result.get("kept_distant") or [])
        if dist_comp
    ]
    bridge_candidate_ids: list[set[tuple[str, Any]]] = [
        {_cam_identity(pre_by_key[k]) for k in comp if k in pre_by_key} for comp in bridge_candidates
    ]
    rescue_photo_groups: list[list[str]] = []
    for grp in rescue_groups:
        paths = [
            pre_by_key[k].photo.path
            for k in grp
            if k in pre_by_key and getattr(pre_by_key[k], "photo", None) and pre_by_key[k].photo.path
        ]
        if len(paths) >= eff_min_cams:
            rescue_photo_groups.append(sorted(paths))

    # Ensure document is project-backed before building Stage-0 dense clouds; rebind chunk after save!
    if psx_out and not getattr(doc, "path", ""):
        try:
            doc.save(psx_out)
        except Exception:
            pass

    orig_chunk = getattr(doc, "chunk", None) or (doc.chunks[0] if getattr(doc, "chunks", None) else chunk)

    temp_chunks: list[Any] = []
    distant_chunks: list[Any] = []
    accepted_chunks: list[Any] = []
    filtered_chunk_ids: set[int] = set()
    bridged_cam_paths: set[str] = set()
    island_reports: list[dict[str, Any]] = []

    # Strictly outside local_staging_dir / output_dir so staging sync never uploads temp PLYs;
    # prefer fast NVMe scratch_root over C:\%TEMP% to avoid OS-drive spill on large multi-building projects.
    icp_temp_base = scratch_root if (scratch_root and os.path.isdir(scratch_root)) else None
    _cleanup_stale_icp_temp_dirs(max_age_hours=24.0, temp_root=icp_temp_base)
    tmp_icp_dir = tempfile.mkdtemp(prefix="autometashape_icp_", dir=icp_temp_base)
    try:
        # 1. Build clean isolated initial main chunk + separate distant compound chunks
        ch_main = orig_chunk.copy()
        ch_main.label = "_ICP_Main_Block"
        temp_chunks.append(ch_main)
        remove_from_main = [c for c in ch_main.cameras if _cam_identity(c) not in main_keep_ids]
        if remove_from_main:
            ch_main.remove(remove_from_main)
        for _fn in ("updateTransform", "resetRegion"):
            if hasattr(ch_main, _fn):
                try:
                    getattr(ch_main, _fn)()
                except Exception:
                    pass
        optimize_cameras_no_k4(ch_main, tiepoint_covariance=True)
        if hasattr(ch_main, "resetRegion"):
            try:
                ch_main.resetRegion()
            except Exception:
                pass
        if (
            run_gradual_selection
            and getattr(ch_main, "tie_points", None) is not None
            and getattr(ch_main.tie_points, "points", None)
        ):
            try:
                from autometashape.core.filtering import filter_tie_points

                filter_tie_points(ch_main, adaptive_fitting=bool(adaptive_fitting))
                filtered_chunk_ids.add(id(ch_main))
                if hasattr(ch_main, "resetRegion"):
                    ch_main.resetRegion()
            except Exception as exc:
                print(f"  [ICP Bridge] Main block gradual selection note: {exc}", flush=True)

        for d_idx, d_ids in enumerate(distant_comp_ids, 1):
            if not d_ids:
                continue
            ch_dist = orig_chunk.copy()
            ch_dist.label = f"_ICP_Distant_{d_idx}"
            temp_chunks.append(ch_dist)
            rm_dist = [c for c in ch_dist.cameras if _cam_identity(c) not in d_ids]
            if rm_dist:
                ch_dist.remove(rm_dist)
            _apply_island_rolling_shutter_policy(ch_dist, bool(rolling_shutter))
            if hasattr(ch_dist, "updateTransform"):
                try:
                    ch_dist.updateTransform()
                except Exception:
                    pass
            try:
                optimize_cameras_no_k4(ch_dist, tiepoint_covariance=True)
            except Exception as exc:
                print(f"  [ICP Bridge] Distant #{d_idx} optimization note: {exc}", flush=True)
            if (
                run_gradual_selection
                and getattr(ch_dist, "tie_points", None) is not None
                and getattr(ch_dist.tie_points, "points", None)
            ):
                try:
                    from autometashape.core.filtering import filter_tie_points

                    filter_tie_points(ch_dist, adaptive_fitting=bool(adaptive_fitting))
                    filtered_chunk_ids.add(id(ch_dist))
                except Exception:
                    pass
            for _fn in ("updateTransform", "resetRegion"):
                if hasattr(ch_dist, _fn):
                    try:
                        getattr(ch_dist, _fn)()
                    except Exception:
                        pass
            distant_chunks.append(ch_dist)

        # 2. Prepare all candidate island & rescue chunks BEFORE choosing Stage-0 target backbone
        candidate_chunks: list[tuple[str, Any]] = []
        orig_z0_map = _read_z0_applied_map(orig_chunk)

        for idx, comp_ids in enumerate(bridge_candidate_ids, 1):
            if not comp_ids:
                continue
            ch_isl = orig_chunk.copy()
            ch_isl.label = f"_ICP_Island_{idx}"
            temp_chunks.append(ch_isl)
            to_remove = [c for c in ch_isl.cameras if _cam_identity(c) not in comp_ids]
            if to_remove:
                ch_isl.remove(to_remove)
            # Physics-aware RS policy & tiny-island intrinsic lock from calibrated main block
            _apply_island_rolling_shutter_policy(ch_isl, bool(rolling_shutter))
            _lock_tiny_island_intrinsics_from_main(ch_isl, ch_main)
            if hasattr(ch_isl, "updateTransform"):
                try:
                    ch_isl.updateTransform()
                except Exception:
                    pass
            try:
                optimize_cameras_no_k4(ch_isl, tiepoint_covariance=True)
            except Exception as exc:
                print(f"  [ICP Bridge] Island #{idx} optimization note: {exc}", flush=True)
            for _fn in ("updateTransform", "resetRegion"):
                if hasattr(ch_isl, _fn):
                    try:
                        getattr(ch_isl, _fn)()
                    except Exception:
                        pass
            if (
                run_gradual_selection
                and getattr(ch_isl, "tie_points", None) is not None
                and getattr(ch_isl.tie_points, "points", None)
            ):
                try:
                    from autometashape.core.filtering import filter_tie_points

                    filter_tie_points(ch_isl, adaptive_fitting=bool(adaptive_fitting))
                    filtered_chunk_ids.add(id(ch_isl))
                except Exception:
                    pass
            isl_min_cams = min(eff_min_cams, len(comp_ids))
            isolated_isl = _isolate_coherent_sub_islands(
                ch_isl,
                label_prefix=f"aligned_island_{idx}",
                temp_chunks=temp_chunks,
                min_cams=isl_min_cams,
            )
            if not isolated_isl:
                island_reports.append(
                    {"id": f"aligned_island_{idx}", "passed": False, "reasons": ["no_coherent_subisland"]}
                )
            else:
                if id(ch_isl) in filtered_chunk_ids:
                    for _cid, sub_ch in isolated_isl:
                        filtered_chunk_ids.add(id(sub_ch))
                candidate_chunks.extend(isolated_isl)

        orig_crs_ref = getattr(orig_chunk, "crs", None)
        orig_cam_crs_ref = get_camera_crs(orig_chunk)
        orig_explicit_cam_crs = getattr(orig_chunk, "camera_crs", None)
        has_explicit_cam_crs = _is_valid_override_crs(orig_explicit_cam_crs)
        orig_explicit_marker_crs = getattr(orig_chunk, "marker_crs", None)
        has_explicit_marker_crs = _is_valid_override_crs(orig_explicit_marker_crs)
        orig_cam_crs_kind = classify_crs(orig_cam_crs_ref) if orig_cam_crs_ref is not None else "local"

        for idx, paths in enumerate(rescue_photo_groups, 1):
            ch_res = doc.addChunk()
            ch_res.label = f"_ICP_Rescue_{idx}"
            temp_chunks.append(ch_res)
            ch_res.addPhotos(paths)
            if orig_crs_ref is not None:
                try:
                    ch_res.crs = orig_crs_ref
                except Exception:
                    pass
            if has_explicit_cam_crs:
                try:
                    ch_res.camera_crs = orig_explicit_cam_crs
                except Exception:
                    pass
            if has_explicit_marker_crs:
                try:
                    ch_res.marker_crs = orig_explicit_marker_crs
                except Exception:
                    pass
            # Sync projected/normalized GPS priors & applied TakeoffZ0 map to prevent double shifts
            if orig_z0_map:
                _write_z0_applied_map(ch_res, dict(orig_z0_map))
            for cam in ch_res.cameras:
                c_ref = getattr(cam, "reference", None)
                if c_ref is None:
                    continue
                c_path = getattr(getattr(cam, "photo", None), "path", "") or ""
                norm_p = os.path.normcase(os.path.abspath(c_path)) if c_path else ""
                if norm_p in orig_cam_refs_by_path:
                    orig_loc_xyz, orig_ref_en, orig_acc_xyz = orig_cam_refs_by_path[norm_p]
                    if orig_loc_xyz is not None:
                        _set_cam_ref_vec(c_ref, "location", orig_loc_xyz)
                    c_ref.enabled = orig_ref_en
                    if orig_acc_xyz is not None:
                        _set_cam_ref_vec(c_ref, "accuracy", orig_acc_xyz)
                elif orig_cam_crs_kind == "projected":
                    loc = getattr(c_ref, "location", None)
                    if loc is not None:
                        try:
                            lx, ly, lz = float(loc.x), float(loc.y), float(loc.z)
                            if abs(lx) <= 180.0 and abs(ly) <= 90.0:
                                conv = transform_wgs84_location_to_crs(
                                    (lx, ly, lz), orig_cam_crs_ref, metashape_mod=Metashape
                                )
                                if conv is not None:
                                    _set_cam_ref_vec(c_ref, "location", conv)
                        except Exception:
                            pass

            _apply_island_rolling_shutter_policy(ch_res, bool(rolling_shutter))
            sanitize_camera_gps(ch_res)
            normalize_flight_takeoff_z0(ch_res, anchor_z0_override=anchor_z0)
            eff_tie_limit = int(tiepoint_limit) if tiepoint_limit is not None else (10000 if len(paths) > 150 else 0)
            try:
                ch_res.matchPhotos(
                    downscale=align_downscale,
                    generic_preselection=True,
                    reference_preselection=True,
                    reference_preselection_mode=Metashape.ReferencePreselectionMode.ReferencePreselectionSource,
                    keypoint_limit=int(keypoint_limit),
                    keypoint_limit_per_mpx=int(keypoint_limit_per_mpx),
                    tiepoint_limit=eff_tie_limit,
                    filter_stationary_points=filter_stationary_points,
                    guided_matching=guided_matching,
                )
                ch_res.alignCameras(adaptive_fitting=False)
                al_cnt = sum(1 for c in ch_res.cameras if c.transform and c.enabled)
                if al_cnt < eff_min_cams:
                    print(
                        f"  [ICP Bridge] Rescue group #{idx} aligned only {al_cnt}/{len(ch_res.cameras)} "
                        f"cameras (< {eff_min_cams}) — skipping.",
                        flush=True,
                    )
                    island_reports.append({"id": f"rescue_{idx}", "passed": False, "reasons": ["insufficient_aligned"]})
                    continue
                _apply_island_rolling_shutter_policy(ch_res, bool(rolling_shutter))
                _lock_tiny_island_intrinsics_from_main(ch_res, ch_main)
                optimize_cameras_no_k4(ch_res, tiepoint_covariance=True)
                if (
                    run_gradual_selection
                    and getattr(ch_res, "tie_points", None) is not None
                    and getattr(ch_res.tie_points, "points", None)
                ):
                    try:
                        from autometashape.core.filtering import filter_tie_points

                        filter_tie_points(ch_res, adaptive_fitting=bool(adaptive_fitting))
                        filtered_chunk_ids.add(id(ch_res))
                    except Exception:
                        pass
                isolated_res = _isolate_coherent_sub_islands(
                    ch_res,
                    label_prefix=f"rescue_{idx}",
                    temp_chunks=temp_chunks,
                    min_cams=eff_min_cams,
                )
                if not isolated_res:
                    island_reports.append(
                        {"id": f"rescue_{idx}", "passed": False, "reasons": ["no_coherent_subisland"]}
                    )
                    continue
                if id(ch_res) in filtered_chunk_ids:
                    for _cid, sub_ch in isolated_res:
                        filtered_chunk_ids.add(id(sub_ch))
                candidate_chunks.extend(isolated_res)
            except Exception as exc:
                print(f"  [ICP Bridge] Rescue group #{idx} alignment failed ({exc}) — skipping.", flush=True)
                island_reports.append({"id": f"rescue_{idx}", "passed": False, "reasons": [str(exc)]})

        # 2.5 Dynamic Backbone Promotion: if a rigid rescued/secondary chunk covers substantially wider
        # spatial footprint than initial ch_main, promote it to ch_main BEFORE building Stage-0 target cloud!
        was_promoted = False
        old_main: Any = None
        if candidate_chunks:
            main_crs_ref = get_camera_crs(ch_main)
            metric_crs = _is_metric_crs(main_crs_ref)
            unit_scale = crs_linear_unit_to_meters(main_crs_ref) if metric_crs else 1.0
            main_al = [c for c in ch_main.cameras if getattr(c, "transform", None) and getattr(c, "enabled", True)]
            main_score, main_cells, main_n, main_has_sp = compute_block_backbone_score(
                main_al, metric_crs=metric_crs, unit_to_m=unit_scale, crs=main_crs_ref
            )
            if main_has_sp:
                best_promo: tuple[int, str, Any, float, int, int] | None = None
                for c_idx, (c_id, ch_cand) in enumerate(candidate_chunks):
                    cand_al = [
                        c for c in ch_cand.cameras if getattr(c, "transform", None) and getattr(c, "enabled", True)
                    ]
                    if len(cand_al) < eff_min_cams:
                        continue
                    c_score, c_cells, c_n, c_has_sp = compute_block_backbone_score(
                        cand_al, metric_crs=metric_crs, unit_to_m=unit_scale, crs=main_crs_ref
                    )
                    if not c_has_sp:
                        continue
                    _, cand_strong_adj = _build_tie_point_graph_and_islands(ch_cand, cut_weak_hinges=False)
                    rig = _evaluate_island_rigidity(
                        ch_cand,
                        [c.key for c in cand_al],
                        {c.key: c for c in cand_al},
                        strong_adj=cand_strong_adj,
                    )
                    if not rig["is_rigid"] or rig.get("is_catastrophic", False):
                        continue
                    if c_cells >= max(2 * main_cells, main_cells + 2) and c_score > 1.25 * main_score:
                        if best_promo is None or (c_score, c_n) > (best_promo[3], best_promo[5]):
                            best_promo = (c_idx, c_id, ch_cand, c_score, c_cells, c_n)

                if best_promo is not None:
                    b_idx, b_id, ch_best, b_score, b_cells, b_n = best_promo
                    print(
                        f"  [ICP Bridge] Promoting wider-coverage block '{b_id}' "
                        f"({b_n} cams, {b_cells} cells, score={b_score:.1f}) as primary target backbone; "
                        f"demoting compact block ({main_n} cams, {main_cells} cells, score={main_score:.1f}) "
                        "to secondary candidate.",
                        flush=True,
                    )
                    old_main = ch_main
                    ch_main = ch_best
                    was_promoted = True
                    # Harden newly promoted backbone via gradual selection & re-optimize if needed
                    if (
                        run_gradual_selection
                        and id(ch_main) not in filtered_chunk_ids
                        and getattr(ch_main, "tie_points", None) is not None
                        and getattr(ch_main.tie_points, "points", None)
                    ):
                        try:
                            from autometashape.core.filtering import filter_tie_points

                            filter_tie_points(ch_main, adaptive_fitting=bool(adaptive_fitting))
                            filtered_chunk_ids.add(id(ch_main))
                            optimize_cameras_no_k4(ch_main, tiepoint_covariance=True)
                            if hasattr(ch_main, "resetRegion"):
                                ch_main.resetRegion()
                        except Exception as exc:
                            print(f"  [ICP Bridge] Promoted backbone gradual selection note: {exc}", flush=True)
                    if has_explicit_marker_crs:
                        try:
                            ch_main.marker_crs = orig_explicit_marker_crs
                        except Exception:
                            pass
                    orig_markers = list(getattr(orig_chunk, "markers", None) or [])
                    existing_mk_labels = {
                        str(getattr(m, "label", "") or "") for m in (getattr(ch_main, "markers", None) or [])
                    }
                    if orig_markers and hasattr(ch_main, "addMarker"):
                        new_cam_by_path: dict[str, Any] = {}
                        for nc in getattr(ch_main, "cameras", None) or []:
                            np_path = getattr(getattr(nc, "photo", None), "path", "") or ""
                            if np_path:
                                new_cam_by_path[os.path.normcase(os.path.abspath(np_path))] = nc
                        for mk in orig_markers:
                            mk_label = str(getattr(mk, "label", "") or "")
                            if mk_label and mk_label in existing_mk_labels:
                                continue
                            try:
                                new_mk = ch_main.addMarker()
                                if hasattr(mk, "label"):
                                    new_mk.label = mk.label
                                    if mk_label:
                                        existing_mk_labels.add(mk_label)
                                if hasattr(mk, "reference") and hasattr(new_mk, "reference"):
                                    if getattr(mk.reference, "location", None) is not None:
                                        new_mk.reference.location = mk.reference.location
                                    if getattr(mk.reference, "accuracy", None) is not None:
                                        new_mk.reference.accuracy = mk.reference.accuracy
                                    new_mk.reference.enabled = getattr(mk.reference, "enabled", True)
                                old_projs = getattr(mk, "projections", None)
                                new_projs = getattr(new_mk, "projections", None)
                                if old_projs is not None and new_projs is not None and hasattr(old_projs, "keys"):
                                    for old_cam in old_projs.keys():
                                        op = getattr(getattr(old_cam, "photo", None), "path", "") or ""
                                        if not op:
                                            continue
                                        mapped_cam = new_cam_by_path.get(os.path.normcase(os.path.abspath(op)))
                                        if mapped_cam is not None:
                                            new_projs[mapped_cam] = old_projs[old_cam]
                            except Exception:
                                pass
                        if hasattr(ch_main, "updateTransform"):
                            try:
                                ch_main.updateTransform()
                            except Exception:
                                pass
                    if len(main_al) >= eff_min_cams:
                        candidate_chunks[b_idx] = ("demoted_initial_main", old_main)
                    else:
                        candidate_chunks.pop(b_idx)

        _stage0_spacings: dict[int, float] = {}

        def _run_stage0(target_chunk: Any) -> bool:
            spacing = _adaptive_stage0_spacing(target_chunk)
            _stage0_spacings[getattr(target_chunk, "key", id(target_chunk))] = spacing
            if spacing > 0.041:
                try:
                    return bool(_build_stage0_cloud(target_chunk, points_spacing=spacing))
                except TypeError:
                    pass
            return bool(_build_stage0_cloud(target_chunk))

        # 2.6 Build Stage-0 Medium dense cloud on the selected primary target backbone (fallback to old_main if needed)
        print(
            f"  [ICP Bridge] Building Stage-0 Medium (downscale=4) target cloud on main block "
            f"({len(ch_main.cameras)} cameras)...",
            flush=True,
        )
        stage0_ok = _run_stage0(ch_main)
        if not stage0_ok and was_promoted and old_main is not None:
            print(
                "  [ICP Bridge] [WARNING] Promoted backbone Stage-0 dense cloud failed; "
                "falling back cleanly to initial main block.",
                flush=True,
            )
            failed_promo = ch_main
            ch_main = old_main
            was_promoted = False
            candidate_chunks = [
                (cid, ch) for cid, ch in candidate_chunks if ch is not old_main and ch is not failed_promo
            ]
            stage0_ok = _run_stage0(ch_main)

        if not stage0_ok:
            print(
                "  [ICP Bridge] [WARNING] Main block Stage-0 dense cloud failed; "
                "proceeding cleanly with main block only.",
                flush=True,
            )
            _clear_stage0_dense_assets(ch_main)
            if distant_chunks:
                for _dc in distant_chunks:
                    _clear_stage0_dense_assets(_dc)
                fallback_chunk = _merge_chunks_preserve_poses(doc, [ch_main.key] + [c.key for c in distant_chunks])
                fallback_chunk.label = "Production_Reconstruction"
                to_drop_fail = [orig_chunk] + temp_chunks
            else:
                ch_main.label = "Production_Reconstruction"
                fallback_chunk = ch_main
                to_drop_fail = [orig_chunk] + [c for c in temp_chunks if c is not ch_main]
            doc.remove(to_drop_fail)
            doc.chunk = fallback_chunk
            return fallback_chunk, {"triggered": True, "accepted": 0, "rejected": len(candidate_chunks)}

        # 3. Register candidates in BFS frontier waves against accepted pool (main + stitched transitive blocks)
        target_ply_cache: dict[tuple[Any, int, tuple[float, float, float]], str] = {}
        stage0_built: dict[str, bool] = {}
        attempted_targets: dict[str, set[Any]] = {isl_id: set() for isl_id, _ch in candidate_chunks}
        failed_main_ids: set[str] = set()
        last_failure_reasons: dict[str, list[str]] = {}
        accepted_pool: list[Any] = [ch_main]
        main_spacing = _stage0_spacings.get(getattr(ch_main, "key", id(ch_main)), 0.04)

        def _chunk_overlap_with(ch_a: Any, ch_b: Any) -> float | None:
            b_crs = get_camera_crs(ch_a) or get_camera_crs(ch_b)
            m_crs = _is_metric_crs(b_crs)
            u_m = crs_linear_unit_to_meters(b_crs) if m_crs else 1.0
            cams_a = [c for c in getattr(ch_a, "cameras", None) or [] if c.transform and c.enabled]
            cams_b = [c for c in getattr(ch_b, "cameras", None) or [] if c.transform and c.enabled]
            bounds_a = _compute_block_bounds_enu(cams_a, metric_crs=m_crs, unit_to_m=u_m, crs=b_crs)
            bounds_b = _compute_block_bounds_enu(cams_b, metric_crs=m_crs, unit_to_m=u_m, crs=b_crs)
            if bounds_a is None or bounds_b is None:
                return None
            return _symmetric_bounds_overlap_ratio(
                cams_a,
                bounds_a,
                cams_b,
                bounds_b,
                metric_crs=m_crs,
                overlap_margin_m=35.0,
                unit_to_m=u_m,
                crs=b_crs,
            )

        def _pick_target_for(isl_id: str, ch_isl: Any) -> Any | None:
            if isl_id in failed_main_ids:
                return None
            tried = attempted_targets.setdefault(isl_id, set())
            best_target: Any | None = None
            best_ov = -1.0
            for pool_ch in accepted_pool:
                p_key = getattr(pool_ch, "key", id(pool_ch))
                if p_key in tried:
                    continue
                ov = _chunk_overlap_with(pool_ch, ch_isl)
                if ov is None:
                    if pool_ch is ch_main:
                        return pool_ch
                    continue
                if pool_ch is ch_main and ov >= 0.30:
                    return pool_ch
                if ov >= 0.30 and ov > best_ov:
                    best_ov = ov
                    best_target = pool_ch
            return best_target

        pending = list(candidate_chunks)
        while pending:
            next_pending: list[tuple[str, Any]] = []
            accepted_in_pass = 0
            attempted_in_pass = 0
            for isl_id, ch_isl in pending:
                tgt_ch = _pick_target_for(isl_id, ch_isl)
                if tgt_ch is None:
                    if isl_id not in failed_main_ids:
                        next_pending.append((isl_id, ch_isl))
                    continue
                attempted_targets[isl_id].add(getattr(tgt_ch, "key", id(tgt_ch)))
                attempted_in_pass += 1
                al_cams = [c for c in ch_isl.cameras if c.transform and c.enabled]
                print(
                    f"  [ICP Bridge] Registering {isl_id} ({len(al_cams)} aligned cameras)...",
                    flush=True,
                )
                if isl_id not in stage0_built:
                    stage0_built[isl_id] = _run_stage0(ch_isl)
                if not stage0_built[isl_id]:
                    island_reports.append({"id": isl_id, "passed": False, "reasons": ["stage0_cloud_failed"]})
                    continue

                isl_spacing = _stage0_spacings.get(getattr(ch_isl, "key", id(ch_isl)), 0.04)
                tgt_spacing = _stage0_spacings.get(getattr(tgt_ch, "key", id(tgt_ch)), main_spacing)
                pair_spacing = max(tgt_spacing, isl_spacing)

                utm_info = _compute_island_utm_frame(ch_isl, tgt_ch)
                if utm_info is None:
                    island_reports.append({"id": isl_id, "passed": False, "reasons": ["no_utm_frame"]})
                    continue
                utm_crs, shift_xyz, epsg = utm_info
                shift_vec = Metashape.Vector(list(shift_xyz))

                tgt_cache_key = (getattr(tgt_ch, "key", id(tgt_ch)), epsg, shift_xyz)
                mis_ply = target_ply_cache.get(tgt_cache_key)
                if mis_ply is None or not os.path.isfile(mis_ply):
                    tgt_tag = str(getattr(tgt_ch, "key", id(tgt_ch))).replace("-", "_")
                    mis_ply = os.path.join(tmp_icp_dir, f"target_{tgt_tag}_{epsg}_{len(target_ply_cache)}_utm.ply")
                    try:
                        tgt_ch.exportPointCloud(
                            path=mis_ply,
                            source_data=Metashape.DataSource.PointCloudData,
                            format=Metashape.PointCloudFormat.PointCloudFormatPLY,
                            crs=utm_crs,
                            shift=shift_vec,
                            save_point_normal=True,
                            save_point_color=True,
                            binary=True,
                        )
                        target_ply_cache[tgt_cache_key] = mis_ply
                    except Exception as exc:
                        print(f"  [ICP Bridge] Target PLY export failed for {isl_id}: {exc}", flush=True)
                        island_reports.append({"id": isl_id, "passed": False, "reasons": [f"ply_export:{exc}"]})
                        continue

                isl_ply = os.path.join(tmp_icp_dir, f"{isl_id}_source_utm.ply")
                res_json = os.path.join(tmp_icp_dir, f"{isl_id}_result.json")

                try:
                    ch_isl.exportPointCloud(
                        path=isl_ply,
                        source_data=Metashape.DataSource.PointCloudData,
                        format=Metashape.PointCloudFormat.PointCloudFormatPLY,
                        crs=utm_crs,
                        shift=shift_vec,
                        save_point_normal=True,
                        save_point_color=True,
                        binary=True,
                    )
                except Exception as exc:
                    print(f"  [ICP Bridge] PLY export failed for {isl_id}: {exc}", flush=True)
                    island_reports.append({"id": isl_id, "passed": False, "reasons": [f"ply_export:{exc}"]})
                    continue

                def _reject_or_defer(
                    rlist: list[str],
                    _isl_id: str = isl_id,
                    _tgt_ch: Any = tgt_ch,
                    _ch_isl: Any = ch_isl,
                    _next_pending: list[Any] = next_pending,
                ) -> None:
                    last_failure_reasons[_isl_id] = list(rlist)
                    if _tgt_ch is ch_main:
                        failed_main_ids.add(_isl_id)
                        island_reports.append({"id": _isl_id, "passed": False, "reasons": list(rlist)})
                    else:
                        _next_pending.append((_isl_id, _ch_isl))

                try:
                    proc = subprocess.run(
                        [
                            bridge_py,
                            "-s",
                            _ICP_WORKER_SCRIPT,
                            "--target",
                            mis_ply,
                            "--source",
                            isl_ply,
                            "--output",
                            res_json,
                            "--stage0-spacing",
                            f"{pair_spacing:.4f}",
                            "--colored-refine",
                        ],
                        env=_clean_bridge_env(),
                        timeout=icp_timeout_s,
                    )
                    if proc.returncode != 0 or not os.path.isfile(res_json):
                        _reject_or_defer([f"worker_rc_{proc.returncode}"])
                        continue
                    with open(res_json, "r", encoding="utf-8") as f:
                        metrics = json.load(f)
                except Exception as exc:
                    print(f"  [ICP Bridge] Worker failed for {isl_id}: {exc}", flush=True)
                    _reject_or_defer([f"worker_error:{exc}"])
                    continue
                finally:
                    if os.path.isfile(isl_ply):
                        try:
                            os.remove(isl_ply)
                        except OSError:
                            pass

                max_k4 = _max_chunk_abs_k4(ch_isl)
                passed, reasons = evaluate_icp_quality_gate(
                    metrics,
                    max_abs_k4=max_k4,
                    require_transform=True,
                    stage0_spacing_m=pair_spacing,
                )
                if not passed:
                    print(
                        f"  [ICP Quality Gate] Deferred/Rejected {isl_id} vs target: {', '.join(reasons)}",
                        flush=True,
                    )
                    _reject_or_defer(list(reasons) if reasons else ["quality_gate_failed"])
                    continue

                isl_probe_span = _compute_island_probe_span(ch_isl)
                t_ecef_list, fit_mm = convert_utm_transform_to_ecef(
                    metrics["T_enu"], utm_crs, shift_xyz, probe_span_m=isl_probe_span
                )
                if not math.isfinite(fit_mm) or fit_mm > 50.0:
                    print(
                        f"  [ICP Quality Gate] REJECTED {isl_id}: UTM->ECEF fit error {fit_mm:.2f}mm > 50.0mm.",
                        flush=True,
                    )
                    _reject_or_defer([f"utm_ecef_fit:{fit_mm:.2f}mm"])
                    continue
                print(
                    f"  [ICP Quality Gate] PASSED {isl_id} (EPSG::{epsg}, UTM->ECEF={fit_mm:.3f}mm): "
                    f"fit(<15cm)={metrics['fitness_15cm'] * 100:.1f}%, "
                    f"MedErr={metrics['median_15cm_m'] * 100:.2f}cm, "
                    f"scale={metrics['scale']:.5f}, tilt={metrics.get('tilt_deg', 0.0):.2f}deg.",
                    flush=True,
                )
                ch_isl.transform.matrix = Metashape.Matrix(t_ecef_list) * ch_isl.transform.matrix
                accepted_chunks.append(ch_isl)
                accepted_pool.append(ch_isl)
                accepted_in_pass += 1
                for cam in ch_isl.cameras:
                    if getattr(cam, "photo", None) and cam.photo.path:
                        bridged_cam_paths.add(os.path.normcase(os.path.abspath(cam.photo.path)))
                island_reports.append({"id": isl_id, "passed": True, "fit_mm": fit_mm, "metrics": metrics})

            if not next_pending:
                break
            if accepted_in_pass == 0 and attempted_in_pass == 0:
                for rem_id, _rem_ch in next_pending:
                    if not any(rep.get("id") == rem_id for rep in island_reports):
                        island_reports.append(
                            {
                                "id": rem_id,
                                "passed": False,
                                "reasons": last_failure_reasons.get(rem_id, ["no_passing_icp_target"]),
                            }
                        )
                break
            pending = next_pending

        # 4. Merge accepted & distant chunks with ch_main (or keep clean ch_main alone) and clean up temp chunks
        merge_sources = accepted_chunks + distant_chunks
        if merge_sources:
            # Clear temporary Stage-0 dense clouds & depth maps BEFORE mergeChunks so they are never copied/merged
            _clear_stage0_dense_assets(ch_main)
            for _mc in merge_sources:
                _clear_stage0_dense_assets(_mc)

            # Deduplicate GCP markers present on ch_main from secondary merge_sources before merging
            main_mk_labels = {
                str(getattr(m, "label", "") or "")
                for m in (getattr(ch_main, "markers", None) or [])
                if getattr(m, "label", None)
            }
            if main_mk_labels:
                for _mc in merge_sources:
                    mc_markers = list(getattr(_mc, "markers", None) or [])
                    dup_markers = [m for m in mc_markers if str(getattr(m, "label", "") or "") in main_mk_labels]
                    if dup_markers and hasattr(_mc, "remove"):
                        try:
                            _mc.remove(dup_markers)
                        except Exception:
                            pass

            # Sample 3D tie points + camera centers in world/ECEF space from all chunks prior to merge
            sampled_tp_world_pts: list[Any] = []
            sampled_cam_world_pts: list[Any] = []
            for _sc in [ch_main] + merge_sources:
                try:
                    sc_mat = getattr(getattr(_sc, "transform", None), "matrix", None)
                    if sc_mat is None:
                        continue
                    tp_sc = getattr(_sc, "tie_points", None)
                    tp_pts_sc = getattr(tp_sc, "points", None) if tp_sc is not None else None
                    if tp_pts_sc:
                        stride_tp = max(1, len(tp_pts_sc) // 2000)
                        for idx_tp in range(0, len(tp_pts_sc), stride_tp):
                            pt = tp_pts_sc[idx_tp]
                            if not getattr(pt, "valid", True):
                                continue
                            coord = getattr(pt, "coord", None)
                            if coord is not None:
                                w_c = getattr(coord, "w", 1.0)
                                if abs(w_c) <= 1e-12:
                                    continue
                                sampled_tp_world_pts.append(
                                    sc_mat.mulp(Metashape.Vector([coord.x / w_c, coord.y / w_c, coord.z / w_c]))
                                )
                    for _cam in getattr(_sc, "cameras", None) or []:
                        if getattr(_cam, "transform", None) and getattr(_cam, "enabled", True):
                            c_pos = getattr(_cam, "center", None)
                            if c_pos is not None:
                                sampled_cam_world_pts.append(sc_mat.mulp(c_pos))
                except Exception:
                    pass

            # Capture main block's ground-to-sky region AND transform before mergeChunks(merge_tiepoints=False)
            saved_main_region = None
            saved_main_matrix = None
            try:
                if getattr(ch_main, "region", None) is not None:
                    saved_main_region = (
                        Metashape.Vector(ch_main.region.center),
                        Metashape.Vector(ch_main.region.size),
                        Metashape.Matrix(ch_main.region.rot),
                    )
                if getattr(ch_main, "transform", None) is not None and ch_main.transform.matrix is not None:
                    saved_main_matrix = Metashape.Matrix(ch_main.transform.matrix)
            except Exception:
                saved_main_region = None
                saved_main_matrix = None

            merge_keys = [ch_main.key] + [c.key for c in merge_sources]
            merged = _merge_chunks_preserve_poses(doc, merge_keys)
            merged.label = "Production_Reconstruction"
            _clear_stage0_dense_assets(merged)
            if saved_main_region is not None and getattr(merged, "region", None) is not None:
                try:
                    old_center, old_size, old_rot = saved_main_region
                    merged_mat = (
                        merged.transform.matrix
                        if getattr(merged, "transform", None) is not None and merged.transform.matrix is not None
                        else None
                    )
                    if saved_main_matrix is not None and merged_mat is not None:
                        t_rel = merged_mat.inv() * saved_main_matrix
                        scale_rel = t_rel.scale()
                        new_center = t_rel.mulp(old_center)
                        rot_rel = t_rel.rotation()
                        new_rot = rot_rel * old_rot
                        new_size = old_size * scale_rel
                    else:
                        new_center, new_size, new_rot = old_center, old_size, old_rot
                    reg = merged.region
                    reg.center = new_center
                    reg.size = new_size
                    reg.rot = new_rot
                    # Union-expand to cover camera centers (100%) and robust MAD/percentile-clamped tie points
                    try:
                        rot_t = new_rot.t()
                        loc_c = rot_t * new_center
                        l_min = [loc_c.x - 0.5 * new_size.x, loc_c.y - 0.5 * new_size.y, loc_c.z - 0.5 * new_size.z]
                        l_max = [loc_c.x + 0.5 * new_size.x, loc_c.y + 0.5 * new_size.y, loc_c.z + 0.5 * new_size.z]
                        expanded = False
                        pad_xy = 0.05 * max(new_size.x, new_size.y)
                        pad_z = 0.05 * new_size.z
                        m_inv = merged_mat.inv() if merged_mat is not None else None
                        cam_locals: list[Any] = []
                        if m_inv is not None and sampled_cam_world_pts:
                            for wp in sampled_cam_world_pts:
                                cam_locals.append(m_inv.mulp(wp))
                        else:
                            for cam in merged.cameras:
                                if not getattr(cam, "transform", None) or not getattr(cam, "enabled", True):
                                    continue
                                c_pos = getattr(cam, "center", None)
                                if c_pos is not None:
                                    cam_locals.append(c_pos)
                        for pt_loc in cam_locals:
                            lc = rot_t * pt_loc
                            for axis, pad in ((0, pad_xy), (1, pad_xy), (2, pad_z)):
                                val = lc[axis]
                                if val - pad < l_min[axis]:
                                    l_min[axis] = val - pad
                                    expanded = True
                                if val + pad > l_max[axis]:
                                    l_max[axis] = val + pad
                                    expanded = True
                        if m_inv is not None and sampled_tp_world_pts:
                            raw_sc = getattr(getattr(merged, "transform", None), "scale", None)
                            eff_scale = (
                                float(raw_sc)
                                if isinstance(raw_sc, (int, float)) and math.isfinite(raw_sc) and raw_sc > 1e-6
                                else 1.0
                            )
                            tp_lcs = [rot_t * m_inv.mulp(wp) for wp in sampled_tp_world_pts]
                            for axis, pad in ((0, pad_xy), (1, pad_xy), (2, pad_z)):
                                vals = sorted(float(lc[axis]) for lc in tp_lcs)
                                if not vals:
                                    continue
                                n_v = len(vals)
                                if n_v >= 10:
                                    p01 = vals[max(0, int(0.01 * (n_v - 1)))]
                                    p99 = vals[min(n_v - 1, int(0.99 * (n_v - 1)))]
                                    q25 = vals[max(0, int(0.25 * (n_v - 1)))]
                                    q75 = vals[min(n_v - 1, int(0.75 * (n_v - 1)))]
                                    med = vals[n_v // 2]
                                    mad = _median([abs(v - med) for v in vals])
                                    sigma = 1.4826 * mad
                                    half_cap = max(6.0 * sigma, 3.0 * (q75 - q25), 100.0 / eff_scale)
                                    lo_v = max(p01, med - half_cap)
                                    hi_v = min(p99, med + half_cap)
                                else:
                                    lo_v, hi_v = vals[0], vals[-1]
                                if lo_v <= hi_v:
                                    if lo_v - pad < l_min[axis]:
                                        l_min[axis] = lo_v - pad
                                        expanded = True
                                    if hi_v + pad > l_max[axis]:
                                        l_max[axis] = hi_v + pad
                                        expanded = True
                        if expanded:
                            mid_exp = Metashape.Vector([(l_min[i] + l_max[i]) * 0.5 for i in range(3)])
                            reg.center = new_rot * mid_exp
                            reg.size = Metashape.Vector([l_max[i] - l_min[i] for i in range(3)])
                    except Exception:
                        pass
                    merged.region = reg
                    try:
                        if getattr(merged, "meta", None) is not None:
                            merged.meta["_autometashape_icp_merged_bounds"] = "1"
                    except Exception:
                        pass
                except Exception:
                    pass

            # Disable noisy GPS reference strictly on bridged island cameras so ICP-locked poses are preserved
            disabled_gps = 0
            for cam in merged.cameras:
                if (
                    getattr(cam, "photo", None)
                    and cam.photo.path
                    and os.path.normcase(os.path.abspath(cam.photo.path)) in bridged_cam_paths
                    and getattr(cam, "reference", None) is not None
                ):
                    cam.reference.enabled = False
                    disabled_gps += 1

            doc.remove([orig_chunk] + temp_chunks)
            doc.chunk = merged
            print(
                f"  [ICP Bridge] [OK] Merged main block + {len(accepted_chunks)} verified island(s) "
                f"+ {len(distant_chunks)} distant compound(s) ({len(merged.cameras)} cameras total; "
                f"locked {disabled_gps} bridged camera GPS refs).",
                flush=True,
            )
            final_chunk = merged
        else:
            _clear_stage0_dense_assets(ch_main)
            ch_main.label = "Production_Reconstruction"
            to_drop = [orig_chunk] + [c for c in temp_chunks if c is not ch_main]
            doc.remove(to_drop)
            doc.chunk = ch_main
            print(
                f"  [ICP Bridge] 0/{len(candidate_chunks)} candidate island(s) passed Quality Gate; "
                "proceeding cleanly with main block only.",
                flush=True,
            )
            final_chunk = ch_main

        if psx_out and save_after_merge:
            try:
                doc.save(psx_out)
                final_chunk = getattr(doc, "chunk", None) or (
                    doc.chunks[0] if getattr(doc, "chunks", None) else final_chunk
                )
            except Exception:
                pass

        return final_chunk, {
            "triggered": True,
            "accepted": len(accepted_chunks),
            "rejected": len(island_reports) - len(accepted_chunks),
            "islands": island_reports,
        }
    except Exception:
        if temp_chunks:
            try:
                existing_keys = {c.key for c in (getattr(doc, "chunks", None) or [])}
                orphans = [c for c in temp_chunks if getattr(c, "key", None) in existing_keys]
                if orphans:
                    doc.remove(orphans)
            except Exception:
                pass
        raise
    finally:
        shutil.rmtree(tmp_icp_dir, ignore_errors=True)
