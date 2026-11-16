"""Small atomic JSON store for the user's own notes on companies."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile
from threading import RLock


SCHEMA_VERSION = 1
STATUSES = ("researching", "own", "set_aside")
MAX_NOTE_LENGTH = 4000
MAX_TAGS = 8
MAX_TAG_LENGTH = 24
MAX_COMPANIES = 5000
_TICKER_PATTERN = re.compile(r"^[A-Z0-9.^=\-]{1,20}$")


class CompanyNoteStore:
    """Persist one status, a few tags and a note per ticker, outside indexed history."""

    def __init__(self, path: Path, clock=None):
        self.path = Path(path)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = RLock()

    def all(self) -> dict[str, dict]:
        with self._lock:
            return deepcopy(self._load()["notes"])

    def set(self, ticker: str, status=None, tags=None, note=None) -> dict | None:
        """Replace a ticker's entry; an entry with nothing in it is removed."""
        ticker = _normalize_ticker(ticker)
        status = str(status or "").strip().lower()
        if status and status not in STATUSES:
            raise ValueError(f"Unknown status: {status}")
        note = str(note or "").strip()
        if len(note) > MAX_NOTE_LENGTH:
            raise ValueError(f"Notes are limited to {MAX_NOTE_LENGTH} characters")
        cleaned_tags = _clean_tags(tags)
        with self._lock:
            document = self._load()
            notes = document["notes"]
            if not (status or cleaned_tags or note):
                notes.pop(ticker, None)
                self._save(document)
                return None
            if ticker not in notes and len(notes) >= MAX_COMPANIES:
                raise ValueError(f"Notes are limited to {MAX_COMPANIES} companies")
            entry = {
                "status": status,
                "tags": cleaned_tags,
                "note": note,
                "updated_at": self.clock().astimezone(timezone.utc).isoformat(),
            }
            notes[ticker] = entry
            self._save(document)
            return deepcopy(entry)

    def _load(self) -> dict:
        if not self.path.exists():
            return {"schema_version": SCHEMA_VERSION, "notes": {}}
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(f"Unable to read company notes: {error}") from error
        if (
            not isinstance(document, dict)
            or document.get("schema_version") != SCHEMA_VERSION
            or not isinstance(document.get("notes"), dict)
        ):
            raise ValueError("Company notes file has an unsupported format")
        return document

    def _save(self, document: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=self.path.parent,
                prefix=f".{self.path.name}.", suffix=".tmp", delete=False,
            ) as handle:
                json.dump(document, handle, indent=2, sort_keys=True)
                handle.write("\n")
                temporary_path = Path(handle.name)
            os.replace(temporary_path, self.path)
        except OSError as error:
            raise ValueError(f"Unable to save company notes: {error}") from error
        finally:
            if temporary_path is not None and temporary_path.exists():
                temporary_path.unlink()


def _normalize_ticker(ticker: str) -> str:
    normalized = str(ticker or "").strip().upper()
    if not _TICKER_PATTERN.fullmatch(normalized):
        raise ValueError("Ticker contains unsupported characters")
    return normalized


def _clean_tags(tags) -> list[str]:
    if tags is None:
        return []
    if isinstance(tags, str):
        tags = tags.split(",")
    if not isinstance(tags, list):
        raise ValueError("Tags must be a list")
    cleaned: list[str] = []
    for tag in tags:
        value = " ".join(str(tag or "").split()).lower()
        if not value or value in cleaned:
            continue
        if len(value) > MAX_TAG_LENGTH:
            raise ValueError(f"Tags are limited to {MAX_TAG_LENGTH} characters")
        cleaned.append(value)
    if len(cleaned) > MAX_TAGS:
        raise ValueError(f"A company can carry at most {MAX_TAGS} tags")
    return cleaned
