# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Regression tests covering Step 1-6 full-sweep hardening and performance optimizations."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_TESTS_DIR, ".."))
for _p in (os.path.join(_REPO_ROOT, "scripts"), os.path.join(_REPO_ROOT, "source"), _TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import cluster_monitor as mon_mod  # noqa: E402
import launch_worker as lw_mod  # noqa: E402
import submit_cluster_batch as scb_mod  # noqa: E402
import update_fleet as uf_mod  # noqa: E402
from autometashape.cluster import orchestrator as orch_mod  # noqa: E402
from autometashape.cluster import staging as staging_mod  # noqa: E402
from autometashape.cluster import updater as updater_mod  # noqa: E402
from autometashape.core import crs_utils  # noqa: E402
from autometashape.core import export as export_mod  # noqa: E402
from autometashape.core import pipeline as pipeline_mod  # noqa: E402
from autometashape.core import telemetry as tel_mod  # noqa: E402


class TestStep1And2TelemetryStaging(unittest.TestCase):
    """Step 1 & 2: telemetry opt-in defaults, circular_median_lon, staging cache, and atomic rollback."""

    def test_analyze_survey_physics_defaults_skip_radiometry_and_overlap_and_return_groups(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            for name in ("DSC0001.JPG", "DSC0002.JPG"):
                with open(os.path.join(td, name), "wb") as fh:
                    fh.write(b"\xff\xd8\xff\xd9")
            ex = {
                "width": 5472,
                "height": 3648,
                "make": "DJI",
                "model": "FC6310",
                "focal_length": 8.8,
                "focal_35mm": 24.0,
                "lat": 10.8,
                "lon": 106.7,
                "alt": 85.0,
                "relative_alt": 80.0,
                "has_gps": True,
                "iso": 100,
                "exposure_time": 0.001,
            }
            with (
                patch.object(tel_mod, "extract_image_telemetry", return_value=ex),
                patch.object(tel_mod, "analyze_radiometry", side_effect=AssertionError("should be skipped")),
            ):
                phys = tel_mod.analyze_survey_physics(td)
            self.assertEqual(phys["utm_epsg"], 32648)
            self.assertIsNone(phys.get("forward_overlap_pct"))
            self.assertIsNone(phys.get("lateral_overlap_pct"))
            self.assertIn("photo_groups", phys)
            self.assertEqual(len(phys["photo_groups"]), 1)

    def test_circular_median_lon_antimeridian_wrap(self) -> None:
        med = crs_utils.circular_median_lon([179.0, -179.0, 179.5, -179.5])
        self.assertGreater(abs(med), 178.0)

    def test_staging_opt_in_cache_and_2x_headroom_and_no_copy2_fallback(self) -> None:
        staging_mod.clear_scratch_dir_cache()
        try:
            with tempfile.TemporaryDirectory() as td_cache:
                probe_calls = [0]

                def _count_fixed(_root: str) -> bool:
                    probe_calls[0] += 1
                    return False

                with (
                    patch.dict(os.environ, {"AUTOMETASHAPE_SCRATCH_DIR": td_cache}),
                    patch.object(staging_mod, "_is_fixed_local_windows_drive", side_effect=_count_fixed),
                ):
                    first = staging_mod.get_optimal_local_scratch_dir(use_cache=True)
                    calls_after_first = probe_calls[0]
                    cached = staging_mod.get_optimal_local_scratch_dir(use_cache=True)
                    self.assertEqual(probe_calls[0], calls_after_first)
                    uncached = staging_mod.get_optimal_local_scratch_dir(use_cache=False)
                    self.assertGreater(probe_calls[0], calls_after_first)
                self.assertEqual(first, os.path.normpath(td_cache))
                self.assertEqual(cached, first)
                self.assertEqual(uncached, first)
        finally:
            staging_mod.clear_scratch_dir_cache()

        with tempfile.TemporaryDirectory() as td:
            src_d = os.path.join(td, "stage")
            dst_d = os.path.join(td, "net")
            os.makedirs(os.path.join(src_d, "proj.files"))
            os.makedirs(os.path.join(dst_d, "proj.files"))
            with open(os.path.join(src_d, "proj.files", "a.bin"), "wb") as fh:
                fh.write(b"x" * 1000)
            with open(os.path.join(src_d, "a.txt"), "w", encoding="utf-8") as fh:
                fh.write("hello")

            # With existing dst_d/proj.files and free == 1500 (< 2 * 1000), 2x headroom guard rejects sync
            with (
                patch.object(
                    staging_mod.shutil, "disk_usage", return_value=SimpleNamespace(total=5000, used=3500, free=1500)
                ),
                redirect_stderr(io.StringIO()),
            ):
                self.assertFalse(staging_mod.sync_staged_project_to_network(src_d, dst_d))
            self.assertFalse(os.path.exists(os.path.join(dst_d, "a.txt")))

            # When _replace_with_retry raises on a file, sync must return False without falling back to copy2
            src_top = os.path.join(td, "stage_file_only")
            os.makedirs(src_top)
            with open(os.path.join(src_top, "a.txt"), "w", encoding="utf-8") as fh:
                fh.write("hello")
            with (
                patch.object(
                    staging_mod.shutil,
                    "disk_usage",
                    return_value=SimpleNamespace(total=500000, used=1000, free=499000),
                ),
                patch.object(staging_mod, "_replace_with_retry", side_effect=PermissionError("locked")),
                redirect_stderr(io.StringIO()),
            ):
                self.assertFalse(staging_mod.sync_staged_project_to_network(src_top, dst_d))
            self.assertFalse(os.path.exists(os.path.join(dst_d, "a.txt")))


class TestStep4And5CentralizedCliAndMonitor(unittest.TestCase):
    """Step 4 & 5: multi-chunk centralized rejection, submit_batch parity/None, and multi-worker monitor."""

    def test_centralized_multi_chunk_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            orch_mod.build_centralized_cluster_batch_tasks(
                chunk=SimpleNamespace(key=0),
                images_dir="imgs",
                output_dir="out",
                project_name="Proj",
                rel_psx="Proj/Proj.psx",
                multi_chunk="enable",
            )
        with self.assertRaises(ValueError):
            orch_mod.materialize_and_build_centralized_batch_tasks(
                psx_path="proj.psx",
                images_dir="imgs",
                output_dir="out",
                project_name="Proj",
                rel_psx="Proj/Proj.psx",
                multi_chunk="folder",
            )

    def test_submit_batch_returns_none_on_empty_tasks_and_forwards_parity_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "Src", "SiteZ")
            out = os.path.join(td, "Res", "SiteZ")
            os.makedirs(src)
            os.makedirs(out)
            with open(os.path.join(src, "img1.jpg"), "wb") as fh:
                fh.write(b"\xff\xd8\xff\xd9")

            fake_client = MagicMock()
            fake_client.batchList.return_value = {"batches": []}
            fake_ms = SimpleNamespace(NetworkClient=lambda: fake_client)

            with (
                patch.object(scb_mod, "Metashape", fake_ms),
                patch.object(
                    scb_mod,
                    "materialize_and_build_centralized_batch_tasks",
                    return_value=([], [], "completed"),
                ) as mock_mat,
                redirect_stdout(io.StringIO()),
            ):
                res = scb_mod.submit_batch(
                    images_dir=src,
                    output_dir=out,
                    project_name="SiteZ",
                    shared_root=td,
                    server_host="127.0.0.1:5840",
                    centralized=True,
                    build_tiled_model=True,
                    tiled_model_format="cesium",
                    export_glb=True,
                    crs="EPSG::32648",
                    detect_markers=True,
                    decimate_mesh=500000,
                    remove_lighting=True,
                )
            self.assertIsNone(res)
            kwargs = mock_mat.call_args.kwargs
            self.assertTrue(kwargs["build_tiled_model"])
            self.assertEqual(kwargs["tiled_model_format"], "cesium")
            self.assertTrue(kwargs["export_glb"])
            self.assertEqual(kwargs["crs"], "EPSG::32648")
            self.assertEqual(kwargs["decimate_mesh"], 500000)
            self.assertTrue(kwargs["remove_lighting"])

    def test_single_project_main_rejects_output_outside_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "Src")
            root = os.path.join(td, "Root")
            outside = os.path.join(td, "Outside")
            os.makedirs(src)
            os.makedirs(root)
            os.makedirs(outside)
            with (
                patch.object(scb_mod, "Metashape", object()),
                patch.object(
                    sys,
                    "argv",
                    [
                        "submit_cluster_batch.py",
                        "--images",
                        src,
                        "--output",
                        outside,
                        "--root",
                        root,
                        "--no-reexec",
                    ],
                ),
                redirect_stderr(io.StringIO()) as err_buf,
            ):
                rc = scb_mod.main()
            self.assertEqual(rc, 1)
            self.assertIn("must be inside the resolved result cluster root", err_buf.getvalue())

    def test_cluster_monitor_joins_multiple_active_workers_on_same_batch(self) -> None:
        fake_client = MagicMock()
        fake_client.workerList.return_value = {
            "workers": [
                {"worker_id": 1, "hostname": "W-Alpha", "hostaddr": "10.0.0.1", "state": "inprogress", "batch_id": 42},
                {"worker_id": 2, "hostname": "W-Beta", "hostaddr": "10.0.0.2", "state": "inprogress", "batch_id": 42},
            ]
        }
        fake_client.batchList.return_value = {
            "batches": [{"batch_id": 42, "state": "inprogress", "path": "Site1/Site1.psx", "priority": 50}]
        }
        with (
            patch.object(mon_mod, "Metashape", SimpleNamespace(NetworkClient=lambda: fake_client)),
            patch.object(mon_mod, "connect_network_client", side_effect=lambda c, *_a, **_kw: c),
            redirect_stdout(io.StringIO()) as out_buf,
        ):
            res = mon_mod.execute_audit(server_host="127.0.0.1:5840")
        self.assertIsInstance(res, dict)
        self.assertIn("W-Alpha, W-Beta", out_buf.getvalue())


