# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Worker-side stage runners for centralized multi-worker cluster batches.

Executes pre-alignment ingest/hygiene, post-alignment tie-graph hygiene / Open3D ICP bridging /
USGS 4-pass gradual selection / auto-crop, and final sidecar completion inside Metashape Worker
``RunScript`` tasks while preserving 100% parity with monolithic independent execution.
"""

from __future__ import annotations

import math
import os
import sys
from typing import Any

from autometashape.cluster.config import get_default_config_path, load_cluster_config
from autometashape.cluster.dual_share import is_unc_path, normalize_share_path
from autometashape.cluster.hardware import compute_discrete_gpu_mask
from autometashape.cluster.staging import reconcile_staged_psx_chunk_id
from autometashape.core.alignment_hygiene import (
    classify_and_quarantine_islands,
    find_unaligned_overlapping_groups,
    normalize_flight_takeoff_z0,
    optimize_cameras_no_k4,
    sanitize_camera_gps,
    zero_unstable_lens_params,
)
from autometashape.core.crs_utils import write_model_georef_sidecar
from autometashape.core.filtering import (
    auto_crop_camera_gps_square,
    auto_crop_to_main_structure,
    filter_image_quality,
    filter_tie_points,
)
from autometashape.core.icp_bridge import bridge_disconnected_islands
from autometashape.core.telemetry import discover_image_subfolder_groups
from autometashape.ipc.protocol import IPC_COMPLETE, emit_ipc_event, emit_ipc_stage, set_active_status_file

try:
    import Metashape
except ImportError:
    Metashape = None


def _is_rel_posix_subpath(rel_path: str) -> bool:
    """Return True if ``rel_path`` is a safe relative POSIX path (never UNC, rooted, or drive-qualified)."""
    val = (rel_path or "").strip().replace("\\", "/")
    if not val or val.startswith("/") or (len(val) >= 2 and val[1] == ":"):
        return False
    return ".." not in val.split("/")


def _derive_root_from_doc_path(doc_path: str, rel_psx: str) -> str:
    """Derive the active worker's cluster root by stripping ``rel_psx`` from open ``doc.path``."""
    raw_doc = (doc_path or "").strip()
    clean_rel = (rel_psx or "").strip().replace("\\", "/").lstrip("/")
    if not raw_doc or not _is_rel_posix_subpath(clean_rel):
        return ""
    dp_posix = raw_doc.replace("\\", "/")
    suffix = "/" + clean_rel
    matched = (
        dp_posix.lower().endswith(suffix.lower())
        if sys.platform == "win32" or dp_posix.startswith("//")
        else dp_posix.endswith(suffix)
    )
    if not matched:
        return ""
    prefix = dp_posix[: -len(suffix)]
    if not prefix:
        return "/" if dp_posix.startswith("/") and not dp_posix.startswith("//") else ""
    if os.name != "nt" and prefix.startswith("//"):
        return prefix.rstrip("/")
    return os.path.normpath(prefix)


def _get_worker_network_root(network_path: str = "", rel_psx: str = "") -> str:
    """Resolve the active worker's cluster shared storage root without stale Registry hijacking."""
    raw_net = network_path.strip() if isinstance(network_path, str) else ""
    raw_np = ""
    raw_doc_path = ""
    if Metashape is not None:
        app = getattr(Metashape, "app", None)
        doc = getattr(app, "document", None) if app is not None else None
        raw_doc = getattr(doc, "path", "") if doc is not None else ""
        if isinstance(raw_doc, str) and raw_doc.strip():
            raw_doc_path = raw_doc.strip()
        settings = getattr(app, "settings", None) if app is not None else None
        cand_np = getattr(settings, "network_path", "") if settings is not None else ""
        if isinstance(cand_np, str) and cand_np.strip():
            raw_np = cand_np.strip()

    # 1. Live open doc.path stripped of rel_psx reflects metashape --worker --root accurately
    derived = _derive_root_from_doc_path(raw_doc_path, rel_psx)
    if derived:
        return derived

    # 2. Explicit supervisor env var (exported by launch_worker.py from worker_config.json)
    env_root = os.environ.get("AUTOMETASHAPE_WORKER_ROOT", "").strip()
    if env_root and os.path.isdir(env_root):
        return os.path.normpath(env_root)

    # 3. Reachable settings.network_path, then reachable coordinator payload network_path
    if raw_np and os.path.isdir(raw_np):
        return os.path.normpath(raw_np)
    if raw_net and os.path.isdir(raw_net):
        return os.path.normpath(raw_net)

    # 4. Offline/mocked unit test fallback when paths do not exist on disk
    if raw_net:
        return os.path.normpath(raw_net)
    if raw_np:
        return os.path.normpath(raw_np)
    return ""


