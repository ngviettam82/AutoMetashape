# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Survey physics engine, EXIF/XMP optics telemetry, radiometry, and geomatics audit."""

from __future__ import annotations

import hashlib
import math
import os
import re
import struct
import unicodedata

from autometashape.core.crs_utils import circular_median_lon, classify_crs, compute_metric_epsg

try:
    import Metashape
except ImportError:
    Metashape = None


def is_projected_crs(crs: object) -> bool:
    """Return True if a Metashape CoordinateSystem is a projected metric CRS (e.g. UTM/VN-2000).

    Metashape 2.2+ CoordinateSystem objects do not expose a ``.projcs`` attribute;
    projected systems are identified by WKT1 ``PROJCS[...]``, WKT2 ``PROJCRS[...]``,
    or compound vertical CRS headers (``COMPD_CS`` / ``COMPOUNDCRS``) wrapping a projected CRS.
    """
    if crs is None:
        return False
    return classify_crs(crs) == "projected"


def _is_same_or_subpath(child: str, parent: str) -> bool:
    """Return True if ``child`` equals or is nested inside ``parent`` (boundary-safe)."""
    if not child or not parent:
        return False
    from autometashape.cluster.staging import _norm_resolved_path

    try:
        abs_c = _norm_resolved_path(os.path.abspath(child))
        abs_p = _norm_resolved_path(os.path.abspath(parent))
        return os.path.commonpath([abs_c, abs_p]) == abs_p
    except ValueError:
        return False


# Comprehensive list of all image and camera RAW formats supported by Agisoft Metashape
SUPPORTED_IMAGE_EXTS = (
    # Standard raster formats
    ".jpg",
    ".jpeg",
    ".jpe",
    ".png",
    ".tif",
    ".tiff",
    ".bmp",
    ".dib",
    ".webp",
    ".jp2",
    ".j2k",
    ".jpc",
    ".j2c",
    ".jxl",
    ".exr",
    ".tga",
    ".dds",
    ".pnm",
    ".ppm",
    ".pgm",
    ".pbm",
    ".sgi",
    ".rgb",
    ".bil",
    # Camera RAW formats (DJI, Sony, Phase One, Hasselblad, Canon, Nikon, Leica, etc.)
    ".dng",
    ".cr2",
    ".cr3",
    ".crw",
    ".nef",
    ".nrw",
    ".arw",
    ".srf",
    ".sr2",
    ".iiq",
    ".cap",
    ".3fr",
    ".fff",
    ".rw2",
    ".orf",
    ".raf",
    ".raw",
    ".rwl",
    ".pef",
    ".ptx",
    # Radiometric thermal and multi-spectral formats
    ".seq",
    ".ara",
)

_RAW_IMAGE_EXTS = frozenset(
    {
        ".dng",
        ".cr2",
        ".cr3",
        ".crw",
        ".nef",
        ".nrw",
        ".arw",
        ".srf",
        ".sr2",
        ".iiq",
        ".cap",
        ".3fr",
        ".fff",
        ".rw2",
        ".orf",
        ".raf",
        ".raw",
        ".rwl",
        ".pef",
        ".ptx",
    }
)
_THERMAL_MULTISPECTRAL_EXTS = frozenset({".seq", ".ara"})
_RASTER_IMAGE_EXTS = frozenset(
    ext for ext in SUPPORTED_IMAGE_EXTS if ext not in _RAW_IMAGE_EXTS and ext not in _THERMAL_MULTISPECTRAL_EXTS
)


def _is_supported_image_file(filename: str) -> bool:
    """Return True for non-hidden supported images (skips macOS AppleDouble '._*' dotfiles)."""
    return bool(filename) and not filename.startswith(".") and filename.lower().endswith(SUPPORTED_IMAGE_EXTS)


# Professional Camera Optics & Sensor Database for Aerial Photogrammetry Payloads
CAMERA_HARDWARE_DB: dict[str, dict] = {
    # DJI Enterprise & High-End Payloads (Mechanical Leaf / Global Shutters)
    "fc6310": {
        "name": "DJI Phantom 4 Pro / RTK (FC6310)",
        "sensor_w_mm": 13.2,
        "sensor_h_mm": 8.8,
        "pixel_pitch_um": 2.41,
        "shutter": "mechanical",
        "focal_fixed": 8.8,
    },
    "fc6310r": {
        "name": "DJI Phantom 4 RTK (FC6310R)",
        "sensor_w_mm": 13.2,
        "sensor_h_mm": 8.8,
        "pixel_pitch_um": 2.41,
        "shutter": "mechanical",
        "focal_fixed": 8.8,
    },
    "m3e": {
        "name": "DJI Mavic 3 Enterprise Wide (M3E)",
        "sensor_w_mm": 17.3,
        "sensor_h_mm": 13.0,
        "pixel_pitch_um": 3.28,
        "shutter": "mechanical",
        "focal_fixed": 12.29,
    },
    "m4e": {
        "name": "DJI Matrice 4E Wide (M4E)",
        "sensor_w_mm": 17.3,
        "sensor_h_mm": 13.0,
        "pixel_pitch_um": 3.28,
        "shutter": "mechanical",
        "focal_fixed": 12.29,
    },
    "zenmuse p1": {
        "name": "DJI Zenmuse P1 Full-Frame",
        "sensor_w_mm": 35.9,
        "sensor_h_mm": 24.0,
        "pixel_pitch_um": 4.4,
        "shutter": "mechanical",
        "focal_fixed": None,
    },
    "zenmuse x4s": {
        "name": "DJI Zenmuse X4S",
        "sensor_w_mm": 13.2,
        "sensor_h_mm": 8.8,
        "pixel_pitch_um": 2.41,
        "shutter": "mechanical",
        "focal_fixed": 8.8,
    },
    "zenmuse x5s": {
        "name": "DJI Zenmuse X5S (Micro 4/3)",
        "sensor_w_mm": 17.3,
        "sensor_h_mm": 13.0,
        "pixel_pitch_um": 3.4,
        "shutter": "rolling",
        "focal_fixed": None,
    },
    "zenmuse x7": {
        "name": "DJI Zenmuse X7 (Super 35)",
        "sensor_w_mm": 23.5,
        "sensor_h_mm": 15.7,
        "pixel_pitch_um": 3.91,
        "shutter": "mechanical",
        "focal_fixed": None,
    },
    "zenmuse l2": {
        "name": "DJI Zenmuse L2 RGB",
        "sensor_w_mm": 17.3,
        "sensor_h_mm": 13.0,
        "pixel_pitch_um": 3.28,
        "shutter": "mechanical",
        "focal_fixed": 12.29,
    },
    "m3m": {
        "name": "DJI Mavic 3 Multispectral RGB",
        "sensor_w_mm": 17.3,
        "sensor_h_mm": 13.0,
        "pixel_pitch_um": 3.28,
        "shutter": "mechanical",
        "focal_fixed": 12.29,
    },
    # DJI Consumer Drones (CMOS Electronic Rolling Shutter)
    "fc9113": {
        "name": "DJI Air 3S Wide (FC9113)",
        "sensor_w_mm": 13.2,
        "sensor_h_mm": 8.8,
        "pixel_pitch_um": 2.40,
        "shutter": "rolling",
        "focal_fixed": 8.7,
    },
    "fc9589": {
        "name": "DJI Consumer Payload (FC9589)",
        "sensor_w_mm": 10.08,
        "sensor_h_mm": 7.56,
        "pixel_pitch_um": 2.50,
        "shutter": "rolling",
        "focal_fixed": 6.72,
    },
    "fc9470": {
        "name": "DJI Neo (FC9470)",
        "sensor_w_mm": 6.86,
        "sensor_h_mm": 3.86,
        "pixel_pitch_um": 1.72,
        "shutter": "rolling",
        "focal_fixed": 3.05,
    },
    "fc8282": {
        "name": "DJI Air 3 Wide (FC8282)",
        "sensor_w_mm": 9.6,
        "sensor_h_mm": 7.2,
        "pixel_pitch_um": 2.40,
        "shutter": "rolling",
        "focal_fixed": 6.72,
    },
    "fc8482": {
        "name": "DJI Mini 4 Pro (FC8482)",
        "sensor_w_mm": 9.6,
        "sensor_h_mm": 7.2,
        "pixel_pitch_um": 2.40,
        "shutter": "rolling",
        "focal_fixed": 6.72,
    },
    "l2d-20c": {
        "name": "DJI Mavic 3 / Classic / Pro Hasselblad (L2D-20c)",
        "sensor_w_mm": 17.3,
        "sensor_h_mm": 13.0,
        "pixel_pitch_um": 3.28,
        "shutter": "rolling",
        "focal_fixed": 12.29,
    },
    "fc3582": {
        "name": "DJI Mini 3 Pro (FC3582)",
        "sensor_w_mm": 9.6,
        "sensor_h_mm": 7.2,
        "pixel_pitch_um": 2.40,
        "shutter": "rolling",
        "focal_fixed": 6.72,
    },
    "fc3411": {
        "name": "DJI Air 2S (FC3411)",
        "sensor_w_mm": 13.2,
        "sensor_h_mm": 8.8,
        "pixel_pitch_um": 2.41,
        "shutter": "rolling",
        "focal_fixed": 8.38,
    },
    "fc3170": {
        "name": "DJI Mavic Air 2",
        "sensor_w_mm": 6.4,
        "sensor_h_mm": 4.8,
        "pixel_pitch_um": 0.8,
        "shutter": "rolling",
        "focal_fixed": 4.5,
    },
    "fc3011": {
        "name": "DJI Air 2S (Legacy Alias)",
        "sensor_w_mm": 13.2,
        "sensor_h_mm": 8.8,
        "pixel_pitch_um": 2.41,
        "shutter": "rolling",
        "focal_fixed": 8.38,
    },
    "fc3580": {
        "name": "DJI Mini 3 / Mini 4 Pro",
        "sensor_w_mm": 9.6,
        "sensor_h_mm": 7.2,
        "pixel_pitch_um": 1.2,
        "shutter": "rolling",
        "focal_fixed": 6.72,
    },
    "fc7303": {
        "name": "DJI Mini 2",
        "sensor_w_mm": 6.17,
        "sensor_h_mm": 4.55,
        "pixel_pitch_um": 1.55,
        "shutter": "rolling",
        "focal_fixed": 4.49,
    },
    "fc220": {
        "name": "DJI Mavic Pro",
        "sensor_w_mm": 6.17,
        "sensor_h_mm": 4.55,
        "pixel_pitch_um": 1.55,
        "shutter": "rolling",
        "focal_fixed": 4.73,
    },
    # Autel Survey Payloads
    "evo ii pro": {
        "name": "Autel EVO II Pro (1-inch)",
        "sensor_w_mm": 13.2,
        "sensor_h_mm": 8.8,
        "pixel_pitch_um": 2.4,
        "shutter": "rolling",
        "focal_fixed": 9.0,
    },
    "evo max": {
        "name": "Autel EVO Max 4T",
        "sensor_w_mm": 13.2,
        "sensor_h_mm": 8.8,
        "pixel_pitch_um": 2.4,
        "shutter": "rolling",
        "focal_fixed": None,
    },
    # Professional Aerial Survey & Photogrammetric Cameras (Global / Leaf Shutters)
    "phase one": {
        "name": "Phase One Industrial (iXM / iXU)",
        "sensor_w_mm": 53.4,
        "sensor_h_mm": 40.0,
        "pixel_pitch_um": 3.76,
        "shutter": "mechanical",
        "focal_fixed": None,
    },
    "ixm": {
        "name": "Phase One iXM Medium Format",
        "sensor_w_mm": 53.4,
        "sensor_h_mm": 40.0,
        "pixel_pitch_um": 3.76,
        "shutter": "mechanical",
        "focal_fixed": None,
    },
    "l1d-20c": {
        "name": "DJI Mavic 2 Pro (Hasselblad L1D-20c)",
        "sensor_w_mm": 13.2,
        "sensor_h_mm": 8.8,
        "pixel_pitch_um": 2.41,
        "shutter": "rolling",
        "focal_fixed": 10.26,
    },
    "hasselblad": {
        "name": "Hasselblad Aerial Medium Format",
        "sensor_w_mm": 43.8,
        "sensor_h_mm": 32.9,
        "pixel_pitch_um": 3.45,
        "shutter": "mechanical",
        "focal_fixed": None,
    },
    "ilx-lr1": {
        "name": "Sony ILX-LR1 Industrial Full-Frame",
        "sensor_w_mm": 35.7,
        "sensor_h_mm": 23.8,
        "pixel_pitch_um": 3.76,
        "shutter": "mechanical",
        "focal_fixed": None,
    },
    "rx1r": {
        "name": "Sony RX1R II Full-Frame",
        "sensor_w_mm": 35.9,
        "sensor_h_mm": 24.0,
        "pixel_pitch_um": 4.5,
        "shutter": "mechanical",
        "focal_fixed": 35.0,
    },
    "wingtra": {
        "name": "WingtraOne Aerial Payload",
        "sensor_w_mm": 35.9,
        "sensor_h_mm": 24.0,
        "pixel_pitch_um": 4.5,
        "shutter": "mechanical",
        "focal_fixed": 35.0,
    },
}

