# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""High-speed local NVMe/SSD scratch and staging management for cluster worker nodes."""

from __future__ import annotations

import ctypes
import errno
import json
import os
import re
import shutil
import socket
import stat
import string
import struct
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

_WIN32_DRIVE_REMOVABLE = 2
_WIN32_DRIVE_FIXED = 3
_WIN32_DRIVE_REMOTE = 4
_WIN32_DRIVE_CDROM = 5
_WIN32_STYPE_DISKTREE = 0x0
_WIN32_STYPE_SPECIAL = 0x80000000
_WIN32_BUILTIN_PROFILE_SHARES = frozenset({"users", "public"})

# Win32 IOCTL_STORAGE_QUERY_PROPERTY & STORAGE_BUS_TYPE constants (winioctl.h)
_IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
_FILE_SHARE_READ_WRITE = 0x00000001 | 0x00000002
_OPEN_EXISTING = 3
_WIN32_BUS_TYPE_1394 = 4
_WIN32_BUS_TYPE_USB = 7
_WIN32_BUS_TYPE_SD = 12
_WIN32_BUS_TYPE_MMC = 13
_EXTERNAL_STORAGE_BUS_TYPES = frozenset(
    {
        _WIN32_BUS_TYPE_1394,
        _WIN32_BUS_TYPE_USB,
        _WIN32_BUS_TYPE_SD,
        _WIN32_BUS_TYPE_MMC,
    }
)


def _parse_storage_device_descriptor(raw: bytes) -> tuple[bool, int] | None:
    """Parse ``(removable_media, bus_type)`` from a Win32 ``STORAGE_DEVICE_DESCRIPTOR`` buffer.

    Win32 ``STORAGE_DEVICE_DESCRIPTOR`` layout (``winioctl.h``):
    - offset 0..7:   ``Version`` (DWORD), ``Size`` (DWORD)
    - offset 8..11:  ``DeviceType`` (BYTE), ``DeviceTypeModifier`` (BYTE),
                     ``RemovableMedia`` (BOOLEAN, offset 10), ``CommandQueueing`` (BOOLEAN)
    - offset 12..27: ``VendorIdOffset``, ``ProductIdOffset``, ``ProductRevisionOffset``, ``SerialNumberOffset`` (DWORDs)
    - offset 28..31: ``BusType`` (STORAGE_BUS_TYPE / DWORD)
    """
    if not raw or len(raw) < 32:
        return None
    _ver, _sz, _dt, _dtm, rem_media, _cq, _v_off, _p_off, _r_off, _s_off, bus_type = struct.unpack_from(
        "<IIBBBBIIIII", raw, 0
    )
    return bool(rem_media), int(bus_type)


def _query_windows_drive_bus_info(drive_root: str) -> tuple[bool, int] | None:
    """Query Win32 ``IOCTL_STORAGE_QUERY_PROPERTY`` for ``drive_root`` without admin privileges.

    Returns ``(removable_media, bus_type)`` or ``None`` if unavailable (e.g. non-Windows or
    mocked/virtual drive where the device handle cannot be opened).
    """
    if sys.platform != "win32":
        return None
    cleaned = (drive_root or "").strip()
    if len(cleaned) < 2 or not cleaned[0].isalpha() or cleaned[1] != ":":
        return None
    try:
        windll = getattr(ctypes, "windll", None)
        kernel32 = getattr(windll, "kernel32", None)
        if kernel32 is None or not hasattr(ctypes, "c_void_p"):
            return None

        device_path = rf"\\.\{cleaned[0].upper()}:"
        create_file = kernel32.CreateFileW
        device_io_control = kernel32.DeviceIoControl
        close_handle = kernel32.CloseHandle

        create_file.restype = ctypes.c_void_p
        create_file.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        device_io_control.restype = ctypes.c_int
        device_io_control.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
        ]
        close_handle.argtypes = [ctypes.c_void_p]

        invalid_handle = ctypes.c_void_p(-1).value
        handle = create_file(device_path, 0, _FILE_SHARE_READ_WRITE, None, _OPEN_EXISTING, 0, None)
        if not isinstance(handle, int) or handle in (0, invalid_handle):
            return None

        try:
            query = struct.pack("<III", 0, 0, 0)  # StorageDeviceProperty, PropertyStandardQuery
            out_buf = ctypes.create_string_buffer(1024)
            bytes_ret = ctypes.c_uint32(0)
            ok = device_io_control(
                handle,
                _IOCTL_STORAGE_QUERY_PROPERTY,
                query,
                len(query),
                out_buf,
                len(out_buf),
                ctypes.byref(bytes_ret),
                None,
            )
            if not ok or bytes_ret.value < 32:
                return None
            return _parse_storage_device_descriptor(out_buf.raw[: bytes_ret.value])
        finally:
            close_handle(handle)
    except Exception:
        return None


def _extract_shared_drive_letters(
    shares: list[tuple[str, int, str]],
    system_drive: str = "C",
) -> frozenset[str]:
    """Return uppercase drive letters whose fixed volumes are exported via non-special SMB shares.

    Skips administrative/IPC/print shares (``STYPE_SPECIAL`` or non-disktree) and Windows built-in
    user profile shares (``Users``, ``Public``) on the OS system drive. Excludes any drive exported at
    its root (e.g. ``Data -> D:\\``) or any non-system drive hosting a persistent SMB disk share.
    """
    sys_clean = (system_drive or "C").strip()
    sys_letter = sys_clean[0].upper() if sys_clean and sys_clean[0].isalpha() else "C"
    excluded: set[str] = set()
    for netname, share_type, local_path in shares:
        stype_int = int(share_type)
        if (stype_int & _WIN32_STYPE_SPECIAL) != 0 or (stype_int & 0x0FFFFFFF) != _WIN32_STYPE_DISKTREE:
            continue
        lp = str(local_path or "").strip()
        if len(lp) < 2 or not lp[0].isalpha() or lp[1] != ":":
            continue
        letter = lp[0].upper()
        norm_rel = lp[2:].replace("/", "\\").strip("\\").lower()
        norm_net = str(netname or "").strip().lower()
        if norm_net in _WIN32_BUILTIN_PROFILE_SHARES and letter == sys_letter and norm_rel in ("users", "users\\public"):
            continue
        if norm_rel == "" or letter != sys_letter:
            excluded.add(letter)
    return frozenset(excluded)


