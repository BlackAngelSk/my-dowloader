#!/usr/bin/env python3
"""YouTube downloads must name the real reason they fail, and fail fast.

Regression guarded here: a Windows install with a perfectly good yt-dlp could
not download anything from YouTube.  The log said

    yt-dlp metadata failed with player_client=web_embedded (ERROR: … Requested
    format is not available …)
    … RuntimeError: yt-dlp failed: ERROR: … This video is DRM protected
    … All 13 player clients failed … (also tried 12 more player clients)

Three separate faults:

1. Since yt-dlp's EJS change, YouTube's "n" challenge is solved in JavaScript.
   With no runtime installed *every* format is dropped ("n challenge solving
   failed") and every client answers "Requested format is not available".  The
   app never installed one, so a fresh install could not download YouTube at
   all — while its yt-dlp was fine.
2. ``--no-warnings`` threw away the warning that names the cause, leaving the
   generic per-client error.
3. The client chain (and, after a metadata failure, the whole download chain
   again) was walked anyway: 13 attempts, 40 s, and a final message blaming the
   first client instead of the machine.

Verified here with a stub yt-dlp that reproduces the exact stderr from that
machine, counting how many clients the app asks.

Usage: QT_QPA_PLATFORM=offscreen .venv/bin/python tools/test_js_runtime.py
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

from omnidownloader.core.models import DownloadJob, DownloadModule, DownloadState  # noqa: E402
from omnidownloader.modules.media_extractor import (  # noqa: E402
    BEST_VIDEO_AUDIO, MediaExtractor, _js_runtime_spec,
)

YT_URL = "https://www.youtube.com/watch?v=HrG1F4080qY"
RESULTS: list[tuple[str, bool, str]] = []

#: yt-dlp's own stderr on a machine with no JavaScript runtime.
NO_JS_STDERR = (
    "WARNING: [youtube] HrG1F4080qY: n challenge solving failed: Some (or all) "
    "formats may be missing. Ensure you have a supported JavaScript runtime and "
    "challenge solver script distribution installed.\n"
    "WARNING: [youtube] HrG1F4080qY: Some web_embedded client https formats have "
    "been skipped as they are missing a URL.\n"
    "ERROR: [youtube] HrG1F4080qY: Requested format is not available. Use "
    "--list-formats for a list of available formats\n"
)
FORMAT_ERR = (
    "ERROR: [youtube] HrG1F4080qY: Requested format is not available. Use "
    "--list-formats for a list of available formats\n"
)
DRM_ERR = "ERROR: [youtube] HrG1F4080qY: This video is DRM protected\n"

#: A miniature yt-dlp.  ``OMNI_FAKE_MODE`` picks what YouTube "answers":
#:   nojs — no JavaScript runtime: every client fails, the first with the
#:          challenge warnings (the real cause);
#:   drm  — the first client has no formats, every later one is DRM-only;
#:   ok   — a healthy 1080p ladder.
#: Every invocation appends its argv to ``OMNI_FAKE_LOG`` so the test can count
#: how many player clients the app actually asked.
STUB = r'''
import json, os, sys
from pathlib import Path

argv = sys.argv[1:]
log = Path(os.environ.get("OMNI_FAKE_LOG", ""))
if log.name:
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(argv) + "\n")

mode = os.environ.get("OMNI_FAKE_MODE", "drm")
client = "web_embedded"
for i, arg in enumerate(argv):
    if arg == "--extractor-args" and i + 1 < len(argv):
        client = argv[i + 1].split("player_client=")[-1]

dump = any(a.startswith("--dump") for a in argv)
download = "-f" in argv

NO_JS = (
    "WARNING: [youtube] x: n challenge solving failed: Some (or all) formats may be "
    "missing. Ensure you have a supported JavaScript runtime and challenge solver "
    "script distribution installed.\n"
    "ERROR: [youtube] x: Requested format is not available. Use --list-formats for a "
    "list of available formats\n"
)
FORMAT = "ERROR: [youtube] x: Requested format is not available. Use --list-formats\n"
DRM = "ERROR: [youtube] x: This video is DRM protected\n"

if mode == "nojs":
    sys.stderr.write(NO_JS)
    sys.exit(1)
if mode == "drm":
    sys.stderr.write(FORMAT if client == "web_embedded" else DRM)
    sys.exit(1)
if mode == "drm_noisy":
    # The same DRM answer, but behind 700+ characters of WARNING lines — what
    # YouTube's stderr looks like now that --no-warnings is gone.  A 500-char
    # cut used to slice off the ERROR line and the verdict with it.
    noise = "".join(
        f"WARNING: [youtube] x: harmless deprecation notice {i} " + "-" * 60 + "\n"
        for i in range(6))
    sys.stderr.write(noise + DRM)
    sys.exit(1)

FORMATS = [
    {"format_id": "137", "height": 1080, "vcodec": "avc1", "acodec": "none",
     "ext": "mp4", "url": "https://example.invalid/v"},
    {"format_id": "299", "height": 1080, "vcodec": "avc1", "acodec": "none",
     "ext": "mp4", "url": "https://example.invalid/v"},
    {"format_id": "140", "height": 0, "vcodec": "none", "acodec": "mp4a.40.2",
     "ext": "m4a", "url": "https://example.invalid/a", "abr": 129},
    {"format_id": "251", "height": 0, "vcodec": "none", "acodec": "opus",
     "ext": "webm", "url": "https://example.invalid/a2", "abr": 130},
]
if dump:
    print(json.dumps({
        "id": "HrG1F4080qY", "title": "Fake Video", "formats": FORMATS,
        "duration": 10, "uploader": "x", "thumbnail": "",
    }))
    sys.exit(0)

if download:
    out = ""
    for i, arg in enumerate(argv):
        if arg in ("-o", "--output") and i + 1 < len(argv):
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


def make_stub(tmp: Path, mode: str) -> tuple[str, Path]:
    """Write the stub yt-dlp; returns (binary path, argv log path)."""
    path = tmp / "yt-dlp-stub"
    path.write_text(f"#!{sys.executable}\n" + STUB.lstrip("\n"), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    log = tmp / f"argv-{mode}.log"
    log.write_text("", encoding="utf-8")
    return str(path), log


def calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines() if line.strip()]


# ── pure checks ────────────────────────────────────────────────────

def test_runtime_args() -> None:
    check("a managed runtime is passed as RUNTIME:BINARY",
          _js_runtime_spec("deno", "/home/x/.omnidownloader/deps/deno")
          == ["--js-runtimes", "deno:/home/x/.omnidownloader/deps/deno"],
          str(_js_runtime_spec("deno", "/home/x/.omnidownloader/deps/deno")))
    check("without a name the runtime defaults to deno",
          _js_runtime_spec("", "/d/deno") == ["--js-runtimes", "deno:/d/deno"])
    # yt-dlp splits the value on the FIRST colon only (arg.split(':', 1)), so a
    # Windows drive letter is not mistaken for the RUNTIME:PATH separator — the
    # reason a full binary path is safe to pass.
    win = _js_runtime_spec("deno", r"C:\Users\dead\.omnidownloader\deps\deno.exe")[1]
    win_name, _, win_path = win.partition(":")
    check("a Windows drive letter survives yt-dlp's RUNTIME:PATH split",
          win_name == "deno" and win_path == r"C:\Users\dead\.omnidownloader\deps\deno.exe",
          win)
    check("no runtime means no flag at all", _js_runtime_spec("deno", "") == [])

    ex = MediaExtractor(ytdlp_path="yt-dlp")
    check("a fresh extractor passes no runtime", ex._js_runtime_args() == [])
    ex.set_js_runtime("deno", "/deps/deno")
    check("set_js_runtime is what the command line sees",
          ex._js_runtime_args() == ["--js-runtimes", "deno:/deps/deno"])

    yt_cmd = MediaExtractor._append_youtube_args([], YT_URL, "web_embedded")
    check("a non-runtime build keeps only the client args",
          "--js-runtimes" not in yt_cmd, str(yt_cmd))
    yt_cmd = MediaExtractor._append_youtube_args(
        [], YT_URL, "web_embedded", ex._js_runtime_args())
    check("the runtime rides along with the player client",
          "--js-runtimes" in yt_cmd and "deno:/deps/deno" in yt_cmd, str(yt_cmd))
    plain = MediaExtractor._append_youtube_args(
        [], "https://example.com/video.mp4", None, ex._js_runtime_args())
    check("non-YouTube URLs get neither client nor runtime args", plain == [], str(plain))

    # The download command must not hide yt-dlp's warnings for YouTube (that is
    # where "n challenge solving failed" lives), but should stay quiet for the
    # other sites where warnings are pure noise.
    job = DownloadJob(url=YT_URL, file_path="/tmp/x/out.mp4")
    job.metadata["format"] = BEST_VIDEO_AUDIO
    ex._ffmpeg = ""
    yt_dl = ex._build_download_cmd(job, "web_embedded", BEST_VIDEO_AUDIO, "", "%(title)s.%(ext)s")
    check("a YouTube download keeps warnings and carries the runtime",
          "--no-warnings" not in yt_dl and "deno:/deps/deno" in yt_dl, " ".join(yt_dl))
    job2 = DownloadJob(url="https://example.com/v.mp4", file_path="/tmp/x/out.mp4")
    other = ex._build_download_cmd(job2, None, BEST_VIDEO_AUDIO, "", "%(title)s.%(ext)s")
    check("other sites stay quiet and runtime-free",
          "--no-warnings" in other and "--js-runtimes" not in other, " ".join(other))


def test_failure_classification() -> None:
    check("a missing JavaScript runtime is fatal",
          MediaExtractor._is_fatal_failure(NO_JS_STDERR))
    check("a DRM-only video is fatal", MediaExtractor._is_fatal_failure(DRM_ERR))
    check("a private video is fatal",
          MediaExtractor._is_fatal_failure("ERROR: Private video. Sign in if you've been granted access"))
    check("'Requested format is not available' stays retryable",
          not MediaExtractor._is_fatal_failure(FORMAT_ERR))
    check("an HTTP 403 stays retryable",
          not MediaExtractor._is_fatal_failure("ERROR: unable to download video data: HTTP Error 403"))
    check("the public alias agrees",
          MediaExtractor.is_fatal_error(DRM_ERR)
          and not MediaExtractor.is_fatal_error(FORMAT_ERR))

    explain = MediaExtractor._explain_failure(NO_JS_STDERR)
    check("the runtime cause is spelled out",
          "JavaScript runtime" in explain and "install-deps" in explain, explain)
    explain = MediaExtractor._explain_failure(DRM_ERR)
    check("the DRM cause is spelled out", "DRM" in explain, explain)
    check("an unknown failure is not invented into a sentence",
          MediaExtractor._explain_failure("ERROR: something else broke") == "")
    check("an unknown failure still carries yt-dlp's text",
          MediaExtractor._failure_message("ERROR: something else broke")
          .startswith("yt-dlp failed: ERROR: something else broke"))


# ── stub-driven checks ─────────────────────────────────────────────

async def test_metadata_fails_fast(tmp: Path) -> None:
    tool, log = make_stub(tmp, "nojs")
    os.environ["OMNI_FAKE_LOG"], os.environ["OMNI_FAKE_MODE"] = str(log), "nojs"
    ex = MediaExtractor(ytdlp_path=tool)
    ex.set_js_runtime("deno", "/deps/deno")
    try:
        await ex.extract_metadata(YT_URL)
        err = ""
    except RuntimeError as exc:
        err = str(exc)
    seen = calls(log)
    check("a missing runtime is reported as such, not as a format problem",
          "JavaScript runtime" in err, err[:120])
    check("only one player client is asked when the cause is fatal",
          len(seen) == 1, f"{len(seen)} client calls")
    check("the metadata command carried --js-runtimes",
          any("--js-runtimes" in argv and "deno:/deps/deno" in argv for argv in seen),
          json.dumps(seen[0] if seen else []))

    tool, log = make_stub(tmp, "drm")
    os.environ["OMNI_FAKE_LOG"], os.environ["OMNI_FAKE_MODE"] = str(log), "drm"
    ex = MediaExtractor(ytdlp_path=tool)
    try:
        await ex.extract_metadata(YT_URL)
        err = ""
    except RuntimeError as exc:
        err = str(exc)
    seen = calls(log)
    check("a DRM-only video says so", "DRM" in err, err[:120])
    check("the DRM chain stops at the first definitive client",
          len(seen) == 2, f"{len(seen)} client calls")

    # A healthy ladder still works with the runtime wired in.
    tool, log = make_stub(tmp, "ok")
    os.environ["OMNI_FAKE_LOG"], os.environ["OMNI_FAKE_MODE"] = str(log), "ok"
    ex = MediaExtractor(ytdlp_path=tool)
    ex.set_js_runtime("deno", "/deps/deno")
    meta = await ex.extract_metadata(YT_URL)
    heights = sorted({f["height"] for f in meta["formats"] if f["height"]})
    check("a working client still yields its ladder", 1080 in heights, str(heights))
    check("the successful metadata call used the runtime",
          all("--js-runtimes" in argv for argv in calls(log)), f"{len(calls(log))} calls")


async def test_noisy_stderr_is_still_read(tmp: Path) -> None:
    """Warnings push the real ERROR line past 500 characters."""
    tool, log = make_stub(tmp, "drm_noisy")
    os.environ["OMNI_FAKE_LOG"], os.environ["OMNI_FAKE_MODE"] = str(log), "drm_noisy"
    ex = MediaExtractor(ytdlp_path=tool)
    try:
        await ex.extract_metadata(YT_URL)
        err = ""
    except RuntimeError as exc:
        err = str(exc)
    check("a cause after hundreds of WARNING lines is still recognised",
          "DRM" in err and len(calls(log)) == 1,
          f"{len(calls(log))} client calls, {err[:80]}")

    out = tmp / "noisy"
    out.mkdir(exist_ok=True)
    job = DownloadJob(url=YT_URL, file_path=str(out / "video.mp4"))
    job.metadata.update({"format": "137+140", "expected_height": 1080})
    try:
        await ex.start_download(job)
        err = ""
    except RuntimeError as exc:
        err = str(exc)
    attempts = [argv for argv in calls(log) if "-f" in argv]
    check("a noisy download failure is classified and stopped on the spot",
          "DRM" in err and len(attempts) == 1, f"{len(attempts)} attempts, {err[:80]}")


async def test_download_fails_fast(tmp: Path) -> None:
    """The 13-attempt walk in the user's log: one attempt, then the reason."""
    tool, log = make_stub(tmp, "drm")
    os.environ["OMNI_FAKE_LOG"], os.environ["OMNI_FAKE_MODE"] = str(log), "drm"
    out = tmp / "dl"
    out.mkdir(exist_ok=True)
    ex = MediaExtractor(ytdlp_path=tool)
    job = DownloadJob(url=YT_URL, file_path=str(out / "video.mp4"))
    job.metadata.update({"format": "137+140", "expected_height": 1080})
    try:
        await ex.start_download(job)
        err = ""
    except RuntimeError as exc:
        err = str(exc)
    attempts = [argv for argv in calls(log) if "-f" in argv]
    clients = {argv[argv.index("--extractor-args") + 1] for argv in attempts
               if "--extractor-args" in argv}
    check("the download failure states the DRM cause", "DRM" in err, err[:120])
    check("the client chain stops at the first definitive answer",
          len(attempts) <= 3 and len(clients) <= 2,
          f"{len(attempts)} attempts over {len(clients)} clients")
    check("no 'also tried 12 more player clients' walk happens",
          "also tried" not in err, err[:120])
    check("the failure is not blamed on an unrelated client error",
          "Requested format is not available" not in err, err[:120])


