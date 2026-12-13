import asyncio
import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast

from providers.base import MusicProvider
from providers.ytdlp_subprocess import YTDLPSubprocessBackend
from utils.logger import log

try:
    import yt_dlp
    _ytdlp_import_error: BaseException | None = None
except ImportError as exc:  # pragma: no cover
    yt_dlp = None
    _ytdlp_import_error = exc


class YTDLPProvider(MusicProvider):
    DEFAULT_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"

    def __init__(self, ytdlp_path: str = "yt-dlp", user_agent: str | None = None, use_subprocess: bool | None = None):
        self.ytdlp_path = ytdlp_path
        self.user_agent = user_agent or self.DEFAULT_USER_AGENT
        self._executor = ThreadPoolExecutor(max_workers=5, thread_name_prefix="ytdlp")
        self._exec_cmd = self._resolve_exec_cmd()

        if use_subprocess is not None:
            if not use_subprocess and yt_dlp is None:
                raise RuntimeError("In-process yt_dlp mode requested, but 'yt_dlp' could not be imported.") from _ytdlp_import_error
            self._use_subprocess = use_subprocess
        else:
            if yt_dlp is None and ytdlp_path in ("yt-dlp", "", None):
                log.warning(f"[YT-DLP] In-process yt_dlp import failed ({_ytdlp_import_error}); falling back to CLI {self._exec_cmd}.")
            self._use_subprocess = (yt_dlp is None) or (ytdlp_path not in ("yt-dlp", "", None))

        self.common_args = [
            "--socket-timeout", "10",
            "--no-warnings",
            "--ignore-errors",
            "--no-check-certificates",
            "--no-update",
            "--user-agent", self.user_agent,
        ]
        self._subprocess_backend = YTDLPSubprocessBackend(self._exec_cmd, self.common_args)
        log.debug(f"[YT-DLP] Initialized provider (subprocess={self._use_subprocess}, cmd={self._exec_cmd})")

    def _resolve_exec_cmd(self) -> list[str]:
        """Resolves and validates the executable command to run yt-dlp across Linux and Windows."""
        explicit = self.ytdlp_path not in ("yt-dlp", "", None)
        if explicit:
            if shutil.which(self.ytdlp_path) or os.path.isfile(self.ytdlp_path):
                return [self.ytdlp_path]
            raise FileNotFoundError(f"Configured yt-dlp executable not found: {self.ytdlp_path!r}")
        if self.ytdlp_path and shutil.which(self.ytdlp_path):
            return [self.ytdlp_path]
        if yt_dlp is not None:
            return [sys.executable, "-m", "yt_dlp"]
        raise RuntimeError(
            "Neither 'yt-dlp' CLI executable nor Python package 'yt_dlp' is available."
        ) from _ytdlp_import_error

    def close(self):
        """Shuts down the thread pool executor cleanly."""
        self._executor.shutdown(wait=False)

    def matches(self, query: str) -> bool:
        return query.startswith(("http://", "https://", "www."))

    def is_playlist(self, query: str) -> bool:
        return "list=" in query or "playlist" in query.lower() or "/sets/" in query.lower()

    def _build_ydl_opts(self, referer: str, extra_opts: dict[str, Any]) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "nocheckcertificate": True,
            "socket_timeout": 10,
            "http_headers": {
                "User-Agent": self.user_agent,
                "Referer": referer,
            },
        }
        opts.update(extra_opts)
        return opts

    @staticmethod
    def _extract_stream_url(info: dict[str, Any]) -> str | None:
        stream_url = info.get("url")
        if not stream_url and "formats" in info:
            formats = info["formats"] or []
            audio_formats = [f for f in formats if f.get("vcodec") == "none"]
            if audio_formats:
                stream_url = audio_formats[-1].get("url")
            elif formats:
                stream_url = formats[-1].get("url")
        return stream_url

    @classmethod
    def _normalize_resolved(cls, info: dict[str, Any] | None, url: str) -> dict[str, Any] | None:
        if not info:
            return None
        resolved_info: dict[str, Any] = info
        if "entries" in resolved_info:
            entries = [e for e in (resolved_info.get("entries") or []) if e]
            if not entries:
                return None
            first = entries[0]
            if not isinstance(first, dict):
                return None
            resolved_info = first

        stream_url = cls._extract_stream_url(resolved_info)
        if not stream_url:
            log.warning(f"[YT-DLP] No stream URL found in metadata for {url}")
            return None

        return {
            "title": resolved_info.get("title", "Unknown Title"),
            "uploader": resolved_info.get("uploader") or resolved_info.get("channel") or resolved_info.get("artist") or "Unknown Artist",
            "album": resolved_info.get("extractor_key", "Web Stream"),
            "duration": max(0, int(resolved_info.get("duration") or 0)),
            "stream_url": stream_url,
            "thumbnail_url": resolved_info.get("thumbnail"),
            "http_headers": resolved_info.get("http_headers", {}),
            "is_external": True,
            "webpage_url": resolved_info.get("webpage_url"),
            "path": url,
        }

    @staticmethod
    def _normalize_playlist_entry(entry: dict[str, Any]) -> dict[str, Any] | None:
        entry_path = entry.get("url") or entry.get("webpage_url")
        if not entry_path:
            log.debug(f"[YT-DLP] Skipping playlist entry without URL: {entry.get('title')!r}")
            return None
        return {
            "title": entry.get("title", "Unknown Title"),
            "uploader": entry.get("uploader") or entry.get("channel") or entry.get("artist") or "Unknown Artist",
            "duration": max(0, int(entry.get("duration") or 0)),
            "path": entry_path,
            "thumbnail_url": entry.get("thumbnail"),
            "is_external": True,
            "webpage_url": entry.get("webpage_url") or (f"https://www.youtube.com/watch?v={entry['id']}" if entry.get("id") else None),
        }

    @staticmethod
    def _normalize_search_entry(entry: dict[str, Any]) -> dict[str, Any] | None:
        entry_path = entry.get("url") or entry.get("webpage_url")
        if not entry_path:
            log.debug(f"[YT-DLP] Skipping search entry without URL: {entry.get('title')!r}")
            return None
        return {
            "title": entry.get("title", "Unknown"),
            "uploader": entry.get("uploader") or entry.get("channel") or "Unknown",
            "duration": max(0, int(entry.get("duration") or 0)),
            "path": entry_path,
            "thumbnail_url": entry.get("thumbnail"),
            "is_external": True,
        }

    def _extract_info_sync(self, target: str, ydl_opts: dict[str, Any]) -> dict[str, Any] | None:
        if yt_dlp is None:
            raise RuntimeError("yt_dlp is not installed")
        with yt_dlp.YoutubeDL(cast(Any, ydl_opts)) as ydl:
            return cast(dict[str, Any] | None, ydl.extract_info(target, download=False))

    async def _run_in_executor(self, target: str, opts: dict[str, Any], timeout: float, label: str) -> dict[str, Any] | None:
        try:
            loop = asyncio.get_running_loop()
            return await asyncio.wait_for(
                loop.run_in_executor(self._executor, self._extract_info_sync, target, opts),
                timeout=timeout,
            )
        except TimeoutError:
            log.error(f"[YT-DLP] {label} timed out for {target}.")
            return None
        except Exception as e:
            log.error(f"[YT-DLP] Exception {label} {target}: {e}", exc_info=True)
            return None

    async def resolve(self, query: str) -> dict[str, Any] | None:
        if not self._use_subprocess and yt_dlp is not None:
            referer = "https://soundcloud.com/" if "soundcloud.com" in query else "https://www.google.com"
            opts = self._build_ydl_opts(referer, {
                "format": "bestaudio[ext=mp3]/bestaudio/best",
                "noplaylist": True,
                "ignoreerrors": False,
            })
            info = await self._run_in_executor(query, opts, timeout=20.0, label="resolving")
            return self._normalize_resolved(info, query)

        raw = await self._subprocess_backend.extract_single(query)
        return self._normalize_resolved(raw, query)

    async def resolve_playlist(self, url: str) -> list[dict[str, Any]]:
        if not self._use_subprocess and yt_dlp is not None:
            referer = "https://soundcloud.com/" if "soundcloud.com" in url else "https://www.google.com"
            opts = self._build_ydl_opts(referer, {
                "extract_flat": "in_playlist",
                "ignoreerrors": True,
            })
            info = await self._run_in_executor(url, opts, timeout=30.0, label="resolving playlist")
            raw_entries = (info.get("entries") or []) if info else []
            entries = [e for e in raw_entries if e]
            if info is None:
                log.warning(f"[YT-DLP] Playlist extraction failed (info is None) for {url}")
            elif not entries:
                log.debug(f"[YT-DLP] Playlist returned 0 usable entries for {url}")
            elif len(entries) < len(raw_entries):
                log.debug(f"[YT-DLP] Filtered {len(raw_entries) - len(entries)} unavailable playlist entries for {url}")
        else:
            entries = await self._subprocess_backend.extract_playlist(url)

        normalized = [self._normalize_playlist_entry(e) for e in entries]
        return [item for item in normalized if item is not None]

    async def search(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        if not self._use_subprocess and yt_dlp is not None:
            search_query = f"ytsearch{limit}:{query}"
            opts = self._build_ydl_opts("https://www.google.com", {
                "extract_flat": True,
                "noplaylist": True,
                "ignoreerrors": True,
            })
            info = await self._run_in_executor(search_query, opts, timeout=15.0, label="searching")
            if info is None:
                log.warning(f"[YT-DLP] Search failed (info is None) for query '{query}'")
                raise RuntimeError(f"yt-dlp search failed for query '{query}'")
            raw_entries = info.get("entries") or []
            entries = [e for e in raw_entries if e]
            if not entries:
                log.debug(f"[YT-DLP] Search returned 0 entries for query '{query}'")
        else:
            raw_items = await self._subprocess_backend.search(query, limit=limit)
            if raw_items is None:
                raise RuntimeError(f"yt-dlp subprocess search failed for query '{query}'")
            entries = raw_items

        normalized = [self._normalize_search_entry(e) for e in entries]
        return [item for item in normalized if item is not None]

    async def search_and_resolve_first(self, query: str) -> dict[str, Any] | None:
        """Resolves metadata and stream_url for the top search result in a single yt-dlp request."""
        resolved = await self.resolve(f"ytsearch1:{query}")
        if resolved:
            resolved["path"] = resolved.get("webpage_url") or resolved.get("path")
        return resolved