def _resolve_under_worker_root(rel_path: str, fallback_abs: str, worker_root: str) -> str:
    """Resolve a cluster-relative path against ``worker_root`` with fallback to ``fallback_abs``."""
    if worker_root and _is_rel_posix_subpath(rel_path):
        parts = [p for p in rel_path.strip().replace("\\", "/").split("/") if p]
        return os.path.normpath(os.path.join(worker_root, *parts))
    if fallback_abs and fallback_abs.strip():
        return os.path.normpath(fallback_abs.strip())
    return ""


def _resolve_shared_images_dir(
    images_dir: str,
    rel_images: str = "",
    network_path: str = "",
    source_rel: str = "",
    rel_psx: str = "",
) -> str:
    """Resolve raw image folder on shared network storage so every centralized worker reads valid paths.

    Centralized mode shares a single ``.psx`` across all workers, so worker-local drives
    (e.g. ``D:\\LocalRaw`` from ``AUTOMETASHAPE_SOURCE_ROOT``) must never be substituted for
    shared image paths.
    """
    if images_dir and images_dir.strip() and is_unc_path(images_dir):
        cand_unc = os.path.normpath(images_dir.strip().replace("/", "\\"))
        if os.path.isdir(cand_unc):
            return cand_unc

    worker_root = _get_worker_network_root(network_path, rel_psx=rel_psx)
    if worker_root and _is_rel_posix_subpath(rel_images):
        cand_net = os.path.normpath(os.path.join(worker_root, *rel_images.strip("/").split("/")))
        if os.path.isdir(cand_net):
            return cand_net

    if _is_rel_posix_subpath(source_rel):
        src_candidates: list[str] = []
        env_src_root = (os.environ.get("AUTOMETASHAPE_SOURCE_ROOT") or "").strip()
        if env_src_root and is_unc_path(env_src_root):
            src_candidates.append(env_src_root)
        try:
            wcfg_p = get_default_config_path("worker_config.json", for_write=False)
            if wcfg_p and os.path.isfile(wcfg_p):
                wcfg = load_cluster_config(wcfg_p)
                cfg_src = str(wcfg.get("source_root", "") if isinstance(wcfg, dict) else "").strip()
                if cfg_src and is_unc_path(cfg_src):
                    src_candidates.append(cfg_src)
        except Exception:
            pass
        rel_parts = [p for p in source_rel.strip().replace("\\", "/").split("/") if p]
        for sroot in src_candidates:
            cand_src = os.path.normpath(os.path.join(normalize_share_path(sroot), *rel_parts))
            if os.path.isdir(cand_src):
                return cand_src

    if images_dir and images_dir.strip():
        cand_abs = os.path.normpath(images_dir.strip())
        if os.path.isdir(cand_abs):
            return cand_abs

    raise FileNotFoundError(
        f"Centralized worker cannot access shared image directory (images_dir={images_dir!r}, "
        f"rel_images={rel_images!r}, worker_root={worker_root!r})."
    )