_BRAND_ONLY_HARDWARE_KEYS = frozenset({"hasselblad", "phase one", "wingtra"})
_SORTED_CAMERA_HARDWARE_DB: tuple[tuple[str, dict], ...] = tuple(
    sorted(
        CAMERA_HARDWARE_DB.items(),
        key=lambda kv: (kv[0] not in _BRAND_ONLY_HARDWARE_KEYS, len(kv[0])),
        reverse=True,
    )
)


def compute_utm_epsg(lon: float, lat: float) -> int:
    """Calculates standard WGS 84 UTM or Polar Stereographic EPSG code for longitude and latitude."""
    return compute_metric_epsg(lon, lat)


def calculate_haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculates orthodromic surface distance between two WGS84 GPS coordinates in meters."""
    if not all(math.isfinite(v) for v in (lat1, lon1, lat2, lon2)):
        return 0.0
    r_earth = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    a = math.sin(delta_phi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
    a = max(0.0, min(1.0, a))
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return r_earth * c


def _extract_xmp_slice(buf: bytes) -> bytes:
    """Extract the first ``<x:xmpmeta>...</x:xmpmeta>`` packet from ``buf``, or empty bytes."""
    start = buf.find(b"<x:xmpmeta")
    if start == -1:
        return b""
    end = buf.find(b"</x:xmpmeta>", start)
    if end == -1:
        return b""
    return buf[start : end + 12]


def parse_xmp_telemetry(img_path: str) -> dict:
    """Fast probe extracting DJI RelativeAltitude, ShutterType, and GimbalPitch from XMP packet."""
    res = {"relative_alt": None, "shutter_type": None, "gimbal_pitch": None}
    try:
        with open(img_path, "rb") as f:
            head = f.read(262144)
            start = head.find(b"<x:xmpmeta")
            xmp_bytes = b""
            if start != -1:
                if head.find(b"</x:xmpmeta>", start) == -1:
                    extra = f.read(65536)
                    if extra:
                        head = head + extra
                xmp_bytes = _extract_xmp_slice(head)
            else:
                f.seek(0, os.SEEK_END)
                file_size = f.tell()
                if file_size > 262144:
                    f.seek(max(0, file_size - 262144))
                    xmp_bytes = _extract_xmp_slice(f.read(262144))

            if xmp_bytes:
                xmp_str = xmp_bytes.decode("utf-8", errors="ignore")
                m = re.search(r'RelativeAltitude=["\']([+-]?\d+(?:\.\d+)?)["\']', xmp_str)
                if not m:
                    m = re.search(r"<[^>]*RelativeAltitude>([+-]?\d+(?:\.\d+)?)</[^>]*RelativeAltitude>", xmp_str)
                if m:
                    res["relative_alt"] = float(m.group(1))

                m_sh = re.search(r'ShutterType=["\']([A-Za-z]+)["\']', xmp_str)
                if not m_sh:
                    m_sh = re.search(r"<[^>]*ShutterType>([A-Za-z]+)</[^>]*ShutterType>", xmp_str)
                if m_sh:
                    res["shutter_type"] = m_sh.group(1).strip().lower()

                m_pitch = re.search(r'GimbalPitchDegree=["\']([+-]?\d+(?:\.\d+)?)["\']', xmp_str)
                if not m_pitch:
                    m_pitch = re.search(
                        r"<[^>]*GimbalPitchDegree>([+-]?\d+(?:\.\d+)?)</[^>]*GimbalPitchDegree>", xmp_str
                    )
                if m_pitch:
                    res["gimbal_pitch"] = float(m_pitch.group(1))
    except Exception:
        pass
    return res


def parse_xmp_relative_altitude(img_path: str):
    """Backwards-compatible probe extracting relative altitude."""
    return parse_xmp_telemetry(img_path).get("relative_alt")


def extract_image_telemetry(img_path: str) -> dict:
    """Extracts camera model, focal length, image resolution, and GPS telemetry from image headers."""
    meta = {
        "width": 0,
        "height": 0,
        "make": "",
        "model": "",
        "focal_length": None,
        "focal_35mm": None,
        "lat": None,
        "lon": None,
        "alt": None,
        "relative_alt": None,
        "has_gps": False,
        "iso": None,
        "exposure_time": None,
    }
    try:
        from PIL import ExifTags, Image

        with Image.open(img_path) as im:
            meta["width"], meta["height"] = im.size
            exif_raw = im.getexif()
            if exif_raw:
                for k, v in exif_raw.items():
                    tag_name = ExifTags.TAGS.get(k, k)
                    if tag_name == "Make" and isinstance(v, str):
                        meta["make"] = v.split("\x00", 1)[0].strip()
                    elif tag_name == "Model" and isinstance(v, str):
                        meta["model"] = v.split("\x00", 1)[0].strip()
                    elif tag_name == "FocalLength":
                        try:
                            val = float(v)
                            if math.isfinite(val) and val > 0.0:
                                meta["focal_length"] = val
                        except (ValueError, TypeError, ZeroDivisionError):
                            pass
                    elif tag_name == "FocalLengthIn35mmFilm":
                        try:
                            val = float(v)
                            if math.isfinite(val) and val > 0.0:
                                meta["focal_35mm"] = val
                        except (ValueError, TypeError, ZeroDivisionError):
                            pass
                    elif tag_name in ("ISOSpeedRatings", "PhotographicSensitivity"):
                        try:
                            raw_iso = v[0] if isinstance(v, (list, tuple)) else v
                            iso_val = int(raw_iso)
                            if iso_val > 0:
                                meta["iso"] = iso_val
                        except (ValueError, TypeError, IndexError, ZeroDivisionError):
                            pass
                    elif tag_name == "ExposureTime":
                        try:
                            val = float(v)
                            if math.isfinite(val) and val > 0.0:
                                meta["exposure_time"] = val
                        except (ValueError, TypeError, ZeroDivisionError):
                            pass

                # Nested EXIF SubIFD inspection for focal lengths, ISO, and exposure time
                if hasattr(ExifTags, "IFD") and hasattr(ExifTags.IFD, "Exif"):
                    try:
                        exif_ifd = exif_raw.get_ifd(ExifTags.IFD.Exif)
                    except Exception:
                        exif_ifd = None
                    if isinstance(exif_ifd, dict):
                        if 41989 in exif_ifd and meta["focal_35mm"] is None:
                            try:
                                val = float(exif_ifd[41989])
                                if math.isfinite(val) and val > 0.0:
                                    meta["focal_35mm"] = val
                            except (ValueError, TypeError, ZeroDivisionError):
                                pass
                        if 37386 in exif_ifd and meta["focal_length"] is None:
                            try:
                                val = float(exif_ifd[37386])
                                if math.isfinite(val) and val > 0.0:
                                    meta["focal_length"] = val
                            except (ValueError, TypeError, ZeroDivisionError):
                                pass
                        if 34855 in exif_ifd and meta["iso"] is None:
                            try:
                                raw_iso = exif_ifd[34855]
                                iso_val = int(raw_iso[0] if isinstance(raw_iso, (list, tuple)) else raw_iso)
                                if iso_val > 0:
                                    meta["iso"] = iso_val
                            except (ValueError, TypeError, IndexError, ZeroDivisionError):
                                pass
                        if 33434 in exif_ifd and meta["exposure_time"] is None:
                            try:
                                val = float(exif_ifd[33434])
                                if math.isfinite(val) and val > 0.0:
                                    meta["exposure_time"] = val
                            except (ValueError, TypeError, ZeroDivisionError):
                                pass

                gps_ifd = None
                if hasattr(ExifTags, "IFD") and hasattr(ExifTags.IFD, "GPSInfo"):
                    try:
                        gps_ifd = exif_raw.get_ifd(ExifTags.IFD.GPSInfo)
                    except Exception:
                        pass
                if not isinstance(gps_ifd, dict) and 34853 in exif_raw and isinstance(exif_raw[34853], dict):
                    gps_ifd = exif_raw[34853]

                if isinstance(gps_ifd, dict):

                    def _to_deg(val):
                        try:
                            deg = float(val[0]) + float(val[1]) / 60.0 + float(val[2]) / 3600.0
                            return deg if math.isfinite(deg) else None
                        except Exception:
                            return None

                    def _norm_ref(ref_val, default_ch: str) -> str:
                        if isinstance(ref_val, (bytes, bytearray)):
                            ref_val = ref_val.decode("ascii", errors="ignore")
                        cleaned = str(ref_val or default_ch).strip("\x00 ").upper()
                        return cleaned[:1] if cleaned else default_ch

                    lat_ref = _norm_ref(gps_ifd.get(1, "N"), "N")
                    lat_val = gps_ifd.get(2)
                    lon_ref = _norm_ref(gps_ifd.get(3, "E"), "E")
                    lon_val = gps_ifd.get(4)
                    alt_val = gps_ifd.get(6)

                    if lat_val and lon_val:
                        lat = _to_deg(lat_val)
                        lon = _to_deg(lon_val)
                        if (
                            lat is not None
                            and lon is not None
                            and abs(lat) <= 90.0
                            and abs(lon) <= 180.0
                            and (abs(lat) > 0.001 or abs(lon) > 0.001)
                        ):
                            if lat_ref == "S":
                                lat = -lat
                            if lon_ref == "W":
                                lon = -lon
                            meta["lat"] = lat
                            meta["lon"] = lon
                            meta["has_gps"] = True

                    if alt_val is not None:
                        try:
                            alt_f = float(alt_val)
                            if math.isfinite(alt_f):
                                alt_ref = gps_ifd.get(5, 0)
                                if alt_ref in (1, b"\x01"):
                                    alt_f = -abs(alt_f)
                                meta["alt"] = alt_f
                        except Exception:
                            pass
    except Exception:
        pass

    # Fast XMP probe works even inside Metashape bundled Python where PIL is not installed
    try:
        xmp_data = parse_xmp_telemetry(img_path)
        meta["relative_alt"] = xmp_data.get("relative_alt")
        meta["xmp_shutter"] = xmp_data.get("shutter_type")
        meta["gimbal_pitch"] = xmp_data.get("gimbal_pitch")
    except Exception:
        pass
    return meta


def analyze_radiometry(image_paths: list, sample_count: int = 15) -> dict:
    """Evaluates optical dynamic range across sample images to detect shadow and highlight clipping."""
    if not image_paths:
        return {"shadow_clip_ratio": 0.0, "highlight_clip_ratio": 0.0, "delighting_recommended": False}
    eff_sample = max(1, int(sample_count))
    step = max(1, len(image_paths) // eff_sample)
    sampled = image_paths[::step][:eff_sample]
    shadow_counts = []
    highlight_counts = []
    has_pil = False
    try:
        from PIL import Image

        has_pil = True
    except ImportError:
        has_pil = False

    has_meta = False
    try:
        import Metashape

        has_meta = True
    except ImportError:
        has_meta = False

    for p in sampled:
        try:
            if has_pil:
                with Image.open(p) as img:
                    thumb = img.resize((256, 256))
                    mode = getattr(thumb, "mode", "")
                    if isinstance(mode, str) and (mode.startswith("I") or mode == "F"):
                        extrema = thumb.getextrema()
                        lo = float(extrema[0]) if isinstance(extrema, (tuple, list)) else 0.0
                        hi = float(extrema[1]) if isinstance(extrema, (tuple, list)) else 255.0
                        if mode == "F":
                            if 0.0 <= lo and hi <= 1.0:
                                offset, denom = 0.0, 1.0
                            else:
                                offset, denom = lo, (hi - lo) if hi > lo else 1.0
                        elif "16" in mode or hi > 255.0:
                            offset, denom = 0.0, 65535.0 if hi <= 65535.0 else hi
                        else:
                            offset, denom = 0.0, 255.0
                        pixels = list(thumb.getdata())
                        total_px = len(pixels)
                        if total_px > 0:
                            sh_cnt = 0
                            hi_cnt = 0
                            for px in pixels:
                                val = float(px[0] if isinstance(px, (tuple, list)) else px)
                                luma = ((val - offset) / denom) * 255.0
                                if luma < 20.0:
                                    sh_cnt += 1
                                elif luma > 235.0:
                                    hi_cnt += 1
                            shadow_counts.append(sh_cnt / total_px)
                            highlight_counts.append(hi_cnt / total_px)
                    else:
                        hist = thumb.convert("L").histogram()
                        total = 256 * 256
                        shadow_counts.append(sum(hist[:20]) / total)
                        highlight_counts.append(sum(hist[235:]) / total)
            elif has_meta:
                try:
                    im = Metashape.Image.open(p, datatype="U8", channels="RGB")
                except Exception:
                    im = Metashape.Image().open(p)
                if im:
                    thumb = im.resize(256, 256)
                    if thumb:
                        raw = thumb.tostring()
                        if isinstance(raw, str):
                            raw = raw.encode("latin1")
                        total_bytes = len(raw)
                        n_pixels = 256 * 256
                        dt = str(getattr(thumb, "data_type", "") or "").upper()
                        is_u16 = ("16" in dt) or (total_bytes in (n_pixels * 2, n_pixels * 6))
                        if is_u16 and total_bytes == n_pixels * 6:
                            vals = struct.unpack(f"<{n_pixels * 3}H", raw)
                            sh_cnt = 0
                            hi_cnt = 0
                            for idx in range(0, len(vals), 3):
                                luma = ((vals[idx] * 77 + vals[idx + 1] * 150 + vals[idx + 2] * 29) >> 8) / 257.0
                                if luma < 20.0:
                                    sh_cnt += 1
                                elif luma > 235.0:
                                    hi_cnt += 1
                            shadow_counts.append(sh_cnt / n_pixels)
                            highlight_counts.append(hi_cnt / n_pixels)
                        elif is_u16 and total_bytes == n_pixels * 2:
                            vals = struct.unpack(f"<{n_pixels}H", raw)
                            shadow_counts.append(sum(1 for v in vals if (v / 257.0) < 20.0) / n_pixels)
                            highlight_counts.append(sum(1 for v in vals if (v / 257.0) > 235.0) / n_pixels)
                        elif total_bytes == n_pixels * 4:
                            sh_cnt = 0
                            hi_cnt = 0
                            for idx in range(0, total_bytes, 4):
                                luma = (raw[idx] * 77 + raw[idx + 1] * 150 + raw[idx + 2] * 29) >> 8
                                if luma < 20:
                                    sh_cnt += 1
                                elif luma > 235:
                                    hi_cnt += 1
                            shadow_counts.append(sh_cnt / n_pixels)
                            highlight_counts.append(hi_cnt / n_pixels)
                        elif total_bytes >= 3 and total_bytes % 3 == 0:
                            n_px = total_bytes // 3
                            sh_cnt = 0
                            hi_cnt = 0
                            for idx in range(0, total_bytes, 3):
                                luma = (raw[idx] * 77 + raw[idx + 1] * 150 + raw[idx + 2] * 29) >> 8
                                if luma < 20:
                                    sh_cnt += 1
                                elif luma > 235:
                                    hi_cnt += 1
                            shadow_counts.append(sh_cnt / n_px)
                            highlight_counts.append(hi_cnt / n_px)
                        elif total_bytes > 0:
                            shadow_counts.append(sum(1 for b in raw if b < 20) / total_bytes)
                            highlight_counts.append(sum(1 for b in raw if b > 235) / total_bytes)
        except Exception:
            pass
    if not shadow_counts:
        return {"shadow_clip_ratio": 0.0, "highlight_clip_ratio": 0.0, "delighting_recommended": False}
    avg_shadow = sum(shadow_counts) / len(shadow_counts)
    avg_highlight = sum(highlight_counts) / len(highlight_counts)
    return {
        "shadow_clip_ratio": avg_shadow,
        "highlight_clip_ratio": avg_highlight,
        "delighting_recommended": (avg_shadow > 0.15) or (avg_shadow > 0.10 and avg_highlight > 0.10),
    }


def parse_exclude_folder_patterns(exclude_folders: str | list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    """Normalize comma-separated or sequence folder-exclusion patterns into lowercase tokens."""
    if exclude_folders is None:
        raw = os.environ.get("AUTOMETASHAPE_EXCLUDE_FOLDERS", "")
        if not raw.strip():
            return ()
        items = raw.split(",")
    elif isinstance(exclude_folders, str):
        items = exclude_folders.split(",")
    else:
        items = []
        for entry in exclude_folders:
            items.extend(str(entry).split(","))
    return tuple(unicodedata.normalize("NFC", tok.strip()).lower() for tok in items if tok and tok.strip())


def _dir_matches_exclude_patterns(dir_name: str, patterns: tuple[str, ...]) -> bool:
    """Return True if a directory name matches any case-insensitive exclusion pattern."""
    if not patterns:
        return False
    low = unicodedata.normalize("NFC", dir_name).lower()
    return any(pat in low for pat in patterns)


_IGNORED_SURVEY_DIR_NAMES = frozenset({"model", "models", "model_export", "model_output"})


def _is_ignored_survey_dir(dir_name: str) -> bool:
    """Return True if a directory is an export, hidden, or Metashape project asset (.files) folder."""
    low = dir_name.lower()
    return low in _IGNORED_SURVEY_DIR_NAMES or dir_name.startswith(".") or low.endswith(".files")


def _file_edge_hash(path: str, chunk_bytes: int = 4096) -> str:
    """Compute a fast SHA-256 fingerprint from file size plus head, middle, and tail slices."""
    h = hashlib.sha256()
    size = os.path.getsize(path)
    h.update(str(size).encode("ascii"))
    with open(path, "rb") as f:
        h.update(f.read(chunk_bytes))
        if size > 2 * chunk_bytes:
            f.seek((size - chunk_bytes) // 2)
            h.update(f.read(chunk_bytes))
        if size > chunk_bytes:
            f.seek(max(0, size - chunk_bytes))
            h.update(f.read(chunk_bytes))
    return h.hexdigest()


def _file_full_hash(path: str, buf_size: int = 65536) -> str:
    """Compute exact full-file SHA-256 digest to confirm byte equality on duplicate candidates."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(buf_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def deduplicate_raw_sidecar_pairs(groups: dict[str, list[str]]) -> tuple[dict[str, list[str]], int]:
    """Skip co-located RAW sidecars when an identical-stem raster image exists in the same folder."""
    filtered: dict[str, list[str]] = {}
    removed_count = 0
    for grp_name, paths in groups.items():
        raster_stems: set[tuple[str, str]] = set()
        for path in paths:
            abs_dir = os.path.normcase(os.path.dirname(os.path.abspath(path)))
            stem, ext = os.path.splitext(os.path.basename(path))
            if ext.lower() in _RASTER_IMAGE_EXTS:
                raster_stems.add((abs_dir, stem.lower()))

        kept: list[str] = []
        for path in paths:
            abs_dir = os.path.normcase(os.path.dirname(os.path.abspath(path)))
            stem, ext = os.path.splitext(os.path.basename(path))
            if ext.lower() in _RAW_IMAGE_EXTS and (abs_dir, stem.lower()) in raster_stems:
                removed_count += 1
                continue
            kept.append(path)
        if kept:
            filtered[grp_name] = kept

    if removed_count > 0:
        print(
            f"  [Ingest Hygiene] Skipped {removed_count:,} RAW sidecar(s) paired with same-stem raster images "
            "(standalone RAW files preserved).",
            flush=True,
        )
    return filtered, removed_count


