"""Media Extractor — yt-dlp + ffmpeg wrapper module."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from omnidownloader.core import platform_utils
from omnidownloader.core.base_module import BaseDownloaderModule
from omnidownloader.core.models import DownloadJob, DownloadState
from omnidownloader.core.disk_utils import ensure_directory, verify_checksum
from omnidownloader.services.dependency_manager import DependencyManager

logger = logging.getLogger(__name__)

MEDIA_DOMAINS = {
    "youtube.com", "youtu.be", "m.youtube.com",
    "twitter.com", "x.com", "nitter.net",
    "tiktok.com", "vm.tiktok.com",
    "instagram.com",
    "facebook.com", "fb.watch", "fb.com",
    "reddit.com", "v.redd.it",
    "twitch.tv", "clips.twitch.tv", "vimeo.com", "dailymotion.com",
    "bilibili.com", "soundcloud.com", "bandcamp.com",
    "rutube.ru", "www.rutube.ru",
    # Popular platforms
    "kick.com",
    "ok.ru",
    "dzen.ru",
    "nicovideo.jp", "nico.ms",
    "odysee.com", "odys.ly",
    "archive.org",
}

# ── Universal best-quality format strings ──────────────────────
# These let yt-dlp pick the absolute best adaptive streams and merge
# them with ffmpeg, regardless of container format.
#
# ``bv*+ba/b`` — prefer adaptive video-only + audio-only streams (merged
# with ffmpeg), falling back to a single muxed stream if nothing better
# is available.  ``bv*`` (bestvideo*) is more robust than the older
# ``bestvideo`` against YouTube's ever-changing format-ID schemes.
BEST_VIDEO_AUDIO = "bv*+ba/b"
#: ``ba/b`` rather than ``bestaudio/best``: clients that advertise no
#: audio-only streams (tv/web_safari, mweb, tv_simply, android…) fail with
#: "Requested format is not available" for ``bestaudio``, while ``ba/b`` falls
#: back to a muxed stream and ``-x`` extracts its audio.  Verified by running
#: both selectors against every client in the matrix below.
BEST_AUDIO_ONLY = "ba/b"

# ── YouTube-specific client configuration ──────────────────────
# YouTube gates its high-res adaptive streams behind a "player client".
# Do NOT use ``android_vr`` here: it advertises the full 2160p AV1
# ladder, but every one of those streams is SABR / PO-token protected
# and the actual media request comes back 403, which surfaces to the
# user as:
#     yt-dlp failed: ERROR: unable to download video data: HTTP Error 403
# ``web_embedded`` is verified to both expose the full 144p–2160p
# ladder (h264 / vp9 / av1) *and* actually serve the data, so it leads
# the candidate list.  The rest are download-verified fallbacks for
# videos where ``web_embedded`` is unavailable ("page needs to be
# reloaded", "requested format is not available", …).
YOUTUBE_DOMAINS = {"youtube.com", "youtu.be", "m.youtube.com"}

_YOUTUBE_CLIENT_CANDIDATES: tuple[str, ...] = (
    "web_embedded",
    "tv,web_safari",
    "web_safari",
    "web",
    "android",
    "mweb",
    "tv_simply",
)

#: Clients deliberately NOT in the list above, and why (measured, audio+video):
#:   android_vr  — advertises 2160p but every stream 403s on download
#:   tv          — "The page needs to be reloaded"
#:   ios         — "Requested format is not available"
#: Re-check with the matrix in tools/test_audio_only.py before adding any back.

# stderr fragments from yt-dlp that mean "this player client is being
# rejected — try the next one" rather than "this URL is undownloadable".
_RETRYABLE_YTDLP_MARKERS: tuple[str, ...] = (
    "403",
    "forbidden",
    "page needs to be reloaded",
    # YouTube intermittently returns formats without URLs (SABR-only) for a
    # client that worked moments ago: the same request usually succeeds.
    "sabr",
    "missing a url",
    "some web_embedded client",
    "requested format is not available",
    "sign in to confirm",
    "unable to extract",
    "player response",
)

#: Failures that no other player client can fix.  Retrying every client on one
#: of these cost 40 s of a user's time and then reported a misleading first
#: error ("Requested format is not available"), so they end the chain instead.
_FATAL_YTDLP_MARKERS: tuple[str, ...] = (
    "drm protected",
    "n challenge solving failed",
    "javascript runtime",
    "private video",
    "video unavailable",
    "video is unavailable",
    "this video is not available",
    "removed by the uploader",
    "members-only",
    "join this channel",
    "confirm your age",
    "not available in your country",
    "unsupported url",
)

#: Cause -> the sentence the user actually needs.  yt-dlp's own text is written
#: for people who read its source ("Requested format is not available" says
#: nothing about *why*, and ``--no-warnings`` used to hide the warning that did).
_FAILURE_EXPLANATIONS: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("n challenge solving failed", "javascript runtime", "ejs", "deno"),
        "YouTube needs a JavaScript runtime to sign its streams and none was "
        "found. Install it with start.bat / ./start.sh (or: python -m "
        "omnidownloader --install-deps) — OmniDownloader downloads deno itself.",
    ),
    (
        ("drm protected",),
        "YouTube only serves this video as DRM-protected streams, so no "
        "downloader can save it (common for rented, paid or music-licensed "
        "content).",
    ),
    (
        ("private video",),
        "This video is private — only its owner can watch or download it.",
    ),
    (
        ("members-only", "join this channel"),
        "This video is members-only: YouTube needs a signed-in account that "
        "has joined the channel. Set Cookies in Settings (your browser or a "
        "cookies.txt) and retry.",
    ),
    (
        ("confirm your age",),
        "YouTube wants an age-verified signed-in account for this video. Set "
        "Cookies in Settings (your browser or a cookies.txt) and retry.",
    ),
    (
        ("sign in to confirm", "not a bot", "login required"),
        "YouTube wants to confirm a signed-in human for this link. Set Cookies "
        "in Settings (your browser or a cookies.txt), or turn on a proxy/Tor "
        "if the network is flagged, then retry.",
    ),
    (
        ("not available in your country",),
        "YouTube blocks this video in your country.",
    ),
    (
        ("removed by the uploader", "video unavailable", "video is unavailable",
         "this video is not available"),
        "YouTube says this video does not exist (removed or the link is wrong).",
    ),
)

_PARTIAL_SUFFIXES = (".part", ".ytdl", ".temp")

#: Files yt-dlp writes *next to* the media when an extra is enabled
#: (subtitles, thumbnail, description, info json): never the download itself.
#: A subtitle is written after the media, so picking "the newest file" in the
#: scratch dir published a .srt as the download.
_SIDECAR_SUFFIXES = (
    ".srt", ".vtt", ".ass", ".ssa", ".lrc", ".json", ".jpg", ".jpeg", ".png",
    ".webp", ".description", ".nfo", ".txt", ".mhtml",
)


# ── Regex for parsing yt-dlp download progress ─────────────────
# Matches lines like:
#   [download]  45.2% of  100.00MiB at   12.34MiB/s ETA 00:03
#   [download]  99.7% of ~ 281.30MiB at    8.65MiB/s ETA 00:01 (frag 104/105)
_DL_PROGRESS_RE = re.compile(
    r"\[download\]\s+"
    r"([\d.]+)%"                     # 1: percentage
    r"\s+of\s+"
    r"~?\s*"
    r"([\d.]+)\s*"                   # 2: size value
    r"(KiB|MiB|GiB|TiB|B)"          # 3: size unit
    r"\s+at\s+"
    r"([\d.]+)\s*"                   # 4: speed value
    r"(KiB/s|MiB/s|GiB/s|TiB/s|B/s)" # 5: speed unit
    r"(?:\s+ETA\s+"
    r"(\d+:\d+(?::\d+)?))?"          # 6: ETA (optional)
)

_SIZE_UNITS = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}
_SPEED_UNITS = {"B/s": 1, "KiB/s": 1024, "MiB/s": 1024**2, "GiB/s": 1024**3, "TiB/s": 1024**4}

#: ``[info] <id>: Downloading 1 format(s): 18`` — yt-dlp's own record of the
#: streams it actually picked.  This is the only evidence that a selector was
#: satisfied by its ``/`` fallback instead of the stream the user chose; the
#: process still exits 0, so a 1080p request happily wrote 640x360.
_DL_CHOSEN_RE = re.compile(r"Downloading \d+ format\(s\):\s*([\w.,+-]+)")


def _parse_chosen_formats(line: str) -> list[str]:
    """Format ids named by a ``Downloading N format(s): …`` line (else ``[]``)."""
    match = _DL_CHOSEN_RE.search(line)
    if not match:
        return []
    return [part for part in re.split(r"[+,]", match.group(1)) if part]


def _selector_ids(selector: str) -> list[str]:
    """Literal format ids in the *first* term of a yt-dlp selector.

    ``"137+140/b[height=1080]"`` -> ``["137", "140"]``; expressions
    (``bv*[height=1080]``) carry no id and are skipped.
    """
    ids: list[str] = []
    for part in (selector or "").split("/")[0].split("+"):
        part = part.strip()
        if part and not any(ch in part for ch in "*[]<>=,"):
            ids.append(part)
    return ids


def _height_selector(height: int) -> str:
    """Selector that keeps a *requested height* across player clients.

    yt-dlp treats ``/`` as "download whatever matches instead", so both
    fallbacks here keep the height: a client with a reduced ladder then fails
    loudly (and the caller moves to the next client) rather than quietly
    returning 360p for a 1080p request.
    """
    return f"bv*[height={height}]+ba/b[height={height}]"



#: Browsers yt-dlp can read cookies from (``--cookies-from-browser``).  A
#: profile can follow a colon: "chrome:Default".
COOKIE_BROWSERS: tuple[str, ...] = (
    "chrome", "chromium", "firefox", "edge", "brave", "opera", "vivaldi",
    "safari", "whale",
)


def _cookie_args_from(browser: str = "", file: str = "") -> list[str]:
    """yt-dlp cookie flags for a browser name and/or a cookies.txt path.

    Without cookies, YouTube answers age-gated and members-only videos with
    "Sign in to confirm your age" / "Join this channel", and a shared IP gets
    "Sign in to confirm you're not a bot" — none of which any player client
    can get around anonymously.
    """
    args: list[str] = []
    raw = (browser or "").strip()
    if raw:
        # "chrome:Profile 1" — validate the browser, keep the profile as typed
        # (profile names are case-sensitive on disk).
        name, sep, profile = raw.partition(":")
        name = name.strip().lower()
        if name in COOKIE_BROWSERS:
            args += ["--cookies-from-browser", f"{name}:{profile}" if sep else name]
        else:
            logger.warning("Ignoring unknown cookie browser %r", browser)
    path = (file or "").strip()
    if path:
        args += ["--cookies", path]
    return args


def _js_runtime_spec(name: str, path: str) -> list[str]:
    """``--js-runtimes`` pair for a runtime yt-dlp would not find by itself.

    The binary path is passed, not its folder: given a directory yt-dlp appends
    the bare runtime name (``deno``) with no extension, which only works on
    Windows by luck of ``CreateProcess`` adding ``.exe``.  A full path works on
    every platform — yt-dlp splits the value on the *first* colon only
    (``arg.split(':', 1)``), so a Windows ``C:\\…`` drive letter survives.
    """
    if not path:
        return []
    return ["--js-runtimes", f"{name or 'deno'}:{path}"]


def _parse_size_bytes(value: float, unit: str) -> int:
    """Convert a size value + unit to bytes."""
    return int(value * _SIZE_UNITS.get(unit, 1))


def _parse_speed_bps(value: float, unit: str) -> float:
    """Convert a speed value + unit to bytes per second."""
    return value * _SPEED_UNITS.get(unit, 1)


def _parse_eta_seconds(eta_str: str) -> float | None:
    """Parse an ETA string like '01:23' or '1:02:03' to seconds."""
    if not eta_str:
        return None
    parts = eta_str.split(":")
    try:
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        elif len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except ValueError:
        return None
    return None


class MediaExtractor(BaseDownloaderModule):
    MODULE_NAME = "media"

    #: HLS/DASH streams arrive as fragments; yt-dlp downloads them one at a
    #: time unless told otherwise, which is why a 5 GiB m3u8 crawled in at a
    #: fraction of the line speed.  4 is the same default the yt-dlp docs
    #: recommend for "much faster" downloads without hammering the server.
    DEFAULT_CONCURRENT_FRAGMENTS = 4

    def __init__(self, ytdlp_path="yt-dlp", ffmpeg_path="ffmpeg", proxy_manager=None):
        self._ytdlp = ytdlp_path
        self._ffmpeg = ffmpeg_path
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._proxy_manager = proxy_manager
        # Last YouTube player_client that actually worked — tried first next time
        self._yt_client: str | None = None
        # Live yt-dlp processes, so pause/resume/cancel can act on them
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        #: Speed caps in bytes per second (0 = unlimited).  BandwidthManager
        #: throttles the HTTP module, but yt-dlp is a separate process: without
        #: ``--limit-rate`` the "speed limit" setting simply did not apply to
        #: media downloads.
        self._global_rate: float = 0.0
        self._task_rate: float = 0.0
        #: Parallel fragments per download (1 disables the flag entirely).
        self._concurrent_fragments: int = self.DEFAULT_CONCURRENT_FRAGMENTS
        #: JavaScript runtime for yt-dlp, as ``(name, binary path)``.  Empty
        #: until resolved: yt-dlp's own default (deno on PATH) cannot see a
        #: managed copy in ``deps/``.
        self._js_runtime_name: str = ""
        self._js_runtime_path: str = ""
        #: One-shot guard: don't re-probe PATH for a runtime on every command.
        self._js_runtime_probed: bool = False
        #: Sign-in cookies for yt-dlp: a browser name and/or cookies.txt path.
        self._cookie_browser: str = ""
        self._cookie_file: str = ""

    def set_cookies(self, browser: str = "", file: str = "") -> None:
        """Use a signed-in browser session (or a cookies.txt) for yt-dlp.

        Unlocks age-gated and members-only videos and the "confirm you're not
        a bot" gate that no anonymous player client can get past.
        """
        self._cookie_browser = (browser or "").strip()
        self._cookie_file = (file or "").strip()

    def _cookie_args(self) -> list[str]:
        return _cookie_args_from(self._cookie_browser, self._cookie_file)

    def set_js_runtime(self, name: str = "", path: str = "") -> None:
        """Tell yt-dlp which JavaScript runtime to use for YouTube.

        Passed as ``--js-runtimes <name>:<binary path>``: yt-dlp enables only
        deno and only searches PATH, so a deno downloaded into ``deps/`` (or a
        node the user happens to have) is invisible to it otherwise.
        """
        self._js_runtime_name = name or ("deno" if path else "")
        self._js_runtime_path = path or ""

    def _js_runtime_args(self) -> list[str]:
        """``--js-runtimes`` pair for the configured runtime (``[]`` if none)."""
        return _js_runtime_spec(self._js_runtime_name, self._js_runtime_path)

    def _resolve_js_runtime(self) -> None:
        """Find a JavaScript runtime once, when nothing wired one in.

        The GUI calls :meth:`set_js_runtime` at startup; headless runs
        (``--diagnose``, the test harness, a module built by hand) would
        otherwise download YouTube's streams with no runtime at all.
        """
        if self._js_runtime_path or self._js_runtime_probed:
            return
        self._js_runtime_probed = True
        try:
            name, path = DependencyManager().find_js_runtime()
        except Exception as exc:  # noqa: BLE001 - never block a download on this
            logger.debug("Could not look for a JavaScript runtime: %s", exc)
            return
        if path:
            logger.info("Using %s at %s as yt-dlp's JavaScript runtime", name, path)
            self._js_runtime_name, self._js_runtime_path = name, path

    def set_speed_limits(self, global_bps: float = 0.0,
                         task_bps: float = 0.0) -> None:
        """Apply the app-wide and per-task caps to future yt-dlp runs."""
        self._global_rate = max(0.0, float(global_bps or 0))
        self._task_rate = max(0.0, float(task_bps or 0))

    def set_concurrent_fragments(self, count: int) -> None:
        """How many HLS/DASH fragments to fetch in parallel (1 = sequential)."""
        try:
            value = int(count)
        except (TypeError, ValueError):
            value = self.DEFAULT_CONCURRENT_FRAGMENTS
        self._concurrent_fragments = max(1, min(16, value))

    async def _ensure_ytdlp_available(self) -> str:
        """Ensure yt-dlp exists at ``self._ytdlp``, downloading it if necessary.

        Returns the (possibly updated) path to the yt-dlp binary.
        Raises ``RuntimeError`` if the binary cannot be obtained.
        """
        # Whatever runs yt-dlp also needs a JavaScript runtime for YouTube.
        self._resolve_js_runtime()
        # Check if the path points to an existing file
        if Path(self._ytdlp).exists():
            return self._ytdlp
        # Check if the name is available on PATH (e.g. "yt-dlp" via pip)
        if shutil.which(self._ytdlp):
            return self._ytdlp
        # Try to auto-download
        logger.info("yt-dlp not found — attempting automatic download…")
        try:
            dm = DependencyManager()
            path = await dm.ensure_ytdlp()
            self._ytdlp = path
            return path
        except Exception as exc:
            raise RuntimeError(
                f"yt-dlp not found and auto-download failed: {exc}\n"
                "Install it manually: https://github.com/yt-dlp/yt-dlp#installation"
            ) from exc

    # ── YouTube helper methods ──────────────────────────────────

    @staticmethod
    def _is_youtube_url(url: str) -> bool:
        """Return *True* when *url* points to a YouTube domain (incl. subdomains)."""
        try:
            host = (urlparse(url).hostname or "").removeprefix("www.")
            return MediaExtractor._host_matches(host, YOUTUBE_DOMAINS)
        except Exception:
            return False

    @staticmethod
    def _client_candidates(url: str, preferred: str | None = None) -> tuple[str | None, ...]:
        """Return the ordered ``youtube:player_client`` values to try for *url*.

        Non-YouTube URLs get a single ``None`` entry — no extractor args and
        no client retries.
        """
        if not MediaExtractor._is_youtube_url(url):
            return (None,)
        order: list[str] = []
        if preferred:
            order.append(preferred)
        for candidate in _YOUTUBE_CLIENT_CANDIDATES:
            if candidate not in order:
                order.append(candidate)
        return tuple(order)

    @staticmethod
    def _is_retryable_failure(stderr: str) -> bool:
        """Return *True* when *stderr* looks like a rejected player client."""
        low = stderr.lower()
        return any(marker in low for marker in _RETRYABLE_YTDLP_MARKERS)

    @staticmethod
    def _is_fatal_failure(stderr: str) -> bool:
        """True when no player client (and no retry) can fix this URL.

        A missing JavaScript runtime, a DRM-only video and a private/removed one
        fail identically on every client, so walking the rest of the chain only
        adds latency and buries the real reason under the first client's
        generic "Requested format is not available".
        """
        low = (stderr or "").lower()
        return any(marker in low for marker in _FATAL_YTDLP_MARKERS)

    @classmethod
    def is_fatal_error(cls, message: str) -> bool:
        """Public form of :meth:`_is_fatal_failure` for other modules.

        Accepts both yt-dlp's raw stderr and the sentence
        :meth:`_failure_message` already built from it — the caller usually has
        the second one, and it no longer contains the original markers.
        """
        text = (message or "").strip()
        if text in {sentence for _, sentence in _FAILURE_EXPLANATIONS}:
            return True
        return cls._is_fatal_failure(text)

    @staticmethod
    def _explain_failure(stderr: str) -> str:
        """The sentence a user needs for a known failure, else ``""``."""
        low = (stderr or "").lower()
        for markers, sentence in _FAILURE_EXPLANATIONS:
            if any(marker in low for marker in markers):
                return sentence
        return ""

    @classmethod
    def _failure_message(cls, stderr: str, limit: int = 500) -> str:
        """User-facing failure text: the cause when known, else yt-dlp's own."""
        explained = cls._explain_failure(stderr)
        if explained:
            return explained
        # No known cause: still never lead with a WARNING line — YouTube's
        # stderr starts with those now — prefer the last ERROR line.
        lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
        for line in reversed(lines):
            if line.startswith("ERROR:"):
                return f"yt-dlp failed: {line[:limit]}"
        return f"yt-dlp failed: {(' '.join(lines) or '').strip()[:limit]}"

    @staticmethod
    def _extras_args(metadata: dict) -> list[str]:
        """yt-dlp flags for the per-download extras chosen in the dialog.

        Keys (all optional, the dialog and Settings both write them):

        ``subtitle_langs``  languages to save, e.g. ``"en,sk"`` (``""`` = none)
        ``auto_subs``       also fetch auto-generated subtitles
        ``embed_subs``      mux the subtitles into the media file
        ``sponsorblock``    ``True`` = remove the default category set,
                            a string = explicit categories, ``"mark"`` = chapters
        ``embed_extras``    embed thumbnail, metadata and chapters

        Nothing here is fatal on its own: yt-dlp reports a missing subtitle or
        thumbnail as a warning, and the download itself still completes.
        """
        args: list[str] = []
        langs = str(metadata.get("subtitle_langs") or "").strip()
        if langs:
            args += ["--write-subs", "--sub-langs", langs]
            if metadata.get("auto_subs"):
                args.append("--write-auto-subs")
            if metadata.get("embed_subs"):
                # "best" can be json3/vtt; srt/vtt first is what players and
                # the muxer actually use.
                args += ["--sub-format", "srt/vtt/best", "--embed-subs"]
        sponsor = metadata.get("sponsorblock")
        if sponsor:
            if sponsor is True:
                # yt-dlp's own default set: all segments except "filler".
                args += ["--sponsorblock-remove", "default"]
            else:
                cats = str(sponsor).strip().lower()
                if cats == "mark":
                    args += ["--sponsorblock-mark", "all"]
                elif cats:
                    args += ["--sponsorblock-remove", cats]
        if metadata.get("embed_extras"):
            args += ["--embed-thumbnail", "--embed-metadata", "--embed-chapters"]
        return args

    @staticmethod
    def _append_youtube_args(cmd: list[str], url: str, client: str | None = None,
                             js_runtime_args: Optional[list[str]] = None) -> list[str]:
        """Append YouTube player-client args + geo-bypass to *cmd* for YouTube links.

        ``js_runtime_args`` is the ``--js-runtimes`` pair for a JavaScript
        runtime yt-dlp would not find on PATH itself (see
        :meth:`set_js_runtime`).  Without one yt-dlp cannot solve YouTube's "n"
        challenge and every client answers "Requested format is not available".
        """
        if MediaExtractor._is_youtube_url(url):
            client = client or _YOUTUBE_CLIENT_CANDIDATES[0]
            cmd += ["--extractor-args", f"youtube:player_client={client}"]
            if js_runtime_args:
                cmd += js_runtime_args
            cmd.append("--geo-bypass")
        return cmd

    # ── URL routing ─────────────────────────────────────────────

    #: Schemes only yt-dlp understands (never a plain HTTP fetch).
    STREAMING_SCHEMES = ("rtmp", "rtmpe", "rtmps", "rtsp", "mms", "m3u8")

    @staticmethod
    def _host_matches(host: str, domains: set[str]) -> bool:
        """True when *host* is a domain in *domains* or a subdomain of one."""
        if not host:
            return False
        host = host.removeprefix("www.")
        return any(host == d or host.endswith("." + d) for d in domains)

    def can_handle(self, url):
        """Claim URLs this module is actually the right tool for.

        Deliberately NOT a catch-all for http(s): the download manager routes
        unknown-but-yt-dlp-supported URLs here itself (see
        ``DownloadManager._dispatch_job``), so claiming every URL would just
        starve the multi-connection HTTPDownloader — every direct file
        download would go through yt-dlp instead of the segmented engine.
        """
        try:
            if url.startswith("scrape:"):
                return False  # let ImageScraper handle it
            parsed = urlparse(url)
            scheme = parsed.scheme.lower()
            if scheme in self.STREAMING_SCHEMES:
                return True
            if scheme in ("http", "https"):
                path = parsed.path.lower()
                _IMAGE_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp",
                              ".svg", ".tiff", ".avif")
                if any(path.endswith(e) for e in _IMAGE_EXT):
                    return False  # ImageScraper territory
                return self._host_matches(parsed.hostname or "", MEDIA_DOMAINS)
            return False
        except Exception:
            return False

    @staticmethod
    def ytdlp_available(ytdlp_path: str = "yt-dlp") -> bool:
        """True when *ytdlp_path* resolves to something runnable.

        15 s probe timeouts and "not installed yet" used to reach the user as
        "yt-dlp does not support it", which is a different (and false) claim.
        """
        if not ytdlp_path:
            return False
        try:
            if Path(ytdlp_path).exists():
                return True
        except (OSError, ValueError):
            pass
        return bool(shutil.which(ytdlp_path))

    @staticmethod
    async def probe_url(url: str, ytdlp_path: str = "yt-dlp") -> bool:
        """Quick probe: return True if yt-dlp can handle *url*.

        Runs ``yt-dlp --simulate --no-download`` and checks the exit code.
        This is used as a catch-all fallback for URLs not in MEDIA_DOMAINS.
        If yt-dlp is not found, attempts auto-download first.
        """
        # If yt-dlp not found, try to auto-download
        if not MediaExtractor.ytdlp_available(ytdlp_path):
            try:
                dm = DependencyManager()
                ytdlp_path = await dm.ensure_ytdlp()
            except Exception:
                logger.warning("Could not auto-download yt-dlp for probe")
                return False
        if not MediaExtractor.ytdlp_available(ytdlp_path):
            return False
        try:
            cmd = [ytdlp_path, "--simulate", "--no-download",
                   "--no-warnings", "--no-check-certificates"]
            # Cookies too: a private/age-gated link on a site without a
            # dedicated module can only be probed with a signed-in session.
            try:
                from omnidownloader.services.config_store import ConfigStore
                _cfg = ConfigStore().load()
                cmd += _cookie_args_from(_cfg.get("cookie_browser", ""),
                                         _cfg.get("cookie_file", ""))
            except Exception:  # noqa: BLE001 - a probe must never fail on config
                pass
            js_args: list[str] = []
            if MediaExtractor._is_youtube_url(url):
                # A probe against YouTube without a JavaScript runtime always
                # fails, which would make a good link look unhandleable.  No
                # runtime lookup for every other site: it costs a subprocess.
                try:
                    js_name, js_path = DependencyManager().find_js_runtime()
                except Exception:  # noqa: BLE001
                    js_name, js_path = "", ""
                js_args = _js_runtime_spec(js_name, js_path)
            MediaExtractor._append_youtube_args(cmd, url, None, js_args)
            cmd.append(url)
            proc = await asyncio.create_subprocess_exec(
                *cmd, **platform_utils.subprocess_kwargs(),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.communicate(), timeout=15)
            return proc.returncode == 0
        except (asyncio.TimeoutError, OSError):
            return False

    async def _dump_json(self, url: str, single: bool = False,
                         client: Optional[str] = None) -> dict:
        """Run yt-dlp and return parsed JSON for *url*.

        ``single=True`` uses ``--dump-single-json --flat-playlist``, which
        emits exactly one document for playlists too — a plain ``--dump-json``
        on a playlist prints one JSON object per entry, and parsing that as a
        single document failed with "Extra data: line 2 column 1".

        ``client`` forces one specific player client (used by the degraded
        ladder retry); otherwise the cached/ordered candidates are tried.
        """
        await self._ensure_ytdlp_available()
        candidates = (client,) if client else self._client_candidates(url, self._yt_client)
        stdout = b""
        last_err = ""
        for idx, cand in enumerate(candidates):
            cmd = [self._ytdlp, "--no-download",
                   "--no-check-certificates"]
            cmd += self._cookie_args()
            # No --no-warnings here: yt-dlp's warnings carry the real cause
            # ("n challenge solving failed", "PO Token … skipped", "DRM
            # protected"), and suppressing them is how a missing JavaScript
            # runtime surfaced as a bare "Requested format is not available".
            if not self._is_youtube_url(url):
                cmd.append("--no-warnings")
            cmd += (["--dump-single-json", "--flat-playlist"] if single
                    else ["--dump-json"])
            self._append_youtube_args(cmd, url, cand, self._js_runtime_args())
            if self._proxy_manager and self._proxy_manager.enabled:
                cmd += self._proxy_manager.get_ytdlp_args()
            cmd.append(url)
            proc = await asyncio.create_subprocess_exec(
                *cmd, **platform_utils.subprocess_kwargs(),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, stderr = await proc.communicate()
            if proc.returncode == 0:
                if cand:
                    self._yt_client = cand
                break
            # Keep the whole stderr: with warnings enabled on YouTube the
            # actual ERROR line sits *after* a few hundred characters of
            # WARNING lines, and cutting at 500 used to drop the one line that
            # says why.  Only the final message is shortened.
            last_err = stderr.decode(errors="replace")
            if self._is_fatal_failure(last_err):
                raise RuntimeError(self._failure_message(last_err))
            if cand is None or idx == len(candidates) - 1 or not self._is_retryable_failure(last_err):
                raise RuntimeError(self._failure_message(last_err))
            logger.warning(
                "yt-dlp metadata failed with player_client=%s (%s) — retrying with the next client",
                cand, last_err.strip().splitlines()[0][:160] if last_err.strip() else "unknown error",
            )
        try:
            return json.loads(stdout.decode(errors="replace"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RuntimeError(f"yt-dlp returned unreadable JSON: {exc}") from exc

    async def extract_metadata(self, url):
        info = await self._dump_json(url, single=True)
        if info.get("_type") == "playlist" or "entries" in info:
            return await self._playlist_metadata(info)
        meta = self._video_metadata(info)
        if self._is_youtube_url(url) and self._looks_degraded(meta):
            # YouTube intermittently answers with a reduced format set (a few
            # 360p formats and storyboards only) for the client that just
            # succeeded.  Ask the other clients before settling for that.
            meta = await self._retry_for_better_ladder(url, meta)
        if self._is_youtube_url(url) and self._has_audio(meta) and not self._audio_choices(meta):
            # Some player clients (tv/web_safari, mweb, tv_simply) expose no
            # separate audio streams at all — and the working client is cached,
            # so an earlier fallback would silently leave the Audio tab empty
            # for the rest of the session ("I can't download only audio").
            meta = await self._retry_for_audio_choices(url, meta)
        return meta

    @staticmethod
    def _audio_choices(meta: dict) -> list[dict]:
        """Formats that are audio-only (no video stream, but real audio)."""
        return [
            f for f in meta.get("formats", [])
            if (f.get("vcodec") in ("none", "", None)
                and f.get("acodec") not in ("none", "", None))
        ]

    @staticmethod
    def _has_audio(meta: dict) -> bool:
        return any(f.get("acodec") not in ("none", "", None)
                   for f in meta.get("formats", []))

    async def _retry_for_audio_choices(self, url: str, best_meta: dict) -> dict:
        """Find a player client that offers separate audio streams.

        ``web_embedded`` is tried first, because it is the client that
        advertises the per-bitrate audio ladder on YouTube.
        """
        candidates = self._client_candidates(url, "web_embedded")
        for client in candidates:
            if client == self._yt_client and self._audio_choices(best_meta):
                continue
            if client == self._yt_client:
                continue
            try:
                candidate = self._video_metadata(await self._dump_json(url, client=client))
            except Exception as exc:  # noqa: BLE001
                logger.debug("Audio-choice retry with player_client=%s failed: %s", client, exc)
                continue
            if self._audio_choices(candidate):
                logger.info(
                    "player_client=%s offers no audio streams — switching to %s for audio choices",
                    self._yt_client, client,
                )
                self._yt_client = client
                return candidate
        # No client helped: keep what we have.  The dialog still offers a
        # synthetic "best audio" option, so audio downloads remain possible.
        logger.debug("No player client offered separate audio streams for %s", url)
        return best_meta

    @staticmethod
    def _looks_degraded(meta: dict) -> bool:
        """True when the format list is suspiciously poor for a video."""
        video_formats = [
            f for f in meta.get("formats", [])
            if f.get("vcodec") not in ("none", "")
        ]
        return len(video_formats) <= 6 and meta.get("max_height", 0) <= 360

    async def _retry_for_better_ladder(self, url: str, best_meta: dict) -> dict:
        """Try the remaining player clients and keep the richest format list."""
        for client in self._client_candidates(url, None):
            if client == self._yt_client:
                continue
            try:
                candidate = self._video_metadata(
                    await self._dump_json(url, client=client)
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Ladder retry with player_client=%s failed: %s", client, exc)
                continue
            if candidate.get("max_height", 0) > best_meta.get("max_height", 0):
                logger.info(
                    "Reduced format ladder (%sp) — player_client=%s offers %sp",
                    best_meta.get("max_height", 0), client,
                    candidate.get("max_height", 0),
                )
                self._yt_client = client
                best_meta = candidate
                if not self._looks_degraded(candidate):
                    break
        return best_meta

    async def _playlist_metadata(self, info: dict) -> dict:
        """Describe a playlist: its entries plus the first entry's formats.

        The format list comes from the first entry so the quality dialog still
        means something; the chosen quality is then applied to every entry.
        """
        items: list[dict] = []
        for entry in (info.get("entries") or []):
            if not entry:
                continue
            entry_url = entry.get("url") or entry.get("webpage_url")
            if not entry_url and entry.get("id"):
                entry_url = f"https://www.youtube.com/watch?v={entry['id']}"
            if not entry_url or not str(entry_url).startswith("http"):
                continue
            items.append({
                "url": entry_url,
                "title": entry.get("title") or "",
                "duration": entry.get("duration") or 0,
            })

        video_meta: dict = {}
        if items:
            try:
                video_meta = self._video_metadata(
                    await self._dump_json(items[0]["url"])
                )
            except Exception as exc:  # noqa: BLE001 - playlist still usable
                logger.debug("Could not read formats from the first entry: %s", exc)

        formats = video_meta.get("formats", [])
        return {
            "title": info.get("title") or "Playlist",
            "thumbnail": info.get("thumbnail") or "",
            "uploader": info.get("uploader") or info.get("channel") or "",
            "duration": 0,
            "is_playlist": True,
            "playlist_count": len(items),
            "entries": items,
            "formats": formats,
            "subtitles": video_meta.get("subtitles", []),
            "filesize_best": -1,
            "has_video": bool(video_meta.get("has_video")),
            "has_audio": bool(video_meta.get("has_audio")),
            "max_height": video_meta.get("max_height", 0),
        }

    @staticmethod
    def _video_metadata(info: dict) -> dict:
        def _codec(value) -> str:
            """Normalise a codec field: extractors send ``"none"`` or ``null``."""
            if value is None:
                return "none"
            return str(value).strip() or "none"

        formats = []
        for f in info.get("formats", []):
            formats.append({
                "format_id": f.get("format_id", ""),
                "ext": f.get("ext", ""),
                "resolution": f.get("resolution", "audio only"),
                "filesize": f.get("filesize") or f.get("filesize_approx", 0),
                "vcodec": _codec(f.get("vcodec")),
                "acodec": _codec(f.get("acodec")),
                "fps": f.get("fps") or 0,
                "abr": f.get("abr") or 0,
                "height": f.get("height") or 0,
                "width": f.get("width") or 0,
                "protocol": f.get("protocol", ""),
                "format_note": f.get("format_note", ""),
                "tbr": f.get("tbr") or 0,  # total bitrate
            })
        return {"title": info.get("title", "Unknown"),
                "thumbnail": info.get("thumbnail", ""),
                "duration": info.get("duration", 0),
                "uploader": info.get("uploader", ""),
                "formats": formats,
                "subtitles": list(info.get("subtitles", {}).keys()),
                "filesize_best": info.get("filesize") or info.get("filesize_approx", -1),
                "has_video": any(f["vcodec"] != "none" for f in formats),
                "has_audio": any(f["acodec"] != "none" for f in formats),
                "max_height": max((f["height"] for f in formats), default=0)}

    async def start_download(self, job, progress_callback=None):
        job.state = DownloadState.DOWNLOADING
        self._cancel_events[job.id] = asyncio.Event()

        # Ensure yt-dlp is available (auto-download if missing)
        try:
            await self._ensure_ytdlp_available()
        except RuntimeError as exc:
            job.state = DownloadState.FAILED
            job.error_message = str(exc)
            return

        # Resolve ffmpeg path and check availability for merge-heavy downloads
        ffmpeg_dir = self._resolve_ffmpeg_dir()
        audio_only = bool(job.metadata.get("audio_only", False))
        # Audio *extraction* (-x) needs ffmpeg too, not just video merging.
        needs_ffmpeg = not audio_only or bool(job.metadata.get("audio_format_ext"))
        if needs_ffmpeg and not ffmpeg_dir:
            logger.warning("ffmpeg not found — high-res video+audio merge may fail")

        # Get the user's chosen format, or use universal best
        fmt = job.metadata.get("format", BEST_VIDEO_AUDIO)
        # Height the quality dialog promised for that row (0 = it had none).
        expected_height = int(job.metadata.get("expected_height") or 0)

        output_dir = Path(job.file_path).parent if job.file_path else Path.home()/"Downloads"/"OmniDownloader"
        output_dir.mkdir(parents=True, exist_ok=True)
        # Each attempt downloads into its own scratch directory.  yt-dlp answers
        # an existing output file with "has already been downloaded" and exit
        # code 0 without writing anything, so verifying in the final folder could
        # read a *previous* 360p file and call it this attempt's result — that is
        # why a fixed 1080p download still reported 640x360.
        self._sweep_attempt_dirs(output_dir)

        # Try the player client that last worked (or the first candidate),
        # then fall back down the list when YouTube rejects this one.
        candidates = self._client_candidates(job.url, self._yt_client)
        errors: list[tuple[str, str]] = []
        success = False
        final_path = ""
        fatal_err = ""
        for idx, client in enumerate(candidates):
            # One extra try on the *same* client: YouTube's "SABR-only" /
            # "formats missing a URL" answer is intermittent — the identical
            # request usually succeeds a second later.
            for attempt in range(2):
                # The user's format_id was read with a *different* player client
                # on a fallback attempt, so it may not exist there.  The retry
                # selector keeps the requested *height*: the universal
                # ``bv*+ba/b`` quietly returns a 360p muxed stream when the high
                # ladder is gone, which is how "FullHD" produced 640x360.
                attempt_fmt = self._attempt_selector(fmt, expected_height, idx,
                                                     attempt, audio_only)
                ok, published, err, kind = await self._run_attempt(
                    job, client, attempt_fmt, ffmpeg_dir, output_dir, progress_callback)
                if ok:
                    success = True
                    final_path = published
                    break
                errors.append((client or "(default)", err))
                if self._is_fatal_failure(err):
                    # A missing JavaScript runtime / DRM-only / private video
                    # fails the same way on every client: walking the rest of
                    # the chain is 40 s of nothing, and the final message then
                    # blames the wrong thing.
                    fatal_err = err
                    break
                if kind == "quality":
                    # Not a flaky answer — the client simply served something
                    # else.  Another client may still have the real stream, and
                    # repeating the identical request here would not help.
                    logger.warning(
                        "yt-dlp delivered the wrong quality (player_client=%s, "
                        "format=%s): %s — trying the next client",
                        client, attempt_fmt, err,
                    )
                    continue
                if not self._is_retryable_failure(err):
                    break
                # The same-client retry exists for YouTube's intermittent
                # "SABR-only" answer on the first client.  Every later client is
                # already being asked with the height selector, so repeating it
                # there just doubles the wait.
                if attempt == 0 and idx > 0:
                    break
                logger.warning(
                    "yt-dlp download failed with player_client=%s (%s) — %s",
                    client,
                    err.strip().splitlines()[0][:160] if err.strip() else "unknown error",
                    "retrying the same client" if attempt == 0 else "trying the next client",
                )
            if success:
                if client:
                    self._yt_client = client
                break
            if fatal_err or client is None:
                break

        if not success and expected_height and not fatal_err:
            # No client served the requested height (a reduced ladder, a
            # PO-token gate, or the video simply tops out lower today).  Take
            # the best there is instead of failing — but pick the client whose
            # *live* ladder is richest and record the drop on the job: guessing
            # the client handed back 360p while another one still had 1080p,
            # and a silent quality drop is the bug this whole block exists for.
            job.metadata["status_note"] = (f"{expected_height}p unavailable — "
                                           "best quality instead")
            # From here on the promise is "whatever is best", so the attempts
            # below must not be rejected for being lower than the original ask.
            job.metadata["requested_height"] = expected_height
            job.metadata["expected_height"] = 0
            best_client, best_height = await self._client_with_best_ladder(
                job.url, candidates)
            logger.warning(
                "No player client serves %sp for %s — downloading the best "
                "available quality instead (player_client=%s advertises %sp)",
                expected_height, job.url, best_client, best_height,
            )
            order = [best_client] + [c for c in candidates if c != best_client]
            for fb_client in order:
                ok, published, err, _kind = await self._run_attempt(
                    job, fb_client, BEST_VIDEO_AUDIO, ffmpeg_dir, output_dir,
                    progress_callback)
                if ok:
                    got = self._probe_height(published) if published else 0
                    note = (f"{expected_height}p unavailable — downloaded {got}p"
                            if got else
                            f"{expected_height}p unavailable — downloaded the best quality")
                    job.metadata["quality_note"] = note
                    job.metadata["quality_label"] = (
                        f"{got}p (asked {expected_height}p)" if got else "Best available")
                    job.metadata.pop("status_note", None)
                    success = True
                    final_path = published
                    break
                errors.append((fb_client or "(default)", err))

        self._cancel_events.pop(job.id, None)
        if not success:
            if fatal_err:
                # The cause is known and no client can change it: say what it
                # is instead of listing a generic per-client error.
                logger.error("%s could not be downloaded: %s", job.url,
                             MediaExtractor._explain_failure(fatal_err) or fatal_err[:300])
                raise RuntimeError(self._failure_message(fatal_err))
            # Report the *first* failure: the last one is usually a downstream
            # client that was never viable (a PO-token warning tells the user
            # nothing), while the first attempt is the one that nearly worked.
            first_client, first_err = errors[0] if errors else ("(default)", "unknown error")
            if len(errors) > 1:
                logger.error(
                    "All %d player clients failed for %s; first error (%s): %s",
                    len(errors), job.url, first_client, first_err[:300],
                )
            raise RuntimeError(
                self._failure_message(first_err)
                + (f" (also tried {len(errors) - 1} more player clients)"
                   if len(errors) > 1 else "")
            )

        # Point the job at the file this run actually produced
        if final_path:
            job.file_path = final_path
        else:
            logger.warning("yt-dlp reported success but produced no file in %s", output_dir)

        expected = job.metadata.get("expected_checksum")
        if expected and job.file_path:
            ok, detail = verify_checksum(job.file_path, expected)
            if not ok:
                logger.error("Checksum verification failed for %s: %s", job.file_path, detail)
                job.state = DownloadState.FAILED
                job.error_message = f"Checksum verification failed — {detail}"
                return
            job.metadata["checksum_verified"] = detail
            logger.info("Checksum verified for %s (%s)", job.file_path, detail)

    def _build_download_cmd(self, job, client: str | None, fmt: str,
                            ffmpeg_dir: str, output_tpl: str) -> list[str]:
        """Assemble the yt-dlp argv for one download attempt."""
        if job.metadata.get("audio_only", False):
            # The selector comes from the caller so a retry can widen it: the
            # dialog's per-row choice ("140/best") does not exist on every
            # player client, and ignoring this argument made every fallback
            # attempt re-request the same missing format.
            audio_fmt = (fmt or job.metadata.get("audio_format")
                         or BEST_AUDIO_ONLY)
            audio_ext = job.metadata.get("audio_format_ext", "")
            cmd = [self._ytdlp, "-f", audio_fmt, "-x", "--newline", "-o", output_tpl]
            if audio_ext:
                # Only re-encode when the user asked for it: converting to mp3
                # by default threw away quality the source already had.
                cmd += ["--audio-format", audio_ext]
        else:
            cmd = [self._ytdlp, "-f", fmt,
                   "--merge-output-format", "mp4", "--newline"]
            if not self._is_youtube_url(job.url):
                cmd.append("--no-warnings")
            cmd += ["-o", output_tpl]

        # Tell yt-dlp where ffmpeg lives so it can merge video+audio streams
        if ffmpeg_dir:
            cmd += ["--ffmpeg-location", ffmpeg_dir]

        # Sign-in cookies apply to the download as well as to metadata: a
        # video that needed them to *list* its formats needs them to fetch.
        cmd += self._cookie_args()

        # Parallel fragments: the difference between one stream at a time and
        # using the whole line on HLS/DASH sources (most YouTube formats).
        fragments = max(1, min(16, int(self._concurrent_fragments)))
        if fragments > 1:
            cmd += ["--concurrent-fragments", str(fragments)]

        # The speed limit has to be passed to yt-dlp itself; the in-process
        # BandwidthManager only throttles the HTTP module.
        rate = self._task_rate or self._global_rate
        if rate > 0:
            cmd += ["--limit-rate", str(int(rate))]

        # Subtitles, SponsorBlock and embeds: the per-download choices from
        # the format dialog (or the saved Settings defaults when it was
        # skipped).  ``job.metadata["subtitles"]`` is the list of languages the
        # *video* offers — that is metadata, not a choice, and used to make
        # every video with subtitles silently download English ones.
        cmd += self._extras_args(job.metadata)
        self._append_youtube_args(cmd, job.url, client, self._js_runtime_args())
        if self._proxy_manager and self._proxy_manager.enabled:
            cmd += self._proxy_manager.get_ytdlp_args()
        cmd.append(job.url)
        return cmd

    async def _client_with_best_ladder(self, url: str,
                                       candidates: tuple[str | None, ...]
                                       ) -> tuple[str | None, int]:
        """The candidate client whose live ladder reaches highest.

        Only used when the requested height is gone everywhere: blindly using
        the first client handed back 360p while another one still had 1080p.
        A ladder probe costs a metadata call, not a download.
        """
        fallback: str | None = candidates[0] if candidates else None
        best: tuple[str | None, int] = (fallback, 0)
        for cand in candidates:
            try:
                meta = self._video_metadata(await self._dump_json(url, client=cand))
            except Exception as exc:  # noqa: BLE001 - a dead client is just skipped
                logger.debug("Ladder probe with player_client=%s failed: %s", cand, exc)
                continue
            height = int(meta.get("max_height") or 0)
            if height > best[1]:
                best = (cand, height)
        return best

    @staticmethod
    def _attempt_selector(fmt: str, expected_height: int, idx: int,
                          attempt: int, audio_only: bool) -> str:
        """The ``-f`` value for one download attempt.

        The dialog's exact format id only exists on the player client that
        listed it, so every later attempt uses a *height* selector instead of
        the universal ``bv*+ba/b`` — the universal one silently returns a 360p
        muxed stream when the high ladder is missing from that client.

        An audio-only retry must stay audio-only, or it downloads the whole
        video.
        """
        if audio_only:
            return fmt if (idx == 0 and attempt == 0 and fmt) else BEST_AUDIO_ONLY
        if idx == 0 and attempt == 0 and fmt:
            return fmt
        if expected_height > 0:
            return _height_selector(expected_height)
        return BEST_VIDEO_AUDIO

    def _quality_mismatch(self, produced: str, chosen: list[str],
                          selector: str, expected_height: int) -> str:
        """Why *produced* is not the quality the dialog promised.

        Empty string means "this is what was asked for".  yt-dlp exits 0 when
        its ``/`` fallback satisfies a selector, so the only evidence is the
        pixel height of the file on disk and the format list yt-dlp logged.
        """
        if expected_height <= 0:
            return ""
        got = self._probe_height(produced) if produced else 0
        if got:
            if got < expected_height:
                return f"requested {expected_height}p, got {got}p"
            return ""
        # No ffprobe: fall back to the ids yt-dlp said it downloaded.
        wanted = [i for i in _selector_ids(selector) if i.isdigit()]
        missing = [i for i in wanted if chosen and i not in chosen]
        if missing:
            return (f"requested {expected_height}p, yt-dlp downloaded "
                    f"{', '.join(chosen)} instead")
        return ""

    def _probe_height(self, path: str) -> int:
        """Pixel height of the first video stream in *path* (0 if unknown)."""
        if not path:
            return 0
        exe = self._find_tool("ffprobe")
        if not exe:
            return 0
        try:
            out = subprocess.run(
                [exe, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=height", "-of", "csv=p=0", path],
                capture_output=True, text=True, timeout=30,
                **platform_utils.subprocess_kwargs(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("ffprobe failed for %s: %s", path, exc)
            return 0
        try:
            return int((out.stdout or "").strip().splitlines()[0])
        except (ValueError, IndexError):
            return 0

    def _find_tool(self, name: str) -> str:
        """Locate *name* beside the configured ffmpeg, else on ``PATH``."""
        exe = platform_utils.executable_name(name)
        wanted = {exe, name}
        candidates: list[Path] = []
        base = Path(self._ffmpeg) if self._ffmpeg else None
        if base is not None:
            for parent in (base.parent, base):
                for candidate_name in wanted:
                    candidates.append(parent / candidate_name)
        for cand in candidates:
            try:
                if cand.is_file():
                    return str(cand)
            except OSError:
                continue
        for candidate_name in wanted:
            found = shutil.which(candidate_name)
            if found:
                return found
        return ""

    #: Prefix of the per-attempt scratch directories inside the download folder.
    _ATTEMPT_DIR_PREFIX = ".omnidl-attempt-"

    def _new_attempt_dir(self, output_dir: Path, job_id: str) -> Path:
        """A private directory for one download attempt."""
        path = output_dir / (f"{self._ATTEMPT_DIR_PREFIX}{job_id[:8]}-"
                             f"{uuid.uuid4().hex[:8]}")
        path.mkdir(parents=True, exist_ok=True)
        return path

    @classmethod
    def _sweep_attempt_dirs(cls, output_dir: Path, max_age: float = 86400.0) -> None:
        """Remove scratch directories a crashed run left behind."""
        now = time.time()
        for path in output_dir.glob(f"{cls._ATTEMPT_DIR_PREFIX}*"):
            try:
                if path.is_dir() and now - path.stat().st_mtime > max_age:
                    shutil.rmtree(path, ignore_errors=True)
            except OSError:
                continue

    @staticmethod
    def _publish_result(produced: str, output_dir: Path) -> tuple[str, bool]:
        """Move a verified download out of its scratch directory.

        Returns ``(path, moved)``.  ``moved`` is False when the file could not
        leave the scratch directory; the caller then keeps that directory so the
        finished download is not thrown away.
        """
        if not produced:
            return "", False
        src = Path(produced)
        dst = output_dir / src.name
        try:
            if dst.exists():
                logger.info("Replacing the existing %s with the new download", dst.name)
                dst.unlink()
            shutil.move(str(src), str(dst))
        except OSError as exc:
            logger.error("Could not move %s into %s: %s", src, output_dir, exc)
            return str(src), False
        # Subtitles, the thumbnail and the info json share the media's name
        # stem and belong beside it — left in the scratch dir they were deleted
        # with it.
        stem = src.stem + "."
        for extra in list(src.parent.iterdir()):
            if not extra.is_file() or not extra.name.startswith(stem):
                continue
            try:
                target = output_dir / extra.name
                if target.exists():
                    target.unlink()
                shutil.move(str(extra), str(target))
            except OSError as exc:
                logger.warning("Could not move %s into %s: %s",
                               extra.name, output_dir, exc)
        return str(dst), True

    async def _run_attempt(self, job, client: str | None, selector: str,
                           ffmpeg_dir: str, output_dir: Path,
                           progress_callback=None) -> tuple[bool, str, str, str]:
        """Download one selector into a scratch dir, publish it if it verifies.

        Returns ``(ok, published_path, error_text, kind)``, where *kind* is
        ``"quality"`` when yt-dlp exited 0 with a stream other than the one the
        dialog promised, ``"error"`` when the run failed, and empty on success.

        The scratch directory is what makes the verification trustworthy:
        yt-dlp answers an existing output file with "has already been
        downloaded" and exit code 0 *without writing anything*, so checking the
        final folder could read a stale file from an earlier run and blame the
        new attempt for its quality (a fixed 1080p download still reported
        640x360 because of exactly that).
        """
        expected_height = int(job.metadata.get("expected_height") or 0)
        attempt_dir = self._new_attempt_dir(output_dir, job.id)
        keep_dir = False
        try:
            cmd = self._build_download_cmd(
                job, client, selector, ffmpeg_dir,
                str(attempt_dir / "%(title)s.%(ext)s"))
            returncode, stderr_out, chosen = await self._stream_download(
                cmd, job, progress_callback)
            if returncode != 0:
                # Not truncated: the fatal/retryable verdict and the
                # explanation are read from this text, and YouTube's ERROR line
                # follows several WARNING lines.
                return False, "", stderr_out[:4000], "error"
            produced = self._pick_media_file(attempt_dir)
            problem = self._quality_mismatch(produced, chosen, selector,
                                             expected_height)
            if problem:
                return False, "", problem, "quality"
            if not produced:
                return False, "", "yt-dlp exited 0 but wrote no file", "error"
            published, moved = self._publish_result(produced, output_dir)
            if not moved:
                keep_dir = True
                logger.warning(
                    "Keeping the finished download in %s — it could not be "
                    "moved into %s", attempt_dir, output_dir)
            # Record what was really written: the download card shows this
            # instead of the quality the dialog merely hoped for.
            height = self._probe_height(published)
            if height:
                job.metadata["actual_height"] = height
            return True, published, "", ""
        finally:
            if not keep_dir:
                shutil.rmtree(attempt_dir, ignore_errors=True)

    async def _stream_download(self, cmd: list[str], job,
                              progress_callback=None) -> tuple[int, str, list[str]]:
        """Run *cmd*, streaming progress into *job*.

        Returns ``(returncode, stderr_text, chosen_format_ids)``.  The ids are
        what yt-dlp says it actually downloaded (``Downloading 1 format(s): …``)
        — the caller uses them to notice a silent quality fallback.
        """

        proc = await asyncio.create_subprocess_exec(
            *cmd, **platform_utils.subprocess_kwargs(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

        # Drain stderr concurrently: an undrained pipe fills its ~64 KiB buffer
        # and deadlocks the child until we call proc.wait() forever.
        async def _drain(stream) -> bytes:
            if stream is None:
                return b""
            return await stream.read()

        stderr_task = asyncio.create_task(_drain(proc.stderr))
        # Publish the process so pause/resume can signal it.
        self._procs[job.id] = proc
        chosen: list[str] = []
        try:
            if proc.stdout:
                async for line in proc.stdout:
                    if self._cancel_events.get(job.id, asyncio.Event()).is_set():
                        # yt-dlp spawns ffmpeg for the merge: kill the tree,
                        # not just the parent, or ffmpeg keeps writing.
                        platform_utils.kill_process_tree(proc)
                        await proc.wait()
                        raise asyncio.CancelledError()
                    text = line.decode(errors="replace").strip()
                    picked = _parse_chosen_formats(text)
                    if picked:
                        chosen = picked
                    self._handle_progress_line(job, text, progress_callback)
            returncode = await proc.wait()
            stderr_out = (await stderr_task).decode(errors="replace")
        except BaseException:
            stderr_task.cancel()
            raise
        finally:
            if self._procs.get(job.id) is proc:
                self._procs.pop(job.id, None)
        return returncode, stderr_out, chosen

    @staticmethod
    def _handle_progress_line(job, text: str, progress_callback=None) -> None:
        """Map one yt-dlp stdout line onto the job's progress fields."""
        if "[download]" in text:
            # Try to parse the full progress line with size, speed, ETA
            m = _DL_PROGRESS_RE.search(text)
            if m:
                pct = float(m.group(1))
                total_bytes = _parse_size_bytes(float(m.group(2)), m.group(3))
                speed = _parse_speed_bps(float(m.group(4)), m.group(5))
                _parse_eta_seconds(m.group(6) or "")  # ETA kept for parity

                job.file_size = total_bytes
                job.update_speed(speed)
                # Set downloaded_bytes directly from percentage + total
                job.downloaded_bytes = int(pct / 100.0 * total_bytes)

                if progress_callback:
                    progress_callback(job)
            elif "%" in text:
                # Fallback: at least parse the percentage
                for part in text.split():
                    if part.endswith("%"):
                        try:
                            job.progress_percent = float(part.rstrip("%"))
                        except ValueError:
                            pass
                        break
                if progress_callback:
                    progress_callback(job)
        elif "[Merger]" in text or "[ExtractAudio]" in text:
            job.state = DownloadState.MERGING
            if progress_callback:
                progress_callback(job)

    @staticmethod
    def _pick_media_file(directory: Path) -> str:
        """The media file an attempt wrote — not the subtitles beside it.

        With subtitles, an embedded thumbnail or an info json enabled the
        scratch directory holds several files, and the newest one is the .srt
        (yt-dlp writes it after the media).  The largest non-sidecar file is
        the download; the sidecars are moved along by :meth:`_publish_result`.
        """
        files = [p for p in directory.glob("*")
                 if p.is_file() and not p.name.endswith(_PARTIAL_SUFFIXES)]
        if not files:
            return ""
        media = [p for p in files if p.suffix.lower() not in _SIDECAR_SUFFIXES]
        pool = media or files  # nothing else left: hand over what there is
        return str(max(pool, key=lambda p: (p.stat().st_size, p.stat().st_mtime)))

    def _resolve_ffmpeg_dir(self) -> str:
        """Return the directory containing ffmpeg, or empty string."""
        ffmpeg_path = self._ffmpeg
        # Check if it's a full path or just a name
        if os.path.isfile(ffmpeg_path):
            return str(Path(ffmpeg_path).parent)
        found = shutil.which(ffmpeg_path)
        if found:
            return str(Path(found).parent)
        return ""

    async def cancel(self, job):
        e = self._cancel_events.get(job.id)
        if e:
            e.set()

    # ── pause / resume ──────────────────────────────────────────

    async def pause(self, job) -> None:
        """Suspend the running yt-dlp process for *job*.

        Without this the base class' no-op made the UI claim PAUSED while the
        download kept running — the file just kept growing.
        """
        proc = self._procs.get(job.id)
        if proc is None or proc.returncode is not None:
            logger.warning("pause: no active yt-dlp process for job %s", job.id)
            return
        if self._suspend_process(proc.pid):
            logger.info("Paused yt-dlp (pid %s) for job %s", proc.pid, job.id)
        else:
            logger.warning("pause: could not suspend yt-dlp (pid %s)", proc.pid)

    async def resume(self, job) -> None:
        """Resume a suspended yt-dlp process for *job*."""
        proc = self._procs.get(job.id)
        if proc is None or proc.returncode is not None:
            logger.warning("resume: no active yt-dlp process for job %s", job.id)
            return
        if self._resume_process(proc.pid):
            logger.info("Resumed yt-dlp (pid %s) for job %s", proc.pid, job.id)
        else:
            logger.warning("resume: could not resume yt-dlp (pid %s)", proc.pid)

    @staticmethod
    def _suspend_process(pid: int) -> bool:
        """Freeze a process (SIGSTOP, or NtSuspendProcess on Windows)."""
        return platform_utils.suspend_process(pid)

    @staticmethod
    def _resume_process(pid: int) -> bool:
        """Thaw a process frozen by :meth:`_suspend_process`."""
        return platform_utils.resume_process(pid)