def _select_chunk_by_key(doc: Any, target_chunk_key: int = 0) -> Any:
    """Select the live chunk matching ``target_chunk_key``, falling back safely."""
    chunks = list(getattr(doc, "chunks", None) or [])
    for ch in chunks:
        if getattr(ch, "key", None) == target_chunk_key:
            doc.chunk = ch
            return ch
    if getattr(doc, "chunk", None) is not None:
        return doc.chunk
    if chunks:
        doc.chunk = chunks[0]
        return chunks[0]
    return doc.addChunk()


def _resolve_centralized_psx_and_doc(
    rel_psx: str = "",
    network_path: str = "",
    target_chunk_key: int = 0,
) -> tuple[Any, Any, str]:
    """Resolve the active Metashape Document, target chunk, and physical ``.psx`` path."""
    if Metashape is None:
        raise RuntimeError("Metashape Python module is unavailable inside centralized stage runner.")

    app = getattr(Metashape, "app", None)
    doc = getattr(app, "document", None) if app is not None else None
    worker_root = _get_worker_network_root(network_path, rel_psx=rel_psx)
    psx_abs = ""
    raw_doc_path = getattr(doc, "path", "") if doc is not None else ""
    if isinstance(raw_doc_path, str) and raw_doc_path.strip():
        psx_abs = os.path.normpath(raw_doc_path.strip())
    elif rel_psx:
        psx_abs = _resolve_under_worker_root(rel_psx, rel_psx, worker_root)

    if doc is None:
        doc = Metashape.Document()
    if (not isinstance(raw_doc_path, str) or not raw_doc_path.strip()) and psx_abs and os.path.isfile(psx_abs):
        try:
            doc.open(psx_abs, read_only=False, ignore_lock=True)
        except TypeError:
            doc.open(psx_abs)

    try:
        doc.read_only = False
    except Exception:
        pass

    chunk = _select_chunk_by_key(doc, target_chunk_key)
    return doc, chunk, psx_abs


def _save_doc_clean(doc: Any, psx_abs: str = "") -> None:
    """Persist centralized document changes to disk for downstream cluster workers."""
    try:
        doc.read_only = False
    except Exception:
        pass
    doc_path = getattr(doc, "path", "")
    if isinstance(doc_path, str) and doc_path.strip():
        doc.save()
    elif psx_abs:
        doc.save(psx_abs)
    else:
        doc.save()


def _ensure_worker_discrete_gpu() -> None:
    """Self-heal poisoned GPU bitmasks (0 or 0xFFFFFFFF) before worker GPU/ICP tasks."""
    if Metashape is None or not hasattr(Metashape, "app"):
        return
    if (os.environ.get("AUTOMETASHAPE_EXPLICIT_GPU_MASK") or "").strip():
        return
    if not hasattr(Metashape.app, "enumGPUDevices"):
        return
    gpus = list(Metashape.app.enumGPUDevices() or [])
    discrete_mask, _selected = compute_discrete_gpu_mask(gpus)
    if discrete_mask > 0:
        cur_mask = getattr(Metashape.app, "gpu_mask", None)
        if cur_mask in (0, 0xFFFFFFFF, -1, None):
            try:
                Metashape.app.gpu_mask = discrete_mask
            except Exception:
                pass