def deduplicate_photo_groups(groups: dict[str, list[str]]) -> tuple[dict[str, list[str]], int]:
    """Remove exact duplicate image copies across subfolders without modifying files on disk.

    Detects copies sharing identical filename (case-insensitive), byte size, sampled slice
    fingerprint, and verified full-file SHA-256 digest while preserving distinct captures that
    merely share a filename like ``DJI_0001.JPG``.
    """
    seen_by_name_size: dict[tuple[str, int], list[str]] = {}
    edge_hashes: dict[str, str] = {}
    full_hashes: dict[str, str] = {}
    deduped: dict[str, list[str]] = {}
    removed_count = 0

    for grp_name, paths in groups.items():
        kept: list[str] = []
        for path in paths:
            try:
                size = os.path.getsize(path)
            except OSError:
                kept.append(path)
                continue
            key = (os.path.basename(path).lower(), size)
            prior_paths = seen_by_name_size.get(key)
            if not prior_paths:
                seen_by_name_size[key] = [path]
                kept.append(path)
                continue

            try:
                cur_hash = _file_edge_hash(path)
                is_dup = False
                for prior in prior_paths:
                    if prior not in edge_hashes:
                        edge_hashes[prior] = _file_edge_hash(prior)
                    if edge_hashes[prior] == cur_hash:
                        if prior not in full_hashes:
                            full_hashes[prior] = _file_full_hash(prior)
                        if path not in full_hashes:
                            full_hashes[path] = _file_full_hash(path)
                        if full_hashes[prior] == full_hashes[path]:
                            is_dup = True
                            break
                if is_dup:
                    removed_count += 1
                    continue
                edge_hashes[path] = cur_hash
                prior_paths.append(path)
                kept.append(path)
            except OSError:
                kept.append(path)
        if kept:
            deduped[grp_name] = kept

    if removed_count > 0:
        print(
            f"  [Ingest Hygiene] Deduplicated {removed_count:,} exact duplicate image copy/copies "
            "(raw files on disk untouched).",
            flush=True,
        )
    return deduped, removed_count


