"""
Generic manga-source updater — series-agnostic Fission function.

Supports per-series identity entirely via the mounted Kubernetes Secret:

  SERIES_NAME            Komga series name (required)
  SOURCE_URL             series page URL on the source site (required)
                         Supported hosts:
                           weebcentral.com   -> /series/<id>[/<slug>]
                           mangapill.com     -> /manga/<id>[/<slug>]
  KOMGA_API_KEY          Komga API key (required)
  KOMGA_API_URL          defaults to http://komga.media.svc.cluster.local:8080
  KOMGA_LIBRARY_ID       library used for scan fallback
  START_CHAPTER          optional: ignore source chapters below this number
                         (use for series already archived as volumes in Komga,
                         where "Chapter N" book parsing cannot see them)
  BATCH_SIZE             optional (default 5)
  MAX_DOWNLOADS_PER_RUN  optional hard cap on downloads per invocation
  SCRATCH_PATH           optional (default /mnt/scratch)
  SCRATCH_SUBDIR         optional (defaults to the secret name)
  DRY_RUN / TEST_MODE    optional

The mount path is discovered at runtime by scanning /secrets/fission/ for
the subdirectory containing SOURCE_URL and KOMGA_API_KEY.
"""

import os
import logging
import re
import json
import zipfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
import requests

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

SECRET_BASE_DIR = Path("/secrets/fission")
REQUIRED_SECRET_KEYS = ("SOURCE_URL", "KOMGA_API_KEY")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
REQUEST_DELAY = 1.0  # seconds between site requests — be polite


# ---------------------------------------------------------------- secrets ---

def _discover_secret_dir() -> Optional[Path]:
    if not SECRET_BASE_DIR.is_dir():
        return None
    candidates = []
    for entry in SECRET_BASE_DIR.iterdir():
        if entry.is_dir() and all((entry / k).exists() for k in REQUIRED_SECRET_KEYS):
            candidates.append(entry)
    if len(candidates) == 1:
        logger.info(f"Discovered secret mount: {candidates[0]}")
        return candidates[0]
    if len(candidates) > 1:
        logger.warning(
            f"Multiple candidate secret mounts found: {candidates}. "
            "Using the first one — set FISSION_SECRET_NAME to disambiguate."
        )
        return candidates[0]
    return None


_SECRET_DIR: Optional[Path] = None
_SECRET_NAME: Optional[str] = None


def _init_secret_source():
    global _SECRET_DIR, _SECRET_NAME
    override = os.getenv("FISSION_SECRET_NAME")
    if override:
        candidate = SECRET_BASE_DIR / override
        if candidate.is_dir():
            _SECRET_DIR, _SECRET_NAME = candidate, override
            return
    discovered = _discover_secret_dir()
    if discovered:
        _SECRET_DIR, _SECRET_NAME = discovered, discovered.name


def _secret(name: str, default: str = "") -> str:
    if _SECRET_DIR is not None:
        path = _SECRET_DIR / name
        if path.exists():
            return path.read_text().strip()
    return os.getenv(name, default)


def _chapter_str(chapter: float) -> str:
    return str(int(chapter)) if chapter == int(chapter) else str(chapter)


# ---------------------------------------------------------------- scrapers --

class MangaSiteError(Exception):
    pass


