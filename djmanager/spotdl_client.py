"""Thin wrapper around spotdl running in the managed environment.

Downloads use the CLI with a .spotdl save file. spotdl reads public playlists without
any Spotify login; the only login in DJ Manager is the Spotify account of spotify_api. Downloads go to a staging folder named by
Spotify track id, which makes the mapping file -> track unambiguous before files are
moved into the collection.

Fetching a playlist uses spotdl's playlist listing directly (FETCH_SCRIPT): `spotdl save`
additionally re-fetches every song one by one (seconds per song, no output), which made
large playlists look stuck. If a future spotdl changes that internal function, fetching
falls back to `spotdl save`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import paths
from .audio import read_info
from .deps import DependencyManager, child_env
from .jobs import JobCancelled, current_job
from .procs import release, spawn
from .settings import Settings
from .util import AUDIO_EXTENSIONS

UNSUPPORTED_EXIT = 3
FETCH_SCRIPT = r"""
import json, sys
cfg = json.loads(sys.argv[1])
try:
    from spotdl.utils.config import DEFAULT_CONFIG
    from spotdl.utils.search import get_simple_songs
    from spotdl.utils.spotify import SpotifyClient
except Exception as exc:
    print("DJM_UNSUPPORTED: " + repr(exc), flush=True)
    sys.exit(3)
SpotifyClient.init(
    client_id=cfg["client_id"] or DEFAULT_CONFIG["client_id"],
    client_secret=cfg["client_secret"] or DEFAULT_CONFIG["client_secret"],
    user_auth=cfg["user_auth"], headless=True,
)
print("Reading playlist from Spotify ...", flush=True)
songs = get_simple_songs([cfg["url"]])
with open(cfg["out"], "w", encoding="utf-8") as handle:
    json.dump([song.json for song in songs], handle, ensure_ascii=False)
print(f"Found {len(songs)} songs", flush=True)
"""
SEARCH_SCRIPT = r"""
import json, sys
cfg = json.loads(sys.argv[1])
try:
    from ytmusicapi import YTMusic
except Exception as exc:
    print("DJM_UNSUPPORTED: " + repr(exc), flush=True)
    sys.exit(3)
yt = YTMusic()
queries = json.load(open(cfg["queries"], encoding="utf-8"))
out = {}
for i, query in enumerate(queries):
    found = []
    for kind, flt in (("song", "songs"), ("video", "videos")):
        try:
            hits = yt.search(query, filter=flt, limit=8)[:8]
        except Exception as exc:
            print(f"Search failed for {query!r} ({flt}): {exc}", flush=True)
            continue
        for h in hits:
            if not h.get("videoId"):
                continue
            thumbs = h.get("thumbnails") or []
            found.append({
                "video_id": h["videoId"], "title": h.get("title") or "", "kind": kind,
                "artists": [a.get("name") for a in h.get("artists") or [] if a.get("name")],
                "album": (h.get("album") or {}).get("name") or "",
                "duration": h.get("duration_seconds") or 0,
                "cover": thumbs[-1].get("url", "") if thumbs else "",
            })
    out[query] = found
    print(f"DJM_SEARCHED {i + 1}/{len(queries)}", flush=True)
    with open(cfg["out"], "w", encoding="utf-8") as handle:
        json.dump(out, handle, ensure_ascii=False)
"""
INFO_SCRIPT = r"""
import json, sys
cfg = json.loads(sys.argv[1])
try:
    import yt_dlp
except Exception as exc:
    print("DJM_UNSUPPORTED: " + repr(exc), flush=True)
    sys.exit(3)
opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True}
if cfg.get("cookies"):
    opts["cookiefile"] = cfg["cookies"]
out = {}
with yt_dlp.YoutubeDL(opts) as ydl:
    for url in cfg["urls"]:
        try:
            info = ydl.extract_info(url, download=False, process=False)
        except Exception as exc:
            print(f"Could not read {url}: {exc}", flush=True)
            continue
        artists = info.get("artists") or [a.strip() for a in (info.get("artist") or "").split(",") if a.strip()]
        song = bool(info.get("track") and artists)
        thumbs = [t for t in info.get("thumbnails") or [] if t.get("url")]
        out[url] = {
            "video_id": info.get("id") or "", "title": info.get("track") if song else info.get("title") or "",
            "artists": artists if song else [info.get("channel") or info.get("uploader") or ""],
            "album": info.get("album") or "" if song else "", "duration": info.get("duration") or 0,
            "cover": info.get("thumbnail") or (thumbs[-1]["url"] if thumbs else ""),
            "kind": "song" if song else "video",
        }
with open(cfg["out"], "w", encoding="utf-8") as handle:
    json.dump(out, handle, ensure_ascii=False)
