import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

import discord

from core.actions import RadioState
from core.models import Song
from services.player import (
    AudioSourceFactory,
    PlaybackActionHandler,
    PrefetchService,
    VoiceManager,
)
from utils.logger import log

if TYPE_CHECKING:
    from core.state import RadioManager


class RadioPlayer:
    """
    Main audio playback orchestrator for RadioBot.
    Coordinates voice connection, audio source extraction, gapless prebuffering, and action dispatching.
    """
    STREAM_URL_MAX_AGE_SECONDS = 4 * 3600

    def __init__(self, bot: discord.Client, config, radio: 'RadioManager',
                 update_ui_callback: Callable, refresh_ui_callback: Callable,
                 cleanup_ui_callback: Callable | None = None):
        self.bot = bot
        self.config = config
        self.radio = radio
        self.update_ui = update_ui_callback
        self.refresh_ui = refresh_ui_callback
        self.cleanup_ui = cleanup_ui_callback

        # Modular sub-services
        self.voice_manager = VoiceManager(bot, config, radio, cleanup_ui_callback=cleanup_ui_callback)
        self.source_factory = AudioSourceFactory(config, radio)
        self.prefetcher = PrefetchService(radio)
        self.action_handler = PlaybackActionHandler(bot, radio, self.voice_manager, update_ui_callback)

        self.radio.on_state_change = self.update_ui

    async def ensure_voice(self) -> discord.VoiceClient | None:
        """Delegates voice connection verification to VoiceManager."""
        return await self.voice_manager.ensure_voice()

    async def run_loop(self):
        """Main player lifecycle loop."""
        await self.bot.wait_until_ready()

        while not self.bot.is_closed():
            try:
                voice = await self.ensure_voice()

                # 1. State: DISCONNECTED
                if not voice:
                    await self._handle_disconnected_state()
                    continue

                # 2. Monitor Solitary Status (alone in voice channel)
                if await self.voice_manager.check_solitary_timeout(voice):
                    continue

                # 3. State: IDLE, STOPPED, or PAUSED
                if (
                    self.radio.status in [RadioState.IDLE, RadioState.STOPPED, RadioState.PAUSED]
                    and await self._handle_idle_state(voice)
                ):
                    continue

                # 4. State: PLAYING (Song Selection & Start)
                if self.radio.status == RadioState.PLAYING:
                    await self._start_playback(voice)
                    if self.radio.status == RadioState.PLAYING:
                        continue

                # 5. Safety sleep to prevent busy-waiting when idle/paused/stopped
                await asyncio.sleep(self.config.player_loop_sleep)

            except Exception as e:
                log.error(f"Player crash: {e}", exc_info=True)
                await asyncio.sleep(self.config.error_retry_seconds)

    async def _wait_for_action_or_wake(self, timeout: float):
        """Waits on action_queue / _action_event without blocking playback transitions."""
        action_event = self.radio._action_event

        if not self.radio.action_queue.empty():
            return self.radio.action_queue.get_nowait()

        action_event.clear()
        if not self.radio.action_queue.empty():
            return self.radio.action_queue.get_nowait()

        await asyncio.wait_for(action_event.wait(), timeout=timeout)
        if not self.radio.action_queue.empty():
            return self.radio.action_queue.get_nowait()
        return None

    async def _handle_disconnected_state(self):
        """Logic when voice is not connected."""
        self.voice_manager.solitary_start = None
        timeout = 30.0 if self.radio.voice_channel_id is None else self.config.action_timeout
        try:
            item = await self._wait_for_action_or_wake(timeout=timeout)
            if item is not None:
                action, data = item
                await self.action_handler.handle_disconnected_action(action, data)
        except TimeoutError:
            pass
        except Exception as e:
            log.error(f"[PLAYER] Error in disconnected state handler: {e}", exc_info=True)

    async def _handle_idle_state(self, voice: discord.VoiceClient) -> bool:
        """Logic when voice is connected but nothing is playing."""
        try:
            item = await self._wait_for_action_or_wake(timeout=self.config.action_timeout)
            if item is None:
                # Woken directly by state transition (e.g. IDLE -> PLAYING)
                return self.radio.status != RadioState.PLAYING
            action, data = item
            self.voice_manager.solitary_start = None
            return await self.action_handler.handle_idle_action(action, data, voice)
        except TimeoutError:
            return True

    def _is_stream_url_stale(self, song: Song) -> bool:
        if not song or not song.stream_url:
            return True
        if song.stream_resolved_at is None:
            return False
        return (time.monotonic() - song.stream_resolved_at) > self.STREAM_URL_MAX_AGE_SECONDS

    async def _start_playback(self, voice: discord.VoiceClient):
        """Prepares, buffers and starts audio streaming for the upcoming song."""
        self.prefetcher.reset()

        # 1. Queue popping & Song Selection via QueueManager
        if not self.radio.current_song or not self.radio.is_seeking:
            next_song, should_replay = self.radio.queue_manager.select_next(self.radio.current_song)
            if should_replay and next_song is not None:
                log.info(f"[PLAYER] Loop Mode active. Replaying: {next_song.title}")
                self.radio.is_seeking = True
                self.radio.seek_position = 0
            elif next_song is not None:
                self.radio.current_song = next_song
            else:
                if voice and voice.is_playing():
                    log.warning("[PLAYER] Queue empty but voice still playing. Delaying IDLE state.")
                    await asyncio.sleep(1.0)
                    return

                log.info("[PLAYER] Queue exhausted; transitioning to IDLE.")
                self.radio.status = RadioState.IDLE
                self.radio.current_song = None
                self.radio.queue_manager.reset_navigation()
                await self.update_ui(None)
                return

        song = self.radio.current_song
        if song is None:
            self.radio.status = RadioState.IDLE
            return
        self.radio.status = RadioState.BUFFERING
        # Run BUFFERING UI update concurrently with source resolution so playback starts faster
        buffering_ui_task = self.radio.create_task(self.update_ui(song), name="ui_buffering")

        if self.radio.is_seeking and song and song.is_external and self._is_stream_url_stale(song):
            log.info(f"[PLAYER] Re-resolving stale stream for: {song.title}")
            song.stream_url = None
            song.stream_resolved_at = None

        self.radio.is_seeking = False

        # 2. Source resolution (Local Cache vs Stream URL)
        source_path = await self.source_factory.resolve_source(song, update_ui_callback=self.update_ui)
        if not self.config.ephemeral_cache and song.is_external and not await asyncio.to_thread(self.radio.is_cached, song):
            await self.radio.start_cache_download(song)

        if not buffering_ui_task.done():
            await buffering_ui_task

        if not source_path:
            log.error(f"[PLAYER] Could not resolve playable audio source for: {song.title if song else 'Unknown'}")
            self.radio.current_song = None
            self.radio.status = RadioState.IDLE
            await self.update_ui(None)
            return

        loop = asyncio.get_running_loop()
        self.history_recorded = False
        self.playback_start_time = loop.time()

        self.radio.track_start_offset = self.radio.seek_position or 0.0
        self.radio.seek_position = None

        done = asyncio.Event()
        playback_error: list[Exception] = []

        def after_playing(error):
            if error:
                err_msg = str(error)
                if "read of closed file" not in err_msg.lower():
                    playback_error.append(error)
                    log.error(
                        f"[PLAYER] Playback error for '{song.title}': {error}",
                        exc_info=error if isinstance(error, BaseException) else None,
                    )
                else:
                    log.debug(f"[PLAYER] Suppressed noise: {err_msg}")
            self.bot.loop.call_soon_threadsafe(done.set)

        if voice.is_playing() or voice.is_paused():
            voice.stop()
            await asyncio.sleep(0.05)

        self.radio.track_start_time = loop.time()
        self.radio.status = RadioState.PLAYING

        # 3. Create FFmpeg audio source
        audio_source = self.source_factory.create_ffmpeg_source(
            source_path=source_path,
            song=song,
            track_start_offset=self.radio.track_start_offset,
            volume=self.radio.volume
        )

        voice.play(audio_source, after=after_playing)
        log.info(f"[PLAYER] Started playing: {song.uploader} - {song.title} ({song.duration}s)")
        playing_ui_task = self.radio.create_task(self.update_ui(song), name="ui_playing")

        # 4. Monitor playback and action queue
        try:
            await self._playback_monitor_loop(voice, song, done)
        finally:
            if not playing_ui_task.done():
                results = await asyncio.gather(playing_ui_task, return_exceptions=True)
                for res in results:
                    if isinstance(res, BaseException) and not isinstance(res, asyncio.CancelledError):
                        log.error(f"[UI] Playing UI task failed: {res}", exc_info=res)

        try:
            await asyncio.wait_for(done.wait(), timeout=3.0)
        except TimeoutError:
            log.warning(f"[PLAYER] Playback thread for \"{song.title}\" did not exit within 3s. Forcing cleanup.")

        played_seconds = max(0.0, self.radio.elapsed_seconds - self.radio.track_start_offset)
        ended_early = (
            not self.radio.is_seeking
            and not self.radio.is_navigating
            and self.radio.status == RadioState.PLAYING
            and song.duration > 10
            and (self.radio.elapsed_seconds < song.duration - 5)
        )
        stderr_buf = getattr(audio_source, "_stderr_buffer", None)
        stderr_tail = stderr_buf.get_tail() if stderr_buf and hasattr(stderr_buf, "get_tail") else ""

        if not done.is_set():
            log.info(f"[PLAYER] Monitor loop broke or timed out: {song.title}")
        elif playback_error:
            log.warning(f"[PLAYER] Track ended due to playback error: {song.title} ({playback_error[0]})")
        elif ended_early:
            log.warning(
                f"[PLAYER] Track ended unexpectedly early: '{song.title}' "
                f"(played={played_seconds:.1f}s, elapsed={self.radio.elapsed_seconds:.1f}s/{song.duration}s)"
            )
        else:
            log.info(f"[PLAYER] Track finished normally: {song.title}")

        if stderr_tail:
            if playback_error or ended_early:
                log.warning(f"[FFMPEG] stderr for '{song.title}': {stderr_tail}")
            else:
                log.debug(f"[FFMPEG] stderr tail for '{song.title}': {stderr_tail}")

        if not self.radio.is_seeking:
            self.radio.track_start_offset = 0.0
            if self.config.ephemeral_cache:
                await asyncio.to_thread(self.radio.delete_cache_file, song)
        self.radio.track_start_time = None
        audio_source.cleanup()

    async def _playback_monitor_loop(self, voice: discord.VoiceClient, song: Song, done: asyncio.Event):
        """Listens for user actions and triggers pre-buffering while a track is playing."""
        action_event = self.radio._action_event

        while not done.is_set():
            try:
                if await self.voice_manager.check_solitary_timeout(voice):
                    break

                # Drain any queued actions first without risking lost dequeued items
                broke_on_action = False
                while not self.radio.action_queue.empty():
                    action, data = self.radio.action_queue.get_nowait()
                    if await self.action_handler.handle_playback_action(action, data, voice, song):
                        broke_on_action = True
                        break
                if broke_on_action or done.is_set():
                    break

                action_event.clear()
                if not self.radio.action_queue.empty():
                    continue

                # Delayed History Recording (after 10% or 15s)
                if not self.history_recorded and not self.radio.is_navigating and song:
                    elapsed_total = self.radio.elapsed_seconds
                    threshold = min(15.0, (song.duration * 0.1) if song.duration > 0 else 15.0)
                    if elapsed_total >= threshold:
                        log.info(f"[HISTORY] Recording track after threshold: {song.title}")
                        await asyncio.to_thread(self.radio.history_manager.add, song)
                        self.history_recorded = True

                # Gapless Pre-buffering trigger (start immediately once track begins playing)
                next_song = self.radio.queue_manager.peek_next()
                if song and not self.prefetcher.prefetched_song and next_song and next_song != song:
                    self.prefetcher.trigger_prefetch(next_song)

                await self._wait_for_done_or_action(done, action_event)
            except TimeoutError:
                continue

    async def _wait_for_done_or_action(self, done: asyncio.Event, action_event: asyncio.Event):
        """Waits until either playback finishes or an action wakes the loop, cleanly draining cancelled waiters."""
        if done.is_set() or action_event.is_set() or not self.radio.action_queue.empty():
            return
        done_task = asyncio.create_task(done.wait())
        action_wait_task = asyncio.create_task(action_event.wait())
        try:
            _, pending = await asyncio.wait(
                [done_task, action_wait_task],
                return_when=asyncio.FIRST_COMPLETED,
                timeout=self.config.action_timeout,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        except asyncio.CancelledError:
            for task in (done_task, action_wait_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(done_task, action_wait_task, return_exceptions=True)
            raise