def discover_image_subfolder_groups(
    images_dir: str,
    output_dir: str = None,
    exclude_folders: str | list[str] | tuple[str, ...] | None = None,
    deduplicate: bool = True,
    deduplicate_raw_pairs: bool = True,
) -> dict:
    """Discovers images grouped by immediate subfolders under images_dir.

    Excludes output directory, subfolders named 'model*', hidden directories, stray Metashape
    ``*.files`` asset directories, hidden/AppleDouble dotfiles, and any subfolder matching
    ``exclude_folders`` (or ``AUTOMETASHAPE_EXCLUDE_FOLDERS`` env var). Optionally skips
    RAW+raster sidecar duplicates and deduplicates exact duplicate copies.
    If multiple image-bearing subfolders are found (e.g. multi-drone or multi-flight captures),
    returns a dictionary mapping folder names to their list of image filepaths.
    If images only reside at the root level or in a single subfolder, returns a dictionary
    with a single entry.
    """
    abs_images = os.path.abspath(images_dir)
    abs_output = os.path.abspath(output_dir) if output_dir else None
    # Only exclude output_dir when it is strictly a proper subdirectory inside images_dir
    # (never when output_dir == images_dir or output_dir is an ancestor of images_dir).
    exclude_output = bool(
        abs_output and _is_same_or_subpath(abs_output, abs_images) and not _is_same_or_subpath(abs_images, abs_output)
    )
    exclude_patterns = parse_exclude_folder_patterns(exclude_folders)
    excluded_dirs: list[str] = []
    groups = {}
    root_images = []

    try:
        entries = sorted(os.listdir(images_dir))
    except Exception as e:
        raise ValueError(f"Cannot access images directory '{images_dir}': {e}") from e

    from autometashape.cluster.staging import _is_safe_real_subdir, _safe_norm_realpath

    root_real = _safe_norm_realpath(images_dir)
    visited_real: set[str] = {root_real}

    for entry in entries:
        full_path = os.path.join(images_dir, entry)
        if os.path.isdir(full_path):
            abs_sub = os.path.abspath(full_path)
            # Skip output dir, hidden dirs, '*.files' Metashape asset dirs, and 'model*' export dirs
            if _is_ignored_survey_dir(entry) or (exclude_output and _is_same_or_subpath(abs_sub, abs_output)):
                continue
            if not _is_safe_real_subdir(root_real, root_real, entry, full_path, visited_real):
                continue
            if _dir_matches_exclude_patterns(entry, exclude_patterns):
                excluded_dirs.append(entry)
                continue

            sub_imgs = []
            for r, dirs, files in os.walk(full_path):
                cur_r_real = _safe_norm_realpath(r)
                kept_dirs = []
                for d in sorted(dirs):
                    d_path = os.path.join(r, d)
                    if _is_ignored_survey_dir(d) or (exclude_output and _is_same_or_subpath(d_path, abs_output)):
                        continue
                    if not _is_safe_real_subdir(cur_r_real, root_real, d, d_path, visited_real):
                        continue
                    if _dir_matches_exclude_patterns(d, exclude_patterns):
                        excluded_dirs.append(os.path.relpath(d_path, images_dir).replace("\\", "/"))
                        continue
                    kept_dirs.append(d)
                dirs[:] = kept_dirs
                for f in files:
                    if _is_supported_image_file(f):
                        sub_imgs.append(os.path.join(r, f))
            if sub_imgs:
                groups[entry] = sorted(sub_imgs)
        elif os.path.isfile(full_path) and _is_supported_image_file(entry):
            root_images.append(full_path)

    if excluded_dirs:
        print(
            f"  [Ingest Filter] Excluded {len(excluded_dirs)} subfolder(s) matching {list(exclude_patterns)}: "
            f"{', '.join(sorted(set(excluded_dirs)))}",
            flush=True,
        )

    if root_images:
        if groups:
            existing_root = groups.get("Root_Photos", [])
            groups["Root_Photos"] = sorted(set(existing_root) | set(root_images))
        else:
            groups["Main"] = sorted(root_images)

    if not groups and not excluded_dirs:
        all_imgs = []
        fallback_visited: set[str] = {root_real}
        for r, dirs, files in os.walk(images_dir):
            cur_r_real = _safe_norm_realpath(r)
            kept_fb: list[str] = []
            for d in sorted(dirs):
                d_path = os.path.join(r, d)
                if (
                    _is_ignored_survey_dir(d)
                    or (exclude_output and _is_same_or_subpath(d_path, abs_output))
                    or not _is_safe_real_subdir(cur_r_real, root_real, d, d_path, fallback_visited)
                    or _dir_matches_exclude_patterns(d, exclude_patterns)
                ):
                    continue
                kept_fb.append(d)
            dirs[:] = kept_fb
            for f in files:
                if _is_supported_image_file(f):
                    all_imgs.append(os.path.join(r, f))
        if all_imgs:
            groups["Main"] = sorted(all_imgs)

    if deduplicate and deduplicate_raw_pairs and groups:
        groups, _ = deduplicate_raw_sidecar_pairs(groups)

    if deduplicate and groups:
        groups, _ = deduplicate_photo_groups(groups)

    return groups


