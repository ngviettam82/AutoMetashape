# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Hardware, network IP, and executable discovery across workstation environments."""

from __future__ import annotations

import ctypes
import ipaddress
import json
import os
import re
import shutil
import socket
import string
import subprocess
import sys
import tempfile
import unicodedata
from typing import Any


def _get_metashape_home_candidates() -> list[str]:
    """Return operator-specified Metashape home directories from environment variables."""
    dirs: list[str] = []
    for key in ("AUTOMETASHAPE_METASHAPE_HOME", "METASHAPE_HOME"):
        val = os.environ.get(key, "").strip().strip('"')
        if val and os.path.isdir(val):
            dirs.append(os.path.normpath(val))
    return dirs


def _is_fixed_local_drive_fast(drive_letter: str) -> bool:
    """Return True if ``drive_letter`` is a fixed local Windows drive without touching SMB/network I/O."""
    if sys.platform != "win32":
        return True
    try:
        windll = getattr(ctypes, "windll", None)
        kernel32 = getattr(windll, "kernel32", None)
        if kernel32 is None:
            return True
        # DRIVE_FIXED = 3; rejects DRIVE_NO_ROOT_DIR (1), DRIVE_REMOVABLE (2), DRIVE_REMOTE (4), DRIVE_CDROM (5)
        return int(kernel32.GetDriveTypeW(f"{drive_letter.upper()}:\\")) == 3
    except Exception:
        return True


def get_local_hostname() -> str:
    """Return the local host machine name cross-platform (Windows, Linux, macOS)."""
    name = (os.environ.get("COMPUTERNAME") or "").strip()
    if name:
        return name
    try:
        host = socket.gethostname().strip()
        if host:
            return host
    except Exception:
        pass
    return "unknown"


def is_healthy_online_worker(worker: Any) -> bool:
    """Return True if a Metashape Server worker record is online and not marked aborted."""
    if not isinstance(worker, dict):
        return False
    state = str(worker.get("state", "")).strip().lower()
    return state not in ("offline", "aborted", "disconnected") and not bool(worker.get("aborted"))


def find_metashape_path() -> str | None:
    """Locate Agisoft Metashape Pro executable dynamically across platforms."""
    # 0. Explicit operator environment override
    for env_key in ("AUTOMETASHAPE_METASHAPE_PATH", "METASHAPE_EXE"):
        env_val = os.environ.get(env_key, "").strip().strip('"')
        if env_val and os.path.isfile(env_val):
            return os.path.normpath(env_val)

    for home_dir in _get_metashape_home_candidates():
        for rel_bin in (
            "metashape.exe",
            "metashape",
            "metashape.sh",
            "MetashapePro",
            os.path.join("Contents", "MacOS", "MetashapePro"),
            "photoscan.exe",
        ):
            cand = os.path.normpath(os.path.join(home_dir, rel_bin))
            if os.path.isfile(cand):
                return cand

    # 1. Bundled relative to current Python if running inside Metashape's embedded Python
    py_dir = os.path.dirname(sys.executable)
    for rel_cand in (
        os.path.join(py_dir, "..", "metashape.exe"),
        os.path.join(py_dir, "..", "metashape"),
        os.path.join(py_dir, "..", "..", "metashape"),
        os.path.join(py_dir, "..", "..", "metashape.sh"),
    ):
        candidate = os.path.normpath(rel_cand)
        if os.path.isfile(candidate):
            return candidate

    # 2. Check system PATH
    for name in ("metashape", "metashape.exe", "photoscan", "photoscan.exe"):
        p = shutil.which(name)
        if p and os.path.isfile(p):
            return p

    # 3. Dynamic Windows environment paths
    if sys.platform == "win32":
        env_dirs = [
            os.environ.get("PROGRAMFILES"),
            os.environ.get("ProgramW6432"),
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("LOCALAPPDATA"),
        ]
        subpaths = [
            os.path.join("Agisoft", "Metashape Pro", "metashape.exe"),
            os.path.join("Agisoft", "PhotoScan Pro", "photoscan.exe"),
            os.path.join("Programs", "Agisoft", "Metashape Pro", "metashape.exe"),
        ]
        for base in env_dirs:
            if base:
                for sub in subpaths:
                    full_p = os.path.join(base, sub)
                    if os.path.isfile(full_p):
                        return full_p

        # Dynamic drive scanning (check GetDriveTypeW first to avoid 15-30s SMB hangs on offline shares)
        for drive in string.ascii_uppercase:
            if not _is_fixed_local_drive_fast(drive):
                continue
            for sub in (
                rf"{drive}:\Program Files\Agisoft\Metashape Pro\metashape.exe",
                rf"{drive}:\Program Files (x86)\Agisoft\Metashape Pro\metashape.exe",
                rf"{drive}:\Agisoft\Metashape Pro\metashape.exe",
            ):
                if os.path.isfile(sub):
                    return sub

    elif sys.platform == "darwin":
        cand = "/Applications/MetashapePro.app/Contents/MacOS/MetashapePro"
        if os.path.isfile(cand):
            return cand
    else:
        # Linux standard locations
        for cand in (
            "/opt/metashape-pro/metashape.sh",
            "/opt/metashape-pro/metashape",
            "/usr/local/bin/metashape",
            "/usr/bin/metashape",
        ):
            if os.path.isfile(cand):
                return cand

    return None


