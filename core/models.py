import asyncio
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Song:
    path: str  # The playback URL or file path
    title: str | None = None
    uploader: str | None = None
    duration: int = 0
    thumbnail_url: str | None = None
    webpage_url: str | None = None
    source: str | None = None
    requested_by: str | None = None  # Mention string or name
    user_id: str | None = None       # Snowflake ID for stats
    played_at: str | None = None     # Timestamp when it was played
    
    # Internal state
    is_resolving: bool = False
    is_external: bool = False
    stream_url: str | None = None
    http_headers: dict[str, str] | None = None
    stream_resolved_at: float | None = field(default=None, repr=False, compare=False)
    _resolve_event: asyncio.Event | None = field(default=None, repr=False, compare=False)

    @property
    def resolve_event(self) -> asyncio.Event:
        if self._resolve_event is None:
            self._resolve_event = asyncio.Event()
            if not self.is_resolving:
                self._resolve_event.set()
        return self._resolve_event

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Song":
        """Factory method to create a Song object from a dictionary."""
        raw_path = data.get("path") or data.get("url")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError(f"Song dictionary requires a non-empty 'path' or 'url', got: {data!r}")
        uploader = data.get("uploader") or data.get("artist") or data.get("channel")
        
        return cls(
            title=data.get("title"),
            path=raw_path,
            uploader=uploader,
            duration=max(0, int(data.get("duration") or 0)),
            thumbnail_url=data.get("thumbnail_url") or data.get("thumbnail"),
            webpage_url=data.get("webpage_url"),
            source=data.get("source"),
            requested_by=data.get("requested_by"),
            user_id=data.get("user_id"),
            is_resolving=data.get("is_resolving", False),
            is_external=data.get("is_external", False),
            stream_url=data.get("stream_url"),
            http_headers=data.get("http_headers"),
            played_at=data.get("played_at")
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert back to dict."""
        d = dict(self.__dict__)
        d.pop("_resolve_event", None)
        d.pop("stream_resolved_at", None)
        return d
    
    def update(self, data: dict[str, Any]):
        """Update fields from a dictionary with priority mapping."""
        # 1. Direct field mapping
        for key, value in data.items():
            if hasattr(self, key) and value is not None and key not in ("_resolve_event", "stream_resolved_at"):
                current = getattr(self, key)
                is_placeholder = False
                if isinstance(current, str):
                    is_placeholder = current in ["...", ""] or (current.startswith("[") and "]" in current)
                
                if current in [None, 0] or is_placeholder or self.is_resolving or key == "stream_url":
                    setattr(self, key, value)
                    if key == "stream_url":
                        self.stream_resolved_at = time.monotonic()

        # 2. Logic-based mapping for uploader
        new_uploader = data.get("uploader") or data.get("artist") or data.get("channel")
        if new_uploader and (self.uploader in [None, "...", ""]):
            self.uploader = new_uploader
        
        # 3. Path/URL mapping
        new_path = data.get("path") or data.get("url")
        if new_path and (self.path in [None, ""]):
            self.path = new_path

        if not self.is_resolving and self._resolve_event is not None:
            self._resolve_event.set()

    def cache_to_db(self, db, local_path: str | None = None):
        """Persists the song metadata to SQLite cache using the provided Database instance."""
        if not self.path or not self.path.strip() or not db:
            return
        db.set_cache(
            url=self.path,
            title=self.title or "",
            uploader=self.uploader or "Unknown",
            duration=self.duration,
            thumbnail_url=self.thumbnail_url or "",
            local_path=local_path
        )
