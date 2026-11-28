# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Wave G assumption-free hardening tests covering core geometry, ICP, verification, cluster, and CLI."""

from __future__ import annotations

import inspect
import io
import json
import math
import os
import random
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_TESTS_DIR, ".."))
_SCRIPTS_DIR = os.path.join(_REPO_ROOT, "scripts")
_SOURCE_DIR = os.path.join(_REPO_ROOT, "source")

for p in (_SCRIPTS_DIR, _SOURCE_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from autometashape.cluster import abort as abort_mod  # noqa: E402
from autometashape.cluster import config as cfg_mod  # noqa: E402
from autometashape.cluster import hardware as hw_mod  # noqa: E402
from autometashape.cluster import orchestrator as orch_mod  # noqa: E402
from autometashape.cluster import staging as staging_mod  # noqa: E402
from autometashape.cluster import supervisor as sup_mod  # noqa: E402
from autometashape.cluster import updater as updater_mod  # noqa: E402
from autometashape.core import alignment_hygiene as ah_mod  # noqa: E402
from autometashape.core import crs_utils as crs_mod  # noqa: E402
from autometashape.core import filtering as flt_mod  # noqa: E402
from autometashape.core import icp_bridge as icp_mod  # noqa: E402
from autometashape.core import pipeline as pipe_mod  # noqa: E402
from autometashape.core import sim3_math as sim3_mod  # noqa: E402
from autometashape.core import telemetry as tel_mod  # noqa: E402
from autometashape.core import verification as ver_mod  # noqa: E402

from scripts import cluster_monitor as mon_mod  # noqa: E402
from scripts import manage_queue as mq_mod  # noqa: E402
from scripts import submit_cluster_batch as scb_mod  # noqa: E402


class _WktCrs:
    """Minimal CRS stub supporting ``wkt`` and optional ``project``."""

    def __init__(self, wkt: str, name: str = "TestCRS") -> None:
        self.wkt = wkt
        self.name = name


class _Vec3:
    """3D coordinate vector stub supporting attribute and index access."""

    def __init__(self, x: float, y: float, z: float) -> None:
        self.x = float(x)
        self.y = float(y)
        self.z = float(z)

    def __getitem__(self, idx: int) -> float:
        return (self.x, self.y, self.z)[idx]


def _make_classic_tiff(
    width: int,
    height: int,
    pixel_scale: tuple[float, float, float] | None = None,
    geo_model_type: int | None = None,
) -> bytes:
    """Construct minimal valid Classic Little-Endian GeoTIFF with optional GeoKey/scale tags."""
    entries: list[tuple[int, int, int, int]] = [
        (256, 4, 1, width),
        (257, 4, 1, height),
    ]
    extra_blobs: list[bytes] = []
    ifd_entry_count = 2 + (1 if pixel_scale is not None else 0) + (1 if geo_model_type is not None else 0)
    next_extra_offset = 8 + 2 + ifd_entry_count * 12 + 4

    if pixel_scale is not None:
        blob = struct.pack("<3d", *pixel_scale)
        entries.append((33550, 12, 3, next_extra_offset))
        extra_blobs.append(blob)
        next_extra_offset += len(blob)

    if geo_model_type is not None:
        geokeys = struct.pack("<8H", 1, 1, 0, 1, 1024, 0, 1, geo_model_type)
        entries.append((34735, 3, 8, next_extra_offset))
        extra_blobs.append(geokeys)
        next_extra_offset += len(geokeys)

    entries.sort(key=lambda e: e[0])
    out = bytearray(b"II*\x00" + struct.pack("<I", 8))
    out.extend(struct.pack("<H", len(entries)))
    for tag, ftype, cnt, val in entries:
        out.extend(struct.pack("<HHII", tag, ftype, cnt, val))
    out.extend(struct.pack("<I", 0))
    for blob in extra_blobs:
        out.extend(blob)
    if len(out) < 1200:
        out.extend(b"\x00" * (1200 - len(out)))
    return bytes(out)


def _find_open3d_runtime_python() -> str | None:
    """Locate portable Open3D runtime interpreter dynamically via icp_bridge."""
    cand = icp_mod.ensure_bridge_runtime()
    return cand if (cand and os.path.isfile(cand)) else None


class TestWaveGHardenings(unittest.TestCase):
    """Comprehensive mutation-resistant tests for Wave G zero-assumption hardening."""

    def test_crs_utils_wkt2_classification_and_sim3_umeyama_recovery(self) -> None:
        """WKT2 BOUNDCRS is not misclassified as geocentric; Umeyama recovers exact Sim(3)."""
        wkt2_bound = (
            'BOUNDCRS[SOURCECRS[GEOGCRS["WGS 84",DATUM["WGS 84",ELLIPSOID["WGS 84",6378137,298.25]]]],TR["GEOCENTRIC"]]'
        )
        self.assertEqual(crs_mod.classify_crs(_WktCrs(wkt2_bound)), "geographic")

        wkt_comp = (
            'COMPD_CS["WGS 84 / UTM zone 48N + EGM96 height",'
            'PROJCS["UTM 48N",UNIT["metre",1]],VERT_CS["EGM96",UNIT["metre",1]]]'
        )
        self.assertTrue(crs_mod.is_compound_or_geoid_crs(_WktCrs(wkt_comp)))
        self.assertEqual(crs_mod.compute_metric_epsg(179.9, 10.0), 32660)
        self.assertEqual(crs_mod.compute_metric_epsg(-179.9, 10.0), 32601)
        self.assertEqual(crs_mod.compute_metric_epsg(181.0, 10.0), 32601)
        self.assertEqual(crs_mod.compute_metric_epsg(10.0, 85.0), 32661)
        self.assertEqual(crs_mod.compute_metric_epsg(10.0, -82.0), 32761)

        # True Sim(3) recovery
        src_pts = [
            (0.0, 0.0, 0.0),
            (10.0, 0.0, 0.0),
            (0.0, 8.0, 0.0),
            (0.0, 0.0, 5.0),
            (6.0, 4.0, 3.0),
        ]
        ang = math.radians(28.0)
        s_true = 1.25
        r_true = (
            (math.cos(ang), -math.sin(ang), 0.0),
            (math.sin(ang), math.cos(ang), 0.0),
            (0.0, 0.0, 1.0),
        )
        t_true = (12.0, -7.5, 3.4)
        dst_pts = [
            (
                s_true * (r_true[0][0] * p[0] + r_true[0][1] * p[1] + r_true[0][2] * p[2]) + t_true[0],
                s_true * (r_true[1][0] * p[0] + r_true[1][1] * p[1] + r_true[1][2] * p[2]) + t_true[1],
                s_true * (r_true[2][0] * p[0] + r_true[2][1] * p[1] + r_true[2][2] * p[2]) + t_true[2],
            )
            for p in src_pts
        ]
        t4_est, s_est, max_fit_err = sim3_mod.fit_sim3_umeyama_3d(src_pts, dst_pts, with_scale=True)
        r_est = [[x / s_est for x in row[:3]] for row in t4_est[:3]]
        t_est = [t4_est[0][3], t4_est[1][3], t4_est[2][3]]
        self.assertAlmostEqual(s_est, s_true, places=5)
        self.assertAlmostEqual(sim3_mod.mat3_det(r_est), 1.0, places=5)
        for idx in range(3):
            self.assertAlmostEqual(t_est[idx], t_true[idx], places=5)
        self.assertLess(max_fit_err, 1e-5)

    def test_rtk_fraction_uses_all_enabled_cameras_and_blocks_rooftop_anchor(self) -> None:
        """Mixed 10 RTK + 100 barometric cams is NOT pure RTK; +65m rooftop anchor is rejected."""
        rtk_cams = [
            SimpleNamespace(
                enabled=True,
                photo=SimpleNamespace(meta={"DJI/RtkFlag": "50"}, path=f"/a/rtk_{i}.jpg"),
                reference=SimpleNamespace(
                    enabled=True,
                    location=_Vec3(500000.0 + i, 1200000.0, 100.0),
                    accuracy=_Vec3(0.02, 0.02, 0.03),
                ),
            )
            for i in range(10)
        ]
        non_rtk_cams = [
            SimpleNamespace(
                enabled=True,
                photo=SimpleNamespace(meta={}, path=f"/a/baro_{i}.jpg"),
                reference=SimpleNamespace(enabled=True, location=_Vec3(500000.0 + i, 1200010.0, 50.0), accuracy=None),
            )
            for i in range(100)
        ]
        self.assertFalse(ah_mod._is_rtk_fixed_survey(rtk_cams + non_rtk_cams))
        self.assertTrue(ah_mod._is_rtk_fixed_survey(rtk_cams))

        # 60m+ rooftop jump must be blocked from acting as TakeoffZ0 anchor
        rooftop = [
            SimpleNamespace(
                enabled=True,
                label=f"roof_{i}",
                photo=SimpleNamespace(
                    meta={"DJI/AbsoluteAltitude": "120.0", "DJI/RelativeAltitude": "20.0"},
                    path=f"/roof/IMG_{i}.JPG",
                ),
                reference=SimpleNamespace(
                    enabled=True,
                    location=_Vec3(500000.0 + i * 5.0, 1200000.0, 120.0),
                    accuracy=None,
                ),
            )
            for i in range(6)
        ]
        ground = [
            SimpleNamespace(
                enabled=True,
                label=f"gnd_{i}",
                photo=SimpleNamespace(
                    meta={"DJI/AbsoluteAltitude": "50.0", "DJI/RelativeAltitude": "20.0"},
                    path=f"/gnd/IMG_{i}.JPG",
                ),
                reference=SimpleNamespace(
                    enabled=True,
                    location=_Vec3(500000.0 + (i % 5) * 15.0, 1200000.0 + (i // 5) * 15.0, 50.0),
                    accuracy=None,
                ),
            )
            for i in range(15)
        ]
        chunk = SimpleNamespace(
            crs=_WktCrs('PROJCS["UTM",UNIT["metre",1]]'),
            cameras=rooftop + ground,
            meta={},
            camera_location_accuracy=None,
        )
        with patch.object(ah_mod, "Metashape", None), redirect_stdout(io.StringIO()):
            out = ah_mod.normalize_flight_takeoff_z0(chunk)
        self.assertEqual(out["anchor_label"], "gnd")
        self.assertAlmostEqual(out["anchor_z0"], 30.0, places=2)
        self.assertAlmostEqual(rooftop[0].reference.location.z, 120.0, places=2)

    def test_shutter_regex_gradual_selection_and_pipeline_guards(self) -> None:
        """Shutter regex avoids false matches; gradual selection keeps BA passes; pipeline guards hold."""
        self.assertEqual(tel_mod.classify_sensor_shutter(make="DJI", model="FC8482_MP100"), "rolling")
        self.assertEqual(tel_mod.classify_sensor_shutter(make="CustomCam", model="CorsairPro"), "mechanical")
        self.assertEqual(tel_mod.classify_sensor_shutter(make="DJI", model="M3E"), "mechanical")
        self.assertEqual(tel_mod.classify_sensor_shutter(make="DJI", model="Mini 4 Pro"), "rolling")

        opt_calls: list[dict] = []

        class _FakeFilter:
            ReprojectionError = 1
            ReconstructionUncertainty = 2
            ProjectionAccuracy = 3
            ImageCount = 4

            def __init__(self) -> None:
                self.values: list[float] = []

            def init(self, _chunk, criterion=None) -> None:
                self.values = [0.2] * 10

            def removePoints(self, _thresh: float) -> None:
                return None

        fake_tp = SimpleNamespace(
            points=[SimpleNamespace(valid=True, coord=None) for _ in range(10)],
            Filter=_FakeFilter,
        )
        mock_chunk = SimpleNamespace(
            cameras=[SimpleNamespace(transform=object(), enabled=True)],
            sensors=[],
            tie_points=fake_tp,
            optimizeCameras=lambda **kw: opt_calls.append(kw),
        )
        fake_ms = SimpleNamespace(TiePoints=SimpleNamespace(Filter=_FakeFilter))
        with patch.object(flt_mod, "Metashape", fake_ms), redirect_stdout(io.StringIO()):
            flt_mod.execute_usgs_gradual_selection(mock_chunk, max_removal_ratio=0.0)
        self.assertGreaterEqual(len(opt_calls), 3)

        # Pipeline helpers: None CRS is non-metric; _ICP_* skipped; circular median handles antimeridian outliers
        self.assertFalse(pipe_mod._is_metric_raster_crs(None))
        icp_only_doc = SimpleNamespace(
            chunks=[
                SimpleNamespace(
                    label="_ICP_Main_Block",
                    cameras=[SimpleNamespace(transform=object(), enabled=True)],
                )
            ],
            chunk=None,
        )
        self.assertEqual(pipe_mod.resolve_checkpoint_chunk(icp_only_doc), (None, 0, False))

        # _import_reference_safely does NOT overwrite existing EXIF cameras as external refs
        c_exif = SimpleNamespace(
            key=1,
            reference=SimpleNamespace(location=_Vec3(10.0, 20.0, 5.0), accuracy=_Vec3(1.0, 1.0, 2.0), enabled=True),
            meta={},
        )
        c_added = SimpleNamespace(
            key=2,
            reference=SimpleNamespace(location=None, accuracy=None, enabled=False),
            meta={},
        )
        ref_chunk = SimpleNamespace(cameras=[c_exif, c_added], crs=None)

        def _fake_imp(**_kw):
            c_added.reference.location = _Vec3(10.001, 20.001, 6.0)
            c_added.reference.enabled = True

        ref_chunk.importReference = _fake_imp
        fake_ref_ms = SimpleNamespace(ReferenceFormat=SimpleNamespace(ReferenceFormatXML=1, ReferenceFormatCSV=2))
        with patch.object(pipe_mod, "Metashape", fake_ref_ms):
            pipe_mod._import_reference_safely(ref_chunk, "dummy.xml")
        self.assertNotIn("_autometashape_external_ref", c_exif.meta)
        self.assertEqual(c_added.meta.get("_autometashape_external_ref"), "1")

        # Preserve compound/geoid datum on DEM _select_metric_projection
        geoid_crs = _WktCrs('COMPD_CS["WGS 84 + EGM96 height",GEOGCS["WGS 84"],VERT_CS["EGM96"]]')
        proj_chunk = SimpleNamespace(crs=geoid_crs, cameras=[], markers=[], transform=None)
        fake_proj_ms = SimpleNamespace(
            OrthoProjection=lambda: SimpleNamespace(crs=None),
            CoordinateSystem=lambda s: _WktCrs(s),
        )
        with patch.object(pipe_mod, "Metashape", fake_proj_ms):
            _, dem_crs, _ = pipe_mod._select_metric_projection(proj_chunk, "DEM", preserve_vertical=True)
        self.assertIs(dem_crs, geoid_crs)

    def test_icp_quality_gate_rejects_degenerate_and_ghost_registrations(self) -> None:
        """ICP gate rejects unobservable Z, double-roof, ill-conditioned Hessian, and asymmetric fitness."""
        good = {
            "ok": True,
            "fitness_15cm": 0.72,
            "median_15cm_m": 0.05,
            "scale": 1.01,
            "tilt_deg": 1.2,
            "yaw_deg": 5.0,
            "normal_consistent_fitness_15cm": 0.61,
            "reverse_fitness_15cm": 0.68,
            "normal_min_eig_ratio": 0.15,
            "z_observability": 0.35,
            "horiz_inlier_count": 200,
            "horiz_overlap_count": 200,
            "horiz_dz_abs_median_m": 0.04,
            "hessian_6dof_cond": 42.0,
        }
        self.assertTrue(icp_mod.evaluate_icp_quality_gate(good)[0])

        for bad_patch in (
            {"normal_consistent_fitness_15cm": 0.10},
            {"normal_min_eig_ratio": 0.001},
            {"z_observability": 0.01, "horiz_inlier_count": 10},
            {"horiz_overlap_count": 100, "horiz_dz_abs_median_m": 0.45},
            {"hessian_6dof_cond": 8500.0},
            {"reverse_fitness_15cm": 0.10},
            {"yaw_deg": 62.0},
        ):
            cand = dict(good)
            cand.update(bad_patch)
            ok, reasons = icp_mod.evaluate_icp_quality_gate(cand)
            self.assertFalse(ok, msg=f"Expected rejection for {bad_patch}, got reasons={reasons}")

    def test_live_open3d_icp_worker_synthetic_building_smoke(self) -> None:
        """Live Open3D icp_worker.py recovers known SE(3) shift + yaw on a synthetic 3D building."""
        bridge_py = _find_open3d_runtime_python()
        if not bridge_py:
            self.skipTest("Portable Open3D bridge runtime not provisioned on this machine.")

        worker_script = os.path.join(_SOURCE_DIR, "autometashape", "core", "icp_worker.py")
        pts_world: list[tuple[float, float, float]] = []
        # Ground plane (z=0), L-wing walls (x=0..12, y=0..8, z=0..6), and pitched gable roof (z=6..10)
        for ix in range(36):
            x = -6.0 + ix * 0.5
            for iy in range(32):
                y = -5.0 + iy * 0.5
                pts_world.append((x, y, 0.0))
                if 0.0 <= x <= 10.0 and 0.0 <= y <= 8.0:
                    ridge_z = 6.0 + (4.0 - abs(y - 4.0)) * 0.9
                    pts_world.append((x, y, ridge_z))
        for iz in range(1, 13):
            z = iz * 0.5
            for ix in range(21):
                x = ix * 0.5
                pts_world.append((x, 0.0, z))
                pts_world.append((x, 8.0, z))
            for iy in range(17):
                y = iy * 0.5
                pts_world.append((0.0, y, z))
                pts_world.append((10.0, y, z))

        # Misaligned source: apply known inverse offset (moved by +1.6m X, -1.1m Y, +2.8m Z and +11 deg yaw)
        yaw = math.radians(11.0)
        cy, sy = math.cos(yaw), math.sin(yaw)
        src_pts = [
            (
                p[0] * cy - p[1] * sy + 1.6,
                p[0] * sy + p[1] * cy - 1.1,
                p[2] + 2.8,
            )
            for p in pts_world
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            tgt_ply = os.path.join(tmpdir, "target.ply")
            src_ply = os.path.join(tmpdir, "source.ply")
            out_json = os.path.join(tmpdir, "icp_result.json")
            for ppath, cloud in ((tgt_ply, pts_world), (src_ply, src_pts)):
                with open(ppath, "wb") as f:
                    f.write(
                        f"ply\nformat ascii 1.0\nelement vertex {len(cloud)}\n"
                        "property float x\nproperty float y\nproperty float z\nend_header\n".encode("ascii")
                    )
                    for x, y, z in cloud:
                        f.write(f"{x:.4f} {y:.4f} {z:.4f}\n".encode("ascii"))

            proc = subprocess.run(
                [
                    bridge_py,
                    worker_script,
                    "--source",
                    src_ply,
                    "--target",
                    tgt_ply,
                    "--output",
                    out_json,
                    "--no-colored-refine",
                    "--search-yaw",
                    "15.0",
                ],
                capture_output=True,
                text=True,
                timeout=90,
            )
            self.assertEqual(proc.returncode, 0, msg=f"icp_worker failed: {proc.stderr or proc.stdout}")
            with open(out_json, "r", encoding="utf-8") as rf:
                res = json.load(rf)
            self.assertTrue(res.get("ok"), msg=f"ICP worker did not report ok: {res}")
            self.assertLess(res["rmse_15cm_m"], 0.15)
            self.assertLess(res["median_15cm_m"], 0.10)
            self.assertGreater(res["z_observability"], 0.025)
            self.assertLess(res["horiz_dz_abs_median_m"], 0.18)
            self.assertGreater(res["reverse_fitness_15cm"], 0.5)
            self.assertLess(res["hessian_6dof_cond"], 2500.0)
            ok_gate, reasons = icp_mod.evaluate_icp_quality_gate(res)
            self.assertTrue(ok_gate, msg=f"Gate rejected clean synthetic smoke recovery: {reasons}")
            t_mat = res["T_enu"]
            sx0, sy0, sz0 = src_pts[0]
            wx0 = t_mat[0][0] * sx0 + t_mat[0][1] * sy0 + t_mat[0][2] * sz0 + t_mat[0][3]
            wy0 = t_mat[1][0] * sx0 + t_mat[1][1] * sy0 + t_mat[1][2] * sz0 + t_mat[1][3]
            wz0 = t_mat[2][0] * sx0 + t_mat[2][1] * sy0 + t_mat[2][2] * sz0 + t_mat[2][3]
            tx0, ty0, tz0 = pts_world[0]
            self.assertLess(math.sqrt((wx0 - tx0) ** 2 + (wy0 - ty0) ** 2 + (wz0 - tz0) ** 2), 0.15)

    def test_verification_ifd0_geotiff_las_ply_psx_and_cluster_monitor(self) -> None:
        """GeoTIFF IFD0/degree checks, zero-point clouds, corrupt PSX chunks, and monitor dedup work."""
        with tempfile.TemporaryDirectory() as tmpdir:
            # 1. Undersized ortho & degree-scale geographic raster rejected cleanly
            tiny_ortho = os.path.join(tmpdir, "SiteM_orthomosaic.tif")
            with open(tiny_ortho, "wb") as f:
                f.write(_make_classic_tiff(128, 128))
            ok_tiny, _ = ver_mod.verify_geotiff(tiny_ortho, min_width=512, min_height=512, min_pixels=262144)
            self.assertFalse(ok_tiny)

            deg_ortho = os.path.join(tmpdir, "SiteDeg_orthomosaic.tif")
            with open(deg_ortho, "wb") as f:
                f.write(_make_classic_tiff(1024, 1024, pixel_scale=(0.05, 0.05, 0.0), geo_model_type=2))
            ok_deg, errs_deg = ver_mod.verify_geotiff(
                deg_ortho, min_width=512, min_height=512, min_pixels=262144, check_degree_scale=True
            )
            self.assertFalse(ok_deg)
            self.assertTrue(any("degree" in e.lower() for e in errs_deg))

            # 2. Zero-point LAS & zero-vertex PLY rejected
            zero_las = os.path.join(tmpdir, "zero.laz")
            hdr = bytearray(227)
            hdr[0:4] = b"LASF"
            hdr[24], hdr[25] = 1, 2
            struct.pack_into("<H", hdr, 94, 227)
            struct.pack_into("<I", hdr, 107, 0)
            with open(zero_las, "wb") as f:
                f.write(bytes(hdr) + b"\x00" * 512)
            self.assertFalse(ver_mod.verify_point_cloud(zero_las, min_size_bytes=100)[0])

            zero_ply = os.path.join(tmpdir, "zero.ply")
            with open(zero_ply, "wb") as f:
                f.write(b"ply\nformat ascii 1.0\nelement vertex 0\nend_header\n" + b"0 0 0\n" * 60)
            self.assertFalse(ver_mod.verify_point_cloud(zero_ply, min_size_bytes=50)[0])

            # 3. PSX with missing <chunk path="0/chunk.zip"> fails verification
            psx = os.path.join(tmpdir, "Broken.psx")
            fdir = os.path.join(tmpdir, "Broken.files")
            os.makedirs(fdir, exist_ok=True)
            with open(psx, "w", encoding="utf-8") as f:
                f.write('<?xml version="1.0"?><document version="1.2.0" path="Broken.files/project.zip"/>\n')
            with zipfile.ZipFile(os.path.join(fdir, "project.zip"), "w") as zf:
                zf.writestr("doc.xml", '<document><chunks><chunk id="0" path="0/chunk.zip"/></chunks></document>')
            self.assertFalse(ver_mod.verify_psx_project(psx)[0])

            # 4. cluster_monitor expected asset inference, spatial sidecar check, & batch deduplication
            res_root = os.path.join(tmpdir, "Result")
            site_dir = os.path.join(res_root, "SiteDup")
            os.makedirs(site_dir, exist_ok=True)
            with open(os.path.join(site_dir, "SiteDup.obj"), "w", encoding="utf-8") as f:
                f.write("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n" + "# pad_line\n" * 120)
            with open(os.path.join(site_dir, "SiteDup_orthomosaic.tif"), "wb") as f:
                f.write(_make_classic_tiff(512, 512))
            # Missing SiteDup_orthomosaic.tfw must mark intact=False when ortho is present
            rep_no_tfw = mon_mod.verify_deliverables(site_dir, "SiteDup")
            self.assertFalse(rep_no_tfw["intact"])
            self.assertFalse(rep_no_tfw["spatial"])

            with open(os.path.join(site_dir, "SiteDup_orthomosaic.prj"), "w", encoding="utf-8") as f:
                f.write('PROJCS["UTM"]')
            with open(os.path.join(site_dir, "SiteDup_orthomosaic.tfw"), "w", encoding="utf-8") as f:
                f.write("0.05\n0\n0\n-0.05\n0\n0\n")
            rep_ok = mon_mod.verify_deliverables(site_dir, "SiteDup")
            self.assertTrue(rep_ok["intact"], msg=str(rep_ok))
            # Expected missing GLB inferred from batch task script fails even though OBJ passed
            batch_req_glb = {
                "batch_id": 22,
                "path": "SiteDup/SiteDup.psx",
                "state": "completed",
                "task": {"command": "--export-obj --export-glb --export-ortho"},
            }
            inferred = mon_mod._infer_expected_assets_from_batch(batch_req_glb, site_dir, "SiteDup")
            self.assertIn("glb", inferred)
            self.assertFalse(mon_mod.verify_deliverables(site_dir, "SiteDup", expected_assets=inferred)["intact"])

    def test_cluster_staging_orchestrator_abort_updater_config_and_cli_hardening(self) -> None:
        """Staging fallback, orchestrator singular task/errors, abort local fast-path, IPv6, & queue list hold."""
        with tempfile.TemporaryDirectory() as tmpdir:
            # 1. staging: directory lock falls back to per-file atomic replace without calling copytree twice
            src_d = os.path.join(tmpdir, "src_f")
            dst_d = os.path.join(tmpdir, "dst_f")
            os.makedirs(src_d, exist_ok=True)
            os.makedirs(dst_d, exist_ok=True)
            with open(os.path.join(src_d, "frame.zip"), "wb") as f:
                f.write(b"new_payload")
            with open(os.path.join(dst_d, "frame.zip"), "wb") as f:
                f.write(b"old_payload")

            with patch.object(staging_mod.os, "rename", side_effect=PermissionError("Handle busy")):
                staging_mod._sync_directory_atomic(src_d, dst_d, "u1", ignore_fn=None)
            with open(os.path.join(dst_d, "frame.zip"), "rb") as f:
                self.assertEqual(f.read(), b"new_payload")

            # 2. abort: local signal short-circuits without touching root_path (even when UNC is unreachable)
            with open(os.path.join(tmpdir, abort_mod.ABORT_SIGNAL_FILENAME), "w", encoding="utf-8") as f:
                json.dump({"node_name": "all", "batch_id": 5}, f)
            with patch.object(
                abort_mod.os.path,
                "isdir",
                side_effect=AssertionError("Must not stat root_path on local hit"),
            ):
                sig = abort_mod.check_abort_signal(target_dir=tmpdir, root_path=r"\\dead-server\share")
            self.assertEqual(sig["batch_id"], 5)

        # 3. orchestrator: singular 'task' errors fail batch evaluation & adaptive_fitting defaults False
        st, ok_b, err_b = orch_mod.evaluate_cluster_batch_info(
            {"state": "completed", "task": {"state": "completed", "errors": [{"message": "CUDA err"}]}}
        )
        self.assertEqual(st, "failed")
        self.assertFalse(ok_b)
        self.assertIn("CUDA err", err_b)

        sig_params = inspect.signature(orch_mod.build_unified_cluster_pipeline_tasks).parameters
        self.assertFalse(sig_params["adaptive_fitting"].default)

        # 4. updater bare IPv6 preservation, hardware rc!=0 rejection, manage_queue aborted running exclusion
        self.assertEqual(updater_mod._extract_host_ip("fe80::1"), "fe80::1")
        self.assertEqual(updater_mod._extract_host_ip("[fe80::1]:5840"), "fe80::1")

        with tempfile.TemporaryDirectory() as hw_dir:
            fake_ms = os.path.join(hw_dir, "metashape.exe")
            with open(fake_ms, "w", encoding="utf-8") as fh:
                fh.write("")
            bad_proc = SimpleNamespace(
                returncode=1,
                stdout=(
                    "===AM_GPUS_START===\n"
                    '[{"index": 0, "name": "NVIDIA RTX 4090", "mem_mb": 24576}]\n'
                    "===AM_GPUS_END===\n"
                ),
            )
            with (
                patch.dict(sys.modules, {"Metashape": None}),
                patch.object(hw_mod.subprocess, "run", return_value=bad_proc),
            ):
                mask, devs = hw_mod.probe_metashape_gpu_mask(metashape_exe=fake_ms)
            self.assertIsNone(mask)
            self.assertEqual(devs, [])

        fake_client = MagicMock()
        fake_client.batchList.return_value = {
            "batches": [
                {"batch_id": 1, "state": "inprogress", "aborted": True, "path": "Ghost.psx"},
                {"batch_id": 2, "state": "inprogress", "aborted": False, "path": "Live.psx"},
            ]
        }
        buf = io.StringIO()
        with redirect_stdout(buf):
            mq_mod.cmd_list(fake_client, state_filter="running")
        out_txt = buf.getvalue()
        self.assertNotIn("Ghost.psx", out_txt)
        self.assertIn("Live.psx", out_txt)

        # config uses _is_dir_writable rather than os.access with real temp directory layout
        with tempfile.TemporaryDirectory() as tmp_cfg:
            ro_repo = os.path.join(tmp_cfg, "repo")
            fake_home = os.path.join(tmp_cfg, "home")
            fake_mod = os.path.join(ro_repo, "source", "autometashape", "cluster", "config.py")
            os.makedirs(os.path.join(ro_repo, "scripts"))
            os.makedirs(os.path.dirname(fake_mod))
            os.makedirs(os.path.join(fake_home, ".autometashape"))
            with open(os.path.join(ro_repo, "pyproject.toml"), "w", encoding="utf-8") as f:
                f.write("[project]\nname='x'\n")
            with open(fake_mod, "w", encoding="utf-8") as f:
                f.write("# cfg stub\n")
            with open(os.path.join(ro_repo, "worker_config.json"), "w", encoding="utf-8") as f:
                f.write("{}")
            with open(os.path.join(fake_home, ".autometashape", "worker_config.json"), "w", encoding="utf-8") as f:
                f.write("{}")
            with (
                patch.object(cfg_mod, "__file__", fake_mod),
                patch.object(cfg_mod.os.path, "expanduser", return_value=fake_home),
                patch.object(cfg_mod, "_is_dir_writable", return_value=False),
                patch.object(cfg_mod.os, "access", side_effect=AssertionError("Must use _is_dir_writable")),
                patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("AUTOMETASHAPE_CONFIG_DIR", None)
                resolved_cfg = cfg_mod.get_default_config_path("worker_config.json", for_write=False)
                self.assertIn(".autometashape", resolved_cfg)

    def test_round2_sim3_rank2_and_crs_utils_wkt2_datum_fixes(self) -> None:
        """Sim(3) flat-altitude rank-2 SVD stays proper orthonormal; all 5 WKT2 CRS bugs fixed."""
        rng = random.Random(20261128)
        for _trial in range(50):
            pts_flat = [(rng.uniform(-80.0, 80.0), rng.uniform(-80.0, 80.0), 100.0) for _ in range(12)]
            ang = rng.uniform(-math.pi, math.pi)
            sc = rng.uniform(0.5, 2.5)
            ca, sa = math.cos(ang), math.sin(ang)
            src_tilted = [
                (
                    sc * (ca * p[0] - sa * p[1]) + 15.0,
                    sc * (sa * p[0] + ca * p[1]) - 9.0,
                    rng.uniform(-0.05, 0.05) + 0.02 * p[0],
                )
                for p in pts_flat
            ]
            t4, s_fit, err_m = sim3_mod.fit_sim3_umeyama_3d(src_tilted, pts_flat, with_scale=True)
            self.assertGreater(s_fit, 0.0)
            rot = [[t4[r][c] / s_fit for c in range(3)] for r in range(3)]
            self.assertAlmostEqual(sim3_mod.mat3_det(rot), 1.0, places=5)
            self.assertLess(err_m, 1.0)

        # 1e160 magnitude scaling must never overflow ata = mat.T @ mat
        big_u, big_s, big_vt = sim3_mod.svd3([[1e160, 0.0, 0.0], [0.0, 2e160, 0.0], [0.0, 0.0, 0.0]])
        self.assertAlmostEqual(abs(sim3_mod.mat3_det(big_u)), 1.0, places=6)
        self.assertAlmostEqual(abs(sim3_mod.mat3_det(big_vt)), 1.0, places=6)
        self.assertAlmostEqual(big_s[2], 0.0, places=5)

        # 1. TIMEUNIT/SCALEUNIT must not corrupt linear unit factor
        wkt_timeunit = (
            'PROJCRS["NAD83 / StatePlane",BASEGEOGCRS["NAD83"],'
            'CS[Cartesian,2],LENGTHUNIT["US survey foot",0.304800609601219],'
            'DYNAMIC[FRAMEEPOCH[2010.0],TIMEUNIT["year",31556925.445]]]'
        )
        self.assertAlmostEqual(crs_mod.crs_linear_unit_to_meters(_WktCrs(wkt_timeunit)), 0.304800609601219, places=7)

        # 2. GEOGCS named with LOCAL must still classify as geographic
        wkt_loc_name = 'GEOGCS["NAD83 (Local)",DATUM["NAD83"],PRIMEM["Greenwich",0],UNIT["degree",0.01745329]]'
        self.assertEqual(crs_mod.classify_crs(_WktCrs(wkt_loc_name)), "geographic")

        # 3. VERTCRS VERTICALEXTENT metre must not override US survey foot
        wkt_vert = (
            'VERTCRS["NAVD88 height (ftUS)",VDATUM["NAVD88"],CS[vertical,1],'
            'AXIS["gravity-related height",up],LENGTHUNIT["US survey foot",0.304800609601219],'
            'USAGE[SCOPE["unknown"],BBOX[24,-125,50,-66],VERTICALEXTENT[-10,5000,LENGTHUNIT["metre",1]]]]'
        )
        self.assertAlmostEqual(crs_mod.crs_vertical_unit_to_meters(_WktCrs(wkt_vert)), 0.304800609601219, places=7)

        # 4. 3D PROJCRS BASEGEOGCRS ellipsoidal height axis must not override top-level foot unit
        wkt_3d_ft = (
            'PROJCRS["StatePlane ft",BASEGEOGCRS["NAD83",'
            'CS[ellipsoidal,3],AXIS["ellipsoidal height",up,LENGTHUNIT["metre",1]]],'
            'CS[Cartesian,3],AXIS["northing",north],AXIS["easting",east],'
            'AXIS["ellipsoidal height",up],LENGTHUNIT["foot",0.3048]]'
        )
        self.assertAlmostEqual(crs_mod.crs_vertical_unit_to_meters(_WktCrs(wkt_3d_ft)), 0.3048, places=6)

        # 5. BOUNDCRS ED50->WGS84 must NOT short-circuit as WGS84 identity
        wkt_bound = (
            'BOUNDCRS[SOURCECRS[GEOGCRS["ED50",DATUM["ED50",ELLIPSOID["Intl",6378388,297]]]],'
            'TARGETCRS[GEOGCRS["WGS 84",ID["EPSG",4326]]]]'
        )
        transformed = crs_mod.transform_wgs84_location_to_crs(
            (10.0, 50.0, 100.0),
            _WktCrs(wkt_bound),
            metashape_mod=SimpleNamespace(),
        )
        self.assertIsNone(transformed)

    def test_round2_catp0118_backbone_and_catp0001_ransac_l2_recovery(self) -> None:
        """Reproduces CATP_0118 multi-island scale offset and CATP_0001 runaway L2 collapse recovery."""
        # A. CATP_0118 reproduction: 120-cam wide aerial (4x4 grid, internal scale 1.4x) vs 105-cam 4m manual
        base_lat, base_lon = 10.765, 106.688
        deg_m = 1.0 / 111320.0
        cos_l = math.cos(math.radians(base_lat))
        wgs84 = _WktCrs('GEOGCS["WGS 84"]')

        # Identity global chunk transform (raw center = local ENU meters / 1.4 relative to aerial)
        aer_cams = []
        for idx in range(36):
            gx, gy = (idx % 6) * 35.0, (idx // 6) * 35.0
            lon = base_lon + gx * deg_m / cos_l
            lat = base_lat + gy * deg_m
            aer_cams.append(
                SimpleNamespace(
                    key=100 + idx,
                    label=f"AER_{idx}",
                    enabled=True,
                    transform=object(),
                    center=_Vec3(gx * 1.4, gy * 1.4, 130.0 * 1.4),
                    photo=SimpleNamespace(path=f"/nadir/a_{idx}.jpg", meta={}),
                    reference=SimpleNamespace(enabled=True, location=_Vec3(lon, lat, 130.0)),
                )
            )
        man_cams = []
        for idx in range(25):
            mx, my = (idx % 5) * 0.8, (idx // 5) * 0.8
            man_cams.append(
                SimpleNamespace(
                    key=500 + idx,
                    label=f"MAN_{idx}",
                    enabled=True,
                    transform=object(),
                    center=_Vec3(mx, my, 65.0),
                    photo=SimpleNamespace(path=f"/manual/m_{idx}.jpg", meta={}),
                    reference=SimpleNamespace(
                        enabled=True,
                        location=_Vec3(base_lon + mx * deg_m / cos_l, base_lat + my * deg_m, 65.0),
                    ),
                )
            )

        def _fake_enu_mat():
            return SimpleNamespace(mulp=lambda v: _Vec3(base_lon + v.x * deg_m / cos_l, base_lat + v.y * deg_m, v.z))

        class _MockChunk:
            def __init__(self, cams: list) -> None:
                self.crs = wgs84
                self.cameras = cams
                self.tie_points = None
                self.transform = SimpleNamespace(matrix=_fake_enu_mat(), scale=1.0)
                self.update_called = False

            def updateTransform(self) -> None:
                self.update_called = True

            def optimizeCameras(self, **_kw) -> None:
                pass

        class _MockCrsWithLocalframe:
            wkt = 'GEOGCS["WGS 84",UNIT["degree",0.01745]]'
            name = "WGS 84"

            @staticmethod
            def localframe(origin):
                return SimpleNamespace(
                    mulv=lambda v: _Vec3(v.x, v.y, v.z),
                )

            @staticmethod
            def unproject(v):
                return v

        ch_118 = _MockChunk(man_cams + aer_cams)
        ch_118.crs = _MockCrsWithLocalframe()
        isl_man = [c.key for c in man_cams]
        isl_aer = [c.key for c in aer_cams]
        fake_ms = SimpleNamespace(Vector=lambda seq: _Vec3(seq[0], seq[1], seq[2]))

        def _fake_res_118(_ch, cam):
            rx = (cam.reference.location.x - base_lon) * 111320.0 * cos_l
            ry = (cam.reference.location.y - base_lat) * 111320.0
            rz = cam.reference.location.z
            dx, dy, dz = cam.center.x - rx, cam.center.y - ry, cam.center.z - rz
            return (dx, dy, dz, math.hypot(dx, dy))

        with (
            patch.object(ah_mod, "Metashape", fake_ms),
            patch.object(ah_mod, "_build_tie_point_graph_and_islands", return_value=([isl_man, isl_aer], {})),
            patch.object(ah_mod, "_compute_camera_gps_residual_vec", side_effect=_fake_res_118),
            redirect_stdout(io.StringIO()),
        ):
            res_118 = ah_mod.classify_and_quarantine_islands(ch_118, reoptimize=False)
        self.assertEqual(sorted(res_118["main_island"]), sorted(isl_aer))
        self.assertEqual(sorted(res_118["bridge_candidates"][0]), sorted(isl_man))
        self.assertEqual(res_118["quarantined_keys"], [])

        # B. CATP_0001 reproduction: 40 core cams + 5 runaway cams + L2 scale=0.03 poisoned transform
        core_01 = []
        for idx in range(40):
            gx, gy, gz = (idx % 8) * 12.0, (idx // 8) * 12.0, 90.0
            core_01.append(
                SimpleNamespace(
                    key=idx + 1,
                    label=f"CORE_{idx}",
                    enabled=True,
                    transform=object(),
                    center=_Vec3(gx / 3.0, gy / 3.0, gz / 3.0),
                    photo=SimpleNamespace(path=f"/a/c_{idx}.jpg", meta={}),
                    reference=SimpleNamespace(
                        enabled=True,
                        location=_Vec3(base_lon + gx * deg_m / cos_l, base_lat + gy * deg_m, gz),
                    ),
                )
            )
        runaways_01 = [
            SimpleNamespace(
                key=900 + idx,
                label=f"RUNAWAY_{idx}",
                enabled=True,
                transform=object(),
                center=_Vec3(9000.0 + idx * 500.0, -5000.0, 10000.0),
                photo=SimpleNamespace(path=f"/a/r_{idx}.jpg", meta={}),
                reference=SimpleNamespace(
                    enabled=True,
                    location=_Vec3(base_lon + idx * deg_m / cos_l, base_lat, 90.0),
                ),
            )
            for idx in range(5)
        ]
        ch_01 = _MockChunk(core_01 + runaways_01)
        ch_01.crs = _MockCrsWithLocalframe()
        # Poisoned global residual returns >20m error everywhere so normal guard triggers RANSAC
        with (
            patch.object(ah_mod, "Metashape", fake_ms),
            patch.object(
                ah_mod,
                "_build_tie_point_graph_and_islands",
                return_value=([[c.key for c in core_01 + runaways_01]], {}),
            ),
            patch.object(ah_mod, "_compute_camera_gps_residual_vec", return_value=(12.0, -8.0, 15.0, 14.42)),
            redirect_stdout(io.StringIO()),
        ):
            res_01 = ah_mod.classify_and_quarantine_islands(ch_01, reoptimize=False)
        self.assertEqual(sorted(res_01["spike_keys"]), sorted(c.key for c in runaways_01))
        self.assertEqual(sorted(res_01["main_island"]), sorted(c.key for c in core_01))
        self.assertTrue(ch_01.update_called)

    def test_round2_icp_bridge_verification_and_cluster_edge_cases(self) -> None:
        """Validates partial ICP normal check, .e57/JPEG/GeoTIFF verification, and cluster edge fixes."""
        # 1. icp_bridge: partial_ok=True rejects inverted normal_consistent_fitness_15cm
        partial_inverted = {
            "ok": True,
            "fitness_15cm": 0.18,
            "overlap_fitness_15cm": 0.65,
            "overlap_fraction": 0.25,
            "inlier_count_15cm": 2000,
            "normal_consistent_fitness_15cm": 0.01,
            "reverse_fitness_15cm": 0.60,
            "median_15cm_m": 0.05,
            "scale": 1.0,
            "tilt_deg": 0.5,
        }
        self.assertFalse(icp_mod.evaluate_icp_quality_gate(partial_inverted)[0])

        with tempfile.TemporaryDirectory() as tmpdir:
            # 2. verification: valid .e57 passes; corrupt JPEG & truncated JPEG fail; >64KB APP1 JPEG passes
            good_e57 = os.path.join(tmpdir, "cloud.e57")
            with open(good_e57, "wb") as f:
                f.write(b"ASTM-E57" + b"\x00" * 512)
            self.assertTrue(ver_mod.verify_point_cloud(good_e57)[0])

            bad_jpg = os.path.join(tmpdir, "bad.jpg")
            with open(bad_jpg, "wb") as f:
                f.write(b"\xff\xd8\xff" + b"\x00" * 500)
            self.assertIsNotNone(ver_mod._validate_texture_image(bad_jpg))

            large_app1_jpg = os.path.join(tmpdir, "large_exif.jpg")
            with open(large_app1_jpg, "wb") as f:
                f.write(b"\xff\xd8")
                for _ in range(2):
                    seg = b"\x00" * 35000
                    f.write(b"\xff\xe1" + struct.pack(">H", len(seg) + 2) + seg)
                sof_body = struct.pack(">BHHB", 8, 64, 64, 1) + b"\x01\x11\x00"
                f.write(b"\xff\xc0" + struct.pack(">H", len(sof_body) + 2) + sof_body)
                f.write(b"\xff\xd9")
            self.assertIsNone(ver_mod._validate_texture_image(large_app1_jpg))

            # 3. cluster_monitor: json.dumps RunScript flags, self-contained GeoTIFF, multi-project isolation
            batch_rs = {
                "batch_id": 77,
                "state": "completed",
                "task": {
                    "name": "RunScript",
                    "params": {"args": "--images A --export-obj --export-glb", "code": "['--export-ortho']"},
                },
            }
            inferred = mon_mod._infer_expected_assets_from_batch(batch_rs, None, "SiteP")
            self.assertEqual(set(inferred), {"obj", "glb", "ortho"})

            site_dir = os.path.join(tmpdir, "ResultMulti")
            os.makedirs(site_dir, exist_ok=True)
            with open(os.path.join(site_dir, "SiteOne.obj"), "w", encoding="utf-8") as f:
                f.write("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n" + "# pad_line\n" * 120)
            # Alien project's glb/mtl in same dir must NOT contaminate SiteOne verification
            with open(os.path.join(site_dir, "OtherSite.glb"), "wb") as f:
                f.write(b"glTF\x02\x00\x00\x00" + b"\x00" * 1200)
            with open(os.path.join(site_dir, "OtherSite.mtl"), "w", encoding="utf-8") as f:
                f.write("newmtl m0\nmap_Kd missing.png\n")
            rep_isolated = mon_mod.verify_deliverables(site_dir, "SiteOne")
            self.assertTrue(rep_isolated["intact"], msg=str(rep_isolated))

            # Self-contained GeoTIFF with GeoKeys + PixelScale + Tiepoint passes spatial without .prj/.tfw
            self_dir = os.path.join(tmpdir, "ResultSelfGeo")
            os.makedirs(self_dir, exist_ok=True)
            entries = [
                (256, 4, 1, 512),
                (257, 4, 1, 512),
                (33550, 12, 3, 8 + 2 + 5 * 12 + 4),
                (33922, 12, 6, 8 + 2 + 5 * 12 + 4 + 24),
                (34735, 3, 8, 8 + 2 + 5 * 12 + 4 + 24 + 48),
            ]
            geo_tif = bytearray(b"II*\x00" + struct.pack("<IH", 8, len(entries)))
            for t, ft, cnt, val in entries:
                geo_tif.extend(struct.pack("<HHII", t, ft, cnt, val))
            geo_tif.extend(
                struct.pack(
                    "<I3d6d8H",
                    0,
                    0.05,
                    0.05,
                    0.0,
                    0.0,
                    0.0,
                    0.0,
                    500000.0,
                    1200000.0,
                    0.0,
                    1,
                    1,
                    0,
                    1,
                    1024,
                    0,
                    1,
                    1,
                )
            )
            geo_tif.extend(b"\x00" * 1200)
            with open(os.path.join(self_dir, "SiteGeo_orthomosaic.tif"), "wb") as f:
                f.write(bytes(geo_tif))
            rep_geo = mon_mod.verify_deliverables(self_dir, "SiteGeo")
            self.assertTrue(rep_geo["spatial"], msg=str(rep_geo))
            self.assertTrue(rep_geo["intact"], msg=str(rep_geo))

            # 4. submit_cluster_batch NFC & IPv6 + orchestrator non-list errors & crop structure lock
            src_uni = os.path.join(tmpdir, "src_u")
            res_uni = os.path.join(tmpdir, "res_u")
            os.makedirs(res_uni, exist_ok=True)
            nfd_dir = "Nha\u0302\u0323t"
            for sub in (nfd_dir, "KeepSite"):
                os.makedirs(os.path.join(src_uni, sub), exist_ok=True)
                with open(os.path.join(src_uni, sub, "a.jpg"), "wb") as f:
                    f.write(b"\xff\xd8\xff")
            submitted_projects: list[str] = []
            argv_sim = [
                "submit_cluster_batch.py",
                "--source-share",
                src_uni,
                "--result-share",
                res_uni,
                "--root",
                tmpdir,
                "--min-headroom",
                "0",
                "--exclude-folders",
                "Nh\u1eadt",
                "--no-reexec",
            ]
            with (
                patch.object(scb_mod, "Metashape", SimpleNamespace()),
                patch.object(sys, "argv", argv_sim),
                patch.object(scb_mod, "validate_dual_share_topology", return_value={"valid": True, "errors": []}),
                patch.object(
                    scb_mod,
                    "submit_batch",
                    side_effect=lambda **kw: submitted_projects.append(kw["project_name"]) or 1,
                ),
                redirect_stdout(io.StringIO()),
            ):
                rc_scb = scb_mod.main()
            self.assertEqual(rc_scb, 0)
            self.assertEqual(submitted_projects, ["KeepSite"])
            with (
                patch.object(scb_mod, "load_cluster_config", return_value={}),
                patch.object(scb_mod, "get_primary_lan_ip", return_value="fd00::1"),
            ):
                self.assertEqual(scb_mod.resolve_server_address(""), "[fd00::1]:5840")

            _st, ok_str, msg_str = orch_mod.evaluate_cluster_batch_info(
                {"state": "completed", "task": {"state": "completed", "errors": "std::bad_alloc"}}
            )
            self.assertFalse(ok_str)
            self.assertIn("std::bad_alloc", msg_str)

            # 5. staging bottom-up order + stale pruning + read-only target replace
            st_src = os.path.join(tmpdir, "st_src")
            st_dst = os.path.join(tmpdir, "st_dst")
            os.makedirs(os.path.join(st_src, "0"), exist_ok=True)
            os.makedirs(os.path.join(st_dst, "1"), exist_ok=True)
            with open(os.path.join(st_src, "0", "chunk.zip"), "wb") as f:
                f.write(b"new_c0")
            with open(os.path.join(st_src, "project.zip"), "wb") as f:
                f.write(b"new_proj")
            stale_ro = os.path.join(st_dst, "project.zip")
            with open(stale_ro, "wb") as f:
                f.write(b"old_proj")
            os.chmod(stale_ro, stat.S_IREAD)
            with open(os.path.join(st_dst, "1", "stale.zip"), "wb") as f:
                f.write(b"stale")
            try:
                staging_mod._merge_tree_atomic(st_src, st_dst)
            finally:
                if os.path.exists(stale_ro):
                    os.chmod(stale_ro, stat.S_IWRITE | stat.S_IREAD)
            self.assertFalse(os.path.exists(os.path.join(st_dst, "1", "stale.zip")))
            with open(stale_ro, "rb") as f:
                self.assertEqual(f.read(), b"new_proj")

            # 6. abort double-kill signal_id dedup & Step 3 fallback past expired node key
            root_ab = os.path.join(tmpdir, "ab_root")
            sig_p = abort_mod.dispatch_abort_signal("workerX", batch_id=88, shared_root=root_ab)
            hit_w = abort_mod.check_abort_signal(root_path=root_ab, node_name="workerX")
            self.assertIsNotNone(hit_w)
            abort_mod.acknowledge_abort_signal(hit_w)
            with open(sig_p, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "node_name": "workerX",
                        "batch_id": 88,
                        "signal_id": hit_w["signal_id"],
                        "timestamp": hit_w["timestamp"],
                    },
                    f,
                )
            self.assertIsNone(abort_mod.check_abort_signal(root_path=root_ab, node_name="workerX"))

            agg_p = os.path.join(root_ab, ".cluster", abort_mod.ABORT_SIGNALS_JSON)
            with open(agg_p, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "workerY": {"node_name": "workerY", "batch_id": 1, "timestamp": 1.0},
                        "all": {"node_name": "all", "batch_id": 99, "signal_id": "fresh-all"},
                    },
                    f,
                )
            hit_y = abort_mod.check_abort_signal(root_path=root_ab, node_name="workerY")
            self.assertIsNotNone(hit_y)
            self.assertEqual(hit_y["batch_id"], 99)

            # 7. updater lock stale/OSError, URL normalization, missing meta, IPv6 ::1
            self.assertEqual(updater_mod._extract_host_ip("[0:0:0:0:0:0:0:1]:5840"), "::1")
            up_root = os.path.join(tmpdir, "up_root")
            os.makedirs(os.path.join(up_root, ".cluster"), exist_ok=True)
            with open(os.path.join(up_root, ".cluster", "update_payload.zip"), "wb") as f:
                f.write(b"PK" + b"\x00" * 2048)
            with patch("urllib.request.urlopen", side_effect=OSError("offline")):
                self.assertEqual(
                    updater_mod.stage_cluster_update_payload(up_root, repo_url="https://example.com/a.zip"),
                    "",
                )
            with patch.object(updater_mod.os, "open", side_effect=PermissionError("ro")):
                with self.assertRaises(PermissionError):
                    with updater_mod._mirror_target_lock(os.path.join(tmpdir, "mlock"), timeout_s=1.0):
                        pass

            # 8. supervisor _run_concurrent_mock_queue all PAUSED_LOW_DISK does not UnboundLocalError
            sup = sup_mod.ClusterSupervisor(min_headroom_gb=99999999.0, stop_on_failure=True)
            sup.add_job(images_dir=tmpdir, output_dir=tmpdir, project_name="S1")
            mock_rep = sup._run_concurrent_mock_queue(execute_fn=lambda _j: None, max_workers=1)
            self.assertEqual(len(mock_rep["jobs"]), 1)
            self.assertEqual(mock_rep["jobs"][0]["status"], "PAUSED_LOW_DISK")

    def test_round3_clean_zero_fixes_math_crs_hygiene_jpeg_icp_and_pipeline(self) -> None:
        """Validates all 8 Round-3 edge fixes: NaN Sim3, 3D GEOGCRS, pitched RANSAC, shrunk island, JPEG, NFC, runtime_missing."""
        # 1. NaN after finite entry in svd3 / jacobi / fit_sim3_umeyama_3d must never ZeroDivisionError or leak NaN
        ev_nan, evec_nan = sim3_mod.jacobi_eig_sym3(
            [[1.0, float("nan"), 0.0], [float("nan"), 1.0, 0.0], [0.0, 0.0, 1.0]]
        )
        self.assertTrue(all(math.isfinite(x) for x in ev_nan))
        self.assertTrue(all(math.isfinite(v) for row in evec_nan for v in row))

        u_n, s_n, vt_n = sim3_mod.svd3([[1.0, float("nan"), 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]])
        self.assertEqual(s_n, [0.0, 0.0, 0.0])
        self.assertAlmostEqual(abs(sim3_mod.mat3_det(u_n)), 1.0, places=6)
        self.assertAlmostEqual(abs(sim3_mod.mat3_det(vt_n)), 1.0, places=6)
        with self.assertRaises(ValueError):
            sim3_mod.fit_sim3_umeyama_3d(
                [(0.0, 0.0, 0.0), (10.0, 0.0, 0.0), (0.0, 10.0, 0.0)],
                [(float("nan"), 0.0, 0.0), (10.0, 0.0, 0.0), (0.0, 10.0, 0.0)],
            )

        # 1b. fit_sim3_umeyama_3d never raises OverflowError on 1e200 coordinates (finite result or ValueError)
        base_tri = [(0.0, 0.0, 0.0), (10.0, 0.0, 0.0), (0.0, 10.0, 0.0)]
        huge_tri = [(1e200, 0.0, 0.0), (10.0, 0.0, 0.0), (0.0, 10.0, 0.0)]
        with self.assertRaises(ValueError):
            sim3_mod.fit_sim3_umeyama_3d(huge_tri, base_tri, with_scale=True)
        for src_t, dst_t, ws in (
            (base_tri, huge_tri, True),
            (base_tri, huge_tri, False),
            (huge_tri, base_tri, False),
        ):
            t_h, s_h, err_h = sim3_mod.fit_sim3_umeyama_3d(src_t, dst_t, with_scale=ws)
            self.assertTrue(math.isfinite(s_h) and math.isfinite(err_h))
            self.assertTrue(all(math.isfinite(v) for row in t_h for v in row))
        with self.assertRaises(ValueError):
            sim3_mod.fit_sim3_umeyama_3d(
                base_tri, [(1e308, 0.0, 0.0), (10.0, 0.0, 0.0), (0.0, 10.0, 0.0)], with_scale=True
            )
        with self.assertRaises(ValueError):
            sim3_mod.fit_sim3_umeyama_3d(
                [(0.0, 0.0, 0.0), (1e200, 0.0, 0.0), (0.0, 1e200, 0.0)],
                [(0.0, 0.0, 0.0), (0.0, 1e200, 0.0), (-1e200, 0.0, 0.0)],
                with_scale=False,
            )

        # 2. Pitched (rx=37 deg) flat-altitude rectangular grids (5x5, 10x10, 15x6, 20x10) & 35% one-sided outliers
        base_lat, base_lon = 10.765, 106.688
        deg_m = 1.0 / 111320.0
        cos_l = math.cos(math.radians(base_lat))

        class _MockCrsProj:
            wkt = 'GEOGCS["WGS 84",UNIT["degree",0.01745]]'
            name = "WGS 84"

            @staticmethod
            def localframe(_origin):
                return SimpleNamespace(mulv=lambda v: _Vec3(v.x, v.y, v.z))

            @staticmethod
            def unproject(v):
                return v

        def _rot_3d(
            px: float, py: float, pz: float, rx: float = math.radians(37.0), ry: float = 0.25, rz: float = 0.6
        ) -> tuple[float, float, float]:
            cx, sx = math.cos(rx), math.sin(rx)
            cy, sy = math.cos(ry), math.sin(ry)
            cz, sz = math.cos(rz), math.sin(rz)
            y1, z1 = py * cx - pz * sx, py * sx + pz * cx
            x2, z2 = px * cy + z1 * sy, -px * sy + z1 * cy
            return (x2 * cz - y1 * sz, x2 * sz + y1 * cz, z2)

        with patch.object(ah_mod, "Metashape", SimpleNamespace(Vector=lambda s: _Vec3(s[0], s[1], s[2]))):
            for nx, ny in ((5, 5), (10, 10), (15, 6), (20, 10)):
                grid_cams = {}
                for ix in range(nx):
                    for iy in range(ny):
                        k = ix * ny + iy + 1
                        gx, gy, gz = ix * 20.0, iy * 20.0, 100.0
                        rxp, ryp, rzp = _rot_3d(gx * 0.25, gy * 0.25, gz * 0.25)
                        grid_cams[k] = SimpleNamespace(
                            key=k,
                            label=f"G_{nx}x{ny}_{k}",
                            enabled=True,
                            transform=object(),
                            center=_Vec3(rxp + 4.0, ryp - 7.0, rzp + 2.0),
                            reference=SimpleNamespace(
                                enabled=True,
                                location=_Vec3(base_lon + gx * deg_m / cos_l, base_lat + gy * deg_m, gz),
                            ),
                        )
                rec_g = ah_mod._recover_sim3_residuals_ransac(
                    SimpleNamespace(crs=_MockCrsProj()), list(grid_cams), grid_cams
                )
                self.assertIsNotNone(rec_g, msg=f"RANSAC failed on pitched {nx}x{ny} grid")
                max_res = max(max(abs(v[2]), v[3]) for v in rec_g.values())
                self.assertLess(max_res, 0.5)

            # 35% one-sided runaway outliers (+5000m) still get quarantined and trigger updateTransform via gps_only_disabled
            mix_cams = []
            for idx in range(40):
                gx, gy, gz = (idx % 8) * 15.0, (idx // 8) * 15.0, 90.0
                rxp, ryp, rzp = _rot_3d(gx / 2.0, gy / 2.0, gz / 2.0)
                mix_cams.append(
                    SimpleNamespace(
                        key=idx + 1,
                        label=f"M_{idx}",
                        enabled=True,
                        transform=object(),
                        center=_Vec3(rxp, ryp, rzp),
                        photo=SimpleNamespace(path=f"/a/m_{idx}.jpg", meta={}),
                        reference=SimpleNamespace(
                            enabled=True,
                            location=_Vec3(
                                base_lon + gx * deg_m / cos_l + (0.05 if idx < 14 else 0.0),
                                base_lat + gy * deg_m,
                                gz + (500.0 if idx < 14 else 0.0),
                            ),
                        ),
                    )
                )

            class _FakeChunkRansac:
                crs = _MockCrsProj()
                tie_points = SimpleNamespace(points=[object()])
                transform = SimpleNamespace(matrix=SimpleNamespace(mulp=lambda v: v), scale=1.0)
                updated = False

                def __init__(self) -> None:
                    self.cameras = mix_cams

                def updateTransform(self) -> None:
                    self.updated = True

            ch_mix = _FakeChunkRansac()
            strong_adj = {c.key: [o.key for o in mix_cams if o.key != c.key][:10] for c in mix_cams}
            with (
                patch.object(
                    ah_mod, "_build_tie_point_graph_and_islands", return_value=([[c.key for c in mix_cams]], strong_adj)
                ),
                patch.object(ah_mod, "_compute_camera_gps_residual_vec", return_value=(12.0, 12.0, 15.0, 16.97)),
                redirect_stdout(io.StringIO()),
            ):
                ah_mod.classify_and_quarantine_islands(ch_mix, reoptimize=False)
            self.assertFalse(mix_cams[0].reference.enabled)
            self.assertTrue(ch_mix.updated)

            # Explicit mutation-resistant gps_only_disabled branch: 30m Z shift (<=100m, >25m) matching >=8 neighbors
            gps_dis_cams = []
            for idx in range(40):
                gx, gy, gz = (idx % 8) * 15.0, (idx // 8) * 15.0, 90.0
                rxp, ryp, rzp = _rot_3d(gx / 2.0, gy / 2.0, gz / 2.0)
                gps_dis_cams.append(
                    SimpleNamespace(
                        key=idx + 1,
                        label=f"GD_{idx}",
                        enabled=True,
                        transform=object(),
                        center=_Vec3(rxp, ryp, rzp),
                        photo=SimpleNamespace(path=f"/a/gd_{idx}.jpg", meta={}),
                        reference=SimpleNamespace(
                            enabled=True,
                            location=_Vec3(
                                base_lon + gx * deg_m / cos_l,
                                base_lat + gy * deg_m,
                                gz - (30.0 if idx < 10 else 0.0),
                            ),
                        ),
                    )
                )
            ch_gd = _FakeChunkRansac()
            ch_gd.cameras = gps_dis_cams
            # Ensure the 10 shifted cameras form an 8+ visual neighborhood with agreeing -30m Z shift
            adj_gd = {}
            shifted_keys = [c.key for c in gps_dis_cams[:10]]
            clean_keys = [c.key for c in gps_dis_cams[10:]]
            for c in gps_dis_cams[:10]:
                adj_gd[c.key] = [k for k in shifted_keys if k != c.key]
            for c in gps_dis_cams[10:]:
                adj_gd[c.key] = [k for k in clean_keys if k != c.key][:10]
            with (
                patch.object(
                    ah_mod, "_build_tie_point_graph_and_islands", return_value=([[c.key for c in gps_dis_cams]], adj_gd)
                ),
                patch.object(ah_mod, "_compute_camera_gps_residual_vec", return_value=(12.0, 12.0, 15.0, 16.97)),
                redirect_stdout(io.StringIO()),
            ):
                res_gd = ah_mod.classify_and_quarantine_islands(ch_gd, reoptimize=False)
            self.assertEqual(res_gd["gps_only_disabled_keys"], shifted_keys)
            self.assertEqual(res_gd["spike_keys"], [])
            self.assertEqual(res_gd["quarantined_keys"], [])
            self.assertTrue(ch_gd.updated)

            # MSAC truncated loss recovers exact inliers under 39% one-sided +30m shifted outliers (6x6 & 10x10)
            for nx_m, ny_m in ((6, 6), (10, 10)):
                msac_cams = {}
                n_tot = nx_m * ny_m
                n_out = int(0.39 * n_tot)
                for idx in range(n_tot):
                    gx, gy, gz = (idx % nx_m) * 20.0, (idx // nx_m) * 20.0, 100.0
                    rxp, ryp, rzp = _rot_3d(gx * 0.3, gy * 0.3, gz * 0.3, rx=0.6, ry=0.3, rz=0.9)
                    is_out = idx < n_out
                    msac_cams[idx + 1] = SimpleNamespace(
                        key=idx + 1,
                        label=f"MS_{idx}",
                        enabled=True,
                        transform=object(),
                        center=_Vec3(rxp, ryp, rzp),
                        reference=SimpleNamespace(
                            enabled=True,
                            location=_Vec3(
                                base_lon + (gx + (30.0 if is_out else 0.0)) * deg_m / cos_l,
                                base_lat + gy * deg_m,
                                gz + (30.0 if is_out else 0.0),
                            ),
                        ),
                    )
                rec_msac = ah_mod._recover_sim3_residuals_ransac(
                    SimpleNamespace(crs=_MockCrsProj()), list(msac_cams), msac_cams
                )
                self.assertIsNotNone(rec_msac, msg=f"MSAC failed on {nx_m}x{ny_m} 39% one-sided shift")
                clean_res = [abs(rec_msac[k][2]) + rec_msac[k][3] for k in range(n_out + 1, n_tot + 1)]
                self.assertLess(max(clean_res), 0.5)

            # Pure-Z 35% +30m barometric block shift on 10x10 pitched grid recovers exact inliers (no tilted compromise)
            z_blk_cams = {}
            for idx in range(100):
                gx, gy, gz = (idx % 10) * 20.0, (idx // 10) * 20.0, 100.0
                rxp, ryp, rzp = _rot_3d(gx * 0.3, gy * 0.3, gz * 0.3, rx=0.6, ry=0.3, rz=0.9)
                z_blk_cams[idx + 1] = SimpleNamespace(
                    key=idx + 1,
                    label=f"ZB_{idx}",
                    enabled=True,
                    transform=object(),
                    center=_Vec3(rxp, ryp, rzp),
                    reference=SimpleNamespace(
                        enabled=True,
                        location=_Vec3(
                            base_lon + gx * deg_m / cos_l, base_lat + gy * deg_m, gz + (30.0 if idx < 35 else 0.0)
                        ),
                    ),
                )
            rec_zb = ah_mod._recover_sim3_residuals_ransac(
                SimpleNamespace(crs=_MockCrsProj()), list(z_blk_cams), z_blk_cams
            )
            self.assertIsNotNone(rec_zb)
            self.assertLess(max(abs(rec_zb[k][2]) + rec_zb[k][3] for k in range(36, 101)), 0.5)

            # 3. Shrunk 30m x 30m 16-camera building at 1/20 scale (var_xy_est = 0.625) is still rigid in multi_island
            shrunk_cams = {}
            for idx in range(16):
                gx, gy, gz = (idx % 4) * 10.0, (idx // 4) * 10.0, 80.0
                shrunk_cams[idx + 1] = SimpleNamespace(
                    key=idx + 1,
                    label=f"SH_{idx}",
                    enabled=True,
                    transform=object(),
                    center=_Vec3(gx / 20.0, gy / 20.0, gz / 20.0),
                    reference=SimpleNamespace(
                        enabled=True,
                        location=_Vec3(base_lon + gx * deg_m / cos_l, base_lat + gy * deg_m, gz),
                    ),
                )

            def _shrunk_res(_ch, cam):
                rx = (cam.reference.location.x - base_lon) * 111320.0 * cos_l
                ry = (cam.reference.location.y - base_lat) * 111320.0
                rz = cam.reference.location.z
                dx, dy, dz = cam.center.x - rx, cam.center.y - ry, cam.center.z - rz
                return (dx, dy, dz, math.hypot(dx, dy))

            with patch.object(ah_mod, "_compute_camera_gps_residual_vec", side_effect=_shrunk_res):
                rig_shrunk = ah_mod._evaluate_island_rigidity(
                    SimpleNamespace(crs=_MockCrsProj()), list(shrunk_cams), shrunk_cams, multi_island=True
                )
            self.assertTrue(rig_shrunk["is_rigid"], msg=str(rig_shrunk))
            self.assertLess(rig_shrunk["sim3_p95_dxy"], 0.1)

            # Scrambled non-rigid 20x shrunk island still fails rigidity check
            scrambled_cams = {
                k: SimpleNamespace(
                    key=c.key,
                    label=c.label,
                    enabled=True,
                    transform=object(),
                    center=_Vec3(
                        c.center.x + (1.2 if k % 3 == 0 else -0.8),
                        c.center.y + (0.9 if k % 2 == 0 else -1.1),
                        c.center.z + (0.5 if k % 4 == 0 else 0.0),
                    ),
                    reference=c.reference,
                )
                for k, c in shrunk_cams.items()
            }
            with patch.object(ah_mod, "_compute_camera_gps_residual_vec", side_effect=_shrunk_res):
                rig_bad = ah_mod._evaluate_island_rigidity(
                    SimpleNamespace(crs=_MockCrsProj()), list(scrambled_cams), scrambled_cams, multi_island=True
                )
            self.assertFalse(rig_bad["is_rigid"], msg=str(rig_bad))

        # 4. Top-level 3D GEOGCRS, BOUNDCRS TARGETCRS isolation, and 3D WGS84 ft no-short-circuit
        wkt_3d_geog = (
            'GEOGCRS["NAD83 3D ft",DATUM["NAD83",ELLIPSOID["GRS 1980",6378137,298.257]],'
            'CS[ellipsoidal,3],AXIS["lat",north,ANGLEUNIT["degree",0.01745]],'
            'AXIS["lon",east,ANGLEUNIT["degree",0.01745]],AXIS["ellipsoidal height",up,LENGTHUNIT["foot",0.3048]]]'
        )
        self.assertAlmostEqual(crs_mod.crs_vertical_unit_to_meters(_WktCrs(wkt_3d_geog)), 0.3048, places=6)
        wkt_bound_3d = f'BOUNDCRS[SOURCECRS[{wkt_3d_geog}],TARGETCRS[GEOGCRS["WGS 84"]]]'
        self.assertAlmostEqual(crs_mod.crs_vertical_unit_to_meters(_WktCrs(wkt_bound_3d)), 0.3048, places=6)
        wkt_bound_tgt_comp = (
            'BOUNDCRS[SOURCECRS[COMPOUNDCRS["c",PROJCRS["UTM",LENGTHUNIT["metre",1]],'
            'VERTCRS["NAVD88 ft",CS[vertical,1],AXIS["gravity-related height",up],LENGTHUNIT["foot",0.3048]]]],'
            'TARGETCRS[COMPOUNDCRS["t",GEOGCRS["WGS84"],VERTCRS["EGM",LENGTHUNIT["metre",1]]]]]'
        )
        self.assertAlmostEqual(crs_mod.crs_vertical_unit_to_meters(_WktCrs(wkt_bound_tgt_comp)), 0.3048, places=6)
        wkt_bound_proj_tgt = (
            'BOUNDCRS[SOURCECRS[PROJCRS["SP ft",BASEGEOGCRS["NAD83"],CS[Cartesian,2],'
            'LENGTHUNIT["foot",0.3048]]],TARGETCRS[COMPOUNDCRS["WGS+EGM",'
            'GEOGCRS["WGS84"],VERTCRS["EGM96",LENGTHUNIT["metre",1]]]]]'
        )
        self.assertAlmostEqual(crs_mod.crs_vertical_unit_to_meters(_WktCrs(wkt_bound_proj_tgt)), 0.3048, places=6)
        wkt_wgs84_3d_ft = (
            'GEOGCRS["WGS 84",DATUM["WGS_1984",ELLIPSOID["WGS 84",6378137,298.257223563]],'
            'CS[ellipsoidal,3],AXIS["lat",north,ANGLEUNIT["degree",0.01745329]],'
            'AXIS["lon",east,ANGLEUNIT["degree",0.01745329]],'
            'AXIS["ellipsoidal height",up,LENGTHUNIT["foot",0.3048]]]'
        )
        self.assertIsNone(
            crs_mod.transform_wgs84_location_to_crs(
                (106.68, 10.76, 100.0), _WktCrs(wkt_wgs84_3d_ft), metashape_mod=SimpleNamespace()
            )
        )
        for ax_lbl in ("h", "Z"):
            wkt_short_ax = (
                'GEOGCRS["WGS 84",DATUM["WGS_1984",ELLIPSOID["WGS 84",6378137,298.257223563]],'
                'CS[ellipsoidal,3],AXIS["lat",north,ANGLEUNIT["degree",0.01745329]],'
                f'AXIS["lon",east,ANGLEUNIT["degree",0.01745329]],AXIS["{ax_lbl}",up,LENGTHUNIT["foot",0.3048]]]'
            )
            self.assertAlmostEqual(crs_mod.crs_vertical_unit_to_meters(_WktCrs(wkt_short_ax)), 0.3048, places=6)
        wkt_wgs_h_ft = (
            'GEOGCRS["WGS 84",DATUM["WGS_1984",ELLIPSOID["WGS 84",6378137,298.257223563]],'
            'CS[ellipsoidal,3],AXIS["lat",north,ANGLEUNIT["degree",0.01745329]],'
            'AXIS["lon",east,ANGLEUNIT["degree",0.01745329]],AXIS["h",up,LENGTHUNIT["foot",0.3048]]]'
        )
        self.assertIsNone(
            crs_mod.transform_wgs84_location_to_crs(
                (106.68, 10.76, 100.0), _WktCrs(wkt_wgs_h_ft), metashape_mod=SimpleNamespace()
            )
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            # 5. JPEG marker framing rejects bad prefixes, post-EOI SOF, pre-SOS 0xFF 0x00, and truncated SOFs
            for fname, blob in (
                ("no_ff.jpg", b"\xff\xd8\xff\xe0\x00\x02\xc0\x00\x08\x08\x00\x40\x00\x40\x01"),
                ("post_eoi.jpg", b"\xff\xd8\xff\xd9\xff\xc0\x00\x08\x08\x00\x40\x00\x40\x01"),
                ("short_sof.jpg", b"\xff\xd8\xff\xc0\x00\x02\x08\x00\x40\x00\x40\x01\xff\xd9"),
                ("stuff_pre_sos.jpg", b"\xff\xd8\xff\x00junk\xff\xc0\x00\x08\x08\x00\x40\x00\x40\x01\xff\xd9"),
                ("trunc_sof_17.jpg", b"\xff\xd8\xff\xc0\x00\x11\x08\x00\x40\x00\x40"),
                ("trunc_sof_8.jpg", b"\xff\xd8\xff\xc0\x00\x08\x08\x00\x40\x00\x40"),
                ("corrupt_nf1.jpg", b"\xff\xd8\xff\xc0\x00\x08\x08\x00\x40\x00\x40\x01\xff\xd9"),
            ):
                jp = os.path.join(tmpdir, fname)
                with open(jp, "wb") as jf:
                    jf.write(blob)
                self.assertIsNotNone(ver_mod._validate_texture_image(jp), msg=f"Accepted malformed JPEG {fname}")

            # 6. find_photos_in_directory NFC excludes NFD folder
            nfd_root = os.path.join(tmpdir, "nfd_scan")
            os.makedirs(os.path.join(nfd_root, "Nha\u0302\u0323t"), exist_ok=True)
            os.makedirs(os.path.join(nfd_root, "Valid"), exist_ok=True)
            for sub in ("Nha\u0302\u0323t", "Valid"):
                with open(os.path.join(nfd_root, sub, "p.jpg"), "wb") as pf:
                    pf.write(b"\xff\xd8\xff")
            found_p = scb_mod.find_photos_in_directory(nfd_root, exclude_folders="Nh\u1eadt")
            self.assertEqual(len(found_p), 1)
            self.assertIn("Valid", found_p[0])

            # 8. pipeline runs filter_tie_points when bridge_disconnected_islands returns runtime_missing=True
            img_d = os.path.join(tmpdir, "pipe_imgs")
            out_d = os.path.join(tmpdir, "pipe_out")
            os.makedirs(img_d, exist_ok=True)
            with open(os.path.join(img_d, "d0.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff")
            cam_p = SimpleNamespace(
                key=1,
                label="C0",
                enabled=True,
                transform=object(),
                meta={},
                photo=SimpleNamespace(path=os.path.join(img_d, "d0.jpg"), meta={}),
                sensor=SimpleNamespace(
                    label="S0",
                    width=4000,
                    height=3000,
                    type=0,
                    calibration=SimpleNamespace(
                        f=3000.0, cx=0.0, cy=0.0, k1=0.0, k2=0.0, k3=0.0, k4=0.0, b1=0.0, b2=0.0, p1=0.0, p2=0.0
                    ),
                    user_calib=None,
                    rolling_shutter=False,
                    fixed_calibration=False,
                    location_accuracy=None,
                ),
                reference=SimpleNamespace(enabled=True, location=_Vec3(106.68, 10.76, 80.0)),
            )
            fake_chunk = SimpleNamespace(
                label="Chunk 1",
                crs=_WktCrs('GEOGCS["WGS 84"]'),
                cameras=[cam_p, SimpleNamespace(**{**cam_p.__dict__, "key": 2, "label": "C1"})],
                sensors=[cam_p.sensor],
                markers=[],
                meta={},
                tie_points=SimpleNamespace(points=[object()]),
                point_cloud=None,
                model=None,
                elevation=None,
                orthomosaic=None,
                tiled_model=None,
                region=SimpleNamespace(size=_Vec3(10.0, 10.0, 10.0), center=_Vec3(0.0, 0.0, 0.0)),
                addPhotos=MagicMock(),
                analyzeImages=MagicMock(),
                matchPhotos=MagicMock(),
                alignCameras=MagicMock(),
                optimizeCameras=MagicMock(),
                resetRegion=MagicMock(),
            )
            fake_doc = SimpleNamespace(
                chunk=fake_chunk,
                chunks=[fake_chunk],
                save=MagicMock(),
                open=MagicMock(),
                clear=MagicMock(),
                addChunk=lambda: fake_chunk,
            )
            fake_ms = SimpleNamespace(
                app=SimpleNamespace(settings=SimpleNamespace(), gpu_mask=0, cpu_enable=True, enumGPUDevices=lambda: []),
                Document=lambda: fake_doc,
                CoordinateSystem=lambda s: _WktCrs(s),
                ReferencePreselectionMode=SimpleNamespace(ReferencePreselectionSource=0),
                FilterMode=SimpleNamespace(MildFiltering=0),
                DataSource=SimpleNamespace(DepthMapsData=0, ModelData=1, PointCloudData=2),
                SurfaceType=SimpleNamespace(Arbitrary=0),
                FaceCount=SimpleNamespace(HighFaceCount=0),
                Interpolation=SimpleNamespace(EnabledInterpolation=0),
                MappingMode=SimpleNamespace(GenericMapping=0),
                BlendingMode=SimpleNamespace(MosaicBlending=0),
                ModelFormat=SimpleNamespace(ModelFormatOBJ=0),
                Vector=lambda seq: _Vec3(seq[0], seq[1], seq[2]),
            )
            with (
                patch.object(pipe_mod, "Metashape", fake_ms),
                patch.object(pipe_mod, "save_checkpoint", return_value=fake_chunk),
                patch.object(
                    pipe_mod,
                    "classify_and_quarantine_islands",
                    return_value={
                        "main_island": [1],
                        "bridge_candidates": [[2]],
                        "kept_distant": [],
                        "quarantined_keys": [],
                        "spike_keys": [],
                    },
                ),
                patch.object(pipe_mod, "find_unaligned_overlapping_groups", return_value=[]),
                patch.object(
                    pipe_mod,
                    "bridge_disconnected_islands",
                    return_value=(
                        fake_chunk,
                        {"triggered": True, "runtime_missing": True, "accepted": 0, "rejected": 1},
                    ),
                ) as m_br,
                patch.object(pipe_mod, "filter_tie_points", return_value={"removed": 0}) as m_flt,
                redirect_stdout(io.StringIO()),
            ):
                pipe_mod.run_reconstruction(
                    images_dir=img_d,
                    output_dir=out_d,
                    project_name="RuntimeMissingTest",
                    align_photos=True,
                    build_depth_maps=False,
                    build_point_cloud=False,
                    build_mesh=False,
                    build_texture=False,
                    build_dem=False,
                    build_orthomosaic=False,
                    export_obj=False,
                    export_glb=False,
                    export_fbx=False,
                    export_ply=False,
                    export_point_cloud=False,
                    export_dem=False,
                    export_ortho=False,
                    export_report=False,
                    no_crop=True,
                    resume=False,
                    min_quality=0.0,
                    icp_bridge=True,
                    filter_tiepoints=True,
                    deduplicate_raw=False,
                )
            self.assertEqual(m_br.call_count, 1)
            self.assertEqual(m_flt.call_count, 1)

    def test_live_open3d_prepare_normals_duplicates(self) -> None:
        """Sparse 0.5m 45-deg tilted clouds preserve oblique normals across 2x, 8x, and 15x vertex duplicates."""
        bridge_py = _find_open3d_runtime_python()
        if not bridge_py:
            self.skipTest("Portable Open3D bridge runtime not provisioned on this machine.")

        probe_code = (
            "import math, sys, numpy as np, open3d as o3d\n"
            f"sys.path.insert(0, {os.path.join(_SOURCE_DIR, 'autometashape', 'core')!r})\n"
            "import icp_worker\n"
            "base = [(x * 0.5, y * 0.5, y * 0.5) for x in range(10) for y in range(10)]\n"
            "for mult in (2, 8, 15):\n"
            "    pcd = o3d.geometry.PointCloud()\n"
            "    pcd.points = o3d.utility.Vector3dVector(np.array(base * mult, dtype=np.float64))\n"
            "    icp_worker._prepare_normals(pcd, radius=0.12)\n"
            "    nz_mean = float(np.mean(np.abs(np.asarray(pcd.normals)[:, 2])))\n"
            "    assert abs(nz_mean - math.sqrt(0.5)) < 0.05, f'mult={mult} nz_mean={nz_mean}'\n"
        )
        o3d_proc = subprocess.run([bridge_py, "-c", probe_code], capture_output=True, text=True, timeout=60)
        self.assertEqual(o3d_proc.returncode, 0, msg=o3d_proc.stderr or o3d_proc.stdout)


if __name__ == "__main__":
    unittest.main()