def _reconcile_chunk_key_inplace(
    doc: Any,
    chunk: Any,
    psx_abs: str,
    target_chunk_key: int,
) -> Any:
    """Re-index single ICP-merged chunk back to ``target_chunk_key`` and persist once."""
    chunks = list(getattr(doc, "chunks", None) or [])
    stray_icp = [c for c in chunks if c is not chunk and str(getattr(c, "label", "") or "").startswith("_ICP_")]
    if stray_icp and hasattr(doc, "remove"):
        try:
            doc.remove(stray_icp)
            chunks = list(getattr(doc, "chunks", None) or [])
        except Exception:
            pass

    if len(chunks) > 1:
        raise RuntimeError(f"Expected single chunk after centralized post-align, found {len(chunks)} chunks.")

    cur_key = getattr(chunk, "key", None)
    if cur_key is None or cur_key == target_chunk_key or not psx_abs or not str(psx_abs).strip() or len(chunks) != 1:
        _save_doc_clean(doc, psx_abs)
        return chunk

    _save_doc_clean(doc, psx_abs)
    # Never call doc.clear() inside a network RunScript: clearing clears the bound worker files_path
    # and causes Metashape Worker's epilogue to crash with "Error: Empty files path".

    ok, _old_id, _new_id = reconcile_staged_psx_chunk_id(
        local_stage_dir=os.path.dirname(psx_abs),
        target_network_dir="",
        project_name=os.path.splitext(os.path.basename(psx_abs))[0],
        target_chunk_id=str(target_chunk_key),
    )
    if not ok:
        raise RuntimeError(f"Failed to reconcile merged chunk key {cur_key} -> {target_chunk_key} in '{psx_abs}'.")

    try:
        doc.open(psx_abs, read_only=False, ignore_lock=True)
    except TypeError:
        doc.open(psx_abs)
    try:
        doc.read_only = False
    except Exception:
        pass
    return _select_chunk_by_key(doc, target_chunk_key)


def _resolve_status_path(
    status_file: str,
    rel_status: str,
    network_path: str,
    psx_abs: str,
    rel_psx: str = "",
) -> str:
    """Resolve active ``_autometashape_status.json`` path on shared storage."""
    worker_root = _get_worker_network_root(network_path, rel_psx=rel_psx)
    resolved = _resolve_under_worker_root(rel_status, status_file, worker_root)
    if resolved:
        return resolved
    if psx_abs:
        return os.path.join(os.path.dirname(psx_abs), "_autometashape_status.json")
    return ""


