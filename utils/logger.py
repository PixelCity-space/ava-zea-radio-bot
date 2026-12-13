import copy
import io
import logging
import os
import sys
import threading
from contextlib import suppress
from logging.handlers import RotatingFileHandler

from colorama import Fore, Style, init

# Ensure standard console streams handle UTF-8 cleanly on Windows without charmap encoding errors
if sys.platform == "win32":
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            with suppress(Exception):
                stream.reconfigure(encoding="utf-8", errors="replace")

init(autoreset=True)

class ColoredFormatter(logging.Formatter):
    LEVEL_COLORS = {
        logging.DEBUG: Fore.CYAN,
        logging.INFO: Fore.GREEN,
        logging.WARNING: Fore.YELLOW,
        logging.ERROR: Fore.RED,
        logging.CRITICAL: Fore.RED + Style.BRIGHT,
    }

    def format(self, record):
        # Create a shallow copy so mutations do not leak to other handlers (e.g. RotatingFileHandler)
        record_copy = copy.copy(record)
        color = self.LEVEL_COLORS.get(record_copy.levelno, Fore.WHITE)
        record_copy.levelname = f"{color}{record_copy.levelname}{Style.RESET_ALL}"
        if record_copy.levelno >= logging.WARNING:
            msg = record_copy.getMessage()
            record_copy.msg = f"{Style.BRIGHT}{msg}{Style.RESET_ALL}"
            record_copy.args = ()
        return super().format(record_copy)

log = logging.getLogger("RadioBot")

def setup_logging(
    level_name: str = "INFO", 
    instance_name: str = "", 
    max_bytes: int = 10 * 1024 * 1024, 
    backup_count: int = 5
):
    if not isinstance(level_name, str) or not level_name.strip():
        raise ValueError(f"Configuration error: invalid log level {level_name!r}.")
    level = logging.getLevelNamesMapping().get(level_name.strip().upper())
    if level is None:
        raise ValueError(f"Configuration error: unknown log level {level_name!r}.")
    log.setLevel(level)
    log.propagate = False

    inst = instance_name or os.getenv("INSTANCE_NAME", "")
    target_log_file = f"data/{inst}_radio.log" if inst else "data/radio.log"
    os.makedirs(os.path.dirname(os.path.abspath(target_log_file)), exist_ok=True)

    discord_log = logging.getLogger("discord")
    discord_log.propagate = False
    discord_level = logging.INFO if level <= logging.INFO else level
    discord_log.setLevel(discord_level)

    asyncio_log = logging.getLogger("asyncio")
    asyncio_log.propagate = False
    asyncio_log.setLevel(logging.DEBUG if level == logging.DEBUG else logging.WARNING)

    # Cleanly remove and close existing handlers to avoid duplicates or leaks
    for logger in (log, discord_log, asyncio_log):
        for h in list(logger.handlers):
            logger.removeHandler(h)
            with suppress(Exception):
                h.close()

    inst_tag = f"[{inst}] " if inst else ""

    # Rotating File Handler
    if not os.getenv("MANAGED_LOGGING"):
        file_handler = RotatingFileHandler(
            target_log_file, 
            maxBytes=max_bytes, 
            backupCount=backup_count, 
            encoding="utf-8"
        )
        file_handler.setFormatter(logging.Formatter(f"%(asctime)s {inst_tag}[%(levelname)s] %(message)s"))
        log.addHandler(file_handler)

    # Console Handler
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(ColoredFormatter(f"%(asctime)s {inst_tag}[%(levelname)s] %(message)s", "%H:%M:%S"))
    log.addHandler(console_handler)

    # Route discord and asyncio logger events to the same handlers
    for h in log.handlers:
        discord_log.addHandler(h)
        asyncio_log.addHandler(h)


def install_exception_hooks():
    """Routes uncaught thread exceptions into the RadioBot logger."""
    def _thread_excepthook(args: threading.ExceptHookArgs):
        if issubclass(args.exc_type, SystemExit):
            return
        thread_name = args.thread.name if args.thread else "unknown"
        log.critical(
            f"[THREAD] Unhandled exception in thread '{thread_name}': {args.exc_value}",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback) if args.exc_value is not None else None,
        )

    threading.excepthook = _thread_excepthook