class _BaseScraper:
    """Shared plumbing: a polite session and the chapter->CBZ writer."""

    def __init__(self, base_url: str, referer: str, test_mode: bool = False):
        self.test_mode = test_mode
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": referer,
        })
        self.referer = referer
        self._chapter_map: Optional[Dict[float, str]] = None

    def _get(self, url: str, timeout: int = 30) -> str:
        time.sleep(REQUEST_DELAY)
        response = self.session.get(url, timeout=timeout)
        response.raise_for_status()
        return response.text

    def _build_chapter_map(self) -> Dict[float, str]:
        raise NotImplementedError

    def get_chapter_map(self) -> Dict[float, str]:
        if self._chapter_map is None:
            self._chapter_map = self._build_chapter_map()
            logger.info(f"Fetched chapter map: {len(self._chapter_map)} chapters")
        return self._chapter_map

    def get_all_chapters(self) -> List[float]:
        if self.test_mode:
            return [float(i) for i in range(1, 101)]
        try:
            return sorted(self.get_chapter_map().keys())
        except Exception as e:
            logger.error(f"Error getting chapters: {e}")
            return []

    def download_chapter(self, chapter: float, output_path: Path) -> bool:
        """Download one chapter's images into a single CBZ. Returns success."""
        if self.test_mode:
            return False
        try:
            images = self.get_page_images(chapter)
            if not images:
                logger.error(f"No images found for Chapter {chapter}")
                return False
            logger.info(f"Found {len(images)} images for Chapter {chapter}")
            output_path.mkdir(parents=True, exist_ok=True)
            cbz = output_path / f"Chapter {_chapter_str(chapter)}.cbz"
            tmp = cbz.with_suffix(".cbz.tmp")
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zipf:
                for i, img_url in enumerate(images, 1):
                    try:
                        img = self.session.get(img_url, timeout=60)
                        img.raise_for_status()
                        ext = ".png" if ".png" in img_url.lower() else ".jpg"
                        zipf.writestr(f"page_{i:03d}{ext}", img.content)
                    except Exception as e:
                        logger.error(f"Error downloading image {i}: {e}")
            tmp.rename(cbz)
            logger.info(f"Created CBZ: {cbz} ({cbz.stat().st_size:,} bytes)")
            return True
        except Exception as e:
            logger.error(f"Error downloading Chapter {chapter}: {e}")
            tmp = output_path / f"Chapter {_chapter_str(chapter)}.cbz.tmp"
            if tmp.exists():
                tmp.unlink()
            return False


class WeebCentralScraper(_BaseScraper):
    """weebcentral.com — series URL: https://weebcentral.com/series/<id>[/<slug>]"""

    def __init__(self, series_url: str, test_mode: bool = False):
        self.series_url = series_url.rstrip("/")
        super().__init__("https://weebcentral.com", "https://weebcentral.com", test_mode)

    def _build_chapter_map(self) -> Dict[float, str]:
        # /series/<id>/<slug>/full-chapter-list 404s; the slug must be stripped.
        base = re.sub(r"(/series/[^/]+)/[^/]*$", r"\1", self.series_url)
        html = self._get(base + "/full-chapter-list")
        chapters: Dict[float, str] = {}
        for m in re.finditer(r'<a href="(/chapters/[^"]+)"', html):
            window = html[m.end():m.end() + 400]
            num = re.search(r"Chapter\s*([\d.]+)\s*<", window)
            if num:
                chapters.setdefault(float(num.group(1)),
                                    f"https://weebcentral.com{m.group(1)}")
        if not chapters:
            raise MangaSiteError("no chapters parsed from full-chapter-list")
        return chapters

    def get_page_images(self, chapter: float) -> List[str]:
        url = self.get_chapter_map().get(chapter)
        if not url:
            raise MangaSiteError(f"no chapter URL for {chapter}")
        html = self._get(url + "/images?reading_style=long_strip", timeout=60)
        return [s for s in re.findall(r'<img[^>]+src="([^"]+)"', html)
                if s.startswith("http") and "/static/" not in s]


class MangapillScraper(_BaseScraper):
    """mangapill.com — series URL: https://mangapill.com/manga/<id>[/<slug>]"""

    def __init__(self, series_url: str, test_mode: bool = False):
        self.series_url = series_url.rstrip("/")
        super().__init__("https://mangapill.com", "https://mangapill.com", test_mode)

    def _build_chapter_map(self) -> Dict[float, str]:
        html = self._get(self.series_url)
        chapters: Dict[float, str] = {}
        for m in re.finditer(r'href="(/chapters/[^"]+?chapter-([\d.]+))"', html):
            chapters.setdefault(float(m.group(2)), f"https://mangapill.com{m.group(1)}")
        if not chapters:
            raise MangaSiteError("no chapters parsed from series page")
        return chapters

    def get_page_images(self, chapter: float) -> List[str]:
        url = self.get_chapter_map().get(chapter)
        if not url:
            raise MangaSiteError(f"no chapter URL for {chapter}")
        html = self._get(url, timeout=60)
        images = []
        for src in re.findall(r'<img[^>]+(?:data-src|src)="([^"]+)"', html):
            src = src.strip()
            if (src.startswith("http") and "/static/" not in src
                    and not re.search(r"logo|favicon|placeholder", src, re.I)):
                if src not in images:
                    images.append(src)
        return images