def run_centralized_ingest_stage(
    images_dir: str,
    rel_images: str = "",
    rel_psx: str = "",
    output_dir: str = "",
    rel_output: str = "",
    network_path: str = "",
    status_file: str = "",
    rel_status: str = "",
    target_chunk_key: int = 0,
    exclude_folders: str = "",
    min_quality: float = 0.5,
    disable_quality_filter: bool = False,
    defer_quality_filter: bool = False,
    rolling_shutter: bool = True,
    rolling_shutter_explicit: bool = False,
    alignment_hygiene: bool = True,
    source_rel: str = "",
    crs: str = "",
    photo_layout: str = "auto",
    detect_markers: bool = False,
    target_type: str = "circular12",
    marker_tolerance: int = 50,
    import_reference: str = "",
    rel_reference: str = "",
    reference_columns: str = "",
    reference_delimiter: str = "",
    reference_skip_rows: int = 0,
    reference_crs: str = "",
    create_markers: bool = False,
    **_extra: Any,
) -> dict[str, Any]:
    """Centralized Stage 0: ingest, deduplicate, quality-filter, and hygiene-normalize on shared storage."""
    from autometashape.core.pipeline import _apply_rolling_shutter_to_chunk, _set_chunk_meta

    doc, chunk, psx_abs = _resolve_centralized_psx_and_doc(rel_psx, network_path, target_chunk_key)
    worker_root = _get_worker_network_root(network_path, rel_psx=rel_psx)
    eff_output_dir = _resolve_under_worker_root(rel_output, output_dir, worker_root)
    eff_images_dir = _resolve_shared_images_dir(
        images_dir=images_dir,
        rel_images=rel_images,
        network_path=network_path,
        source_rel=source_rel,
        rel_psx=rel_psx,
    )
    eff_status = _resolve_status_path(status_file, rel_status, network_path, psx_abs, rel_psx=rel_psx)
    if eff_status:
        set_active_status_file(eff_status)
    try:
        emit_ipc_stage("ingest", f"Ingesting shared survey photos: {eff_images_dir}", progress=5.0)
        groups = (
            discover_image_subfolder_groups(
                eff_images_dir,
                output_dir=eff_output_dir or None,
                exclude_folders=exclude_folders,
            )
            if exclude_folders
            else discover_image_subfolder_groups(
                eff_images_dir,
                output_dir=eff_output_dir or None,
            )
        )
        all_imgs = sorted(img for imgs in groups.values() for img in imgs)
        if not all_imgs:
            raise ValueError(f"No supported survey images found under: {eff_images_dir}")

        existing_cams = list(getattr(chunk, "cameras", None) or [])
        if existing_cams and not any(getattr(c, "transform", None) for c in existing_cams):
            chunk.remove(existing_cams)

        if not getattr(chunk, "cameras", None):
            lay_str = str(photo_layout or "auto").strip().lower()
            img_layout_cls = getattr(Metashape, "ImageLayout", None) if Metashape is not None else None
            lay_enum = None
            if img_layout_cls is not None and lay_str != "auto":
                if lay_str == "flat":
                    lay_enum = getattr(img_layout_cls, "FlatLayout", None)
                elif lay_str == "multiplane":
                    lay_enum = getattr(img_layout_cls, "MultiplaneLayout", None)
            if lay_enum is not None:
                try:
                    chunk.addPhotos(all_imgs, layout=lay_enum)
                except TypeError:
                    chunk.addPhotos(all_imgs)
            else:
                chunk.addPhotos(all_imgs)

        if crs and str(crs).strip() and hasattr(Metashape, "CoordinateSystem"):
            try:
                chunk.crs = Metashape.CoordinateSystem(str(crs).strip())
            except Exception as exc_crs:
                print(f"  [Ingest] [WARNING] Invalid chunk CRS '{crs}': {exc_crs}", flush=True)

        if (not defer_quality_filter) and (not disable_quality_filter) and float(min_quality or 0.0) > 0.0:
            filter_image_quality(chunk, min_quality=float(min_quality))

        _apply_rolling_shutter_to_chunk(
            chunk,
            bool(rolling_shutter),
            explicit_override=bool(rolling_shutter_explicit),
            chunk_label=getattr(chunk, "label", ""),
        )

        anchor_z0 = None
        if alignment_hygiene:
            sanitize_camera_gps(chunk)
            z0_res = normalize_flight_takeoff_z0(chunk)
            raw_z0 = z0_res.get("anchor_z0") if isinstance(z0_res, dict) else None
            if raw_z0 is not None and math.isfinite(float(raw_z0)):
                anchor_z0 = float(raw_z0)
                _set_chunk_meta(chunk, "_autometashape_takeoff_anchor_z0", f"{anchor_z0:.6f}")

        if detect_markers:
            from autometashape.cluster.orchestrator import TARGET_TYPE_MAP

            tt_enum = TARGET_TYPE_MAP.get(
                str(target_type or "circular12").lower(),
                getattr(getattr(Metashape, "TargetType", None), "CircularTarget12bit", None),
            )
            try:
                chunk.detectMarkers(target_type=tt_enum, tolerance=int(marker_tolerance or 50))
            except Exception as exc_mk:
                print(f"  [Ingest] [WARNING] Target marker detection issue: {exc_mk}", flush=True)

        eff_ref = ""
        if import_reference or rel_reference:
            cand_ref = _resolve_under_worker_root(rel_reference, import_reference, worker_root)
            if cand_ref and os.path.isfile(cand_ref):
                eff_ref = cand_ref
            elif import_reference and os.path.isfile(import_reference):
                eff_ref = os.path.normpath(import_reference)
        if eff_ref:
            from autometashape.core.pipeline import _import_reference_safely

            try:
                _import_reference_safely(
                    chunk,
                    eff_ref,
                    columns=reference_columns,
                    delimiter=reference_delimiter,
                    skip_rows=int(reference_skip_rows or 0),
                    crs_str=reference_crs,
                    create_markers=bool(create_markers),
                )
                chunk.updateTransform()
            except ValueError:
                raise
            except Exception as exc_ref:
                print(f"  [Ingest] [WARNING] Reference import issue: {exc_ref}", flush=True)

        _set_chunk_meta(chunk, "_autometashape_alignment_finalized", "0")
        _set_chunk_meta(chunk, "_autometashape_ingest_finalized", "1")
        _save_doc_clean(doc, psx_abs)
        return {
            "photos": len(all_imgs),
            "cameras": len(getattr(chunk, "cameras", None) or []),
            "anchor_z0": anchor_z0,
        }
    finally:
        set_active_status_file(None)


