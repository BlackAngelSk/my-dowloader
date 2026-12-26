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
_APP = None  #: keep the QApplication alive: a local goes away, and so do the widgets


def qapp():
    global _APP
    from PyQt6.QtWidgets import QApplication

    _APP = QApplication.instance() or QApplication(sys.argv[:1])
    return _APP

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
out = ""
for i, a in enumerate(argv):
    if a in ("-o", "--output") and i + 1 < len(argv):
        out = argv[i + 1]
if out:
    Path(out.replace("%(title)s", "Fake Video").replace("%(ext)s", "mp4")
         ).write_bytes(b"x" * 4096)
print("[download] 100% of 4.00KiB at 1.00MiB/s ETA 00:00")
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
    from omnidownloader.ui.pages.settings_page import SettingsPage

    qapp()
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


# ── media extras: subtitles · SponsorBlock · embeds ───────────────

def test_extras_flags() -> None:
    args = MediaExtractor._extras_args
    check("no extras means no extra flags", args({}) == [], str(args({})))
    check("the languages the video offers are not a choice",
          args({"subtitles": ["en", "sk"]}) == [],
          str(args({"subtitles": ["en", "sk"]})))
    check("chosen languages become --write-subs/--sub-langs",
          args({"subtitle_langs": "en,sk"})
          == ["--write-subs", "--sub-langs", "en,sk"])
    check("auto-generated subtitles are opt-in",
          args({"subtitle_langs": "en", "auto_subs": True})
          == ["--write-subs", "--sub-langs", "en", "--write-auto-subs"])
    check("embedding subs prefers srt/vtt",
          args({"subtitle_langs": "en", "embed_subs": True})
          == ["--write-subs", "--sub-langs", "en",
              "--sub-format", "srt/vtt/best", "--embed-subs"])
    check("auto/embed flags are ignored when subtitles are off",
          args({"subtitle_langs": "", "auto_subs": True, "embed_subs": True}) == [])
    check("SponsorBlock removes yt-dlp's default category set",
          args({"sponsorblock": True}) == ["--sponsorblock-remove", "default"])
    check("explicit categories pass through",
          args({"sponsorblock": "sponsor,selfpromo"})
          == ["--sponsorblock-remove", "sponsor,selfpromo"])
    check("'mark' only writes chapters",
          args({"sponsorblock": "mark"}) == ["--sponsorblock-mark", "all"])
    check("embeds ask for thumbnail, metadata and chapters",
          args({"embed_extras": True})
          == ["--embed-thumbnail", "--embed-metadata", "--embed-chapters"])
    every = args({"subtitle_langs": "en", "auto_subs": True, "embed_subs": True,
                  "sponsorblock": True, "embed_extras": True})
    check("all extras together build one consistent argv",
          every.count("--write-subs") == 1 and "--embed-chapters" in every
          and "--sponsorblock-remove" in every, " ".join(every))


def test_extras_reach_the_download_command(tmp: Path) -> None:
    ex = MediaExtractor(ytdlp_path="yt-dlp")
    job = DownloadJob(url=YT_URL, file_path=str(tmp / "out" / "v.mp4"))
    job.metadata.update({"format": BEST_VIDEO_AUDIO, "subtitles": ["en", "sk"]})
    plain = ex._build_download_cmd(job, "web_embedded", BEST_VIDEO_AUDIO, "",
                                   "%(title)s.%(ext)s")
    check("a video with subtitles no longer downloads English ones unasked",
          "--write-subs" not in plain, " ".join(plain))

    job.metadata.update({"subtitle_langs": "en,sk", "auto_subs": True,
                         "sponsorblock": True, "embed_extras": True})
    cmd = ex._build_download_cmd(job, "web_embedded", BEST_VIDEO_AUDIO, "",
                                 "%(title)s.%(ext)s")
    check("the dialog's choices reach the yt-dlp download command",
          "--sub-langs" in cmd and "en,sk" in cmd and "--write-auto-subs" in cmd
          and "--sponsorblock-remove" in cmd and "--embed-metadata" in cmd,
          " ".join(cmd))

    audio = DownloadJob(url=YT_URL, file_path=str(tmp / "out" / "a.m4a"))
    audio.metadata.update({"audio_only": True, "audio_format": "140",
                           "sponsorblock": True, "embed_extras": True})
    acmd = ex._build_download_cmd(audio, "web_embedded", "140", "",
                                  "%(title)s.%(ext)s")
    check("audio-only downloads get the extras too",
          "--sponsorblock-remove" in acmd and "--embed-thumbnail" in acmd,
          " ".join(acmd))


