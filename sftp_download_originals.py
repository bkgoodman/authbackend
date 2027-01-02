#!/usr/bin/env python3
"""
Incrementally download full-sized original photos from SFTP for starred entries
in `photos.db`.

Features:
- Connects to SFTP (`makerspace` by default) with username/password
- Queries `photos.db` for starred photos (`starred >= 1` by default)
- Skips files already downloaded locally with matching size (safe to re-run as new
  photos are starred/ranked)
- Uses atomic `.tmp` writes and preserves original remote mtime
- Auto-adds `original_path` and `original_synced_at` columns to `photos.db`
- Periodic progress updates with percentage, throughput, and ETA
"""

import argparse
import getpass
import os
import posixpath
import shutil
import signal
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional

try:
    import paramiko
except ImportError:
    paramiko = None

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None
    ImageOps = None


DEFAULT_HOST = "makerspace"
DEFAULT_PORT = 22
DEFAULT_REMOTE_DIR = "/MakerSpace/Member Folders/Chris Boncoddo1/Photos"
DEFAULT_DB_PATH = "/var/www/makerspace_photos/photos.db"
DEFAULT_PROGRESS_SEC = 5.0
DEFAULT_MAX_SIZE = 1920
DEFAULT_QUALITY = 88


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def format_duration(seconds: Optional[float]) -> str:
    if seconds is None or seconds < 0 or seconds == float("inf"):
        return "unknown"
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes > 0:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def format_bytes(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def ensure_db_columns(conn: sqlite3.Connection) -> None:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(photos)").fetchall()}
    if "original_path" not in cols:
        conn.execute("ALTER TABLE photos ADD COLUMN original_path TEXT")
    if "original_synced_at" not in cols:
        conn.execute("ALTER TABLE photos ADD COLUMN original_synced_at TEXT")
    conn.commit()


def safe_rel_path(remote_path: str, remote_root: str) -> str:
    norm_root = posixpath.normpath(remote_root)
    norm_path = posixpath.normpath(remote_path)
    rel = posixpath.relpath(norm_path, norm_root)
    parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
    return "/".join(parts)


def make_local_original_path(originals_root: Path, remote_path: str, remote_root: str) -> Path:
    rel = safe_rel_path(remote_path, remote_root)
    parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
    return originals_root.joinpath(*parts)


class SFTPClientWrapper:
    def __init__(self, host: str, port: int, username: str, password: str):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.ssh: Optional["paramiko.SSHClient"] = None
        self.sftp: Optional["paramiko.SFTPClient"] = None

    def connect(self) -> None:
        self.close()
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(
            hostname=self.host,
            port=self.port,
            username=self.username,
            password=self.password,
            timeout=30,
            banner_timeout=30,
            auth_timeout=30,
        )
        transport = ssh.get_transport()
        if transport:
            transport.set_keepalive(30)
        self.ssh = ssh
        self.sftp = ssh.open_sftp()

    def ensure_connected(self) -> "paramiko.SFTPClient":
        if self.sftp is None or self.ssh is None:
            self.connect()
        transport = self.ssh.get_transport() if self.ssh else None
        if transport is None or not transport.is_active():
            self.connect()
        assert self.sftp is not None
        return self.sftp

    def close(self) -> None:
        if self.sftp is not None:
            try:
                self.sftp.close()
            except Exception:
                pass
            self.sftp = None
        if self.ssh is not None:
            try:
                self.ssh.close()
            except Exception:
                pass
            self.ssh = None


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Incrementally download full-sized originals from SFTP for starred photos in photos.db."
    )
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help=f"Path to photos.db (default: {DEFAULT_DB_PATH})")
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Directory to store originals (default: <db-dir>/originals)",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"SFTP host (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"SFTP port (default: {DEFAULT_PORT})")
    parser.add_argument("--username", "-u", help="SFTP username (prompts if omitted)")
    parser.add_argument("--password", "-p", help="SFTP password (prompts securely if omitted)")
    parser.add_argument(
        "--remote-dir",
        default=DEFAULT_REMOTE_DIR,
        help=f"Remote SFTP root directory (default: {DEFAULT_REMOTE_DIR!r})",
    )
    parser.add_argument("--min-stars", type=int, default=1, help="Minimum star count to download (default: 1)")
    parser.add_argument("--category", default=None, help="Optional category filter")
    parser.add_argument(
        "--max-size",
        type=int,
        default=DEFAULT_MAX_SIZE,
        help=f"Resize longest side to at most N px for web/carousel (0 = keep full original, default: {DEFAULT_MAX_SIZE})",
    )
    parser.add_argument(
        "--quality",
        type=int,
        default=DEFAULT_QUALITY,
        help=f"JPEG quality when resizing (default: {DEFAULT_QUALITY})",
    )
    parser.add_argument(
        "--owner",
        default="www-data:www-data",
        help="Set file/dir owner as user[:group] (default: www-data:www-data; pass '' to skip)",
    )
    return parser.parse_args(argv)