def run_centralized_quality_filter_stage(
    rel_psx: str = "",
    network_path: str = "",
    status_file: str = "",
    rel_status: str = "",
    target_chunk_key: int = 0,
    min_quality: float = 0.5,
    **_extra: Any,
) -> dict[str, Any]:
    """Centralized quality cutoff stage running after native distributed ``AnalyzeImages``."""
    doc, chunk, psx_abs = _resolve_centralized_psx_and_doc(rel_psx, network_path, target_chunk_key)
    eff_status = _resolve_status_path(status_file, rel_status, network_path, psx_abs)
    if eff_status:
        set_active_status_file(eff_status)
    try:
        disabled = 0
        if float(min_quality or 0.0) > 0.0:
            emit_ipc_stage("ingest", f"Applying sharpness cutoff (Quality >= {float(min_quality):.2f})", progress=8.0)
            disabled = filter_image_quality(chunk, min_quality=float(min_quality), skip_analyze=True)
            _save_doc_clean(doc, psx_abs)
        return {"disabled": disabled}
    finally:
        set_active_status_file(None)


def run_centralized_point_cloud_filter_stage(
    rel_psx: str = "",
    network_path: str = "",
    status_file: str = "",
    rel_status: str = "",
    target_chunk_key: int = 0,
    min_confidence: int = 2,
    **_extra: Any,
) -> dict[str, Any]:
    """Centralized dense point-cloud confidence pruning stage."""
    from autometashape.core.pipeline import _set_chunk_meta

    doc, chunk, psx_abs = _resolve_centralized_psx_and_doc(rel_psx, network_path, target_chunk_key)
    eff_status = _resolve_status_path(status_file, rel_status, network_path, psx_abs)
    if eff_status:
        set_active_status_file(eff_status)
    try:
        pc = getattr(chunk, "point_cloud", None)
        thr = int(min_confidence or 0)
        filtered = False
        if pc is not None and thr > 0:
            emit_ipc_stage("point_cloud", f"Pruning low-confidence dense points (< {thr})")
            if hasattr(chunk, "cleanPointCloud") and hasattr(getattr(Metashape, "PointCloud", None), "Criterion"):
                chunk.cleanPointCloud(criterion=Metashape.PointCloud.Criterion.Confidence, threshold=thr)
                filtered = True
            elif hasattr(pc, "setConfidenceFilter") and hasattr(pc, "removePoints"):
                try:
                    pc.setConfidenceFilter(0, max(0, thr - 1))
                    pt_cls = getattr(Metashape, "PointClass", None)
                    all_classes = (
                        list(pt_cls.values.values())
                        if pt_cls is not None and hasattr(pt_cls, "values")
                        else list(range(128))
                    )
                    pc.removePoints(all_classes)
                    filtered = True
                finally:
                    if hasattr(pc, "resetFilters"):
                        try:
                            pc.resetFilters()
                        except Exception:
                            pass
            if filtered:
                _set_chunk_meta(chunk, "_autometashape_done_pc_conf", "1")
                _save_doc_clean(doc, psx_abs)
        return {"filtered": filtered, "min_confidence": thr}
    finally:
        set_active_status_file(None)


