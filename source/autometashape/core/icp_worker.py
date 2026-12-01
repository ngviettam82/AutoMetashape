# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Standalone CPU Open3D Multi-Scale Sim(3) Point-to-Plane + Gated Colored ICP Worker.

Executed inside the worker node's isolated portable Python 3.11 + Open3D runtime
(``%LOCALAPPDATA%\\AutoMetashape\\bridge_runtime_v*``), completely decoupled from Metashape's
bundled Python 3.9 and requiring zero system Python, zero PyTorch, and zero CUDA drivers.

Usage:
    python -s icp_worker.py --target mission.ply --source island.ply --output result.json
"""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import sys
import time
from typing import Any

import numpy as np
import open3d as o3d
from scipy.spatial import cKDTree


def _resolve_o3d_readable_path(path: str) -> str:
    """Convert non-ASCII Windows paths to 8.3 short paths so Open3D's ANSI C++ fopen succeeds."""
    if sys.platform != "win32" or path.isascii():
        return path
    try:
        buf = ctypes.create_unicode_buffer(4096)
        n = ctypes.windll.kernel32.GetShortPathNameW(os.path.abspath(path), buf, 4096)
        if 0 < n < 4096:
            return buf.value
    except Exception:
        pass
    return path


def umeyama_sim3(
    src: np.ndarray,
    dst: np.ndarray,
    with_scale: bool = True,
    weights: np.ndarray | None = None,
) -> tuple[float, np.ndarray, np.ndarray]:
    """Compute weighted least-squares Sim(3) transform ``dst ≈ scale * (R @ src) + t``."""
    if len(src) < 3 or len(dst) != len(src):
        raise ValueError(f"umeyama_sim3 requires >= 3 matching point pairs, got src={len(src)}, dst={len(dst)}")
    if weights is None:
        w = np.full(len(src), 1.0 / len(src), dtype=np.float64)
    else:
        w_arr = np.asarray(weights, dtype=np.float64).reshape(-1)
        if len(w_arr) != len(src):
            raise ValueError(f"umeyama_sim3 weights length mismatch: {len(w_arr)} != {len(src)}")
        w_arr = np.where(np.isfinite(w_arr) & (w_arr > 0.0), w_arr, 0.0)
        w_sum = float(np.sum(w_arr))
        w = (w_arr / w_sum) if w_sum > 0.0 else np.full(len(src), 1.0 / len(src), dtype=np.float64)

    mu_s = np.sum(src * w[:, None], axis=0)
    mu_d = np.sum(dst * w[:, None], axis=0)
    xc = src - mu_s
    yc = dst - mu_d
    cov = yc.T @ (xc * w[:, None])
    u_mat, singular_vals, vt_mat = np.linalg.svd(cov)
    sign_mat = np.eye(3, dtype=np.float64)
    if np.linalg.det(u_mat) * np.linalg.det(vt_mat) < 0.0:
        sign_mat[2, 2] = -1.0
    rot = u_mat @ sign_mat @ vt_mat
    if with_scale:
        var_s = float(np.sum((xc * xc) * w[:, None]))
        if var_s <= 0.0:
            raise ValueError("Degenerate zero-variance source point set in umeyama_sim3")
        scale = float(np.sum(singular_vals * np.diag(sign_mat)) / var_s)
    else:
        scale = 1.0
    trans = mu_d - scale * (rot @ mu_s)
    return scale, rot, trans


def _rot_z(deg: float) -> np.ndarray:
    rad = math.radians(deg)
    c_val, s_val = math.cos(rad), math.sin(rad)
    return np.array(
        [[c_val, -s_val, 0.0], [s_val, c_val, 0.0], [0.0, 0.0, 1.0]],
        dtype=np.float64,
    )


def _write_result(out_json: str, payload: dict[str, Any]) -> None:
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)