def _match_camera_hardware(make: str = "", model: str = "", label: str = "") -> dict | None:
    """Resolve sensor optical entry from ``CAMERA_HARDWARE_DB`` with specific-key precedence."""
    make_s = make.strip() if isinstance(make, str) else ""
    model_s = model.strip() if isinstance(model, str) else ""
    label_s = label.strip() if isinstance(label, str) else ""
    combined_name = f"{make_s} {model_s} {label_s}".strip().lower()
    if not combined_name:
        return None
    compact_model = f"{model_s} {label_s}".lower().replace("-", "").replace(" ", "")
    is_dji_drone = (
        ("dji" in combined_name)
        or bool(re.search(r"\bfc\d{3,4}", combined_name))
        or ("l1d-20c" in combined_name)
        or ("l2d-20c" in combined_name)
    )
    for k, v in _SORTED_CAMERA_HARDWARE_DB:
        if k == "hasselblad" and is_dji_drone:
            continue
        if k in combined_name or (compact_model and k in compact_model):
            return v
    return None


def classify_sensor_shutter(
    make: str = "",
    model: str = "",
    xmp_shutter: str | None = None,
    label: str = "",
) -> str:
    """Classify a sensor shutter as ``'mechanical'`` or ``'rolling'`` from EXIF/XMP/hardware DB."""
    if isinstance(xmp_shutter, str) and xmp_shutter.strip():
        xs = xmp_shutter.strip().lower()
        if xs in ("electronic", "rolling"):
            return "rolling"
        if xs in ("mechanical", "global"):
            return "mechanical"

    matched_hardware = _match_camera_hardware(make=make, model=model, label=label)
    if matched_hardware:
        return str(matched_hardware.get("shutter", "mechanical"))

    make_s = make.strip() if isinstance(make, str) else ""
    model_s = model.strip() if isinstance(model, str) else ""
    label_s = label.strip() if isinstance(label, str) else ""
    combined_name = f"{make_s} {model_s} {label_s}".strip().lower()
    is_dji_drone = (
        ("dji" in combined_name)
        or bool(re.search(r"\bfc\d{3,4}", combined_name))
        or ("l1d-20c" in combined_name)
        or ("l2d-20c" in combined_name)
    )
    if "l2d" in combined_name:
        return "rolling"
    if make_s.lower() == "dji" or is_dji_drone:
        if re.search(r"\b(?:fc6310|m3e|m4e|p1|x7|x4s|zenmuse[- ]?l2|m3m)\b", combined_name):
            return "mechanical"
        return "rolling"
    if re.search(r"\b(?:mavic|mini|air|smartphone|iphone|gopro)\b", combined_name):
        return "rolling"
    return "mechanical"


