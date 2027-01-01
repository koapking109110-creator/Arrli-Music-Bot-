
"""Resolve supported sources and expose Telegram media through loopback HTTP."""

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import sys
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from aiohttp import web

logger = logging.getLogger(__name__)

CHUNK_SIZE = 512 * 1024
YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
}


class PlaybackError(Exception):
    """A playback failure that can be shown in the group."""


@dataclass
class Track:
    title: str
    duration: int
    requester: str
    video: bool
    message_id: int | None = None
    document_id: int | None = None
    page: str | None = None
    cover: str | None = None
    thread_id: int | None = None


def telegram_track(reply, requester, video):
    for kind in (
        "video",
        "audio",
        "voice",
        "video_note",
        "animation",
        "document",
    ):
        item = reply.get(kind)

        if not item:
            continue

        mime = item.get("mime_type", "")

        is_video = (
            kind in {"video", "video_note", "animation"}
            or mime.startswith("video/")
        )

        if kind == "document" and not (
            is_video or mime.startswith("audio/")
        ):
            continue

        if video and not is_video:
            raise PlaybackError(
                "Reply to a video to use /vplay."
            )

        title = (
            item.get("title")
            or item.get("file_name")
            or ("Telegram video" if is_video else "Telegram audio")
        )

        return Track(
            title,
            item.get("duration") or 0,
            requester,
            video,
            reply["message_id"],
        )

    raise PlaybackError(
        "Reply to a Telegram audio or video, or enter a song name."
    )


def youtube_query(query):
    query = query.strip()

    if not query:
        raise PlaybackError("Please enter a song name or YouTube link.")

    if "://" not in query:
        return "ytsearch1:" + query

    url = urlsplit(query)
    host = (url.hostname or "").lower()

    if url.scheme not in {"http", "https"} or host not in YOUTUBE_HOSTS:
        raise PlaybackError(
            "Use a YouTube link, a song name, or a reply to Telegram media."
        )

    pieces = url.path.strip("/").split("/")

    if host == "youtu.be":
        video_id = pieces[0] if pieces else ""

    elif pieces and pieces[0] == "watch":
        video_id = parse_qs(url.query).get("v", [""])[0]

    elif pieces and pieces[0] in {"shorts", "live", "embed"}:
        video_id = pieces[1] if len(pieces) > 1 else ""

    else:
        video_id = ""

    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise PlaybackError(
            "Use a link to a single YouTube video."
        )

    return f"https://www.youtube.com/watch?v={video_id}"


def get_js_runtime():
    """
    Find an available JavaScript runtime.
    Deno is preferred. Node is used as a fallback.
    """

    configured = os.getenv("YTDLP_JS_RUNTIME")

    if configured:
        if ":" in configured:
            return configured

        path = shutil.which(configured)

        if path:
            return f"{configured}:{path}"

        logger.warning(
            "Configured JavaScript runtime was not found: %s",
            configured,
        )

    for name in ("deno", "node"):
        path = shutil.which(name)

        if path:
            return f"{name}:{path}"

    return None