def _query_windows_local_smb_shares() -> list[tuple[str, int, str]]:
    """Query local Windows SMB shares as ``(netname, share_type, local_path)`` without subprocess calls."""
    if sys.platform != "win32":
        return []
    windll = getattr(ctypes, "windll", None)
    netapi32 = getattr(windll, "netapi32", None)
    # Preserve test isolation when callers stub ctypes.windll with kernel32 only
    if netapi32 is None or not hasattr(ctypes, "Structure"):
        return []

    import ctypes.wintypes as wt

    class _ShareInfo2(ctypes.Structure):
        _fields_ = [
            ("shi2_netname", wt.LPWSTR),
            ("shi2_type", wt.DWORD),
            ("shi2_remark", wt.LPWSTR),
            ("shi2_permissions", wt.DWORD),
            ("shi2_max_uses", wt.DWORD),
            ("shi2_current_uses", wt.DWORD),
            ("shi2_path", wt.LPWSTR),
            ("shi2_passwd", wt.LPWSTR),
        ]

    buf = ctypes.c_void_p()
    entries_read = wt.DWORD()
    total_entries = wt.DWORD()
    resume_handle = wt.DWORD()
    try:
        rc = netapi32.NetShareEnum(
            None,
            2,
            ctypes.byref(buf),
            0xFFFFFFFF,
            ctypes.byref(entries_read),
            ctypes.byref(total_entries),
            ctypes.byref(resume_handle),
        )
        if rc == 0 and buf.value:
            arr = ctypes.cast(buf, ctypes.POINTER(_ShareInfo2))
            shares: list[tuple[str, int, str]] = []
            for idx in range(entries_read.value):
                entry = arr[idx]
                shares.append((str(entry.shi2_netname or ""), int(entry.shi2_type), str(entry.shi2_path or "")))
            return shares
    except Exception:
        pass
    finally:
        if buf.value:
            try:
                netapi32.NetApiBufferFree(buf)
            except Exception:
                pass

    # Fallback for non-admin sessions when NetShareEnum level 2 returns ERROR_ACCESS_DENIED (5)
    try:
        import winreg

        reg_shares: list[tuple[str, int, str]] = []
        reg_path = r"SYSTEM\CurrentControlSet\Services\LanmanServer\Shares"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path) as key:
            idx = 0
            while True:
                try:
                    val_name, raw_vals, _ = winreg.EnumValue(key, idx)
                    idx += 1
                except OSError:
                    break
                share_name = str(val_name or "")
                share_path = ""
                share_type = _WIN32_STYPE_DISKTREE
                if isinstance(raw_vals, (list, tuple)):
                    for item in raw_vals:
                        s_item = str(item)
                        if s_item.startswith("Path="):
                            share_path = s_item[5:]
                        elif s_item.startswith("Type="):
                            try:
                                share_type = int(s_item[5:])
                            except ValueError:
                                share_type = _WIN32_STYPE_DISKTREE
                        elif s_item.startswith("ShareName=") and s_item[10:]:
                            share_name = s_item[10:]
                if share_name or share_path:
                    reg_shares.append((share_name, share_type, share_path))
        return reg_shares
    except Exception:
        return []


def _is_fixed_local_windows_drive(drive_root: str) -> bool:
    """Return True when ``drive_root`` is an unshared internal fixed local volume.

    Rejects mapped SMB shares (``DRIVE_REMOTE``), removable flash/optical media,
    external USB/FireWire/SD/MMC drives (such as external USB SSD/NVMe enclosures that
    Windows reports as ``DRIVE_FIXED`` to ``GetDriveTypeW``), and internal drives
    exported as local SMB shares (e.g. ``D:\\`` shared as ``\\\\HOST\\DATA``).
    """
    if sys.platform != "win32":
        return True
    try:
        kernel32 = getattr(ctypes, "windll", None)
        if kernel32 is None:
            return True
        drive_type = int(kernel32.kernel32.GetDriveTypeW(drive_root))
        # Reject mapped network shares (4), removable media (2), and optical drives (5).
        # Note: DRIVE_NO_ROOT_DIR (1) only occurs alongside os.path.exists()==True under mocked tests.
        if drive_type in (_WIN32_DRIVE_REMOVABLE, _WIN32_DRIVE_REMOTE, _WIN32_DRIVE_CDROM):
            return False

        # External USB SSD/NVMe enclosures report DRIVE_FIXED (3) to GetDriveTypeW;
        # only query the physical storage bus type and local SMB share export status on DRIVE_FIXED volumes.
        if drive_type == _WIN32_DRIVE_FIXED:
            bus_info = _query_windows_drive_bus_info(drive_root)
            if bus_info is not None:
                removable_media, bus_type = bus_info
                if removable_media or bus_type in _EXTERNAL_STORAGE_BUS_TYPES:
                    return False
            shared_drives = _extract_shared_drive_letters(
                _query_windows_local_smb_shares(),
                system_drive=os.environ.get("SystemDrive", "C:"),
            )
            if drive_root and drive_root[0].upper() in shared_drives:
                return False
        return True
    except Exception:
        return True


def check_scratch_disk_headroom(scratch_dir: str, min_free_gb: float = 100.0) -> tuple[bool, float]:
    """Inspects available disk space on the target scratch volume.

    Args:
        scratch_dir: Target path to inspect for free storage headroom.
        min_free_gb: Minimum free space required in gigabytes (default: 100.0 GB).

    Returns:
        Tuple of (has_headroom: bool, free_gb: float).
    """
    if not scratch_dir or not str(scratch_dir).strip():
        return (False, 0.0)
    probe_dir = scratch_dir if os.path.exists(scratch_dir) else os.path.dirname(os.path.abspath(scratch_dir))
    while probe_dir and not os.path.exists(probe_dir):
        parent = os.path.dirname(probe_dir)
        if parent == probe_dir:
            break
        probe_dir = parent

    if not probe_dir or not os.path.exists(probe_dir):
        return (False, 0.0)

    try:
        usage = shutil.disk_usage(probe_dir)
        free_gb = usage.free / (1024**3)
        return (free_gb >= min_free_gb, free_gb)
    except Exception:
        return (False, 0.0)


