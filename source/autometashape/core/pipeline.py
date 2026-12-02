# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Core reconstruction pipeline: camera alignment, MVS depth maps, meshing, and texturing."""

from __future__ import annotations

import argparse
import atexit
import contextvars
import functools
import hashlib
import json
import math
import os
import re
import shutil
import socket
import sys
import threading
import time
import uuid
from typing import Any

try:
    import Metashape
except ImportError:
    Metashape = None

from autometashape.cluster.dual_share import is_subpath, resolve_result_network_root
from autometashape.cluster.hardware import (
    connect_network_client,
    extract_unc_root,
    format_host_port,
    is_healthy_online_worker,
    resolve_cluster_server_address,
    split_host_port,
)
from autometashape.cluster.orchestrator import (
    ALIGN_DOWNSCALE_MAP,
    DEPTH_DOWNSCALE_MAP,
    DEPTH_FILTER_MAP,
    POINT_CLOUD_FORMAT_MAP,
    PRESEL_MODE_MAP,
    SHAPES_FORMAT_MAP,
    SURFACE_TYPE_MAP,
    TARGET_TYPE_MAP,
    TILED_MODEL_FORMAT_MAP,
    _enable_subdivide,
    _has_dense_points,
    build_cluster_crop_task,
    build_cluster_gradual_selection_tasks,
    build_monolithic_runscript_task,
    evaluate_cluster_batch_info,
    safe_create_cluster_batch,
)
from autometashape.cluster.staging import (
    _make_safe_copytree_ignore,
    _read_primary_chunk_id,
    _safe_norm_realpath,
    check_scratch_disk_headroom,
    get_optimal_local_scratch_dir,
    get_psx_files_dir,
    reconcile_staged_psx_chunk_id,
    snapshot_completed_status,
    sync_staged_project_to_network,
)
from autometashape.core.alignment_hygiene import (
    _is_metric_crs,
    classify_and_quarantine_islands,
    compute_block_backbone_score,
    find_unaligned_overlapping_groups,
    normalize_flight_takeoff_z0,
    optimize_cameras_no_k4,
    sanitize_camera_gps,
    zero_unstable_lens_params,
)
from autometashape.core.crs_utils import (
    build_format_model_georef,
    build_model_export_georef,
    classify_crs,
    crs_linear_unit_to_meters,
    crs_vertical_unit_to_meters,
    get_camera_crs,
    is_georeferenced_crs,
    is_linear_crs,
    is_local_or_engineering_crs,
    read_model_georef_for_import,
    select_metric_projection,
    select_model_target_crs,
    select_point_cloud_export_crs,
    write_model_georef_sidecar,
)
from autometashape.core.export import infer_project_name
from autometashape.core.filtering import (
    auto_crop_camera_gps_square,
    auto_crop_to_main_structure,
    filter_image_quality,
    filter_tie_points,
)
from autometashape.core.icp_bridge import bridge_disconnected_islands
from autometashape.core.telemetry import (
    analyze_survey_physics,
    classify_sensor_shutter,
    derive_pro_photogrammetry_plan,
    discover_image_subfolder_groups,
    parse_xmp_telemetry,
    print_pro_engineering_report,
)
from autometashape.ipc.protocol import (
    IPC_COMPLETE,
    IPC_PAUSE_CROP,
    emit_ipc_event,
    emit_ipc_stage,
    set_active_status_file,
)


def _get_model_texture_page_count(model: Any) -> int:
    """Return the baked UV texture atlas page count for a Metashape model.

    In Metashape 2.x, ``model.textures`` holds one ``Model.Texture`` entry per texture
    type (e.g. a single ``DiffuseMap`` object) rather than one entry per UV page; the
    actual page count is recorded in ``model.meta["BuildUV/page_count"]``.
    """
    if model is None:
        return 0

    textures = getattr(model, "textures", None)
    has_texture = bool(textures)
    if not has_texture:
        tex_fn = getattr(model, "texture", None)
        if callable(tex_fn) and tex_fn():
            has_texture = True
    if not has_texture:
        return 0

    meta = getattr(model, "meta", None)
    if meta is not None:
        raw_pages = None
        try:
            if hasattr(meta, "get"):
                raw_pages = meta.get("BuildUV/page_count")
            elif "BuildUV/page_count" in meta:
                raw_pages = meta["BuildUV/page_count"]
        except Exception:
            try:
                raw_pages = meta["BuildUV/page_count"]
            except Exception:
                raw_pages = None
        if raw_pages is not None:
            try:
                parsed = int(str(raw_pages).strip())
                if parsed > 0:
                    return parsed
            except (ValueError, TypeError):
                pass

    if textures:
        try:
            return len(textures)
        except TypeError:
            return 1
    return 1


def _is_local_or_unreferenced_crs(crs: Any) -> bool:
    """Return True if ``crs`` is None or a local/arbitrary engineering coordinate system."""
    return is_local_or_engineering_crs(crs)


def _is_metric_raster_crs(crs: Any) -> bool:
    """Return True if ``crs`` uses linear horizontal units (projected CRS or LOCAL_CS)."""
    return crs is not None and is_linear_crs(crs)


class _ClusterBatchAbortedError(RuntimeError):
    """Raised when a dispatched cluster batch is aborted by an operator or server."""


def _query_workers_and_pause_state(client: Any, target_wid: Any) -> tuple[bool, list[Any]]:
    """Query ``client.workerList()`` once to capture ``target_wid`` pause state and full worker list."""
    raw_w = client.workerList()
    w_list = (
        raw_w.get("workers", []) if isinstance(raw_w, dict) else (raw_w if isinstance(raw_w, (list, tuple)) else [])
    )
    orig_paused = False
    if target_wid is not None:
        for w in w_list:
            wid_v = w.get("worker_id") if isinstance(w, dict) else getattr(w, "id", None)
            if wid_v == target_wid:
                orig_paused = bool(w.get("paused", False) if isinstance(w, dict) else getattr(w, "paused", False))
                break
    return orig_paused, list(w_list)


def _enable_subdivide_all(tasks: list[Any]) -> list[Any]:
    """Enable ``subdivide_task = True`` across any subdividable tasks in ``tasks``."""
    for task in tasks:
        _enable_subdivide(task)
    return tasks


def _scale_resolution_to_crs_units(resolution_m: float, crs: Any) -> float:
    """Convert a meter value into target CRS linear units (e.g. contours or projected units)."""
    if resolution_m <= 0.0:
        return 0.0
    unit_m = crs_linear_unit_to_meters(crs)
    return (resolution_m / unit_m) if unit_m > 0.0 else resolution_m


_PIPELINE_RESOURCES_VAR: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "_autometashape_pipeline_resources", default=None
)


def _set_pipeline_resource(key: str, value: Any) -> None:
    res = _PIPELINE_RESOURCES_VAR.get()
    if res is not None:
        res[key] = value


def _managed_pipeline_resources(fn):
    """Guarantee deterministic doc.clear(), net_client.disconnect(), and atexit cleanup on exit."""

    @functools.wraps(fn)
    def _wrapper(*args, **kwargs):
        resources: dict[str, Any] = {"doc": None, "net_client": None, "sync_fn": None, "sync_needed": False}
        token = _PIPELINE_RESOURCES_VAR.set(resources)
        try:
            return fn(*args, **kwargs)
        finally:
            _PIPELINE_RESOURCES_VAR.reset(token)
            sync_fn = resources.get("sync_fn")
            if sync_fn is not None:
                try:
                    atexit.unregister(sync_fn)
                except Exception:
                    pass
                if resources.get("sync_needed"):
                    try:
                        sync_fn(replace_fresh_project=False, is_atexit=True)
                    except Exception:
                        pass
            active_doc = resources.get("doc")
            if active_doc is not None:
                try:
                    active_doc.clear()
                except Exception:
                    pass
                resources["doc"] = None
            active_client = resources.get("net_client")
            if active_client is not None:
                try:
                    active_client.disconnect()
                except Exception:
                    pass
                resources["net_client"] = None

    return _wrapper


def _select_metric_projection(chunk: Any, asset_label: str, preserve_vertical: bool = False) -> tuple[Any, Any, bool]:
    """Select a projected metric OrthoProjection for DEM/Orthomosaic generation."""
    return select_metric_projection(
        chunk,
        asset_label=asset_label,
        metashape_mod=Metashape,
        preserve_vertical=preserve_vertical,
        require_aligned_cameras=True,
        log_selection=True,
    )


def _apply_model_georef_to_task(task: Any, georef: dict[str, Any], with_xml: bool = False) -> None:
    """Apply export `crs`/`shift`/`save_metadata_xml` from `georef` to a `Metashape.Tasks.ExportModel` task."""
    if georef.get("crs") is not None:
        task.crs = georef["crs"]
        if georef.get("shift") is not None:
            task.shift = georef["shift"]
        if with_xml and hasattr(task, "save_metadata_xml"):
            task.save_metadata_xml = True


def _select_model_export_georef(chunk: Any, fmt_key: str | None = None) -> dict[str, Any]:
    """Return format-aware ``exportModel`` kwargs so meshes carry projected world coordinates."""
    try:
        target_crs = select_model_target_crs(
            chunk,
            metashape_mod=Metashape,
            require_aligned_cameras=True,
            log_selection=True,
        )
        if fmt_key:
            return build_format_model_georef(chunk, target_crs, fmt_key, metashape_mod=Metashape)
        return build_model_export_georef(chunk, target_crs, metashape_mod=Metashape)
    except Exception as exc_georef:
        print(
            f"  [Model Georef] Note: georeferenced model export unavailable ({exc_georef}); using local coordinates.",
            flush=True,
        )
        return {}


def _select_point_cloud_export_crs(chunk: Any, asset_label: str) -> Any:
    """Select a projected metric CRS when exporting point clouds from a geographic chunk CRS."""
    return select_point_cloud_export_crs(chunk, asset_label=asset_label, metashape_mod=Metashape)


def _extract_meta_str(meta_obj: Any, key: str) -> str:
    """Safely extract a stripped string value from Metashape or mock metadata mappings."""
    if meta_obj is None:
        return ""
    try:
        val = meta_obj.get(key) if hasattr(meta_obj, "get") else meta_obj[key]
    except Exception:
        return ""
    return val.strip() if isinstance(val, str) else ""


def _apply_rolling_shutter_to_chunk(
    chunk: Any,
    rolling_shutter: bool,
    explicit_override: bool = False,
    chunk_label: str = "",
) -> tuple[int, int]:
    """Configure rolling shutter per sensor (mixed-fleet safe) or apply explicit CLI override."""
    if chunk is None or Metashape is None:
        return 0, 0
    shutter_cls = getattr(Metashape, "Shutter", None)
    shutter_model = getattr(shutter_cls, "Model", None) if shutter_cls is not None else None
    if shutter_model is None:
        return 0, 0
    reg_val = getattr(shutter_model, "Regularized", None)
    dis_val = getattr(shutter_model, "Disabled", None)
    if reg_val is None and dis_val is None:
        return 0, 0

    sensors = list(getattr(chunk, "sensors", None) or [])
    if not sensors:
        return 0, 0

    sensor_cam_map: dict[Any, Any] = {}
    for cam in getattr(chunk, "cameras", None) or []:
        c_sensor = getattr(cam, "sensor", None)
        if c_sensor is None:
            continue
        s_key = getattr(c_sensor, "key", None)
        if s_key is None:
            s_key = id(c_sensor)
        if s_key not in sensor_cam_map:
            sensor_cam_map[s_key] = cam

    enabled_cnt = 0
    mech_cnt = 0
    for s in sensors:
        if explicit_override:
            target_is_rs = bool(rolling_shutter)
        else:
            s_meta = getattr(s, "meta", None)
            s_key = getattr(s, "key", None)
            if s_key is None:
                s_key = id(s)
            cam = sensor_cam_map.get(s_key)
            cam_photo = getattr(cam, "photo", None) if cam is not None else None
            cam_meta = getattr(cam_photo, "meta", None) if cam_photo is not None else None
            make = _extract_meta_str(s_meta, "Exif/Make") or _extract_meta_str(cam_meta, "Exif/Make")
            model = _extract_meta_str(s_meta, "Exif/Model") or _extract_meta_str(cam_meta, "Exif/Model")
            xmp_shutter = (
                _extract_meta_str(s_meta, "DJI/ShutterType") or _extract_meta_str(cam_meta, "DJI/ShutterType") or None
            )
            cam_path = getattr(cam_photo, "path", None) if cam_photo is not None else None
            if not xmp_shutter and isinstance(cam_path, str) and os.path.isfile(cam_path):
                xmp_shutter = parse_xmp_telemetry(cam_path).get("shutter_type")
            raw_label = getattr(s, "label", None)
            s_label = raw_label.strip() if isinstance(raw_label, str) else ""
            if make or model or xmp_shutter or s_label:
                kind = classify_sensor_shutter(make=make, model=model, xmp_shutter=xmp_shutter, label=s_label)
                target_is_rs = kind == "rolling"
            else:
                target_is_rs = bool(rolling_shutter)

        target_mode = reg_val if target_is_rs else dis_val
        if target_mode is not None:
            s.rolling_shutter = target_mode
        if target_is_rs:
            enabled_cnt += 1
        else:
            mech_cnt += 1

    scope = f" on '{chunk_label}'" if chunk_label else ""
    if enabled_cnt > 0 or mech_cnt > 0:
        print(
            f"  [Rolling Shutter] Enabled Regularized on {enabled_cnt}/{len(sensors)} sensor(s)"
            f" (Mechanical/Disabled: {mech_cnt}){scope}.",
            flush=True,
        )
    return enabled_cnt, mech_cnt


def _safe_remove_stale_psx_lock(psx_path: str) -> bool:
    """Remove a stale ``.files/lock`` file without unlinking an actively locked POSIX lock."""
    if not psx_path:
        return False
    files_dir = get_psx_files_dir(psx_path)
    lock_file = os.path.join(files_dir, "lock")
    if not os.path.isfile(lock_file):
        return False
    if sys.platform != "win32":
        try:
            import errno
            import fcntl

            opened_rw = True
            try:
                fd = os.open(lock_file, getattr(os, "O_RDWR", 0))
            except FileNotFoundError:
                return False
            except OSError as open_err:
                if getattr(open_err, "errno", None) in (errno.EACCES, errno.EPERM, errno.EROFS):
                    try:
                        fd = os.open(lock_file, os.O_RDONLY)
                    except FileNotFoundError:
                        return False
                    opened_rw = False
                else:
                    return False
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if hasattr(fcntl, "lockf"):
                        lockf_mode = fcntl.LOCK_EX if opened_rw else getattr(fcntl, "LOCK_SH", fcntl.LOCK_EX)
                        fcntl.lockf(fd, lockf_mode | fcntl.LOCK_NB)
                except (BlockingIOError, OSError):
                    print(
                        f"  [Warning] Lock file '{lock_file}' is held by an active process; skipping removal.",
                        flush=True,
                    )
                    return False
                try:
                    os.remove(lock_file)
                    return True
                except FileNotFoundError:
                    return False
                except OSError as e_lock:
                    print(f"  [Warning] Could not remove lock file '{lock_file}': {e_lock}", flush=True)
                    return False
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass
        except ImportError:
            pass
        except OSError:
            return False
    try:
        os.remove(lock_file)
        return True
    except OSError as e_lock:
        print(f"  [Warning] Could not remove lock file '{lock_file}': {e_lock}", flush=True)
        return False


def _has_complete_depth_maps(chunk: Any) -> tuple[bool, int]:
    """Return ``(is_complete, depth_count)`` rejecting tiny partial depth sets from crashes."""
    if chunk is None or getattr(chunk, "depth_maps", None) is None:
        return False, 0
    depth_maps = chunk.depth_maps
    depth_count = 0
    if hasattr(depth_maps, "keys"):
        try:
            depth_count = len(depth_maps.keys())
        except Exception:
            depth_count = 0
    elif bool(depth_maps):
        depth_count = 1
    if depth_count <= 0:
        return False, 0
    meta_obj = getattr(chunk, "meta", None)
    try:
        if meta_obj is not None and "_autometashape_done_depth_maps" in meta_obj:
            if str(meta_obj["_autometashape_done_depth_maps"]).strip() != "1":
                return False, depth_count
    except Exception:
        pass
    cameras = getattr(chunk, "cameras", None) or []
    aligned_enabled = sum(1 for cam in cameras if getattr(cam, "transform", None) and getattr(cam, "enabled", True))
    min_required = max(2, int(0.5 * aligned_enabled)) if aligned_enabled >= 2 else 1
    return depth_count >= min_required, depth_count


def _has_valid_mesh(chunk: Any) -> bool:
    """Return True if ``chunk.model`` exists and contains at least one polygonal face."""
    model = getattr(chunk, "model", None) if chunk is not None else None
    if model is None:
        return False
    if hasattr(model, "faces"):
        try:
            return len(model.faces) > 0
        except TypeError:
            return True
    return True


_REF_COLUMN_ALIASES: dict[str, str] = {
    "n": "n",
    "name": "n",
    "label": "n",
    "id": "n",
    "point": "n",
    "gcp": "n",
    "marker": "n",
    "target": "n",
    "photo": "n",
    "camera": "n",
    "file": "n",
    "filename": "n",
    "o": "o",
    "enable": "o",
    "enabled": "o",
    "x": "x",
    "lon": "x",
    "long": "x",
    "longitude": "x",
    "east": "x",
    "easting": "x",
    "e": "x",
    "y": "y",
    "lat": "y",
    "latitude": "y",
    "north": "y",
    "northing": "y",
    "n_coord": "y",
    "z": "z",
    "alt": "z",
    "altitude": "z",
    "elev": "z",
    "elevation": "z",
    "height": "z",
    "h": "z",
    "acc_x": "X",
    "err_x": "X",
    "sx": "X",
    "sigma_x": "X",
    "acc_y": "Y",
    "err_y": "Y",
    "sy": "Y",
    "sigma_y": "Y",
    "acc_z": "Z",
    "err_z": "Z",
    "sz": "Z",
    "sigma_z": "Z",
    "yaw": "a",
    "omega": "a",
    "heading": "a",
    "pitch": "b",
    "phi": "b",
    "roll": "c",
    "kappa": "c",
}


def _infer_reference_csv_format(ref_path: str) -> tuple[str, str, int]:
    """Infer Metashape ``(columns, delimiter, skip_rows)`` from an unambiguous CSV/TXT header row."""
    with open(ref_path, "r", encoding="utf-8-sig", errors="replace") as f:
        header_line = ""
        header_line_num = 1
        for line_num, raw_line in enumerate(f, 1):
            stripped = raw_line.strip()
            if stripped and not stripped.startswith(("#", "//")):
                header_line = stripped
                header_line_num = line_num
                break
    if not header_line:
        raise ValueError(f"Reference file '{ref_path}' has no header row; pass --reference-columns explicitly.")

    delimiter = ""
    parts: list[str] = []
    for cand_delim in ("\t", ",", ";"):
        if cand_delim in header_line:
            delimiter = cand_delim
            parts = [p.strip() for p in header_line.split(cand_delim)]
            break
    if not parts:
        parts = [p.strip() for p in header_line.split()]
        delimiter = " "
    if len(parts) < 3:
        raise ValueError(f"Reference header in '{ref_path}' is ambiguous ({header_line!r}); pass --reference-columns.")

    cols: list[str] = []
    seen_codes: set[str] = set()
    for token in parts:
        norm_tok = token.strip().strip('"').strip("'").lower().replace(" ", "_").replace("-", "_")
        code = _REF_COLUMN_ALIASES.get(norm_tok)
        if code is None or code in seen_codes:
            raise ValueError(
                f"Reference file '{ref_path}' header column '{token}' is unrecognized or duplicate; "
                "pass --reference-columns (e.g. 'nxyz') explicitly."
            )
        seen_codes.add(code)
        cols.append(code)

    if "n" not in seen_codes or "x" not in seen_codes or "y" not in seen_codes:
        raise ValueError(
            f"Reference file '{ref_path}' must contain name/label, X/lon, and Y/lat columns; "
            "pass --reference-columns explicitly."
        )
    return "".join(cols), delimiter, header_line_num


def _import_reference_safely(
    chunk: Any,
    ref_path: str,
    columns: str = "",
    delimiter: str = "",
    skip_rows: int = 0,
    crs_str: str = "",
    create_markers: bool = False,
) -> None:
    """Import XML or delimited CSV/TXT GCP/camera references without silently guessing column layout."""

    def _ref_snapshot(
        cam_obj: Any,
    ) -> tuple[tuple[float, float, float] | None, tuple[float, float, float] | None, bool]:
        ref = getattr(cam_obj, "reference", None)
        if ref is None:
            return None, None, False
        loc = getattr(ref, "location", None)
        loc_t = None
        if loc is not None:
            try:
                loc_t = (float(loc.x), float(loc.y), float(loc.z))
            except Exception:
                loc_t = None
        acc = getattr(ref, "accuracy", None)
        acc_t = None
        if acc is not None:
            try:
                acc_t = (float(acc.x), float(acc.y), float(acc.z))
            except Exception:
                acc_t = None
        return loc_t, acc_t, bool(getattr(ref, "enabled", False))

    def _cam_ref_key(cam_obj: Any, fallback_idx: int) -> Any:
        raw_k = getattr(cam_obj, "key", None)
        if isinstance(raw_k, (int, str)):
            return raw_k
        return ("idx", fallback_idx)

    pre_cam_crs = get_camera_crs(chunk)
    raw_pre_wkt = getattr(pre_cam_crs, "wkt", None)
    pre_cam_crs_wkt = raw_pre_wkt.strip() if isinstance(raw_pre_wkt, str) and raw_pre_wkt.strip() else ""
    pre_cam_crs_georef = pre_cam_crs is not None and not is_local_or_engineering_crs(pre_cam_crs)

    cams_before = list(getattr(chunk, "cameras", None) or [])
    pre_refs: dict[Any, tuple[tuple[float, float, float] | None, tuple[float, float, float] | None, bool]] = {}
    for idx, cam in enumerate(cams_before):
        ckey = _cam_ref_key(cam, idx)
        if ckey in pre_refs:
            ckey = ("idx", idx)
        pre_refs[ckey] = _ref_snapshot(cam)

    ext = os.path.splitext(ref_path)[1].lower()
    if ext == ".xml" and hasattr(getattr(Metashape, "ReferenceFormat", None), "ReferenceFormatXML"):
        chunk.importReference(path=ref_path, format=Metashape.ReferenceFormat.ReferenceFormatXML)
    else:
        fmt_csv = getattr(getattr(Metashape, "ReferenceFormat", None), "ReferenceFormatCSV", None)
        eff_cols = columns.strip() if isinstance(columns, str) else ""
        eff_delim = delimiter if isinstance(delimiter, str) else ""
        eff_skip = int(skip_rows or 0)
        if not eff_cols:
            inferred_cols, inferred_delim, inferred_skip = _infer_reference_csv_format(ref_path)
            eff_cols = inferred_cols
            if not eff_delim:
                eff_delim = inferred_delim
            if eff_skip == 0:
                eff_skip = inferred_skip

        imp_kwargs: dict[str, Any] = {
            "path": ref_path,
            "format": fmt_csv,
            "columns": eff_cols,
            "skip_rows": eff_skip,
        }
        if eff_delim:
            imp_kwargs["delimiter"] = eff_delim
        if crs_str and str(crs_str).strip() and hasattr(Metashape, "CoordinateSystem"):
            imp_kwargs["crs"] = Metashape.CoordinateSystem(str(crs_str).strip())
        if create_markers:
            imp_kwargs["create_markers"] = True

        try:
            chunk.importReference(**imp_kwargs)
        except TypeError:
            chunk.importReference(path=ref_path, format=fmt_csv)

    post_cam_crs = get_camera_crs(chunk)
    raw_post_wkt = getattr(post_cam_crs, "wkt", None)
    post_cam_crs_wkt = raw_post_wkt.strip() if isinstance(raw_post_wkt, str) and raw_post_wkt.strip() else ""
    post_cam_crs_georef = post_cam_crs is not None and not is_local_or_engineering_crs(post_cam_crs)
    need_reproject = bool(
        pre_cam_crs_georef
        and pre_cam_crs_wkt
        and post_cam_crs_georef
        and post_cam_crs_wkt
        and pre_cam_crs_wkt != post_cam_crs_wkt
        and hasattr(Metashape, "CoordinateSystem")
        and hasattr(Metashape.CoordinateSystem, "transform")
        and hasattr(Metashape, "Vector")
    )
    src_crs = None
    src_is_geo = False
    if need_reproject:
        try:
            src_crs = Metashape.CoordinateSystem(pre_cam_crs_wkt)
            src_is_geo = classify_crs(src_crs) == "geographic"
        except Exception:
            src_crs = None

    cams_after = list(getattr(chunk, "cameras", None) or [])
    for idx, cam in enumerate(cams_after):
        new_loc, new_acc, new_enabled = _ref_snapshot(cam)
        if new_loc is None and new_acc is None:
            continue
        ckey = _cam_ref_key(cam, idx)
        old_snap = pre_refs.get(ckey) if ckey in pre_refs else pre_refs.get(("idx", idx))
        if old_snap is None:
            was_added_or_updated = True
        else:
            old_loc, old_acc, old_enabled = old_snap
            was_added_or_updated = (
                (new_loc is not None and new_loc != old_loc)
                or (new_acc is not None and new_acc != old_acc)
                or (not old_enabled and new_enabled)
            )
        if was_added_or_updated:
            if hasattr(cam, "meta"):
                try:
                    cam.meta["_autometashape_external_ref"] = "1"
                except Exception:
                    pass
        elif src_crs is not None and old_snap is not None and old_snap[0] is not None:
            ox, oy, _oz = old_snap[0]
            if src_is_geo and abs(ox) < 1e-4 and abs(oy) < 1e-4:
                continue
            ref = getattr(cam, "reference", None)
            loc = getattr(ref, "location", None) if ref is not None else None
            if loc is None:
                continue
            try:
                transformed = Metashape.CoordinateSystem.transform(loc, src_crs, post_cam_crs)
                tx, ty, tz = float(transformed.x), float(transformed.y), float(transformed.z)
                if math.isfinite(tx) and math.isfinite(ty) and math.isfinite(tz):
                    ref.location = Metashape.Vector([tx, ty, tz])
            except Exception:
                pass


def _chunks_share_camera_labels(chunks: list[Any], min_shared: int = 3) -> bool:
    """Return True if at least two chunks share ``>= min_shared`` verified camera identities."""

    def _cam_identities(cam: Any) -> set[tuple[Any, ...]]:
        ids: set[tuple[Any, ...]] = set()
        photo = getattr(cam, "photo", None)
        path = getattr(photo, "path", "") if photo is not None else ""
        if isinstance(path, str) and path.strip():
            ids.add(("path", os.path.normcase(os.path.abspath(path))))
        raw_lbl = getattr(cam, "label", None)
        lbl = raw_lbl.strip() if isinstance(raw_lbl, str) and raw_lbl.strip() else ""
        meta = getattr(photo, "meta", None) if photo is not None else None
        dt = _extract_meta_str(meta, "Exif/DateTimeOriginal")
        body = _extract_meta_str(meta, "Exif/BodySerialNumber") or _extract_meta_str(meta, "Exif/Model")
        if lbl and dt and body:
            ids.add(("exif", lbl, dt, body))
        return ids

    chunk_sets: list[set[tuple[Any, ...]]] = []
    for c in chunks:
        c_ids: set[tuple[Any, ...]] = set()
        for cam in getattr(c, "cameras", None) or []:
            c_ids.update(_cam_identities(cam))
        chunk_sets.append(c_ids)

    for i in range(len(chunk_sets)):
        for j in range(i + 1, len(chunk_sets)):
            if len(chunk_sets[i] & chunk_sets[j]) >= min_shared:
                return True
    return False


def _chunks_share_marker_labels(chunks: list[Any], min_shared: int = 3) -> bool:
    """Return True if at least two chunks share ``min_shared`` target/GCP marker labels."""
    marker_sets: list[set[str]] = []
    for c in chunks:
        labels = {
            m.label.strip()
            for m in (getattr(c, "markers", None) or [])
            if isinstance(getattr(m, "label", None), str) and m.label.strip()
        }
        marker_sets.append(labels)
    for i in range(len(marker_sets)):
        for j in range(i + 1, len(marker_sets)):
            if len(marker_sets[i] & marker_sets[j]) >= min_shared:
                return True
    return False


def _chunks_are_georeferenced(chunks: list[Any]) -> bool:
    """Return True if every aligned chunk has georeferenced camera references or CRS transform."""
    if not chunks:
        return False
    for c in chunks:
        gps_cams = 0
        for cam in getattr(c, "cameras", None) or []:
            if not (getattr(cam, "transform", None) and getattr(cam, "enabled", True)):
                continue
            ref = getattr(cam, "reference", None)
            loc = getattr(ref, "location", None) if ref is not None else None
            if (
                loc is not None
                and getattr(ref, "enabled", True)
                and isinstance(getattr(loc, "x", None), (int, float))
                and isinstance(getattr(loc, "y", None), (int, float))
            ):
                if abs(float(loc.x)) > 0.001 or abs(float(loc.y)) > 0.001:
                    gps_cams += 1
        if gps_cams >= 3:
            continue
        c_crs = getattr(c, "crs", None)
        has_real_crs = isinstance(getattr(c_crs, "wkt", None), str) and is_georeferenced_crs(c_crs)
        has_transform = getattr(getattr(c, "transform", None), "matrix", None) is not None
        if not (has_real_crs and has_transform):
            return False
    return True