def _prepare_normals(pcd: o3d.geometry.PointCloud, radius: float) -> None:
    if not pcd.has_normals():
        eff_radius = float(radius)
        n_pts = len(pcd.points)
        max_nn = 30
        if n_pts >= 4:
            pts = np.asarray(pcd.points)
            finite_pts = pts[np.all(np.isfinite(pts), axis=1)]
            if len(finite_pts) >= 4:
                uniq = np.unique(finite_pts, axis=0)
                n_uniq = len(uniq)
                dup_factor = min(64, max(1, int(math.ceil(n_pts / max(1, n_uniq)))))
                max_nn = min(n_pts, 30 * dup_factor)
                if n_uniq >= 4:
                    stride = max(1, n_uniq // 4096)
                    sample = uniq[::stride]
                    d_nn, _ = cKDTree(uniq).query(sample, k=2)
                    nn_col = d_nn[:, 1] if d_nn.ndim == 2 and d_nn.shape[1] > 1 else d_nn.ravel()
                    fin_nn = nn_col[np.isfinite(nn_col) & (nn_col > 0.0)]
                    if len(fin_nn) > 0:
                        eff_radius = max(eff_radius, 3.5 * float(np.median(fin_nn)))
        pcd.estimate_normals(
            search_param=o3d.geometry.KDTreeSearchParamHybrid(radius=eff_radius, max_nn=max_nn),
        )
    else:
        pcd.normalize_normals()


def _fail_payload(reason: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "reason": reason,
        "fitness_15cm": 0.0,
        "rmse_15cm_m": 999.0,
        "median_15cm_m": 999.0,
        "scale": 1.0,
        "tilt_deg": 0.0,
        "rotation_deg": 0.0,
        "yaw_deg": 0.0,
        "T_enu": np.eye(4, dtype=np.float64).tolist(),
    }
    payload.update(extra)
    return payload


def run_icp(
    target_ply: str,
    source_ply: str,
    out_json: str,
    colored_refine: bool = True,
    crop_xy_margin: float = 22.0,
    crop_z_margin: float = 25.0,
    search_xy_m: float = 8.0,
    search_z_m: float = 7.5,
    search_yaw_deg: float = 10.0,
    stage0_spacing_m: float = 0.04,
) -> int:
    """Register ``source_ply`` onto ``target_ply`` via coarse search + multi-scale Sim(3) ICP."""
    t0 = time.time()
    print(f"[ICP] Loading Target cloud: {target_ply}", flush=True)
    tgt_full = o3d.io.read_point_cloud(_resolve_o3d_readable_path(target_ply))
    print(f"[ICP] Loading Source cloud: {source_ply}", flush=True)
    src_full = o3d.io.read_point_cloud(_resolve_o3d_readable_path(source_ply))
    print(
        f"[ICP] Loaded Target={len(tgt_full.points):,} pts, Source={len(src_full.points):,} pts",
        flush=True,
    )

    if len(src_full.points) < 200 or len(tgt_full.points) < 200:
        _write_result(
            out_json,
            _fail_payload(
                "insufficient_input_points",
                target_points=len(tgt_full.points),
                source_points=len(src_full.points),
            ),
        )
        return 0

    safe_spacing = max(0.04, float(stage0_spacing_m))
    fine_voxel = max(0.05, 1.25 * safe_spacing)
    base_v = fine_voxel / 0.05

    src_pts = np.asarray(src_full.points)
    tgt_pts = np.asarray(tgt_full.points)
    # Use robust [1, 99] percentiles for symmetric ROI crop so stray Stage-0 outliers cannot distort crop/pivot
    s_min_raw, s_max_raw = np.percentile(src_pts, [1.0, 99.0], axis=0)
    t_min_raw, t_max_raw = np.percentile(tgt_pts, [1.0, 99.0], axis=0)
    eff_z_margin = max(crop_z_margin, 45.0)
    tgt_bbox = o3d.geometry.AxisAlignedBoundingBox(
        np.array([s_min_raw[0] - crop_xy_margin, s_min_raw[1] - crop_xy_margin, s_min_raw[2] - eff_z_margin]),
        np.array([s_max_raw[0] + crop_xy_margin, s_max_raw[1] + crop_xy_margin, s_max_raw[2] + eff_z_margin]),
    )
    tgt_crop = tgt_full.crop(tgt_bbox)
    src_bbox = o3d.geometry.AxisAlignedBoundingBox(
        np.array([t_min_raw[0] - crop_xy_margin, t_min_raw[1] - crop_xy_margin, t_min_raw[2] - eff_z_margin]),
        np.array([t_max_raw[0] + crop_xy_margin, t_max_raw[1] + crop_xy_margin, t_max_raw[2] + eff_z_margin]),
    )
    src_crop = src_full.crop(src_bbox)
    if len(src_crop.points) < 200:
        src_crop = src_full
    print(
        f"[ICP] Symmetric ROI crop: Target={len(tgt_crop.points):,} pts, Source={len(src_crop.points):,} pts",
        flush=True,
    )

    if len(tgt_crop.points) < 200:
        _write_result(
            out_json,
            _fail_payload(
                "insufficient_roi_overlap",
                target_roi_points=len(tgt_crop.points),
                source_points=len(src_full.points),
            ),
        )
        return 0

    src_had_normals = src_crop.has_normals() and tgt_crop.has_normals()
    src_ds0 = src_crop.voxel_down_sample(fine_voxel)
    tgt_ds0 = tgt_crop.voxel_down_sample(fine_voxel)
    src_clean, _ = src_ds0.remove_statistical_outlier(nb_neighbors=16, std_ratio=2.0)
    tgt_clean, _ = tgt_ds0.remove_statistical_outlier(nb_neighbors=16, std_ratio=2.0)
    print(
        f"[ICP] Cleaned {fine_voxel * 100:.1f}cm voxel clouds: "
        f"Target={len(tgt_clean.points):,}, Source={len(src_clean.points):,}",
        flush=True,
    )

    if len(src_clean.points) < 100 or len(tgt_clean.points) < 100:
        _write_result(out_json, _fail_payload("insufficient_cleaned_points"))
        return 0

    # Ensure fine clouds carry normalized surface normals cleanly before Stage 1/2/3/eval
    _prepare_normals(tgt_clean, radius=max(0.20, 4.0 * fine_voxel))
    _prepare_normals(src_clean, radius=max(0.20, 4.0 * fine_voxel))

    # Compute XY-independent overlap-centroid yaw pivot (handles barometer Z shifts cleanly)
    src_clean_pts = np.asarray(src_clean.points)
    tgt_clean_pts = np.asarray(tgt_clean.points)
    s_min = src_clean_pts.min(axis=0)
    s_max = src_clean_pts.max(axis=0)
    t_min = tgt_clean_pts.min(axis=0)
    t_max = tgt_clean_pts.max(axis=0)
    s_ctr = 0.5 * (s_min + s_max)
    ov_min_xy = np.maximum(s_min[:2], t_min[:2])
    ov_max_xy = np.minimum(s_max[:2], t_max[:2])
    has_ov_xy = bool(ov_max_xy[0] > ov_min_xy[0] and ov_max_xy[1] > ov_min_xy[1])
    pivot_xy = 0.5 * (ov_min_xy + ov_max_xy) if has_ov_xy else s_ctr[:2]
    yaw_pivot = np.array([float(pivot_xy[0]), float(pivot_xy[1]), float(s_ctr[2])], dtype=np.float64)
    ov_span_xy = (ov_max_xy - ov_min_xy) if has_ov_xy else (s_max[:2] - s_min[:2])
    ov_diag_xy = float(math.hypot(max(0.0, float(ov_span_xy[0])), max(0.0, float(ov_span_xy[1]))))
    s_span_xy = float(math.hypot(max(0.0, float(s_max[0] - s_min[0])), max(0.0, float(s_max[1] - s_min[1]))))
    z_span = float(max(abs(float(s_max[2] - s_min[2])), abs(float(t_max[2] - t_min[2]))))
    grid_scale = max(0.25, ov_diag_xy / 6.0) if 0.0 < ov_diag_xy < 6.0 else 1.0

    eff_search_xy = (
        max(3.0, min(search_xy_m, 1.75 * ov_diag_xy)) if (0.0 < ov_diag_xy < 6.0 and search_xy_m > 0.0) else search_xy_m
    )
    eff_search_z = (
        max(2.5, min(search_z_m, max(ov_diag_xy, z_span)))
        if (0.0 < ov_diag_xy < 6.0 and search_z_m > 0.0)
        else search_z_m
    )
    compact_diag = min(s_span_xy, ov_diag_xy) if has_ov_xy else s_span_xy
    eff_search_yaw = (
        max(search_yaw_deg, 25.0) if (0.0 < compact_diag < 15.0 and search_yaw_deg > 0.0) else search_yaw_deg
    )

    # Stage 1: Normal-weighted multi-start coarse search around normalized GPS prior
    src_c_pcd = src_clean.voxel_down_sample(max(0.10, 0.35 * grid_scale, 2.5 * fine_voxel))
    tgt_c_pcd = tgt_clean.voxel_down_sample(max(0.08, 0.25 * grid_scale, 2.0 * fine_voxel))
    if len(src_c_pcd.points) < 30 or len(tgt_c_pcd.points) < 30:
        src_c_pcd = src_clean
        tgt_c_pcd = tgt_clean
    _prepare_normals(tgt_c_pcd, radius=max(0.30, 3.0 * fine_voxel))
    _prepare_normals(src_c_pcd, radius=max(0.30, 3.0 * fine_voxel))

    src_c = np.asarray(src_c_pcd.points)
    tgt_c = np.asarray(tgt_c_pcd.points)
    sn_c = np.asarray(src_c_pcd.normals)
    tn_c = np.asarray(tgt_c_pcd.normals)

    src_rel = src_c - yaw_pivot
    tree = cKDTree(tgt_c)

    print(
        f"[ICP] Stage 1: Coarse multi-start search ({len(src_c):,} vs {len(tgt_c):,} pts)...",
        flush=True,
    )

    step_xy_1a = 2.0 * grid_scale
    step_z_1a = 1.5 * grid_scale
    yaw_step_1a = 5.0
    half_1b = 1.5 * grid_scale
    cutoff_1b = max(0.55 * grid_scale, 1.5 * fine_voxel)

    # Auto-detect large vertical barometer drift (> 4m) strictly inside the mutual XY overlap mask
    s_xy_mask = (
        (src_c[:, 0] >= t_min[0] - 5.0)
        & (src_c[:, 0] <= t_max[0] + 5.0)
        & (src_c[:, 1] >= t_min[1] - 5.0)
        & (src_c[:, 1] <= t_max[1] + 5.0)
    )
    t_xy_mask = (
        (tgt_c[:, 0] >= s_min[0] - 5.0)
        & (tgt_c[:, 0] <= s_max[0] + 5.0)
        & (tgt_c[:, 1] >= s_min[1] - 5.0)
        & (tgt_c[:, 1] <= s_max[1] + 5.0)
    )
    dz_center = 0.0
    if int(np.sum(t_xy_mask)) >= 50 and int(np.sum(s_xy_mask)) >= 50:
        dz_est = float(np.median(tgt_c[t_xy_mask, 2]) - np.median(src_c[s_xy_mask, 2]))
        if 4.0 < abs(dz_est) <= 40.0:
            dz_center = dz_est
            print(
                f"[ICP] Detected vertical Z median offset ({dz_est:+.1f}m); "
                f"searching both 0.0m and {dz_center:+.1f}m Z bands.",
                flush=True,
            )

    def _build_stage1a_grids(s_xy: float, s_z: float, s_yaw: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        y_g = np.arange(-eff_search_yaw, eff_search_yaw + 0.1, s_yaw) if eff_search_yaw > 0 else np.array([0.0])
        if 0.0 not in y_g:
            y_g = np.unique(np.append(y_g, 0.0))
        x_g = np.arange(-eff_search_xy, eff_search_xy + 1e-4, s_xy) if eff_search_xy > 0 else np.array([0.0])
        if 0.0 not in x_g:
            x_g = np.unique(np.append(x_g, 0.0))
        z_zero = np.arange(-eff_search_z, eff_search_z + 1e-4, s_z) if eff_search_z > 0 else np.array([0.0])
        if dz_center != 0.0:
            dz_c = round(dz_center / s_z) * s_z
            z_sh = np.arange(dz_c - eff_search_z, dz_c + eff_search_z + 1e-4, s_z)
            z_g = np.unique(np.round(np.concatenate([z_zero, z_sh]), 4))
        else:
            z_g = z_zero
        if 0.0 not in z_g:
            z_g = np.unique(np.append(z_g, 0.0))
        return y_g, x_g, z_g

    eff_step_xy, eff_step_z, eff_yaw_step = step_xy_1a, step_z_1a, yaw_step_1a
    yaw_grid, xy_grid, z_grid = _build_stage1a_grids(eff_step_xy, eff_step_z, eff_yaw_step)
    coarsened = False
    while len(yaw_grid) * (len(xy_grid) ** 2) * len(z_grid) > 6000:
        coarsened = True
        eff_step_xy *= 1.25
        eff_step_z *= 1.25
        if eff_search_yaw > 0 and eff_yaw_step < max(10.0, eff_search_yaw):
            eff_yaw_step = min(max(10.0, eff_search_yaw), eff_yaw_step * 1.25)
        yaw_grid, xy_grid, z_grid = _build_stage1a_grids(eff_step_xy, eff_step_z, eff_yaw_step)
    cutoff_1a = max(1.75 * grid_scale, 0.85 * max(eff_step_xy, eff_step_z), 2.5 * fine_voxel)

    # Deterministically cap Stage-1 query points to <= 3,500 (preserving aligned normals)
    if len(src_c) > 3500:
        stride = max(1, len(src_c) // 3500)
        src_q_rel = src_rel[::stride]
        sn_q = sn_c[::stride]
    # Stage 1 grid search runs thousands of tight queries on <=3.5k-pt clouds: single-threaded
    # cKDTree.query avoids repeated Win32 C++ worker-pool spawn/join synchronization overhead.
    if len(src_rel) > 3500:
        stride_1a = max(1, len(src_rel) // 3500)
        src_q_rel = src_rel[::stride_1a]
        sn_q = sn_c[::stride_1a]
    else:
        src_q_rel = src_rel
        sn_q = sn_c
    q_workers = 1

    def _coarse_normal_score(dists: np.ndarray, idxs: np.ndarray, rot_norms: np.ndarray, cut: float) -> float:
        inl = dists < cut
        if not np.any(inl):
            return 0.0
        cos_n = np.sum(rot_norms[inl] * tn_c[idxs[inl]], axis=1)
        abs_n = np.abs(cos_n)
        n_w = np.where(abs_n >= 0.5, abs_n, 0.0)
        if src_had_normals:
            n_w = np.where(cos_n < -0.5, 0.2 * n_w, n_w)
        return float(np.sum((1.0 - (dists[inl] / cut) ** 2) * n_w))

    candidates_1a: list[tuple[float, float, float, float, float]] = []
    for dyaw in yaw_grid:
        rz_mat = _rot_z(float(dyaw))
        rot_pts = (src_q_rel @ rz_mat.T) + yaw_pivot
        rot_norms = sn_q @ rz_mat.T
        for dx in xy_grid:
            for dy in xy_grid:
                for dz in z_grid:
                    shifted = rot_pts + np.array([dx, dy, dz], dtype=np.float64)
                    dists, idxs = tree.query(shifted, distance_upper_bound=cutoff_1a, workers=q_workers)
                    score = _coarse_normal_score(dists, idxs, rot_norms, cutoff_1a)
                    if score > 0.0:
                        candidates_1a.append((score, float(dx), float(dy), float(dz), float(dyaw)))

    candidates_1a.sort(key=lambda item: item[0], reverse=True)
    seed_peaks: list[tuple[float, float, float, float]] = []
    min_sep_xyz = max(1.5, 1.25 * eff_step_xy)
    min_sep_yaw = max(5.0, 0.9 * eff_yaw_step)
    for _sc, px, py, pz, pyaw in candidates_1a:
        distinct = True
        for sx, sy, sz, syaw in seed_peaks:
            if (
                math.sqrt((px - sx) ** 2 + (py - sy) ** 2 + (pz - sz) ** 2) < min_sep_xyz
                and abs(pyaw - syaw) < min_sep_yaw
            ):
                distinct = False
                break
        if distinct:
            seed_peaks.append((px, py, pz, pyaw))
            if len(seed_peaks) >= 3:
                break
    if not any(
        math.sqrt(px * px + py * py + pz * pz) < 0.5 * min_sep_xyz and abs(pyaw) < 0.5 * min_sep_yaw
        for px, py, pz, pyaw in seed_peaks
    ):
        seed_peaks.append((0.0, 0.0, 0.0, 0.0))

    # Pass 1b local refinement around Top-3 peaks + GPS prior
    pyramid_levels = (
        (
            (
                max(half_1b, eff_step_xy),
                max(half_1b, eff_step_z),
                max(3.0, 0.7 * eff_yaw_step),
                max(cutoff_1b, 0.45 * eff_step_xy),
                5,
            ),
            (half_1b, half_1b, 3.0, cutoff_1b, 7),
        )
        if coarsened
        else ((half_1b, half_1b, 3.0, cutoff_1b, 7),)
    )

    refined_peaks: list[tuple[float, float, float, float, float]] = []
    for seed_x, seed_y, seed_z, seed_yaw in seed_peaks:
        cur_p = (seed_x, seed_y, seed_z, seed_yaw)
        cur_s = 0.0
        for h_xy, h_z, h_yaw, cut_ref, n_steps in pyramid_levels:
            bx, by, bz, byaw = cur_p
            best_score_ref = 0.0
            for dyaw in np.linspace(byaw - h_yaw, byaw + h_yaw, n_steps):
                rz_mat = _rot_z(float(dyaw))
                rot_pts = (src_q_rel @ rz_mat.T) + yaw_pivot
                rot_norms = sn_q @ rz_mat.T
                for dx in np.linspace(bx - h_xy, bx + h_xy, n_steps):
                    for dy in np.linspace(by - h_xy, by + h_xy, n_steps):
                        for dz in np.linspace(bz - h_z, bz + h_z, n_steps):
                            shifted = rot_pts + np.array([dx, dy, dz], dtype=np.float64)
                            dists, idxs = tree.query(shifted, distance_upper_bound=cut_ref, workers=q_workers)
                            score = _coarse_normal_score(dists, idxs, rot_norms, cut_ref)
                            if score > best_score_ref:
                                best_score_ref = score
                                cur_p = (float(dx), float(dy), float(dz), float(dyaw))
            if best_score_ref > 0.0:
                cur_s = best_score_ref
        refined_peaks.append((cur_s, cur_p[0], cur_p[1], cur_p[2], cur_p[3]))

    def _pose_from_params(px: float, py: float, pz: float, pyaw: float) -> np.ndarray:
        rz_m = _rot_z(pyaw)
        t_p = np.eye(4, dtype=np.float64)
        t_p[:3, :3] = rz_m
        t_p[:3, 3] = yaw_pivot - (rz_m @ yaw_pivot) + np.array([px, py, pz], dtype=np.float64)
        return t_p

    # Stage 2 Pyramid Config (Huber coarse -> Tukey fine; scaled by stage0_spacing_m)
    stage2_schedule = (
        (0.20 * base_v, 0.80 * base_v, "huber", 0.20 * base_v, False),
        (0.12 * base_v, 0.45 * base_v, "huber", 0.12 * base_v, True),
        (0.08 * base_v, 0.25 * base_v, "tukey", 0.12 * base_v, True),
        (fine_voxel, max(0.15, 3.0 * fine_voxel), "tukey", 0.08 * base_v, False),
    )

    # Evaluate Top Stage 1b peaks + (0,0,0,0) through Stage 2 level 1 to prevent false Stage 1 minima
    v1, d1, _lt1, lk1, _ds1 = stage2_schedule[0]
    s_l1 = src_clean.voxel_down_sample(v1)
    t_l1 = tgt_clean.voxel_down_sample(v1)
    best_peak = max(refined_peaks, key=lambda x: x[0]) if refined_peaks else (0.0, 0.0, 0.0, 0.0, 0.0)
    best_score, bx, by, bz, byaw = best_peak
    t_curr = _pose_from_params(bx, by, bz, byaw)
    if len(refined_peaks) > 1 and len(s_l1.points) >= 50 and len(t_l1.points) >= 50:
        _prepare_normals(t_l1, radius=v1 * 4.0)
        _prepare_normals(s_l1, radius=v1 * 4.0)
        est_l1 = o3d.pipelines.registration.TransformationEstimationPointToPlane(
            o3d.pipelines.registration.HuberLoss(k=lk1)
        )
        t1_tree = cKDTree(np.asarray(t_l1.points))
        s1_pts = np.asarray(s_l1.points)
        s1_norms = np.asarray(s_l1.normals)
        t1_norms = np.asarray(t_l1.normals)
        best_l1_rank = (-1.0, -999.0)
        seen_init: list[np.ndarray] = []
        for _sc, px, py, pz, pyaw in refined_peaks:
            t_cand = _pose_from_params(px, py, pz, pyaw)
            if any(
                np.linalg.norm(t_cand[:3, 3] - prev[:3, 3]) < 0.25
                and np.allclose(t_cand[:3, :3], prev[:3, :3], atol=0.02)
                for prev in seen_init
            ):
                continue
            seen_init.append(t_cand)
            reg_l1 = o3d.pipelines.registration.registration_icp(
                s_l1,
                t_l1,
                max_correspondence_distance=d1,
                init=t_cand,
                estimation_method=est_l1,
                criteria=o3d.pipelines.registration.ICPConvergenceCriteria(max_iteration=40),
            )
            tr1 = reg_l1.transformation
            p_tr1 = (s1_pts @ tr1[:3, :3].T) + tr1[:3, 3]
            n_tr1 = s1_norms @ tr1[:3, :3].T
            dd1, ii1 = t1_tree.query(p_tr1, distance_upper_bound=d1 * 0.5, workers=-1)
            v_m1 = dd1 < (d1 * 0.5)
            n_agree1 = (
                float(np.mean(np.abs(np.sum(n_tr1[v_m1] * t1_norms[ii1[v_m1]], axis=1)) >= 0.7))
                if np.any(v_m1)
                else 0.0
            )
            rank_l1 = (float(reg_l1.fitness) * (0.25 + 0.75 * n_agree1), -float(reg_l1.inlier_rmse))
            if rank_l1 > best_l1_rank:
                best_l1_rank = rank_l1
                bx, by, bz, byaw = px, py, pz, pyaw
                t_curr = tr1

    print(
        f"[ICP] Stage 1 Coarse peak: dXY=({bx:+.2f}, {by:+.2f})m, dZ={bz:+.2f}m, "
        f"dYaw={byaw:+.1f}deg (score={best_score:.1f}/{len(src_q_rel)}, {time.time() - t0:.1f}s)",
        flush=True,
    )

    # Stage 2: Multi-scale Huber->Tukey Point-to-Plane ICP + observability-gated Sim(3) scale refinement
    scale_curr = 1.0
    s_fin_cached = src_clean
    t_fin_cached = tgt_clean
    for s2_idx, (voxel, max_dist, loss_kind, loss_k, do_scale) in enumerate(stage2_schedule):
        if voxel <= fine_voxel * 1.02:
            s_ds = src_clean
            t_ds = tgt_clean
        elif s2_idx == 0:
            s_ds = s_l1
            t_ds = t_l1
        else:
            s_ds = src_clean.voxel_down_sample(voxel)
            t_ds = tgt_clean.voxel_down_sample(voxel)
        if len(s_ds.points) < 50 or len(t_ds.points) < 50:
            continue
        _prepare_normals(t_ds, radius=voxel * 4.0)
        _prepare_normals(s_ds, radius=voxel * 4.0)
        if voxel <= fine_voxel * 1.02:
            s_fin_cached = s_ds
            t_fin_cached = t_ds

        s_scaled = o3d.geometry.PointCloud(s_ds)
        s_scaled.points = o3d.utility.Vector3dVector(np.asarray(s_scaled.points) * scale_curr)

        t_rigid = np.eye(4, dtype=np.float64)
        t_rigid[:3, :3] = t_curr[:3, :3] / scale_curr
        t_rigid[:3, 3] = t_curr[:3, 3]

        if loss_kind == "huber":
            loss = o3d.pipelines.registration.HuberLoss(k=loss_k)
        else:
            loss = o3d.pipelines.registration.TukeyLoss(k=loss_k)
        est = o3d.pipelines.registration.TransformationEstimationPointToPlane(loss)
        reg = o3d.pipelines.registration.registration_icp(
            s_scaled,
            t_ds,
            max_correspondence_distance=max_dist,
            init=t_rigid,
            estimation_method=est,
            criteria=o3d.pipelines.registration.ICPConvergenceCriteria(max_iteration=80),
        )
        t_curr = np.eye(4, dtype=np.float64)
        t_curr[:3, :3] = scale_curr * reg.transformation[:3, :3]
        t_curr[:3, 3] = reg.transformation[:3, 3]

        if do_scale:
            sp = np.asarray(s_ds.points)
            tp = np.asarray(t_ds.points)
            sn_ds = np.asarray(s_ds.normals)
            tn_ds = np.asarray(t_ds.normals)
            sp_tr = (sp @ t_curr[:3, :3].T) + t_curr[:3, 3]
            tt = cKDTree(tp)
            cutoff = max_dist * 0.7
            dd, ii = tt.query(sp_tr, distance_upper_bound=cutoff, workers=-1)
            valid = dd < cutoff
            if int(np.sum(valid)) >= 500:
                sp_v = sp[valid]
                tp_v = tp[ii[valid]]
                d_v = dd[valid]
                sp_tr_v = sp_tr[valid]
                r_curr = t_curr[:3, :3] / scale_curr
                sn_v = sn_ds[valid] @ r_curr.T
                tn_v = tn_ds[ii[valid]]
                mean_norm_agree = float(np.mean(np.abs(np.sum(sn_v * tn_v, axis=1)) >= 0.70))
                centered_v = sp_tr_v - np.mean(sp_tr_v, axis=0)
                r_rms = max(1e-3, float(np.sqrt(np.mean(np.sum(centered_v * centered_v, axis=1)))))
                u_v = centered_v / r_rms
                obs_scale = float(np.sqrt(np.mean(np.sum(u_v * tn_v, axis=1) ** 2)))
                z_obs_step = float(np.mean(tn_v[:, 2] ** 2))
                if mean_norm_agree >= 0.80 and obs_scale >= 0.08 and z_obs_step >= 0.04:
                    tukey_w = (1.0 - (d_v / cutoff) ** 2) ** 2
                    s_new, r_new, tr_new = umeyama_sim3(sp_v, tp_v, with_scale=True, weights=tukey_w)
                    tilt_cos_lim = math.cos(math.radians(6.0))
                    if 0.90 <= s_new <= 1.10 and r_new[2, 2] >= tilt_cos_lim:
                        prev_rmse = float(np.sqrt(np.mean(d_v * d_v)))
                        cand_pts = (sp_v @ (s_new * r_new).T) + tr_new
                        cand_d = np.linalg.norm(cand_pts - tp_v, axis=1)
                        cand_rmse = float(np.sqrt(np.mean(cand_d * cand_d)))
                        if cand_rmse < prev_rmse:
                            scale_curr = s_new
                            t_curr = np.eye(4, dtype=np.float64)
                            t_curr[:3, :3] = scale_curr * r_new
                            t_curr[:3, 3] = tr_new

        print(
            f"  [ICP voxel={voxel:.2f}m] fitness={reg.fitness:.3f} | "
            f"inlier_rmse={reg.inlier_rmse * 100:.2f} cm | scale={scale_curr:.5f} | "
            f"t=({t_curr[0, 3]:+.2f}, {t_curr[1, 3]:+.2f}, {t_curr[2, 3]:+.2f})",
            flush=True,
        )

    # Build final fine-cloud KDTree once and reuse across Stage 3 check and final verification
    sp_f = np.asarray(s_fin_cached.points)
    tp_f = np.asarray(t_fin_cached.points)
    sn_f = np.asarray(s_fin_cached.normals)
    tn_f = np.asarray(t_fin_cached.normals)
    tt_f = cKDTree(tp_f)
    eval_r = max(0.15, 2.0 * safe_spacing) if safe_spacing > 0.075 else 0.15
    col_dist = max(0.12, 2.4 * fine_voxel)

    # 8-corner bounding box of source clean cloud for full spatial shift verification
    if len(sp_f) >= 20:
        b_lo, b_hi = np.percentile(sp_f, [1.0, 99.0], axis=0)
    else:
        b_lo, b_hi = sp_f.min(axis=0), sp_f.max(axis=0)
    s_corners = np.array(
        [[x, y, z] for x in (b_lo[0], b_hi[0]) for y in (b_lo[1], b_hi[1]) for z in (b_lo[2], b_hi[2])],
        dtype=np.float64,
    )

    # Stage 3: Tightly-gated Colored ICP tangent-plane lock (accepted only if 8-corner bbox & fit preserved)
    colored_accepted = False
    if colored_refine and s_fin_cached.has_colors() and t_fin_cached.has_colors():
        s_col = s_fin_cached
        t_col = t_fin_cached
        if len(s_col.points) >= 100 and len(t_col.points) >= 100:
            s_col_scaled = o3d.geometry.PointCloud(s_col)
            s_col_scaled.points = o3d.utility.Vector3dVector(np.asarray(s_col_scaled.points) * scale_curr)
            t_rig_init = np.eye(4, dtype=np.float64)
            t_rig_init[:3, :3] = t_curr[:3, :3] / scale_curr
            t_rig_init[:3, 3] = t_curr[:3, 3]
            try:
                reg_col = o3d.pipelines.registration.registration_colored_icp(
                    s_col_scaled,
                    t_col,
                    max_correspondence_distance=col_dist,
                    init=t_rig_init,
                    estimation_method=o3d.pipelines.registration.TransformationEstimationForColoredICP(
                        lambda_geometric=0.968,
                    ),
                    criteria=o3d.pipelines.registration.ICPConvergenceCriteria(
                        relative_fitness=1e-6,
                        relative_rmse=1e-6,
                        max_iteration=50,
                    ),
                )
                t_cand = np.eye(4, dtype=np.float64)
                t_cand[:3, :3] = scale_curr * reg_col.transformation[:3, :3]
                t_cand[:3, 3] = reg_col.transformation[:3, 3]

                p_tr_cur = (sp_f @ t_curr[:3, :3].T) + t_curr[:3, 3]
                d_ov_ref, _ = tt_f.query(
                    p_tr_cur,
                    distance_upper_bound=0.50,
                    workers=-1,
                )
                in_ov = d_ov_ref < 0.50
                if int(np.sum(in_ov)) >= 100:
                    sp_eval = sp_f[in_ov]
                    d_cur = d_ov_ref[in_ov]
                    v_cur = d_cur < eval_r
                else:
                    sp_eval = sp_f
                    v_cur = d_ov_ref < eval_r
                    d_cur = d_ov_ref
                d_cnd, _ = tt_f.query(
                    (sp_eval @ t_cand[:3, :3].T) + t_cand[:3, 3],
                    distance_upper_bound=eval_r,
                    workers=-1,
                )
                v_cnd = d_cnd < eval_r
                rmse_cur = float(np.sqrt(np.mean(d_cur[v_cur] ** 2))) if np.any(v_cur) else 999.0
                rmse_cnd = float(np.sqrt(np.mean(d_cnd[v_cnd] ** 2))) if np.any(v_cnd) else 999.0
                fit_cur, fit_cnd = float(np.mean(v_cur)), float(np.mean(v_cnd))
                r_cnd = t_cand[:3, :3] / scale_curr
                tilt_cnd = float(np.degrees(np.arccos(np.clip(r_cnd[2, 2], -1.0, 1.0))))
                corners_cur = (s_corners @ t_curr[:3, :3].T) + t_curr[:3, 3]
                corners_cnd = (s_corners @ t_cand[:3, :3].T) + t_cand[:3, 3]
                shift_m = float(np.max(np.linalg.norm(corners_cnd - corners_cur, axis=1)))
                print(
                    f"  [Colored ICP Check] P2L: fit={fit_cur * 100:.1f}% rmse={rmse_cur * 100:.2f}cm -> "
                    f"Colored: fit={fit_cnd * 100:.1f}% rmse={rmse_cnd * 100:.2f}cm "
                    f"tilt={tilt_cnd:.2f}deg max_corner_shift={shift_m * 100:.1f}cm",
                    flush=True,
                )
                if fit_cnd >= fit_cur - 0.005 and rmse_cnd <= rmse_cur + 0.002 and tilt_cnd <= 5.0 and shift_m <= 0.12:
                    t_curr = t_cand
                    colored_accepted = True
                    print("  [Colored ICP] ACCEPTED (geometric fit preserved + tangent color locked).", flush=True)
                else:
                    print("  [Colored ICP] REJECTED (kept tighter Point-to-Plane pose).", flush=True)
            except Exception as exc:
                print(f"  [Colored ICP] Skipped ({exc})", flush=True)

    # Final geometric verification, 6-DoF Zhang/Gelfand conditioning & Z-lock diagnostics
    r_fin = t_curr[:3, :3] / scale_curr
    sp_tr = (sp_f @ t_curr[:3, :3].T) + t_curr[:3, 3]
    sn_tr = sn_f @ r_fin.T
    # Single 1.0m KDTree query yields both the 15cm/eval_r mask and 1.0m overlap mask.
    d_ov, ov_idx = tt_f.query(sp_tr, distance_upper_bound=1.0, workers=-1)
    in_ov_3d = d_ov < 1.0
    valid = d_ov < eval_r
    dd = d_ov
    idx_f = ov_idx
    inlier_count_15cm = int(np.sum(valid))
    fitness = float(np.mean(valid))
    rmse_15 = float(np.sqrt(np.mean(dd[valid] ** 2))) if np.any(valid) else 999.0
    med_15 = float(np.median(dd[valid])) if np.any(valid) else 999.0

    # Symmetric 3D overlap-zone fitness & normal consistency
    overlap_count = int(np.sum(in_ov_3d))
    overlap_fraction = float(overlap_count) / max(1, len(sp_tr))
    overlap_fitness_15cm = float(np.mean(valid[in_ov_3d])) if overlap_count >= 100 else 0.0

    normal_consistent_fitness_15cm = 0.0
    if np.any(valid):
        cos_f = np.sum(sn_tr[valid] * tn_f[idx_f[valid]], axis=1)
        if src_had_normals:
            n_cons = cos_f >= 0.35
        else:
            n_cons = np.abs(cos_f) >= 0.65
        normal_consistent_fitness_15cm = float(np.sum(n_cons)) / max(1, len(sp_tr))

    # Reverse fitness over target ROI within 1.0m of aligned source
    reverse_fitness_15cm = 0.0
    if len(sp_tr) >= 50:
        st_tr = cKDTree(sp_tr)
        rd_ov, _ = st_tr.query(tp_f, distance_upper_bound=1.0, workers=-1)
        t_in_ov = rd_ov < 1.0
        if int(np.sum(t_in_ov)) >= 50:
            reverse_fitness_15cm = float(np.mean(rd_ov[t_in_ov] < eval_r))

    # Correspondence-weighted normal covariance, Z observability, 6-DoF Zhang/Gelfand Hessian
    inl_mask = valid & in_ov_3d
    normal_min_eig_ratio = 0.0
    z_observability = 0.0
    hessian_6dof_min_eig = 0.0
    hessian_6dof_cond = 999999.0
    if int(np.sum(inl_mask)) >= 30:
        inlier_tn = tn_f[ov_idx[inl_mask]]
        cov_n = (inlier_tn.T @ inlier_tn) / float(len(inlier_tn))
        eigvals_n = np.linalg.eigvalsh(cov_n)
        eig_max_n = float(eigvals_n[-1]) if len(eigvals_n) else 0.0
        if eig_max_n > 1e-12:
            normal_min_eig_ratio = float(max(0.0, eigvals_n[0]) / eig_max_n)
        z_observability = float(np.mean(inlier_tn[:, 2] ** 2))

        p_inl = sp_tr[inl_mask]
        p_c = p_inl - np.mean(p_inl, axis=0)
        l_ref = max(1.0, float(np.sqrt(np.mean(np.sum(p_c * p_c, axis=1)))))
        j_rot = np.cross(p_c / l_ref, inlier_tn)
        j_6 = np.hstack([j_rot, inlier_tn])
        h_6 = (j_6.T @ j_6) / float(len(j_6))
        eig6 = np.linalg.eigvalsh(h_6)
        hessian_6dof_min_eig = float(max(0.0, eig6[0]))
        hessian_6dof_cond = float(min(1e9, eig6[-1] / max(eig6[0], 1e-12)))

    # Horizontal Z-lock diagnostics over horizontal roof/ground overlap surfaces (|n_z| >= 0.70)
    horiz_overlap_count = 0
    horiz_inlier_count = 0
    horiz_dz_median_m = 0.0
    horiz_dz_abs_median_m = 0.0
    if overlap_count >= 1:
        ov_tn = tn_f[ov_idx[in_ov_3d]]
        h_ov_mask = np.abs(ov_tn[:, 2]) >= 0.70
        horiz_overlap_count = int(np.sum(h_ov_mask))
        if horiz_overlap_count >= 1:
            sp_h = sp_tr[in_ov_3d][h_ov_mask]
            tp_h = tp_f[ov_idx[in_ov_3d]][h_ov_mask]
            dz_h = tp_h[:, 2] - sp_h[:, 2]
            horiz_dz_median_m = float(np.median(dz_h))
            horiz_dz_abs_median_m = float(np.median(np.abs(dz_h)))
            horiz_inlier_count = int(np.sum(valid[in_ov_3d][h_ov_mask]))

    pivot_dz_m = float(((t_curr[:3, :3] @ yaw_pivot) + t_curr[:3, 3])[2] - yaw_pivot[2])
    rot_deg = float(np.degrees(np.arccos(np.clip((np.trace(r_fin) - 1.0) * 0.5, -1.0, 1.0))))
    yaw_deg = float(np.degrees(np.arctan2(r_fin[1, 0], r_fin[0, 0])))
    tilt_deg = float(np.degrees(np.arccos(np.clip(r_fin[2, 2], -1.0, 1.0))))
    elapsed_s = time.time() - t0

    print(
        f"[ICP COMPLETE] fitness(<{eval_r * 100:.0f}cm)={fitness * 100:.1f}% "
        f"(overlap={overlap_fitness_15cm * 100:.1f}% @ {overlap_fraction * 100:.0f}% ROI, "
        f"rev={reverse_fitness_15cm * 100:.1f}%, inliers={inlier_count_15cm:,}) | "
        f"RMSE={rmse_15 * 100:.2f} cm | MedErr={med_15 * 100:.2f} cm | "
        f"cond6={hessian_6dof_cond:.1f} zObs={z_observability:.3f} | "
        f"scale={scale_curr:.5f} | tilt={tilt_deg:.2f} deg (yaw={yaw_deg:+.2f} deg) in {elapsed_s:.1f}s",
        flush=True,
    )

    _write_result(
        out_json,
        {
            "ok": True,
            "T_enu": t_curr.tolist(),
            "scale": scale_curr,
            "rotation_deg": rot_deg,
            "yaw_deg": yaw_deg,
            "tilt_deg": tilt_deg,
            "translation_m": t_curr[:3, 3].tolist(),
            "pivot_dz_m": round(pivot_dz_m, 4),
            "fitness_15cm": fitness,
            "normal_consistent_fitness_15cm": round(normal_consistent_fitness_15cm, 6),
            "overlap_fitness_15cm": overlap_fitness_15cm,
            "reverse_fitness_15cm": round(reverse_fitness_15cm, 6),
            "overlap_fraction": overlap_fraction,
            "inlier_count_15cm": inlier_count_15cm,
            "rmse_15cm_m": rmse_15,
            "median_15cm_m": med_15,
            "normal_min_eig_ratio": round(normal_min_eig_ratio, 6),
            "z_observability": round(z_observability, 6),
            "hessian_6dof_min_eig": round(hessian_6dof_min_eig, 6),
            "hessian_6dof_cond": round(hessian_6dof_cond, 2),
            "horiz_overlap_count": horiz_overlap_count,
            "horiz_inlier_count": horiz_inlier_count,
            "horiz_dz_median_m": round(horiz_dz_median_m, 4),
            "horiz_dz_abs_median_m": round(horiz_dz_abs_median_m, 4),
            "colored_accepted": colored_accepted,
            "elapsed_s": round(elapsed_s, 2),
        },
    )
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AutoMetashape CPU Open3D Sim(3) ICP Bridge Worker")
    parser.add_argument("--target", required=True, help="Target (main Mission) dense cloud PLY path")
    parser.add_argument("--source", required=True, help="Source (secondary island) dense cloud PLY path")
    parser.add_argument("--output", required=True, help="Output JSON metrics & transform path")
    parser.add_argument(
        "--colored-refine",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Run gated Colored ICP tangent refinement after Point-to-Plane ICP (default: True)",
    )
    parser.add_argument("--crop-xy-margin", type=float, default=22.0)
    parser.add_argument("--crop-z-margin", type=float, default=25.0)
    parser.add_argument("--search-xy", type=float, default=8.0)
    parser.add_argument("--search-z", type=float, default=7.5)
    parser.add_argument("--search-yaw", type=float, default=10.0)
    parser.add_argument("--stage0-spacing", type=float, default=0.04)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    return run_icp(
        target_ply=args.target,
        source_ply=args.source,
        out_json=args.output,
        colored_refine=args.colored_refine,
        crop_xy_margin=args.crop_xy_margin,
        crop_z_margin=args.crop_z_margin,
        search_xy_m=args.search_xy,
        search_z_m=args.search_z,
        search_yaw_deg=args.search_yaw,
        stage0_spacing_m=args.stage0_spacing,
    )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
