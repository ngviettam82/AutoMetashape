# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Wave H whole-repo hardening regression tests covering Round-6 Core and Cluster fixes."""

from __future__ import annotations

import inspect
import io
import json
import math
import os
import runpy
import stat
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_TESTS_DIR, ".."))
_SCRIPTS_DIR = os.path.join(_REPO_ROOT, "scripts")
_SOURCE_DIR = os.path.join(_REPO_ROOT, "source")

for p in (_REPO_ROOT, _SCRIPTS_DIR, _SOURCE_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from autometashape.cluster import abort as abort_mod  # noqa: E402
from autometashape.cluster import dual_share as ds_mod  # noqa: E402
from autometashape.cluster import hardware as hw_mod  # noqa: E402
from autometashape.cluster import orchestrator as orch_mod  # noqa: E402
from autometashape.cluster import staging as stg_mod  # noqa: E402
from autometashape.cluster import supervisor as sup_mod  # noqa: E402
from autometashape.cluster import updater as updater_mod  # noqa: E402
from autometashape.core import alignment_hygiene as ah_mod  # noqa: E402
from autometashape.core import crs_utils as crs_mod  # noqa: E402
from autometashape.core import export as export_mod  # noqa: E402
from autometashape.core import filtering as flt_mod  # noqa: E402
from autometashape.core import icp_bridge as icp_mod  # noqa: E402
from autometashape.core import pipeline as pipe_mod  # noqa: E402
from autometashape.core import telemetry as tel_mod  # noqa: E402
from autometashape.core import verification as ver_mod  # noqa: E402
from autometashape.ipc import protocol as ipc_mod  # noqa: E402

from scripts import cluster_abort as cabort_mod  # noqa: E402
from scripts import cluster_monitor as mon_mod  # noqa: E402
from scripts import cluster_utils as cu_mod  # noqa: E402
from scripts import launch_worker as lw_mod  # noqa: E402
from scripts import manage_queue as mq_mod  # noqa: E402
from scripts import metashape_reconstruction as mr_mod  # noqa: E402
from scripts import submit_cluster_batch as scb_mod  # noqa: E402
from scripts import update_fleet as uf_mod  # noqa: E402
from tools import check_licenses as chk_lic_mod  # noqa: E402
from tools.skills import cli as skills_cli  # noqa: E402

_WGS84_WKT = (
    'GEOGCS["WGS 84",DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563]],UNIT["degree",0.0174532925199433]]'
)
_UTM48N_WKT = 'PROJCS["WGS 84 / UTM zone 48N",GEOGCS["WGS 84",DATUM["WGS_1984"]],PROJECTION["Transverse_Mercator"],UNIT["metre",1]]'
_FTUS_WKT = 'PROJCS["NAD83 / California zone 3 (ftUS)",GEOGCS["NAD83"],PROJECTION["Lambert_Conformal_Conic_2SP"],UNIT["US survey foot",0.3048006096012192]]'
_EGM96_COMPOUND_WKT = (
    'COMPD_CS["WGS 84 + EGM96 height",'
    'GEOGCS["WGS 84",DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563]],UNIT["degree",0.0174532925199433]],'
    'VERT_CS["EGM96 height",VERT_DATUM["EGM96 geoid",2005],UNIT["metre",1]]]'
)


class _Vec:
    """Minimal 3D/4D vector stub matching Metashape.Vector attributes."""

    def __init__(self, coords: list[float] | tuple[float, ...]) -> None:
        self.x = float(coords[0])
        self.y = float(coords[1])
        self.z = float(coords[2]) if len(coords) > 2 else 0.0
        self.w = float(coords[3]) if len(coords) > 3 else 1.0


class _IdentMat:
    """Identity 3x3/4x4 matrix stub supporting matrix-vector and matrix-matrix products."""

    def __init__(self, rows: object = None) -> None:
        self.rows = rows

    def mulp(self, v: _Vec) -> _Vec:
        return _Vec([v.x, v.y, v.z])

    def t(self) -> _IdentMat:
        return self

    def __mul__(self, other: object) -> object:
        if hasattr(other, "x"):
            return _Vec([other.x, other.y, other.z])
        return self


class _FakeCrs:
    """CRS stub with mutable WKT support to emulate in-place Metashape CRS mutation."""

    def __init__(self, wkt: str, name: str = "FakeCRS") -> None:
        self.wkt = wkt
        self.name = name

    def project(self, pt: _Vec) -> _Vec:
        if "32648" in self.wkt or "UTM zone 48N" in self.wkt:
            return _Vec([pt.x + 685000.0, pt.y + 1194000.0, pt.z])
        if "GEOCCS" in self.wkt:
            return _Vec([6378137.0 + pt.z, 0.0, 0.0])
        return _Vec([106.7 + pt.x / 111320.0, 10.8 + pt.y / 111320.0, pt.z])


class TestWaveHCoreHardening(unittest.TestCase):
    """Tests for Wave H Round-6 Core photogrammetry & pipeline fixes."""

    def test_import_reference_reprojects_unchanged_cameras_after_crs_mutation(self) -> None:
        """_import_reference_safely reprojects pre-existing geotagged cameras when chunk CRS is overwritten."""
        shared_crs = _FakeCrs(_WGS84_WKT, "WGS 84")
        cam_keep = SimpleNamespace(
            key=1,
            meta={},
            reference=SimpleNamespace(
                location=_Vec([106.7, 10.8, 50.0]), accuracy=_Vec([5.0, 5.0, 10.0]), enabled=True
            ),
        )
        cam_null = SimpleNamespace(
            key=2,
            meta={},
            reference=SimpleNamespace(location=_Vec([0.0, 0.0, 0.0]), accuracy=_Vec([5.0, 5.0, 10.0]), enabled=True),
        )
        cam_updated = SimpleNamespace(
            key=3,
            meta={},
            reference=SimpleNamespace(
                location=_Vec([106.7, 10.8, 50.0]), accuracy=_Vec([5.0, 5.0, 10.0]), enabled=True
            ),
        )

        def _fake_import_reference(**_kwargs: object) -> None:
            # Emulate Metashape 2.2.2 mutating chunk.crs in-place while leaving unchanged cameras in degrees
            shared_crs.wkt = _UTM48N_WKT
            shared_crs.name = "WGS 84 / UTM zone 48N"
            cam_updated.reference.location = _Vec([685900.0, 1194400.0, 48.0])

        chunk = SimpleNamespace(
            crs=shared_crs,
            camera_crs=None,
            cameras=[cam_keep, cam_null, cam_updated],
            importReference=_fake_import_reference,
        )

        def _fake_transform(loc: _Vec, src_crs: _FakeCrs, dst_crs: _FakeCrs) -> _Vec:
            self.assertIn("WGS 84", src_crs.wkt)
            self.assertIn("UTM zone 48N", dst_crs.wkt)
            return _Vec([685864.13, 1194382.27, float(loc.z)])

        class _FakeCoordSys:
            def __init__(self, wkt: str) -> None:
                self.wkt = wkt
                self.name = wkt

            transform = staticmethod(_fake_transform)

        fake_ms = SimpleNamespace(
            ReferenceFormat=SimpleNamespace(ReferenceFormatCSV=1, ReferenceFormatXML=2),
            CoordinateSystem=_FakeCoordSys,
            Vector=_Vec,
        )
        with tempfile.TemporaryDirectory() as td:
            csv_p = os.path.join(td, "gcp.csv")
            with open(csv_p, "w", encoding="utf-8") as f:
                f.write("name,x,y,z\nGCP1,685864,1194382,12\n")
            with patch.object(pipe_mod, "Metashape", fake_ms):
                pipe_mod._import_reference_safely(chunk, csv_p, crs_str="EPSG::32648", create_markers=True)

        self.assertAlmostEqual(cam_keep.reference.location.x, 685864.13, places=2)
        self.assertAlmostEqual(cam_keep.reference.location.y, 1194382.27, places=2)
        self.assertNotIn("_autometashape_external_ref", cam_keep.meta)
        # Null Island skipped
        self.assertEqual((cam_null.reference.location.x, cam_null.reference.location.y), (0.0, 0.0))
        # Updated camera preserved & tagged
        self.assertAlmostEqual(cam_updated.reference.location.x, 685900.0, places=2)
        self.assertEqual(cam_updated.meta.get("_autometashape_external_ref"), "1")

    def test_camera_and_marker_crs_helpers_and_consumers(self) -> None:
        """Distinct chunk.camera_crs and chunk.marker_crs override chunk.crs cleanly and ignore bare MagicMocks."""
        # Auto MagicMock child must fall back to chunk.crs
        mock_chunk = MagicMock()
        utm_crs = _FakeCrs(_UTM48N_WKT, "UTM48N")
        mock_chunk.crs = utm_crs
        self.assertIs(crs_mod.get_camera_crs(mock_chunk), utm_crs)
        self.assertIs(crs_mod.get_marker_crs(mock_chunk), utm_crs)

        wgs_crs = _FakeCrs(_WGS84_WKT, "WGS84")
        ft_crs = _FakeCrs(_FTUS_WKT, "CA_ftUS")
        # chunk.crs is UTM48N while camera_crs is WGS84 (standard mixed GUI chunk config)
        cam_ref_vec = _Vec([106.7 + 10.0 / 111320.0, 10.8 + 20.0 / 111320.0, 50.0])
        cam = SimpleNamespace(
            key=1,
            enabled=True,
            transform=_IdentMat(),
            center=_Vec([10.0, 20.0, 50.0]),
            reference=SimpleNamespace(enabled=True, location=cam_ref_vec, accuracy=_Vec([10.0, 10.0, 10.0])),
            photo=SimpleNamespace(path="", meta={"DJI/RelativeAltitude": "40.0", "DJI/AbsoluteAltitude": "50.0"}),
            meta={},
        )
        ch = SimpleNamespace(
            crs=utm_crs,
            camera_crs=wgs_crs,
            marker_crs=ft_crs,
            transform=SimpleNamespace(matrix=_IdentMat(), scale=1.0),
            region=SimpleNamespace(rot=_IdentMat(), center=_Vec([0, 0, 0]), size=_Vec([10, 10, 10])),
            cameras=[cam],
            markers=[
                SimpleNamespace(reference=SimpleNamespace(enabled=True, location=_Vec([2000000.0, 6000000.0, 100.0])))
            ],
        )

        # alignment_hygiene._compute_camera_gps_residual_vec uses camera_crs (WGS84), NOT UTM meters
        res_vec = ah_mod._compute_camera_gps_residual_vec(ch, cam)
        self.assertIsNotNone(res_vec)
        assert res_vec is not None
        self.assertLess(res_vec[3], 1.0)
        self.assertLess(abs(res_vec[2]), 0.1)

        # filtering.auto_crop_camera_gps_square skips Null Island because camera_crs is angular WGS84
        crop_cams = [
            SimpleNamespace(
                enabled=True,
                transform=_IdentMat(),
                center=_Vec([10.0, 20.0, 50.0]),
                reference=SimpleNamespace(enabled=True, location=_Vec([106.7, 10.8, 50.0])),
            ),
            SimpleNamespace(
                enabled=True,
                transform=_IdentMat(),
                center=_Vec([25.0, 35.0, 50.0]),
                reference=SimpleNamespace(enabled=True, location=_Vec([106.701, 10.801, 50.0])),
            ),
            SimpleNamespace(
                enabled=True,
                transform=_IdentMat(),
                center=_Vec([1000.0, 1000.0, 50.0]),
                reference=SimpleNamespace(enabled=True, location=_Vec([0.0, 0.0, 0.0])),
            ),
        ]
        ch_crop = SimpleNamespace(
            crs=utm_crs,
            camera_crs=wgs_crs,
            cameras=crop_cams,
            tie_points=None,
            transform=SimpleNamespace(matrix=_IdentMat(), scale=1.0),
            region=SimpleNamespace(rot=_IdentMat(), center=_Vec([0.0, 0.0, 0.0]), size=_Vec([0.0, 0.0, 0.0])),
        )
        with (
            patch.object(flt_mod, "Metashape", SimpleNamespace(Vector=_Vec, Matrix=_IdentMat)),
            redirect_stdout(io.StringIO()),
        ):
            self.assertTrue(flt_mod.auto_crop_camera_gps_square(ch_crop, padding=0.05))
        self.assertLess(ch_crop.region.size.x, 100.0)

        # pipeline._select_metric_projection and export._build_metric_ortho_projection use marker_crs when cameras have no GPS
        xform_calls: list[tuple[object, object]] = []

        class _FakeCS:
            def __init__(self, spec: str) -> None:
                self.wkt = _UTM48N_WKT if "326" in spec else _WGS84_WKT
                self.name = spec

            @staticmethod
            def transform(pt: _Vec, src: object, _dst: object) -> _Vec:
                xform_calls.append((src, getattr(pt, "x", None)))
                return _Vec([106.7, 10.8, 50.0])

        ch_markers_only = SimpleNamespace(
            crs=_FakeCrs('GEOGCS["WGS 84",UNIT["degree",0.01745329]]', "WGS84"),
            camera_crs=ft_crs,
            marker_crs=ft_crs,
            cameras=[],
            markers=ch.markers,
            transform=None,
        )
        fake_ms = SimpleNamespace(
            OrthoProjection=lambda: SimpleNamespace(crs=None),
            CoordinateSystem=_FakeCS,
        )
        with patch.object(pipe_mod, "Metashape", fake_ms), patch.object(export_mod, "Metashape", fake_ms):
            _proj, tgt_p, _ = pipe_mod._select_metric_projection(ch_markers_only, "Ortho")
            proj_e = export_mod._build_metric_ortho_projection(ch_markers_only)

        self.assertIsNotNone(tgt_p)
        self.assertIs(xform_calls[0][0], ft_crs)
        self.assertIs(xform_calls[1][0], ft_crs)
        self.assertIn("32648", proj_e.crs.name)

    def test_icp_bridge_rolling_shutter_and_rescue_chunk_camera_crs(self) -> None:
        """icp_bridge uses get_camera_crs for tie-point ground altitude check and rescue chunk setup."""
        ft_crs = _FakeCrs(_FTUS_WKT, "ftUS")
        ft_to_m = 1200.0 / 3937.0
        # Camera at 10m AGL (10m MSL vs tie-point ground 0m), stored in ftUS in both camera ref and tie projection
        cams = [
            SimpleNamespace(
                reference=SimpleNamespace(location=_Vec([0.0, 0.0, 10.0 / ft_to_m])),
                photo=SimpleNamespace(meta={}),
            )
            for _ in range(5)
        ]
        tps = [SimpleNamespace(valid=True, coord=_Vec([0.0, 0.0, 0.0, 1.0])) for _ in range(25)]
        ch = SimpleNamespace(
            crs=_FakeCrs(_WGS84_WKT, "WGS84"),
            camera_crs=ft_crs,
            cameras=cams,
            tie_points=SimpleNamespace(points=tps),
            transform=SimpleNamespace(matrix=_IdentMat()),
        )
        with patch.object(icp_mod, "Metashape", SimpleNamespace(Vector=_Vec)):
            # 10m < 25m threshold -> True (even when chunk.crs is geographic meters and camera_crs is ftUS)
            self.assertTrue(icp_mod._should_disable_island_rolling_shutter(ch, True))
            # Raise camera altitude to 60m AGL -> False (60m >= 25m)
            for c in cams:
                c.reference.location = _Vec([0.0, 0.0, 60.0 / ft_to_m])
            self.assertFalse(icp_mod._should_disable_island_rolling_shutter(ch, True))

        # Verify bridge_disconnected_islands copies orig_chunk.camera_crs onto _ICP_Rescue_1 and keeps WGS84 coords
        with tempfile.TemporaryDirectory() as td:
            img_p = os.path.join(td, "res_001.jpg")
            with open(img_p, "wb") as f:
                f.write(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9")
            utm_crs = _FakeCrs(_UTM48N_WKT, "UTM48N")
            wgs_crs = _FakeCrs(_WGS84_WKT, "WGS84")

            created_chunks: list[SimpleNamespace] = []

            def _make_cam(k: int, al: bool) -> SimpleNamespace:
                return SimpleNamespace(
                    key=k,
                    enabled=True,
                    transform=_IdentMat() if al else None,
                    center=_Vec([0.0, 0.0, 50.0]) if al else None,
                    sensor=SimpleNamespace(key=1, width=32, height=32, focal_length=4.0, pixel_width=0.001, meta={}),
                    photo=SimpleNamespace(path=img_p if not al else os.path.join(td, f"m_{k}.jpg"), meta={}),
                    reference=SimpleNamespace(
                        enabled=True, location=_Vec([106.7, 10.8, 50.0]), accuracy=_Vec([5.0, 5.0, 5.0])
                    ),
                    meta={},
                )

            main_cams = [_make_cam(i, True) for i in range(1, 5)]
            unaligned_cams = [_make_cam(k, False) for k in (99, 100, 101)]
            for idx_u, uc in enumerate(unaligned_cams):
                u_path = os.path.join(td, f"new_unseen_{idx_u}.jpg")
                with open(u_path, "wb") as uf:
                    uf.write(b"\xff\xd8\xff\xd9")
                uc.photo.path = u_path
            orig_ch = SimpleNamespace(
                key=1,
                label="Orig",
                crs=utm_crs,
                camera_crs=wgs_crs,
                marker_crs=utm_crs,
                cameras=main_cams + unaligned_cams,
                sensors=[main_cams[0].sensor],
                markers=[],
                meta={},
                transform=SimpleNamespace(matrix=_IdentMat(), scale=1.0),
                region=SimpleNamespace(rot=_IdentMat(), center=_Vec([0, 0, 0]), size=_Vec([10, 10, 10])),
                optimizeCameras=lambda **_kw: None,
            )

            def _copy_chunk() -> SimpleNamespace:
                c = SimpleNamespace(
                    key=len(created_chunks) + 10,
                    label="Copy",
                    crs=utm_crs,
                    camera_crs=wgs_crs,
                    cameras=[SimpleNamespace(**vars(mc)) for mc in main_cams],
                    sensors=orig_ch.sensors,
                    markers=[],
                    meta={},
                    transform=orig_ch.transform,
                    region=orig_ch.region,
                    remove=lambda _to_rm: None,
                    matchPhotos=lambda **_kw: None,
                    alignCameras=lambda **_kw: None,
                    optimizeCameras=lambda **_kw: None,
                    updateTransform=lambda: None,
                    resetRegion=lambda: None,
                )
                created_chunks.append(c)
                return c

            orig_ch.copy = _copy_chunk

            def _add_chunk() -> SimpleNamespace:
                rc = SimpleNamespace(
                    key=len(created_chunks) + 20,
                    label="New",
                    crs=None,
                    camera_crs=None,
                    marker_crs=None,
                    cameras=[],
                    sensors=[],
                    markers=[],
                    meta={},
                    transform=None,
                    addPhotos=lambda ps: rc.cameras.extend(
                        SimpleNamespace(
                            key=i + 1,
                            enabled=True,
                            transform=None,
                            sensor=main_cams[0].sensor,
                            photo=SimpleNamespace(path=p_item, meta={}),
                            reference=SimpleNamespace(
                                enabled=True, location=_Vec([106.7, 10.8, 50.0]), accuracy=_Vec([5.0, 5.0, 5.0])
                            ),
                            meta={},
                        )
                        for i, p_item in enumerate(ps)
                    ),
                    matchPhotos=lambda **_kw: None,
                    alignCameras=lambda **_kw: None,
                    optimizeCameras=lambda **_kw: None,
                )
                created_chunks.append(rc)
                return rc

            fake_doc = SimpleNamespace(
                chunks=[orig_ch],
                chunk=orig_ch,
                addChunk=_add_chunk,
                remove=lambda _xs: None,
                mergeChunks=lambda **_kw: None,
            )
            fake_ms = SimpleNamespace(
                Vector=_Vec,
                Matrix=_IdentMat,
                CoordinateSystem=lambda spec: _FakeCrs(_UTM48N_WKT if "326" in spec else _WGS84_WKT, spec),
                ReferencePreselectionMode=SimpleNamespace(ReferencePreselectionSource=1),
                Shutter=SimpleNamespace(Model=SimpleNamespace(Disabled=0, Regularized=2)),
            )
            with (
                patch.object(icp_mod, "Metashape", fake_ms),
                patch.object(icp_mod, "ensure_bridge_runtime", return_value="/fake/py"),
                patch.object(icp_mod, "_build_stage0_cloud", return_value=False),
                redirect_stdout(io.StringIO()),
            ):
                icp_mod.bridge_disconnected_islands(
                    doc=fake_doc,
                    chunk=orig_ch,
                    audit_result={"main_island": [1, 2, 3, 4], "bridge_candidates": [], "kept_distant": []},
                    unaligned_groups=[[99, 100, 101]],
                    min_island_cams=3,
                )
            rescue_chunks = [c for c in created_chunks if str(getattr(c, "label", "")).startswith("_ICP_Rescue_")]
            self.assertEqual(len(rescue_chunks), 1)
            self.assertIs(rescue_chunks[0].camera_crs, wgs_crs)
            self.assertIs(rescue_chunks[0].marker_crs, utm_crs)
            # Because camera_crs is geographic WGS84, rescue loc stays lon=106.7 instead of UTM meters
            self.assertAlmostEqual(rescue_chunks[0].cameras[0].reference.location.x, 106.7, places=4)

    def test_infer_reference_csv_format_counts_leading_comments_and_blanks(self) -> None:
        """_infer_reference_csv_format returns 1-based line number skipping comments and blanks."""
        with tempfile.TemporaryDirectory() as td:
            for idx, prefix in enumerate(("# c1\n# c2\n", "// c1\n// c2\n", "\n\n", ""), 1):
                p = os.path.join(td, f"ref_{idx}.csv")
                with open(p, "w", encoding="utf-8") as f:
                    f.write(prefix + "name,x,y,z\nGCP1,106.7,10.8,12.5\n")
                cols, delim, skip = pipe_mod._infer_reference_csv_format(p)
                self.assertEqual((cols, delim), ("nxyz", ","))
                expected_skip = 3 if prefix else 1
                self.assertEqual(skip, expected_skip)

    def test_point_cloud_export_crs_preserves_compound_geoid_datum(self) -> None:
        """_select_point_cloud_export_crs returns None for compound geoid CRSs while projecting plain WGS84."""
        comp_crs = _FakeCrs(_EGM96_COMPOUND_WKT, "WGS 84 + EGM96")
        ch_comp = SimpleNamespace(crs=comp_crs, cameras=[], markers=[], transform=None)
        self.assertIsNone(pipe_mod._select_point_cloud_export_crs(ch_comp, "Point Cloud"))
        self.assertIsNone(export_mod._select_point_cloud_export_crs(ch_comp))

        # Plain geographic WGS84 still upgrades to projected UTM
        geo_crs = _FakeCrs(_WGS84_WKT, "WGS 84")
        cam = SimpleNamespace(
            enabled=True,
            transform=_IdentMat(),
            reference=SimpleNamespace(enabled=True, location=_Vec([106.7, 10.8, 50.0])),
        )
        ch_geo = SimpleNamespace(crs=geo_crs, camera_crs=None, cameras=[cam], markers=[], transform=None)
        fake_ms = SimpleNamespace(
            OrthoProjection=lambda: SimpleNamespace(crs=None),
            CoordinateSystem=lambda spec: _FakeCrs(_UTM48N_WKT, spec),
        )
        with patch.object(pipe_mod, "Metashape", fake_ms), patch.object(export_mod, "Metashape", fake_ms):
            self.assertIsNotNone(pipe_mod._select_point_cloud_export_crs(ch_geo, "Point Cloud"))
            self.assertIsNotNone(export_mod._select_point_cloud_export_crs(ch_geo))

    def test_cluster_resume_keeps_pending_postprocessing_and_skips_completed(self) -> None:
        """Coordinator resume dispatches pending mesh/texture/PC post-processing and skips when marked done."""

        def _run_dispatch(
            meta_done: dict[str, str], has_pc: bool = True, has_mesh: bool = True, **flags: object
        ) -> list[dict[str, object]]:
            dispatched: list[dict[str, object]] = []
            with tempfile.TemporaryDirectory() as td:
                img_dir = os.path.join(td, "imgs")
                out_dir = os.path.join(td, "out")
                os.makedirs(img_dir, exist_ok=True)
                os.makedirs(out_dir, exist_ok=True)
                psx_p = os.path.join(out_dir, "Proj.psx")
                with open(psx_p, "wb") as f:
                    f.write(b"psx")
                with open(os.path.join(img_dir, "a.jpg"), "wb") as f:
                    f.write(b"jpg")

                chunk_obj = SimpleNamespace(
                    label="Production_Reconstruction",
                    cameras=[SimpleNamespace(enabled=True, transform=_IdentMat())],
                    depth_maps={0: 1},
                    point_cloud=SimpleNamespace(point_count=500) if has_pc else None,
                    model=SimpleNamespace(vertices=[1, 2, 3], faces=[1, 2, 3], textures=[1] * 16) if has_mesh else None,
                    elevation=object(),
                    orthomosaic=object(),
                    meta=dict(meta_done),
                )
                doc_obj = SimpleNamespace(
                    chunks=[chunk_obj],
                    chunk=chunk_obj,
                    open=lambda *_a, **_kw: None,
                    save=lambda *_a, **_kw: None,
                    clear=lambda: None,
                )

                class _Client:
                    def connect(self, *_a: object, **_kw: object) -> None:
                        pass

                    def disconnect(self) -> None:
                        pass

                    def batchInfo(self, _bid: int) -> dict[str, object]:
                        return {"state": "completed", "tasks": []}

                    def workerList(self) -> list[dict[str, object]]:
                        return [{"worker_id": 1, "state": "ready"}]

                fake_ms = SimpleNamespace(
                    app=SimpleNamespace(
                        settings=SimpleNamespace(), gpu_mask=0, cpu_enable=True, enumGPUDevices=lambda: []
                    ),
                    Document=lambda: doc_obj,
                    CoordinateSystem=lambda s: _FakeCrs(s),
                    Vector=_Vec,
                    NetworkClient=_Client,
                    PointCloudFormat=SimpleNamespace(PointCloudFormatLAZ=1),
                    ModelFormat=SimpleNamespace(ModelFormatOBJ=1),
                    ImageFormat=SimpleNamespace(ImageFormatPNG=1),
                    TiledModelFormat=SimpleNamespace(TiledModelFormatCesium=1),
                    DataSource=SimpleNamespace(PointCloudData=1, ElevationData=2, ModelData=3, OrthomosaicData=4),
                    ImageCompression=lambda: SimpleNamespace(tiff_compression=1, tiff_big=True),
                    AlignQuality=None,
                )

                def _capture_mono(**kw: object) -> tuple[object, str, str]:
                    dispatched.append(kw)
                    return object(), "scripts/metashape_reconstruction.py", os.path.join(out_dir, "st.json")

                with (
                    patch.object(pipe_mod, "Metashape", fake_ms),
                    patch.object(pipe_mod, "resolve_checkpoint_chunk", return_value=(chunk_obj, 1, True)),
                    patch.object(pipe_mod, "_has_complete_depth_maps", return_value=(True, 1)),
                    patch.object(pipe_mod, "_has_valid_mesh", return_value=has_mesh),
                    patch.object(pipe_mod, "_get_model_texture_page_count", return_value=16 if has_mesh else 0),
                    patch.object(pipe_mod, "build_monolithic_runscript_task", side_effect=_capture_mono),
                    patch.object(pipe_mod, "safe_create_cluster_batch", return_value=(101, False)),
                    patch.object(pipe_mod, "time", SimpleNamespace(time=lambda: 0.0, sleep=lambda _s: None)),
                    redirect_stdout(io.StringIO()),
                ):
                    pipe_mod.run_reconstruction(
                        images_dir=img_dir,
                        output_dir=out_dir,
                        project_name="Proj",
                        preset="custom",
                        resume=True,
                        local_scratch_staging=False,
                        network_enable=True,
                        network_host="127.0.0.1",
                        network_path=out_dir,
                        network_independent_workers=True,
                        build_orthomosaic=False,
                        export_obj=False,
                        export_ortho=False,
                        deduplicate_raw=False,
                        min_quality=0.0,
                        **flags,
                    )
            return dispatched

        # Pending post-processing when assets already exist in checkpoint -> must dispatch & keep build flags True
        pending_calls = _run_dispatch(
            {},
            build_point_cloud=False,
            build_mesh=True,
            build_texture=True,
            smooth_mesh=True,
            decimate_mesh=500000,
            remove_lighting=True,
            classify_ground=True,
        )
        self.assertEqual(len(pending_calls), 1)
        self.assertTrue(pending_calls[0]["build_point_cloud"])
        self.assertTrue(pending_calls[0]["build_mesh"])
        self.assertTrue(pending_calls[0]["build_texture"])

        # Standalone classify_ground=True when assets already exist -> must still dispatch
        cls_only_calls = _run_dispatch({}, classify_ground=True)
        self.assertEqual(len(cls_only_calls), 1)
        self.assertTrue(cls_only_calls[0]["build_point_cloud"])

        # Already marked done -> must skip cluster dispatch entirely
        done_calls = _run_dispatch(
            {
                "_autometashape_done_smooth_mesh": "1",
                "_autometashape_done_decimate_mesh": "1",
                "_autometashape_done_remove_lighting": "1",
                "_autometashape_done_classify_ground": "1",
                "_autometashape_done_calibrate_colors": "1",
            },
            build_point_cloud=True,
            build_mesh=True,
            build_texture=True,
            smooth_mesh=True,
            decimate_mesh=500000,
            remove_lighting=True,
            calibrate_colors=True,
            classify_ground=True,
        )
        self.assertEqual(len(done_calls), 0)

        # calibrate_colors undone dispatches once with build_texture=True; skip when build flags prevent execution
        cal_calls = _run_dispatch({}, build_texture=True, calibrate_colors=True)
        self.assertEqual(len(cal_calls), 1)
        self.assertTrue(cal_calls[0]["build_texture"])

        # Non-executable post-processing (missing asset with build=False, or remove_lighting/build_texture=True
        # when build_mesh=False and has_mesh=False) must NOT dispatch no-op cluster batches
        self.assertEqual(len(_run_dispatch({}, build_texture=False, remove_lighting=True)), 0)
        self.assertEqual(len(_run_dispatch({}, has_pc=False, build_point_cloud=False, classify_ground=True)), 0)
        self.assertEqual(
            len(_run_dispatch({}, has_mesh=False, build_mesh=False, build_texture=False, smooth_mesh=True)), 0
        )
        self.assertEqual(len(_run_dispatch({}, has_mesh=False, build_mesh=False, build_texture=True)), 0)

        with tempfile.TemporaryDirectory() as td:
            img_d = os.path.join(td, "imgs")
            out_d = os.path.join(td, "out")
            os.makedirs(img_d, exist_ok=True)
            os.makedirs(out_d, exist_ok=True)
            with open(os.path.join(img_d, "a.jpg"), "wb") as f:
                f.write(b"jpg")
            with open(os.path.join(out_d, "ProjCal.psx"), "wb") as f:
                f.write(b"psx")

            # Local worker resume with calibrate_colors=True must run calibrateColors + re-bake once, then skip on 2nd resume
            cal_events: list[str] = []
            ch_local = SimpleNamespace(
                label="Production_Reconstruction",
                crs=None,
                camera_crs=None,
                marker_crs=None,
                cameras=[SimpleNamespace(enabled=True, transform=_IdentMat())],
                depth_maps={0: 1},
                point_cloud=None,
                model=SimpleNamespace(vertices=[1, 2, 3], faces=[1, 2, 3], textures=[1] * 16),
                elevation=None,
                orthomosaic=None,
                meta={},
                region=SimpleNamespace(rot=_IdentMat(), center=_Vec([0.0, 0.0, 0.0]), size=_Vec([10.0, 10.0, 10.0])),
                resetRegion=lambda: None,
                calibrateColors=lambda **_k: cal_events.append("cal"),
                buildUV=lambda **_k: cal_events.append("uv"),
                buildTexture=lambda **_k: cal_events.append("tex"),
            )
            doc_local = SimpleNamespace(
                chunks=[ch_local],
                chunk=ch_local,
                open=lambda *_a, **_k: None,
                save=lambda *_a: None,
                clear=lambda: None,
            )
            ms_local = SimpleNamespace(
                app=SimpleNamespace(settings=SimpleNamespace(), gpu_mask=0, cpu_enable=True, enumGPUDevices=lambda: []),
                Document=lambda: doc_local,
                Vector=_Vec,
                CoordinateSystem=lambda s: _FakeCrs(s),
                OrthoProjection=lambda: SimpleNamespace(crs=None),
                DataSource=SimpleNamespace(ModelData=1),
                MappingMode=SimpleNamespace(GenericMapping=1),
                BlendingMode=SimpleNamespace(MosaicBlending=1),
            )
            for _run in range(2):
                with (
                    patch.object(pipe_mod, "Metashape", ms_local),
                    patch.object(pipe_mod, "resolve_checkpoint_chunk", return_value=(ch_local, 1, True)),
                    patch.object(pipe_mod, "_has_complete_depth_maps", return_value=(True, 1)),
                    patch.object(pipe_mod, "_has_valid_mesh", return_value=True),
                    patch.object(pipe_mod, "_get_model_texture_page_count", return_value=16),
                    patch.object(pipe_mod, "save_checkpoint", return_value=ch_local),
                    redirect_stdout(io.StringIO()),
                ):
                    pipe_mod.run_reconstruction(
                        images_dir=img_d,
                        output_dir=out_d,
                        project_name="ProjCal",
                        preset="custom",
                        resume=True,
                        local_scratch_staging=False,
                        network_enable=False,
                        align_photos=False,
                        build_depth_maps=False,
                        build_mesh=False,
                        build_texture=True,
                        texture_pages=16,
                        rebake_texture=False,
                        calibrate_colors=True,
                        build_orthomosaic=False,
                        export_obj=False,
                        export_ortho=False,
                        deduplicate_raw=False,
                        min_quality=0.0,
                    )
            self.assertEqual(ch_local.meta.get("_autometashape_done_calibrate_colors"), "1")
            self.assertEqual(cal_events, ["cal", "uv", "tex"])

            # D2/D3: calibrate_colors re-bake clears stale remove_lighting; local resume runs pending PC/mesh postprocess
            pc_stub = SimpleNamespace(point_count=100, classifyGroundPoints=lambda **_k: cal_events.append("cls_g"))
            ch_local.point_cloud = pc_stub
            ch_local.meta["_autometashape_done_remove_lighting"] = "1"
            ch_local.meta["_autometashape_done_calibrate_colors"] = "0"
            ch_local.smoothModel = lambda **_k: cal_events.append("smooth")
            ch_local.removeLighting = lambda **_k: cal_events.append("delight")
            with (
                patch.object(pipe_mod, "Metashape", ms_local),
                patch.object(pipe_mod, "resolve_checkpoint_chunk", return_value=(ch_local, 1, True)),
                patch.object(pipe_mod, "_has_complete_depth_maps", return_value=(True, 1)),
                patch.object(pipe_mod, "_has_dense_points", return_value=True),
                patch.object(pipe_mod, "_has_valid_mesh", return_value=True),
                patch.object(pipe_mod, "_get_model_texture_page_count", return_value=16),
                patch.object(pipe_mod, "save_checkpoint", return_value=ch_local),
                redirect_stdout(io.StringIO()),
            ):
                # Run 1: re-bake with remove_lighting=False -> clears stale _autometashape_done_remove_lighting
                # Also runs pending classify_ground and smooth_mesh on existing assets with build_pc/mesh=False
                pipe_mod.run_reconstruction(
                    images_dir=img_d,
                    output_dir=out_d,
                    project_name="ProjCal",
                    preset="custom",
                    resume=True,
                    local_scratch_staging=False,
                    network_enable=False,
                    align_photos=False,
                    build_depth_maps=False,
                    build_point_cloud=False,
                    build_mesh=False,
                    build_texture=True,
                    texture_pages=16,
                    calibrate_colors=True,
                    remove_lighting=False,
                    classify_ground=True,
                    smooth_mesh=True,
                    build_orthomosaic=False,
                    export_obj=False,
                    export_ortho=False,
                    deduplicate_raw=False,
                    min_quality=0.0,
                )
                self.assertEqual(ch_local.meta.get("_autometashape_done_remove_lighting"), "0")
                # Run 2: resume with remove_lighting=True -> executes removeLighting on freshly re-baked atlas,
                # while classify_ground & smooth_mesh are skipped because already marked done
                pipe_mod.run_reconstruction(
                    images_dir=img_d,
                    output_dir=out_d,
                    project_name="ProjCal",
                    preset="custom",
                    resume=True,
                    local_scratch_staging=False,
                    network_enable=False,
                    align_photos=False,
                    build_depth_maps=False,
                    build_point_cloud=False,
                    build_mesh=False,
                    build_texture=True,
                    texture_pages=16,
                    calibrate_colors=False,
                    remove_lighting=True,
                    classify_ground=True,
                    smooth_mesh=True,
                    build_orthomosaic=False,
                    export_obj=False,
                    export_ortho=False,
                    deduplicate_raw=False,
                    min_quality=0.0,
                )
            self.assertEqual(
                cal_events,
                ["cal", "uv", "tex", "cls_g", "smooth", "cal", "uv", "tex", "delight"],
            )

    def test_auto_enable_build_pc_and_ortho_unless_explicitly_disabled(self) -> None:
        """Unset build_point_cloud/build_orthomosaic auto-enable for exports/classification, while explicit False wins."""

        def _capture_local(**kw: object) -> dict[str, bool]:
            built = {"pc_built": False, "ortho_built": False}
            with tempfile.TemporaryDirectory() as td:
                img_d = os.path.join(td, "imgs")
                out_d = os.path.join(td, "out")
                os.makedirs(img_d, exist_ok=True)
                os.makedirs(out_d, exist_ok=True)
                with open(os.path.join(img_d, "a.jpg"), "wb") as f:
                    f.write(b"jpg")

                chunk_obj = SimpleNamespace(
                    label="Production_Reconstruction",
                    crs=None,
                    camera_crs=None,
                    marker_crs=None,
                    cameras=[],
                    point_cloud=None,
                    model=SimpleNamespace(faces=[1], textures=[]),
                    elevation=None,
                    orthomosaic=None,
                    meta={},
                    region=SimpleNamespace(
                        size=_Vec([10.0, 10.0, 10.0]), center=_Vec([0.0, 0.0, 0.0]), rot=_IdentMat()
                    ),
                    addPhotos=lambda *_a, **_k: None,
                    resetRegion=lambda: None,
                    buildPointCloud=lambda **_k: built.__setitem__("pc_built", True),
                    buildOrthomosaic=lambda **_k: built.__setitem__("ortho_built", True),
                )
                doc_obj = SimpleNamespace(
                    chunks=[chunk_obj],
                    chunk=chunk_obj,
                    addChunk=lambda: chunk_obj,
                    save=lambda *_a, **_kw: None,
                    clear=lambda: None,
                )

                class _FakeImg:
                    width = 1
                    height = 1

                fake_ms = SimpleNamespace(
                    app=SimpleNamespace(
                        settings=SimpleNamespace(), gpu_mask=0, cpu_enable=True, enumGPUDevices=lambda: []
                    ),
                    Document=lambda: doc_obj,
                    CoordinateSystem=lambda s: _FakeCrs(s),
                    Vector=_Vec,
                    OrthoProjection=lambda: SimpleNamespace(crs=None),
                    Image=SimpleNamespace(open=lambda *_a, **_kw: _FakeImg()),
                    DataSource=SimpleNamespace(PointCloudData=1, DepthMapsData=2, ModelData=3, OrthomosaicData=4),
                    BlendingMode=SimpleNamespace(MosaicBlending=1),
                    PointCloudFormat=SimpleNamespace(PointCloudFormatLAZ=1),
                )
                with (
                    patch.object(pipe_mod, "Metashape", fake_ms),
                    patch.object(pipe_mod, "analyze_survey_physics", side_effect=RuntimeError("skip")),
                    patch.object(pipe_mod, "save_checkpoint", return_value=chunk_obj),
                    redirect_stdout(io.StringIO()),
                ):
                    try:
                        pipe_mod.run_reconstruction(
                            images_dir=img_d,
                            output_dir=out_d,
                            project_name="AutoBuild",
                            align_photos=False,
                            build_depth_maps=False,
                            build_mesh=False,
                            build_texture=False,
                            build_dem=False,
                            export_obj=False,
                            resume=False,
                            local_scratch_staging=False,
                            network_enable=False,
                            min_quality=0.0,
                            deduplicate_raw=False,
                            **kw,
                        )
                    except RuntimeError as exc:
                        if "deliverable exports failed" not in str(exc):
                            raise
            return {"pc_skipped": not built["pc_built"], "ortho_skipped": not built["ortho_built"]}

        res_auto = _capture_local(preset="custom", export_point_cloud=True, export_ortho=True)
        self.assertFalse(res_auto["pc_skipped"])
        self.assertFalse(res_auto["ortho_skipped"])

        res_cls = _capture_local(preset="custom", classify_ground=True)
        self.assertFalse(res_cls["pc_skipped"])

        res_explicit_false = _capture_local(
            preset="custom",
            build_point_cloud=False,
            export_point_cloud=True,
            build_orthomosaic=False,
            export_ortho=True,
        )
        self.assertTrue(res_explicit_false["pc_skipped"])
        self.assertTrue(res_explicit_false["ortho_skipped"])

    def test_extract_image_telemetry_handles_nul_bytes_zero_denom_and_tuple_iso(self) -> None:
        """Top-level EXIF NUL-padded Make, zero-denom FocalLength, 0mm 35mm, and tuple ISO fail cleanly."""

        class _ZeroDenomRational:
            def __float__(self) -> float:
                raise ZeroDivisionError("division by zero")

        class _FakeExif(dict):
            def __init__(self, top: dict[int, object], sub_ifd: dict[int, object], gps_ifd: dict[int, object]) -> None:
                super().__init__(top)
                self._ifds = {0x8769: sub_ifd, 0x8825: gps_ifd}

            def get_ifd(self, ifd_id: int) -> dict[int, object]:
                return self._ifds.get(ifd_id, {})

        class _FakePilImg:
            def __init__(self, exif_obj: _FakeExif) -> None:
                self.size = (32, 24)
                self._exif = exif_obj

            def getexif(self) -> _FakeExif:
                return self._exif

            def __enter__(self) -> _FakePilImg:
                return self

            def __exit__(self, *_a: object) -> None:
                pass

        fake_tags = {
            271: "Make",
            272: "Model",
            37386: "FocalLength",
            41989: "FocalLengthIn35mmFilm",
            33434: "ExposureTime",
            34855: "ISOSpeedRatings",
        }
        fake_gps_tags = {
            1: "GPSLatitudeRef",
            2: "GPSLatitude",
            3: "GPSLongitudeRef",
            4: "GPSLongitude",
            6: "GPSAltitude",
        }
        fake_exif_tags = SimpleNamespace(
            TAGS=fake_tags,
            GPSTAGS=fake_gps_tags,
            IFD=SimpleNamespace(Exif=0x8769, GPSInfo=0x8825),
        )
        with tempfile.TemporaryDirectory() as td:
            img_p = os.path.join(td, "exif_edge.jpg")
            with open(img_p, "wb") as f:
                f.write(b"\xff\xd8\xff\xd9")
            sub = {37386: 24.0, 41989: 24, 33434: 0.002}
            gps = {1: "N", 2: (10.0, 48.0, 0.0), 3: "E", 4: (106.0, 42.0, 0.0), 6: 50.0}
            for bad_fl in (float("nan"), _ZeroDenomRational()):
                exif_obj = _FakeExif(
                    {
                        271: "Sony\x00\x00",
                        272: "ILX-LR1\x00 ",
                        37386: bad_fl,
                        41989: 0,
                        33434: 0.0,
                        34855: (200, 0),
                    },
                    sub,
                    gps,
                )
                fake_pil_image = SimpleNamespace(open=lambda _p, ex=exif_obj: _FakePilImg(ex))
                fake_pil = SimpleNamespace(ExifTags=fake_exif_tags, Image=fake_pil_image)
                with patch.dict(
                    sys.modules, {"PIL": fake_pil, "PIL.ExifTags": fake_exif_tags, "PIL.Image": fake_pil_image}
                ):
                    meta = tel_mod.extract_image_telemetry(img_p)
                self.assertEqual(meta["make"], "Sony")
                self.assertEqual(meta["model"], "ILX-LR1")
                self.assertTrue(math.isfinite(meta["focal_length"]))
                self.assertAlmostEqual(meta["focal_length"], 24.0, places=3)
                self.assertAlmostEqual(meta["focal_35mm"], 24.0, places=3)
                self.assertAlmostEqual(meta["exposure_time"], 0.002, places=6)
                self.assertEqual(meta["iso"], 200)
                self.assertTrue(meta["has_gps"])

            # Verify zero SubIFD ISO leaves iso=None (never stores 0)
            exif_zero_iso = _FakeExif({271: "DJI", 34855: 0}, {34855: 0}, {})
            fake_pil_zero = SimpleNamespace(
                ExifTags=fake_exif_tags, Image=SimpleNamespace(open=lambda _p: _FakePilImg(exif_zero_iso))
            )
            with patch.dict(
                sys.modules, {"PIL": fake_pil_zero, "PIL.ExifTags": fake_exif_tags, "PIL.Image": fake_pil_zero.Image}
            ):
                meta_zero = tel_mod.extract_image_telemetry(img_p)
            self.assertIsNone(meta_zero["iso"])

    def test_unknown_tiled_model_format_falls_back_to_cesium_directory(self) -> None:
        """Unknown tiled_model_format writes <project>_tiled_model/tileset.json in export.py and pipeline.py."""
        with tempfile.TemporaryDirectory() as td:
            exported_paths: list[str] = []
            psx_p = os.path.join(td, "SiteA.psx")
            with open(psx_p, "wb") as f:
                f.write(b"psx")

            chunk = SimpleNamespace(
                label="Main",
                crs=None,
                camera_crs=None,
                marker_crs=None,
                cameras=[],
                markers=[],
                model=None,
                tiled_model=object(),
                depth_maps=None,
                elevation=None,
                orthomosaic=None,
                point_cloud=None,
                meta={},
                exportTiledModel=lambda path, format=None: exported_paths.append(path),
            )
            doc = SimpleNamespace(
                chunks=[chunk], chunk=chunk, open=lambda *_a, **_kw: None, save=lambda *_a: None, clear=lambda: None
            )
            fake_ms = SimpleNamespace(
                Document=lambda: doc,
                TiledModelFormat=SimpleNamespace(
                    TiledModelFormatCesium=1,
                    TiledModelFormatTLS=2,
                    TiledModelFormatSLPK=3,
                    TiledModelFormatOSGB=4,
                ),
                DataSource=SimpleNamespace(DepthMapsData=1, ModelData=2),
            )
            with (
                patch.object(export_mod, "Metashape", fake_ms),
                patch.object(
                    export_mod,
                    "TILED_MODEL_FORMAT_MAP",
                    {"cesium": (1, "tileset.json")},
                ),
                redirect_stdout(io.StringIO()),
            ):
                export_mod.export_project_assets(
                    project_path=psx_p,
                    output_dir=td,
                    export_obj=False,
                    export_glb=False,
                    export_fbx=False,
                    export_ply=False,
                    export_orthomosaic=False,
                    export_tiled_model=True,
                    tiled_model_format="3dtiles",
                    save_project_changes=False,
                )
            self.assertEqual(len(exported_paths), 1)
            expected = os.path.join(td, "SiteA_tiled_model", "tileset.json")
            self.assertEqual(os.path.normpath(exported_paths[0]), os.path.normpath(expected))

            # Also verify pipeline.py unknown tiled_model_format branch
            img_d = os.path.join(td, "imgs")
            out_d = os.path.join(td, "pipe_out")
            os.makedirs(img_d, exist_ok=True)
            os.makedirs(out_d, exist_ok=True)
            with open(os.path.join(img_d, "a.jpg"), "wb") as f:
                f.write(b"jpg")
            pipe_paths: list[str] = []
            pipe_chunk = SimpleNamespace(
                label="Production_Reconstruction",
                crs=None,
                camera_crs=None,
                marker_crs=None,
                cameras=[],
                point_cloud=None,
                model=SimpleNamespace(textures=[]),
                tiled_model=object(),
                elevation=None,
                orthomosaic=None,
                meta={},
                region=SimpleNamespace(size=_Vec([10.0, 10.0, 10.0]), center=_Vec([0.0, 0.0, 0.0]), rot=_IdentMat()),
                addPhotos=lambda *_a, **_k: None,
                resetRegion=lambda: None,
                exportTiledModel=lambda path, format=None: pipe_paths.append(path),
            )
            pipe_doc = SimpleNamespace(
                chunks=[pipe_chunk],
                chunk=pipe_chunk,
                addChunk=lambda: pipe_chunk,
                save=lambda *_a, **_kw: None,
                clear=lambda: None,
            )
            fake_ms_pipe = SimpleNamespace(
                app=SimpleNamespace(settings=SimpleNamespace(), gpu_mask=0, cpu_enable=True, enumGPUDevices=lambda: []),
                Document=lambda: pipe_doc,
                CoordinateSystem=lambda s: _FakeCrs(s),
                Vector=_Vec,
                TiledModelFormat=fake_ms.TiledModelFormat,
                DataSource=fake_ms.DataSource,
            )
            with (
                patch.object(pipe_mod, "Metashape", fake_ms_pipe),
                patch.object(pipe_mod, "TILED_MODEL_FORMAT_MAP", {"cesium": (1, "tileset.json")}),
                patch.object(pipe_mod, "analyze_survey_physics", side_effect=RuntimeError("skip")),
                patch.object(pipe_mod, "save_checkpoint", return_value=pipe_chunk),
                redirect_stdout(io.StringIO()),
            ):
                pipe_mod.run_reconstruction(
                    images_dir=img_d,
                    output_dir=out_d,
                    project_name="PipeSite",
                    preset="custom",
                    align_photos=False,
                    build_depth_maps=False,
                    build_mesh=False,
                    build_texture=False,
                    build_dem=False,
                    build_orthomosaic=False,
                    build_tiled_model=True,
                    tiled_model_format="3dtiles",
                    export_obj=False,
                    export_ortho=False,
                    resume=False,
                    local_scratch_staging=False,
                    network_enable=False,
                    min_quality=0.0,
                    deduplicate_raw=False,
                )
            self.assertEqual(len(pipe_paths), 1)
            self.assertEqual(
                os.path.normpath(pipe_paths[0]),
                os.path.normpath(os.path.join(out_d, "PipeSite_tiled_model", "tileset.json")),
            )


class TestWaveHClusterAndToolsHardening(unittest.TestCase):
    """Tests for Wave H Round-6 Cluster, Scripts, and Skills Tools fixes."""

    def test_dual_share_source_share_and_worker_env_wiring(self) -> None:
        """submit_batch forwards source_share (--source-rel) and launch_worker propagates AUTOMETASHAPE_SOURCE_ROOT."""
        captured_task_kwargs: list[dict[str, object]] = []

        class _Client:
            def connect(self, *_a: object, **_kw: object) -> None:
                pass

            def disconnect(self) -> None:
                pass

            def batchList(self) -> list[dict[str, object]]:
                return []

        with tempfile.TemporaryDirectory() as td:
            src_root = os.path.join(td, "src")
            res_root = os.path.join(td, "res")
            site_src = os.path.join(src_root, "BatchA", "Site1")
            site_res = os.path.join(res_root, "BatchA", "Site1")
            os.makedirs(site_src, exist_ok=True)
            os.makedirs(site_res, exist_ok=True)
            with open(os.path.join(site_src, "a.jpg"), "wb") as f:
                f.write(b"jpg")

            psx_target = os.path.join(site_res, "Site1.psx")
            doc_obj = SimpleNamespace(
                addChunk=lambda: SimpleNamespace(label=""),
                save=lambda p: open(p, "wb").close(),
                clear=lambda: None,
            )
            fake_ms = SimpleNamespace(Document=lambda: doc_obj, NetworkClient=_Client)
            with (
                patch.object(scb_mod, "Metashape", fake_ms),
                patch.object(
                    scb_mod,
                    "build_monolithic_runscript_task",
                    side_effect=lambda **kw: captured_task_kwargs.append(kw) or (object(), "s.py", "st.json"),
                ),
                patch.object(scb_mod, "safe_create_cluster_batch", return_value=(7, False)),
                redirect_stdout(io.StringIO()),
            ):
                bid = scb_mod.submit_batch(
                    images_dir=site_src,
                    output_dir=site_res,
                    project_name="Site1",
                    shared_root=res_root,
                    server_host="127.0.0.1:5840",
                    preset="building",
                    source_share=src_root,
                )
            self.assertEqual(bid, 7)
            self.assertTrue(os.path.isfile(psx_target))
            self.assertEqual(captured_task_kwargs[0].get("source_share"), os.path.normpath(src_root))
            # Verify --preset building also clears hardcoded overrides so adaptive Pro profiling runs
            self.assertIsNone(captured_task_kwargs[0].get("custom_faces"))
            self.assertIsNone(captured_task_kwargs[0].get("crop_method"))

            # Verify launch_worker sets AUTOMETASHAPE_SOURCE_ROOT into child env
            spawned_envs: list[dict[str, str]] = []

            class _ExitLoop(BaseException):
                pass

            def _fake_popen(_cmd: list[str], env: dict[str, str] | None = None, **_kw: object) -> object:
                spawned_envs.append(dict(env or {}))
                raise _ExitLoop()

            with (
                patch.object(
                    lw_mod.sys,
                    "argv",
                    [
                        "launch_worker.py",
                        "--non-interactive",
                        "--host",
                        "127.0.0.1:5840",
                        "--root",
                        res_root,
                        "--source-root",
                        src_root,
                        "--gpu-mask",
                        "1",
                    ],
                ),
                patch.object(lw_mod.cu, "detect_gpu_devices", return_value=[]),
                patch.object(lw_mod.cu, "find_metashape_path", return_value=sys.executable),
                patch.object(lw_mod.cu, "test_tcp_connection", return_value=True),
                patch.object(lw_mod.cu, "test_unc_path", return_value=(True, "")),
                patch.object(lw_mod.cu, "load_cluster_config", return_value={}),
                patch.object(lw_mod.cu, "save_cluster_config"),
                patch.object(lw_mod.cu, "cleanup_stale_worker_processes", return_value=0),
                patch.object(lw_mod.subprocess, "Popen", side_effect=_fake_popen),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(_ExitLoop):
                    lw_mod._run_worker_lifecycle(manage_pid=False)
            self.assertEqual(spawned_envs[0].get("AUTOMETASHAPE_SOURCE_ROOT"), os.path.normpath(src_root))

            # Verify whitespace/empty ambient AUTOMETASHAPE_SOURCE_ROOT is stripped when --source-root is omitted
            spawned_envs.clear()
            with (
                patch.dict(os.environ, {"AUTOMETASHAPE_SOURCE_ROOT": "   "}, clear=False),
                patch.object(
                    lw_mod.sys,
                    "argv",
                    [
                        "launch_worker.py",
                        "--non-interactive",
                        "--host",
                        "127.0.0.1:5840",
                        "--root",
                        res_root,
                        "--gpu-mask",
                        "1",
                    ],
                ),
                patch.object(lw_mod.cu, "detect_gpu_devices", return_value=[]),
                patch.object(lw_mod.cu, "find_metashape_path", return_value=sys.executable),
                patch.object(lw_mod.cu, "test_tcp_connection", return_value=True),
                patch.object(lw_mod.cu, "test_unc_path", return_value=(True, "")),
                patch.object(lw_mod.cu, "load_cluster_config", return_value={}),
                patch.object(lw_mod.cu, "save_cluster_config"),
                patch.object(lw_mod.cu, "cleanup_stale_worker_processes", return_value=0),
                patch.object(lw_mod.subprocess, "Popen", side_effect=_fake_popen),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(_ExitLoop):
                    lw_mod._run_worker_lifecycle(manage_pid=False)
            self.assertNotIn("AUTOMETASHAPE_SOURCE_ROOT", spawned_envs[0])

    def test_symlink_junction_cycle_guard_in_discovery(self) -> None:
        """discover_dual_share_projects and discover_dataset_projects deduplicate directory symlink/junction cycles."""
        with tempfile.TemporaryDirectory() as td:
            src_root = os.path.join(td, "src")
            res_root = os.path.join(td, "res")
            site_dir = os.path.join(src_root, "AreaA", "Site1")
            link_dir = os.path.join(src_root, "AreaA", "LoopBack")
            os.makedirs(site_dir, exist_ok=True)
            os.makedirs(res_root, exist_ok=True)
            with open(os.path.join(site_dir, "img_01.jpg"), "wb") as f:
                f.write(b"jpg")

            created_real_cycle = False
            try:
                if sys.platform == "win32":
                    r = subprocess.run(
                        ["cmd", "/c", "mklink", "/J", link_dir, src_root], capture_output=True, text=True
                    )
                    created_real_cycle = r.returncode == 0
                else:
                    os.symlink(src_root, link_dir, target_is_directory=True)
                    created_real_cycle = True

                if not created_real_cycle:
                    os.makedirs(link_dir, exist_ok=True)

                    def _fake_realpath(p: str) -> str:
                        return (
                            os.path.abspath(src_root)
                            if os.path.abspath(p) == os.path.abspath(link_dir)
                            else os.path.abspath(p)
                        )

                    with patch.object(os.path, "realpath", side_effect=_fake_realpath):
                        ds_jobs = ds_mod.discover_dual_share_projects(src_root, res_root, discovery_depth=0)
                        sup_jobs = sup_mod.discover_dataset_projects(src_root, res_root, discovery_depth=0)
                else:
                    ds_jobs = ds_mod.discover_dual_share_projects(src_root, res_root, discovery_depth=0)
                    sup_jobs = sup_mod.discover_dataset_projects(src_root, res_root, discovery_depth=0)

                self.assertEqual(len(ds_jobs), 1)
                self.assertEqual(len(sup_jobs), 1)

                # Verify discovery_depth=1 also ignores junction/symlink cycles inside container folders
                site_b = os.path.join(src_root, "AreaB")
                os.makedirs(site_b, exist_ok=True)
                with open(os.path.join(site_b, "b_01.jpg"), "wb") as bf:
                    bf.write(b"jpg")
                ds_d1 = ds_mod.discover_dual_share_projects(src_root, res_root, discovery_depth=1)
                sup_d1 = sup_mod.discover_dataset_projects(src_root, res_root, discovery_depth=1)
                self.assertEqual([j.project_name for j in ds_d1], ["AreaA", "AreaB"])
                self.assertEqual([j.project_name for j in sup_d1], ["AreaA", "AreaB"])
                # Remove Site1 under AreaA so only the LoopBack cycle remains in AreaA -> must discover ONLY AreaB
                os.remove(os.path.join(site_dir, "img_01.jpg"))
                os.rmdir(site_dir)
                if created_real_cycle:
                    ds_cycle_only = ds_mod.discover_dual_share_projects(src_root, res_root, discovery_depth=1)
                    sup_cycle_only = sup_mod.discover_dataset_projects(src_root, res_root, discovery_depth=1)
                else:

                    def _fake_realpath_cycle(p: str) -> str:
                        return (
                            os.path.abspath(src_root)
                            if os.path.abspath(p) == os.path.abspath(link_dir)
                            else os.path.abspath(p)
                        )

                    with patch.object(os.path, "realpath", side_effect=_fake_realpath_cycle):
                        ds_cycle_only = ds_mod.discover_dual_share_projects(src_root, res_root, discovery_depth=1)
                        sup_cycle_only = sup_mod.discover_dataset_projects(src_root, res_root, discovery_depth=1)
                self.assertEqual([j.project_name for j in ds_cycle_only], ["AreaB"])
                self.assertEqual([j.project_name for j in sup_cycle_only], ["AreaB"])
            finally:
                if created_real_cycle and os.path.exists(link_dir):
                    try:
                        if sys.platform == "win32":
                            os.rmdir(link_dir)
                        else:
                            os.unlink(link_dir)
                    except OSError:
                        pass

    def test_canonical_server_address_resolution_across_all_cli_scripts(self) -> None:
        """All 5 CLI scripts preserve custom port on 0.0.0.0, rewrite [::], and ignore non-numeric config ports."""
        cases = [
            ({"host": "0.0.0.0", "port": "5900"}, "192.168.1.50", "192.168.1.50:5900"),
            ({"host": "::", "port": "5840"}, "192.168.1.50", "[::1]:5840"),
            ({"host": "0.0.0.0:5900"}, "192.168.1.50", "192.168.1.50:5900"),
            ({"host": "192.168.1.5", "port": "invalid"}, "192.168.1.50", "192.168.1.5:5840"),
            ({}, "fd00::1", "[fd00::1]:5840"),
        ]
        for cfg, lan_ip, expected in cases:
            self.assertEqual(
                hw_mod.resolve_cluster_server_address("", config=cfg, lan_ip_fn=lambda ip=lan_ip: ip),
                expected,
            )
            for mod in (scb_mod, mon_mod, mq_mod):
                with (
                    patch.object(mod, "load_cluster_config", return_value=cfg),
                    patch.object(mod, "get_primary_lan_ip", return_value=lan_ip),
                ):
                    self.assertEqual(mod.resolve_server_address(""), expected)

        # Verify cluster_abort & update_fleet resolve identically via CLI -> resolve_cluster_server_address
        seen_hosts: list[str] = []
        with (
            patch.object(cabort_mod.sys, "argv", ["cluster_abort.py", "--node", "localhost", "--no-reexec"]),
            patch.object(cabort_mod, "Metashape", object()),
            patch.object(cabort_mod, "load_cluster_config", return_value={"host": "0.0.0.0", "port": "5900"}),
            patch.object(cabort_mod, "get_primary_lan_ip", return_value="10.2.3.4"),
            patch.object(
                cabort_mod,
                "abort_remote_worker",
                side_effect=lambda **kw: seen_hosts.append(kw["server_host"])
                or {"success": True, "acknowledged": True, "reconnected": True},
            ),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cabort_mod.main(), 0)
        self.assertEqual(seen_hosts, ["10.2.3.4:5900"])

        dialed: list[tuple[str, int]] = []
        with (
            patch.object(uf_mod.sys, "argv", ["update_fleet.py", "--list", "--no-reexec"]),
            patch.object(
                uf_mod, "Metashape", SimpleNamespace(NetworkClient=lambda: SimpleNamespace(disconnect=lambda: None))
            ),
            patch.object(uf_mod, "load_cluster_config", return_value={"host": "::", "port": "5910"}),
            patch.object(uf_mod, "list_online_workers", return_value=[]),
            patch(
                "autometashape.cluster.hardware.connect_network_client",
                side_effect=lambda _c, h, p: dialed.append((h, p)),
            ),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(uf_mod.main(), 0)
        self.assertEqual(dialed, [("::1", 5910)])

    def test_update_all_workers_parallel_force_false_pauses_queued_batches_without_aborting_active(self) -> None:
        """update_all_workers_parallel(force=False) pauses queued batches before unpausing workers and spares active batches."""
        batch_pause_calls: list[tuple[int, bool]] = []
        abort_calls: list[int] = []

        class _FakeClient:
            def __init__(self) -> None:
                self._batches = [
                    {"batch_id": 50, "state": "queued", "paused": False, "path": "SiteQ.psx"},
                    {"batch_id": 51, "state": "inprogress", "paused": False, "path": "SiteActive.psx"},
                ]

            def workerList(self) -> list[dict[str, object]]:
                return [
                    {"worker_id": 1, "hostname": "W1", "hostaddr": "10.0.0.1:5841", "state": "ready", "paused": False}
                ]

            def batchList(self) -> list[dict[str, object]]:
                return list(self._batches)

            def setBatchPaused(self, bid: int, paused: bool) -> None:
                batch_pause_calls.append((bid, paused))

            def setWorkerPaused(self, *_a: object, **_kw: object) -> None:
                pass

            def abortBatch(self, bid: int) -> None:
                abort_calls.append(bid)

            def createBatch(self, *_a: object, **_kw: object) -> int:
                self._batches.append(
                    {
                        "batch_id": 99,
                        "state": "paused",
                        "paused": True,
                        "path": updater_mod.CLUSTER_MAINTENANCE_REL_PATH,
                    }
                )
                return 99

            def batchInfo(self, _bid: int) -> dict[str, object]:
                return {"state": "completed"}

        with tempfile.TemporaryDirectory() as td:
            client = _FakeClient()
            with (
                patch.object(
                    updater_mod,
                    "Metashape",
                    SimpleNamespace(
                        Tasks=SimpleNamespace(
                            RunScript=lambda: SimpleNamespace(code="", supports_gpu=False, supports_cpu=True)
                        )
                    ),
                ),
                patch.object(updater_mod, "stage_cluster_update_payload", return_value=os.path.join(td, "p.zip")),
                patch.object(updater_mod, "_read_payload_meta_sha256", return_value="abc"),
                patch.object(updater_mod, "ensure_cluster_maintenance_project", return_value=os.path.join(td, "m.psx")),
                patch.object(updater_mod, "_abort_stale_maintenance_batches"),
                redirect_stdout(io.StringIO()),
            ):
                res = updater_mod.update_all_workers_parallel(
                    client=client,
                    shared_root=td,
                    restart=False,
                    force=False,
                    timeout=5.0,
                    poll_interval=0.01,
                )
            self.assertEqual(len(res), 1)
            # Queued batch 50 paused BEFORE update batch 99 unpaused, then restored in finally
            self.assertEqual(batch_pause_calls[0], (50, True))
            self.assertIn((50, False), batch_pause_calls)
            # Active batch 51 never aborted when force=False
            self.assertEqual(abort_calls, [])

    def test_supervisor_concurrent_forwarding_building_preset_and_manifest_assets(self) -> None:
        """ClusterSupervisor forwards local_scratch_staging/faces/no_crop, keeps building Pro profiling, and honors manifest expected_assets."""
        with tempfile.TemporaryDirectory() as td:
            img_d = os.path.join(td, "imgs")
            out_d = os.path.join(td, "out")
            os.makedirs(img_d, exist_ok=True)
            os.makedirs(out_d, exist_ok=True)
            sup = sup_mod.ClusterSupervisor(concurrent=True)
            sup.add_job(
                images_dir=img_d,
                output_dir=out_d,
                project_name="ConcSite",
                preset="building",
                extra_args={"local_scratch_staging": False, "faces": 750000, "no_crop": True, "network_path": td},
            )
            captured: list[dict[str, object]] = []

            class _NetClient:
                def connect(self, *_a: object, **_kw: object) -> None:
                    pass

                def disconnect(self) -> None:
                    pass

                def batchInfo(self, _bid: int) -> dict[str, object]:
                    return {"state": "completed"}

            fake_ms = SimpleNamespace(
                NetworkClient=_NetClient,
                Document=lambda: SimpleNamespace(save=lambda p: open(p, "wb").close(), clear=lambda: None),
            )
            with (
                patch.object(sup_mod, "Metashape", fake_ms),
                patch.object(sup_mod, "check_storage_headroom", return_value=(True, 200.0)),
                patch.object(
                    sup_mod,
                    "build_monolithic_runscript_task",
                    side_effect=lambda **kw: captured.append(kw) or (object(), "s.py", "st.json"),
                ),
                patch.object(sup_mod, "safe_create_cluster_batch", return_value=(11, False)),
                patch.object(sup_mod, "verify_project_deliverables", return_value={"status": "PASS", "errors": []}),
                patch.object(sup_mod.time, "sleep"),
                redirect_stdout(io.StringIO()),
            ):
                summary = sup.run_concurrent_queue()
            self.assertEqual(summary["completed_jobs"], 1)
            self.assertIs(captured[0]["local_scratch"], False)
            self.assertEqual(captured[0]["custom_faces"], 750000)
            self.assertEqual(captured[0]["crop_method"], "none")
            self.assertIn("texture_pages", captured[0])
            self.assertIsNone(captured[0]["texture_pages"])
            self.assertIn("depth_filtering", captured[0])
            self.assertIsNone(captured[0]["depth_filtering"])

            # Verify --manifest honors per-item expected_assets and CLI --preset
            manifest_p = os.path.join(td, "manifest.json")
            with open(manifest_p, "w", encoding="utf-8") as mf:
                json.dump([{"images_dir": img_d, "output_dir": out_d, "expected_assets": ["glb", "dem", "report"]}], mf)
            added_jobs: list[sup_mod.QueueJob] = []

            def _capture_sup_queue(self_sup: sup_mod.ClusterSupervisor) -> dict[str, int]:
                added_jobs.extend(self_sup.queue)
                return {"completed_jobs": len(self_sup.queue), "total_jobs": len(self_sup.queue)}

            with (
                patch.object(
                    sup_mod.sys,
                    "argv",
                    ["supervisor.py", "--manifest", manifest_p, "--preset", "custom", "--no-reexec"],
                ),
                patch.object(sup_mod, "Metashape", object()),
                patch.object(sup_mod.ClusterSupervisor, "run_queue", _capture_sup_queue),
            ):
                self.assertEqual(sup_mod.main(), 0)
            self.assertEqual(len(added_jobs), 1)
            self.assertEqual(added_jobs[0].preset, "custom")
            self.assertEqual(added_jobs[0].expected_assets, ["glb", "dem", "report"])
            self.assertTrue(added_jobs[0].extra_args["export_glb"])
            self.assertTrue(added_jobs[0].extra_args["export_dem"])
            self.assertTrue(added_jobs[0].extra_args["export_report"])
            self.assertFalse(added_jobs[0].extra_args["export_obj"])
            self.assertFalse(added_jobs[0].extra_args["export_ortho"])

    def test_cluster_monitor_resolves_root_level_hidden_ticket(self) -> None:
        """_resolve_batch_project_target resolves root-level hidden tickets (rel_output_dir == '') to share root."""
        with tempfile.TemporaryDirectory() as td:
            tickets_dir = os.path.join(td, ".cluster", "tickets")
            os.makedirs(tickets_dir, exist_ok=True)
            ticket_p = os.path.join(tickets_dir, "SiteRoot_abc.ticket.json")
            with open(ticket_p, "w", encoding="utf-8") as f:
                json.dump({"project_name": "SiteRoot", "rel_output_dir": ""}, f)
            pname, rdir = mon_mod._resolve_batch_project_target(".cluster/tickets/SiteRoot_abc.psx", [td])
            self.assertEqual(pname, "SiteRoot")
            self.assertEqual(os.path.normpath(rdir), os.path.normpath(td))

    def test_broadcast_abort_survives_corrupt_ack_and_empty_pre_hosts(self) -> None:
        """abort_remote_worker('all') ignores corrupt ack files and detects fresh named worker when pre-list empty."""
        with tempfile.TemporaryDirectory() as td:
            aborts_dir = os.path.join(td, ".cluster", abort_mod.ABORT_DIR_NAME)
            os.makedirs(aborts_dir, exist_ok=True)
            with open(os.path.join(aborts_dir, "aaa_corrupt.abort_ack"), "w", encoding="utf-8") as f:
                f.write("{corrupt-json")
            with open(os.path.join(aborts_dir, "aaa_int_ack.broadcast_ack"), "w", encoding="utf-8") as f:
                json.dump({"acked_signal_ids": 123}, f)
            with open(os.path.join(aborts_dir, "aaa_str_ack.broadcast_ack"), "w", encoding="utf-8") as f:
                json.dump({"acked_signal_ids": "sig-42"}, f)

            def _dispatch(node_name: str, batch_id: object, shared_root: str) -> str:
                sig_p = os.path.join(aborts_dir, "zzz.abort")
                with open(sig_p, "w", encoding="utf-8") as sf:
                    json.dump({"signal_id": "sig-42", "node_name": node_name, "batch_id": batch_id}, sf)
                with open(os.path.join(aborts_dir, "zzz_worker.broadcast_ack"), "w", encoding="utf-8") as af:
                    json.dump({"acked_signal_ids": ["sig-42"]}, af)
                return sig_p

            worker_calls = [0]

            class _FakeClient:
                def workerList(self) -> list[dict[str, object]]:
                    worker_calls[0] += 1
                    if worker_calls[0] == 1:
                        return []
                    return [{"worker_id": 77, "hostname": "W-Fresh", "state": "ready"}]

            with (
                patch.object(abort_mod, "dispatch_abort_signal", side_effect=_dispatch),
                patch.object(abort_mod.time, "sleep"),
            ):
                res = abort_mod.abort_remote_worker(
                    node_name="all",
                    shared_root=td,
                    client=_FakeClient(),
                    timeout=2.0,
                    poll_interval=0.01,
                )
            self.assertTrue(res["acknowledged"])
            self.assertTrue(res["reconnected"])
            self.assertTrue(res["success"])

            # Empty dispatched_signal_id must never false-match a string acked_signal_ids value
            os.remove(os.path.join(aborts_dir, "zzz_worker.broadcast_ack"))

            def _dispatch_empty(node_name: str, batch_id: object, shared_root: str) -> str:
                sig_e = os.path.join(aborts_dir, "empty.abort")
                with open(sig_e, "w", encoding="utf-8") as ef:
                    json.dump({"node_name": node_name, "batch_id": batch_id, "root": shared_root}, ef)
                return sig_e

            with (
                patch.object(abort_mod, "dispatch_abort_signal", side_effect=_dispatch_empty),
                patch.object(abort_mod.time, "sleep"),
            ):
                res_empty = abort_mod.abort_remote_worker(
                    node_name="all",
                    shared_root=td,
                    client=SimpleNamespace(workerList=lambda: []),
                    timeout=0.05,
                    poll_interval=0.01,
                )
            self.assertFalse(res_empty["acknowledged"])

    def test_bare_windows_drive_normalization_tcp_port_and_skills_symlink(self) -> None:
        """Bare drive paths append backslash, test_tcp_connection honors host:port, and skills symlink sets dir flag."""
        self.assertEqual(ds_mod.normalize_share_path("D:"), "D:\\")
        self.assertEqual(ds_mod.normalize_share_path(r"\\?\D:"), "D:\\")
        self.assertEqual(ds_mod.map_source_to_result_dir(r"C:\Data\SiteA", r"C:\Data", "D:"), r"D:\SiteA")

        dialed: list[tuple[str, int]] = []

        class _Conn:
            def __enter__(self) -> _Conn:
                return self

            def __exit__(self, *_a: object) -> None:
                pass

        with patch.object(
            hw_mod.socket, "create_connection", side_effect=lambda addr, timeout=3.0: dialed.append(addr) or _Conn()
        ):
            self.assertTrue(hw_mod.test_tcp_connection("192.168.1.10:5900", 5840))
            self.assertTrue(hw_mod.test_tcp_connection("[::1]:5901", 5840))
        self.assertEqual(dialed, [("192.168.1.10", 5900), ("::1", 5901)])

        # Verify sync_symlinks passes target_is_directory=True
        with tempfile.TemporaryDirectory() as td:
            repo_dir = os.path.join(td, "repo")
            skill_dir = os.path.join(repo_dir, "skills", "user", "demo-skill")
            agents_dir = os.path.join(repo_dir, ".agents", "skills")
            os.makedirs(skill_dir, exist_ok=True)
            with open(os.path.join(skill_dir, "SKILL.md"), "w", encoding="utf-8") as sf:
                sf.write("---\nname: demo-skill\ndescription: demo\n---\n# Demo\n")

            validator = skills_cli.SkillValidator(skills_cli.Path(repo_dir))
            validator.skills_dir = skills_cli.Path(repo_dir) / "skills"
            validator.agents_skills_dir = skills_cli.Path(agents_dir)

            symlink_calls: list[tuple[str, str, bool]] = []
            with patch.object(
                skills_cli.os,
                "symlink",
                side_effect=lambda src, dst, target_is_directory=False: symlink_calls.append(
                    (src, dst, target_is_directory)
                ),
            ):
                created, _pruned, _logs = validator.sync_symlinks()
            self.assertEqual(created, 1)
            self.assertEqual(len(symlink_calls), 1)
            self.assertTrue(symlink_calls[0][2])
            if os.name == "nt":
                self.assertIn("\\", symlink_calls[0][0])

    def test_round8_orchestrator_icp_promotion_telemetry_and_building_cli(self) -> None:
        """Round-8 X1-X6 & X11: orchestrator CRS/Cesium/crop, ICP marker_crs promotion, CLI preset, and walk cycles."""
        with tempfile.TemporaryDirectory() as td:
            # X1 & X11: orchestrator uses camera_crs/marker_crs -> UTM and mkdirs tileset.json dir for unknown format
            ft_crs = _FakeCrs(_FTUS_WKT, "ftUS")
            ft_to_m = 1200.0 / 3937.0

            orch_xform_srcs: list[object] = []

            class _FakeOrchCS:
                def __init__(self, spec: str) -> None:
                    self.wkt = _UTM48N_WKT if "326" in spec else _WGS84_WKT
                    self.name = spec

                @staticmethod
                def transform(_pt: _Vec, src: object, _dst: object) -> _Vec:
                    orch_xform_srcs.append(src)
                    return _Vec([106.7, 10.8, 50.0])

            def _mk_task() -> SimpleNamespace:
                return SimpleNamespace(name="")

            fake_orch_ms = SimpleNamespace(
                CoordinateSystem=_FakeOrchCS,
                OrthoProjection=lambda: SimpleNamespace(crs=None),
                DataSource=SimpleNamespace(
                    PointCloudData=1, ElevationData=2, ModelData=3, OrthomosaicData=4, DepthMapsData=5
                ),
                ImageFormat=SimpleNamespace(ImageFormatPNG=1),
                ImageCompression=lambda: SimpleNamespace(tiff_compression=1, tiff_big=True),
                TiledModelFormat=SimpleNamespace(
                    TiledModelFormatCesium=1, TiledModelFormatSLPK=2, TiledModelFormatTLS=3
                ),
                FaceCount=SimpleNamespace(CustomFaceCount=1, MediumFaceCount=2),
                SurfaceType=SimpleNamespace(Arbitrary=1),
                FilterMode=SimpleNamespace(ModerateFiltering=1),
                MappingMode=SimpleNamespace(GenericMapping=1),
                BlendingMode=SimpleNamespace(MosaicBlending=1),
                Interpolation=SimpleNamespace(EnabledInterpolation=1),
                ReferencePreselectionMode=SimpleNamespace(ReferencePreselectionEstimated=1),
                Tasks=SimpleNamespace(
                    BuildTiledModel=_mk_task,
                    ExportTiledModel=_mk_task,
                    BuildOrthomosaic=_mk_task,
                ),
            )
            ch_cam_crs = SimpleNamespace(
                crs=_FakeCrs(_WGS84_WKT, "WGS 84"),
                camera_crs=ft_crs,
                marker_crs=None,
                cameras=[
                    SimpleNamespace(
                        reference=SimpleNamespace(
                            enabled=True, location=_Vec([685000 / ft_to_m, 1194000 / ft_to_m, 10])
                        )
                    )
                ],
                markers=[],
                transform=None,
            )
            with patch.object(orch_mod, "Metashape", fake_orch_ms):
                tasks, _ = orch_mod.build_unified_cluster_pipeline_tasks(
                    chunk=ch_cam_crs,
                    output_dir=td,
                    project_name="SiteR8",
                    align_photos=False,
                    build_depth_maps=False,
                    build_mesh=False,
                    build_texture=False,
                    build_tiled_model=True,
                    tiled_model_format="3dtiles",
                    build_orthomosaic=True,
                    ortho_resolution=0.05,
                )
            exp_tiled = next(t for t in tasks if getattr(t, "format", None) == 1)
            build_ortho = next(t for t in tasks if hasattr(t, "resolution"))
            self.assertTrue(exp_tiled.path.endswith("SiteR8_tiled_model/tileset.json"))
            self.assertTrue(os.path.isdir(os.path.join(td, "SiteR8_tiled_model")))
            self.assertIn("32648", build_ortho.projection.crs.name)
            self.assertGreater(build_ortho.resolution, 0.0)
            self.assertTrue(orch_xform_srcs and all(s is ft_crs for s in orch_xform_srcs))

            orch_xform_srcs.clear()
            ch_gcp_only = SimpleNamespace(
                crs=_FakeCrs(_WGS84_WKT, "WGS 84"),
                camera_crs=None,
                marker_crs=ft_crs,
                cameras=[],
                markers=[SimpleNamespace(reference=SimpleNamespace(enabled=True, location=_Vec([1.0, 2.0, 3.0])))],
                transform=None,
            )
            with patch.object(orch_mod, "Metashape", fake_orch_ms):
                gcp_tasks, _ = orch_mod.build_unified_cluster_pipeline_tasks(
                    chunk=ch_gcp_only,
                    output_dir=td,
                    project_name="SiteR8Gcp",
                    align_photos=False,
                    build_depth_maps=False,
                    build_mesh=False,
                    build_texture=False,
                    build_orthomosaic=True,
                )
            gcp_ortho = next(t for t in gcp_tasks if hasattr(t, "cull_faces"))
            self.assertIn("32648", gcp_ortho.projection.crs.name)
            self.assertTrue(orch_xform_srcs and all(s is ft_crs for s in orch_xform_srcs))

            # X2: build_cluster_crop_task('gps-square') preserves local (0,0) cameras & disabled Null-Island refs
            with patch.object(orch_mod, "Metashape", SimpleNamespace(Tasks=SimpleNamespace(RunScript=_mk_task))):
                t_crop = orch_mod.build_cluster_crop_task("gps-square", padding=0.05)
            local_cams = [
                SimpleNamespace(
                    enabled=True,
                    transform=_IdentMat(),
                    center=_Vec([float(i) * 10.0, 0.0, 0.0]),
                    reference=SimpleNamespace(enabled=True, location=_Vec([float(i + 1) * 10.0, 10.0, 10.0])),
                )
                for i in range(3)
            ] + [
                # Valid local origin (0,0) camera far along X; reverting is_lin drops it and shrinks span from >100 to ~22
                SimpleNamespace(
                    enabled=True,
                    transform=_IdentMat(),
                    center=_Vec([150.0, 0.0, 0.0]),
                    reference=SimpleNamespace(enabled=True, location=_Vec([0.0, 0.0, 10.0])),
                )
            ]
            local_chunk = SimpleNamespace(
                crs=_FakeCrs('LOCAL_CS["Local Coordinates"]', "Local"),
                camera_crs=None,
                cameras=local_cams,
                tie_points=None,
                meta={},
                transform=SimpleNamespace(scale=1.0),
                region=SimpleNamespace(rot=_IdentMat(), center=_Vec([0.0, 0.0, 0.0]), size=_Vec([0.0, 0.0, 0.0])),
            )
            fake_app_ms = SimpleNamespace(
                app=SimpleNamespace(document=SimpleNamespace(chunk=local_chunk)),
                Vector=_Vec,
                Matrix=_IdentMat,
            )
            with (
                patch.dict(sys.modules, {"Metashape": fake_app_ms}),
                redirect_stdout(io.StringIO()),
            ):
                exec(compile(t_crop.code, "<gps_crop>", "exec"), {"math": math})
            self.assertGreater(local_chunk.region.size.x, 100.0)

            wgs_crop_cams = [
                SimpleNamespace(
                    enabled=True,
                    transform=_IdentMat(),
                    center=_Vec([float(i) * 10.0, 0.0, 0.0]),
                    reference=SimpleNamespace(enabled=True, location=_Vec([106.7, 10.8, 50.0])),
                )
                for i in range(3)
            ]
            # 4th camera has disabled (0,0) GPS prior but valid visual center -> must NOT be dropped as Null Island
            wgs_crop_cams.append(
                SimpleNamespace(
                    enabled=True,
                    transform=_IdentMat(),
                    center=_Vec([150.0, 0.0, 0.0]),
                    reference=SimpleNamespace(enabled=False, location=_Vec([0.0, 0.0, 50.0])),
                )
            )
            wgs_chunk = SimpleNamespace(
                crs=_FakeCrs(_WGS84_WKT, "WGS 84"),
                camera_crs=None,
                cameras=wgs_crop_cams,
                tie_points=None,
                meta={},
                transform=SimpleNamespace(scale=1.0),
                region=SimpleNamespace(rot=_IdentMat(), center=_Vec([0.0, 0.0, 0.0]), size=_Vec([0.0, 0.0, 0.0])),
            )
            fake_app_wgs = SimpleNamespace(
                app=SimpleNamespace(document=SimpleNamespace(chunk=wgs_chunk)),
                Vector=_Vec,
                Matrix=_IdentMat,
            )
            with (
                patch.dict(sys.modules, {"Metashape": fake_app_wgs}),
                redirect_stdout(io.StringIO()),
            ):
                exec(compile(t_crop.code, "<gps_crop_wgs>", "exec"), {"math": math})
            self.assertGreater(wgs_chunk.region.size.x, 100.0)

            # X3: promoted backbone inherits marker_crs before updateTransform()
            utm_crs = _FakeCrs(_UTM48N_WKT, "UTM48N")
            wgs_crs = _FakeCrs(_WGS84_WKT, "WGS 84")
            upd_marker_crs: list[object] = []

            def _make_icp_cam(k: int, path: str, aligned: bool = True) -> SimpleNamespace:
                return SimpleNamespace(
                    key=k,
                    enabled=True,
                    transform=_IdentMat() if aligned else None,
                    center=_Vec([float(k), 0.0, 50.0]) if aligned else None,
                    sensor=SimpleNamespace(key=1, width=32, height=32, focal_length=4.0, pixel_width=0.001, meta={}),
                    photo=SimpleNamespace(path=path, meta={}),
                    reference=SimpleNamespace(
                        enabled=True, location=_Vec([106.7, 10.8, 50.0]), accuracy=_Vec([5.0, 5.0, 5.0])
                    ),
                    meta={},
                )

            p_main = [os.path.join(td, f"m_{i}.jpg") for i in range(3)]
            p_res = [os.path.join(td, f"r_{i}.jpg") for i in range(6)]
            for fp in p_main + p_res:
                with open(fp, "wb") as f:
                    f.write(b"\xff\xd8\xff\xd9")
            orig_ch = SimpleNamespace(
                key=1,
                label="Orig",
                crs=utm_crs,
                camera_crs=wgs_crs,
                marker_crs=utm_crs,
                cameras=[_make_icp_cam(i + 1, p, True) for i, p in enumerate(p_main)]
                + [_make_icp_cam(i + 10, p, False) for i, p in enumerate(p_res)],
                sensors=[],
                markers=[
                    SimpleNamespace(
                        label="GCP1",
                        reference=SimpleNamespace(location=_Vec([685000, 1194000, 12]), accuracy=None, enabled=True),
                        projections={},
                    )
                ],
                meta={},
                transform=SimpleNamespace(matrix=_IdentMat(), scale=1.0),
                region=SimpleNamespace(rot=_IdentMat(), center=_Vec([0, 0, 0]), size=_Vec([10, 10, 10])),
                optimizeCameras=lambda **_kw: None,
            )

            def _mk_new_ch(
                label: str, crs: object, cam_crs: object, mk_crs: object, cams: list[SimpleNamespace]
            ) -> SimpleNamespace:
                ch_ns = SimpleNamespace(
                    key=hash(label) & 0xFFFF,
                    label=label,
                    crs=crs,
                    camera_crs=cam_crs,
                    marker_crs=mk_crs,
                    cameras=list(cams),
                    sensors=[],
                    markers=[],
                    tie_points=None,
                    meta={},
                    transform=SimpleNamespace(matrix=_IdentMat(), scale=1.0),
                    region=SimpleNamespace(rot=_IdentMat(), center=_Vec([0, 0, 0]), size=_Vec([10, 10, 10])),
                    remove=lambda _xs: None,
                    matchPhotos=lambda **_k: None,
                    optimizeCameras=lambda **_k: None,
                    resetRegion=lambda: None,
                )
                ch_ns.updateTransform = lambda c=ch_ns: upd_marker_crs.append((c.label, c.marker_crs, len(c.markers)))
                ch_ns.addMarker = (
                    lambda c=ch_ns: c.markers.append(
                        SimpleNamespace(
                            label="",
                            reference=SimpleNamespace(location=None, accuracy=None, enabled=True),
                            projections={},
                        )
                    )
                    or c.markers[-1]
                )

                def _align_ch(c: SimpleNamespace = ch_ns, **_k: object) -> None:
                    # Simulate Metashape clearing override CRS during alignCameras so promotion assignment must restore it
                    c.marker_crs = None
                    for i, cam_item in enumerate(c.cameras):
                        cam_item.transform = _IdentMat()
                        cam_item.center = _Vec([float(i), 0.0, 50.0])

                ch_ns.alignCameras = _align_ch
                ch_ns.addPhotos = lambda ps, c=ch_ns: c.cameras.extend(
                    _make_icp_cam(i + 100, p, False) for i, p in enumerate(ps)
                )
                return ch_ns

            orig_ch.copy = lambda: _mk_new_ch("Main", utm_crs, wgs_crs, utm_crs, orig_ch.cameras[:3])
            fake_doc = SimpleNamespace(
                chunks=[orig_ch],
                chunk=orig_ch,
                addChunk=lambda: _mk_new_ch("Res", None, None, None, []),
                remove=lambda _xs: None,
                mergeChunks=lambda **_k: None,
            )
            fake_icp_ms = SimpleNamespace(
                Vector=_Vec,
                Matrix=_IdentMat,
                CoordinateSystem=lambda spec: _FakeCrs(_UTM48N_WKT if "326" in spec else _WGS84_WKT, spec),
                ReferencePreselectionMode=SimpleNamespace(ReferencePreselectionSource=1),
                Shutter=SimpleNamespace(Model=SimpleNamespace(Disabled=0, Regularized=2)),
            )
            with (
                patch.object(icp_mod, "Metashape", fake_icp_ms),
                patch.object(icp_mod, "ensure_bridge_runtime", return_value="/fake/py"),
                patch.object(icp_mod, "_build_stage0_cloud", return_value=False),
                patch.object(
                    icp_mod,
                    "compute_block_backbone_score",
                    side_effect=lambda cams, **_k: (len(cams) * 10.0, len(cams) * 2, len(cams), True),
                ),
                patch.object(
                    icp_mod,
                    "_evaluate_island_rigidity",
                    return_value={"is_rigid": True, "is_catastrophic": False},
                ),
                redirect_stdout(io.StringIO()),
            ):
                icp_mod.bridge_disconnected_islands(
                    doc=fake_doc,
                    chunk=orig_ch,
                    audit_result={"main_island": [1, 2, 3], "bridge_candidates": [], "kept_distant": []},
                    unaligned_groups=[[10, 11, 12, 13, 14, 15]],
                    min_island_cams=3,
                )
            self.assertIn(("_ICP_Rescue_1", utm_crs, 1), upd_marker_crs)

            # X4: metashape_reconstruction --preset building forwards pro_mode=True
            cli_calls: list[dict[str, object]] = []
            with (
                patch.dict(sys.modules, {"Metashape": SimpleNamespace(app=SimpleNamespace())}),
                patch.object(sys, "argv", [mr_mod.__file__, "--images", td, "--output", td, "--preset", "building"]),
                patch.object(pipe_mod, "run_reconstruction", side_effect=lambda **kw: cli_calls.append(kw)),
                redirect_stdout(io.StringIO()),
            ):
                runpy.run_path(mr_mod.__file__, run_name="__main__")
            self.assertEqual(len(cli_calls), 1)
            self.assertTrue(cli_calls[0]["pro_mode"])

            # X5 & X6: telemetry discover_image_subfolder_groups & submit_cluster_batch find_photos_in_directory break cycles
            cyc_root = os.path.join(td, "cyc")
            sub_dir = os.path.join(cyc_root, "Flight1")
            loop_dir = os.path.join(sub_dir, "Loop")
            os.makedirs(sub_dir, exist_ok=True)
            with open(os.path.join(sub_dir, "dji_01.jpg"), "wb") as f:
                f.write(b"jpg")
            real_cyc = False
            try:
                if sys.platform == "win32":
                    real_cyc = (
                        subprocess.run(
                            ["cmd", "/c", "mklink", "/J", loop_dir, cyc_root], capture_output=True
                        ).returncode
                        == 0
                    )
                else:
                    os.symlink(cyc_root, loop_dir, target_is_directory=True)
                    real_cyc = True
                if not real_cyc:
                    os.makedirs(loop_dir, exist_ok=True)
                    with patch.object(
                        os.path,
                        "realpath",
                        side_effect=lambda p: os.path.abspath(cyc_root)
                        if os.path.abspath(p) == os.path.abspath(loop_dir)
                        else os.path.abspath(p),
                    ):
                        groups = tel_mod.discover_image_subfolder_groups(cyc_root, deduplicate=False)
                        photos = scb_mod.find_photos_in_directory(cyc_root)
                else:
                    groups = tel_mod.discover_image_subfolder_groups(cyc_root, deduplicate=False)
                    photos = scb_mod.find_photos_in_directory(cyc_root)
                self.assertEqual(len(groups.get("Flight1", [])), 1)
                self.assertEqual(len(photos), 1)
            finally:
                if real_cyc and os.path.exists(loop_dir):
                    try:
                        (os.rmdir if sys.platform == "win32" else os.unlink)(loop_dir)
                    except OSError:
                        pass

    def test_round8_wildcard_and_hostport_cluster_connection_resolution(self) -> None:
        """Round-8 X7-X10: wildcard 0.0.0.0/:: and host:port resolve cleanly across core, cluster, and CLI."""
        self.assertIs(cu_mod.resolve_cluster_server_address, hw_mod.resolve_cluster_server_address)
        self.assertIn("resolve_cluster_server_address", cu_mod.__all__)

        # X10: connect_network_client & test_tcp_connection map wildcards to loopback
        conn_calls: list[tuple[object, ...]] = []
        cli = SimpleNamespace(connect=lambda *a: conn_calls.append(a))
        hw_mod.connect_network_client(cli, "0.0.0.0:5900", 5840)
        hw_mod.connect_network_client(cli, "::", 5840)
        self.assertEqual(conn_calls, [("127.0.0.1", 5900), ("::1", 5840)])

        dialed: list[tuple[str, int]] = []

        class _Ctx:
            def __enter__(self) -> _Ctx:
                return self

            def __exit__(self, *_a: object) -> None:
                pass

        with patch.object(
            hw_mod.socket, "create_connection", side_effect=lambda addr, timeout=3.0: dialed.append(addr) or _Ctx()
        ):
            self.assertTrue(hw_mod.test_tcp_connection("0.0.0.0:5900", 5840))
            self.assertTrue(hw_mod.test_tcp_connection("[::]:5901", 5840))
        self.assertEqual(dialed, [("127.0.0.1", 5900), ("::1", 5901)])

        # X10: generate_worker_bat_content resolves 0.0.0.0 -> LAN IP
        with patch.object(hw_mod, "get_primary_lan_ip", return_value="192.168.1.50"):
            bat = hw_mod.generate_worker_bat_content(host="0.0.0.0", port="5900", root_path=r"\\SRV\Share")
        self.assertIn("192.168.1.50:5900", bat)
        self.assertNotIn("0.0.0.0", bat)

        # X8: run_dual_share_cluster_pipeline resolves 0.0.0.0:5900
        with tempfile.TemporaryDirectory() as td:
            src_r = os.path.join(td, "src")
            res_r = os.path.join(td, "res")
            site = os.path.join(src_r, "SiteX")
            os.makedirs(site, exist_ok=True)
            os.makedirs(res_r, exist_ok=True)
            with open(os.path.join(site, "a.jpg"), "wb") as f:
                f.write(b"jpg")
            enq_jobs: list[object] = []
            with (
                patch.object(hw_mod, "get_primary_lan_ip", return_value="192.168.1.50"),
                redirect_stdout(io.StringIO()),
            ):
                ds_mod.run_dual_share_cluster_pipeline(
                    source_share=src_r,
                    result_share=res_r,
                    result_network_root=res_r,
                    server_host="0.0.0.0:5900",
                    discovery_depth=0,
                    min_headroom_gb=0.0,
                    expected_assets=[],
                    export_obj=False,
                    export_ortho=False,
                    execute_fn=lambda job: enq_jobs.append(job) or {"success": True},
                )
            self.assertEqual(enq_jobs[0].extra_args["network_host"], "192.168.1.50")
            self.assertEqual(enq_jobs[0].extra_args["network_port"], 5900)

        # X9 & X10: supervisor, abort_remote_worker, and launch_worker resolve 0.0.0.0:5900
        sup_conn: list[tuple[object, ...]] = []

        class _ExitSup(BaseException):
            pass

        sup = sup_mod.ClusterSupervisor(stop_on_failure=True)
        sup.queue.append(
            sup_mod.QueueJob(
                images_dir="C:\\i",
                output_dir="C:\\o",
                project_name="S",
                extra_args={"network_host": "0.0.0.0", "network_port": 5900},
            )
        )
        sup_ms = SimpleNamespace(
            NetworkClient=lambda: SimpleNamespace(workerList=lambda: [], disconnect=lambda: None, batchList=lambda: [])
        )
        with (
            patch.object(sup_mod, "Metashape", sup_ms),
            patch.object(hw_mod, "get_primary_lan_ip", return_value="192.168.1.50"),
            patch.object(
                sup_mod,
                "connect_network_client",
                side_effect=lambda _c, h, p: sup_conn.append((h, p)) or (_ for _ in ()).throw(_ExitSup()),
            ),
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(_ExitSup):
                sup.run_concurrent_queue()
        self.assertEqual(sup_conn, [("192.168.1.50", 5900)])

        ab_conn: list[tuple[object, ...]] = []
        ab_ms = SimpleNamespace(NetworkClient=lambda: SimpleNamespace(disconnect=lambda: None))
        with tempfile.TemporaryDirectory() as td:
            with (
                patch.object(abort_mod, "Metashape", ab_ms),
                patch.object(hw_mod, "get_primary_lan_ip", return_value="192.168.1.50"),
                patch.object(abort_mod, "connect_network_client", side_effect=lambda _c, h, p: ab_conn.append((h, p))),
                patch.object(abort_mod, "dispatch_abort_signal", return_value=True),
                redirect_stdout(io.StringIO()),
            ):
                abort_mod.abort_remote_worker(
                    "w1", shared_root=td, server_host="0.0.0.0:5900", timeout=0.05, poll_interval=0.01
                )
        self.assertEqual(ab_conn, [("192.168.1.50", 5900)])

        lw_cmds: list[list[str]] = []

        class _ExitLW(BaseException):
            pass

        with tempfile.TemporaryDirectory() as td:
            with (
                patch.object(
                    lw_mod.sys,
                    "argv",
                    ["lw.py", "--non-interactive", "--host", "0.0.0.0:5900", "--root", td, "--gpu-mask", "1"],
                ),
                patch.object(hw_mod, "get_primary_lan_ip", return_value="192.168.1.50"),
                patch.object(lw_mod.cu, "get_primary_lan_ip", return_value="192.168.1.50"),
                patch.object(lw_mod.cu, "detect_gpu_devices", return_value=[]),
                patch.object(lw_mod.cu, "find_metashape_path", return_value=sys.executable),
                patch.object(lw_mod.cu, "test_tcp_connection", return_value=True),
                patch.object(lw_mod.cu, "test_unc_path", return_value=(True, "")),
                patch.object(lw_mod.cu, "load_cluster_config", return_value={}),
                patch.object(lw_mod.cu, "save_cluster_config"),
                patch.object(lw_mod.cu, "cleanup_stale_worker_processes", return_value=0),
                patch.object(
                    lw_mod.subprocess,
                    "Popen",
                    side_effect=lambda cmd, **_k: lw_cmds.append(list(cmd)) or (_ for _ in ()).throw(_ExitLW()),
                ),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(_ExitLW):
                    lw_mod._run_worker_lifecycle(manage_pid=False)
        self.assertIn("192.168.1.50:5900", lw_cmds[0])

        # X7: pipeline.run_reconstruction does not produce host:port:port when network_host includes explicit port
        pipe_conn: list[tuple[object, ...]] = []
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "a.jpg"), "wb") as f:
                f.write(b"jpg")
            pipe_cli = SimpleNamespace(
                connect=lambda *a: pipe_conn.append(a),
                disconnect=lambda: None,
                workerList=lambda: [],
            )
            pipe_ch = SimpleNamespace(
                label="P",
                crs=None,
                camera_crs=None,
                marker_crs=None,
                cameras=[],
                markers=[],
                model=None,
                point_cloud=None,
                elevation=None,
                orthomosaic=None,
                meta={},
                region=SimpleNamespace(rot=_IdentMat(), center=_Vec([0, 0, 0]), size=_Vec([10, 10, 10])),
                addPhotos=lambda *_a, **_k: None,
                resetRegion=lambda: None,
            )
            pipe_doc = SimpleNamespace(
                chunks=[pipe_ch], chunk=pipe_ch, addChunk=lambda: pipe_ch, save=lambda *_a: None, clear=lambda: None
            )
            pipe_ms = SimpleNamespace(
                app=SimpleNamespace(settings=SimpleNamespace(), gpu_mask=0, cpu_enable=True, enumGPUDevices=lambda: []),
                Document=lambda: pipe_doc,
                NetworkClient=lambda: pipe_cli,
                Vector=_Vec,
                CoordinateSystem=lambda s: _FakeCrs(s),
                OrthoProjection=lambda: SimpleNamespace(crs=None),
            )
            with (
                patch.object(pipe_mod, "Metashape", pipe_ms),
                patch.object(pipe_mod, "save_checkpoint", return_value=pipe_ch),
                redirect_stdout(io.StringIO()),
            ):
                pipe_mod.run_reconstruction(
                    images_dir=td,
                    output_dir=td,
                    project_name="NetTest",
                    preset="custom",
                    local_scratch_staging=False,
                    network_enable=True,
                    network_host="192.168.1.50:5900",
                    network_port=5840,
                    align_photos=False,
                    build_depth_maps=False,
                    build_point_cloud=False,
                    build_mesh=False,
                    build_texture=False,
                    build_orthomosaic=False,
                    export_obj=False,
                    export_ortho=False,
                    deduplicate_raw=False,
                    min_quality=0.0,
                )
        self.assertEqual(pipe_conn, [("192.168.1.50", 5900)])

    def test_round9_crs_wkt2_orchestrator_parity_and_pipeline_edges(self) -> None:
        """Round-9 R9-D1/D2 & R9-F1/F2/F4/F5/F6/F8: WKT2 keywords, orch parity, source_share, export errors, and multi-chunk."""
        # R9-F1: ISO 19162 WKT2 PROJECTEDCRS, COMPOUNDCRS+PROJECTEDCRS, and ECEF GEODETICCRS
        wkt2_proj = (
            'PROJECTEDCRS["WGS 84 / UTM zone 48N",'
            'BASEGEOGCRS["WGS 84",DATUM["World Geodetic System 1984",ELLIPSOID["WGS 84",6378137,298.257223563,LENGTHUNIT["metre",1]]]],'
            'CONVERSION["UTM zone 48N"],CS[Cartesian,2],AXIS["easting",east],AXIS["northing",north],LENGTHUNIT["US survey foot",0.3048006096012192]]'
        )
        wkt2_comp = f'COMPOUNDCRS["UTM+EGM96",{wkt2_proj},VERTICALCRS["EGM96",VDATUM["EGM96"],CS[vertical,1],LENGTHUNIT["metre",1]]]'
        wkt2_ecef = 'GEODETICCRS["WGS 84",DATUM["WGS 84",ELLIPSOID["WGS 84",6378137,298.257223563]],CS[Cartesian,3],LENGTHUNIT["metre",1]]'
        for spec, exp_kind in ((wkt2_proj, "projected"), (wkt2_comp, "projected"), (wkt2_ecef, "geocentric")):
            c_obj = _FakeCrs(spec, "WKT2")
            self.assertEqual(crs_mod.classify_crs(c_obj), exp_kind)
            self.assertEqual(crs_mod.is_linear_crs(c_obj), exp_kind == "projected")
        self.assertAlmostEqual(
            crs_mod.crs_linear_unit_to_meters(_FakeCrs(wkt2_proj, "WKT2")), 1200.0 / 3937.0, places=7
        )

        # R9-D2, R9-F2, R9-F5: orchestrator None transform, meter ortho_resolution on ftUS, ECEF + PC CRS, untextured save_texture
        ft_crs = _FakeCrs(_FTUS_WKT, "ftUS")
        ecef_crs = _FakeCrs(wkt2_ecef, "EPSG::4978")

        class _NoneCS:
            def __init__(self, spec: str) -> None:
                self.wkt = _UTM48N_WKT if "326" in spec else (_FTUS_WKT if "2227" in spec else _WGS84_WKT)
                self.name = spec

            @staticmethod
            def transform(_pt: _Vec, _src: object, _dst: object) -> None:
                return None

        def _mk_t() -> SimpleNamespace:
            return SimpleNamespace(name="")

        fake_ms_r9 = SimpleNamespace(
            CoordinateSystem=_NoneCS,
            OrthoProjection=lambda: SimpleNamespace(crs=None),
            DataSource=SimpleNamespace(
                PointCloudData=1, ElevationData=2, ModelData=3, OrthomosaicData=4, TiePointsData=6, DepthMapsData=5
            ),
            ImageFormat=SimpleNamespace(ImageFormatPNG=1, ImageFormatTIFF=2),
            BlendingMode=SimpleNamespace(MosaicBlending=1),
            MappingMode=SimpleNamespace(GenericMapping=1),
            Interpolation=SimpleNamespace(EnabledInterpolation=1),
            FilterMode=SimpleNamespace(ModerateFiltering=1),
            FaceCount=SimpleNamespace(CustomFaceCount=1, MediumFaceCount=2),
            SurfaceType=SimpleNamespace(Arbitrary=1),
            ReferencePreselectionMode=SimpleNamespace(ReferencePreselectionEstimated=1),
            TiledModelFormat=SimpleNamespace(TiledModelFormatCesium=1, TiledModelFormatSLPK=2, TiledModelFormatTLS=3),
            ImageCompression=lambda: SimpleNamespace(
                TiffCompression=SimpleNamespace(TiffCompressionLZW=1), tiff_compression=1, tiff_big=True
            ),
            ModelFormat=SimpleNamespace(ModelFormatOBJ=1, ModelFormatGLTF=2, ModelFormatFBX=3),
            PointCloudFormat=SimpleNamespace(PointCloudFormatLAZ=1, PointCloudFormatPLY=2),
        )
        fake_ms_r9.Tasks = SimpleNamespace(BuildOrthomosaic=_mk_t, ExportModel=_mk_t, ExportPointCloud=_mk_t)
        ch_ft = SimpleNamespace(
            crs=ft_crs,
            camera_crs=ft_crs,
            marker_crs=None,
            cameras=[SimpleNamespace(reference=SimpleNamespace(enabled=True, location=_Vec([6000000, 2000000, 100])))],
            markers=[],
            model=SimpleNamespace(faces=[1], textures=[]),
            point_cloud=SimpleNamespace(point_count=100),
            transform=None,
        )
        with tempfile.TemporaryDirectory() as td:
            with patch.object(orch_mod, "Metashape", fake_ms_r9):
                ft_tasks, _ = orch_mod.build_unified_cluster_pipeline_tasks(
                    chunk=ch_ft,
                    output_dir=td,
                    project_name="FtProj",
                    align_photos=False,
                    build_depth_maps=False,
                    build_mesh=False,
                    build_texture=False,
                    build_orthomosaic=True,
                    ortho_resolution=0.05,
                    export_obj=True,
                    export_glb=True,
                    export_point_cloud=True,
                )
            t_om = next(t for t in ft_tasks if hasattr(t, "cull_faces"))
            self.assertAlmostEqual(t_om.resolution, 0.05, places=6)
            t_obj = next(t for t in ft_tasks if getattr(t, "format", None) == 1 and hasattr(t, "save_texture"))
            t_glb = next(t for t in ft_tasks if getattr(t, "format", None) == 2 and hasattr(t, "embed_texture"))
            self.assertFalse(t_obj.save_texture)
            self.assertFalse(t_glb.save_texture)
            self.assertFalse(t_glb.embed_texture)

            # None returned from CoordinateSystem.transform must not crash when chunk.crs=WGS84 + camera_crs=ftUS
            ch_none_xf = SimpleNamespace(
                crs=_FakeCrs(_WGS84_WKT, "WGS 84"),
                camera_crs=ft_crs,
                marker_crs=ft_crs,
                cameras=[SimpleNamespace(reference=SimpleNamespace(enabled=True, location=_Vec([1.0, 2.0, 3.0])))],
                markers=[SimpleNamespace(reference=SimpleNamespace(enabled=True, location=_Vec([1.0, 2.0, 3.0])))],
                transform=None,
            )
            with patch.object(orch_mod, "Metashape", fake_ms_r9):
                nx_tasks, _ = orch_mod.build_unified_cluster_pipeline_tasks(
                    chunk=ch_none_xf,
                    output_dir=td,
                    project_name="NoneXform",
                    align_photos=False,
                    build_depth_maps=False,
                    build_mesh=False,
                    build_texture=False,
                    build_orthomosaic=True,
                )
            t_om_nx = next(t for t in nx_tasks if hasattr(t, "cull_faces"))
            self.assertIs(t_om_nx.projection.crs, ch_none_xf.crs)

            # ECEF geocentric CRS sets UTM projection & ExportPointCloud .crs; compound geoid leaves .crs unset
            class _ProjCS(_FakeCrs):
                def __init__(self, spec: str) -> None:
                    super().__init__(_UTM48N_WKT if "326" in spec else _WGS84_WKT, spec)

                def project(self, _v: _Vec) -> _Vec:
                    return _Vec([106.7, 10.8, 50.0])

            fake_ms_r9.CoordinateSystem = _ProjCS
            ch_ecef = SimpleNamespace(
                crs=ecef_crs,
                camera_crs=None,
                marker_crs=None,
                cameras=[
                    SimpleNamespace(transform=_IdentMat(), enabled=True, center=_Vec([0.0, 0.0, 0.0]), reference=None)
                ],
                markers=[],
                model=None,
                point_cloud=SimpleNamespace(point_count=50),
                transform=SimpleNamespace(matrix=_IdentMat()),
            )
            with patch.object(orch_mod, "Metashape", fake_ms_r9):
                ecef_tasks, _ = orch_mod.build_unified_cluster_pipeline_tasks(
                    chunk=ch_ecef,
                    output_dir=td,
                    project_name="Ecef",
                    align_photos=False,
                    build_depth_maps=False,
                    build_mesh=False,
                    build_texture=False,
                    build_orthomosaic=True,
                    export_point_cloud=True,
                    export_tie_points=True,
                )
            pc_exps = [t for t in ecef_tasks if hasattr(t, "source_data") and not hasattr(t, "cull_faces")]
            self.assertEqual(len(pc_exps), 2)
            self.assertTrue(all("32648" in getattr(getattr(t, "crs", None), "name", "") for t in pc_exps))

            ch_comp = SimpleNamespace(
                crs=_FakeCrs(_EGM96_COMPOUND_WKT, "WGS84+EGM96"),
                camera_crs=None,
                marker_crs=None,
                cameras=[SimpleNamespace(reference=SimpleNamespace(enabled=True, location=_Vec([106.7, 10.8, 50.0])))],
                markers=[],
                model=None,
                point_cloud=SimpleNamespace(point_count=50),
                transform=None,
            )
            with patch.object(orch_mod, "Metashape", fake_ms_r9):
                comp_tasks, _ = orch_mod.build_unified_cluster_pipeline_tasks(
                    chunk=ch_comp,
                    output_dir=td,
                    project_name="Comp",
                    align_photos=False,
                    build_depth_maps=False,
                    build_mesh=False,
                    build_texture=False,
                    export_point_cloud=True,
                )
            self.assertIsNone(getattr(comp_tasks[0], "crs", None))

            # R9-F4, R9-D1, R9-F6, R9-F8
            self.assertIn("source_share", inspect.signature(pipe_mod.run_reconstruction).parameters)
            sub_a = os.path.join(td, "imgs", "FlightA")
            os.makedirs(sub_a, exist_ok=True)
            with open(os.path.join(sub_a, "a.jpg"), "wb") as f:
                f.write(b"jpg")

            pipe_conn: list[tuple[object, ...]] = []
            match_calls: list[str] = []

            def _mk_pchunk() -> SimpleNamespace:
                return SimpleNamespace(
                    label="",
                    crs=None,
                    camera_crs=None,
                    marker_crs=None,
                    cameras=[],
                    markers=[],
                    model=SimpleNamespace(faces=[1], textures=[]),
                    point_cloud=None,
                    elevation=None,
                    orthomosaic=None,
                    meta={},
                    region=SimpleNamespace(rot=_IdentMat(), center=_Vec([0, 0, 0]), size=_Vec([10, 10, 10])),
                    addPhotos=lambda *_a, **_k: None,
                    resetRegion=lambda: None,
                    matchPhotos=lambda **_k: match_calls.append("m"),
                    alignCameras=lambda **_k: match_calls.append("a"),
                )

            pchunk = _mk_pchunk()
            pdoc = SimpleNamespace(
                chunks=[pchunk],
                chunk=pchunk,
                addChunk=lambda: _mk_pchunk(),
                remove=lambda _c: None,
                save=lambda *_a: None,
                clear=lambda: None,
            )
            p_cli = SimpleNamespace(
                connect=lambda *a: pipe_conn.append(a),
                disconnect=lambda: None,
                workerList=lambda: [{"worker_id": 1, "state": "ready"}],
                batchInfo=lambda _bid: {"state": "completed", "tasks": []},
            )
            p_ms = SimpleNamespace(
                app=SimpleNamespace(settings=SimpleNamespace(), gpu_mask=0, cpu_enable=True, enumGPUDevices=lambda: []),
                Document=lambda: pdoc,
                NetworkClient=lambda: p_cli,
                Vector=_Vec,
                CoordinateSystem=lambda s: _FakeCrs(s),
                OrthoProjection=lambda: SimpleNamespace(crs=None),
                ModelFormat=SimpleNamespace(ModelFormatOBJ=1),
                PointCloudFormat=SimpleNamespace(PointCloudFormatLAZ=1),
                ImageFormat=SimpleNamespace(ImageFormatPNG=1),
                DataSource=SimpleNamespace(PointCloudData=1, ElevationData=2, ModelData=3, OrthomosaicData=4),
                Tasks=SimpleNamespace(ExportModel=lambda: SimpleNamespace(toNetworkTask=lambda _c: object())),
                AlignQuality=SimpleNamespace(HighAccuracy=1),
            )
            with (
                patch.object(pipe_mod, "Metashape", p_ms),
                patch.object(pipe_mod, "save_checkpoint", return_value=pchunk),
                patch.object(pipe_mod, "safe_create_cluster_batch", return_value=(11, False)),
                redirect_stdout(io.StringIO()),
            ):
                # network_enable=False + network_port=None must not crash; multi_chunk + align_photos=False skips align
                pipe_mod.run_reconstruction(
                    images_dir=os.path.join(td, "imgs"),
                    output_dir=td,
                    project_name="R9Multi",
                    preset="custom",
                    multi_chunk="force",
                    align_photos=False,
                    local_scratch_staging=False,
                    network_enable=False,
                    network_port=None,
                    build_depth_maps=False,
                    build_point_cloud=False,
                    build_mesh=False,
                    build_texture=False,
                    build_orthomosaic=False,
                    export_obj=False,
                    export_ortho=False,
                    deduplicate_raw=False,
                    min_quality=0.0,
                )
                self.assertEqual(match_calls, [])

                # network_port=None with embedded host:port resolves to ("192.168.1.50", 5900), and missing PC raises even when OBJ cluster-exported
                with self.assertRaisesRegex(RuntimeError, "PointCloud:missing dense point cloud"):
                    pipe_mod.run_reconstruction(
                        images_dir=os.path.join(td, "imgs"),
                        output_dir=td,
                        project_name="R9Clus",
                        preset="custom",
                        multi_chunk="disable",
                        align_photos=False,
                        local_scratch_staging=False,
                        network_enable=True,
                        network_independent_workers=False,
                        network_host="192.168.1.50:5900",
                        network_port=None,
                        build_depth_maps=False,
                        build_point_cloud=False,
                        build_mesh=False,
                        build_texture=False,
                        build_orthomosaic=False,
                        export_obj=True,
                        export_point_cloud=True,
                        export_ortho=False,
                        deduplicate_raw=False,
                        min_quality=0.0,
                    )
            self.assertEqual(pipe_conn, [("192.168.1.50", 5900)])

            # R9-F8: --preset custom --auto activates auto_params -> analyze_survey_physics
            auto_calls: list[bool] = []
            with (
                patch.dict(sys.modules, {"Metashape": SimpleNamespace(app=SimpleNamespace())}),
                patch.object(
                    sys, "argv", [mr_mod.__file__, "--images", td, "--output", td, "--preset", "custom", "--auto"]
                ),
                patch.object(
                    pipe_mod, "run_reconstruction", side_effect=lambda **kw: auto_calls.append(bool(kw["auto_params"]))
                ),
                redirect_stdout(io.StringIO()),
            ):
                runpy.run_path(mr_mod.__file__, run_name="__main__")
            self.assertEqual(auto_calls, [True])

            # R10-D3: verify real pipe_mod.run_reconstruction honors auto_params=True on preset='custom' (vs False)
            phys_spy: list[str] = []
            with (
                patch.object(pipe_mod, "Metashape", p_ms),
                patch.object(pipe_mod, "save_checkpoint", return_value=pchunk),
                patch.object(
                    pipe_mod,
                    "analyze_survey_physics",
                    side_effect=lambda *_a, **_k: phys_spy.append("called") or {"ok": True},
                ),
                patch.object(pipe_mod, "derive_pro_photogrammetry_plan", return_value={}),
                patch.object(pipe_mod, "print_pro_engineering_report"),
                redirect_stdout(io.StringIO()),
            ):
                for auto_flag in (True, False):
                    pipe_mod.run_reconstruction(
                        images_dir=os.path.join(td, "imgs"),
                        output_dir=td,
                        project_name="R10Auto",
                        preset="custom",
                        auto_params=auto_flag,
                        local_scratch_staging=False,
                        network_enable=False,
                        align_photos=False,
                        build_depth_maps=False,
                        build_point_cloud=False,
                        build_mesh=False,
                        build_texture=False,
                        build_orthomosaic=False,
                        export_obj=False,
                        export_ortho=False,
                        deduplicate_raw=False,
                        min_quality=0.0,
                    )
            self.assertEqual(phys_spy, ["called"])

            # R9-F4: sequential ClusterSupervisor forwards source_share when network_enable=True and drops it when False
            seq_calls: list[dict[str, object]] = []
            for is_net_mode in (True, False):
                sup_seq = sup_mod.ClusterSupervisor(min_headroom_gb=0.0, concurrent=False)
                sup_seq.add_job(
                    images_dir=sub_a,
                    output_dir=td,
                    project_name=f"Seq_{is_net_mode}",
                    expected_assets=[],
                    extra_args={
                        "network_enable": is_net_mode,
                        "source_share": td,
                        "network_path": td,
                    },
                )
                with (
                    patch.object(
                        pipe_mod,
                        "run_reconstruction",
                        side_effect=lambda **kw: seq_calls.append(dict(kw)),
                        autospec=True,
                    ),
                    patch.object(
                        sup_mod,
                        "verify_project_deliverables",
                        return_value={"status": "PASS", "summary": "ok", "checks": {}},
                    ),
                    redirect_stdout(io.StringIO()),
                ):
                    sup_seq.run_queue()
            self.assertEqual(seq_calls[0].get("source_share"), td)
            self.assertNotIn("source_share", seq_calls[1])

    def test_round9_updater_staging_junction_containment_and_port_validation(self) -> None:
        """Round-9 R9-F3 & R9-F7: updater/staging contain junctions, and port bounds/wizard normalization hold."""
        # R9-F7: port validation in hardware.py & abort.py
        self.assertEqual(hw_mod.split_host_port("10.0.0.1:99999"), ("10.0.0.1", 5840))
        self.assertEqual(hw_mod.split_host_port(":5840"), ("127.0.0.1", 5840))
        self.assertEqual(hw_mod.format_host_port("10.0.0.1:99999", 99999), "10.0.0.1:5840")
        self.assertEqual(abort_mod._split_host_port("10.0.0.1:99999"), ("10.0.0.1", 5840))
        c_calls: list[tuple[object, ...]] = []
        hw_mod.connect_network_client(SimpleNamespace(connect=lambda *a: c_calls.append(a)), "10.0.0.1", "invalid")
        self.assertEqual(c_calls, [("10.0.0.1", 5840)])

        # R9-F7: supervisor logs [::1]:5840 (bracketed display_endpoint) instead of unbracketed ::1:5840
        sup = sup_mod.ClusterSupervisor(stop_on_failure=True)
        sup.queue.append(
            sup_mod.QueueJob(
                images_dir="C:\\i",
                output_dir="C:\\o",
                project_name="V6",
                extra_args={"network_host": "::1", "network_port": 5840},
            )
        )
        buf = io.StringIO()
        with (
            patch.object(
                sup_mod,
                "Metashape",
                SimpleNamespace(NetworkClient=lambda: SimpleNamespace(workerList=lambda: [], disconnect=lambda: None)),
            ),
            patch.object(sup_mod, "connect_network_client"),
            patch.object(sup_mod, "check_storage_headroom", return_value=(False, 0.0)),
            redirect_stdout(buf),
        ):
            sup.run_concurrent_queue()
        self.assertIn("[::1]:5840", buf.getvalue())

        # R9-F7: launch_worker interactive wizard normalizes 0.0.0.0:5900 before saving config
        saved_confs: list[dict[str, object]] = []

        class _ExitWiz(BaseException):
            pass

        with tempfile.TemporaryDirectory() as td:
            with (
                patch.object(lw_mod.sys, "argv", ["lw.py", "--gpu-mask", "1"]),
                patch.object(lw_mod.sys, "stdin", SimpleNamespace(isatty=lambda: True)),
                patch.object(
                    lw_mod, "run_interactive_wizard", return_value=("0.0.0.0:5900", "5840", td, 1, "Auto", True)
                ),
                patch.object(lw_mod.cu, "get_primary_lan_ip", return_value="192.168.1.50"),
                patch.object(lw_mod.cu, "detect_gpu_devices", return_value=[]),
                patch.object(lw_mod.cu, "find_metashape_path", return_value=sys.executable),
                patch.object(lw_mod.cu, "test_tcp_connection", return_value=True),
                patch.object(lw_mod.cu, "test_unc_path", return_value=(True, "")),
                patch.object(lw_mod.cu, "load_cluster_config", return_value={}),
                patch.object(
                    lw_mod.cu,
                    "save_cluster_config",
                    side_effect=lambda cfg, *_a, **_k: saved_confs.append(dict(cfg)) or "cfg.json",
                ),
                patch.object(lw_mod.cu, "cleanup_stale_worker_processes", return_value=0),
                patch.object(lw_mod.subprocess, "Popen", side_effect=_ExitWiz()),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(_ExitWiz):
                    lw_mod._run_worker_lifecycle(manage_pid=False)
        self.assertEqual(saved_confs[0]["host"], "192.168.1.50")
        self.assertEqual(saved_confs[0]["port"], "5900")

        # R9-F3: mirror_directory_with_prune, _calc_staged_payload_bytes, _merge_tree_atomic skip out-of-tree junctions
        with tempfile.TemporaryDirectory() as td:
            ext_dir = os.path.join(td, "external_keep")
            ext_file = os.path.join(ext_dir, "important.txt")
            src_u = os.path.join(td, "upd_src")
            dst_u = os.path.join(td, "upd_dst")
            junc_u = os.path.join(dst_u, "ext_link")
            os.makedirs(ext_dir, exist_ok=True)
            os.makedirs(src_u, exist_ok=True)
            os.makedirs(dst_u, exist_ok=True)
            with open(ext_file, "w", encoding="utf-8") as f:
                f.write("DO_NOT_DELETE")
            with open(os.path.join(src_u, "a.py"), "w", encoding="utf-8") as f:
                f.write("# ok\n")

            created_j = False
            try:
                if sys.platform == "win32":
                    created_j = (
                        subprocess.run(["cmd", "/c", "mklink", "/J", junc_u, ext_dir], capture_output=True).returncode
                        == 0
                    )
                else:
                    os.symlink(ext_dir, junc_u, target_is_directory=True)
                    created_j = True
                if not created_j:
                    os.makedirs(junc_u, exist_ok=True)
                    with patch.object(
                        os.path,
                        "realpath",
                        side_effect=lambda p: os.path.abspath(ext_dir)
                        if os.path.abspath(p) == os.path.abspath(junc_u)
                        else os.path.abspath(p),
                    ):
                        updater_mod.mirror_directory_with_prune(src_u, dst_u)
                        self.assertEqual(
                            stg_mod._calc_staged_payload_bytes(dst_u), len("# ok\n".replace("\n", os.linesep))
                        )
                        stg_mod._merge_tree_atomic(src_u, dst_u)
                else:
                    updater_mod.mirror_directory_with_prune(src_u, dst_u)
                    self.assertTrue(os.path.isfile(ext_file))
                    self.assertEqual(
                        stg_mod._calc_staged_payload_bytes(dst_u), os.path.getsize(os.path.join(dst_u, "a.py"))
                    )
                    stg_mod._merge_tree_atomic(src_u, dst_u)
                self.assertTrue(os.path.isfile(ext_file))
            finally:
                if created_j and os.path.exists(junc_u):
                    try:
                        (os.rmdir if sys.platform == "win32" else os.unlink)(junc_u)
                    except OSError:
                        pass

    def test_round10_reparse_safety_lock_parity_and_edge_hardening(self) -> None:
        """Round-10 R10-D1/D2 & R10-F1..F8: reparse containment, lockf/live stub, markers, crop floor, and wildcards."""
        # R10-D1: in-tree aaa_link -> real_sub does NOT poison seen_dst and delete real_sub/keep.py
        with tempfile.TemporaryDirectory() as td:
            src_d = os.path.join(td, "src")
            dst_d = os.path.join(td, "dst")
            os.makedirs(os.path.join(src_d, "real_sub"), exist_ok=True)
            os.makedirs(os.path.join(dst_d, "real_sub"), exist_ok=True)
            with open(os.path.join(src_d, "real_sub", "keep.py"), "w", encoding="utf-8") as f:
                f.write("# Copyright (c) 2026\n# SPDX-License-Identifier: Apache-2.0\n")
            with open(os.path.join(dst_d, "real_sub", "keep.py"), "w", encoding="utf-8") as f:
                f.write("old")
            aaa_j = os.path.join(dst_d, "aaa_link")
            created_in = False
            try:
                if sys.platform == "win32":
                    created_in = (
                        subprocess.run(
                            ["cmd", "/c", "mklink", "/J", aaa_j, os.path.join(dst_d, "real_sub")], capture_output=True
                        ).returncode
                        == 0
                    )
                else:
                    os.symlink(os.path.join(dst_d, "real_sub"), aaa_j, target_is_directory=True)
                    created_in = True
                if not created_in:
                    os.makedirs(aaa_j, exist_ok=True)
                    with patch.object(
                        os.path,
                        "realpath",
                        side_effect=lambda p: os.path.abspath(os.path.join(dst_d, "real_sub"))
                        if os.path.abspath(p) == os.path.abspath(aaa_j)
                        else os.path.abspath(p),
                    ):
                        updater_mod.mirror_directory_with_prune(src_d, dst_d)
                        self.assertTrue(os.path.isfile(os.path.join(dst_d, "real_sub", "keep.py")))
                        stg_mod._merge_tree_atomic(src_d, dst_d)
                else:
                    updater_mod.mirror_directory_with_prune(src_d, dst_d)
                    self.assertTrue(os.path.isfile(os.path.join(dst_d, "real_sub", "keep.py")))
                    stg_mod._merge_tree_atomic(src_d, dst_d)
                self.assertTrue(os.path.isfile(os.path.join(dst_d, "real_sub", "keep.py")))
            finally:
                if created_in and os.path.exists(aaa_j):
                    try:
                        (os.rmdir if sys.platform == "win32" else os.unlink)(aaa_j)
                    except OSError:
                        pass

        # R10-D1: POSIX symlink aaa_link -> real_sub must NOT poison seen_* in discovery & license walks
        with tempfile.TemporaryDirectory() as td:
            walk_r = os.path.join(td, "grp")
            real_s = os.path.join(walk_r, "real_sub")
            link_s = os.path.join(walk_r, "aaa_link")
            os.makedirs(real_s, exist_ok=True)
            os.makedirs(link_s, exist_ok=True)
            with open(os.path.join(real_s, "pic.jpg"), "wb") as f:
                f.write(b"jpg")
            with open(os.path.join(real_s, "mod.py"), "w", encoding="utf-8") as f:
                f.write("# missing spdx header intentionally\n")
            with (
                patch.object(
                    os.path,
                    "islink",
                    side_effect=lambda p: os.path.basename(os.path.normpath(p)) == "aaa_link",
                ),
                patch.object(
                    os.path,
                    "realpath",
                    side_effect=lambda p: os.path.abspath(real_s)
                    if os.path.basename(os.path.normpath(p)) == "aaa_link"
                    else os.path.abspath(p),
                ),
            ):
                self.assertEqual(len(scb_mod.find_photos_in_directory(walk_r)), 1)
                self.assertTrue(ds_mod._dir_contains_images(walk_r))
                self.assertEqual(len(tel_mod.discover_image_subfolder_groups(td, deduplicate=False)["grp"]), 1)
                with (
                    patch.object(chk_lic_mod, "REPO_ROOT", chk_lic_mod.Path(walk_r)),
                    redirect_stdout(io.StringIO()),
                ):
                    lic_errs = chk_lic_mod.check_source_spdx_headers()
                    self.assertEqual(len(lic_errs), 1)
                    self.assertIn("real_sub/mod.py", lic_errs[0])

        # R10-F1 & R10-F2: cleanup_scratch_locks & sync_staged_project_to_network block out-of-tree junctions
        with tempfile.TemporaryDirectory() as td:
            ext_d = os.path.join(td, "external.files")
            ext_lock = os.path.join(ext_d, "lock")
            ext_big = os.path.join(ext_d, "huge.bin")
            scratch_d = os.path.join(td, "scratch")
            net_d = os.path.join(td, "net")
            os.makedirs(ext_d, exist_ok=True)
            os.makedirs(os.path.join(scratch_d, "Site.files"), exist_ok=True)
            os.makedirs(net_d, exist_ok=True)
            with open(ext_lock, "w", encoding="utf-8") as f:
                f.write("LIVE")
            with open(ext_big, "wb") as f:
                f.write(b"EXTERNAL")
            with open(os.path.join(scratch_d, "Site.psx"), "w", encoding="utf-8") as f:
                f.write("psx")
            with open(os.path.join(scratch_d, "Site.files", "project.zip"), "wb") as f:
                f.write(b"ok")
            top_j = os.path.join(scratch_d, "ext.files")
            nest_j = os.path.join(scratch_d, "Site.files", "nest_ext")
            mk_t = mk_n = False
            try:
                if sys.platform == "win32":
                    mk_t = (
                        subprocess.run(["cmd", "/c", "mklink", "/J", top_j, ext_d], capture_output=True).returncode == 0
                    )
                    mk_n = (
                        subprocess.run(["cmd", "/c", "mklink", "/J", nest_j, ext_d], capture_output=True).returncode
                        == 0
                    )
                else:
                    os.symlink(ext_d, top_j, target_is_directory=True)
                    os.symlink(ext_d, nest_j, target_is_directory=True)
                    mk_t = mk_n = True
                if not (mk_t and mk_n):
                    os.makedirs(top_j, exist_ok=True)
                    os.makedirs(nest_j, exist_ok=True)
                    with patch.object(
                        os.path,
                        "realpath",
                        side_effect=lambda p: os.path.abspath(ext_d)
                        if os.path.abspath(p) in (os.path.abspath(top_j), os.path.abspath(nest_j))
                        else os.path.abspath(p),
                    ):
                        abort_mod.cleanup_scratch_locks(scratch_d)
                        with redirect_stdout(io.StringIO()):
                            sync_ok = stg_mod.sync_staged_project_to_network(scratch_d, net_d)
                else:
                    abort_mod.cleanup_scratch_locks(scratch_d)
                    with redirect_stdout(io.StringIO()):
                        sync_ok = stg_mod.sync_staged_project_to_network(scratch_d, net_d)
                self.assertTrue(sync_ok)
                self.assertTrue(os.path.isfile(os.path.join(net_d, "Site.psx")))
                self.assertTrue(os.path.isfile(os.path.join(net_d, "Site.files", "project.zip")))
                self.assertTrue(os.path.isfile(ext_lock))
                self.assertFalse(os.path.exists(os.path.join(net_d, "ext.files")))
                self.assertFalse(os.path.exists(os.path.join(net_d, "Site.files", "nest_ext", "huge.bin")))
            finally:
                for lp, flag in ((nest_j, mk_n), (top_j, mk_t)):
                    if flag and os.path.exists(lp):
                        try:
                            (os.rmdir if sys.platform == "win32" else os.unlink)(lp)
                        except OSError:
                            pass

        # R10-F3 & R10-F4: direct-storage --no-resume preserves live stub & POSIX lockf removes while locked
        with tempfile.TemporaryDirectory() as td:
            lock_psx = os.path.join(td, "L.psx")
            lock_dir = os.path.join(td, "L.files")
            os.makedirs(lock_dir, exist_ok=True)
            lock_fp = os.path.join(lock_dir, "lock")
            with open(lock_fp, "w", encoding="utf-8") as f:
                f.write("1")

            lock_events: list[str] = []
            fake_fcntl = SimpleNamespace(
                LOCK_EX=2,
                LOCK_NB=4,
                LOCK_UN=8,
                flock=lambda _fd, _fl: lock_events.append("flock"),
                lockf=lambda _fd, _fl: (_ for _ in ()).throw(BlockingIOError("held")),
            )
            with (
                patch.object(pipe_mod, "sys", SimpleNamespace(platform="linux")),
                patch.dict(sys.modules, {"fcntl": fake_fcntl}),
                patch.object(pipe_mod.os, "open", return_value=99),
                patch.object(pipe_mod.os, "close", side_effect=lambda _fd: lock_events.append("close")),
                patch.object(pipe_mod.os, "remove", side_effect=lambda _p: lock_events.append("remove")),
                redirect_stdout(io.StringIO()),
            ):
                self.assertFalse(pipe_mod._safe_remove_stale_psx_lock(lock_psx))
            self.assertNotIn("remove", lock_events)

            lock_events.clear()
            fake_fcntl.lockf = lambda _fd, _fl: lock_events.append("lockf")
            with (
                patch.object(pipe_mod, "sys", SimpleNamespace(platform="linux")),
                patch.dict(sys.modules, {"fcntl": fake_fcntl}),
                patch.object(pipe_mod.os, "open", return_value=99),
                patch.object(pipe_mod.os, "close", side_effect=lambda _fd: lock_events.append("close")),
                patch.object(pipe_mod.os, "remove", side_effect=lambda _p: lock_events.append("remove")),
                redirect_stdout(io.StringIO()),
            ):
                self.assertTrue(pipe_mod._safe_remove_stale_psx_lock(lock_psx))
            self.assertEqual(lock_events, ["flock", "lockf", "remove", "close"])

            img_d = os.path.join(td, "imgs")
            os.makedirs(img_d, exist_ok=True)
            with open(os.path.join(img_d, "a.jpg"), "wb") as f:
                f.write(b"jpg")
            stub_psx = os.path.join(td, "WorkerStub.psx")
            with open(stub_psx, "w", encoding="utf-8") as f:
                f.write("LIVE_STUB")
            stub_present_at_ingest: list[bool] = []
            w_ch = SimpleNamespace(
                label="P",
                crs=None,
                camera_crs=None,
                marker_crs=None,
                cameras=[],
                markers=[],
                model=None,
                point_cloud=None,
                elevation=None,
                orthomosaic=None,
                meta={},
                region=SimpleNamespace(rot=_IdentMat(), center=_Vec([0, 0, 0]), size=_Vec([10, 10, 10])),
                addPhotos=lambda *_a, **_k: stub_present_at_ingest.append(os.path.isfile(stub_psx)),
                resetRegion=lambda: None,
            )
            w_doc = SimpleNamespace(
                path=stub_psx,
                chunks=[w_ch],
                chunk=w_ch,
                addChunk=lambda: w_ch,
                save=lambda *_a: None,
                clear=lambda: None,
            )
            w_ms = SimpleNamespace(
                app=SimpleNamespace(
                    document=w_doc, settings=SimpleNamespace(), gpu_mask=0, cpu_enable=True, enumGPUDevices=lambda: []
                ),
                Document=lambda: w_doc,
                Vector=_Vec,
                CoordinateSystem=lambda s: _FakeCrs(s),
                OrthoProjection=lambda: SimpleNamespace(crs=None),
            )
            with (
                patch.object(pipe_mod, "Metashape", w_ms),
                patch.object(pipe_mod, "save_checkpoint", return_value=w_ch),
                redirect_stdout(io.StringIO()),
            ):
                pipe_mod.run_reconstruction(
                    images_dir=img_d,
                    output_dir=td,
                    project_name="WorkerStub",
                    preset="custom",
                    resume=False,
                    local_scratch_staging=False,
                    network_enable=False,
                    network_path=td,
                    align_photos=False,
                    build_depth_maps=False,
                    build_point_cloud=False,
                    build_mesh=False,
                    build_texture=False,
                    build_orthomosaic=False,
                    export_obj=False,
                    export_ortho=False,
                    deduplicate_raw=False,
                    min_quality=0.0,
                )
            self.assertEqual(stub_present_at_ingest, [True])

        # R10-F5, R10-D2, R10-F8: marker transform failure does NOT treat (15,25) as WGS84; build_mesh clears save_texture; crop clamps 0
        class _FailXformCS(_FakeCrs):
            def __init__(self, spec: str) -> None:
                super().__init__(_UTM48N_WKT if "326" in spec else _WGS84_WKT, spec)

            @staticmethod
            def transform(_pt: _Vec, _src: object, _dst: object) -> _Vec:
                raise RuntimeError("no grid")

            def project(self, _v: _Vec) -> _Vec:
                return _Vec([106.7, 10.8, 50.0])

        mk_ms = SimpleNamespace(
            CoordinateSystem=_FailXformCS,
            OrthoProjection=lambda: SimpleNamespace(crs=None),
            DataSource=SimpleNamespace(ModelData=3, DepthMapsData=5, OrthomosaicData=4),
            FaceCount=SimpleNamespace(CustomFaceCount=1, MediumFaceCount=2),
            SurfaceType=SimpleNamespace(Arbitrary=1),
            FilterMode=SimpleNamespace(ModerateFiltering=1),
            BlendingMode=SimpleNamespace(MosaicBlending=1),
            Interpolation=SimpleNamespace(EnabledInterpolation=1),
            ModelFormat=SimpleNamespace(ModelFormatOBJ=1, ModelFormatGLTF=2),
            ImageFormat=SimpleNamespace(ImageFormatPNG=1),
            Tasks=SimpleNamespace(BuildModel=lambda: SimpleNamespace(), ExportModel=lambda: SimpleNamespace()),
        )
        for bad_mk_crs in (_FakeCrs('LOCAL_CS["Local"]', "Local"), _FakeCrs(_FTUS_WKT, "ftUS")):
            ch_bad_mk = SimpleNamespace(
                crs=_FakeCrs(_WGS84_WKT, "WGS 84"),
                camera_crs=None,
                marker_crs=bad_mk_crs,
                cameras=[
                    SimpleNamespace(transform=_IdentMat(), enabled=True, center=_Vec([0.0, 0.0, 0.0]), reference=None)
                ],
                markers=[SimpleNamespace(reference=SimpleNamespace(enabled=True, location=_Vec([15.0, 25.0, 10.0])))],
                model=SimpleNamespace(faces=[1], textures=[1, 2]),
                transform=SimpleNamespace(matrix=_IdentMat()),
            )
            with (
                patch.object(pipe_mod, "Metashape", mk_ms),
                patch.object(export_mod, "Metashape", mk_ms),
                patch.object(orch_mod, "Metashape", mk_ms),
            ):
                _p, tgt_p, _ = pipe_mod._select_metric_projection(ch_bad_mk, "Ortho")
                proj_e = export_mod._build_metric_ortho_projection(ch_bad_mk)
                remesh_tasks, _ = orch_mod.build_unified_cluster_pipeline_tasks(
                    chunk=ch_bad_mk,
                    output_dir=tempfile.gettempdir(),
                    project_name="Remesh",
                    align_photos=False,
                    build_depth_maps=False,
                    build_mesh=True,
                    build_texture=False,
                    export_obj=True,
                    export_glb=True,
                )
            # Estimated camera fallback maps to UTM zone 48N (106.7, 10.8), NOT zone 33N from raw (15, 25)
            self.assertIn("32648", tgt_p.name)
            self.assertIn("32648", proj_e.crs.name)
            for t_exp in (t for t in remesh_tasks if hasattr(t, "save_texture")):
                self.assertFalse(t_exp.save_texture)
                if hasattr(t_exp, "embed_texture"):
                    self.assertFalse(t_exp.embed_texture)

        # R10-F8: collinear gps-square & coplanar structure crop tasks keep positive region sizes
        for crop_mode in ("gps-square", "structure"):
            with patch.object(
                orch_mod,
                "Metashape",
                SimpleNamespace(Tasks=SimpleNamespace(RunScript=lambda: SimpleNamespace(code=""))),
            ):
                t_c = orch_mod.build_cluster_crop_task(crop_mode, padding=0.05)
            c_cams = [
                SimpleNamespace(
                    enabled=True,
                    transform=_IdentMat(),
                    center=_Vec([float(i) * 10.0, 0.0, 0.0]),
                    reference=SimpleNamespace(enabled=True, location=_Vec([106.7 + i * 0.001, 10.8, 0.0])),
                )
                for i in range(4)
            ]
            c_tps = [SimpleNamespace(valid=True, coord=_Vec([float(i), 0.0, 0.0, 1.0])) for i in range(12)]
            c_chunk = SimpleNamespace(
                crs=_FakeCrs(_WGS84_WKT, "WGS 84"),
                camera_crs=None,
                cameras=c_cams,
                tie_points=SimpleNamespace(points=c_tps),
                meta={},
                transform=SimpleNamespace(scale=1.0),
                region=SimpleNamespace(rot=_IdentMat(), center=_Vec([0.0, 0.0, 0.0]), size=_Vec([0.0, 0.0, 0.0])),
            )
            c_ms = SimpleNamespace(
                app=SimpleNamespace(document=SimpleNamespace(chunk=c_chunk)), Vector=_Vec, Matrix=_IdentMat
            )
            with patch.dict(sys.modules, {"Metashape": c_ms}), redirect_stdout(io.StringIO()):
                exec(compile(t_c.code, f"<crop_{crop_mode}>", "exec"), {"math": math})
            self.assertGreater(c_chunk.region.size.x, 0.0)
            self.assertGreater(c_chunk.region.size.y, 0.0)
            self.assertGreater(c_chunk.region.size.z, 0.0)

        # R10-F6 & R10-F7: generate_worker_bat_content(host='::') -> LAN IP, and None ports handled safely
        with patch.object(hw_mod, "get_primary_lan_ip", return_value="192.168.1.50"):
            bat_v6 = hw_mod.generate_worker_bat_content(host="::", port="5900", root_path=r"\\SRV\Share")
        self.assertIn("192.168.1.50:5900", bat_v6)
        self.assertNotIn("[::1]", bat_v6)

        sup_n = sup_mod.ClusterSupervisor(stop_on_failure=True)
        sup_n.queue.append(
            sup_mod.QueueJob(
                images_dir="C:\\i",
                output_dir="C:\\o",
                project_name="N",
                extra_args={"network_host": None, "network_port": None},
            )
        )
        seen_n: list[tuple[object, ...]] = []

        class _ExitN(BaseException):
            pass

        with (
            patch.object(
                sup_mod, "Metashape", SimpleNamespace(NetworkClient=lambda: SimpleNamespace(disconnect=lambda: None))
            ),
            patch.object(hw_mod, "get_primary_lan_ip", return_value="192.168.1.50"),
            patch.object(
                sup_mod,
                "connect_network_client",
                side_effect=lambda _c, h, p: seen_n.append((h, p)) or (_ for _ in ()).throw(_ExitN()),
            ),
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(_ExitN):
                sup_n.run_concurrent_queue()
        self.assertEqual(seen_n, [("127.0.0.1", 5840)])

        with tempfile.TemporaryDirectory() as td:
            src_n = os.path.join(td, "src")
            res_n = os.path.join(td, "res")
            os.makedirs(os.path.join(src_n, "S1"), exist_ok=True)
            os.makedirs(res_n, exist_ok=True)
            with open(os.path.join(src_n, "S1", "a.jpg"), "wb") as f:
                f.write(b"jpg")
            ds_jobs_n: list[object] = []
            with (
                patch.object(hw_mod, "get_primary_lan_ip", return_value="192.168.1.50"),
                redirect_stdout(io.StringIO()),
            ):
                ds_mod.run_dual_share_cluster_pipeline(
                    source_share=src_n,
                    result_share=res_n,
                    result_network_root=res_n,
                    server_host=None,
                    server_port=None,
                    discovery_depth=0,
                    min_headroom_gb=0.0,
                    expected_assets=[],
                    export_obj=False,
                    export_ortho=False,
                    execute_fn=lambda job: ds_jobs_n.append(job) or {"success": True},
                )
            self.assertEqual(ds_jobs_n[0].extra_args["network_host"], "192.168.1.50")
            self.assertEqual(ds_jobs_n[0].extra_args["network_port"], 5840)

    def test_round11_extended_paths_cam_crs_dual_share_icp_and_locks(self) -> None:
        """Round-11 R11-1..R11-9: \\\\?\\ paths, --no-resume stub, cam_crs, discovery junctions, lockf, TCP, ICP, NUL."""
        from tools import add_license_headers as add_lic_mod

        # R11-1: \\?\ and \\?\UNC\ prefixes from os.path.realpath do not drop legitimate subdirs
        with tempfile.TemporaryDirectory() as td:
            sub_d = os.path.join(td, "sub")
            os.makedirs(sub_d, exist_ok=True)
            drive_tail = (
                os.path.abspath(td)[2:] if len(os.path.abspath(td)) > 2 and os.path.abspath(td)[1] == ":" else ""
            )

            def _ext_realpath(p: str) -> str:
                ap = os.path.abspath(p)
                if os.path.normcase(ap) == os.path.normcase(os.path.abspath(sub_d)) and drive_tail:
                    return "\\\\?\\" + ap
                return ap

            if drive_tail:
                expected_cur_real = stg_mod._norm_resolved_path(os.path.abspath(td))
                with patch.object(os.path, "realpath", side_effect=_ext_realpath):
                    self.assertTrue(
                        stg_mod._is_safe_real_subdir(
                            expected_cur_real,
                            expected_cur_real,
                            "sub",
                            sub_d,
                            {expected_cur_real},
                        )
                    )
            self.assertEqual(
                stg_mod._norm_resolved_path(r"\\?\UNC\SRV\Share\A\B"),
                os.path.normcase(r"\\SRV\Share\A\B"),
            )

            # mirror_directory_with_prune preserves legitimate subdirs even when child realpath has \\?\
            u_src = os.path.join(td, "u_src")
            u_dst = os.path.join(td, "u_dst")
            os.makedirs(os.path.join(u_src, "pkg"), exist_ok=True)
            with open(os.path.join(u_src, "pkg", "mod.py"), "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            if drive_tail:

                def _u_real(p: str) -> str:
                    ap = os.path.abspath(p)
                    if ap.startswith(os.path.abspath(u_src) + os.sep):
                        return "\\\\?\\" + ap
                    return ap

                with patch.object(os.path, "realpath", side_effect=_u_real):
                    copied, _pruned = updater_mod.mirror_directory_with_prune(u_src, u_dst)
                self.assertEqual(copied, 1)
                self.assertTrue(os.path.isfile(os.path.join(u_dst, "pkg", "mod.py")))

        # R11-2: ambient Registry settings.network_path must NOT block --no-resume local wipe
        with tempfile.TemporaryDirectory() as td:
            net_reg_dir = os.path.join(td, "registry_share")
            local_out = os.path.join(td, "local_out")
            local_img = os.path.join(td, "local_imgs")
            os.makedirs(net_reg_dir, exist_ok=True)
            os.makedirs(os.path.join(local_out, "SiteL.files"), exist_ok=True)
            os.makedirs(local_img, exist_ok=True)
            with open(os.path.join(local_img, "a.jpg"), "wb") as f:
                f.write(b"jpg")
            stale_file = os.path.join(local_out, "SiteL.files", "stale.txt")
            with open(stale_file, "w", encoding="utf-8") as f:
                f.write("stale")
            with open(os.path.join(local_out, "SiteL.psx"), "w", encoding="utf-8") as f:
                f.write("old_psx")
            wipe_observed: list[bool] = []
            l_ch = SimpleNamespace(
                label="P",
                crs=None,
                camera_crs=None,
                marker_crs=None,
                cameras=[],
                markers=[],
                model=None,
                point_cloud=None,
                elevation=None,
                orthomosaic=None,
                meta={},
                region=SimpleNamespace(rot=_IdentMat(), center=_Vec([0, 0, 0]), size=_Vec([10, 10, 10])),
                addPhotos=lambda *_a, **_k: wipe_observed.append(not os.path.exists(stale_file)),
                resetRegion=lambda: None,
            )
            l_doc = SimpleNamespace(
                path="", chunks=[l_ch], chunk=l_ch, addChunk=lambda: l_ch, save=lambda *_a: None, clear=lambda: None
            )
            l_ms = SimpleNamespace(
                app=SimpleNamespace(
                    document=l_doc,
                    settings=SimpleNamespace(network_path=net_reg_dir),
                    gpu_mask=0,
                    cpu_enable=True,
                    enumGPUDevices=lambda: [],
                ),
                Document=lambda: l_doc,
                Vector=_Vec,
                CoordinateSystem=lambda s: _FakeCrs(s),
                OrthoProjection=lambda: SimpleNamespace(crs=None),
            )
            with (
                patch.object(pipe_mod, "Metashape", l_ms),
                patch.object(pipe_mod, "save_checkpoint", return_value=l_ch),
                redirect_stdout(io.StringIO()),
            ):
                pipe_mod.run_reconstruction(
                    images_dir=local_img,
                    output_dir=local_out,
                    project_name="SiteL",
                    preset="custom",
                    resume=False,
                    local_scratch_staging=False,
                    network_enable=False,
                    network_path="",
                    align_photos=False,
                    build_depth_maps=False,
                    build_point_cloud=False,
                    build_mesh=False,
                    build_texture=False,
                    build_orthomosaic=False,
                    export_obj=False,
                    export_ortho=False,
                    deduplicate_raw=False,
                    min_quality=0.0,
                )
            self.assertEqual(wipe_observed, [True])

        # R11-3: cam_crs=LOCAL_CS (or projected cam_crs when EPSG::4326 unavailable) ignored across all 3 metric selectors
        local_crs = _FakeCrs('LOCAL_CS["Local"]', "Local")
        ft_crs = _FakeCrs(_FTUS_WKT, "ftUS")
        utm_markers = [SimpleNamespace(reference=SimpleNamespace(enabled=True, location=_Vec([106.7, 10.8, 50.0])))]
        ch_local_cam = SimpleNamespace(
            crs=_FakeCrs(_WGS84_WKT, "WGS84"),
            camera_crs=local_crs,
            marker_crs=None,
            cameras=[
                SimpleNamespace(
                    enabled=True,
                    transform=_IdentMat(),
                    center=_Vec([0.0, 0.0, 0.0]),
                    reference=SimpleNamespace(enabled=True, location=_Vec([15.0, 25.0, 10.0])),
                )
            ],
            markers=utm_markers,
            model=None,
            point_cloud=None,
            transform=None,
        )

        class _R11CS:
            def __init__(self, spec: str) -> None:
                self.wkt = _UTM48N_WKT if "326" in spec else _WGS84_WKT
                self.name = spec

            @staticmethod
            def transform(pt: _Vec, _src: object, _dst: object) -> _Vec:
                return pt

        ms_cam_crs = SimpleNamespace(
            CoordinateSystem=_R11CS,
            OrthoProjection=lambda: SimpleNamespace(crs=None),
            Tasks=SimpleNamespace(
                BuildOrthomosaic=lambda: SimpleNamespace(name=""),
                ExportModel=lambda: SimpleNamespace(name=""),
                ExportPointCloud=lambda: SimpleNamespace(name=""),
            ),
            DataSource=SimpleNamespace(
                PointCloudData=1, ElevationData=2, ModelData=3, OrthomosaicData=4, TiePointsData=6, DepthMapsData=5
            ),
            ImageFormat=SimpleNamespace(ImageFormatPNG=1, ImageFormatTIFF=2, ImageFormatJPEG=3),
            ImageCompression=lambda: SimpleNamespace(
                TiffCompression=SimpleNamespace(TiffCompressionLZW=1), tiff_compression=1, tiff_big=True
            ),
            ModelFormat=SimpleNamespace(ModelFormatOBJ=1, ModelFormatGLTF=2, ModelFormatFBX=3),
            PointCloudFormat=SimpleNamespace(PointCloudFormatLAZ=1, PointCloudFormatPLY=2),
            BlendingMode=SimpleNamespace(MosaicBlending=1),
        )
        with (
            patch.object(pipe_mod, "Metashape", ms_cam_crs),
            patch.object(export_mod, "Metashape", ms_cam_crs),
            patch.object(orch_mod, "Metashape", ms_cam_crs),
            tempfile.TemporaryDirectory() as td,
            redirect_stdout(io.StringIO()),
        ):
            _, p_crs, _ = pipe_mod._select_metric_projection(ch_local_cam, "Ortho")
            e_proj = export_mod._build_metric_ortho_projection(ch_local_cam)
            o_tasks, _ = orch_mod.build_unified_cluster_pipeline_tasks(
                chunk=ch_local_cam,
                output_dir=td,
                project_name="CamLocal",
                align_photos=False,
                build_depth_maps=False,
                build_mesh=False,
                build_texture=False,
                build_orthomosaic=True,
            )
        o_proj_t = next(t for t in o_tasks if hasattr(t, "cull_faces"))
        self.assertIn("32648", p_crs.name)
        self.assertIn("32648", e_proj.crs.name)
        self.assertIn("32648", o_proj_t.projection.crs.name)

        # Projected cam_crs must also be skipped when EPSG::4326 raises, falling through to estimated center / center projection
        class _FailWgsCS:
            def __init__(self, spec: str) -> None:
                if "4326" in spec:
                    raise RuntimeError("no 4326")
                self.wkt = _UTM48N_WKT
                self.name = spec

        ch_proj_fail = SimpleNamespace(
            crs=_FakeCrs(_WGS84_WKT, "WGS84"),
            camera_crs=ft_crs,
            marker_crs=None,
            cameras=[
                SimpleNamespace(
                    enabled=True,
                    transform=_IdentMat(),
                    center=_Vec([0.0, 0.0, 0.0]),
                    reference=SimpleNamespace(enabled=True, location=_Vec([15.0, 25.0, 10.0])),
                )
            ],
            markers=[],
            transform=None,
        )
        ms_fail_wgs = SimpleNamespace(CoordinateSystem=_FailWgsCS, OrthoProjection=lambda: SimpleNamespace(crs=None))
        with patch.object(pipe_mod, "Metashape", ms_fail_wgs), patch.object(export_mod, "Metashape", ms_fail_wgs):
            _, fail_crs, _ = pipe_mod._select_metric_projection(ch_proj_fail, "Ortho")
            fail_exp = export_mod._build_metric_ortho_projection(ch_proj_fail)
        self.assertIs(fail_crs, ch_proj_fail.crs)
        self.assertIs(fail_exp.crs, ch_proj_fail.crs)

        # R11-4: depth-1 junctions/symlinks & AreaA/LinkToB -> AreaB & visited loopback in dual_share/supervisor/telemetry
        with tempfile.TemporaryDirectory() as td:
            s_root = os.path.join(td, "src")
            r_root = os.path.join(td, "res")
            os.makedirs(os.path.join(s_root, "aaa_junc"), exist_ok=True)
            os.makedirs(os.path.join(s_root, "real_site"), exist_ok=True)
            os.makedirs(os.path.join(s_root, "AreaA", "LinkToB"), exist_ok=True)
            os.makedirs(os.path.join(s_root, "AreaB", "SubB"), exist_ok=True)
            os.makedirs(r_root, exist_ok=True)
            with open(os.path.join(s_root, "real_site", "1.jpg"), "wb") as f:
                f.write(b"jpg")
            with open(os.path.join(s_root, "AreaB", "SubB", "2.jpg"), "wb") as f:
                f.write(b"jpg")

            def _d1_realpath(p: str) -> str:
                ap = os.path.abspath(p)
                if ap == os.path.abspath(os.path.join(s_root, "aaa_junc")):
                    return os.path.abspath(os.path.join(s_root, "real_site"))
                if ap == os.path.abspath(os.path.join(s_root, "AreaA", "LinkToB")):
                    return os.path.abspath(os.path.join(s_root, "AreaB"))
                return ap

            with patch.object(os.path, "realpath", side_effect=_d1_realpath), redirect_stdout(io.StringIO()):
                ds_j = ds_mod.discover_dual_share_projects(s_root, r_root, discovery_depth=1)
                sup_j = sup_mod.discover_dataset_projects(s_root, r_root, discovery_depth=1)
                tel_g = tel_mod.discover_image_subfolder_groups(s_root, deduplicate=False)
                self.assertEqual(sorted(j.project_name for j in ds_j), ["AreaB", "real_site"])
                self.assertEqual(sorted(j.project_name for j in sup_j), ["AreaB", "real_site"])
                self.assertEqual(sorted(tel_g.keys()), ["AreaB", "real_site"])
                self.assertFalse(
                    ds_mod._dir_contains_images(
                        os.path.join(s_root, "real_site"),
                        visited_real={os.path.normcase(os.path.abspath(os.path.join(s_root, "real_site")))},
                    )
                )

        # R11-5: file symlinks skipped by check_licenses, add_license_headers, and staging psx_items
        with tempfile.TemporaryDirectory() as td:
            repo_d = os.path.join(td, "repo")
            ext_py = os.path.join(td, "outside_secret.py")
            os.makedirs(repo_d, exist_ok=True)
            with open(ext_py, "w", encoding="utf-8") as f:
                f.write("print('outside')\n")
            link_py = os.path.join(repo_d, "ext_link.py")
            with open(link_py, "w", encoding="utf-8") as f:
                f.write("print('stub')\n")
            with (
                patch.object(os.path, "islink", side_effect=lambda p: os.path.basename(str(p)) == "ext_link.py"),
                patch.object(chk_lic_mod, "REPO_ROOT", chk_lic_mod.Path(repo_d)),
                patch.object(add_lic_mod, "REPO_ROOT", add_lic_mod.Path(repo_d)),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(chk_lic_mod.check_source_spdx_headers(), [])
                add_lic_mod.update_headers()
            with open(ext_py, encoding="utf-8") as f:
                self.assertEqual(f.read(), "print('outside')\n")
            with open(link_py, encoding="utf-8") as f:
                self.assertEqual(f.read(), "print('stub')\n")
            # Even with islink=False (POSIX/synthetic non-link alias), realpath escape outside repo is blocked
            with (
                patch.object(os.path, "islink", return_value=False),
                patch.object(
                    os.path,
                    "realpath",
                    side_effect=lambda p: os.path.abspath(ext_py)
                    if os.path.normcase(os.path.abspath(str(p))) == os.path.normcase(os.path.abspath(link_py))
                    else os.path.abspath(str(p)),
                ),
                patch.object(chk_lic_mod, "REPO_ROOT", chk_lic_mod.Path(repo_d)),
                patch.object(add_lic_mod, "REPO_ROOT", add_lic_mod.Path(repo_d)),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(chk_lic_mod.check_source_spdx_headers(), [])
                add_lic_mod.update_headers()
            with open(ext_py, encoding="utf-8") as f:
                self.assertEqual(f.read(), "print('outside')\n")
            with open(link_py, encoding="utf-8") as f:
                self.assertEqual(f.read(), "print('stub')\n")

            st_d = os.path.join(td, "stage")
            nt_d = os.path.join(td, "net")
            os.makedirs(st_d, exist_ok=True)
            os.makedirs(nt_d, exist_ok=True)
            with open(os.path.join(st_d, "Real.psx"), "w", encoding="utf-8") as f:
                f.write("real")
            with open(os.path.join(st_d, "Sym.psx"), "w", encoding="utf-8") as f:
                f.write("sym")
            with (
                patch.object(os.path, "islink", side_effect=lambda p: os.path.basename(str(p)) == "Sym.psx"),
                redirect_stdout(io.StringIO()),
            ):
                self.assertTrue(stg_mod.sync_staged_project_to_network(st_d, nt_d))
            self.assertTrue(os.path.isfile(os.path.join(nt_d, "Real.psx")))
            self.assertFalse(os.path.exists(os.path.join(nt_d, "Sym.psx")))

        # R11-6: O_RDONLY fallback probes fcntl.lockf(LOCK_SH | LOCK_NB)
        with tempfile.TemporaryDirectory() as td:
            psx_ro = os.path.join(td, "ReadOnly.psx")
            lf_dir = os.path.join(td, "ReadOnly.files")
            os.makedirs(lf_dir, exist_ok=True)
            lf_path = os.path.join(lf_dir, "lock")
            with open(lf_path, "w", encoding="utf-8") as f:
                f.write("1")
            lock_modes: list[int] = []

            def _ro_open(p: str, flags: int) -> int:
                if flags == os.O_RDWR:
                    raise PermissionError(13, "EACCES")
                return 77

            def _ro_lockf(_fd: int, mode: int) -> None:
                lock_modes.append(mode)
                raise BlockingIOError("held")

            ro_fcntl = SimpleNamespace(
                LOCK_EX=2, LOCK_SH=1, LOCK_NB=4, LOCK_UN=8, flock=lambda _f, _m: None, lockf=_ro_lockf
            )
            with (
                patch.object(pipe_mod, "sys", SimpleNamespace(platform="linux")),
                patch.object(abort_mod, "sys", SimpleNamespace(platform="linux")),
                patch.object(orch_mod, "sys", SimpleNamespace(platform="linux")),
                patch.dict(sys.modules, {"fcntl": ro_fcntl}),
                patch("os.open", side_effect=_ro_open),
                patch("os.close"),
                redirect_stdout(io.StringIO()),
            ):
                self.assertFalse(pipe_mod._safe_remove_stale_psx_lock(psx_ro))
                abort_mod.cleanup_scratch_locks(td)
                with self.assertRaises(RuntimeError):
                    orch_mod.clear_stale_project_lock("", psx_ro)
            self.assertEqual(lock_modes, [5, 5, 5])
            self.assertTrue(os.path.isfile(lf_path))

        # R11-7: test_tcp_connection rejects out-of-range/None/zero ports without dialing
        with patch.object(hw_mod.socket, "create_connection") as mock_dial:
            for bad_args in (
                ("127.0.0.1", 99999),
                ("127.0.0.1", 0),
                ("127.0.0.1", -1),
                ("127.0.0.1", None),
                ("127.0.0.1:99999", 5840),
                ("", 5840),
            ):
                self.assertFalse(hw_mod.test_tcp_connection(*bad_args))
            mock_dial.assert_not_called()

        # R11-8: submit_cluster_batch --source-share + --images submits ONLY targeted project
        with tempfile.TemporaryDirectory() as td:
            src_sh = os.path.join(td, "SrcShare")
            res_sh = os.path.join(td, "ResShare")
            site42 = os.path.join(src_sh, "Site_042")
            site99 = os.path.join(src_sh, "Site_099")
            os.makedirs(site42, exist_ok=True)
            os.makedirs(site99, exist_ok=True)
            os.makedirs(res_sh, exist_ok=True)
            with open(os.path.join(site42, "a.jpg"), "wb") as f:
                f.write(b"jpg")
            with open(os.path.join(site99, "b.jpg"), "wb") as f:
                f.write(b"jpg")
            sub_calls: list[dict[str, object]] = []
            argv_single = [
                "submit_cluster_batch.py",
                "--images",
                site42,
                "--source-share",
                src_sh,
                "--result-share",
                res_sh,
                "--min-headroom",
                "0",
                "--no-reexec",
            ]
            with (
                patch.object(scb_mod, "Metashape", SimpleNamespace()),
                patch.object(sys, "argv", argv_single),
                patch.object(scb_mod, "validate_dual_share_topology", return_value={"valid": True, "errors": []}),
                patch.object(scb_mod, "submit_batch", side_effect=lambda **kw: sub_calls.append(kw) or 7),
                redirect_stdout(io.StringIO()),
            ):
                rc_s = scb_mod.main()
            self.assertEqual(rc_s, 0)
            self.assertEqual(len(sub_calls), 1)
            self.assertEqual(
                os.path.normcase(str(sub_calls[0]["images_dir"])), os.path.normcase(os.path.normpath(site42))
            )
            self.assertEqual(
                os.path.normcase(str(sub_calls[0]["source_share"])), os.path.normcase(os.path.normpath(src_sh))
            )

            # --images outside --source-share must fail safely with non-zero rc
            argv_out = [
                "submit_cluster_batch.py",
                "--images",
                os.path.join(td, "Outside"),
                "--source-share",
                src_sh,
                "--result-share",
                res_sh,
                "--no-reexec",
            ]
            with (
                patch.object(scb_mod, "Metashape", SimpleNamespace()),
                patch.object(sys, "argv", argv_out),
                patch.object(scb_mod, "validate_dual_share_topology", return_value={"valid": True, "errors": []}),
                patch.object(scb_mod, "submit_batch") as mock_sub_out,
                patch.object(sys, "stderr", io.StringIO()),
            ):
                self.assertEqual(scb_mod.main(), 1)
            mock_sub_out.assert_not_called()

        # R11-9: run_gradual_selection=False must NOT invoke gradual selection even on promoted backbone
        class _MinChunk:
            def __init__(self, key: int, label: str, cams: list[object]) -> None:
                self.key = key
                self.label = label
                self.cameras = list(cams)
                self.crs = _FakeCrs(_UTM48N_WKT, "UTM48N")
                self.camera_crs = None
                self.marker_crs = None
                self.sensors = [SimpleNamespace(key=1, model="FC9113")]
                self.markers = []
                self.meta = {}
                self.tie_points = SimpleNamespace(points=[SimpleNamespace(valid=True)], tracks=[])
                self.transform = SimpleNamespace(matrix=_IdentMat(), scale=1.0)
                self.region = SimpleNamespace(rot=_IdentMat(), center=_Vec([0, 0, 0]), size=_Vec([10, 10, 10]))

            def copy(self) -> "_MinChunk":
                return _MinChunk(self.key + 100, self.label, [SimpleNamespace(**vars(c)) for c in self.cameras])

            def addPhotos(self, _p: list[str]) -> None:
                for i in range(20):
                    self.cameras.append(
                        SimpleNamespace(
                            key=500 + i,
                            label=f"pr_{i}",
                            enabled=True,
                            transform=_IdentMat(),
                            center=_Vec([686000.0 + (i % 5) * 40.0, 1190000.0 + (i // 5) * 40.0, 80.0]),
                            sensor=SimpleNamespace(key=2, model="FC9113"),
                            photo=SimpleNamespace(path=f"/r/pr_{i}.jpg", meta={"DJI/RelativeAltitude": "80.0"}),
                            reference=SimpleNamespace(
                                enabled=True,
                                location=_Vec([686000.0 + (i % 5) * 40.0, 1190000.0 + (i // 5) * 40.0, 80.0]),
                                accuracy=_Vec([1.0, 1.0, 1.0]),
                            ),
                        )
                    )

            def remove(self, rm: list[object]) -> None:
                self.cameras = [c for c in self.cameras if c not in rm]

            def matchPhotos(self, **_k: object) -> None:
                pass

            def alignCameras(self, **_k: object) -> None:
                pass

            def optimizeCameras(self, **_k: object) -> None:
                pass

            def updateTransform(self) -> None:
                pass

            def resetRegion(self) -> None:
                pass

        m_small = [
            SimpleNamespace(
                key=i,
                label=f"ms_{i}",
                enabled=True,
                transform=_IdentMat(),
                center=_Vec([686000.0 + (i % 3) * 2.0, 1190000.0 + (i // 3) * 2.0, 20.0]),
                sensor=SimpleNamespace(key=1, model="FC9113"),
                photo=SimpleNamespace(path=f"/m/ms_{i}.jpg", meta={"DJI/RelativeAltitude": "20.0"}),
                reference=SimpleNamespace(
                    enabled=True,
                    location=_Vec([686000.0 + (i % 3) * 2.0, 1190000.0 + (i // 3) * 2.0, 20.0]),
                    accuracy=_Vec([1.0, 1.0, 1.0]),
                ),
            )
            for i in range(6)
        ]
        u_big = [
            SimpleNamespace(
                key=100 + i,
                label=f"ub_{i}",
                enabled=True,
                transform=None,
                center=None,
                sensor=SimpleNamespace(key=2, model="FC9113"),
                photo=SimpleNamespace(path=f"/r/pr_{i}.jpg", meta={"DJI/RelativeAltitude": "80.0"}),
                reference=SimpleNamespace(
                    enabled=True,
                    location=_Vec([686000.0 + (i % 5) * 40.0, 1190000.0 + (i // 5) * 40.0, 80.0]),
                    accuracy=_Vec([1.0, 1.0, 1.0]),
                ),
            )
            for i in range(20)
        ]
        ch_icp0 = _MinChunk(1, "Orig", m_small + u_big)
        doc_icp0 = SimpleNamespace(
            chunks=[ch_icp0],
            chunk=ch_icp0,
            path="",
            addChunk=lambda: _MinChunk(2, "New", []),
            mergeChunks=lambda **_k: doc_icp0.chunks.append(_MinChunk(99, "Merged", ch_icp0.cameras)),
            remove=lambda *_a: None,
        )
        ms_icp0 = SimpleNamespace(
            Vector=_Vec,
            Matrix=_IdentMat,
            DataSource=SimpleNamespace(PointCloudData=1),
            PointCloudFormat=SimpleNamespace(PointCloudFormatPLY=1),
            ReferencePreselectionMode=SimpleNamespace(ReferencePreselectionSource=1),
            Shutter=SimpleNamespace(Model=SimpleNamespace(Disabled=0, Regularized=2)),
        )
        gradual_hits: list[object] = []
        with (
            patch.object(icp_mod, "Metashape", ms_icp0),
            patch.object(icp_mod, "ensure_bridge_runtime", return_value="/fake/py"),
            patch.object(icp_mod, "_build_stage0_cloud", return_value=False),
            patch.object(
                icp_mod,
                "_isolate_coherent_sub_islands",
                side_effect=lambda ch_a, label_prefix="", **_k: [(label_prefix, ch_a)],
            ),
            patch.object(icp_mod, "_build_tie_point_graph_and_islands", return_value=(None, {})),
            patch.object(
                icp_mod, "_evaluate_island_rigidity", return_value={"is_rigid": True, "is_catastrophic": False}
            ),
            patch.object(
                flt_mod, "execute_usgs_gradual_selection", side_effect=lambda *a, **k: gradual_hits.append(a) or {}
            ),
            redirect_stdout(io.StringIO()),
        ):
            icp_mod.bridge_disconnected_islands(
                doc=doc_icp0,
                chunk=ch_icp0,
                audit_result={"main_island": [c.key for c in m_small], "bridge_candidates": [], "kept_distant": []},
                unaligned_groups=[[c.key for c in u_big]],
                run_gradual_selection=False,
            )
        self.assertEqual(gradual_hits, [])

        # Embedded NUL byte truncation in EXIF Make/Model
        class _EmbExif(dict):
            def get_ifd(self, _tag: int) -> dict:
                return {}

        class _EmbImg:
            size = (100, 100)

            def getexif(self) -> _EmbExif:
                return _EmbExif({271: "Sony\x00\x00ILCE", 272: "FC8482\x00\x00EXTRA"})

            def __enter__(self) -> "_EmbImg":
                return self

            def __exit__(self, *_a: object) -> None:
                pass

        emb_tags = {271: "Make", 272: "Model"}
        emb_exif_tags = SimpleNamespace(TAGS=emb_tags, GPSTAGS={}, IFD=SimpleNamespace(Exif=0x8769, GPSInfo=0x8825))
        emb_pil = SimpleNamespace(
            ExifTags=emb_exif_tags,
            Image=SimpleNamespace(open=lambda _p: _EmbImg()),
        )
        with (
            tempfile.TemporaryDirectory() as td,
            patch.dict(sys.modules, {"PIL": emb_pil, "PIL.ExifTags": emb_exif_tags, "PIL.Image": emb_pil.Image}),
        ):
            ep = os.path.join(td, "emb.jpg")
            with open(ep, "wb") as f:
                f.write(b"\xff\xd8\xff\xd9")
            em = tel_mod.extract_image_telemetry(ep)
        self.assertEqual(em["make"], "Sony")
        self.assertEqual(em["model"], "FC8482")

    def test_round12_unc_roots_registry_isolation_output_guard_and_supervisor_assets(self) -> None:
        """Round-12 R12-1..R12-6: UNC roots, Registry isolation, --output guard, and supervisor asset parity."""
        # R12-1: Windows UNC share roots and bare \\?\C: normalize with trailing sep for commonpath
        if sys.platform == "win32":
            self.assertEqual(stg_mod._norm_resolved_path(r"\\?\UNC\SRV\Photos"), "\\\\srv\\photos\\")
            self.assertEqual(stg_mod._norm_resolved_path(r"\\SRV\Photos"), "\\\\srv\\photos\\")
            self.assertEqual(stg_mod._norm_resolved_path(r"\\?\C:"), "c:\\")
            self.assertTrue(stg_mod._is_contained_dir(r"\\SRV\Photos", r"\\SRV\Photos\SiteA"))
            self.assertFalse(stg_mod._is_contained_dir(r"\\SRV\Photos", r"\\SRV\Photos2\SiteA"))
            self.assertTrue(tel_mod._is_same_or_subpath(r"\\SRV\Photos\Out", r"\\SRV\Photos"))
            self.assertFalse(tel_mod._is_same_or_subpath(r"\\SRV\Photos2\Out", r"\\SRV\Photos"))

            with tempfile.TemporaryDirectory() as td:
                unc_root = os.path.join(td, "unc_root")
                res_root = os.path.join(td, "res_root")
                site_a = os.path.join(unc_root, "SiteA")
                pkg_d = os.path.join(unc_root, "pkg")
                os.makedirs(site_a, exist_ok=True)
                os.makedirs(pkg_d, exist_ok=True)
                os.makedirs(res_root, exist_ok=True)
                with open(os.path.join(site_a, "img.jpg"), "wb") as f:
                    f.write(b"jpg")
                with open(os.path.join(unc_root, "top.py"), "w", encoding="utf-8") as f:
                    f.write("# missing spdx\n")
                with open(os.path.join(pkg_d, "mod.py"), "w", encoding="utf-8") as f:
                    f.write("# missing spdx 2\n")

                root_norm = os.path.normcase(os.path.abspath(unc_root))

                def _unc_real(p: str) -> str:
                    ap = os.path.abspath(str(p))
                    ap_l = os.path.normcase(ap)
                    if ap_l == root_norm:
                        return r"\\SRV\Photos"
                    if ap_l.startswith(root_norm + "\\"):
                        return r"\\SRV\Photos" + ap[len(root_norm) :]
                    return ap

                with (
                    patch.object(os.path, "realpath", side_effect=_unc_real),
                    patch.object(chk_lic_mod, "REPO_ROOT", chk_lic_mod.Path(unc_root)),
                    redirect_stdout(io.StringIO()),
                ):
                    self.assertTrue(
                        stg_mod._is_safe_real_subdir(
                            "\\\\srv\\photos\\",
                            "\\\\srv\\photos\\",
                            "SiteA",
                            site_a,
                            {"\\\\srv\\photos\\"},
                        )
                    )
                    ignore_fn = stg_mod._make_safe_copytree_ignore(unc_root)
                    self.assertEqual(ignore_fn(unc_root, ["SiteA", "pkg", "top.py"]), set())
                    self.assertGreater(stg_mod._calc_staged_payload_bytes(unc_root), 0)
                    ds_jobs = ds_mod.discover_dual_share_projects(unc_root, res_root, discovery_depth=1)
                    sup_jobs = sup_mod.discover_dataset_projects(unc_root, res_root, discovery_depth=1)
                    tel_grps = tel_mod.discover_image_subfolder_groups(unc_root, deduplicate=False)
                    photos = scb_mod.find_photos_in_directory(unc_root)
                    lic_errs = chk_lic_mod.check_source_spdx_headers()
                self.assertEqual([j.project_name for j in ds_jobs], ["SiteA"])
                self.assertEqual([j.project_name for j in sup_jobs], ["SiteA"])
                self.assertEqual(sorted(tel_grps.keys()), ["SiteA"])
                self.assertEqual(len(photos), 1)
                self.assertEqual(len(lic_errs), 2)

        # R12-2 & R12-5: ambient Registry settings.network_path isolation + worker orig_explicit_network_path + samefile
        with tempfile.TemporaryDirectory() as td:
            reg_share = os.path.join(td, "live_cluster_share")
            local_base = os.path.join(td, "local_ws")
            local_img = os.path.join(local_base, "rel_imgs")
            local_out = os.path.join(local_base, "rel_out")
            os.makedirs(reg_share, exist_ok=True)
            os.makedirs(local_img, exist_ok=True)
            with open(os.path.join(local_img, "a.jpg"), "wb") as f:
                f.write(b"jpg")

            # Use a local relative subdir under td by temporarily changing cwd so relative paths resolve locally
            prev_cwd = os.getcwd()
            seen_add_photos: list[str] = []
            try:
                os.chdir(local_base)
                loc_ch = SimpleNamespace(
                    label="P",
                    crs=None,
                    camera_crs=None,
                    marker_crs=None,
                    cameras=[],
                    markers=[],
                    model=None,
                    point_cloud=None,
                    elevation=None,
                    orthomosaic=None,
                    meta={},
                    region=SimpleNamespace(rot=_IdentMat(), center=_Vec([0, 0, 0]), size=_Vec([10, 10, 10])),
                    addPhotos=lambda ps, **_k: seen_add_photos.extend(os.path.abspath(p) for p in ps),
                    resetRegion=lambda: None,
                )
                loc_doc = SimpleNamespace(
                    path="",
                    chunks=[loc_ch],
                    chunk=loc_ch,
                    addChunk=lambda: loc_ch,
                    save=lambda *_a: None,
                    clear=lambda: None,
                )
                app_stub = SimpleNamespace(
                    document=loc_doc,
                    settings=SimpleNamespace(network_path=reg_share),
                    gpu_mask=1,
                    cpu_enable=True,
                    enumGPUDevices=lambda: [
                        {"name": "Intel(R) UHD Graphics 770", "mem_size": 0},
                        {"name": "NVIDIA GeForce RTX 5080", "vendor": "NVIDIA Corporation", "mem_size": 16 * (1024**3)},
                    ],
                )
                loc_ms = SimpleNamespace(
                    app=app_stub,
                    Document=lambda: loc_doc,
                    Vector=_Vec,
                    CoordinateSystem=lambda s: _FakeCrs(s),
                    OrthoProjection=lambda: SimpleNamespace(crs=None),
                )
                with (
                    patch.object(pipe_mod, "Metashape", loc_ms),
                    patch.object(pipe_mod, "save_checkpoint", return_value=loc_ch),
                    patch.object(sys, "argv", ["metashape_reconstruction.py"]),
                    redirect_stdout(io.StringIO()),
                ):
                    pipe_mod.run_reconstruction(
                        images_dir="./rel_imgs",
                        output_dir="./rel_out",
                        project_name="LocalRel",
                        preset="custom",
                        resume=False,
                        local_scratch_staging=False,
                        network_enable=False,
                        network_path="",
                        align_photos=False,
                        build_depth_maps=False,
                        build_point_cloud=False,
                        build_mesh=False,
                        build_texture=False,
                        build_orthomosaic=False,
                        export_obj=False,
                        export_ortho=False,
                        deduplicate_raw=False,
                        min_quality=0.0,
                    )
            finally:
                os.chdir(prev_cwd)

            self.assertTrue(os.path.isdir(local_out))
            self.assertFalse(os.path.exists(os.path.join(reg_share, "rel_out")))
            self.assertTrue(
                seen_add_photos and os.path.normcase(os.path.dirname(seen_add_photos[0])) == os.path.normcase(local_img)
            )
            self.assertEqual(app_stub.gpu_mask, 2)

            # Worker with explicit coordinator network_path preserves stub even when settings.network_path differs
            coord_net = os.path.join(td, "coord_net")
            worker_net = os.path.join(td, "worker_net")
            site_coord = os.path.join(coord_net, "SiteA")
            os.makedirs(site_coord, exist_ok=True)
            os.makedirs(worker_net, exist_ok=True)
            coord_stub = os.path.join(site_coord, "SiteA.psx")
            with open(coord_stub, "w", encoding="utf-8") as f:
                f.write("LIVE_COORD_STUB")
            stub_kept_coord: list[bool] = []
            c_ch = SimpleNamespace(
                label="P",
                crs=None,
                camera_crs=None,
                marker_crs=None,
                cameras=[],
                markers=[],
                model=None,
                point_cloud=None,
                elevation=None,
                orthomosaic=None,
                meta={},
                region=SimpleNamespace(rot=_IdentMat(), center=_Vec([0, 0, 0]), size=_Vec([10, 10, 10])),
                addPhotos=lambda *_a, **_k: stub_kept_coord.append(os.path.isfile(coord_stub)),
                resetRegion=lambda: None,
            )
            c_doc = SimpleNamespace(
                path="", chunks=[c_ch], chunk=c_ch, addChunk=lambda: c_ch, save=lambda *_a: None, clear=lambda: None
            )
            c_ms = SimpleNamespace(
                app=SimpleNamespace(
                    document=c_doc,
                    settings=SimpleNamespace(network_path=worker_net),
                    gpu_mask=2,
                    cpu_enable=True,
                    enumGPUDevices=lambda: [],
                ),
                Document=lambda: c_doc,
                Vector=_Vec,
                CoordinateSystem=lambda s: _FakeCrs(s),
                OrthoProjection=lambda: SimpleNamespace(crs=None),
            )
            with (
                patch.object(pipe_mod, "Metashape", c_ms),
                patch.object(pipe_mod, "save_checkpoint", return_value=c_ch),
                redirect_stdout(io.StringIO()),
            ):
                pipe_mod.run_reconstruction(
                    images_dir=local_img,
                    output_dir=site_coord,
                    project_name="SiteA",
                    preset="custom",
                    resume=False,
                    local_scratch_staging=False,
                    network_enable=False,
                    network_path=coord_net,
                    align_photos=False,
                    build_depth_maps=False,
                    build_point_cloud=False,
                    build_mesh=False,
                    build_texture=False,
                    build_orthomosaic=False,
                    export_obj=False,
                    export_ortho=False,
                    deduplicate_raw=False,
                    min_quality=0.0,
                )
            self.assertEqual(stub_kept_coord, [True])

            # same_active_doc falls back cleanly via os.path.samefile across a distinct filesystem link
            alias_psx = os.path.join(td, "alias_SiteA.psx")
            os.link(coord_stub, alias_psx)
            c_doc.path = alias_psx
            c_ms.app.settings = SimpleNamespace()
            stub_kept_samefile: list[bool] = []
            c_ch.addPhotos = lambda *_a, **_k: stub_kept_samefile.append(os.path.isfile(coord_stub))
            with (
                patch.object(pipe_mod, "Metashape", c_ms),
                patch.object(pipe_mod, "save_checkpoint", return_value=c_ch),
                redirect_stdout(io.StringIO()),
            ):
                pipe_mod.run_reconstruction(
                    images_dir=local_img,
                    output_dir=site_coord,
                    project_name="SiteA",
                    preset="custom",
                    resume=False,
                    local_scratch_staging=False,
                    network_enable=False,
                    network_path="",
                    align_photos=False,
                    build_depth_maps=False,
                    build_point_cloud=False,
                    build_mesh=False,
                    build_texture=False,
                    build_orthomosaic=False,
                    export_obj=False,
                    export_ortho=False,
                    deduplicate_raw=False,
                    min_quality=0.0,
                )
            self.assertEqual(stub_kept_samefile, [True])
            self.assertTrue(os.path.isfile(coord_stub))

        # R12-3: submit_cluster_batch rejects --output outside resolved_root when paired with --source-share + --images
        with tempfile.TemporaryDirectory() as td:
            src_s = os.path.join(td, "src_s")
            res_s = os.path.join(td, "res_s")
            out_other = os.path.join(td, "other_s", "OutA")
            site_s = os.path.join(src_s, "SiteA")
            os.makedirs(site_s, exist_ok=True)
            os.makedirs(res_s, exist_ok=True)
            with open(os.path.join(site_s, "1.jpg"), "wb") as f:
                f.write(b"jpg")
            argv_bad_out = [
                "submit_cluster_batch.py",
                "--source-share",
                src_s,
                "--result-share",
                res_s,
                "--images",
                site_s,
                "--output",
                out_other,
                "--min-headroom",
                "0",
                "--no-reexec",
            ]
            with (
                patch.object(scb_mod, "Metashape", SimpleNamespace()),
                patch.object(sys, "argv", argv_bad_out),
                patch.object(scb_mod, "validate_dual_share_topology", return_value={"valid": True, "errors": []}),
                patch.object(scb_mod, "submit_batch") as mock_sub_bad,
                patch.object(sys, "stderr", io.StringIO()),
            ):
                self.assertEqual(scb_mod.main(), 1)
            mock_sub_bad.assert_not_called()

        # R12-6: ClusterSupervisor.run_queue and run_concurrent_queue honor QueueJob.expected_assets contract
        with tempfile.TemporaryDirectory() as td:
            seq_img = os.path.join(td, "imgs")
            os.makedirs(seq_img, exist_ok=True)
            with open(os.path.join(seq_img, "a.jpg"), "wb") as f:
                f.write(b"jpg")

            # Sequential default + explicit expected_assets + explicit override
            sup_seq_a = sup_mod.ClusterSupervisor(min_headroom_gb=0.0, concurrent=False)
            sup_seq_a.add_job(images_dir=seq_img, output_dir=os.path.join(td, "o1"), project_name="S1")
            sup_seq_a.add_job(
                images_dir=seq_img,
                output_dir=os.path.join(td, "o2"),
                project_name="S2",
                expected_assets=["glb", "dem", "report"],
            )
            sup_seq_a.add_job(
                images_dir=seq_img,
                output_dir=os.path.join(td, "o3"),
                project_name="S3",
                expected_assets=["obj"],
                extra_args={"export_obj": False},
            )
            seq_calls: list[dict[str, object]] = []
            with (
                patch.object(pipe_mod, "run_reconstruction", side_effect=lambda **kw: seq_calls.append(kw)),
                patch.object(sup_mod, "verify_project_deliverables", return_value={"status": "PASS", "errors": []}),
                redirect_stdout(io.StringIO()),
            ):
                sup_seq_a.run_queue()
            self.assertEqual(len(seq_calls), 3)
            self.assertTrue(seq_calls[0]["export_obj"])
            self.assertTrue(seq_calls[0]["export_ortho"])
            self.assertTrue(seq_calls[0]["build_orthomosaic"])
            self.assertTrue(seq_calls[1]["export_glb"])
            self.assertTrue(seq_calls[1]["export_dem"])
            self.assertTrue(seq_calls[1]["build_dem"])
            self.assertTrue(seq_calls[1]["export_report"])
            self.assertFalse(seq_calls[1]["export_obj"])
            self.assertFalse(seq_calls[1]["export_ortho"])
            self.assertFalse(seq_calls[1]["build_orthomosaic"])
            self.assertFalse(seq_calls[2]["export_obj"])

            # Concurrent QueueJob expected_assets=["glb", "point_cloud"]
            sup_conc = sup_mod.ClusterSupervisor(min_headroom_gb=0.0, concurrent=True)
            sup_conc.add_job(
                images_dir=seq_img,
                output_dir=os.path.join(td, "oc"),
                project_name="SC",
                expected_assets=["glb", "point_cloud"],
                extra_args={"network_path": td},
            )
            conc_calls: list[dict[str, object]] = []

            class _FakeNC:
                def connect(self, *_a: object, **_kw: object) -> None:
                    pass

                def disconnect(self) -> None:
                    pass

                def batchInfo(self, _bid: int) -> dict[str, object]:
                    return {"state": "completed"}

            ms_conc = SimpleNamespace(
                NetworkClient=_FakeNC,
                Document=lambda: SimpleNamespace(save=lambda p: open(p, "wb").close(), clear=lambda: None),
            )
            with (
                patch.object(sup_mod, "Metashape", ms_conc),
                patch.object(sup_mod, "check_storage_headroom", return_value=(True, 200.0)),
                patch.object(
                    sup_mod,
                    "build_monolithic_runscript_task",
                    side_effect=lambda **kw: conc_calls.append(kw) or (object(), "s.py", "st.json"),
                ),
                patch.object(sup_mod, "safe_create_cluster_batch", return_value=(99, False)),
                patch.object(sup_mod, "verify_project_deliverables", return_value={"status": "PASS", "errors": []}),
                patch.object(sup_mod.time, "sleep"),
                redirect_stdout(io.StringIO()),
            ):
                sup_conc.run_concurrent_queue()
            self.assertEqual(len(conc_calls), 1)
            self.assertTrue(conc_calls[0]["export_glb"])
            self.assertTrue(conc_calls[0]["export_point_cloud"])
            self.assertTrue(conc_calls[0]["build_point_cloud"])
            self.assertFalse(conc_calls[0]["export_obj"])
            self.assertFalse(conc_calls[0]["export_ortho"])
            self.assertFalse(conc_calls[0]["build_orthomosaic"])

    def test_round13_extended_subpath_supervisor_manifest_dual_share_updater_icp_and_merge(self) -> None:
        """Round-13 R13-1..R13-8: \\\\?\\\\ _is_same_or_subpath, supervisor/manifest/dual_share assets, updater, ICP, merge."""
        # R13-1: telemetry._is_same_or_subpath strips \\?\ and \\?\UNC\ prefixes cleanly
        if sys.platform == "win32":
            self.assertTrue(tel_mod._is_same_or_subpath(r"\\?\UNC\SRV\Photos\Out", r"\\SRV\Photos"))
            self.assertTrue(tel_mod._is_same_or_subpath(r"\\SRV\Photos\Out", r"\\?\UNC\SRV\Photos"))
            self.assertTrue(tel_mod._is_same_or_subpath(r"\\?\UNC\SRV\Photos\Out", "\\\\?\\UNC\\SRV\\Photos\\"))
            self.assertTrue(tel_mod._is_same_or_subpath(r"\\?\C:\Data\Out", r"C:\Data"))
            self.assertFalse(tel_mod._is_same_or_subpath(r"\\?\UNC\SRV\Photos2\Out", r"\\SRV\Photos"))

        with tempfile.TemporaryDirectory() as td:
            imgs_d = os.path.join(td, "imgs")
            fl_d = os.path.join(imgs_d, "Flight1")
            out_in_imgs = os.path.join(imgs_d, "ModelOut")
            os.makedirs(fl_d, exist_ok=True)
            os.makedirs(out_in_imgs, exist_ok=True)
            with open(os.path.join(fl_d, "raw_001.jpg"), "wb") as f:
                f.write(b"jpg")
            with open(os.path.join(out_in_imgs, "orthomosaic.tif"), "wb") as f:
                f.write(b"tif")
            ext_imgs = "\\\\?\\" + os.path.abspath(imgs_d) + os.sep if sys.platform == "win32" else imgs_d
            ext_out = "\\\\?\\" + os.path.abspath(out_in_imgs) + os.sep if sys.platform == "win32" else out_in_imgs
            grps = tel_mod.discover_image_subfolder_groups(ext_imgs, output_dir=ext_out, deduplicate=False)
            self.assertEqual(list(grps.keys()), ["Flight1"])

        # R13-2 & R13-3: supervisor manifest overrides + expected_assets=[] + programmatic extra_args parity
        with tempfile.TemporaryDirectory() as td:
            m_img = os.path.join(td, "imgs")
            m_out = os.path.join(td, "out")
            os.makedirs(m_img, exist_ok=True)
            os.makedirs(m_out, exist_ok=True)
            with open(os.path.join(m_img, "a.jpg"), "wb") as f:
                f.write(b"jpg")

            mf_p = os.path.join(td, "manifest.json")
            with open(mf_p, "w", encoding="utf-8") as f:
                json.dump(
                    [
                        {
                            "images_dir": m_img,
                            "output_dir": os.path.join(m_out, "PCOnly"),
                            "extra_args": {
                                "export_point_cloud": True,
                                "export_obj": False,
                                "export_ortho": False,
                            },
                        },
                        {
                            "images_dir": m_img,
                            "output_dir": os.path.join(m_out, "PsxOnly"),
                            "expected_assets": [],
                        },
                    ],
                    f,
                )
            captured_jobs: list[object] = []

            def _cap_rq(self_s: object, execute_fn: object = None, concurrent: object = None) -> dict[str, int]:
                captured_jobs.extend(self_s.queue)
                return {"total_jobs": len(self_s.queue), "completed_jobs": len(self_s.queue)}

            with (
                patch.object(sup_mod, "Metashape", SimpleNamespace()),
                patch.object(sys, "argv", ["cluster_supervisor.py", "--manifest", mf_p, "--no-reexec"]),
                patch.object(sup_mod.ClusterSupervisor, "run_queue", _cap_rq),
                redirect_stdout(io.StringIO()),
            ):
                rc_m = sup_mod.main()
            self.assertEqual(rc_m, 0)
            self.assertEqual(len(captured_jobs), 2)
            self.assertEqual(captured_jobs[0].expected_assets, ["point_cloud"])
            self.assertTrue(captured_jobs[0].extra_args["build_point_cloud"])
            self.assertTrue(captured_jobs[0].extra_args["export_point_cloud"])
            self.assertFalse(captured_jobs[0].extra_args["build_orthomosaic"])
            self.assertFalse(captured_jobs[0].extra_args["export_obj"])
            self.assertFalse(captured_jobs[0].extra_args["export_ortho"])
            self.assertEqual(captured_jobs[1].expected_assets, [])
            self.assertFalse(captured_jobs[1].extra_args["export_obj"])
            self.assertFalse(captured_jobs[1].extra_args["export_ortho"])
            self.assertFalse(captured_jobs[1].extra_args["build_orthomosaic"])

            # Programmatic sequential + concurrent extra_args overrides auto-enable build_point_cloud
            sup_p = sup_mod.ClusterSupervisor(min_headroom_gb=0.0, concurrent=False)
            sup_p.add_job(
                images_dir=m_img,
                output_dir=os.path.join(m_out, "P1"),
                expected_assets=["obj"],
                extra_args={"export_point_cloud": True},
            )
            sup_p.add_job(
                images_dir=m_img,
                output_dir=os.path.join(m_out, "P2"),
                extra_args={"export_obj": False, "export_ortho": False, "classify_ground": True},
            )
            seq_kw: list[dict[str, object]] = []
            with (
                patch.object(pipe_mod, "run_reconstruction", side_effect=lambda **kw: seq_kw.append(kw)),
                patch.object(sup_mod, "verify_project_deliverables", return_value={"status": "PASS", "errors": []}),
                redirect_stdout(io.StringIO()),
            ):
                sup_p.run_queue()
            self.assertTrue(seq_kw[0]["build_point_cloud"])
            self.assertTrue(seq_kw[0]["export_point_cloud"])
            self.assertTrue(seq_kw[1]["build_point_cloud"])
            self.assertFalse(seq_kw[1]["build_orthomosaic"])

            # R13-4: run_dual_share_cluster_pipeline respects expected_assets without boolean shadowing
            src_ds = os.path.join(td, "src_ds")
            res_ds = os.path.join(td, "res_ds")
            os.makedirs(os.path.join(src_ds, "SiteD"), exist_ok=True)
            os.makedirs(res_ds, exist_ok=True)
            with open(os.path.join(src_ds, "SiteD", "1.jpg"), "wb") as f:
                f.write(b"jpg")
            ds_seen: list[object] = []
            with redirect_stdout(io.StringIO()):
                ds_mod.run_dual_share_cluster_pipeline(
                    source_share=src_ds,
                    result_share=res_ds,
                    result_network_root=res_ds,
                    expected_assets=["glb", "dem", "report"],
                    min_headroom_gb=0.0,
                    discovery_depth=0,
                    execute_fn=lambda job: ds_seen.append(job) or {"success": True},
                )
            self.assertEqual(len(ds_seen), 1)
            self.assertEqual(ds_seen[0].expected_assets, ["glb", "dem", "report"])
            self.assertTrue(ds_seen[0].extra_args["export_glb"])
            self.assertTrue(ds_seen[0].extra_args["export_dem"])
            self.assertTrue(ds_seen[0].extra_args["build_dem"])
            self.assertTrue(ds_seen[0].extra_args["export_report"])
            self.assertFalse(ds_seen[0].extra_args["export_obj"])
            self.assertFalse(ds_seen[0].extra_args["export_ortho"])
            self.assertFalse(ds_seen[0].extra_args["build_orthomosaic"])

        # R13-6: update_all_workers_parallel refreshes workers after force abort grace even on mixed reconnections
        with tempfile.TemporaryDirectory() as td:
            up_share = os.path.join(td, "up_share")
            cluster_d = os.path.join(up_share, ".cluster")
            os.makedirs(cluster_d, exist_ok=True)
            pause_calls: list[tuple[int, bool]] = []
            quit_calls: list[int] = []
            clock = [1000.0]

            class _FakeClientR13:
                def __init__(self) -> None:
                    self._bid = 500

                def workerList(self) -> dict[str, object]:
                    if quit_calls:
                        return {
                            "workers": [
                                {"worker_id": 201, "hostname": "W1", "hostaddr": "10.0.0.1:3", "state": "ready"},
                                {"worker_id": 202, "hostname": "W2", "hostaddr": "10.0.0.2:2", "state": "ready"},
                            ]
                        }
                    has_abort_sig = any("abort" in fn.lower() for fn in os.listdir(cluster_d))
                    if has_abort_sig:
                        return {
                            "workers": [
                                {"worker_id": 101, "hostname": "W1", "hostaddr": "10.0.0.1:2", "state": "ready"},
                                {"worker_id": 2, "hostname": "W2", "hostaddr": "10.0.0.2:1", "state": "ready"},
                            ]
                        }
                    return {
                        "workers": [
                            {
                                "worker_id": 1,
                                "hostname": "W1",
                                "hostaddr": "10.0.0.1:1",
                                "state": "inprogress",
                                "batch_id": 10,
                            },
                            {
                                "worker_id": 2,
                                "hostname": "W2",
                                "hostaddr": "10.0.0.2:1",
                                "state": "inprogress",
                                "batch_id": 11,
                            },
                        ]
                    }

                def batchList(self) -> dict[str, object]:
                    return {
                        "batches": [
                            {"batch_id": 501, "state": "completed"},
                            {"batch_id": 502, "state": "completed"},
                        ]
                    }

                def abortBatch(self, _b: int) -> None:
                    pass

                def setWorkerPaused(self, wid: int, paused: bool) -> None:
                    pause_calls.append((wid, paused))

                def setBatchWorkerLimit(self, _b: int, _n: int) -> None:
                    pass

                def setBatchPaused(self, _b: int, _p: bool) -> None:
                    pass

                def createBatch(self, _p: str, _t: object) -> int:
                    self._bid += 1
                    return self._bid

                def quitWorker(self, wid: int) -> None:
                    quit_calls.append(wid)

            fake_ms_u = SimpleNamespace(
                Tasks=SimpleNamespace(RunScript=lambda: SimpleNamespace(code="", toNetworkTask=lambda: object())),
            )

            def _adv_time() -> float:
                clock[0] += 6.0
                return clock[0]

            client_r13 = _FakeClientR13()
            with (
                patch.object(updater_mod, "Metashape", fake_ms_u),
                patch.object(
                    updater_mod, "stage_cluster_update_payload", return_value=os.path.join(cluster_d, "up.zip")
                ),
                patch.object(updater_mod, "_read_payload_meta_sha256", return_value="0" * 64),
                patch.object(updater_mod, "ensure_cluster_maintenance_project", return_value=".cluster/m.psx"),
                patch.object(updater_mod, "_abort_stale_maintenance_batches"),
                patch.object(updater_mod.time, "sleep"),
                patch.object(updater_mod.time, "time", side_effect=_adv_time),
                redirect_stdout(io.StringIO()),
            ):
                u_res = updater_mod.update_all_workers_parallel(
                    client=client_r13,
                    shared_root=up_share,
                    force=True,
                    restart=True,
                    timeout=20.0,
                    poll_interval=1.0,
                )
            self.assertIn((101, True), pause_calls)
            self.assertIn((2, True), pause_calls)
            self.assertNotIn((1, True), pause_calls)
            self.assertEqual(sorted(quit_calls), [2, 101])
            by_host = {r["hostname"]: r for r in u_res}
            self.assertEqual(by_host["W1"]["new_worker_id"], 201)
            self.assertEqual(by_host["W2"]["new_worker_id"], 202)

        # R13-7: icp_bridge BFS continues past attempted_in_pass > 0 when secondary target fails and another succeeds
        bfs_key_seq = [100]

        class _BfsChunk:
            def __init__(self, key: int, label: str, cams: list[object]) -> None:
                self.key = key
                self.label = label
                self.cameras = list(cams)
                self.crs = _FakeCrs(_UTM48N_WKT, "UTM48N")
                self.camera_crs = None
                self.marker_crs = None
                self.sensors = [SimpleNamespace(key=1, model="FC9113")]
                self.markers = []
                self.meta = {}
                self.point_cloud = SimpleNamespace(point_count=50)
                self.depth_maps = None
                self.tie_points = None
                self.transform = SimpleNamespace(matrix=_IdentMat(), scale=1.0)
                self.region = SimpleNamespace(rot=_IdentMat(), center=_Vec([0, 0, 0]), size=_Vec([10, 10, 10]))

            def copy(self) -> "_BfsChunk":
                bfs_key_seq[0] += 1
                c = _BfsChunk(bfs_key_seq[0], self.label, [SimpleNamespace(**vars(x)) for x in self.cameras])
                c.exportPointCloud = lambda **kw: exported_map.__setitem__(kw["path"], c.label)
                return c

            def remove(self, rm: list[object]) -> None:
                self.cameras = [c for c in self.cameras if c not in rm]

            def optimizeCameras(self, **_k: object) -> None:
                pass

            def updateTransform(self) -> None:
                pass

            def resetRegion(self) -> None:
                pass

            def exportPointCloud(self, **kw: object) -> None:
                exported_map[kw["path"]] = self.label

        def _mk_bfs_cams(prefix: str, key_start: int, count: int, x_off: float) -> list[object]:
            return [
                SimpleNamespace(
                    key=key_start + i,
                    label=f"{prefix}_{i}",
                    enabled=True,
                    transform=_IdentMat(),
                    center=_Vec([x_off + (i % 4) * 10.0, 1190000.0 + (i // 4) * 10.0, 60.0]),
                    sensor=SimpleNamespace(key=1, model="FC9113"),
                    photo=SimpleNamespace(path=f"/{prefix}/{prefix}_{i}.jpg", meta={"DJI/RelativeAltitude": "60.0"}),
                    reference=SimpleNamespace(
                        enabled=True,
                        location=_Vec([x_off + (i % 4) * 10.0, 1190000.0 + (i // 4) * 10.0, 60.0]),
                        accuracy=_Vec([1.0, 1.0, 1.0]),
                    ),
                )
                for i in range(count)
            ]

        c_m = _mk_bfs_cams("m", 0, 12, 686000.0)
        c_b = _mk_bfs_cams("b", 100, 12, 687000.0)
        c_a1 = _mk_bfs_cams("a1", 200, 12, 688000.0)
        c_a2 = _mk_bfs_cams("a2", 300, 12, 689000.0)
        ch_bfs = _BfsChunk(1, "Orig", c_m + c_b + c_a1 + c_a2)
        doc_bfs = SimpleNamespace(
            chunks=[ch_bfs],
            chunk=ch_bfs,
            path="",
            addChunk=lambda: _BfsChunk(999, "N", []),
            mergeChunks=lambda **_k: doc_bfs.chunks.append(_BfsChunk(888, "Merged", ch_bfs.cameras)),
            remove=lambda *_a: None,
        )
        exported_map: dict[str, str] = {}

        def _fake_iso_bfs(ch_arg: _BfsChunk, label_prefix: str = "", **_k: object) -> list[tuple[str, _BfsChunk]]:
            ch_arg.label = label_prefix
            return [(label_prefix, ch_arg)]

        def _ov_ratio(cams_a: list[object], _ba: object, cams_b: list[object], _bb: object, **_kw: object) -> float:
            pa = cams_a[0].label.split("_")[0]
            pb = cams_b[0].label.split("_")[0]
            pair = frozenset((pa, pb))
            if pair in (frozenset(("m", "a1")), frozenset(("m", "a2"))):
                return 0.8
            if pair == frozenset(("b", "a1")):
                return 0.7
            if pair == frozenset(("b", "a2")):
                return 0.6
            return 0.0

        def _fake_subproc(cmd: list[object], **_kw: object) -> SimpleNamespace:
            t_p = str(cmd[cmd.index("--target") + 1])
            s_p = str(cmd[cmd.index("--source") + 1])
            o_p = str(cmd[cmd.index("--output") + 1])
            t_lbl = exported_map.get(t_p, "")
            s_lbl = exported_map.get(s_p, "")
            if s_lbl == "aligned_island_1" and t_lbl == "aligned_island_2":
                return SimpleNamespace(returncode=1)
            with open(o_p, "w", encoding="utf-8") as wf:
                json.dump(
                    {
                        "ok": True,
                        "fitness_15cm": 0.95,
                        "median_15cm_m": 0.02,
                        "scale": 1.0,
                        "tilt_deg": 0.1,
                        "T_enu": [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]],
                    },
                    wf,
                )
            return SimpleNamespace(returncode=0)

        ms_bfs = SimpleNamespace(
            Vector=_Vec,
            Matrix=_IdentMat,
            DataSource=SimpleNamespace(PointCloudData=1),
            PointCloudFormat=SimpleNamespace(PointCloudFormatPLY=1),
            ReferencePreselectionMode=SimpleNamespace(ReferencePreselectionSource=1),
            Shutter=SimpleNamespace(Model=SimpleNamespace(Disabled=0, Regularized=2)),
        )
        with (
            patch.object(icp_mod, "Metashape", ms_bfs),
            patch.object(icp_mod, "ensure_bridge_runtime", return_value="/fake/py"),
            patch.object(icp_mod, "_build_stage0_cloud", return_value=True),
            patch.object(icp_mod, "_isolate_coherent_sub_islands", side_effect=_fake_iso_bfs),
            patch.object(icp_mod, "_symmetric_bounds_overlap_ratio", side_effect=_ov_ratio),
            patch.object(
                icp_mod,
                "_compute_island_utm_frame",
                return_value=(_FakeCrs(_UTM48N_WKT, "UTM48N"), (0.0, 0.0, 0.0), 32648),
            ),
            patch.object(
                icp_mod,
                "convert_utm_transform_to_ecef",
                return_value=([[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]], 1.0),
            ),
            patch.object(icp_mod.subprocess, "run", side_effect=_fake_subproc),
            redirect_stdout(io.StringIO()),
        ):
            _fch, bfs_stats = icp_mod.bridge_disconnected_islands(
                doc=doc_bfs,
                chunk=ch_bfs,
                audit_result={
                    "main_island": [c.key for c in c_m],
                    "bridge_candidates": [[c.key for c in c_b], [c.key for c in c_a1], [c.key for c in c_a2]],
                    "kept_distant": [],
                },
                run_gradual_selection=False,
            )
        self.assertEqual(bfs_stats["accepted"], 3)
        self.assertEqual(bfs_stats["rejected"], 0)

        # R13-8: _merge_tree_atomic clears colliding ancestor regular file before nested makedirs & stays bottom-up
        with tempfile.TemporaryDirectory() as td:
            m_src = os.path.join(td, "src")
            m_dst = os.path.join(td, "dst")
            os.makedirs(os.path.join(m_src, "0", "0"), exist_ok=True)
            os.makedirs(m_dst, exist_ok=True)
            with open(os.path.join(m_src, "0", "0", "frame.zip"), "wb") as f:
                f.write(b"frame")
            with open(os.path.join(m_src, "project.zip"), "wb") as f:
                f.write(b"proj")
            with open(os.path.join(m_dst, "0"), "wb") as f:
                f.write(b"blocking_file")

            rep_order: list[str] = []
            orig_rep = stg_mod._replace_file_cross_volume_safe

            def _spy_rep(sf: str, df: str, td_root: str) -> None:
                rep_order.append(os.path.basename(df))
                orig_rep(sf, df, td_root)

            with patch.object(stg_mod, "_replace_file_cross_volume_safe", side_effect=_spy_rep):
                stg_mod._merge_tree_atomic(m_src, m_dst)
            self.assertEqual(rep_order, ["frame.zip", "project.zip"])
            with open(os.path.join(m_dst, "0", "0", "frame.zip"), "rb") as f:
                self.assertEqual(f.read(), b"frame")
            with open(os.path.join(m_dst, "project.zip"), "rb") as f:
                self.assertEqual(f.read(), b"proj")

    def test_round14_updater_mid_reboot_wait_cleans_abort_and_guards_rpc(self) -> None:
        """Verify R14-1: mid-reboot hosts are waited for, mixed .abort signals cleaned, RPC & colocated guarded."""
        import itertools

        class _FakeRunScript:
            def __init__(self) -> None:
                self.code = ""

            def toNetworkTask(self):
                return SimpleNamespace(code=self.code)

        fake_ms = SimpleNamespace(Tasks=SimpleNamespace(RunScript=_FakeRunScript))

        with tempfile.TemporaryDirectory() as td:
            shared_root = os.path.join(td, "shared")
            os.makedirs(os.path.join(shared_root, ".cluster"), exist_ok=True)

            # Scenario A: Mixed recovery (W1 reboots offline briefly -> 101; W2 self-recovers as id=2),
            # transient RPC RuntimeError in workerList, verify w2.abort deleted before Step 4!
            abort_dir = os.path.join(shared_root, ".cluster", "aborts")
            aborts_seen_at_dispatch: list[list[str]] = []

            class _MixedClient:
                def __init__(self) -> None:
                    self.wlist_calls = 0
                    self.next_bid = 500
                    self.quit_calls: list[int] = []

                def workerList(self) -> dict:
                    self.wlist_calls += 1
                    # Call 1: initial workers (both inprogress)
                    if self.wlist_calls == 1:
                        return {
                            "workers": [
                                {
                                    "worker_id": 1,
                                    "hostname": "W1",
                                    "state": "inprogress",
                                    "paused": False,
                                    "batch_id": 10,
                                },
                                {
                                    "worker_id": 2,
                                    "hostname": "W2",
                                    "state": "inprogress",
                                    "paused": False,
                                    "batch_id": 11,
                                },
                            ]
                        }
                    # Calls 2-3 (10s abortBatch poll): W2 recovers ready, W1 still busy
                    if self.wlist_calls in (2, 3):
                        return {
                            "workers": [
                                {
                                    "worker_id": 1,
                                    "hostname": "W1",
                                    "state": "inprogress",
                                    "paused": False,
                                    "batch_id": 10,
                                },
                                {"worker_id": 2, "hostname": "W2", "state": "ready", "paused": False},
                            ]
                        }
                    # Call 4 (post_abort_workers): inject transient RPC failure!
                    if self.wlist_calls == 4:
                        raise RuntimeError("transient RPC timeout")
                    # Calls 5-8 (wd_deadline): W1 offline rebooting, W2 ready as id=2 (mixed recovery!)
                    if 5 <= self.wlist_calls <= 8:
                        return {
                            "workers": [
                                {"worker_id": 2, "hostname": "W2", "state": "ready", "paused": False},
                            ]
                        }
                    # Call 9 (post_wd_workers): inject transient RPC failure too!
                    if self.wlist_calls == 9:
                        raise RuntimeError("transient post-wd RPC timeout")
                    # Call 10 (first reboot_deadline poll): W1 still offline -> keep waiting
                    if self.wlist_calls == 10:
                        return {"workers": [{"worker_id": 2, "hostname": "W2", "state": "ready", "paused": False}]}
                    # Call 11+ (W1 back online ready with new id=101)
                    return {
                        "workers": [
                            {"worker_id": 101, "hostname": "W1", "state": "ready", "paused": False},
                            {"worker_id": 2, "hostname": "W2", "state": "ready", "paused": False},
                        ]
                    }

                def batchList(self) -> dict:
                    return {"batches": [{"batch_id": b, "state": "completed"} for b in range(500, self.next_bid)]}

                def abortBatch(self, bid: int) -> None:
                    pass

                def setBatchPaused(self, bid: int, paused: bool) -> None:
                    pass

                def quitWorker(self, wid: int) -> None:
                    self.quit_calls.append(wid)

                def setWorkerPaused(self, wid: int, paused: bool) -> None:
                    pass

                def setBatchWorkerLimit(self, bid: int, limit: int) -> None:
                    pass

                def createBatch(self, proj: str, tasks: list) -> int:
                    aborts_seen_at_dispatch.append(sorted(os.listdir(abort_dir)) if os.path.isdir(abort_dir) else [])
                    bid = self.next_bid
                    self.next_bid += 1
                    return bid

            c_mixed = _MixedClient()
            clock_a = itertools.count(1000.0, 2.5)
            with (
                patch.object(updater_mod, "Metashape", fake_ms),
                patch.object(
                    updater_mod,
                    "stage_cluster_update_payload",
                    return_value=os.path.join(shared_root, ".cluster", "up.zip"),
                ),
                patch.object(updater_mod, "_read_payload_meta_sha256", return_value="0" * 64),
                patch.object(updater_mod, "ensure_cluster_maintenance_project", return_value=".cluster/m.psx"),
                patch.object(updater_mod, "_abort_stale_maintenance_batches"),
                patch.object(updater_mod.time, "sleep", return_value=None),
                patch.object(updater_mod.time, "time", side_effect=lambda: next(clock_a)),
                redirect_stdout(io.StringIO()),
            ):
                res_mixed = updater_mod.update_all_workers_parallel(
                    client=c_mixed,
                    shared_root=shared_root,
                    restart=False,
                    poll_interval=0.1,
                    force=True,
                )
            self.assertEqual(len(res_mixed), 2)
            self.assertEqual({r["hostname"]: r["worker_id"] for r in res_mixed}, {"W1": 101, "W2": 2})
            self.assertTrue(all(r["success"] for r in res_mixed))
            self.assertEqual(aborts_seen_at_dispatch, [[], []])

            # Scenario B: Permanently offline W1 reports explicit failure + co-located HOSTA waits until stuck id disappears
            class _DropAndColocClient:
                def __init__(self) -> None:
                    self.calls = 0
                    self.next_bid = 700
                    self.dispatch_at_call = 0

                def workerList(self) -> dict:
                    self.calls += 1
                    if self.calls == 1:
                        return {
                            "workers": [
                                {"worker_id": 1, "hostname": "HOSTA", "state": "ready", "paused": False},
                                {
                                    "worker_id": 2,
                                    "hostname": "HOSTA",
                                    "state": "inprogress",
                                    "paused": False,
                                    "batch_id": 20,
                                },
                                {
                                    "worker_id": 3,
                                    "hostname": "GHOST",
                                    "state": "inprogress",
                                    "paused": False,
                                    "batch_id": 21,
                                },
                            ]
                        }
                    # During reboot_deadline wait, HOSTA id=1 is ready while stuck id=2 is STILL alive on calls 6..8,
                    # and GHOST never returns. Only after id=2 exits and id=202 arrives should Step 4 run!
                    if 2 <= self.calls <= 10:
                        return {
                            "workers": [
                                {"worker_id": 1, "hostname": "HOSTA", "state": "ready", "paused": False},
                                {
                                    "worker_id": 2,
                                    "hostname": "HOSTA",
                                    "state": "inprogress",
                                    "paused": False,
                                    "batch_id": 20,
                                },
                            ]
                        }
                    return {
                        "workers": [
                            {"worker_id": 1, "hostname": "HOSTA", "state": "ready", "paused": False},
                            {"worker_id": 202, "hostname": "HOSTA", "state": "ready", "paused": False},
                        ]
                    }

                def batchList(self) -> dict:
                    return {"batches": [{"batch_id": b, "state": "completed"} for b in range(700, self.next_bid)]}

                def abortBatch(self, bid: int) -> None:
                    pass

                def setBatchPaused(self, bid: int, paused: bool) -> None:
                    pass

                def quitWorker(self, wid: int) -> None:
                    pass

                def setWorkerPaused(self, wid: int, paused: bool) -> None:
                    pass

                def setBatchWorkerLimit(self, bid: int, limit: int) -> None:
                    pass

                def createBatch(self, proj: str, tasks: list) -> int:
                    if not self.dispatch_at_call:
                        self.dispatch_at_call = self.calls
                    bid = self.next_bid
                    self.next_bid += 1
                    return bid

            c_drop = _DropAndColocClient()
            clock_b = itertools.count(2000.0, 4.0)
            with (
                patch.object(updater_mod, "Metashape", fake_ms),
                patch.object(
                    updater_mod,
                    "stage_cluster_update_payload",
                    return_value=os.path.join(shared_root, ".cluster", "up.zip"),
                ),
                patch.object(updater_mod, "_read_payload_meta_sha256", return_value="0" * 64),
                patch.object(updater_mod, "ensure_cluster_maintenance_project", return_value=".cluster/m.psx"),
                patch.object(updater_mod, "_abort_stale_maintenance_batches"),
                patch.object(updater_mod.time, "sleep", return_value=None),
                patch.object(updater_mod.time, "time", side_effect=lambda: next(clock_b)),
                redirect_stdout(io.StringIO()),
            ):
                res_drop = updater_mod.update_all_workers_parallel(
                    client=c_drop,
                    shared_root=shared_root,
                    restart=False,
                    poll_interval=0.1,
                    force=True,
                )
            by_wid = {r["worker_id"]: r for r in res_drop}
            self.assertIn(3, by_wid)
            self.assertFalse(by_wid[3]["success"])
            self.assertIn("offline", str(by_wid[3]["error"]).lower())
            self.assertGreater(c_drop.dispatch_at_call, 10)
            self.assertTrue(by_wid[202]["success"])

    def test_round14_merge_tree_and_mirror_block_dest_junctions_and_ro_dirs(self) -> None:
        """Verify R14-2: _merge_tree_atomic & mirror_directory_with_prune never write through dest junctions/symlinks or fail on RO dirs."""
        with tempfile.TemporaryDirectory() as td:
            ext_dir = os.path.join(td, "external")
            os.makedirs(ext_dir, exist_ok=True)
            with open(os.path.join(ext_dir, "secret.txt"), "wb") as f:
                f.write(b"untouched")

            # 1. _merge_tree_atomic with dest subdir junction/symlink, colliding junction at d_file, and RO file in colliding dir + RO empty stale dir
            m_src = os.path.join(td, "merge_src")
            m_dst = os.path.join(td, "merge_dst")
            os.makedirs(os.path.join(m_src, "0", "0"), exist_ok=True)
            os.makedirs(m_dst, exist_ok=True)
            with open(os.path.join(m_src, "0", "0", "frame.zip"), "wb") as f:
                f.write(b"new_frame")
            with open(os.path.join(m_src, "project.zip"), "wb") as f:
                f.write(b"new_proj")

            # Create colliding regular dir with RO file at m_dst/project.zip & stale RO empty dir m_dst/stale_ro
            coll_dir = os.path.join(m_dst, "project.zip")
            os.makedirs(coll_dir, exist_ok=True)
            ro_child = os.path.join(coll_dir, "ro.txt")
            with open(ro_child, "wb") as f:
                f.write(b"readonly")
            os.chmod(ro_child, stat.S_IREAD)
            stale_ro = os.path.join(m_dst, "stale_ro")
            os.makedirs(stale_ro, exist_ok=True)
            os.chmod(stale_ro, stat.S_IREAD)

            link_created = False
            zero_link = os.path.join(m_dst, "0")
            if os.name == "nt":
                r = subprocess.run(["cmd", "/c", "mklink", "/J", zero_link, ext_dir], capture_output=True, text=True)
                link_created = r.returncode == 0
            else:
                try:
                    os.symlink(ext_dir, zero_link, target_is_directory=True)
                    link_created = True
                except OSError:
                    link_created = False

            try:
                stg_mod._merge_tree_atomic(m_src, m_dst)
                self.assertEqual(sorted(os.listdir(ext_dir)), ["secret.txt"])
                with open(os.path.join(m_dst, "0", "0", "frame.zip"), "rb") as f:
                    self.assertEqual(f.read(), b"new_frame")
                with open(os.path.join(m_dst, "project.zip"), "rb") as f:
                    self.assertEqual(f.read(), b"new_proj")
                self.assertFalse(os.path.exists(stale_ro))
                if link_created:
                    self.assertEqual(os.listdir(ext_dir), ["secret.txt"])
            finally:
                for root_c, dirs_c, files_c in os.walk(td):
                    for fn_c in files_c:
                        try:
                            os.chmod(os.path.join(root_c, fn_c), stat.S_IWRITE | stat.S_IREAD)
                        except OSError:
                            pass
                    for d_c in dirs_c:
                        try:
                            os.chmod(os.path.join(root_c, d_c), stat.S_IWRITE | stat.S_IREAD)
                        except OSError:
                            pass

            # 2. mirror_directory_with_prune must not write through dest subdir junction/symlink
            up_src = os.path.join(td, "up_src")
            up_dst = os.path.join(td, "up_dst")
            os.makedirs(os.path.join(up_src, "pkg"), exist_ok=True)
            os.makedirs(up_dst, exist_ok=True)
            with open(os.path.join(up_src, "pkg", "mod.py"), "wb") as f:
                f.write(b"v2\n")
            pkg_link = os.path.join(up_dst, "pkg")
            if os.name == "nt":
                subprocess.run(["cmd", "/c", "mklink", "/J", pkg_link, ext_dir], capture_output=True, text=True)
            else:
                try:
                    os.symlink(ext_dir, pkg_link, target_is_directory=True)
                except OSError:
                    pass
            updater_mod.mirror_directory_with_prune(up_src, up_dst)
            self.assertEqual(sorted(os.listdir(ext_dir)), ["secret.txt"])
            with open(os.path.join(up_dst, "pkg", "mod.py"), "rb") as f:
                self.assertEqual(f.read(), b"v2\n")

    def test_round14_extended_path_norm_and_subpath_edge_cases(self) -> None:
        """Verify R14-3: extended Windows drive roots & forward-slash //?/ and //?/UNC/ prefixes normalize cleanly."""
        if os.name != "nt":
            self.assertTrue(tel_mod._is_same_or_subpath("/tmp/a/b", "/tmp/a"))
            return
        self.assertTrue(tel_mod._is_same_or_subpath(r"\\?\C:\Data", r"\\?\C:"))
        self.assertTrue(tel_mod._is_same_or_subpath(r"\\?\C:\Data\Out", os.path.abspath(r"\\?\C:\Data\..")))
        self.assertTrue(tel_mod._is_same_or_subpath(r"\\?\UNC/SRV/Photos/Out", r"\\SRV\Photos"))
        self.assertTrue(stg_mod._is_contained_dir(r"//?/C:/Data", r"C:\Data\Sub"))
        self.assertTrue(stg_mod._is_contained_dir(r"//?/UNC/SRV/Photos", r"\\SRV\Photos\Sub"))
        self.assertFalse(stg_mod._is_contained_dir(r"//?/C:/Data", r"C:\Data_Other"))

    def test_round14_supervisor_and_dual_share_none_extra_args(self) -> None:
        """Verify R14-4: None in extra_args falls back to expected_assets defaults and bool confidence is ignored."""
        derived_exp = sup_mod._derive_default_expected_assets({"export_obj": None, "export_dem": None})
        self.assertEqual(derived_exp, ["obj", "ortho"])

        defaults = sup_mod._build_asset_export_defaults(
            ["point_cloud"],
            extra_args={"build_point_cloud": None, "build_dem": None, "filter_point_confidence": True},
        )
        self.assertTrue(defaults["build_point_cloud"])
        self.assertFalse(defaults["build_dem"])

        defaults_bool_conf = sup_mod._build_asset_export_defaults(
            ["psx"],
            extra_args={"filter_point_confidence": True},
        )
        self.assertFalse(defaults_bool_conf["build_point_cloud"])

        # Orchestrator CLI flags with None
        fake_rs_inst = SimpleNamespace(code="")
        fake_rs_inst.toNetworkTask = lambda: fake_rs_inst
        fake_ms = SimpleNamespace(Tasks=SimpleNamespace(RunScript=lambda: fake_rs_inst))
        with patch.object(orch_mod, "Metashape", fake_ms):
            _task, _rel, _sf = orch_mod.build_monolithic_runscript_task(
                images_dir=r"\\srv\src\S1",
                output_dir=r"\\srv\res\S1",
                project_name="S1",
                build_point_cloud=None,
                build_dem=None,
                build_orthomosaic=None,
                export_point_cloud=True,
                export_dem=True,
                export_ortho=True,
            )
        self.assertIn("--build-point-cloud", fake_rs_inst.code)
        self.assertIn("--build-dem", fake_rs_inst.code)
        self.assertIn("--ortho", fake_rs_inst.code)
        self.assertNotIn("--no-point-cloud", fake_rs_inst.code)

        # Manifest JSON null + run_queue + run_concurrent_queue + run_dual_share_cluster_pipeline
        with tempfile.TemporaryDirectory() as td:
            img_d = os.path.join(td, "src", "SiteA")
            out_d = os.path.join(td, "out", "SiteA")
            os.makedirs(img_d, exist_ok=True)
            with open(os.path.join(img_d, "a.jpg"), "wb") as f:
                f.write(b"jpg")
            manifest = os.path.join(td, "queue.json")
            with open(manifest, "w", encoding="utf-8") as mf:
                json.dump(
                    [
                        {
                            "images_dir": img_d,
                            "output_dir": out_d,
                            "expected_assets": ["point_cloud"],
                            "extra_args": {"build_point_cloud": None},
                        }
                    ],
                    mf,
                )

            captured_seq: list[dict] = []

            def _fake_recon(**kw):
                captured_seq.append(dict(kw))

            sup_obj = sup_mod.ClusterSupervisor(min_headroom_gb=0.0, concurrent=False)
            with (
                patch.object(sup_mod, "Metashape", SimpleNamespace()),
                patch.object(sup_mod, "ClusterSupervisor", return_value=sup_obj),
                patch("autometashape.core.pipeline.run_reconstruction", side_effect=_fake_recon),
                patch.object(
                    sup_mod,
                    "verify_project_deliverables",
                    return_value={"status": "PASS", "errors": []},
                ),
                patch.object(sup_mod, "check_storage_headroom", return_value=(True, 100.0)),
                patch.object(
                    sup_mod.sys, "argv", ["supervisor.py", "--manifest", manifest, "--sequential", "--no-reexec"]
                ),
                redirect_stdout(io.StringIO()),
            ):
                rc = sup_mod.main()
            self.assertEqual(rc, 0)
            self.assertEqual(len(captured_seq), 1)
            self.assertTrue(captured_seq[0]["build_point_cloud"])
            self.assertTrue(captured_seq[0]["export_point_cloud"])

            # Verify run_concurrent_queue & run_dual_share_cluster_pipeline also preserve derived flags over None
            sup_conc = sup_mod.ClusterSupervisor(min_headroom_gb=0.0, concurrent=True)
            sup_conc.add_job(
                images_dir=img_d,
                output_dir=out_d,
                expected_assets=["dem"],
                extra_args={"build_dem": None, "network_path": td, "local_scratch_staging": False},
            )
            fake_conc_rs = SimpleNamespace(code="")
            fake_conc_rs.toNetworkTask = lambda: fake_conc_rs
            fake_conc_client = SimpleNamespace(
                connect=lambda *_a, **_kw: None,
                workerList=lambda: {"workers": [{"worker_id": 1, "hostname": "N1", "state": "ready", "paused": False}]},
                batchList=lambda: {"batches": []},
                batchInfo=lambda _bid: {"state": "completed", "tasks": []},
                disconnect=lambda: None,
            )
            conc_ms = SimpleNamespace(
                NetworkClient=lambda: fake_conc_client,
                Document=lambda: SimpleNamespace(save=lambda p: open(p, "wb").close(), clear=lambda: None),
                Tasks=SimpleNamespace(RunScript=lambda: fake_conc_rs),
            )
            with (
                patch("autometashape.cluster.supervisor.check_storage_headroom", return_value=(True, 100.0)),
                patch("autometashape.cluster.hardware.connect_network_client"),
                patch("autometashape.cluster.orchestrator.Metashape", conc_ms),
                patch("autometashape.cluster.supervisor.Metashape", conc_ms),
                patch("autometashape.cluster.supervisor.safe_create_cluster_batch", return_value=(99, False)),
                patch.object(
                    sup_mod,
                    "verify_project_deliverables",
                    return_value={"status": "PASS", "errors": []},
                ),
                patch.object(sup_mod.time, "sleep"),
                redirect_stdout(io.StringIO()),
            ):
                conc_res = sup_conc.run_concurrent_queue()
            self.assertEqual(conc_res["total_jobs"], 1)
            self.assertEqual(conc_res["completed_jobs"], 1)
            self.assertIn("--build-dem", fake_conc_rs.code)
            self.assertNotIn("--no-dem", fake_conc_rs.code)

            with (
                patch.object(
                    ds_mod,
                    "validate_dual_share_topology",
                    return_value={
                        "valid": True,
                        "warnings": [],
                        "errors": [],
                        "source_share": os.path.join(td, "src"),
                        "result_share": os.path.join(td, "out"),
                        "result_network_root": r"\\srv\out",
                    },
                ),
                patch.object(
                    ds_mod,
                    "discover_dual_share_projects",
                    return_value=[sup_mod.QueueJob(images_dir=img_d, output_dir=out_d)],
                ) as mock_disc,
                patch.object(sup_mod, "ClusterSupervisor") as mock_sup_cls,
                redirect_stdout(io.StringIO()),
            ):
                mock_sup_cls.return_value.queue = []
                mock_sup_cls.return_value.run_queue.return_value = []
                ds_mod.run_dual_share_cluster_pipeline(
                    source_share=os.path.join(td, "src"),
                    result_share=os.path.join(td, "out"),
                    expected_assets=["point_cloud"],
                    extra_args={"build_point_cloud": None},
                )
            ds_extra = mock_disc.call_args.kwargs["extra_args"]
            self.assertTrue(ds_extra["build_point_cloud"])
            self.assertTrue(ds_extra["export_point_cloud"])

    def test_round14_dockerignore_keeps_tracked_agent_skills(self) -> None:
        """Verify R14-5: .dockerignore does not exclude tracked .agents/skills.json or .agents/skills/."""
        di_path = os.path.join(_REPO_ROOT, ".dockerignore")
        with open(di_path, "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
        self.assertNotIn(".agents", lines)
        self.assertIn(".agents/*", lines)
        self.assertIn("!.agents/skills.json", lines)
        self.assertIn("!.agents/skills", lines)

    def test_round14_telemetry_exclude_folders_nfc_nfd_and_profile_env(self) -> None:
        """Verify R14-6: NFC pattern matches NFD subfolder names & metashape_reconstruction --profile honors env var."""
        pats = tel_mod.parse_exclude_folder_patterns(unicodedata.normalize("NFC", "cổng,manual"))
        nfd_dir = unicodedata.normalize("NFD", "Cổng_Manual")
        nfd_only = unicodedata.normalize("NFD", "Cổng_Chính")
        self.assertTrue(tel_mod._dir_matches_exclude_patterns(nfd_dir, pats))
        self.assertTrue(tel_mod._dir_matches_exclude_patterns(nfd_only, pats))

        with tempfile.TemporaryDirectory() as td:
            mission_d = os.path.join(td, "Nadir")
            os.makedirs(mission_d, exist_ok=True)
            excl_d = os.path.join(td, unicodedata.normalize("NFD", "Cổng"))
            os.makedirs(excl_d, exist_ok=True)
            with open(os.path.join(mission_d, "m1.jpg"), "wb") as f:
                f.write(b"x")
            with open(os.path.join(excl_d, "e1.jpg"), "wb") as f:
                f.write(b"y")
            groups = tel_mod.discover_image_subfolder_groups(td, exclude_folders=unicodedata.normalize("NFC", "cổng"))
            self.assertEqual(sum(len(v) for v in groups.values()), 1)

        with open(os.path.join(_SCRIPTS_DIR, "metashape_reconstruction.py"), "r", encoding="utf-8") as f:
            mr_src = f.read()
        self.assertIn('exclude_folders=getattr(args, "exclude_folders", "") or None', mr_src)

    def test_round14_cluster_monitor_and_verification_mtl_tiff_textures(self) -> None:
        """Verify R14-7: MTL-referenced TIFF textures are never misclassified as DEM/Ortho even when project has ortho/dem token."""
        import struct

        valid_tif = (
            b"II*\x00"
            + struct.pack("<IH", 8, 2)
            + struct.pack("<HHII", 256, 4, 1, 1024)
            + struct.pack("<HHII", 257, 4, 1, 1024)
            + struct.pack("<I", 0)
            + b"\x00" * 1200
        )
        with tempfile.TemporaryDirectory() as td:
            proj = "Ortho_Site_01"
            pdir = os.path.join(td, proj)
            os.makedirs(pdir, exist_ok=True)
            with open(os.path.join(pdir, f"{proj}.obj"), "w", encoding="utf-8") as f:
                f.write(
                    "mtllib Ortho_Site_01.mtl\n"
                    + ("# padding vertex comment\n" * 50)
                    + "v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n"
                )
            nfd_tex = unicodedata.normalize("NFD", f"{proj}_đẹp.tif")
            nfc_tex = unicodedata.normalize("NFC", f"{proj}_đẹp.tif")
            with open(os.path.join(pdir, f"{proj}.mtl"), "w", encoding="utf-8") as f:
                f.write(f"newmtl m0\nmap_Kd {proj}.tif\nnewmtl m1\nmap_Kd {proj}_1.tif\nnewmtl m2\nmap_Kd {nfd_tex}\n")
            self.assertIn(
                unicodedata.normalize("NFC", nfc_tex).lower(),
                mon_mod._collect_mtl_referenced_textures(pdir, [f"{proj}.mtl"]),
            )
            for tname in (f"{proj}.tif", f"{proj}_1.tif", nfd_tex):
                with open(os.path.join(pdir, tname), "wb") as tf:
                    tf.write(valid_tif)

            inferred_no_ortho = mon_mod._infer_expected_assets_from_batch({}, pdir, proj)
            self.assertEqual(inferred_no_ortho, ["obj"])
            res_no_ortho = mon_mod.verify_deliverables(pdir, proj, expected_assets=inferred_no_ortho)
            self.assertTrue(res_no_ortho["intact"], msg=str(res_no_ortho))
            self.assertEqual(res_no_ortho["textures_count"], 3)

            # Also verify with a real valid GeoTIFF orthomosaic present (still preserves 3 textures & passes)
            with open(os.path.join(pdir, f"{proj}_orthomosaic.tif"), "wb") as of:
                of.write(valid_tif)
            with open(os.path.join(pdir, f"{proj}_orthomosaic.prj"), "w", encoding="utf-8") as pf:
                pf.write('PROJCS["X"]')
            with open(os.path.join(pdir, f"{proj}_orthomosaic.tfw"), "w", encoding="utf-8") as wf:
                wf.write("0.05\n0\n0\n-0.05\n0\n0\n")
            res_with_ortho = mon_mod.verify_deliverables(pdir, proj)
            self.assertTrue(res_with_ortho["intact"], msg=str(res_with_ortho))
            self.assertEqual(res_with_ortho["textures_count"], 3)
            self.assertEqual(res_with_ortho["ortho"], f"{proj}_orthomosaic.tif")

    def test_round14_stale_run_overwrite_guard(self) -> None:
        """Verify R14-8: stale/orphaned runs never clobber newer completed deliverables or status JSONs."""
        with tempfile.TemporaryDirectory() as td:
            net_dir = os.path.join(td, "net", "CATP_0001")
            st1 = os.path.join(td, "scratch_w1")
            st2 = os.path.join(td, "scratch_w2")
            for sd, marker in ((st1, b"STALE_OBJ"), (st2, b"GOOD_OBJ")):
                os.makedirs(sd, exist_ok=True)
                with open(os.path.join(sd, "CATP_0001.obj"), "wb") as f:
                    f.write(marker)
            os.makedirs(net_dir, exist_ok=True)
            status_p = os.path.join(net_dir, "_autometashape_status.json")

            # 1. Fresh start race: R1 starts with initial=None; R2 finishes first; R1 tries to emit + sync -> blocked!
            snap_r1_init = stg_mod.snapshot_completed_status(net_dir, status_path=status_p)
            self.assertIsNone(snap_r1_init)
            try:
                ipc_mod.set_active_status_file(
                    status_p, run_id="W2_100_bbb", initial_completed_snapshot=None, target_status_path=status_p
                )
                with redirect_stdout(io.StringIO()):
                    ipc_mod.emit_ipc_event(ipc_mod.IPC_COMPLETE)
                self.assertTrue(
                    stg_mod.sync_staged_project_to_network(
                        st2, net_dir, run_id="W2_100_bbb", initial_completed_snapshot=None, status_path=status_p
                    )
                )

                # Now stale worker R1 tries to write "running", "error", and sync stale deliverables
                ipc_mod.set_active_status_file(
                    status_p, run_id="W1_99_aaa", initial_completed_snapshot=snap_r1_init, target_status_path=status_p
                )
                with redirect_stdout(io.StringIO()):
                    ipc_mod.emit_ipc_stage("ortho", "Stale running")
                with redirect_stdout(io.StringIO()):
                    ok_stale = stg_mod.sync_staged_project_to_network(
                        st1, net_dir, run_id="W1_99_aaa", initial_completed_snapshot=snap_r1_init, status_path=status_p
                    )
                self.assertFalse(ok_stale)
                with open(os.path.join(net_dir, "CATP_0001.obj"), "rb") as f:
                    self.assertEqual(f.read(), b"GOOD_OBJ")
                with open(status_p, "r", encoding="utf-8") as sf:
                    st_data = json.load(sf)
                self.assertEqual(st_data["status"], "completed")
                self.assertEqual(st_data["run_id"], "W2_100_bbb")

                # 2. Legitimate re-run AFTER R2: R3 captures snapshot(R2), can update stage & overwrite net_dir
                snap_r3 = stg_mod.snapshot_completed_status(net_dir, status_path=status_p)
                self.assertIsNotNone(snap_r3)
                st3 = os.path.join(td, "scratch_w3")
                os.makedirs(st3, exist_ok=True)
                with open(os.path.join(st3, "CATP_0001.obj"), "wb") as f:
                    f.write(b"RERUN_OBJ")
                ipc_mod.set_active_status_file(
                    status_p, run_id="W3_101_ccc", initial_completed_snapshot=snap_r3, target_status_path=status_p
                )
                with redirect_stdout(io.StringIO()):
                    ipc_mod.emit_ipc_stage("align", "Legitimate rerun")
                with open(status_p, "r", encoding="utf-8") as sf:
                    self.assertEqual(json.load(sf)["status"], "running")
                self.assertTrue(
                    stg_mod.sync_staged_project_to_network(
                        st3, net_dir, run_id="W3_101_ccc", initial_completed_snapshot=snap_r3, status_path=status_p
                    )
                )
                with open(os.path.join(net_dir, "CATP_0001.obj"), "rb") as f:
                    self.assertEqual(f.read(), b"RERUN_OBJ")

                # 3. Re-run race: target has R0 completed; both W4 and W5 start with snap(R0);
                # W5 finishes first; W4 is blocked by run_id/timestamp advancement!
                ipc_mod._write_status_sidecar_atomic(
                    status_p,
                    {"status": "completed", "timestamp": 100.0, "run_id": "R0", "worker_node": "N0"},
                )
                snap_r0 = stg_mod.snapshot_completed_status(net_dir, status_path=status_p)
                st4 = os.path.join(td, "scratch_w4")
                st5 = os.path.join(td, "scratch_w5")
                for sd, marker in ((st4, b"W4_STALE_RERUN"), (st5, b"W5_WINNER_RERUN")):
                    os.makedirs(sd, exist_ok=True)
                    with open(os.path.join(sd, "CATP_0001.obj"), "wb") as f:
                        f.write(marker)
                ipc_mod.set_active_status_file(
                    status_p, run_id="W5_200_win", initial_completed_snapshot=snap_r0, target_status_path=status_p
                )
                self.assertTrue(
                    stg_mod.sync_staged_project_to_network(
                        st5, net_dir, run_id="W5_200_win", initial_completed_snapshot=snap_r0, status_path=status_p
                    )
                )
                with redirect_stdout(io.StringIO()):
                    ipc_mod.emit_ipc_event(ipc_mod.IPC_COMPLETE)

                ipc_mod.set_active_status_file(
                    status_p, run_id="W4_199_lose", initial_completed_snapshot=snap_r0, target_status_path=status_p
                )
                with redirect_stdout(io.StringIO()):
                    ipc_mod.emit_ipc_stage("ortho", "Stale losing rerun")
                    self.assertFalse(
                        stg_mod.sync_staged_project_to_network(
                            st4, net_dir, run_id="W4_199_lose", initial_completed_snapshot=snap_r0, status_path=status_p
                        )
                    )
                with open(os.path.join(net_dir, "CATP_0001.obj"), "rb") as f:
                    self.assertEqual(f.read(), b"W5_WINNER_RERUN")

                # 4. Legacy completed sidecar without run_id still blocks older worker
                ipc_mod._write_status_sidecar_atomic(
                    status_p,
                    {"status": "completed", "timestamp": 500.0, "worker_node": "LEGACY"},
                )
                with redirect_stdout(io.StringIO()):
                    self.assertFalse(
                        stg_mod.sync_staged_project_to_network(
                            st4, net_dir, run_id="W4_199_lose", initial_completed_snapshot=None, status_path=status_p
                        )
                    )
                with open(os.path.join(net_dir, "CATP_0001.obj"), "rb") as f:
                    self.assertEqual(f.read(), b"W5_WINNER_RERUN")
            finally:
                ipc_mod.set_active_status_file(None)


if __name__ == "__main__":
    unittest.main()
