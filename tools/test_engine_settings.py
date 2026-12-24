#!/usr/bin/env python3
"""Settings must actually reach the download engine.

Three gaps this guards, all offline:

* "Global / per-task speed limit" only throttled the HTTP module — yt-dlp is a
  separate process, so media downloads ignored the cap entirely.
* HLS/DASH downloads ran one fragment at a time (yt-dlp's default), so a long
  streaming video used a fraction of the connection.
* "Auto quality" has to answer the dialog *and* carry the promised height, or
  every auto/playlist job would be free to silently fall back to 360p.

Usage: .venv/bin/python tools/test_engine_settings.py
"""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from omnidownloader.core.download_manager import DownloadManager  # noqa: E402
from omnidownloader.core.models import DownloadJob, DownloadModule  # noqa: E402
from omnidownloader.modules.media_extractor import (  # noqa: E402
    MediaExtractor, _height_selector,
)

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def cmd_for(ex: MediaExtractor) -> list[str]:
    job = DownloadJob(url="https://www.youtube.com/watch?v=x", module=DownloadModule.MEDIA)
    return ex._build_download_cmd(job, None, "137+ba", "", "/tmp/x/%(title)s.%(ext)s")


def flag_value(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1] if flag in cmd else ""


def test_fragments() -> None:
    ex = MediaExtractor()
    check("parallel fragments are on by default",
          flag_value(cmd_for(ex), "--concurrent-fragments") == "4",
          str(flag_value(cmd_for(ex), "--concurrent-fragments")))

    ex.set_concurrent_fragments(8)
    check("the setting reaches the yt-dlp command line",
          flag_value(cmd_for(ex), "--concurrent-fragments") == "8")

    ex.set_concurrent_fragments(1)
    check("1 means sequential, and the flag is left out",
          "--concurrent-fragments" not in cmd_for(ex))

    ex.set_concurrent_fragments(999)
    check("a silly value is clamped instead of passed through",
          flag_value(cmd_for(ex), "--concurrent-fragments") == "16",
          flag_value(cmd_for(ex), "--concurrent-fragments"))
    ex.set_concurrent_fragments("junk")  # type: ignore[arg-type]
    check("a non-numeric setting falls back to the default",
          flag_value(cmd_for(ex), "--concurrent-fragments") == "4")


def test_speed_limits() -> None:
    ex = MediaExtractor()
    check("no limit means no --limit-rate", "--limit-rate" not in cmd_for(ex))

    ex.set_speed_limits(global_bps=500 * 1024)
    check("the global cap is handed to yt-dlp",
          flag_value(cmd_for(ex), "--limit-rate") == str(500 * 1024),
          flag_value(cmd_for(ex), "--limit-rate"))

    ex.set_speed_limits(global_bps=500 * 1024, task_bps=100 * 1024)
    check("a per-task cap wins over the global one",
          flag_value(cmd_for(ex), "--limit-rate") == str(100 * 1024),
          flag_value(cmd_for(ex), "--limit-rate"))

    ex.set_speed_limits(global_bps=0, task_bps=0)
    check("clearing the caps removes the flag again", "--limit-rate" not in cmd_for(ex))


META = {
    "title": "Clip", "duration": 60, "has_video": True, "has_audio": True,
    "formats": [
        {"format_id": "137", "vcodec": "avc1", "acodec": "none", "height": 1080},
        {"format_id": "136", "vcodec": "avc1", "acodec": "none", "height": 720},
        {"format_id": "18", "vcodec": "avc1", "acodec": "mp4a", "height": 360},
        {"format_id": "140", "vcodec": "none", "acodec": "mp4a", "height": 0},
    ],
}


def test_auto_quality() -> None:
    dm = DownloadManager()
    check("'ask' selects nothing (the dialog stays)",
          dm._auto_quality_choice(META) == {}, str(dm._auto_quality_choice(META)))

    dm.set_auto_quality("best")
    best = dm._auto_quality_choice(META)
    check("'best' promises the highest advertised height",
          best.get("expected_height") == 1080 and best.get("quality_label") == "1080p",
          str(best))
    check("'best' pins that height in the selector",
          best.get("format") == _height_selector(1080), str(best.get("format")))

    dm.set_auto_quality("1080")
    exact = dm._auto_quality_choice(META)
    check("an exact height is used as-is",
          exact.get("expected_height") == 1080 and exact.get("format") == _height_selector(1080))

    dm.set_auto_quality("2160")
    clamped = dm._auto_quality_choice(META)
    check("an unavailable height falls back to the closest lower one",
          clamped.get("expected_height") == 1080, str(clamped.get("expected_height")))

    dm.set_auto_quality("720")
    lower = dm._auto_quality_choice(META)
    check("a lower height is respected",
          lower.get("expected_height") == 720, str(lower.get("expected_height")))

    dm.set_auto_quality("1080")
    check("a link with no video gets no auto selection",
          dm._auto_quality_choice({"formats": []}) == {})
    check("audio-only links are not forced to a video height",
          dm._auto_quality_choice({"formats": [META["formats"][3]]}) == {})