def wait_for_user_resume(output_dir: str, psx_path: str) -> None:
    """Pauses pipeline execution to allow manual bounding box adjustment in Metashape GUI.

    Supports resuming via:
    1. Interactive terminal input [Enter].
    2. Standard input newline piped from a parent process / GUI.
    3. Sentinel signal file (.continue_crop) created in the output directory.
    """
    continue_file = os.path.join(output_dir, ".continue_crop")
    if os.path.exists(continue_file):
        try:
            os.remove(continue_file)
        except Exception:
            pass

    emit_ipc_event(IPC_PAUSE_CROP)
    print("\n=========================================================================", flush=True)
    print("  [PAUSE_CROP] PAUSED FOR MANUAL BOUNDING BOX IN AGISOFT METASHAPE PRO", flush=True)
    print("  Project checkpoint saved to:", flush=True)
    print(f"  --> {psx_path}", flush=True)
    print("  Instructions:", flush=True)
    print("  1. Open this project in Agisoft Metashape Pro GUI.", flush=True)
    print("  2. Use 'Resize Region' and 'Rotate Region' tools to frame the target structure.", flush=True)
    print("  3. Save the project inside Metashape Pro (Ctrl+S) and CLOSE Metashape Pro.", flush=True)
    print(
        "  4. In AutoMetashape Studio, click [[>] Continue Reconstruction] (or press [Enter] in terminal).", flush=True
    )
    print("=========================================================================", flush=True)

    # 1. Interactive terminal with Windows notification popup
    if sys.stdin and hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
        if sys.platform == "win32":
            try:
                import winsound

                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            except Exception:
                pass
            try:
                import ctypes
                import subprocess

                # MB_YESNO = 4, MB_ICONQUESTION = 0x20, MB_SYSTEMMODAL = 0x1000, IDYES = 6
                metashape_bin = os.path.normpath(os.path.join(os.path.dirname(sys.executable), "..", "metashape.exe"))
                if not os.path.isfile(metashape_bin):
                    from shutil import which

                    which_p = which("metashape.exe") or which("metashape")
                    if which_p and os.path.isfile(which_p):
                        metashape_bin = which_p
                    else:
                        for base in (
                            os.environ.get("PROGRAMFILES"),
                            os.environ.get("ProgramW6432"),
                            os.environ.get("PROGRAMFILES(X86)"),
                            os.environ.get("LOCALAPPDATA"),
                        ):
                            if base:
                                for sub in (
                                    os.path.join("Agisoft", "Metashape Pro", "metashape.exe"),
                                    os.path.join("Agisoft", "PhotoScan Pro", "photoscan.exe"),
                                    os.path.join("Programs", "Agisoft", "Metashape Pro", "metashape.exe"),
                                ):
                                    cand = os.path.join(base, sub)
                                    if os.path.isfile(cand):
                                        metashape_bin = cand
                                        break
                                if os.path.isfile(metashape_bin):
                                    break
                if not os.path.isfile(metashape_bin):
                    metashape_bin = "metashape.exe"

                res = ctypes.windll.user32.MessageBoxW(
                    0,
                    f"Camera alignment completed and saved to:\n{psx_path}\n\nWould you like to open Agisoft Metashape Pro now to adjust the bounding box?\n\n(Remember to save and CLOSE Metashape Pro before pressing Enter!)",
                    "AutoMetashape: Paused for Manual Cropping",
                    0x00000004 | 0x00000020 | 0x00001000,
                )
                if res == 6:  # IDYES
                    subprocess.Popen([metashape_bin, psx_path])
            except Exception:
                pass
        try:
            input("Press [Enter] to continue with GPU MVS Depth Maps and 600K Surface Meshing...")
            return
        except EOFError:
            pass

    # 2. GUI subprocess or non-interactive stream: background thread on stdin + file polling
    resume_flag = [False]

    def _stdin_reader():
        try:
            line = sys.stdin.readline()
            if line:
                resume_flag[0] = True
        except Exception:
            pass

    t = threading.Thread(target=_stdin_reader, daemon=True)
    t.start()

    while not resume_flag[0]:
        if os.path.exists(continue_file):
            try:
                os.remove(continue_file)
            except Exception:
                pass
            resume_flag[0] = True
            break
        time.sleep(0.5)

    print("  [PAUSE_CROP] Resume signal received! Reloading modified project from disk...", flush=True)


def save_checkpoint(doc, target_path=None):
    """Safely saves Metashape document ensuring read_only is overridden and chunk is re-synchronized."""
    try:
        doc.read_only = False
    except Exception:
        pass

    try:
        if target_path and not getattr(doc, "path", None):
            doc.save(target_path)
        elif target_path:
            doc.save(target_path)
        else:
            doc.save()
    except Exception as e:
        # Fallback: force unlock (POSIX-safe) and retry
        try:
            if target_path:
                _safe_remove_stale_psx_lock(target_path)
            doc.read_only = False
            if target_path:
                doc.save(target_path)
            else:
                doc.save()
        except Exception as retry_err:
            raise OSError(f"Failed to save Metashape project: {retry_err}") from e

    return doc.chunk


def _get_chunk_meta(chunk_obj: Any, key: str) -> str:
    """Safely read a string metadata entry from a Metashape Chunk or mock."""
    meta_obj = getattr(chunk_obj, "meta", None) if chunk_obj is not None else None
    if meta_obj is None:
        return ""
    try:
        if key in meta_obj:
            return str(meta_obj[key]).strip()
    except Exception:
        pass
    return ""


def _set_chunk_meta(chunk_obj: Any, key: str, value: str) -> None:
    """Safely write a string metadata entry to a Metashape Chunk or mock."""
    meta_obj = getattr(chunk_obj, "meta", None) if chunk_obj is not None else None
    if meta_obj is None:
        return
    try:
        meta_obj[key] = value
    except Exception:
        pass


def resolve_checkpoint_chunk(doc: Any) -> tuple[Any, int, bool]:
    """Safely resolve the active chunk and aligned camera count from a loaded checkpoint document.

    Optimized with single-pass aligned camera counting across chunks to prevent redundant iterations.

    Args:
        doc: Metashape.Document instance (or mock).

    Returns:
        tuple of (chunk, aligned_count, can_resume).
    """
    chunks = getattr(doc, "chunks", None) or []
    if not chunks:
        return None, 0, False

    best_chunk = None
    max_count = 0
    canonical_chunk = None
    canonical_count = 0

    non_icp_chunks = [c for c in chunks if not str(getattr(c, "label", "") or "").startswith("_ICP_")]
    if not non_icp_chunks:
        return None, 0, False

    for c in non_icp_chunks:
        cameras = getattr(c, "cameras", None) or []
        count = sum(1 for cam in cameras if getattr(cam, "transform", None) and getattr(cam, "enabled", True))
        if getattr(c, "label", None) == "Production_Reconstruction":
            canonical_chunk = c
            canonical_count = count
        if count > max_count:
            max_count = count
            best_chunk = c

    # 1. Prefer canonical label ONLY if it actually holds aligned cameras (or no other chunk does)
    if canonical_chunk is not None and (canonical_count >= 2 or max_count < 2):
        prod_chunk = canonical_chunk
        aligned_count = canonical_count
    else:
        # 2. Fall back to chunk with highest count of aligned cameras
        prod_chunk = best_chunk or canonical_chunk or non_icp_chunks[0]
        aligned_count = max_count if best_chunk is not None else canonical_count

    if prod_chunk is not None and hasattr(doc, "chunk"):
        doc.chunk = prod_chunk

    chunk = getattr(doc, "chunk", None)
    if chunk is None or not hasattr(chunk, "cameras") or not chunk.cameras:
        return None, 0, False

    can_resume = aligned_count >= 2
    return chunk, aligned_count, can_resume


