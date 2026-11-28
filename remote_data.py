"""Download the data bundle that GitHub Actions publishes every night.

On hosted platforms (Streamlit Community Cloud) the filesystem starts empty and
is wiped on every restart, so the dashboard pulls ``mf-data.zip`` from the
repository's ``data-latest`` GitHub Release instead of running the 8-minute
ingest itself.

The bundle is re-downloaded when the local copy is missing or older than
``max_age_hours``. Extraction goes to a temporary folder first and files are
moved into place one by one, so a failed download never leaves broken data.

CLI (manual test)::

    python remote_data.py https://github.com/<user>/<repo>/releases/download/data-latest/mf-data.zip
"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import requests

import config
from data_sources import build_session

log = logging.getLogger(__name__)

MARKER_NAME = ".bundle_downloaded_at"
REQUIRED_MEMBER = "processed/scores.parquet"


def _marker_age_hours(data_dir: Path) -> float:
    marker = data_dir / MARKER_NAME
    if not marker.exists():
        return float("inf")
    try:
        stamp = float(marker.read_text(encoding="utf-8").strip())
    except ValueError:
        return float("inf")
    return (time.time() - stamp) / 3600.0


def _safe_members(zf: zipfile.ZipFile, dest: Path) -> list[zipfile.ZipInfo]:
    """Reject absolute paths and '..' entries (zip-slip)."""
    dest = dest.resolve()
    members = []
    for info in zf.infolist():
        target = (dest / info.filename).resolve()
        if dest not in target.parents and target != dest:
            raise ValueError(f"Unsafe path in bundle: {info.filename}")
        members.append(info)
    return members


def download_bundle(url: str, data_dir: Path = config.DATA_DIR, timeout: float = 120.0) -> int:
    """Download and install the bundle. Returns the number of files installed."""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    session = build_session(max_retries=4, backoff=2.0)
    with tempfile.TemporaryDirectory(dir=data_dir.parent) as tmp:
        tmp_path = Path(tmp)
        zip_path = tmp_path / "bundle.zip"
        try:
            with session.get(url, timeout=timeout, stream=True) as resp:
                if resp.status_code != 200:
                    raise RuntimeError(f"Bundle download failed: HTTP {resp.status_code} from {url}")
                with open(zip_path, "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=1 << 20):
                        fh.write(chunk)
        except requests.RequestException as exc:
            raise RuntimeError(f"Bundle download failed: {exc}") from exc

        extract_dir = tmp_path / "extract"
        try:
            with zipfile.ZipFile(zip_path) as zf:
                names = set(zf.namelist())
                if REQUIRED_MEMBER not in names:
                    raise RuntimeError(f"Bundle is missing {REQUIRED_MEMBER}")
                zf.extractall(extract_dir, members=_safe_members(zf, extract_dir))
        except zipfile.BadZipFile as exc:
            raise RuntimeError("Downloaded bundle is not a valid zip file") from exc

        installed = 0
        for src in extract_dir.rglob("*"):
            if src.is_file():
                dst = data_dir / src.relative_to(extract_dir)
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.replace(src, dst)
                installed += 1
    (data_dir / MARKER_NAME).write_text(str(time.time()), encoding="utf-8")
    log.info("Installed %d files from %s", installed, url)
    return installed


def ensure_fresh_data(url: str | None, data_dir: Path = config.DATA_DIR,
                      max_age_hours: float = 6.0) -> str:
    """Download the bundle if needed. Returns a short human-readable status.

    Never raises when usable local data already exists: a download failure then
    just means the dashboard keeps showing the previous day's data.
    """
    data_dir = Path(data_dir)
    have_local = (data_dir / REQUIRED_MEMBER).exists()
    if not url:
        return "local data" if have_local else "no data source configured"
    if have_local:
        # Fresh if a bundle was installed recently OR a local pipeline run just wrote scores
        # (so a local `python pipeline.py run` is never overwritten by an older bundle).
        scores_age = (time.time() - (data_dir / REQUIRED_MEMBER).stat().st_mtime) / 3600.0
        if min(_marker_age_hours(data_dir), scores_age) < max_age_hours:
            return "cached bundle"
    try:
        n = download_bundle(url, data_dir)
        return f"downloaded {n} files"
    except (RuntimeError, ValueError, OSError) as exc:
        if have_local:
            log.warning("Keeping existing data; refresh failed: %s", exc)
            return f"refresh failed, using previous data ({exc})"
        raise


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    print(f"Installed {download_bundle(sys.argv[1])} files into {config.DATA_DIR}")
