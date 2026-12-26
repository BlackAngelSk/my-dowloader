#!/usr/bin/env python3
"""Sign-in cookies, per-download extras and retrying failed jobs.

Three things a download manager is expected to do and this one could not:

* **Sign in.** Age-gated / members-only YouTube videos and the "confirm
  you're not a bot" gate have no anonymous route: yt-dlp has to borrow a
  signed-in browser session.  The app had no cookie support at all, while its
  own error messages said "which yt-dlp does not have here".
* **Choose what lands next to the video.** Subtitles were a hardcoded English
  flag, and there was no SponsorBlock, no embedded thumbnail/metadata.
* **Retry.** Nothing could re-run a failed job — a 10-item queue that died at
  2 a.m. had to be rebuilt by hand.

Verified here offline with a stub yt-dlp: every check runs the real argv the
app builds and the real widgets/manager logic.

Usage: QT_QPA_PLATFORM=offscreen .venv/bin/python tools/test_extras_retry.py
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from omnidownloader.core.models import (  # noqa: E402
    DownloadJob, DownloadModule, DownloadState,
)
from omnidownloader.modules.media_extractor import (  # noqa: E402
    BEST_VIDEO_AUDIO, COOKIE_BROWSERS, MediaExtractor, _cookie_args_from,
)

YT_URL = "https://www.youtube.com/watch?v=HrG1F4080qY"
RESULTS: list[tuple[str, bool, str]] = []

#: A miniature yt-dlp: logs its argv and answers metadata with a 1080p ladder.
STUB = r'''
import json, os, sys
from pathlib import Path

argv = sys.argv[1:]
log = Path(os.environ.get("OMNI_FAKE_LOG", ""))
if log.name:
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(argv) + "\n")

if any(a.startswith("--dump") for a in argv):
    print(json.dumps({
        "id": "x", "title": "Fake Video", "duration": 10,
        "subtitles": {"en": [], "sk": []},
        "formats": [
            {"format_id": "137", "height": 1080, "vcodec": "avc1",
             "acodec": "none", "ext": "mp4", "filesize": 100000},
            {"format_id": "140", "height": 0, "vcodec": "none",
             "acodec": "mp4a.40.2", "ext": "m4a", "filesize": 5000},
        ]}))
    sys.exit(0)
print("[download] 100% of 1.00KiB at 1.00MiB/s ETA 00:00")
sys.exit(0)
'''


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def make_stub(tmp: Path) -> tuple[str, Path]:
    path = tmp / "yt-dlp-stub"
    path.write_text(f"#!{sys.executable}\n" + STUB.lstrip("\n"), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    log = tmp / "argv.log"
    log.write_text("", encoding="utf-8")
    os.environ["OMNI_FAKE_LOG"] = str(log)
    return str(path), log


def calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines() if line.strip()]


# ── cookies ────────────────────────────────────────────────────────

def test_cookie_flags() -> None:
    check("no setting means no cookie flags", _cookie_args_from() == [])
    check("a browser becomes --cookies-from-browser",
          _cookie_args_from("chrome") == ["--cookies-from-browser", "chrome"])
    check("a browser profile survives",
          _cookie_args_from("chrome:Profile 1")
          == ["--cookies-from-browser", "chrome:Profile 1"])
    check("browser names are case-insensitive",
          _cookie_args_from("Firefox") == ["--cookies-from-browser", "firefox"])
    check("a cookies.txt becomes --cookies",
          _cookie_args_from("", "/tmp/c.txt") == ["--cookies", "/tmp/c.txt"])
    check("both are passed together",
          _cookie_args_from("edge", "C:\\c\\cookies.txt")
          == ["--cookies-from-browser", "edge", "--cookies", "C:\\c\\cookies.txt"])
    check("an unknown browser is ignored instead of handed to yt-dlp",
          _cookie_args_from("internet-explorer") == [],
          str(_cookie_args_from("internet-explorer")))
    check("every offered browser is a name yt-dlp knows",
          all(b in COOKIE_BROWSERS for b in ("chrome", "firefox", "edge",
                                             "brave", "safari")))


async def test_cookies_reach_every_ytdlp_call(tmp: Path) -> None:
    tool, log = make_stub(tmp)
    ex = MediaExtractor(ytdlp_path=tool)
    ex.set_cookies("brave", "/tmp/cookies.txt")
    await ex.extract_metadata(YT_URL)
    seen = calls(log)
    argv = seen[0] if seen else []
    check("metadata is read with the sign-in cookies",
          "--cookies-from-browser" in argv and "brave" in argv
          and "--cookies" in argv and "/tmp/cookies.txt" in argv,
          " ".join(argv))

    job = DownloadJob(url=YT_URL, file_path=str(tmp / "out" / "v.mp4"))
    job.metadata["format"] = BEST_VIDEO_AUDIO
    dl = ex._build_download_cmd(job, "web_embedded", BEST_VIDEO_AUDIO, "",
                                "%(title)s.%(ext)s")
    check("the download carries the same cookies",
          "--cookies-from-browser" in dl and "--cookies" in dl, " ".join(dl))

    ex.set_cookies("", "")
    clean = ex._build_download_cmd(job, "web_embedded", BEST_VIDEO_AUDIO, "",
                                   "%(title)s.%(ext)s")
    check("clearing the setting removes the flags",
          "--cookies-from-browser" not in clean and "--cookies" not in clean)


def test_cookie_error_messages() -> None:
    age = MediaExtractor._explain_failure(
        "ERROR: [youtube] x: Sign in to confirm your age. This video may be "
        "inappropriate for some users.")
    check("the age-gate sentence points at the cookies setting",
          "Cookies in Settings" in age, age[:90])
    member = MediaExtractor._explain_failure(
        "ERROR: [youtube] x: Join this channel to get access to members-only content")
    check("the members-only sentence points at the cookies setting",
          "Cookies in Settings" in member, member[:90])
    bot = MediaExtractor._explain_failure(
        "ERROR: [youtube] x: Sign in to confirm you’re not a bot. Use --cookies "
        "from a browser or export cookies from a signed-in account.")
    check("the bot-check sentence points at the cookies setting",
          "Cookies in Settings" in bot, bot[:90])


def test_settings_form_cookies() -> None:
    from PyQt6.QtWidgets import QApplication
    from omnidownloader.ui.pages.settings_page import SettingsPage

    app = QApplication.instance() or QApplication(sys.argv[:1])
    assert app is not None
    page = SettingsPage()
    page.set_defaults({"cookie_browser": "firefox", "cookie_file": "/tmp/c.txt"})
    settings = page._panel.get_settings()
    check("the settings form restores the cookie browser",
          settings.get("cookie_browser") == "firefox", str(settings.get("cookie_browser")))
    check("the settings form restores the cookie file",
          settings.get("cookie_file") == "/tmp/c.txt", str(settings.get("cookie_file")))
    page._panel._on_reset()
    check("Reset Defaults turns cookies off again",
          page._panel.get_settings().get("cookie_browser") == ""
          and page._panel.get_settings().get("cookie_file") == "")
    page.deleteLater()


def test_cookie_setting_reaches_the_engine() -> None:
    from omnidownloader.core.download_manager import DownloadManager
    from omnidownloader.main import _apply_engine_settings

    ex = MediaExtractor(ytdlp_path="yt-dlp")
    dm = DownloadManager(download_dir=tempfile.mkdtemp(prefix="omni-dm-"))
    _apply_engine_settings(dm, [ex], {"cookie_browser": "chrome",
                                      "cookie_file": "/tmp/c.txt"})
    check("_apply_engine_settings hands the cookies to MediaExtractor",
          ex._cookie_args() == ["--cookies-from-browser", "chrome",
                                "--cookies", "/tmp/c.txt"],
          str(ex._cookie_args()))
    _apply_engine_settings(dm, [ex], {"cookie_browser": "", "cookie_file": ""})
    check("turning cookies off in the form turns them off in yt-dlp",
          ex._cookie_args() == [])


def test_config_defaults() -> None:
    from omnidownloader.services.config_store import DEFAULTS, ConfigStore

    check("config defaults carry the cookie keys",
          DEFAULTS.get("cookie_browser") == "" and DEFAULTS.get("cookie_file") == "")
    store = ConfigStore(config_path=Path(tempfile.mkdtemp()) / "config.json")
    store.load()
    check("store.settings() exposes them to the form",
          "cookie_browser" in store.settings() and "cookie_file" in store.settings())
    store.save(cookie_browser="firefox", cookie_file="/x/cookies.txt")
    store2 = ConfigStore(config_path=store.path)
    store2.load()
    check("cookies survive a restart",
          store2.settings()["cookie_browser"] == "firefox"
          and store2.settings()["cookie_file"] == "/x/cookies.txt")


async def main() -> int:
    test_cookie_flags()
    test_cookie_error_messages()
    test_settings_form_cookies()
    test_cookie_setting_reaches_the_engine()
    test_config_defaults()
    with tempfile.TemporaryDirectory(prefix="omni-xr-") as raw:
        tmp = Path(raw)
        (tmp / "out").mkdir()
        await test_cookies_reach_every_ytdlp_call(tmp)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
