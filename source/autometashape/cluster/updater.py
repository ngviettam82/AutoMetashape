# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Host-initiated autonomous worker fleet remote updater and lifecycle manager."""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.parse
import zipfile
from typing import Any

try:
    import Metashape
except ImportError:
    Metashape = None


from autometashape.cluster.abort import _is_pid_alive, dispatch_abort_signal
from autometashape.cluster.hardware import (
    get_local_hostname,
    is_healthy_online_worker,
    normalize_rpc_list_response,
)
from autometashape.cluster.orchestrator import _safe_abort_batch, clear_stale_project_lock

DEFAULT_REPO_ARCHIVE_URL = "https://github.com/ngviettam82/AutoMetashape/archive/refs/heads/main.zip"
CLUSTER_MAINTENANCE_REL_PATH = ".cluster/maintenance.psx"
UPDATE_SIGNAL_FILENAME = ".update_pending"
_PROTECTED_TOP_DIRS = frozenset({".git", ".cluster", ".venv", ".agents", ".idea", ".vscode"})
_PROTECTED_SIGNAL_FILES = frozenset({".update_pending", ".abort_pending"})


def _validate_archive_url(repo_url: str) -> None:
    """Validate update archive URL scheme (HTTPS required unless explicitly allowed for local testing)."""
    parsed = urllib.parse.urlparse(str(repo_url or "").strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    allow_insecure = os.environ.get("AUTOMETASHAPE_ALLOW_INSECURE_UPDATE_URL", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    if scheme == "https" and host:
        return
    if scheme == "http" and (host in ("127.0.0.1", "localhost", "::1") or allow_insecure):
        return
    raise ValueError(f"Refusing untrusted or non-HTTPS update archive URL: {repo_url!r}")


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_ip_literal(value: str) -> bool:
    """Return True if ``value`` is a valid IPv4 or IPv6 literal address."""
    try:
        ipaddress.ip_address(str(value or "").strip().strip("[]"))
        return True
    except ValueError:
        return False


def _short_hostname(name: str) -> str:
    """Return DNS short hostname for FQDN, preserving IPv4/IPv6 literals intact."""
    clean = str(name or "").strip().lower()
    if not clean or _is_ip_literal(clean):
        return clean
    return clean.split(".", 1)[0]


@contextlib.contextmanager
def _mirror_target_lock(target_dir: str, timeout_s: float = 60.0):
    """Cross-process exclusive lock serializing in-place updates on co-located multi-worker hosts."""
    abs_dir = os.path.abspath(target_dir)
    digest = hashlib.sha256(os.path.normcase(abs_dir).encode("utf-8", errors="ignore")).hexdigest()[:12]
    lock_path = os.path.join(tempfile.gettempdir(), f".am_mirror_{digest}.lock")
    deadline = time.time() + max(1.0, float(timeout_s))
    acquired_fd: int | None = None
    while time.time() < deadline:
        try:
            acquired_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(acquired_fd, str(os.getpid()).encode("ascii"))
            finally:
                os.close(acquired_fd)
            break
        except FileExistsError:
            acquired_fd = None
            try:
                with open(lock_path, "r", encoding="ascii", errors="ignore") as lf:
                    owner_str = lf.read().strip()
                owner_pid = int(owner_str) if owner_str.isdigit() else 0
                if owner_pid > 0 and owner_pid != os.getpid() and not _is_pid_alive(owner_pid):
                    os.remove(lock_path)
                    continue
                if owner_pid == 0 and (time.time() - os.path.getmtime(lock_path)) > max(10.0, float(timeout_s)):
                    os.remove(lock_path)
                    continue
            except OSError:
                pass
            time.sleep(0.2)
        except OSError:
            raise
    if acquired_fd is None:
        raise TimeoutError(f"Timed out acquiring mirror target lock for '{abs_dir}' after {timeout_s:.1f}s")
    try:
        yield
    finally:
        if acquired_fd is not None:
            try:
                if os.path.isfile(lock_path):
                    os.remove(lock_path)
            except OSError:
                pass


def _safe_extract_update_zip(
    zip_path: str,
    extract_dir: str,
    max_files: int = 50000,
    max_bytes: int = 512 * 1024 * 1024,
) -> None:
    """Safely extract update ZIP archive rejecting Zip Slip, symlinks, corruption, and zip bombs."""
    os.makedirs(extract_dir, exist_ok=True)
    real_base = os.path.realpath(extract_dir)
    total_files = 0
    total_bytes = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise zipfile.BadZipFile(f"Corrupt ZIP entry: {bad}")
        for info in zf.infolist():
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise ValueError(f"Refusing to extract symlink from update archive: {info.filename}")
            clean_rel = info.filename.replace("\\", "/")
            if clean_rel.startswith("/") or os.path.isabs(clean_rel) or os.path.splitdrive(clean_rel)[0]:
                raise ValueError(f"Unsafe absolute path in update archive: {info.filename}")
            parts = [p for p in clean_rel.split("/") if p]
            if not parts or any(p == ".." for p in parts):
                raise ValueError(f"Unsafe traversal path in update archive: {info.filename}")
            target_path = os.path.realpath(os.path.join(real_base, *parts))
            try:
                if os.path.commonpath([real_base, target_path]) != real_base:
                    raise ValueError(f"Archive member escapes target dir: {info.filename}")
            except ValueError as exc:
                raise ValueError(f"Archive member escapes target dir: {info.filename}") from exc
            if info.is_dir():
                os.makedirs(target_path, exist_ok=True)
                continue
            total_files += 1
            total_bytes += max(0, int(info.file_size))
            if total_files > max_files or total_bytes > max_bytes:
                raise ValueError(f"Update archive exceeds safety limit ({total_files} files, {total_bytes} bytes)")
            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            with zf.open(info, "r") as src, open(target_path, "wb") as dst:
                shutil.copyfileobj(src, dst)
            if sys.platform != "win32":
                unix_mode = (info.external_attr >> 16) & 0o777
                if unix_mode:
                    try:
                        os.chmod(target_path, unix_mode)
                    except OSError:
                        pass
                elif target_path.lower().endswith(".sh"):
                    try:
                        os.chmod(target_path, 0o755)
                    except OSError:
                        pass


def _copy2_with_retry(src_file: str, dst_file: str, retries: int = 3) -> None:
    """Copy a file with brief retries on Windows PermissionError (e.g. AV scanner locks)."""
    for attempt in range(retries):
        try:
            shutil.copy2(src_file, dst_file)
            return
        except PermissionError:
            if attempt >= retries - 1:
                raise
            time.sleep(0.25 * (attempt + 1))


def mirror_directory_with_prune(
    src_dir: str,
    dest_dir: str,
    protected_names: set[str] | None = None,
) -> tuple[int, int]:
    """Mirror files from src_dir to dest_dir with 1:1 Git parity, pruning obsolete files.

    Strictly preserves:
    - Machine-local configs (worker_config.json, server_config.json, .gitignore)
    - Runtime logs (*.log), PIDs (*.pid), and flags (*.flag, *.pending, .update_pending, .abort_pending)
    - Subsystems (.cluster/, .git/, .venv/, .agents/, .idea/, .vscode/)

    Returns:
        tuple of (copied_file_count, pruned_file_count)
    """
    if protected_names is None:
        protected_names = {
            "worker_config.json",
            "server_config.json",
            ".gitignore",
        }

    protected_lower = {p.lower() for p in protected_names}
    protected_dirs_lower = {d.lower() for d in _PROTECTED_TOP_DIRS}
    protected_signals_lower = {s.lower() for s in _PROTECTED_SIGNAL_FILES}

    os.makedirs(dest_dir, exist_ok=True)
    src_rel_files_norm: set[str] = set()
    copied = 0
    pruned = 0

    from autometashape.cluster.staging import (
        _ensure_safe_dest_dir,
        _is_safe_real_subdir,
        _norm_resolved_path,
        _rmtree_safe_local,
        _safe_norm_realpath,
        _unlink_link_or_junction,
    )

    dst_root_real = _safe_norm_realpath(dest_dir)
    src_root_real = _safe_norm_realpath(src_dir)
    seen_src: set[str] = {src_root_real}

    backup_dir = tempfile.mkdtemp(prefix=".mirror_backup_")
    backed_up: list[tuple[str, str]] = []
    created_new: list[str] = []
    backup_seq = 0

    def _backup_existing_file(path: str) -> None:
        nonlocal backup_seq
        if os.path.isfile(path) and not os.path.islink(path):
            bak_path = os.path.join(backup_dir, f"bak_{backup_seq}")
            backup_seq += 1
            shutil.copy2(path, bak_path)
            backed_up.append((bak_path, path))

    try:
        # 1. Walk src_dir and copy/overwrite files (skipping protected top-level dirs, cycles, & junctions)
        for root, dirs, files in os.walk(src_dir):
            at_src_top = os.path.normcase(os.path.abspath(root)) == os.path.normcase(os.path.abspath(src_dir))
            cur_src_real = _safe_norm_realpath(root)
            kept_src_dirs: list[str] = []
            for d in sorted(dirs):
                if at_src_top and d.lower() in protected_dirs_lower:
                    continue
                d_path = os.path.join(root, d)
                if _is_safe_real_subdir(cur_src_real, src_root_real, d, d_path, seen_src):
                    kept_src_dirs.append(d)
            dirs[:] = kept_src_dirs
            for f in files:
                if f.lower() in protected_signals_lower:
                    continue
                src_file = os.path.join(root, f)
                if os.path.islink(src_file):
                    continue
                rel = os.path.relpath(src_file, src_dir)
                parts = rel.replace("\\", "/").split("/")
                if parts and parts[0].lower() in protected_dirs_lower:
                    continue
                src_rel_files_norm.add(os.path.normcase(rel))
                rel_dir = os.path.dirname(rel)
                target_dir = _ensure_safe_dest_dir(dest_dir, dst_root_real, rel_dir)
                dst_file = os.path.join(target_dir, os.path.basename(rel))
                if os.path.islink(dst_file):
                    _unlink_link_or_junction(dst_file)
                elif os.path.isdir(dst_file):
                    target_dir_real = _safe_norm_realpath(target_dir)
                    expected_df_real = _norm_resolved_path(os.path.join(target_dir_real, os.path.basename(rel)))
                    _rmtree_safe_local(dst_file, dst_root_real, expected_real=expected_df_real)
                # Never overwrite machine-local config if it already exists
                if f.lower() in protected_lower and os.path.isfile(dst_file):
                    continue
                if os.path.isfile(dst_file):
                    _backup_existing_file(dst_file)
                elif not os.path.lexists(dst_file):
                    created_new.append(dst_file)
                _copy2_with_retry(src_file, dst_file)
                copied += 1

        # 2. Walk dest_dir top-down with canonical containment/cycle guards, pruning obsolete files & empty dirs
        seen_dst: set[str] = {dst_root_real}
        visited_prune_dirs: list[str] = []

        for root, dirs, files in os.walk(dest_dir, topdown=True):
            at_dst_top = os.path.normcase(os.path.abspath(root)) == os.path.normcase(os.path.abspath(dest_dir))
            cur_dst_real = _safe_norm_realpath(root)
            kept_dst_dirs: list[str] = []
            for d in sorted(dirs):
                if (at_dst_top and d.lower() in protected_dirs_lower) or d.lower() == "__pycache__":
                    continue
                d_path = os.path.join(root, d)
                if _is_safe_real_subdir(cur_dst_real, dst_root_real, d, d_path, seen_dst):
                    kept_dst_dirs.append(d)
                    visited_prune_dirs.append(d_path)
            dirs[:] = kept_dst_dirs

            for f in files:
                dst_file = os.path.join(root, f)
                rel = os.path.relpath(dst_file, dest_dir)
                parts = rel.replace("\\", "/").split("/")
                f_low = f.lower()
                if f_low in protected_lower or f_low in protected_signals_lower:
                    continue
                if parts and parts[0].lower() in protected_dirs_lower:
                    continue
                if any(p.lower() == "__pycache__" for p in parts):
                    continue
                if f_low.endswith((".log", ".pid", ".flag", ".pending")):
                    continue
                if os.path.normcase(rel) not in src_rel_files_norm:
                    try:
                        _backup_existing_file(dst_file)
                        os.remove(dst_file)
                        pruned += 1
                    except Exception:
                        pass

        # Remove empty directories bottom-up (except protected ones)
        for dir_path in reversed(visited_prune_dirs):
            rel_d = os.path.relpath(dir_path, dest_dir)
            d_parts = rel_d.replace("\\", "/").split("/")
            if d_parts and d_parts[0].lower() in protected_dirs_lower:
                continue
            try:
                if os.path.exists(dir_path) and not os.listdir(dir_path):
                    os.rmdir(dir_path)
            except Exception:
                pass
    except Exception:
        for new_path in reversed(created_new):
            try:
                if os.path.islink(new_path) or os.path.isfile(new_path):
                    os.remove(new_path)
            except OSError:
                pass
        for bak_path, orig_path in reversed(backed_up):
            try:
                os.makedirs(os.path.dirname(orig_path), exist_ok=True)
                shutil.copy2(bak_path, orig_path)
            except OSError:
                pass
        raise
    finally:
        shutil.rmtree(backup_dir, ignore_errors=True)

    return copied, pruned


def check_update_pending(target_dir: str, node_name: str | None = None) -> dict | None:
    """Check if an autonomous update was requested via .update_pending signal file.

    Args:
        target_dir: Directory where repository code resides.
        node_name: Optional worker node hostname to check node-specific signal flag.

    Returns:
        Dictionary containing update signal payload, or None if no update is pending.
    """
    candidates = [
        os.path.join(target_dir, UPDATE_SIGNAL_FILENAME),
        os.path.join(tempfile.gettempdir(), UPDATE_SIGNAL_FILENAME),
    ]
    if node_name is None:
        target_node = get_local_hostname().strip().lower()
    else:
        target_node = node_name.strip().lower()
    if target_node:
        short_node = _short_hostname(target_node)
        for cand_node in (target_node, short_node):
            if cand_node:
                cand_p = os.path.join(tempfile.gettempdir(), f"{UPDATE_SIGNAL_FILENAME}_{cand_node}")
                if cand_p not in candidates:
                    candidates.append(cand_p)

    for flag_path in candidates:
        try:
            with open(flag_path, "r", encoding="utf-8") as f:
                content = f.read().strip()
            if not content:
                continue
            import json

            data = json.loads(content)
            if isinstance(data, dict) and (data.get("action") == "autometashape_update" or "repo_url" in data):
                data["_flag_path"] = flag_path
                return data
        except Exception:
            continue
    return None


def perform_worker_codebase_update(signal_data: dict, target_dir: str) -> bool:
    """Download/copy archive, mirror with Git parity and prune, and clear signal file."""
    flag_path = signal_data.get("_flag_path")
    if not flag_path:
        flag_path = os.path.join(target_dir, UPDATE_SIGNAL_FILENAME)
    repo_url = signal_data.get("repo_url") or DEFAULT_REPO_ARCHIVE_URL
    shared_cluster_dir = signal_data.get("shared_cluster_dir", "")

    temp_dir = tempfile.mkdtemp(prefix="autometashape_update_")
    zip_path = os.path.join(temp_dir, "update.zip")
    extract_dir = os.path.join(temp_dir, "extracted")

    try:
        acquired = False
        expected_sha = str(signal_data.get("sha256") or "").strip().lower()
        # 1. Prefer shared LAN payload cache (verify ZIP integrity + SHA-256 before accepting)
        if shared_cluster_dir and os.path.isdir(shared_cluster_dir):
            lan_zip = os.path.join(shared_cluster_dir, "update_payload.zip")
            lan_meta = os.path.join(shared_cluster_dir, "update_payload.meta.json")
            meta_sha = ""
            if os.path.isfile(lan_meta):
                try:
                    with open(lan_meta, "r", encoding="utf-8") as mf:
                        meta_obj = json.load(mf)
                    if isinstance(meta_obj, dict):
                        meta_sha = str(meta_obj.get("sha256") or "").strip().lower()
                except Exception:
                    meta_sha = ""
            check_sha = expected_sha or meta_sha
            if os.path.isfile(lan_zip) and os.path.getsize(lan_zip) > 1024:
                try:
                    shutil.copy2(lan_zip, zip_path)
                    if os.path.isfile(zip_path) and os.path.getsize(zip_path) > 1024:
                        if check_sha and _sha256_file(zip_path).lower() != check_sha:
                            acquired = False
                        else:
                            with zipfile.ZipFile(zip_path, "r") as zf:
                                if zf.testzip() is None:
                                    acquired = True
                except Exception:
                    acquired = False

        # 2. Fallback to direct HTTPS URL download
        if not acquired:
            import urllib.request

            _validate_archive_url(repo_url)
            req = urllib.request.Request(repo_url, headers={"User-Agent": "AutoMetashape-Supervisor/1.0"})
            with urllib.request.urlopen(req, timeout=45) as resp, open(zip_path, "wb") as out_f:
                shutil.copyfileobj(resp, out_f)
            if expected_sha and _sha256_file(zip_path).lower() != expected_sha:
                raise RuntimeError("Downloaded update archive failed SHA-256 integrity check")

        # 3. Extract zip safely (rejects Zip Slip, symlinks, corruption, and zip bombs)
        _safe_extract_update_zip(zip_path, extract_dir)

        # 4. Resolve extracted root and verify payload structure before pruning target_dir
        src_dir = extract_dir
        for d in os.listdir(extract_dir):
            cand = os.path.join(extract_dir, d)
            if os.path.isdir(cand) and (
                os.path.exists(os.path.join(cand, "launch_worker.bat"))
                or os.path.exists(os.path.join(cand, "pyproject.toml"))
            ):
                src_dir = cand
                break

        if not (
            os.path.isfile(os.path.join(src_dir, "scripts", "launch_worker.py"))
            or os.path.isfile(os.path.join(src_dir, "pyproject.toml"))
            or os.path.isfile(os.path.join(src_dir, "launch_worker.bat"))
        ):
            raise RuntimeError(f"Extracted update archive at '{src_dir}' does not resemble an AutoMetashape repository")

        # 5. Mirror with prune (serialized across co-located supervisors on shared host)
        with _mirror_target_lock(target_dir):
            mirror_directory_with_prune(src_dir, target_dir)

        # 6. Clean up flag
        if os.path.isfile(flag_path):
            try:
                os.remove(flag_path)
            except Exception:
                pass
        return True

    except Exception as exc:
        print(f"[SUPERVISOR ERROR] Codebase update failed: {exc}", file=sys.stderr, flush=True)
        # Clear flag on error to prevent infinite restart loop
        if os.path.isfile(flag_path):
            try:
                os.remove(flag_path)
            except Exception:
                pass
        return False
    finally:
        try:
            shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception:
            pass


def _read_payload_meta_sha256(shared_root: str) -> str:
    """Read cached SHA-256 hex digest from ``.cluster/update_payload.meta.json`` if present."""
    if not shared_root:
        return ""
    meta_path = os.path.join(shared_root, ".cluster", "update_payload.meta.json")
    if not os.path.isfile(meta_path):
        return ""
    try:
        with open(meta_path, "r", encoding="utf-8") as mf:
            obj = json.load(mf)
        return str(obj.get("sha256") or "").strip().lower() if isinstance(obj, dict) else ""
    except Exception:
        return ""


def _resolve_maintenance_batch_path(shared_root: str, rel_project: str, use_absolute: bool = False) -> str:
    """Return maintenance batch project path, using forward-slash UNC path during root migration."""
    clean_rel = str(rel_project or "").replace("\\", "/").lstrip("/")
    if not use_absolute or not shared_root:
        return clean_rel
    clean_root = str(shared_root or "").replace("\\", "/").rstrip("/")
    return f"{clean_root}/{clean_rel}" if clean_rel else clean_root


def generate_worker_updater_code(
    repo_url: str = DEFAULT_REPO_ARCHIVE_URL,
    expected_hostname: str = "",
    shared_cluster_dir: str = "",
    expected_sha256: str = "",
    result_filename: str = "",
    new_root: str = "",
    new_source_root: str = "",
) -> str:
    """Generate lightweight Python code executed on the remote worker node via RunScript.

    Writes the .update_pending signal file and shared status so the local persistent
    supervisor (launch_worker.py) can safely pull the codebase, mirror with Git-parity,
    and re-execute its process image upon quitWorker. Optionally migrates persisted
    worker_config.json shared root / source_root before triggering restart.
    """
    clean_expected = expected_hostname.strip().lower()
    clean_sha = expected_sha256.strip().lower()
    clean_result_filename = os.path.basename(result_filename.strip()) if result_filename.strip() else ""
    clean_new_root = new_root.strip()
    clean_new_source_root = new_source_root.strip()
    return f"""import ipaddress
import json
import os
import socket
import sys
import tempfile
import time

def _is_ip(v):
    try:
        ipaddress.ip_address((v or "").strip().strip("[]"))
        return True
    except ValueError:
        return False

def _short_host(v):
    c = (v or "").strip().lower()
    return c if (not c or _is_ip(c)) else c.split(".", 1)[0]

log = []
node_name = (os.environ.get("COMPUTERNAME") or "").strip() or socket.gethostname() or "unknown"
node_low = node_name.strip().lower()
node_short = _short_host(node_low)
expected_node = {clean_expected!r}
if expected_node and expected_node != "unknown":
    exp_short = _short_host(expected_node)
    if node_low != expected_node and (node_short != exp_short or _is_ip(node_low) or _is_ip(expected_node)):
        err_msg = f"Target node mismatch: task assigned to {{node_name}}, expected {{expected_node}}"
        log.append(f"FATAL: {{err_msg}}")
        raise RuntimeError(err_msg)

log.append(f"Received worker update trigger on {{node_name}} at {{time.ctime()}}")
log.append(f"Python: {{sys.executable}}")

# 1. Resolve target directory: prioritize AUTOMETASHAPE_DIR env from launcher, fallback to Documents/AutoMetashape
env_dir = os.environ.get("AUTOMETASHAPE_DIR", "").strip()
user_profile = os.environ.get("USERPROFILE") or os.path.expanduser("~")
default_dir = os.path.join(user_profile, "Documents", "AutoMetashape")
has_known_dir = bool(env_dir and os.path.isdir(env_dir))
target_dir = env_dir if has_known_dir else default_dir
if not has_known_dir and os.path.isdir(default_dir):
    has_known_dir = True
os.makedirs(target_dir, exist_ok=True)
log.append(f"Target AutoMetashape directory: {{target_dir}}")

# 1b. Optionally migrate worker_config.json root / source_root before restart
new_root_val = {clean_new_root!r}
new_source_root_val = {clean_new_source_root!r}
if new_root_val or new_source_root_val:
    if new_root_val and not os.path.isdir(new_root_val):
        raise RuntimeError(f"Configured new root is unreachable on {{node_name}}: {{new_root_val}}")
    if new_source_root_val and not os.path.isdir(new_source_root_val):
        raise RuntimeError(f"Configured new source_root is unreachable on {{node_name}}: {{new_source_root_val}}")
    cfg_candidates = []
    env_cfg_dir = os.environ.get("AUTOMETASHAPE_CONFIG_DIR", "").strip()
    if env_cfg_dir:
        cfg_candidates.append(os.path.join(os.path.abspath(env_cfg_dir), "worker_config.json"))
    cfg_candidates.append(os.path.join(target_dir, "worker_config.json"))
    cfg_candidates.append(os.path.join(user_profile, ".autometashape", "worker_config.json"))
    dedup_cands = []
    seen_cands = set()
    for cand in cfg_candidates:
        norm_c = os.path.normcase(os.path.abspath(cand))
        if norm_c not in seen_cands:
            seen_cands.add(norm_c)
            dedup_cands.append(cand)
    existing_cfgs = [c for c in dedup_cands if os.path.isfile(c)]
    cfg_targets = existing_cfgs or [os.path.join(target_dir, "worker_config.json")]
    for cfg_p in cfg_targets:
        cfg_data = {{}}
        if os.path.isfile(cfg_p):
            with open(cfg_p, "r", encoding="utf-8") as cf:
                loaded_cfg = json.load(cf)
            if isinstance(loaded_cfg, dict):
                cfg_data = loaded_cfg
        old_root_val = cfg_data.get("root", "")
        old_src_val = cfg_data.get("source_root", "")
        if new_root_val:
            cfg_data["root"] = new_root_val
        if new_source_root_val:
            cfg_data["source_root"] = new_source_root_val
        os.makedirs(os.path.dirname(os.path.abspath(cfg_p)), exist_ok=True)
        tmp_cfg = f"{{cfg_p}}.tmp.{{os.getpid()}}"
        with open(tmp_cfg, "w", encoding="utf-8") as cf:
            json.dump(cfg_data, cf, indent=2, ensure_ascii=False)
        os.replace(tmp_cfg, cfg_p)
        log.append(
            f"Migrated worker_config {{cfg_p}}: root={{old_root_val!r}}->{{cfg_data.get('root', '')!r}}, "
            f"source_root={{old_src_val!r}}->{{cfg_data.get('source_root', '')!r}}"
        )

# 2. Write .update_pending signal file atomically in target directory (plus temp fallback for custom dirs)
flag_file = os.path.join(target_dir, {UPDATE_SIGNAL_FILENAME!r})
shared_dir = {shared_cluster_dir!r}
flag_data = {{
    "action": "autometashape_update",
    "node_name": node_name,
    "repo_url": {repo_url!r},
    "shared_cluster_dir": shared_dir,
    "timestamp": time.time(),
    "target_dir": target_dir,
}}
expected_sha = {clean_sha!r}
if expected_sha:
    flag_data["sha256"] = expected_sha
signal_targets = [flag_file]
if not has_known_dir:
    signal_targets.append(os.path.join(tempfile.gettempdir(), f"{UPDATE_SIGNAL_FILENAME}_{{node_short}}"))
for dest_flag in signal_targets:
    tmp_flag = f"{{dest_flag}}.tmp.{{os.getpid()}}"
    with open(tmp_flag, "w", encoding="utf-8") as f:
        json.dump(flag_data, f, indent=2)
    os.replace(tmp_flag, dest_flag)
log.append(f"Registered update signal file: {{flag_file}}")

# 3. Write status to shared cluster directory for coordinator inspection
written = False
res_name = {clean_result_filename!r} or f"{{node_name}}_update_result.txt"
if shared_dir and os.path.isdir(shared_dir):
    try:
        res_file = os.path.join(shared_dir, res_name)
        with open(res_file, "w", encoding="utf-8") as rf:
            rf.write("\\n".join(log) + "\\n")
        written = True
    except Exception:
        pass

if not written:
    try:
        doc = getattr(getattr(sys.modules.get("Metashape"), "app", None), "document", None)
        if doc and getattr(doc, "path", None):
            out_dir = os.path.dirname(doc.path)
            res_file = os.path.join(out_dir, res_name)
            with open(res_file, "w", encoding="utf-8") as rf:
                rf.write("\\n".join(log) + "\\n")
    except Exception:
        pass
"""


def _normalize_repo_url(url: str) -> str:
    """Normalize repository URL casing and trailing slash for reliable payload provenance matching."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        from urllib.parse import urlsplit, urlunsplit

        sp = urlsplit(raw)
        if sp.scheme and sp.netloc:
            return urlunsplit((sp.scheme.lower(), sp.netloc.lower(), sp.path.rstrip("/"), sp.query, ""))
    except Exception:
        pass
    return raw.rstrip("/")


def stage_cluster_update_payload(
    shared_root: str,
    repo_url: str = DEFAULT_REPO_ARCHIVE_URL,
    force_refresh: bool = False,
) -> str:
    """Stages or caches the repository update archive zip on shared storage so workers can update over LAN.

    Returns:
        Absolute path to update_payload.zip on shared network storage, or empty string on failure.
    """
    if not shared_root:
        return ""
    cluster_dir = os.path.join(shared_root, ".cluster")
    os.makedirs(cluster_dir, exist_ok=True)
    from autometashape.ipc.protocol import mark_path_hidden

    mark_path_hidden(cluster_dir)
    payload_zip = os.path.join(cluster_dir, "update_payload.zip")
    payload_meta = os.path.join(cluster_dir, "update_payload.meta.json")
    norm_target_url = _normalize_repo_url(repo_url)

    # Reuse cache only when not force-refreshing, repo_url matches, and 0 <= age < 300s
    needs_download = True
    if not force_refresh and os.path.isfile(payload_zip):
        try:
            age = time.time() - os.path.getmtime(payload_zip)
            cached_url = ""
            if os.path.isfile(payload_meta):
                with open(payload_meta, "r", encoding="utf-8") as mf:
                    cached_url = str((json.load(mf) or {}).get("repo_url", ""))
            is_fresh = 0.0 <= age < 300.0 and os.path.getsize(payload_zip) > 1024
            if is_fresh and _normalize_repo_url(cached_url) == norm_target_url:
                needs_download = False
        except Exception:
            pass

    if needs_download:
        import urllib.request

        tmp_zip = f"{payload_zip}.tmp.{os.getpid()}"
        try:
            _validate_archive_url(repo_url)
            req = urllib.request.Request(repo_url, headers={"User-Agent": "AutoMetashape-Coordinator/1.0"})
            with urllib.request.urlopen(req, timeout=30) as resp, open(tmp_zip, "wb") as out_f:
                shutil.copyfileobj(resp, out_f)
            # Validate zip integrity before publishing atomically to shared cache
            with zipfile.ZipFile(tmp_zip, "r") as zf:
                bad = zf.testzip()
                if bad is not None:
                    raise zipfile.BadZipFile(f"Corrupt entry in archive: {bad}")
            payload_sha = _sha256_file(tmp_zip)
            for _delay in (0.2, 0.5, 0.0):
                try:
                    os.replace(tmp_zip, payload_zip)
                    break
                except OSError as _rep_err:
                    is_win_lock = getattr(_rep_err, "winerror", None) in (5, 32) or isinstance(
                        _rep_err, PermissionError
                    )
                    if (not is_win_lock) or _delay <= 0.0:
                        raise
                    time.sleep(_delay)
            tmp_meta = f"{payload_meta}.tmp.{os.getpid()}"
            try:
                with open(tmp_meta, "w", encoding="utf-8") as mf:
                    json.dump(
                        {"repo_url": repo_url, "sha256": payload_sha, "staged_at": time.time()},
                        mf,
                        indent=2,
                    )
                for _delay in (0.2, 0.5, 0.0):
                    try:
                        os.replace(tmp_meta, payload_meta)
                        break
                    except OSError as _rep_err:
                        is_win_lock = getattr(_rep_err, "winerror", None) in (5, 32) or isinstance(
                            _rep_err, PermissionError
                        )
                        if (not is_win_lock) or _delay <= 0.0:
                            raise
                        time.sleep(_delay)
            except OSError:
                if os.path.isfile(tmp_meta):
                    try:
                        os.remove(tmp_meta)
                    except OSError:
                        pass
        except Exception as exc:
            print(
                f"[WARNING] Failed to refresh shared update payload from {repo_url}: {exc}",
                file=sys.stderr,
                flush=True,
            )
            if os.path.isfile(tmp_zip):
                try:
                    os.remove(tmp_zip)
                except OSError:
                    pass
            # Do not serve a stale, un-provenanced, or mismatched cached ZIP when a refresh failed
            if force_refresh or not os.path.isfile(payload_meta):
                return ""
            try:
                with open(payload_meta, "r", encoding="utf-8") as mf:
                    meta_url = str((json.load(mf) or {}).get("repo_url", ""))
                if _normalize_repo_url(meta_url) != norm_target_url:
                    return ""
            except Exception:
                return ""

    return payload_zip if os.path.isfile(payload_zip) else ""


def _sanitize_worker_slug(worker_slug: str) -> str:
    """Convert a worker hostname or ID into a filesystem-safe ASCII slug."""
    cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(worker_slug or "").strip())
    return cleaned.strip("_").lower()


def _abort_stale_maintenance_batches(client, rel_project: str) -> None:
    """Abort any lingering cluster batch referencing ``rel_project`` to prevent Duplicate batch errors."""
    norm_target = rel_project.replace("\\", "/").strip("/").lower()
    if hasattr(client, "batchList") and hasattr(client, "abortBatch"):
        try:
            for b in normalize_rpc_list_response(client.batchList(), "batches"):
                bpath = str(b.get("path") or "").replace("\\", "/").strip("/").lower()
                bid = b.get("batch_id")
                if bid is not None and bpath == norm_target:
                    is_paused = bool(b.get("paused")) or str(b.get("state", "")).lower() == "paused"
                    _safe_abort_batch(client, bid, is_paused=is_paused)
        except Exception:
            pass


def ensure_cluster_maintenance_project(shared_root: str, worker_slug: str = "") -> str:
    """Ensure a valid Metashape maintenance .psx exists on shared storage and clean stale locks."""
    cluster_dir = os.path.join(shared_root, ".cluster")
    os.makedirs(cluster_dir, exist_ok=True)
    from autometashape.ipc.protocol import mark_path_hidden

    mark_path_hidden(cluster_dir)
    slug = _sanitize_worker_slug(worker_slug)
    base_name = f"maintenance_{slug}" if slug else "maintenance"
    rel_path = f".cluster/{base_name}.psx" if slug else CLUSTER_MAINTENANCE_REL_PATH
    psx_path = os.path.join(cluster_dir, f"{base_name}.psx")
    files_dir = os.path.join(cluster_dir, f"{base_name}.files")
    os.makedirs(files_dir, exist_ok=True)

    # Pre-clean any lingering local/network lock files from previous interrupted runs
    for stale_lock in (os.path.join(files_dir, "lock"), f"{psx_path}.lock"):
        if os.path.isfile(stale_lock):
            try:
                os.remove(stale_lock)
            except OSError:
                pass
    try:
        clear_stale_project_lock(shared_root, rel_path)
    except Exception:
        pass

    project_zip = os.path.join(files_dir, "project.zip")
    if not os.path.isfile(psx_path) or not os.path.isfile(project_zip):
        if Metashape is not None and hasattr(Metashape, "Document"):
            doc = None
            try:
                doc = Metashape.Document()
                doc.save(psx_path)
                if os.path.isfile(psx_path):
                    return rel_path
            except Exception:
                pass
            finally:
                if doc is not None and hasattr(doc, "clear"):
                    try:
                        doc.clear()
                    except Exception:
                        pass
        # Fallback: write BOTH the .psx XML manifest AND a valid minimal project.zip archive
        xml_content = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<document version="1.2.0" path="{base_name}.files/project.zip"/>\n'
        )
        with open(psx_path, "w", encoding="utf-8") as f:
            f.write(xml_content)
        doc_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n<document version="1.2.0">\n  <chunks next_id="0"/>\n</document>\n'
        )
        with zipfile.ZipFile(project_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("doc.xml", doc_xml)
    return rel_path


def list_online_workers(client) -> list[dict]:
    """Retrieve list of currently connected, non-aborted workers from Metashape Server."""
    if not client:
        return []
    return [w for w in normalize_rpc_list_response(client.workerList(), "workers") if is_healthy_online_worker(w)]


def _extract_host_ip(hostaddr: str) -> str:
    """Extract canonical host/IP portion from 'host:port', '[ipv6]:port', or bare IPv4/IPv6 string."""
    raw = str(hostaddr or "").strip()
    if not raw:
        return ""
    if raw.startswith("[") and "]" in raw:
        inner = raw[1 : raw.index("]")].strip()
        try:
            return str(ipaddress.ip_address(inner)).lower()
        except ValueError:
            return inner.lower()
    try:
        return str(ipaddress.ip_address(raw)).lower()
    except ValueError:
        pass
    if raw.count(":") == 1:
        host_p, port_s = raw.rsplit(":", 1)
        if port_s.isdigit() and 1 <= int(port_s) <= 65535:
            return host_p.strip().lower()
    return raw.lower()


def is_coordinator_worker(
    worker: dict,
    local_hostname: str | None = None,
    local_ips: set[str] | None = None,
) -> bool:
    """Return True if a cluster worker entry belongs to the local coordinator host."""
    if not isinstance(worker, dict):
        return False
    local_h = local_hostname if local_hostname is not None else get_local_hostname()
    local_short = _short_hostname(local_h)
    w_short = _short_hostname(str(worker.get("hostname") or ""))
    if local_short and w_short and not _is_ip_literal(local_short) and not _is_ip_literal(w_short):
        if w_short == local_short:
            return True
    w_ip = _extract_host_ip(str(worker.get("hostaddr") or ""))
    if not w_ip:
        return False
    if w_ip in ("127.0.0.1", "::1"):
        return True
    if local_ips is None:
        resolved_ips: set[str] = set()
        try:
            from autometashape.cluster.hardware import get_primary_lan_ip

            pip = _extract_host_ip(get_primary_lan_ip())
            if pip:
                resolved_ips.add(pip)
        except Exception:
            pass
        try:
            import socket

            for info in socket.getaddrinfo(local_h or socket.gethostname(), None):
                ip_val = _extract_host_ip(info[4][0])
                if ip_val:
                    resolved_ips.add(ip_val)
        except Exception:
            pass
    else:
        resolved_ips = {_extract_host_ip(ip_s) for ip_s in local_ips if ip_s}
    return w_ip in resolved_ips


def update_remote_worker(
    client,
    worker_id_or_name: str | int,
    shared_root: str,
    repo_url: str = DEFAULT_REPO_ARCHIVE_URL,
    timeout: float = 60.0,
    restart: bool = True,
    poll_interval: float = 2.0,
    force: bool = True,
    new_root: str = "",
    new_source_root: str = "",
) -> dict:
    """Dispatches remote update to a specific worker node with cluster isolation and force-abort capability.

    Args:
        client: Connected Metashape NetworkClient instance.
        worker_id_or_name: Worker ID, hostname, or IP address substring of the target node.
        shared_root: Shared network storage root containing .cluster maintenance files.
        repo_url: URL to repository archive zip.
        timeout: Maximum timeout in seconds to wait for update batch completion.
        restart: Whether to signal quitWorker for automatic daemon relaunch.
        poll_interval: Seconds between status polls.
        force: If True (default), aborts any active reconstruction processing on the worker so it can update
            immediately. If False, skips busy workers to preserve ongoing processing.
        new_root: Optional new shared storage root to persist in worker_config.json before restart.
        new_source_root: Optional new source storage root to persist in worker_config.json before restart.

    Returns:
        Dictionary detailing success status, batch ID, relaunch confirmation, logs, or error details.
    """
    result = {
        "success": False,
        "worker_id": None,
        "hostname": None,
        "hostaddr": None,
        "batch_id": None,
        "relaunched": False,
        "new_worker_id": None,
        "new_hostaddr": None,
        "log": "",
        "error": None,
    }

    if Metashape is None or client is None:
        result["error"] = "Metashape Python API is not available"
        return result

    workers = list_online_workers(client)
    target = None
    target_str = str(worker_id_or_name).strip().lower()
    for w in workers:
        wid = str(w.get("worker_id", ""))
        hname = str(w.get("hostname", "")).lower()
        haddr = str(w.get("hostaddr", "")).lower()
        hip = _extract_host_ip(haddr)
        if target_str == wid or target_str == hname or target_str == haddr or (hip and target_str == hip):
            target = w
            break

    if not target:
        result["error"] = f"Target worker '{worker_id_or_name}' not found among online workers"
        return result

    wid = target.get("worker_id")
    result["worker_id"] = wid
    result["hostname"] = target.get("hostname")
    result["hostaddr"] = target.get("hostaddr")
    node_hname = result["hostname"] or str(worker_id_or_name)

    paused_existing_batches: list[int] = []
    other_workers_paused: dict[int | str, bool] = {}
    orig_target_paused = bool(target.get("paused", False))

    # Stage fresh update payload BEFORE pausing any batches or workers
    cluster_shared_dir = os.path.join(shared_root, ".cluster")
    staged_zip = stage_cluster_update_payload(shared_root=shared_root, repo_url=repo_url, force_refresh=True)
    if not staged_zip:
        result["error"] = (
            "Failed to stage fresh update payload from repository URL; "
            "aborting update to avoid installing a stale archive."
        )
        return result
    payload_sha = _read_payload_meta_sha256(shared_root)

    try:
        batches_snapshot: list[dict] = []
        if hasattr(client, "batchList"):
            try:
                batches_snapshot = normalize_rpc_list_response(client.batchList(), "batches")
            except Exception:
                batches_snapshot = []

        target_state = str(target.get("state", "")).lower()
        target_bid = target.get("batch_id") if target_state not in ("ready", "") else None

        # Pre-flight Check: Is target worker currently busy?
        if target_state not in ("ready", "") and not force:
            result["error"] = (
                f"Target worker '{node_hname}' (ID={wid}) is currently {target_state}. "
                "Skipping update in safe mode (enable force to abort active processing)."
            )
            return result

        # Pause queued/pending/active batches EXCEPT target_bid BEFORE unpausing/isolating target worker
        # (prevents an idle or operator-paused target worker from stealing a queued job on unpause)
        if target_state not in ("ready", "") and target_bid is None and batches_snapshot:
            active_inprog = [
                b
                for b in batches_snapshot
                if str(b.get("state", "")).lower() in ("inprogress", "running", "active")
                and b.get("batch_id") is not None
            ]
            if hasattr(client, "batchInfo"):
                for b in active_inprog:
                    bid = b.get("batch_id")
                    try:
                        binfo = client.batchInfo(bid)
                        if isinstance(binfo, dict):
                            b_tasks: list[dict] = []
                            if isinstance(binfo.get("task"), dict):
                                b_tasks.append(binfo["task"])
                            if isinstance(binfo.get("tasks"), list):
                                b_tasks.extend(t for t in binfo["tasks"] if isinstance(t, dict))
                            if any(t.get("worker_id") == wid for t in b_tasks):
                                target_bid = bid
                                break
                    except Exception:
                        pass
            other_busy = [
                w for w in workers if w.get("worker_id") != wid and str(w.get("state", "")).lower() not in ("ready", "")
            ]
            if target_bid is None and len(active_inprog) == 1 and not other_busy:
                target_bid = active_inprog[0].get("batch_id")

        if batches_snapshot and hasattr(client, "setBatchPaused"):
            try:
                for b in batches_snapshot:
                    bid = b.get("batch_id")
                    bstate = str(b.get("state", "")).lower()
                    if (
                        bid is not None
                        and bid != target_bid
                        and not b.get("paused")
                        and bstate in ("queued", "submitted", "pending")
                    ):
                        client.setBatchPaused(bid, True)
                        paused_existing_batches.append(bid)
            except Exception:
                pass

        if target_state not in ("ready", ""):
            # FORCE MODE: Abort active processing ONLY on target worker to allow immediate update
            # Unpause (if paused) and abort ONLY the active batch running on target worker
            if hasattr(client, "abortBatch") and target_bid is not None:
                try:
                    if hasattr(client, "setBatchPaused"):
                        client.setBatchPaused(target_bid, False)
                except Exception:
                    pass
                try:
                    client.abortBatch(target_bid)
                except Exception:
                    pass

            # 3. Wait for target worker to transition to 'ready'
            abort_start = time.time()
            target_ready = False
            while time.time() - abort_start < 10.0:
                time.sleep(1.0)
                refreshed = list_online_workers(client)
                for rw in refreshed:
                    if (
                        rw.get("worker_id") == wid or str(rw.get("hostname", "")).lower() == str(node_hname).lower()
                    ) and str(rw.get("state", "")).lower() == "ready":
                        target_ready = True
                        wid = rw.get("worker_id")
                        result["worker_id"] = wid
                        break
                if target_ready:
                    break

            # If still not ready after abortBatch, send watchdog .abort signal FIRST and await fresh
            # worker reconnect before falling back to quitWorker (prevents double-restart races).
            if not target_ready:
                pre_abort_ids = {
                    w.get("worker_id")
                    for w in list_online_workers(client)
                    if str(w.get("hostname", "")).strip().lower() == str(node_hname).strip().lower()
                    and w.get("worker_id") is not None
                }
                if wid is not None:
                    pre_abort_ids.add(wid)

                abort_sig_path = ""
                if shared_root and os.path.isdir(shared_root) and node_hname:
                    try:
                        abort_sig_path = dispatch_abort_signal(
                            node_name=str(node_hname), batch_id=target_bid, shared_root=shared_root
                        )
                    except Exception:
                        abort_sig_path = ""

                # Phase A: wait up to 10s for watchdog .abort signal to cleanly reap & respawn worker
                if abort_sig_path:
                    wd_deadline = time.time() + 10.0
                    while time.time() < wd_deadline:
                        time.sleep(min(poll_interval, 1.0))
                        try:
                            refreshed = list_online_workers(client)
                        except Exception:
                            continue
                        for rw in refreshed:
                            rw_id = rw.get("worker_id")
                            if (
                                str(rw.get("hostname", "")).strip().lower() == str(node_hname).strip().lower()
                                and str(rw.get("state", "")).strip().lower() == "ready"
                                and (rw_id is None or rw_id not in pre_abort_ids)
                            ):
                                wid = rw_id
                                result["worker_id"] = wid
                                result["hostname"] = rw.get("hostname")
                                result["hostaddr"] = rw.get("hostaddr")
                                target_ready = True
                                break
                        if target_ready:
                            break

                # Phase B: fallback to quitWorker only if watchdog did not complete within grace window
                if not target_ready and hasattr(client, "quitWorker"):
                    if abort_sig_path and os.path.isfile(abort_sig_path):
                        try:
                            os.remove(abort_sig_path)
                        except OSError:
                            pass
                    try:
                        client.quitWorker(wid)
                    except Exception:
                        pass
                    reboot_deadline = time.time() + 25.0
                    while time.time() < reboot_deadline:
                        time.sleep(poll_interval)
                        try:
                            refreshed = list_online_workers(client)
                        except Exception:
                            continue
                        for rw in refreshed:
                            rw_id = rw.get("worker_id")
                            if (
                                str(rw.get("hostname", "")).strip().lower() == str(node_hname).strip().lower()
                                and str(rw.get("state", "")).strip().lower() == "ready"
                                and (rw_id is None or rw_id not in pre_abort_ids)
                            ):
                                wid = rw_id
                                result["worker_id"] = wid
                                result["hostname"] = rw.get("hostname")
                                result["hostaddr"] = rw.get("hostaddr")
                                target_ready = True
                                break
                        if target_ready:
                            break

            if not target_ready:
                result["error"] = f"Failed to force worker '{node_hname}' (ID={wid}) into ready state after abort"
                return result

        # 4. Cluster Isolation: Temporarily pause all OTHER workers and record ALL pause states for restoration
        current_fleet = list_online_workers(client) if target_state not in ("ready", "") else workers
        for w in current_fleet:
            w_id = w.get("worker_id")
            other_workers_paused[w_id] = orig_target_paused if w_id == wid else bool(w.get("paused", False))
            if hasattr(client, "setWorkerPaused"):
                try:
                    client.setWorkerPaused(w_id, w_id != wid)
                except Exception:
                    pass

        # 5. Ensure per-worker maintenance project
        clean_new_root = str(new_root or "").strip()
        clean_new_source_root = str(new_source_root or "").strip()
        res_filename = f"{_sanitize_worker_slug(f'{node_hname}_{wid}')}_update_result.txt"
        rel_project = ensure_cluster_maintenance_project(shared_root, worker_slug=f"{node_hname}_{wid}")
        batch_project = _resolve_maintenance_batch_path(
            shared_root, rel_project, use_absolute=bool(clean_new_root)
        )

        # 6. Build RunScript task locked to target worker's hostname and shared LAN cache
        task = Metashape.Tasks.RunScript()
        task.code = generate_worker_updater_code(
            repo_url=repo_url,
            expected_hostname=result["hostname"] or "",
            shared_cluster_dir=cluster_shared_dir,
            expected_sha256=payload_sha,
            result_filename=res_filename,
            new_root=clean_new_root,
            new_source_root=clean_new_source_root,
        )
        net_task = task.toNetworkTask()

        # 7. Abort any stale maintenance batch on batch_project and create new batch locked to 1 worker
        _abort_stale_maintenance_batches(client, batch_project)
        try:
            batch_id = client.createBatch(batch_project, [net_task])
            result["batch_id"] = batch_id
            if hasattr(client, "setBatchWorkerLimit"):
                try:
                    client.setBatchWorkerLimit(batch_id, 1)
                except Exception:
                    pass
            client.setBatchPaused(batch_id, False)
        except Exception as e:
            result["error"] = f"Failed to dispatch update batch: {e}"
            return result

        # 8. Wait for batch completion (detecting Metashape 2.2.2 infinite-retry error_count > 0!)
        start_t = time.time()
        batch_done = False
        while time.time() - start_t < timeout:
            try:
                batches_info = client.batchList()
            except Exception:
                time.sleep(poll_interval)
                continue
            batch_entry = None
            for b in normalize_rpc_list_response(batches_info, "batches"):
                if b.get("batch_id") == batch_id:
                    batch_entry = b
                    break
            if batch_entry:
                state = str(batch_entry.get("state", "")).lower()
                err_cnt = int(batch_entry.get("error_count", 0) or 0)
                is_failed = bool(batch_entry.get("failed") or batch_entry.get("aborted") or err_cnt > 0)
                if is_failed or state in ("failed", "aborted", "cancelled"):
                    if state not in ("completed", "finished", "failed", "aborted", "cancelled") and hasattr(
                        client, "abortBatch"
                    ):
                        try:
                            client.abortBatch(batch_id)
                        except Exception:
                            pass
                    last_err = batch_entry.get("last_error")
                    err_detail = (
                        last_err.get("message")
                        if isinstance(last_err, dict) and last_err.get("message")
                        else f"state={state}, error_count={err_cnt}"
                    )
                    result["error"] = f"Update batch failed on worker ({err_detail})"
                    return result
                if state in ("completed", "finished"):
                    batch_done = True
                    break
            time.sleep(poll_interval)

        if not batch_done:
            # Abort the timed-out batch on the cluster server so it does not linger in the queue
            if hasattr(client, "abortBatch") and batch_id is not None:
                try:
                    client.abortBatch(batch_id)
                except Exception:
                    pass
            result["error"] = f"Update batch timed out after {timeout} seconds"
            return result

        # Read node result log if available
        node_name = result["hostname"] or "unknown"
        res_candidates = (
            os.path.join(shared_root, ".cluster", res_filename),
            os.path.join(shared_root, ".cluster", f"{node_name}_update_result.txt"),
        )
        for res_path in res_candidates:
            if os.path.isfile(res_path):
                try:
                    with open(res_path, "r", encoding="utf-8") as f:
                        result["log"] = f.read()
                    break
                except Exception:
                    pass

        result["success"] = True

        # 9. Graceful restart via quitWorker: worker supervisor will detect .update_pending,
        # mirror code with Git-parity, and re-execute fresh process image (including GPU probe).
        if restart:
            try:
                pre_restart_ids = {w.get("worker_id") for w in current_fleet if w.get("worker_id") is not None}
                if wid is not None:
                    pre_restart_ids.add(wid)
                client.quitWorker(wid)
                reconnect_deadline = time.time() + max(60.0, timeout)
                reconnected = False
                target_host_ip = _extract_host_ip(str(result.get("hostaddr") or ""))
                while time.time() < reconnect_deadline:
                    time.sleep(poll_interval)
                    try:
                        current_workers = list_online_workers(client)
                    except Exception:
                        continue
                    for cw in current_workers:
                        cw_id = cw.get("worker_id")
                        cw_hname = str(cw.get("hostname", "")).strip().lower()
                        cw_addr = str(cw.get("hostaddr", "")).strip()
                        cw_state = str(cw.get("state", "")).strip().lower()

                        match_hname = bool(result["hostname"] and cw_hname == str(result["hostname"]).strip().lower())
                        cw_ip = _extract_host_ip(cw_addr)
                        match_ip = bool(
                            target_host_ip
                            and target_host_ip not in ("127.0.0.1", "::1")
                            and cw_ip == target_host_ip.lower()
                        )

                        if cw_id not in pre_restart_ids and (match_hname or match_ip) and cw_state == "ready":
                            result["relaunched"] = True
                            result["new_worker_id"] = cw_id
                            result["new_hostaddr"] = cw.get("hostaddr")
                            if orig_target_paused and cw_id is not None:
                                other_workers_paused[cw_id] = True
                            reconnected = True
                            break
                    if reconnected:
                        break
            except Exception as e:
                result["error"] = f"Update succeeded but quitWorker restart failed: {e}"
                result["success"] = False

    finally:
        # 10. Guaranteed teardown: restore other workers' pause states
        for ow_id, was_paused in other_workers_paused.items():
            if hasattr(client, "setWorkerPaused"):
                try:
                    client.setWorkerPaused(ow_id, was_paused)
                except Exception:
                    pass

        # Restore any paused batches
        for bid in paused_existing_batches:
            if hasattr(client, "setBatchPaused"):
                try:
                    client.setBatchPaused(bid, False)
                except Exception:
                    pass

    return result


def update_all_workers_parallel(
    client,
    shared_root: str,
    repo_url: str = DEFAULT_REPO_ARCHIVE_URL,
    timeout: float = 90.0,
    restart: bool = True,
    poll_interval: float = 2.0,
    force: bool = True,
    exclude_coordinator: bool = True,
    new_root: str = "",
    new_source_root: str = "",
) -> list[dict]:
    """Dispatches update signals and lifecycle restarts across all online workers in parallel."""
    if Metashape is None or client is None:
        return [{"error": "Metashape Python API is not available", "success": False}]

    all_online = list_online_workers(client)
    if not all_online:
        return []
    if exclude_coordinator:
        excluded_coords = [w for w in all_online if is_coordinator_worker(w)]
        coord_ids = {id(w) for w in excluded_coords}
        workers = [w for w in all_online if id(w) not in coord_ids]
    else:
        excluded_coords = []
        workers = list(all_online)
    if not workers:
        return []

    initial_workers = list(workers)
    initial_count_by_host: dict[str, int] = {}
    initial_workers_by_host: dict[str, list[dict]] = {}
    for w_init in initial_workers:
        h_init = str(w_init.get("hostname", "")).strip().lower()
        if h_init:
            initial_count_by_host[h_init] = initial_count_by_host.get(h_init, 0) + 1
            initial_workers_by_host.setdefault(h_init, []).append(w_init)

    def _safe_list_workers(fallback: list[dict]) -> list[dict]:
        try:
            res = list_online_workers(client)
            return res if res is not None else fallback
        except Exception:
            return fallback

    def _count_hosts(wlist: list[dict], ready_only: bool = False) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in wlist:
            hk = str(item.get("hostname", "")).strip().lower()
            if not hk:
                continue
            if ready_only and str(item.get("state", "")).lower() not in ("ready", ""):
                continue
            counts[hk] = counts.get(hk, 0) + 1
        return counts

    def _has_missing_hosts(wlist: list[dict]) -> bool:
        if not initial_count_by_host:
            return False
        cur_counts = _count_hosts(wlist, ready_only=False)
        return any(cur_counts.get(h, 0) < cnt for h, cnt in initial_count_by_host.items())

    # 1. Stage fresh update payload once BEFORE pausing any batches or workers
    staged_zip = stage_cluster_update_payload(shared_root, repo_url, force_refresh=True)
    if not staged_zip:
        return [
            {
                "success": False,
                "worker_id": w.get("worker_id"),
                "hostname": w.get("hostname"),
                "hostaddr": w.get("hostaddr"),
                "batch_id": None,
                "relaunched": False,
                "new_worker_id": None,
                "new_hostaddr": None,
                "log": "",
                "error": (
                    "Failed to stage fresh update payload from repository URL; "
                    "aborting update to avoid installing a stale archive."
                ),
            }
            for w in workers
        ]
    payload_sha = _read_payload_meta_sha256(shared_root)
    cluster_shared_dir = os.path.join(shared_root, ".cluster")

    paused_existing_batches: list[int] = []
    orig_worker_paused: dict[int | str, bool] = {
        w.get("worker_id"): bool(w.get("paused", False)) for w in excluded_coords if w.get("worker_id") is not None
    }
    orig_paused_by_wid: dict[Any, bool] = {
        w.get("worker_id"): bool(w.get("paused", False)) for w in all_online if w.get("worker_id") is not None
    }
    orig_paused_by_host: dict[str, bool] = {
        str(w.get("hostname", "")).strip().lower(): bool(w.get("paused", False))
        for w in all_online
        if w.get("hostname")
    }
    worker_batches: list[dict] = []

    try:
        # 2. Always pause queued batches before isolating workers so unpaused workers cannot steal
        # production work; only abort active batches when force=True and target workers are busy.
        target_busy = any(str(w.get("state", "")).lower() not in ("ready", "") for w in workers)
        if hasattr(client, "batchList"):
            try:
                for b in normalize_rpc_list_response(client.batchList(), "batches"):
                    bid = b.get("batch_id")
                    bstate = str(b.get("state", "")).lower()
                    if bid is not None and bstate in ("queued", "pending", "submitted") and not b.get("paused"):
                        if hasattr(client, "setBatchPaused"):
                            client.setBatchPaused(bid, True)
                            paused_existing_batches.append(bid)
                    elif (
                        force
                        and target_busy
                        and bid is not None
                        and bstate in ("inprogress", "running", "active")
                        and not b.get("aborted")
                    ):
                        _safe_abort_batch(client, bid, is_paused=bool(b.get("paused")))
            except Exception:
                pass

        if force:
            # Await workers to transition to ready (only poll if any worker was busy)
            if any(str(w.get("state", "")).lower() not in ("ready", "") for w in workers):
                t0 = time.time()
                while time.time() - t0 < 10.0:
                    time.sleep(1.0)
                    try:
                        fresh = list_online_workers(client)
                    except Exception:
                        continue
                    fresh_ready_counts = _count_hosts(fresh, ready_only=True) if fresh else {}
                    all_initial_ready = not initial_count_by_host or all(
                        fresh_ready_counts.get(h, 0) >= cnt for h, cnt in initial_count_by_host.items()
                    )
                    if (
                        fresh
                        and all_initial_ready
                        and all(str(w.get("state", "")).lower() in ("ready", "") for w in fresh)
                    ):
                        workers = fresh
                        break

                # Workers blocked inside C++ RunScript ignore abortBatch; send watchdog .abort FIRST
                # and only fall back to quitWorker after grace window (avoids double-restart race).
                post_abort_workers = _safe_list_workers([])
                probe_workers = post_abort_workers or workers
                if post_abort_workers and not _has_missing_hosts(post_abort_workers):
                    workers = post_abort_workers
                still_busy = [w for w in probe_workers if str(w.get("state", "")).lower() not in ("ready", "")]
                dispatched_sigs: dict[str, str] = {}
                if still_busy:
                    pre_ids_by_host: dict[str, set[Any]] = {}
                    for bw in still_busy:
                        bwid = bw.get("worker_id")
                        bhname = str(bw.get("hostname", "")).strip()
                        bkey = bhname.lower()
                        if bkey:
                            pre_ids_by_host.setdefault(bkey, set())
                            if bwid is not None:
                                pre_ids_by_host[bkey].add(bwid)
                            if shared_root:
                                try:
                                    dispatched_sigs[bkey] = dispatch_abort_signal(
                                        node_name=bhname, batch_id=bw.get("batch_id"), shared_root=shared_root
                                    )
                                except Exception:
                                    pass

                    # Grace window for watchdog reap (~10s)
                    if dispatched_sigs:
                        wd_deadline = time.time() + 10.0
                        while time.time() < wd_deadline:
                            time.sleep(min(poll_interval, 1.0))
                            try:
                                fresh = list_online_workers(client)
                            except Exception:
                                continue
                            remaining = []
                            for bkey, pre_ids in pre_ids_by_host.items():
                                fresh_ready_for_host = [
                                    w
                                    for w in fresh
                                    if str(w.get("hostname", "")).strip().lower() == bkey
                                    and str(w.get("state", "")).lower() in ("ready", "")
                                    and (w.get("worker_id") is None or w.get("worker_id") not in pre_ids)
                                ]
                                if len(fresh_ready_for_host) < initial_count_by_host.get(bkey, 1):
                                    remaining.append(bkey)
                            if not remaining and not _has_missing_hosts(fresh):
                                workers = fresh
                                break

                    # Clean up ALL dispatched .abort files so self-recovered workers are never killed mid-update
                    for sig_p in dispatched_sigs.values():
                        if sig_p and os.path.isfile(sig_p):
                            try:
                                os.remove(sig_p)
                            except OSError:
                                pass

                # Fallback quitWorker ONLY for nodes still busy after watchdog grace window;
                # wait for both stuck workers AND temporarily offline rebooting workers.
                post_wd_workers = _safe_list_workers([])
                cur_workers = post_wd_workers or probe_workers
                still_stuck = [w for w in cur_workers if str(w.get("state", "")).lower() not in ("ready", "")]
                stuck_ids = {w.get("worker_id") for w in still_stuck if w.get("worker_id") is not None}
                has_missing_initial = _has_missing_hosts(cur_workers)
                if still_stuck and hasattr(client, "quitWorker"):
                    for bw in still_stuck:
                        bwid = bw.get("worker_id")
                        if bwid is not None:
                            try:
                                client.quitWorker(bwid)
                            except Exception:
                                pass
                if (still_stuck or has_missing_initial) and initial_count_by_host:
                    reboot_deadline = time.time() + 25.0
                    while time.time() < reboot_deadline:
                        time.sleep(min(poll_interval, 2.0))
                        try:
                            fresh = list_online_workers(client)
                        except Exception:
                            continue
                        ready_counts = _count_hosts(fresh, ready_only=True) if fresh else {}
                        fresh_ids = {w.get("worker_id") for w in (fresh or []) if w.get("worker_id") is not None}
                        if (
                            fresh
                            and all(ready_counts.get(h, 0) >= cnt for h, cnt in initial_count_by_host.items())
                            and not (stuck_ids & fresh_ids)
                        ):
                            workers = fresh
                            break
                    else:
                        refreshed = _safe_list_workers([])
                        if refreshed:
                            workers = refreshed
                        elif post_wd_workers:
                            workers = post_wd_workers
                elif post_wd_workers:
                    workers = post_wd_workers

        # Record explicit failures for any initial online worker that dropped offline and did not reconnect
        present_counts = _count_hosts(workers, ready_only=False)
        present_ids_by_host: dict[str, set[Any]] = {}
        for cur_w in workers:
            chk = str(cur_w.get("hostname", "")).strip().lower()
            cwid = cur_w.get("worker_id")
            if chk and cwid is not None:
                present_ids_by_host.setdefault(chk, set()).add(cwid)
        for hkey_init, orig_list in initial_workers_by_host.items():
            missing_n = len(orig_list) - present_counts.get(hkey_init, 0)
            if missing_n > 0:
                present_ids = present_ids_by_host.get(hkey_init, set())
                missing_cands = [o for o in orig_list if o.get("worker_id") not in present_ids]
                if len(missing_cands) < missing_n:
                    rest = [o for o in orig_list if o not in missing_cands]
                    missing_cands.extend(rest[: missing_n - len(missing_cands)])
                for orig_w in missing_cands[:missing_n]:
                    wid_init = orig_w.get("worker_id")
                    worker_batches.append(
                        {
                            "success": False,
                            "worker_id": wid_init,
                            "orig_paused": orig_paused_by_wid.get(
                                wid_init, orig_paused_by_host.get(hkey_init, bool(orig_w.get("paused", False)))
                            ),
                            "hostname": orig_w.get("hostname", ""),
                            "hostaddr": orig_w.get("hostaddr"),
                            "batch_id": None,
                            "relaunched": False,
                            "new_worker_id": None,
                            "new_hostaddr": None,
                            "log": "",
                            "error": (
                                f"Worker {orig_w.get('hostname', wid_init)} went offline during abort/reboot "
                                "and did not reconnect before update dispatch."
                            ),
                        }
                    )

        # 3. Record original pause state per worker_id so co-located workers preserve independent pause flags
        for w in workers:
            w_id = w.get("worker_id")
            if w_id is not None:
                hkey = str(w.get("hostname", "")).strip().lower()
                orig_worker_paused[w_id] = orig_paused_by_wid.get(
                    w_id, orig_paused_by_host.get(hkey, bool(w.get("paused", False)))
                )

        for w in workers:
            wid = w.get("worker_id")
            hname = w.get("hostname", "")
            wstate = str(w.get("state", "")).lower()
            node_res = {
                "success": False,
                "worker_id": wid,
                "orig_paused": orig_worker_paused.get(wid, bool(w.get("paused", False))),
                "hostname": hname,
                "hostaddr": w.get("hostaddr"),
                "batch_id": None,
                "relaunched": False,
                "new_worker_id": None,
                "new_hostaddr": None,
                "log": "",
                "error": None,
            }

            if wstate not in ("ready", "") and not force:
                node_res["error"] = f"Worker {hname} is busy ({wstate}). Skipped in safe mode."
                worker_batches.append(node_res)
                continue

            # Isolate target worker (pause all other online workers, including excluded coordinator)
            if hasattr(client, "setWorkerPaused"):
                pause_fleet = list(
                    {
                        w.get("worker_id"): w for w in (excluded_coords + workers) if w.get("worker_id") is not None
                    }.values()
                )
                for other_w in pause_fleet:
                    other_id = other_w.get("worker_id")
                    if other_id is not None:
                        try:
                            client.setWorkerPaused(other_id, other_id != wid)
                        except Exception:
                            pass

            clean_new_root = str(new_root or "").strip()
            clean_new_source_root = str(new_source_root or "").strip()
            res_filename = f"{_sanitize_worker_slug(f'{hname}_{wid}')}_update_result.txt"
            node_res["result_filename"] = res_filename
            rel_project = ensure_cluster_maintenance_project(shared_root, worker_slug=f"{hname}_{wid}")
            batch_project = _resolve_maintenance_batch_path(
                shared_root, rel_project, use_absolute=bool(clean_new_root)
            )
            _abort_stale_maintenance_batches(client, batch_project)

            try:
                task = Metashape.Tasks.RunScript()
                task.code = generate_worker_updater_code(
                    repo_url=repo_url,
                    expected_hostname=hname,
                    shared_cluster_dir=cluster_shared_dir,
                    expected_sha256=payload_sha,
                    result_filename=res_filename,
                    new_root=clean_new_root,
                    new_source_root=clean_new_source_root,
                )
                net_task = task.toNetworkTask()
                batch_id = client.createBatch(batch_project, [net_task])
                node_res["batch_id"] = batch_id
                if hasattr(client, "setBatchWorkerLimit"):
                    client.setBatchWorkerLimit(batch_id, 1)
                client.setBatchPaused(batch_id, False)
            except Exception as e:
                node_res["error"] = f"Failed to dispatch batch: {e}"
                worker_batches.append(node_res)
                continue

            # Poll this isolated worker's quick signal batch (~1-2s) with infinite-retry abort defense
            start_t = time.time()
            while time.time() - start_t < timeout:
                try:
                    bl = client.batchList() if hasattr(client, "batchList") else {}
                except Exception:
                    time.sleep(poll_interval)
                    continue
                batch_entry = None
                for b in normalize_rpc_list_response(bl, "batches"):
                    if b.get("batch_id") == batch_id:
                        batch_entry = b
                        break
                if batch_entry:
                    state = str(batch_entry.get("state", "")).lower()
                    err_cnt = int(batch_entry.get("error_count", 0) or 0)
                    is_failed = bool(batch_entry.get("failed") or batch_entry.get("aborted") or err_cnt > 0)
                    if is_failed or state in ("failed", "aborted", "cancelled"):
                        if state not in ("completed", "finished", "failed", "aborted", "cancelled") and hasattr(
                            client, "abortBatch"
                        ):
                            try:
                                client.abortBatch(batch_id)
                            except Exception:
                                pass
                        last_err = batch_entry.get("last_error")
                        err_detail = (
                            last_err.get("message")
                            if isinstance(last_err, dict) and last_err.get("message")
                            else f"state={state}"
                        )
                        node_res["error"] = f"Batch failed ({err_detail})"
                        break
                    if state in ("completed", "finished"):
                        node_res["success"] = True
                        break
                time.sleep(poll_interval)

            if not node_res["success"] and not node_res["error"]:
                if hasattr(client, "abortBatch"):
                    try:
                        client.abortBatch(batch_id)
                    except Exception:
                        pass
                node_res["error"] = f"Update batch timed out after {timeout}s"

            worker_batches.append(node_res)

        # 5. Read result logs and issue quitWorker BEFORE restoring worker pause states
        pre_restart_ids = {w.get("worker_id") for w in (all_online + workers) if w.get("worker_id") is not None}
        claimed_new_ids: set[Any] = set()
        relaunching_nodes = []
        for nr in worker_batches:
            if nr.get("success"):
                hname = nr.get("hostname") or "unknown"
                rf_candidates = []
                if nr.get("result_filename"):
                    rf_candidates.append(os.path.join(shared_root, ".cluster", str(nr["result_filename"])))
                rf_candidates.append(os.path.join(shared_root, ".cluster", f"{hname}_update_result.txt"))
                for rf_path in rf_candidates:
                    if os.path.isfile(rf_path):
                        try:
                            with open(rf_path, "r", encoding="utf-8") as f:
                                nr["log"] = f.read()
                            break
                        except Exception:
                            pass
                if restart and hasattr(client, "quitWorker") and nr.get("worker_id") is not None:
                    try:
                        client.quitWorker(nr["worker_id"])
                        relaunching_nodes.append(nr)
                    except Exception as e_quit:
                        nr["error"] = f"Update succeeded but quitWorker failed: {e_quit}"
                        nr["success"] = False

        # 6. Await parallel reconnection (budget allows ZIP mirror + Metashape GPU probe on startup)
        if relaunching_nodes:
            reconnect_deadline = time.time() + max(60.0, timeout)
            while time.time() < reconnect_deadline:
                time.sleep(poll_interval)
                try:
                    current_workers = list_online_workers(client)
                except Exception:
                    continue
                for nr in relaunching_nodes:
                    if nr.get("relaunched"):
                        continue
                    target_hname = str(nr.get("hostname", "")).strip().lower()
                    target_ip = _extract_host_ip(str(nr.get("hostaddr") or ""))

                    for cw in current_workers:
                        cw_id = cw.get("worker_id")
                        cw_hname = str(cw.get("hostname", "")).strip().lower()
                        cw_addr = str(cw.get("hostaddr", "")).strip()
                        cw_state = str(cw.get("state", "")).strip().lower()

                        match_hname = bool(target_hname and cw_hname == target_hname)
                        cw_ip = _extract_host_ip(cw_addr)
                        match_ip = bool(
                            target_ip and target_ip not in ("127.0.0.1", "::1") and cw_ip == target_ip.lower()
                        )

                        if (
                            cw_id not in pre_restart_ids
                            and cw_id not in claimed_new_ids
                            and (match_hname or match_ip)
                            and cw_state == "ready"
                        ):
                            nr["relaunched"] = True
                            nr["new_worker_id"] = cw_id
                            nr["new_hostaddr"] = cw.get("hostaddr")
                            if cw_id is not None:
                                claimed_new_ids.add(cw_id)
                                orig_worker_paused[cw_id] = bool(nr.get("orig_paused", False))
                            break

                if all(nr.get("relaunched") for nr in relaunching_nodes):
                    break

    finally:
        # Always restore worker pause states and paused batches
        if hasattr(client, "setWorkerPaused"):
            for orig_wid, was_paused in orig_worker_paused.items():
                try:
                    client.setWorkerPaused(orig_wid, was_paused)
                except Exception:
                    pass
        for bid in paused_existing_batches:
            if hasattr(client, "setBatchPaused"):
                try:
                    client.setBatchPaused(bid, False)
                except Exception:
                    pass

    return worker_batches