@_managed_pipeline_resources
def run_reconstruction(
    images_dir: str,
    output_dir: str = None,
    align_quality: str = "high",
    align_photos: bool = True,
    build_depth_maps: bool = True,
    build_mesh: bool = True,
    build_texture: bool = True,
    keypoint_limit: int | None = None,
    keypoint_limit_per_mpx: int | None = None,
    tiepoint_limit: int | None = None,
    filter_stationary_points: bool = True,
    guided_matching: bool = True,
    adaptive_fitting: bool = False,
    reference_preselection_mode: str = "estimated",
    filter_tiepoints: bool = True,
    alignment_hygiene: bool = True,
    icp_bridge: bool = True,
    depth_quality: str = "high",
    depth_filtering: str | None = None,
    custom_faces: int = None,
    faces: int | None = None,
    texture_pages: int = None,
    points_spacing: float = 0.02,
    ortho_resolution: float | None = None,
    ortho_cull_faces: bool = True,
    fill_holes: bool = True,
    ghosting_filter: bool = True,
    rebake_texture: bool = False,
    crop_method: str = None,
    crop_padding: float = 0.05,
    min_quality: float = 0.5,
    disable_quality_filter: bool = False,
    no_crop: bool = False,
    pro_mode: bool | None = None,
    rolling_shutter: bool | None = None,
    close_holes: bool | None = None,
    pause_after_crop: bool = False,
    resume: bool = True,
    multi_chunk: str = "disable",
    chunk_align_method: str = "camera",
    preset: str = "pro",
    auto_params: bool = False,
    ground_cell_size: float = None,
    ground_max_angle: float = None,
    ground_max_distance: float = None,
    build_orthomosaic: bool = None,
    export_ortho: bool = False,
    build_dem: bool = None,
    export_dem: bool = False,
    build_point_cloud: bool | None = None,
    export_point_cloud: bool = False,
    point_cloud_format: str = "laz",
    classify_ground: bool = None,
    classify_points: bool = False,
    filter_point_confidence: int = None,
    export_report: bool = False,
    export_glb: bool = False,
    export_obj: bool = False,
    report_title: str = None,
    surface_type: str = "arbitrary",
    detect_markers: bool = False,
    target_type: str = "circular12",
    marker_tolerance: int = 50,
    import_reference: str = None,
    calibrate_colors: bool = False,
    smooth_mesh: bool = False,
    smooth_strength: float = 3.0,
    decimate_mesh: int = None,
    remove_lighting: bool = False,
    delighting_color_mode: bool = False,
    build_tiled_model: bool = False,
    tiled_model_format: str = "cesium",
    tile_size: int = 256,
    build_contours: bool = False,
    contour_interval: float = 1.0,
    contours_format: str = "shp",
    export_fbx: bool = False,
    export_ply: bool = False,
    export_dxf: bool = False,
    export_tie_points: bool = False,
    texture_format: str = "png",
    network_enable: bool = False,
    network_host: str = "127.0.0.1",
    network_port: int = 5840,
    network_path: str = "",
    network_independent_workers: bool = True,
    project_name: str | None = None,
    status_file: str | None = None,
    local_scratch_staging: bool = True,
    scratch_dir: str = "",
    min_scratch_free_gb: float = 100.0,
    exclude_folders: str | list[str] | tuple[str, ...] | None = None,
    photo_layout: str = "auto",
    reference_columns: str = "",
    reference_delimiter: str = "",
    reference_skip_rows: int = 0,
    reference_crs: str = "",
    create_markers: bool = False,
    source_rel: str = "",
    source_share: str = "",
    **kwargs: Any,
):
    """Executes the complete AutoMetashape photogrammetry reconstruction pipeline.

    Orchestrates end-to-end automated aerial and close-range photogrammetry processing:
    1. EXIF telemetry inspection, GSD calculation, and sensor optics compensation.
    2. Feature detection, tie-point matching, camera alignment, and self-calibration.
    3. Gradual tie-point selection filtering (Reprojection Error, Reconstruction Uncertainty, Projection Accuracy).
    4. MVS high-density depth map generation (CUDA/OpenCL hardware acceleration).
    5. Dense point cloud generation with automated ground and multiclass semantic classification.
    6. Arbitrary 3D surface mesh extraction with optional Laplacian smoothing and decimation.
    7. Multi-page 8K photogrammetric texture atlas parameterization and mosaic blending (16-page standard).
    8. Digital Elevation Model (DEM) and True Orthomosaic (direct mesh projection) generation.
    9. Deliverables export (glTF/GLB, Wavefront OBJ, Autodesk FBX, Stanford PLY, DXF, LAZ/LAS, GeoTIFF, PDF report).
    10. Distributed cluster processing support (Multi-Task delegate and Independent Project workers)
        with automated bad allocation memory detection and dynamic worker handoff.

    Args:
        images_dir: Directory containing input survey images (JPEG, TIFF, DNG).
        output_dir: Destination folder for output project (.psx) and exported assets.
        align_quality: Camera alignment resolution ("highest", "high", "medium", "low", "lowest").
        align_photos: Whether to run camera alignment.
        build_depth_maps: Whether to compute multi-view stereo depth maps.
        build_mesh: Whether to reconstruct 3D surface polygon mesh.
        build_texture: Whether to bake multi-page 8K texture atlas.
        keypoint_limit: Maximum feature keypoints detected per image.
        keypoint_limit_per_mpx: Adaptive keypoints detected per image megapixel.
        tiepoint_limit: Maximum tie-points matched per image pair.
        filter_stationary_points: Mask stationary tie points (e.g. camera rigs/lens dirt).
        guided_matching: Enable sub-pixel guided matching across image pairs.
        adaptive_fitting: Enable adaptive camera focal and lens distortion fitting.
        reference_preselection_mode: Pair preselection mode ("source", "estimated", "sequential").
        filter_tiepoints: Run USGS standard 3-stage gradual selection tie-point filtering.
        depth_quality: Depth map calculation quality level.
        depth_filtering: Depth map filtering mode ("mild", "moderate", "aggressive", "disabled").
        custom_faces: Target surface polygon count (e.g. 2,000,000 faces).
        texture_pages: Number of 8192x8192 (8K) texture atlas pages (default: 16).
        points_spacing: Point cloud sampling interval in meters.
        ortho_resolution: Ground sampling distance for exported orthomosaic in meters.
        ortho_cull_faces: Cull back-facing polygons during orthomosaic projection.
        fill_holes: Enable hole filling during texture blending.
        ghosting_filter: Enable ghosting artifact filter during texture blending.
        rebake_texture: Force re-baking UV parameterization and textures even if present.
        crop_method: Automated bounding box crop method ("gps", "tiepoints", or None).
        crop_padding: Safety bounding box margin ratio (default: 0.05).
        min_quality: Minimum image quality threshold for blur detection (0.0 to 1.0).
        rolling_shutter: Enable rolling shutter compensation for electronic shutters.
        close_holes: Planar surface hole closing level (0 to 100%).
        pause_after_crop: Pause execution for manual region editing in Metashape GUI.
        resume: Resume from existing project checkpoint without re-running finished stages.
        multi_chunk: Multi-chunk handling mode ("disable", "chunk_per_folder", "merge").
        chunk_align_method: Alignment method when merging chunks ("camera", "point").
        preset: Predefined processing configuration ("pro", "speed", "quality", "custom").
        auto_params: Automatically derive reconstruction settings from sensor telemetry.
        ground_cell_size: Cell size for automated ground classification in meters.
        ground_max_angle: Maximum terrain angle for ground classification in degrees.
        ground_max_distance: Maximum distance to terrain model for ground classification.
        build_orthomosaic: Build True Orthomosaic directly from 3D surface mesh.
        export_ortho: Export GeoTIFF True Orthomosaic raster.
        build_dem: Build Digital Elevation Model (DEM).
        export_dem: Export GeoTIFF DEM raster.
        build_point_cloud: Build dense point cloud.
        export_point_cloud: Export dense point cloud file.
        point_cloud_format: Format for exported point cloud ("laz", "las", "ply", "e57", "xyz").
        classify_ground: Run automated ground point classification.
        classify_points: Run multiclass AI semantic point classification.
        filter_point_confidence: Minimum point confidence threshold for cloud filtering.
        export_report: Export Metashape processing and calibration PDF report.
        export_glb: Export Binary glTF (.glb) model with embedded textures.
        export_obj: Export Wavefront OBJ (.obj) model with texture atlas.
        report_title: Custom title for generated PDF report.
        surface_type: Surface reconstruction type ("arbitrary" or "heightfield").
        detect_markers: Automatically detect coded/uncoded circular ground control targets.
        target_type: Marker target type ("circular12", "circular14", "circular16", "circular20").
        marker_tolerance: Detection tolerance for target markers (0 to 100).
        import_reference: Path to CSV reference file for camera coordinates / GCPs.
        calibrate_colors: Execute radiometric calibration and white balance.
        smooth_mesh: Apply Laplacian smoothing to surface mesh.
        smooth_strength: Smoothing strength factor.
        decimate_mesh: Target face count for mesh decimation.
        remove_lighting: Apply texture delighting (shadow/highlight removal).
        delighting_color_mode: Delighting color aggressiveness mode.
        build_tiled_model: Generate hierarchical 3D tiled model (LOD).
        tiled_model_format: Tiled model format ("cesium", "tls", "slpk", "osgb").
        tile_size: Pixel dimension for LOD tiles (default: 256).
        build_contours: Generate topographic contours from elevation model.
        contour_interval: Vertical elevation interval between contours in meters.
        contours_format: Topographic contour output format ("shp", "dxf", "geojson", "kml").
        export_fbx: Export Autodesk FBX (.fbx) model.
        export_ply: Export Stanford PLY (.ply) mesh model.
        export_dxf: Export AutoCAD DXF (.dxf) 3D faces model.
        export_tie_points: Export sparse tie points point cloud.
        texture_format: Texture atlas image format ("png", "tiff", "tif", "jpg", "jpeg").
        network_enable: Enable distributed Metashape network processing cluster.
        network_host: IP address or hostname of the cluster server.
        network_port: Port number of the cluster server (default: 5840).
        network_path: Network root path prefix for shared storage translation.
        network_independent_workers: Lock each project to an independent worker node executing
            strictly via the offline monolithic local scratch process (zero stage-by-stage fallback).
        project_name: Custom base name for project files and deliverables.
    """
    t_start = time.time()
    orig_explicit_network_path = (
        os.path.normpath(network_path.strip()) if isinstance(network_path, str) and network_path.strip() else ""
    )
    explicit_network_path = bool(orig_explicit_network_path)
    is_worker_cli = any("--worker" in str(arg).lower() for arg in sys.argv)
    # When running locally on a cluster worker (not coordinator), prefer the worker's own
    # configured local network_path root over any coordinator drive/UNC string passed on CLI.
    # Never let an ambient HKCU Registry settings.network_path hijack standalone local runs.
    if not network_enable and (explicit_network_path or is_worker_cli) and Metashape is not None:
        env_worker_root = os.environ.get("AUTOMETASHAPE_WORKER_ROOT", "").strip()
        if env_worker_root and os.path.isdir(env_worker_root):
            network_path = os.path.normpath(env_worker_root)
        else:
            app_obj = getattr(Metashape, "app", None)
            settings_obj = getattr(app_obj, "settings", None) if app_obj is not None else None
            local_np = getattr(settings_obj, "network_path", None) if settings_obj is not None else None
            if isinstance(local_np, str) and local_np.strip() and os.path.isdir(local_np.strip()):
                network_path = os.path.normpath(local_np.strip())

    # Normalize paths and resolve relative paths against network_path if running on worker node
    if network_path:
        network_path = os.path.normpath(network_path.strip())
        if images_dir and not os.path.isabs(images_dir):
            images_dir = os.path.normpath(os.path.join(network_path, images_dir))
        if output_dir and not os.path.isabs(output_dir):
            output_dir = os.path.normpath(os.path.join(network_path, output_dir))
        if status_file and not os.path.isabs(status_file):
            status_file = os.path.normpath(os.path.join(network_path, status_file))
        if import_reference and not os.path.isabs(import_reference):
            import_reference = os.path.normpath(os.path.join(network_path, import_reference))

    if source_rel and (not images_dir or not os.path.isdir(images_dir)):
        clean_rel = source_rel.strip().lstrip("\\/")
        src_candidates: list[str] = []
        env_src = os.environ.get("AUTOMETASHAPE_SOURCE_ROOT", "").strip()
        if env_src:
            src_candidates.append(env_src)
        try:
            from autometashape.cluster.config import get_default_config_path

            wcfg_p = get_default_config_path("worker_config.json", for_write=False)
            if wcfg_p and os.path.isfile(wcfg_p):
                with open(wcfg_p, "r", encoding="utf-8") as wcf:
                    wcfg = json.load(wcf)
                if isinstance(wcfg, dict) and isinstance(wcfg.get("source_root"), str) and wcfg["source_root"].strip():
                    src_candidates.append(wcfg["source_root"].strip())
        except Exception:
            pass
        if network_path:
            src_candidates.append(network_path)
        for sroot in src_candidates:
            cand_dir = os.path.normpath(os.path.join(sroot, clean_rel))
            if os.path.isdir(cand_dir):
                images_dir = cand_dir
                break

    if not project_name:
        project_name = infer_project_name(images_dir=images_dir, output_dir=output_dir)
    if not output_dir:
        output_dir = os.path.join(images_dir, project_name)

    if faces is not None and custom_faces is None:
        custom_faces = faces
    if no_crop and not crop_method:
        crop_method = "none"
    if disable_quality_filter:
        min_quality = 0.0
    if pro_mode:
        preset = "pro"

    # Auto-detect shared storage UNC root when cluster mode is enabled and network_path is empty
    # Always prioritize output_dir (Result SSD Share) over images_dir (Data Source SSD Share)
    if not network_path and network_enable:
        detected_unc = (
            resolve_result_network_root(output_dir) if extract_unc_root(output_dir) else extract_unc_root(images_dir)
        )
        if detected_unc:
            network_path = detected_unc
            print(f"  [Network Cluster] Auto-detected shared storage UNC root: {network_path}", flush=True)

    # Preserve original caller preference for forwarding to remote independent workers
    worker_local_scratch_pref = bool(local_scratch_staging)

    # Resolve Local Scratch Staging (Mechanism B)
    if network_enable:
        # On cluster coordinator, tasks are dispatched to remote cluster workers.
        # Coordinator must save directly to shared network storage (output_dir) so all
        # worker nodes can access the project checkpoint over UNC.
        local_scratch_staging = False
    local_staging_dir = None
    target_network_output = None
    resolved_scratch = ""
    if local_scratch_staging:
        resolved_scratch = scratch_dir or get_optimal_local_scratch_dir(min_scratch_free_gb)
        has_space, free_gb = check_scratch_disk_headroom(resolved_scratch, min_scratch_free_gb)

        is_already_in_scratch = bool(resolved_scratch and is_subpath(output_dir, resolved_scratch))
        if has_space and resolved_scratch and not is_already_in_scratch:
            cand_target_net = os.path.abspath(output_dir)
            if resume:
                cand_psx = os.path.join(cand_target_net, f"{project_name}.psx")
                cand_legacy = os.path.join(cand_target_net, "building_reconstruction.psx")
                ro_net_psx = (
                    cand_psx if os.path.isfile(cand_psx) else (cand_legacy if os.path.isfile(cand_legacy) else None)
                )
                expected_resume_assets: list[str] = []
                if export_obj:
                    expected_resume_assets.append("obj")
                if export_glb:
                    expected_resume_assets.append("glb")
                if export_fbx:
                    expected_resume_assets.append("fbx")
                if export_ply:
                    expected_resume_assets.append("ply")
                if export_dxf:
                    expected_resume_assets.append("dxf")
                if export_dem:
                    expected_resume_assets.append("dem")
                if export_ortho:
                    expected_resume_assets.append("ortho")
                if export_point_cloud:
                    expected_resume_assets.append("point_cloud")
                if export_tie_points:
                    expected_resume_assets.append("tie_points")
                if export_report:
                    expected_resume_assets.append("report")
                if build_tiled_model:
                    expected_resume_assets.append("tiled_model")
                has_pending_mutation = any(
                    [
                        rebake_texture,
                        close_holes,
                        smooth_mesh,
                        decimate_mesh,
                        remove_lighting,
                        calibrate_colors,
                        classify_ground,
                        classify_points,
                        pause_after_crop,
                        bool(filter_point_confidence and filter_point_confidence > 0),
                        bool(build_contours),
                        bool(build_point_cloud and not export_point_cloud),
                        bool(build_dem and not export_dem),
                        bool(build_orthomosaic and not export_ortho),
                    ]
                )
                if ro_net_psx and expected_resume_assets and not has_pending_mutation and Metashape is not None:
                    try:
                        from autometashape.core.verification import verify_project_deliverables

                        v_rep = verify_project_deliverables(
                            cand_target_net,
                            expected_assets=expected_resume_assets + ["psx"],
                            project_name=project_name,
                        )
                        if v_rep.get("intact"):
                            ro_doc = Metashape.Document()
                            try:
                                _safe_remove_stale_psx_lock(ro_net_psx)
                                ro_doc.open(ro_net_psx, read_only=True, ignore_lock=True)
                                ro_ch, _ro_ac, ro_ok = resolve_checkpoint_chunk(ro_doc)
                                assets_ok = bool(ro_ok and ro_ch is not None)
                                if assets_ok and any((export_obj, export_glb, export_fbx, export_ply, export_dxf)):
                                    assets_ok = _has_valid_mesh(ro_ch)
                                if assets_ok and export_dem:
                                    assets_ok = getattr(ro_ch, "elevation", None) is not None
                                if assets_ok and export_ortho:
                                    assets_ok = getattr(ro_ch, "orthomosaic", None) is not None
                                if assets_ok and export_point_cloud:
                                    assets_ok = _has_dense_points(ro_ch)
                                if assets_ok and build_tiled_model:
                                    assets_ok = getattr(ro_ch, "tiled_model", None) is not None
                                if assets_ok:
                                    print(
                                        f"  [Local Scratch Staging] All requested deliverables already verified intact "
                                        f"on '{cand_target_net}'; skipping scratch staging copy & re-export.",
                                        flush=True,
                                    )
                                    emit_ipc_event(IPC_COMPLETE)
                                    return
                            finally:
                                try:
                                    ro_doc.clear()
                                except Exception:
                                    pass
                    except Exception:
                        pass

            target_network_output = cand_target_net
            stage_hash = hashlib.sha256(os.path.normcase(target_network_output).encode("utf-8")).hexdigest()[:8]
            local_staging_dir = os.path.join(resolved_scratch, f"{project_name}_{stage_hash}_{os.getpid()}_local_stage")
            os.makedirs(local_staging_dir, exist_ok=True)
            output_dir = local_staging_dir
            print("=========================================================================", flush=True)
            print("  AUTOMETASHAPE: LOCAL HIGH-SPEED NVMe SCRATCH STAGING ENGAGED", flush=True)
            print(f"  Local Staging   : {local_staging_dir} ({free_gb:.1f} GB free)", flush=True)
            print(f"  Central Target  : {target_network_output}", flush=True)
            print("=========================================================================", flush=True)

            # Stage existing project checkpoint from central share if resume is requested
            if resume and target_network_output:
                cand_psx = os.path.join(target_network_output, f"{project_name}.psx")
                cand_legacy = os.path.join(target_network_output, "building_reconstruction.psx")
                net_psx = (
                    cand_psx if os.path.isfile(cand_psx) else (cand_legacy if os.path.isfile(cand_legacy) else None)
                )
                if net_psx:
                    local_psx = os.path.join(local_staging_dir, os.path.basename(net_psx))
                    print(
                        f"  [Local Scratch Staging] Staging existing project checkpoint from central share: "
                        f"{os.path.basename(net_psx)}...",
                        flush=True,
                    )
                    shutil.copy2(net_psx, local_psx)
                    net_files = get_psx_files_dir(net_psx)
                    local_files = os.path.join(local_staging_dir, os.path.basename(net_files))
                    if os.path.isdir(net_files):
                        print(
                            f"  [Local Scratch Staging] Staging project .files directory to local NVMe SSD: "
                            f"{os.path.basename(net_files)}...",
                            flush=True,
                        )
                        if os.path.isdir(local_files):
                            shutil.rmtree(local_files, ignore_errors=True)
                        shutil.copytree(
                            net_files,
                            local_files,
                            dirs_exist_ok=True,
                            ignore=_make_safe_copytree_ignore(
                                net_files, shutil.ignore_patterns("lock", "model.tmp", "*.tmp")
                            ),
                        )
            elif not resume and local_staging_dir:
                # Fresh run (--no-resume): purge only stale local NVMe scratch files, NEVER delete the
                # shared network .psx stub while the cluster batch is active (deleting the shared stub
                # causes Metashape Server io-error infinite retries if a fire-and-forget batch crashes
                # mid-run before final sync). _sync_staging_to_central_share() replaces the shared .psx
                # atomically once a fresh local .psx has been saved.
                for old_local_p in (
                    os.path.join(local_staging_dir, f"{project_name}.psx"),
                    os.path.join(local_staging_dir, "building_reconstruction.psx"),
                ):
                    old_local_f = get_psx_files_dir(old_local_p)
                    if os.path.isdir(old_local_f):
                        try:
                            shutil.rmtree(old_local_f, ignore_errors=True)
                        except Exception:
                            pass
                    if os.path.isfile(old_local_p):
                        try:
                            os.remove(old_local_p)
                        except Exception:
                            pass
        else:
            print(
                f"[Local Scratch Staging] Insufficient local disk headroom "
                f"({free_gb:.1f} GB < {min_scratch_free_gb} GB). "
                f"Falling back to direct storage output: {output_dir}",
                flush=True,
            )

    os.makedirs(output_dir, exist_ok=True)
    psx_out = os.path.join(output_dir, f"{project_name}.psx")
    legacy_psx = os.path.join(output_dir, "building_reconstruction.psx")

    # Initialize active status sidecar and capture initial completion snapshot for stale-run protection
    if not status_file:
        status_file = os.path.join(output_dir, "_autometashape_status.json")
    raw_host_id = (os.environ.get("COMPUTERNAME") or "").strip() or socket.gethostname() or "node"
    safe_host_id = re.sub(r"[^0-9A-Za-z_-]", "_", raw_host_id)[:24] or "node"
    run_id = f"{safe_host_id}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    if target_network_output:
        if status_file and not (local_staging_dir and is_subpath(status_file, local_staging_dir)):
            target_status_path = status_file
        else:
            target_status_path = os.path.join(target_network_output, "_autometashape_status.json")
    else:
        target_status_path = status_file
    initial_completed_snapshot = snapshot_completed_status(
        target_network_output or output_dir,
        status_path=target_status_path,
    )
    set_active_status_file(
        status_file,
        run_id=run_id,
        initial_completed_snapshot=initial_completed_snapshot,
        target_status_path=target_status_path,
    )

    # Pre-initialize doc/chunk before defining atexit sync handler so early exceptions never raise UnboundLocalError
    # Capture original stub chunk ID before direct-storage runs overwrite psx_out in place
    initial_stub_chunk_id = (
        _read_primary_chunk_id(os.path.join(get_psx_files_dir(psx_out), "project.zip"))
        if not local_staging_dir
        else None
    )

    doc = None
    chunk = None
    staging_checkpoint_saved = False
    doc_dirty = False

    def _save_stage_checkpoint(target_path: str | None = None) -> Any:
        nonlocal staging_checkpoint_saved, doc_dirty
        saved_chunk = save_checkpoint(doc, target_path or psx_out)
        staging_checkpoint_saved = True
        doc_dirty = False
        return saved_chunk

    def _sync_staging_to_central_share(replace_fresh_project: bool = False, is_atexit: bool = False) -> bool:
        if target_network_output and local_staging_dir and os.path.isdir(local_staging_dir):
            nonlocal doc, chunk
            if is_atexit and not staging_checkpoint_saved:
                print(
                    "  [Local Scratch Staging] Skipping atexit sync (no checkpoint saved; "
                    "preserving central share untouched and cleaning local NVMe scratch).",
                    flush=True,
                )
                if doc is not None:
                    try:
                        doc.clear()
                    except Exception:
                        pass
                    doc = None
                    chunk = None
                shutil.rmtree(local_staging_dir, ignore_errors=True)
                return True
            if doc is not None:
                try:
                    doc.clear()
                except Exception:
                    pass
                doc = None
                chunk = None
                import gc

                gc.collect()

            print(
                f"\n[Local Scratch Staging] Synchronizing staged project to central share: {target_network_output}...",
                flush=True,
            )
            local_lock = os.path.join(local_staging_dir, f"{project_name}.files", "lock")
            if os.path.isfile(local_lock):
                try:
                    os.remove(local_lock)
                except Exception:
                    pass
            # Reconcile single-chunk IDs (e.g. ICP mergeChunks 3/ -> 0/) against the shared
            # .psx stub BEFORE replacing .files so Metashape Worker's post-RunScript commit
            # never fails with "Can't open file: .../0/chunk.zip".
            reconciled, old_cid, new_cid = reconcile_staged_psx_chunk_id(
                local_staging_dir, target_network_output, project_name
            )
            if reconciled:
                print(
                    f"  [Local Scratch Staging] Reconciled staged chunk ID {old_cid} -> {new_cid} "
                    "to match shared .psx stub for cluster worker commit safety.",
                    flush=True,
                )
            # sync_staged_project_to_network() performs atomic sibling staging for .files and writes
            # .psx last, so we NEVER pre-delete target_network_output/<project>.files before copying.
            had_local_files = os.path.isdir(os.path.join(local_staging_dir, f"{project_name}.files"))
            sync_ok = sync_staged_project_to_network(
                local_staging_dir,
                target_network_output,
                run_id=run_id,
                initial_completed_snapshot=initial_completed_snapshot,
                status_path=target_status_path,
            )
            if sync_ok:
                if replace_fresh_project and not had_local_files:
                    net_stale_files = get_psx_files_dir(os.path.join(target_network_output, f"{project_name}.psx"))
                    if os.path.isdir(net_stale_files):
                        try:
                            shutil.rmtree(net_stale_files, ignore_errors=True)
                        except Exception:
                            pass
                if replace_fresh_project and project_name != "building_reconstruction":
                    old_legacy = os.path.join(target_network_output, "building_reconstruction.psx")
                    old_legacy_files = get_psx_files_dir(old_legacy)
                    if os.path.isdir(old_legacy_files):
                        try:
                            shutil.rmtree(old_legacy_files, ignore_errors=True)
                        except Exception:
                            pass
                    if os.path.isfile(old_legacy):
                        try:
                            os.remove(old_legacy)
                        except Exception:
                            pass
                if status_file and is_subpath(status_file, local_staging_dir):
                    rel_status = os.path.relpath(status_file, local_staging_dir)
                    set_active_status_file(
                        os.path.join(target_network_output, rel_status),
                        run_id=run_id,
                        initial_completed_snapshot=initial_completed_snapshot,
                        target_status_path=target_status_path,
                    )
                elif status_file:
                    set_active_status_file(
                        status_file,
                        run_id=run_id,
                        initial_completed_snapshot=initial_completed_snapshot,
                        target_status_path=target_status_path,
                    )
                else:
                    set_active_status_file(None)
                print(
                    f"  [Local Scratch Staging] [OK] Successfully synchronized all deliverables to "
                    f"{target_network_output}!",
                    flush=True,
                )
            else:
                print(
                    f"  [Local Scratch Staging] [ERROR] Failed to synchronize staged deliverables to {target_network_output}.",
                    file=sys.stderr,
                )
            return bool(sync_ok)
        return True

    if local_staging_dir:
        atexit.register(_sync_staging_to_central_share, False, True)
        _set_pipeline_resource("sync_fn", _sync_staging_to_central_share)
        _set_pipeline_resource("sync_needed", True)

    # -----------------------------------------------------------------------
    # Pro Photogrammetry Survey Physics & Telemetry Resolution
    # -----------------------------------------------------------------------
    survey_physics = None
    pro_plan = None
    usgs_stats = None
    rolling_shutter_explicit = rolling_shutter is not None
    build_pc_explicit = build_point_cloud is not None
    build_ortho_explicit = build_orthomosaic is not None
    if preset == "building":
        preset = "pro"
    is_auto = bool(auto_params) or (preset != "custom")

    if is_auto:
        try:
            if exclude_folders:
                survey_physics = analyze_survey_physics(
                    images_dir, output_dir=target_network_output or output_dir, exclude_folders=exclude_folders
                )
            else:
                survey_physics = analyze_survey_physics(images_dir, output_dir=target_network_output or output_dir)
            pro_plan = derive_pro_photogrammetry_plan(survey_physics)
            print_pro_engineering_report(survey_physics, pro_plan)

            if keypoint_limit is None:
                keypoint_limit = pro_plan.get("keypoint_limit", 50000)
            if keypoint_limit_per_mpx is None:
                keypoint_limit_per_mpx = pro_plan.get("keypoint_limit_per_mpx", 2000)
            if tiepoint_limit is None:
                tiepoint_limit = pro_plan.get("tiepoint_limit", 40000)
            if ortho_resolution is None:
                ortho_resolution = pro_plan.get("ortho_resolution", 0.05)
            if crop_method is None:
                crop_method = pro_plan["crop_method"]
            if custom_faces is None:
                custom_faces = pro_plan["custom_faces"]
            if texture_pages is None:
                texture_pages = pro_plan["texture_pages"]
            if build_orthomosaic is None:
                build_orthomosaic = pro_plan["build_orthomosaic"]
            if build_dem is None:
                build_dem = pro_plan["build_dem"]
            if build_point_cloud is None:
                build_point_cloud = pro_plan["build_point_cloud"]
            if classify_ground is None:
                classify_ground = pro_plan["classify_ground"]
            if rolling_shutter is None:
                rolling_shutter = pro_plan["rolling_shutter"]
            if close_holes is None:
                close_holes = pro_plan["close_holes"]
            if depth_filtering is None:
                depth_filtering = pro_plan["depth_filtering"]
            if surface_type == "arbitrary" and pro_plan.get("surface_type") == "heightfield":
                surface_type = "heightfield"
            if not remove_lighting and pro_plan.get("remove_lighting"):
                remove_lighting = True
                delighting_color_mode = True
            if ground_cell_size is None:
                ground_cell_size = pro_plan.get("ground_cell_size", 35.0)
            if ground_max_angle is None:
                ground_max_angle = pro_plan.get("ground_max_angle", 15.0)
            if ground_max_distance is None:
                ground_max_distance = pro_plan.get("ground_max_distance", 0.5)
        except Exception as e_prof:
            print(
                f"  [Survey Physics] Note: Telemetry analysis ({e_prof}); using standard production geomatics defaults.",
                flush=True,
            )

    # Final safety fallbacks
    if keypoint_limit is None:
        keypoint_limit = 50000
    if keypoint_limit_per_mpx is None:
        keypoint_limit_per_mpx = 2000
    if tiepoint_limit is None:
        tiepoint_limit = 40000
    if ortho_resolution is None:
        ortho_resolution = 0.05
    if depth_filtering is None:
        depth_filtering = "moderate"
    if rolling_shutter is None:
        rolling_shutter = True
    if crop_method is None:
        crop_method = "gps-square"
    if custom_faces is None:
        custom_faces = 2000000
    if texture_pages is None:
        texture_pages = 16
    is_pro_preset = preset == "pro" or is_auto
    if build_orthomosaic is None:
        build_orthomosaic = True if is_pro_preset else False
    if build_dem is None:
        build_dem = False
    if export_dem or build_contours:
        build_dem = True
    if build_point_cloud is None:
        build_point_cloud = False
    if classify_ground is None:
        classify_ground = False
    if close_holes is None:
        close_holes = False
    if not build_pc_explicit and (
        export_point_cloud
        or classify_ground
        or classify_points
        or (filter_point_confidence is not None and filter_point_confidence > 0)
    ):
        build_point_cloud = True
    if not build_ortho_explicit and export_ortho:
        build_orthomosaic = True
    eff_points_spacing = float(points_spacing or 0.02)
    if is_auto and abs(eff_points_spacing - 0.02) < 1e-6 and isinstance(survey_physics, dict):
        try:
            span_m = float(survey_physics.get("horizontal_span_m") or 0.0)
        except (TypeError, ValueError):
            span_m = 0.0
        if math.isfinite(span_m) and span_m > 300.0:
            eff_points_spacing = max(eff_points_spacing, round(min(0.25, span_m / 10000.0), 3))
        try:
            raw_gsd_cm = survey_physics.get("gsd_cm")
            gsd_cm_val = float(raw_gsd_cm) if raw_gsd_cm is not None else 0.0
        except (TypeError, ValueError):
            gsd_cm_val = 0.0
        if math.isfinite(gsd_cm_val) and gsd_cm_val > 2.0:
            eff_points_spacing = max(eff_points_spacing, round(min(0.25, gsd_cm_val / 100.0), 3))

    print("=========================================================================")
    if preset == "custom":
        preset_label = " [CUSTOM MANUAL CONFIGURATION]"
    elif preset:
        preset_label = f" [{preset.upper()} PRESET]"
    else:
        preset_label = " [AUTONOMOUS INFERENCE]" if is_auto else ""
    print(f"  AUTONOMOUS METASHAPE PHOTOGRAMMETRY PIPELINE{preset_label}")
    print("=========================================================================", flush=True)
    print(
        f"  Align Quality:      {align_quality.upper()} (Downscale: {ALIGN_DOWNSCALE_MAP.get(align_quality.lower(), 2)})"
    )
    print(f"  Keypoints / Tie:    {keypoint_limit:,} / {tiepoint_limit:,}")
    print(
        f"  Exclude Stationary: {filter_stationary_points} | Guided Matching: {guided_matching} | Adaptive Fitting: {adaptive_fitting}"
    )
    align_meth_label = chunk_align_method.upper() if chunk_align_method else "CAMERA"
    print(f"  Filter Tie Points:  {filter_tiepoints} | Multi-Chunk: {multi_chunk.upper()} (Method: {align_meth_label})")
    print(
        f"  Depth Maps Quality: {depth_quality.upper()} (Downscale: {DEPTH_DOWNSCALE_MAP.get(depth_quality.lower(), 4)}) | Filtering: {depth_filtering.capitalize()}"
    )
    if custom_faces >= 1_000_000:
        if custom_faces % 1_000_000 == 0:
            face_label = f"{custom_faces // 1_000_000}M"
        elif custom_faces % 100_000 == 0:
            face_label = f"{custom_faces / 1_000_000:.1f}M"
        else:
            face_label = f"{custom_faces // 1000}K"
    else:
        face_label = f"{custom_faces // 1000}K"
    print(f"  Target Mesh Faces:  {custom_faces:,} ({face_label})")
    print(
        f"  Texture Atlas:      {texture_pages} pages @ 8192x8192 (8K) | Fill Holes: {fill_holes} | Ghosting Filter: {ghosting_filter}"
    )
    print(
        f"  Bounding Box Crop:  {crop_method.upper()} | Rolling Shutter: {rolling_shutter} | Hole Closing: {close_holes}"
    )
    print(
        f"  Dense Point Cloud:  {'ENABLED' if build_point_cloud else 'DISABLED'} (Classify Ground: {classify_ground})"
    )
    print(
        f"  Elevation (DEM):    {'ENABLED' if build_dem else 'DISABLED'} | Orthomosaic: {'ENABLED' if build_orthomosaic else 'DISABLED'}"
    )
    print(f"  Quality PDF Report: {'ENABLED' if export_report else 'DISABLED'}")
    print(f"  Execution Mode:     {'RESUME CHECKPOINT (DEFAULT)' if resume else 'RESTART FROM SCRATCH'}")
    print("=========================================================================", flush=True)

    # Enable all available discrete high-performance GPUs (NVIDIA, AMD Radeon, Intel Arc A/B), excluding iGPUs
    from autometashape.cluster.hardware import compute_discrete_gpu_mask

    gpus = (
        Metashape.app.enumGPUDevices() if hasattr(Metashape, "app") and hasattr(Metashape.app, "enumGPUDevices") else []
    )
    discrete_mask, selected_gpu_devs = compute_discrete_gpu_mask(list(gpus))
    active_gpu_names = [
        f"{d['name']} ({d['mem_mb'] / 1024:.1f} GB VRAM)" if d.get("mem_mb") else d["name"] for d in selected_gpu_devs
    ]

    # When running in network worker mode, respect explicit operator overrides (AUTOMETASHAPE_EXPLICIT_GPU_MASK)
    # while self-healing poisoned gpu_mask==0 (e.g. interrupted CPU fallback in HKCU Registry) or 0xFFFFFFFF (iGPU).
    is_network_worker = is_worker_cli or (explicit_network_path and not network_enable)
    explicit_worker_mask = os.environ.get("AUTOMETASHAPE_EXPLICIT_GPU_MASK", "").strip()
    if explicit_worker_mask:
        print(
            f"[Hardware] Honoring explicit operator GPU mask ({explicit_worker_mask}).",
            flush=True,
        )
    elif not is_network_worker:
        if discrete_mask:
            Metashape.app.gpu_mask = discrete_mask
            if hasattr(Metashape.app, "cpu_enable"):
                Metashape.app.cpu_enable = False
            print(
                f"[Hardware] GPU: {', '.join(active_gpu_names)} (Mask: {discrete_mask}, CPU assist: Off)",
                flush=True,
            )
        else:
            Metashape.app.gpu_mask = 0
            if hasattr(Metashape.app, "cpu_enable"):
                Metashape.app.cpu_enable = True
            print("[Hardware] Running on CPU.", flush=True)
    elif discrete_mask > 0:
        cur_mask = getattr(Metashape.app, "gpu_mask", None)
        if cur_mask in (0, 0xFFFFFFFF, -1, None):
            try:
                Metashape.app.gpu_mask = discrete_mask
                reason = "self-healed from 0" if cur_mask == 0 else "dynamic discrete bitmask"
                print(
                    f"[Hardware] Network worker GPU ({reason}): {', '.join(active_gpu_names)} (Mask: {discrete_mask})",
                    flush=True,
                )
            except Exception:
                print(
                    "[Hardware] Network worker execution: honoring server/engine dynamic GPU orchestration.",
                    flush=True,
                )
        else:
            print(
                f"[Hardware] Network worker execution: honoring active GPU bitmask ({cur_mask}).",
                flush=True,
            )
    else:
        print("[Hardware] Network worker execution: honoring server/engine dynamic GPU orchestration.", flush=True)

    # Distributed Network Cluster Processing
    net_client = None
    cluster_enabled = False
    active_cluster_workers = []
    try:
        safe_net_port = int(network_port) if (network_port is not None and not isinstance(network_port, bool)) else 5840
        if not (1 <= safe_net_port <= 65535):
            safe_net_port = 5840
    except (TypeError, ValueError):
        safe_net_port = 5840
    resolved_net_display = format_host_port(str(network_host or "127.0.0.1"), safe_net_port)
    if network_enable and Metashape is not None and hasattr(Metashape, "app") and hasattr(Metashape.app, "settings"):
        try:
            resolved_net_display = resolve_cluster_server_address(
                cli_server=str(network_host or ""),
                default_port=safe_net_port,
            )
            eff_net_host, eff_net_port = split_host_port(resolved_net_display, default_port=safe_net_port)
            print("\n=========================================================================")
            print("  AUTOMETASHAPE: DISTRIBUTED NETWORK PROCESSING CLUSTER")
            print(f"  Server Host: {resolved_net_display}")
            if network_path:
                print(f"  Storage Root (UNC): {network_path}")
            print("=========================================================================", flush=True)

            Metashape.app.settings.network_enable = True
            Metashape.app.settings.network_host = eff_net_host
            Metashape.app.settings.network_port = int(eff_net_port)
            if network_path:
                Metashape.app.settings.network_path = str(network_path).strip()

            if hasattr(Metashape, "NetworkClient"):
                client = Metashape.NetworkClient()
                try:
                    connect_network_client(client, eff_net_host, int(eff_net_port))
                    raw_workers = client.workerList()
                    if isinstance(raw_workers, dict):
                        workers = raw_workers.get("workers", [])
                    elif isinstance(raw_workers, (list, tuple)):
                        workers = list(raw_workers)
                    else:
                        workers = []

                    active_cluster_workers = [
                        w
                        for w in workers
                        if is_healthy_online_worker(w)
                        and not (w.get("paused", False) if isinstance(w, dict) else getattr(w, "paused", False))
                    ]
                    print("  [Network Cluster] Connected to server successfully!", flush=True)
                    print(
                        f"  [Network Cluster] Cluster Nodes: {len(workers)} ({len(active_cluster_workers)} active workers)",
                        flush=True,
                    )
                    for idx, w in enumerate(workers, 1):
                        if isinstance(w, dict):
                            host_label = w.get("hostname", "Node")
                            g_mask = w.get("gpu_mask", "Auto")
                            prio = w.get("priority", 0)
                            cpu_en = w.get("cpu_enabled", False)
                        else:
                            host_label = getattr(w, "host", getattr(w, "hostname", "Node"))
                            g_mask = getattr(w, "gpu_mask", "Auto")
                            prio = getattr(w, "priority", 0)
                            cpu_en = getattr(w, "cpu_enabled", False)
                        print(
                            f"    * Node {idx}: {host_label} (GPU Mask: {g_mask}, CPU: {'On' if cpu_en else 'Off'}, Priority: {prio})",
                            flush=True,
                        )

                    if len(active_cluster_workers) > 0:
                        net_client = client
                        _set_pipeline_resource("net_client", client)
                        cluster_enabled = True
                    else:
                        try:
                            client.disconnect()
                        except Exception:
                            pass
                        print(
                            "  [Network Cluster] [NOTICE] 0 active worker nodes connected to server. Will execute tasks locally.",
                            flush=True,
                        )
                except Exception as e_net_conn:
                    try:
                        client.disconnect()
                    except Exception:
                        pass
                    print(
                        f"  [Network Cluster] [NOTICE] Server connection failed at {resolved_net_display} ({e_net_conn}). Processing locally.",
                        flush=True,
                    )
        except Exception as e_net_init:
            print(
                f"  [Network Cluster] [WARNING] Error configuring network processing: {e_net_init}. Processing locally.",
                flush=True,
            )
    elif Metashape is not None and hasattr(Metashape, "app") and hasattr(Metashape.app, "settings"):
        try:
            Metashape.app.settings.network_enable = False
        except Exception:
            pass

    doc = Metashape.Document()
    _set_pipeline_resource("doc", doc)
    resumed = False
    target_psx = psx_out if os.path.exists(psx_out) else (legacy_psx if os.path.exists(legacy_psx) else None)

    def _safe_reopen():
        load_path = (
            psx_out
            if os.path.exists(psx_out)
            else (target_psx if target_psx and os.path.exists(target_psx) else psx_out)
        )
        _safe_remove_stale_psx_lock(load_path)
        try:
            doc.open(load_path, read_only=False, ignore_lock=True)
        except Exception:
            try:
                doc.open(load_path, ignore_lock=True)
            except Exception:
                doc.open(load_path)
        try:
            doc.read_only = False
        except Exception:
            pass
        if status_file:
            set_active_status_file(
                status_file,
                run_id=run_id,
                initial_completed_snapshot=initial_completed_snapshot,
                target_status_path=target_status_path,
            )
        if doc.chunk is None and len(doc.chunks) > 0:
            doc.chunk = doc.chunks[0]

    def _rel_under_network_only(target_file: str) -> str | None:
        if not network_path or not target_file:
            return None
        norm_tgt = os.path.abspath(target_file).replace("\\\\", "/").replace("\\", "/")
        norm_net = network_path.strip().replace("\\\\", "/").replace("\\", "/").rstrip("/")
        try:
            abs_tgt = os.path.abspath(target_file)
            abs_net = os.path.abspath(network_path)
            if abs_net.startswith(r"\\") and abs_net.count("\\") == 3 and not abs_net.endswith("\\"):
                abs_net_norm = abs_net + "\\"
            else:
                abs_net_norm = abs_net
            if os.path.commonpath([abs_tgt, abs_net_norm]).lower().rstrip("\\") == abs_net.lower().rstrip("\\"):
                return os.path.relpath(abs_tgt, abs_net_norm).replace("\\", "/")
        except Exception:
            pass
        tgt_is_unc = target_file.strip().startswith((r"\\", "//"))
        net_is_unc = network_path.strip().startswith((r"\\", "//"))
        if tgt_is_unc and net_is_unc:
            net_parts = [p for p in norm_net.split("/") if p]
            tgt_parts = [p for p in norm_tgt.split("/") if p]
            if len(net_parts) >= 2 and len(tgt_parts) >= 2 and net_parts[1].lower() == tgt_parts[1].lower():
                net_tail = [p.lower() for p in net_parts[2:]]
                tgt_tail_lower = [p.lower() for p in tgt_parts[2:]]
                if tgt_tail_lower[: len(net_tail)] == net_tail:
                    rel = "/".join(tgt_parts[2 + len(net_tail) :])
                    if rel:
                        return rel
        return None

    def get_cluster_rel_path(target_file: str = "") -> str:
        tgt = target_file or psx_out
        rel_under = _rel_under_network_only(tgt)
        if rel_under:
            return rel_under
        return os.path.basename(tgt.replace("\\", "/"))

    def get_cluster_export_path(target_file: str) -> str:
        """Returns an absolute network-accessible path (UNC or local absolute) for cluster export tasks."""
        norm_tgt = os.path.abspath(target_file).replace("\\", "/")
        if network_path:
            is_unc = network_path.startswith(r"\\") or network_path.startswith("//")
            clean_net = network_path.strip().replace("\\", "/").rstrip("/")
            if is_unc:
                clean_net = "//" + clean_net.lstrip("/")
            if target_file.strip().startswith((r"\\", "//")) and is_unc:
                net_parts = [p for p in clean_net.split("/") if p]
                tgt_parts = [p for p in norm_tgt.split("/") if p]
                if len(net_parts) >= 2 and len(tgt_parts) >= 2 and net_parts[1].lower() != tgt_parts[1].lower():
                    return norm_tgt
            rel = _rel_under_network_only(target_file)
            if rel and rel.lower() != norm_tgt.lower() and not rel.lower().startswith(clean_net.lower()):
                return f"{clean_net}/{rel}"
        return norm_tgt

    def dispatch_cluster_task(
        tasks: Metashape.Task | list[Metashape.Task], task_desc: str, stage_key: str = ""
    ) -> bool:
        """Dispatch photogrammetry task(s) to the network cluster with real-time progress monitoring."""
        nonlocal chunk
        if not cluster_enabled or net_client is None:
            return False

        active_batch_id: int | None = None
        try:
            rel_psx = get_cluster_rel_path()
            if stage_key:
                emit_ipc_stage(stage_key, task_desc)
            print(
                f"\n[Network Cluster] Dispatching '{task_desc}' to cluster ({resolved_net_display})...",
                flush=True,
            )

            doc.save(psx_out)
            task_list = tasks if isinstance(tasks, (list, tuple)) else [tasks]
            chunk_target = doc.chunk or (doc.chunks[0] if doc.chunks else None)
            if chunk_target is None:
                print(f"  [Cluster] [ERROR] Document has no active chunk for '{task_desc}'", flush=True)
                return False
            if network_independent_workers:
                raise RuntimeError(
                    f"[Cluster] Illegal stage-by-stage network task dispatch attempted for '{task_desc}'. "
                    "The offline monolithic process is the exclusive execution method for independent workers."
                )
            net_tasks = [t.toNetworkTask(chunk_target) for t in _enable_subdivide_all(list(task_list))]
            try:
                doc.clear()
            except Exception:
                pass
            w_limit = None
            batch_id, was_attached = safe_create_cluster_batch(
                net_client,
                rel_psx,
                net_tasks,
                worker_limit=w_limit,
                force_fresh=False,
                shared_root=network_path or "",
                ticket_project_name=project_name,
                ticket_rel_output_dir=os.path.dirname(rel_psx),
            )
            active_batch_id = batch_id
            if was_attached:
                print(f"  [Cluster] Attached to existing batch #{batch_id} for '{task_desc}'", flush=True)

            t_task_start = time.time()
            last_progress = -1.0
            last_log_time = 0.0
            consec_rpc_errs = 0
            while True:
                time.sleep(1.0)
                try:
                    b_info = net_client.batchInfo(batch_id)
                    consec_rpc_errs = 0
                except Exception as e_rpc:
                    consec_rpc_errs += 1
                    if consec_rpc_errs >= 5:
                        raise RuntimeError(f"Lost connection polling batch #{batch_id}: {e_rpc}") from e_rpc
                    print(
                        f"  [Cluster Warning] Transient batchInfo error ({consec_rpc_errs}/5): {e_rpc}",
                        flush=True,
                    )
                    continue
                tasks_info = (
                    [t for t in (b_info.get("tasks") or []) if isinstance(t, dict)] if isinstance(b_info, dict) else []
                )
                if tasks_info:
                    total_prog = sum(float(t.get("progress") or 0.0) for t in tasks_info) / len(tasks_info)
                    active_task = next(
                        (t for t in tasks_info if t.get("state") in ("running", "submitted")), tasks_info[-1]
                    )
                    t_sub_name = active_task.get("name", task_desc)
                    sub_prog = float(active_task.get("progress") or 0.0)
                    now_t = time.time()
                    if abs(total_prog - last_progress) >= 0.5 or (
                        now_t - last_log_time >= 10.0 and total_prog != last_progress
                    ):
                        elapsed_min = (now_t - t_task_start) / 60.0
                        if len(tasks_info) > 1:
                            print(
                                f"  [Cluster Progress] {task_desc} - {t_sub_name}: {sub_prog:.1f}% (Overall: {total_prog:.1f}%, Elapsed: {elapsed_min:.1f} min)",
                                flush=True,
                            )
                        else:
                            print(
                                f"  [Cluster Progress] {task_desc}: {total_prog:.1f}% (Elapsed: {elapsed_min:.1f} min)",
                                flush=True,
                            )
                        last_progress = total_prog
                        last_log_time = now_t

                b_status, b_success, b_err = evaluate_cluster_batch_info(b_info)
                if b_success:
                    active_batch_id = None
                    elapsed_min = (time.time() - t_task_start) / 60.0
                    print(
                        f"  [Cluster] [OK] Task '{task_desc}' finished on cluster in {elapsed_min:.2f} min!", flush=True
                    )
                    break
                elif b_status == "aborted":
                    raw_b_st = str(b_info.get("state", "")).lower() if isinstance(b_info, dict) else ""
                    if raw_b_st not in ("completed", "failed", "aborted", "cancelled"):
                        try:
                            net_client.abortBatch(batch_id)
                        except Exception:
                            pass
                    active_batch_id = None
                    err_str = b_err or "aborted by operator or server"
                    print(
                        f"  [Cluster] [ABORTED] Task '{task_desc}' aborted: {err_str} "
                        "(skipping worker pause/failover and local fallback).",
                        flush=True,
                    )
                    raise _ClusterBatchAbortedError(f"Cluster batch #{batch_id} aborted for '{task_desc}': {err_str}")
                elif b_status == "failed":
                    raw_b_st = str(b_info.get("state", "")).lower() if isinstance(b_info, dict) else ""
                    if raw_b_st not in ("completed", "failed", "aborted", "cancelled"):
                        try:
                            net_client.abortBatch(batch_id)
                        except Exception:
                            pass
                    active_batch_id = None
                    err_str = b_err or "unknown cluster error"
                    print(f"  [Cluster] [ERROR] Task '{task_desc}' {b_status}: {err_str}", flush=True)

                    is_bad_alloc = any(
                        term in err_str.lower() for term in ("bad allocation", "bad_alloc", "out of memory")
                    ) or any(
                        any(term in str(e).lower() for term in ("bad allocation", "bad_alloc", "out of memory"))
                        for t in tasks_info
                        for e in (t.get("errors") or [])
                    )
                    if is_bad_alloc:
                        failed_w_id = None
                        last_e = b_info.get("last_error") if isinstance(b_info, dict) else None
                        if isinstance(last_e, dict) and last_e.get("worker_id") is not None:
                            failed_w_id = last_e.get("worker_id")
                        if failed_w_id is None:
                            for t in tasks_info:
                                for e in t.get("errors") or []:
                                    if isinstance(e, dict) and e.get("worker_id") is not None:
                                        failed_w_id = e.get("worker_id")
                                        break
                                if failed_w_id is not None:
                                    break
                                if t.get("worker_id") is not None:
                                    failed_w_id = t.get("worker_id")
                                    break
                        print(
                            f"\n  [Cluster Memory Gate] Worker node {failed_w_id} encountered bad allocation (out of memory) on '{task_desc}'.",
                            flush=True,
                        )
                        print(
                            f"  [Cluster] Terminating task on Worker {failed_w_id} and routing to another cluster machine...",
                            flush=True,
                        )
                        emit_ipc_event(f"@@AUTOMETASHAPE_BAD_ALLOC:{stage_key or 'task'}:{failed_w_id}@@")

                        orig_w_paused = False
                        paused_w = False
                        try:
                            orig_w_paused, w_list = _query_workers_and_pause_state(net_client, failed_w_id)
                            if failed_w_id is not None and not orig_w_paused:
                                net_client.setWorkerPaused(failed_w_id, True)
                                paused_w = True

                            other_workers = [
                                w
                                for w in w_list
                                if (w.get("worker_id") if isinstance(w, dict) else getattr(w, "id", None))
                                != failed_w_id
                                and is_healthy_online_worker(w)
                                and not (w.get("paused", False) if isinstance(w, dict) else getattr(w, "paused", False))
                            ]

                            if other_workers:
                                print(
                                    f"  [Cluster] Found {len(other_workers)} other active cluster node(s). Re-dispatching '{task_desc}'...",
                                    flush=True,
                                )
                                retry_batch_id, _ = safe_create_cluster_batch(
                                    net_client,
                                    rel_psx,
                                    net_tasks,
                                    worker_limit=None,
                                    force_fresh=True,
                                    shared_root=network_path or "",
                                    ticket_project_name=project_name,
                                    ticket_rel_output_dir=os.path.dirname(rel_psx),
                                )
                                active_batch_id = retry_batch_id

                                retry_ok = False
                                retry_rpc_errs = 0
                                while True:
                                    time.sleep(1.0)
                                    try:
                                        rb_info = net_client.batchInfo(retry_batch_id)
                                        retry_rpc_errs = 0
                                    except Exception as e_rrpc:
                                        retry_rpc_errs += 1
                                        if retry_rpc_errs >= 5:
                                            raise RuntimeError(
                                                f"Lost connection polling retry batch #{retry_batch_id}: {e_rrpc}"
                                            ) from e_rrpc
                                        continue
                                    rb_status, rb_success, rb_err = evaluate_cluster_batch_info(rb_info)
                                    if rb_success:
                                        print(
                                            f"  [Cluster] [OK] Task '{task_desc}' successfully finished on another cluster worker!",
                                            flush=True,
                                        )
                                        active_batch_id = None
                                        retry_ok = True
                                        break
                                    elif rb_status in ("failed", "aborted"):
                                        raw_rb_st = (
                                            str(rb_info.get("state", "")).lower() if isinstance(rb_info, dict) else ""
                                        )
                                        if raw_rb_st not in ("completed", "failed", "aborted", "cancelled"):
                                            try:
                                                net_client.abortBatch(retry_batch_id)
                                            except Exception:
                                                pass
                                        active_batch_id = None
                                        break

                                if retry_ok:
                                    break
                        except Exception as e_handoff:
                            print(
                                f"  [Cluster] Note: could not hand off task to another worker: {e_handoff}", flush=True
                            )
                        finally:
                            if paused_w and failed_w_id is not None:
                                try:
                                    net_client.setWorkerPaused(failed_w_id, orig_w_paused)
                                except Exception:
                                    pass

                    print(f"  [Cluster] Falling back to local execution for '{task_desc}'...", flush=True)
                    _safe_reopen()
                    chunk = doc.chunk
                    return False

            _safe_reopen()
            chunk = doc.chunk
            return True

        except _ClusterBatchAbortedError:
            raise
        except Exception as e_dispatch:
            if active_batch_id is not None:
                try:
                    net_client.abortBatch(active_batch_id)
                except Exception:
                    pass
            print(
                f"  [Cluster] [WARNING] Cluster dispatch exception: {e_dispatch}. Falling back to local execution...",
                flush=True,
            )
            _safe_reopen()
            chunk = doc.chunk
            return False

    if resume and target_psx:
        print(f"\n[Checkpoint] Found existing project (resume enabled): {target_psx}", flush=True)
        try:
            lock_file = os.path.join(get_psx_files_dir(target_psx), "lock")
            if _safe_remove_stale_psx_lock(target_psx):
                print(f"  [Auto-Recovery] Removed stale lock file from previous session: {lock_file}", flush=True)
            try:
                doc.open(target_psx, read_only=False, ignore_lock=True)
            except Exception:
                try:
                    doc.open(target_psx, ignore_lock=True)
                except Exception:
                    doc.open(target_psx)
            try:
                doc.read_only = False
            except Exception:
                pass
            resolved_chunk, aligned_count, can_resume = resolve_checkpoint_chunk(doc)
            orphan_icp = [
                c
                for c in getattr(doc, "chunks", None) or []
                if str(getattr(c, "label", "") or "").startswith("_ICP_") and c is not resolved_chunk
            ]
            finalized_flag = _get_chunk_meta(resolved_chunk, "_autometashape_alignment_finalized")
            interrupted_icp = bool(
                can_resume
                and resolved_chunk is not None
                and (
                    finalized_flag == "0"
                    or (
                        orphan_icp
                        and finalized_flag != "1"
                        and not _has_complete_depth_maps(resolved_chunk)[0]
                        and not _has_valid_mesh(resolved_chunk)
                    )
                )
            )
            if not can_resume or resolved_chunk is None or interrupted_icp:
                if interrupted_icp:
                    print(
                        f"  [Resume Guard] Detected interrupted alignment/ICP checkpoint "
                        f"(finalized={finalized_flag or 'unset'}, orphan_icp={len(orphan_icp)}). "
                        "Restarting cleanly from Step 1.",
                        flush=True,
                    )
                elif resolved_chunk is None:
                    print(
                        "  [Checkpoint] Project contains no valid chunks or cameras. Initializing fresh project.",
                        flush=True,
                    )
                else:
                    print(
                        f"  Existing project has insufficient aligned cameras ({aligned_count}). Restarting from Step 1.",
                        flush=True,
                    )
                try:
                    doc.clear()
                except Exception:
                    pass
                doc = Metashape.Document()
                _set_pipeline_resource("doc", doc)
                chunk = doc.addChunk()
                chunk.label = "Production_Reconstruction"
            else:
                if orphan_icp and hasattr(doc, "remove"):
                    try:
                        doc.remove(orphan_icp)
                        doc_dirty = True
                        print(
                            f"  [Resume Guard] Cleaned up {len(orphan_icp)} orphaned temporary ICP chunk(s).",
                            flush=True,
                        )
                    except Exception:
                        pass
                chunk = resolved_chunk
                print(
                    f"  Successfully loaded project with {len(chunk.cameras)} cameras ({aligned_count} aligned).",
                    flush=True,
                )
                print(
                    "  Skipping Steps 1-3 (Ingestion, Sharpness Filter, Feature Matching, Alignment).",
                    flush=True,
                )
                resumed = True
        except Exception as e:
            print(f"  Failed to load checkpoint ({e}). Starting fresh project.", flush=True)
            try:
                doc.clear()
            except Exception:
                pass
            doc = Metashape.Document()
            _set_pipeline_resource("doc", doc)
            chunk = doc.addChunk()
            chunk.label = "Production_Reconstruction"
    else:
        files_dir = get_psx_files_dir(psx_out)
        if not resume:
            active_doc_path = (
                getattr(getattr(getattr(Metashape, "app", None), "document", None), "path", "")
                if Metashape is not None
                else ""
            ) or ""
            same_active_doc = False
            if isinstance(active_doc_path, str) and active_doc_path.strip() and os.path.isfile(psx_out):
                try:
                    if os.path.isfile(active_doc_path) and os.path.samefile(active_doc_path, psx_out):
                        same_active_doc = True
                except OSError:
                    pass
                if not same_active_doc:
                    same_active_doc = _safe_norm_realpath(active_doc_path) == _safe_norm_realpath(psx_out)
            psx_under_explicit_net = False
            if (explicit_network_path or is_worker_cli) and (network_path or orig_explicit_network_path):
                try:
                    psx_under_explicit_net = (bool(network_path) and is_subpath(psx_out, network_path)) or (
                        bool(orig_explicit_network_path) and is_subpath(psx_out, orig_explicit_network_path)
                    )
                except Exception:
                    psx_under_explicit_net = False
            is_live_worker_psx = os.path.isfile(psx_out) and (
                same_active_doc or (psx_under_explicit_net and not network_enable and local_staging_dir is None)
            )
            if is_live_worker_psx:
                print(
                    "\n[Run Mode] Fresh reconstruction on active cluster batch project (--no-resume); "
                    "preserving live stub on disk until first checkpoint save.",
                    flush=True,
                )
            elif os.path.isdir(files_dir) or os.path.exists(psx_out) or (target_psx and os.path.exists(target_psx)):
                print(
                    f"\n[Run Mode] Starting fresh reconstruction from scratch (--no-resume specified). Overwriting previous run in: {output_dir}",
                    flush=True,
                )
                if os.path.isdir(files_dir):
                    try:
                        shutil.rmtree(files_dir, ignore_errors=True)
                    except Exception:
                        pass
                if os.path.isfile(psx_out):
                    try:
                        os.remove(psx_out)
                    except Exception:
                        pass
                if target_psx and target_psx != psx_out and os.path.isfile(target_psx):
                    try:
                        os.remove(target_psx)
                    except Exception:
                        pass
                # Never delete target_network_output .psx/.files mid-run during local scratch staging;
                # _sync_staging_to_central_share(replace_fresh_project=True) replaces them atomically on completion.
        chunk = doc.addChunk()
        chunk.label = "Production_Reconstruction"
        doc_dirty = True

    def _add_photos_with_layout(target_chunk: Any, paths: list[str]) -> None:
        lay_str = (photo_layout or "auto").strip().lower()
        img_layout_cls = getattr(Metashape, "ImageLayout", None) if Metashape is not None else None
        lay_enum = None
        if img_layout_cls is not None and lay_str != "auto":
            if lay_str == "flat":
                lay_enum = getattr(img_layout_cls, "FlatLayout", None)
            elif lay_str == "multiplane":
                lay_enum = getattr(img_layout_cls, "MultiplaneLayout", None)
        if lay_enum is not None:
            try:
                target_chunk.addPhotos(paths, layout=lay_enum)
                return
            except TypeError:
                pass
        target_chunk.addPhotos(paths)

    def _run_markers_and_reference(target_chunk: Any) -> None:
        if detect_markers:
            print(
                f"\n[Target Detection] Detecting target markers (Type: {target_type}, "
                f"Tolerance: {marker_tolerance})...",
                flush=True,
            )
            try:
                tt_enum = TARGET_TYPE_MAP.get(target_type.lower(), Metashape.TargetType.CircularTarget12bit)
                target_chunk.detectMarkers(target_type=tt_enum, tolerance=marker_tolerance)
                print(f"  Target detection completed! Found {len(target_chunk.markers)} markers.", flush=True)
            except Exception as e_mk:
                print(f"  [WARNING] Marker detection issue: {e_mk}. Continuing...", flush=True)

        if import_reference and os.path.isfile(import_reference):
            print(f"\n[GCP Reference] Importing ground control points from: {import_reference}...", flush=True)
            try:
                _import_reference_safely(
                    target_chunk,
                    import_reference,
                    columns=reference_columns,
                    delimiter=reference_delimiter,
                    skip_rows=reference_skip_rows,
                    crs_str=reference_crs,
                    create_markers=create_markers,
                )
                target_chunk.updateTransform()
                print("  Reference import and georeferencing transform updated.", flush=True)
            except ValueError:
                raise
            except Exception as e_ref:
                print(f"  [WARNING] Reference import issue: {e_ref}. Continuing...", flush=True)

    use_multi_chunk = False
    hygiene_z0_info: dict[str, Any] = {"skipped": True, "anchor_z0": None}
    if not resumed:
        align_downscale = ALIGN_DOWNSCALE_MAP.get(align_quality.lower(), 2)
        _default_presel = getattr(
            getattr(Metashape, "ReferencePreselectionMode", None),
            "ReferencePreselectionEstimated",
            None,
        )
        presel_mode_enum = PRESEL_MODE_MAP.get(
            (reference_preselection_mode or "estimated").lower(),
            _default_presel,
        )

        if cluster_enabled and network_independent_workers:
            if survey_physics and int(survey_physics.get("photo_count") or 0) > 0:
                total_photos = int(survey_physics["photo_count"])
            else:
                if exclude_folders:
                    groups = discover_image_subfolder_groups(
                        images_dir, output_dir=target_network_output or output_dir, exclude_folders=exclude_folders
                    )
                else:
                    groups = discover_image_subfolder_groups(images_dir, output_dir=target_network_output or output_dir)
                total_photos = sum(len(imgs) for imgs in groups.values())
            if total_photos == 0:
                raise ValueError(f"No valid image files found recursively in '{images_dir}'!")
            emit_ipc_stage("ingest", f"Staging lightweight coordinator stub ({total_photos:,} photos)")
            print(
                f"\n[Cluster Coordinator] Skipping coordinator addPhotos/quality/alignment ({total_photos:,} photos); "
                "dedicated worker will ingest & process once.",
                flush=True,
            )
        else:
            # Step 1: Discover Images (Single-folder or Multi-Subfolder Chunks), reusing telemetry scan when present
            if (
                isinstance(survey_physics, dict)
                and isinstance(survey_physics.get("photo_groups"), dict)
                and survey_physics["photo_groups"]
            ):
                groups = survey_physics["photo_groups"]
            elif exclude_folders:
                groups = discover_image_subfolder_groups(
                    images_dir, output_dir=target_network_output or output_dir, exclude_folders=exclude_folders
                )
            else:
                groups = discover_image_subfolder_groups(images_dir, output_dir=target_network_output or output_dir)
            total_photos = sum(len(imgs) for imgs in groups.values())
            if total_photos == 0:
                raise ValueError(f"No valid image files found recursively in '{images_dir}'!")

            if multi_chunk == "force" and len(groups) >= 1:
                use_multi_chunk = True
            elif multi_chunk == "auto" and len(groups) > 1:
                use_multi_chunk = True
            elif multi_chunk == "disable":
                use_multi_chunk = False

            if use_multi_chunk:
                print(
                    f"\n[Multi-Chunk Mode] Detected {len(groups)} distinct image subfolders ({total_photos:,} photos).",
                    flush=True,
                )
                print(
                    "  Ingesting each subfolder into an independent chunk for drift-free alignment...",
                    flush=True,
                )

                for c in list(doc.chunks):
                    if len(c.cameras) == 0:
                        doc.remove(c)

                created_chunks = []
                for idx, (grp_name, filepaths) in enumerate(groups.items()):
                    sub_chunk = doc.addChunk()
                    sub_chunk.label = f"Flight_{idx + 1}_{grp_name}"
                    emit_ipc_stage(
                        "ingest",
                        f"Ingesting Chunk {idx + 1}/{len(groups)} ('{sub_chunk.label}'): {len(filepaths):,} photos",
                    )
                    print(
                        f"\n[1/7] Ingesting Chunk {idx + 1}/{len(groups)} ('{sub_chunk.label}'): "
                        f"{len(filepaths):,} photos...",
                        flush=True,
                    )
                    _add_photos_with_layout(sub_chunk, filepaths)
                    print(f"  Loaded {len(sub_chunk.cameras):,} cameras into '{sub_chunk.label}'.", flush=True)

                    if min_quality > 0.0:
                        filter_image_quality(sub_chunk, min_quality=min_quality)

                    _apply_rolling_shutter_to_chunk(
                        sub_chunk,
                        bool(rolling_shutter),
                        explicit_override=rolling_shutter_explicit,
                        chunk_label=sub_chunk.label,
                    )

                    _run_markers_and_reference(sub_chunk)

                    if alignment_hygiene:
                        sanitize_camera_gps(sub_chunk)

                    created_chunks.append(sub_chunk)

                if alignment_hygiene and created_chunks:
                    z0_anchor_chunk = max(
                        created_chunks,
                        key=lambda c: (
                            compute_block_backbone_score(
                                list(getattr(c, "cameras", None) or []),
                                metric_crs=_is_metric_crs(get_camera_crs(c)),
                                crs=get_camera_crs(c),
                            )[0],
                            len(getattr(c, "cameras", None) or []),
                        ),
                    )
                    anchor_res = normalize_flight_takeoff_z0(z0_anchor_chunk)
                    shared_anchor_z0: float | None = (
                        float(anchor_res["anchor_z0"]) if anchor_res.get("anchor_z0") is not None else None
                    )
                    for sub_chunk in created_chunks:
                        if sub_chunk is not z0_anchor_chunk:
                            normalize_flight_takeoff_z0(sub_chunk, anchor_z0_override=shared_anchor_z0)

                if not align_photos:
                    print("\n[INFO] Multi-chunk photo alignment skipped by workflow selection.", flush=True)
                    if created_chunks:
                        doc.chunk = created_chunks[0]
                        chunk = doc.chunk
                else:
                    # Step 2: Feature Detection & Matching per chunk
                    for idx, c in enumerate(created_chunks):
                        _set_chunk_meta(c, "_autometashape_alignment_finalized", "0")
                        emit_ipc_stage("match", f"GPU Feature Matching for Chunk {idx + 1}/{len(created_chunks)}")
                        print(
                            f"\n[2/7] GPU Feature Matching for Chunk {idx + 1}/{len(created_chunks)} "
                            f"('{c.label}', {len(c.cameras):,} cameras)...",
                            flush=True,
                        )
                        t_match = time.time()
                        c.matchPhotos(
                            downscale=align_downscale,
                            generic_preselection=True,
                            reference_preselection=True,
                            reference_preselection_mode=presel_mode_enum,
                            keypoint_limit=keypoint_limit,
                            keypoint_limit_per_mpx=keypoint_limit_per_mpx,
                            tiepoint_limit=tiepoint_limit,
                            mask_tiepoints=False,
                            filter_stationary_points=filter_stationary_points,
                            guided_matching=guided_matching,
                        )
                        print(
                            f"  Matching finished for '{c.label}' in {(time.time() - t_match) / 60:.2f} min.",
                            flush=True,
                        )

                    # Step 3: Camera Alignment per chunk
                    for idx, c in enumerate(created_chunks):
                        emit_ipc_stage("align", f"Aligning Cameras for Chunk {idx + 1}/{len(created_chunks)}")
                        print(
                            f"\n[3/7] Aligning Cameras for Chunk {idx + 1}/{len(created_chunks)} "
                            f"('{c.label}', Adaptive Fitting: {adaptive_fitting})...",
                            flush=True,
                        )
                        t_align = time.time()
                        c.alignCameras(adaptive_fitting=adaptive_fitting)
                        if not adaptive_fitting:
                            zero_unstable_lens_params(c)
                        aligned_count = sum(1 for cam in c.cameras if cam.transform and cam.enabled)
                        enabled_count = sum(1 for cam in c.cameras if cam.enabled)
                        print(
                            f"  Chunk '{c.label}' alignment finished in {(time.time() - t_align) / 60:.2f} min. "
                            f"Aligned: {aligned_count}/{enabled_count} active cameras.",
                            flush=True,
                        )

                        if filter_tiepoints:
                            usgs_stats = filter_tie_points(c, adaptive_fitting=adaptive_fitting)

                        try:
                            c.updateTransform()
                        except Exception:
                            pass

                    aligned_chunks = [
                        c for c in created_chunks if sum(1 for cam in c.cameras if cam.transform and cam.enabled) >= 2
                    ]
                    if len(aligned_chunks) == 0:
                        raise RuntimeError(
                            "No cameras could be aligned across any flight subfolder! "
                            "Please verify photo quality and overlap."
                        )

                    anchor_chunk = max(
                        aligned_chunks,
                        key=lambda c: (
                            compute_block_backbone_score(
                                [cam for cam in c.cameras if cam.transform and cam.enabled],
                                metric_crs=_is_metric_crs(get_camera_crs(c)),
                                crs=get_camera_crs(c),
                            )[0],
                            sum(1 for cam in c.cameras if cam.transform and cam.enabled),
                        ),
                    )
                    ref_key = anchor_chunk.key
                    merge_chunk_keys = [c.key for c in aligned_chunks]
                    align_chunk_keys = [c.key for c in aligned_chunks]
                    if len(aligned_chunks) < len(created_chunks):
                        skipped_labels = [c.label for c in created_chunks if c not in aligned_chunks]
                        print(
                            f"  [Multi-Chunk] Skipping {len(skipped_labels)} unaligned chunk(s) "
                            f"from merge: {skipped_labels}",
                            flush=True,
                        )

                    if len(aligned_chunks) >= 2:
                        align_mode = chunk_align_method.lower() if chunk_align_method else "camera"
                        has_shared_cams = _chunks_share_camera_labels(aligned_chunks)
                        has_shared_markers = _chunks_share_marker_labels(aligned_chunks)
                        chunks_georef = _chunks_are_georeferenced(aligned_chunks)
                        if align_mode == "point":
                            print(
                                f"\n[Chunk Alignment] Registering {len(align_chunk_keys)} aligned chunks onto anchor "
                                f"'{anchor_chunk.label}' using Point-Based RANSAC ICP (method=0, fit_scale=True)...",
                                flush=True,
                            )
                            try:
                                doc.alignChunks(
                                    chunks=align_chunk_keys,
                                    reference=ref_key,
                                    method=0,
                                    fit_scale=True,
                                    downscale=align_downscale,
                                    keypoint_limit=keypoint_limit,
                                )
                                for sec_chunk in aligned_chunks:
                                    if sec_chunk is anchor_chunk:
                                        continue
                                    for cam in getattr(sec_chunk, "cameras", None) or []:
                                        if getattr(cam, "reference", None) is not None:
                                            cam.reference.enabled = False
                                print(
                                    "  [Chunk Alignment] Point-Based RANSAC ICP chunk alignment succeeded!", flush=True
                                )
                            except Exception as e_align:
                                fb_method = 1 if has_shared_markers else (2 if has_shared_cams else None)
                                if fb_method is not None:
                                    print(
                                        f"  [Chunk Alignment] Point-based ICP raised '{e_align}'; "
                                        f"falling back to method={fb_method}...",
                                        flush=True,
                                    )
                                    try:
                                        doc.alignChunks(
                                            chunks=align_chunk_keys,
                                            reference=ref_key,
                                            method=fb_method,
                                            fit_scale=False,
                                        )
                                        print(
                                            f"  [Chunk Alignment] Fallback chunk alignment (method={fb_method}) succeeded!",
                                            flush=True,
                                        )
                                    except Exception as e_cam:
                                        print(
                                            f"  [Chunk Alignment] Fallback alignment raised '{e_cam}'; "
                                            "proceeding with native camera transforms.",
                                            flush=True,
                                        )
                                else:
                                    print(
                                        f"  [Chunk Alignment] Point-based ICP raised '{e_align}'; "
                                        "proceeding with native camera transforms.",
                                        flush=True,
                                    )
                        elif has_shared_cams:
                            print(
                                f"\n[Chunk Alignment] Registering {len(align_chunk_keys)} aligned chunks sharing camera "
                                f"labels onto '{anchor_chunk.label}' (method=2)...",
                                flush=True,
                            )
                            try:
                                doc.alignChunks(
                                    chunks=align_chunk_keys,
                                    reference=ref_key,
                                    method=2,
                                    fit_scale=False,
                                )
                                print(
                                    "  [Chunk Alignment] Camera/GPS-based chunk alignment (method=2) succeeded!",
                                    flush=True,
                                )
                            except Exception as e_cam:
                                print(
                                    f"  [Chunk Alignment] Camera-based registration raised '{e_cam}'; "
                                    "falling back to Point-Based RANSAC ICP (method=0)...",
                                    flush=True,
                                )
                                try:
                                    doc.alignChunks(
                                        chunks=align_chunk_keys,
                                        reference=ref_key,
                                        method=0,
                                        fit_scale=True,
                                        downscale=align_downscale,
                                        keypoint_limit=keypoint_limit,
                                    )
                                    print(
                                        "  [Chunk Alignment] Point-Based RANSAC ICP chunk alignment succeeded!",
                                        flush=True,
                                    )
                                except Exception as e_align:
                                    print(
                                        f"  [Chunk Alignment] Point-based alignment raised '{e_align}'; "
                                        "proceeding with native camera transforms.",
                                        flush=True,
                                    )
                        elif has_shared_markers:
                            print(
                                f"\n[Chunk Alignment] Registering {len(align_chunk_keys)} aligned chunks via shared "
                                f"markers onto '{anchor_chunk.label}' (method=1)...",
                                flush=True,
                            )
                            try:
                                doc.alignChunks(
                                    chunks=align_chunk_keys,
                                    reference=ref_key,
                                    method=1,
                                    fit_scale=False,
                                )
                                print(
                                    "  [Chunk Alignment] Marker-based chunk alignment (method=1) succeeded!", flush=True
                                )
                            except Exception as e_mk:
                                print(
                                    f"  [Chunk Alignment] Marker-based registration raised '{e_mk}'; "
                                    "proceeding with native camera transforms.",
                                    flush=True,
                                )
                        elif chunks_georef:
                            print(
                                f"\n[Chunk Alignment] {len(align_chunk_keys)} disjoint georeferenced chunks detected; "
                                "preserving native georeferenced transforms for merge.",
                                flush=True,
                            )
                        else:
                            print(
                                f"\n[Chunk Alignment] Registering {len(align_chunk_keys)} unreferenced chunks onto anchor "
                                f"'{anchor_chunk.label}' using Point-Based RANSAC ICP (method=0, fit_scale=True)...",
                                flush=True,
                            )
                            try:
                                doc.alignChunks(
                                    chunks=align_chunk_keys,
                                    reference=ref_key,
                                    method=0,
                                    fit_scale=True,
                                    downscale=align_downscale,
                                    keypoint_limit=keypoint_limit,
                                )
                                for sec_chunk in aligned_chunks:
                                    if sec_chunk is anchor_chunk:
                                        continue
                                    for cam in getattr(sec_chunk, "cameras", None) or []:
                                        if getattr(cam, "reference", None) is not None:
                                            cam.reference.enabled = False
                                print(
                                    "  [Chunk Alignment] Point-Based RANSAC ICP chunk alignment succeeded!", flush=True
                                )
                            except Exception as e_align:
                                print(
                                    f"  [Chunk Alignment] Point-based alignment raised '{e_align}'; "
                                    "proceeding with native camera transforms.",
                                    flush=True,
                                )
                    else:
                        print(
                            f"\n[Chunk Alignment] Anchor chunk '{anchor_chunk.label}' is the only flight with aligned "
                            "cameras; skipping chunk registration.",
                            flush=True,
                        )

                    print(
                        f"\n[Chunk Merging] Merging {len(merge_chunk_keys)} chunks "
                        "into unified production reconstruction...",
                        flush=True,
                    )
                    try:
                        doc.mergeChunks(chunks=merge_chunk_keys, merge_tiepoints=True)
                    except Exception as e_merge:
                        print(
                            f"  [Chunk Merging] Note: merge_tiepoints raised '{e_merge}'; merging camera transforms...",
                            flush=True,
                        )
                        doc.mergeChunks(chunks=merge_chunk_keys, merge_tiepoints=False)

                    doc.chunk = doc.chunks[-1]
                    chunk = doc.chunk
                    chunk.label = "Production_Reconstruction"
                    if not adaptive_fitting:
                        zero_unstable_lens_params(chunk)
                    _set_chunk_meta(chunk, "_autometashape_alignment_finalized", "1")
                    for old_c in list(created_chunks):
                        if old_c != chunk:
                            try:
                                doc.remove(old_c)
                            except Exception:
                                pass
                    try:
                        chunk.updateTransform()
                    except Exception:
                        pass
                    aligned_total = sum(1 for cam in chunk.cameras if cam.transform and cam.enabled)
                    enabled_total = sum(1 for cam in chunk.cameras if cam.enabled)
                    print(
                        f"  Successfully merged into '{chunk.label}' ({len(chunk.cameras)} cameras, "
                        f"{aligned_total}/{enabled_total} aligned).",
                        flush=True,
                    )

            else:
                all_imgs = []
                for imgs in groups.values():
                    all_imgs.extend(imgs)
                all_imgs = sorted(all_imgs)

                emit_ipc_stage("ingest", f"Ingesting {len(all_imgs)} images across: {images_dir}")
                print(f"\n[1/7] Ingesting {len(all_imgs)} images found across: {images_dir}", flush=True)
                _add_photos_with_layout(chunk, all_imgs)
                print(f"  Successfully loaded {len(chunk.cameras)} cameras.", flush=True)

                if min_quality > 0.0:
                    filter_image_quality(chunk, min_quality=min_quality)

                _apply_rolling_shutter_to_chunk(
                    chunk,
                    bool(rolling_shutter),
                    explicit_override=rolling_shutter_explicit,
                    chunk_label=getattr(chunk, "label", ""),
                )

                _run_markers_and_reference(chunk)

                if alignment_hygiene:
                    sanitize_camera_gps(chunk)
                    hygiene_z0_info = normalize_flight_takeoff_z0(chunk)
                else:
                    hygiene_z0_info = {"skipped": True, "anchor_z0": None}

    # -------------------------------------------------------------
    # Autonomous Unified Project Batch (Independent Project Mode)
    # Placed outside `if not resumed:` so resumed checkpoints also dispatch to dedicated workers.
    # -------------------------------------------------------------
    if cluster_enabled and network_independent_workers:
        if pause_after_crop or crop_method == "manual":
            raise ValueError(
                "[Cluster] Independent worker mode strictly enforces unattended offline execution. "
                "Manual cropping and pause_after_crop cannot be used when --network-independent-workers is active."
            )

    unified_succeeded = False
    if cluster_enabled and network_independent_workers:
        try:
            print("\n=========================================================================", flush=True)
            print("  AUTOMETASHAPE: AUTONOMOUS UNIFIED CLUSTER BATCH (INDEPENDENT MODE)", flush=True)
            print("  Full Project Pipeline Bundled into 1 Dedicated Worker Batch", flush=True)
            print("  Worker Node Lock: 1 node (Zero Intermediate LAN Syncs, Zero Worker Hopping)", flush=True)
            print("=========================================================================", flush=True)

            doc.save(psx_out)
            rel_psx = get_cluster_rel_path()

            has_depth, _ = _has_complete_depth_maps(chunk)

            has_point_cloud = False
            if chunk and chunk.point_cloud is not None:
                try:
                    has_point_cloud = getattr(chunk.point_cloud, "point_count", 0) > 0
                except Exception:
                    has_point_cloud = False

            has_mesh = _has_valid_mesh(chunk)

            has_tex = False
            if has_mesh and chunk.model is not None and not rebake_texture:
                try:
                    has_tex = _get_model_texture_page_count(chunk.model) == (texture_pages or 16)
                except Exception:
                    has_tex = False

            has_dem_asset = bool(chunk and getattr(chunk, "elevation", None) is not None)
            has_ortho_asset = bool(chunk and getattr(chunk, "orthomosaic", None) is not None)

            def _op_not_done(op_k: str) -> bool:
                try:
                    meta_obj = getattr(chunk, "meta", None) if chunk is not None else None
                    if meta_obj is not None and op_k in meta_obj:
                        return str(meta_obj[op_k]).strip() != "1"
                except Exception:
                    pass
                return True

            pending_pc_post = (
                (
                    bool(filter_point_confidence and filter_point_confidence > 0)
                    and _op_not_done("_autometashape_done_pc_conf")
                )
                or (bool(classify_ground) and _op_not_done("_autometashape_done_classify_ground"))
                or (bool(classify_points) and _op_not_done("_autometashape_done_classify_points"))
            )
            pending_mesh_post = (
                (bool(close_holes) and _op_not_done("_autometashape_done_close_holes"))
                or (bool(smooth_mesh) and _op_not_done("_autometashape_done_smooth_mesh"))
                or (bool(decimate_mesh and decimate_mesh > 0) and _op_not_done("_autometashape_done_decimate_mesh"))
            )
            pending_tex_post = (
                (bool(remove_lighting) and _op_not_done("_autometashape_done_remove_lighting"))
                or (bool(calibrate_colors) and _op_not_done("_autometashape_done_calibrate_colors"))
                or (
                    (build_mesh or has_mesh)
                    and bool(decimate_mesh and decimate_mesh > 0)
                    and _op_not_done("_autometashape_done_decimate_mesh")
                )
            )

            # Release coordinator handle so remote workers never hit Win32 file lock contention on psx_out
            try:
                doc.clear()
            except Exception:
                pass

            u_align = align_photos and (not use_multi_chunk) and (not resumed)
            u_depth = build_depth_maps and not (resumed and has_depth)
            u_pc = (build_point_cloud and not (resumed and has_point_cloud)) or (
                (build_point_cloud or has_point_cloud) and pending_pc_post
            )
            u_mesh = (build_mesh and not (resumed and has_mesh)) or ((build_mesh or has_mesh) and pending_mesh_post)
            u_tex = build_texture and (build_mesh or has_mesh) and (not (resumed and has_tex) or pending_tex_post)
            u_dem = build_dem and not (resumed and has_dem_asset)
            u_ortho = build_orthomosaic and not (resumed and has_ortho_asset)

            if resumed:
                reused_items = []
                if not u_align:
                    reused_items.append("Aligned Cameras")
                if has_depth and not u_depth:
                    reused_items.append("Depth Maps")
                if has_point_cloud and not u_pc:
                    reused_items.append("Point Cloud")
                if has_mesh and not u_mesh:
                    reused_items.append("Surface Mesh")
                if has_tex and not u_tex:
                    reused_items.append("Texture Atlas")
                if has_dem_asset and not u_dem:
                    reused_items.append("DEM")
                if has_ortho_asset and not u_ortho:
                    reused_items.append("Orthomosaic")
                if reused_items:
                    print(
                        f"  [Cluster Checkpoint] Reusing completed assets from project: {', '.join(reused_items)}",
                        flush=True,
                    )

            def _build_mono_task(
                *,
                m_align: bool,
                m_depth: bool,
                m_pc: bool,
                m_mesh: bool,
                m_tex: bool,
                m_dem: bool,
                m_ortho: bool,
                m_resume: bool,
            ):
                return build_monolithic_runscript_task(
                    images_dir=images_dir,
                    output_dir=target_network_output or output_dir,
                    project_name=project_name,
                    preset=preset,
                    align_quality=align_quality,
                    keypoint_limit=keypoint_limit,
                    keypoint_limit_per_mpx=keypoint_limit_per_mpx,
                    tiepoint_limit=tiepoint_limit,
                    depth_quality=depth_quality,
                    depth_filtering=depth_filtering,
                    custom_faces=custom_faces,
                    texture_pages=texture_pages,
                    crop_method=crop_method,
                    crop_padding=crop_padding,
                    min_quality=min_quality,
                    disable_quality_filter=disable_quality_filter,
                    texture_format=texture_format,
                    ortho_resolution=ortho_resolution,
                    ortho_cull_faces=ortho_cull_faces,
                    align_photos=m_align,
                    build_depth_maps=m_depth,
                    build_mesh=m_mesh,
                    build_texture=m_tex,
                    build_dem=m_dem,
                    build_orthomosaic=m_ortho,
                    build_point_cloud=m_pc,
                    export_obj=export_obj,
                    export_glb=export_glb,
                    export_fbx=export_fbx,
                    export_ply=export_ply,
                    export_dxf=export_dxf,
                    export_dem=export_dem,
                    export_ortho=export_ortho,
                    export_point_cloud=export_point_cloud,
                    point_cloud_format=point_cloud_format,
                    export_tie_points=export_tie_points,
                    export_report=export_report,
                    report_title=report_title,
                    resume=m_resume,
                    guided_matching=guided_matching,
                    filter_stationary_points=filter_stationary_points,
                    adaptive_fitting=adaptive_fitting,
                    reference_preselection_mode=reference_preselection_mode,
                    alignment_hygiene=alignment_hygiene,
                    icp_bridge=icp_bridge,
                    local_scratch=worker_local_scratch_pref,
                    scratch_dir=scratch_dir,
                    min_scratch_free_gb=min_scratch_free_gb,
                    network_path=network_path,
                    surface_type=surface_type,
                    rolling_shutter=rolling_shutter if rolling_shutter_explicit else None,
                    close_holes=close_holes,
                    fill_holes=fill_holes,
                    ghosting_filter=ghosting_filter,
                    rebake_texture=rebake_texture,
                    filter_tiepoints=filter_tiepoints,
                    points_spacing=eff_points_spacing,
                    filter_point_confidence=filter_point_confidence,
                    build_contours=build_contours,
                    contour_interval=contour_interval,
                    contours_format=contours_format,
                    build_tiled_model=build_tiled_model,
                    tiled_model_format=tiled_model_format,
                    tile_size=tile_size,
                    classify_ground=classify_ground,
                    classify_points=classify_points,
                    ground_cell_size=ground_cell_size,
                    ground_max_angle=ground_max_angle,
                    ground_max_distance=ground_max_distance,
                    remove_lighting=remove_lighting,
                    delighting_color_mode=delighting_color_mode,
                    calibrate_colors=calibrate_colors,
                    detect_markers=detect_markers,
                    target_type=target_type,
                    marker_tolerance=marker_tolerance,
                    import_reference=import_reference,
                    photo_layout=photo_layout,
                    reference_columns=reference_columns,
                    reference_delimiter=reference_delimiter,
                    reference_skip_rows=reference_skip_rows,
                    reference_crs=reference_crs,
                    create_markers=create_markers,
                    source_share=source_share or kwargs.get("source_share"),
                    source_rel=source_rel,
                    multi_chunk=multi_chunk,
                    chunk_align_method=chunk_align_method,
                    smooth_mesh=smooth_mesh,
                    smooth_strength=smooth_strength,
                    decimate_mesh=decimate_mesh,
                    exclude_folders=exclude_folders or "",
                )

            def _abort_if_still_active(bid: int, info_obj: Any) -> None:
                raw_st = str(info_obj.get("state", "")).lower() if isinstance(info_obj, dict) else ""
                if raw_st not in ("completed", "failed", "aborted", "cancelled"):
                    try:
                        net_client.abortBatch(bid)
                    except Exception:
                        pass

            def _poll_monolithic_batch(bid: int, tag: str, s_file: str | None) -> tuple[str, bool, str, dict]:
                p_start = time.time()
                p_last_stage = None
                p_last_prog = -1.0
                p_last_log = 0.0
                consec_rpc_errs = 0
                while True:
                    time.sleep(1.0)
                    try:
                        info = net_client.batchInfo(bid)
                        consec_rpc_errs = 0
                    except Exception as e_rpc:
                        consec_rpc_errs += 1
                        if consec_rpc_errs >= 5:
                            return "failed", False, f"Lost connection polling batch #{bid}: {e_rpc}", {}
                        print(
                            f"  [Cluster Warning] Transient batchInfo error ({consec_rpc_errs}/5): {e_rpc}",
                            flush=True,
                        )
                        continue

                    t_info = (
                        [t for t in (info.get("tasks") or []) if isinstance(t, dict)] if isinstance(info, dict) else []
                    )
                    if s_file and os.path.exists(s_file):
                        try:
                            with open(s_file, "r", encoding="utf-8") as sf:
                                s_data = json.load(sf)
                            st_k = s_data.get("stage_key", "recon")
                            st_d = s_data.get("stage_desc", "Reconstructing")
                            s_prog = float(s_data.get("progress", 0.0))
                            w_node = s_data.get("worker_node", "Worker Node")
                            if st_k != p_last_stage:
                                emit_ipc_stage(st_k, st_d)
                                print(
                                    f"\n>>> [{tag} Stage] Active Stage: {st_d} (Node: {w_node})",
                                    flush=True,
                                )
                                p_last_stage = st_k
                            now_p = time.time()
                            if abs(s_prog - p_last_prog) >= 0.5 or (
                                now_p - p_last_log >= 10.0 and s_prog != p_last_prog
                            ):
                                p_elapsed = (now_p - p_start) / 60.0
                                print(
                                    f"  [{tag} Progress] {st_d}: {s_prog:.1f}% (Worker: {w_node}, Elapsed: {p_elapsed:.1f} min)",
                                    flush=True,
                                )
                                p_last_prog = s_prog
                                p_last_log = now_p
                        except Exception:
                            pass
                    elif t_info:
                        act = next(
                            (t for t in t_info if t.get("state") in ("running", "inprogress", "submitted")),
                            t_info[-1],
                        )
                        act_name = act.get("name", "RunScript")
                        s_prog = act.get("progress", 0.0)
                        now_p = time.time()
                        if abs(s_prog - p_last_prog) >= 0.5 or (now_p - p_last_log >= 10.0 and s_prog != p_last_prog):
                            p_elapsed = (now_p - p_start) / 60.0
                            print(
                                f"  [{tag} Progress] Dedicated Worker Processing - {act_name}: {s_prog:.1f}% (Elapsed: {p_elapsed:.1f} min)",
                                flush=True,
                            )
                            p_last_prog = s_prog
                            p_last_log = now_p

                    st, ok, err_m = evaluate_cluster_batch_info(info)
                    if ok:
                        return st, True, "", info
                    if st in ("failed", "aborted"):
                        _abort_if_still_active(bid, info)
                        return st, False, err_m or "unknown cluster error", info

            # Check if all requested reconstruction, post-processing, and export stages are already satisfied
            has_pending_work = any(
                [
                    u_align,
                    u_depth,
                    u_mesh,
                    u_tex,
                    u_dem,
                    u_ortho,
                    u_pc,
                    export_obj,
                    export_glb,
                    export_fbx,
                    export_ply,
                    export_dxf,
                    export_tie_points,
                    export_dem,
                    export_ortho,
                    export_point_cloud,
                    export_report,
                    build_tiled_model,
                    build_contours,
                ]
            )
            if not has_pending_work:
                print(
                    "  [Cluster Checkpoint] All reconstruction stages already complete in checkpoint. Skipping cluster dispatch.",
                    flush=True,
                )
                unified_succeeded = True
            else:
                net_task, rel_script, worker_status_file = _build_mono_task(
                    m_align=u_align,
                    m_depth=u_depth,
                    m_pc=u_pc,
                    m_mesh=u_mesh,
                    m_tex=u_tex,
                    m_dem=u_dem,
                    m_ortho=u_ortho,
                    m_resume=True if use_multi_chunk else resume,
                )

                batch_id, was_attached = safe_create_cluster_batch(
                    net_client,
                    rel_psx,
                    [net_task],
                    worker_limit=1,
                    force_fresh=False,
                    shared_root=network_path or "",
                    ticket_project_name=project_name,
                    ticket_rel_output_dir=os.path.dirname(rel_psx),
                )
                if was_attached:
                    print(
                        f"  [Cluster] Attached to active Monolithic Batch ID={batch_id} on dedicated worker node.",
                        flush=True,
                    )
                else:
                    print(
                        f"  [Cluster] Created Monolithic RunScript Batch ID={batch_id} locked to 1 dedicated worker node.",
                        flush=True,
                    )

                t_u_start = time.time()
                b_status, b_success, b_err, b_info = _poll_monolithic_batch(batch_id, "Cluster", worker_status_file)
                if b_success:
                    elapsed_min = (time.time() - t_u_start) / 60.0
                    print(
                        f"\n  [Cluster] [OK] Entire unified project completed on dedicated worker in {elapsed_min:.2f} min!",
                        flush=True,
                    )
                    unified_succeeded = True
                elif b_status == "aborted":
                    print(
                        f"  [Cluster] [ABORTED] Unified batch #{batch_id} aborted: {b_err} "
                        "(skipping worker pause, handoff, and scratch restart).",
                        flush=True,
                    )
                    raise _ClusterBatchAbortedError(
                        f"[Cluster] Monolithic batch #{batch_id} for '{project_name}' was aborted: {b_err}"
                    )
                elif b_status == "failed":
                    print(f"  [Cluster] [ERROR] Unified batch {b_status}: {b_err}", flush=True)
                    tasks_info = (
                        [t for t in (b_info.get("tasks") or []) if isinstance(t, dict)]
                        if isinstance(b_info, dict)
                        else []
                    )
                    failed_worker_id = None
                    last_err = b_info.get("last_error") if isinstance(b_info, dict) else None
                    if isinstance(last_err, dict) and last_err.get("worker_id") is not None:
                        failed_worker_id = last_err.get("worker_id")
                    if failed_worker_id is None:
                        for t in tasks_info:
                            for terr in t.get("errors") or []:
                                if isinstance(terr, dict) and terr.get("worker_id") is not None:
                                    failed_worker_id = terr.get("worker_id")
                                    break
                            if failed_worker_id is not None:
                                break
                            if t.get("worker_id") is not None:
                                failed_worker_id = t.get("worker_id")
                                break

                    fw_label = failed_worker_id if failed_worker_id is not None else "unknown"
                    emit_ipc_event(f"@@AUTOMETASHAPE_UNIFIED_FAIL:{batch_id}:{fw_label}@@")

                    # Tier 1 Handoff / Resume: Re-dispatch RunScript task with resume=True to another cluster node
                    orig_failed_paused = False
                    paused_failed_worker = False
                    try:
                        orig_failed_paused, w_list = _query_workers_and_pause_state(net_client, failed_worker_id)
                        if failed_worker_id is not None and not orig_failed_paused:
                            try:
                                net_client.setWorkerPaused(failed_worker_id, True)
                                paused_failed_worker = True
                            except Exception:
                                pass

                        other_workers = [
                            w
                            for w in w_list
                            if (w.get("worker_id") if isinstance(w, dict) else getattr(w, "id", None))
                            != failed_worker_id
                            and is_healthy_online_worker(w)
                            and not (w.get("paused", False) if isinstance(w, dict) else getattr(w, "paused", False))
                        ]

                        if other_workers:
                            handoff_net_task, _, handoff_status_file = _build_mono_task(
                                m_align=u_align,
                                m_depth=u_depth,
                                m_pc=u_pc,
                                m_mesh=u_mesh,
                                m_tex=u_tex,
                                m_dem=u_dem,
                                m_ortho=u_ortho,
                                m_resume=True,
                            )
                            handoff_batch_id, _ = safe_create_cluster_batch(
                                net_client,
                                rel_psx,
                                [handoff_net_task],
                                worker_limit=1,
                                force_fresh=True,
                                shared_root=network_path or "",
                                ticket_project_name=project_name,
                                ticket_rel_output_dir=os.path.dirname(rel_psx),
                            )
                            print(
                                f"  [Cluster] Created Handoff Continuation Monolithic Batch ID={handoff_batch_id} for another worker.",
                                flush=True,
                            )

                            # Wait briefly for a healthy sibling worker to claim the handoff batch before
                            # restoring the failed worker's pause state (prevents re-claiming).
                            if paused_failed_worker:
                                claim_deadline = time.time() + 5.0
                                while time.time() < claim_deadline:
                                    try:
                                        hb_check = net_client.batchInfo(handoff_batch_id)
                                        hb_state = str(hb_check.get("state", "")).lower()
                                        hb_tasks = hb_check.get("tasks", []) if isinstance(hb_check, dict) else []
                                        if hb_state in ("inprogress", "running") or any(
                                            t.get("worker_id") is not None for t in hb_tasks if isinstance(t, dict)
                                        ):
                                            break
                                    except Exception:
                                        break
                                    time.sleep(0.5)
                                try:
                                    net_client.setWorkerPaused(failed_worker_id, orig_failed_paused)
                                    paused_failed_worker = False
                                    print(
                                        f"  [Cluster] Worker {failed_worker_id} pause state restored and freed.",
                                        flush=True,
                                    )
                                except Exception:
                                    pass

                            h_start = time.time()
                            hb_status, hb_success, hb_err, _ = _poll_monolithic_batch(
                                handoff_batch_id, "Handoff", handoff_status_file
                            )
                            if hb_success:
                                h_elapsed = (time.time() - h_start) / 60.0
                                print(
                                    f"\n  [Cluster] [OK] Remaining tasks successfully completed on second cluster worker in {h_elapsed:.2f} min!",
                                    flush=True,
                                )
                                unified_succeeded = True
                            else:
                                print(
                                    f"  [Cluster] [ERROR] Handoff batch {hb_status} on second worker: {hb_err}",
                                    flush=True,
                                )
                                # Tier 2: Repeated failure -> restart from scratch with freshly materialized .psx stub
                                print(
                                    "\n  [Cluster Recovery] Repeated failure: Handoff failed on secondary worker.",
                                    flush=True,
                                )
                                print(
                                    "  [Cluster Recovery] Attempting complete project restart from scratch on a clean worker node...",
                                    flush=True,
                                )
                                emit_ipc_event(f"@@AUTOMETASHAPE_RESTART_SCRATCH:{project_name}@@")
                                try:
                                    files_dir = get_psx_files_dir(psx_out)
                                    if os.path.isdir(files_dir):
                                        shutil.rmtree(files_dir, ignore_errors=True)
                                    if os.path.exists(psx_out):
                                        os.remove(psx_out)
                                    # Pre-flight .psx materialization (CONTRIBUTING.md 6.3) before dispatching
                                    stub_doc = Metashape.Document()
                                    stub_doc.save(psx_out)
                                    if hasattr(stub_doc, "clear"):
                                        stub_doc.clear()

                                    scratch_net_task, _, scratch_status_file = _build_mono_task(
                                        m_align=True,
                                        m_depth=build_depth_maps,
                                        m_pc=build_point_cloud,
                                        m_mesh=build_mesh,
                                        m_tex=build_texture,
                                        m_dem=build_dem,
                                        m_ortho=build_orthomosaic,
                                        m_resume=False,
                                    )
                                    scratch_batch_id, _ = safe_create_cluster_batch(
                                        net_client,
                                        rel_psx,
                                        [scratch_net_task],
                                        worker_limit=1,
                                        force_fresh=True,
                                        shared_root=network_path or "",
                                        ticket_project_name=project_name,
                                        ticket_rel_output_dir=os.path.dirname(rel_psx),
                                    )
                                    print(
                                        f"  [Cluster] Created Fresh Scratch Monolithic Batch ID={scratch_batch_id} on clean worker node.",
                                        flush=True,
                                    )
                                    sc_start = time.time()
                                    sc_status, sc_success, sc_err, _ = _poll_monolithic_batch(
                                        scratch_batch_id, "Scratch", scratch_status_file
                                    )
                                    if sc_success:
                                        sc_elapsed = (time.time() - sc_start) / 60.0
                                        print(
                                            f"\n  [Cluster] [OK] Fresh scratch reconstruction completed successfully in {sc_elapsed:.2f} min!",
                                            flush=True,
                                        )
                                        unified_succeeded = True
                                    else:
                                        print(
                                            f"  [Cluster] [ERROR] Fresh scratch batch {sc_status}: {sc_err}",
                                            flush=True,
                                        )
                                except Exception as e_scratch:
                                    print(f"  [Cluster Recovery] Scratch restart failed: {e_scratch}", flush=True)
                    except Exception as e_failover:
                        print(f"  [Cluster] [ERROR] Failed to execute failover: {e_failover}", flush=True)
                    finally:
                        if paused_failed_worker and failed_worker_id is not None:
                            try:
                                net_client.setWorkerPaused(failed_worker_id, orig_failed_paused)
                            except Exception:
                                pass

            if unified_succeeded:
                _safe_reopen()
                chunk = doc.chunk
                try:
                    doc.clear()
                except Exception:
                    pass
                doc = None
                chunk = None
                _set_pipeline_resource("doc", None)
                total_time = (time.time() - t_start) / 60.0
                print(f"\n[SUCCESS] Entire pipeline finished in {total_time:.2f} minutes!", flush=True)
                emit_ipc_event(IPC_COMPLETE)
                if survey_physics and pro_plan:
                    print_pro_engineering_report(survey_physics, pro_plan, usgs_stats=usgs_stats)
                return
        except Exception as e_unified:
            print(
                f"  [Cluster] [ERROR] Unified offline batch failed: {e_unified}",
                flush=True,
            )
            unified_succeeded = False

    if cluster_enabled and network_independent_workers:
        raise RuntimeError(
            f"[Cluster] Independent worker offline batch execution failed for project '{project_name}'. "
            "The offline monolithic process is the only method permitted for independent workers; "
            "fallback to stage-by-stage network processing is strictly disabled."
        )

    if not resumed:
        # Fallback Stage-by-Stage Feature Matching & Camera Alignment (Single-Chunk Mode)
        if not use_multi_chunk:
            if not align_photos:
                print("\n[INFO] Photo feature matching and camera alignment skipped by workflow selection.", flush=True)
            else:
                _set_chunk_meta(chunk, "_autometashape_alignment_finalized", "0")
                emit_ipc_stage("match", "Executing GPU Feature Matching")
                print(
                    f"\n[2/7] Executing GPU Feature Matching (Downscale: {align_downscale}, Keypoints: {keypoint_limit:,}, Tiepoints: {tiepoint_limit:,})...",
                    flush=True,
                )
                t_match = time.time()
                matched = False
                if cluster_enabled:
                    try:
                        t_m = Metashape.Tasks.MatchPhotos()
                        t_m.downscale = align_downscale
                        t_m.generic_preselection = True
                        t_m.reference_preselection = True
                        t_m.reference_preselection_mode = presel_mode_enum
                        t_m.keypoint_limit = keypoint_limit
                        t_m.keypoint_limit_per_mpx = keypoint_limit_per_mpx
                        t_m.tiepoint_limit = tiepoint_limit
                        t_m.mask_tiepoints = False
                        t_m.filter_stationary_points = filter_stationary_points
                        t_m.guided_matching = guided_matching
                        matched = dispatch_cluster_task(t_m, "GPU Feature Matching", "match")
                        if matched:
                            chunk = doc.chunk
                    except _ClusterBatchAbortedError:
                        raise
                    except Exception as e_m_dispatch:
                        print(
                            f"  [Cluster] MatchPhotos dispatch exception: {e_m_dispatch}. Running locally...",
                            flush=True,
                        )
                        matched = False

                if not matched:
                    chunk.matchPhotos(
                        downscale=align_downscale,
                        generic_preselection=True,
                        reference_preselection=True,
                        reference_preselection_mode=presel_mode_enum,
                        keypoint_limit=keypoint_limit,
                        keypoint_limit_per_mpx=keypoint_limit_per_mpx,
                        tiepoint_limit=tiepoint_limit,
                        mask_tiepoints=False,
                        filter_stationary_points=filter_stationary_points,
                        guided_matching=guided_matching,
                    )
                print(f"  Matching finished in {(time.time() - t_match) / 60:.2f} min.", flush=True)

                emit_ipc_stage("align", "Camera Alignment & Bundle Adjustment")
                print(
                    f"\n[3/7] Aligning Cameras & Initial Bundle Adjustment (Adaptive Fitting: {adaptive_fitting})...",
                    flush=True,
                )
                t_align = time.time()
                aligned = False
                if cluster_enabled:
                    try:
                        t_a = Metashape.Tasks.AlignCameras()
                        t_a.adaptive_fitting = adaptive_fitting
                        aligned = dispatch_cluster_task(t_a, "Camera Alignment & Bundle Adjustment", "align")
                        if aligned:
                            chunk = doc.chunk
                    except _ClusterBatchAbortedError:
                        raise
                    except Exception as e_a_dispatch:
                        print(
                            f"  [Cluster] AlignCameras dispatch exception: {e_a_dispatch}. Running locally...",
                            flush=True,
                        )
                        aligned = False

                if not aligned:
                    chunk.alignCameras(adaptive_fitting=adaptive_fitting)

                aligned_count = sum(1 for c in chunk.cameras if c.transform and c.enabled)
                enabled_count = sum(1 for c in chunk.cameras if c.enabled)
                print(
                    f"  Alignment finished in {(time.time() - t_align) / 60:.2f} min. Aligned: {aligned_count}/{enabled_count} active cameras.",
                    flush=True,
                )
                if aligned_count < 2:
                    raise RuntimeError(
                        f"Camera alignment failed: only {aligned_count}/{enabled_count} "
                        "active cameras aligned (< 2 required)."
                    )

                _apply_rolling_shutter_to_chunk(
                    chunk,
                    bool(rolling_shutter),
                    explicit_override=rolling_shutter_explicit,
                    chunk_label=getattr(chunk, "label", ""),
                )

                if not adaptive_fitting:
                    zero_unstable_lens_params(chunk)

                if alignment_hygiene and not (cluster_enabled and network_independent_workers):
                    audit_res = classify_and_quarantine_islands(chunk)
                    unaligned_groups = (
                        find_unaligned_overlapping_groups(
                            chunk,
                            main_keys=set(audit_res.get("main_island") or []),
                            excluded_keys=set(audit_res.get("quarantined_keys") or []),
                        )
                        if icp_bridge
                        else []
                    )
                    if icp_bridge and (audit_res.get("bridge_candidates") or unaligned_groups):
                        chunk, _icp_stats = bridge_disconnected_islands(
                            doc=doc,
                            chunk=chunk,
                            audit_result=audit_res,
                            unaligned_groups=unaligned_groups,
                            anchor_z0=hygiene_z0_info.get("anchor_z0"),
                            network_path=network_path,
                            images_dir=images_dir,
                            output_dir=target_network_output or output_dir,
                            psx_out=psx_out,
                            align_downscale=align_downscale,
                            rolling_shutter=bool(rolling_shutter),
                            filter_stationary_points=filter_stationary_points,
                            guided_matching=guided_matching,
                            scratch_root=resolved_scratch or None,
                            keypoint_limit=keypoint_limit,
                            keypoint_limit_per_mpx=keypoint_limit_per_mpx,
                            tiepoint_limit=tiepoint_limit,
                            run_gradual_selection=bool(filter_tiepoints),
                            adaptive_fitting=bool(adaptive_fitting),
                            save_after_merge=False,
                        )
                        if filter_tiepoints and (
                            not (_icp_stats or {}).get("triggered") or (_icp_stats or {}).get("runtime_missing")
                        ):
                            usgs_stats = filter_tie_points(chunk, adaptive_fitting=adaptive_fitting)
                    else:
                        quarantined_unbridged = 0
                        if (not icp_bridge) and audit_res.get("bridge_candidates"):
                            by_key = {c.key: c for c in chunk.cameras}
                            for comp in audit_res["bridge_candidates"]:
                                for k in comp:
                                    cam = by_key.get(k)
                                    if cam is not None:
                                        cam.transform = None
                                        cam.enabled = False
                                        if getattr(cam, "reference", None) is not None:
                                            cam.reference.enabled = False
                                        quarantined_unbridged += 1
                        if filter_tiepoints:
                            usgs_stats = filter_tie_points(chunk, adaptive_fitting=adaptive_fitting)
                        elif quarantined_unbridged > 0:
                            try:
                                optimize_cameras_no_k4(chunk, tiepoint_covariance=True)
                            except Exception as e_opt_q:
                                print(
                                    f"  [Alignment Hygiene] Post-quarantine optimization warning: {e_opt_q}",
                                    flush=True,
                                )
                elif filter_tiepoints:
                    cleaned_on_cluster = False
                    if cluster_enabled:
                        try:
                            clean_tasks = build_cluster_gradual_selection_tasks()
                            cleaned_on_cluster = dispatch_cluster_task(
                                clean_tasks,
                                "Gradual Selection Tie-Point Filtering & Camera Optimization (4 passes)",
                                "align",
                            )
                            if cleaned_on_cluster:
                                chunk = doc.chunk
                        except _ClusterBatchAbortedError:
                            raise
                        except Exception as e_cl_clean:
                            print(
                                f"  [Cluster] Tie-point clean dispatch exception: {e_cl_clean}. Running locally...",
                                flush=True,
                            )
                            cleaned_on_cluster = False

                    if not cleaned_on_cluster:
                        usgs_stats = filter_tie_points(chunk, adaptive_fitting=adaptive_fitting)
                else:
                    print(
                        "  [Gradual Selection] Tie-point cleaning and camera re-optimization skipped "
                        "(--no-filter-tiepoints).",
                        flush=True,
                    )

                _set_chunk_meta(chunk, "_autometashape_alignment_finalized", "1")

        if crop_method == "manual":
            print("\n[3b/7] Manual Bounding Box Crop selected: Auto-crop skipped.", flush=True)
            chunk = _save_stage_checkpoint(psx_out)
            print(f"[CHECKPOINT] Saved alignment checkpoint to: {psx_out}", flush=True)
            try:
                doc.clear()
            except Exception:
                pass
            wait_for_user_resume(output_dir, psx_out)
            _safe_reopen()
            chunk = doc.chunk
        elif crop_method in ("gps-square", "structure"):
            cropped_on_cluster = False
            if cluster_enabled and not pause_after_crop:
                try:
                    t_crop = build_cluster_crop_task(crop_method, padding=crop_padding)
                    if t_crop:
                        cropped_on_cluster = dispatch_cluster_task(
                            t_crop,
                            f"Worker Auto-Crop Bounding Box ({crop_method})",
                            "align",
                        )
                        if cropped_on_cluster:
                            chunk = doc.chunk
                except _ClusterBatchAbortedError:
                    raise
                except Exception as e_cl_cr:
                    print(f"  [Cluster] Crop dispatch exception: {e_cl_cr}. Running locally...", flush=True)
                    cropped_on_cluster = False

            if not cropped_on_cluster:
                if _get_chunk_meta(chunk, "_autometashape_icp_merged_bounds") == "1":
                    print(
                        "  [Auto-Crop] Preserving expanded 3D scene bounding box computed by Stage-4 ICP bridge.",
                        flush=True,
                    )
                elif crop_method == "gps-square":
                    auto_crop_camera_gps_square(chunk, padding=crop_padding)
                else:
                    auto_crop_to_main_structure(chunk, padding=crop_padding)
                chunk = _save_stage_checkpoint(psx_out)
                print(f"[CHECKPOINT] Saved alignment checkpoint to: {psx_out}", flush=True)
                if pause_after_crop:
                    try:
                        doc.clear()
                    except Exception:
                        pass
                    wait_for_user_resume(output_dir, psx_out)
                    _safe_reopen()
                    chunk = doc.chunk
        else:
            print("  [Auto-Crop] Cropping disabled; using default full-scene bounding box.", flush=True)
            chunk = _save_stage_checkpoint(psx_out)
            print(f"[CHECKPOINT] Saved alignment checkpoint to: {psx_out}", flush=True)
            if pause_after_crop:
                try:
                    doc.clear()
                except Exception:
                    pass
                wait_for_user_resume(output_dir, psx_out)
                _safe_reopen()
                chunk = doc.chunk

    # Step 4: Multi-View Stereo Dense Depth Maps
    if not build_depth_maps:
        print("\n[INFO] GPU MVS Depth Maps generation skipped by workflow selection.", flush=True)
    else:
        has_depth_maps, depth_count = _has_complete_depth_maps(chunk)
        if depth_count > 0 and not has_depth_maps:
            print(
                f"  [Resume Guard] Partial depth maps ({depth_count} maps) detected from interrupted run; rebuilding.",
                flush=True,
            )

        if has_depth_maps:
            emit_ipc_stage("depth", f"Reusing existing MVS Depth Maps ({depth_count} depth maps)")
            print(f"\n[4/7] Reusing existing MVS Depth Maps from checkpoint ({depth_count} depth maps).", flush=True)
        else:
            depth_downscale = DEPTH_DOWNSCALE_MAP.get(depth_quality.lower(), 4)
            filter_mode_arg = DEPTH_FILTER_MAP.get(depth_filtering.lower(), Metashape.FilterMode.ModerateFiltering)
            emit_ipc_stage("depth", f"Computing GPU MVS Depth Maps (Quality: {depth_quality.capitalize()})")
            print(
                f"\n[4/7] Computing GPU MVS Depth Maps (Quality: {depth_quality.capitalize()} [Downscale={depth_downscale}], Filtering: {depth_filtering.capitalize()})...",
                flush=True,
            )
            t_depth = time.time()
            _set_chunk_meta(chunk, "_autometashape_done_depth_maps", "0")
            depth_computed = False
            if cluster_enabled:
                try:
                    t_d = Metashape.Tasks.BuildDepthMaps()
                    t_d.downscale = depth_downscale
                    t_d.filter_mode = filter_mode_arg
                    t_d.reuse_depth = False
                    depth_computed = dispatch_cluster_task(
                        t_d, f"Computing GPU MVS Depth Maps ({depth_quality.capitalize()})", "depth"
                    )
                    if depth_computed:
                        chunk = doc.chunk
                except _ClusterBatchAbortedError:
                    raise
                except Exception as e_d_dispatch:
                    print(
                        f"  [Cluster] BuildDepthMaps dispatch exception: {e_d_dispatch}. Running locally...", flush=True
                    )
                    depth_computed = False

            if not depth_computed:
                chunk.buildDepthMaps(
                    downscale=depth_downscale,
                    filter_mode=filter_mode_arg,
                    reuse_depth=False,
                )
            _set_chunk_meta(chunk, "_autometashape_done_depth_maps", "1")
            print(f"  Depth maps completed in {(time.time() - t_depth) / 60:.2f} min.", flush=True)
            chunk = _save_stage_checkpoint(psx_out)
            print(f"[CHECKPOINT] Saved depth maps checkpoint to: {psx_out}", flush=True)

    def _chunk_op_done(target_ch: Any, op_key: str) -> bool:
        try:
            meta_obj = getattr(target_ch, "meta", None)
            if meta_obj is not None and op_key in meta_obj:
                return str(meta_obj[op_key]).strip() == "1"
        except Exception:
            pass
        return False

    def _mark_chunk_op_done(target_ch: Any, op_key: str) -> None:
        try:
            meta_obj = getattr(target_ch, "meta", None)
            if meta_obj is not None:
                meta_obj[op_key] = "1"
        except Exception:
            pass

    def _clear_chunk_ops(target_ch: Any, op_keys: tuple[str, ...]) -> None:
        try:
            meta_obj = getattr(target_ch, "meta", None)
            if meta_obj is not None:
                for op_k in op_keys:
                    meta_obj[op_k] = "0"
        except Exception:
            pass

    mesh_decimated_this_run = False

    def _apply_point_cloud_postprocess(target_ch: Any, only_pending: bool = False) -> bool:
        changed = False
        if not target_ch or not target_ch.point_cloud:
            return False
        if (
            filter_point_confidence
            and filter_point_confidence > 0
            and (not only_pending or not _chunk_op_done(target_ch, "_autometashape_done_pc_conf"))
        ):
            print(f"  Filtering low-confidence points (< {filter_point_confidence})...", flush=True)
            try:
                if hasattr(target_ch, "cleanPointCloud") and hasattr(Metashape.PointCloud, "Criterion"):
                    target_ch.cleanPointCloud(
                        criterion=Metashape.PointCloud.Criterion.Confidence,
                        threshold=int(filter_point_confidence),
                    )
                else:
                    target_ch.point_cloud.setConfidenceFilter(0, max(0, int(filter_point_confidence) - 1))
                    all_classes = (
                        list(Metashape.PointClass.values.values())
                        if hasattr(Metashape, "PointClass") and hasattr(Metashape.PointClass, "values")
                        else list(range(128))
                    )
                    target_ch.point_cloud.removePoints(all_classes)
                    target_ch.point_cloud.resetFilters()
                _mark_chunk_op_done(target_ch, "_autometashape_done_pc_conf")
                changed = True
            except Exception as e_conf:
                print(f"  [WARNING] Point confidence filtering skipped: {e_conf}", flush=True)
                try:
                    target_ch.point_cloud.resetFilters()
                except Exception:
                    pass

        if classify_ground and (
            not only_pending or not _chunk_op_done(target_ch, "_autometashape_done_classify_ground")
        ):
            c_size = ground_cell_size if ground_cell_size is not None else 50.0
            m_ang = ground_max_angle if ground_max_angle is not None else 15.0
            m_dist = ground_max_distance if ground_max_distance is not None else 1.0
            print(
                f"  Executing slope-adaptive ground point classification (cell_size={c_size:.1f}m, "
                f"max_angle={m_ang:.1f} deg, max_distance={m_dist:.2f}m)...",
                flush=True,
            )
            target_ch.point_cloud.classifyGroundPoints(cell_size=c_size, max_angle=m_ang, max_distance=m_dist)
            _mark_chunk_op_done(target_ch, "_autometashape_done_classify_ground")
            changed = True
            print("  Ground classification completed.", flush=True)

        if classify_points and (
            not only_pending or not _chunk_op_done(target_ch, "_autometashape_done_classify_points")
        ):
            print("  Executing multiclass AI semantic point classification...", flush=True)
            target_ch.point_cloud.classifyPoints()
            _mark_chunk_op_done(target_ch, "_autometashape_done_classify_points")
            changed = True
            print("  Multiclass point classification completed.", flush=True)
        return changed

    def _apply_mesh_postprocess(target_ch: Any, only_pending: bool = False) -> bool:
        nonlocal mesh_decimated_this_run
        changed = False
        if not target_ch or not target_ch.model:
            return False
        if close_holes and (not only_pending or not _chunk_op_done(target_ch, "_autometashape_done_close_holes")):
            target_ch.model.closeHoles(level=30)
            _mark_chunk_op_done(target_ch, "_autometashape_done_close_holes")
            changed = True
            print("  Applied planar hole closing across window and surface voids (level 30%).", flush=True)
        if smooth_mesh and (not only_pending or not _chunk_op_done(target_ch, "_autometashape_done_smooth_mesh")):
            print(f"  Applying Laplacian mesh smoothing (strength: {smooth_strength})...", flush=True)
            try:
                target_ch.smoothModel(
                    strength=smooth_strength, fix_borders=True, preserve_edges=True, replace_asset=True
                )
            except TypeError:
                target_ch.smoothModel(strength=smooth_strength, fix_borders=True, preserve_edges=True)
            _mark_chunk_op_done(target_ch, "_autometashape_done_smooth_mesh")
            changed = True
        if (
            decimate_mesh
            and decimate_mesh > 0
            and (not only_pending or not _chunk_op_done(target_ch, "_autometashape_done_decimate_mesh"))
        ):
            print(f"  Decimating surface mesh to {decimate_mesh:,} faces...", flush=True)
            try:
                target_ch.decimateModel(face_count=decimate_mesh, replace_asset=True)
            except TypeError:
                target_ch.decimateModel(face_count=decimate_mesh)
            _mark_chunk_op_done(target_ch, "_autometashape_done_decimate_mesh")
            _clear_chunk_ops(target_ch, ("_autometashape_done_remove_lighting",))
            mesh_decimated_this_run = True
            changed = True
        return changed

    # Step 4b: Dense Point Cloud Generation & Classification
    if build_point_cloud:
        has_point_cloud = _has_dense_points(chunk)
        if has_point_cloud:
            emit_ipc_stage(
                "point_cloud", f"Reusing existing Dense Point Cloud ({chunk.point_cloud.point_count:,} points)"
            )
            print(
                f"\n[4b/7] Reusing existing Dense Point Cloud from checkpoint ({chunk.point_cloud.point_count:,} points).",
                flush=True,
            )
            if _apply_point_cloud_postprocess(chunk, only_pending=True):
                chunk = _save_stage_checkpoint(psx_out)
        else:
            emit_ipc_stage("point_cloud", "Generating Dense Point Cloud from Depth Maps")
            if eff_points_spacing != float(points_spacing or 0.02):
                print(
                    f"\n[4b/7] Generating Dense Point Cloud from Depth Maps "
                    f"(Adaptive mega-site spacing={eff_points_spacing:.3f}m)...",
                    flush=True,
                )
            else:
                print("\n[4b/7] Generating Dense Point Cloud from Depth Maps (RGB Colors + Confidence)...", flush=True)
            t_pc = time.time()
            pc_computed = False
            if cluster_enabled:
                try:
                    t_p = Metashape.Tasks.BuildPointCloud()
                    t_p.source_data = Metashape.DataSource.DepthMapsData
                    t_p.point_colors = True
                    t_p.point_confidence = True
                    t_p.uniform_sampling = True
                    t_p.points_spacing = eff_points_spacing
                    t_p.keep_depth = True
                    pc_computed = dispatch_cluster_task(
                        t_p, "Generating Dense Point Cloud from Depth Maps", "point_cloud"
                    )
                    if pc_computed:
                        chunk = doc.chunk
                except _ClusterBatchAbortedError:
                    raise
                except Exception as e_pc_disp:
                    print(
                        f"  [Cluster] BuildPointCloud dispatch exception: {e_pc_disp}. Running locally...", flush=True
                    )
                    pc_computed = False

            if not pc_computed:
                chunk.buildPointCloud(
                    source_data=Metashape.DataSource.DepthMapsData,
                    point_colors=True,
                    point_confidence=True,
                    uniform_sampling=True,
                    points_spacing=eff_points_spacing,
                    keep_depth=True,
                )
            pc_count = (
                chunk.point_cloud.point_count
                if (chunk.point_cloud and isinstance(getattr(chunk.point_cloud, "point_count", None), int))
                else 0
            )
            print(
                f"  Point cloud completed in {(time.time() - t_pc) / 60:.2f} min! Density: {pc_count:,} 3D points.",
                flush=True,
            )

            _clear_chunk_ops(
                chunk,
                (
                    "_autometashape_done_pc_conf",
                    "_autometashape_done_classify_ground",
                    "_autometashape_done_classify_points",
                ),
            )
            _apply_point_cloud_postprocess(chunk, only_pending=False)

            chunk = _save_stage_checkpoint(psx_out)
            print(f"[CHECKPOINT] Saved dense point cloud checkpoint to: {psx_out}", flush=True)
    elif _has_dense_points(chunk):
        if _apply_point_cloud_postprocess(chunk, only_pending=True):
            chunk = _save_stage_checkpoint(psx_out)

    build_errors: list[str] = []

    # Step 5: High-Precision Arbitrary Surface Meshing
    if not build_mesh:
        if _has_valid_mesh(chunk) and _apply_mesh_postprocess(chunk, only_pending=True):
            chunk = _save_stage_checkpoint(psx_out)
        else:
            print("\n[INFO] 3D Surface Meshing skipped by workflow selection.", flush=True)
    else:
        chunk = doc.chunk
        if resume and chunk.model is None:
            search_dirs = [output_dir]
            if target_network_output and target_network_output != output_dir:
                search_dirs.append(target_network_output)
            target_obj = None
            for sdir in search_dirs:
                for cand_name in (f"{project_name}.obj", "model.obj"):
                    cand_p = os.path.join(sdir, cand_name)
                    if os.path.isfile(cand_p):
                        target_obj = cand_p
                        break
                if target_obj:
                    break
            if target_obj:
                print(f"\n[Auto-Recover] Found existing 3D mesh model on disk: {target_obj}. Re-linking...", flush=True)
                import_georef_kw = read_model_georef_for_import(target_obj, metashape_mod=Metashape)
                chunk.importModel(
                    path=target_obj,
                    format=Metashape.ModelFormat.ModelFormatOBJ,
                    **import_georef_kw,
                )
                chunk = _save_stage_checkpoint(psx_out)
                if chunk.model is not None:
                    print(
                        f"  Successfully re-linked 3D model into project chunk ({len(chunk.model.vertices):,} vertices, {len(chunk.model.faces):,} faces).",
                        flush=True,
                    )

        has_model = _has_valid_mesh(chunk)
        if chunk.model is not None and not has_model:
            print(
                "  [Resume Guard] Existing mesh model has 0 polygonal faces; reconstructing clean mesh.",
                flush=True,
            )
        if has_model:
            emit_ipc_stage("mesh", f"Reusing existing Surface Mesh ({len(chunk.model.vertices):,} vertices)")
            print(
                f"\n[5/7] Reusing existing Surface Mesh from checkpoint ({len(chunk.model.vertices):,} vertices, {len(chunk.model.faces):,} faces).",
                flush=True,
            )
            if _apply_mesh_postprocess(chunk, only_pending=True):
                chunk = _save_stage_checkpoint(psx_out)
        else:
            emit_ipc_stage("mesh", f"Reconstructing Arbitrary Surface Mesh (Target: {custom_faces:,} faces)")
            print(
                f"\n[5/7] Reconstructing Arbitrary Surface Mesh from Depth Maps (Target: {custom_faces:,} faces)...",
                flush=True,
            )
            t_mesh = time.time()
            if custom_faces > 0:
                face_count_arg = Metashape.FaceCount.CustomFaceCount
                face_count_custom_arg = custom_faces
                print(f"  Target Polygon Count: {custom_faces:,} faces", flush=True)
            else:
                face_count_arg = Metashape.FaceCount.MediumFaceCount
                face_count_custom_arg = 200000
                print("  Target Polygon Count: MediumFaceCount preset", flush=True)

            surf_enum = SURFACE_TYPE_MAP.get(surface_type.lower(), Metashape.SurfaceType.Arbitrary)
            mesh_computed = False
            if cluster_enabled:
                try:
                    t_m = Metashape.Tasks.BuildModel()
                    t_m.surface_type = surf_enum
                    t_m.source_data = Metashape.DataSource.DepthMapsData
                    t_m.interpolation = Metashape.Interpolation.EnabledInterpolation
                    t_m.face_count = face_count_arg
                    t_m.face_count_custom = face_count_custom_arg
                    t_m.vertex_colors = True
                    t_m.vertex_confidence = True
                    t_m.replace_asset = True
                    mesh_computed = dispatch_cluster_task(t_m, f"Surface Mesh ({custom_faces:,} faces)", "mesh")
                    if mesh_computed:
                        chunk = doc.chunk
                except _ClusterBatchAbortedError:
                    raise
                except Exception as e_m_disp:
                    print(f"  [Cluster] BuildModel dispatch exception: {e_m_disp}. Running locally...", flush=True)
                    mesh_computed = False

            if not mesh_computed:
                try:
                    chunk.buildModel(
                        surface_type=surf_enum,
                        source_data=Metashape.DataSource.DepthMapsData,
                        interpolation=Metashape.Interpolation.EnabledInterpolation,
                        face_count=face_count_arg,
                        face_count_custom=face_count_custom_arg,
                        vertex_colors=True,
                        vertex_confidence=True,
                    )
                except Exception as e:
                    print(f"\n[WARNING] GPU meshing encountered driver exception: {e}", flush=True)
                    print("  [Fallback] Retrying surface meshing on CPU (all threads)...", flush=True)
                    orig_gpu_mask = Metashape.app.gpu_mask
                    orig_cpu_enable = getattr(Metashape.app, "cpu_enable", None)
                    if orig_gpu_mask:
                        restore_mask = orig_gpu_mask
                    elif explicit_worker_mask:
                        try:
                            restore_mask = int(explicit_worker_mask, 0)
                        except ValueError:
                            restore_mask = orig_gpu_mask
                    else:
                        restore_mask = discrete_mask
                    try:
                        Metashape.app.gpu_mask = 0
                        if hasattr(Metashape.app, "cpu_enable"):
                            Metashape.app.cpu_enable = True
                        chunk.buildModel(
                            surface_type=surf_enum,
                            source_data=Metashape.DataSource.DepthMapsData,
                            interpolation=Metashape.Interpolation.EnabledInterpolation,
                            face_count=face_count_arg,
                            face_count_custom=face_count_custom_arg,
                            vertex_colors=True,
                        )
                        print("  [Fallback] CPU surface meshing succeeded!", flush=True)
                    finally:
                        Metashape.app.gpu_mask = restore_mask
                        if orig_cpu_enable is not None and hasattr(Metashape.app, "cpu_enable"):
                            Metashape.app.cpu_enable = orig_cpu_enable
                        print("  [Hardware] Restored GPU acceleration for texture baking.", flush=True)
            _clear_chunk_ops(
                chunk,
                (
                    "_autometashape_done_close_holes",
                    "_autometashape_done_smooth_mesh",
                    "_autometashape_done_decimate_mesh",
                    "_autometashape_done_remove_lighting",
                ),
            )
            _apply_mesh_postprocess(chunk, only_pending=False)

            if chunk.model is not None:
                mesh_verts = len(chunk.model.vertices)
                mesh_faces = len(chunk.model.faces)
                print(
                    f"  Mesh completed in {(time.time() - t_mesh) / 60:.2f} min! Geometry: {mesh_verts:,} vertices, {mesh_faces:,} faces.",
                    flush=True,
                )
            else:
                build_errors.append("Mesh:missing model after buildModel")
                print(
                    f"  [WARNING] Mesh build finished in {(time.time() - t_mesh) / 60:.2f} min with no active chunk.model.",
                    flush=True,
                )
            chunk = _save_stage_checkpoint(psx_out)
            print(f"[CHECKPOINT] Saved mesh model checkpoint to: {psx_out}", flush=True)

    # Step 6: Multi-Page 8K Photogrammetric Texture Atlas
    if not build_texture:
        print("\n[INFO] Texture Atlas generation skipped by workflow selection.", flush=True)
    current_pages = _get_model_texture_page_count(chunk.model)
    pending_cal_colors = bool(calibrate_colors) and not _chunk_op_done(chunk, "_autometashape_done_calibrate_colors")

    if not build_texture or chunk.model is None:
        pass
    elif (
        current_pages == texture_pages and not rebake_texture and not pending_cal_colors and not mesh_decimated_this_run
    ):
        emit_ipc_stage("texture", f"Reusing existing Texture Atlas ({current_pages} pages)")
        print(f"\n[6/7] Reusing existing Texture Atlas from checkpoint ({current_pages} pages).", flush=True)
        if remove_lighting and chunk.model and not _chunk_op_done(chunk, "_autometashape_done_remove_lighting"):
            print(
                "\n[Delighting] Removing harsh ambient shadows and illumination to recover diffuse albedo...",
                flush=True,
            )
            try:
                chunk.removeLighting(color_mode=delighting_color_mode)
                _mark_chunk_op_done(chunk, "_autometashape_done_remove_lighting")
                chunk = _save_stage_checkpoint(psx_out)
                print("  Texture delighting completed.", flush=True)
            except Exception as e_lt:
                print(f"  [WARNING] Texture delighting issue: {e_lt}. Continuing...", flush=True)
    else:
        if current_pages > 0 and current_pages != texture_pages:
            emit_ipc_stage("texture", f"Re-baking Texture Atlas to requested {texture_pages} pages")
            print(
                f"\n[6/7] Existing texture atlas has {current_pages} page(s), re-baking to requested {texture_pages} pages...",
                flush=True,
            )
        elif rebake_texture:
            emit_ipc_stage("texture", f"Force re-baking Texture Atlas ({texture_pages} pages)")
            print(f"\n[6/7] Force re-baking texture atlas as requested ({texture_pages} pages)...", flush=True)
        elif pending_cal_colors:
            emit_ipc_stage("texture", f"Calibrating colors and re-baking Texture Atlas ({texture_pages} pages)")
            print(
                f"\n[6/7] Calibrating colors and re-baking texture atlas ({texture_pages} pages)...",
                flush=True,
            )
        else:
            emit_ipc_stage("texture", f"Baking {texture_pages}x 8192x8192 (8K) Texture Atlas")
            print(
                f"\n[6/7] Baking {texture_pages}x 8192x8192 (8K) Photogrammetric Texture Atlas (Mosaic Blending, Hole Filling: {fill_holes}, Ghosting Filter: {ghosting_filter})...",
                flush=True,
            )

        if calibrate_colors and (rebake_texture or not _chunk_op_done(chunk, "_autometashape_done_calibrate_colors")):
            print("\n[Color Calibration] Executing radiometric color & white balance calibration...", flush=True)
            try:
                chunk.calibrateColors(source_data=Metashape.DataSource.ModelData, white_balance=True)
                _mark_chunk_op_done(chunk, "_autometashape_done_calibrate_colors")
                print("  Radiometric color calibration completed.", flush=True)
            except Exception as e_col:
                print(f"  [WARNING] Color calibration issue: {e_col}. Continuing...", flush=True)

        # Deterministic texture atlas allocation (identical across all projects and cluster nodes)
        eff_pages = texture_pages or 16
        print(f"  [Texture] Baking {eff_pages}x 8K texture atlas (deterministic parity across all nodes).", flush=True)

        t_tex = time.time()
        tex_computed = False
        if cluster_enabled:
            try:
                t_uv = Metashape.Tasks.BuildUV()
                t_uv.mapping_mode = Metashape.MappingMode.GenericMapping
                t_uv.page_count = eff_pages
                t_uv.texture_size = 8192

                t_t = Metashape.Tasks.BuildTexture()
                t_t.blending_mode = Metashape.BlendingMode.MosaicBlending
                t_t.texture_size = 8192
                t_t.fill_holes = fill_holes
                t_t.ghosting_filter = ghosting_filter

                tex_computed = dispatch_cluster_task([t_uv, t_t], f"Baking {eff_pages}x 8K Texture Atlas", "texture")
                if tex_computed:
                    chunk = doc.chunk
            except _ClusterBatchAbortedError:
                raise
            except Exception as e_tx_disp:
                print(
                    f"  [Cluster] BuildUV/BuildTexture dispatch exception: {e_tx_disp}. Running locally...", flush=True
                )
                tex_computed = False

        if not tex_computed:
            try:
                chunk.buildUV(
                    mapping_mode=Metashape.MappingMode.GenericMapping,
                    page_count=eff_pages or 16,
                    texture_size=8192,
                )
                chunk.buildTexture(
                    blending_mode=Metashape.BlendingMode.MosaicBlending,
                    texture_size=8192,
                    fill_holes=fill_holes,
                    ghosting_filter=ghosting_filter,
                )
            except Exception as e_tex_bake:
                print(f"  [Texture] Texture baking exception: {e_tex_bake}", flush=True)
                raise e_tex_bake
        print(f"  Texture baking finished in {(time.time() - t_tex) / 60:.2f} min.", flush=True)
        _clear_chunk_ops(chunk, ("_autometashape_done_remove_lighting",))

        if remove_lighting and chunk.model:
            print(
                "\n[Delighting] Removing harsh ambient shadows and illumination to recover diffuse albedo...",
                flush=True,
            )
            try:
                chunk.removeLighting(color_mode=delighting_color_mode)
                _mark_chunk_op_done(chunk, "_autometashape_done_remove_lighting")
                print("  Texture delighting completed.", flush=True)
            except Exception as e_lt:
                print(f"  [WARNING] Texture delighting issue: {e_lt}. Continuing...", flush=True)
        chunk = _save_stage_checkpoint(psx_out)
        print(f"[CHECKPOINT] Saved textured model checkpoint to: {psx_out}", flush=True)

    # Step 6b: Hierarchical 3D Tiled Model (LOD / Cesium 3D Tiles)
    tiled_exported_ok = False
    tiled_export_err = ""
    tiled_export_spec: tuple[str, Any, Any] | None = None
    if build_tiled_model:
        try:
            has_tiled = getattr(chunk, "tiled_model", None) is not None
            if not has_tiled:
                emit_ipc_stage("tiled_model", f"Building Hierarchical 3D Tiled Model (Tile Size: {tile_size})")
                print(f"\n[6b/7] Building Hierarchical 3D Tiled Model (Tile Size: {tile_size})...", flush=True)
                t_tile = time.time()
                tile_src = (
                    Metashape.DataSource.DepthMapsData
                    if _has_complete_depth_maps(chunk)[0]
                    else (
                        Metashape.DataSource.ModelData if _has_valid_mesh(chunk) else Metashape.DataSource.DepthMapsData
                    )
                )
                tiled_computed = False
                if cluster_enabled:
                    try:
                        t_tl = Metashape.Tasks.BuildTiledModel()
                        t_tl.tile_size = tile_size
                        t_tl.source_data = tile_src
                        t_tl.replace_asset = True
                        tiled_computed = dispatch_cluster_task(
                            t_tl, f"Building 3D Tiled Model (Tile Size: {tile_size})", "tiled_model"
                        )
                        if tiled_computed:
                            chunk = doc.chunk
                    except _ClusterBatchAbortedError:
                        raise
                    except Exception as e_tl_disp:
                        print(
                            f"  [Cluster] BuildTiledModel dispatch exception: {e_tl_disp}. Running locally...",
                            flush=True,
                        )
                        tiled_computed = False

                if not tiled_computed:
                    chunk.buildTiledModel(
                        tile_size=tile_size,
                        source_data=tile_src,
                    )
                print(f"  3D Tiled model completed in {(time.time() - t_tile) / 60:.2f} min.", flush=True)
                chunk = _save_stage_checkpoint(psx_out)
            else:
                print("\n[6b/7] Reusing existing 3D Tiled Model from checkpoint.", flush=True)

            tiled_fmt_key = (tiled_model_format or "cesium").lower()
            tiled_fmt_tuple = TILED_MODEL_FORMAT_MAP.get(
                tiled_fmt_key, (Metashape.TiledModelFormat.TiledModelFormatCesium, "tileset.json")
            )
            tiled_fmt, tiled_ext = tiled_fmt_tuple
            if tiled_ext == "tileset.json":
                tiled_dir = os.path.join(output_dir, f"{project_name}_tiled_model")
                os.makedirs(tiled_dir, exist_ok=True)
                tiled_out = os.path.join(tiled_dir, "tileset.json")
            else:
                tiled_out = os.path.join(output_dir, f"{project_name}_tiled_model{tiled_ext}")
            tiled_crs = None
            if tiled_fmt_key == "cesium" and is_georeferenced_crs(getattr(chunk, "crs", None)):
                try:
                    tiled_crs = Metashape.CoordinateSystem("EPSG::4326")
                except Exception:
                    tiled_crs = None
            tiled_export_spec = (tiled_out, tiled_fmt, tiled_crs)
            if not cluster_enabled:
                print(f"\n[6b/7] [EXPORT] Exporting 3D Tiled Model to: {tiled_out}...", flush=True)
                tile_exp_kw: dict[str, Any] = {"path": tiled_out, "format": tiled_fmt}
                if tiled_crs is not None:
                    tile_exp_kw["crs"] = tiled_crs
                chunk.exportTiledModel(**tile_exp_kw)
                tiled_exported_ok = True
                print(f"  [6b/7] [EXPORT] Saved 3D Tiled Model: {tiled_out}", flush=True)
        except _ClusterBatchAbortedError:
            raise
        except Exception as e_tile:
            tiled_export_err = f"TiledModel:{e_tile}"
            print(f"  [6b/7] [WARNING] 3D Tiled Model generation/export issue: {e_tile}. Continuing...", flush=True)

    # Step 7b: Digital Elevation Model (DEM) Generation & GeoTIFF Export
    dem_exported_locally = False
    if build_dem:
        try:
            has_dem = getattr(chunk, "elevation", None) is not None
            if not has_dem:
                emit_ipc_stage("dem", "Building Digital Elevation Model (DEM/DSM)")
                print("\n[7b/7] Building Digital Elevation Model (DEM/DSM)...", flush=True)
                t_dem = time.time()
                proj, target_crs, _ = _select_metric_projection(chunk, "DEM", preserve_vertical=True)
                if _has_dense_points(chunk):
                    dem_source = Metashape.DataSource.PointCloudData
                elif _has_complete_depth_maps(chunk)[0]:
                    dem_source = Metashape.DataSource.DepthMapsData
                elif _has_valid_mesh(chunk):
                    dem_source = Metashape.DataSource.ModelData
                else:
                    dem_source = Metashape.DataSource.DepthMapsData
                dem_computed = False
                if cluster_enabled:
                    try:
                        t_dm = Metashape.Tasks.BuildDem()
                        t_dm.source_data = dem_source
                        t_dm.interpolation = Metashape.Interpolation.EnabledInterpolation
                        t_dm.replace_asset = True
                        if target_crs:
                            t_dm.projection = proj
                        dem_computed = dispatch_cluster_task(t_dm, "Building Digital Elevation Model (DEM/DSM)", "dem")
                        if dem_computed:
                            chunk = doc.chunk
                    except _ClusterBatchAbortedError:
                        raise
                    except Exception as e_dm_disp:
                        print(f"  [Cluster] BuildDem dispatch exception: {e_dm_disp}. Running locally...", flush=True)
                        dem_computed = False

                if not dem_computed:
                    chunk.buildDem(
                        source_data=dem_source,
                        interpolation=Metashape.Interpolation.EnabledInterpolation,
                        projection=proj,
                    )
                print(f"  [7b/7] DEM generation completed in {(time.time() - t_dem) / 60:.2f} min.", flush=True)
                chunk = _save_stage_checkpoint(psx_out)
                print(f"  [7b/7] [CHECKPOINT] Saved DEM inside project: {psx_out}", flush=True)
            else:
                emit_ipc_stage("dem", "Reusing existing Digital Elevation Model from checkpoint")
                print("\n[7b/7] Reusing existing Digital Elevation Model from checkpoint.", flush=True)

            if (not cluster_enabled) and export_dem:
                try:
                    dem_out = os.path.join(output_dir, f"{project_name}_dem.tif")
                    print(f"\n[7b/7] [EXPORT] Exporting GeoTIFF DEM to: {dem_out}...", flush=True)
                    comp = Metashape.ImageCompression()
                    comp.tiff_compression = Metashape.ImageCompression.TiffCompression.TiffCompressionLZW
                    comp.tiff_big = True
                    chunk.exportRaster(
                        path=dem_out,
                        source_data=Metashape.DataSource.ElevationData,
                        image_format=Metashape.ImageFormat.ImageFormatTIFF,
                        image_compression=comp,
                        save_world=True,
                    )
                    print(
                        f"  [7b/7] [EXPORT] Saved GeoTIFF DEM: {dem_out} "
                        f"({os.path.getsize(dem_out) / (1024 * 1024):.2f} MB)",
                        flush=True,
                    )
                    dem_exported_locally = True
                except Exception as e_dem_exp:
                    print(
                        f"  [7b/7] [WARNING] Primary DEM export failed ({e_dem_exp}); will retry in Step 7 fallback.",
                        flush=True,
                    )
            elif cluster_enabled and export_dem:
                print(
                    "  [7b/7] [INFO] DEM saved in project checkpoint; GeoTIFF export queued for Step 7 cluster batch.",
                    flush=True,
                )
            else:
                print(
                    "  [7b/7] [INFO] DEM saved in project checkpoint. GeoTIFF file export skipped as requested.",
                    flush=True,
                )
        except _ClusterBatchAbortedError:
            raise
        except Exception as e_dem:
            build_errors.append(f"DEM:{e_dem}")
            print(f"  [7b/7] [WARNING] DEM generation/export encountered an issue: {e_dem}. Continuing...", flush=True)

    # Step 7b2: Topographic Contour Vectors
    contours_exported_ok = False
    contours_export_err = ""
    if build_contours and getattr(chunk, "elevation", None) is not None:
        try:
            elev_obj = getattr(chunk, "elevation", None)
            elev_crs = (
                getattr(elev_obj, "crs", None)
                or getattr(getattr(elev_obj, "projection", None), "crs", None)
                or getattr(chunk, "crs", None)
            )
            vert_unit_m = crs_vertical_unit_to_meters(elev_crs)
            interval_crs = (
                contour_interval / vert_unit_m if (vert_unit_m > 0.0 and contour_interval > 0.0) else contour_interval
            )
            print(f"\n[7b2/7] Generating Topographic Contours (Interval: {contour_interval}m)...", flush=True)
            t_cnt = time.time()
            chunk.buildContours(
                source_data=Metashape.DataSource.ElevationData,
                interval=interval_crs,
                prevent_intersections=True,
            )
            doc_dirty = True
            print(f"  Contour lines generated in {(time.time() - t_cnt) / 60:.2f} min.", flush=True)

            sh_fmt, sh_ext = SHAPES_FORMAT_MAP.get(
                (contours_format or "shp").lower(), (Metashape.ShapesFormat.ShapesFormatSHP, ".shp")
            )
            cnt_out = os.path.join(output_dir, f"{project_name}_contours{sh_ext}")
            print(f"  [7b2/7] [EXPORT] Exporting Contour Shapes to: {cnt_out}...", flush=True)
            chunk.exportShapes(
                path=cnt_out,
                format=sh_fmt,
                save_polylines=True,
                save_elevation=True,
                save_attributes=True,
            )
            contours_exported_ok = True
            print(f"  [7b2/7] [EXPORT] Saved Topographic Contours: {cnt_out}", flush=True)
        except Exception as e_cnt:
            contours_export_err = f"Contours:{e_cnt}"
            print(f"  [7b2/7] [WARNING] Topographic contours issue: {e_cnt}. Continuing...", flush=True)

    # Step 7c: Orthomosaic Generation & GeoTIFF Export
    ortho_exported_locally = False
    eff_ortho_res = float(ortho_resolution) if ortho_resolution and ortho_resolution > 0 else 0.0
    ortho_target_crs = None
    existing_om = getattr(chunk, "orthomosaic", None)
    ortho_crs_is_metric = _is_metric_raster_crs(
        getattr(existing_om, "crs", None)
        or getattr(getattr(existing_om, "projection", None), "crs", None)
        or getattr(chunk, "crs", None)
    )
    if build_orthomosaic:
        try:
            has_ortho = chunk.orthomosaic is not None
            if not has_ortho:
                res_label = f"{eff_ortho_res * 100:.1f} cm/px" if eff_ortho_res > 0 else "native GSD"
                emit_ipc_stage("ortho", f"Generating Orthomosaic ({res_label}) from Reconstructed Surface Mesh")
                print(
                    f"\n[7c/7] Generating Orthomosaic ({res_label}) from Reconstructed Surface Mesh...",
                    flush=True,
                )
                t_ortho = time.time()
                proj, target_crs, ortho_crs_is_metric = _select_metric_projection(chunk, "Orthomosaic")
                ortho_target_crs = target_crs
                applied_ortho_res = eff_ortho_res if (eff_ortho_res > 0 and ortho_crs_is_metric) else 0.0
                ortho_computed = False
                surf_data = (
                    Metashape.DataSource.ElevationData
                    if (chunk and getattr(chunk, "elevation", None) is not None)
                    else Metashape.DataSource.ModelData
                )
                if cluster_enabled:
                    try:
                        t_om = Metashape.Tasks.BuildOrthomosaic()
                        t_om.surface_data = surf_data
                        t_om.replace_asset = True
                        t_om.blending_mode = Metashape.BlendingMode.MosaicBlending
                        t_om.fill_holes = fill_holes
                        t_om.ghosting_filter = ghosting_filter
                        t_om.cull_faces = ortho_cull_faces
                        t_om.projection = proj
                        if applied_ortho_res > 0:
                            t_om.resolution = applied_ortho_res
                        ortho_desc = (
                            "Generating True Orthomosaic from Elevation Surface (DEM)"
                            if surf_data == Metashape.DataSource.ElevationData
                            else "Generating Orthomosaic from Reconstructed Surface Mesh"
                        )
                        ortho_computed = dispatch_cluster_task(t_om, ortho_desc, "ortho")
                        if ortho_computed:
                            chunk = doc.chunk
                    except _ClusterBatchAbortedError:
                        raise
                    except Exception as e_om_disp:
                        print(
                            f"  [Cluster] BuildOrthomosaic dispatch exception: {e_om_disp}. Running locally...",
                            flush=True,
                        )
                        ortho_computed = False

                if not ortho_computed:
                    chunk.buildOrthomosaic(
                        surface_data=surf_data,
                        blending_mode=Metashape.BlendingMode.MosaicBlending,
                        fill_holes=fill_holes,
                        ghosting_filter=ghosting_filter,
                        cull_faces=ortho_cull_faces,
                        projection=proj,
                        resolution=applied_ortho_res,
                    )
                print(
                    f"  [7c/7] Orthomosaic generation completed in {(time.time() - t_ortho) / 60:.2f} min "
                    f"({chunk.orthomosaic.width}x{chunk.orthomosaic.height} px).",
                    flush=True,
                )
                chunk = _save_stage_checkpoint(psx_out)
                print(f"  [7c/7] [CHECKPOINT] Saved orthomosaic inside project: {psx_out}", flush=True)
            else:
                emit_ipc_stage(
                    "ortho",
                    f"Reusing existing Orthomosaic from checkpoint "
                    f"({chunk.orthomosaic.width}x{chunk.orthomosaic.height} px)",
                )
                print(
                    f"\n[7c/7] Reusing existing Orthomosaic from checkpoint "
                    f"({chunk.orthomosaic.width}x{chunk.orthomosaic.height} px).",
                    flush=True,
                )

            cur_om = getattr(chunk, "orthomosaic", None)
            active_om_crs = (
                getattr(cur_om, "crs", None)
                or getattr(getattr(cur_om, "projection", None), "crs", None)
                or ortho_target_crs
                or getattr(chunk, "crs", None)
            )
            ortho_crs_is_metric = _is_metric_raster_crs(active_om_crs)
            export_ortho_res = eff_ortho_res if (eff_ortho_res > 0 and ortho_crs_is_metric) else 0.0
            if (not cluster_enabled) and export_ortho:
                ortho_out = os.path.join(output_dir, f"{project_name}_orthomosaic.tif")
                res_label = f"{eff_ortho_res * 100:.1f} cm/px" if export_ortho_res > 0 else "native GSD"
                print(f"\n[7c/7] [EXPORT] Exporting GeoTIFF Orthomosaic ({res_label}) to: {ortho_out}...", flush=True)
                comp = Metashape.ImageCompression()
                comp.tiff_compression = Metashape.ImageCompression.TiffCompression.TiffCompressionLZW
                comp.tiff_big = True
                ortho_export_kwargs = {
                    "path": ortho_out,
                    "source_data": Metashape.DataSource.OrthomosaicData,
                    "image_format": Metashape.ImageFormat.ImageFormatTIFF,
                    "image_compression": comp,
                    "save_world": True,
                    "save_alpha": True,
                }
                if export_ortho_res > 0:
                    ortho_export_kwargs["resolution"] = export_ortho_res
                chunk.exportRaster(**ortho_export_kwargs)
                print(
                    f"  [7c/7] [EXPORT] Saved GeoTIFF Orthomosaic: {ortho_out} "
                    f"({os.path.getsize(ortho_out) / (1024 * 1024):.2f} MB)",
                    flush=True,
                )
                ortho_exported_locally = True
            elif cluster_enabled and export_ortho:
                print(
                    "  [7c/7] [INFO] Orthomosaic saved in project checkpoint; "
                    "GeoTIFF export queued for Step 7 cluster batch.",
                    flush=True,
                )
            else:
                print(
                    "  [7c/7] [INFO] Orthomosaic saved in project checkpoint. "
                    "GeoTIFF file export skipped as requested.",
                    flush=True,
                )
        except _ClusterBatchAbortedError:
            raise
        except Exception as e_ortho:
            build_errors.append(f"Ortho:{e_ortho}")
            print(
                f"  [7c/7] [WARNING] Orthomosaic generation/export encountered an issue: {e_ortho}. Continuing...",
                flush=True,
            )

    # Production Asset Export
    emit_ipc_stage("export", "Exporting Production Assets (GLB, OBJ, TIFF, LAZ, DEM & PSX)")
    print("\n=========================================================================")
    print("  [7/7] EXPORTING PRODUCTION ASSETS (GLB, OBJ, TIFF, LAZ, DEM & PSX)")
    print("=========================================================================")
    glb_out = os.path.join(output_dir, f"{project_name}.glb")
    obj_out = os.path.join(output_dir, f"{project_name}.obj")
    has_baked_texture = _get_model_texture_page_count(getattr(chunk, "model", None)) > 0
    pc_export_crs = (
        _select_point_cloud_export_crs(chunk, "Point Cloud") if (export_point_cloud or export_tie_points) else None
    )
    any_model_export = export_obj or export_glb or export_fbx or export_ply or export_dxf
    text_georef = _select_model_export_georef(chunk, fmt_key="obj") if any_model_export else {}
    shifted_georef = _select_model_export_georef(chunk, fmt_key="glb") if (export_glb or export_fbx) else {}
    if text_georef.get("crs") is not None or shifted_georef.get("crs") is not None:
        ref_crs = (text_georef or shifted_georef).get("crs")
        print(
            f"  [Model Georef] Exporting meshes in {getattr(ref_crs, 'name', 'projected CRS')} "
            f"(text unshifted, binary shift={shifted_georef.get('shift')}).",
            flush=True,
        )
    exported_model_formats: list[str] = []
    cur_om = getattr(chunk, "orthomosaic", None)
    active_om_crs = (
        getattr(cur_om, "crs", None)
        or getattr(getattr(cur_om, "projection", None), "crs", None)
        or ortho_target_crs
        or getattr(chunk, "crs", None)
    )
    export_ortho_crs_is_metric = _is_metric_raster_crs(active_om_crs)
    export_ortho_res = eff_ortho_res if (eff_ortho_res > 0 and export_ortho_crs_is_metric) else 0.0

    cluster_exported = False
    cluster_queued_tiled = False
    if cluster_enabled:
        try:
            export_tasks = []
            tex_fmt = texture_format if texture_format else "png"
            fmt_lower = tex_fmt.lower()
            if fmt_lower in ("tiff", "tif"):
                tex_image_fmt = Metashape.ImageFormat.ImageFormatTIFF
            elif fmt_lower in ("jpg", "jpeg"):
                tex_image_fmt = Metashape.ImageFormat.ImageFormatJPEG
            else:
                tex_image_fmt = Metashape.ImageFormat.ImageFormatPNG

            if export_obj and chunk.model:
                t_obj = Metashape.Tasks.ExportModel()
                _apply_model_georef_to_task(t_obj, text_georef, with_xml=True)
                t_obj.format = Metashape.ModelFormat.ModelFormatOBJ
                t_obj.texture_format = tex_image_fmt
                t_obj.save_texture = has_baked_texture
                t_obj.save_normals = True
                t_obj.save_colors = not has_baked_texture
                t_obj.path = get_cluster_export_path(obj_out)
                export_tasks.append(t_obj)

            if export_glb and chunk.model:
                t_glb = Metashape.Tasks.ExportModel()
                _apply_model_georef_to_task(t_glb, shifted_georef, with_xml=False)
                t_glb.format = Metashape.ModelFormat.ModelFormatGLTF
                t_glb.save_texture = has_baked_texture
                t_glb.embed_texture = has_baked_texture
                t_glb.save_normals = True
                t_glb.save_colors = True
                t_glb.path = get_cluster_export_path(glb_out)
                export_tasks.append(t_glb)

            if export_fbx and chunk.model:
                fbx_out = os.path.join(output_dir, f"{project_name}.fbx")
                t_fbx = Metashape.Tasks.ExportModel()
                _apply_model_georef_to_task(t_fbx, shifted_georef, with_xml=False)
                t_fbx.format = Metashape.ModelFormat.ModelFormatFBX
                t_fbx.save_texture = has_baked_texture
                t_fbx.save_normals = True
                t_fbx.save_colors = True
                t_fbx.path = get_cluster_export_path(fbx_out)
                export_tasks.append(t_fbx)

            if export_ply and chunk.model:
                ply_out = os.path.join(output_dir, f"{project_name}_mesh.ply")
                t_ply = Metashape.Tasks.ExportModel()
                _apply_model_georef_to_task(t_ply, text_georef, with_xml=True)
                t_ply.format = Metashape.ModelFormat.ModelFormatPLY
                t_ply.save_normals = True
                t_ply.save_colors = True
                t_ply.path = get_cluster_export_path(ply_out)
                export_tasks.append(t_ply)

            if export_dxf and chunk.model:
                dxf_out = os.path.join(output_dir, f"{project_name}.dxf")
                t_dxf = Metashape.Tasks.ExportModel()
                _apply_model_georef_to_task(t_dxf, text_georef, with_xml=True)
                t_dxf.format = Metashape.ModelFormat.ModelFormatDXF
                t_dxf.save_normals = True
                t_dxf.path = get_cluster_export_path(dxf_out)
                export_tasks.append(t_dxf)

            if tiled_export_spec is not None and getattr(chunk, "tiled_model", None) is not None:
                tiled_out_c, tiled_fmt_c, tiled_crs_c = tiled_export_spec
                t_etl = Metashape.Tasks.ExportTiledModel()
                t_etl.format = tiled_fmt_c
                if tiled_crs_c is not None:
                    t_etl.crs = tiled_crs_c
                t_etl.path = get_cluster_export_path(tiled_out_c)
                export_tasks.append(t_etl)
                cluster_queued_tiled = True

            if export_tie_points and getattr(chunk, "tie_points", None) is not None:
                tp_out = os.path.join(output_dir, f"{project_name}_tie_points.ply")
                t_tp = Metashape.Tasks.ExportPointCloud()
                t_tp.format = Metashape.PointCloudFormat.PointCloudFormatPLY
                t_tp.source_data = Metashape.DataSource.TiePointsData
                if pc_export_crs is not None:
                    t_tp.crs = pc_export_crs
                t_tp.path = get_cluster_export_path(tp_out)
                export_tasks.append(t_tp)

            if export_dem and getattr(chunk, "elevation", None) is not None:
                dem_out = os.path.join(output_dir, f"{project_name}_dem.tif")
                t_dem = Metashape.Tasks.ExportRaster()
                t_dem.source_data = Metashape.DataSource.ElevationData
                t_dem.image_format = Metashape.ImageFormat.ImageFormatTIFF
                comp = Metashape.ImageCompression()
                comp.tiff_compression = Metashape.ImageCompression.TiffCompression.TiffCompressionLZW
                comp.tiff_big = True
                t_dem.image_compression = comp
                t_dem.save_world = True
                t_dem.path = get_cluster_export_path(dem_out)
                export_tasks.append(t_dem)

            if export_ortho and getattr(chunk, "orthomosaic", None) is not None:
                ortho_out = os.path.join(output_dir, f"{project_name}_orthomosaic.tif")
                t_ortho = Metashape.Tasks.ExportRaster()
                t_ortho.source_data = Metashape.DataSource.OrthomosaicData
                t_ortho.image_format = Metashape.ImageFormat.ImageFormatTIFF
                comp = Metashape.ImageCompression()
                comp.tiff_compression = Metashape.ImageCompression.TiffCompression.TiffCompressionLZW
                comp.tiff_big = True
                t_ortho.image_compression = comp
                t_ortho.save_world = True
                t_ortho.save_alpha = True
                if export_ortho_res > 0:
                    t_ortho.resolution = export_ortho_res
                t_ortho.path = get_cluster_export_path(ortho_out)
                export_tasks.append(t_ortho)

            if export_point_cloud and _has_dense_points(chunk):
                pc_format_ext = point_cloud_format.lower() if point_cloud_format else "laz"
                pc_fmt, pc_ext = POINT_CLOUD_FORMAT_MAP.get(
                    pc_format_ext,
                    (Metashape.PointCloudFormat.PointCloudFormatLAZ, ".laz")
                    if Metashape is not None
                    else (None, ".laz"),
                )
                pc_out = os.path.join(output_dir, f"{project_name}_point_cloud{pc_ext}")
                t_pc = Metashape.Tasks.ExportPointCloud()
                t_pc.format = pc_fmt
                t_pc.source_data = Metashape.DataSource.PointCloudData
                t_pc.save_point_color = True
                t_pc.save_point_normal = True
                t_pc.save_point_confidence = True
                t_pc.save_point_classification = True
                if pc_export_crs is not None:
                    t_pc.crs = pc_export_crs
                t_pc.path = get_cluster_export_path(pc_out)
                export_tasks.append(t_pc)

            if export_report:
                report_out = os.path.join(output_dir, f"{project_name}_report.pdf")
                t_rep = Metashape.Tasks.ExportReport()
                t_rep.title = report_title or "AutoMetashape Processing & Calibration Report"
                t_rep.path = get_cluster_export_path(report_out)
                export_tasks.append(t_rep)

            if export_tasks:
                cluster_exported = dispatch_cluster_task(
                    export_tasks, f"Cluster Exporting Deliverables ({len(export_tasks)} formats)", "export"
                )
                if cluster_exported:
                    chunk = doc.chunk
                    if cluster_queued_tiled:
                        tiled_exported_ok = True
                    if chunk.model:
                        if export_obj:
                            exported_model_formats.append("obj")
                        if export_glb:
                            exported_model_formats.append("glb")
                        if export_fbx:
                            exported_model_formats.append("fbx")
                        if export_ply:
                            exported_model_formats.append("ply")
                        if export_dxf:
                            exported_model_formats.append("dxf")
                    print(
                        f"  [Cluster] [OK] All {len(export_tasks)} production deliverables exported cleanly!",
                        flush=True,
                    )
        except _ClusterBatchAbortedError:
            raise
        except Exception as e_cl_exp:
            print(
                f"  [Cluster] Note: cluster export delegation exception: {e_cl_exp}. Falling back to local export.",
                flush=True,
            )
            cluster_exported = False

    export_attempted = 0
    export_succeeded = 0
    export_errors: list[str] = []
    if tiled_exported_ok:
        export_attempted += 1
        export_succeeded += 1
    elif tiled_export_err:
        export_attempted += 1
        export_errors.append(tiled_export_err)
    if contours_exported_ok:
        export_attempted += 1
        export_succeeded += 1
    elif contours_export_err:
        export_attempted += 1
        export_errors.append(contours_export_err)
    if dem_exported_locally:
        export_attempted += 1
        export_succeeded += 1
    if ortho_exported_locally:
        export_attempted += 1
        export_succeeded += 1

    if (not cluster_exported) and export_glb and chunk.model:
        export_attempted += 1
        try:
            chunk.exportModel(
                glb_out,
                format=Metashape.ModelFormat.ModelFormatGLTF,
                save_texture=has_baked_texture,
                embed_texture=has_baked_texture,
                save_normals=True,
                save_colors=True,
                **shifted_georef,
            )
            print(
                f"  [7/7] [EXPORT] Saved binary GLB: {glb_out} ({os.path.getsize(glb_out) / (1024 * 1024):.2f} MB)",
                flush=True,
            )
            export_succeeded += 1
            exported_model_formats.append("glb")
        except Exception as e_glb:
            export_errors.append(f"GLB:{e_glb}")
            print(f"  [7/7] [WARNING] GLB export issue: {e_glb}", flush=True)

    if (not cluster_exported) and export_obj and chunk.model:
        export_attempted += 1
        fmt_lower = (texture_format or "png").lower()
        if fmt_lower in ("tiff", "tif"):
            tex_image_fmt = Metashape.ImageFormat.ImageFormatTIFF
        elif fmt_lower in ("jpg", "jpeg"):
            tex_image_fmt = Metashape.ImageFormat.ImageFormatJPEG
        else:
            tex_image_fmt = Metashape.ImageFormat.ImageFormatPNG
        try:
            obj_kw = dict(text_georef)
            if text_georef.get("crs") is not None:
                obj_kw["save_metadata_xml"] = True
            chunk.exportModel(
                obj_out,
                format=Metashape.ModelFormat.ModelFormatOBJ,
                texture_format=tex_image_fmt,
                save_texture=has_baked_texture,
                save_normals=True,
                save_colors=not has_baked_texture,
                **obj_kw,
            )
            print(
                f"  [7/7] [EXPORT] Saved Wavefront OBJ ({fmt_lower.upper()} textures): "
                f"{obj_out} ({os.path.getsize(obj_out) / (1024 * 1024):.2f} MB)",
                flush=True,
            )
            export_succeeded += 1
            exported_model_formats.append("obj")
        except Exception as e_obj:
            export_errors.append(f"OBJ:{e_obj}")
            print(f"  [7/7] [WARNING] OBJ export issue: {e_obj}", flush=True)

    if (
        (not cluster_exported)
        and (not dem_exported_locally)
        and export_dem
        and getattr(chunk, "elevation", None) is not None
    ):
        export_attempted += 1
        try:
            dem_out = os.path.join(output_dir, f"{project_name}_dem.tif")
            comp = Metashape.ImageCompression()
            comp.tiff_compression = Metashape.ImageCompression.TiffCompression.TiffCompressionLZW
            comp.tiff_big = True
            chunk.exportRaster(
                path=dem_out,
                source_data=Metashape.DataSource.ElevationData,
                image_format=Metashape.ImageFormat.ImageFormatTIFF,
                image_compression=comp,
                save_world=True,
            )
            print(
                f"  [7/7] [EXPORT] Saved GeoTIFF DEM: {dem_out} ({os.path.getsize(dem_out) / (1024 * 1024):.2f} MB)",
                flush=True,
            )
            export_succeeded += 1
        except Exception as e_dem:
            export_errors.append(f"DEM:{e_dem}")
            print(f"  [7/7] [WARNING] DEM fallback export issue: {e_dem}", flush=True)

    if (not cluster_exported) and (not ortho_exported_locally) and export_ortho and chunk.orthomosaic is not None:
        export_attempted += 1
        try:
            ortho_out = os.path.join(output_dir, f"{project_name}_orthomosaic.tif")
            comp = Metashape.ImageCompression()
            comp.tiff_compression = Metashape.ImageCompression.TiffCompression.TiffCompressionLZW
            comp.tiff_big = True
            fb_ortho_kwargs = {
                "path": ortho_out,
                "source_data": Metashape.DataSource.OrthomosaicData,
                "image_format": Metashape.ImageFormat.ImageFormatTIFF,
                "image_compression": comp,
                "save_world": True,
                "save_alpha": True,
            }
            if export_ortho_res > 0:
                fb_ortho_kwargs["resolution"] = export_ortho_res
            chunk.exportRaster(**fb_ortho_kwargs)
            print(
                f"  [7/7] [EXPORT] Saved GeoTIFF Orthomosaic: {ortho_out} "
                f"({os.path.getsize(ortho_out) / (1024 * 1024):.2f} MB)",
                flush=True,
            )
            export_succeeded += 1
        except Exception as e_ortho:
            export_errors.append(f"Ortho:{e_ortho}")
            print(f"  [7/7] [WARNING] Orthomosaic fallback export issue: {e_ortho}", flush=True)

    has_any_export = any(
        [
            export_glb,
            export_obj,
            export_fbx,
            export_ply,
            export_dxf,
            export_tie_points,
            export_dem,
            export_ortho,
            export_point_cloud,
            export_report,
            build_contours,
            build_tiled_model,
        ]
    )
    if not has_any_export:
        print(
            "  [7/7] [INFO] Deliverable file export skipped as requested: Metashape native project (.psx) saved only.",
            flush=True,
        )

    if (not cluster_exported) and export_fbx and chunk.model:
        export_attempted += 1
        fbx_out = os.path.join(output_dir, f"{project_name}.fbx")
        print(f"  [7/7] [EXPORT] Exporting Autodesk FBX to: {fbx_out}...", flush=True)
        try:
            chunk.exportModel(
                fbx_out,
                format=Metashape.ModelFormat.ModelFormatFBX,
                save_texture=has_baked_texture,
                save_normals=True,
                save_colors=True,
                **shifted_georef,
            )
            print(
                f"  [7/7] [EXPORT] Saved FBX: {fbx_out} ({os.path.getsize(fbx_out) / (1024 * 1024):.2f} MB)", flush=True
            )
            export_succeeded += 1
            exported_model_formats.append("fbx")
        except Exception as e_fbx:
            export_errors.append(f"FBX:{e_fbx}")
            print(f"  [7/7] [WARNING] FBX export issue: {e_fbx}", flush=True)

    if (not cluster_exported) and export_ply and chunk.model:
        export_attempted += 1
        ply_out = os.path.join(output_dir, f"{project_name}_mesh.ply")
        print(f"  [7/7] [EXPORT] Exporting Stanford PLY to: {ply_out}...", flush=True)
        try:
            ply_kw = dict(text_georef)
            if text_georef.get("crs") is not None:
                ply_kw["save_metadata_xml"] = True
            chunk.exportModel(
                ply_out,
                format=Metashape.ModelFormat.ModelFormatPLY,
                save_normals=True,
                save_colors=True,
                **ply_kw,
            )
            print(
                f"  [7/7] [EXPORT] Saved PLY: {ply_out} ({os.path.getsize(ply_out) / (1024 * 1024):.2f} MB)", flush=True
            )
            export_succeeded += 1
            exported_model_formats.append("ply")
        except Exception as e_ply:
            export_errors.append(f"PLY:{e_ply}")
            print(f"  [7/7] [WARNING] PLY export issue: {e_ply}", flush=True)

    if (not cluster_exported) and export_dxf and chunk.model:
        export_attempted += 1
        dxf_out = os.path.join(output_dir, f"{project_name}.dxf")
        print(f"  [7/7] [EXPORT] Exporting AutoCAD DXF to: {dxf_out}...", flush=True)
        try:
            dxf_kw = dict(text_georef)
            if text_georef.get("crs") is not None:
                dxf_kw["save_metadata_xml"] = True
            chunk.exportModel(dxf_out, format=Metashape.ModelFormat.ModelFormatDXF, save_normals=True, **dxf_kw)
            print(
                f"  [7/7] [EXPORT] Saved DXF: {dxf_out} ({os.path.getsize(dxf_out) / (1024 * 1024):.2f} MB)", flush=True
            )
            export_succeeded += 1
            exported_model_formats.append("dxf")
        except Exception as e_dxf:
            export_errors.append(f"DXF:{e_dxf}")
            print(f"  [7/7] [WARNING] DXF export issue: {e_dxf}", flush=True)

    if (
        (not cluster_exported)
        and tiled_export_spec is not None
        and (not tiled_exported_ok)
        and (not tiled_export_err)
        and getattr(chunk, "tiled_model", None) is not None
    ):
        export_attempted += 1
        tiled_out_fb, tiled_fmt_fb, tiled_crs_fb = tiled_export_spec
        try:
            tile_fb_kw: dict[str, Any] = {"path": tiled_out_fb, "format": tiled_fmt_fb}
            if tiled_crs_fb is not None:
                tile_fb_kw["crs"] = tiled_crs_fb
            chunk.exportTiledModel(**tile_fb_kw)
            tiled_exported_ok = True
            export_succeeded += 1
            print(f"  [6b/7] [EXPORT] Saved 3D Tiled Model (fallback): {tiled_out_fb}", flush=True)
        except Exception as e_tile_fb:
            export_errors.append(f"TiledModel:{e_tile_fb}")
            print(f"  [6b/7] [WARNING] TiledModel fallback export issue: {e_tile_fb}", flush=True)

    if (not cluster_exported) and export_tie_points and chunk.tie_points:
        export_attempted += 1
        tp_out = os.path.join(output_dir, f"{project_name}_tie_points.ply")
        print(f"  [7/7] [EXPORT] Exporting Sparse Tie Points to: {tp_out}...", flush=True)
        try:
            tp_kwargs = {
                "path": tp_out,
                "format": Metashape.PointCloudFormat.PointCloudFormatPLY,
                "source_data": Metashape.DataSource.TiePointsData,
            }
            if pc_export_crs is not None:
                tp_kwargs["crs"] = pc_export_crs
            chunk.exportPointCloud(**tp_kwargs)
            print(
                f"  [7/7] [EXPORT] Saved Tie Points: {tp_out} ({os.path.getsize(tp_out) / (1024 * 1024):.2f} MB)",
                flush=True,
            )
            export_succeeded += 1
        except Exception as e_tp:
            export_errors.append(f"TiePoints:{e_tp}")
            print(f"  [7/7] [WARNING] Tie points export issue: {e_tp}", flush=True)

    # Step 7d: Dense Point Cloud Export
    if (not cluster_exported) and export_point_cloud:
        if _has_dense_points(chunk):
            export_attempted += 1
            pc_format_ext = point_cloud_format.lower() if point_cloud_format else "laz"
            pc_fmt, pc_ext = POINT_CLOUD_FORMAT_MAP.get(
                pc_format_ext,
                (Metashape.PointCloudFormat.PointCloudFormatLAZ, ".laz") if Metashape is not None else (None, ".laz"),
            )
            pc_out = os.path.join(output_dir, f"{project_name}_point_cloud{pc_ext}")
            print(f"\n[7d/7] [EXPORT] Exporting Dense Point Cloud to: {pc_out}...", flush=True)
            try:
                pc_kwargs = {
                    "path": pc_out,
                    "format": pc_fmt,
                    "source_data": Metashape.DataSource.PointCloudData,
                    "save_point_color": True,
                    "save_point_normal": True,
                    "save_point_confidence": True,
                    "save_point_classification": True,
                }
                if pc_export_crs is not None:
                    pc_kwargs["crs"] = pc_export_crs
                chunk.exportPointCloud(**pc_kwargs)
                print(
                    f"  [7d/7] [EXPORT] Saved Dense Point Cloud: {pc_out} "
                    f"({os.path.getsize(pc_out) / (1024 * 1024):.2f} MB)",
                    flush=True,
                )
                export_succeeded += 1
            except Exception as e_pc:
                export_errors.append(f"PointCloud:{e_pc}")
                print(f"  [7d/7] [WARNING] Dense point cloud export issue: {e_pc}. Continuing...", flush=True)
    elif build_point_cloud and (not cluster_exported):
        print(
            f"  [7d/7] [INFO] Dense point cloud preserved in project checkpoint. {point_cloud_format.upper() if point_cloud_format else 'LAZ'} file export skipped as requested.",
            flush=True,
        )

    # Step 7e: Executive PDF Quality & Calibration Report
    if (not cluster_exported) and export_report:
        export_attempted += 1
        try:
            report_out = os.path.join(output_dir, f"{project_name}_report.pdf")
            print(
                f"\n[7e/7] [EXPORT] Exporting Official Calibration & Quality PDF Report to: {report_out}...", flush=True
            )
            rep_title = report_title or "AutoMetashape Processing & Calibration Report"
            chunk.exportReport(
                path=report_out,
                title=rep_title,
                description="AutoMetashape Autonomous Photogrammetry Pipeline",
            )
            print(
                f"  [7e/7] [EXPORT] Saved Quality Report: {report_out} ({os.path.getsize(report_out) / (1024 * 1024):.2f} MB)",
                flush=True,
            )
            export_succeeded += 1
        except Exception as e_rep:
            export_errors.append(f"Report:{e_rep}")
            print(f"  [7e/7] [WARNING] PDF Report export encountered an issue: {e_rep}. Continuing...", flush=True)

    if export_glb and chunk.model is None:
        export_attempted += 1
        export_errors.append("GLB:missing mesh model")
    if export_obj and chunk.model is None:
        export_attempted += 1
        export_errors.append("OBJ:missing mesh model")
    if export_fbx and chunk.model is None:
        export_attempted += 1
        export_errors.append("FBX:missing mesh model")
    if export_ply and chunk.model is None:
        export_attempted += 1
        export_errors.append("PLY:missing mesh model")
    if export_dxf and chunk.model is None:
        export_attempted += 1
        export_errors.append("DXF:missing mesh model")
    if export_dem and (not dem_exported_locally) and getattr(chunk, "elevation", None) is None:
        export_attempted += 1
        export_errors.append("DEM:missing elevation asset")
    if export_ortho and (not ortho_exported_locally) and getattr(chunk, "orthomosaic", None) is None:
        export_attempted += 1
        export_errors.append("Ortho:missing orthomosaic asset")
    if export_point_cloud and not _has_dense_points(chunk):
        export_attempted += 1
        export_errors.append("PointCloud:missing dense point cloud")
    if export_tie_points and getattr(chunk, "tie_points", None) is None:
        export_attempted += 1
        export_errors.append("TiePoints:missing tie_points asset")
    if (
        build_contours
        and (not contours_exported_ok)
        and (not contours_export_err)
        and getattr(chunk, "elevation", None) is None
    ):
        export_attempted += 1
        export_errors.append("Contours:missing elevation asset")

    if has_any_export and (not cluster_exported) and export_attempted > 0 and export_succeeded == 0:
        raise RuntimeError(f"All requested local deliverable exports failed: {'; '.join(export_errors)}")
    if export_errors:
        if cluster_exported:
            raise RuntimeError(f"Incomplete deliverable export (cluster + local): {'; '.join(export_errors)}")
        raise RuntimeError(
            f"Incomplete local deliverable export ({export_succeeded}/{export_attempted} succeeded): "
            f"{'; '.join(export_errors)}"
        )
    if exported_model_formats and (text_georef.get("crs") is not None or shifted_georef.get("crs") is not None):
        try:
            write_model_georef_sidecar(
                output_dir,
                project_name,
                text_georef or shifted_georef,
                exported_formats=exported_model_formats,
                shifted_georef=shifted_georef,
            )
        except Exception as exc_sidecar:
            print(f"  [Model Georef] [WARNING] Could not write georef sidecar: {exc_sidecar}", flush=True)

    if build_errors:
        raise RuntimeError(f"Requested deliverable build stage(s) failed: {'; '.join(build_errors)}")

    if doc_dirty or not os.path.isfile(psx_out):
        chunk = _save_stage_checkpoint(psx_out)
        print(f"  [7/7] [EXPORT] Saved Metashape Pro Native Project: {psx_out}", flush=True)
    else:
        print(f"  [7/7] [EXPORT] Reusing unchanged Metashape Pro Native Project: {psx_out}", flush=True)

    # Clean up obsolete building_reconstruction.psx and its .files directory if present
    if legacy_psx != psx_out:
        legacy_files_dir = get_psx_files_dir(legacy_psx)
        if os.path.isdir(legacy_files_dir):
            try:
                shutil.rmtree(legacy_files_dir, ignore_errors=True)
            except Exception:
                pass
        if os.path.exists(legacy_psx):
            try:
                os.remove(legacy_psx)
            except Exception:
                pass

    # Explicitly release Metashape document before scratch synchronization to unlink all open Win32 file handles
    if doc is not None:
        try:
            doc.clear()
        except Exception:
            pass
        doc = None
        chunk = None
        _set_pipeline_resource("doc", None)
        import gc

        gc.collect()

    # Synchronize staged project and deliverables from local NVMe scratch to central share BEFORE declaring completion
    if local_staging_dir:
        _set_pipeline_resource("sync_needed", False)
        try:
            atexit.unregister(_sync_staging_to_central_share)
        except Exception:
            pass
        sync_ok = _sync_staging_to_central_share(replace_fresh_project=not resume, is_atexit=False)
        if not sync_ok:
            raise RuntimeError(
                f"[Local Scratch Staging] Failed to synchronize staged deliverables from '{local_staging_dir}' "
                f"to central share '{target_network_output}'."
            )
    elif initial_stub_chunk_id is not None:
        reconciled, old_cid, new_cid = reconcile_staged_psx_chunk_id(
            output_dir, "", project_name, target_chunk_id=initial_stub_chunk_id
        )
        if reconciled:
            print(
                f"  [Direct Storage] Reconciled saved chunk ID {old_cid} -> {new_cid} "
                "to match original .psx stub for cluster worker commit safety.",
                flush=True,
            )

    total_time = (time.time() - t_start) / 60.0
    print(f"\n[SUCCESS] Entire pipeline finished in {total_time:.2f} minutes!", flush=True)
    emit_ipc_event(IPC_COMPLETE)

    if survey_physics and pro_plan:
        print_pro_engineering_report(survey_physics, pro_plan, usgs_stats=usgs_stats)