async def youtube_extract(query, video, search=False):
    """
    Extract YouTube metadata and playable stream URLs.

    stderr is captured so YouTube extraction errors are not hidden.
    """

    if video:
        format_selector = (
            "best[height<=720]/"
            "bestvideo[height<=720]+bestaudio/"
            "best"
        )
    else:
        format_selector = "bestaudio/best"

    args = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--ignore-config",
        "--no-playlist",
        "--no-warnings",
        "--socket-timeout",
        "15",
        "--retries",
        "2",
        "--fragment-retries",
        "2",
        "--dump-single-json",
        "--format",
        format_selector,
    ]

    runtime = get_js_runtime()

    if runtime:
        args.extend(["--js-runtimes", runtime])

    # Enable yt-dlp's external YouTube challenge solver scripts.
    args.extend([
        "--remote-components",
        "ejs:npm",
    ])

    if search and query.startswith("ytsearch1:"):
        args.append("--flat-playlist")

    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            "--",
            query,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    except FileNotFoundError:
        raise PlaybackError(
            "Python or yt-dlp executable was not found."
        ) from None

    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(),
            timeout=55,
        )

    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()

        await process.wait()
        raise

    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()

        await process.wait()

        raise PlaybackError(
            "YouTube extraction timed out. Please try again."
        ) from None

    error_text = stderr.decode(
        "utf-8",
        errors="replace",
    ).strip()

    if process.returncode != 0 or not stdout:
        if error_text:
            logger.warning(
                "yt-dlp failed (exit=%s): %s",
                process.returncode,
                error_text[-2500:],
            )

        lower_error = error_text.lower()

        if "sign in to confirm" in lower_error:
            raise PlaybackError(
                "YouTube requires verification for this server. "
                "Try another result or Telegram media."
            )

        if "http error 403" in lower_error:
            raise PlaybackError(
                "YouTube blocked this stream request (HTTP 403). "
                "Try another result or Telegram media."
            )

        if "requested format is not available" in lower_error:
            raise PlaybackError(
                "YouTube has no supported audio format for this video."
            )

        if "javascript runtime" in lower_error or "challenge" in lower_error:
            raise PlaybackError(
                "YouTube JavaScript verification failed. "
                "Check Deno/Node and yt-dlp-ejs installation."
            )

        raise PlaybackError(
            "YouTube extraction failed. Check the AoiNetwork logs."
        )

    try:
        info = json.loads(stdout)

    except (json.JSONDecodeError, UnicodeDecodeError):
        logger.exception("yt-dlp returned invalid JSON.")
        raise PlaybackError(
            "YouTube returned invalid stream information."
        ) from None

    if isinstance(info, dict) and "entries" in info:
        entries = info.get("entries") or []
        return next(
            (item for item in entries if item),
            None,
        )

    return info if isinstance(info, dict) else None


async def find_track(query, requester, video):
    try:
        search_query = youtube_query(query)

        info = await youtube_extract(
            search_query,
            video,
            search=True,
        )

    except PlaybackError:
        raise

    except Exception:
        logger.exception("YouTube search failed.")
        raise PlaybackError(
            "Could not search YouTube. Please try again."
        ) from None

    if not info:
        raise PlaybackError(
            f"No results found for “{query}”."
        )

    source = (
        info.get("webpage_url")
        or info.get("original_url")
        or info.get("url")
    )

    if not source:
        raise PlaybackError(
            "This search result has no YouTube video link."
        )

    if re.fullmatch(r"[A-Za-z0-9_-]{11}", str(source)):
        source = (
            "https://www.youtube.com/watch?v="
            + source
        )

    page = youtube_query(str(source))

    if page.startswith("ytsearch1:"):
        raise PlaybackError(
            "This search result has no playable YouTube link."
        )

    return Track(
        title=info.get("title") or query,
        duration=int(info.get("duration") or 0),
        requester=requester,
        video=video,
        page=page,
        cover=info.get("thumbnail"),
    )


async def youtube_input(track):
    """
    Resolve the actual stream URL.

    Audio and video formats are handled separately when yt-dlp
    returns requested_formats.
    """

    if not track.page:
        raise PlaybackError(
            "This track does not have a valid YouTube URL."
        )

    try:
        info = await youtube_extract(
            track.page,
            track.video,
        )

    except PlaybackError:
        raise

    except Exception:
        logger.exception("YouTube stream extraction failed.")
        raise PlaybackError(
            "Could not retrieve the YouTube stream."
        ) from None

    if not info:
        raise PlaybackError(
            "YouTube could not provide a playable stream. "
            "Try another result or Telegram media."
        )

    track.duration = int(
        info.get("duration") or track.duration
    )

    track.cover = (
        info.get("thumbnail")
        or track.cover
    )

    sources = (
        info.get("requested_formats")
        or []
    )

    # Separate audio/video formats.
    if len(sources) >= 2:
        primary = sources[0]
        secondary = sources[1]

        primary_url = primary.get("url")
        secondary_url = secondary.get("url")

        if not primary_url or not secondary_url:
            raise PlaybackError(
                "YouTube returned incomplete media URLs."
            )

        options = {
            "headers": (
                primary.get("http_headers")
                or info.get("http_headers")
                or {}
            ),
            "audio_path": secondary_url,
        }

        return primary_url, options

    # Single combined format.
    if sources:
        primary = sources[0]
    else:
        primary = info

    stream_url = primary.get("url")

    if not stream_url:
        raise PlaybackError(
            "YouTube did not return a playable stream URL."
        )

    options = {
        "headers": (
            primary.get("http_headers")
            or info.get("http_headers")
            or {}
        )
    }

    return stream_url, options