def build_scraper(source_url: str, test_mode: bool = False) -> _BaseScraper:
    host = re.sub(r"^https?://", "", source_url).split("/")[0].lower()
    if host.endswith("weebcentral.com"):
        return WeebCentralScraper(source_url, test_mode)
    if host.endswith("mangapill.com"):
        return MangapillScraper(source_url, test_mode)
    raise MangaSiteError(f"unsupported source host: {host}")


# ------------------------------------------------------------------- komga --

class KomgaAPIClient:
    def __init__(self, api_url: str, api_key: str, test_mode: bool = False):
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key
        self.test_mode = test_mode
        self.headers = {"X-API-Key": api_key, "Content-Type": "application/json"}

    def get_series_id(self, series_name: str) -> Optional[str]:
        if self.test_mode:
            return "test-series-id"
        try:
            response = requests.get(
                f"{self.api_url}/api/v1/series",
                headers=self.headers,
                params={"search": series_name},
            )
            response.raise_for_status()
            series_list = response.json().get("content", [])
            if not series_list:
                logger.error(f"Series not found: {series_name}")
                return None
            # Prefer an exact (case-insensitive) name match; Komga search is
            # fuzzy and some libraries have near-duplicate titles.
            for s in series_list:
                if s.get("name", "").lower() == series_name.lower():
                    return s.get("id")
            return series_list[0].get("id")
        except Exception as e:
            logger.error(f"Error getting series ID: {e}")
            return None

    def get_existing_books(self, series_id: str) -> List[float]:
        """Chapter numbers parsed from existing book names ('Chapter N')."""
        if self.test_mode:
            return []
        try:
            chapters = []
            page = 0
            while True:
                response = requests.get(
                    f"{self.api_url}/api/v1/series/{series_id}/books",
                    headers=self.headers,
                    params={"size": 500, "page": page},
                )
                response.raise_for_status()
                data = response.json()
                for book in data.get("content", []):
                    fname = Path(book.get("url", "")).stem
                    for text in (fname, book.get("name", "")):
                        match = re.search(r"Chapter\s+(\d+(?:\.\d+)?)", text)
                        if match:
                            chapters.append(float(match.group(1)))
                            break
                if data.get("last", True):
                    break
                page += 1
            return sorted(set(chapters))
        except Exception as e:
            logger.error(f"Error getting existing books: {e}")
            return []

    def trigger_scan(self, library_id: str = "") -> bool:
        if self.test_mode:
            return True
        try:
            url = (f"{self.api_url}/api/v1/libraries/{library_id}/scan"
                   if library_id else f"{self.api_url}/api/v1/libraries/scan")
            requests.post(url, headers=self.headers)
            logger.info("Komga scan triggered successfully")
            return True
        except Exception as e:
            logger.error(f"Error triggering Komga scan: {e}")
            return False

    def import_books(self, series_id: str, file_paths: list,
                     copy_mode: str = "MOVE") -> bool:
        if self.test_mode:
            return True
        try:
            payload = {
                "books": [
                    {"sourceFile": str(p), "seriesId": series_id}
                    for p in file_paths
                ],
                "copyMode": copy_mode,
            }
            response = requests.post(
                f"{self.api_url}/api/v1/books/import",
                headers=self.headers,
                json=payload,
            )
            response.raise_for_status()
            logger.info(f"Imported {len(file_paths)} book(s) into Komga")
            return True
        except Exception as e:
            logger.error(f"Error importing books into Komga: {e}")
            return False


# ----------------------------------------------------------------- scratch --

class ScratchFileManager:
    def __init__(self, scratch_path: Path, test_mode: bool = False):
        self.scratch_path = scratch_path
        self.test_mode = test_mode
        self.scratch_path.mkdir(parents=True, exist_ok=True)

    def recover_existing(self) -> List[float]:
        recovered = []
        for f in self.scratch_path.glob("*.cbz"):
            match = re.search(r"Chapter\s+(\d+(?:\.\d+)?)\.cbz$", f.name)
            if match:
                recovered.append(float(match.group(1)))
        if recovered:
            logger.info(f"Found {len(recovered)} pre-existing CBZ(s) in scratch: "
                        f"{sorted(recovered)}")
        for tmp in self.scratch_path.glob("*.cbz.tmp"):
            logger.warning(f"Removing partial temp file: {tmp}")
            tmp.unlink()
        return sorted(recovered)

    def cleanup_file(self, filepath: Path) -> bool:
        if self.test_mode:
            return False
        try:
            if filepath.exists():
                filepath.unlink()
                return True
            return False
        except Exception as e:
            logger.error(f"Error cleaning up file {filepath}: {e}")
            return False