async def test_manager_fails_the_job_without_downloading(tmp: Path) -> None:
    """download_manager used to fall through and retry the whole chain."""
    from PyQt6.QtCore import QCoreApplication

    from omnidownloader.core.download_manager import DownloadManager

    QCoreApplication.instance() or QCoreApplication(sys.argv[:1])

    tool, log = make_stub(tmp, "drm")
    os.environ["OMNI_FAKE_LOG"], os.environ["OMNI_FAKE_MODE"] = str(log), "drm"
    ex = MediaExtractor(ytdlp_path=tool)
    dm = DownloadManager(download_dir=str(tmp / "out"))
    dm.register_module(ex)
    job = DownloadJob(url=YT_URL, module=DownloadModule.MEDIA)
    dm._jobs[job.id] = job

    await dm._dispatch_job(job)
    seen = calls(log)
    check("the job is marked failed with the real cause",
          job.state == DownloadState.FAILED and "DRM" in (job.error_message or ""),
          f"state={job.state} err={(job.error_message or '')[:90]}")
    check("start_download is never reached after a fatal metadata error",
          not any("-f" in argv for argv in seen), f"{len(seen)} yt-dlp calls")
    check("the metadata chain itself stopped at two clients",
          len(seen) == 2, f"{len(seen)} calls")