def range_bounds(header, size):
    if size <= 0:
        raise ValueError("Empty media source")

    if not header:
        return 0, size - 1

    match = re.fullmatch(
        r"bytes=(\d{0,20})-(\d{0,20})",
        header,
    )

    if not match or not any(match.groups()):
        raise ValueError("Invalid byte range")

    first, last = match.groups()

    if not first:
        suffix = int(last)

        if suffix == 0:
            raise ValueError("Empty suffix")

        return max(0, size - suffix), size - 1

    start = int(first)

    end = (
        min(int(last), size - 1)
        if last
        else size - 1
    )

    if start >= size or end < start:
        raise ValueError("Unsatisfiable range")

    return start, end


@dataclass
class RelaySource:
    size: int
    mime: str
    read_chunks: Callable[[int], AsyncIterator[bytes]]


class MediaRelay:
    def __init__(self):
        self.sources = {}
        self.runner = None
        self.port = None

    async def start(self):
        app = web.Application()

        app.router.add_route(
            "*",
            "/media/{key}",
            self.serve,
        )

        self.runner = web.AppRunner(
            app,
            access_log=None,
        )

        await self.runner.setup()

        site = web.TCPSite(
            self.runner,
            "127.0.0.1",
            0,
        )

        await site.start()

        self.port = self.runner.addresses[0][1]

        logger.info(
            "Media relay started on 127.0.0.1:%s",
            self.port,
        )

    def add(self, source):
        key = secrets.token_urlsafe(24)

        self.sources[key] = source

        url = (
            f"http://127.0.0.1:{self.port}"
            f"/media/{key}"
        )

        return key, url

    def release(self, key):
        self.sources.pop(key, None)

    async def close(self):
        if self.runner:
            await self.runner.cleanup()
            self.runner = None

    async def serve(self, request):
        source = self.sources.get(
            request.match_info["key"]
        )

        if not source:
            raise web.HTTPNotFound()

        header = request.headers.get("Range")

        try:
            start, end = range_bounds(
                header,
                source.size,
            )

        except ValueError:
            raise web.HTTPRequestRangeNotSatisfiable(
                headers={
                    "Content-Range": f"bytes */{source.size}"
                },
            ) from None

        headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(end - start + 1),
            "Content-Type": source.mime,
        }

        if header:
            headers["Content-Range"] = (
                f"bytes {start}-{end}/{source.size}"
            )

        response = web.StreamResponse(
            status=206 if header else 200,
            headers=headers,
        )

        await response.prepare(request)

        if request.method == "HEAD":
            await response.write_eof()
            return response

        aligned = start - (start % CHUNK_SIZE)

        remaining = end - start + 1
        discard = start - aligned

        try:
            async with contextlib.aclosing(
                source.read_chunks(aligned)
            ) as chunks:

                async for chunk in chunks:
                    data = chunk[
                        discard:discard + remaining
                    ]

                    discard = 0

                    if data:
                        await response.write(data)
                        remaining -= len(data)

                    if remaining <= 0:
                        break

            if remaining > 0:
                logger.warning(
                    "Media relay ended early: %s bytes missing",
                    remaining,
                )

                response.force_close()

                if request.transport:
                    request.transport.close()

            else:
                await response.write_eof()

        except asyncio.CancelledError:
            raise

        except ConnectionError:
            return response

        except Exception:
            logger.exception(
                "Media relay streaming failed."
            )

            response.force_close()

            if request.transport:
                request.transport.close()

        return response
