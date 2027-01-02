#!/usr/bin/env python3
"""
Recursively crawl an SFTP photo directory, build local 400x400 thumbnails,
and track all files, metadata, progress, and curation fields in a local SQLite DB.

Supports:
- Resuming interrupted crawls and interrupted thumbnail generation
- Incremental syncs (detecting new or modified remote files)
- Periodic progress updates with percentage, rate, ETA, and estimated completion
- Star/category/tag/notes fields in SQLite for downstream photo curation
"""

import argparse
import getpass
import io
import os
import posixpath
import signal
import sqlite3
import stat
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple

try:
    import paramiko
except ImportError:
    paramiko = None

try:
    from PIL import Image, ImageOps, UnidentifiedImageError
except ImportError:
    Image = None
    ImageOps = None
    UnidentifiedImageError = Exception


DEFAULT_HOST = "makerspace"
DEFAULT_PORT = 22
DEFAULT_REMOTE_DIR = "/MakerSpace/Member Folders/Chris Boncoddo1/Photos"
DEFAULT_OUTPUT_DIR = "/var/www/makerspace_photos"
DEFAULT_THUMB_SIZE = 400
DEFAULT_PROGRESS_INTERVAL_SEC = 5.0
DEFAULT_PROGRESS_INTERVAL_FILES = 25

IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".bmp",
    ".webp",
    ".tif",
    ".tiff",
}


class StopRequested(Exception):
    """Raised when the user requests a graceful stop (e.g. SIGINT)."""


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


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS photos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            remote_path TEXT NOT NULL UNIQUE,
            folder_name TEXT NOT NULL,
            file_name TEXT NOT NULL,
            file_size INTEGER,
            remote_mtime REAL,
            remote_mtime_iso TEXT,
            exif_date TEXT,
            width INTEGER,
            height INTEGER,
            resolution TEXT,
            is_image INTEGER NOT NULL DEFAULT 0,
            thumb_path TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            error_message TEXT,
            discovered_at TEXT NOT NULL,
            processed_at TEXT,
            -- Phase 2 curation fields
            starred INTEGER NOT NULL DEFAULT 0,
            category TEXT,
            tags TEXT,
            notes TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_photos_status ON photos(status);
        CREATE INDEX IF NOT EXISTS idx_photos_folder ON photos(folder_name);
        CREATE INDEX IF NOT EXISTS idx_photos_starred ON photos(starred);
        CREATE INDEX IF NOT EXISTS idx_photos_category ON photos(category);

        CREATE TABLE IF NOT EXISTS crawl_folders (
            folder_path TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'pending',
            discovered_at TEXT NOT NULL,
            crawled_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_crawl_folders_status ON crawl_folders(status);

        CREATE TABLE IF NOT EXISTS sync_state (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        """
    )
    conn.commit()
    return conn


def get_state(conn: sqlite3.Connection, key: str, default: Optional[str] = None) -> Optional[str]:
    row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """
        INSERT INTO sync_state (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, value),
    )


def safe_rel_path(remote_path: str, remote_root: str) -> str:
    """Return a sanitized relative POSIX path under remote_root."""
    norm_root = posixpath.normpath(remote_root)
    norm_path = posixpath.normpath(remote_path)
    rel = posixpath.relpath(norm_path, norm_root)
    parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
    return "/".join(parts)


def make_local_thumb_path(thumb_root: Path, rel_file_path: str) -> Path:
    rel_p = Path(*[p for p in rel_file_path.split("/") if p not in ("", ".", "..")])
    return (thumb_root / rel_p).with_suffix(rel_p.suffix + ".jpg")


def extract_exif_date(img: "Image.Image") -> Optional[str]:
    try:
        exif = img.getexif()
        if not exif:
            return None
        # 36867 = DateTimeOriginal, 36868 = DateTimeDigitized, 306 = DateTime
        for tag_id in (36867, 36868, 306):
            val = exif.get(tag_id)
            if val:
                return str(val).strip()
    except Exception:
        pass
    return None


def is_likely_image(filename: str) -> bool:
    ext = posixpath.splitext(filename)[1].lower()
    return ext in IMAGE_EXTENSIONS


def process_image_bytes(
    data: bytes,
    thumb_path: Path,
    thumb_size: int,
) -> Tuple[int, int, Optional[str]]:
    """
    Open image bytes, extract resolution & EXIF date, and write a thumbnail.
    Returns (width, height, exif_date).
    """
    with Image.open(io.BytesIO(data)) as img:
        img = ImageOps.exif_transpose(img)
        width, height = img.size
        exif_date = extract_exif_date(img)

        thumb = img.copy()
        resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS)
        thumb.thumbnail((thumb_size, thumb_size), resampling)

        if thumb.mode not in ("RGB", "L"):
            thumb = thumb.convert("RGB")
        elif thumb.mode == "L":
            thumb = thumb.convert("RGB")

        thumb_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = thumb_path.with_suffix(".tmp.jpg")
        thumb.save(tmp_path, format="JPEG", quality=85, optimize=True)
        os.replace(tmp_path, thumb_path)

    return width, height, exif_date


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