def _is_linux_tmpfs_path(path: str) -> bool:
    """Return True if ``path`` resolves onto a RAM-backed ``tmpfs`` filesystem on Linux."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        target = os.path.realpath(path if os.path.exists(path) else os.path.dirname(os.path.abspath(path)))
        best_mount = ""
        best_fstype = ""
        with open("/proc/mounts", "r", encoding="utf-8", errors="ignore") as mf:
            for line in mf:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mnt_point = parts[1].replace("\\040", " ")
                fs_type = parts[2].lower()
                if target == mnt_point or (mnt_point == "/" or target.startswith(mnt_point.rstrip("/") + "/")):
                    if len(mnt_point) > len(best_mount):
                        best_mount = mnt_point
                        best_fstype = fs_type
        return best_fstype == "tmpfs"
    except OSError:
        return False


_SCRATCH_DIR_CACHE: dict[tuple[float, str], str] = {}


def clear_scratch_dir_cache() -> None:
    """Clear the cached scratch directory resolution (useful in tests and hot-plug scenarios)."""
    _SCRATCH_DIR_CACHE.clear()


def get_optimal_local_scratch_dir(min_free_gb: float = 100.0, use_cache: bool = False) -> str:
    """Dynamically discover and prepare the highest-capacity fast unshared local drive for scratch data.

    Prioritizes unshared fast non-system drives (e.g. D:, E:, G:) with the highest available free
    space to avoid filling the OS drive during massive out-of-core depth map and octree
    meshing passes, while skipping locally SMB-shared volumes. Falls back safely to the system drive or %TEMP%.

    Args:
        min_free_gb: Minimum desired free space threshold in gigabytes (default: 100.0 GB).
        use_cache: When True, reuse the previously verified writable scratch path for
            identical ``(min_free_gb, AUTOMETASHAPE_SCRATCH_DIR)`` inputs.

    Returns:
        Absolute normalized path to verified, writable local scratch directory.
    """
    env_scratch = os.environ.get("AUTOMETASHAPE_SCRATCH_DIR", "").strip()
    cache_key = (float(min_free_gb), env_scratch)
    if use_cache and cache_key in _SCRATCH_DIR_CACHE:
        cached = _SCRATCH_DIR_CACHE[cache_key]
        if os.path.isdir(cached):
            return cached

    candidate_dirs: list[str] = []
    if env_scratch:
        candidate_dirs.append(os.path.normpath(env_scratch))

    if sys.platform == "win32":
        sys_drive = os.environ.get("SystemDrive", "C:")[0].upper()
        drive_candidates: list[tuple[float, bool, str]] = []  # (free_gb, is_non_system, path)

        for letter in string.ascii_uppercase:
            drive_root = f"{letter}:\\"
            # Check Win32 GetDriveTypeW + bus type BEFORE os.path.exists() to avoid 15-30s hangs on offline mapped drives
            if not _is_fixed_local_windows_drive(drive_root):
                continue
            if os.path.exists(drive_root):
                try:
                    usage = shutil.disk_usage(drive_root)
                    free_gb = usage.free / (1024**3)
                    is_non_system = letter != sys_drive
                    target_folder = rf"{letter}:\AutoMetashape_Scratch"
                    drive_candidates.append((free_gb, is_non_system, target_folder))
                except Exception:
                    continue

        if drive_candidates:
            valid_non_system = sorted(
                [c for c in drive_candidates if c[1] and c[0] >= min_free_gb], key=lambda x: x[0], reverse=True
            )
            valid_system = sorted(
                [c for c in drive_candidates if not c[1] and c[0] >= min_free_gb], key=lambda x: x[0], reverse=True
            )
            under_threshold = sorted(
                [c for c in drive_candidates if c[0] < min_free_gb], key=lambda x: x[0], reverse=True
            )
            candidate_dirs.extend(c[2] for c in (valid_non_system + valid_system + under_threshold))
    else:
        raw_linux = ["/var/tmp", "/tmp", os.path.expanduser("~/AutoMetashape_Scratch")]
        if os.path.isdir("/mnt/scratch"):
            raw_linux.insert(0, "/mnt/scratch")
        ranked_linux: list[tuple[bool, float, str]] = []
        for cand in raw_linux:
            if not os.path.exists(cand) and not cand.endswith("AutoMetashape_Scratch"):
                continue
            probe_p = cand if os.path.exists(cand) else os.path.dirname(cand)
            if os.path.exists(probe_p):
                try:
                    u = shutil.disk_usage(probe_p)
                    f_gb = u.free / (1024**3)
                    is_disk = not _is_linux_tmpfs_path(probe_p)
                    target_p = (
                        cand if cand.endswith("AutoMetashape_Scratch") else os.path.join(cand, "AutoMetashape_Scratch")
                    )
                    ranked_linux.append((is_disk, f_gb, target_p))
                except Exception:
                    continue
        # Prefer disk-backed volumes before RAM-backed tmpfs, then highest free space
        ranked_linux.sort(key=lambda x: (x[0], x[1]), reverse=True)
        for _, _, p in ranked_linux:
            if p not in candidate_dirs:
                candidate_dirs.append(p)

    fallback = os.path.join(tempfile.gettempdir(), "AutoMetashape_Scratch")
    if fallback not in candidate_dirs:
        candidate_dirs.append(fallback)

    # Probe ranked candidates in priority order until one is writable (never drop straight to /tmp on a read-only mount)
    for candidate_dir in candidate_dirs:
        try:
            os.makedirs(candidate_dir, exist_ok=True)
            probe_file = os.path.join(candidate_dir, f".write_probe_{os.getpid()}.tmp")
            with open(probe_file, "w", encoding="utf-8") as f:
                f.write("probe")
            if os.path.isfile(probe_file):
                os.remove(probe_file)
            if len(candidate_dir) >= 2 and candidate_dir[1] == ":":
                selected = candidate_dir
            else:
                selected = os.path.abspath(candidate_dir)
            if use_cache:
                _SCRATCH_DIR_CACHE[cache_key] = selected
            return selected
        except Exception:
            continue

    selected_fallback = os.path.abspath(tempfile.gettempdir())
    if use_cache:
        _SCRATCH_DIR_CACHE[cache_key] = selected_fallback
    return selected_fallback


def get_psx_files_dir(psx_path: str) -> str:
    """Returns the associated .files directory for a .psx project path."""
    if psx_path.lower().endswith(".psx"):
        return psx_path[:-4] + ".files"
    return psx_path + ".files"


def _read_primary_chunk_id(project_zip_path: str) -> str | None:
    """Read the primary/active chunk ID from a Metashape ``project.zip`` archive."""
    if not project_zip_path or not os.path.isfile(project_zip_path):
        return None
    try:
        with zipfile.ZipFile(project_zip_path, "r") as zf:
            if "doc.xml" not in zf.namelist():
                return None
            xml_txt = zf.read("doc.xml").decode("utf-8", errors="replace")
    except Exception:
        return None

    try:
        root_elem = ET.fromstring(xml_txt)
        chunks_elem = root_elem.find("chunks")
        if chunks_elem is not None:
            chunk_ids = [
                str(c.attrib.get("id", "")).strip()
                for c in chunks_elem.findall("chunk")
                if str(c.attrib.get("id", "")).strip().isdigit()
            ]
            if chunk_ids:
                active_id = str(chunks_elem.attrib.get("active_id", "")).strip()
                return active_id if active_id in chunk_ids else chunk_ids[0]
    except Exception:
        pass

    chunks = re.findall(r'<chunk\s+id="(\d+)"\s+path="([^"]+)"\s*/>', xml_txt)
    if not chunks:
        return None
    chunk_ids = [cid for cid, _ in chunks]
    active_match = re.search(r'active_id="(\d+)"', xml_txt)
    if active_match and active_match.group(1) in chunk_ids:
        return active_match.group(1)
    return chunk_ids[0]


def reconcile_staged_psx_chunk_id(
    local_stage_dir: str,
    target_network_dir: str,
    project_name: str,
    target_chunk_id: str | None = None,
) -> tuple[bool, str | None, str | None]:
    """Re-index a single-chunk staged ``.psx`` to match the shared stub's chunk ID.

    When Metashape Worker runs a monolithic ``RunScript`` task against a shared ``.psx``
    stub (typically chunk ``0``), its C++ epilogue validates/closes that pre-loaded chunk
    directory after the script exits. If Stage-4 ICP bridging ran ``doc.mergeChunks()``
    and removed chunk ``0`` (leaving e.g. ``1/chunk.zip`` or ``3/chunk.zip``), syncing the
    staged project back deletes ``0/chunk.zip`` and triggers ``io-error: Can't open file:
    .../0/chunk.zip``, causing Metashape Server to retry an already-completed job forever.

    Must be invoked BEFORE deleting ``target_network_dir/<project_name>.files`` so the
    original stub chunk ID can be read accurately.

    Args:
        local_stage_dir: Directory containing the finalized ``.psx`` and ``.files`` folder.
        target_network_dir: Shared network output directory containing the pre-flight stub.
        project_name: Base project filename stem (without ``.psx``).
        target_chunk_id: Optional explicit target chunk ID (used in direct-storage mode when
            the original stub was already overwritten in place).

    Returns:
        Tuple of ``(reconciled, old_chunk_id, target_chunk_id)``.
    """
    if not local_stage_dir or not project_name:
        return False, None, None

    local_files_dir = get_psx_files_dir(os.path.join(local_stage_dir, f"{project_name}.psx"))
    local_pz = os.path.join(local_files_dir, "project.zip")
    if not os.path.isfile(local_pz):
        return False, None, None

    if target_chunk_id is not None and str(target_chunk_id).isdigit():
        target_id = str(target_chunk_id)
    else:
        net_pz = (
            os.path.join(get_psx_files_dir(os.path.join(target_network_dir, f"{project_name}.psx")), "project.zip")
            if target_network_dir
            else ""
        )
        target_id = _read_primary_chunk_id(net_pz) or "0"

    try:
        with zipfile.ZipFile(local_pz, "r") as zf:
            names = zf.namelist()
            if "doc.xml" not in names:
                return False, None, target_id
            xml_txt = zf.read("doc.xml").decode("utf-8", errors="replace")
            other_entries = [(n, zf.read(n)) for n in names if n != "doc.xml"]
    except Exception:
        return False, None, target_id

    try:
        root_elem = ET.fromstring(xml_txt)
        chunks_elem = root_elem.find("chunks")
        chunk_nodes = chunks_elem.findall("chunk") if chunks_elem is not None else []
    except Exception:
        return False, None, target_id

    if not chunk_nodes:
        return False, None, target_id

    for node in chunk_nodes:
        nid = str(node.attrib.get("id", ""))
        npath = str(node.attrib.get("path", "")).replace("\\", "/")
        if nid == target_id and npath == f"{target_id}/chunk.zip":
            return False, target_id, target_id

    active_attr = str(chunks_elem.attrib.get("active_id", "")) if chunks_elem is not None else ""
    target_node = next(
        (n for n in chunk_nodes if active_attr and str(n.attrib.get("id", "")) == active_attr),
        chunk_nodes[0],
    )
    old_id = str(target_node.attrib.get("id", ""))
    old_path = str(target_node.attrib.get("path", "")).replace("\\", "/")
    old_dir = old_path.split("/")[0] if "/" in old_path else ""
    if not old_dir.isdigit() or old_path != f"{old_dir}/chunk.zip":
        return False, old_id, target_id
    if old_id == target_id and old_dir == target_id:
        return False, old_id, target_id

    for other_node in chunk_nodes:
        if other_node is target_node:
            continue
        other_id = str(other_node.attrib.get("id", ""))
        other_path = str(other_node.attrib.get("path", "")).replace("\\", "/")
        other_dir = other_path.split("/")[0] if "/" in other_path else ""
        if other_id == target_id or other_dir == target_id:
            return False, old_id, target_id

    src_dir = os.path.join(local_files_dir, old_dir)
    dst_dir = os.path.join(local_files_dir, target_id)
    if not os.path.isdir(src_dir):
        return False, old_id, target_id

    target_node.attrib["id"] = target_id
    target_node.attrib["path"] = f"{target_id}/chunk.zip"
    if chunks_elem is not None:
        all_numeric_ids = [int(c.attrib["id"]) for c in chunk_nodes if str(c.attrib.get("id", "")).isdigit()]
        chunks_elem.attrib["next_id"] = str(max(all_numeric_ids, default=0) + 1)
        chunks_elem.attrib["active_id"] = target_id
    xml_body = ET.tostring(root_elem, encoding="unicode").replace(" />", "/>")
    new_xml = f'<?xml version="1.0" encoding="UTF-8"?>\n{xml_body}\n'

    renamed = False
    dst_bak = f"{dst_dir}.reconcile_bak_{os.getpid()}"
    backed_up_dst = False
    tmp_pz = f"{local_pz}.reconcile.{os.getpid()}.tmp"
    try:
        if old_dir != target_id:
            if os.path.isdir(dst_bak):
                shutil.rmtree(dst_bak, ignore_errors=True)
            if os.path.isdir(dst_dir):
                _rename_with_retry(dst_dir, dst_bak)
                backed_up_dst = True
            _rename_with_retry(src_dir, dst_dir)
            renamed = True

        with zipfile.ZipFile(tmp_pz, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("doc.xml", new_xml.encode("utf-8"))
            for name, payload in other_entries:
                zf.writestr(name, payload)
        _replace_with_retry(tmp_pz, local_pz)
        if backed_up_dst and os.path.isdir(dst_bak):
            shutil.rmtree(dst_bak, ignore_errors=True)
        return True, old_id, target_id
    except Exception:
        if os.path.isfile(tmp_pz):
            try:
                os.remove(tmp_pz)
            except OSError:
                pass
        if renamed and os.path.isdir(dst_dir) and not os.path.exists(src_dir):
            try:
                os.rename(dst_dir, src_dir)
            except OSError:
                pass
        if backed_up_dst and os.path.isdir(dst_bak) and not os.path.exists(dst_dir):
            try:
                os.rename(dst_bak, dst_dir)
            except OSError:
                pass
        return False, old_id, target_id


def _is_disk_full_error(exc: BaseException) -> bool:
    """Return True if ``exc`` (or a wrapped shutil/cause error) represents ENOSPC or Win32 Error 112."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if getattr(cur, "errno", None) == errno.ENOSPC or getattr(cur, "winerror", None) == 112:
            return True
        msg = str(cur)
        if "[WinError 112]" in msg or "[Errno 28]" in msg or "There is not enough space on the disk" in msg:
            return True
        for child_attr in ("__cause__", "__context__"):
            child = getattr(cur, child_attr, None)
            if isinstance(child, BaseException):
                stack.append(child)
    return False


