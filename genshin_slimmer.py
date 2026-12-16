#!/usr/bin/env python3
"""
genshin_slimmer.py — Linux Genshin Impact cutscene slimmer (inspired by GenshinSlimmer).

Replaces unused opposite-Traveler (.usm) cutscene videos with 0-byte stubs and
synchronizes local game manifests (res_versions_persist, res_versions_streaming,
and optionally pkg_version) so small in-game updates do not trigger redownloads.

Works on Linux filesystems as well as exFAT external drives (handles Windows
read-only bits cleanly and needs no symlinks/hardlinks).
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import shutil
import stat
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

EMPTY_MD5 = "d41d8cd98f00b204e9800998ecf8427e"
EMPTY_XXHASH64 = "ef46db3751d8e999"

DEFAULT_AAGL_CONFIG = Path.home() / ".local/share/anime-game-launcher/config.json"
DEFAULT_BACKUP_ROOT = Path.home() / ".local/share/genshin-slimmer-linux/backups"


@dataclass
class TargetVideo:
    filename: str
    streaming_path: Path
    persistent_path: Path
    streaming_size: int
    persistent_size: int

    @property
    def total_size(self) -> int:
        return self.streaming_size + self.persistent_size

    @property
    def is_stubbed(self) -> bool:
        s_ok = (not self.streaming_path.exists()) or self.streaming_size == 0
        p_ok = (not self.persistent_path.exists()) or self.persistent_size == 0
        return self.streaming_path.exists() and s_ok and p_ok


@dataclass
class StatusReport:
    """Snapshot of the Genshin installation, slimming state, and backups."""

    game_dir: Path
    game_version: str
    disk_free: int
    disk_total: int
    running_pids: list[tuple[int, str]]
    mc: str
    targets: list[TargetVideo]
    reclaimable_bytes: int
    stubbed_count: int
    manifest_counts: dict[str, tuple[int, int] | None]
    backup_meta: dict | None
    backup_dir: Path


def format_bytes(num: int) -> str:
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024.0 or unit == "TB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num} B"


def detect_default_game_dir() -> Path | None:
    if DEFAULT_AAGL_CONFIG.is_file():
        try:
            cfg = json.loads(DEFAULT_AAGL_CONFIG.read_text(encoding="utf-8"))
            raw = cfg.get("game", {}).get("path", {}).get("global")
            if raw:
                return Path(raw).resolve()
        except Exception:
            pass
    return None


def is_genshin_running() -> list[tuple[int, str]]:
    """Scan /proc for a running GenshinImpact.exe process."""
    found: list[tuple[int, str]] = []
    proc = Path("/proc")
    if not proc.is_dir():
        return found
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        cmd = raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        if "genshinimpact.exe" in cmd.lower():
            found.append((int(entry.name), cmd))
    return found


def read_game_version(game_dir: Path) -> str:
    vfile = game_dir / ".version"
    if vfile.is_file():
        try:
            txt = vfile.read_text(encoding="utf-8", errors="replace").strip()
            if txt:
                return txt
        except OSError:
            pass
    return "unknown"


def video_dirs(game_dir: Path) -> tuple[Path, Path]:
    streaming = (
        game_dir
        / "GenshinImpact_Data/StreamingAssets/VideoAssets/StandaloneWindows64"
    )
    persistent = (
        game_dir
        / "GenshinImpact_Data/Persistent/VideoAssets/StandaloneWindows64"
    )
    return streaming, persistent


def manifest_paths(game_dir: Path, include_pkg_version: bool) -> dict[str, Path]:
    paths = {
        "res_versions_persist": game_dir
        / "GenshinImpact_Data/Persistent/res_versions_persist",
        "res_versions_streaming": game_dir
        / "GenshinImpact_Data/StreamingAssets/res_versions_streaming",
    }
    if include_pkg_version:
        paths["pkg_version"] = game_dir / "pkg_version"
    return paths


def find_target_videos(
    game_dir: Path,
    mc: str,
    extra_globs: Iterable[str] = (),
) -> list[TargetVideo]:
    streaming_dir, persistent_dir = video_dirs(game_dir)
    if not streaming_dir.is_dir():
        raise FileNotFoundError(f"VideoAssets directory not found: {streaming_dir}")

    all_names = sorted(
        p.name for p in streaming_dir.iterdir() if p.is_file() and p.name.lower().endswith(".usm")
    )
    lower_set = {n.lower() for n in all_names}

    if mc == "male":
        remove_token, keep_token = "girl", "boy"
    elif mc == "female":
        remove_token, keep_token = "boy", "girl"
    else:
        raise ValueError(f"Invalid --mc value: {mc}")

    selected: set[str] = set()
    # Safe paired matching: only select files with an exact opposite-gender sibling.
    for name in all_names:
        low = name.lower()
        if remove_token in low:
            sibling = low.replace(remove_token, keep_token)
            if sibling != low and sibling in lower_set:
                selected.add(name)

    # Optional extra user globs (e.g. specific completed cutscenes).
    for pattern in extra_globs:
        for name in all_names:
            if fnmatch.fnmatch(name.lower(), pattern.lower()):
                selected.add(name)

    targets: list[TargetVideo] = []
    for name in sorted(selected):
        sp = streaming_dir / name
        pp = persistent_dir / name
        s_size = sp.stat().st_size if sp.is_file() else 0
        p_size = pp.stat().st_size if pp.is_file() else 0
        targets.append(
            TargetVideo(
                filename=name,
                streaming_path=sp,
                persistent_path=pp,
                streaming_size=s_size,
                persistent_size=p_size,
            )
        )
    return targets


def make_writable(path: Path) -> int | None:
    """Clear read-only bit if needed (common on exFAT for res_versions_persist)."""
    if not path.exists():
        return None
    st = path.stat()
    orig_mode = stat.S_IMODE(st.st_mode)
    if not (orig_mode & stat.S_IWUSR):
        try:
            os.chmod(path, orig_mode | stat.S_IWUSR)
        except OSError:
            pass
    return orig_mode


def restore_mode(path: Path, orig_mode: int | None) -> None:
    if orig_mode is None or not path.exists():
        return
    try:
        os.chmod(path, orig_mode)
    except OSError:
        pass


def backup_manifests(
    manifests: dict[str, Path],
    backup_dir: Path,
    game_version: str,
    dry_run: bool,
    log: Callable[[str], None] = print,
) -> None:
    """
    Create a one-time clean backup per game version before patching manifests.
    Never overwrites an existing backup for the same version.
    """
    meta_file = backup_dir / "metadata.json"
    existing_version = None
    if meta_file.is_file():
        try:
            existing_version = json.loads(meta_file.read_text(encoding="utf-8")).get(
                "game_version"
            )
        except Exception:
            pass

    if existing_version == game_version and all(
        (backup_dir / key).is_file() for key, p in manifests.items() if p.is_file()
    ):
        log(f"[backup] Clean backup for version {game_version} already exists in {backup_dir}")
        return

    if dry_run:
        log(f"[dry-run] Would back up manifests for version {game_version} to {backup_dir}")
        return

    backup_dir.mkdir(parents=True, exist_ok=True)
    saved: dict[str, str] = {}
    for key, src in manifests.items():
        if src.is_file():
            dst = backup_dir / key
            shutil.copy2(src, dst)
            saved[key] = str(src)
            log(f"[backup] Saved {key} -> {dst}")

    meta = {
        "game_version": game_version,
        "backed_up_at": datetime.now(timezone.utc).isoformat(),
        "files": saved,
    }
    meta_file.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def patch_manifest(
    manifest_path: Path,
    target_filenames: set[str],
    dry_run: bool,
    log: Callable[[str], None] = print,
) -> int:
    """
    Update JSON-lines entries whose remoteName ends with one of target_filenames
    to register 0-byte stubs (md5, hash, fileSize=0). Preserves CRLF line endings
    and leaves all other lines byte-for-byte untouched.
    """
    if not manifest_path.is_file():
        log(f"[warn] Manifest not found, skipping: {manifest_path}")
        return 0

    raw = manifest_path.read_bytes()
    eol = b"\r\n" if b"\r\n" in raw else b"\n"
    trailing_eol = raw.endswith(b"\n")
    lines = raw.splitlines()

    new_lines: list[bytes] = []
    patched_count = 0

    for line in lines:
        if not line.strip():
            new_lines.append(line)
            continue
        try:
            obj = json.loads(line.decode("utf-8"))
        except Exception:
            new_lines.append(line)
            continue

        remote_name = obj.get("remoteName", "")
        basename = remote_name.rsplit("/", 1)[-1]
        if basename in target_filenames:
            changed = False
            if obj.get("md5") != EMPTY_MD5:
                obj["md5"] = EMPTY_MD5
                changed = True
            if "hash" in obj and obj.get("hash") != EMPTY_XXHASH64:
                obj["hash"] = EMPTY_XXHASH64
                changed = True
            if obj.get("fileSize") != 0:
                obj["fileSize"] = 0
                changed = True
            if changed:
                patched_count += 1
                new_lines.append(json.dumps(obj, ensure_ascii=False).encode("utf-8"))
                continue

        new_lines.append(line)

    if patched_count == 0:
        log(f"[manifest] {manifest_path.name}: already synced (0 changes)")
        return 0

    if dry_run:
        log(f"[dry-run] Would update {patched_count} entries in {manifest_path}")
        return patched_count

    orig_mode = make_writable(manifest_path)
    try:
        out = eol.join(new_lines) + (eol if trailing_eol else b"")
        tmp = manifest_path.with_name(manifest_path.name + ".slimmer_tmp")
        tmp.write_bytes(out)
        os.replace(tmp, manifest_path)
    finally:
        restore_mode(manifest_path, orig_mode)

    log(f"[manifest] Updated {patched_count} entries in {manifest_path.name}")
    return patched_count


def count_manifest_stubbed(manifest_path: Path, target_filenames: set[str]) -> tuple[int, int]:
    """Return (stubbed_entries, total_matching_entries) in a manifest."""
    if not manifest_path.is_file():
        return 0, 0
    stubbed = 0
    total = 0
    for line in manifest_path.read_bytes().splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line.decode("utf-8"))
        except Exception:
            continue
        basename = obj.get("remoteName", "").rsplit("/", 1)[-1]
        if basename in target_filenames:
            total += 1
            if obj.get("fileSize") == 0 and obj.get("md5") == EMPTY_MD5:
                stubbed += 1
    return stubbed, total


def collect_status(
    game_dir: Path,
    backup_dir: Path,
    mc: str,
    extra_globs: Iterable[str] = (),
) -> StatusReport:
    """Gather current drive, cutscene, manifest, and backup state without modifying files."""
    version = read_game_version(game_dir)
    usage = shutil.disk_usage(game_dir)
    targets = find_target_videos(game_dir, mc, extra_globs)
    target_names = {t.filename for t in targets}

    stubbed_count = sum(1 for t in targets if t.is_stubbed)
    reclaimable_bytes = sum(t.total_size for t in targets)
    running = is_genshin_running()

    manifests = manifest_paths(game_dir, include_pkg_version=True)
    manifest_counts: dict[str, tuple[int, int] | None] = {}
    for key, path in manifests.items():
        if not path.is_file():
            manifest_counts[key] = None
        else:
            manifest_counts[key] = count_manifest_stubbed(path, target_names)

    backup_meta: dict | None = None
    meta_file = backup_dir / "metadata.json"
    if meta_file.is_file():
        try:
            backup_meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            backup_meta = {}

    return StatusReport(
        game_dir=game_dir,
        game_version=version,
        disk_free=usage.free,
        disk_total=usage.total,
        running_pids=running,
        mc=mc,
        targets=targets,
        reclaimable_bytes=reclaimable_bytes,
        stubbed_count=stubbed_count,
        manifest_counts=manifest_counts,
        backup_meta=backup_meta,
        backup_dir=backup_dir,
    )


def execute_slim(
    game_dir: Path,
    backup_dir: Path,
    mc: str,
    *,
    extra_globs: Iterable[str] = (),
    dry_run: bool = False,
    sync_pkg_version: bool = False,
    clean_tmp: bool = False,
    force: bool = False,
    log: Callable[[str], None] = print,
) -> dict:
    """Back up manifests, stub opposite-MC cutscenes to 0 bytes, and sync manifests."""
    running = is_genshin_running()
    if running and not force and not dry_run:
        pids = ", ".join(str(p) for p, _ in running)
        raise RuntimeError(
            f"GenshinImpact.exe is currently running (PID {pids}).\n"
            "Close the game first so it does not overwrite manifests while slimming.\n"
            "(Use --dry-run to preview safely, or --force to override.)"
        )

    version = read_game_version(game_dir)
    targets = find_target_videos(game_dir, mc, extra_globs)
    target_names = {t.filename for t in targets}
    manifests = manifest_paths(game_dir, include_pkg_version=sync_pkg_version)

    if not targets:
        log("No matching cutscene files found.")
        return {
            "stubbed_count": 0,
            "bytes_freed": 0,
            "manifest_updates": 0,
            "dry_run": dry_run,
        }

    reclaimable = sum(t.total_size for t in targets)
    log(
        f"Target: {len(targets)} opposite-MC cutscenes ({format_bytes(reclaimable)} reclaimable)"
    )

    # 1. Backup clean manifests first
    backup_manifests(manifests, backup_dir, version, dry_run=dry_run, log=log)

    # 2. Truncate target .usm files to 0-byte stubs
    stubbed_now = 0
    bytes_freed = 0
    for t in targets:
        for path in (t.streaming_path, t.persistent_path):
            if not path.is_file():
                continue
            size = path.stat().st_size
            if size == 0:
                continue
            if dry_run:
                stubbed_now += 1
                bytes_freed += size
            else:
                orig_mode = make_writable(path)
                try:
                    with open(path, "wb"):
                        pass
                finally:
                    restore_mode(path, orig_mode)
                stubbed_now += 1
                bytes_freed += size

    prefix = "[dry-run] Would stub" if dry_run else "[slim] Stubbed"
    log(f"{prefix} {stubbed_now} files ({format_bytes(bytes_freed)})")

    # 3. Clean up any stuck *.tmp download queues in Persistent/VideoAssets
    if clean_tmp:
        _, persistent_dir = video_dirs(game_dir)
        if persistent_dir.is_dir():
            tmp_files = list(persistent_dir.glob("*.tmp"))
            for tf in tmp_files:
                if dry_run:
                    log(f"[dry-run] Would delete temp file: {tf}")
                else:
                    make_writable(tf)
                    tf.unlink()
                    log(f"[clean] Deleted temp file: {tf.name}")

    # 4. Patch local manifests so the in-game updater accepts the 0-byte stubs
    manifest_updates = 0
    for path in manifests.values():
        manifest_updates += patch_manifest(path, target_names, dry_run=dry_run, log=log)

    if dry_run:
        log("\nDry run complete — no files were modified.")
    else:
        usage = shutil.disk_usage(game_dir)
        log(
            f"\nDone! Drive free space is now {format_bytes(usage.free)} / {format_bytes(usage.total)}."
        )
        log(
            "Reminder: avoid clicking 'Repair Game' in AAGL while slimmed, and run "
            "'restore' before major version updates (e.g. 7.3 -> 7.4)."
        )

    return {
        "stubbed_count": stubbed_now,
        "bytes_freed": bytes_freed,
        "manifest_updates": manifest_updates,
        "dry_run": dry_run,
    }


def execute_restore(
    game_dir: Path,
    backup_dir: Path,
    mc: str,
    *,
    extra_globs: Iterable[str] = (),
    remove_stubs: bool = False,
    dry_run: bool = False,
    force: bool = False,
    log: Callable[[str], None] = print,
) -> dict:
    """Restore backed-up clean manifests and optionally delete 0-byte stub files."""
    running = is_genshin_running()
    if running and not force and not dry_run:
        pids = ", ".join(str(p) for p, _ in running)
        raise RuntimeError(
            f"GenshinImpact.exe is currently running (PID {pids}). Close it first."
        )

    meta_file = backup_dir / "metadata.json"
    if not meta_file.is_file():
        raise FileNotFoundError(f"No backup metadata found at {meta_file}")

    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    files: dict[str, str] = meta.get("files", {})
    log(
        f"Restoring manifest backup from version {meta.get('game_version')} "
        f"(saved {meta.get('backed_up_at')})"
    )

    restored_files = 0
    for key, dst_str in files.items():
        src = backup_dir / key
        dst = Path(dst_str)
        if not src.is_file():
            log(f"[warn] Backup file missing, skipping: {src}")
            continue
        if dry_run:
            log(f"[dry-run] Would restore {src} -> {dst}")
            restored_files += 1
        else:
            orig_mode = make_writable(dst)
            try:
                shutil.copy2(src, dst)
            finally:
                restore_mode(dst, orig_mode)
            log(f"[restore] Restored {dst}")
            restored_files += 1

    removed_stubs = 0
    if remove_stubs:
        targets = find_target_videos(game_dir, mc, extra_globs)
        for t in targets:
            for path in (t.streaming_path, t.persistent_path):
                if path.is_file() and path.stat().st_size == 0:
                    if dry_run:
                        removed_stubs += 1
                    else:
                        make_writable(path)
                        path.unlink()
                        removed_stubs += 1
        verb = "[dry-run] Would remove" if dry_run else "[restore] Removed"
        log(f"{verb} {removed_stubs} 0-byte stub files")

    if not dry_run:
        log("\nRestore complete. You can now run a major update or Repair Game cleanly.")

    return {
        "restored_files": restored_files,
        "removed_stubs": removed_stubs,
        "dry_run": dry_run,
    }


def cmd_status(args: argparse.Namespace, game_dir: Path, backup_dir: Path) -> int:
    report = collect_status(game_dir, backup_dir, args.mc, args.include_glob)

    print(f"Game directory : {report.game_dir}")
    print(f"Game version   : {report.game_version}")
    print(
        f"Drive space    : {format_bytes(report.disk_free)} free / {format_bytes(report.disk_total)} total"
    )
    print(
        f"Game running   : {'YES (PID ' + ', '.join(str(p) for p, _ in report.running_pids) + ')' if report.running_pids else 'No'}"
    )
    print(f"MC selected    : {report.mc} (targeting opposite-MC paired cutscenes)")
    print(f"Matched videos : {len(report.targets)} ({report.stubbed_count} already 0-byte stubs)")
    print(f"Reclaimable    : {format_bytes(report.reclaimable_bytes)}")

    print("\nManifest sync state:")
    for key, counts in report.manifest_counts.items():
        if counts is None:
            print(f"  - {key}: missing")
        else:
            st, tot = counts
            print(f"  - {key}: {st}/{tot} entries synced to 0-byte stub")

    if report.backup_meta is not None:
        if report.backup_meta:
            print(
                f"\nBackup         : present (version {report.backup_meta.get('game_version')}, saved {report.backup_meta.get('backed_up_at')})"
            )
            print(f"Backup path    : {report.backup_dir}")
        else:
            print(f"\nBackup         : directory exists at {report.backup_dir}")
    else:
        print(f"\nBackup         : none yet ({report.backup_dir})")

    return 0


def cmd_slim(args: argparse.Namespace, game_dir: Path, backup_dir: Path) -> int:
    try:
        execute_slim(
            game_dir,
            backup_dir,
            args.mc,
            extra_globs=args.include_glob,
            dry_run=args.dry_run,
            sync_pkg_version=args.sync_pkg_version,
            clean_tmp=args.clean_tmp,
            force=args.force,
            log=print,
        )
    except RuntimeError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_restore(args: argparse.Namespace, game_dir: Path, backup_dir: Path) -> int:
    try:
        execute_restore(
            game_dir,
            backup_dir,
            args.mc,
            extra_globs=args.include_glob,
            remove_stubs=args.remove_stubs,
            dry_run=args.dry_run,
            force=args.force,
            log=print,
        )
    except (RuntimeError, FileNotFoundError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Slim Genshin Impact on Linux by stubbing opposite-Traveler cutscenes and syncing manifests."
    )
    p.add_argument(
        "--game-dir",
        type=Path,
        default=None,
        help="Path to Genshin Impact folder (auto-detected from AAGL config.json if omitted).",
    )
    p.add_argument(
        "--backup-dir",
        type=Path,
        default=DEFAULT_BACKUP_ROOT,
        help=f"Directory to store clean manifest backups (default: {DEFAULT_BACKUP_ROOT}).",
    )
    p.add_argument(
        "--mc",
        choices=("male", "female"),
        default="male",
        help="Your Traveler gender: 'male' removes *_Girl.usm, 'female' removes *_Boy.usm (default: male).",
    )
    p.add_argument(
        "--include-glob",
        action="append",
        default=[],
        help="Optional extra .usm filename glob(s) to stub (repeatable).",
    )

    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Show reclaimable space, stub count, and manifest sync status.")

    p_slim = sub.add_parser(
        "slim", help="Replace opposite-MC cutscenes with 0-byte stubs and sync manifests."
    )
    p_slim.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying any files.",
    )
    p_slim.add_argument(
        "--sync-pkg-version",
        action="store_true",
        help="Also patch pkg_version (optional; AAGL Sophon still checks remote manifests on Repair).",
    )
    p_slim.add_argument(
        "--clean-tmp",
        action="store_true",
        help="Delete any stuck *.tmp files in Persistent/VideoAssets/StandaloneWindows64.",
    )
    p_slim.add_argument(
        "--force",
        action="store_true",
        help="Allow running even if GenshinImpact.exe appears to be running.",
    )

    p_restore = sub.add_parser(
        "restore", help="Restore original backed-up manifests before a major update or Repair."
    )
    p_restore.add_argument(
        "--remove-stubs",
        action="store_true",
        help="Also delete the 0-byte .usm stub files (leaving clean gaps for a full repair).",
    )
    p_restore.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview restore without modifying any files.",
    )
    p_restore.add_argument(
        "--force",
        action="store_true",
        help="Allow running even if GenshinImpact.exe appears to be running.",
    )

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    game_dir = args.game_dir or detect_default_game_dir()
    if game_dir is None or not game_dir.is_dir():
        print(
            "[error] Could not locate Genshin Impact directory. Pass --game-dir /path/to/Genshin",
            file=sys.stderr,
        )
        return 1

    if args.command == "status":
        return cmd_status(args, game_dir, args.backup_dir)
    if args.command == "slim":
        return cmd_slim(args, game_dir, args.backup_dir)
    if args.command == "restore":
        return cmd_restore(args, game_dir, args.backup_dir)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
