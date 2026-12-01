# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Cluster queue supervisor, storage headroom watchdog, and deliverable verification gate.

Provides unattended runtime supervision, continuous storage exhaustion defense (Win32 Error 112),
post-reconstruction deliverable verification, and autonomous multi-dataset queue chaining.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import inspect
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    import Metashape
except ImportError:
    Metashape = None

from autometashape.cluster.abort import _is_pid_alive
from autometashape.cluster.dual_share import (
    discover_dual_share_projects,
    extract_path_leaf_name,
    relpath_under,
    validate_dual_share_topology,
)
from autometashape.cluster.hardware import (
    _sanitize_port,
    connect_network_client,
    extract_unc_root,
    find_metashape_path,
    is_healthy_online_worker,
    normalize_rpc_list_response,
    resolve_cluster_server_address,
    split_host_port,
)
from autometashape.cluster.orchestrator import (
    _find_blocking_batch_id,
    _safe_abort_batch,
    build_centralized_cluster_batch_tasks,
    build_monolithic_runscript_task,
    clear_stale_project_lock,
    evaluate_cluster_batch_info,
    materialize_and_build_centralized_batch_tasks,
    safe_create_cluster_batch,
)
from autometashape.cluster.staging import get_optimal_local_scratch_dir
from autometashape.core.verification import verify_project_deliverables
from autometashape.ipc.protocol import configure_utf8_stdio


def _cleanup_completed_job_scratch(scratch_dir: str, project_name: str) -> None:
    """Clean local staging dirs matching ``project_name`` while sparing any live PID's dir."""
    if not scratch_dir or not os.path.isdir(scratch_dir) or not project_name:
        return
    import re as _re

    pid_re = _re.compile(r"_(\d+)_local_stage$", _re.IGNORECASE)
    prefix = f"{project_name}_"
    try:
        for entry in os.listdir(scratch_dir):
            full_p = os.path.join(scratch_dir, entry)
            if not os.path.isdir(full_p):
                continue
            if entry == f"{project_name}_local_stage":
                shutil.rmtree(full_p, ignore_errors=True)
                continue
            if entry.startswith(prefix) and entry.lower().endswith("_local_stage"):
                m = pid_re.search(entry)
                if m and _is_pid_alive(int(m.group(1))):
                    continue
                shutil.rmtree(full_p, ignore_errors=True)
    except Exception:
        pass


def check_storage_headroom(target_path: str, min_headroom_gb: float = 50.0) -> Tuple[bool, float]:
    """Inspects available disk storage headroom on the given filesystem volume.

    Args:
        target_path: File or directory path to inspect.
        min_headroom_gb: Minimum free space required in Gigabytes.

    Returns:
        Tuple of (has_sufficient_headroom: bool, free_gb: float).
    """
    try:
        inspect_dir = target_path
        if os.path.isfile(inspect_dir) or not os.path.exists(inspect_dir):
            inspect_dir = os.path.dirname(os.path.abspath(inspect_dir))
        while inspect_dir and not os.path.exists(inspect_dir):
            parent = os.path.dirname(inspect_dir)
            if parent == inspect_dir:
                break
            inspect_dir = parent

        usage = shutil.disk_usage(inspect_dir)
        free_gb = usage.free / (1024.0**3)
        return free_gb >= min_headroom_gb, round(free_gb, 2)
    except Exception:
        # Fail closed: unreachable or unmeasurable storage must NOT falsely pass the Error 112 watchdog
        return False, 0.0


_ASSET_BOOL_KEYS = frozenset(
    (
        "build_point_cloud",
        "build_orthomosaic",
        "build_dem",
        "build_tiled_model",
        "export_obj",
        "export_ortho",
        "export_glb",
        "export_dem",
        "export_point_cloud",
        "export_report",
    )
)


def _derive_default_expected_assets(extra_args: Optional[Dict[str, Any]] = None) -> List[str]:
    """Derive default deliverable verification targets from the job's enabled export flags."""
    extra = extra_args or {}

    def _flag(key: str, default: bool) -> bool:
        val = extra.get(key)
        return default if val is None else bool(val)

    assets: List[str] = []
    if _flag("export_obj", True):
        assets.append("obj")
    if _flag("export_glb", False):
        assets.append("glb")
    if _flag("export_dem", False):
        assets.append("dem")
    if _flag("export_ortho", True):
        assets.append("ortho")
    if _flag("export_point_cloud", False):
        assets.append("point_cloud")
    if _flag("build_tiled_model", False):
        assets.append("tiled_model")
    if _flag("export_report", False):
        assets.append("report")
    return assets if assets else ["psx"]


def _build_asset_export_defaults(
    expected_assets: Optional[List[str]],
    extra_args: Optional[Dict[str, Any]] = None,
    base_build_point_cloud: bool = False,
) -> Dict[str, Any]:
    """Derive default export/build flags matching expected assets and explicit extra_args overrides."""
    extra = extra_args or {}
    if expected_assets is None:
        exp_set = {"obj", "ortho"}
    else:
        exp_set = {str(a).strip().lower() for a in expected_assets if str(a).strip()}

    def _pick(key: str, default: bool) -> bool:
        val = extra.get(key)
        return bool(val) if val is not None else default

    eff_export_obj = _pick("export_obj", "obj" in exp_set)
    eff_export_ortho = _pick("export_ortho", "ortho" in exp_set)
    eff_export_glb = _pick("export_glb", "glb" in exp_set)
    eff_export_dem = _pick("export_dem", "dem" in exp_set)
    eff_export_pc = _pick("export_point_cloud", "point_cloud" in exp_set)
    eff_export_report = _pick("export_report", "report" in exp_set)
    eff_tiled_model = _pick("build_tiled_model", "tiled_model" in exp_set)

    raw_conf = extra.get("filter_point_confidence")
    try:
        conf_active = raw_conf is not None and not isinstance(raw_conf, bool) and int(raw_conf) > 0
    except (TypeError, ValueError):
        conf_active = False

    pc_needed = (
        bool(base_build_point_cloud)
        or eff_export_pc
        or bool(extra.get("classify_ground"))
        or bool(extra.get("classify_points"))
        or conf_active
    )
    dem_needed = eff_export_dem or bool(extra.get("build_contours"))
    ortho_needed = eff_export_ortho

    return {
        "build_point_cloud": _pick("build_point_cloud", pc_needed),
        "build_orthomosaic": _pick("build_orthomosaic", ortho_needed),
        "build_dem": _pick("build_dem", dem_needed),
        "build_tiled_model": eff_tiled_model,
        "export_obj": eff_export_obj,
        "export_ortho": eff_export_ortho,
        "export_glb": eff_export_glb,
        "export_dem": eff_export_dem,
        "export_point_cloud": eff_export_pc,
        "export_report": eff_export_report,
    }


