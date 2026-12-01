# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Automated deliverable quality and integrity verification gate.

Validates that reconstructed 3D meshes (OBJ+MTL, GLB), raster elevation models (DEM),
true orthomosaics (GeoTIFF), dense point clouds (LAZ/LAS/PLY), and engineering calibration
reports (PDF) are non-empty, mathematically valid, structurally uncorrupted, and production-ready.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import struct
import sys
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from typing import Any, Dict, List, Optional, Tuple

_GENERIC_ASSET_STEMS = frozenset(
    {
        "model",
        "building_reconstruction",
        "orthomosaic",
        "ortho",
        "dem",
        "dsm",
        "elevation",
        "point_cloud",
        "points",
        "report",
        "quality_report",
    }
)

_MTL_MAP_OPT_ARITY = {
    "-blendu": 1,
    "-blendv": 1,
    "-cc": 1,
    "-clamp": 1,
    "-mm": 2,
    "-o": 3,
    "-s": 3,
    "-t": 3,
    "-texres": 1,
    "-bm": 1,
    "-imfchan": 1,
}


def _extract_mtl_map_kd_filename(line: str) -> str:
    """Parse texture filename from an MTL ``map_Kd`` directive, skipping known optional flags."""
    stripped = line.strip()
    if not stripped.startswith("map_Kd"):
        return ""
    rest = stripped[6:]
    if not rest or not rest[0].isspace():
        return ""
    matches = list(re.finditer(r"\S+", rest))
    i = 0
    while i < len(matches):
        opt = matches[i].group(0).lower()
        if opt not in _MTL_MAP_OPT_ARITY:
            break
        arity = _MTL_MAP_OPT_ARITY[opt]
        i += 1
        skipped = 0
        while i < len(matches) and skipped < arity and matches[i].group(0).lower() not in _MTL_MAP_OPT_ARITY:
            tok = matches[i].group(0)
            if opt in ("-o", "-s", "-t") and skipped >= 1:
                try:
                    float(tok)
                except ValueError:
                    break
            i += 1
            skipped += 1
    return rest[matches[i].start() :].strip() if i < len(matches) else ""


