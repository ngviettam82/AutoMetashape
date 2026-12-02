# Copyright (c) 2026, AutoMetashape Contributors.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""AutoMetashape Autonomous Worker Fleet Remote Updater CLI.

Dispatches in-place codebase updates and graceful auto-reconnect restarts across
connected Metashape Pro cluster worker nodes from the coordinator host.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPTS_DIR, ".."))
_SOURCE_DIR = os.path.join(_REPO_ROOT, "source")
if _SOURCE_DIR not in sys.path:
    sys.path.insert(0, _SOURCE_DIR)

try:
    import Metashape
except ImportError:
    Metashape = None

from autometashape.cluster.abort import _split_host_port
from autometashape.cluster.config import load_cluster_config
from autometashape.cluster.hardware import find_metashape_path, get_primary_lan_ip, resolve_cluster_server_address
from autometashape.cluster.updater import (
    DEFAULT_REPO_ARCHIVE_URL,
    _extract_host_ip,
    is_coordinator_worker,
    list_online_workers,
    update_all_workers_parallel,
    update_remote_worker,
)
from autometashape.ipc.protocol import configure_utf8_stdio


def build_arg_parser() -> argparse.ArgumentParser:
    """Construct CLI argument parser for fleet updater."""
    parser = argparse.ArgumentParser(
        description="AutoMetashape Autonomous Worker Fleet Remote Updater",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--host",
        "--server",
        dest="host",
        type=str,
        default="",
        help="Cluster Coordinator Server host (default: primary LAN IP or 127.0.0.1:5840)",
    )
    parser.add_argument(
        "--root",
        "--result-root",
        "--result-share",
        dest="root",
        type=str,
        default="",
        help="Shared network storage UNC path (e.g. \\\\HOST_PC\\SharedMetashape)",
    )
    parser.add_argument(
        "--set-root",
        dest="set_root",
        type=str,
        default="",
        help="Persist a new shared storage UNC path into worker_config.json before restarting workers",
    )
    parser.add_argument(
        "--set-source-root",
        dest="set_source_root",
        type=str,
        default="",
        help="Persist a new data source UNC path into worker_config.json before restarting workers",
    )
    parser.add_argument(
        "--node",
        type=str,
        default="",
        help="Target worker node name or ID (or 'canary' for single node, or 'all')",
    )
    parser.add_argument(
        "--no-restart",
        action="store_true",
        help="Only update codebase files without triggering worker daemon auto-reconnect restart",
    )
    parser.add_argument(
        "--repo-url",
        type=str,
        default=DEFAULT_REPO_ARCHIVE_URL,
        help="GitHub release or archive zip URL",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List all online cluster workers and exit",
    )
    parser.add_argument(
        "--force",
        dest="force",
        action="store_true",
        default=True,
        help="Force worker to abort any active in-progress processing and update immediately (default: enabled)",
    )
    parser.add_argument(
        "--safe",
        "--no-force",
        dest="force",
        action="store_false",
        help="Safe mode: skip workers that are currently busy processing active projects",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=90.0,
        help="Maximum timeout in seconds per worker update batch",
    )
    parser.add_argument(
        "--include-coordinator",
        action="store_true",
        default=False,
        help="Include the local coordinator host worker in canary or --node all rollouts",
    )
    parser.add_argument(
        "--no-reexec",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    return parser


def main() -> int:
    """CLI entrypoint with automatic Metashape runtime re-exec."""
    configure_utf8_stdio()
    parser = build_arg_parser()
    args = parser.parse_args()

    # If Metashape module is not loaded in current Python runtime, re-exec via metashape.exe
    if Metashape is None and not args.no_reexec:
        ms_exe = find_metashape_path()
        if not ms_exe or not os.path.isfile(ms_exe):
            print("[FATAL ERROR] Agisoft Metashape Professional binary not found.", file=sys.stderr)
            return 1
        cmd = [ms_exe]
        env = os.environ.copy()
        if sys.platform.startswith("linux") and not env.get("DISPLAY"):
            cmd.extend(["-platform", "offscreen"])
            env.setdefault("QT_QPA_PLATFORM", "offscreen")
        cmd.extend(["-r", os.path.abspath(__file__), "--no-reexec"] + sys.argv[1:])
        proc = subprocess.run(cmd, env=env)
        return proc.returncode
    if Metashape is None:
        print("[FATAL ERROR] Metashape Python module is unavailable in this runtime.", file=sys.stderr)
        return 1

    # Resolve host (CLI -> server_config.json -> primary LAN IP)
    raw_host = args.host.strip()
    sc_host = None if raw_host else load_cluster_config(filename="server_config.json")
    host = resolve_cluster_server_address(cli_server=raw_host, config=sc_host, lan_ip_fn=get_primary_lan_ip)
    srv_ip, srv_port = _split_host_port(host, 5840)

    print("=" * 72)
    print("  AutoMetashape Autonomous Worker Fleet Remote Updater")
    print(f"  Cluster Server : {host}")
    print(f"  Storage Root   : {args.root or '(not specified)'}")
    print("=" * 72)

    client = Metashape.NetworkClient()
    try:
        from autometashape.cluster.hardware import connect_network_client

        connect_network_client(client, srv_ip, srv_port)
    except Exception as e:
        print(f"[FATAL ERROR] Failed to connect to Metashape Server at {host}: {e}", file=sys.stderr)
        return 1

    try:
        online_workers = list_online_workers(client)
        if args.list:
            print(f"\n[Fleet] Discovered {len(online_workers)} online worker node(s):")
            for w in online_workers:
                print(
                    f"  - Worker ID={w.get('worker_id')} | Host={w.get('hostaddr')} | "
                    f"Name={w.get('hostname')} | State={w.get('state')} | Paused={w.get('paused')}"
                )
            return 0

        if not online_workers:
            print("[ERROR] No active cluster workers are currently connected to the server.", file=sys.stderr)
            return 1

        root_val = args.root.strip()
        if not root_val:
            root_val = args.set_root.strip()
        if not root_val:
            root_val = os.environ.get("AUTOMETASHAPE_CLUSTER_ROOT", "").strip()
        if not root_val:
            sc = load_cluster_config(filename="server_config.json")
            root_val = str(sc.get("root", "") or sc.get("network_path", "")).strip()
        if not root_val:
            wc = load_cluster_config(filename="worker_config.json")
            root_val = str(wc.get("root", "") or wc.get("network_path", "")).strip()

        if not root_val:
            print(
                "[FATAL ERROR] Shared storage root path is required. Provide --root or configure via worker_config.json.",
                file=sys.stderr,
            )
            return 1
        args.root = root_val

        # Resolve target nodes
        targets = []
        target_arg = args.node.strip()
        eligible_workers = (
            list(online_workers)
            if args.include_coordinator
            else [w for w in online_workers if not is_coordinator_worker(w)]
        )
        excluded_count = len(online_workers) - len(eligible_workers)
        if not target_arg or target_arg.lower() == "canary":
            if excluded_count:
                print(
                    f"[Coordinator Gate] Excluded {excluded_count} coordinator host worker(s) "
                    "(pass --include-coordinator to include)."
                )
            if not eligible_workers:
                print(
                    "[ERROR] Only coordinator host worker(s) are online; cannot run remote canary without "
                    "--include-coordinator.",
                    file=sys.stderr,
                )
                return 1
            # Default to single remote canary node
            targets = [eligible_workers[0]]
            print(
                f"[Canary Protocol] Selected single canary node: {targets[0].get('hostname')} (ID={targets[0].get('worker_id')})"
            )
        elif target_arg.lower() == "all":
            if excluded_count:
                print(
                    f"[Coordinator Gate] Excluded {excluded_count} coordinator host worker(s) from --node all "
                    "(pass --include-coordinator to include)."
                )
            if not eligible_workers:
                print(
                    "[ERROR] No eligible remote workers connected (coordinator excluded; "
                    "pass --include-coordinator to update the coordinator host).",
                    file=sys.stderr,
                )
                return 1
            print(f"[Fleet Update] Updating {len(eligible_workers)} eligible worker node(s) in parallel...")
            results = update_all_workers_parallel(
                client=client,
                shared_root=root_val,
                repo_url=args.repo_url,
                timeout=args.timeout,
                restart=not args.no_restart,
                force=args.force,
                exclude_coordinator=not args.include_coordinator,
                new_root=args.set_root.strip(),
                new_source_root=args.set_source_root.strip(),
            )
            success_count = 0
            fail_count = 0
            for r in results:
                nname = r.get("hostname") or str(r.get("worker_id"))
                relaunch_ok = args.no_restart or bool(r.get("relaunched"))
                if r.get("success") and relaunch_ok:
                    success_count += 1
                    print(f"  [OK] Update signal registered on {nname} (Batch #{r.get('batch_id')})!")
                    if r.get("relaunched"):
                        print(
                            f"  [OK] Node successfully restarted into fresh worker (New ID={r.get('new_worker_id')}, Addr={r.get('new_hostaddr')})!"
                        )
                elif r.get("success") and not relaunch_ok:
                    fail_count += 1
                    print(
                        f"  [FAILED] Update signal sent to {nname} (Batch #{r.get('batch_id')}), "
                        "but restart confirmation timed out.",
                        file=sys.stderr,
                    )
                else:
                    fail_count += 1
                    print(f"  [FAILED] Worker update failed on {nname}: {r.get('error')}", file=sys.stderr)

            print("\n" + "=" * 72)
            print(f"  Parallel Fleet Update Complete: {success_count} succeeded, {fail_count} failed.")
            print("=" * 72)
            return 0 if fail_count == 0 else 1
        else:
            matched = None
            target_low = target_arg.lower()
            for w in online_workers:
                haddr = str(w.get("hostaddr", "")).strip().lower()
                hip = _extract_host_ip(haddr)
                if (
                    str(w.get("worker_id")) == target_arg
                    or str(w.get("hostname", "")).lower() == target_low
                    or haddr == target_low
                    or (hip and hip == target_low)
                ):
                    matched = w
                    break
            if not matched:
                print(f"[ERROR] Worker node '{target_arg}' not found among online workers.", file=sys.stderr)
                return 1
            targets = [matched]

        # Execute updates
        success_count = 0
        fail_count = 0
        for node in targets:
            target_hostname = str(node.get("hostname") or "").strip()
            target_wid = node.get("worker_id")
            target_name = target_hostname or str(target_wid)
            # Re-query current online workers: match exact worker_id + hostname first (safe for multi-worker hosts)
            fresh_workers = list_online_workers(client)
            matched = None
            if target_wid is not None:
                matched = next(
                    (
                        fw
                        for fw in fresh_workers
                        if fw.get("worker_id") == target_wid
                        and (
                            not target_hostname
                            or str(fw.get("hostname", "")).strip().lower() == target_hostname.lower()
                        )
                    ),
                    None,
                )
            if matched is None and target_wid is None and target_hostname:
                matched = next(
                    (
                        fw
                        for fw in fresh_workers
                        if str(fw.get("hostname", "")).strip().lower() == target_hostname.lower()
                    ),
                    None,
                )
            if matched is None and target_hostname:
                matched = next(
                    (
                        fw
                        for fw in fresh_workers
                        if str(fw.get("hostname", "")).strip().lower() == target_hostname.lower()
                    ),
                    None,
                )

            active_node = matched if matched else node
            nid = active_node.get("worker_id")
            nname = active_node.get("hostname") or target_name
            naddr = active_node.get("hostaddr")
            target_key = nid if nid is not None else nname
            print(f"\n>>> Dispatching / updating node: {nname} (ID={nid}, Addr={naddr})...")

            res = update_remote_worker(
                client=client,
                worker_id_or_name=target_key,
                shared_root=root_val,
                repo_url=args.repo_url,
                timeout=args.timeout,
                restart=not args.no_restart,
                force=args.force,
                new_root=args.set_root.strip(),
                new_source_root=args.set_source_root.strip(),
            )

            relaunch_ok = args.no_restart or bool(res.get("relaunched"))
            if res.get("success") and relaunch_ok:
                success_count += 1
                print(f"  [OK] Codebase mirrored successfully on {nname} (Batch #{res.get('batch_id')})!")
                if res.get("relaunched"):
                    print(
                        f"  [OK] Node successfully restarted into fresh worker (New ID={res.get('new_worker_id')}, Addr={res.get('new_hostaddr')})!"
                    )
            elif res.get("success") and not relaunch_ok:
                fail_count += 1
                print(
                    f"  [FAILED] Codebase updated on {nname}, but restart confirmation timed out.",
                    file=sys.stderr,
                )
            else:
                fail_count += 1
                print(f"  [FAILED] Worker update failed on {nname}: {res.get('error')}", file=sys.stderr)

        print("\n" + "=" * 72)
        print(f"  Update Complete: {success_count} succeeded, {fail_count} failed.")
        print("=" * 72)
        return 0 if fail_count == 0 else 1
    finally:
        if hasattr(client, "disconnect"):
            try:
                client.disconnect()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