async def live_checks() -> None:
    """``--live``: reproduce the failing machine and prove the fix.

    There is a deno on PATH on this dev box, so a plain run can never show the
    bug.  This mode strips PATH down to an isolated bin dir (python + ffmpeg
    only), points the app at a fresh data home, and checks that:

    * with no runtime anywhere, the failure names the JavaScript runtime and
      stops at one client;
    * ``ensure_js_runtime`` then downloads deno itself;
    * with that runtime wired in, metadata comes back with a real ladder and a
      1080p download produces a 1080p file.
    """
    import shutil

    from omnidownloader.services.dependency_manager import DependencyManager

    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        check("live: yt-dlp is available for the live check", False, "not on PATH")
        return

    with tempfile.TemporaryDirectory(prefix="omni-js-live-") as raw:
        tmp = Path(raw)
        home = tmp / "home"
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        for tool in ("python3", "ffmpeg", "ffprobe", "sh", "unzip"):
            found = shutil.which(tool)
            if found:
                (bin_dir / tool).symlink_to(found)
        old_path = os.environ.get("PATH", "")
        old_home = os.environ.get("OMNI_DOWNLOADER_HOME")
        os.environ["PATH"] = str(bin_dir)
        os.environ["OMNI_DOWNLOADER_HOME"] = str(home)
        try:
            deps = DependencyManager()
            check("live: this PATH has no JavaScript runtime",
                  deps.find_js_runtime() == ("", ""), str(deps.find_js_runtime()))

            ex = MediaExtractor(ytdlp_path=ytdlp)
            probe_url = YT_URL
            try:
                await ex.extract_metadata(probe_url)
                err = ""
            except RuntimeError as exc:
                err = str(exc)
            check("live: without a runtime the cause is named, not the symptom",
                  "JavaScript runtime" in err, err[:140])

            runtime = await deps.ensure_js_runtime()
            check("live: the installer downloads deno itself",
                  Path(runtime).is_file() and Path(runtime).stat().st_size > 1 << 20,
                  f"{runtime}")
            name, path = deps.find_js_runtime()
            check("live: the downloaded runtime is what the app will use",
                  name == "deno" and Path(path) == Path(runtime), f"{name}:{path}")

            # The real thing: the very link that failed on the Windows box.
            ex = MediaExtractor(ytdlp_path=ytdlp)
            ex.set_js_runtime(name, path)
            meta = await ex.extract_metadata(probe_url)
            heights = sorted({f["height"] for f in meta["formats"] if f["height"]})
            check("live: the failed link now yields its full ladder",
                  max(heights, default=0) >= 1080, f"{meta.get('title')!r} heights={heights}")

            # A short video, so the check stays cheap: the point is that the
            # bytes are actually fetched, not how many of them.
            short_url = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
            short_meta = await ex.extract_metadata(short_url)
            want = max((f["height"] for f in short_meta["formats"] if f["height"]), default=0)
            out = tmp / "out"
            out.mkdir()
            job = DownloadJob(url=short_url, file_path=str(out / "video.mp4"))
            job.metadata["format"] = BEST_VIDEO_AUDIO
            job.metadata["expected_height"] = want
            await ex.start_download(job)
            got = ex._probe_height(job.file_path) if job.file_path else 0
            check("live: the download really produced a file",
                  bool(job.file_path) and Path(job.file_path).is_file(),
                  f"{job.file_path} ({Path(job.file_path).stat().st_size if job.file_path and Path(job.file_path).is_file() else 0} bytes)")
            check("live: the file has the height that was asked for",
                  got == want, f"{got}p, asked {want}p")
        finally:
            os.environ["PATH"] = old_path
            if old_home is None:
                os.environ.pop("OMNI_DOWNLOADER_HOME", None)
            else:
                os.environ["OMNI_DOWNLOADER_HOME"] = old_home


