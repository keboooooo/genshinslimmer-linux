# Genshin Slimmer for Linux

A Linux CLI and PySide6 desktop GUI tool inspired by [dnullptr/GenshinSlimmer](https://github.com/dnullptr/GenshinSlimmer), built for Linux + [An Anime Game Launcher](https://github.com/an-anime-team/an-anime-game-launcher) (AAGL), including `exFAT` external drives.

It reclaims ~20 GB of disk space by replacing unused opposite-Traveler cutscene videos (`.usm`) with 0-byte stubs, synchronizing Genshin Impact's persistent asset manifests (`res_versions_persist`, etc.) with the empty-file MD5 (`d41d8cd98f00b204e9800998ecf8427e`), xxHash64 (`ef46db3751d8e999`), and `fileSize: 0`, and keeping `res_revision` / `res_revision_eternal` aligned while clearing partial download queues so the login door does not trigger a ~20+ GB redownload.

## Requirements
- **Python 3.10+**
- **CLI (`genshin_slimmer.py`):** Zero external dependencies (Python standard library only).
- **GUI (`genshin_slimmer_gui.py`):** `PySide6`
  - Arch / CachyOS: `sudo pacman -S pyside6`
  - Other distros / venv: `pip install PySide6`

## Installation
```bash
git clone https://github.com/keboooooo/genshinslimmer-linux.git
cd genshinslimmer-linux
```

## Usage (GUI — Recommended)

> **Wait until any in-game download finishes and close Genshin Impact completely first.**

Launch the desktop app:
```bash
python3 genshin_slimmer_gui.py
```
*(or `./genshin_slimmer_gui.py`)*

Inside the GUI:
1. Verify **Game Folder** points to your Genshin Impact install (auto-detected from `~/.local/share/anime-game-launcher/config.json`, or use **Browse...**) and select your Traveler (**Male** or **Female**).
2. Click **Preview (Dry Run)** to inspect what will be changed without modifying any files.
3. Click **Slim Cutscenes** to back up your original manifests, replace opposite-Traveler `.usm` files with 0-byte stubs, sync `res_revision` / `res_revision_eternal`, and clear any partial download queues.
4. If a silent hotfix ever triggers a 20 GB redownload at the login door, close Genshin and click **Sync Revision / Stop Redownload** (which aligns `res_revision` & `res_revision_eternal`, clears `Persistent/VideoAssets` + `*versions_remote*`, and re-syncs `res_versions_persist`).
5. Before a major version update (e.g. `7.3 -> 7.4`) or running **Repair Game** in AAGL, click **Restore Backup**.

## Usage (CLI)

### 1. Check status (read-only)
```bash
python3 genshin_slimmer.py status
```

### 2. Preview what will be stubbed (no changes)
```bash
python3 genshin_slimmer.py slim --dry-run
```

### 3. Apply slimming (~20 GB freed for male MC)
```bash
python3 genshin_slimmer.py slim
```
Useful options:
- `--mc female` — if your Traveler is female (removes `*_Boy.usm` instead of `*_Girl.usm`).
- `--game-dir /path/to/Genshin` — specify the Genshin folder manually.
- `--res-revision <digits>` — explicitly set `res_revision` / `res_revision_eternal` (auto-detected from `cache_versions_*` / `res_revision_eternal` if omitted).
- `--sync-pkg-version` — also patch `pkg_version` (optional; AAGL Sophon still checks remote manifests on Repair).

### 4. Stop a login-door 20 GB redownload after a silent hotfix
```bash
python3 genshin_slimmer.py sync-rev
```
*(Add `--revision <digits>` to override the auto-detected R-revision.)* This updates `res_revision` and `res_revision_eternal`, clears partial downloads in `Persistent/VideoAssets` and `*versions_remote*`, and re-syncs `res_versions_persist`.

### 5. Restore before a major update or Repair Game
```bash
python3 genshin_slimmer.py restore
```
*(Add `--remove-stubs` if you also want to delete the 0-byte `.usm` stub files before running a full Repair.)*

Then update via AAGL, launch Genshin **once** so it generates a fresh `res_versions_persist`, close Genshin, and run `slim` again.

## Safety Features & How Updates Work
- **Auto-detects game path** from AAGL's `config.json` (or `--game-dir` / GUI **Browse...**).
- **Scans both video locations:** checks both `StreamingAssets/VideoAssets` and `Persistent/VideoAssets` (handling cutscenes downloaded in-game), placing 0-byte stubs in `StreamingAssets/VideoAssets` without deleting unrelated videos.
- **Paired matching only:** for Male MC, only `*Girl*.usm` files with an exact matching `*Boy*.usm` sibling are touched (and vice versa for Female MC).
- **Leaves `res_versions_streaming` untouched:** only patches `Persistent/*versions*persist*` (and syncs `base_res_version_hash` if restoring a legacy streaming backup) so Genshin never triggers a `Package has changed` reset.
- **Running-game guard:** refuses to modify files while `GenshinImpact.exe` is running.
- **Automatic clean backups:** saves pristine manifest backups per game version in `~/.local/share/genshin-slimmer-linux/backups/`.
- **exFAT & CRLF friendly:** clears Windows read-only (`0555`) bits on manifests and backups cleanly and preserves CRLF (`\r\n`) line endings without needing symlinks or hardlinks.
- **Small updates vs. major patches:** small hotfixes stay slimmed (use **Sync Revision / Stop Redownload** or `sync-rev` if needed); before major version updates or AAGL Repair Game, restore your backup first.

## Disclaimer
- **Unofficial:** Modifying game files and local manifests is unsupported by HoYoverse—use at your own discretion.
- **Do not run AAGL Repair Game while slimmed:** Sophon compares against HoYoverse's remote server manifest and will redownload all stubbed cutscenes.