def _norm_resolved_path(path: str) -> str:
    p = path.replace("/", "\\") if os.name == "nt" else path
    low = p.lower()
    if low.startswith("\\\\?\\unc\\"):
        p = "\\\\" + p[8:]
    elif low.startswith("\\\\?\\"):
        p = p[4:]
    normed = os.path.normcase(os.path.normpath(p))
    drv, tail = os.path.splitdrive(normed)
    if drv and not tail:
        normed = drv + os.sep
    return normed


def _is_contained_dir(root_real: str, cand_real: str) -> bool:
    try:
        r_norm = _norm_resolved_path(root_real)
        c_norm = _norm_resolved_path(cand_real)
        return os.path.commonpath([r_norm, c_norm]) == r_norm
    except ValueError:
        return False


def _safe_norm_realpath(path: str) -> str:
    try:
        resolved = os.path.realpath(path)
    except OSError:
        resolved = os.path.abspath(path)
    return _norm_resolved_path(resolved)


def _is_safe_real_subdir(
    cur_root_real: str,
    root_real: str,
    child_name: str,
    child_path: str,
    seen_real: set[str],
) -> bool:
    if os.path.islink(child_path):
        return False
    cur_norm = _norm_resolved_path(cur_root_real)
    root_norm = _norm_resolved_path(root_real)
    try:
        child_real = _norm_resolved_path(os.path.realpath(child_path))
    except OSError:
        return False
    expected_real = _norm_resolved_path(os.path.join(cur_norm, child_name))
    if child_real != expected_real or not _is_contained_dir(root_norm, child_real) or child_real in seen_real:
        return False
    seen_real.add(child_real)
    return True


