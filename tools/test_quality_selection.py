#!/usr/bin/env python3
"""Quality selection must survive yt-dlp's silent format fallbacks.

Regression guarded here: picking "FullHD" in the dialog downloaded 640x360.

Three faults combined:

1. Every video row's selector ended in a bare ``/best``.  yt-dlp satisfies an
   unavailable format id with whatever ``/best`` matches — format 18, 640x360 —
   and **exits 0**, so nothing looked wrong.
2. The app trusted the exit code, so it never retried the player client that
   actually had the HD ladder.  (Live example: metadata came from a client with
   the full 1080p ladder, the download was served by one that could only offer
   format 18.)
3. Verifying in the download folder read the *previous* 360p file: yt-dlp
   answers an existing output file with "has already been downloaded" and exit
   0 without writing anything, so re-downloading the same title never produced
   a new file and the old 640x360 copy stayed.  Attempts now download into a
   private scratch directory and are moved into place only after they verify.

The fix is verified here with a stub yt-dlp that models both clients offline:
a full-ladder client and one that only has 360p, including the silent
``/best`` fallback behaviour.

Usage: QT_QPA_PLATFORM=offscreen .venv/bin/python tools/test_quality_selection.py
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from omnidownloader.core import platform_utils  # noqa: E402
from omnidownloader.core.models import DownloadJob, DownloadState  # noqa: E402
from omnidownloader.modules.media_extractor import (  # noqa: E402
    BEST_AUDIO_ONLY, BEST_VIDEO_AUDIO, MediaExtractor,
    _height_selector, _parse_chosen_formats, _selector_ids,
)

URL = "https://www.youtube.com/watch?v=fake0000000"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


# ── stub yt-dlp ────────────────────────────────────────────────────
#: A miniature yt-dlp: one client exposes 1080p/720p/360p + audio, every other
#: client only has the 360p muxed stream.  ``OMNI_FAKE_ALL_LOW=1`` makes *every*
#: client 360p-only, to test the "nobody has 1080p" path.  Crucially it honours
#: ``/`` fallbacks like the real thing: an unavailable id silently becomes the
#: best single stream, exit code 0.
STUB = r'''
import json, os, re, subprocess, sys
from pathlib import Path

FULL = [("137", 1080, False), ("136", 720, False), ("18", 360, True), ("140", 0, False)]
LOW = [("18", 360, True)]


def ladder_for(client):
    if os.environ.get("OMNI_FAKE_ALL_LOW") == "1":
        return LOW
    return FULL if client == "web_embedded" else LOW


def parse_args(argv):
    client, sel, out_tpl, dump = "web_embedded", "", "", False
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--extractor-args" and i + 1 < len(argv):
            m = re.search(r"player_client=([^\"']+)", argv[i + 1])
            if m:
                client = m.group(1)
            i += 2
            continue
        if arg in ("-f", "--format") and i + 1 < len(argv):
            sel = argv[i + 1]
            i += 2
            continue
        if arg in ("-o", "--output") and i + 1 < len(argv):
            out_tpl = argv[i + 1]
            i += 2
            continue
        if arg.startswith("--dump"):
            dump = True
        i += 1
    return client, sel, out_tpl, dump


def pick(part, ladder):
    """Format ids satisfying one selector component ([] = unavailable)."""
    match = re.fullmatch(r"([a-z*]+)(?:\[([^\]]+)\])?", part)
    if not match:
        return [part] if any(f[0] == part for f in ladder) else []
    kind, cond = match.group(1), match.group(2)
    height = None
    if cond:
        hm = re.fullmatch(r"height=(\d+)", cond)
        if not hm:
            return []
        height = int(hm.group(1))
    if kind in ("ba", "bestaudio"):
        cands = [f for f in ladder if f[1] == 0]
    elif kind == "b":
        cands = [f for f in ladder if f[1] > 0 and f[2]]
    elif kind in ("best",):
        cands = [f for f in ladder if f[1] > 0]
    else:
        cands = [f for f in ladder if f[1] > 0]
    if height is not None:
        cands = [f for f in cands if f[1] == height]
    if not cands:
        return []
    return [max(cands, key=lambda f: f[1])[0]]


def choose(selector, ladder):
    for term in selector.split("/"):
        ids = []
        for part in term.split("+"):
            got = pick(part.strip(), ladder)
            if not got:
                ids = []
                break
            ids.extend(got)
        if ids:
            return ids
    return []


def write_video(path, height):
    width = max(2, height * 16 // 9)
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", f"testsrc=size={width}x{height}:rate=5:duration=1",
         "-c:v", "mpeg4", "-pix_fmt", "yuv420p", str(path)],
        check=True)


def main():
    client, sel, out_tpl, dump = parse_args(sys.argv[1:])
    ladder = ladder_for(client)

    if dump:
        formats = []
        for fid, height, muxed in ladder:
            if height:
                formats.append({
                    "format_id": fid, "ext": "mp4", "protocol": "https",
                    "filesize": 20_000_000, "fps": 30,
                    "vcodec": "avc1.42001E" if muxed else "avc1.640028",
                    "acodec": "mp4a.40.2" if muxed else "none",
                    "height": height, "width": height * 16 // 9,
                })
            else:
                formats.append({
                    "format_id": fid, "ext": "m4a", "protocol": "https",
                    "filesize": 1_000_000, "vcodec": "none",
                    "acodec": "mp4a.40.2", "abr": 128, "asr": 44100,
                    "resolution": "audio only",
                })
        print(json.dumps({"_type": "video", "id": "fake", "title": "Fake Video",
                          "duration": 60, "formats": formats}))
        return 0

    ids = choose(sel, ladder)
    if not ids:
        sys.stderr.write("ERROR: [youtube] fake: Requested format is not available."
                         " Use --list-formats for a list of available formats\n")
        return 1
    height = max([h for fid, h, _muxed in ladder if fid in ids] + [0])
    name = Path(out_tpl.replace("%(title)s", "Fake Video").replace("%(ext)s", "mp4"))
    print(f"[info] fake: Downloading {len(ids)} format(s): {'+'.join(ids)}")
    print("[download] 100.0% of   1.00MiB at    1.00MiB/s ETA 00:00")
    sys.stdout.flush()
    write_video(name, height or 360)
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def make_tool(tmp: Path) -> str:
    """Write the stub plus an executable launcher; return the launcher path."""
    stub = tmp / "fake_ytdlp.py"
    stub.write_text(STUB, encoding="utf-8")
    launcher = tmp / "yt-dlp"
    launcher.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{stub}" "$@"\n', encoding="utf-8")
    launcher.chmod(0o755)
    return str(launcher)


def write_test_video(path: Path, height: int) -> None:
    """Write a one-second clip at *height* (the stub's own file generator)."""
    width = max(2, height * 16 // 9)
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", f"testsrc=size={width}x{height}:rate=5:duration=1",
         "-c:v", "mpeg4", "-pix_fmt", "yuv420p", str(path)],
        check=True)