def find_metashape_python_path(metashape_exe: str | None = None) -> str | None:
    """Locate Metashape Pro bundled Python executable (python/python.exe).

    Prioritizes the self-contained Python bundled inside Metashape Pro installations,
    enabling full cluster worker operation on machines without system Python.
    """
    if not metashape_exe:
        metashape_exe = find_metashape_path()

    py_rel_candidates = (
        os.path.join("..", "Frameworks", "Python.framework", "Versions", "Current", "bin", "python3"),
        os.path.join("Contents", "Frameworks", "Python.framework", "Versions", "Current", "bin", "python3"),
        os.path.join("python", "python.exe"),
        os.path.join("python", "bin", "python3"),
        os.path.join("python", "bin", "python"),
        "python.exe",
    )

    if metashape_exe and os.path.isfile(metashape_exe):
        exe_dir = os.path.dirname(metashape_exe)
        for sub in py_rel_candidates:
            cand = os.path.normpath(os.path.join(exe_dir, sub))
            if os.path.isfile(cand):
                return cand

    for home_dir in _get_metashape_home_candidates():
        for sub in py_rel_candidates:
            cand = os.path.normpath(os.path.join(home_dir, sub))
            if os.path.isfile(cand):
                return cand

    # Check standard install locations
    if sys.platform == "win32":
        for base in [
            os.environ.get("PROGRAMFILES"),
            os.environ.get("ProgramW6432"),
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("LOCALAPPDATA"),
        ]:
            if base:
                for sub in (
                    os.path.join("Agisoft", "Metashape Pro", "python", "python.exe"),
                    os.path.join("Programs", "Agisoft", "Metashape Pro", "python", "python.exe"),
                ):
                    cand = os.path.join(base, sub)
                    if os.path.isfile(cand):
                        return cand

        for drive in string.ascii_uppercase:
            if not _is_fixed_local_drive_fast(drive):
                continue
            for sub in (
                rf"{drive}:\Program Files\Agisoft\Metashape Pro\python\python.exe",
                rf"{drive}:\Program Files (x86)\Agisoft\Metashape Pro\python\python.exe",
                rf"{drive}:\Agisoft\Metashape Pro\python\python.exe",
            ):
                if os.path.isfile(sub):
                    return sub
    elif sys.platform == "darwin":
        cand = "/Applications/MetashapePro.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3"
        if os.path.isfile(cand):
            return cand

    # Fallback to sys.executable if it is located inside a Metashape folder
    if "metashape" in sys.executable.lower():
        return sys.executable

    return sys.executable


def find_metashape_server_path(metashape_exe: str | None = None) -> str | None:
    """Locate Metashape Server binary (metashape-server.exe, metashape-server.sh, or metashape-server)."""
    srv_names = ("metashape-server.exe", "metashape-server")
    if sys.platform != "win32":
        srv_names = ("metashape-server.sh", "metashape-server")

    if metashape_exe and os.path.isfile(metashape_exe):
        exe_dir = os.path.dirname(metashape_exe)
        for name in srv_names:
            cand = os.path.join(exe_dir, name)
            if os.path.isfile(cand):
                return cand

    for home_dir in _get_metashape_home_candidates():
        for name in (os.path.join("Contents", "MacOS", "metashape-server"), *srv_names):
            cand = os.path.normpath(os.path.join(home_dir, name))
            if os.path.isfile(cand):
                return cand

    for name in srv_names:
        p = shutil.which(name)
        if p and os.path.isfile(p):
            return p

    if sys.platform == "win32":
        for base in [
            os.environ.get("PROGRAMFILES"),
            os.environ.get("ProgramW6432"),
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("LOCALAPPDATA"),
        ]:
            if base:
                for sub in (
                    os.path.join("Agisoft", "Metashape Pro", "metashape-server.exe"),
                    os.path.join("Programs", "Agisoft", "Metashape Pro", "metashape-server.exe"),
                ):
                    cand = os.path.join(base, sub)
                    if os.path.isfile(cand):
                        return cand
        for drive in string.ascii_uppercase:
            if not _is_fixed_local_drive_fast(drive):
                continue
            for sub in (
                rf"{drive}:\Program Files\Agisoft\Metashape Pro\metashape-server.exe",
                rf"{drive}:\Agisoft\Metashape Pro\metashape-server.exe",
            ):
                if os.path.isfile(sub):
                    return sub
    elif sys.platform == "darwin":
        cand = "/Applications/MetashapePro.app/Contents/MacOS/metashape-server"
        if os.path.isfile(cand):
            return cand
    else:
        for cand in (
            "/opt/metashape-pro/metashape-server.sh",
            "/opt/metashape-pro/metashape-server",
            "/usr/local/bin/metashape-server",
            "/usr/bin/metashape-server",
        ):
            if os.path.isfile(cand):
                return cand

    return None