def _make_safe_copytree_ignore(root_dir: str, base_ignore=None):
    """Wrap a shutil.copytree ignore callable to block symlink and NTFS junction traversal."""
    root_real = _safe_norm_realpath(root_dir)
    seen_real: set[str] = {root_real}

    def _ignore(cur_dir: str, names: list[str]) -> set[str]:
        ignored = set(base_ignore(cur_dir, names)) if base_ignore is not None else set()
        try:
            cur_real = _norm_resolved_path(os.path.realpath(cur_dir))
        except OSError:
            return set(names)
        for name in sorted(names):
            if name in ignored:
                continue
            child = os.path.join(cur_dir, name)
            if os.path.islink(child):
                ignored.add(name)
                continue
            if os.path.isdir(child) and not _is_safe_real_subdir(cur_real, root_real, name, child, seen_real):
                ignored.add(name)
        return ignored

    return _ignore


def _calc_staged_payload_bytes(local_stage_dir: str) -> int:
    """Calculate total size of non-transient payload files inside ``local_stage_dir``."""
    total = 0
    root_real = _safe_norm_realpath(local_stage_dir)
    seen_real: set[str] = {root_real}
    for root, dirs, files in os.walk(local_stage_dir):
        cur_root_real = _safe_norm_realpath(root)
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            d_path = os.path.join(root, d)
            if _is_safe_real_subdir(cur_root_real, root_real, d, d_path, seen_real):
                kept_dirs.append(d)
        dirs[:] = kept_dirs
        for fname in files:
            low = fname.lower()
            if low == "lock" or low == "model.tmp" or low.endswith(".tmp"):
                continue
            fpath = os.path.join(root, fname)
            if os.path.islink(fpath):
                continue
            try:
                total += os.path.getsize(fpath)
            except OSError:
                pass
    return total


def _resolve_local_smb_unc(path: str) -> str:
    """Resolve a loopback/local-host Windows SMB UNC path to its local filesystem target."""
    if sys.platform != "win32" or not isinstance(path, str):
        return path
    raw = path.strip()
    if not raw:
        return path
    norm_fwd = raw.replace("\\", "/")
    if norm_fwd.startswith("//?/UNC/"):
        norm_fwd = "//" + norm_fwd[8:]
    elif norm_fwd.startswith("//?/"):
        return path
    if not norm_fwd.startswith("//"):
        return path
    parts = [p for p in norm_fwd.split("/") if p]
    if len(parts) < 2:
        return path
    host_l = parts[0].lower()
    share_l = parts[1].lower()
    rest = parts[2:]

    local_names = {"localhost", "127.0.0.1", "::1"}
    for cand in (os.environ.get("COMPUTERNAME"), socket.gethostname()):
        if cand:
            cl = cand.strip().lower()
            local_names.add(cl)
            local_names.add(cl.split(".", 1)[0])
    if host_l not in local_names:
        try:
            _, _, ip_list = socket.gethostbyname_ex(socket.gethostname())
            local_names.update(ip.lower() for ip in ip_list if ip)
        except OSError:
            pass
    if host_l not in local_names:
        return path

    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Services\LanmanServer\Shares",
        ) as key:
            idx = 0
            while True:
                try:
                    val_name, val_data, _ = winreg.EnumValue(key, idx)
                    idx += 1
                except OSError:
                    break
                if str(val_name).strip().lower() != share_l:
                    continue
                if isinstance(val_data, (list, tuple)):
                    for item in val_data:
                        s_item = str(item)
                        if s_item.lower().startswith("path="):
                            share_root = s_item.split("=", 1)[1].strip()
                            if share_root:
                                resolved = os.path.join(share_root, *rest) if rest else share_root
                                return os.path.normpath(resolved)
    except OSError:
        pass
    return path


def _is_same_physical_dir(dir_a: str, dir_b: str) -> bool:
    """Return True if ``dir_a`` and ``dir_b`` refer to the same physical directory (including local SMB shares)."""
    res_a = _resolve_local_smb_unc(dir_a)
    res_b = _resolve_local_smb_unc(dir_b)
    try:
        if os.path.exists(res_a) and os.path.exists(res_b) and os.path.samefile(res_a, res_b):
            return True
    except OSError:
        pass
    return os.path.normcase(os.path.realpath(res_a)) == os.path.normcase(os.path.realpath(res_b))


def _is_transient_win_lock_error(exc: OSError) -> bool:
    """Return True if ``exc`` is a transient Windows AV/handle sharing error (WinError 5/32)."""
    if _is_disk_full_error(exc):
        return False
    if getattr(exc, "winerror", None) in (5, 32):
        return True
    if isinstance(exc, PermissionError):
        return True
    return getattr(exc, "errno", None) in (errno.EACCES, errno.EPERM, errno.EBUSY)


