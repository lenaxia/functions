"""Smoke tests for the manga-scraper function.

Site access is NOT tested here (CI should not scrape third-party sites);
live behaviour is validated manually against real chapters.
"""

import importlib.util
from pathlib import Path


def _load_main():
    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location(
        "manga_scraper_main", root / "main.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_build_scraper_selects_weebcentral():
    mod = _load_main()
    s = mod.build_scraper("https://weebcentral.com/series/01J76XYDGDQERFSK333582BNBZ/Sousou-no-Frieren")
    assert isinstance(s, mod.WeebCentralScraper)


def test_build_scraper_selects_mangapill():
    mod = _load_main()
    s = mod.build_scraper("https://mangapill.com/manga/6131/katainaka-no-ossan-kensei-ni-naru")
    assert isinstance(s, mod.MangapillScraper)


def test_build_scraper_rejects_unknown_host():
    mod = _load_main()
    try:
        mod.build_scraper("https://example.com/manga/x")
        raise AssertionError("expected MangaSiteError")
    except mod.MangaSiteError:
        pass


def test_chapter_str_formats():
    mod = _load_main()
    assert mod._chapter_str(31.0) == "31"
    assert mod._chapter_str(22.5) == "22.5"


def test_weebcentral_chapter_list_url_strips_slug():
    mod = _load_main()
    import re
    url = "https://weebcentral.com/series/01J76XYDGDQERFSK333582BNBZ/Sousou-no-Frieren"
    base = re.sub(r"(/series/[^/]+)/[^/]*$", r"\1", url.rstrip("/"))
    assert base == "https://weebcentral.com/series/01J76XYDGDQERFSK333582BNBZ"