def _import_batch(komga_client, scratch_manager, scratch_path, series_id,
                  library_id, chapters_to_import) -> List[float]:
    """Import CBZs into Komga and wait for the MOVE. Returns still-pending."""
    if not chapters_to_import:
        return []
    cbz_files = [scratch_path / f"Chapter {_chapter_str(c)}.cbz"
                 for c in chapters_to_import]
    existing_cbz = [f for f in cbz_files if f.exists()]
    if not existing_cbz:
        logger.warning("Batch import skipped: no CBZ files on disk")
        return list(chapters_to_import)

    logger.info(f"Importing batch of {len(existing_cbz)} CBZ file(s) into Komga")
    if not komga_client.import_books(series_id, existing_cbz, copy_mode="MOVE"):
        logger.warning("Import API failed for batch, falling back to scan")
        komga_client.trigger_scan(library_id)
        return [c for c, f in zip(chapters_to_import, cbz_files) if f.exists()]

    logger.info("Batch import accepted by Komga (async) — polling for completion")
    deadline = time.time() + 300
    pending = list(existing_cbz)
    while pending and time.time() < deadline:
        time.sleep(3)
        pending = [f for f in pending if f.exists()]

    if pending:
        logger.warning(f"{len(pending)} file(s) not moved by Komga within timeout")
    else:
        logger.info(f"Batch of {len(existing_cbz)} file(s) moved by Komga successfully")
    pending_set = set(pending)
    return [c for c, f in zip(chapters_to_import, cbz_files) if f in pending_set]


# --------------------------------------------------------------------- run --

def _run(komga_client, scraper, scratch_manager, scratch_path, series_name,
         library_id, dry_run, start_chapter, batch_size: int = 5,
         max_downloads_per_run: Optional[int] = None):
    try:
        logger.info("Getting series ID from Komga")
        series_id = komga_client.get_series_id(series_name)
        if not series_id:
            logger.error(f"Series not found: {series_name}")
            return
        logger.info(f"Series ID: {series_id}")

        existing_chapters = set(komga_client.get_existing_books(series_id))
        logger.info(f"Existing chapters in Komga: {len(existing_chapters)}")

        available_chapters = scraper.get_all_chapters()
        logger.info(f"Available chapters on source: {len(available_chapters)}")

        if start_chapter is not None:
            dropped = len(available_chapters)
            available_chapters = [c for c in available_chapters
                                  if c >= start_chapter]
            logger.info(f"START_CHAPTER={start_chapter}: considering "
                        f"{len(available_chapters)} of {dropped} chapters")

        missing = sorted([c for c in available_chapters
                          if c not in existing_chapters])
        logger.info(f"Missing chapters: {missing}")

        recovered = set(scratch_manager.recover_existing())
        orphaned = recovered - set(missing)
        if orphaned:
            logger.info(f"Cleaning up {len(orphaned)} orphaned scratch file(s)")
            for c in orphaned:
                scratch_manager.cleanup_file(
                    scratch_path / f"Chapter {_chapter_str(c)}.cbz")

        to_import_now = sorted(recovered & set(missing))
        to_download = sorted([c for c in missing if c not in recovered])

        if not missing:
            logger.info("No missing chapters — already up to date.")
            return

        if dry_run:
            logger.info(f"DRY RUN — would download {len(to_download)} "
                        f"chapter(s): {to_download}")
            if to_import_now:
                logger.info(f"DRY RUN — would import {len(to_import_now)} "
                            f"recovered chapter(s): {to_import_now}")
            return

        if (max_downloads_per_run is not None
                and len(to_download) > max_downloads_per_run):
            logger.info(f"Capping downloads at {max_downloads_per_run} "
                        f"(of {len(to_download)} missing); remainder next run")
            to_download = to_download[:max_downloads_per_run]

        downloaded_total = 0
        failed_downloads = 0
        imported_total = 0
        pending_batch: List[float] = list(to_import_now)

        def flush_batch():
            nonlocal pending_batch, imported_total
            if not pending_batch:
                return
            still_pending = _import_batch(
                komga_client, scratch_manager, scratch_path, series_id,
                library_id, pending_batch)
            imported_total += len(pending_batch) - len(still_pending)
            pending_batch = []

        if len(pending_batch) >= batch_size or (pending_batch and not to_download):
            flush_batch()

        for chapter in to_download:
            logger.info(f"Processing Chapter {chapter}")
            try:
                if scraper.download_chapter(chapter, scratch_path):
                    downloaded_total += 1
                    pending_batch.append(chapter)
                else:
                    logger.error(f"Failed Chapter {chapter}")
                    failed_downloads += 1
            except Exception as e:
                logger.error(f"Error Chapter {chapter}: {e}")
                failed_downloads += 1
            if len(pending_batch) >= batch_size:
                flush_batch()

        flush_batch()
        logger.info(f"Done. Downloaded: {downloaded_total}, Failed: "
                    f"{failed_downloads}, Imported: {imported_total}")

    except Exception as e:
        logger.error(f"Run failed: {e}")