def _retry_fs_op(fn, src: str, dst: str, delays: tuple[float, ...] = (0.2, 0.5, 1.0, 2.0)) -> None:
    """Execute ``fn(src, dst)`` retrying transient WinError 5/32 sharing locks (never swallowing ENOSPC)."""
    last_err: OSError | None = None
    for delay_s in (*delays, 0.0):
        try:
            fn(src, dst)
            return
        except OSError as exc:
            last_err = exc
            if _is_disk_full_error(exc) or not _is_transient_win_lock_error(exc) or delay_s <= 0.0:
                raise
            time.sleep(delay_s)
    if last_err is not None:
        raise last_err


def _rename_with_retry(src: str, dst: str, delays: tuple[float, ...] = (0.2, 0.5, 1.0, 2.0)) -> None:
    """Rename path with transient WinError 5/32 retries."""
    _retry_fs_op(os.rename, src, dst, delays=delays)


def _replace_with_retry(src: str, dst: str, delays: tuple[float, ...] = (0.2, 0.5, 1.0, 2.0)) -> None:
    """Atomically replace destination file with transient WinError 5/32 retries."""
    _retry_fs_op(os.replace, src, dst, delays=delays)


def _replace_file_cross_volume_safe(s_file: str, d_file: str, target_root: str) -> None:
    """Atomically move ``s_file`` over ``d_file``, clearing read-only flags and handling EXDEV."""
    try:
        _replace_with_retry(s_file, d_file)
        return
    except OSError as exc:
        if os.path.isfile(d_file) and (getattr(exc, "winerror", None) == 5 or isinstance(exc, PermissionError)):
            try:
                os.chmod(d_file, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
            _replace_with_retry(s_file, d_file)
            return
        if getattr(exc, "errno", None) == errno.EXDEV or getattr(exc, "winerror", None) == 17:
            os.makedirs(target_root, exist_ok=True)
            tmp_dst = f"{d_file}.xvol_{os.getpid()}.tmp"
            try:
                shutil.copy2(s_file, tmp_dst)
                if os.path.isfile(d_file):
                    try:
                        os.chmod(d_file, stat.S_IWRITE | stat.S_IREAD)
                    except OSError:
                        pass
                _replace_with_retry(tmp_dst, d_file)
                try:
                    os.remove(s_file)
                except OSError:
                    pass
                return
            except Exception:
                if os.path.isfile(tmp_dst):
                    try:
                        os.remove(tmp_dst)
                    except OSError:
                        pass
                raise
        raise


def _unlink_link_or_junction(path: str) -> None:
    """Remove a symlink or NTFS junction without traversing into its target."""
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    try:
        os.unlink(path)
    except OSError:
        os.rmdir(path)


def _rmtree_safe_local(dir_path: str, root_real: str, expected_real: str | None = None) -> None:
    """Recursively remove a real local directory while unlinking any junctions/symlinks without traversal."""
    if os.path.islink(dir_path):
        _unlink_link_or_junction(dir_path)
        return
    try:
        cur_real = _safe_norm_realpath(dir_path)
    except OSError:
        cur_real = ""
    if not cur_real or not _is_contained_dir(root_real, cur_real):
        _unlink_link_or_junction(dir_path)
        return
    if expected_real is not None and cur_real != _norm_resolved_path(expected_real):
        _unlink_link_or_junction(dir_path)
        return

    seen: set[str] = {cur_real}
    visited_dirs: list[str] = []
    for walk_root, dirs, files in os.walk(dir_path, topdown=True):
        walk_real = _safe_norm_realpath(walk_root)
        kept: list[str] = []
        for d in sorted(dirs):
            d_path = os.path.join(walk_root, d)
            if _is_safe_real_subdir(walk_real, root_real, d, d_path, seen):
                kept.append(d)
                visited_dirs.append(d_path)
            else:
                try:
                    _unlink_link_or_junction(d_path)
                except OSError:
                    pass
        dirs[:] = kept
        for fname in files:
            fp = os.path.join(walk_root, fname)
            try:
                os.chmod(fp, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
            try:
                os.unlink(fp)
            except OSError:
                pass
    for d_path in reversed(visited_dirs):
        try:
            os.chmod(d_path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        os.rmdir(d_path)
    try:
        os.chmod(dir_path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    os.rmdir(dir_path)


def _ensure_safe_dest_dir(dst_root: str, dst_root_real: str, rel_dir: str) -> str:
    """Ensure ``dst_root/rel_dir`` exists as real local directories, clearing symlinks/junctions/files."""
    if not rel_dir or rel_dir in (".", ""):
        return dst_root
    cur = dst_root
    cur_real = dst_root_real
    parts = [p for p in rel_dir.replace("\\", "/").split("/") if p and p != "."]
    for part in parts:
        cur = os.path.join(cur, part)
        expected_real = _norm_resolved_path(os.path.join(cur_real, part))
        if os.path.islink(cur):
            _unlink_link_or_junction(cur)
        elif os.path.isdir(cur):
            cand_real = _safe_norm_realpath(cur)
            if cand_real != expected_real or not _is_contained_dir(dst_root_real, cand_real):
                _unlink_link_or_junction(cur)
        elif os.path.lexists(cur):
            try:
                os.chmod(cur, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
            os.remove(cur)
        if not os.path.isdir(cur):
            os.makedirs(cur, exist_ok=True)
        cur_real = expected_real
    return cur


def _merge_tree_atomic(src_tree: str, dst_dir: str) -> None:
    """Atomically move/replace files bottom-up from ``src_tree`` into locked ``dst_dir`` and prune stale entries."""
    os.makedirs(dst_dir, exist_ok=True)
    dst_root_real = _safe_norm_realpath(dst_dir)
    expected_rel_files: set[str] = set()
    expected_rel_dirs: set[str] = set()

    src_root_real = _safe_norm_realpath(src_tree)
    seen_src: set[str] = {src_root_real}
    src_entries: list[tuple[str, list[str], list[str]]] = []
    for root, dirs, files in os.walk(src_tree, topdown=True):
        cur_src_real = _safe_norm_realpath(root)
        kept_src: list[str] = []
        for d in sorted(dirs):
            d_path = os.path.join(root, d)
            if _is_safe_real_subdir(cur_src_real, src_root_real, d, d_path, seen_src):
                kept_src.append(d)
        dirs[:] = kept_src
        src_entries.append((root, list(kept_src), list(files)))

    # 1. Top-down directory prep: clear junctions/symlinks/colliding files before creating real subdirs
    for root, dirs, _files in src_entries:
        rel_root = os.path.relpath(root, src_tree)
        rel_norm = "" if rel_root in (".", "") else rel_root
        if rel_norm:
            expected_rel_dirs.add(os.path.normcase(rel_norm))
        for dname in dirs:
            d_rel = os.path.join(rel_norm, dname) if rel_norm else dname
            expected_rel_dirs.add(os.path.normcase(d_rel))
        _ensure_safe_dest_dir(dst_dir, dst_root_real, rel_norm)

    # 2. Bottom-up file replacement so leaf assets publish before root manifests (e.g. project.zip)
    for root, _dirs, files in reversed(src_entries):
        rel_root = os.path.relpath(root, src_tree)
        rel_norm = "" if rel_root in (".", "") else rel_root
        target_root = dst_dir if not rel_norm else os.path.join(dst_dir, rel_norm)
        target_root_real = _safe_norm_realpath(target_root)
        for fname in sorted(files):
            s_file = os.path.join(root, fname)
            if os.path.islink(s_file):
                continue
            d_file = os.path.join(target_root, fname)
            if os.path.islink(d_file):
                _unlink_link_or_junction(d_file)
            elif os.path.isdir(d_file):
                expected_df_real = _norm_resolved_path(os.path.join(target_root_real, fname))
                _rmtree_safe_local(d_file, dst_root_real, expected_real=expected_df_real)
            _replace_file_cross_volume_safe(s_file, d_file, target_root)
            f_rel = os.path.join(rel_norm, fname) if rel_norm else fname
            expected_rel_files.add(os.path.normcase(f_rel))

    seen_dst: set[str] = {dst_root_real}
    dst_dirs_to_check: list[tuple[str, str]] = []
    for root, dirs, files in os.walk(dst_dir, topdown=True):
        cur_dst_real = _safe_norm_realpath(root)
        rel_root = os.path.relpath(root, dst_dir)
        rel_norm = "" if rel_root in (".", "") else rel_root
        kept_dst: list[str] = []
        for d in sorted(dirs):
            d_path = os.path.join(root, d)
            if _is_safe_real_subdir(cur_dst_real, dst_root_real, d, d_path, seen_dst):
                kept_dst.append(d)
                d_rel = os.path.normcase(os.path.join(rel_norm, d) if rel_norm else d)
                dst_dirs_to_check.append((d_path, d_rel))
        dirs[:] = kept_dst
        for fname in files:
            if fname.lower() == "lock":
                continue
            f_rel = os.path.normcase(os.path.join(rel_norm, fname) if rel_norm else fname)
            if f_rel not in expected_rel_files:
                stale_fp = os.path.join(root, fname)
                try:
                    os.chmod(stale_fp, stat.S_IWRITE | stat.S_IREAD)
                except OSError:
                    pass
                try:
                    os.remove(stale_fp)
                except OSError:
                    pass

    for d_path, d_rel in reversed(dst_dirs_to_check):
        if d_rel not in expected_rel_dirs:
            try:
                os.chmod(d_path, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
            try:
                os.rmdir(d_path)
            except OSError:
                pass


def _sync_directory_atomic(s_path: str, d_path: str, uniq_tag: str, ignore_fn) -> None:
    """Copy a staging directory to ``d_path`` via sibling temp-dir swap with per-file atomic fallback."""
    tmp_d = f"{d_path}.sync_new_{uniq_tag}"
    old_d = f"{d_path}.sync_old_{uniq_tag}"
    if os.path.exists(tmp_d):
        shutil.rmtree(tmp_d, ignore_errors=True)
    try:
        shutil.copytree(s_path, tmp_d, dirs_exist_ok=True, ignore=_make_safe_copytree_ignore(s_path, ignore_fn))
    except Exception:
        shutil.rmtree(tmp_d, ignore_errors=True)
        raise

    moved_old = False
    try:
        if os.path.isdir(d_path):
            if os.path.exists(old_d):
                shutil.rmtree(old_d, ignore_errors=True)
            _rename_with_retry(d_path, old_d)
            moved_old = True
        _rename_with_retry(tmp_d, d_path)
        if os.path.isdir(old_d):
            shutil.rmtree(old_d, ignore_errors=True)
    except OSError as e_swap:
        if _is_disk_full_error(e_swap) or not os.path.isdir(tmp_d):
            shutil.rmtree(tmp_d, ignore_errors=True)
            if moved_old and os.path.isdir(old_d) and not os.path.exists(d_path):
                try:
                    _rename_with_retry(old_d, d_path)
                except OSError:
                    pass
            raise

        if not moved_old:
            # Directory handle locked on target prevented d_path -> old_d; merge per-file atomically
            try:
                _merge_tree_atomic(tmp_d, d_path)
            finally:
                shutil.rmtree(tmp_d, ignore_errors=True)
        else:
            shutil.rmtree(tmp_d, ignore_errors=True)
            try:
                shutil.copytree(
                    s_path, d_path, dirs_exist_ok=True, ignore=_make_safe_copytree_ignore(s_path, ignore_fn)
                )
                if os.path.isdir(old_d):
                    shutil.rmtree(old_d, ignore_errors=True)
            except Exception:
                if os.path.isdir(d_path):
                    shutil.rmtree(d_path, ignore_errors=True)
                if os.path.isdir(old_d) and not os.path.exists(d_path):
                    try:
                        _rename_with_retry(old_d, d_path)
                    except OSError:
                        pass
                raise


def _as_float_or_none(val: Any) -> float | None:
    try:
        if val is None or isinstance(val, bool):
            return None
        num = float(val)
        return num if num == num else None
    except (TypeError, ValueError):
        return None


def snapshot_completed_status(target_dir: str, status_path: str | None = None) -> dict[str, Any] | None:
    """Capture a read-only snapshot of an existing completed ``_autometashape_status.json`` sidecar."""
    cand = status_path or os.path.join(target_dir, "_autometashape_status.json")
    if not cand or not os.path.isfile(cand):
        return None
    try:
        mtime = float(os.path.getmtime(cand))
        with open(cand, "r", encoding="utf-8") as sf:
            data = json.load(sf)
        if not isinstance(data, dict):
            return None
        if str(data.get("status", "")).strip().lower() != "completed":
            return None
        return {
            "mtime": mtime,
            "timestamp": _as_float_or_none(data.get("timestamp")),
            "run_id": str(data.get("run_id") or "").strip(),
            "worker_node": str(data.get("worker_node") or "").strip(),
        }
    except Exception:
        return None


def is_superseded_by_newer_completion(
    target_dir: str,
    initial_completed: dict[str, Any] | None,
    run_id: str | None = None,
    status_path: str | None = None,
) -> tuple[bool, str]:
    """Return ``(True, reason)`` if ``target_dir`` was completed by a newer run after this run started."""
    cur = snapshot_completed_status(target_dir, status_path=status_path)
    if cur is None:
        return False, ""
    if run_id and cur["run_id"] and cur["run_id"] == run_id:
        return False, ""
    cur_worker = cur["worker_node"] or "unknown"
    cur_run = cur["run_id"] or "legacy"
    if initial_completed is None:
        return (
            True,
            f"target completed by '{cur_worker}' (run_id={cur_run}) while this run was in progress",
        )
    init_run = str(initial_completed.get("run_id") or "").strip()
    run_id_changed = bool(cur["run_id"]) and cur["run_id"] != init_run
    init_ts = _as_float_or_none(initial_completed.get("timestamp"))
    ts_advanced = cur["timestamp"] is not None and (init_ts is None or cur["timestamp"] > init_ts + 1e-3)
    init_mtime = _as_float_or_none(initial_completed.get("mtime")) or 0.0
    mtime_advanced = cur["mtime"] > init_mtime + 1e-3
    if run_id_changed or ts_advanced or mtime_advanced:
        return (
            True,
            f"target superseded by newer completed run on '{cur_worker}' (run_id={cur_run})",
        )
    return False, ""


def sync_staged_project_to_network(
    local_stage_dir: str,
    target_network_dir: str,
    *,
    run_id: str | None = None,
    initial_completed_snapshot: dict[str, Any] | None = None,
    status_path: str | None = None,
) -> bool:
    """Synchronizes finalized project and deliverables from local NVMe scratch to central network storage.

    Transfers all deliverables, models, textures, reports, and the consolidated ``.psx`` + ``.files``
    archive back to the shared storage root atomically (copying directories to a temporary sibling
    directory before swapping, checking target headroom, and publishing ``.psx`` last so a mid-transfer
    SMB error or Win32 Error 112 never destroys the previous valid checkpoint), then cleans up local scratch.
    """
    if not os.path.isdir(local_stage_dir):
        return False

    if _is_same_physical_dir(local_stage_dir, target_network_dir):
        return True

    if run_id is not None:
        superseded, reason = is_superseded_by_newer_completion(
            target_network_dir,
            initial_completed_snapshot,
            run_id=run_id,
            status_path=status_path,
        )
        if superseded:
            print(
                f"[Staging Guard] Refusing to overwrite '{target_network_dir}': {reason}.",
                file=sys.stderr,
                flush=True,
            )
            return False

    os.makedirs(target_network_dir, exist_ok=True)
    raw_host = (os.environ.get("COMPUTERNAME") or "").strip() or socket.gethostname() or "node"
    host_tag = re.sub(r"[^0-9A-Za-z_-]", "_", raw_host)[:24] or "node"
    uniq_tag = f"{host_tag}_{os.getpid()}"

    try:
        # Pre-check target filesystem capacity before overwriting or staging large payloads.
        # Atomic sibling directory swap (.sync_new_*) temporarily holds both old and new trees.
        needed_bytes = _calc_staged_payload_bytes(local_stage_dir)
        has_existing_dir = any(
            os.path.isdir(os.path.join(local_stage_dir, it)) and os.path.isdir(os.path.join(target_network_dir, it))
            for it in os.listdir(local_stage_dir)
        )
        required_bytes = (needed_bytes * 2) if has_existing_dir else needed_bytes
        if required_bytes > 0:
            try:
                free_bytes = shutil.disk_usage(target_network_dir).free
                if free_bytes < required_bytes:
                    raise OSError(
                        errno.ENOSPC,
                        f"Insufficient free space on '{target_network_dir}' "
                        f"(need {required_bytes} B, free {free_bytes} B)",
                    )
            except OSError as e_du:
                if _is_disk_full_error(e_du):
                    raise

        # Pre-clean any lingering local lock files before network transfer
        stage_clean_real = _safe_norm_realpath(local_stage_dir)
        seen_clean: set[str] = {stage_clean_real}
        for root, dirs, files in os.walk(local_stage_dir):
            cur_clean_real = _safe_norm_realpath(root)
            kept_clean: list[str] = []
            for d in sorted(dirs):
                d_path = os.path.join(root, d)
                if _is_safe_real_subdir(cur_clean_real, stage_clean_real, d, d_path, seen_clean):
                    kept_clean.append(d)
            dirs[:] = kept_clean
            for fname in files:
                if fname.lower() == "lock":
                    try:
                        os.remove(os.path.join(root, fname))
                    except Exception:
                        pass

        ignore_transient = shutil.ignore_patterns("lock", "LOCK", "model.tmp", "*.tmp", "*.TMP")
        items = os.listdir(local_stage_dir)
        psx_items = [it for it in items if it.lower().endswith(".psx")]
        other_items = [it for it in items if it not in psx_items]

        # 1. Copy deliverables & .files directories (atomic sibling copy-then-swap)
        top_seen_sync: set[str] = {stage_clean_real}
        for item in other_items:
            s_path = os.path.join(local_stage_dir, item)
            d_path = os.path.join(target_network_dir, item)

            if os.path.isdir(s_path):
                if not _is_safe_real_subdir(stage_clean_real, stage_clean_real, item, s_path, top_seen_sync):
                    continue
                _sync_directory_atomic(s_path, d_path, uniq_tag, ignore_transient)
            elif os.path.islink(s_path):
                continue
            else:
                low_item = item.lower()
                if not low_item.endswith(".tmp") and low_item != "lock":
                    tmp_file = f"{d_path}.sync_tmp_{uniq_tag}"
                    try:
                        shutil.copy2(s_path, tmp_file)
                    except Exception:
                        if os.path.isfile(tmp_file):
                            try:
                                os.remove(tmp_file)
                            except OSError:
                                pass
                        raise
                    try:
                        _replace_with_retry(tmp_file, d_path)
                        if low_item == "_autometashape_status.json":
                            from autometashape.ipc.protocol import mark_path_hidden

                            mark_path_hidden(d_path)
                    except OSError:
                        if os.path.isfile(tmp_file):
                            try:
                                os.remove(tmp_file)
                            except OSError:
                                pass
                        raise

        # 2. Publish .psx manifest(s) LAST via atomic temp replace so .psx never points at partial .files
        for item in psx_items:
            s_path = os.path.join(local_stage_dir, item)
            d_path = os.path.join(target_network_dir, item)
            if os.path.islink(s_path):
                continue
            if os.path.isfile(s_path):
                tmp_psx = f"{d_path}.sync_tmp_{uniq_tag}"
                try:
                    shutil.copy2(s_path, tmp_psx)
                    _replace_with_retry(tmp_psx, d_path)
                except Exception:
                    if os.path.isfile(tmp_psx):
                        try:
                            os.remove(tmp_psx)
                        except OSError:
                            pass
                    raise

        # Cleanup local staging directory upon verified completion
        try:
            shutil.rmtree(local_stage_dir, ignore_errors=True)
        except Exception:
            pass

        return True
    except Exception as e:
        print(f"[ERROR] Failed to synchronize staged project to network share: {e}", file=sys.stderr)
        return False
