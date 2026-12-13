import asyncio

import discord
from discord.ext import commands

from cogs import COGS
from core.actions import RadioState
from core.state import RadioManager
from services.audio_player import RadioPlayer
from services.command_service import CommandService
from ui.icons import Icons
from ui.manager import UIManager
from ui.theme import Theme
from utils.logger import log


class RadioBot(commands.Bot):
    def __init__(self, config, instance_name: str = ""):
        self.config = config
        self.instance_name = instance_name
        
        # Setup UI Icons and Theme
        Icons.setup(config)
        Theme.init_theme(config)

        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True

        super().__init__(
            command_prefix=config.command_prefix,
            intents=intents,
            help_command=None,
            max_messages=100,
            member_cache_flags=discord.MemberCacheFlags(voice=True, joined=False),
        )

        # Core State & Services
        self.radio = RadioManager(config, instance_name=instance_name)
        self.command_service = CommandService(self.radio)
        
        # Clear ephemeral cache on startup if enabled
        if config.ephemeral_cache:
            log.info("[CACHE] Ephemeral cache enabled. Performing startup cleanup...")
            self.radio.clear_cache()
            
        self.ui_manager = UIManager(self, config, self.radio)
        self.player = RadioPlayer(
            self, config, self.radio,
            update_ui_callback=self.ui_manager.update_now_playing,
            refresh_ui_callback=self.ui_manager.refresh_all_uis,
            cleanup_ui_callback=self.ui_manager.force_new_embed
        )

        self.bg_tasks: list[asyncio.Task] = []

    @staticmethod
    def _handle_loop_exception(loop: asyncio.AbstractEventLoop, context: dict):
        exc = context.get("exception")
        msg = context.get("message", "Unhandled asyncio loop exception")
        if exc:
            log.error(f"[ASYNCIO] {msg}: {exc}", exc_info=(type(exc), exc, exc.__traceback__))
        else:
            log.error(f"[ASYNCIO] {msg} | context={context}")

    async def setup_hook(self):
        """Called automatically when bot initializes before connecting to gateway."""
        asyncio.get_running_loop().set_exception_handler(self._handle_loop_exception)

        # 1. Clear old global commands from tree to avoid duplication/leakage across instances
        self.tree.clear_commands(guild=None)

        # 2. Load all Cogs (fail fast if any extension is broken)
        for cog_ext in COGS:
            try:
                await self.load_extension(cog_ext)
                log.info(f"[EXTENSION] Loaded {cog_ext}")
            except Exception as e:
                log.critical(f"[EXTENSION] Failed to load {cog_ext}: {e}", exc_info=True)
                raise

        # 3. Start background monitoring tasks
        if not self.radio.task:
            self.radio.task = self.radio.create_task(self.player.run_loop(), name="player_run_loop")
            self.bg_tasks.append(self.radio.task)

        self.bg_tasks.append(self.radio.create_task(self._embed_refresh_loop(), name="embed_refresh_loop"))
        self.bg_tasks.append(self.radio.create_task(self._progress_update_loop(), name="progress_update_loop"))
        self.bg_tasks.append(self.radio.create_task(self._cache_cleanup_loop(), name="cache_cleanup_loop"))

    async def _cache_cleanup_loop(self):
        await self.wait_until_ready()
        while not self.is_closed():
            await asyncio.sleep(3600)
            try:
                await self.radio.cleanup_cache_async()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.error(f"[CACHE] Periodic cleanup failed: {e}", exc_info=True)

    async def _embed_refresh_loop(self):
        await self.wait_until_ready()
        while not self.is_closed():
            await asyncio.sleep(self.config.embed_refresh_minutes * 60)
            try:
                await self.ui_manager.force_new_embed()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.error(f"[UI] Periodic embed refresh failed: {e}", exc_info=True)

    async def _progress_update_loop(self):
        await self.wait_until_ready()
        while not self.is_closed():
            await asyncio.sleep(self.config.progress_update_seconds)
            # Only trigger progress UI update when actually playing
            if self.radio.status == RadioState.PLAYING and self.radio.now_playing_message:
                try:
                    await self.ui_manager.update_progress()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.warning(f"[UI] Progress update failed: {e}", exc_info=True)

    async def close(self):
        """Graceful shutdown logic."""
        log.info(f"Cleaning up {len(self.bg_tasks)} background tasks...")
        for task in self.bg_tasks:
            if not task.done():
                task.cancel()
        
        if self.bg_tasks:
            results = await asyncio.gather(*self.bg_tasks, return_exceptions=True)
            for res in results:
                if isinstance(res, BaseException) and not isinstance(res, asyncio.CancelledError):
                    log.error(f"[SHUTDOWN] Background task exited with error: {res}", exc_info=res)

        if hasattr(self.radio, 'close'):
            await self.radio.close()
            
        await super().close()
