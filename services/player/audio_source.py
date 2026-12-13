import asyncio
import os
import re
import threading
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

import discord

import providers
from core.models import Song
from utils.logger import log

if TYPE_CHECKING:
    from core.state import RadioManager


class _StderrRingBuffer:
    """Thread-safe bounded line buffer capturing FFmpeg stderr via discord.py's pipe reader."""

    def __init__(self, max_lines: int = 25):
        self._lines: deque[str] = deque(maxlen=max_lines)
        self._partial = ""
        self._lock = threading.Lock()

    def write(self, data: bytes) -> int:
        if not data:
            return 0
        text = data.decode(errors="replace")
        with self._lock:
            parts = (self._partial + text).splitlines(keepends=True)
            self._partial = ""
            for part in parts:
                if part.endswith(("\n", "\r")):
                    stripped = part.strip()
                    if stripped:
                        self._lines.append(stripped)
                else:
                    self._partial = part
        return len(data)

    def get_tail(self) -> str:
        with self._lock:
            lines = list(self._lines)
            if self._partial.strip():
                lines.append(self._partial.strip())
        return " | ".join(lines)


class AudioSourceFactory:
    """Handles audio stream resolution, local cache retrieval, and FFmpeg audio source generation."""
    
    def __init__(self, config, radio: 'RadioManager'):
        self.config = config
        self.radio = radio

    async def resolve_source(self, song: Song, update_ui_callback: Callable | None = None) -> str | None:
        """Resolves the audio source path or stream URL for a given song."""
        if await asyncio.to_thread(os.path.exists, song.path):
            log.debug(f"[PLAYER] Using local file source for: {song.title or song.path}")
            return song.path

        if await asyncio.to_thread(self.radio.is_cached, song):
            cache_path = await asyncio.to_thread(self.radio.get_cache_path, song)
            log.debug(f"[PLAYER] Using cached file source for: {song.title or song.path} -> {cache_path}")
            return cache_path

        if song.stream_url and not song.is_resolving:
            log.info(f"[PLAYER] Using pre-buffered stream URL for: {song.title}")
            return song.stream_url

        if song.is_resolving:
            log.info(f"[PLAYER] Waiting for background resolution: {song.title}")
            try:
                await asyncio.wait_for(song.resolve_event.wait(), timeout=15.0)
            except TimeoutError:
                log.warning(f"[PLAYER] Resolution timed out for: {song.title}")

        if await asyncio.to_thread(self.radio.is_cached, song):
            cache_path = await asyncio.to_thread(self.radio.get_cache_path, song)
            log.debug(f"[PLAYER] Using post-wait cached file for: {song.title or song.path} -> {cache_path}")
            return cache_path

        source_path = song.path
        if song.is_external:
            if not song.stream_url or song.is_resolving:
                if update_ui_callback:
                    await update_ui_callback(song)
                resolved = await providers.resolve_any(source_path, self.radio.providers)
                if resolved:
                    song.update(resolved)
                    await asyncio.to_thread(song.cache_to_db, self.radio.db)
                else:
                    log.warning(f"[PLAYER] Provider resolution returned None for: {source_path}")
            
            if song.stream_url:
                return song.stream_url
            log.warning(f"[PLAYER] External track resolved without stream_url: {source_path}")
            return None
        return source_path

    def create_ffmpeg_source(self, source_path: str, song: Song | None = None,
                             track_start_offset: float = 0.0, volume: float = 0.5) -> discord.FFmpegOpusAudio:
        """Creates a configured FFmpegOpusAudio source with headers and options."""
        is_url = source_path.startswith("http")
        source_lower = source_path.lower()
        is_hls = is_url and (".m3u8" in source_lower or "/hls" in source_lower)
        reconnect_opts = self.config.ffmpeg_reconnect_options if is_url else ""
        if is_hls and reconnect_opts:
            # -reconnect_at_eof 1 causes FFmpeg to loop at the end of finite .m3u8 playlists instead of decoding audio.
            reconnect_opts = re.sub(r"(?:^|\s)-reconnect_at_eof\s+\S+", "", reconnect_opts).strip()
        user_agent = self.config.user_agent if is_url else ""

        before_opts_list = ["-nostdin"]
        if track_start_offset > 0:
            before_opts_list.append(f"-ss {track_start_offset}")

        if is_url:
            ua = None
            if song and song.http_headers and "User-Agent" in song.http_headers:
                ua = song.http_headers["User-Agent"]
            elif user_agent:
                ua = user_agent

            if ua:
                safe_ua = str(ua).replace('"', '')
                before_opts_list.append(f'-user_agent "{safe_ua}"')
            if reconnect_opts:
                before_opts_list.append(reconnect_opts)

            is_soundcloud = "soundcloud.com" in source_lower or (song and song.webpage_url and "soundcloud.com" in song.webpage_url.lower())
            if is_soundcloud:
                before_opts_list.append("-headers \"Referer: https://soundcloud.com/\"")
                before_opts_list.append("-allowed_extensions ALL")

            before_opts_list.extend(["-analyzeduration 0", "-probesize 32k"])

        before_opts = " ".join(before_opts_list)
        safe_volume = max(0.0, float(volume if volume is not None else 0.5))
        filter_arg = f'-filter:a "volume={safe_volume}" ' if abs(safe_volume - 1.0) > 1e-6 else ""
        options = f"-vn {filter_arg}-threads 2"

        raw_bitrate = str(self.config.audio_bitrate).strip().rstrip("kK")
        bitrate_kbps = max(16, int(raw_bitrate))

        voice = getattr(self.radio, "voice", None)
        vc_channel = getattr(voice, "channel", None) if voice else None
        channel_bps = getattr(vc_channel, "bitrate", None) if vc_channel else None
        if isinstance(channel_bps, int) and channel_bps > 0:
            bitrate_kbps = min(bitrate_kbps, max(16, channel_bps // 1000))

        log.debug(
            f"[PLAYER] Creating FFmpeg source for '{song.title if song else source_path}': "
            f"before_options={before_opts!r}, options={options!r}, bitrate={bitrate_kbps}k"
        )

        stderr_buf = _StderrRingBuffer()
        source = discord.FFmpegOpusAudio(
            source_path,
            executable=self.config.ffmpeg_path,
            bitrate=bitrate_kbps,
            stderr=cast(Any, stderr_buf),
            before_options=before_opts,
            options=options,
        )
        cast(Any, source)._stderr_buffer = stderr_buf
        return source