def test_settings_form_round_trip() -> None:
    """A saved setting must come back into the form on the next start."""
    from PyQt6.QtWidgets import QApplication
    from omnidownloader.ui.pages.settings_page import SettingsPage

    app = QApplication.instance() or QApplication(sys.argv)
    assert app is not None
    page = SettingsPage()
    page.set_defaults({
        "download_dir": "/tmp/dl", "max_concurrent": 6,
        "speed_limit_kbs": "512", "per_task_limit_kbs": "128",
        "theme": "light", "auto_quality": "1080", "concurrent_fragments": 8,
    })
    settings = page._panel.get_settings()
    check("the form restores the saved auto quality",
          settings.get("auto_quality") == "1080", str(settings.get("auto_quality")))
    check("the form restores the fragment count",
          settings.get("concurrent_fragments") == 8,
          str(settings.get("concurrent_fragments")))
    check("the older fields still round-trip",
          settings.get("download_dir") == "/tmp/dl"
          and settings.get("max_concurrent") == 6
          and settings.get("speed_limit_kbs") == "512", str(settings))
    page.deleteLater()


def test_download_directory_is_honoured(tmp: Path) -> None:
    """The "Download Directory" setting used to be read by nobody."""
    from omnidownloader.modules.image_scraper import ImageScraper

    dm = DownloadManager(download_dir=str(tmp / "custom"))
    job = DownloadJob(url="https://youtu.be/x", module=DownloadModule.MEDIA)
    job.file_name = "Some Video"
    dm._apply_output_dir(job, MediaExtractor())
    check("a media job is placed in the configured folder",
          Path(job.file_path).parent == tmp / "custom", job.file_path)

    img = DownloadJob(url="https://example.com/a.png", module=DownloadModule.IMAGE)
    dm._apply_output_dir(img, ImageScraper())
    check("an image job is placed in the configured folder",
          Path(img.file_path).parent == tmp / "custom", img.file_path)

    explicit = DownloadJob(url="https://youtu.be/x", module=DownloadModule.MEDIA)
    explicit.file_path = str(tmp / "elsewhere" / "x.mp4")
    dm._apply_output_dir(explicit, MediaExtractor())
    check("an explicit path is never overridden",
          explicit.file_path == str(tmp / "elsewhere" / "x.mp4"), explicit.file_path)
    shutil.rmtree(tmp, ignore_errors=True)


async def test_playlist_children_inherit_the_height() -> None:
    dm = DownloadManager()
    dm.set_auto_quality("best")
    parent = DownloadJob(url="https://www.youtube.com/playlist?list=x",
                         module=DownloadModule.MEDIA)
    parent.metadata.update({
        "title": "Mix", "is_playlist": True,
        "entries": [{"url": "https://www.youtube.com/watch?v=a", "title": "One"},
                    {"url": "https://www.youtube.com/watch?v=b", "title": "Two"}],
    })
    parent.metadata.update(META)
    await dm._enqueue_playlist(parent)

    children = [j for j in dm.all_jobs() if j.metadata.get("playlist_entry_title")]
    check("the playlist became one job per entry", len(children) == 2, str(len(children)))
    check("children inherit the promised height",
          all(j.metadata.get("expected_height") == 1080 for j in children),
          str([j.metadata.get("expected_height") for j in children]))
    check("children inherit the height-pinned selector",
          all(j.metadata.get("format") == _height_selector(1080) for j in children))
    check("children still skip the dialog",
          all(j.metadata.get("skip_format_dialog") for j in children))


async def main() -> int:
    test_fragments()
    test_speed_limits()
    test_auto_quality()
    test_settings_form_round_trip()
    test_download_directory_is_honoured(Path(tempfile.mkdtemp(prefix="omni-dir-")))
    await test_playlist_children_inherit_the_height()

    failures = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failures)}/{len(RESULTS)} checks passed")
    if failures:
        print("FAILED: " + ", ".join(failures))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