def _validate_texture_image(tex_path: str) -> Optional[str]:
    """Validate linked texture image file header and non-zero pixel dimensions."""
    ext = os.path.splitext(tex_path)[1].lower()
    try:
        with open(tex_path, "rb") as tf:
            head = tf.read(32)
    except Exception as exc:
        return f"Failed to read referenced texture '{tex_path}': {exc}"

    if ext == ".png" or head.startswith(b"\x89PNG\r\n\x1a\n"):
        if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
            return f"Referenced PNG texture has invalid header/IHDR: {tex_path}"
        w, h = struct.unpack(">II", head[16:24])
        if w <= 0 or h <= 0:
            return f"Referenced PNG texture has zero dimensions ({w}x{h}): {tex_path}"
        return None

    if ext in (".tif", ".tiff") or head[:4] in (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"):
        hdr = inspect_geotiff_header(tex_path)
        if not hdr.get("valid"):
            return f"Referenced TIFF texture has invalid IFD0 ({hdr.get('error', 'unknown')}): {tex_path}"
        if int(hdr.get("width") or 0) <= 0 or int(hdr.get("height") or 0) <= 0:
            return f"Referenced TIFF texture has zero dimensions: {tex_path}"
        return None

    if ext in (".jpg", ".jpeg") or head[:3] == b"\xff\xd8\xff":
        if head[:3] != b"\xff\xd8\xff":
            return f"Referenced JPEG texture has invalid SOI header: {tex_path}"
        try:
            with open(tex_path, "rb") as jf:
                jf.seek(2)
                found_sof = False
                for _ in range(512):
                    b = jf.read(1)
                    if b != b"\xff":
                        break
                    while b == b"\xff":
                        b = jf.read(1)
                    if not b:
                        break
                    marker = b[0]
                    if marker in (0x00, 0xD9, 0xDA):
                        break
                    if marker in (0xD8, 0x01) or (0xD0 <= marker <= 0xD7):
                        continue
                    len_bytes = jf.read(2)
                    if len(len_bytes) < 2:
                        break
                    seg_len = struct.unpack(">H", len_bytes)[0]
                    if seg_len < 2:
                        return f"Referenced JPEG texture has corrupt marker segment: {tex_path}"
                    if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                        if seg_len < 8:
                            return f"Referenced JPEG texture has corrupt SOF marker length ({seg_len}): {tex_path}"
                        sof_body = jf.read(seg_len - 2)
                        if len(sof_body) < seg_len - 2 or len(sof_body) < 6:
                            return f"Referenced JPEG texture has truncated SOF frame header: {tex_path}"
                        h, w = struct.unpack(">HH", sof_body[1:5])
                        nf = sof_body[5]
                        if w <= 0 or h <= 0:
                            return f"Referenced JPEG texture has zero dimensions ({w}x{h}): {tex_path}"
                        if nf < 1 or seg_len < 8 + 3 * nf:
                            return (
                                f"Referenced JPEG texture has corrupt SOF component table "
                                f"(nf={nf}, len={seg_len}): {tex_path}"
                            )
                        found_sof = True
                        break
                    jf.seek(seg_len - 2, os.SEEK_CUR)
            if not found_sof:
                return f"Referenced JPEG texture missing valid SOF image frame header: {tex_path}"
        except Exception as exc:
            return f"Failed to parse referenced JPEG texture '{tex_path}': {exc}"
        return None

    return f"Referenced texture has unrecognized image format/header: {tex_path}"


def verify_obj_model(obj_path: str, min_size_bytes: int = 1000) -> Tuple[bool, List[str]]:
    """Validates Wavefront OBJ model integrity, vertex/face definitions, and MTL texture linking.

    Uses O(1) header+tail seek reads on large OBJ files (100-500 MB) to verify ``mtllib``,
    ``v `` vertices, and ``f `` polygons in milliseconds over SMB without streaming millions of lines.
    """
    errors: List[str] = []
    if not os.path.isfile(obj_path):
        return False, [f"OBJ file not found: {obj_path}"]

    size = os.path.getsize(obj_path)
    if size < min_size_bytes:
        return False, [f"OBJ file size ({size} bytes) is below minimum threshold ({min_size_bytes} bytes)"]

    has_vertex = False
    has_face = False
    mtl_filenames: List[str] = []
    base_dir = os.path.dirname(os.path.abspath(obj_path))

    def _scan_text_block(text: str) -> None:
        nonlocal has_vertex, has_face
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("v "):
                has_vertex = True
            elif stripped.startswith("f "):
                has_face = True
            elif stripped.startswith("mtllib "):
                parts = stripped.split(None, 1)
                if len(parts) > 1:
                    mtl = parts[1].strip()
                    if mtl not in mtl_filenames:
                        mtl_filenames.append(mtl)

    try:
        window = 65536
        with open(obj_path, "rb") as bf:
            head_bytes = bf.read(window)
            head_text = head_bytes.decode("utf-8", errors="ignore")
            if size > window and "\n" in head_text:
                head_text = head_text.rsplit("\n", 1)[0]
            _scan_text_block(head_text)
            if size > window and (not has_face or not has_vertex):
                bf.seek(max(0, size - window))
                tail_bytes = bf.read(window)
                tail_text = tail_bytes.decode("utf-8", errors="ignore")
                if "\n" in tail_text:
                    tail_text = tail_text.split("\n", 1)[1]
                _scan_text_block(tail_text)

        # Full fallback scan only if head+tail did not contain both vertex and face lines
        if not (has_vertex and has_face) and size > 2 * window:
            with open(obj_path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    if stripped.startswith("v "):
                        has_vertex = True
                    elif stripped.startswith("f "):
                        has_face = True
                    elif stripped.startswith("mtllib "):
                        parts = stripped.split(None, 1)
                        if len(parts) > 1 and parts[1].strip() not in mtl_filenames:
                            mtl_filenames.append(parts[1].strip())
                    if has_vertex and has_face:
                        break
    except Exception as exc:
        return False, [f"Failed to read OBJ file: {exc}"]

    if not has_vertex:
        errors.append("OBJ file contains no vertex ('v ') definitions.")
    if not has_face:
        errors.append("OBJ file contains no face ('f ') polygon definitions.")

    # Validate Material & Texture Links
    base_real = os.path.realpath(base_dir)
    for mtl_name in mtl_filenames:
        mtl_parts = [p for p in mtl_name.replace("\\", "/").split("/") if p]
        mtl_path = os.path.join(base_dir, *mtl_parts) if mtl_parts else ""
        try:
            mtl_ok = bool(mtl_path) and os.path.commonpath([base_real, os.path.realpath(mtl_path)]) == base_real
        except ValueError:
            mtl_ok = False
        if not mtl_ok or not os.path.isfile(mtl_path):
            errors.append(f"Linked MTL material library does not exist or escapes base dir: {mtl_path or mtl_name}")
            continue

        mtl_dir = os.path.dirname(mtl_path)
        try:
            with open(mtl_path, "r", encoding="utf-8", errors="ignore") as mf:
                for mline in mf:
                    tex_file = _extract_mtl_map_kd_filename(mline)
                    if tex_file:
                        tex_parts = [p for p in tex_file.replace("\\", "/").split("/") if p]
                        tex_path = os.path.join(mtl_dir, *tex_parts) if tex_parts else ""
                        if tex_parts and not os.path.isfile(tex_path) and mtl_dir != base_dir:
                            alt_path = os.path.join(base_dir, *tex_parts)
                            if os.path.isfile(alt_path):
                                tex_path = alt_path
                        try:
                            tex_in_base = (
                                bool(tex_path)
                                and os.path.commonpath([base_real, os.path.realpath(tex_path)]) == base_real
                            )
                        except ValueError:
                            tex_in_base = False
                        if not tex_in_base or not os.path.isfile(tex_path):
                            errors.append(f"MTL references missing texture atlas file: {tex_path or tex_file}")
                        elif os.path.getsize(tex_path) < 1000:
                            errors.append(f"Referenced texture file is undersized/empty: {tex_path}")
                        else:
                            tex_err = _validate_texture_image(tex_path)
                            if tex_err:
                                errors.append(tex_err)
        except Exception as m_exc:
            errors.append(f"Failed to parse linked MTL material file '{mtl_path}': {m_exc}")

    return len(errors) == 0, errors


def verify_glb_model(glb_path: str, min_size_bytes: int = 1000) -> Tuple[bool, List[str]]:
    """Validates Binary glTF (.glb) container structure, binary header magic, JSON chunk, and declared byte length."""
    if not os.path.isfile(glb_path):
        return False, [f"GLB file not found: {glb_path}"]

    size = os.path.getsize(glb_path)
    if size < min_size_bytes:
        return False, [f"GLB file size ({size} bytes) is below minimum threshold ({min_size_bytes} bytes)"]

    try:
        with open(glb_path, "rb") as f:
            hdr = f.read(12)
            if len(hdr) < 12 or hdr[:4] != b"glTF":
                return False, [f"Invalid GLB magic header: expected b'glTF', got {hdr[:4]!r}"]
            glb_version, declared_len = struct.unpack("<II", hdr[4:12])
            if glb_version != 2:
                return False, [f"Unsupported/invalid GLB version: expected 2, got {glb_version}"]
            if declared_len < 20 or declared_len != size:
                return False, [
                    f"Truncated/corrupted GLB container: header declares {declared_len} bytes, file is {size} bytes"
                ]
            hdr0 = f.read(8)
            if len(hdr0) < 8:
                return False, ["Truncated GLB JSON chunk header"]
            chunk_len, chunk_type = struct.unpack("<I4s", hdr0)
            if chunk_len <= 0 or chunk_type != b"JSON" or 20 + chunk_len > declared_len:
                return False, [f"Invalid/truncated GLB JSON chunk header: type={chunk_type!r}, len={chunk_len}"]
            json_raw = f.read(min(chunk_len, 16 * 1024 * 1024))
            if len(json_raw) < chunk_len:
                return False, [f"Truncated GLB JSON chunk payload ({len(json_raw)} < {chunk_len})"]
            try:
                gltf_obj = json.loads(json_raw.decode("utf-8"))
            except Exception as j_exc:
                return False, [f"Corrupt GLB JSON chunk payload: {j_exc}"]
            if not isinstance(gltf_obj, dict) or "asset" not in gltf_obj:
                return False, ["GLB JSON chunk missing required 'asset' object"]
    except Exception as exc:
        return False, [f"Failed to read GLB binary header: {exc}"]

    return True, []


_TIFF_TYPE_SIZES: Dict[int, int] = {
    1: 1,
    2: 1,
    3: 2,
    4: 4,
    5: 8,
    6: 1,
    7: 1,
    8: 2,
    9: 4,
    10: 8,
    11: 4,
    12: 8,
    13: 4,
    16: 8,
    17: 8,
    18: 8,
}


def _read_tiff_tag_numbers(
    fh: Any,
    endian: str,
    bigtiff: bool,
    field_type: int,
    count: int,
    raw_vo: bytes,
    file_size: int,
) -> List[float]:
    """Decode numeric values from a Classic TIFF or BigTIFF IFD0 entry with bounds checking."""
    elem_sz = _TIFF_TYPE_SIZES.get(field_type, 0)
    if elem_sz <= 0 or count <= 0 or count > 4096:
        return []
    total_bytes = elem_sz * count
    inline_limit = 8 if bigtiff else 4
    if total_bytes <= inline_limit:
        payload = raw_vo[:total_bytes]
    else:
        offset = struct.unpack(endian + ("Q" if bigtiff else "I"), raw_vo)[0]
        min_off = 16 if bigtiff else 8
        if offset < min_off or offset + total_bytes > file_size:
            return []
        fh.seek(offset)
        payload = fh.read(total_bytes)
        if len(payload) < total_bytes:
            return []

    fmt_map = {
        1: "B",
        3: "H",
        4: "I",
        6: "b",
        8: "h",
        9: "i",
        11: "f",
        12: "d",
        13: "I",
        16: "Q",
        17: "q",
        18: "Q",
    }
    if field_type in fmt_map:
        return [float(v) for v in struct.unpack(endian + fmt_map[field_type] * count, payload)]
    if field_type in (5, 10):
        part_fmt = "I" if field_type == 5 else "i"
        vals = struct.unpack(endian + (part_fmt * (2 * count)), payload)
        out: List[float] = []
        for idx in range(0, 2 * count, 2):
            num, den = vals[idx], vals[idx + 1]
            out.append(float(num) / float(den) if den else 0.0)
        return out
    return []


def inspect_geotiff_header(tif_path: str) -> Dict[str, Any]:
    """Inspect Classic TIFF / BigTIFF IFD0 tags (dimensions, pixel scale, GeoKey geographic model)."""
    info: Dict[str, Any] = {
        "valid": False,
        "error": "",
        "width": 0,
        "height": 0,
        "pixel_scale": None,
        "is_geographic_crs": False,
        "is_bigtiff": False,
        "has_geotiff_spatial": False,
    }
    try:
        file_size = os.path.getsize(tif_path)
    except OSError as exc:
        info["error"] = f"Failed to stat TIFF file: {exc}"
        return info

    try:
        with open(tif_path, "rb") as f:
            hdr8 = f.read(8)
            if len(hdr8) < 8:
                info["error"] = f"Truncated TIFF header ({len(hdr8)} bytes)"
                return info
            magic = hdr8[:4]
            if magic in (b"II*\x00", b"MM\x00*"):
                endian = "<" if magic.startswith(b"II") else ">"
                bigtiff = False
                ifd_offset = struct.unpack(endian + "I", hdr8[4:8])[0]
            elif magic in (b"II+\x00", b"MM\x00+"):
                endian = "<" if magic.startswith(b"II") else ">"
                bigtiff = True
                off_size, zero = struct.unpack(endian + "HH", hdr8[4:8])
                if off_size != 8 or zero != 0:
                    info["error"] = f"Invalid BigTIFF header offset_size={off_size}, zero={zero}"
                    return info
                ext_off = f.read(8)
                if len(ext_off) < 8:
                    info["error"] = "Truncated BigTIFF IFD0 offset"
                    return info
                ifd_offset = struct.unpack(endian + "Q", ext_off)[0]
            else:
                info["error"] = f"Invalid TIFF header magic: {magic!r}"
                return info

            info["is_bigtiff"] = bigtiff
            min_hdr_len = 16 if bigtiff else 8
            cnt_bytes = 8 if bigtiff else 2
            if ifd_offset < min_hdr_len or ifd_offset + cnt_bytes > file_size:
                info["error"] = f"Invalid/out-of-bounds TIFF IFD0 offset ({ifd_offset} vs size {file_size})"
                return info

            f.seek(ifd_offset)
            num_entries = struct.unpack(endian + ("Q" if bigtiff else "H"), f.read(cnt_bytes))[0]
            if num_entries <= 0 or num_entries > 4096:
                info["error"] = f"Invalid TIFF IFD0 entry count: {num_entries}"
                return info

            entry_sz = 20 if bigtiff else 12
            if ifd_offset + cnt_bytes + num_entries * entry_sz > file_size:
                info["error"] = "Truncated TIFF IFD0 directory table"
                return info

            has_34735 = False
            has_33550 = False
            has_33922 = False
            has_34264 = False
            ifd_raw = f.read(num_entries * entry_sz)
            for idx in range(num_entries):
                off = idx * entry_sz
                if bigtiff:
                    tag, field_type, count = struct.unpack(endian + "HHQ", ifd_raw[off : off + 12])
                    raw_vo = ifd_raw[off + 12 : off + 20]
                else:
                    tag, field_type, count = struct.unpack(endian + "HHI", ifd_raw[off : off + 8])
                    raw_vo = ifd_raw[off + 8 : off + 12]

                if tag == 34735 and count > 0:
                    has_34735 = True
                elif tag == 33550 and count > 0:
                    has_33550 = True
                elif tag == 33922 and count > 0:
                    has_33922 = True
                elif tag == 34264 and count > 0:
                    has_34264 = True

                if tag not in (256, 257, 33550, 34735):
                    continue
                vals = _read_tiff_tag_numbers(f, endian, bigtiff, field_type, count, raw_vo, file_size)
                if not vals:
                    continue
                if tag == 256:
                    info["width"] = int(vals[0])
                elif tag == 257:
                    info["height"] = int(vals[0])
                elif tag == 33550 and len(vals) >= 2:
                    sx = abs(float(vals[0]))
                    sy = abs(float(vals[1]))
                    sz = abs(float(vals[2])) if len(vals) >= 3 else 0.0
                    if math.isfinite(sx) and math.isfinite(sy) and math.isfinite(sz):
                        info["pixel_scale"] = (sx, sy, sz)
                elif tag == 34735 and len(vals) >= 8:
                    nkeys = int(vals[3])
                    max_k = min(nkeys, (len(vals) - 4) // 4)
                    for kidx in range(max_k):
                        base = 4 + 4 * kidx
                        key_id = int(vals[base])
                        tiff_tag_loc = int(vals[base + 1])
                        val_off = int(vals[base + 3])
                        if key_id == 1024 and tiff_tag_loc == 0 and val_off == 2:
                            info["is_geographic_crs"] = True

            if info["width"] <= 0 or info["height"] <= 0:
                info["error"] = (
                    f"TIFF IFD0 missing positive dimensions (width={info['width']}, height={info['height']})"
                )
                return info

            info["has_geotiff_spatial"] = bool(has_34735 and ((has_33550 and has_33922) or has_34264))
            info["valid"] = True
            return info
    except Exception as exc:
        info["error"] = f"Failed to inspect TIFF IFD0 header: {exc}"
        return info


def verify_geotiff(
    tif_path: str,
    min_size_bytes: int = 1000,
    min_width: int = 1,
    min_height: int = 1,
    min_pixels: int = 1,
    check_degree_scale: bool = False,
    require_spatial: bool = False,
) -> Tuple[bool, List[str]]:
    """Validates GeoTIFF (DEM, Orthomosaic) raster integrity, TIFF IFD0 geometry, and CRS pixel scale."""
    if not os.path.isfile(tif_path):
        return False, [f"GeoTIFF file not found: {tif_path}"]

    size = os.path.getsize(tif_path)
    if size < min_size_bytes:
        return False, [f"GeoTIFF file size ({size} bytes) is below minimum threshold ({min_size_bytes} bytes)"]

    hdr = inspect_geotiff_header(tif_path)
    if not hdr["valid"]:
        return False, [hdr["error"] or f"Invalid GeoTIFF header: {tif_path}"]

    width = int(hdr["width"])
    height = int(hdr["height"])
    if width < min_width or height < min_height or (width * height) < min_pixels:
        return False, [
            f"GeoTIFF dimensions ({width}x{height}) below minimum ({min_width}x{min_height}, {min_pixels} px): "
            f"{tif_path}"
        ]

    if require_spatial and not hdr.get("has_geotiff_spatial"):
        return False, [f"GeoTIFF lacks embedded GeoTIFF spatial tags (ModelPixelScale/Tiepoint/GeoKey): {tif_path}"]

    if check_degree_scale and hdr.get("is_geographic_crs") and hdr.get("pixel_scale"):
        sx, sy, _ = hdr["pixel_scale"]
        if sx >= 0.01 or sy >= 0.01:
            return False, [f"GeoTIFF geographic CRS has invalid degree pixel scale ({sx}, {sy} deg/px): {tif_path}"]

    return True, []


def verify_point_cloud(cloud_path: str, min_size_bytes: int = 256) -> Tuple[bool, List[str]]:
    """Validates Dense Point Cloud (LAZ, LAS, PLY) structure and header magic."""
    if not os.path.isfile(cloud_path):
        return False, [f"Point cloud file not found: {cloud_path}"]

    size = os.path.getsize(cloud_path)
    if size < min_size_bytes:
        return False, [f"Point cloud size ({size} bytes) is below minimum threshold ({min_size_bytes} bytes)"]

    ext = os.path.splitext(cloud_path)[1].lower()
    try:
        with open(cloud_path, "rb") as f:
            header = f.read(375)
            if ext in (".las", ".laz"):
                if header[:4] != b"LASF":
                    return False, [f"Invalid LAS/LAZ magic header: expected b'LASF', got {header[:4]!r}"]
                if len(header) < 227:
                    return False, [f"Truncated LAS/LAZ public header block ({len(header)} bytes < 227)"]
                ver_maj, ver_min = struct.unpack("<BB", header[24:26])
                hdr_size = struct.unpack("<H", header[94:96])[0]
                if hdr_size < 227 or hdr_size > size:
                    return False, [f"Invalid LAS/LAZ header size ({hdr_size} vs file size {size})"]
                legacy_pts = struct.unpack("<I", header[107:111])[0]
                ext_pts = 0
                if (ver_maj > 1 or (ver_maj == 1 and ver_min >= 4)) and len(header) >= 255:
                    ext_pts = struct.unpack("<Q", header[247:255])[0]
                if max(legacy_pts, ext_pts) <= 0:
                    return False, [f"LAS/LAZ point cloud declares 0 points: {cloud_path}"]
            elif ext == ".ply":
                if not header.startswith(b"ply"):
                    return False, [f"Invalid PLY magic header: expected b'ply', got {header[:4]!r}"]
                f.seek(0)
                ply_head = f.read(16384)
                end_match = re.search(rb"(?:\r\n|\n|\r)end_header(?:\r\n|\n|\r)", ply_head)
                if end_match is None:
                    return False, [f"Invalid PLY point cloud: missing 'end_header' marker in {cloud_path}"]
                hdr_txt = ply_head[: end_match.start()].decode("utf-8", errors="ignore")
                vert_match = re.search(r"(?mi)^\s*element\s+vertex\s+(\d+)\s*$", hdr_txt)
                if vert_match is None or int(vert_match.group(1)) <= 0:
                    return False, [f"PLY point cloud missing positive 'element vertex' count: {cloud_path}"]
                if size <= end_match.end():
                    return False, [f"PLY point cloud has empty vertex payload after end_header: {cloud_path}"]
            elif ext == ".e57":
                if not header.startswith(b"ASTM-E57"):
                    return False, [f"Invalid E57 magic header: expected b'ASTM-E57', got {header[:8]!r}"]
            elif ext == ".xyz":
                f.seek(0)
                sample = f.read(16384)
                if b"\x00" in sample[:4096]:
                    return False, ["Invalid XYZ point cloud: binary NUL bytes in ASCII point stream"]
                valid_pts = 0
                lines_checked = 0
                for raw_line in sample.decode("utf-8", errors="ignore").splitlines():
                    line = raw_line.strip()
                    if not line or line.startswith(("#", "//")):
                        continue
                    lines_checked += 1
                    parts = [p for p in re.split(r"[\s,;]+", line) if p]
                    if len(parts) >= 3:
                        try:
                            vals = [float(parts[i]) for i in range(3)]
                            if all(math.isfinite(v) for v in vals):
                                valid_pts += 1
                                break
                        except ValueError:
                            pass
                    if lines_checked >= 64:
                        break
                if valid_pts == 0:
                    return False, ["Invalid XYZ point cloud: no valid X Y Z numeric coordinate triples found"]
    except Exception as exc:
        return False, [f"Failed to read point cloud header: {exc}"]

    return True, []


def verify_pdf_report(pdf_path: str, min_size_bytes: int = 15000) -> Tuple[bool, List[str]]:
    """Validates Metashape calibration & quality PDF report header."""
    if not os.path.isfile(pdf_path):
        return False, [f"PDF report not found: {pdf_path}"]

    size = os.path.getsize(pdf_path)
    if size < min_size_bytes:
        return False, [f"PDF report size ({size} bytes) is below minimum threshold ({min_size_bytes} bytes)"]

    try:
        with open(pdf_path, "rb") as f:
            magic = f.read(4)
            if magic != b"%PDF":
                return False, [f"Invalid PDF header: expected b'%PDF', got {magic!r}"]
            f.seek(max(0, size - 2048))
            tail = f.read(2048)
            if b"%%EOF" not in tail:
                return False, ["Truncated/corrupted PDF report: missing '%%EOF' trailer marker."]
    except Exception as exc:
        return False, [f"Failed to read PDF report header: {exc}"]

    return True, []


_FAST_PSX_CRC_THRESHOLD_BYTES = 16 * 1024 * 1024


def _zip_quick_check(zf: zipfile.ZipFile, zip_path: str, deep_crc: bool = False) -> Optional[str]:
    """Run full CRC ``testzip()`` on small archives or when ``deep_crc=True``; validate structure on large SMB zips."""
    if deep_crc or os.path.getsize(zip_path) < _FAST_PSX_CRC_THRESHOLD_BYTES:
        return zf.testzip()
    # Reading central directory headers confirms zip structure without streaming multi-hundred-MB blobs over SMB.
    if not zf.infolist():
        return "<empty>"
    return None


def verify_psx_project(psx_path: str, deep_crc: bool = False) -> Tuple[bool, List[str]]:
    """Validate a Metashape .psx XML manifest, project.zip, and referenced chunk/frame zips."""
    if not os.path.isfile(psx_path):
        return False, [f"PSX file not found: {psx_path}"]
    if os.path.getsize(psx_path) <= 0:
        return False, [f"PSX file is empty: {psx_path}"]
    try:
        with open(psx_path, "r", encoding="utf-8", errors="replace") as f:
            xml_txt = f.read(65536)
        if "<document" not in xml_txt:
            return False, [f"Invalid PSX manifest (missing '<document'): {psx_path}"]
    except Exception as exc:
        return False, [f"Failed to read PSX manifest '{psx_path}': {exc}"]

    files_dir = psx_path[:-4] + ".files" if psx_path.lower().endswith(".psx") else psx_path + ".files"
    project_zip = os.path.join(files_dir, "project.zip")
    if not os.path.isfile(project_zip):
        return False, [f"Missing Metashape project archive: {project_zip}"]

    files_real = os.path.realpath(files_dir)

    def _safe_zip_member_path(base_real: str, rel_subpath: str) -> Optional[str]:
        parts = [p for p in str(rel_subpath).replace("\\", "/").split("/") if p and p != "."]
        if not parts or any(p == ".." for p in parts):
            return None
        cand = os.path.realpath(os.path.join(base_real, *parts))
        try:
            if os.path.commonpath([base_real, cand]) != base_real:
                return None
        except ValueError:
            return None
        return cand

    try:
        with zipfile.ZipFile(project_zip, "r") as zf:
            bad = _zip_quick_check(zf, project_zip, deep_crc=deep_crc)
            if bad is not None:
                return False, [f"Corrupt ZIP entry '{bad}' in {project_zip}"]
            if "doc.xml" not in zf.namelist():
                return False, [f"Missing doc.xml inside {project_zip}"]
            doc_xml_bytes = zf.read("doc.xml")
    except Exception as exc:
        return False, [f"Failed to read project.zip '{project_zip}': {exc}"]

    try:
        root_elem = ET.fromstring(doc_xml_bytes)
    except Exception as exc:
        return False, [f"Corrupt doc.xml XML inside {project_zip}: {exc}"]

    for ch_node in root_elem.findall(".//chunk[@path]"):
        ch_rel = str(ch_node.attrib.get("path", "")).strip()
        if not ch_rel:
            continue
        ch_zip = _safe_zip_member_path(files_real, ch_rel)
        if not ch_zip or not os.path.isfile(ch_zip):
            return False, [f"Missing Metashape chunk archive '{ch_rel}' referenced by {project_zip}"]
        try:
            with zipfile.ZipFile(ch_zip, "r") as czf:
                c_bad = _zip_quick_check(czf, ch_zip, deep_crc=deep_crc)
                if c_bad is not None:
                    return False, [f"Corrupt ZIP entry '{c_bad}' in chunk archive {ch_zip}"]
                if "doc.xml" in czf.namelist():
                    chunk_xml_root = ET.fromstring(czf.read("doc.xml"))
                    ch_dir_real = os.path.realpath(os.path.dirname(ch_zip))
                    for fr_node in chunk_xml_root.findall(".//frame[@path]"):
                        fr_rel = str(fr_node.attrib.get("path", "")).strip()
                        if not fr_rel:
                            continue
                        fr_zip = _safe_zip_member_path(ch_dir_real, fr_rel)
                        if not fr_zip or not os.path.isfile(fr_zip):
                            return False, [f"Missing Metashape frame archive '{fr_rel}' referenced by chunk {ch_zip}"]
                        with zipfile.ZipFile(fr_zip, "r") as fzf:
                            f_bad = _zip_quick_check(fzf, fr_zip, deep_crc=deep_crc)
                            if f_bad is not None:
                                return False, [f"Corrupt ZIP entry '{f_bad}' in frame archive {fr_zip}"]
        except Exception as exc:
            return False, [f"Corrupt Metashape chunk/frame archive '{ch_zip}': {exc}"]

    return True, []


def verify_project_deliverables(
    deliverables_dir: str,
    project_name: Optional[str] = None,
    expected_assets: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Scans and comprehensively validates all photogrammetry deliverable assets in a directory.

    Args:
        deliverables_dir: Directory containing production deliverables.
        project_name: Optional base project name to filter on.
        expected_assets: Optional list of asset types expected ('obj', 'glb', 'dem', 'ortho', 'point_cloud', 'report').

    Returns:
        Structured result dict with status ('PASS'/'FAIL'), validated asset metadata, and issue logs.
    """
    if not os.path.isdir(deliverables_dir):
        return {
            "status": "FAIL",
            "deliverables_dir": deliverables_dir,
            "project_name": project_name or "",
            "assets_checked": {},
            "errors": [f"Deliverables directory does not exist: {deliverables_dir}"],
            "warnings": [],
        }

    errors: List[str] = []
    warnings: List[str] = []
    assets_checked: Dict[str, Any] = {}

    # Gather sorted regular files in deliverables directory (skip subdirs & broken symlinks)
    all_files = sorted(f for f in os.listdir(deliverables_dir) if os.path.isfile(os.path.join(deliverables_dir, f)))

    def _prefer_project_match(candidates: List[str]) -> Optional[str]:
        if not candidates:
            return None
        if not project_name:
            return candidates[0]
        pref = unicodedata.normalize("NFC", project_name).lower()

        def _rank(fname: str) -> tuple[int, str]:
            norm_fname = unicodedata.normalize("NFC", fname).lower()
            stem = os.path.splitext(norm_fname)[0]
            if stem == pref:
                return (0, norm_fname)
            if norm_fname.startswith(pref + "_"):
                return (1, norm_fname)
            if norm_fname.startswith(pref + "-"):
                return (2, norm_fname)
            if stem in _GENERIC_ASSET_STEMS:
                return (3, norm_fname)
            return (99, norm_fname)

        ranked = sorted((c for c in candidates if _rank(c)[0] < 99), key=_rank)
        return ranked[0] if ranked else None

    # Collect texture filenames referenced by MTL libraries so TIFF textures are never misclassified as DEM/Ortho
    mtl_referenced_tifs: set[str] = set()
    for mf_name in (f for f in all_files if f.lower().endswith(".mtl")):
        try:
            with open(os.path.join(deliverables_dir, mf_name), "r", encoding="utf-8", errors="ignore") as mf:
                for mline in mf:
                    tex_file = _extract_mtl_map_kd_filename(mline)
                    if tex_file:
                        norm_tex = unicodedata.normalize("NFC", os.path.basename(tex_file.replace("\\", "/"))).lower()
                        mtl_referenced_tifs.add(norm_tex)
        except Exception:
            pass

    # 1. 3D Model: OBJ + MTL
    obj_files = [f for f in all_files if f.lower().endswith(".obj")]
    target_obj = _prefer_project_match(obj_files)
    if target_obj:
        obj_full = os.path.join(deliverables_dir, target_obj)
        ok, errs = verify_obj_model(obj_full)
        assets_checked["obj"] = {
            "filename": target_obj,
            "path": obj_full,
            "size_bytes": os.path.getsize(obj_full),
            "status": "PASS" if ok else "FAIL",
            "errors": errs,
        }
        if not ok:
            errors.extend(errs)
    elif expected_assets and "obj" in expected_assets:
        errors.append("Expected Wavefront OBJ model not found in deliverables directory.")

    # 2. 3D Model: GLB
    glb_files = [f for f in all_files if f.lower().endswith(".glb")]
    target_glb = _prefer_project_match(glb_files)
    if target_glb:
        glb_full = os.path.join(deliverables_dir, target_glb)
        ok, errs = verify_glb_model(glb_full)
        assets_checked["glb"] = {
            "filename": target_glb,
            "path": glb_full,
            "size_bytes": os.path.getsize(glb_full),
            "status": "PASS" if ok else "FAIL",
            "errors": errs,
        }
        if not ok:
            errors.extend(errs)
    elif expected_assets and "glb" in expected_assets:
        errors.append("Expected binary GLB model not found in deliverables directory.")

    # 3. Elevation & Orthomosaic (GeoTIFF — classify explicit _dem/_dsm suffixes before generic ortho tokens)
    tif_files = [
        f
        for f in all_files
        if f.lower().endswith((".tif", ".tiff")) and unicodedata.normalize("NFC", f).lower() not in mtl_referenced_tifs
    ]
    dem_files = [f for f in tif_files if f.lower().endswith(("_dem.tif", "_dem.tiff", "_dsm.tif", "_dsm.tiff"))]
    dem_set = {f.lower() for f in dem_files}
    ortho_files = [
        f
        for f in tif_files
        if f.lower() not in dem_set
        and f.lower().endswith(("_orthomosaic.tif", "_orthomosaic.tiff", "_ortho.tif", "_ortho.tiff"))
    ]
    ortho_set = {f.lower() for f in ortho_files}
    for fname in tif_files:
        low_f = fname.lower()
        if low_f in dem_set or low_f in ortho_set:
            continue
        if re.search(r"(?:^|[_-])(?:dem|dsm|elevation)(?:[_.-]|$)", low_f) is not None:
            dem_files.append(fname)
            dem_set.add(low_f)
        elif re.search(r"(?:^|[_-])(?:orthomosaic|ortho)(?:[_.-]|$)", low_f) is not None:
            ortho_files.append(fname)
            ortho_set.add(low_f)

    target_dem = _prefer_project_match(dem_files)
    if target_dem:
        dem_full = os.path.join(deliverables_dir, target_dem)
        ok, errs = verify_geotiff(dem_full, min_width=32, min_height=32, min_pixels=1024)
        assets_checked["dem"] = {
            "filename": target_dem,
            "path": dem_full,
            "size_bytes": os.path.getsize(dem_full),
            "status": "PASS" if ok else "FAIL",
            "errors": errs,
        }
        if not ok:
            errors.extend(errs)
    elif expected_assets and "dem" in expected_assets:
        errors.append("Expected GeoTIFF DEM file not found in deliverables directory.")

    target_ortho = _prefer_project_match(ortho_files)
    if target_ortho:
        ortho_full = os.path.join(deliverables_dir, target_ortho)
        ok, errs = verify_geotiff(ortho_full, min_width=512, min_height=512, min_pixels=262144, check_degree_scale=True)
        assets_checked["ortho"] = {
            "filename": target_ortho,
            "path": ortho_full,
            "size_bytes": os.path.getsize(ortho_full),
            "status": "PASS" if ok else "FAIL",
            "errors": errs,
        }
        if not ok:
            errors.extend(errs)
    elif expected_assets and "ortho" in expected_assets:
        errors.append("Expected GeoTIFF Orthomosaic file not found in deliverables directory.")

    # 4. Dense Point Cloud (exclude _mesh.ply and _tie_points.ply; support .e57 and .xyz)
    cloud_files = [f for f in all_files if f.lower().endswith((".laz", ".las", ".ply", ".e57", ".xyz"))]
    dense_clouds = [
        f for f in cloud_files if not f.lower().endswith("_mesh.ply") and not f.lower().endswith("_tie_points.ply")
    ]
    target_cloud = _prefer_project_match(dense_clouds)
    if target_cloud:
        cloud_full = os.path.join(deliverables_dir, target_cloud)
        ok, errs = verify_point_cloud(cloud_full)
        assets_checked["point_cloud"] = {
            "filename": target_cloud,
            "path": cloud_full,
            "size_bytes": os.path.getsize(cloud_full),
            "status": "PASS" if ok else "FAIL",
            "errors": errs,
        }
        if not ok:
            errors.extend(errs)
    elif expected_assets and "point_cloud" in expected_assets:
        errors.append("Expected Dense Point Cloud not found in deliverables directory.")

    # 5. Quality PDF Report
    pdf_files = [f for f in all_files if f.lower().endswith(".pdf")]
    target_pdf = _prefer_project_match(pdf_files)
    if target_pdf:
        pdf_full = os.path.join(deliverables_dir, target_pdf)
        ok, errs = verify_pdf_report(pdf_full)
        assets_checked["report"] = {
            "filename": target_pdf,
            "path": pdf_full,
            "size_bytes": os.path.getsize(pdf_full),
            "status": "PASS" if ok else "FAIL",
            "errors": errs,
        }
        if not ok:
            errors.extend(errs)
    elif expected_assets and "report" in expected_assets:
        errors.append("Expected official PDF calibration report not found in deliverables directory.")

    # 6. Hierarchical 3D Tiled Model (Cesium 3D Tiles / TLS / SLPK / OSGB)
    tiled_candidates: List[str] = []
    tiled_dir_name = f"{project_name}_tiled_model" if project_name else "tiled_model"
    tiled_dir_path = os.path.join(deliverables_dir, tiled_dir_name)
    if os.path.isdir(tiled_dir_path):
        tileset_p = os.path.join(tiled_dir_path, "tileset.json")
        if os.path.isfile(tileset_p):
            tiled_candidates.append(tileset_p)
    for ext in (".tls", ".slpk", ".zip"):
        cand_name = f"{tiled_dir_name}{ext}"
        cand_p = os.path.join(deliverables_dir, cand_name)
        if os.path.isfile(cand_p):
            tiled_candidates.append(cand_p)
    if tiled_candidates:
        target_tiled = tiled_candidates[0]
        tiled_errs: List[str] = []
        t_size = os.path.getsize(target_tiled)
        if target_tiled.lower().endswith(".json"):
            try:
                with open(target_tiled, "r", encoding="utf-8") as tfh:
                    tdata = json.load(tfh)
                if not isinstance(tdata, dict) or "root" not in tdata:
                    tiled_errs.append(f"Invalid Cesium 3D Tiles tileset.json (missing 'root'): {target_tiled}")
            except Exception as t_exc:
                tiled_errs.append(f"Corrupt Cesium 3D Tiles tileset.json '{target_tiled}': {t_exc}")
        elif t_size < 100:
            tiled_errs.append(f"3D Tiled Model file is undersized ({t_size} bytes): {target_tiled}")
        assets_checked["tiled_model"] = {
            "filename": os.path.relpath(target_tiled, deliverables_dir).replace("\\", "/"),
            "path": target_tiled,
            "size_bytes": t_size,
            "status": "PASS" if not tiled_errs else "FAIL",
            "errors": tiled_errs,
        }
        if tiled_errs:
            errors.extend(tiled_errs)
    elif expected_assets and "tiled_model" in expected_assets:
        errors.append("Expected 3D Tiled Model (tileset.json / .tls / .slpk) not found in deliverables directory.")

    # 7. Georeference sidecars (<project>_model_georef.json and <project>.prj) when present
    georef_json_files = [f for f in all_files if f.lower().endswith("_model_georef.json")]
    target_georef_json = None
    if georef_json_files:
        if project_name:
            pref_gj = unicodedata.normalize("NFC", f"{project_name}_model_georef.json").lower()
            target_georef_json = next(
                (f for f in georef_json_files if unicodedata.normalize("NFC", f).lower() == pref_gj), None
            )
        else:
            target_georef_json = georef_json_files[0]
    if target_georef_json:
        gj_full = os.path.join(deliverables_dir, target_georef_json)
        gj_errs: List[str] = []
        try:
            with open(gj_full, "r", encoding="utf-8") as gfh:
                gdata = json.load(gfh)
            if not isinstance(gdata, dict) or not str(gdata.get("crs_wkt") or "").strip():
                gj_errs.append(f"Model georef JSON missing 'crs_wkt': {gj_full}")
        except Exception as g_exc:
            gj_errs.append(f"Corrupt model georef JSON '{gj_full}': {g_exc}")
        assets_checked["model_georef"] = {
            "filename": target_georef_json,
            "path": gj_full,
            "size_bytes": os.path.getsize(gj_full),
            "status": "PASS" if not gj_errs else "FAIL",
            "errors": gj_errs,
        }
        if gj_errs:
            errors.extend(gj_errs)

    # 8. Native Metashape Project Archive (.psx + .files/project.zip)
    psx_files = [f for f in all_files if f.lower().endswith(".psx")]
    should_check_psx = bool(expected_assets and "psx" in expected_assets) or (
        bool(psx_files) and not assets_checked and not expected_assets
    )
    if should_check_psx:
        target_psx = _prefer_project_match(psx_files)
        if target_psx:
            psx_full = os.path.join(deliverables_dir, target_psx)
            ok, errs = verify_psx_project(psx_full)
            assets_checked["psx"] = {
                "filename": target_psx,
                "path": psx_full,
                "size_bytes": os.path.getsize(psx_full),
                "status": "PASS" if ok else "FAIL",
                "errors": errs,
            }
            if not ok:
                errors.extend(errs)
        elif expected_assets and "psx" in expected_assets:
            errors.append("Expected Metashape project (.psx) not found in deliverables directory.")

    if not assets_checked and not errors:
        warnings.append("No recognizable photogrammetry assets (.obj, .glb, .tif, .laz, .pdf, .psx) found to verify.")

    status = "PASS" if len(errors) == 0 and len(assets_checked) > 0 else "FAIL"

    return {
        "status": status,
        "deliverables_dir": os.path.abspath(deliverables_dir),
        "project_name": project_name or "",
        "assets_checked": assets_checked,
        "errors": errors,
        "warnings": warnings,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    """CLI argument parser for deliverable verification."""
    parser = argparse.ArgumentParser(description="AutoMetashape Deliverable Quality and Integrity Verification Gate")
    parser.add_argument(
        "--dir",
        "--deliverables-dir",
        dest="dir",
        required=True,
        help="Path to deliverables directory to verify",
    )
    parser.add_argument(
        "--project-name",
        default=None,
        help="Expected project base name",
    )
    parser.add_argument(
        "--expect",
        nargs="+",
        choices=["obj", "glb", "dem", "ortho", "point_cloud", "tiled_model", "report", "psx"],
        default=None,
        help="List of deliverable asset types that must be present",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output results in JSON format",
    )
    return parser


def main() -> int:
    """CLI entry point."""
    try:
        from autometashape.ipc.protocol import configure_utf8_stdio

        configure_utf8_stdio()
    except ImportError:
        pass
    parser = build_arg_parser()
    args = parser.parse_args()

    result = verify_project_deliverables(
        deliverables_dir=args.dir,
        project_name=args.project_name,
        expected_assets=args.expect,
    )

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print("=========================================================================")
        print("  AUTOMETASHAPE: DELIVERABLE INTEGRITY VERIFICATION GATE")
        print(f"  Target Directory: {result['deliverables_dir']}")
        print(f"  Status          : {result['status']}")
        print("=========================================================================")
        for asset_type, info in result["assets_checked"].items():
            print(f"  [{asset_type.upper()}] {info['filename']} ({info['size_bytes']:,} bytes) -> {info['status']}")
            for err in info.get("errors", []):
                print(f"      [ERROR] {err}")
        for warn in result["warnings"]:
            print(f"  [WARNING] {warn}")
        for err in result["errors"]:
            print(f"  [ERROR] {err}")
        print("=========================================================================")

    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