class TestStep6UpdaterFleetAndLauncher(unittest.TestCase):
    """Step 6: coordinator exclusion, mirror rollback, quitWorker order, and discrete-GPU cpu_enable=0."""

    def test_is_coordinator_worker_matching(self) -> None:
        self.assertTrue(
            updater_mod.is_coordinator_worker(
                {"hostname": "ctuav", "hostaddr": "10.5.10.202:5000"},
                local_hostname="CTUAV.local",
                local_ips={"10.5.10.202"},
            )
        )
        self.assertTrue(
            updater_mod.is_coordinator_worker(
                {"hostname": "OtherName", "hostaddr": "127.0.0.1:5000"},
                local_hostname="CTUAV",
                local_ips={"10.5.10.202"},
            )
        )
        self.assertFalse(
            updater_mod.is_coordinator_worker(
                {"hostname": "Worker-Remote", "hostaddr": "10.5.10.99:5000"},
                local_hostname="CTUAV",
                local_ips={"10.5.10.202"},
            )
        )

    def test_mirror_directory_with_prune_rolls_back_on_error_and_preserves_git(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "src")
            dst = os.path.join(td, "dst")
            os.makedirs(os.path.join(src, ".git"))
            os.makedirs(os.path.join(dst, ".git"))
            with open(os.path.join(dst, ".git", "HEAD"), "w", encoding="utf-8") as fh:
                fh.write("ref: refs/heads/main\n")
            with open(os.path.join(src, "a.py"), "w", encoding="utf-8") as fh:
                fh.write("v2_a")
            with open(os.path.join(src, "b_new.py"), "w", encoding="utf-8") as fh:
                fh.write("v2_b")
            with open(os.path.join(dst, "a.py"), "w", encoding="utf-8") as fh:
                fh.write("v1_a")

            orig_copy = updater_mod._copy2_with_retry
            calls = [0]

            def _fail_second(s: str, d: str, retries: int = 3) -> None:
                calls[0] += 1
                if calls[0] >= 2:
                    raise OSError("disk failure mid-mirror")
                orig_copy(s, d, retries=retries)

            with patch.object(updater_mod, "_copy2_with_retry", side_effect=_fail_second):
                with self.assertRaises(OSError):
                    updater_mod.mirror_directory_with_prune(src, dst)

            # Original a.py must be restored, newly created b_new.py cleaned up, and .git untouched
            with open(os.path.join(dst, "a.py"), encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "v1_a")
            self.assertFalse(os.path.exists(os.path.join(dst, "b_new.py")))
            with open(os.path.join(dst, ".git", "HEAD"), encoding="utf-8") as fh:
                self.assertIn("refs/heads/main", fh.read())

    def test_update_fleet_excludes_coordinator_by_default_and_honors_include_coordinator(self) -> None:
        local_name = updater_mod.get_local_hostname() or "CTUAV"
        client = MagicMock()
        client.workerList.return_value = {
            "workers": [
                {"worker_id": 1, "hostname": local_name, "hostaddr": "10.5.10.202:5000", "state": "ready"},
                {"worker_id": 2, "hostname": "Remote-01", "hostaddr": "10.5.10.50:5000", "state": "ready"},
            ]
        }
        ms_stub = SimpleNamespace(NetworkClient=lambda: client)

        # Canary must select Remote-01 (ID=2), never coordinator ID=1
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(uf_mod, "Metashape", ms_stub),
            patch.object(uf_mod, "update_remote_worker", return_value={"success": True, "relaunched": True}) as m_upd,
            patch.object(
                sys,
                "argv",
                ["update_fleet.py", "--server", "127.0.0.1:5840", "--root", td, "--node", "canary", "--no-reexec"],
            ),
            redirect_stdout(io.StringIO()),
        ):
            rc = uf_mod.main()
        self.assertEqual(rc, 0)
        self.assertEqual(m_upd.call_args.kwargs["worker_id_or_name"], 2)

        # --node all passes exclude_coordinator=True by default, False with --include-coordinator
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(uf_mod, "Metashape", ms_stub),
            patch.object(
                uf_mod,
                "update_all_workers_parallel",
                return_value=[{"success": True, "relaunched": True, "hostname": "Remote-01", "batch_id": 10}],
            ) as m_par,
            patch.object(
                sys,
                "argv",
                ["update_fleet.py", "--server", "127.0.0.1:5840", "--root", td, "--node", "all", "--no-reexec"],
            ),
            redirect_stdout(io.StringIO()),
        ):
            rc_all = uf_mod.main()
        self.assertEqual(rc_all, 0)
        self.assertTrue(m_par.call_args.kwargs["exclude_coordinator"])

        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(uf_mod, "Metashape", ms_stub),
            patch.object(
                uf_mod,
                "update_all_workers_parallel",
                return_value=[{"success": True, "relaunched": True, "hostname": local_name, "batch_id": 10}],
            ) as m_par_inc,
            patch.object(
                sys,
                "argv",
                [
                    "update_fleet.py",
                    "--server",
                    "127.0.0.1:5840",
                    "--root",
                    td,
                    "--node",
                    "all",
                    "--include-coordinator",
                    "--no-reexec",
                ],
            ),
            redirect_stdout(io.StringIO()),
        ):
            uf_mod.main()
        self.assertFalse(m_par_inc.call_args.kwargs["exclude_coordinator"])

    def test_update_all_workers_quits_before_unpausing_and_flags_quit_failure(self) -> None:
        events: list[tuple[str, object]] = []
        client = MagicMock()
        client.workerList.side_effect = [
            {
                "workers": [
                    {
                        "worker_id": 10,
                        "hostname": "Remote-A",
                        "hostaddr": "10.0.0.10:5000",
                        "state": "ready",
                        "paused": False,
                    },
                    {
                        "worker_id": 11,
                        "hostname": "Remote-B",
                        "hostaddr": "10.0.0.11:5000",
                        "state": "ready",
                        "paused": False,
                    },
                ]
            },
            {
                "workers": [
                    {
                        "worker_id": 20,
                        "hostname": "Remote-A",
                        "hostaddr": "10.0.0.10:5001",
                        "state": "ready",
                        "paused": False,
                    },
                    {
                        "worker_id": 21,
                        "hostname": "Remote-B",
                        "hostaddr": "10.0.0.11:5001",
                        "state": "ready",
                        "paused": False,
                    },
                ]
            },
        ]
        client.batchList.return_value = {"batches": [{"batch_id": 77, "state": "completed"}]}
        client.createBatch.return_value = 77
        client.setWorkerPaused.side_effect = lambda wid, p: events.append(("pause", (wid, p)))
        client.quitWorker.side_effect = lambda wid: events.append(("quit", wid))
        ms_stub = SimpleNamespace(
            Tasks=SimpleNamespace(RunScript=lambda: SimpleNamespace(code="", toNetworkTask=lambda: object()))
        )

        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(updater_mod, "Metashape", ms_stub),
            patch.object(
                updater_mod, "stage_cluster_update_payload", return_value=os.path.join(td, ".cluster", "u.zip")
            ),
            patch.object(updater_mod, "_read_payload_meta_sha256", return_value="0" * 64),
            patch.object(updater_mod, "is_coordinator_worker", return_value=False),
            redirect_stdout(io.StringIO()),
        ):
            res = updater_mod.update_all_workers_parallel(client, td, timeout=5.0, poll_interval=0.01, restart=True)
        self.assertTrue(res[0]["success"] and res[1]["success"])
        last_quit_idx = max(events.index(("quit", 10)), events.index(("quit", 11)))
        final_unpause_10 = len(events) - 1 - events[::-1].index(("pause", (10, False)))
        final_unpause_11 = len(events) - 1 - events[::-1].index(("pause", (11, False)))
        self.assertLess(last_quit_idx, final_unpause_10)
        self.assertLess(last_quit_idx, final_unpause_11)

        # If quitWorker raises, success MUST be False
        client_err = MagicMock()
        client_err.workerList.return_value = {
            "workers": [
                {
                    "worker_id": 10,
                    "hostname": "Remote-A",
                    "hostaddr": "10.0.0.10:5000",
                    "state": "ready",
                    "paused": False,
                }
            ]
        }
        client_err.batchList.return_value = {"batches": [{"batch_id": 77, "state": "completed"}]}
        client_err.createBatch.return_value = 77
        client_err.quitWorker.side_effect = RuntimeError("RPC lost")
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(updater_mod, "Metashape", ms_stub),
            patch.object(
                updater_mod, "stage_cluster_update_payload", return_value=os.path.join(td, ".cluster", "u.zip")
            ),
            patch.object(updater_mod, "_read_payload_meta_sha256", return_value="0" * 64),
            patch.object(updater_mod, "is_coordinator_worker", return_value=False),
            redirect_stdout(io.StringIO()),
        ):
            res_err = updater_mod.update_all_workers_parallel(
                client_err, td, timeout=5.0, poll_interval=0.01, restart=True
            )
        self.assertFalse(res_err[0]["success"])
        self.assertIn("quitWorker failed", res_err[0]["error"])

    def test_launch_worker_discrete_gpu_defaults_cpu_enable_zero_and_migrates_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_ms = os.path.join(td, "metashape.exe")
            with open(fake_ms, "w", encoding="utf-8") as fh:
                fh.write("stub")
            cfg_file = os.path.join(td, "worker_config.json")
            with open(cfg_file, "w", encoding="utf-8") as fh:
                json.dump(
                    {"host": "10.5.10.202", "port": "5840", "root": td, "cpu_enable": 1},
                    fh,
                )

            with (
                patch("cluster_utils.find_metashape_path", return_value=fake_ms),
                patch(
                    "cluster_utils.probe_metashape_gpu_mask", return_value=(2, [{"name": "RTX 4090", "mem_mb": 24576}])
                ),
                patch("cluster_utils.test_tcp_connection", return_value=True),
                patch("cluster_utils.test_unc_path", return_value=(True, "")),
                patch("subprocess.Popen") as mock_popen,
                redirect_stdout(io.StringIO()),
            ):
                mock_proc = mock_popen.return_value
                mock_proc.wait.return_value = 0
                mock_proc.returncode = 0
                mock_proc.poll.return_value = 0
                with patch("sys.argv", ["launch_worker.py", "--headless", "--no-reconnect", "--config", cfg_file]):
                    self.assertEqual(lw_mod._run_worker_lifecycle(), 0)
                cmd = mock_popen.call_args[0][0]
                self.assertEqual(cmd[cmd.index("--cpu-enable") + 1], "0")

            with open(cfg_file, "r", encoding="utf-8") as fh:
                migrated = json.load(fh)
            self.assertEqual(migrated["cpu_enable"], 0)

            # Explicit --cpu-enable 1 must win even on discrete GPU
            with (
                patch("cluster_utils.find_metashape_path", return_value=fake_ms),
                patch(
                    "cluster_utils.probe_metashape_gpu_mask", return_value=(2, [{"name": "RTX 4090", "mem_mb": 24576}])
                ),
                patch("cluster_utils.test_tcp_connection", return_value=True),
                patch("cluster_utils.test_unc_path", return_value=(True, "")),
                patch("subprocess.Popen") as mock_popen_ovr,
                redirect_stdout(io.StringIO()),
            ):
                mock_proc2 = mock_popen_ovr.return_value
                mock_proc2.wait.return_value = 0
                mock_proc2.returncode = 0
                mock_proc2.poll.return_value = 0
                with patch(
                    "sys.argv",
                    ["launch_worker.py", "--headless", "--no-reconnect", "--config", cfg_file, "--cpu-enable", "1"],
                ):
                    self.assertEqual(lw_mod._run_worker_lifecycle(), 0)
                cmd2 = mock_popen_ovr.call_args[0][0]
                self.assertEqual(cmd2[cmd2.index("--cpu-enable") + 1], "1")