async def test_runtime_discovery(tmp: Path) -> None:
    """What counts as "a usable JavaScript runtime" on either platform."""
    from omnidownloader.core import platform_utils
    from omnidownloader.services.dependency_manager import DependencyManager

    deps = DependencyManager(deps_dir=str(tmp / "deps"))

    # The installer must fetch the asset for *this* platform and CPU.
    real_system, real_arch = deps._system, platform_utils.arch
    try:
        for system, arch, expected in (
            ("Windows", "x86_64", "deno-x86_64-pc-windows-msvc.zip"),
            ("Windows", "arm64", "deno-aarch64-pc-windows-msvc.zip"),
            ("Linux", "x86_64", "deno-x86_64-unknown-linux-gnu.zip"),
            ("Linux", "arm64", "deno-aarch64-unknown-linux-gnu.zip"),
            ("Darwin", "arm64", "deno-aarch64-apple-darwin.zip"),
        ):
            deps._system = system
            platform_utils.arch = lambda a=arch: a
            url = deps._deno_url()
            check(f"the {system} {arch} installer fetches {expected}",
                  url.endswith("/" + expected), url)
        platform_utils.arch = lambda: "x86"
        check("32-bit builds get no wrong-architecture deno",
              deps._deno_url() == "", deps._deno_url())
        from omnidownloader.services import dependency_manager as dep_mod

        real_which = dep_mod.shutil.which
        dep_mod.shutil.which = lambda _name: None  # pretend nothing is on PATH
        try:
            try:
                await deps.ensure_js_runtime()
                msg = ""
            except OSError as exc:
                msg = str(exc)
        finally:
            dep_mod.shutil.which = real_which
        check("an unsupported CPU gets an explanation, not a download",
              "deno" in msg and "x86" in msg, msg[:120])
    finally:
        deps._system, platform_utils.arch = real_system, real_arch

    # Versions: yt-dlp refuses old runtimes, so the app must not hand it one.
    def runtime(name: str, version_line: str) -> str:
        path = tmp / "deps" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\necho '{version_line}'\n" + "#" * 2000 + "\n")
        path.chmod(0o755)
        return str(path)

    old_node = runtime("fake-old-node", "v20.11.0")
    check("a Node 20 is rejected — yt-dlp needs 22+",
          not deps._runtime_ok("node", old_node), old_node)
    new_node = runtime("fake-new-node", "v22.11.0")
    check("a Node 22 is accepted", deps._runtime_ok("node", new_node))
    check("versions are read from the right place",
          deps._runtime_version(new_node) == (22, 11, 0),
          str(deps._runtime_version(new_node)))

    # A stale deno in deps/ must not shadow the download of a newer one.
    deno = tmp / "deps" / deps._binary_name("deno")
    deno.write_text("#!/bin/sh\necho 'deno 2.1.0'\n" + "#" * 2000 + "\n")
    deno.chmod(0o755)
    check("a managed deno below 2.3 is not used",
          not deps._runtime_ok("deno", str(deno)), str(deno))
    deno.unlink()
    fresh = runtime(deps._binary_name("deno"), "deno 2.9.10 (stable, release)")
    name, path = deps.find_js_runtime()
    check("a current managed deno is preferred over anything else",
          name == "deno" and Path(path) == Path(fresh), f"{name}:{path}")
    check("the version is parsed from deno's own banner",
          deps._runtime_version(fresh) == (2, 9, 10),
          str(deps._runtime_version(fresh)))


async def main() -> int:
    test_runtime_args()
    test_failure_classification()
    with tempfile.TemporaryDirectory(prefix="omni-js-") as raw:
        tmp = Path(raw)
        await test_metadata_fails_fast(tmp)
        await test_download_fails_fast(tmp)
        noisy = tmp / "noisy_tmp"
        noisy.mkdir()
        await test_noisy_stderr_is_still_read(noisy)
        mgr = tmp / "mgr"
        mgr.mkdir()
        await test_manager_fails_the_job_without_downloading(mgr)
        disc = tmp / "disc"
        disc.mkdir()
        await test_runtime_discovery(disc)
    if "--live" in sys.argv:
        await live_checks()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
