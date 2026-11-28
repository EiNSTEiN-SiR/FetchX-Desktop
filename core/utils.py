"""Small, dependency-free helpers shared by the FetchX core modules.

Everything here is pure (or nearly so) so it can be unit-tested without a
network or an event loop.
"""

from __future__ import annotations

import asyncio
import itertools
import mimetypes
import os
import re
import time
from pathlib import PurePosixPath
from typing import Iterable, Sequence
from urllib.parse import unquote, urlsplit

# --------------------------------------------------------------------------- #
# Filenames
# --------------------------------------------------------------------------- #

_INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
MAX_FILENAME_LEN = 200


def sanitize_filename(name: str, default: str = "download") -> str:
    """Return a name that is safe on Windows (and therefore everywhere)."""
    name = unquote(name or "")
    name = name.replace("\\", "/").rsplit("/", 1)[-1]  # never keep a path
    name = _INVALID_CHARS.sub("_", name).strip().rstrip(". ")
    if not name:
        return default
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    if stem.upper() in _RESERVED_NAMES:
        name = f"_{name}"
    if len(name) > MAX_FILENAME_LEN:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 16:
            name = stem[: MAX_FILENAME_LEN - len(ext) - 1] + "." + ext
        else:
            name = name[:MAX_FILENAME_LEN]
    return name.rstrip(". ") or default


_CD_STAR = re.compile(r"filename\*\s*=\s*([\w.-]+)'[^']*'([^;]+)", re.IGNORECASE)
_CD_QUOTED = re.compile(r'filename\s*=\s*"((?:[^"\\]|\\.)*)"', re.IGNORECASE)
_CD_PLAIN = re.compile(r"filename\s*=\s*([^;]+)", re.IGNORECASE)


def filename_from_content_disposition(value: str | None) -> str | None:
    """Parse a Content-Disposition header (RFC 6266, RFC 5987 aware)."""
    if not value:
        return None
    m = _CD_STAR.search(value)
    if m:
        charset, raw = m.group(1), m.group(2).strip().strip('"')
        try:
            return unquote(raw, encoding=charset, errors="replace")
        except LookupError:
            return unquote(raw, errors="replace")
    m = _CD_QUOTED.search(value)
    if m:
        return m.group(1).replace('\\"', '"')
    m = _CD_PLAIN.search(value)
    if m:
        return m.group(1).strip().strip('"')
    return None


def filename_from_url(url: str) -> str | None:
    path = urlsplit(url).path
    base = PurePosixPath(unquote(path)).name
    return base or None


def guess_filename(
    url: str,
    final_url: str | None = None,
    content_disposition: str | None = None,
    content_type: str | None = None,
) -> str:
    """Best-effort filename: header > final URL > original URL > MIME type."""
    name = filename_from_content_disposition(content_disposition)
    if not name and final_url:
        name = filename_from_url(final_url)
    if not name:
        name = filename_from_url(url)
    name = sanitize_filename(name or "", default="download")
    if "." not in name and content_type:
        ext = mimetypes.guess_extension(content_type.split(";")[0].strip())
        if ext:
            name += ext
    return name


def unique_name(directory: str, filename: str, taken: Iterable[str] = ()) -> str:
    """Return ``filename`` or ``filename (n).ext`` so it collides with nothing.

    ``taken`` is a collection of additional lower-case names to avoid (names of
    other in-flight downloads that have not hit the disk yet).
    """
    taken_l = {t.lower() for t in taken}
    stem, ext = os.path.splitext(filename)
    candidate, n = filename, 0
    while (
        candidate.lower() in taken_l
        or os.path.exists(os.path.join(directory, candidate))
        or os.path.exists(os.path.join(directory, candidate + ".fetchx"))
    ):
        n += 1
        candidate = f"{stem} ({n}){ext}"
    return candidate


# --------------------------------------------------------------------------- #
# File categories
# --------------------------------------------------------------------------- #