def run_centralized_post_align_stage(
    images_dir: str = "",
    rel_images: str = "",
    rel_psx: str = "",
    output_dir: str = "",
    rel_output: str = "",
    network_path: str = "",
    status_file: str = "",
    rel_status: str = "",
    target_chunk_key: int = 0,
    align_downscale: int = 1,
    keypoint_limit: int = 50000,
    keypoint_limit_per_mpx: int = 2000,
    tiepoint_limit: int = 40000,
    filter_stationary_points: bool = True,
    guided_matching: bool = True,
    adaptive_fitting: bool = False,
    rolling_shutter: bool = True,
    rolling_shutter_explicit: bool = False,
    alignment_hygiene: bool = True,
    icp_bridge: bool = True,
    filter_tiepoints: bool = True,
    crop_method: str = "gps-square",
    crop_padding: float = 0.05,
    source_rel: str = "",
    **_extra: Any,
) -> dict[str, Any]:
    """Centralized post-alignment Stage 3/4: quarantine, Open3D ICP bridge, gradual selection, and crop."""
    from autometashape.core.pipeline import _apply_rolling_shutter_to_chunk, _get_chunk_meta, _set_chunk_meta

    _ensure_worker_discrete_gpu()
    doc, chunk, psx_abs = _resolve_centralized_psx_and_doc(rel_psx, network_path, target_chunk_key)
    worker_root = _get_worker_network_root(network_path, rel_psx=rel_psx)
    eff_output_dir = _resolve_under_worker_root(rel_output, output_dir, worker_root)
    eff_status = _resolve_status_path(status_file, rel_status, network_path, psx_abs, rel_psx=rel_psx)
    if eff_status:
        set_active_status_file(eff_status)
    try:
        emit_ipc_stage("align", "Post-Alignment Hygiene, ICP Bridge, Gradual Selection & Auto-Crop", progress=25.0)
        cams = list(getattr(chunk, "cameras", None) or [])
        all_chunks = list(getattr(doc, "chunks", None) or [])
        if (
            _get_chunk_meta(chunk, "_autometashape_alignment_finalized") == "1"
            and len(all_chunks) == 1
            and getattr(chunk, "key", None) == target_chunk_key
        ):
            aligned_ok = sum(1 for c in cams if getattr(c, "transform", None) and getattr(c, "enabled", True))
            print(
                f"  [Post-Align] Chunk {target_chunk_key} already finalized cleanly "
                f"({aligned_ok}/{len(cams)} cameras); skipping duplicate run idempotently.",
                flush=True,
            )
            return {"aligned": aligned_ok, "chunk_key": target_chunk_key, "skipped": True}

        aligned_count = sum(1 for c in cams if getattr(c, "transform", None) and getattr(c, "enabled", True))
        enabled_count = sum(1 for c in cams if getattr(c, "enabled", True))
        if aligned_count < 2:
            raise RuntimeError(
                f"Camera alignment failed: only {aligned_count}/{enabled_count} active cameras aligned (< 2 required)."
            )

        _apply_rolling_shutter_to_chunk(
            chunk,
            bool(rolling_shutter),
            explicit_override=bool(rolling_shutter_explicit),
            chunk_label=getattr(chunk, "label", ""),
        )
        if not adaptive_fitting:
            zero_unstable_lens_params(chunk)

        raw_z0 = _get_chunk_meta(chunk, "_autometashape_takeoff_anchor_z0")
        anchor_z0: float | None = None
        if raw_z0:
            try:
                parsed_z0 = float(raw_z0)
                if math.isfinite(parsed_z0):
                    anchor_z0 = parsed_z0
            except (TypeError, ValueError):
                anchor_z0 = None

        if alignment_hygiene:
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
                eff_images_dir = images_dir
                try:
                    eff_images_dir = _resolve_shared_images_dir(
                        images_dir=images_dir,
                        rel_images=rel_images,
                        network_path=network_path,
                        source_rel=source_rel,
                        rel_psx=rel_psx,
                    )
                except Exception:
                    pass
                chunk, icp_stats = bridge_disconnected_islands(
                    doc=doc,
                    chunk=chunk,
                    audit_result=audit_res,
                    unaligned_groups=unaligned_groups,
                    anchor_z0=anchor_z0,
                    network_path=worker_root or network_path,
                    images_dir=eff_images_dir,
                    output_dir=eff_output_dir or output_dir,
                    psx_out=psx_abs,
                    align_downscale=int(align_downscale),
                    rolling_shutter=bool(rolling_shutter),
                    filter_stationary_points=bool(filter_stationary_points),
                    guided_matching=bool(guided_matching),
                    keypoint_limit=int(keypoint_limit),
                    keypoint_limit_per_mpx=int(keypoint_limit_per_mpx),
                    tiepoint_limit=int(tiepoint_limit),
                    run_gradual_selection=bool(filter_tiepoints),
                    adaptive_fitting=bool(adaptive_fitting),
                    save_after_merge=False,
                )
                if filter_tiepoints and (
                    not (icp_stats or {}).get("triggered") or (icp_stats or {}).get("runtime_missing")
                ):
                    filter_tie_points(chunk, adaptive_fitting=bool(adaptive_fitting))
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
                    filter_tie_points(chunk, adaptive_fitting=bool(adaptive_fitting))
                elif quarantined_unbridged > 0:
                    optimize_cameras_no_k4(chunk, tiepoint_covariance=True)
        elif filter_tiepoints:
            filter_tie_points(chunk, adaptive_fitting=bool(adaptive_fitting))

        _set_chunk_meta(chunk, "_autometashape_alignment_finalized", "1")
        if _get_chunk_meta(chunk, "_autometashape_icp_merged_bounds") != "1":
            eff_pad = 0.05 if crop_padding is None else float(crop_padding)
            if crop_method == "gps-square":
                auto_crop_camera_gps_square(chunk, padding=eff_pad)
            elif crop_method == "structure":
                auto_crop_to_main_structure(chunk, padding=eff_pad)

        chunk = _reconcile_chunk_key_inplace(doc, chunk, psx_abs, target_chunk_key)
        return {
            "aligned": sum(
                1 for c in (getattr(chunk, "cameras", None) or []) if getattr(c, "transform", None) and c.enabled
            ),
            "chunk_key": getattr(chunk, "key", target_chunk_key),
        }
    finally:
        set_active_status_file(None)


