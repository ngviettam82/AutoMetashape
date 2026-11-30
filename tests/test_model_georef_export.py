# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Tests that exported 3D models carry projected world coordinates (CRS + shift) and a georef sidecar."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_TESTS_DIR, ".."))
for _p in (os.path.join(_REPO_ROOT, "scripts"), os.path.join(_REPO_ROOT, "source"), _TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from autometashape.cluster import centralized_stages as cs_mod  # noqa: E402
from autometashape.cluster import orchestrator as orch_mod  # noqa: E402
from autometashape.core import crs_utils  # noqa: E402
from autometashape.ipc.protocol import set_active_status_file  # noqa: E402
from test_centralized_cluster import _build_fake_metashape_for_orchestrator  # noqa: E402

_UTM48_WKT = 'PROJCS["WGS 84 / UTM zone 48N",GEOGCS["WGS 84"],UNIT["metre",1]]'
_GEOG_WKT = 'GEOGCS["WGS 84",DATUM["WGS_1984"],UNIT["degree",0.0174532925199433]]'
_LOCAL_WKT = 'LOCAL_CS["Local Coordinates",UNIT["metre",1]]'


class _FakeCrs:
    def __init__(self, wkt: str, name: str, projected_xy: tuple[float, float] | None = None) -> None:
        self.wkt = wkt
        self.name = name
        self.authority = "EPSG::32648" if "UTM" in wkt else ""
        self._xy = projected_xy

    def project(self, _pt):
        return SimpleNamespace(x=self._xy[0], y=self._xy[1], z=68.0)


class _Matrix:
    def mulp(self, pt):
        return pt


def _fake_ms() -> SimpleNamespace:
    return SimpleNamespace(Vector=lambda xs: list(xs))


class TestBuildModelExportGeoref(unittest.TestCase):
    """build_model_export_georef decides when and how meshes are georeferenced."""

    def test_projected_crs_gets_crs_and_rounded_horizontal_shift_from_region_center(self) -> None:
        crs = _FakeCrs(_UTM48_WKT, "WGS 84 / UTM zone 48N", projected_xy=(684359.15, 1189851.36))
        chunk = SimpleNamespace(transform=SimpleNamespace(matrix=_Matrix()), region=SimpleNamespace(center=[1, 2, 3]))
        georef = crs_utils.build_model_export_georef(chunk, crs, metashape_mod=_fake_ms())
        self.assertIs(georef["crs"], crs)
        self.assertEqual(georef["shift"], [684400.0, 1189900.0, 0.0])

    def test_empty_stub_chunk_uses_fallback_lonlat_for_shift(self) -> None:
        crs = _FakeCrs(_UTM48_WKT, "WGS 84 / UTM zone 48N")
        ms = _fake_ms()
        ms.CoordinateSystem = lambda spec: SimpleNamespace(wkt=_GEOG_WKT, name=spec)
        ms.CoordinateSystem.transform = lambda v, src, dst: SimpleNamespace(x=684359.0, y=1189851.0, z=0.0)
        stub = SimpleNamespace(transform=None, region=None)
        georef = crs_utils.build_model_export_georef(stub, crs, fallback_lonlat=(106.7, 10.8), metashape_mod=ms)
        self.assertEqual(georef["shift"], [684400.0, 1189900.0, 0.0])
        # Without a fallback position there is no shift, but the CRS is still applied
        no_fb = crs_utils.build_model_export_georef(stub, crs, metashape_mod=ms)
        self.assertIs(no_fb["crs"], crs)
        self.assertNotIn("shift", no_fb)

    def test_local_geographic_and_missing_crs_keep_local_coordinates(self) -> None:
        chunk = SimpleNamespace(transform=SimpleNamespace(matrix=_Matrix()), region=SimpleNamespace(center=[0, 0, 0]))
        for crs in (None, _FakeCrs(_LOCAL_WKT, "Local"), _FakeCrs(_GEOG_WKT, "WGS 84", (1.0, 2.0))):
            self.assertEqual(crs_utils.build_model_export_georef(chunk, crs, metashape_mod=_fake_ms()), {})


class TestModelGeorefSidecar(unittest.TestCase):
    """The sidecar documents CRS and shift so GIS/web tools can place the mesh."""

    def test_sidecar_json_and_prj_record_crs_and_shift(self) -> None:
        crs = _FakeCrs(_UTM48_WKT, "WGS 84 / UTM zone 48N")
        georef = {"crs": crs, "shift": [684400.0, 1189900.0, 0.0]}
        with tempfile.TemporaryDirectory() as td:
            written = crs_utils.write_model_georef_sidecar(td, "SiteA", georef)
            self.assertEqual(
                sorted(os.path.basename(p) for p in written), ["SiteA_model.prj", "SiteA_model_georef.json"]
            )
            with open(os.path.join(td, "SiteA_model_georef.json"), encoding="utf-8") as fh:
                data = json.load(fh)
            with open(os.path.join(td, "SiteA_model.prj"), encoding="utf-8") as fh:
                prj = fh.read()
        self.assertEqual(data["shift"], [684400.0, 1189900.0, 0.0])
        self.assertEqual(data["crs_authority"], "EPSG::32648")
        self.assertEqual(data["vertex_to_world"], "world_xyz = model_xyz + shift")
        self.assertEqual(prj, _UTM48_WKT)

    def test_sidecar_skipped_when_no_georef(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(crs_utils.write_model_georef_sidecar(td, "SiteA", {}), [])
            self.assertEqual(os.listdir(td), [])


class TestCentralizedModelGeoref(unittest.TestCase):
    """Centralized task chains export meshes in UTM and finalize the georef sidecar on a worker."""

    def _fake_ms_with_geodesy(self) -> SimpleNamespace:
        fake_ms = _build_fake_metashape_for_orchestrator()
        fake_ms.Vector = lambda xs: list(xs)
        fake_ms.CoordinateSystem.transform = lambda v, src, dst: SimpleNamespace(x=684359.0, y=1189851.0, z=0.0)
        return fake_ms

    def test_export_model_tasks_get_crs_and_shift_but_raster_exports_do_not(self) -> None:
        fake_ms = self._fake_ms_with_geodesy()
        stub = SimpleNamespace(key=0, crs=None, cameras=[])
        info: dict[str, object] = {}
        with tempfile.TemporaryDirectory() as td, patch.object(orch_mod, "Metashape", fake_ms):
            tasks, stages = orch_mod.build_unified_cluster_pipeline_tasks(
                chunk=stub,
                output_dir=td,
                project_name="SiteA",
                align_photos=False,
                build_depth_maps=False,
                build_mesh=True,
                build_texture=False,
                build_orthomosaic=True,
                export_obj=True,
                export_glb=True,
                export_ortho=True,
                fallback_utm_epsg=32648,
                fallback_lonlat=(106.7, 10.8),
                georef_out=info,
            )
        models = [t for t, (name, _k, _d) in zip(tasks, stages) if name == "ExportModel"]
        rasters = [t for t, (name, _k, _d) in zip(tasks, stages) if name == "ExportRaster"]
        self.assertEqual(len(models), 2)
        for t in models:
            self.assertIn("UTM zone 48N", t.crs.name)
            self.assertEqual(t.shift, [684400.0, 1189900.0, 0.0])
        self.assertTrue(rasters)
        self.assertFalse(any(hasattr(t, "shift") for t in rasters))
        self.assertEqual(info["shift"], [684400.0, 1189900.0, 0.0])
        self.assertIn("UTM zone 48N", info["crs_wkt"])

    def test_empty_stub_with_placeholder_local_crs_is_georeferenced_from_survey_fallback(self) -> None:
        """A real empty stub reports 'Local Coordinates'; the survey UTM fallback must still apply."""
        fake_ms = self._fake_ms_with_geodesy()
        stub = SimpleNamespace(
            key=0,
            crs=SimpleNamespace(wkt=_LOCAL_WKT, name="Local Coordinates (m)"),
            cameras=[],
            transform=SimpleNamespace(matrix=_Matrix()),
            region=SimpleNamespace(center=[0.0, 0.0, 0.0]),
        )
        info: dict[str, object] = {}
        with tempfile.TemporaryDirectory() as td, patch.object(orch_mod, "Metashape", fake_ms):
            tasks, stages = orch_mod.build_unified_cluster_pipeline_tasks(
                chunk=stub,
                output_dir=td,
                project_name="SiteA",
                align_photos=False,
                build_depth_maps=False,
                build_mesh=True,
                build_texture=False,
                build_orthomosaic=True,
                export_obj=True,
                fallback_utm_epsg=32648,
                fallback_lonlat=(106.7, 10.8),
                georef_out=info,
            )
        ortho = next(t for t, (name, _k, _d) in zip(tasks, stages) if name == "BuildOrthomosaic")
        obj_task = next(t for t, (name, _k, _d) in zip(tasks, stages) if name == "ExportModel")
        self.assertIn("UTM zone 48N", ortho.projection.crs.name)
        self.assertIn("UTM zone 48N", obj_task.crs.name)
        # shift comes from the survey position, not the stub's meaningless identity transform
        self.assertEqual(obj_task.shift, [684400.0, 1189900.0, 0.0])

    def test_local_chunk_leaves_export_model_tasks_untouched(self) -> None:
        fake_ms = self._fake_ms_with_geodesy()
        local_chunk = SimpleNamespace(key=0, crs=SimpleNamespace(wkt=_LOCAL_WKT, name="Local"), cameras=[])
        info: dict[str, object] = {}
        with tempfile.TemporaryDirectory() as td, patch.object(orch_mod, "Metashape", fake_ms):
            tasks, stages = orch_mod.build_unified_cluster_pipeline_tasks(
                chunk=local_chunk,
                output_dir=td,
                project_name="Indoor",
                align_photos=False,
                build_depth_maps=False,
                build_mesh=True,
                build_texture=False,
                export_obj=True,
                georef_out=info,
            )
        obj_task = next(t for t, (name, _k, _d) in zip(tasks, stages) if name == "ExportModel")
        self.assertFalse(hasattr(obj_task, "crs"))
        self.assertEqual(info, {})

    def test_finalize_stage_writes_georef_sidecar_next_to_deliverables(self) -> None:
        georef_info = {
            "crs_name": "WGS 84 / UTM zone 48N",
            "crs_authority": "EPSG::32648",
            "crs_wkt": _UTM48_WKT,
            "shift": [684400.0, 1189900.0, 0.0],
        }
        with tempfile.TemporaryDirectory() as td:
            out_dir = os.path.join(td, "Result", "SiteA")
            os.makedirs(out_dir)
            fake_ms = SimpleNamespace(app=SimpleNamespace(settings=SimpleNamespace(network_path=td)))
            try:
                with patch.object(cs_mod, "Metashape", fake_ms):
                    res = cs_mod.run_centralized_finalize_stage(
                        status_file=os.path.join(out_dir, "_autometashape_status.json"),
                        rel_status="Result/SiteA/_autometashape_status.json",
                        network_path=td,
                        output_dir=out_dir,
                        rel_output="Result/SiteA",
                        project_name="SiteA",
                        model_georef=georef_info,
                    )
            finally:
                set_active_status_file(None)
            self.assertEqual(
                sorted(os.path.basename(p) for p in res["georef_files"]),
                ["SiteA_model.prj", "SiteA_model_georef.json"],
            )
            self.assertTrue(os.path.isfile(os.path.join(out_dir, "SiteA_model_georef.json")))


if __name__ == "__main__":
    unittest.main()
