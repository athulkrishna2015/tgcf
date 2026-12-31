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

The check is GLOBAL across destinations: a file known in any one
destination channel is not forwarded into any other (keep earliest copy
overall). The dest_id in each line is provenance only, and lets the
runner compute cross-channel overlap from a seeded index.

The identity definition MUST stay in sync with dedupe_channels.py in
the tgcf-runner repo, which seeds/rewrites the index from full
destination scans. tgcf itself only appends hashes for messages it
sends, so a crash loses at most the in-flight batch (same bound as the
offset commits). The check is a local lookup: no Telegram API calls,
so it cannot trigger flood waits.
"""

import glob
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
    """Identity hashes for a media_key tuple: primary (media id),
    fallback (file properties, caption ignored -- match the file, not
    the caption), and the legacy caption-inclusive fallback so index
    lines seeded before the caption was dropped still match."""
    if key is None:
        return ()
    primary = key[:2]
    legacy = (key[0],) + key[2:]
    if key[0] == "other":
        parts = (primary, legacy)
    else:
        fallback = (key[0],) + key[2:-1]  # drop caption hash (last field)
        parts = (primary, fallback, legacy)
    return tuple(
        hashlib.sha256(repr(part).encode()).hexdigest()[:16] for part in parts
    )


def message_hashes(msg):
    return key_hashes(media_key(msg))


class DedupeIndex:
    """Global set of known media hashes, append-only on disk."""

    def __init__(self, path):
        # path is the legacy single-file index (dedupe-index.log, lines
        # "<dest> <hash>"). The index is split per destination into
        # dedupe-index-<dest>.log siblings (hash-only lines) because the
        # single file outgrew GitHub's 100 MB file limit. Load both.
        self.path = path
        self.known = set()  # hashes known in ANY destination
        self.skipped = 0
        files = []
        if path:
            files.append(path)
            files += sorted(glob.glob(os.path.join(
                os.path.dirname(path) or ".", "dedupe-index-*.log")))
        loaded = 0
        for fn in files:
            if not os.path.exists(fn):
                continue
            loaded += 1
            with open(fn, encoding="utf-8") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) == 1:
                        self.known.add(parts[0])
                    elif len(parts) == 2:
                        self.known.add(parts[1])
                    # else: tolerate a torn last line from a crash
        logging.info(
            f"Dedupe index: {len(self.known)} hashes from {loaded} file(s)"
        )

    @property
    def enabled(self):
        return bool(self.path)

    def seen(self, dest, msg):
        """True if this media is known in ANY destination. Text never matches."""
        if not self.enabled:
            return False
        hashes = message_hashes(msg)
        if not hashes:
            return False
        return any(h in self.known for h in hashes)

    def add(self, dest, msg):
        """Record media as present in dest (call after a successful send)."""
        if not self.enabled:
            return
        hashes = message_hashes(msg)
        if not hashes:
            return
        dest = int(dest)
        new = [h for h in hashes if h not in self.known]
        if not new:
            return
        self.known.update(new)
        target = os.path.join(
            os.path.dirname(self.path) or ".", f"dedupe-index-{dest}.log")
        with open(target, "a", encoding="utf-8") as f:
            for h in new:
                f.write(f"{h}\n")
            f.flush()
            os.fsync(f.fileno())


_INDEX = None


def get_index():
    """Process-wide index, loaded once from TGCF_DEDUPE_INDEX (or disabled)."""
    global _INDEX
    if _INDEX is None:
        _INDEX = DedupeIndex(os.environ.get("TGCF_DEDUPE_INDEX") or None)
    return _INDEX