def run_centralized_finalize_stage(
    status_file: str = "",
    rel_status: str = "",
    network_path: str = "",
    rel_psx: str = "",
    output_dir: str = "",
    rel_output: str = "",
    project_name: str = "",
    model_georef: dict[str, Any] | None = None,
    exported_formats: list[str] | None = None,
    shifted_georef: dict[str, Any] | None = None,
    **_extra: Any,
) -> dict[str, Any]:
    """Centralized terminal RunScript stage: write model georef sidecars and finalize status telemetry."""
    worker_root = _get_worker_network_root(network_path, rel_psx=rel_psx)
    georef_files: list[str] = []
    if (model_georef and model_georef.get("crs_wkt")) or (shifted_georef and shifted_georef.get("crs_wkt")):
        eff_out = _resolve_under_worker_root(rel_output, output_dir, worker_root)
        eff_formats = exported_formats
        if exported_formats is not None and eff_out and project_name:
            fmt_files = {
                "obj": f"{project_name}.obj",
                "glb": f"{project_name}.glb",
                "fbx": f"{project_name}.fbx",
                "ply": f"{project_name}_mesh.ply",
                "dxf": f"{project_name}.dxf",
            }
            existing_fmts = [
                fk
                for fk in exported_formats
                if fk in fmt_files and os.path.isfile(os.path.join(eff_out, fmt_files[fk]))
            ]
            eff_formats = existing_fmts
        if eff_formats is None or len(eff_formats) > 0:
            georef_files = write_model_georef_sidecar(
                eff_out,
                project_name,
                model_georef or shifted_georef or {},
                exported_formats=eff_formats,
                shifted_georef=shifted_georef,
            )
    fallback_psx = _resolve_under_worker_root(rel_psx, "", worker_root) if rel_psx else ""
    eff_status = _resolve_status_path(status_file, rel_status, network_path, fallback_psx, rel_psx=rel_psx)
    if eff_status:
        set_active_status_file(eff_status)
    try:
        emit_ipc_event(IPC_COMPLETE)
        return {"status": "completed", "status_file": eff_status, "georef_files": georef_files}
    finally:
        set_active_status_file(None)