CATEGORY_EXTENSIONS: dict[str, frozenset[str]] = {
    "Compressed": frozenset(
        "zip rar 7z tar gz tgz bz2 xz zst lz cab iso arj z".split()
    ),
    "Documents": frozenset(
        "pdf doc docx xls xlsx ppt pptx odt ods odp txt rtf csv epub mobi djvu md".split()
    ),
    "Music": frozenset(
        "mp3 m4a aac wav flac ogg opus wma aiff mid midi".split()
    ),
    "Programs": frozenset(
        "exe msi msix appx apk dmg pkg deb rpm bat jar appimage".split()
    ),
    "Video": frozenset(
        "mp4 mkv avi mov wmv flv webm m4v mpg mpeg 3gp ts m2ts vob ogv".split()
    ),
}
CATEGORY_ORDER = ("Compressed", "Documents", "Music", "Programs", "Video")


def categorize(filename: str) -> str:
    """Map a filename to a sidebar category (``"Other"`` when unknown)."""
    ext = os.path.splitext(filename)[1].lstrip(".").lower()
    if filename.lower().endswith((".tar.gz", ".tar.bz2", ".tar.xz")):
        return "Compressed"
    for category, exts in CATEGORY_EXTENSIONS.items():
        if ext in exts:
            return category
    return "Other"


# --------------------------------------------------------------------------- #
# URL helpers: clipboard detection, text/.txt import, batch patterns
# --------------------------------------------------------------------------- #

_URL_RE = re.compile(r"https?://[^\s<>\"'\\^`{|}]+", re.IGNORECASE)
_TRAILING = ").,;:!?]}>'\""
STREAM_EXTENSIONS = frozenset({"m3u8", "mpd"})
_EXTRA_DOWNLOAD_EXTENSIONS = frozenset({"iso", "img", "torrent", "apk", "bin", "whl"}) | STREAM_EXTENSIONS


def extract_urls(text: str) -> list[str]:
    """All http(s) URLs in ``text`` (clipboard contents, a .txt import), de-duplicated in order."""
    seen: dict[str, None] = {}
    for match in _URL_RE.finditer(text or ""):
        url = match.group(0).rstrip(_TRAILING)
        if url and urlsplit(url).netloc:
            seen.setdefault(url, None)
    return list(seen)


def url_extension(url: str) -> str:
    return os.path.splitext(unquote(urlsplit(url).path))[1].lstrip(".").lower()


def looks_downloadable(url: str) -> bool:
    """Heuristic for the clipboard monitor: does this URL point at a file we would grab?"""
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return False
    ext = url_extension(url)
    return bool(ext) and (categorize("x." + ext) != "Other" or ext in _EXTRA_DOWNLOAD_EXTENSIONS)


_BATCH_TOKEN = re.compile(r"\[([^\[\]]+)\]")
_AUTHORITY = re.compile(r"^[a-z][a-z0-9+.-]*://[^/?#]*", re.IGNORECASE)
MAX_BATCH = 10_000


def _expand_token(token: str) -> list[str] | None:
    """``01-50``, ``1-20:5``, ``a-e`` or ``jpg,png`` -> values; None if not a batch token."""
    m = re.fullmatch(r"(\d+)-(\d+)(?::(\d+))?", token)
    if m:
        a, b, step = m.group(1), m.group(2), int(m.group(3) or 1)
        if step < 1:
            return None
        lo, hi = int(a), int(b)
        width = len(a) if (a.startswith("0") and len(a) > 1) or len(a) == len(b) and a.startswith("0") else 0
        rng = range(lo, hi + 1, step) if lo <= hi else range(lo, hi - 1, -step)
        return [str(n).zfill(width) for n in rng]
    m = re.fullmatch(r"([A-Za-z])-([A-Za-z])", token)
    if m:
        lo, hi = ord(m.group(1)), ord(m.group(2))
        if (m.group(1).isupper() != m.group(2).isupper()):
            return None
        rng = range(lo, hi + 1) if lo <= hi else range(lo, hi - 1, -1)
        return [chr(c) for c in rng]
    if "," in token:
        return [v.strip() for v in token.split(",")]
    return None