def find_metashape_monitor_path(metashape_exe: str | None = None) -> str | None:
    """Locate Agisoft Metashape Network Monitor GUI binary (monitor.exe, monitor.sh, or monitor)."""
    mon_names = ("monitor.exe", "monitor")
    if sys.platform != "win32":
        mon_names = ("monitor.sh", "monitor")

    if metashape_exe and os.path.isfile(metashape_exe):
        exe_dir = os.path.dirname(metashape_exe)
        for name in mon_names:
            cand = os.path.join(exe_dir, name)
            if os.path.isfile(cand):
                return cand

    for home_dir in _get_metashape_home_candidates():
        for name in (os.path.join("Contents", "MacOS", "monitor"), *mon_names):
            cand = os.path.normpath(os.path.join(home_dir, name))
            if os.path.isfile(cand):
                return cand

    for name in mon_names:
        p = shutil.which(name)
        if p and os.path.isfile(p):
            return p

    if sys.platform == "win32":
        for base in [
            os.environ.get("PROGRAMFILES"),
            os.environ.get("ProgramW6432"),
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("LOCALAPPDATA"),
        ]:
            if base:
                for sub in (
                    os.path.join("Agisoft", "Metashape Pro", "monitor.exe"),
                    os.path.join("Programs", "Agisoft", "Metashape Pro", "monitor.exe"),
                ):
                    cand = os.path.join(base, sub)
                    if os.path.isfile(cand):
                        return cand
        for drive in string.ascii_uppercase:
            if not _is_fixed_local_drive_fast(drive):
                continue
            for sub in (
                rf"{drive}:\Program Files\Agisoft\Metashape Pro\monitor.exe",
                rf"{drive}:\Agisoft\Metashape Pro\monitor.exe",
            ):
                if os.path.isfile(sub):
                    return sub
    elif sys.platform == "darwin":
        cand = "/Applications/MetashapePro.app/Contents/MacOS/monitor"
        if os.path.isfile(cand):
            return cand
    else:
        for cand in (
            "/opt/metashape-pro/monitor.sh",
            "/opt/metashape-pro/monitor",
            "/usr/local/bin/monitor",
        ):
            if os.path.isfile(cand):
                return cand

    return None


def get_primary_lan_ip() -> str:
    """Detect the host machine's primary LAN IPv4 address (e.g. 192.168.x.x or 10.x.x.x)."""
    override_ip = os.environ.get("AUTOMETASHAPE_LAN_IP", "").strip()
    if override_ip:
        return override_ip

    for probe_target in (("8.8.8.8", 80), ("10.255.255.255", 1), ("192.168.0.1", 1), ("172.16.0.1", 1)):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(probe_target)
            ip = s.getsockname()[0]
            if ip and not ip.startswith(("127.", "169.254.")):
                return ip
        except Exception:
            pass
        finally:
            s.close()

    # Airgapped / offline LAN fallback: inspect hostname IP resolution across IPv4 then IPv6 addresses
    try:
        host_name = socket.gethostname()
        ip = socket.gethostbyname(host_name)
        if ip and not ip.startswith(("127.", "169.254.")):
            return ip
        for res in socket.getaddrinfo(host_name, None, socket.AF_INET):
            cand = res[4][0]
            if cand and not cand.startswith(("127.", "169.254.")):
                return cand
    except Exception:
        pass

    # IPv6-only LAN fallback
    try:
        s6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        try:
            s6.connect(("2001:4860:4860::8888", 80))
            ip6 = s6.getsockname()[0].split("%", 1)[0]
            if ip6 and ip6 != "::1" and not ip6.lower().startswith("fe80:"):
                return ip6
        finally:
            s6.close()
    except Exception:
        pass

    try:
        for res6 in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET6):
            cand6 = str(res6[4][0]).split("%", 1)[0]
            if cand6 and cand6 != "::1" and not cand6.lower().startswith("fe80:"):
                return cand6
    except Exception:
        pass

    return "127.0.0.1"


_TRADEMARK_RE = re.compile(r"(?:\(r\)|\(tm\)|[®™])", re.IGNORECASE)
_AMD_IGPU_RE = re.compile(r"\b(?:610m|660m|680m|740m|760m|780m|820m|840m|860m|880m|890m)\b")
_AMD_DISCRETE_VEGA_RE = re.compile(r"\b(?:rx\s+vega\s+(?:56|64|nano)|pro\s+vega|vega\s+frontier)\b")
_INTEL_DISCRETE_ARC_RE = re.compile(r"\barc\s+(?:[a-z]\d{3}m?|pro)\b")
_INTEL_IGPU_RE = re.compile(r"\bintel\s+(?:uhd|hd|iris)\b")