def apply_owner(path: Path, owner_spec: str, warn_state: Dict[str, bool]) -> None:
    spec = (owner_spec or "").strip()
    if not spec:
        return
    if ":" in spec:
        user, group = spec.split(":", 1)
    else:
        user, group = spec, spec
    try:
        shutil.chown(path, user=user or None, group=group or None)
    except (PermissionError, LookupError) as exc:
        if not warn_state["warned"]:
            print(f"[Warn] Could not chown to {spec} ({exc}); run with sudo/root if Apache needs write access.", file=sys.stderr)
            warn_state["warned"] = True


def resize_for_web(src_path: Path, dest_path: Path, max_size: int, quality: int) -> None:
    with Image.open(src_path) as img:
        img = ImageOps.exif_transpose(img)
        if max(img.size) > max_size:
            resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS)
            img.thumbnail((max_size, max_size), resampling)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        elif img.mode == "L":
            img = img.convert("RGB")
        tmp_out = dest_path.with_suffix(".web.tmp.jpg")
        img.save(tmp_out, format="JPEG", quality=quality, optimize=True)
        os.replace(tmp_out, dest_path)


def sync_originals(
    conn: sqlite3.Connection,
    sftp_wrapper: SFTPClientWrapper,
    originals_root: Path,
    remote_root: str,
    min_stars: int,
    category: Optional[str],
    stop_flag: Dict[str, bool],
    max_size: int = DEFAULT_MAX_SIZE,
    quality: int = DEFAULT_QUALITY,
    owner: str = "www-data:www-data",
) -> int:
    ensure_db_columns(conn)
    originals_root.mkdir(parents=True, exist_ok=True)
    warn_state = {"warned": False}
    apply_owner(originals_root, owner, warn_state)

    clauses = ["is_image = 1", "status = 'done'", "starred >= ?"]
    params = [min_stars]
    if category:
        clauses.append("category = ?")
        params.append(category)

    where_sql = " AND ".join(clauses)
    rows = conn.execute(
        f"""
        SELECT id, remote_path, file_name, file_size, remote_mtime, original_path, original_synced_at
        FROM photos
        WHERE {where_sql}
        ORDER BY id ASC
        """,
        params,
    ).fetchall()

    to_download = []
    already_synced = 0
    for r in rows:
        dest = make_local_original_path(originals_root, r["remote_path"], remote_root)
        if max_size > 0:
            dest = dest.with_suffix(".jpg")
        if r["original_path"] and Path(r["original_path"]).is_file() and r["original_synced_at"]:
            already_synced += 1
        elif dest.is_file() and (max_size > 0 or r["file_size"] is None or dest.stat().st_size == r["file_size"]):
            already_synced += 1
            if r["original_path"] != str(dest):
                conn.execute(
                    "UPDATE photos SET original_path = ?, original_synced_at = ? WHERE id = ?",
                    (str(dest), utc_now_iso(), r["id"]),
                )
        else:
            to_download.append((r, dest))

    conn.commit()
    total_needed = len(to_download)
    print(f"[Sync] Matching starred photos: {len(rows)} | Already present locally: {already_synced} | To download: {total_needed}")

    if total_needed == 0:
        return 0

    start_mono = time.monotonic()
    last_report = start_mono
    downloaded = 0
    errors = 0
    bytes_done = 0

    for idx, (row, dest) in enumerate(to_download, start=1):
        if stop_flag["stop"]:
            break

        dest.parent.mkdir(parents=True, exist_ok=True)
        # Ensure new subdirectories are also owned by www-data
        cur_dir = dest.parent
        while cur_dir != originals_root and originals_root in cur_dir.parents:
            apply_owner(cur_dir, owner, warn_state)
            cur_dir = cur_dir.parent
        tmp_dest = dest.with_suffix(dest.suffix + ".tmp")

        try:
            sftp = sftp_wrapper.ensure_connected()
            try:
                sftp.get(row["remote_path"], str(tmp_dest))
            except Exception:
                sftp_wrapper.connect()
                sftp = sftp_wrapper.ensure_connected()
                sftp.get(row["remote_path"], str(tmp_dest))

            if max_size > 0 and Image is not None:
                resize_for_web(tmp_dest, dest, max_size, quality)
                try:
                    tmp_dest.unlink()
                except Exception:
                    pass
            else:
                os.replace(tmp_dest, dest)

            if row["remote_mtime"] is not None:
                os.utime(dest, (row["remote_mtime"], row["remote_mtime"]))
            apply_owner(dest, owner, warn_state)

            conn.execute(
                "UPDATE photos SET original_path = ?, original_synced_at = ? WHERE id = ?",
                (str(dest), utc_now_iso(), row["id"]),
            )
            conn.commit()
            downloaded += 1
            bytes_done += dest.stat().st_size
        except Exception as exc:
            errors += 1
            if tmp_dest.exists():
                try:
                    tmp_dest.unlink()
                except Exception:
                    pass
            print(f"[Error] {row['remote_path']}: {exc}", file=sys.stderr)

        now_mono = time.monotonic()
        if idx == total_needed or (now_mono - last_report) >= DEFAULT_PROGRESS_SEC:
            elapsed = now_mono - start_mono
            pct = (idx / total_needed) * 100.0
            rate = (idx / elapsed) if elapsed > 0 else 0.0
            bps = (bytes_done / elapsed) if elapsed > 0 else 0.0
            rem = total_needed - idx
            eta = (rem / rate) if rate > 0 and rem > 0 else 0.0
            eta_clock = (datetime.now() + timedelta(seconds=eta)).strftime("%H:%M:%S") if rem > 0 else "done"
            print(
                f"[Progress] {idx}/{total_needed} ({pct:.1f}%) | "
                f"downloaded={downloaded}, err={errors} | "
                f"{format_bytes(int(bps))}/s | ETA={format_duration(eta)} ({eta_clock})"
            )
            last_report = now_mono

    print(f"[Done] Downloaded {downloaded} originals ({format_bytes(bytes_done)}), errors={errors}.")
    return 1 if errors > 0 else 0


