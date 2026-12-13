import asyncio
import random

import discord

from core.actions import RadioState
from core.models import Song
from ui.i18n import t
from utils.logger import log


class PresenceManager:
    """Synchronizes bot presence activity and voice channel status with playback state."""

    def __init__(self, bot: discord.Client, config, radio):
        self.bot = bot
        self.config = config
        self.radio = radio
        self._last_presence_sig = None
        self._last_voice_status = None
        self._presence_task: asyncio.Task | None = None
        self._pending_update: tuple[Song | None, int | None] | None = None
        self._warned_forbidden_channels: set[int] = set()

    def reset_voice_status_cache(self):
        """Clears cached voice channel status signature so the next sync updates unconditionally."""
        self._last_voice_status = None

    def schedule(self, song: Song | None, force_channel_id: int | None = None):
        """Schedules presence and voice status updates off the UI lock with latest-wins coalescing."""
        self._pending_update = (song, force_channel_id)
        if self._presence_task and not self._presence_task.done():
            return

        async def _run():
            try:
                while self._pending_update is not None:
                    p_song, p_chan_id = self._pending_update
                    self._pending_update = None
                    await self.update(p_song, force_channel_id=p_chan_id)
            except asyncio.CancelledError:
                pass

        self._presence_task = self.radio.create_task(_run(), name="ui_presence_sync")

    async def update(self, song: Song | None, force_channel_id: int | None = None):
        """Updates both bot presence and voice channel status concurrently with deduplication."""
        await asyncio.gather(
            self.update_presence(song),
            self.update_channel_status(song, force_channel_id=force_channel_id),
        )

    async def update_presence(self, song: Song | None):
        """Updates the Discord bot's presence activity based on current RadioState."""
        try:
            if self.radio.status == RadioState.PLAYING and song:
                current_sig = f"PLAYING:{song.title}"
                if current_sig != self._last_presence_sig:
                    activity = discord.Activity(
                        type=discord.ActivityType.listening,
                        name=song.title or t("unknown"),
                    )
                    await self.bot.change_presence(activity=activity)
                    self._last_presence_sig = current_sig
                return

            if self.radio.status == RadioState.PAUSED:
                msg_src = t("holding_rhythm")
            elif self.radio.status == RadioState.IDLE:
                msg_src = t("waiting_melody")
            else:
                msg_src = t("at_command")

            final_msg = random.choice(msg_src) if isinstance(msg_src, list) else msg_src
            current_sig = f"{self.radio.status.name}:{final_msg}"
            if current_sig != self._last_presence_sig:
                await self.bot.change_presence(activity=discord.Game(name=final_msg))
                self._last_presence_sig = current_sig
        except Exception as e:
            log.warning(f"[UI] Presence update failed: {e}", exc_info=True)

    async def update_channel_status(self, song: Song | None, force_channel_id: int | None = None):
        """Updates the connected Voice Channel's status text when enabled in config."""
        if not self.config.update_voice_status:
            return

        target_id = force_channel_id or self.radio.voice_channel_id
        try:
            if not target_id:
                return

            channel = self.bot.get_channel(target_id)
            if not channel:
                channel = await self.bot.fetch_channel(target_id)

            if not channel or not isinstance(channel, discord.VoiceChannel):
                return

            if self.radio.status == RadioState.PLAYING and song:
                status_text = t("channel_status_playing", TITLE=song.title)
            else:
                status_text = None

            status_sig = (target_id, status_text)
            if status_sig == self._last_voice_status:
                return

            current_status = getattr(channel, "status", "UNKNOWN_ATTR")
            if current_status == "UNKNOWN_ATTR" or current_status != status_text:
                await channel.edit(status=status_text)
            self._last_voice_status = status_sig
        except discord.Forbidden as e:
            if target_id and target_id not in self._warned_forbidden_channels:
                self._warned_forbidden_channels.add(target_id)
                log.warning(f"[UI] Missing permission to update voice channel status for {target_id}: {e}")
        except Exception as e:
            log.warning(f"[UI] Voice channel status update failed for {target_id}: {e}", exc_info=True)