def _normalize_gpu_name(name: str) -> str:
    """Lowercase GPU name and strip ASCII/Unicode trademark markers ((R), (TM), ®, ™)."""
    cleaned = _TRADEMARK_RE.sub("", str(name or ""))
    return " ".join(cleaned.lower().split())


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def is_integrated_gpu(name: str) -> bool:
    """Return True if GPU device name matches integrated graphics or software renderers."""
    lower = _normalize_gpu_name(name)
    if not lower:
        return False
    # Software / virtual renderers
    if any(sw in lower for sw in ("microsoft basic render", "llvmpipe", "swiftshader", "softpipe")):
        return True
    # Discrete Intel Arc A/B/C-series / mobile M / Pro GPUs are NOT integrated
    if _INTEL_DISCRETE_ARC_RE.search(lower):
        return False
    # Integrated Intel Arc Graphics (Core Ultra laptop/desktop iGPU without [a-z]###/Pro model)
    if "intel" in lower and "arc" in lower:
        return True
    if _INTEL_IGPU_RE.search(lower):
        return True
    # Discrete AMD RX Vega 56/64/Nano / Radeon Pro Vega / Vega Frontier are NOT integrated
    if _AMD_DISCRETE_VEGA_RE.search(lower):
        return False
    # Integrated AMD Ryzen mobile/desktop APUs (610M-890M, Vega iGPU, generic Radeon Graphics)
    if "radeon" in lower and _AMD_IGPU_RE.search(lower):
        return True
    return any(
        ig in lower
        for ig in (
            "intel graphics",
            "radeon graphics",
            "vega",
        )
    )


def compute_discrete_gpu_mask(gpus: list[dict[str, Any]]) -> tuple[int, list[dict[str, Any]]]:
    """Compute Metashape's exact discrete GPU bitmask from an ordered ``enumGPUDevices()`` list.

    Excludes integrated graphics (Intel UHD/HD/Iris/Core Ultra Arc iGPU, AMD Ryzen APUs) and
    software renderers while selecting all discrete NVIDIA, AMD Radeon RX/Pro, and Intel Arc A/B
    GPUs using their exact Metashape device index (``1 << i``). Falls back to Apple Silicon or
    non-integrated compute devices when no PCIe discrete GPU is present.

    Returns:
        Tuple of ``(bitmask: int, selected_devices: list[dict])``.
    """
    if not gpus:
        return 0, []

    discrete_mask = 0
    selected: list[dict[str, Any]] = []
    non_igpu_fallback: list[tuple[int, dict[str, Any]]] = []

    for i, g in enumerate(gpus):
        if i >= 31:
            # Guard Metashape 32-bit signed --gpu-mask overflow on >=32-device nodes
            break
        if not isinstance(g, dict):
            continue
        raw_name = str(g.get("name", f"GPU {i}")).strip()
        name_low = _normalize_gpu_name(raw_name)
        vendor_low = _normalize_gpu_name(str(g.get("vendor", "")))
        mem_bytes = _safe_int(g.get("mem_size", 0), 0)
        mem_mb = mem_bytes // (1024 * 1024) if mem_bytes > 0 else _safe_int(g.get("mem_mb", 0), 0)

        if is_integrated_gpu(raw_name):
            continue

        entry = {"index": i, "name": raw_name, "mem_mb": mem_mb}
        non_igpu_fallback.append((i, entry))

        is_discrete = bool(_INTEL_DISCRETE_ARC_RE.search(name_low)) or any(
            k in vendor_low or k in name_low
            for k in (
                "nvidia",
                "geforce",
                "rtx",
                "gtx",
                "quadro",
                "tesla",
                "radeon",
                "firepro",
                "instinct",
                "intel arc",
                "apple",
            )
        )
        if is_discrete:
            discrete_mask |= 1 << i
            selected.append(entry)

    if discrete_mask > 0:
        return discrete_mask, selected

    # Fallback: if there are non-integrated GPUs whose vendor string is unrecognized, enable them
    if non_igpu_fallback:
        fb_mask = 0
        fb_devs: list[dict[str, Any]] = []
        for idx, entry in non_igpu_fallback:
            fb_mask |= 1 << idx
            fb_devs.append(entry)
        return fb_mask, fb_devs

    return 0, []