"""
PROGRESS = re.compile(r"(\d+)/(\d+) complete")


class SpotdlError(RuntimeError):
    pass


@dataclass
class RemoteSong:
    spotify_id: str
    title: str
    artists: list[str]
    album: str
    duration: float
    isrc: str | None
    url: str
    raw: dict

    @classmethod
    def from_dict(cls, data: dict) -> "RemoteSong":
        return cls(
            spotify_id=data.get("song_id") or "",
            title=data.get("name") or "",
            artists=list(data.get("artists") or ([data["artist"]] if data.get("artist") else [])),
            album=data.get("album_name") or "",
            duration=float(data.get("duration") or 0),
            isrc=data.get("isrc"),
            url=data.get("url") or "",
            raw=data,
        )


def unique_songs(data: list[dict]) -> list[RemoteSong]:
    """Songs of a playlist in order; a song listed twice is kept once."""
    unique: dict[str, RemoteSong] = {}
    for song in (RemoteSong.from_dict(d) for d in data if d.get("song_id")):
        unique.setdefault(song.spotify_id, song)
    return list(unique.values())


class SpotdlClient:
    def __init__(self, deps: DependencyManager, settings: Settings) -> None:
        self.deps = deps
        self.settings = settings
        # Songs of the last download() that spotdl did not find on YouTube at all
        # (spotify id -> message). Other missing songs failed for technical reasons.
        self.last_unavailable: dict[str, str] = {}

    # ------------------------------------------------------------------ helpers
    def _require(self) -> None:
        if not self.deps.is_installed() or not self.deps.installed_versions().get("spotdl"):
            raise SpotdlError("spotdl is not installed - open Dependencies and install it")

    def _stream(self, cmd: list[str], log, on_line=None, cwd: Path | None = None) -> tuple[int, list[str]]:
        """Run a stoppable child process and forward its output line by line."""
        proc = spawn(
            cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            # the environment's own programs first: yt-dlp looks for deno on PATH
            env=child_env(PYTHONIOENCODING="utf-8", TERM="dumb", COLUMNS="400",
                          PATH=os.pathsep.join([str(self.deps.bin_dir), os.environ.get("PATH", "")])),
        )
        lines: list[str] = []
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.rstrip()
                if line:
                    lines.append(line)
                    log(line)
                    if on_line:
                        on_line(line)
            code = proc.wait()
        finally:
            release(proc)
        job = current_job.get()
        if job is not None and job.cancel_requested:
            raise JobCancelled()
        return code, lines

    def _run(self, args: list[str], log, on_line=None, cwd: Path | None = None) -> str:
        self._require()
        shown = " ".join(a if a != self.settings.spotify_client_secret else "***" for a in args)
        log(f"$ spotdl {shown}")
        code, lines = self._stream([str(self.deps.python), "-m", "spotdl", *args], log, on_line, cwd)
        if code != 0:
            raise SpotdlError(f"spotdl failed (exit {code}): " + " | ".join(lines[-5:]))
        return "\n".join(lines)

    # ------------------------------------------------------------------ api
    def fetch_playlist(self, url: str, log=print) -> list[RemoteSong]:
        self._require()
        save_file = paths.work_dir() / f"fetch-{uuid.uuid4().hex[:8]}.spotdl"
        try:
            if not self._fetch_fast(url, save_file, log):
                log("Falling back to 'spotdl save' (slow for large playlists)")
                self._run(["save", url, "--save-file", str(save_file), "--lyrics",
                           "--threads", "8", "--log-level", "INFO"], log)
            if not save_file.exists():
                raise SpotdlError("spotdl did not produce a save file")
            data = json.loads(save_file.read_text(encoding="utf-8"))
        finally:
            save_file.unlink(missing_ok=True)
        return unique_songs(data)

    def _fetch_fast(self, url: str, save_file: Path, log) -> bool:
        """List the playlist only (no per-song refetch). False = not supported by this spotdl."""
        # spotdl's default (non-API) reader needs no credentials and no login
        cfg = {"url": url, "out": str(save_file), "user_auth": False, "client_id": "", "client_secret": ""}
        log(f"Fetching {url}")
        code, lines = self._stream([str(self.deps.python), "-c", FETCH_SCRIPT, json.dumps(cfg)], log)
        if code == UNSUPPORTED_EXIT and any(line.startswith("DJM_UNSUPPORTED") for line in lines):
            return False
        if code != 0:
            raise SpotdlError(f"Fetching the playlist failed (exit {code}): " + " | ".join(lines[-5:]))
        return True

    def search_youtube(self, queries: list[str], log=print) -> dict[str, list[dict]]:
        """YouTube Music results per search text (catalogue songs first, then videos)."""
        if not queries:
            return {}
        self._require()
        base = paths.work_dir() / f"search-{uuid.uuid4().hex[:8]}"
        asked, out = base.with_suffix(".in.json"), base.with_suffix(".out.json")
        asked.parent.mkdir(parents=True, exist_ok=True)
        asked.write_text(json.dumps(queries, ensure_ascii=False), encoding="utf-8")
        job = current_job.get()

        def progress(line: str) -> None:
            if line.startswith("DJM_SEARCHED ") and job is not None:
                done, total = line.split()[1].split("/")
                job.progress = int(done) / max(1, int(total))

        def quiet(line: str) -> None:
            if not line.startswith("DJM_SEARCHED "):
                log(line)

        try:
            cfg = {"queries": str(asked), "out": str(out)}
            code, lines = self._stream([str(self.deps.python), "-c", SEARCH_SCRIPT, json.dumps(cfg)], quiet, progress)
            if code != 0:
                raise SpotdlError(f"Searching YouTube failed (exit {code}): " + " | ".join(lines[-5:]))
            return json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
        finally:
            asked.unlink(missing_ok=True)
            out.unlink(missing_ok=True)
            if job is not None:
                job.progress = None

    def youtube_info(self, urls: list[str], log=print) -> dict[str, dict]:
        """What YouTube says about videos (link -> title, artists, length, ...); unreadable ones are left out."""
        if not urls:
            return {}
        self._require()
        out = paths.work_dir() / f"info-{uuid.uuid4().hex[:8]}.json"
        cfg = {"urls": urls, "out": str(out), "cookies": self.settings.cookie_file or ""}
        try:
            code, lines = self._stream([str(self.deps.python), "-c", INFO_SCRIPT, json.dumps(cfg)], log)
            if code != 0:
                raise SpotdlError(f"Reading the YouTube links failed (exit {code}): " + " | ".join(lines[-5:]))
            return json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
        finally:
            out.unlink(missing_ok=True)

    def download(self, songs: list[RemoteSong], log=print) -> dict[str, Path]:
        """Download songs into a fresh staging folder. Returns spotify id -> file."""
        if not songs:
            return {}
        self.deps.ensure_managed(log)  # e.g. Deno, which YouTube downloads need since late 2025
        staging = paths.work_dir() / f"staging-{uuid.uuid4().hex[:8]}"
        staging.mkdir(parents=True)
        save_file = staging / "songs.spotdl"
        save_file.write_text(json.dumps([s.raw for s in songs], ensure_ascii=False), encoding="utf-8")
        s = self.settings
        args = [
            # Paths relative to the staging folder (cwd): spotdl sanitises every part of the
            # output path and drops leading dots, so ".../.local/share/..." became
            # ".../local/share/..." and the downloads ended up outside the staging folder.
            "download", save_file.name,
            "--output", "{track-id}.{output-ext}",
            "--format", s.audio_format or "mp3",
            "--threads", str(max(1, s.download_threads)),
            "--overwrite", "skip",
            "--lyrics",  # no lyrics lookups: slow and not needed for DJing
            "--log-level", "INFO",
            "--simple-tui",
        ]
        if s.bitrate:
            args += ["--bitrate", s.bitrate]
        if s.cookie_file:
            args += ["--cookie-file", s.cookie_file]
        job = current_job.get()

        def progress(line: str) -> None:
            match = PROGRESS.search(line)
            if match and job is not None:
                job.progress = int(match.group(1)) / max(1, int(match.group(2)))

        lines: list[str] = []

        def watch(line: str) -> None:
            progress(line)
            lines.append(line)

        cancelled = False
        try:
            self._run(args, log, watch, cwd=staging)
        except JobCancelled:
            cancelled = True  # keep the songs that finished before Stop
        except SpotdlError as exc:
            # Partial success is normal (some songs not found on YouTube) - keep what we got.
            log(f"Warning: {exc}")
        by_id = {x.spotify_id: x for x in songs}
        result: dict[str, Path] = {}
        for file in staging.iterdir():
            song = by_id.get(file.stem)
            if file.suffix.lower() not in AUDIO_EXTENSIONS or song is None:
                continue
            if self._complete(file, song):
                result[file.stem] = file
            else:
                log(f"Ignoring incomplete download: {', '.join(song.artists)} - {song.title}")
        self.last_unavailable = self._not_found(songs, lines)
        if cancelled:
            log(f"Stopped - keeping {len(result)} finished downloads")
        return result

    @staticmethod
    def _not_found(songs: list[RemoteSong], lines: list[str]) -> dict[str, str]:
        """Songs spotdl reported as not found ('LookupError: No results found for song: A - T')."""
        misses = [line.split("No results found for song:", 1)[1].strip().lower()
                  for line in lines if "No results found for song:" in line]
        found: dict[str, str] = {}
        for song in songs:
            names = {f"{(song.artists or [''])[0]} - {song.title}".lower(), f"{', '.join(song.artists)} - {song.title}".lower()}
            if any(miss.startswith(name) or name in miss for miss in misses for name in names):
                found[song.spotify_id] = "not found on YouTube / YouTube Music"
        return found

    @staticmethod
    def _complete(file: Path, song: RemoteSong) -> bool:
        """A download interrupted by Stop can leave a truncated file behind."""
        duration = read_info(file).duration
        if not duration:
            return False
        if song.raw.get("download_url"):
            return True  # a video the user chose may be another version than Spotify's
        return not song.duration or duration >= song.duration * 0.9

    @staticmethod
    def cleanup_staging(files: dict[str, Path]) -> None:
        dirs = {f.parent for f in files.values()}
        for d in dirs:
            if d.name.startswith("staging-"):
                shutil.rmtree(d, ignore_errors=True)