class TestStandaloneCpuEnableAndFallback(unittest.TestCase):
    """Verify standalone pipeline/export set cpu_enable=False on discrete GPUs and restore on CPU fallback."""

    def test_pipeline_standalone_cpu_enable_and_mesh_cpu_fallback_restore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            img_dir = os.path.join(td, "images")
            out_dir = os.path.join(td, "out")
            os.makedirs(img_dir)
            os.makedirs(out_dir)
            with open(os.path.join(img_dir, "IMG_0001.JPG"), "wb") as fh:
                fh.write(b"\xff\xd8\xff\xd9")

            observed_retry_hw: list[tuple[object, object]] = []
            build_calls = [0]

            fake_app = SimpleNamespace(
                gpu_mask=0,
                cpu_enable=True,
                enumGPUDevices=lambda: [
                    {"name": "Intel(R) Graphics", "mem_size": 0},
                    {"name": "NVIDIA GeForce RTX 5080", "mem_size": 16 * (1024**3)},
                ],
                settings=SimpleNamespace(network_enable=False),
            )
            fake_doc = MagicMock()
            fake_chunk = MagicMock()
            fake_chunk.cameras = []
            fake_chunk.model = None
            fake_chunk.point_cloud = None
            fake_chunk.depth_maps = MagicMock()
            fake_chunk.elevation = None
            fake_chunk.orthomosaic = None
            fake_chunk.meta = {}

            def _build_model_side_effect(*_a, **_kw) -> None:
                build_calls[0] += 1
                if build_calls[0] == 1:
                    raise RuntimeError("CUDA GPU driver timeout")
                observed_retry_hw.append((fake_app.gpu_mask, fake_app.cpu_enable))
                fake_chunk.model = MagicMock()

            fake_chunk.buildModel.side_effect = _build_model_side_effect
            fake_doc.chunk = fake_chunk
            fake_doc.chunks = [fake_chunk]
            fake_doc.addChunk.return_value = fake_chunk

            fake_ms = SimpleNamespace(
                app=fake_app,
                Document=lambda: fake_doc,
                ReferencePreselectionMode=SimpleNamespace(ReferencePreselectionEstimated=0),
                SurfaceType=SimpleNamespace(Arbitrary=0, HeightField=1),
                FaceCount=SimpleNamespace(CustomFaceCount=0, MediumFaceCount=1),
                DataSource=SimpleNamespace(DepthMapsData=0),
                Interpolation=SimpleNamespace(EnabledInterpolation=0),
            )

            with (
                patch.object(pipeline_mod, "Metashape", fake_ms),
                patch.dict(os.environ, {}, clear=False),
                redirect_stdout(io.StringIO()),
            ):
                os.environ.pop("AUTOMETASHAPE_EXPLICIT_GPU_MASK", None)
                pipeline_mod.run_reconstruction(
                    images_dir=img_dir,
                    output_dir=out_dir,
                    project_name="StandaloneGpu",
                    network_enable=False,
                    local_scratch_staging=False,
                    align_photos=False,
                    build_depth_maps=False,
                    build_mesh=True,
                    build_texture=False,
                    build_dem=False,
                    build_orthomosaic=False,
                    build_point_cloud=False,
                    export_obj=False,
                    export_glb=False,
                )

            self.assertEqual(observed_retry_hw, [(0, True)])
            self.assertEqual(fake_app.gpu_mask, 2)
            self.assertFalse(fake_app.cpu_enable)

            # CPU-only host (no discrete GPU) sets gpu_mask=0 and cpu_enable=True
            fake_app_cpu = SimpleNamespace(
                gpu_mask=2,
                cpu_enable=False,
                enumGPUDevices=lambda: [],
                settings=SimpleNamespace(network_enable=False),
            )
            fake_ms_cpu = SimpleNamespace(
                app=fake_app_cpu,
                Document=lambda: fake_doc,
                ReferencePreselectionMode=SimpleNamespace(ReferencePreselectionEstimated=0),
            )
            with (
                patch.object(pipeline_mod, "Metashape", fake_ms_cpu),
                patch.dict(os.environ, {}, clear=False),
                redirect_stdout(io.StringIO()),
            ):
                os.environ.pop("AUTOMETASHAPE_EXPLICIT_GPU_MASK", None)
                pipeline_mod.run_reconstruction(
                    images_dir=img_dir,
                    output_dir=out_dir,
                    project_name="StandaloneCpu",
                    network_enable=False,
                    local_scratch_staging=False,
                    align_photos=False,
                    build_depth_maps=False,
                    build_mesh=False,
                    build_texture=False,
                    build_dem=False,
                    build_orthomosaic=False,
                    build_point_cloud=False,
                    export_obj=False,
                    export_glb=False,
                )
            self.assertEqual(fake_app_cpu.gpu_mask, 0)
            self.assertTrue(fake_app_cpu.cpu_enable)

    def test_export_standalone_sets_cpu_enable_by_gpu_presence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            common_kw = dict(
                project_path=os.path.join(td, "p.psx"),
                project_dir=td,
                output_dir=td,
                project_name="Proj",
                texture_format="png",
                rebake_texture=False,
                texture_pages=16,
                fill_holes=True,
                ghosting_filter=True,
                import_model_path=None,
                export_point_cloud=False,
                point_cloud_format="laz",
                export_dem=False,
                export_orthomosaic=False,
                ortho_resolution=0.05,
                export_report=False,
                report_title=None,
                export_tiled_model=False,
                tiled_model_format="cesium",
                tile_size=256,
                export_contours=False,
                contour_interval=1.0,
                contours_format="shp",
                remove_lighting=False,
                delighting_color_mode=False,
                calibrate_colors=False,
                smooth_mesh=False,
                smooth_strength=3.0,
                decimate_mesh=None,
                export_glb=False,
                export_obj=False,
                export_fbx=False,
                export_ply=False,
                export_dxf=False,
                export_tie_points=False,
            )

            def _run_with_gpus(devs: list[dict]) -> SimpleNamespace:
                fake_app = SimpleNamespace(gpu_mask=0, cpu_enable=True, enumGPUDevices=lambda: devs)
                fake_chunk = SimpleNamespace(
                    model=SimpleNamespace(textures=[], faces=[1], vertices=[1, 2, 3]),
                    crs=None,
                    elevation=None,
                    orthomosaic=None,
                    point_cloud=None,
                    tiled_model=None,
                )
                fake_doc = SimpleNamespace(chunk=fake_chunk)
                fake_ms = SimpleNamespace(app=fake_app)
                with (
                    patch.object(export_mod, "Metashape", fake_ms),
                    patch.dict(os.environ, {}, clear=False),
                    patch.object(sys, "argv", ["metashape_export.py"]),
                    redirect_stdout(io.StringIO()),
                ):
                    os.environ.pop("AUTOMETASHAPE_EXPLICIT_GPU_MASK", None)
                    export_mod._export_opened_document(fake_doc, **common_kw)
                return fake_app

            gpu_app = _run_with_gpus(
                [
                    {"name": "Intel(R) Graphics", "mem_size": 0},
                    {"name": "NVIDIA GeForce RTX 5080", "mem_size": 16 * (1024**3)},
                ]
            )
            self.assertEqual(gpu_app.gpu_mask, 2)
            self.assertFalse(gpu_app.cpu_enable)

            cpu_app = _run_with_gpus([])
            self.assertEqual(cpu_app.gpu_mask, 0)
            self.assertTrue(cpu_app.cpu_enable)


if __name__ == "__main__":
    unittest.main()
