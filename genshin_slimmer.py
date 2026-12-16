#!/usr/bin/env python3
"""
genshin_slimmer.py — Linux Genshin Impact cutscene slimmer (inspired by GenshinSlimmer).

Replaces unused opposite-Traveler (.usm) cutscene videos with 0-byte stubs,
synchronizes local persistent game manifests (res_versions_persist, etc.), and
keeps res_revision / res_revision_eternal aligned while clearing partial
in-game download queues so login checks do not trigger 20+ GB redownloads.

Works on Linux filesystems as well as exFAT external drives (handles Windows
read-only bits cleanly and needs no symlinks/hardlinks).
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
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
        return (self.streaming_path.exists() or self.persistent_path.exists()) and s_ok and p_ok


@dataclass
class RevisionInfo:
    """In-game revision and partial-download queue state inside Persistent/."""

    res_revision: str | None
    res_revision_eternal: str | None
    cache_revisions: list[str]
    detected_target: str | None
    has_remote_manifests: bool
    queued_video_bytes: int
    remote_non_target_diffs: int

    @property
    def needs_sync(self) -> bool:
        if self.has_remote_manifests or self.cache_revisions or self.queued_video_bytes > 0:
            return True
        if self.detected_target:
            if self.res_revision != self.detected_target:
                return True
            if self.res_revision_eternal != self.detected_target:
                return True
        return False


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
    revision_info: RevisionInfo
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


def discover_persist_manifests(game_dir: Path) -> dict[str, Path]:
    """
    Find all *versions*persist* manifests under GenshinImpact_Data/Persistent/.
    StreamingAssets/res_versions_streaming is intentionally left pristine.
    """
    persistent_root = game_dir / "GenshinImpact_Data/Persistent"
    found: dict[str, Path] = {}
    default_persist = persistent_root / "res_versions_persist"
    if default_persist.is_file():
        found["res_versions_persist"] = default_persist
    if persistent_root.is_dir():
        for p in sorted(persistent_root.rglob("*")):
            if not p.is_file():
                continue
            name_low = p.name.lower()
            if (
                "versions" in name_low
                and "persist" in name_low
                and not name_low.endswith(".bak")
                and not name_low.endswith(".slimmer_tmp")
            ):
                rel_key = p.relative_to(persistent_root).as_posix()
                found.setdefault(rel_key, p)
    return found


def manifest_paths(game_dir: Path, include_pkg_version: bool) -> dict[str, Path]:
    paths = discover_persist_manifests(game_dir)
    if include_pkg_version:
        paths["pkg_version"] = game_dir / "pkg_version"
    return paths


def find_target_videos(
    game_dir: Path,
    mc: str,
    extra_globs: Iterable[str] = (),
) -> list[TargetVideo]:
    streaming_dir, persistent_dir = video_dirs(game_dir)
    if not streaming_dir.is_dir() and not persistent_dir.is_dir():
        raise FileNotFoundError(f"VideoAssets directory not found: {streaming_dir}")

    name_set: set[str] = set()
    for d in (streaming_dir, persistent_dir):
        if d.is_dir():
            for p in d.iterdir():
                if p.is_file() and p.name.lower().endswith(".usm"):
                    name_set.add(p.name)
    all_names = sorted(name_set)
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


def force_unlink(path: Path) -> None:
    """Remove a file even if exFAT read-only bits are set."""
    if not path.exists():
        return
    make_writable(path)
    path.unlink()


def force_rmtree(path: Path) -> None:
    """Recursively remove a directory tree, clearing read-only bits first."""
    if not path.exists():
        return
    for root, dirs, files in os.walk(path, topdown=False):
        for fname in files:
            fp = Path(root) / fname
            make_writable(fp)
            fp.unlink()
        for dname in dirs:
            dp = Path(root) / dname
            make_writable(dp)
            dp.rmdir()
    make_writable(path)
    path.rmdir()


def read_numeric_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        val = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return val if val.isdigit() else None


def read_revision_info(
    game_dir: Path, target_filenames: set[str] | None = None
) -> RevisionInfo:
    """Read Persistent R-revisions, cache_versions_*, and queued partial downloads."""
    persistent_root = game_dir / "GenshinImpact_Data/Persistent"
    res_rev = read_numeric_file(persistent_root / "res_revision")
    res_rev_eternal = read_numeric_file(persistent_root / "res_revision_eternal")

    cache_revs: list[str] = []
    has_remote = False
    if persistent_root.is_dir():
        for p in persistent_root.iterdir():
            if not p.is_file():
                continue
            name = p.name
            if name.startswith("cache_versions_"):
                suffix = name[len("cache_versions_") :]
                if suffix.isdigit():
                    cache_revs.append(suffix)
            if "versions_remote" in name.lower():
                has_remote = True
    cache_revs.sort(key=int)

    candidates = [r for r in (*cache_revs, res_rev_eternal, res_rev) if r]
    detected_target = max(candidates, key=int) if candidates else None

    queued_bytes = 0
    pv_root = persistent_root / "VideoAssets"
    if pv_root.is_dir():
        for p in pv_root.rglob("*.tmp"):
            if p.is_file():
                try:
                    queued_bytes += p.stat().st_size
                except OSError:
                    pass

    non_target_diffs = 0
    persist_file = persistent_root / "res_versions_persist"
    remote_file = persistent_root / "res_versions_remote"
    if persist_file.is_file() and remote_file.is_file():
        try:
            p_map: dict[str, dict] = {}
            for line in persist_file.read_bytes().splitlines():
                if not line.strip():
                    continue
                obj = json.loads(line.decode("utf-8"))
                p_map[obj["remoteName"]] = obj
            targets = target_filenames or set()
            for line in remote_file.read_bytes().splitlines():
                if not line.strip():
                    continue
                obj = json.loads(line.decode("utf-8"))
                rname = obj["remoteName"]
                if p_map.get(rname) != obj:
                    basename = rname.rsplit("/", 1)[-1]
                    if basename not in targets:
                        non_target_diffs += 1
        except Exception:
            pass

    return RevisionInfo(
        res_revision=res_rev,
        res_revision_eternal=res_rev_eternal,
        cache_revisions=cache_revs,
        detected_target=detected_target,
        has_remote_manifests=has_remote,
        queued_video_bytes=queued_bytes,
        remote_non_target_diffs=non_target_diffs,
    )


def _is_manifest_pristine(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        return EMPTY_MD5.encode("ascii") not in path.read_bytes()
    except OSError:
        return False


def _sync_base_res_version_hash(
    game_dir: Path,
    dry_run: bool,
    log: Callable[[str], None],
) -> None:
    """
    Keep Persistent/base_res_version_hash aligned with the MD5 of
    StreamingAssets/res_versions_streaming so Genshin does not trigger
    'Package has changed!!! Clear state files in persist dir!!!'.
    """
    streaming_file = game_dir / "GenshinImpact_Data/StreamingAssets/res_versions_streaming"
    hash_file = game_dir / "GenshinImpact_Data/Persistent/base_res_version_hash"
    if not streaming_file.is_file() or not hash_file.is_file():
        return
    expected_md5 = hashlib.md5(streaming_file.read_bytes()).hexdigest()
    try:
        current_md5 = hash_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        current_md5 = ""
    if current_md5 == expected_md5:
        return
    if dry_run:
        log(f"[dry-run] Would sync base_res_version_hash -> {expected_md5}")
        return
    make_writable(hash_file)
    hash_file.write_bytes(expected_md5.encode("ascii"))
    log(f"[manifest] Synced base_res_version_hash = {expected_md5}")


def _restore_legacy_streaming_if_needed(
    game_dir: Path,
    backup_dir: Path,
    dry_run: bool,
    log: Callable[[str], None],
) -> None:
    """
    If an earlier v1 run patched StreamingAssets/res_versions_streaming, restore it
    from backup so StreamingAssets stays clean.
    """
    bak = backup_dir / "res_versions_streaming"
    live = game_dir / "GenshinImpact_Data/StreamingAssets/res_versions_streaming"
    if not bak.is_file() or not live.is_file():
        return
    if _is_manifest_pristine(live):
        return
    if dry_run:
        log(f"[dry-run] Would restore pristine res_versions_streaming -> {live}")
        _sync_base_res_version_hash(game_dir, dry_run=True, log=log)
        return
    make_writable(live)
    shutil.copy2(bak, live)
    log("[restore] Restored pristine StreamingAssets/res_versions_streaming")
    _sync_base_res_version_hash(game_dir, dry_run=False, log=log)


def backup_manifests(
    manifests: dict[str, Path],
    backup_dir: Path,
    game_version: str,
    dry_run: bool,
    log: Callable[[str], None] = print,
) -> None:
    """
    Save clean manifest backups per game version before patching.
    Refreshes backups whenever the live manifest is pristine (no empty-file MD5),
    and never overwrites a clean backup with an already-patched manifest.
    """
    meta_file = backup_dir / "metadata.json"
    existing_meta: dict = {}
    if meta_file.is_file():
        try:
            existing_meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            existing_meta = {}

    existing_version = existing_meta.get("game_version")
    existing_files: dict[str, str] = dict(existing_meta.get("files", {}))

    to_save: list[tuple[str, Path]] = []
    for key, src in manifests.items():
        if not src.is_file():
            continue
        dst = backup_dir / key
        pristine = _is_manifest_pristine(src)
        if not dst.is_file() or pristine:
            to_save.append((key, src))

    if not to_save and existing_version == game_version:
        log(f"[backup] Clean backup for version {game_version} already exists in {backup_dir}")
        return

    if dry_run:
        log(f"[dry-run] Would back up {len(to_save)} pristine manifest(s) for v{game_version}")
        return

    backup_dir.mkdir(parents=True, exist_ok=True)
    for key, src in to_save:
        dst = backup_dir / key
        dst.parent.mkdir(parents=True, exist_ok=True)
        make_writable(dst)
        shutil.copy2(src, dst)
        make_writable(dst)
        existing_files[key] = str(src)
        log(f"[backup] Saved {key} -> {dst}")

    meta = {
        "game_version": game_version,
        "backed_up_at": datetime.now(timezone.utc).isoformat(),
        "files": existing_files,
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

    make_writable(manifest_path)
    out = eol.join(new_lines) + (eol if trailing_eol else b"")
    tmp = manifest_path.with_name(manifest_path.name + ".slimmer_tmp")
    tmp.write_bytes(out)
    os.replace(tmp, manifest_path)
    make_writable(manifest_path)

    log(f"[manifest] Updated {patched_count} entries in {manifest_path.name}")
    return patched_count


def clean_persistent_queues(
    game_dir: Path,
    *,
    target_filenames: set[str] | None = None,
    dry_run: bool = False,
    log: Callable[[str], None] = print,
) -> dict:
    """
    Remove partial VideoAssets downloads (*.tmp and matching target files, or all
    files if target_filenames is None), *versions_remote*, and cache_versions_*.
    Prunes empty VideoAssets directories without touching unrelated files.
    """
    persistent_root = game_dir / "GenshinImpact_Data/Persistent"
    cleaned_video_bytes = 0
    removed_remote_files = 0
    removed_cache_files = 0

    pv_root = persistent_root / "VideoAssets"
    if pv_root.is_dir():
        to_delete: list[Path] = []
        for p in sorted(pv_root.rglob("*")):
            if not p.is_file():
                continue
            is_tmp = p.name.lower().endswith(".tmp")
            is_target = target_filenames is None or p.name in target_filenames
            if is_tmp or is_target:
                to_delete.append(p)
                try:
                    cleaned_video_bytes += p.stat().st_size
                except OSError:
                    pass

        if to_delete:
            if dry_run:
                log(
                    f"[dry-run] Would remove {len(to_delete)} file(s) from Persistent/VideoAssets ({format_bytes(cleaned_video_bytes)})"
                )
            else:
                for p in to_delete:
                    force_unlink(p)
                log(
                    f"[clean] Removed {len(to_delete)} file(s) from Persistent/VideoAssets ({format_bytes(cleaned_video_bytes)})"
                )

        if not dry_run and pv_root.is_dir():
            for root, dirs, files in os.walk(pv_root, topdown=False):
                dp = Path(root)
                try:
                    if not any(dp.iterdir()):
                        make_writable(dp)
                        dp.rmdir()
                except OSError:
                    pass

    if persistent_root.is_dir():
        for p in sorted(persistent_root.iterdir()):
            if not p.is_file():
                continue
            low = p.name.lower()
            if "versions_remote" in low:
                removed_remote_files += 1
                if dry_run:
                    log(f"[dry-run] Would delete {p.name}")
                else:
                    force_unlink(p)
                    log(f"[clean] Deleted {p.name}")
            elif p.name.startswith("cache_versions_"):
                removed_cache_files += 1
                if dry_run:
                    log(f"[dry-run] Would delete {p.name}")
                else:
                    force_unlink(p)
                    log(f"[clean] Deleted {p.name}")

    return {
        "cleaned_video_bytes": cleaned_video_bytes,
        "removed_remote_files": removed_remote_files,
        "removed_cache_files": removed_cache_files,
    }


def sync_revisions_and_clean_queue(
    game_dir: Path,
    *,
    revision: str | None = None,
    target_filenames: set[str] | None = None,
    dry_run: bool = False,
    log: Callable[[str], None] = print,
) -> dict:
    """
    Align Persistent/res_revision and Persistent/res_revision_eternal with the
    server/detected R-revision and clear partial redownload queues.
    """
    info = read_revision_info(game_dir, target_filenames)
    if revision is not None and revision.strip():
        target_rev = revision.strip().lstrip("Rr")
        if not target_rev.isdigit():
            raise ValueError(f"Invalid R-revision '{revision}': must be digits only.")
    else:
        target_rev = info.detected_target

    if info.remote_non_target_diffs > 0:
        log(
            f"[warn] res_versions_remote has {info.remote_non_target_diffs} non-cutscene "
            "file difference(s) vs res_versions_persist (a gameplay hotfix may exist)."
        )

    clean_res = clean_persistent_queues(
        game_dir, target_filenames=target_filenames, dry_run=dry_run, log=log
    )

    persistent_root = game_dir / "GenshinImpact_Data/Persistent"
    if target_rev:
        for fname in ("res_revision", "res_revision_eternal"):
            fpath = persistent_root / fname
            if dry_run:
                log(f"[dry-run] Would write {target_rev} -> {fpath}")
            else:
                persistent_root.mkdir(parents=True, exist_ok=True)
                make_writable(fpath)
                fpath.write_bytes(target_rev.encode("ascii"))
                make_writable(fpath)
                log(f"[revision] Synced {fname} = {target_rev}")
    else:
        log(
            "[warn] Could not auto-detect an R-revision in Persistent/ "
            "(launch once to login door or pass --revision <digits>)."
        )

    return {
        "target_revision": target_rev,
        **clean_res,
    }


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
    """Gather current drive, cutscene, manifest, revision, and backup state without modifying files."""
    version = read_game_version(game_dir)
    usage = shutil.disk_usage(game_dir)
    targets = find_target_videos(game_dir, mc, extra_globs)
    target_names = {t.filename for t in targets}

    stubbed_count = sum(1 for t in targets if t.is_stubbed)
    reclaimable_bytes = sum(t.total_size for t in targets)
    running = is_genshin_running()
    rev_info = read_revision_info(game_dir, target_names)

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
        revision_info=rev_info,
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
    clean_tmp: bool = True,
    sync_revision: bool = True,
    res_revision: str | None = None,
    force: bool = False,
    log: Callable[[str], None] = print,
) -> dict:
    """Back up manifests, stub opposite-MC cutscenes to 0 bytes, sync manifests & revisions."""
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
            "target_revision": None,
            "cleaned_video_bytes": 0,
            "dry_run": dry_run,
        }

    reclaimable = sum(t.total_size for t in targets)
    log(
        f"Target: {len(targets)} opposite-MC cutscenes ({format_bytes(reclaimable)} reclaimable)"
    )

    # Restore StreamingAssets/res_versions_streaming if an older v1 run patched it.
    _restore_legacy_streaming_if_needed(game_dir, backup_dir, dry_run=dry_run, log=log)

    # 1. Backup clean manifests first
    backup_manifests(manifests, backup_dir, version, dry_run=dry_run, log=log)

    # 2. Remove downloaded targets from Persistent/VideoAssets and ensure 0-byte stubs in StreamingAssets
    stubbed_now = 0
    bytes_freed = 0
    for t in targets:
        if t.persistent_path.is_file():
            p_size = t.persistent_path.stat().st_size
            if p_size > 0:
                stubbed_now += 1
                bytes_freed += p_size
            if not dry_run:
                force_unlink(t.persistent_path)

        if t.streaming_path.is_file():
            s_size = t.streaming_path.stat().st_size
            if s_size > 0:
                stubbed_now += 1
                bytes_freed += s_size
                if not dry_run:
                    make_writable(t.streaming_path)
                    with open(t.streaming_path, "wb"):
                        pass
        elif not dry_run:
            t.streaming_path.parent.mkdir(parents=True, exist_ok=True)
            with open(t.streaming_path, "wb"):
                pass

    prefix = "[dry-run] Would stub" if dry_run else "[slim] Stubbed"
    log(f"{prefix} {stubbed_now} files ({format_bytes(bytes_freed)})")

    # 3. Sync R-revisions and clear remaining Persistent queues (*.tmp, *versions_remote*, cache_versions_*)
    rev_res: dict = {"target_revision": None, "cleaned_video_bytes": 0}
    queue_targets = target_names if not dry_run else set()
    if sync_revision:
        rev_res = sync_revisions_and_clean_queue(
            game_dir,
            revision=res_revision,
            target_filenames=queue_targets,
            dry_run=dry_run,
            log=log,
        )
    elif clean_tmp:
        rev_res.update(
            clean_persistent_queues(
                game_dir, target_filenames=queue_targets, dry_run=dry_run, log=log
            )
        )

    # 4. Patch Persistent manifests so the in-game updater accepts the 0-byte stubs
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
        "target_revision": rev_res.get("target_revision"),
        "cleaned_video_bytes": rev_res.get("cleaned_video_bytes", 0),
        "dry_run": dry_run,
    }


def execute_sync_revision(
    game_dir: Path,
    backup_dir: Path,
    mc: str,
    *,
    revision: str | None = None,
    extra_globs: Iterable[str] = (),
    dry_run: bool = False,
    force: bool = False,
    log: Callable[[str], None] = print,
) -> dict:
    """
    Sync Persistent/res_revision + res_revision_eternal, clear partial download
    queues, and re-sync Persistent manifests for all target/stubbed cutscenes.
    """
    running = is_genshin_running()
    if running and not force and not dry_run:
        pids = ", ".join(str(p) for p, _ in running)
        raise RuntimeError(
            f"GenshinImpact.exe is currently running (PID {pids}). Close it first."
        )

    version = read_game_version(game_dir)
    targets = find_target_videos(game_dir, mc, extra_globs)
    target_names = {t.filename for t in targets}
    manifests = discover_persist_manifests(game_dir)

    _restore_legacy_streaming_if_needed(game_dir, backup_dir, dry_run=dry_run, log=log)
    backup_manifests(manifests, backup_dir, version, dry_run=dry_run, log=log)

    rev_res = sync_revisions_and_clean_queue(
        game_dir,
        revision=revision,
        target_filenames=target_names,
        dry_run=dry_run,
        log=log,
    )

    manifest_updates = 0
    for path in manifests.values():
        manifest_updates += patch_manifest(path, target_names, dry_run=dry_run, log=log)

    if not dry_run:
        log("\nRevision sync & queue cleanup complete. You can now launch Genshin!")

    return {
        **rev_res,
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

    if "res_versions_streaming" in files:
        _sync_base_res_version_hash(game_dir, dry_run=dry_run, log=log)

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

    rev = report.revision_info
    print("\nRevision & queue state:")
    print(f"  - res_revision         : {rev.res_revision or 'missing'}")
    print(f"  - res_revision_eternal : {rev.res_revision_eternal or 'missing'}")
    print(f"  - detected target R    : {rev.detected_target or 'unknown'}")
    print(
        f"  - Persistent queue     : {format_bytes(rev.queued_video_bytes)}"
        + (" (remote manifests present)" if rev.has_remote_manifests else "")
    )
    if rev.needs_sync:
        print("  -> Action needed: run 'sync-rev' or 'slim' to sync R-revision and clear queue.")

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
            sync_revision=not args.no_sync_revision,
            res_revision=args.res_revision,
            force=args.force,
            log=print,
        )
    except (RuntimeError, ValueError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_sync_rev(args: argparse.Namespace, game_dir: Path, backup_dir: Path) -> int:
    try:
        execute_sync_revision(
            game_dir,
            backup_dir,
            args.mc,
            revision=args.revision,
            extra_globs=args.include_glob,
            dry_run=args.dry_run,
            force=args.force,
            log=print,
        )
    except (RuntimeError, ValueError) as exc:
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
        help="Delete partial download queues in Persistent/VideoAssets (enabled automatically with revision sync).",
    )
    p_slim.add_argument(
        "--res-revision",
        default=None,
        help="Explicit numeric R-revision to write to res_revision & res_revision_eternal (auto-detected if omitted).",
    )
    p_slim.add_argument(
        "--no-sync-revision",
        action="store_true",
        help="Skip syncing res_revision / res_revision_eternal.",
    )
    p_slim.add_argument(
        "--force",
        action="store_true",
        help="Allow running even if GenshinImpact.exe appears to be running.",
    )

    p_sync = sub.add_parser(
        "sync-rev",
        help="Sync res_revision + res_revision_eternal, clear partial redownload queues, and re-sync manifests.",
    )
    p_sync.add_argument(
        "--revision",
        default=None,
        help="Numeric R-revision (auto-detected from cache_versions_* / res_revision_eternal if omitted).",
    )
    p_sync.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying any files.",
    )
    p_sync.add_argument(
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
    if args.command == "sync-rev":
        return cmd_sync_rev(args, game_dir, args.backup_dir)
    if args.command == "restore":
        return cmd_restore(args, game_dir, args.backup_dir)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