def probe_height(path: str) -> int:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=height", "-of", "csv=p=0", path],
        capture_output=True, text=True,
    )
    try:
        return int(out.stdout.strip().splitlines()[0])
    except (ValueError, IndexError):
        return 0


# ── checks ─────────────────────────────────────────────────────────
def test_helpers() -> None:
    check("the retry selector keeps the height on both fallbacks",
          _height_selector(1080) == "bv*[height=1080]+ba/b[height=1080]",
          _height_selector(1080))
    check("yt-dlp's chosen formats are parsed out of the log line",
          _parse_chosen_formats("[info] abc: Downloading 2 format(s): 137+140")
          == ["137", "140"],
          str(_parse_chosen_formats("[info] abc: Downloading 2 format(s): 137+140")))
    check("a progress line yields no chosen formats",
          _parse_chosen_formats("[download]  45.2% of 10.00MiB at 1.00MiB/s") == [])
    check("literal ids are read from a selector's first term",
          _selector_ids("137+140/b[height=1080]") == ["137", "140"])
    check("expression-only selectors carry no id",
          _selector_ids("bv*[height=1080]+ba/b[height=1080]") == ["ba"])

    check("an audio retry stays audio-only",
          MediaExtractor._attempt_selector("140/best", 0, 1, 1, True) == BEST_AUDIO_ONLY,
          MediaExtractor._attempt_selector("140/best", 0, 1, 1, True))
    check("the first video attempt uses the dialog's exact selector",
          MediaExtractor._attempt_selector("137+ba", 1080, 0, 0, False) == "137+ba")
    check("a video retry keeps the requested height, not 'any quality'",
          MediaExtractor._attempt_selector("137+ba", 1080, 1, 0, False)
          == _height_selector(1080),
          MediaExtractor._attempt_selector("137+ba", 1080, 1, 0, False))
    check("without a promised height the old universal selector is kept",
          MediaExtractor._attempt_selector("", 0, 1, 0, False) == BEST_VIDEO_AUDIO)