def probe_metashape_gpu_mask(
    metashape_exe: str | None = None,
    timeout: float = 30.0,
) -> tuple[int | None, list[dict[str, Any]]]:
    """Query Metashape Pro's native ``enumGPUDevices()`` to compute the exact discrete ``--gpu-mask``.

    CRITICAL: Never derive Metashape's ``--gpu-mask`` bit indices from ``nvidia-smi`` or WMI because
    Metashape enumerates OpenCL/Vulkan iGPUs (e.g. Intel Graphics at index 0) alongside CUDA GPUs
    (e.g. RTX 5080 at index 1 -> mask 2). Probing ``Metashape.app.enumGPUDevices()`` guarantees
    100% index parity with ``metashape --worker --gpu-mask``.

    Returns:
        Tuple of ``(bitmask_or_None, selected_devices)``. Returns ``(None, [])`` if Metashape cannot
        be probed (allowing safe fallback without guessing wrong indices).
    """
    # 1. Fast path: already running inside Metashape embedded Python
    try:
        import Metashape

        if hasattr(Metashape, "app") and hasattr(Metashape.app, "enumGPUDevices"):
            raw_gpus = Metashape.app.enumGPUDevices() or []
            mask, devs = compute_discrete_gpu_mask(list(raw_gpus))
            return mask, devs
    except Exception:
        pass

    # 2. Subprocess probe via metashape -r (used by launch_worker.py under standalone python.exe)
    exe = metashape_exe or find_metashape_path()
    if not exe or not os.path.isfile(exe):
        return None, []

    probe_code = (
        "import json, Metashape\n"
        "gpus = Metashape.app.enumGPUDevices() "
        "if hasattr(Metashape, 'app') and hasattr(Metashape.app, 'enumGPUDevices') else []\n"
        "print('===AM_GPUS_START===')\n"
        "print(json.dumps(list(gpus), default=str))\n"
        "print('===AM_GPUS_END===')\n"
    )
    tmp_path = ""
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="_am_gpu_probe_", suffix=".py")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(probe_code)
        probe_cmd = [exe]
        probe_env = os.environ.copy()
        if sys.platform.startswith("linux"):
            probe_cmd.extend(["-platform", "offscreen"])
            probe_env["QT_QPA_PLATFORM"] = "offscreen"
        probe_cmd.extend(["-r", tmp_path])
        res = subprocess.run(
            probe_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=probe_env,
            timeout=timeout,
        )
        stdout = res.stdout or ""
        s_tok = "===AM_GPUS_START==="
        e_tok = "===AM_GPUS_END==="
        if res.returncode == 0 and s_tok in stdout and e_tok in stdout:
            payload = stdout.rsplit(s_tok, 1)[1].split(e_tok, 1)[0].strip()
            raw_gpus = json.loads(payload)
            if isinstance(raw_gpus, list):
                mask, devs = compute_discrete_gpu_mask(raw_gpus)
                return mask, devs
    except Exception:
        pass
    finally:
        if tmp_path and os.path.isfile(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    return None, []


def detect_gpu_devices() -> list[dict[str, Any]]:
    """Detect available discrete high-performance GPU devices, filtering out integrated graphics.

    Returns:
        List of dicts: [{"index": int, "name": str, "mem_mb": int}]
    """
    # 1. Metashape Python API (when running inside embedded Metashape runtime)
    try:
        import Metashape

        if hasattr(Metashape, "app") and hasattr(Metashape.app, "enumGPUDevices"):
            gpus = Metashape.app.enumGPUDevices()
            if gpus:
                devices = []
                for i, g in enumerate(gpus):
                    if not isinstance(g, dict):
                        continue
                    name = str(g.get("name", f"GPU {i}")).strip()
                    if is_integrated_gpu(name):
                        continue
                    devices.append(
                        {
                            "index": i,
                            "name": name,
                            "mem_mb": _safe_int(g.get("mem_size", 0), 0) // (1024 * 1024),
                        }
                    )
                if devices:
                    return devices
    except Exception:
        pass

    # 2. nvidia-smi CLI (standard NVIDIA driver tool on Windows & Linux)
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi and sys.platform == "win32":
        for cand in (
            os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "nvidia-smi.exe"),
            os.path.join(
                os.environ.get("ProgramFiles", r"C:\Program Files"),
                "NVIDIA Corporation",
                "NVSMI",
                "nvidia-smi.exe",
            ),
        ):
            if os.path.isfile(cand):
                nvidia_smi = cand
                break

    if nvidia_smi:
        try:
            res = subprocess.run(
                [nvidia_smi, "--query-gpu=index,name,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if res.returncode == 0 and res.stdout.strip():
                devices = []
                for line in res.stdout.strip().splitlines():
                    parts = [p.strip() for p in line.split(",")]
                    if len(parts) >= 2:
                        idx = int(parts[0]) if parts[0].isdigit() else len(devices)
                        name = parts[1]
                        mem_mb = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
                        devices.append({"index": idx, "name": name, "mem_mb": mem_mb})
                if devices:
                    return devices
        except Exception:
            pass

    # 3. Windows WMI CIM query (supports AMD Radeon, Intel Arc, and NVIDIA)
    if sys.platform == "win32":
        try:
            cmd = [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name",
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if res.returncode == 0 and res.stdout.strip():
                devices = []
                for name in res.stdout.strip().splitlines():
                    clean_name = name.strip()
                    if not clean_name or is_integrated_gpu(clean_name):
                        continue
                    lower = _normalize_gpu_name(clean_name)
                    if _INTEL_DISCRETE_ARC_RE.search(lower) or any(
                        k in lower
                        for k in (
                            "nvidia",
                            "geforce",
                            "rtx",
                            "gtx",
                            "quadro",
                            "tesla",
                            "radeon",
                            "firepro",
                            "instinct",
                            "intel arc",
                        )
                    ):
                        devices.append({"index": len(devices), "name": clean_name, "mem_mb": 0})
                if devices:
                    return devices
        except Exception:
            pass

    return []


def _sanitize_port(port: Any, default: int = 5840) -> int:
    try:
        if isinstance(port, bool) or port is None:
            return default
        raw = str(port).strip()
        if not raw:
            return default
        num = int(raw)
        return num if 1 <= num <= 65535 else default
    except (TypeError, ValueError):
        return default


def split_host_port(server_host: str, default_port: int = 5840) -> tuple[str, int]:
    """Parse ``host[:port]``, ``[ipv6]:port``, or bare ``ipv6`` without mangling IPv6 colons."""
    def_p = _sanitize_port(default_port, 5840)
    raw = str(server_host or "").strip()
    if not raw:
        return "127.0.0.1", def_p
    if raw.startswith("[") and "]" in raw:
        end = raw.index("]")
        host = raw[1:end].strip() or "127.0.0.1"
        rest = raw[end + 1 :].strip()
        if rest.startswith(":") and rest[1:].isdigit():
            pnum = int(rest[1:])
            if 1 <= pnum <= 65535:
                return host, pnum
        return host, def_p
    # Only split host:port when not a bare IPv6 address
    try:
        ipaddress.ip_address(raw)
        return raw, def_p
    except ValueError:
        pass
    if raw.count(":") == 1:
        h, p = raw.rsplit(":", 1)
        clean_h = h.strip() or "127.0.0.1"
        if p.strip().isdigit():
            pnum = int(p.strip())
            if 1 <= pnum <= 65535:
                return clean_h, pnum
        return clean_h, def_p
    return raw, def_p


def format_host_port(host: str, port: int | str = 5840) -> str:
    """Format host and port with bracketed IPv6 support (e.g. ``[::1]:5840``)."""
    clean_raw = str(host or "").strip()
    def_p = _sanitize_port(port, 5840)
    clean, parsed_p = split_host_port(clean_raw, default_port=def_p) if clean_raw else ("", def_p)
    has_port = clean_raw and (
        (":" in clean_raw and not clean_raw.startswith("[") and clean_raw.count(":") == 1) or "]:" in clean_raw
    )
    port_num = _sanitize_port(parsed_p, def_p) if has_port else def_p
    port_str = str(port_num)
    return f"[{clean}]:{port_str}" if ":" in clean else f"{clean}:{port_str}"


def resolve_cluster_server_address(
    cli_server: str = "",
    config: dict[str, Any] | None = None,
    default_port: int = 5840,
    lan_ip_fn: Any = None,
) -> str:
    """Resolve a connectable ``host:port`` / ``[ipv6]:port`` address from CLI, config, or LAN IP."""
    try:
        def_port = int(default_port) if not isinstance(default_port, bool) else 5840
        if not (1 <= def_port <= 65535):
            def_port = 5840
    except (TypeError, ValueError):
        def_port = 5840

    def _resolve_wildcard(host: str, port: int) -> str:
        clean_h = (host or "").strip()
        if clean_h == "::":
            return format_host_port("::1", port)
        if clean_h in ("", "0.0.0.0"):
            ip_getter = lan_ip_fn if callable(lan_ip_fn) else get_primary_lan_ip
            lan_ip = str(ip_getter() or "").strip()
            if lan_ip and lan_ip not in ("127.0.0.1", "0.0.0.0", "::"):
                return format_host_port(lan_ip, port)
            return format_host_port("127.0.0.1", port)
        return format_host_port(clean_h, port)

    raw_cli = str(cli_server or "").strip()
    if raw_cli:
        host, port = split_host_port(raw_cli, default_port=def_port)
        return _resolve_wildcard(host, port)

    cfg = config if isinstance(config, dict) else {}
    raw_cfg_port = cfg.get("port", def_port)
    cfg_port = def_port
    if raw_cfg_port is not None and not isinstance(raw_cfg_port, bool):
        try:
            parsed_p = int(str(raw_cfg_port).strip())
            if 1 <= parsed_p <= 65535:
                cfg_port = parsed_p
        except (TypeError, ValueError):
            pass

    raw_cfg_host = str(cfg.get("host") or "").strip()
    if raw_cfg_host:
        host, port = split_host_port(raw_cfg_host, default_port=cfg_port)
        return _resolve_wildcard(host, port)

    return _resolve_wildcard("", cfg_port)


def normalize_rpc_list_response(resp: Any, key: str) -> list[dict[str, Any]]:
    """Normalize dict, list, or attribute-based RPC responses into a list of dicts."""
    if resp is None:
        return []
    if isinstance(resp, dict):
        raw_items = resp.get(key, [])
    elif isinstance(resp, (list, tuple)):
        raw_items = resp
    else:
        raw_items = getattr(resp, key, None)
        if raw_items is None:
            return []
    if not isinstance(raw_items, (list, tuple)):
        return []
    normalized: list[dict[str, Any]] = []
    for item in raw_items:
        if isinstance(item, dict):
            normalized.append(item)
        elif item is not None and hasattr(item, "__dict__"):
            normalized.append(dict(vars(item)))
    return normalized


def connect_network_client(client: Any, host: str, port: int | str = 5840) -> Any:
    """Connect a Metashape NetworkClient cleanly, with 1-arg string fallback."""
    port_num = _sanitize_port(port, 5840)
    clean_host, port_num = split_host_port(str(host or "").strip(), default_port=port_num)
    if clean_host in ("", "0.0.0.0"):
        clean_host = "127.0.0.1"
    elif clean_host == "::":
        clean_host = "::1"
    try:
        client.connect(clean_host, port_num)
    except TypeError:
        client.connect(format_host_port(clean_host, port_num))
    return client


_BATCH_UNSAFE_CHARS_RE = re.compile(r'[\r\n&|<>^"%`]')
_BATCH_UNSAFE_HOST_CHARS_RE = re.compile(r'[\r\n\s&|<>^"%`]')


def generate_worker_bat_content(
    host: str | None = None,
    port: str | int = "5840",
    root_path: str = "",
    cpu_enable: int = 1,
    gpu_mask: str | int | None = None,
) -> str:
    """Generate self-contained Windows batch file content for remote LAN worker nodes."""
    raw_host = host.strip() if host and host.strip() else get_primary_lan_ip()
    if _BATCH_UNSAFE_HOST_CHARS_RE.search(raw_host):
        raise ValueError(f"Unsafe characters in worker host: {raw_host!r}")
    target_port = str(port).strip() if port is not None else "5840"
    target_port = target_port or "5840"
    if not target_port.isdigit() or not (1 <= int(target_port) <= 65535):
        raise ValueError(f"Invalid worker port: {target_port!r}")
    parsed_h, parsed_p = split_host_port(raw_host, default_port=int(target_port))
    if parsed_h in ("", "0.0.0.0", "::"):
        host_port = resolve_cluster_server_address(
            cli_server="",
            default_port=parsed_p,
            lan_ip_fn=get_primary_lan_ip,
        )
    else:
        host_port = format_host_port(raw_host, target_port)
    cpu_flag_val = 1 if int(cpu_enable) else 0
    target_root = root_path.strip()
    if _BATCH_UNSAFE_CHARS_RE.search(target_root):
        raise ValueError(f"Unsafe characters in worker root_path: {target_root!r}")

    if target_root:
        root_init = f'set "TARGET_ROOT={target_root}"'
    else:
        root_init = (
            'if "%TARGET_ROOT%"=="" set /p TARGET_ROOT='
            r'"Enter Shared Network Storage path (e.g. \\HOST_PC\SharedMetashape or Z:\): "'
        )

    gpu_flag = ""
    if gpu_mask is not None:
        mask_str = str(gpu_mask).strip()
        if mask_str and mask_str.lower() not in ("auto", "none", "default"):
            if not re.fullmatch(r"(?:0x[0-9a-fA-F]+|\d+)", mask_str):
                raise ValueError(f"Invalid gpu_mask value: {mask_str!r}")
            gpu_flag = f" --gpu-mask {mask_str}"

    return f"""@echo off
chcp 65001 > nul
setlocal DisableDelayedExpansion
title Metashape Distributed Cluster Worker Node

echo =======================================================================
echo   AutoMetashape Distributed Cluster - Worker Node Launcher
echo   Cluster Target Server : {host_port}
echo =======================================================================
echo.

:: Configure and validate Shared Network Storage root path (DisableDelayedExpansion preserves '!')
{root_init}
if "%TARGET_ROOT%"=="" (
    echo [ERROR] Shared network root path cannot be empty.
    pause
    exit /b 1
)

echo [OK] Shared Network Root   : "%TARGET_ROOT%"

:: Detect Metashape installation dynamically across environment paths and mounted drives
set "METASHAPE_EXE="
if exist "%ProgramFiles%\\Agisoft\\Metashape Pro\\metashape.exe" (
    set "METASHAPE_EXE=%ProgramFiles%\\Agisoft\\Metashape Pro\\metashape.exe"
) else if exist "%ProgramW6432%\\Agisoft\\Metashape Pro\\metashape.exe" (
    set "METASHAPE_EXE=%ProgramW6432%\\Agisoft\\Metashape Pro\\metashape.exe"
) else if exist "%LOCALAPPDATA%\\Programs\\Agisoft\\Metashape Pro\\metashape.exe" (
    set "METASHAPE_EXE=%LOCALAPPDATA%\\Programs\\Agisoft\\Metashape Pro\\metashape.exe"
)

if "%METASHAPE_EXE%"=="" (
    for %%D in (C D E F G) do (
        if exist "%%D:\\Program Files\\Agisoft\\Metashape Pro\\metashape.exe" (
            set "METASHAPE_EXE=%%D:\\Program Files\\Agisoft\\Metashape Pro\\metashape.exe"
        )
    )
)

if "%METASHAPE_EXE%"=="" (
    where metashape.exe >nul 2>nul
    if not errorlevel 1 (
        set "METASHAPE_EXE=metashape.exe"
    )
)

if "%METASHAPE_EXE%"=="" (
    echo [ERROR] Metashape Pro executable not found in default path or PATH.
    echo Please install Agisoft Metashape Pro or edit this batch file with your path.
    pause
    exit /b 1
)

set "CLI_ROOT=%TARGET_ROOT%"
:fix_root_slash
if not "%CLI_ROOT:~-1%"=="\\" goto :root_ready
if "%CLI_ROOT%"=="\\" goto :root_ready
if "%CLI_ROOT:~1,2%"==":\\" if "%CLI_ROOT:~3%"=="" goto :double_drive_slash
set "CLI_ROOT=%CLI_ROOT:~0,-1%"
goto :fix_root_slash
:double_drive_slash
set "CLI_ROOT=%CLI_ROOT%\\"
:root_ready

echo [OK] Using Metashape binary: "%METASHAPE_EXE%"
echo [CONNECTING] Connecting worker node to {host_port}...
echo [READY] Worker is online and waiting for jobs from the server.
echo Press Ctrl+C in this window at any time to disconnect this worker node.
echo.

"%METASHAPE_EXE%" --worker --host {host_port} --root "%CLI_ROOT%" --cpu-enable {cpu_flag_val}{gpu_flag}
set "WORKER_EXIT=%ERRORLEVEL%"

if not "%WORKER_EXIT%"=="0" (
    echo.
    echo [DISCONNECTED] Worker node disconnected with status code %WORKER_EXIT%.
    pause
)
"""


def format_file_size(size_bytes: int) -> str:
    """Format bytes into human-readable string."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    else:
        return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def normalize_unicode_path(path: str) -> str:
    """Normalize and resolve cross-platform paths containing Unicode or diacritics."""
    if not path:
        return ""
    stripped = path.strip()
    if not stripped:
        return ""
    return os.path.normpath(unicodedata.normalize("NFC", stripped))


def test_tcp_connection(host: str, port: int, timeout: float = 3.0) -> bool:
    """Test TCP socket reachability to target cluster host and port (IPv4/IPv6 safe)."""
    try:
        if isinstance(port, bool) or port is None:
            return False
        raw = str(host or "").strip()
        if not raw:
            return False
        port_num = int(port)
        clean_host = raw
        eff_port = port_num
        if raw.startswith("[") and "]" in raw:
            end = raw.index("]")
            clean_host = raw[1:end].strip()
            rest = raw[end + 1 :].strip()
            if rest:
                if not (rest.startswith(":") and rest[1:].isdigit()):
                    return False
                eff_port = int(rest[1:])
        else:
            is_bare_ipv6 = False
            try:
                ipaddress.ip_address(raw)
                is_bare_ipv6 = ":" in raw
            except ValueError:
                pass
            if not is_bare_ipv6 and ":" in raw:
                if raw.count(":") != 1:
                    return False
                h_part, p_part = raw.rsplit(":", 1)
                clean_host = h_part.strip()
                p_clean = p_part.strip()
                if not p_clean.isdigit():
                    return False
                eff_port = int(p_clean)
        if not clean_host or not (1 <= eff_port <= 65535):
            return False
        if clean_host == "0.0.0.0":
            clean_host = "127.0.0.1"
        elif clean_host == "::":
            clean_host = "::1"
        with socket.create_connection((clean_host, eff_port), timeout=timeout):
            return True
    except (socket.timeout, OSError, ValueError, TypeError):
        return False


def test_unc_path(root_path: str) -> tuple[bool, str]:
    """Verify that the shared network storage root exists and is accessible.

    Returns:
        (is_valid, error_message)
    """
    if not root_path or not root_path.strip():
        return False, "Shared storage path cannot be empty."

    norm_path = os.path.normpath(root_path.strip())
    try:
        if not os.path.exists(norm_path):
            return False, f"Shared storage path does not exist or is unreachable: '{norm_path}'"
        if not os.path.isdir(norm_path):
            return False, f"Shared storage path is not a directory: '{norm_path}'"
        # Test directory listing permissions
        os.listdir(norm_path)
        return True, ""
    except Exception as e:
        return False, f"Access denied to shared storage path '{norm_path}': {e}"


_POSIX_UNC_GUARD_DIRS = frozenset(
    {
        "mnt",
        "tmp",
        "var",
        "home",
        "users",
        "volumes",
        "opt",
        "etc",
        "media",
        "data",
        "workspace",
        "root",
        "private",
        "dev",
        "proc",
        "sys",
        "run",
        "lib",
        "usr",
        "bin",
    }
)


def extract_unc_root(path: str) -> str:
    """Extracts UNC share root (\\\\server\\share) if path is a UNC path.

    Handles Win32 extended-length UNC prefixes (``\\\\?\\UNC\\server\\share\\...``)
    while rejecting extended local drive paths (``\\\\?\\C:\\...``) and POSIX
    double-slash paths (e.g. ``//mnt/nfs/...`` or ``//Volumes/NAS/...``).

    Args:
        path: Path string to inspect.

    Returns:
        UNC root string with backslashes (e.g. '\\\\server\\share') or empty string if not UNC.
    """
    if not path or not isinstance(path, str):
        return ""
    raw = path.strip()
    if raw.startswith("//") and not raw.lower().startswith("//?/unc/"):
        if raw.lower().startswith(("//?/", "//./")):
            return ""
        fwd_parts = [p for p in raw[2:].split("/") if p]
        if not fwd_parts:
            return ""
        first_seg = fwd_parts[0].lower()
        if first_seg in _POSIX_UNC_GUARD_DIRS:
            return ""
        if sys.platform != "win32" and (first_seg == "srv" or os.path.exists("/" + raw.lstrip("/"))):
            return ""
    norm = raw.replace("/", "\\")
    if norm.lower().startswith("\\\\?\\unc\\"):
        parts = [p for p in norm[8:].split("\\") if p]
        if len(parts) >= 2:
            return f"\\\\{parts[0]}\\{parts[1]}"
        return ""
    if norm.startswith("\\\\?\\") or norm.startswith("\\\\.\\"):
        return ""
    if norm.startswith(r"\\"):
        parts = [p for p in norm[2:].split("\\") if p]
        if len(parts) >= 2:
            return f"\\\\{parts[0]}\\{parts[1]}"
    return ""
