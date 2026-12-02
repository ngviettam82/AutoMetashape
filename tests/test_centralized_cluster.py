# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Mutation-resistant unit tests for multi-worker centralized cluster dispatch mode."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_TESTS_DIR, ".."))
_SCRIPTS_DIR = os.path.join(_REPO_ROOT, "scripts")
_SOURCE_DIR = os.path.join(_REPO_ROOT, "source")

for _p in (_SCRIPTS_DIR, _SOURCE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from autometashape.cluster import centralized_stages as cs_mod  # noqa: E402
from autometashape.cluster import orchestrator as orch_mod  # noqa: E402
from autometashape.cluster import supervisor as sup_mod  # noqa: E402
from autometashape.core import telemetry as tel_mod  # noqa: E402
from autometashape.ipc.protocol import set_active_status_file  # noqa: E402

from scripts import submit_cluster_batch as scb_mod  # noqa: E402


class _FakeTaskBase:
    """Minimal Metashape.Tasks.* substitute recording attributes and toNetworkTask conversion."""

    task_name = "Task"
    has_subdivide = False
    gpu_support = False

    def __init__(self) -> None:
        self.subdivide_task = True if self.has_subdivide else None

    def toNetworkTask(self, chunk=None) -> SimpleNamespace:
        params: dict[str, object] = {}
        if hasattr(self, "path") and isinstance(self.path, str):
            norm_root = getattr(_FakeAppSettings, "network_path", "") or ""
            raw = self.path
            if norm_root:
                try:
                    params["path"] = os.path.relpath(raw, norm_root).replace("\\", "/")
                except ValueError:
                    params["path"] = raw
            else:
                params["path"] = raw
        if hasattr(self, "resolution"):
            params["resolution"] = self.resolution
        if hasattr(self, "code"):
            params["code"] = self.code
        chunks = [chunk.key] if chunk is not None and isinstance(getattr(chunk, "key", None), int) else []
        return SimpleNamespace(
            name=self.task_name,
            params=params,
            chunks=chunks,
            frames=[(chunks[0], 0)] if chunks else [],
            gpu_support=self.gpu_support,
            subdivide_task=self.subdivide_task,
            projection=getattr(self, "projection", None),
        )


class _FakeAppSettings:
    network_path = ""


def _make_task_cls(name: str, subdivide: bool = False, gpu: bool = False):
    return type(
        f"Fake{name}",
        (_FakeTaskBase,),
        {"task_name": name, "has_subdivide": subdivide, "gpu_support": gpu},
    )


def _make_fake_crs(wkt: str, name: str) -> SimpleNamespace:
    return SimpleNamespace(wkt=wkt, name=name)


def _build_fake_metashape_for_orchestrator(chunk_obj=None) -> SimpleNamespace:
    _FakeAppSettings.network_path = ""

    def _coord_sys(spec: str) -> SimpleNamespace:
        if "32648" in spec:
            return _make_fake_crs('PROJCS["WGS 84 / UTM zone 48N",UNIT["metre",1]]', "WGS 84 / UTM zone 48N")
        if "32649" in spec:
            return _make_fake_crs('PROJCS["WGS 84 / UTM zone 49N",UNIT["metre",1]]', "WGS 84 / UTM zone 49N")
        return _make_fake_crs('GEOGCS["WGS 84",UNIT["degree",0.017453]]', spec)

    class _OrthoProj:
        def __init__(self) -> None:
            self.crs = None

    class _ImgComp:
        class TiffCompression:
            TiffCompressionLZW = 1

        def __init__(self) -> None:
            self.tiff_compression = None
            self.tiff_big = False

    def _make_doc():
        default_ch = SimpleNamespace(key=0, label="Production_Reconstruction", crs=None, cameras=[])
        ch = chunk_obj if chunk_obj is not None else default_ch
        return SimpleNamespace(
            chunk=ch,
            chunks=[ch],
            addChunk=lambda: ch,
            save=lambda p=None: (open(p, "wb").close() if p else None),
            open=lambda p, **kw: None,
            clear=lambda: None,
        )

    tasks_ns = SimpleNamespace(
        MatchPhotos=_make_task_cls("MatchPhotos", subdivide=True, gpu=True),
        AlignCameras=_make_task_cls("AlignCameras", subdivide=True, gpu=False),
        CleanTiePoints=_make_task_cls("CleanTiePoints"),
        OptimizeCameras=_make_task_cls("OptimizeCameras"),
        BuildDepthMaps=_make_task_cls("BuildDepthMaps", subdivide=True, gpu=True),
        BuildPointCloud=_make_task_cls("BuildPointCloud", subdivide=True),
        BuildModel=_make_task_cls("BuildModel", subdivide=True, gpu=True),
        BuildUV=_make_task_cls("BuildUV"),
        BuildTexture=_make_task_cls("BuildTexture"),
        BuildTiledModel=_make_task_cls("BuildTiledModel", subdivide=True, gpu=True),
        ExportTiledModel=_make_task_cls("ExportTiledModel"),
        BuildDem=_make_task_cls("BuildDem", subdivide=True),
        BuildOrthomosaic=_make_task_cls("BuildOrthomosaic", subdivide=True),
        ExportModel=_make_task_cls("ExportModel"),
        ExportRaster=_make_task_cls("ExportRaster"),
        ExportPointCloud=_make_task_cls("ExportPointCloud", subdivide=True),
        ExportReport=_make_task_cls("ExportReport"),
        RunScript=_make_task_cls("RunScript"),
    )
    return SimpleNamespace(
        app=SimpleNamespace(settings=_FakeAppSettings, document=None),
        Tasks=tasks_ns,
        Document=_make_doc,
        CoordinateSystem=_coord_sys,
        OrthoProjection=_OrthoProj,
        ImageCompression=_ImgComp,
        ReferencePreselectionMode=SimpleNamespace(
            ReferencePreselectionEstimated=1,
            ReferencePreselectionSource=0,
            ReferencePreselectionSequential=2,
        ),
        FilterMode=SimpleNamespace(MildFiltering=1, ModerateFiltering=2, AggressiveFiltering=3),
        DataSource=SimpleNamespace(
            DepthMapsData=1,
            ElevationData=2,
            OrthomosaicData=3,
            PointCloudData=4,
            ModelData=5,
            TiePointsData=6,
        ),
        SurfaceType=SimpleNamespace(Arbitrary=0, HeightField=1),
        Interpolation=SimpleNamespace(EnabledInterpolation=1),
        FaceCount=SimpleNamespace(CustomFaceCount=1, MediumFaceCount=2),
        MappingMode=SimpleNamespace(GenericMapping=0),
        BlendingMode=SimpleNamespace(MosaicBlending=1),
        ModelFormat=SimpleNamespace(
            ModelFormatOBJ=1,
            ModelFormatGLTF=2,
            ModelFormatFBX=3,
            ModelFormatPLY=4,
            ModelFormatDXF=5,
        ),
        ImageFormat=SimpleNamespace(ImageFormatPNG=1, ImageFormatTIFF=2, ImageFormatJPEG=3),
        PointCloudFormat=SimpleNamespace(PointCloudFormatLAZ=1, PointCloudFormatPLY=2),
        TiledModelFormat=SimpleNamespace(
            TiledModelFormatCesium=1,
            TiledModelFormatTLS=2,
            TiledModelFormatSLPK=3,
            TiledModelFormatOSGB=4,
        ),
    )


class TestCentralizedCliAndTelemetry(unittest.TestCase):
    """Tests for CLI parsing and UTM survey telemetry inference."""

    def test_submit_and_supervisor_centralized_cli_flags(self) -> None:
        """Parsers expose --centralized and resolve worker_limit and concurrency modes safely."""
        sub_parser = scb_mod.build_arg_parser()
        sub_default = sub_parser.parse_args(["--images", "Survey_A"])
        self.assertFalse(sub_default.centralized)
        self.assertIsNone(sub_default.worker_limit)

        sub_cent = sub_parser.parse_args(["--images", "Survey_A", "--centralized", "--worker-limit", "3"])
        self.assertTrue(sub_cent.centralized)
        self.assertEqual(sub_cent.worker_limit, 3)

        sup_parser = sup_mod.build_arg_parser()
        sup_default = sup_parser.parse_args(["--manifest", "q.json"])
        self.assertFalse(sup_default.centralized)

        with tempfile.TemporaryDirectory() as td:
            img_dir = os.path.join(td, "Site1")
            out_root = os.path.join(td, "Out")
            os.makedirs(img_dir, exist_ok=True)
            with open(os.path.join(img_dir, "a.jpg"), "wb") as f:
                f.write(b"jpg")

            captured_concurrent: list[bool] = []
            captured_extra: list[dict[str, object]] = []

            class _FakeSup:
                def __init__(self, min_headroom_gb=50.0, stop_on_failure=False, concurrent=False) -> None:
                    self.queue: list[object] = []
                    captured_concurrent.append(bool(concurrent))

                def run_queue(self) -> dict[str, int]:
                    captured_extra.extend(dict(j.extra_args) for j in self.queue)
                    return {"total_jobs": len(self.queue), "completed_jobs": len(self.queue), "failed_jobs": 0}

            with (
                patch.object(sup_mod, "Metashape", object()),
                patch.object(sup_mod, "ClusterSupervisor", _FakeSup),
                patch.object(
                    sys,
                    "argv",
                    [
                        "cluster_supervisor.py",
                        "--scan-dir",
                        td,
                        "--output-root",
                        out_root,
                        "--centralized",
                        "--no-reexec",
                    ],
                ),
            ):
                rc = sup_mod.main()
            self.assertEqual(rc, 0)
            self.assertEqual(captured_concurrent, [True])
            self.assertTrue(captured_extra[0].get("network_enable"))
            self.assertFalse(captured_extra[0].get("network_independent_workers"))
            self.assertTrue(captured_extra[0].get("centralized"))

            # Explicit --sequential overrides concurrent mode while keeping network_independent_workers=False
            captured_concurrent.clear()
            captured_extra.clear()
            with (
                patch.object(sup_mod, "Metashape", object()),
                patch.object(sup_mod, "ClusterSupervisor", _FakeSup),
                patch.object(
                    sys,
                    "argv",
                    [
                        "cluster_supervisor.py",
                        "--scan-dir",
                        td,
                        "--output-root",
                        out_root,
                        "--centralized",
                        "--sequential",
                        "--no-reexec",
                    ],
                ),
            ):
                rc_seq = sup_mod.main()
            self.assertEqual(rc_seq, 0)
            self.assertEqual(captured_concurrent, [False])
            self.assertFalse(captured_extra[0].get("network_independent_workers"))

    def test_analyze_survey_physics_computes_utm_epsg_north_south_and_non_gps(self) -> None:
        """analyze_survey_physics returns accurate median_lat, median_lon, and utm_epsg."""
        with tempfile.TemporaryDirectory() as td:
            imgs = [os.path.join(td, f"img_{i}.jpg") for i in range(3)]
            for p in imgs:
                with open(p, "wb") as f:
                    f.write(b"jpg")

            # Northern hemisphere (Vietnam -> EPSG:32648)
            north_tel = {
                "width": 4000,
                "height": 3000,
                "make": "DJI",
                "model": "M3E",
                "focal_length": 12.29,
                "focal_35mm": 24.0,
                "has_gps": True,
                "lat": 10.8,
                "lon": 106.7,
                "alt": 85.0,
                "relative_alt": 80.0,
            }
            zero_rad = {"shadow_clip_ratio": 0.0, "highlight_clip_ratio": 0.0, "delighting_recommended": False}
            with (
                patch.object(tel_mod, "Metashape", None),
                patch.object(tel_mod, "discover_image_subfolder_groups", return_value={"root": imgs}),
                patch.object(tel_mod, "extract_image_telemetry", return_value=north_tel),
                patch.object(tel_mod, "analyze_radiometry", return_value=zero_rad),
            ):
                phys_n = tel_mod.analyze_survey_physics(td)
            self.assertAlmostEqual(phys_n["median_lat"], 10.8, places=4)
            self.assertAlmostEqual(phys_n["median_lon"], 106.7, places=4)
            self.assertEqual(phys_n["utm_epsg"], 32648)

            # Southern hemisphere (Sydney -> EPSG:32756)
            south_tel = {**north_tel, "lat": -33.8, "lon": 151.2}
            with (
                patch.object(tel_mod, "Metashape", None),
                patch.object(tel_mod, "discover_image_subfolder_groups", return_value={"root": imgs[:1]}),
                patch.object(tel_mod, "extract_image_telemetry", return_value=south_tel),
                patch.object(tel_mod, "analyze_radiometry", return_value=zero_rad),
            ):
                phys_s = tel_mod.analyze_survey_physics(td)
            self.assertEqual(phys_s["utm_epsg"], 32756)

            # Non-GPS -> None
            nogps_tel = {**north_tel, "has_gps": False, "lat": None, "lon": None, "alt": None, "relative_alt": None}
            with (
                patch.object(tel_mod, "Metashape", None),
                patch.object(tel_mod, "discover_image_subfolder_groups", return_value={"root": imgs}),
                patch.object(tel_mod, "extract_image_telemetry", return_value=nogps_tel),
                patch.object(tel_mod, "analyze_radiometry", return_value=zero_rad),
            ):
                phys_none = tel_mod.analyze_survey_physics(td)
            self.assertIsNone(phys_none["utm_epsg"])
            self.assertIsNone(phys_none["median_lat"])


class TestCentralizedTaskBuilderAndWorkers(unittest.TestCase):
    """Tests for task chain assembly, UTM preservation, export path normalization, and worker stages."""

    def test_build_centralized_cluster_batch_tasks_chain_paths_and_restores_settings(self) -> None:
        """Centralized chain sets subdivide_task, relativizes exports, and restores app.settings.network_path."""
        with tempfile.TemporaryDirectory() as net_root:
            img_dir = os.path.join(net_root, "Raw", "SiteA")
            out_dir = os.path.join(net_root, "Result", "SiteA")
            os.makedirs(img_dir, exist_ok=True)
            os.makedirs(out_dir, exist_ok=True)

            fake_ms = _build_fake_metashape_for_orchestrator(chunk_obj=SimpleNamespace(key=0, crs=None, cameras=[]))
            fake_ms.app.settings.network_path = "//PREVIOUS/Root"
            stub_chunk = SimpleNamespace(key=0, crs=None, cameras=[])

            with patch.object(orch_mod, "Metashape", fake_ms):
                tasks, stages, status_file = orch_mod.build_centralized_cluster_batch_tasks(
                    chunk=stub_chunk,
                    images_dir=img_dir,
                    output_dir=out_dir,
                    project_name="SiteA",
                    rel_psx="Result/SiteA/SiteA.psx",
                    network_path=net_root,
                    survey_physics={"has_gps": True, "relief_ratio": 0.1, "shutter": "rolling", "utm_epsg": 32648},
                )

            self.assertEqual(fake_ms.app.settings.network_path, "//PREVIOUS/Root")
            self.assertTrue(status_file.endswith("_autometashape_status.json"))

            names = [t.name for t in tasks]
            expected_seq = [
                "RunScript",
                "MatchPhotos",
                "AlignCameras",
                "RunScript",
                "BuildDepthMaps",
                "BuildModel",
                "BuildUV",
                "BuildTexture",
                "BuildOrthomosaic",
                "ExportModel",
                "ExportRaster",
                "RunScript",
            ]
            self.assertEqual(names, expected_seq)
            self.assertEqual(len(tasks), len(stages))

            # First RunScript = ingest (gpu=False), second = post_align (gpu=True), last = finalize (gpu=False)
            self.assertIn("run_centralized_ingest_stage", tasks[0].params["code"])
            self.assertFalse(tasks[0].gpu_support)
            self.assertIn("run_centralized_post_align_stage", tasks[3].params["code"])
            self.assertTrue(tasks[3].gpu_support)
            self.assertIn("run_centralized_finalize_stage", tasks[-1].params["code"])

            # All heavy native tasks enable subdivide_task=True
            for t in tasks:
                if t.name in ("MatchPhotos", "AlignCameras", "BuildDepthMaps", "BuildModel", "BuildOrthomosaic"):
                    self.assertTrue(t.subdivide_task)

            # Empty stub got fallback UTM 32648 -> ortho_is_metric=True -> resolution=0.05 preserved
            ortho_task = next(t for t in tasks if t.name == "BuildOrthomosaic")
            self.assertAlmostEqual(ortho_task.params["resolution"], 0.05)
            self.assertIn("48N", ortho_task.projection.crs.name)

            # Export paths strictly cluster-relative POSIX (never submitter CWD/absolute local paths)
            exp_model = next(t for t in tasks if t.name == "ExportModel")
            exp_raster = next(t for t in tasks if t.name == "ExportRaster")
            self.assertEqual(exp_model.params["path"], "Result/SiteA/SiteA.obj")
            self.assertEqual(exp_raster.params["path"], "Result/SiteA/SiteA_orthomosaic.tif")

            # Existing projected CRS on chunk must NEVER be overridden by fallback_utm_epsg
            proj_crs = _make_fake_crs('PROJCS["WGS 84 / UTM zone 49N",UNIT["metre",1]]', "WGS 84 / UTM zone 49N")
            proj_chunk = SimpleNamespace(key=0, crs=proj_crs, cameras=[])
            with patch.object(orch_mod, "Metashape", fake_ms):
                proj_tasks, _, _ = orch_mod.build_centralized_cluster_batch_tasks(
                    chunk=proj_chunk,
                    images_dir=img_dir,
                    output_dir=out_dir,
                    project_name="SiteA",
                    rel_psx="Result/SiteA/SiteA.psx",
                    network_path=net_root,
                    needs_ingest=False,
                    needs_match_align=False,
                    needs_post_align=True,
                    survey_physics={"has_gps": True, "utm_epsg": 32648},
                )
            self.assertEqual(proj_tasks[0].name, "RunScript")
            self.assertIn("run_centralized_post_align_stage", proj_tasks[0].params["code"])
            ortho_proj_t = next(t for t in proj_tasks if t.name == "BuildOrthomosaic")
            self.assertIn("49N", ortho_proj_t.projection.crs.name)

            # Non-GPS survey omits BuildOrthomosaic & ExportRaster when build_orthomosaic is None
            with patch.object(orch_mod, "Metashape", fake_ms):
                nogps_tasks, _, _ = orch_mod.build_centralized_cluster_batch_tasks(
                    chunk=stub_chunk,
                    images_dir=img_dir,
                    output_dir=out_dir,
                    project_name="SiteA",
                    rel_psx="Result/SiteA/SiteA.psx",
                    network_path=net_root,
                    survey_physics={"has_gps": False, "relief_ratio": 0.0, "shutter": "mechanical"},
                )
            self.assertNotIn("BuildOrthomosaic", [t.name for t in nogps_tasks])
            self.assertNotIn("ExportRaster", [t.name for t in nogps_tasks])

            # Resuming with an existing dense cloud still emits ExportPointCloud when build_point_cloud=False
            pc_chunk = SimpleNamespace(key=0, crs=proj_crs, cameras=[], point_cloud=SimpleNamespace(point_count=5000))
            with patch.object(orch_mod, "Metashape", fake_ms):
                pc_tasks, _, _ = orch_mod.build_centralized_cluster_batch_tasks(
                    chunk=pc_chunk,
                    images_dir=img_dir,
                    output_dir=out_dir,
                    project_name="SiteA",
                    rel_psx="Result/SiteA/SiteA.psx",
                    network_path=net_root,
                    needs_ingest=False,
                    needs_match_align=False,
                    needs_post_align=False,
                    build_depth_maps=False,
                    build_point_cloud=False,
                    build_mesh=False,
                    build_texture=False,
                    build_dem=False,
                    build_orthomosaic=False,
                    export_obj=False,
                    export_ortho=False,
                    export_point_cloud=True,
                )
            self.assertIn("ExportPointCloud", [t.name for t in pc_tasks])

            # If toNetworkTask raises mid-batch, settings.network_path is still restored cleanly
            fake_ms.Tasks.BuildModel = MagicMock(side_effect=RuntimeError("boom"))
            with patch.object(orch_mod, "Metashape", fake_ms):
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    orch_mod.build_centralized_cluster_batch_tasks(
                        chunk=stub_chunk,
                        images_dir=img_dir,
                        output_dir=out_dir,
                        project_name="SiteA",
                        rel_psx="Result/SiteA/SiteA.psx",
                        network_path=net_root,
                    )
            self.assertEqual(fake_ms.app.settings.network_path, "//PREVIOUS/Root")

    def test_centralized_worker_stages_and_chunk_key_reconciliation(self) -> None:
        """Worker ingest, post-align ICP/chunk-reconcile, finalize, and shared path guards work cleanly."""
        with tempfile.TemporaryDirectory() as net_root:
            img_dir = os.path.join(net_root, "Raw", "SiteB")
            out_dir = os.path.join(net_root, "Result", "SiteB")
            local_only = os.path.join(net_root, "missing_local_dir")
            os.makedirs(img_dir, exist_ok=True)
            os.makedirs(out_dir, exist_ok=True)
            p1 = os.path.join(img_dir, "DJI_001.JPG")
            p2 = os.path.join(img_dir, "DJI_002.JPG")
            for p in (p1, p2):
                with open(p, "wb") as f:
                    f.write(b"jpg")

            # _resolve_shared_images_dir rejects missing dir even if non-UNC AUTOMETASHAPE_SOURCE_ROOT exists
            empty_ms = SimpleNamespace(app=SimpleNamespace(settings=SimpleNamespace(network_path="")))
            with (
                patch.dict(os.environ, {"AUTOMETASHAPE_SOURCE_ROOT": net_root}, clear=False),
                patch.object(cs_mod, "Metashape", empty_ms),
            ):
                with self.assertRaises(FileNotFoundError):
                    cs_mod._resolve_shared_images_dir(local_only, rel_images="", source_rel="Raw/SiteB")

            # Ingest stage end-to-end with mocked core operations
            psx_abs = os.path.join(out_dir, "SiteB.psx")
            stub_ch = SimpleNamespace(key=0, label="Production_Reconstruction", cameras=[], meta={})
            saved_calls: list[str] = []
            doc_obj = SimpleNamespace(
                path=psx_abs,
                read_only=True,
                chunk=stub_ch,
                chunks=[stub_ch],
                save=lambda p=None: saved_calls.append(p or psx_abs),
                remove=lambda x: stub_ch.cameras.clear(),
            )

            def _fake_add(paths):
                for idx, _p in enumerate(paths):
                    stub_ch.cameras.append(SimpleNamespace(key=idx, transform=None, enabled=True))

            stub_ch.addPhotos = _fake_add
            fake_ms = SimpleNamespace(
                app=SimpleNamespace(settings=SimpleNamespace(network_path=net_root), document=doc_obj)
            )
            fake_pipe = SimpleNamespace(
                _apply_rolling_shutter_to_chunk=MagicMock(return_value=(2, 0)),
                _get_chunk_meta=lambda ch, k: str(ch.meta.get(k, "")).strip(),
                _set_chunk_meta=lambda ch, k, v: ch.meta.__setitem__(k, v),
            )

            try:
                with (
                    patch.object(cs_mod, "Metashape", fake_ms),
                    patch.dict(sys.modules, {"autometashape.core.pipeline": fake_pipe}),
                    patch.object(cs_mod, "filter_image_quality", return_value=0) as mock_fq,
                    patch.object(cs_mod, "sanitize_camera_gps") as mock_sgps,
                    patch.object(cs_mod, "normalize_flight_takeoff_z0", return_value={"anchor_z0": 12.5}) as mock_z0,
                ):
                    res_ing = cs_mod.run_centralized_ingest_stage(
                        images_dir=img_dir,
                        rel_images="Raw/SiteB",
                        rel_psx="Result/SiteB/SiteB.psx",
                        output_dir=out_dir,
                        rel_output="Result/SiteB",
                        network_path=net_root,
                    )
                self.assertEqual(res_ing["photos"], 2)
                self.assertEqual(len(stub_ch.cameras), 2)
                self.assertEqual(stub_ch.meta["_autometashape_takeoff_anchor_z0"], "12.500000")
                mock_fq.assert_called_once()
                mock_sgps.assert_called_once()
                mock_z0.assert_called_once()
                self.assertTrue(saved_calls)

                # Post-align stage fails cleanly if < 2 aligned cameras
                with (
                    patch.object(cs_mod, "Metashape", fake_ms),
                    patch.dict(sys.modules, {"autometashape.core.pipeline": fake_pipe}),
                ):
                    with self.assertRaisesRegex(RuntimeError, "< 2 required"):
                        cs_mod.run_centralized_post_align_stage(rel_psx="Result/SiteB/SiteB.psx", network_path=net_root)

                # Align 2 cameras; ICP bridge key shift (0 -> 3) triggers reconcile_staged_psx_chunk_id + reopen
                for cam in stub_ch.cameras:
                    cam.transform = object()
                merged_ch = SimpleNamespace(
                    key=3,
                    label="Production_Reconstruction",
                    cameras=list(stub_ch.cameras),
                    meta={"_autometashape_takeoff_anchor_z0": "12.500000", "_autometashape_icp_merged_bounds": "1"},
                )
                reconciled_ch = SimpleNamespace(
                    key=0,
                    label="Production_Reconstruction",
                    cameras=list(stub_ch.cameras),
                    meta={},
                )
                lifecycle: list[str] = []
                persisted_meta: dict[str, str] = {}

                def _fake_save(p=None) -> None:
                    saved_calls.append(p or psx_abs)
                    if doc_obj.chunk is not None and isinstance(getattr(doc_obj.chunk, "meta", None), dict):
                        persisted_meta.clear()
                        persisted_meta.update(doc_obj.chunk.meta)

                def _fake_clear() -> None:
                    lifecycle.append("clear")
                    doc_obj.chunks = []
                    doc_obj.chunk = None

                def _fake_open(_p, **_kw) -> None:
                    lifecycle.append("open")
                    reconciled_ch.meta = dict(persisted_meta)
                    doc_obj.chunks = [reconciled_ch]
                    doc_obj.chunk = reconciled_ch

                doc_obj.save = _fake_save
                doc_obj.clear = _fake_clear
                doc_obj.open = _fake_open

                def _fake_bridge(**kwargs):
                    lifecycle.append(f"anchor={kwargs['anchor_z0']}")
                    doc_obj.chunks = [merged_ch]
                    doc_obj.chunk = merged_ch
                    return merged_ch, {"triggered": True, "accepted": 1}

                fake_pipe_full = SimpleNamespace(
                    _apply_rolling_shutter_to_chunk=MagicMock(return_value=(2, 0)),
                    _get_chunk_meta=lambda ch, k: str(ch.meta.get(k, "")).strip(),
                    _set_chunk_meta=lambda ch, k, v: ch.meta.__setitem__(k, v),
                )
                with (
                    patch.object(cs_mod, "Metashape", fake_ms),
                    patch.dict(sys.modules, {"autometashape.core.pipeline": fake_pipe_full}),
                    patch.object(cs_mod, "zero_unstable_lens_params") as mock_zero,
                    patch.object(
                        cs_mod,
                        "classify_and_quarantine_islands",
                        return_value={"main_island": [0, 1], "quarantined_keys": [], "bridge_candidates": [[9]]},
                    ),
                    patch.object(cs_mod, "find_unaligned_overlapping_groups", return_value=[]),
                    patch.object(cs_mod, "bridge_disconnected_islands", side_effect=_fake_bridge),
                    patch.object(
                        cs_mod,
                        "reconcile_staged_psx_chunk_id",
                        side_effect=lambda **kw: (
                            lifecycle.append(f"reconcile={kw['target_chunk_id']}") or (True, "3", "0")
                        ),
                    ),
                    patch.object(cs_mod, "auto_crop_camera_gps_square") as mock_crop,
                ):
                    res_pa = cs_mod.run_centralized_post_align_stage(
                        images_dir=img_dir,
                        rel_psx="Result/SiteB/SiteB.psx",
                        output_dir=out_dir,
                        rel_output="Result/SiteB",
                        network_path=net_root,
                    )

                mock_zero.assert_called_once()
                # _autometashape_icp_merged_bounds == '1' must preserve ICP bounds without re-cropping
                mock_crop.assert_not_called()
                self.assertEqual(res_pa["chunk_key"], 0)
                self.assertIn("anchor=12.5", lifecycle)
                self.assertNotIn("clear", lifecycle)
                self.assertIn("reconcile=0", lifecycle)
                self.assertIn("open", lifecycle)
                self.assertEqual(reconciled_ch.meta.get("_autometashape_alignment_finalized"), "1")

                # Re-running post_align on already-finalized chunk 0 skips idempotently without ICP/reopen
                reconciled_ch.meta["_autometashape_alignment_finalized"] = "1"
                with (
                    patch.object(cs_mod, "Metashape", fake_ms),
                    patch.dict(sys.modules, {"autometashape.core.pipeline": fake_pipe_full}),
                    patch.object(cs_mod, "classify_and_quarantine_islands") as mock_audit_skip,
                    patch.object(cs_mod, "bridge_disconnected_islands") as mock_bridge_skip,
                ):
                    res_skip = cs_mod.run_centralized_post_align_stage(
                        images_dir=img_dir,
                        rel_psx="Result/SiteB/SiteB.psx",
                        output_dir=out_dir,
                        rel_output="Result/SiteB",
                        network_path=net_root,
                        target_chunk_key=0,
                    )
                self.assertTrue(res_skip.get("skipped"))
                mock_audit_skip.assert_not_called()
                mock_bridge_skip.assert_not_called()

                # Finalize stage writes completed/100.0 status sidecar
                status_out = os.path.join(out_dir, "_autometashape_status.json")
                with patch.object(cs_mod, "Metashape", fake_ms):
                    res_fin = cs_mod.run_centralized_finalize_stage(
                        status_file=status_out,
                        rel_status="Result/SiteB/_autometashape_status.json",
                        network_path=net_root,
                    )
                self.assertEqual(res_fin["status"], "completed")
                with open(status_out, "r", encoding="utf-8") as sf:
                    sdata = json.load(sf)
                self.assertEqual(sdata["status"], "completed")
                self.assertEqual(sdata["progress"], 100.0)
            finally:
                set_active_status_file(None)


class TestCentralizedSubmissionAndSupervisorDispatch(unittest.TestCase):
    """Tests for submit_cluster_batch --centralized and ClusterSupervisor --centralized dispatch."""

    def test_submit_batch_centralized_vs_independent_and_dual_share_fanout(self) -> None:
        """submit_batch dispatches centralized multi-task worker_limit=None while keeping independent intact."""

        class _Client:
            def connect(self, *_a, **_kw) -> None:
                pass

            def disconnect(self) -> None:
                pass

            def batchList(self) -> list[dict[str, object]]:
                return []

        with tempfile.TemporaryDirectory() as td:
            src_root = os.path.join(td, "src")
            res_root = os.path.join(td, "res")
            site1 = os.path.join(src_root, "BatchX", "Site1")
            site2 = os.path.join(src_root, "BatchX", "Site2")
            res1 = os.path.join(res_root, "BatchX", "Site1")
            res2 = os.path.join(res_root, "BatchX", "Site2")
            for sd, rd in ((site1, res1), (site2, res2)):
                os.makedirs(sd, exist_ok=True)
                os.makedirs(rd, exist_ok=True)
                with open(os.path.join(sd, "p1.jpg"), "wb") as f:
                    f.write(b"jpg")

            fake_ms = _build_fake_metashape_for_orchestrator()
            fake_ms.NetworkClient = _Client
            safe_calls: list[dict[str, object]] = []

            def _fake_safe(net_client, rel_psx, net_tasks, **kw):
                safe_calls.append({"rel_psx": rel_psx, "n_tasks": len(net_tasks), **kw})
                return len(safe_calls), False

            with (
                patch.object(scb_mod, "Metashape", fake_ms),
                patch.object(orch_mod, "Metashape", fake_ms),
                patch.object(scb_mod, "safe_create_cluster_batch", side_effect=_fake_safe),
                redirect_stdout(io.StringIO()),
            ):
                bid_cent = scb_mod.submit_batch(
                    images_dir=site1,
                    output_dir=res1,
                    project_name="Site1",
                    shared_root=res_root,
                    server_host="127.0.0.1:5840",
                    centralized=True,
                )
                bid_cap = scb_mod.submit_batch(
                    images_dir=site1,
                    output_dir=res1,
                    project_name="Site1",
                    shared_root=res_root,
                    server_host="127.0.0.1:5840",
                    centralized=True,
                    worker_limit=4,
                )
                bid_ind = scb_mod.submit_batch(
                    images_dir=site2,
                    output_dir=res2,
                    project_name="Site2",
                    shared_root=res_root,
                    server_host="127.0.0.1:5840",
                    centralized=False,
                )

            self.assertEqual(bid_cent, 1)
            self.assertIsNone(safe_calls[0]["worker_limit"])
            self.assertGreater(safe_calls[0]["n_tasks"], 1)
            self.assertFalse(safe_calls[0]["allow_hidden_ticket"])
            self.assertEqual(bid_cap, 2)
            self.assertEqual(safe_calls[1]["worker_limit"], 4)
            self.assertEqual(bid_ind, 3)
            self.assertEqual(safe_calls[2]["worker_limit"], 1)
            self.assertEqual(safe_calls[2]["n_tasks"], 1)

            # Dual-share main() fanout forwards centralized=True to all discovered projects
            topo_ok = {"valid": True, "errors": [], "warnings": [], "result_network_root": res_root}
            discovered = [
                SimpleNamespace(images_dir=site1, output_dir=res1, project_name="Site1", extra_args={}),
                SimpleNamespace(images_dir=site2, output_dir=res2, project_name="Site2", extra_args={}),
            ]
            fanout_calls: list[dict[str, object]] = []
            with (
                patch.object(scb_mod, "Metashape", object()),
                patch.object(scb_mod, "validate_dual_share_topology", return_value=topo_ok),
                patch.object(scb_mod, "discover_dual_share_projects", return_value=discovered),
                patch.object(scb_mod, "submit_batch", side_effect=lambda **kw: fanout_calls.append(kw) or 10),
                patch.object(
                    sys,
                    "argv",
                    [
                        "submit_cluster_batch.py",
                        "--source-share",
                        src_root,
                        "--result-share",
                        res_root,
                        "--centralized",
                        "--priority",
                        "90",
                        "--no-reexec",
                    ],
                ),
            ):
                rc = scb_mod.main()
            self.assertEqual(rc, 0)
            self.assertEqual(len(fanout_calls), 2)
            self.assertTrue(all(c["centralized"] is True and c["priority"] == 90 for c in fanout_calls))
            self.assertTrue(all(c["worker_limit"] is None for c in fanout_calls))

    def test_supervisor_run_concurrent_queue_dispatches_centralized_batches(self) -> None:
        """ClusterSupervisor.run_concurrent_queue submits multi-task centralized batches with worker_limit=None."""
        with tempfile.TemporaryDirectory() as td:
            src1 = os.path.join(td, "src", "Proj1")
            res1 = os.path.join(td, "res", "Proj1")
            os.makedirs(src1, exist_ok=True)
            os.makedirs(res1, exist_ok=True)
            with open(os.path.join(src1, "a.jpg"), "wb") as f:
                f.write(b"jpg")

            fake_ms = _build_fake_metashape_for_orchestrator()
            fake_client = MagicMock()
            fake_client.workerList.return_value = {"workers": []}
            fake_client.batchInfo.return_value = {"batch_id": 77, "state": "completed", "error_count": 0}
            fake_ms.NetworkClient = lambda: fake_client

            sup = sup_mod.ClusterSupervisor(min_headroom_gb=0.01, concurrent=True)
            sup.add_job(
                images_dir=src1,
                output_dir=res1,
                project_name="Proj1",
                extra_args={"network_enable": True, "network_path": td, "centralized": True},
            )
            dispatched: list[dict[str, object]] = []

            def _fake_safe(net_client, rel_psx, net_tasks, **kw):
                dispatched.append({"rel_psx": rel_psx, "n_tasks": len(net_tasks), **kw})
                return 77, False

            with (
                patch.object(sup_mod, "Metashape", fake_ms),
                patch.object(orch_mod, "Metashape", fake_ms),
                patch.object(sup_mod, "safe_create_cluster_batch", side_effect=_fake_safe),
                patch.object(sup_mod, "verify_project_deliverables", return_value={"status": "PASS", "errors": []}),
                patch("shutil.disk_usage", return_value=SimpleNamespace(free=500 * (1024**3))),
                patch("time.sleep"),
                redirect_stdout(io.StringIO()),
            ):
                summary = sup.run_concurrent_queue()

            self.assertEqual(summary["completed_jobs"], 1)
            self.assertEqual(len(dispatched), 1)
            self.assertIsNone(dispatched[0]["worker_limit"])
            self.assertGreater(dispatched[0]["n_tasks"], 1)

    def test_centralized_worker_network_root_ignores_stale_registry_network_path(self) -> None:
        """Verify live doc.path and reachable network_path beat stale Metashape.app.settings.network_path."""
        with tempfile.TemporaryDirectory() as td:
            active_root = os.path.join(td, "DATA")
            stale_existing = os.path.join(td, "stale_existing")
            stale_missing = os.path.join(td, "deleted_catp_share")
            img_dir = os.path.join(active_root, "leman", "images")
            out_dir = os.path.join(active_root, "leman", "Result_Centralized")
            os.makedirs(img_dir, exist_ok=True)
            os.makedirs(out_dir, exist_ok=True)
            os.makedirs(stale_existing, exist_ok=True)
            with open(os.path.join(img_dir, "DJI_001.JPG"), "wb") as f:
                f.write(b"jpg")

            psx_abs = os.path.join(out_dir, "leman.psx")
            rel_psx = "leman/Result_Centralized/leman.psx"

            # Case 1: Deleted settings.network_path with empty doc.path falls back to reachable payload network_path
            ms_missing_reg = SimpleNamespace(
                app=SimpleNamespace(
                    document=SimpleNamespace(path=""),
                    settings=SimpleNamespace(network_path=stale_missing),
                )
            )
            with (
                patch.object(cs_mod, "Metashape", ms_missing_reg),
                patch.dict(os.environ, {"AUTOMETASHAPE_WORKER_ROOT": ""}, clear=False),
            ):
                self.assertEqual(
                    cs_mod._get_worker_network_root(active_root, rel_psx=rel_psx),
                    os.path.normpath(active_root),
                )

            # Case 2: Live open doc.path overrides even a STILL-EXISTING stale settings.network_path
            ms_existing_stale = SimpleNamespace(
                app=SimpleNamespace(
                    document=SimpleNamespace(path=psx_abs),
                    settings=SimpleNamespace(network_path=stale_existing),
                )
            )
            with (
                patch.object(cs_mod, "Metashape", ms_existing_stale),
                patch.dict(os.environ, {"AUTOMETASHAPE_WORKER_ROOT": ""}, clear=False),
            ):
                self.assertEqual(
                    cs_mod._get_worker_network_root(active_root, rel_psx=rel_psx),
                    os.path.normpath(active_root),
                )

            # Case 3: run_centralized_ingest_stage writes status to active_root, not stale_existing or stale_missing
            stub_ch = SimpleNamespace(key=0, label="Chunk", cameras=[], meta={})
            stub_ch.addPhotos = lambda paths: [
                stub_ch.cameras.append(SimpleNamespace(key=i, transform=None, enabled=True)) for i in range(len(paths))
            ]
            doc_obj = SimpleNamespace(
                path=psx_abs,
                read_only=False,
                chunk=stub_ch,
                chunks=[stub_ch],
                save=lambda *_a: None,
                remove=lambda *_a: None,
            )
            ms_ingest = SimpleNamespace(
                app=SimpleNamespace(
                    document=doc_obj,
                    settings=SimpleNamespace(network_path=stale_missing),
                )
            )
            fake_pipe = SimpleNamespace(
                _apply_rolling_shutter_to_chunk=MagicMock(return_value=(1, 0)),
                _get_chunk_meta=lambda ch, k: str(ch.meta.get(k, "")).strip(),
                _set_chunk_meta=lambda ch, k, v: ch.meta.__setitem__(k, v),
            )
            with (
                patch.object(cs_mod, "Metashape", ms_ingest),
                patch.dict(os.environ, {"AUTOMETASHAPE_WORKER_ROOT": ""}, clear=False),
                patch.dict(sys.modules, {"autometashape.core.pipeline": fake_pipe}),
                patch.object(cs_mod, "filter_image_quality", return_value=0),
                patch.object(cs_mod, "sanitize_camera_gps"),
                patch.object(cs_mod, "normalize_flight_takeoff_z0", return_value={"anchor_z0": 10.0}),
            ):
                cs_mod.run_centralized_ingest_stage(
                    images_dir=img_dir,
                    rel_images="leman/images",
                    rel_psx=rel_psx,
                    output_dir=out_dir,
                    rel_output="leman/Result_Centralized",
                    network_path=active_root,
                    rel_status="leman/Result_Centralized/_autometashape_status.json",
                )
            self.assertTrue(os.path.isfile(os.path.join(out_dir, "_autometashape_status.json")))
            self.assertFalse(os.path.exists(stale_missing))


if __name__ == "__main__":
    unittest.main()