def test_mismatch_detection(tmp: Path, tool: str) -> None:
    """The exact failure: a /best fallback that pretends to be a success."""
    out = tmp / "mismatch"
    out.mkdir(parents=True, exist_ok=True)
    # yt-dlp with the *old* selector: 1080p asked for, format 18 delivered.
    proc = subprocess.run(
        [tool, "-f", "137+bestaudio/best", "-o", str(out / "%(title)s.%(ext)s"),
         "--extractor-args", "youtube:player_client=tv_simply", URL],
        capture_output=True, text=True,
    )
    produced = sorted(out.glob("*.mp4"))
    height = probe_height(str(produced[0])) if produced else 0
    check("the stub reproduces the silent downgrade (exit 0, 360p)",
          proc.returncode == 0 and height == 360 and "format(s): 18" in proc.stdout,
          f"rc={proc.returncode} height={height} 1s {proc.stdout.strip().splitlines()[0]}")

    ex = MediaExtractor(ytdlp_path=tool)
    check("a known height is probed from the file",
          ex._probe_height(str(produced[0])) == 360, str(ex._probe_height(str(produced[0]))))
    problem = ex._quality_mismatch(str(produced[0]), ["18"], "137+bestaudio/best", 1080)
    check("a 360p file never passes for a 1080p request",
          "360" in problem and "1080" in problem, problem)
    check("the same file is fine when 360p was what was asked for",
          ex._quality_mismatch(str(produced[0]), ["18"], "18/b[height=360]", 360) == "")
    check("no promised height means no rejection",
          ex._quality_mismatch(str(produced[0]), ["18"], "bv*+ba/b", 0) == "")

    # The id fallback must catch a downgrade when ffprobe is unavailable.
    check("without ffprobe the logged format ids are used instead",
          "instead" in ex._quality_mismatch("", ["18"], "137+bestaudio/best", 1080))
    check("unreadable output is not a downgrade (no false alarm)",
          ex._quality_mismatch("", ["18"], "bv*+ba/b", 1080) == "")

    # Publishing is what puts a verified download into the download folder —
    # and it replaces an older copy of the same title, because re-downloading a
    # video at another quality is the normal case.
    out = tmp / "publish"
    out.mkdir()
    old_copy = out / "Fake Video.mp4"
    old_copy.write_bytes(b"old")
    scratch = tmp / "scratch"
    scratch.mkdir()
    fresh = scratch / "Fake Video.mp4"
    fresh.write_bytes(b"new")
    published, moved = MediaExtractor._publish_result(str(fresh), out)
    check("a verified download is moved next to the old copy",
          moved and Path(published) == old_copy and old_copy.read_bytes() == b"new",
          f"moved={moved} path={published}")
    check("the scratch copy is gone after publishing", not fresh.exists())


async def test_dialog_selection_downloads_the_requested_height(tmp: Path, tool: str) -> None:
    """Dialog → job metadata → real download, with the ladder's client lost."""
    from PyQt6.QtWidgets import QApplication
    from omnidownloader.ui.widgets.format_dialog import FormatSelectionDialog

    app = QApplication.instance() or QApplication(sys.argv)
    assert app is not None

    ex = MediaExtractor(ytdlp_path=tool)
    meta = await ex.extract_metadata(URL)
    heights = sorted({f["height"] for f in meta["formats"] if f["height"]})
    check("metadata exposes the HD ladder", 1080 in heights and 360 in heights, str(heights))

    dlg = FormatSelectionDialog(meta)
    labels = [dlg._video_list.itemWidget(dlg._video_list.item(i))
              for i in range(dlg._video_list.count())]
    ids = [getattr(w, "_emit_id", "") for w in labels if w is not None]
    check("no video row falls back to a bare /best",
          all(not fid.endswith("/best") for fid in ids), ", ".join(ids))

    row_1080 = next((fid for fid in ids if "b[height=1080]" in fid and not fid.startswith("bv*")), "")
    check("the 1080p row pins its fallback to 1080p", bool(row_1080), ", ".join(ids))
    dlg._select_format(row_1080)
    data = dict(dlg.result_data)
    check("the selection tells the module which height it promised",
          data.get("expected_height") == 1080, str(data.get("expected_height")))

    out = tmp / "dl_1080"
    job = DownloadJob(url=URL, file_path=str(out / "video.mp4"))
    job.metadata.update(data)
    # The client that listed the HD ladder is not the one serving the download.
    ex._yt_client = "tv_simply"
    await ex.start_download(job)
    path = job.file_path or ""
    got = probe_height(path) if path and Path(path).exists() else 0
    check("picking 1080p downloads 1080p, not 640x360",
          got == 1080, f"{got}p from {Path(path).name if path else 'nothing'}")
    check("the client that actually has the ladder is remembered",
          ex._yt_client == "web_embedded", repr(ex._yt_client))
    check("a correct download carries no apology note",
          "quality_note" not in job.metadata, str(job.metadata.get("quality_note")))

    # The default "Best quality (Np)" row promises the same height.
    out_best = tmp / "dl_best"
    dlg._select_format("bv*+ba/b")
    job_best = DownloadJob(url=URL, file_path=str(out_best / "video.mp4"))
    job_best.metadata.update(dict(dlg.result_data))
    ex2 = MediaExtractor(ytdlp_path=tool)
    ex2._yt_client = "tv_simply"
    await ex2.start_download(job_best)
    best_path = job_best.file_path or ""
    best_got = probe_height(best_path) if best_path and Path(best_path).exists() else 0
    check("the Best row delivers the height it advertises",
          best_got == 1080, f"{best_got}p")