def _build_dispatch_forward_kwargs(
    job: QueueJob,
    target_fn: Any,
    excluded_keys: set[str],
    map_local_scratch: bool = False,
) -> Dict[str, Any]:
    """Filter and normalize ``job.extra_args`` for a cluster task builder signature."""
    sig = inspect.signature(target_fn)
    forward_kwargs: Dict[str, Any] = {
        k: v
        for k, v in job.extra_args.items()
        if k in sig.parameters and k not in excluded_keys and not (k in _ASSET_BOOL_KEYS and v is None)
    }
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    for k, v in _build_asset_export_defaults(job.expected_assets, extra_args=job.extra_args).items():
        if k in sig.parameters or accepts_var_kw:
            raw_val = job.extra_args.get(k)
            forward_kwargs.setdefault(k, bool(raw_val) if raw_val is not None else v)
    if map_local_scratch and "local_scratch_staging" in job.extra_args and "local_scratch" not in forward_kwargs:
        forward_kwargs["local_scratch"] = bool(job.extra_args["local_scratch_staging"])
    if "faces" in job.extra_args and job.extra_args["faces"] is not None and "custom_faces" not in forward_kwargs:
        forward_kwargs["custom_faces"] = job.extra_args["faces"]
    if job.extra_args.get("no_crop") and "crop_method" not in forward_kwargs:
        forward_kwargs["crop_method"] = "none"
    if job.preset in ("pro", "building"):
        forward_kwargs.setdefault("custom_faces", None)
        forward_kwargs.setdefault("texture_pages", None)
        forward_kwargs.setdefault("crop_method", None)
        forward_kwargs.setdefault("depth_filtering", None)
    return forward_kwargs


class QueueJob:
    """Represents a discrete reconstruction dataset job in the supervisor queue."""

    def __init__(
        self,
        images_dir: str,
        output_dir: Optional[str] = None,
        project_name: Optional[str] = None,
        preset: str = "pro",
        expected_assets: Optional[List[str]] = None,
        extra_args: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.images_dir = os.path.abspath(images_dir)
        self.project_name = (project_name or "").strip() or extract_path_leaf_name(self.images_dir)
        self.output_dir = (
            os.path.abspath(output_dir) if output_dir else os.path.join(self.images_dir, self.project_name)
        )
        self.preset = preset
        self.extra_args = extra_args or {}
        self.expected_assets = (
            list(expected_assets) if expected_assets is not None else _derive_default_expected_assets(self.extra_args)
        )
        self.status: str = "PENDING"
        self.verification_report: Optional[Dict[str, Any]] = None
        self.error_message: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "images_dir": self.images_dir,
            "output_dir": self.output_dir,
            "project_name": self.project_name,
            "preset": self.preset,
            "expected_assets": self.expected_assets,
            "status": self.status,
            "verification_report": self.verification_report,
            "error_message": self.error_message,
        }