def crawl_remote_tree(
    conn: sqlite3.Connection,
    sftp_wrapper: SFTPClientWrapper,
    remote_root: str,
    rescan: bool,
    stop_flag: Dict[str, bool],
) -> None:
    """
    Recursively crawl remote_root using crawl_folders as a persistent queue.
    - If rescan is True, or if no crawl_folders exist yet, or if a previous crawl
      already completed, seeds/resets crawl_folders from remote_root.
    - If a previous crawl was interrupted (pending rows exist in crawl_folders),
      resumes from the remaining pending folders unless rescan=True.
    """
    pending_count = conn.execute(
        "SELECT COUNT(*) AS c FROM crawl_folders WHERE status = 'pending'"
    ).fetchone()["c"]
    crawl_completed = get_state(conn, "crawl_completed", "0") == "1"
    pending_photos = conn.execute(
        "SELECT COUNT(*) AS c FROM photos WHERE status = 'pending'"
    ).fetchone()["c"]

    if not rescan and pending_count == 0 and crawl_completed and pending_photos > 0:
        print(
            f"[Crawl] Previous crawl already completed and {pending_photos} files are "
            "still pending; skipping crawl to resume processing (use --rescan to re-crawl)."
        )
        return

    if rescan or pending_count == 0:
        if rescan:
            print(f"[Crawl] Rescanning remote tree from: {remote_root}")
        else:
            print(f"[Crawl] Starting directory crawl from: {remote_root}")
        conn.execute("DELETE FROM crawl_folders")
        conn.execute(
            "INSERT INTO crawl_folders (folder_path, status, discovered_at) VALUES (?, 'pending', ?)",
            (posixpath.normpath(remote_root), utc_now_iso()),
        )
        set_state(conn, "crawl_completed", "0")
        conn.commit()
    else:
        print(f"[Crawl] Resuming interrupted crawl ({pending_count} pending folders)...")

    folders_crawled = 0
    files_discovered = 0
    last_report = time.monotonic()

    while not stop_flag["stop"]:
        row = conn.execute(
            "SELECT folder_path FROM crawl_folders WHERE status = 'pending' ORDER BY folder_path LIMIT 1"
        ).fetchone()
        if not row:
            break

        folder_path = row["folder_path"]
        sftp = sftp_wrapper.ensure_connected()

        try:
            entries = sftp.listdir_attr(folder_path)
        except Exception as exc:
            # Retry once on transient connection error
            print(f"[Crawl] Error listing {folder_path}: {exc}. Reconnecting...")
            sftp_wrapper.connect()
            sftp = sftp_wrapper.ensure_connected()
            entries = sftp.listdir_attr(folder_path)

        now_iso = utc_now_iso()
        subdirs = []

        for attr in entries:
            name = attr.filename
            if name in (".", ".."):
                continue
            full_path = posixpath.join(folder_path, name)
            mode = attr.st_mode or 0

            if stat.S_ISDIR(mode):
                subdirs.append(full_path)
            elif stat.S_ISREG(mode):
                rel_file = safe_rel_path(full_path, remote_root)
                rel_folder = posixpath.dirname(rel_file)
                if rel_folder == ".":
                    rel_folder = ""
                mtime = float(attr.st_mtime) if attr.st_mtime is not None else None
                mtime_iso = (
                    datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(timespec="seconds")
                    if mtime is not None
                    else None
                )
                size = int(attr.st_size) if attr.st_size is not None else None

                existing = conn.execute(
                    "SELECT id, file_size, remote_mtime, status FROM photos WHERE remote_path = ?",
                    (full_path,),
                ).fetchone()

                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO photos (
                            remote_path, folder_name, file_name, file_size,
                            remote_mtime, remote_mtime_iso, status, discovered_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                        """,
                        (full_path, rel_folder, name, size, mtime, mtime_iso, now_iso),
                    )
                else:
                    # Incremental check: re-queue if size or mtime changed
                    if existing["file_size"] != size or existing["remote_mtime"] != mtime:
                        conn.execute(
                            """
                            UPDATE photos
                            SET folder_name = ?, file_name = ?, file_size = ?,
                                remote_mtime = ?, remote_mtime_iso = ?,
                                status = 'pending', error_message = NULL
                            WHERE id = ?
                            """,
                            (rel_folder, name, size, mtime, mtime_iso, existing["id"]),
                        )

                files_discovered += 1

        for sd in subdirs:
            conn.execute(
                """
                INSERT OR IGNORE INTO crawl_folders (folder_path, status, discovered_at)
                VALUES (?, 'pending', ?)
                """,
                (sd, now_iso),
            )

        conn.execute(
            "UPDATE crawl_folders SET status = 'crawled', crawled_at = ? WHERE folder_path = ?",
            (now_iso, folder_path),
        )
        conn.commit()
        folders_crawled += 1

        now_mono = time.monotonic()
        if now_mono - last_report >= DEFAULT_PROGRESS_INTERVAL_SEC:
            remaining_folders = conn.execute(
                "SELECT COUNT(*) AS c FROM crawl_folders WHERE status = 'pending'"
            ).fetchone()["c"]
            print(
                f"[Crawl] Folders crawled: {folders_crawled} | "
                f"Queued folders: {remaining_folders} | "
                f"Files seen this pass: {files_discovered}"
            )
            last_report = now_mono

    if not stop_flag["stop"]:
        set_state(conn, "crawl_completed", "1")
        set_state(conn, "last_crawl_at", utc_now_iso())
        conn.commit()
        print(
            f"[Crawl] Complete. Folders crawled this pass: {folders_crawled}, "
            f"files seen: {files_discovered}."
        )


def print_progress(
    conn: sqlite3.Connection,
    run_start_mono: float,
    run_processed: int,
    run_bytes: int,
) -> None:
    stats = conn.execute(
        """
        SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done_cnt,
            SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS skipped_cnt,
            SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS error_cnt,
            SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending_cnt,
            COALESCE(SUM(CASE WHEN status = 'pending' THEN COALESCE(file_size, 0) ELSE 0 END), 0) AS pending_bytes
        FROM photos
        """
    ).fetchone()

    total = stats["total"] or 0
    done = stats["done_cnt"] or 0
    skipped = stats["skipped_cnt"] or 0
    errors = stats["error_cnt"] or 0
    pending = stats["pending_cnt"] or 0
    completed = done + skipped + errors

    pct = (completed / total * 100.0) if total > 0 else 100.0
    elapsed = time.monotonic() - run_start_mono
    rate_files = (run_processed / elapsed) if elapsed > 0 and run_processed > 0 else 0.0
    rate_bytes = (run_bytes / elapsed) if elapsed > 0 and run_bytes > 0 else 0.0

    eta_sec: Optional[float] = None
    eta_clock = "unknown"
    if rate_files > 0 and pending > 0:
        eta_sec = pending / rate_files
        eta_dt = datetime.now() + timedelta(seconds=eta_sec)
        eta_clock = eta_dt.strftime("%Y-%m-%d %H:%M:%S")
    elif pending == 0:
        eta_sec = 0.0
        eta_clock = "done"

    print(
        f"[Progress] {completed}/{total} ({pct:.1f}%) | "
        f"done={done}, skipped={skipped}, err={errors}, remaining={pending} | "
        f"rate={rate_files:.2f} files/s ({format_bytes(int(rate_bytes))}/s) | "
        f"ETA={format_duration(eta_sec)} (est. completion: {eta_clock})"
    )


def process_pending_files(
    conn: sqlite3.Connection,
    sftp_wrapper: SFTPClientWrapper,
    remote_root: str,
    thumb_root: Path,
    thumb_size: int,
    retry_errors: bool,
    progress_every_files: int,
    progress_every_sec: float,
    stop_flag: Dict[str, bool],
) -> None:
    statuses = ("pending", "error") if retry_errors else ("pending",)
    placeholders = ",".join("?" for _ in statuses)

    total_to_process = conn.execute(
        f"SELECT COUNT(*) AS c FROM photos WHERE status IN ({placeholders})",
        statuses,
    ).fetchone()["c"]

    if total_to_process == 0:
        print("[Process] No pending files to process.")
        print_progress(conn, time.monotonic(), 0, 0)
        return

    print(f"[Process] {total_to_process} files queued for thumbnailing/metadata...")
    run_start = time.monotonic()
    last_report = run_start
    run_processed = 0
    run_bytes = 0

    while not stop_flag["stop"]:
        rows = conn.execute(
            f"""
            SELECT id, remote_path, folder_name, file_name, file_size, thumb_path
            FROM photos
            WHERE status IN ({placeholders})
            ORDER BY folder_name, file_name
            LIMIT 50
            """,
            statuses,
        ).fetchall()

        if not rows:
            break

        for row in rows:
            if stop_flag["stop"]:
                break

            photo_id = row["id"]
            remote_path = row["remote_path"]
            file_name = row["file_name"]
            file_size = row["file_size"] or 0
            rel_file = safe_rel_path(remote_path, remote_root)
            local_thumb = make_local_thumb_path(thumb_root, rel_file)

            if not is_likely_image(file_name):
                conn.execute(
                    """
                    UPDATE photos
                    SET is_image = 0, status = 'skipped', error_message = NULL, processed_at = ?
                    WHERE id = ?
                    """,
                    (utc_now_iso(), photo_id),
                )
                conn.commit()
                run_processed += 1
                continue

            try:
                sftp = sftp_wrapper.ensure_connected()
                buf = io.BytesIO()
                try:
                    sftp.getfo(remote_path, buf)
                except Exception:
                    # Reconnect once and retry transfer
                    sftp_wrapper.connect()
                    sftp = sftp_wrapper.ensure_connected()
                    buf = io.BytesIO()
                    sftp.getfo(remote_path, buf)

                data = buf.getvalue()
                width, height, exif_date = process_image_bytes(data, local_thumb, thumb_size)
                resolution = f"{width}x{height}"

                conn.execute(
                    """
                    UPDATE photos
                    SET is_image = 1,
                        width = ?,
                        height = ?,
                        resolution = ?,
                        exif_date = ?,
                        thumb_path = ?,
                        status = 'done',
                        error_message = NULL,
                        processed_at = ?
                    WHERE id = ?
                    """,
                    (
                        width,
                        height,
                        resolution,
                        exif_date,
                        str(local_thumb),
                        utc_now_iso(),
                        photo_id,
                    ),
                )
                conn.commit()
                run_processed += 1
                run_bytes += len(data) if data else file_size

            except UnidentifiedImageError as exc:
                conn.execute(
                    """
                    UPDATE photos
                    SET is_image = 0, status = 'skipped', error_message = ?, processed_at = ?
                    WHERE id = ?
                    """,
                    (f"Unidentified image: {exc}", utc_now_iso(), photo_id),
                )
                conn.commit()
                run_processed += 1

            except Exception as exc:
                conn.execute(
                    """
                    UPDATE photos
                    SET status = 'error', error_message = ?, processed_at = ?
                    WHERE id = ?
                    """,
                    (str(exc), utc_now_iso(), photo_id),
                )
                conn.commit()
                run_processed += 1

            now_mono = time.monotonic()
            if (
                run_processed % progress_every_files == 0
                or (now_mono - last_report) >= progress_every_sec
            ):
                print_progress(conn, run_start, run_processed, run_bytes)
                last_report = now_mono

    print_progress(conn, run_start, run_processed, run_bytes)


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Recursively crawl SFTP photos, build local 400x400 thumbnails, and store metadata in SQLite."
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
    parser.add_argument(
        "--output-dir",
        default=DEFAULT_OUTPUT_DIR,
        help=f"Local output directory for DB and thumbnails (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Path to SQLite database file (default: <output-dir>/photos.db)",
    )
    parser.add_argument(
        "--thumb-size",
        type=int,
        default=DEFAULT_THUMB_SIZE,
        help=f"Max thumbnail width/height in pixels (default: {DEFAULT_THUMB_SIZE})",
    )
    parser.add_argument(
        "--rescan",
        action="store_true",
        help="Force a fresh recursive crawl from remote-dir (incremental: skips unchanged files).",
    )
    parser.add_argument(
        "--skip-crawl",
        action="store_true",
        help="Skip remote crawl and only process already-queued pending files.",
    )
    parser.add_argument(
        "--retry-errors",
        action="store_true",
        help="Retry files that previously failed with status='error'.",
    )
    parser.add_argument(
        "--progress-files",
        type=int,
        default=DEFAULT_PROGRESS_INTERVAL_FILES,
        help=f"Print progress every N files (default: {DEFAULT_PROGRESS_INTERVAL_FILES})",
    )
    parser.add_argument(
        "--progress-seconds",
        type=float,
        default=DEFAULT_PROGRESS_INTERVAL_SEC,
        help=f"Print progress at least every N seconds (default: {DEFAULT_PROGRESS_INTERVAL_SEC})",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    if paramiko is None:
        print("Missing dependency: paramiko. Install with: pip install paramiko pillow", file=sys.stderr)
        return 1
    if Image is None:
        print("Missing dependency: Pillow. Install with: pip install paramiko pillow", file=sys.stderr)
        return 1

    args = parse_args(argv)

    username = args.username or input(f"SFTP Username for {args.host}: ").strip()
    if not username:
        print("Username is required.", file=sys.stderr)
        return 1

    password = args.password if args.password is not None else getpass.getpass(f"SFTP Password for {username}@{args.host}: ")

    output_dir = Path(args.output_dir).resolve()
    thumb_root = output_dir / "thumbnails"
    db_path = Path(args.db).resolve() if args.db else (output_dir / "photos.db")

    conn = init_db(db_path)
    stop_flag = {"stop": False}

    def handle_sigint(signum, frame):
        if not stop_flag["stop"]:
            print("\n[Signal] Interrupt received; finishing current item and saving state...")
            stop_flag["stop"] = True

    signal.signal(signal.SIGINT, handle_sigint)
    signal.signal(signal.SIGTERM, handle_sigint)

    sftp_wrapper = SFTPClientWrapper(args.host, args.port, username, password)
    try:
        print(f"[SFTP] Connecting to {username}@{args.host}:{args.port}...")
        sftp_wrapper.connect()
        print(f"[SFTP] Connected. Local DB: {db_path}")

        if not args.skip_crawl:
            crawl_remote_tree(conn, sftp_wrapper, args.remote_dir, args.rescan, stop_flag)

        if not stop_flag["stop"]:
            process_pending_files(
                conn=conn,
                sftp_wrapper=sftp_wrapper,
                remote_root=args.remote_dir,
                thumb_root=thumb_root,
                thumb_size=args.thumb_size,
                retry_errors=args.retry_errors,
                progress_every_files=args.progress_files,
                progress_every_sec=args.progress_seconds,
                stop_flag=stop_flag,
            )

        if stop_flag["stop"]:
            print("[Done] Stopped cleanly. Re-run the same command to resume.")
            return 130

        print("[Done] Sync complete.")
        return 0
    finally:
        sftp_wrapper.close()
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