def build_arg_parser() -> argparse.ArgumentParser:
    """Build and return the comprehensive command-line argument parser for AutoMetashape."""
    parser = argparse.ArgumentParser(
        description="AutoMetashape: Autonomous High-Precision Photogrammetry Pipeline (Survey Profiling, Point Cloud, Mesh & Orthomosaic)"
    )
    parser.add_argument(
        "--images",
        "--photos-dir",
        "--source-share",
        "--data-root",
        dest="images",
        required=True,
        help="Input directory or Data Source shared folder (SSD #1) containing raw images (scanned recursively)",
    )
    parser.add_argument(
        "--output",
        "--result-share",
        "--result-root",
        dest="output",
        default=None,
        help="Output directory or Result shared folder (SSD #2) for .psx and 3D assets (default: <images_dir>/<project_name>)",
    )
    parser.add_argument(
        "--project-name",
        default=None,
        help="Base name for the project file, 3D model, textures, point cloud, and reports (default: folder name of the project)",
    )
    parser.add_argument(
        "--profile",
        action="store_true",
        help="Profile dataset telemetry, print inferred optimal parameters, and exit without reconstructing",
    )
    parser.add_argument(
        "--auto", action="store_true", help="Automatically profile dataset and infer optimal parameters (default mode)"
    )
    parser.add_argument(
        "--preset",
        choices=["pro", "custom", "building"],
        default="pro",
        help="Reconstruction preset: 'pro' (default: Production Geomatics Standard with gentle tie-point filtering, 2M Arbitrary 3D Mesh, 16-page 8K texture atlas, Orthomosaic & DEM) or 'custom' (manual configuration)",
    )
    # Granular Workflow Steps (Metashape Process Stages)
    parser.add_argument(
        "--align-photos",
        dest="align_photos",
        action="store_true",
        default=True,
        help="Execute camera matching and alignment (default: True)",
    )
    parser.add_argument(
        "--no-align-photos", dest="align_photos", action="store_false", help="Skip camera matching and alignment"
    )
    parser.add_argument(
        "--build-depth-maps",
        dest="build_depth_maps",
        action="store_true",
        default=True,
        help="Execute GPU MVS dense depth maps calculation (default: True)",
    )
    parser.add_argument(
        "--no-build-depth-maps",
        dest="build_depth_maps",
        action="store_false",
        help="Skip GPU MVS dense depth maps calculation",
    )
    parser.add_argument(
        "--build-mesh",
        dest="build_mesh",
        action="store_true",
        default=True,
        help="Execute arbitrary 3D surface mesh reconstruction (default: True)",
    )
    parser.add_argument(
        "--no-build-mesh", dest="build_mesh", action="store_false", help="Skip arbitrary 3D surface mesh reconstruction"
    )
    parser.add_argument(
        "--build-texture",
        dest="build_texture",
        action="store_true",
        default=True,
        help="Execute multi-page 8K texture atlas baking (default: True)",
    )
    parser.add_argument(
        "--no-build-texture", dest="build_texture", action="store_false", help="Skip multi-page 8K texture atlas baking"
    )
    parser.add_argument(
        "--pro", action="store_true", default=False, help="Execute the Pro Photogrammetry & Geomatics Engine"
    )
    parser.add_argument(
        "--ground-cell-size",
        type=float,
        default=None,
        help="Cell size in meters for slope-adaptive ground point classification",
    )
    parser.add_argument(
        "--ground-max-angle",
        type=float,
        default=None,
        help="Max terrain slope angle in degrees for ground point classification",
    )
    parser.add_argument(
        "--ground-max-distance", type=float, default=None, help="Max distance in meters for ground point classification"
    )
    parser.add_argument(
        "--align-quality",
        choices=["highest", "high", "medium", "low", "lowest"],
        default="high",
        help="Image alignment accuracy/quality (default: high)",
    )
    parser.add_argument("--keypoint-limit", type=int, default=50000, help="Max keypoints per image (default: 50000)")
    parser.add_argument(
        "--keypoint-limit-per-mpx", type=int, default=2000, help="Max keypoints per megapixel (default: 2000)"
    )
    parser.add_argument("--tiepoint-limit", type=int, default=40000, help="Max tiepoints per image (default: 40000)")
    parser.add_argument(
        "--reference-preselection-mode",
        dest="reference_preselection_mode",
        choices=["estimated", "source", "sequential"],
        default="estimated",
        help="Reference preselection mode for photo matching: 'estimated' (default: robust for multi-drone/oblique flights), 'source' (raw EXIF GPS), or 'sequential'",
    )
    parser.add_argument(
        "--depth-quality",
        choices=["ultra", "high", "medium", "low", "lowest"],
        default="high",
        help="Depth map quality (default: high)",
    )
    parser.add_argument(
        "--depth-filtering",
        choices=["mild", "moderate", "aggressive"],
        default=None,
        help="Depth map filtering mode (default: inferred or moderate)",
    )
    parser.add_argument(
        "--faces", type=int, default=None, help="Target polygon face count (default: 2,000,000 in 'pro' preset)"
    )
    parser.add_argument(
        "--guided-matching",
        dest="guided_matching",
        action="store_true",
        default=True,
        help="Enable guided image matching (default: True, finds additional tie points on high-resolution imagery)",
    )
    parser.add_argument(
        "--no-guided-matching",
        dest="guided_matching",
        action="store_false",
        help="Disable guided image matching",
    )
    parser.add_argument(
        "--no-filter-stationary",
        "--no-filter-stationary-points",
        dest="filter_stationary_points",
        action="store_false",
        default=True,
        help="Disable stationary tie point exclusion (default: stationary points are excluded)",
    )
    parser.add_argument(
        "--adaptive-fitting",
        dest="adaptive_fitting",
        action="store_true",
        default=False,
        help="Enable adaptive camera model fitting (default: disabled to prevent k4 radial distortion blowup)",
    )
    parser.add_argument(
        "--no-adaptive-fitting",
        dest="adaptive_fitting",
        action="store_false",
        help="Disable adaptive camera model fitting (default)",
    )
    parser.add_argument(
        "--alignment-hygiene",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Enable pre-alignment GPS sanitization, TakeoffZ0 barometer normalization, and "
            "tie-graph rogue-island quarantine (default: True)"
        ),
    )
    parser.add_argument(
        "--icp-bridge",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Enable zero-neural CPU Open3D Sim(3) ICP bridging for disconnected overlapping "
            "flight islands with Pre-MVS Quality Gate (default: True)"
        ),
    )
    parser.add_argument(
        "--filter-tiepoints",
        dest="filter_tiepoints",
        action="store_true",
        default=True,
        help="Enable gentle gradual selection tie-point filtering and camera re-optimization (default: enabled)",
    )
    parser.add_argument(
        "--no-filter-tiepoints",
        dest="filter_tiepoints",
        action="store_false",
        help="Disable gentle gradual selection tie-point filtering (keeps all aligned tie points intact)",
    )
    parser.add_argument(
        "--rolling-shutter",
        dest="rolling_shutter",
        action="store_true",
        default=None,
        help="Force enable CMOS rolling shutter compensation",
    )
    parser.add_argument(
        "--no-rolling-shutter",
        dest="rolling_shutter",
        action="store_false",
        help="Disable CMOS rolling shutter compensation",
    )
    parser.add_argument(
        "--close-holes",
        dest="close_holes",
        action="store_true",
        default=None,
        help="Enable mesh hole closing (bridges voids up to level 30)",
    )
    parser.add_argument(
        "--no-close-holes",
        dest="close_holes",
        action="store_false",
        help="Disable mesh hole closing (default: disabled to prevent planar webbing artifacts)",
    )
    parser.add_argument(
        "--texture-pages",
        type=int,
        default=None,
        help="Number of 8K texture atlas pages (default: 16 in 'pro' preset, or custom specified)",
    )
    parser.add_argument(
        "--no-fill-holes",
        dest="fill_holes",
        action="store_false",
        default=True,
        help="Disable texture hole filling (default: enabled)",
    )
    parser.add_argument(
        "--no-ghosting-filter",
        dest="ghosting_filter",
        action="store_false",
        default=True,
        help="Disable ghosting filter in texture blending (default: enabled)",
    )
    parser.add_argument(
        "--rebake-texture",
        action="store_true",
        default=False,
        help="Force re-baking texture atlas even if one already exists in checkpoint",
    )
    parser.add_argument(
        "--crop-method",
        choices=["gps-square", "structure", "manual", "none"],
        default=None,
        help="Bounding box crop method: 'gps-square', 'structure', 'manual', or 'none' (default: inferred)",
    )
    parser.add_argument(
        "--no-crop-structure", dest="no_crop", action="store_true", help="Disable automatic bounding box crop"
    )
    parser.add_argument(
        "--crop-padding",
        type=float,
        default=0.05,
        help="Safety margin padding factor around bounding box (default: 0.05 / 5%%)",
    )
    parser.add_argument(
        "--min-quality",
        type=float,
        default=0.5,
        help="Minimum image sharpness quality threshold (default: 0.5; photos below this are disabled to prevent alignment blur)",
    )
    parser.add_argument(
        "--no-quality-filter",
        dest="disable_quality_filter",
        action="store_true",
        help="Disable automatic blurry image quality estimation and filtering",
    )
    parser.add_argument(
        "--pause-after-crop",
        action="store_true",
        help="Pause after alignment and crop for manual bounding box adjustment in GUI",
    )
    parser.add_argument(
        "--no-crop",
        dest="no_crop",
        action="store_true",
        help="Disable bounding box cropping (reconstruct full uncropped scene)",
    )
    # 3D Model Export Options (Default: False · Metashape project only)
    parser.add_argument(
        "--export-glb", dest="export_glb", action="store_true", default=False, help="Export binary glTF 3D model (.glb)"
    )
    parser.add_argument("--no-export-glb", dest="export_glb", action="store_false", help="Disable binary GLB export")
    parser.add_argument(
        "--export-obj",
        dest="export_obj",
        action="store_true",
        default=False,
        help="Export Wavefront OBJ model + texture atlas (.obj)",
    )
    parser.add_argument("--no-export-obj", dest="export_obj", action="store_false", help="Disable Wavefront OBJ export")
    parser.add_argument(
        "--texture-format",
        choices=["png", "tiff", "tif", "jpg", "jpeg"],
        default="png",
        help="Format for exported texture atlas files (default: png)",
    )
    # Point Cloud Options (Disabled by default in 'pro' preset; opt-in via --build-point-cloud)
    parser.add_argument(
        "--build-point-cloud",
        dest="build_point_cloud",
        action="store_true",
        default=None,
        help="Generate dense point cloud from depth maps (default: False in 'pro' preset)",
    )
    parser.add_argument(
        "--no-point-cloud",
        "--no-build-point-cloud",
        dest="build_point_cloud",
        action="store_false",
        help="Disable dense point cloud generation",
    )
    parser.add_argument(
        "--export-point-cloud",
        dest="export_point_cloud",
        action="store_true",
        default=False,
        help="Export dense point cloud file (default: False)",
    )
    parser.add_argument(
        "--no-export-point-cloud",
        dest="export_point_cloud",
        action="store_false",
        help="Disable dense point cloud export",
    )
    parser.add_argument(
        "--point-cloud-format",
        choices=["laz", "las", "ply", "e57", "xyz"],
        default="laz",
        help="Format for exported dense point cloud (default: laz)",
    )
    parser.add_argument(
        "--classify-ground",
        action="store_true",
        default=None,
        help="Classify ground vs non-ground points in dense point cloud",
    )
    parser.add_argument(
        "--classify-points",
        action="store_true",
        default=False,
        help="Perform multiclass AI semantic point cloud classification",
    )
    parser.add_argument(
        "--points-spacing",
        type=float,
        default=0.02,
        help="Uniform dense point cloud sampling spacing in meters (default: 0.02)",
    )
    parser.add_argument(
        "--filter-point-confidence", type=int, default=None, help="Filter points with confidence below threshold"
    )
    # DEM / Elevation Options
    parser.add_argument(
        "--build-dem",
        action="store_true",
        default=None,
        help="Build Digital Elevation Model (DEM/DSM) (default: False)",
    )
    parser.add_argument(
        "--no-dem",
        "--no-build-dem",
        dest="build_dem",
        action="store_false",
        help="Disable DEM building and export",
    )
    parser.add_argument(
        "--export-dem",
        dest="export_dem",
        action="store_true",
        default=False,
        help="Export GeoTIFF Digital Elevation Model (dem.tif)",
    )
    parser.add_argument(
        "--no-export-dem",
        dest="export_dem",
        action="store_false",
        help="Disable GeoTIFF Digital Elevation Model export",
    )
    # Orthomosaic Options
    parser.add_argument(
        "--ortho",
        "--build-orthomosaic",
        dest="build_orthomosaic",
        action="store_true",
        default=None,
        help="Build orthomosaic from reconstructed mesh and save in project (default: True in 'pro' preset)",
    )
    parser.add_argument(
        "--no-ortho",
        "--no-build-orthomosaic",
        dest="build_orthomosaic",
        action="store_false",
        help="Disable orthomosaic building",
    )
    parser.add_argument(
        "--export-ortho",
        dest="export_ortho",
        action="store_true",
        default=False,
        help="Export GeoTIFF True Orthomosaic (orthomosaic.tif)",
    )
    parser.add_argument(
        "--no-export-ortho",
        dest="export_ortho",
        action="store_false",
        help="Disable GeoTIFF True Orthomosaic file export",
    )
    parser.add_argument(
        "--ortho-resolution",
        type=float,
        default=None,
        help="Orthomosaic pixel size in meters (default: auto from GSD / 0.05m; 0 = native GSD)",
    )
    parser.add_argument(
        "--no-ortho-cull-faces",
        dest="ortho_cull_faces",
        action="store_false",
        default=True,
        help="Disable back-face culling during orthomosaic projection (default: culling enabled)",
    )
    # Quality Report Options
    parser.add_argument(
        "--export-report",
        dest="export_report",
        action="store_true",
        default=False,
        help="Export official Metashape PDF calibration & quality report (default: False)",
    )
    parser.add_argument(
        "--no-report",
        "--no-export-report",
        dest="export_report",
        action="store_false",
        help="Disable PDF quality report export",
    )
    parser.add_argument("--report-title", default=None, help="Custom title for PDF quality report")
    # Extended Metashape Functions: Targets, GCPs, Colors, Tiled Model, Contours & Delighting
    parser.add_argument(
        "--detect-markers", action="store_true", default=False, help="Detect coded target markers or AprilTags"
    )
    parser.add_argument(
        "--target-type",
        choices=[
            "circular12",
            "circular14",
            "circular16",
            "circular20",
            "cross",
            "apriltag16h5",
            "apriltag25h9",
            "apriltag36h11",
        ],
        default="circular12",
        help="Coded target type (default: circular12)",
    )
    parser.add_argument(
        "--marker-tolerance", type=int, default=50, help="Marker detector tolerance 0-100 (default: 50)"
    )
    parser.add_argument(
        "--import-reference", default=None, help="Path to ground control points (GCP) reference CSV/TXT file"
    )
    parser.add_argument(
        "--photo-layout",
        choices=["auto", "flat", "multiplane"],
        default="auto",
        help="Camera sensor layout for addPhotos (default: auto)",
    )
    parser.add_argument(
        "--reference-columns",
        default="",
        help="Explicit Metashape importReference column format string (e.g. 'nxyz')",
    )
    parser.add_argument(
        "--reference-delimiter",
        default="",
        help="Delimiter for CSV/TXT reference import (default: auto-detect)",
    )
    parser.add_argument(
        "--reference-skip-rows",
        type=int,
        default=0,
        help="Header rows to skip when importing CSV/TXT reference (default: 0/auto)",
    )
    parser.add_argument(
        "--reference-crs",
        default="",
        help="Coordinate system string for reference file (e.g. 'EPSG::4326')",
    )
    parser.add_argument(
        "--create-markers",
        action="store_true",
        default=False,
        help="Allow importReference to create missing marker instances",
    )
    parser.add_argument(
        "--source-rel",
        default="",
        help="Relative source photo path for dual-share worker resolution",
    )
    parser.add_argument(
        "--calibrate-colors",
        action="store_true",
        default=False,
        help="Perform radiometric color & white balance calibration",
    )
    parser.add_argument(
        "--surface-type",
        choices=["arbitrary", "heightfield"],
        default="arbitrary",
        help="Mesh surface type (default: arbitrary)",
    )
    parser.add_argument(
        "--smooth-mesh", action="store_true", default=False, help="Apply Laplacian smoothing to surface mesh"
    )
    parser.add_argument(
        "--smooth-strength", type=float, default=3.0, help="Laplacian smoothing strength (default: 3.0)"
    )
    parser.add_argument("--decimate-mesh", type=int, default=None, help="Decimate mesh to target face count")
    parser.add_argument(
        "--remove-lighting",
        action="store_true",
        default=False,
        help="Remove shadows and ambient lighting from texture (delighting)",
    )
    parser.add_argument(
        "--delighting-color-mode", action="store_true", default=False, help="Enable multi-color delighting mode"
    )
    parser.add_argument(
        "--build-tiled-model", action="store_true", default=False, help="Build hierarchical 3D tiled model (LOD)"
    )
    parser.add_argument(
        "--tiled-model-format",
        choices=["cesium", "tls", "slpk", "osgb"],
        default="cesium",
        help="Format for 3D tiled model (default: cesium)",
    )
    parser.add_argument("--tile-size", type=int, default=256, help="Tile size in pixels (default: 256)")
    parser.add_argument(
        "--build-contours", action="store_true", default=False, help="Generate topographic contour lines from DEM"
    )
    parser.add_argument(
        "--contour-interval", type=float, default=1.0, help="Contour elevation interval in meters (default: 1.0)"
    )
    parser.add_argument(
        "--contours-format",
        choices=["shp", "dxf", "geojson", "kml"],
        default="shp",
        help="Format for topographic contours (default: shp)",
    )
    parser.add_argument(
        "--export-fbx", action="store_true", default=False, help="Export 3D model in Autodesk FBX format"
    )
    parser.add_argument(
        "--export-ply", action="store_true", default=False, help="Export 3D model in Stanford PLY format"
    )
    parser.add_argument(
        "--export-dxf", action="store_true", default=False, help="Export 3D model in AutoCAD DXF format"
    )
    parser.add_argument(
        "--export-tie-points", action="store_true", default=False, help="Export sparse tie points in PLY format"
    )
    # Distributed Network Processing Cluster Options
    parser.add_argument(
        "--network-enable",
        action="store_true",
        default=False,
        help="Enable distributed network processing across worker nodes",
    )
    parser.add_argument(
        "--network-host", default="127.0.0.1", help="Metashape server hostname or IP address (default: 127.0.0.1)"
    )
    parser.add_argument("--network-port", type=int, default=5840, help="Metashape server port (default: 5840)")
    parser.add_argument(
        "--network-independent-workers",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Lock each cluster project to 1 dedicated independent worker executing exclusively via "
            "the offline monolithic local NVMe scratch process (worker_limit=1, default: True). "
            "Pass --no-network-independent-workers for legacy centralized stage-by-stage distribution."
        ),
    )
    parser.add_argument(
        "--local-scratch-staging",
        "--stage-local",
        dest="local_scratch_staging",
        action="store_true",
        default=True,
        help=(
            "Stage intermediate project files on local fast NVMe scratch volume "
            "and sync deliverables to central share upon completion (default: True)"
        ),
    )
    parser.add_argument(
        "--no-local-scratch-staging",
        "--no-stage-local",
        dest="local_scratch_staging",
        action="store_false",
        help="Disable local NVMe scratch staging and process directly on the network share",
    )
    parser.add_argument(
        "--scratch-dir",
        "--tmp",
        dest="scratch_dir",
        type=str,
        default="",
        help="Custom local NVMe scratch directory for staging",
    )
    parser.add_argument(
        "--min-scratch-free-gb",
        dest="min_scratch_free_gb",
        type=float,
        default=100.0,
        help=(
            "Minimum free disk space threshold (GB) required on local drive "
            "before engaging local staging (default: 100.0)"
        ),
    )
    parser.add_argument(
        "--network-path", default="", help="Shared network root directory (UNC path, e.g. \\\\SERVER\\RealityScan)"
    )
    # Multi-chunk options
    parser.add_argument(
        "--multi-chunk",
        choices=["auto", "force", "disable"],
        default="disable",
        help="Multi-chunk alignment mode: 'disable' (default: load all images into a single unified chunk for global bundle adjustment), 'auto' (create independent chunks for each image subfolder/flight and register them), or 'force'",
    )
    parser.add_argument(
        "--chunk-align-method",
        choices=["camera", "point"],
        default="camera",
        help="Chunk alignment method for multi-chunk mode: 'camera' (method=2, Camera/GPS-based, robust against symmetric structure inversion) or 'point' (method=0, Point-based RANSAC ICP) (default: camera)",
    )
    parser.add_argument(
        "--status-file",
        default=None,
        help="Path to JSON file for real-time IPC stage and progress reporting across cluster nodes",
    )
    parser.add_argument(
        "--exclude-folders",
        default="",
        help="Comma-separated case-insensitive subfolder exclusion patterns (e.g. 'backup,raw_rejected')",
    )
    parser.add_argument(
        "--resume",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Resume reconstruction from existing project checkpoint if available (default: True). Use --no-resume to force a fresh restart from scratch.",
    )
    parser.add_argument(
        "--no-reexec",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    return parser