class ClusterSupervisor:
    """Unattended cluster queue supervisor, watchdog, and deliverable verification manager."""

    def __init__(
        self,
        min_headroom_gb: float = 50.0,
        stop_on_failure: bool = False,
        scratch_dir: Optional[str] = None,
        concurrent: bool = False,
    ) -> None:
        self.min_headroom_gb = min_headroom_gb
        self.stop_on_failure = stop_on_failure
        # Defer coordinator scratch probing in remote concurrent mode so we don't touch local drives needlessly
        self._scratch_dir = scratch_dir
        self._scratch_lock = threading.Lock()
        self.concurrent = concurrent
        self.queue: List[QueueJob] = []

    @property
    def scratch_dir(self) -> str:
        """Lazily resolve local scratch directory on first access (thread-safe)."""
        if not self._scratch_dir:
            with self._scratch_lock:
                if not self._scratch_dir:
                    self._scratch_dir = get_optimal_local_scratch_dir(use_cache=True)
        return self._scratch_dir

    @scratch_dir.setter
    def scratch_dir(self, value: Optional[str]) -> None:
        self._scratch_dir = value

    def add_job(
        self,
        images_dir: str,
        output_dir: Optional[str] = None,
        project_name: Optional[str] = None,
        preset: str = "pro",
        expected_assets: Optional[List[str]] = None,
        extra_args: Optional[Dict[str, Any]] = None,
    ) -> QueueJob:
        """Enqueues a photogrammetry dataset reconstruction job."""
        job = QueueJob(
            images_dir=images_dir,
            output_dir=output_dir,
            project_name=project_name,
            preset=preset,
            expected_assets=expected_assets,
            extra_args=extra_args,
        )
        self.queue.append(job)
        return job

    def run_queue(
        self,
        execute_fn: Optional[Any] = None,
        concurrent: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Processes all queued dataset jobs sequentially with storage watchdogs and verification gates.

        Args:
            execute_fn: Optional callable(job: QueueJob) -> None to execute reconstruction.
                        If None, imports and delegates to autometashape.core.pipeline.run_reconstruction.
            concurrent: Optional bool to override instance-level self.concurrent mode.
                        If True, delegates to self.run_concurrent_queue(execute_fn=execute_fn).

        Returns:
            Summary dictionary with execution statistics and per-job verification reports.
        """
        is_concurrent = self.concurrent if concurrent is None else concurrent
        if is_concurrent:
            return self.run_concurrent_queue(execute_fn=execute_fn)

        print("=========================================================================")
        print("  AUTOMETASHAPE: AUTONOMOUS CLUSTER SUPERVISOR & QUEUE MANAGER")
        print(f"  Queued Datasets     : {len(self.queue)}")
        print(f"  Headroom Threshold  : {self.min_headroom_gb:.1f} GB")
        print(f"  Local Scratch Volume: {self.scratch_dir}")
        print("=========================================================================", flush=True)

        results: List[Dict[str, Any]] = []

        for idx, job in enumerate(self.queue, 1):
            print(f"\n[{idx}/{len(self.queue)}] Supervising Dataset: {job.project_name}")
            print(f"  * Photos Source: {job.images_dir}")
            print(f"  * Output Target: {job.output_dir}", flush=True)

            # 1. Pre-Flight Storage Headroom Watchdog
            has_headroom, free_gb = check_storage_headroom(job.output_dir, self.min_headroom_gb)
            if not has_headroom:
                err = (
                    f"Storage exhaustion hazard (Win32 Error 112 defense): "
                    f"Volume has only {free_gb:.1f} GB free (threshold: {self.min_headroom_gb:.1f} GB). "
                    f"Pausing job to prevent data corruption."
                )
                print(f"  [STORAGE ALERT] {err}", file=sys.stderr, flush=True)
                job.status = "PAUSED_LOW_DISK"
                job.error_message = err
                results.append(job.to_dict())
                if self.stop_on_failure:
                    print("  [SUPERVISOR] Stopping queue execution as stop_on_failure=True.", flush=True)
                    break
                continue

            # 2. Execute Reconstruction Pipeline
            job.status = "RUNNING"
            t_start = time.time()
            try:
                # Auto-detect network_path from UNC path if not provided
                if job.extra_args.get("network_enable") and not job.extra_args.get("network_path"):
                    detected_unc = extract_unc_root(job.output_dir or "") or extract_unc_root(job.images_dir or "")
                    if detected_unc:
                        job.extra_args["network_path"] = detected_unc
                        print(
                            f"  [Cluster Supervisor] Auto-detected cluster storage root from UNC: {detected_unc}",
                            flush=True,
                        )

                if execute_fn is not None:
                    execute_fn(job)
                else:
                    from autometashape.core.pipeline import run_reconstruction

                    sig_params = inspect.signature(run_reconstruction).parameters
                    reserved_keys = {
                        "images_dir",
                        "output_dir",
                        "project_name",
                        "preset",
                        "local_scratch_staging",
                        "scratch_dir",
                    }
                    is_net = bool(job.extra_args.get("network_enable"))
                    forward_kwargs = {
                        k: v
                        for k, v in job.extra_args.items()
                        if k in sig_params and k not in reserved_keys and not (k in _ASSET_BOOL_KEYS and v is None)
                    }
                    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
                    for k, v in _build_asset_export_defaults(job.expected_assets, extra_args=job.extra_args).items():
                        if (k in sig_params or accepts_var_kw) and k not in reserved_keys:
                            raw_val = job.extra_args.get(k)
                            forward_kwargs.setdefault(k, bool(raw_val) if raw_val is not None else v)
                    use_local_scratch = bool(
                        job.extra_args.get(
                            "local_scratch_staging",
                            job.extra_args.get("local_scratch", True),
                        )
                    )
                    if not is_net:
                        # Local sequential execution does not use Metashape Network Processing;
                        # omitting network_path/source_share ensures local execution stays isolated.
                        forward_kwargs.pop("network_path", None)
                        forward_kwargs.pop("source_share", None)
                        eff_scratch_dir = self.scratch_dir
                    else:
                        # Never inject the coordinator's local drive path into remote cluster worker tasks
                        eff_scratch_dir = job.extra_args.get("scratch_dir")

                    run_reconstruction(
                        images_dir=job.images_dir,
                        output_dir=job.output_dir,
                        project_name=job.project_name,
                        preset=job.preset,
                        local_scratch_staging=use_local_scratch,
                        scratch_dir=eff_scratch_dir,
                        **forward_kwargs,
                    )
            except Exception as exc:
                err_msg = f"Reconstruction pipeline crashed: {exc}"
                print(f"  [PIPELINE ERROR] {err_msg}", file=sys.stderr, flush=True)
                job.status = "FAILED"
                job.error_message = err_msg
                results.append(job.to_dict())
                if self.stop_on_failure:
                    break
                continue

            elapsed_min = (time.time() - t_start) / 60.0

            # 3. Deliverable Quality & Integrity Gate
            print("  [QUALITY GATE] Auditing deliverable integrity...", flush=True)
            report = verify_project_deliverables(
                deliverables_dir=job.output_dir,
                project_name=job.project_name,
                expected_assets=job.expected_assets,
            )
            job.verification_report = report

            if report["status"] == "PASS":
                job.status = "COMPLETED"
                print(f"  [QUALITY GATE] [OK] Deliverables verified successfully ({elapsed_min:.2f} min).", flush=True)
            else:
                job.status = "VERIFICATION_FAILED"
                job.error_message = "; ".join(report["errors"])
                print(
                    f"  [QUALITY GATE] [FAIL] Deliverable verification failed: {job.error_message}",
                    file=sys.stderr,
                    flush=True,
                )

            results.append(job.to_dict())

            # 4. Scratch Staging Cleanup between Queue Items
            if job.status == "COMPLETED" and self.scratch_dir and os.path.isdir(self.scratch_dir):
                _cleanup_completed_job_scratch(self.scratch_dir, job.project_name)

            if job.status != "COMPLETED" and self.stop_on_failure:
                print("  [SUPERVISOR] Halting queue execution due to job failure.", flush=True)
                break

        passed_count = sum(1 for r in results if r["status"] == "COMPLETED")
        print("\n=========================================================================")
        print("  AUTOMETASHAPE: QUEUE SUPERVISION RUN SUMMARY")
        print(
            f"  Total Queued: {len(self.queue)} | Completed & Verified: {passed_count} | Failed/Paused: {len(results) - passed_count}"
        )
        print("=========================================================================", flush=True)

        return {
            "total_jobs": len(self.queue),
            "completed_jobs": passed_count,
            "failed_jobs": len(results) - passed_count,
            "jobs": results,
            "results": results,
        }

    def _run_concurrent_mock_queue(
        self,
        execute_fn: Any,
        max_workers: int = 8,
    ) -> Dict[str, Any]:
        """Executes queued jobs concurrently via thread pool with pre-flight watchdogs and verification gates."""
        print("=========================================================================")
        print("  AUTOMETASHAPE: CONCURRENT MULTI-PROJECT MOCK QUEUE DISPATCH")
        print(f"  Queued Datasets     : {len(self.queue)}")
        print(f"  Headroom Threshold  : {self.min_headroom_gb:.1f} GB")
        print(f"  Max Concurrent Slots: {max_workers}")
        print("=========================================================================", flush=True)

        results: List[Dict[str, Any]] = []
        eligible_jobs: List[QueueJob] = []

        # Phase 1: Pre-flight Storage Headroom Watchdog
        for job in self.queue:
            has_headroom, free_gb = check_storage_headroom(job.output_dir, self.min_headroom_gb)
            if not has_headroom:
                err = (
                    f"Storage exhaustion hazard (Win32 Error 112 defense): "
                    f"Volume has only {free_gb:.1f} GB free (threshold: {self.min_headroom_gb:.1f} GB). "
                    f"Pausing job to prevent data corruption."
                )
                print(f"  [STORAGE ALERT] [{job.project_name}] {err}", file=sys.stderr, flush=True)
                job.status = "PAUSED_LOW_DISK"
                job.error_message = err
                results.append(job.to_dict())
                if self.stop_on_failure:
                    print("  [SUPERVISOR] Stopping queue dispatch as stop_on_failure=True.", flush=True)
                    break
            else:
                eligible_jobs.append(job)

        completed_job_ids: set[int] = set()
        if eligible_jobs and not (self.stop_on_failure and any(j.status == "PAUSED_LOW_DISK" for j in self.queue)):

            def _worker_wrapper(job: QueueJob) -> QueueJob:
                job.status = "RUNNING"
                t_start = time.time()
                try:
                    execute_fn(job)
                except Exception as exc:
                    job.status = "FAILED"
                    job.error_message = f"Execution failed: {exc}"
                    return job

                elapsed_min = (time.time() - t_start) / 60.0
                report = verify_project_deliverables(
                    deliverables_dir=job.output_dir,
                    project_name=job.project_name,
                    expected_assets=job.expected_assets,
                )
                job.verification_report = report
                if report["status"] == "PASS":
                    job.status = "COMPLETED"
                    print(
                        f"  [QUALITY GATE] [OK] [{job.project_name}] Deliverables verified "
                        f"successfully ({elapsed_min:.2f} min).",
                        flush=True,
                    )
                else:
                    job.status = "VERIFICATION_FAILED"
                    job.error_message = "; ".join(report.get("errors", []))
                    print(
                        f"  [QUALITY GATE] [FAIL] [{job.project_name}] Deliverable verification failed: "
                        f"{job.error_message}",
                        file=sys.stderr,
                        flush=True,
                    )

                if job.status == "COMPLETED" and self.scratch_dir and os.path.isdir(self.scratch_dir):
                    _cleanup_completed_job_scratch(self.scratch_dir, job.project_name)

                return job

            pool_size = max(1, min(len(eligible_jobs), max_workers))
            with concurrent.futures.ThreadPoolExecutor(max_workers=pool_size) as executor:
                future_to_job = {executor.submit(_worker_wrapper, job): job for job in eligible_jobs}
                for future in concurrent.futures.as_completed(future_to_job):
                    res_job = future.result()
                    completed_job_ids.add(id(res_job))
                    results.append(res_job.to_dict())
                    if res_job.status != "COMPLETED" and self.stop_on_failure:
                        print(
                            "  [SUPERVISOR] Halting queue execution due to job failure (stop_on_failure=True).",
                            flush=True,
                        )
                        executor.shutdown(wait=False, cancel_futures=True)
                        break

        # Collect any unexecuted pending jobs (by object identity so duplicate names aren't dropped)
        for job in self.queue:
            if id(job) not in completed_job_ids and job.status == "PENDING":
                results.append(job.to_dict())

        passed_count = sum(1 for r in results if r["status"] == "COMPLETED")
        print("\n=========================================================================")
        print("  AUTOMETASHAPE: CONCURRENT QUEUE RUN SUMMARY")
        print(
            f"  Total Queued: {len(self.queue)} | Completed & Verified: {passed_count} | "
            f"Failed/Paused: {len(results) - passed_count}"
        )
        print("=========================================================================", flush=True)

        return {
            "total_jobs": len(self.queue),
            "completed_jobs": passed_count,
            "failed_jobs": len(results) - passed_count,
            "jobs": results,
            "results": results,
        }

    def run_concurrent_queue(
        self,
        execute_fn: Optional[Any] = None,
        poll_interval: float = 2.0,
    ) -> Dict[str, Any]:
        """Dispatches all independent project jobs concurrently to the cluster and supervises in parallel.

        Args:
            execute_fn: Optional callable(job: QueueJob) -> None for testing or mock execution.
                        If provided, delegates to _run_concurrent_mock_queue using thread pools.
            poll_interval: Frequency in seconds to poll cluster server batch status and sidecar telemetry.

        Returns:
            Summary dictionary with execution statistics and per-job verification reports.
        """
        if execute_fn is not None:
            return self._run_concurrent_mock_queue(execute_fn)

        if Metashape is None:
            raise RuntimeError("Metashape module is not available for real cluster execution.")

        net_client = Metashape.NetworkClient()
        first_job_extra = self.queue[0].extra_args if self.queue else {}
        raw_host = str(first_job_extra.get("network_host") or "127.0.0.1")
        default_port = _sanitize_port(first_job_extra.get("network_port"), 5840)
        display_endpoint = resolve_cluster_server_address(cli_server=raw_host, default_port=default_port)
        net_host, net_port = split_host_port(display_endpoint, default_port)

        try:
            connect_network_client(net_client, net_host, int(net_port))
            print(f"  [Cluster Supervisor] Connected to coordinator at {display_endpoint}", flush=True)
        except Exception as exc:
            raise RuntimeError(f"Failed to connect to cluster coordinator at {display_endpoint}: {exc}") from exc

        try:
            # Respect Operator Authority Gate: never auto-unpause paused workers; report passively if paused
            try:
                w_list = normalize_rpc_list_response(net_client.workerList(), "workers")
                paused_names = [
                    str(w.get("hostname", w.get("worker_id")))
                    for w in w_list
                    if w.get("paused", False) and is_healthy_online_worker(w)
                ]
                if paused_names:
                    print(
                        f"  [Cluster Supervisor] Notice: {len(paused_names)} paused online worker(s) left untouched "
                        f"(Operator Authority Gate): {', '.join(paused_names)}",
                        flush=True,
                    )
            except Exception:
                pass

            active_batches: Dict[int, QueueJob] = {}
            owned_batch_ids: set[int] = set()
            batch_status_files: Dict[int, str] = {}
            completed_results: List[Dict[str, Any]] = []
            completed_job_ids: set[int] = set()

            any_centralized = any(
                bool(j.extra_args.get("centralized")) or (j.extra_args.get("network_independent_workers") is False)
                for j in self.queue
            )
            mode_label = "CENTRALIZED CONCURRENT" if any_centralized else "INDEPENDENT MODE (MODE 2)"
            print("=========================================================================")
            print(f"  AUTOMETASHAPE: CONCURRENT MULTI-PROJECT CLUSTER DISPATCH ({mode_label})")
            print(f"  Total Queued Projects: {len(self.queue)}")
            print(f"  Coordinator Host     : {display_endpoint}")
            print(f"  Headroom Threshold   : {self.min_headroom_gb:.1f} GB")
            print("=========================================================================", flush=True)

            # Phase 1: Rapid Pre-flight & Batch Dispatch
            for job in self.queue:
                has_headroom, free_gb = check_storage_headroom(job.output_dir, self.min_headroom_gb)
                if not has_headroom:
                    err = (
                        f"Storage exhaustion hazard (Win32 Error 112 defense): "
                        f"Volume has only {free_gb:.1f} GB free (threshold: {self.min_headroom_gb:.1f} GB). "
                        f"Pausing job to prevent data corruption."
                    )
                    print(f"  [STORAGE ALERT] [{job.project_name}] {err}", file=sys.stderr, flush=True)
                    job.status = "PAUSED_LOW_DISK"
                    job.error_message = err
                    completed_results.append(job.to_dict())
                    if self.stop_on_failure:
                        print("  [SUPERVISOR] Stopping queue dispatch as stop_on_failure=True.", flush=True)
                        break
                    continue

                try:
                    os.makedirs(job.output_dir, exist_ok=True)
                    psx_path = os.path.join(job.output_dir, f"{job.project_name}.psx")

                    # Never fall back to read-only images_dir UNC root for Metashape --root
                    net_path = job.extra_args.get("network_path") or extract_unc_root(job.output_dir) or ""
                    if net_path:
                        job.extra_args["network_path"] = net_path

                    rel_psx = (
                        relpath_under(psx_path, net_path, case_insensitive=True) if net_path else None
                    ) or psx_path.replace("\\", "/")
                    rel_out_dir = (
                        relpath_under(job.output_dir, net_path, case_insensitive=True) if net_path else None
                    ) or job.output_dir.replace("\\", "/")

                    is_centralized = bool(job.extra_args.get("centralized")) or (
                        job.extra_args.get("network_independent_workers") is False
                    )
                    if is_centralized:
                        if _find_blocking_batch_id(net_client, rel_psx) is None:
                            clear_stale_project_lock(net_path or "", rel_psx)
                        forward_kwargs = _build_dispatch_forward_kwargs(
                            job,
                            build_centralized_cluster_batch_tasks,
                            excluded_keys={
                                "chunk",
                                "images_dir",
                                "output_dir",
                                "project_name",
                                "rel_psx",
                                "network_path",
                                "metashape_mod",
                            },
                            map_local_scratch=False,
                        )
                        net_tasks, _stages, status_file = materialize_and_build_centralized_batch_tasks(
                            psx_path=psx_path,
                            images_dir=job.images_dir,
                            output_dir=job.output_dir,
                            project_name=job.project_name,
                            rel_psx=rel_psx,
                            network_path=net_path,
                            preset=job.preset,
                            metashape_mod=Metashape,
                            **forward_kwargs,
                        )
                        if not net_tasks:
                            print(
                                f"  [OK] [{job.project_name}] Resumed checkpoint already satisfies all stages; "
                                "verifying deliverables...",
                                flush=True,
                            )
                            report = verify_project_deliverables(
                                deliverables_dir=job.output_dir,
                                project_name=job.project_name,
                                expected_assets=job.expected_assets,
                            )
                            job.verification_report = report
                            if report["status"] == "PASS":
                                job.status = "COMPLETED"
                            else:
                                job.status = "VERIFICATION_FAILED"
                                job.error_message = "; ".join(report.get("errors", []))
                            completed_results.append(job.to_dict())
                            completed_job_ids.add(id(job))
                            if job.status != "COMPLETED" and self.stop_on_failure:
                                break
                            continue
                        raw_lim = job.extra_args.get("worker_limit")
                        eff_lim = (
                            int(raw_lim)
                            if (isinstance(raw_lim, int) and not isinstance(raw_lim, bool) and raw_lim > 0)
                            else None
                        )
                        raw_prio = job.extra_args.get("priority")
                        batch_id, was_attached = safe_create_cluster_batch(
                            net_client,
                            rel_psx,
                            net_tasks,
                            worker_limit=eff_lim,
                            force_fresh=bool(job.extra_args.get("force_fresh", False)),
                            priority=raw_prio,
                            shared_root=net_path or "",
                            ticket_project_name=job.project_name,
                            ticket_rel_output_dir=rel_out_dir,
                            allow_hidden_ticket=False,
                        )
                        dispatch_desc = f"centralized, {len(net_tasks)} tasks, worker_limit={eff_lim or 'ALL'}"
                    else:
                        if not os.path.exists(psx_path) and hasattr(Metashape, "Document"):
                            doc = Metashape.Document()
                            try:
                                doc.save(psx_path)
                            finally:
                                if hasattr(doc, "clear"):
                                    try:
                                        doc.clear()
                                    except Exception:
                                        pass
                            if not os.path.isfile(psx_path):
                                raise OSError(f"Pre-flight .psx materialization failed: '{psx_path}' not created")

                        forward_kwargs = _build_dispatch_forward_kwargs(
                            job,
                            build_monolithic_runscript_task,
                            excluded_keys={"network_path"},
                            map_local_scratch=True,
                        )
                        net_task, _rel_script, status_file = build_monolithic_runscript_task(
                            images_dir=job.images_dir,
                            output_dir=job.output_dir,
                            project_name=job.project_name,
                            preset=job.preset,
                            network_path=net_path,
                            **forward_kwargs,
                        )
                        batch_id, was_attached = safe_create_cluster_batch(
                            net_client,
                            rel_psx,
                            [net_task],
                            worker_limit=1,
                            force_fresh=bool(job.extra_args.get("force_fresh", False)),
                            shared_root=net_path or "",
                            ticket_project_name=job.project_name,
                            ticket_rel_output_dir=rel_out_dir,
                        )
                        dispatch_desc = "worker_limit=1"

                    job.status = "RUNNING"
                    active_batches[batch_id] = job
                    if not was_attached:
                        owned_batch_ids.add(batch_id)
                    batch_status_files[batch_id] = status_file
                    attach_str = "attached to existing" if was_attached else "created new"
                    print(
                        f"  [Dispatched] Project '{job.project_name}' -> Batch #{batch_id} "
                        f"({attach_str}, {dispatch_desc})",
                        flush=True,
                    )
                except Exception as exc:
                    err_msg = f"Failed to dispatch cluster batch for {job.project_name}: {exc}"
                    print(f"  [DISPATCH ERROR] {err_msg}", file=sys.stderr, flush=True)
                    job.status = "FAILED"
                    job.error_message = err_msg
                    completed_results.append(job.to_dict())
                    if self.stop_on_failure:
                        break

            # Phase 2: Parallel Telemetry & Verification Supervision Loop
            print(
                "\n[SUPERVISOR] All eligible projects dispatched. Entering parallel supervision loop...\n", flush=True
            )
            last_stage_keys: Dict[int, str] = {}
            last_native_telemetry: Dict[int, Tuple[str, int, Any]] = {}
            consecutive_rpc_errors: Dict[int, int] = {}

            while active_batches:
                time.sleep(poll_interval)
                reconnected_this_tick = False
                for batch_id in list(active_batches.keys()):
                    job = active_batches[batch_id]
                    try:
                        b_info = net_client.batchInfo(batch_id)
                        consecutive_rpc_errors[batch_id] = 0
                    except Exception as e_poll:
                        err_streak = consecutive_rpc_errors.get(batch_id, 0) + 1
                        consecutive_rpc_errors[batch_id] = err_streak
                        print(
                            f"  [Cluster Warning] Failed to poll batch #{batch_id} ({err_streak}/10): {e_poll}",
                            file=sys.stderr,
                            flush=True,
                        )
                        if err_streak in (3, 6, 9) and not reconnected_this_tick:
                            reconnected_this_tick = True
                            try:
                                if hasattr(net_client, "disconnect"):
                                    net_client.disconnect()
                            except Exception:
                                pass
                            try:
                                connect_network_client(net_client, net_host, int(net_port))
                            except Exception:
                                pass
                        if err_streak >= 10:
                            job.status = "FAILED"
                            job.error_message = f"Lost cluster server connection polling batch #{batch_id}: {e_poll}"
                            completed_results.append(job.to_dict())
                            completed_job_ids.add(id(job))
                            del active_batches[batch_id]
                        continue

                    # Check sidecar telemetry
                    st_file = batch_status_files.get(batch_id)
                    if st_file and os.path.exists(st_file):
                        try:
                            with open(st_file, "r", encoding="utf-8") as sf:
                                s_data = json.load(sf)
                            stage_k = s_data.get("stage_key")
                            if stage_k and stage_k != last_stage_keys.get(batch_id):
                                w_node = s_data.get("worker_node", "worker")
                                st_desc = s_data.get("stage_desc", stage_k)
                                print(
                                    f"  [{job.project_name} | Batch #{batch_id}] Stage: {st_desc} ({w_node})",
                                    flush=True,
                                )
                                last_stage_keys[batch_id] = stage_k
                        except Exception:
                            pass

                    # Native cluster task telemetry (progress + assigned worker across multi-task batches)
                    native_tasks = (
                        [t for t in (b_info.get("tasks") or []) if isinstance(t, dict)]
                        if isinstance(b_info, dict)
                        else []
                    )
                    if native_tasks:
                        active_t = next(
                            (
                                t
                                for t in native_tasks
                                if str(t.get("state", "")).lower() in ("running", "inprogress", "submitted")
                            ),
                            native_tasks[-1],
                        )
                        t_name = str(active_t.get("name") or "")
                        t_prog = sum(float(t.get("progress") or 0.0) for t in native_tasks) / len(native_tasks)
                        t_prog_bucket = int(t_prog // 10)
                        t_wid = active_t.get("worker_id")
                        sig_native = (t_name, t_prog_bucket, t_wid)
                        if t_name and sig_native != last_native_telemetry.get(batch_id):
                            wid_note = f", worker={t_wid}" if t_wid is not None else ""
                            print(
                                f"  [{job.project_name} | Batch #{batch_id}] Task: {t_name} ({t_prog:.1f}%{wid_note})",
                                flush=True,
                            )
                            last_native_telemetry[batch_id] = sig_native

                    b_status, b_success, b_err = evaluate_cluster_batch_info(b_info)
                    if b_success:
                        print(
                            f"\n  [{job.project_name} | Batch #{batch_id}] Reconstruction Complete! Running Quality Gate...",
                            flush=True,
                        )
                        report = verify_project_deliverables(
                            deliverables_dir=job.output_dir,
                            project_name=job.project_name,
                            expected_assets=job.expected_assets,
                        )
                        job.verification_report = report
                        if report["status"] == "PASS":
                            job.status = "COMPLETED"
                            print(
                                f"  [QUALITY GATE] [OK] [{job.project_name}] Deliverables verified successfully.",
                                flush=True,
                            )
                        else:
                            job.status = "VERIFICATION_FAILED"
                            job.error_message = "; ".join(report.get("errors", []))
                            print(
                                f"  [QUALITY GATE] [FAIL] [{job.project_name}] Deliverable verification failed: "
                                f"{job.error_message}",
                                file=sys.stderr,
                                flush=True,
                            )

                        completed_results.append(job.to_dict())
                        completed_job_ids.add(id(job))
                        del active_batches[batch_id]

                        if job.status != "COMPLETED" and self.stop_on_failure:
                            print("  [SUPERVISOR] Halting remaining batches due to verification failure.", flush=True)
                            for rem_b_id in list(active_batches.keys()):
                                rem_j = active_batches[rem_b_id]
                                if rem_b_id in owned_batch_ids:
                                    _safe_abort_batch(net_client, rem_b_id, is_paused=True)
                                    rem_j.status = "ABORTED"
                                else:
                                    print(
                                        f"  [SUPERVISOR] Leaving pre-existing attached Batch #{rem_b_id} untouched "
                                        "(Operator Authority Gate).",
                                        flush=True,
                                    )
                                completed_results.append(rem_j.to_dict())
                                completed_job_ids.add(id(rem_j))
                            active_batches.clear()
                            break

                    elif b_status in ("failed", "aborted"):
                        raw_server_state = str(b_info.get("state", "")).lower() if isinstance(b_info, dict) else ""
                        is_b_paused = (
                            bool(isinstance(b_info, dict) and b_info.get("paused")) or raw_server_state == "paused"
                        )
                        if raw_server_state not in ("completed", "finished", "failed", "aborted", "cancelled"):
                            _safe_abort_batch(net_client, batch_id, is_paused=is_b_paused)
                        print(
                            f"\n  [ERROR] [{job.project_name} | Batch #{batch_id}] Batch failed: {b_err}",
                            file=sys.stderr,
                            flush=True,
                        )
                        job.status = "FAILED"
                        job.error_message = b_err
                        completed_results.append(job.to_dict())
                        completed_job_ids.add(id(job))
                        del active_batches[batch_id]

                        if self.stop_on_failure:
                            print(
                                "  [SUPERVISOR] Halting remaining batches due to batch failure (stop_on_failure=True).",
                                flush=True,
                            )
                            for rem_b_id in list(active_batches.keys()):
                                rem_j = active_batches[rem_b_id]
                                if rem_b_id in owned_batch_ids:
                                    _safe_abort_batch(net_client, rem_b_id, is_paused=True)
                                    rem_j.status = "ABORTED"
                                else:
                                    print(
                                        f"  [SUPERVISOR] Leaving pre-existing attached Batch #{rem_b_id} untouched "
                                        "(Operator Authority Gate).",
                                        flush=True,
                                    )
                                completed_results.append(rem_j.to_dict())
                                completed_job_ids.add(id(rem_j))
                            active_batches.clear()
                            break

            # Collect any unexecuted pending jobs by identity (handles duplicate project_names cleanly)
            for job in self.queue:
                if id(job) not in completed_job_ids and job.status == "PENDING":
                    completed_results.append(job.to_dict())

            passed_count = sum(1 for r in completed_results if r["status"] == "COMPLETED")
            print("\n=========================================================================")
            print("  AUTOMETASHAPE: CONCURRENT MULTI-PROJECT RUN SUMMARY")
            print(
                f"  Total Queued: {len(self.queue)} | Completed & Verified: {passed_count} | "
                f"Failed/Paused: {len(completed_results) - passed_count}"
            )
            print("=========================================================================", flush=True)

            return {
                "total_jobs": len(self.queue),
                "completed_jobs": passed_count,
                "failed_jobs": len(completed_results) - passed_count,
                "jobs": completed_results,
                "results": completed_results,
            }
        finally:
            try:
                net_client.disconnect()
            except Exception:
                pass


def discover_dataset_projects(
    scan_dir: str,
    output_root: Optional[str] = None,
    preset: str = "pro",
    expected_assets: Optional[List[str]] = None,
    extra_args: Optional[Dict[str, Any]] = None,
    discovery_depth: int = 1,
    include_all_folders: bool = False,
) -> List[QueueJob]:
    """Recursively scans a root directory to discover discrete survey dataset projects.

    If ``scan_dir`` directly contains survey images (including mixed root + subfolder trees),
    it is queued as a single unified project. Otherwise descends container folders up to
    ``discovery_depth`` (``0`` = recursive leaf descent).
    """
    from autometashape.cluster.dual_share import _dir_contains_images, _dir_has_direct_images

    scan_dir = os.path.abspath(scan_dir)
    if not os.path.isdir(scan_dir):
        raise ValueError(f"Scan directory does not exist or is not a directory: {scan_dir}")
    if discovery_depth < 0:
        raise ValueError(f"discovery_depth must be >= 0 (got {discovery_depth})")

    extra = extra_args or {}
    if _dir_has_direct_images(scan_dir):
        project_name = extract_path_leaf_name(scan_dir)
        out_dir = os.path.join(output_root, project_name) if output_root else os.path.join(scan_dir, project_name)
        return [
            QueueJob(
                images_dir=scan_dir,
                output_dir=out_dir,
                project_name=project_name,
                preset=preset,
                expected_assets=expected_assets,
                extra_args=dict(extra),
            )
        ]

    from autometashape.cluster.staging import _is_contained_dir, _norm_resolved_path, _safe_norm_realpath

    jobs: List[QueueJob] = []
    scan_root_real = _safe_norm_realpath(scan_dir)
    visited_real: set[str] = {scan_root_real}
    excluded_names = {
        "model",
        "models",
        "model_export",
        "model_output",
        "output",
        "outputs",
        "deliverables",
        "result",
        "results",
        "temp",
        "tmp",
        "__pycache__",
    }
    excluded_prefixes = ("output_", "outputs_", "result_", "results_", "temp_", "tmp_")

    def _scan_dir(current_dir: str, depth: int) -> None:
        try:
            entries = sorted(os.listdir(current_dir))
        except Exception as exc:
            if depth == 1:
                raise ValueError(f"Failed to list scan directory '{current_dir}': {exc}") from exc
            return

        cur_dir_real = _safe_norm_realpath(current_dir)
        for entry in entries:
            full_p = os.path.join(current_dir, entry)
            if not os.path.isdir(full_p) or entry.startswith((".", "$")) or os.path.islink(full_p):
                continue
            entry_l = entry.lower()
            if entry_l.endswith(".files"):
                continue
            try:
                real_p = _norm_resolved_path(os.path.realpath(full_p))
            except OSError:
                continue
            expected_p = _norm_resolved_path(os.path.join(cur_dir_real, entry))
            if real_p != expected_p or not _is_contained_dir(scan_root_real, real_p) or real_p in visited_real:
                continue
            if not include_all_folders and (entry_l in excluded_names or entry_l.startswith(excluded_prefixes)):
                continue
            visited_real.add(real_p)

            if _dir_has_direct_images(full_p):
                rel_p = os.path.relpath(full_p, scan_dir)
                out_dir = os.path.join(output_root, rel_p) if output_root else os.path.join(full_p, entry)
                jobs.append(
                    QueueJob(
                        images_dir=full_p,
                        output_dir=out_dir,
                        project_name=entry,
                        preset=preset,
                        expected_assets=expected_assets,
                        extra_args=dict(extra),
                    )
                )
            elif discovery_depth == 0 or depth < discovery_depth:
                _scan_dir(full_p, depth + 1)
            elif _dir_contains_images(full_p, visited_real=visited_real - {real_p}):
                rel_p = os.path.relpath(full_p, scan_dir)
                out_dir = os.path.join(output_root, rel_p) if output_root else os.path.join(full_p, entry)
                jobs.append(
                    QueueJob(
                        images_dir=full_p,
                        output_dir=out_dir,
                        project_name=entry,
                        preset=preset,
                        expected_assets=expected_assets,
                        extra_args=dict(extra),
                    )
                )

    _scan_dir(scan_dir, 1)
    return jobs


def build_arg_parser() -> argparse.ArgumentParser:
    """CLI argument parser for cluster supervisor."""
    parser = argparse.ArgumentParser(
        description="AutoMetashape Autonomous Cluster Queue Supervisor & Deliverable Verification Gate"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--manifest",
        "--queue",
        dest="manifest",
        default=None,
        help="Path to JSON manifest listing datasets to reconstruct sequentially",
    )
    group.add_argument(
        "--scan-dir",
        "--dataset-dir",
        dest="scan_dir",
        default=None,
        help="Root directory containing survey datasets to auto-discover and queue",
    )
    group.add_argument(
        "--source-share",
        "--data-root",
        dest="source_share",
        default=None,
        help="Dual-SSD Data Source shared folder (SSD #1, read-only raw photos; pair with --result-share)",
    )
    parser.add_argument(
        "--output-root",
        default=None,
        help="Root directory where output deliverables folders will be created for auto-discovered datasets",
    )
    parser.add_argument(
        "--discovery-depth",
        type=int,
        default=1,
        help="Folder discovery depth for --scan-dir/--source-share (1=immediate subdirs, 0=recursive leaf dirs)",
    )
    parser.add_argument(
        "--result-share",
        "--result-root",
        dest="result_share",
        default=None,
        help="Dual-SSD Result shared folder (SSD #2, writable .psx + deliverables; also resolves Metashape --root)",
    )
    parser.add_argument(
        "--ortho-resolution",
        type=float,
        default=0.05,
        help="Orthomosaic pixel size in meters (default: 0.05 = 5 cm/px; 0 = native GSD)",
    )
    parser.add_argument(
        "--build-point-cloud",
        dest="build_point_cloud",
        action="store_true",
        default=False,
        help="Enable dense point cloud generation (disabled by default in 'pro' preset)",
    )
    parser.add_argument(
        "--no-point-cloud",
        dest="build_point_cloud",
        action="store_false",
        help="Disable dense point cloud generation",
    )
    parser.add_argument(
        "--preset",
        choices=["pro", "custom", "building"],
        default="pro",
        help="Reconstruction preset for discovered datasets (default: pro)",
    )
    parser.add_argument(
        "--expect",
        nargs="+",
        choices=["obj", "glb", "dem", "ortho", "point_cloud", "report", "psx", "tiled_model"],
        default=None,
        help="List of deliverable asset types that must be present and verified",
    )
    parser.add_argument(
        "--resume",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Resume from existing .psx checkpoints when present (default: True)",
    )
    parser.add_argument(
        "--build-dem",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable (--build-dem) or disable (--no-build-dem) elevation model generation",
    )
    parser.add_argument(
        "--build-tiled-model",
        action="store_true",
        default=False,
        help="Enable hierarchical 3D Tiled Model (LOD) generation",
    )
    parser.add_argument(
        "--tiled-model-format",
        choices=["cesium", "tls", "slpk", "osgb"],
        default="cesium",
        help="3D Tiled Model export format (default: cesium)",
    )
    parser.add_argument(
        "--export-glb",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable (--export-glb) or disable (--no-export-glb) binary GLB export",
    )
    parser.add_argument(
        "--export-obj",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable (--export-obj) or disable (--no-export-obj) Wavefront OBJ export",
    )
    parser.add_argument(
        "--export-dem",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable (--export-dem) or disable (--no-export-dem) GeoTIFF DEM export",
    )
    parser.add_argument(
        "--export-ortho",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable (--export-ortho) or disable (--no-export-ortho) GeoTIFF orthomosaic export",
    )
    parser.add_argument(
        "--export-point-cloud",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable (--export-point-cloud) or disable (--no-export-point-cloud) dense cloud export",
    )
    parser.add_argument(
        "--export-report",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable (--export-report) or disable (--no-export-report) PDF report export",
    )
    parser.add_argument("--crs", type=str, default="", help="Explicit target chunk CRS (e.g. EPSG::32648)")
    parser.add_argument(
        "--detect-markers", action="store_true", default=False, help="Detect coded targets before reference import"
    )
    parser.add_argument("--import-reference", type=str, default="", help="Path to CSV/XML GCP or reference file")
    parser.add_argument(
        "--classify-ground", action="store_true", default=False, help="Classify ground points on dense cloud"
    )
    parser.add_argument(
        "--classify-points", action="store_true", default=False, help="Classify multiclass dense cloud points"
    )
    parser.add_argument("--close-holes", action="store_true", default=False, help="Close planar holes on surface mesh")
    parser.add_argument("--smooth-mesh", action="store_true", default=False, help="Apply Laplacian smoothing to mesh")
    parser.add_argument("--decimate-mesh", type=int, default=None, help="Target decimated polygon face count")
    parser.add_argument(
        "--calibrate-colors", action="store_true", default=False, help="Calibrate camera radiometry/colors"
    )
    parser.add_argument("--remove-lighting", action="store_true", default=False, help="Delight texture atlas")
    parser.add_argument(
        "--build-contours", action="store_true", default=False, help="Build topographic contours from DEM"
    )
    parser.add_argument("--exclude-folders", type=str, default="", help="Comma-separated subfolders to exclude")
    parser.add_argument(
        "--min-headroom-gb",
        type=float,
        default=50.0,
        help="Minimum free disk space (GB) on output volume before pausing (default: 50.0)",
    )
    parser.add_argument(
        "--stop-on-failure",
        action="store_true",
        help="Halt entire queue execution immediately if any dataset fails verification",
    )
    # Concurrency Control Flags
    parser.add_argument(
        "--concurrent",
        "--parallel-dispatch",
        action="store_true",
        dest="concurrent",
        default=None,
        help="Enable concurrent multi-project dispatch across dedicated cluster workers (Mode 2)",
    )
    parser.add_argument(
        "--no-concurrent",
        "--sequential",
        action="store_false",
        dest="concurrent",
        help="Force sequential single-project queue execution (Mode 1)",
    )
    # Distributed Cluster Passthrough Flags
    parser.add_argument(
        "--network-enable",
        action="store_true",
        default=False,
        help="Enable distributed network processing across worker nodes for all queued jobs",
    )
    parser.add_argument(
        "--network-host",
        default="127.0.0.1",
        help="Cluster coordinator server host IP or hostname (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--network-port",
        type=int,
        default=5840,
        help="Cluster coordinator server port (default: 5840)",
    )
    parser.add_argument(
        "--network-independent-workers",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Lock each cluster project to 1 dedicated independent worker executing exclusively via "
            "the offline monolithic local NVMe scratch process (worker_limit=1, default: True). "
            "Pass --no-network-independent-workers for centralized stage-by-stage mode."
        ),
    )
    parser.add_argument(
        "--network-path",
        default="",
        help="Shared network root directory (UNC path, e.g. \\\\SERVER\\SharedMetashape)",
    )
    parser.add_argument(
        "--centralized",
        action="store_true",
        default=False,
        help=(
            "Dispatch multi-worker subdivided centralized cluster batches (enables --network-enable, "
            "disables --network-independent-workers, and dispatches all queued projects concurrently "
            "unless --sequential is specified)"
        ),
    )
    parser.add_argument(
        "--no-reexec",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    return parser


def main() -> int:
    """CLI entry point for supervisor."""
    configure_utf8_stdio()
    parser = build_arg_parser()
    args = parser.parse_args()

    # Plain Python Auto-Delegation into Agisoft Metashape Pro runtime
    if Metashape is None and not getattr(args, "no_reexec", False):
        ms_exe = find_metashape_path()
        if ms_exe and os.path.isfile(ms_exe):
            entry_script = (
                os.path.abspath(sys.argv[0]) if sys.argv and os.path.isfile(sys.argv[0]) else os.path.abspath(__file__)
            )
            cmd = [ms_exe]
            env = os.environ.copy()
            if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
                cmd.extend(["-platform", "offscreen"])
                env.setdefault("QT_QPA_PLATFORM", "offscreen")
            cmd.extend(["-r", entry_script, "--no-reexec"] + sys.argv[1:])
            res = subprocess.run(cmd, env=env)
            return res.returncode
        print(
            "[ERROR] Agisoft Metashape Pro executable not found. Run via 'metashape.exe -r'.",
            file=sys.stderr,
        )
        return 1

    if Metashape is None:
        print(
            "[ERROR] Metashape Python module is unavailable. Run via 'metashape.exe -r'.",
            file=sys.stderr,
        )
        return 1

    if args.centralized:
        args.network_enable = True
        args.network_independent_workers = False

    # Determine concurrency mode:
    # 1. Explicit --concurrent / --parallel-dispatch -> True
    # 2. Explicit --no-concurrent / --sequential -> False
    # 3. Default: True when --centralized or (--network-enable and --network-independent-workers)
    is_concurrent = False
    if args.concurrent is not None:
        is_concurrent = args.concurrent
    elif args.centralized or (args.network_enable and args.network_independent_workers):
        is_concurrent = True

    supervisor = ClusterSupervisor(
        min_headroom_gb=args.min_headroom_gb,
        stop_on_failure=args.stop_on_failure,
        concurrent=is_concurrent,
    )

    def _build_asset_extra_args(
        expected_list: Optional[List[str]],
        extra_overrides: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        merged_ov = dict(extra_overrides or {})
        cli_opt_overrides: Dict[str, Any] = {
            "resume": args.resume,
            "build_dem": args.build_dem,
            "build_tiled_model": True if args.build_tiled_model else None,
            "tiled_model_format": args.tiled_model_format if args.build_tiled_model else None,
            "export_glb": args.export_glb,
            "export_obj": args.export_obj,
            "export_dem": args.export_dem,
            "export_ortho": args.export_ortho,
            "export_point_cloud": args.export_point_cloud,
            "export_report": args.export_report,
            "crs": args.crs or None,
            "detect_markers": True if args.detect_markers else None,
            "import_reference": args.import_reference or None,
            "classify_ground": True if args.classify_ground else None,
            "classify_points": True if args.classify_points else None,
            "close_holes": True if args.close_holes else None,
            "smooth_mesh": True if args.smooth_mesh else None,
            "decimate_mesh": args.decimate_mesh,
            "calibrate_colors": True if args.calibrate_colors else None,
            "remove_lighting": True if args.remove_lighting else None,
            "build_contours": True if args.build_contours else None,
            "exclude_folders": args.exclude_folders or None,
        }
        for k, v in cli_opt_overrides.items():
            if v is not None:
                merged_ov.setdefault(k, v)
        out = {
            "ortho_resolution": args.ortho_resolution,
            **_build_asset_export_defaults(
                expected_list,
                extra_args=merged_ov,
                base_build_point_cloud=args.build_point_cloud,
            ),
        }
        for k, v in cli_opt_overrides.items():
            if v is not None and k not in out:
                out[k] = v
        return out

    net_extra: Dict[str, Any] = {}
    if args.network_enable:
        net_extra["network_enable"] = True
        net_extra["network_host"] = args.network_host
        net_extra["network_port"] = args.network_port
        net_extra["network_independent_workers"] = args.network_independent_workers
        if args.centralized:
            net_extra["centralized"] = True
        if args.network_path:
            net_extra["network_path"] = args.network_path

    extra_args: Dict[str, Any] = {**_build_asset_extra_args(args.expect), **net_extra}

    if args.source_share:
        target_result = args.result_share or args.output_root
        if not target_result:
            print(
                "[FATAL] --result-share (or --output-root) is required when using --source-share.",
                file=sys.stderr,
            )
            return 1
        validation = validate_dual_share_topology(
            source_share=args.source_share,
            result_share=target_result,
            result_network_root=args.network_path,
            min_headroom_gb=args.min_headroom_gb,
        )
        for warn in validation["warnings"]:
            print(f"[Dual-Share Warning] {warn}", flush=True)
        if not validation["valid"]:
            print(f"[FATAL] Dual-share validation failed: {'; '.join(validation['errors'])}", file=sys.stderr)
            return 1
        extra_args["network_path"] = validation["result_network_root"]
        try:
            disc_kwargs: Dict[str, Any] = {
                "preset": args.preset,
                "expected_assets": args.expect,
                "extra_args": extra_args,
                "result_network_root": validation["result_network_root"],
            }
            if args.discovery_depth != 1:
                disc_kwargs["discovery_depth"] = args.discovery_depth
            jobs = discover_dual_share_projects(
                source_share=validation["source_share"],
                result_share=validation["result_share"],
                **disc_kwargs,
            )
        except Exception as exc:
            print(f"[FATAL] Failed to discover dual-share datasets in '{args.source_share}': {exc}", file=sys.stderr)
            return 1
        if not jobs:
            print(f"[WARNING] No survey image datasets found in '{args.source_share}'.", file=sys.stderr)
            return 1
        supervisor.queue.extend(jobs)

    elif args.manifest:
        if not os.path.isfile(args.manifest):
            print(f"[FATAL] Manifest file not found: {args.manifest}", file=sys.stderr)
            return 1

        try:
            with open(args.manifest, "r", encoding="utf-8") as f:
                queue_data = json.load(f)
        except Exception as exc:
            print(f"[FATAL] Failed to parse JSON manifest: {exc}", file=sys.stderr)
            return 1

        if not isinstance(queue_data, list):
            print("[FATAL] Manifest JSON must be a list of dataset job objects.", file=sys.stderr)
            return 1

        for idx_m, item in enumerate(queue_data):
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("images_dir"), str)
                or not item["images_dir"].strip()
            ):
                print(
                    f"[FATAL] Manifest entry #{idx_m} must be a dict with non-empty 'images_dir'.",
                    file=sys.stderr,
                )
                return 1
            item_extra_raw = item.get("extra_args") if isinstance(item.get("extra_args"), dict) else {}
            cleaned_item_extra = {k: v for k, v in item_extra_raw.items() if not (k in _ASSET_BOOL_KEYS and v is None)}
            raw_item_expected = item.get("expected_assets")
            if "expected_assets" in item and isinstance(raw_item_expected, (list, tuple, set)):
                item_expected: Optional[List[str]] = list(raw_item_expected)
            elif args.expect is not None:
                item_expected = list(args.expect)
            elif any(
                cleaned_item_extra.get(k) is not None
                for k in (
                    "export_obj",
                    "export_glb",
                    "export_dem",
                    "export_ortho",
                    "export_point_cloud",
                    "export_report",
                )
            ):
                item_expected = _derive_default_expected_assets(cleaned_item_extra)
            else:
                item_expected = None
            merged_extra = {
                **_build_asset_extra_args(item_expected, extra_overrides=cleaned_item_extra),
                **net_extra,
                **cleaned_item_extra,
            }
            supervisor.add_job(
                images_dir=item["images_dir"],
                output_dir=item.get("output_dir"),
                project_name=item.get("project_name"),
                preset=item.get("preset") or args.preset,
                expected_assets=item_expected,
                extra_args=merged_extra,
            )

    elif args.scan_dir:
        try:
            scan_kwargs: Dict[str, Any] = {
                "scan_dir": args.scan_dir,
                "output_root": args.output_root,
                "preset": args.preset,
                "expected_assets": args.expect,
                "extra_args": extra_args,
            }
            if args.discovery_depth != 1:
                scan_kwargs["discovery_depth"] = args.discovery_depth
            jobs = discover_dataset_projects(**scan_kwargs)
        except Exception as exc:
            print(f"[FATAL] Failed to discover datasets in '{args.scan_dir}': {exc}", file=sys.stderr)
            return 1

        if not jobs:
            print(f"[WARNING] No survey image datasets found in '{args.scan_dir}'.", file=sys.stderr)
            return 1

        supervisor.queue.extend(jobs)

    summary = supervisor.run_queue()
    return 0 if summary["completed_jobs"] == summary["total_jobs"] else 1


if __name__ == "__main__":
    sys.exit(main())