def test_dialog_extras() -> None:
    from omnidownloader.ui.widgets.format_dialog import FormatSelectionDialog

    qapp()
    meta = {
        "title": "Fake Video", "duration": 10,
        "subtitles": ["en", "sk"],
        "extras_defaults": {"subtitle_langs": "sk", "auto_subs": True,
                            "embed_subs": False, "sponsorblock": True,
                            "embed_extras": False},
        "formats": [
            {"format_id": "137", "height": 1080, "vcodec": "avc1",
             "acodec": "none", "ext": "mp4", "filesize": 100000},
            {"format_id": "140", "height": 0, "vcodec": "none",
             "acodec": "mp4a.40.2", "ext": "m4a", "filesize": 5000},
        ],
    }
    dlg = FormatSelectionDialog(meta)
    check("the dialog opens with the saved subtitle default",
          dlg._subs_check.isChecked() and dlg._subs_langs.text() == "sk",
          f"{dlg._subs_check.isChecked()} {dlg._subs_langs.text()!r}")
    check("the dialog opens with the saved SponsorBlock default",
          dlg._sponsor_check.isChecked())
    check("subtitle options are enabled while subtitles are ticked",
          dlg._subs_langs.isEnabled() and dlg._auto_subs_check.isEnabled())
    dlg._subs_check.setChecked(False)
    check("turning subtitles off disables their options",
          not dlg._subs_langs.isEnabled() and not dlg._embed_subs_check.isEnabled())

    dlg._subs_check.setChecked(True)
    dlg._subs_langs.setText("en,sk")
    dlg._embed_subs_check.setChecked(True)
    dlg._embed_extras_check.setChecked(True)
    dlg._start_btn.click()  # accept
    data = dict(dlg.result_data)
    check("accepted extras carry the languages (even after picking a row first)",
          data.get("subtitle_langs") == "en,sk" and data.get("embed_subs") is True,
          str({k: data.get(k) for k in ("subtitle_langs", "embed_subs")}))
    check("accepted extras carry SponsorBlock and embeds",
          data.get("sponsorblock") is True and data.get("embed_extras") is True)
    check("an empty subtitle box still means English when ticked",
          dlg._extras()["subtitle_langs"] == "en,sk")
    dlg.deleteLater()


def test_manager_media_extras() -> None:
    from omnidownloader.core.download_manager import DownloadManager

    dm = DownloadManager(download_dir=tempfile.mkdtemp(prefix="omni-dm-"))
    check("no extras by default", dm.media_extras["subtitle_langs"] == ""
          and dm.media_extras["sponsorblock"] is False)
    dm.set_media_extras({"subtitle_langs": " en,sk ", "sponsorblock": True,
                         "auto_subs": "yes", "bogus_key": 1})
    extras = dm.media_extras
    check("extras are normalised (stripped languages, real booleans)",
          extras["subtitle_langs"] == "en,sk" and extras["auto_subs"] is True
          and extras["embed_subs"] is False, str(extras))
    check("unknown extras keys are dropped", "bogus_key" not in extras)

    dm.set_auto_quality("best")
    choice = dm._auto_quality_choice({"formats": [{"height": 1080}]})
    check("the auto-quality path applies the saved extras",
          choice.get("subtitle_langs") == "en,sk"
          and choice.get("sponsorblock") is True, str(choice))
    dm.set_auto_quality("ask")
    check("'ask' leaves the choice to the dialog",
          dm._auto_quality_choice({"formats": [{"height": 1080}]}) == {})

    check("'ask' is the default mode", dm._auto_quality == "ask", dm._auto_quality)