def main() -> Dict[str, Any]:
    """Fission entry point."""
    _init_secret_source()

    scratch_subdir = _secret("SCRATCH_SUBDIR") or _SECRET_NAME or "manga-scraper"
    scratch_base_path = _secret("SCRATCH_PATH") or "/mnt/scratch"
    scratch_path = Path(scratch_base_path) / scratch_subdir

    series_name = _secret("SERIES_NAME")
    komga_api_url = (_secret("KOMGA_API_URL")
                     or "http://komga.media.svc.cluster.local:8080")
    komga_api_key = _secret("KOMGA_API_KEY")
    library_id = _secret("KOMGA_LIBRARY_ID")
    source_url = _secret("SOURCE_URL")
    dry_run = (_secret("DRY_RUN") or os.getenv("DRY_RUN", "false")).lower() == "true"
    test_mode = (_secret("TEST_MODE")
                 or os.getenv("TEST_MODE", "false")).lower() == "true"

    logger.info(f"Starting manga update — secret={_SECRET_NAME!r} "
                f"series={series_name!r} source={source_url!r} "
                f"scratch={scratch_path} dry_run={dry_run}")

    if test_mode:
        return {"status": "success", "message": "Test mode - skipped",
                "test_mode": True, "secret_name": _SECRET_NAME}

    missing = [("SERIES_NAME", series_name), ("SOURCE_URL", source_url),
               ("KOMGA_API_KEY", komga_api_key)]
    missing_keys = [k for k, v in missing if not v]
    if missing_keys:
        msg = f"Required secret key(s) not provided: {', '.join(missing_keys)}"
        logger.error(msg)
        return {"status": "error", "message": msg}

    def _parse_float(name: str) -> Optional[float]:
        raw = _secret(name)
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:
            logger.warning(f"Invalid float for {name}={raw!r}; ignoring")
            return None

    def _parse_int(name: str, default: Optional[int]) -> Optional[int]:
        raw = _secret(name)
        if not raw:
            return default
        try:
            return int(raw)
        except ValueError:
            logger.warning(f"Invalid integer for {name}={raw!r}; using default")
            return default

    try:
        scraper = build_scraper(source_url, test_mode=test_mode)
    except MangaSiteError as e:
        msg = f"Unsupported source: {e}"
        logger.error(msg)
        return {"status": "error", "message": msg}

    komga_client = KomgaAPIClient(komga_api_url, komga_api_key, test_mode=test_mode)
    scratch_manager = ScratchFileManager(scratch_path, test_mode=test_mode)

    _run(
        komga_client, scraper, scratch_manager, scratch_path, series_name,
        library_id, dry_run,
        start_chapter=_parse_float("START_CHAPTER"),
        batch_size=_parse_int("BATCH_SIZE", 5) or 5,
        max_downloads_per_run=_parse_int("MAX_DOWNLOADS_PER_RUN", None),
    )

    return {"status": "success", "message": "Manga update completed",
            "secret_name": _SECRET_NAME, "series": series_name}
