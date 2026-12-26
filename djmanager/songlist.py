"""A genre from a text file: every line names one song ("artist - title", in any order).

YouTube comes first: each line is searched on YouTube Music and the result that fits the
line is what gets downloaded. Spotify is only asked afterwards, to tag the file and to build
the genre's Spotify playlist - a song Spotify does not have is downloaded all the same.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field

from .spotify_api import SONG_FIELDS

MAX_LINES = 2000
# Not part of a song's name: ignored when a line is compared with a search result.
FILLER = {"feat", "ft", "featuring", "the", "a", "and", "x", "vs", "with", "by"}
# Decoration of YouTube video titles.
NOISE = {"official", "video", "audio", "music", "hd", "hq", "4k", "lyrics", "lyric", "visualizer",
         "visualiser", "full", "song", "track", "videoclip", "clip", "premiere", "free", "download"}
# Another recording than the one asked for, unless the line itself says so.
VARIANTS = {"remix", "live", "cover", "karaoke", "instrumental", "acoustic", "slowed", "sped", "reverb",
            "nightcore", "mashup", "bootleg", "tribute", "8d", "reaction", "tutorial", "remake", "rework"}
SONG_TOLERANCE, VIDEO_TOLERANCE = 7, 30  # seconds a Spotify song may differ from the download


@dataclass
class Found:
    """A song on YouTube (kind 'song': from the YouTube Music catalogue, else a plain video)."""
    video_id: str
    title: str
    artists: list[str] = field(default_factory=list)
    album: str = ""
    duration: float = 0.0
    cover: str = ""
    kind: str = "song"
    link: str = ""  # the link the user gave, if any

    @property
    def url(self) -> str:
        if self.link:
            return self.link
        host = "music.youtube.com" if self.kind == "song" else "www.youtube.com"
        return f"https://{host}/watch?v={self.video_id}"

    @property
    def label(self) -> str:
        return f"{', '.join(self.artists)} - {self.title}"

    @classmethod
    def from_dict(cls, data: dict) -> "Found":
        return cls(video_id=data.get("video_id") or "", title=data.get("title") or "",
                   artists=[a for a in data.get("artists") or [] if a], album=data.get("album") or "",
                   duration=float(data.get("duration") or 0), cover=data.get("cover") or "",
                   kind=data.get("kind") or "song")


def parse_lines(text: str) -> list[str]:
    """The songs of a list file: one per line; empty lines, # comments and repeats are dropped."""
    lines: dict[str, str] = {}
    for raw in (text or "").lstrip("\ufeff").splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        line = re.sub(r"^\d{1,3}[.)]\s+", "", line)  # "1. Artist - Title"
        if not line or line.startswith("#") or not tokens(line):
            continue
        lines.setdefault(" ".join(sorted(tokens(line))), line)
    return list(lines.values())


def search_text(line: str) -> str:
    """A line as a plain search: Spotify reads a dash in front of a word as 'not this word'."""
    return re.sub(r"\s+", " ", re.sub(r"[-–—|\"]+", " ", line)).strip()


def tokens(text: str) -> set[str]:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower().replace("'", "").replace("’", "")
    return {w for w in re.split(r"[^a-z0-9]+", text) if w} - FILLER


def _fit(line: str, title: str, artists: list[str]) -> int | None:
    """How well a result fits a line: None = another song, else the number of words the
    result has on top of the line (0 = exactly what was asked for)."""
    asked = tokens(line)
    got = tokens(title) | tokens(" ".join(artists))
    if not asked or len(asked - got) > len(asked) // 4:  # a typo in a long line is forgiven
        return None
    extra = tokens(title) - asked - NOISE
    if extra & VARIANTS:
        return None
    return len(extra)


def pick_youtube(line: str, candidates: list[Found]) -> Found | None:
    """The result to download for a line: catalogue songs before videos, closest name first."""
    best: tuple[tuple[int, int, int], Found] | None = None
    for position, cand in enumerate(candidates):
        fit = _fit(line, cand.title, cand.artists)
        if fit is None or not cand.video_id:
            continue
        rank = (0 if cand.kind == "song" else 1, fit, position)
        if best is None or rank < best[0]:
            best = (rank, cand)
    return best[1] if best else None


def pick_spotify(line: str, hits: list[dict], found: Found | None) -> dict | None:
    """The Spotify song for a line. It has to be the recording that is downloaded: with a
    YouTube result, only a song of the same length counts."""
    fitting: list[tuple[int, dict]] = []
    for hit in hits:
        if not hit or not hit.get("id") or hit.get("type", "track") != "track":
            continue
        fit = _fit(line, hit.get("name", ""), [a.get("name", "") for a in hit.get("artists") or []])
        if fit is not None:
            fitting.append((fit, hit))
    if not fitting:
        return None
    if found is None or not found.duration:
        return min(fitting, key=lambda x: x[0])[1]
    tolerance = SONG_TOLERANCE if found.kind == "song" else VIDEO_TOLERANCE
    close = [(abs((hit.get("duration_ms") or 0) / 1000 - found.duration), fit, hit) for fit, hit in fitting]
    close = [c for c in close if c[0] <= tolerance]
    return min(close, key=lambda c: (c[0], c[1]))[2] if close else None


def video_names(found: Found, line: str) -> tuple[list[str], str]:
    """(artists, title) for a plain video: 'Artist - Title (Official Video)' by channel X."""
    title = re.sub(r"[\(\[][^\)\]]*[\)\]]", lambda m: "" if tokens(m.group(0)) & NOISE else m.group(0), found.title)
    title = re.sub(r"\s+", " ", title.replace("\u200e", "")).strip(" -–—|")
    parts = re.split(r"\s+[-–—]\s+", title, maxsplit=1)
    if len(parts) == 2 and all(parts):
        return [parts[0].strip()], parts[1].strip()
    parts = re.split(r"\s+[-–—]\s+", line, maxsplit=1)
    if len(parts) == 2 and all(parts):  # the line as written: "artist - title"
        return [parts[0].strip()], parts[1].strip()
    return found.artists or ["Unknown"], title or line


def pseudo_id(video_id: str) -> str:
    """Stands in for the Spotify id while a song without one is downloaded."""
    return "yt" + hashlib.sha1(video_id.encode()).hexdigest()[:20]


def youtube_song(found: Found, line: str) -> dict:
    """A song that is not on Spotify, complete enough for spotdl to download and tag it
    without asking Spotify (it looks a song up when one of these fields is empty)."""
    artists, title = (found.artists, found.title) if found.kind == "song" and found.artists else video_names(found, line)
    cover = re.sub(r"=w\d+-h\d+", "=w544-h544", found.cover)
    if ".webp" in cover:  # tags want a JPEG; every video has this one
        cover = f"https://i.ytimg.com/vi/{found.video_id}/hqdefault.jpg"
    song = {name: None for name in SONG_FIELDS}
    song.update({
        "name": title, "artists": artists, "artist": artists[0], "genres": [], "disc_number": 1, "disc_count": 1,
        "album_name": found.album or title, "album_artist": artists[0], "duration": int(round(found.duration)),
        "year": 0, "date": "", "track_number": 1, "tracks_count": 1, "song_id": pseudo_id(found.video_id),
        "explicit": False, "publisher": "", "url": found.url, "isrc": "", "cover_url": cover or None,
        "download_url": found.url, "album_id": "", "artist_id": "", "album_type": "single",
    })
    return song
