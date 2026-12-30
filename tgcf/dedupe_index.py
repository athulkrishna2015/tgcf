"""Pre-forward duplicate check backed by a hashed media index.

Enabled by setting TGCF_DEDUPE_INDEX to a file path. The file is an
append-only log, one line per known media identity:

    <dest_id> <hash16>

Each file contributes two hashes: a primary identity (media kind +
document/photo id, preserved when Telegram re-sends the same media) and
a fallback identity (kind + mime/size/name/duration/caption hash for
documents, kind + sizes/caption hash for photos) which also matches
re-uploaded copies of the same file. Only hashes are stored, never file
names or captions, so the index is safe to keep in a public repo.

The identity definition MUST stay in sync with dedupe_channels.py in
the tgcf-runner repo, which seeds/rewrites the index from full
destination scans. tgcf itself only appends hashes for messages it
sends, so a crash loses at most the in-flight batch (same bound as the
offset commits). The check is a local lookup: no Telegram API calls,
so it cannot trigger flood waits.
"""

import hashlib
import logging
import os

from telethon.tl.types import (
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeVideo,
)


def media_key(msg):
    """Stable identity for a media message, or None for text-only."""
    media = getattr(msg, "media", None)
    if media is None:
        return None
    doc = getattr(media, "document", None)
    if doc is not None:
        name = ""
        extra = ""
        for attr in doc.attributes or []:
            if isinstance(attr, DocumentAttributeFilename):
                name = attr.file_name or ""
            elif isinstance(attr, (DocumentAttributeVideo, DocumentAttributeAudio)):
                extra = f"{getattr(attr, 'duration', '')}x{getattr(attr, 'w', '')}x{getattr(attr, 'h', '')}"
        cap = hashlib.sha256((msg.text or "").encode()).hexdigest()[:16]
        return ("doc", doc.id, doc.mime_type, doc.size, name, extra, cap)
    photo = getattr(media, "photo", None)
    if photo is not None:
        sizes = tuple(sorted((s.w, s.h, getattr(s, "size", 0)) for s in photo.sizes if hasattr(s, "w")))
        cap = hashlib.sha256((msg.text or "").encode()).hexdigest()[:16]
        return ("photo", photo.id, sizes, cap)
    return ("other", type(media).__name__, hashlib.sha256((msg.text or "").encode()).hexdigest())


def key_hashes(key):
    """Primary + fallback identity hashes for a media_key tuple."""
    if key is None:
        return ()
    primary = key[:2]
    fallback = (key[0],) + key[2:]
    return tuple(
        hashlib.sha256(repr(part).encode()).hexdigest()[:16]
        for part in (primary, fallback)
    )


def message_hashes(msg):
    return key_hashes(media_key(msg))


class DedupeIndex:
    """Per-destination set of known media hashes, append-only on disk."""

    def __init__(self, path):
        self.path = path
        self.known = {}  # dest_id (int) -> set of hash strings
        self.skipped = 0
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) != 2:
                        continue  # tolerate a torn last line from a crash
                    try:
                        dest = int(parts[0])
                    except ValueError:
                        continue
                    self.known.setdefault(dest, set()).add(parts[1])
        total = sum(len(v) for v in self.known.values())
        logging.info(
            f"Dedupe index: {total} hashes for {len(self.known)} destinations"
        )

    @property
    def enabled(self):
        return bool(self.path)

    def seen(self, dest, msg):
        """True if this media is already known in dest. Text never matches."""
        if not self.enabled:
            return False
        hashes = message_hashes(msg)
        if not hashes:
            return False
        known = self.known.get(int(dest), ())
        return any(h in known for h in hashes)

    def add(self, dest, msg):
        """Record media as present in dest (call after a successful send)."""
        if not self.enabled:
            return
        hashes = message_hashes(msg)
        if not hashes:
            return
        dest = int(dest)
        known = self.known.setdefault(dest, set())
        new = [h for h in hashes if h not in known]
        if not new:
            return
        known.update(new)
        with open(self.path, "a", encoding="utf-8") as f:
            for h in new:
                f.write(f"{dest} {h}\n")
            f.flush()
            os.fsync(f.fileno())


_INDEX = None


def get_index():
    """Process-wide index, loaded once from TGCF_DEDUPE_INDEX (or disabled)."""
    global _INDEX
    if _INDEX is None:
        _INDEX = DedupeIndex(os.environ.get("TGCF_DEDUPE_INDEX") or None)
    return _INDEX