async def test_stale_file_is_not_mistaken_for_the_download(tmp: Path, tool: str) -> None:
    """The exact complaint: re-downloading kept the old 640x360 file.

    yt-dlp answers an existing output file with "has already been downloaded"
    and exit code 0 *without writing anything*.  Verifying in the download
    folder therefore read the old 360p copy and rejected a correct attempt, so
    the user was left with 640x360 (and the log blamed the player client).
    """
    out = tmp / "stale"
    out.mkdir(parents=True, exist_ok=True)
    stale = out / "Fake Video.mp4"
    write_test_video(stale, 360)          # an earlier run left a 360p copy

    job = DownloadJob(url=URL, file_path=str(out / "video.mp4"))
    job.metadata.update({
        "format": "137+bestaudio/b[height=1080]",
        "expected_height": 1080,
        "audio_only": False,
    })
    ex = MediaExtractor(ytdlp_path=tool)
    ex._yt_client = "tv_simply"           # the client that only has 360p
    await ex.start_download(job)

    final = job.file_path or ""
    got = probe_height(final) if final and Path(final).exists() else 0
    check("a stale 360p file is replaced by the 1080p download",
          got == 1080, f"{got}p at {Path(final).name if final else 'nothing'}")
    check("the old 360p copy is gone", probe_height(str(stale)) == 1080,
          f"{probe_height(str(stale))}p")
    leftovers = [p.name for p in out.glob(".omnidl-attempt-*")]
    check("no attempt scratch dirs are left behind", not leftovers, str(leftovers))


async def test_nobody_has_the_height(tmp: Path, tool: str) -> None:
    """When no client can serve 1080p the app says so instead of hiding it."""
    os.environ["OMNI_FAKE_ALL_LOW"] = "1"
    try:
        out = tmp / "all_low"
        job = DownloadJob(url=URL, file_path=str(out / "video.mp4"))
        job.metadata.update({
            "format": "137+bestaudio/b[height=1080]",
            "expected_height": 1080,
            "audio_only": False,
        })
        ex = MediaExtractor(ytdlp_path=tool)
        ex._yt_client = "tv_simply"
        await ex.start_download(job)
    finally:
        os.environ.pop("OMNI_FAKE_ALL_LOW", None)

    path = job.file_path or ""
    got = probe_height(path) if path and Path(path).exists() else 0
    note = str(job.metadata.get("quality_note") or "")
    check("the best-available fallback still produces a file",
          job.state != DownloadState.FAILED and got == 360, f"state={job.state} {got}p")
    check("the job records that 1080p was unavailable",
          "1080p unavailable" in note and "360" in note, note)
    check("the quality label no longer claims the requested height",
          "asked 1080p" in str(job.metadata.get("quality_label") or ""),
          str(job.metadata.get("quality_label")))
    check("no stale 'downloading' note is left behind",
          "status_note" not in job.metadata, str(job.metadata.get("status_note")))


async def main() -> int:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("SKIP: ffmpeg/ffprobe are required for this harness")
        return 0
    if platform_utils.is_windows():
        print("SKIP: the stub yt-dlp launcher is a POSIX shell script")
        return 0

    tmp = Path(tempfile.mkdtemp(prefix="omni-quality-"))
    try:
        tool = make_tool(tmp)
        test_helpers()
        test_mismatch_detection(tmp, tool)
        await test_dialog_selection_downloads_the_requested_height(tmp, tool)
        await test_stale_file_is_not_mistaken_for_the_download(tmp, tool)
        await test_nobody_has_the_height(tmp, tool)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    failures = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failures)}/{len(RESULTS)} checks passed")
    if failures:
        print("FAILED: " + ", ".join(failures))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