def analyze_survey_physics(
    images_dir: str,
    sample_size: int = 50,
    output_dir: str = None,
    exclude_folders: str | list[str] | tuple[str, ...] | None = None,
    include_radiometry: bool = False,
    include_overlap: bool = False,
) -> dict:
    """Profiles survey physics: sensor optics, flying height, GSD, overlap, dynamic range, and relief ratio."""
    groups = discover_image_subfolder_groups(images_dir, output_dir=output_dir, exclude_folders=exclude_folders)
    all_imgs = []
    for imgs in groups.values():
        all_imgs.extend(imgs)
    all_imgs = sorted(all_imgs)

    total_photos = len(all_imgs)
    if total_photos == 0:
        return {"photo_count": 0, "error": "No images found"}

    eff_sample = max(1, int(sample_size))
    step = max(1, total_photos // eff_sample)
    sampled = [all_imgs[i] for i in range(0, total_photos, step)][:eff_sample]

    lats, lons, alts, rel_alts = [], [], [], []
    cameras_detected = set()
    widths, heights = [], []
    focal_lengths = []
    focal_35mms = []
    per_model_optics: dict[str, dict[str, list[float]]] = {}
    makes = []
    models = []
    coords = []
    sensor_meta_samples: dict[str, tuple[str, str, str | None, str | None]] = {}

    has_meta = False
    try:
        import Metashape

        has_meta = True
    except ImportError:
        has_meta = False

    if has_meta:
        temp_doc = None
        try:
            temp_doc = Metashape.Document()
            temp_chunk = temp_doc.addChunk()
            temp_chunk.addPhotos(sampled)
            for c in temp_chunk.cameras:
                meta = c.photo.meta
                make = meta["Exif/Make"] if "Exif/Make" in meta else ""
                model = meta["Exif/Model"] if "Exif/Model" in meta else ""
                xmp_shutter = meta["DJI/ShutterType"] if "DJI/ShutterType" in meta else None
                cam_path = c.photo.path if getattr(c, "photo", None) else None
                cam_label = f"{make} {model}".strip()
                m_opt = per_model_optics.setdefault(model, {"w": [], "h": [], "fl": [], "f35": []})
                if model:
                    cameras_detected.add(cam_label)
                    models.append(model)
                if make:
                    makes.append(make)
                if cam_label and cam_label not in sensor_meta_samples:
                    sensor_meta_samples[cam_label] = (make, model, xmp_shutter, cam_path)
                w = c.sensor.width if c.sensor else 0
                h = c.sensor.height if c.sensor else 0
                if w > 0:
                    widths.append(w)
                    heights.append(h)
                    m_opt["w"].append(w)
                    m_opt["h"].append(h)
                if "Exif/FocalLength" in meta:
                    try:
                        fl_val = float(meta["Exif/FocalLength"])
                        if math.isfinite(fl_val) and fl_val > 0.0:
                            focal_lengths.append(fl_val)
                            m_opt["fl"].append(fl_val)
                    except (ValueError, TypeError):
                        pass
                if "Exif/FocalLengthIn35mmFilm" in meta:
                    try:
                        f35_val = float(meta["Exif/FocalLengthIn35mmFilm"])
                        if math.isfinite(f35_val) and f35_val > 0.0:
                            focal_35mms.append(f35_val)
                            m_opt["f35"].append(f35_val)
                    except (ValueError, TypeError):
                        pass
                if c.reference and getattr(c.reference, "enabled", True) and c.reference.location:
                    lon = float(c.reference.location.x)
                    lat = float(c.reference.location.y)
                    alt = c.reference.location.z
                    if (
                        math.isfinite(lat)
                        and math.isfinite(lon)
                        and -90.0 <= lat <= 90.0
                        and -180.0 <= lon <= 180.0
                        and (abs(lat) > 0.001 or abs(lon) > 0.001)
                    ):
                        lats.append(lat)
                        lons.append(lon)
                        coords.append((lat, lon))
                        if alt is not None and math.isfinite(float(alt)):
                            alts.append(float(alt))
                rel_alt_val = None
                if "DJI/RelativeAltitude" in meta:
                    try:
                        rel_alt_val = float(meta["DJI/RelativeAltitude"])
                    except (ValueError, TypeError):
                        pass
                if rel_alt_val is None and cam_path:
                    rel_alt_val = parse_xmp_relative_altitude(cam_path)
                if rel_alt_val is not None:
                    rel_alts.append(rel_alt_val)
        except Exception:
            has_meta = False
            lats.clear()
            lons.clear()
            alts.clear()
            rel_alts.clear()
            cameras_detected.clear()
            widths.clear()
            heights.clear()
            focal_lengths.clear()
            focal_35mms.clear()
            per_model_optics.clear()
            makes.clear()
            models.clear()
            coords.clear()
            sensor_meta_samples.clear()
        finally:
            if temp_doc is not None and hasattr(temp_doc, "clear"):
                try:
                    temp_doc.clear()
                except Exception:
                    pass

    if not has_meta:
        for path in sampled:
            t = extract_image_telemetry(path)
            if (
                t["has_gps"]
                and t["lat"] is not None
                and t["lon"] is not None
                and math.isfinite(float(t["lat"]))
                and math.isfinite(float(t["lon"]))
                and -90.0 <= float(t["lat"]) <= 90.0
                and -180.0 <= float(t["lon"]) <= 180.0
                and (abs(t["lat"]) > 0.001 or abs(t["lon"]) > 0.001)
            ):
                lats.append(float(t["lat"]))
                lons.append(float(t["lon"]))
                coords.append((float(t["lat"]), float(t["lon"])))
                if t["alt"] is not None and math.isfinite(float(t["alt"])):
                    alts.append(float(t["alt"]))
            if t.get("relative_alt") is not None:
                rel_alts.append(t["relative_alt"])
            mk = t.get("make", "")
            md = t.get("model", "")
            cam_label = f"{mk} {md}".strip()
            m_opt = per_model_optics.setdefault(md, {"w": [], "h": [], "fl": [], "f35": []})
            if md:
                cameras_detected.add(cam_label)
                models.append(md)
            if mk:
                makes.append(mk)
            if cam_label and cam_label not in sensor_meta_samples:
                sensor_meta_samples[cam_label] = (mk, md, t.get("xmp_shutter"), path)
            if t["width"] > 0:
                widths.append(t["width"])
                heights.append(t["height"])
                m_opt["w"].append(t["width"])
                m_opt["h"].append(t["height"])
            fl_raw = t.get("focal_length")
            if fl_raw is not None and math.isfinite(float(fl_raw)) and float(fl_raw) > 0.0:
                focal_lengths.append(float(fl_raw))
                m_opt["fl"].append(float(fl_raw))
            f35_raw = t.get("focal_35mm")
            if f35_raw is not None and math.isfinite(float(f35_raw)) and float(f35_raw) > 0.0:
                focal_35mms.append(float(f35_raw))
                m_opt["f35"].append(float(f35_raw))

    gps_count = len(lats)
    gps_ratio = gps_count / len(sampled) if sampled else 0.0
    has_gps = gps_ratio >= 0.70

    sensor_shutters: dict[str, str] = {}
    for cam_label, (mk, md, xs, cpath) in sensor_meta_samples.items():
        if xs is None and cpath and _match_camera_hardware(make=mk, model=md) is None:
            xs = parse_xmp_telemetry(cpath).get("shutter_type")
        sensor_shutters[cam_label] = classify_sensor_shutter(make=mk, model=md, xmp_shutter=xs)

    # Sensor hardware resolution: specific model codes always beat generic brand fallbacks,
    # and longer keys beat shorter prefixes (so fc6310r beats fc6310, l2d-20c beats hasselblad).
    primary_model = max(set(models), key=models.count) if models else ""
    primary_make = max(set(makes), key=makes.count) if makes else ""
    matched_hardware = _match_camera_hardware(make=primary_make, model=primary_model)

    p_opt = per_model_optics.get(primary_model, {}) if primary_model else {}
    p_widths = p_opt.get("w") or widths
    p_heights = p_opt.get("h") or heights
    p_focals = p_opt.get("fl") or focal_lengths
    p_f35s = p_opt.get("f35") or focal_35mms
    avg_w = sum(p_widths) / len(p_widths) if p_widths else 4000
    avg_h = sum(p_heights) / len(p_heights) if p_heights else 3000
    avg_f = sum(p_focals) / len(p_focals) if p_focals else None
    avg_f35 = sum(p_f35s) / len(p_f35s) if p_f35s else None

    if matched_hardware:
        sensor_name = matched_hardware["name"]
        sensor_w_mm = matched_hardware["sensor_w_mm"]
        sensor_h_mm = matched_hardware["sensor_h_mm"]
        pixel_pitch_um = matched_hardware["pixel_pitch_um"]
        shutter = matched_hardware["shutter"]
        if not avg_f and matched_hardware.get("focal_fixed"):
            avg_f = matched_hardware["focal_fixed"]
    else:
        # Optical derivation from focal length and 35mm equivalent
        if avg_f and avg_f35 and avg_f35 > 0:
            sensor_w_mm = 36.0 * (avg_f / avg_f35)
            sensor_h_mm = sensor_w_mm * (avg_h / avg_w)
        else:
            sensor_w_mm = 13.2  # 1-inch sensor standard fallback
            sensor_h_mm = 8.8
        pixel_pitch_um = (sensor_w_mm / avg_w) * 1000.0
        # Robust physical shutter determination (direct XMP read works without PIL):
        xmp_shutters = [parse_xmp_telemetry(p).get("shutter_type") for p in sampled[:10]]
        xmp_shutter_valid = [s for s in xmp_shutters if s]
        primary_xmp = (
            "electronic"
            if any(s == "electronic" for s in xmp_shutter_valid)
            else ("mechanical" if any(s == "mechanical" for s in xmp_shutter_valid) else None)
        )
        shutter = classify_sensor_shutter(make=primary_make, model=primary_model, xmp_shutter=primary_xmp)
        sensor_name = f"{primary_make} {primary_model}".strip() or "Standard Optical Sensor"

    # Flight altitude AGL (never mistake terrain elevation range for AGL flying height)
    flight_height_m = None
    if rel_alts:
        valid_rel = [a for a in rel_alts if a > 1.0]
        if valid_rel:
            flight_height_m = sum(valid_rel) / len(valid_rel)
    if flight_height_m is None and alts and len(alts) >= 2:
        alt_range_chk = max(alts) - min(alts)
        if alt_range_chk <= 20.0 and 5.0 <= min(alts) <= 150.0:
            flight_height_m = min(alts)
    if flight_height_m is None or flight_height_m < 5.0:
        flight_height_m = 75.0  # reasonable aerial flight default

    # Ground Sampling Distance (GSD in cm/pixel)
    gsd_cm = None
    if flight_height_m and avg_f and avg_w:
        gsd_cm = (flight_height_m * sensor_w_mm) / (avg_f * avg_w) * 100.0

    # Geographic footprint and relief ratio (outlier-trimmed via MAD to reject corrupt GPS frames)
    span_m = 0.0
    alt_span_m = 0.0
    med_lat_out: float | None = None
    med_lon_out: float | None = None
    utm_epsg_out: int | None = None
    if has_gps and len(lats) >= 2:
        med_lon_raw = circular_median_lon(lons)
        wrapped_dlons = [((x - med_lon_raw + 180.0) % 360.0) - 180.0 for x in lons]
        eff_lats = lats
        eff_dlons = wrapped_dlons
        eff_lons = lons
        if len(lats) >= 10:
            s_lats = sorted(lats)
            s_dlons = sorted(wrapped_dlons)
            med_lat = s_lats[len(s_lats) // 2]
            med_dlon = s_dlons[len(s_dlons) // 2]
            mad_lat = sorted(abs(v - med_lat) for v in s_lats)[len(s_lats) // 2]
            mad_dlon = sorted(abs(v - med_dlon) for v in s_dlons)[len(s_dlons) // 2]
            tol_lat = max(0.05, 8.0 * 1.4826 * mad_lat)
            tol_dlon = max(0.05, 8.0 * 1.4826 * mad_dlon)
            trim_pairs = [
                (la, dl, lo)
                for la, dl, lo in zip(lats, wrapped_dlons, lons)
                if abs(la - med_lat) <= tol_lat and abs(dl - med_dlon) <= tol_dlon
            ]
            if len(trim_pairs) >= 4:
                eff_lats = [p[0] for p in trim_pairs]
                eff_dlons = [p[1] for p in trim_pairs]
                eff_lons = [p[2] for p in trim_pairs]
        s_eff_lats = sorted(eff_lats)
        med_lat_out = float(s_eff_lats[len(s_eff_lats) // 2])
        med_lon_out = circular_median_lon(eff_lons)
        utm_epsg_out = compute_utm_epsg(med_lon_out, med_lat_out)
        min_lat, max_lat = min(eff_lats), max(eff_lats)
        min_lon = med_lon_raw + min(eff_dlons)
        max_lon = med_lon_raw + max(eff_dlons)
        lat_dist = calculate_haversine_meters(min_lat, med_lon_out, max_lat, med_lon_out)
        lon_dist = calculate_haversine_meters(min_lat, min_lon, min_lat, max_lon)
        span_m = math.sqrt(lat_dist * lat_dist + lon_dist * lon_dist)
        if len(alts) >= 2:
            eff_alts = alts
            if len(alts) >= 10:
                s_alts = sorted(alts)
                med_alt = s_alts[len(s_alts) // 2]
                mad_alt = sorted(abs(v - med_alt) for v in s_alts)[len(s_alts) // 2]
                tol_alt = max(200.0, 8.0 * 1.4826 * mad_alt)
                trim_alts = [a for a in alts if abs(a - med_alt) <= tol_alt]
                if len(trim_alts) >= 4:
                    eff_alts = trim_alts
            alt_span_m = max(eff_alts) - min(eff_alts)
    elif has_gps and len(lats) == 1:
        med_lat_out = float(lats[0])
        med_lon_out = float(lons[0])
        utm_epsg_out = compute_utm_epsg(med_lon_out, med_lat_out)

    relief_ratio = (alt_span_m / max(span_m, 1.0)) if span_m > 0 else 0.0

    # Overlap estimation using true consecutive image pairs (opt-in to avoid double EXIF/Metashape loads)
    fwd_ov, lat_ov = None, None
    if include_overlap and gsd_cm and total_photos >= 2:
        ground_w_m = (gsd_cm * avg_w) / 100.0
        ground_h_m = (gsd_cm * avg_h) / 100.0
        baselines = []
        if step == 1 and len(coords) >= 2:
            for i in range(len(coords) - 1):
                d = calculate_haversine_meters(coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1])
                if d > 0.1:
                    baselines.append(d)
        else:
            # Probe up to 15 true consecutive (i, i+1) pairs distributed across the dataset.
            # When running inside Metashape Pro (where PIL is absent), read pair GPS via Metashape API.
            pair_step = max(1, (total_photos - 1) // 15)
            pair_indices = list(range(0, total_photos - 1, pair_step))[:15]
            if has_meta and pair_indices:
                pair_doc = None
                try:
                    pair_paths: list[str] = []
                    for idx in pair_indices:
                        pair_paths.append(all_imgs[idx])
                        pair_paths.append(all_imgs[idx + 1])
                    unique_pair_paths = list(dict.fromkeys(pair_paths))
                    pair_doc = Metashape.Document()
                    pair_chunk = pair_doc.addChunk()
                    pair_chunk.addPhotos(unique_pair_paths)
                    cam_by_path = {
                        os.path.normcase(os.path.abspath(c.photo.path)): c
                        for c in pair_chunk.cameras
                        if getattr(c, "photo", None) and c.photo.path
                    }
                    for idx in pair_indices:
                        c1 = cam_by_path.get(os.path.normcase(os.path.abspath(all_imgs[idx])))
                        c2 = cam_by_path.get(os.path.normcase(os.path.abspath(all_imgs[idx + 1])))
                        l1 = getattr(getattr(c1, "reference", None), "location", None) if c1 is not None else None
                        l2 = getattr(getattr(c2, "reference", None), "location", None) if c2 is not None else None
                        if l1 is not None and l2 is not None:
                            if (abs(l1.y) > 0.001 or abs(l1.x) > 0.001) and (abs(l2.y) > 0.001 or abs(l2.x) > 0.001):
                                d = calculate_haversine_meters(l1.y, l1.x, l2.y, l2.x)
                                if d > 0.1:
                                    baselines.append(d)
                except Exception:
                    pass
                finally:
                    if pair_doc is not None:
                        try:
                            pair_doc.clear()
                        except Exception:
                            pass
            if not baselines:
                for idx in pair_indices:
                    t1 = extract_image_telemetry(all_imgs[idx])
                    t2 = extract_image_telemetry(all_imgs[idx + 1])
                    if t1["has_gps"] and t2["has_gps"]:
                        d = calculate_haversine_meters(t1["lat"], t1["lon"], t2["lat"], t2["lon"])
                        if d > 0.1:
                            baselines.append(d)
        if baselines:
            baselines.sort()
            med_b = baselines[len(baselines) // 2]
            fwd_ov = max(0.0, min(1.0 - (med_b / max(ground_h_m, 1.0)), 0.99)) * 100.0
            lat_ov = max(0.0, min(1.0 - (med_b * 1.6 / max(ground_w_m, 1.0)), 0.95)) * 100.0

    # Radiometry & Dynamic Range (opt-in to skip expensive thumbnail decoding on fast batch profiles)
    rad = (
        analyze_radiometry(sampled, sample_count=15)
        if include_radiometry
        else {"shadow_clip_ratio": 0.0, "highlight_clip_ratio": 0.0, "delighting_recommended": False}
    )
    avg_mp = (avg_w * avg_h) / 1_000_000.0

    return {
        "photo_count": total_photos,
        "photo_groups": groups,
        "sample_count": len(sampled),
        "gps_ratio": gps_ratio,
        "has_gps": has_gps,
        "horizontal_span_m": span_m,
        "alt_span_m": alt_span_m,
        "relief_ratio": relief_ratio,
        "avg_megapixels": avg_mp,
        "image_w": int(avg_w),
        "image_h": int(avg_h),
        "focal_mm": avg_f,
        "flight_height_m": flight_height_m,
        "gsd_cm": gsd_cm,
        "sensor_name": sensor_name,
        "sensor_w_mm": sensor_w_mm,
        "sensor_h_mm": sensor_h_mm,
        "pixel_pitch_um": pixel_pitch_um,
        "shutter": shutter,
        "sensor_shutters": sensor_shutters,
        "has_mixed_shutters": len(set(sensor_shutters.values())) > 1,
        "forward_overlap_pct": fwd_ov,
        "lateral_overlap_pct": lat_ov,
        "shadow_clip_ratio": rad["shadow_clip_ratio"],
        "highlight_clip_ratio": rad["highlight_clip_ratio"],
        "delighting_recommended": rad["delighting_recommended"],
        "cameras_detected": list(cameras_detected),
        "median_lat": med_lat_out,
        "median_lon": med_lon_out,
        "utm_epsg": utm_epsg_out,
    }


def derive_pro_photogrammetry_plan(physics: dict) -> dict:
    """Mathematically derives the optimal photogrammetric pipeline configuration from survey physics."""
    has_gps = physics.get("has_gps", False)
    relief_ratio = physics.get("relief_ratio", 0.0)
    shutter = physics.get("shutter", "mechanical")
    gsd_cm = physics.get("gsd_cm")

    survey_category = "oblique_architecture" if (has_gps and relief_ratio >= 0.08) else "production_geomatics"
    surface_type = "arbitrary"
    crop_method = "gps-square" if has_gps else "structure"
    custom_faces = 2000000
    texture_pages = 16
    build_orthomosaic = bool(has_gps)
    ortho_resolution = 0.05  # 5 cm/px (~25x lighter storage than 1 cm/px native GSD)
    if gsd_cm is not None:
        try:
            gsd_val = float(gsd_cm)
            if math.isfinite(gsd_val) and gsd_val > 5.0:
                ortho_resolution = round(gsd_val / 100.0, 3)
        except (TypeError, ValueError):
            pass
    build_dem = False
    build_point_cloud = False
    classify_ground = False
    close_holes = False
    depth_filtering = "moderate"
    ground_cell_size = 12.0
    ground_max_angle = 28.0
    ground_max_distance = 0.3

    rolling_shutter = shutter == "rolling"

    align_quality = "high"
    keypoint_limit = 50000
    keypoint_limit_per_mpx = 2000
    tiepoint_limit = 40000
    guided_matching = True
    adaptive_fitting = False
    filter_stationary_points = True

    return {
        "survey_category": survey_category,
        "surface_type": surface_type,
        "align_quality": align_quality,
        "keypoint_limit": keypoint_limit,
        "keypoint_limit_per_mpx": keypoint_limit_per_mpx,
        "tiepoint_limit": tiepoint_limit,
        "guided_matching": guided_matching,
        "adaptive_fitting": adaptive_fitting,
        "filter_stationary_points": filter_stationary_points,
        "rolling_shutter": rolling_shutter,
        "crop_method": crop_method,
        "depth_quality": "high",
        "depth_filtering": depth_filtering,
        "custom_faces": custom_faces,
        "texture_pages": texture_pages,
        "close_holes": close_holes,
        "build_orthomosaic": build_orthomosaic,
        "ortho_resolution": ortho_resolution,
        "build_dem": build_dem,
        "build_point_cloud": build_point_cloud,
        "classify_ground": classify_ground,
        "ground_cell_size": ground_cell_size,
        "ground_max_angle": ground_max_angle,
        "ground_max_distance": ground_max_distance,
        "remove_lighting": False,
        "delighting_color_mode": False,
        "export_report": True,
        "gsd_cm": gsd_cm,
    }


def print_pro_engineering_report(physics: dict, plan: dict, usgs_stats: dict = None) -> None:
    """Prints a professional photogrammetric & geomatics engineering summary."""
    print("\n" + "=" * 80, flush=True)
    print("  AUTOMETASHAPE: PRO PHOTOGRAMMETRY & GEOMATICS ENGINEERING REPORT", flush=True)
    print("=" * 80, flush=True)
    print(f"  Sensor Hardware:     {physics.get('sensor_name', 'Optical Sensor')}")
    print(
        f"  Sensor Geometry:     {physics.get('sensor_w_mm', 0):.1f} x {physics.get('sensor_h_mm', 0):.1f} mm  |  Pixel Pitch: {physics.get('pixel_pitch_um', 0):.2f} um"
    )
    shutter_str = (
        "Mechanical Leaf / Global Shutter [RS Comp: DISABLED]"
        if physics.get("shutter") == "mechanical"
        else "CMOS Electronic Rolling Shutter [RS Comp: ENABLED]"
    )
    print(f"  Shutter Physics:     {shutter_str}")
    f_str = f"{physics.get('focal_mm', 0):.2f} mm" if physics.get("focal_mm") else "Auto"
    agl_str = f"{physics.get('flight_height_m', 0):.1f} m AGL" if physics.get("flight_height_m") else "Unknown"
    gsd_str = f"{physics.get('gsd_cm', 0):.2f} cm/px" if physics.get("gsd_cm") else "Unknown"
    print(f"  Optics & Altitude:   Focal Length: {f_str}  |  Flying Height: {agl_str}  |  GSD: {gsd_str}")
    fwd_ov = physics.get("forward_overlap_pct")
    lat_ov = physics.get("lateral_overlap_pct")
    ov_str = (
        f"Forward: {fwd_ov:.1f}%  |  Lateral: {lat_ov:.1f}%"
        if fwd_ov is not None and lat_ov is not None
        else "Terrestrial / Uncalibrated"
    )
    print(f"  Overlap Geometry:    {ov_str}")
    sh_clip = physics.get("shadow_clip_ratio", 0) * 100.0
    hi_clip = physics.get("highlight_clip_ratio", 0) * 100.0
    delight_str = (
        "ACTIVATED (Diffuse Albedo Recovery)" if plan.get("remove_lighting") else "Not required (Balanced Radiometry)"
    )
    print(
        f"  Dynamic Range:       Shadow Clipping: {sh_clip:.1f}%  |  Highlight: {hi_clip:.1f}%  |  Delighting: {delight_str}"
    )
    r_val = physics.get("relief_ratio", 0.0)
    surf_str = f"R = {r_val:.3f} -> {plan.get('surface_type', 'arbitrary').upper()} Meshing"
    print(
        f"  Topographic Relief:  Span: {physics.get('horizontal_span_m', 0):.1f}m  |  Delta Z: {physics.get('alt_span_m', 0):.1f}m  |  {surf_str}"
    )
    if usgs_stats:
        initial_rms = usgs_stats.get("initial_rms", 0.0)
        final_rms = usgs_stats.get("final_rms", 0.0)
        pct_imp = usgs_stats.get("rms_improvement_pct", 0.0)
        pts_init = usgs_stats.get("initial_points", 0)
        pts_final = usgs_stats.get("final_points", 0)
        print("--------------------------------------------------------------------------------")
        print(
            "  USGS 4-Pass Bundle:  Pass 1 (RU<=15) -> Pass 2 (PA<=3.0) -> Pass 3 (RE<=0.50) -> Pass 4 (Multiplicity>=2, <=10% prune)"
        )
        print(
            f"  Reprojection RMS:    Initial: {initial_rms:.3f} px  ->  Optimized: {final_rms:.3f} px  (RMS Reduction: {pct_imp:.1f}%)"
        )
        print(
            f"  Multi-ray Multiplicity: {pts_final:,} robust tie points locked in (pruned {pts_init - pts_final:,} fragile/outlier rays)"
        )
    print("=" * 80 + "\n", flush=True)