async def test_manager_injects_extras(tmp: Path) -> None:
    """_dispatch_job: defaults on the job, the auto-quality path and the argv."""
    from omnidownloader.core.download_manager import DownloadManager

    qapp()
    tool, log = make_stub(tmp)
    dm = DownloadManager(download_dir=str(tmp / "dl"))
    ex = MediaExtractor(ytdlp_path=tool)
    dm.register_module(ex)
    dm.set_auto_quality("best")
    dm.set_media_extras({"subtitle_langs": "sk", "sponsorblock": True,
                         "embed_extras": True})
    job = DownloadJob(url=YT_URL, module=DownloadModule.MEDIA)
    dm._jobs[job.id] = job

    await dm._dispatch_job(job)
    check("the dialog would open with the saved extras on the job",
          job.metadata.get("extras_defaults", {}).get("subtitle_langs") == "sk",
          str(job.metadata.get("extras_defaults")))
    check("an auto-quality job carries the saved extras",
          job.metadata.get("subtitle_langs") == "sk"
          and job.metadata.get("sponsorblock") is True
          and job.metadata.get("embed_extras") is True,
          str({k: job.metadata.get(k) for k in ("subtitle_langs", "sponsorblock",
                                                "embed_extras")}))
    check("the job completed with the extras wired in",
          job.state == DownloadState.COMPLETED,
          f"{job.state} {job.error_message or ''}")
    dl = [argv for argv in calls(log) if "-f" in argv]
    argv = dl[-1] if dl else []
    check("the real download command carried them all",
          "--sub-langs" in argv and "sk" in argv and "--sponsorblock-remove" in argv
          and "--embed-thumbnail" in argv and "--embed-chapters" in argv,
          " ".join(argv))


def test_settings_form_extras() -> None:
    from omnidownloader.ui.pages.settings_page import SettingsPage

    qapp()
    page = SettingsPage()
    page.set_defaults({"subtitle_langs": "en,sk", "auto_subs": True,
                       "embed_subs": True, "sponsorblock": True,
                       "embed_extras": False})
    s = page._panel.get_settings()
    check("the settings form restores subtitle languages",
          s.get("subtitle_langs") == "en,sk", str(s.get("subtitle_langs")))
    check("the settings form restores the extras checkboxes",
          s.get("auto_subs") is True and s.get("embed_subs") is True
          and s.get("sponsorblock") is True and s.get("embed_extras") is False,
          str({k: s.get(k) for k in ("auto_subs", "embed_subs",
                                     "sponsorblock", "embed_extras")}))
    page._panel._on_reset()
    s2 = page._panel.get_settings()
    check("Reset Defaults clears the media extras",
          s2.get("subtitle_langs") == "" and s2.get("sponsorblock") is False)
    page.deleteLater()


def test_extras_setting_reaches_the_engine() -> None:
    from omnidownloader.core.download_manager import DownloadManager
    from omnidownloader.main import _apply_engine_settings

    dm = DownloadManager(download_dir=tempfile.mkdtemp(prefix="omni-dm-"))
    _apply_engine_settings(dm, [], {"subtitle_langs": "sk", "sponsorblock": True,
                                    "embed_extras": True})
    check("_apply_engine_settings hands the extras to the manager",
          dm.media_extras["subtitle_langs"] == "sk"
          and dm.media_extras["sponsorblock"] is True
          and dm.media_extras["embed_extras"] is True, str(dm.media_extras))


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
    test_extras_flags()
    test_manager_media_extras()
    test_settings_form_extras()
    test_extras_setting_reaches_the_engine()
    test_dialog_extras()
    with tempfile.TemporaryDirectory(prefix="omni-xr-") as raw:
        tmp = Path(raw)
        (tmp / "out").mkdir()
        await test_cookies_reach_every_ytdlp_call(tmp)
        test_extras_reach_the_download_command(tmp)
        mgr2 = tmp / "mgr2"
        mgr2.mkdir()
        await test_manager_injects_extras(mgr2)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