def main(argv=None) -> int:
    if paramiko is None:
        print("Missing dependency: paramiko. Install with: pip install paramiko", file=sys.stderr)
        return 1

    args = parse_args(argv)
    db_str = args.db if args.db != DEFAULT_DB_PATH else (os.environ.get("PHOTO_DB_PATH") or args.db)
    db_path = Path(db_str).resolve()
    if not db_path.is_file():
        print(f"Database not found: {db_path}", file=sys.stderr)
        return 1
    print(f"[DB] Using database: {db_path}")

    originals_root = Path(args.output_dir).resolve() if args.output_dir else (db_path.parent / "originals").resolve()
    username = args.username or input(f"SFTP Username for {args.host}: ").strip()
    if not username:
        print("Username is required.", file=sys.stderr)
        return 1
    password = args.password if args.password is not None else getpass.getpass(f"SFTP Password for {username}@{args.host}: ")

    stop_flag = {"stop": False}

    def handle_sigint(signum, frame):
        if not stop_flag["stop"]:
            print("\n[Signal] Stopping after current file...")
            stop_flag["stop"] = True

    signal.signal(signal.SIGINT, handle_sigint)
    signal.signal(signal.SIGTERM, handle_sigint)

    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")

    sftp_wrapper = SFTPClientWrapper(args.host, args.port, username, password)
    try:
        print(f"[SFTP] Connecting to {username}@{args.host}:{args.port}...")
        sftp_wrapper.connect()
        return sync_originals(
            conn=conn,
            sftp_wrapper=sftp_wrapper,
            originals_root=originals_root,
            remote_root=args.remote_dir,
            min_stars=args.min_stars,
            category=args.category,
            stop_flag=stop_flag,
            max_size=args.max_size,
            quality=args.quality,
            owner=args.owner,
        )
    finally:
        sftp_wrapper.close()
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
