from ui.i18n import t
from ui.icons import Icons
from utils.logger import log

_FEEDBACK_ICON_ATTRS = {
    # --- Errors ---
    "no_permission": "ERROR",
    "admin_only": "ERROR",
    "error_generic": "ERROR",
    "error_resolve": "ERROR",
    "no_playing_error": "ERROR",
    "no_current_track": "ERROR",
    # --- Warnings ---
    "not_in_same_voice": "WARNING",
    "cannot_pause_stopped": "WARNING",
    "cannot_seek_stopped": "WARNING",
    "vol_range_error": "WARNING",
    "format_error": "WARNING",
    "too_long": "WARNING",
    "cooldown_error": "WARNING",
    "nothing_playing": "WARNING",
    "invalid_number": "WARNING",
    "empty": "WARNING",
    "no_next_track": "WARNING",
    "no_prev_track": "WARNING",
    "wrong_channel_error": "WARNING",
    # --- Status Messages ---
    "now_playing": "HEADPHONES",
    "paused": "PAUSE",
    "stopped": "STOP",
    "buffering": "BUFFERING",
    "idle": "IDLE",
    "idle_status": "IDLE",
    "resolving_link": "",
    # --- Headers / Titles ---
    "help_title": "HELP",
    "search_results_title": "SEARCH",
    "library_label": "FOLDER_HEART",
    "history_label": "HISTORY",
    "queue_label": "QUEUE",
    "system_sync": "SYNC",
    "system_settings": "GEAR",
    "standby_mode": "STANDBY",
    # --- Field Labels ---
    "uploader": "",
    "title": "",
    "duration": "",
    "source": "",
    "tuned_by": "",
    "unknown": "",
    # --- Processing / Waiting ---
    "search_processing": "SEARCH",
    "syncing": "SYNC",
    "severing": "DISCONNECT",
    "resuming": "PLAY",
    "forwarding": "NEXT",
    "backing": "BACK",
    "jumping": "SEEK",
    "restarting": "SYNC",
    # --- Success / Confirmation ---
    "weblink_added": "SUCCESS",
    "vol_set": "SUCCESS",
    "added_to_fav": "HEART_PLUS",
    "removed_from_fav": "HEART_MINUS",
    "added_all_to_queue": "SUCCESS",
    "cleared_favorites": "SWEEP",
    "cleared_history": "SWEEP",
    "queue_shuffled": "SWEEP",
    "resuming_feedback": "PLAY",
    "pausing": "PAUSE",
    "stopping": "STOP",
    "loop_enabled": "REPEAT",
    "loop_disabled": "SUCCESS",
    "loop_queue_enabled": "REPEAT",
    "loop_queue_disabled": "SUCCESS",
}


def get_feedback(key: str, **kwargs) -> str:
    """Returns a translated UI feedback string prefixed with its domain icon."""
    icon_attr = _FEEDBACK_ICON_ATTRS.get(key, "")
    # Resolve from Icons dynamically so Icons.setup(config) updates take effect after import.
    emoji = getattr(Icons, icon_attr, "") if icon_attr else ""
    text = t(key, **kwargs)

    if not text:
        log.warning(f"[UI] Missing translation key for feedback: {key}")
        return f"{emoji} {key}".strip()

    return f"{emoji} {text}".strip()