def expand_batch(pattern: str, limit: int = MAX_BATCH) -> list[str]:
    """Expand ``http://x/file[01-50].zip`` into 50 URLs.

    Supported tokens: ``[01-50]`` (zero padding kept), ``[1-20:5]`` (step), ``[a-e]``,
    ``[jpg,png]``. Several tokens multiply out. Brackets in the host part (IPv6) and
    brackets that are not valid tokens are left untouched.
    """
    pattern = pattern.strip()
    head_m = _AUTHORITY.match(pattern)
    head = head_m.group(0) if head_m else ""
    rest = pattern[len(head):]
    pieces: list[str] = []
    options: list[list[str]] = []
    last = 0
    for m in _BATCH_TOKEN.finditer(rest):
        values = _expand_token(m.group(1))
        if values is None:
            continue
        pieces.append(rest[last:m.start()])
        options.append(values)
        last = m.end()
    if not options:
        return [pattern]
    pieces.append(rest[last:])
    total = 1
    for o in options:
        total *= len(o)
    if total > limit:
        raise ValueError(f"Batch pattern expands to {total} URLs (limit {limit})")
    out = []
    for combo in itertools.product(*options):
        built = pieces[0]
        for value, tail in zip(combo, pieces[1:]):
            built += value + tail
        out.append(head + built)
    return out


# --------------------------------------------------------------------------- #
# Segmentation
# --------------------------------------------------------------------------- #


def plan_segments(total: int, connections: int, min_size: int) -> list[tuple[int, int]]:
    """Split ``total`` bytes into at most ``connections`` inclusive ranges.

    No segment is smaller than ``min_size`` (except when the file itself is).
    """
    if total <= 0:
        return []
    n = max(1, min(connections, total // max(1, min_size)))
    base, extra = divmod(total, n)
    ranges, start = [], 0
    for i in range(n):
        size = base + (1 if i < extra else 0)
        ranges.append((start, start + size - 1))
        start += size
    return ranges


def validate_partition(
    rows: Sequence[tuple[int, int, int]], total: int
) -> bool:
    """Check persisted ``(start, end, pos)`` rows tile ``[0, total)`` exactly.

    Used on resume: a corrupt or stale chunk table must never be trusted,
    because writing at the wrong offsets silently corrupts the output file.
    """
    if total <= 0 or not rows:
        return False
    expected = 0
    for start, end, pos in sorted(rows):
        if start != expected or end < start or not (start <= pos <= end + 1):
            return False
        expected = end + 1
    return expected == total


# --------------------------------------------------------------------------- #
# Bandwidth limiting
# --------------------------------------------------------------------------- #


class TokenBucket:
    """Async token bucket. ``rate`` is bytes/second, ``0`` means unlimited.

    Consumers are allowed to run the bucket into debt and then sleep it off, so
    a read larger than the burst capacity is still throttled correctly and
    several concurrent consumers share the rate fairly.
    """

    def __init__(self, rate: int = 0, burst_seconds: float = 0.5) -> None:
        self._burst_seconds = burst_seconds
        self._rate = 0.0
        self._capacity = 0.0
        self._tokens = 0.0
        self._stamp = time.monotonic()
        self.set_rate(rate)

    @property
    def rate(self) -> int:
        return int(self._rate)

    def set_rate(self, rate: int) -> None:
        rate = max(0, int(rate))
        self._rate = float(rate)
        self._capacity = max(rate * self._burst_seconds, 16 * 1024) if rate else 0.0
        self._tokens = min(self._tokens, self._capacity) if rate else 0.0
        self._stamp = time.monotonic()

    def reserve(self, nbytes: int) -> float:
        """Take ``nbytes`` from the bucket and return how long to wait (seconds).

        Splitting this from the sleep lets a caller that has to satisfy two
        buckets (global + per-download) wait for the *longer* of the two
        instead of the sum.
        """
        if self._rate <= 0 or nbytes <= 0:
            return 0.0
        now = time.monotonic()
        self._tokens = min(self._capacity, self._tokens + (now - self._stamp) * self._rate)
        self._stamp = now
        self._tokens -= nbytes
        return -self._tokens / self._rate if self._tokens < 0 else 0.0

    async def consume(self, nbytes: int) -> None:
        delay = self.reserve(nbytes)
        if delay > 0:
            await asyncio.sleep(delay)


# --------------------------------------------------------------------------- #
# Formatting (used by the GUI; kept here so tests can cover them)
# --------------------------------------------------------------------------- #


def format_size(n: float | int | None) -> str:
    if n is None or n < 0:
        return "Unknown"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def format_speed(bps: float | int | None) -> str:
    if not bps or bps <= 0:
        return ""
    return f"{format_size(bps)}/s"


def format_eta(seconds: float | int | None) -> str:
    if seconds is None or seconds < 0:
        return ""
    s = int(seconds)
    if s >= 86400:
        return f"{s // 86400}d {(s % 86400) // 3600:02d}h"
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"
