"""High level operations. Every mutating operation runs as a background job."""

from __future__ import annotations

import shutil
import threading
from pathlib import Path, PurePosixPath

from . import genres, paths, songlist
from .analysis import STYLE_MODEL_FILES, TASK_LABELS, Analyzer, Result, format_key
from .recommend import RecommendError, run_recommendations
from .audio import has_cover, popm_to_stars, read_info
from .backup import BackupManager
from . import dedupe
from . import discover
from .deps import DependencyManager
from .discover import Deezer, DiscoverError, Seed
from .jobs import Job, JobCancelled, JobRunner
from .procs import kill_all
from .library import REMOVED_FOLDER, SOURCE_LOCAL, SOURCE_SPOTIFY, Library, Playlist, Track
from .scanner import scan
from .settings import SettingsStore
from .spotdl_client import RemoteSong, SpotdlClient, unique_songs
from .spotify_api import SONG_FIELDS, SpotifyAPI, SpotifyAPIError, playlist_id, to_spotdl_song
from .updater import Updater
from .traktor import Collection, PlaylistNode, TrackMeta, TraktorError, find_collections, mapper_for, traktor_running
from .util import AUDIO_EXTENSIONS, is_spotify_playlist_url, move_file, now_iso, safe_filename, unique_path, youtube_url


class ServiceError(RuntimeError):
    pass


class Service:
    def __init__(self, settings: SettingsStore | None = None, deps: DependencyManager | None = None,
                 backups: BackupManager | None = None, spotdl: SpotdlClient | None = None,
                 spotify: SpotifyAPI | None = None, deezer: Deezer | None = None) -> None:
        self.settings_store = settings or SettingsStore()
        self.deps = deps or DependencyManager()
        self.backups = backups or BackupManager()
        self.spotdl = spotdl or SpotdlClient(self.deps, self.settings_store.settings)
        self.spotify = spotify or SpotifyAPI(self.settings_store.settings)
        self.deezer = deezer or Deezer()
        self.jobs = JobRunner()
        # Analysis runs in its own lane so a long first analysis never blocks downloads.
        self.analysis_jobs = JobRunner(lane="analysis")
        # Logging in must not wait behind a long download in the main lane.
        self.account_jobs = JobRunner(lane="account")
        self.analyzer = Analyzer(self.deps, self.settings_store.settings)
        self.updater = Updater(self.settings_store.settings)
        self.library: Library | None = None
        self.open_library()

    @property
    def settings(self):
        return self.settings_store.settings

    # ------------------------------------------------------------------ setup
    def open_library(self) -> Library | None:
        folder = self.settings.music_folder
        if not folder or not Path(folder).is_dir():
            self.library = None
            return None
        self.library = Library.load(Path(folder))
        if self.library.purge_missing():
            self.library.save()
        return self.library

    def require_library(self) -> Library:
        if self.library is None:
            raise ServiceError("Select your main music folder in the settings first")
        return self.library

    def nml_path(self) -> Path | None:
        if self.settings.traktor_nml:
            return Path(self.settings.traktor_nml).expanduser()
        found = find_collections(self.settings.wine_prefix)
        return Path(found[0]) if found else None

    def set_music_folder(self, folder: str) -> Job | None:
        path = Path(folder).expanduser()
        if not path.is_dir():
            raise ServiceError(f"{folder} is not a folder")
        self.settings_store.update({"music_folder": str(path.resolve())})
        lib = self.open_library()
        if lib and not lib.initialized:
            return self.jobs.submit("Import existing music folder", self._job_initial_import)
        return None

    def _job_initial_import(self, job: Job) -> str:
        lib = self.require_library()
        job.write(f"Scanning {lib.root} ...")
        with lib.lock:
            result = scan(lib, job.write)
            lib.save()
        job.write(result.summary())
        self.write_traktor(job, "initial import")
        self.auto_analyze()
        return result.summary()

    def submit_rescan(self) -> Job:
        def run(job: Job) -> str:
            lib = self.require_library()
            with lib.lock:
                lib.purge_missing()
                result = scan(lib, job.write)
                lib.save()
            self.write_traktor(job, "rescan")
            self.auto_analyze()
            return result.summary()
        return self.jobs.submit("Rescan music folder", run, dedupe=True)

    # ------------------------------------------------------------------ traktor
    def write_traktor(self, job: Job, reason: str) -> str:
        lib = self.require_library()
        nml = self.nml_path()
        if nml is None:
            job.write("No Traktor collection.nml configured/found - skipping Traktor update")
            return ""
        if traktor_running():
            raise TraktorError("Traktor is running. Close Traktor and retry (changes are kept and written next time).")
        keep = self.settings.backups_to_keep
        if not self.backups.has_initial():
            self.backups.create(nml, lib.file, "initial backup before DJ Manager changed anything", initial=True, keep=keep)
            job.write("Initial backup of the Traktor collection created")
        self.backups.create(nml, lib.file, f"before {reason}", keep=keep)

        collection = Collection(nml, mapper_for(self.settings, nml))
        moved = 0
        with lib.lock:
            for move in lib.pending_moves:
                if collection.move(lib.abs_path(move.old), lib.abs_path(move.new)):
                    moved += 1
            added = 0
            for track in lib.tracks.values():  # Traktor's ratings are the fallback for files without one
                if track.path:
                    track.rating_traktor = popm_to_stars(collection.ranking(lib.abs_path(track.path)))
            for tid in lib.member_ids():
                track = lib.tracks.get(tid)
                if not track:
                    continue
                path = lib.file_of(track)  # songs that are not downloaded yet stay out of Traktor
                if path and collection.ensure_entry(TrackMeta(path, track.title, track.artist_line, track.album, track.duration)):
                    added += 1
            covers = 0 if lib.covers_repaired else self._repair_covers(job, lib, collection)
            nodes = self._playlist_nodes(lib, None)
            count = collection.set_managed_tree(self.settings.traktor_root_folder, nodes)
            collection.save()
            lib.pending_moves.clear()
            lib.covers_repaired = True
            lib.save()
        msg = f"Traktor: {added} tracks added, {moved} relocated, {count} playlists written ({nml})"
        if covers:
            msg += f" - cover art of {covers} songs appears when Traktor loads them"
        job.write(msg)
        return msg

    @staticmethod
    def _repair_covers(job: Job, lib: Library, collection: Collection) -> int:
        """One time: songs added by DJ Manager up to 0.5 show no cover art in Traktor, because
        their entries were newer than the files. Let Traktor read those files again."""
        repaired = 0
        for tid in lib.member_ids():
            track = lib.tracks.get(tid)
            path = lib.file_of(track) if track else None
            if path and collection.needs_cover(path) and has_cover(path) and collection.reread_tags(path):
                repaired += 1
        if repaired:
            job.write(f"Cover art: Traktor will read the cover of {repaired} songs from their files")
        return repaired

    def _playlist_nodes(self, lib: Library, parent_key: str | None) -> list[PlaylistNode]:
        nodes = []
        for key in lib.genre_children(parent_key):
            paths = []
            for tid in lib.genre_track_ids(key):
                path = lib.file_of(lib.tracks[tid])
                if path:
                    paths.append(path)
            nodes.append(PlaylistNode(name=key, track_paths=paths, children=self._playlist_nodes(lib, key)))
        return nodes

    def submit_write_traktor(self) -> Job:
        return self.jobs.submit("Write Traktor collection", lambda job: self.write_traktor(job, "manual write"))

    # ------------------------------------------------------------------ spotify sync
    def sync_playlist(self, job: Job, pl: Playlist, retry_unavailable: bool = False) -> str:
        lib = self.require_library()
        if not pl.spotify_url:
            return f"{pl.key}: no Spotify link"
        job.write(f"--- {pl.key}: fetching {pl.spotify_url}")
        try:
            songs = self._fetch(job, pl)
        except JobCancelled:
            raise
        except Exception as exc:
            pl.last_error = str(exc)
            lib.save()
            raise
        allowed = [s for s in songs if s.spotify_id not in pl.blacklist]
        skipped = len(songs) - len(allowed)

        matched, to_download, known, kept_unavailable = self._match_songs(lib, allowed, retry_unavailable)
        job.write(f"{len(songs)} songs on Spotify, {len(matched) - len(known) - kept_unavailable} already in the collection, "
                  f"{len(to_download)} to download, {skipped} blacklisted"
                  + (f", {kept_unavailable} not on YouTube (use Retry to search again)" if kept_unavailable else ""))
        failed, unavailable, downloaded = self._download_missing(job, lib, pl, to_download, known, matched)

        with lib.lock:
            new_members: dict[str, str] = {}
            for song in allowed:
                tid = matched.get(song.spotify_id)
                if tid:
                    new_members.setdefault(tid, SOURCE_SPOTIFY)
            removed = [tid for tid, src in pl.members.items() if src == SOURCE_SPOTIFY and tid not in new_members]
            for tid, src in pl.members.items():
                if src == SOURCE_LOCAL and tid not in new_members:
                    new_members[tid] = SOURCE_LOCAL
            for tid in removed:
                t = lib.tracks.get(tid)
                job.write(f"Removed from Spotify playlist: {t.artist_line + ' - ' + t.title if t else tid}")
            pl.members = new_members
            pl.last_synced = now_iso()
            if job.cancel_requested and failed:
                pl.last_error = f"Stopped - {len(failed)} songs not downloaded yet"
            else:
                problems = [f"{len(failed)} download errors"] if failed else []
                problems += [f"{len(unavailable)} not on YouTube"] if unavailable else []
                pl.last_error = ", ".join(problems)
            if not job.cancel_requested:
                for song in failed:
                    job.write(f"FAILED to download: {', '.join(song.artists)} - {song.title} ({song.url})")
                for song in (s for s in to_download if s.spotify_id in unavailable):
                    job.write(f"NOT ON YOUTUBE: {', '.join(song.artists)} - {song.title} ({song.url}) - "
                              f"give a YouTube link, or download it yourself and link the file")
            lib.save()
        added = downloaded
        if job.cancel_requested:
            return f"{pl.key}: {added} downloaded, {len(failed)} left for the next update"
        return (f"{pl.key}: {added} downloaded, {len(removed)} removed, {len(failed)} failed"
                + (f", {len(unavailable)} not on YouTube" if unavailable else ""))

    def _match_songs(self, lib: Library, songs: list[RemoteSong], retry_unavailable: bool = False):
        """Find the songs in the collection. Returns (spotify id -> track id, songs to download,
        spotify id -> known track without a file, number kept as 'not on YouTube')."""
        matched: dict[str, str] = {}  # spotify id -> track id
        to_download: list[RemoteSong] = []
        known: dict[str, Track] = {}  # tracks that exist but have no file yet
        kept_unavailable = 0
        with lib.lock:
            for song in songs:
                track = lib.match(song.spotify_id, song.isrc, song.artists, song.title, song.duration)
                if track is None:
                    to_download.append(song)
                    continue
                lib.link_spotify(track, song.spotify_id, song.isrc)
                matched[song.spotify_id] = track.id
                if lib.has_file(track):
                    continue
                if track.download_status == "unavailable" and not retry_unavailable:
                    kept_unavailable += 1  # not searched again on every update - use Retry
                    continue
                known[song.spotify_id] = track
                to_download.append(song)
        return matched, to_download, known, kept_unavailable

    def _download_missing(self, job: Job, lib: Library, pl: Playlist, to_download: list[RemoteSong],
                          known: dict[str, Track], matched: dict[str, str]):
        """Download songs into the genre's folder; songs that fail stay in the collection, marked.
        Fills matched (spotify id -> track id). Returns (failed songs, {spotify id: reason} not
        on YouTube, number downloaded)."""
        folder = lib.abs_path(pl.folder)
        folder.mkdir(parents=True, exist_ok=True)
        failed: list[RemoteSong] = []      # technical errors (after all retries)
        unavailable: dict[str, str] = {}  # not found on YouTube
        for song in to_download:  # a link the user gave is used instead of the search
            link = known[song.spotify_id].youtube_url if song.spotify_id in known else ""
            if link:
                song.raw = {**song.raw, "download_url": link}
                job.write(f"Using your YouTube link for {', '.join(song.artists)} - {song.title}: {link}")
        pending, downloaded = list(to_download), 0
        for attempt in range(1 + max(0, self.settings.download_retries)):
            if not pending or job.cancel_requested:
                break
            if attempt:
                job.write(f"Retrying {len(pending)} failed downloads (attempt {attempt + 1}) ...")
            files = self.spotdl.download(pending, job.write)
            not_found = dict(getattr(self.spotdl, "last_unavailable", {}) or {})
            try:
                with lib.lock:
                    for song in pending:
                        src = files.get(song.spotify_id)
                        if src is None:
                            continue
                        name = safe_filename(f"{', '.join(song.artists)} - {song.title}") + src.suffix.lower()
                        dst = move_file(src.rename(src.with_name(name)), folder)
                        rel = lib.rel(dst)
                        # The playlist listing has no album/ISRC; spotdl tags the file with them.
                        tags = read_info(dst)
                        track = known.get(song.spotify_id)
                        if track is None:
                            track = lib.add_track(Track(
                                id=lib.new_id(), path=rel, title=song.title, artists=song.artists,
                                album=song.album or tags.album, duration=song.duration or tags.duration,
                                spotify_id=song.spotify_id, isrc=song.isrc or tags.isrc,
                                rating=tags.rating, mtime=dst.stat().st_mtime,
                            ))
                            matched[song.spotify_id] = track.id
                        else:
                            track.path, track.mtime = rel, dst.stat().st_mtime
                            track.rating = track.rating if track.rating is not None else tags.rating
                        track.download_status, track.download_error = "", ""
                        lib.reindex()
                        downloaded += 1
                        job.write(f"Downloaded: {rel}")
            finally:
                self.spotdl.cleanup_staging(files)
            missing = [s for s in pending if s.spotify_id not in files]
            unavailable.update({s.spotify_id: not_found[s.spotify_id] for s in missing if s.spotify_id in not_found})
            pending = [s for s in missing if s.spotify_id not in not_found]  # only technical errors are retried
        failed = pending

        with lib.lock:
            # Songs without a file stay in the genre, marked, so they can be retried or linked to a file.
            for song in failed + [s for s in to_download if s.spotify_id in unavailable]:
                if job.cancel_requested and song.spotify_id not in unavailable:
                    status, error = "failed", "stopped before it was downloaded"
                elif song.spotify_id in unavailable:
                    status, error = "unavailable", unavailable[song.spotify_id]
                else:
                    status, error = "failed", "download error (yt-dlp) - see the log; retried on the next update"
                track = known.get(song.spotify_id) or (lib.tracks.get(matched[song.spotify_id]) if song.spotify_id in matched else None)
                if track is None:
                    track = lib.add_track(Track(
                        id=lib.new_id(), path="", title=song.title, artists=song.artists, album=song.album,
                        duration=song.duration, spotify_id=song.spotify_id, isrc=song.isrc))
                    matched[song.spotify_id] = track.id
                track.download_status, track.download_error = status, error
            lib.reindex()

        return failed, unavailable, downloaded

    def _fetch(self, job: Job, pl: Playlist) -> list[RemoteSong]:
        """Own playlists through the Web API (private ones too), all others through spotdl."""
        pid = playlist_id(pl.spotify_url)
        if pid and self.spotify.connected:
            try:
                if not pl.spotify_owner:
                    pl.spotify_owner = self.spotify.owner_of(pid)
                if pl.spotify_owner == self.spotify.account.user_id:
                    songs = unique_songs(self.spotify.playlist_tracks(pid))
                    job.write(f"Found {len(songs)} songs (read from your Spotify account)")
                    return songs
            except SpotifyAPIError as exc:
                job.write(f"Spotify API not usable for this playlist ({exc}) - using spotdl")
        return self.spotdl.fetch_playlist(pl.spotify_url, job.write)

    def _spotify_name(self, key: str) -> str:
        return f"{self.settings.spotify_playlist_prefix}{key}"

    def _create_spotify_playlist(self, job: Job, key: str, track_ids: list[str]) -> str:
        """Create a private playlist for a genre with the given tracks; returns its URL."""
        lib = self.require_library()
        sids = [lib.tracks[t].spotify_id for t in track_ids if t in lib.tracks and lib.tracks[t].spotify_id]
        created = self.spotify.create_playlist(self._spotify_name(key), f"Genre {key} - managed by DJ Manager")
        job.write(f"Created Spotify playlist '{self._spotify_name(key)}': {created['url']}")
        self.spotify.add_tracks(created["id"], sids)
        job.write(f"  added {len(sids)} songs" + (f" ({len(track_ids) - len(sids)} local songs have no Spotify id)"
                                                  if len(sids) < len(track_ids) else ""))
        return created["url"]

    def submit_update_all(self) -> Job:
        def run(job: Job) -> str:
            lib = self.require_library()
            results, errors = [], 0
            linked = [pl for pl in lib.playlists.values() if pl.spotify_url]
            for i, pl in enumerate(linked):
                if job.cancel_requested:
                    break
                job.write(f"=== Playlist {i + 1}/{len(linked)}")
                try:
                    results.append(self.sync_playlist(job, pl))
                except JobCancelled:
                    break
                except Exception as exc:  # keep going with the other playlists
                    errors += 1
                    job.write(f"ERROR {pl.key}: {exc}")
            job.progress = None
            if linked and errors < len(linked):
                self.deps.mark_current("good")
            self.write_traktor(job, "playlist update")
            self.auto_analyze()
            for line in results:
                job.write(line)
            if job.cancel_requested:
                return f"Stopped after {len(results)} of {len(linked)} playlists - finished downloads were kept"
            return f"{len(linked)} playlists updated" + (f", {errors} failed" if errors else "")
        return self.jobs.submit("Update all playlists", run, dedupe=True)

    def submit_sync(self, key: str) -> Job:
        def run(job: Job) -> str:
            pl = self._playlist(key)
            result = self.sync_playlist(job, pl)
            if not job.cancel_requested:
                self.deps.mark_current("good")
            self.write_traktor(job, f"update of {key}")
            self.auto_analyze()
            return f"Stopped - {result}" if job.cancel_requested else result
        return self.jobs.submit(f"Update {key}", run, dedupe=True)

    def find_job(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id) or self.analysis_jobs.get(job_id) or self.account_jobs.get(job_id)

    def cancel_job(self, job_id: str) -> Job | None:
        if self.analysis_jobs.get(job_id):
            # Stopped by the user: no automatic restart until Resume is pressed.
            self.settings_store.update({"analysis_paused": True})
            return self.analysis_jobs.cancel(job_id)
        if self.account_jobs.get(job_id):
            return self.account_jobs.cancel(job_id)
        return self.jobs.cancel(job_id)

    def shutdown(self) -> None:
        """Stop running work and every child process (called when DJ Manager exits)."""
        self.jobs.cancel_all()
        self.analysis_jobs.cancel_all()
        self.account_jobs.cancel_all()
        kill_all()

    # ------------------------------------------------------------------ analysis
    def _analysable(self, lib: Library) -> list[Track]:
        members = lib.member_ids()
        return [t for t in lib.tracks.values() if t.id in members and t.path]  # not: songs without file

    STATUS_FIELD = {"base": "analysis", "features": "features_status", "styles": "styles_status"}

    def _enabled_tasks(self) -> set[str]:
        """Analysis tasks that are switched on at all."""
        s = self.settings
        tasks = {"base"}
        if s.rec_enabled and (s.rec_energy or s.rec_timbre):
            tasks.add("features")
        if s.rec_enabled and s.rec_styles:
            tasks.add("styles")
        return tasks

    def _auto_tasks(self) -> set[str]:
        """Tasks that run by themselves for new songs (the others only on request)."""
        s = self.settings
        enabled = self._enabled_tasks()
        return {t for t in enabled if t == "base" or (t == "features" and s.features_auto)
                or (t == "styles" and s.styles_auto)}

    def analysis_status(self, count: bool = True) -> dict:
        """count=False leaves the numbers at 0 and does not wait for the library."""
        lib = self.library
        counts = {task: {"done": 0, "pending": 0, "failed": 0} for task in self.STATUS_FIELD}
        if lib and count:
            with lib.lock:
                for track in self._analysable(lib):
                    for task, attr in self.STATUS_FIELD.items():
                        value = getattr(track, attr)
                        counts[task]["done" if value == "done" else "failed" if value == "failed" else "pending"] += 1
        current = self.analysis_jobs.current
        enabled, auto = self._enabled_tasks(), self._auto_tasks()
        return {**counts["base"], "tasks": {t: {**counts[t], "enabled": t in enabled, "auto": t in auto}
                                            for t in counts},
                "pending_auto": sum(counts[t]["pending"] for t in auto),
                "paused": self.settings.analysis_paused, "auto": self.settings.analysis_auto,
                "engine": self.analyzer.engine() if self.deps.is_installed() else None,
                "styles_ready": self.analyzer.styles_ready() if self.deps.is_installed() else False,
                "job": current.summary(len(current.log)) if current else None}

    def _pending_tasks(self, track: Track, wanted: set[str]) -> list[str]:
        return [t for t in ("base", "features", "styles") if t in wanted and getattr(track, self.STATUS_FIELD[t]) == ""]

    def auto_analyze(self) -> Job | None:
        """Start analysing new songs unless the user switched it off or paused it."""
        lib = self.library
        if not lib or not self.settings.analysis_auto or self.settings.analysis_paused or not self.deps.is_installed():
            return None
        wanted = self._auto_tasks()
        with lib.lock:
            pending = any(self._pending_tasks(t, wanted) for t in self._analysable(lib))
        return self.submit_analysis() if pending else None

    def submit_analysis(self, mode: str = "pending", manual: bool = False, tasks: list[str] | None = None) -> Job:
        """mode: 'pending' (resume), 'failed' (retry) or 'all' (analyse again).

        Without tasks, everything that runs automatically is done; with tasks (e.g.
        ['styles']) exactly those are run for the whole collection, on request.
        """
        lib = self.require_library()
        requested = set(tasks or [])
        if requested - set(self.STATUS_FIELD):
            raise ServiceError("Unknown analysis")
        if requested - self._enabled_tasks():
            raise ServiceError("Enable this analysis under Settings > Split recommendations first")
        if manual:
            self.settings_store.update({"analysis_paused": False})
        wanted = requested or self._auto_tasks()
        if mode in ("failed", "all"):
            with lib.lock:
                for track in self._analysable(lib):
                    for task in (requested or {"base"}):
                        attr = self.STATUS_FIELD[task]
                        if mode == "all" or getattr(track, attr) == "failed":
                            setattr(track, attr, "")
                lib.save()
        title = "Analyse " + " + ".join(TASK_LABELS[t] for t in ("base", "features", "styles") if t in wanted)
        return self.analysis_jobs.submit(title, lambda job: self._job_analysis(job, wanted), dedupe=True)

    def _job_analysis(self, job: Job, wanted: set[str]) -> str:
        lib = self.require_library()
        engine = self.analyzer.ensure_tools(job.write, styles="styles" in wanted)
        with lib.lock:
            todo = []
            for t in self._analysable(lib):
                tasks = self._pending_tasks(t, wanted)
                if tasks and lib.has_file(t):
                    todo.append((t.id, str(lib.file_of(t)), tasks, str(lib.vector_file(t.id))))
        total, done, failed = len(todo), 0, 0
        if not total:
            return "All songs are analysed"
        job.write(f"{total} songs to analyse ({engine}): " + ", ".join(TASK_LABELS[t] for t in sorted(wanted)))
        notation = self.settings.key_notation
        unsaved = 0

        def on_result(res: Result) -> None:
            nonlocal done, failed, unsaved
            with lib.lock:
                track = lib.tracks.get(res.track_id)
                if track is None:
                    return
                moved = str(lib.abs_path(track.path)) != res.path  # e.g. split while queued
                ans, problems, parts = res.answer, [], []
                for task in res.tasks:
                    attr = self.STATUS_FIELD[task]
                    error = res.error or (ans.get("error") if task == "base" else (ans.get(task) or {}).get("error", ""))
                    if task != "base" and not res.error and task not in ans:
                        error = "no result"
                    if error:
                        if not moved:  # moved files stay pending for the next run
                            setattr(track, attr, "failed")
                            problems.append(f"{TASK_LABELS[task]}: {error}")
                        continue
                    setattr(track, attr, "done")
                    if task == "base":
                        track.bpm, track.key, track.analysis_engine = ans.get("bpm"), ans.get("key"), ans.get("engine", "")
                        track.analysis_error = ""
                        parts.append(f"{track.bpm:6.1f} BPM  {format_key(track.key, notation):>3}")
                    elif task == "features":
                        track.energy = ans["features"].get("energy")
                        parts.append(f"energy {track.energy}")
                    elif task == "styles":
                        track.styles = ans["styles"].get("top", [])
                        if track.styles:
                            parts.append(track.styles[0][0].split("---")[-1])
                if problems:
                    failed += 1
                    track.extra_error = "; ".join(problems)
                    if "base" in res.tasks and track.analysis == "failed":
                        track.analysis_error = track.extra_error
                    job.write(f"FAILED {track.artist_line} - {track.title}: {track.extra_error}")
                else:
                    job.write(f"{'  '.join(parts)}  {track.artist_line} - {track.title}")
                done += 1
                unsaved += 1
                job.progress = done / total
                if unsaved >= 10:
                    lib.save()
                    unsaved = 0

        try:
            self.analyzer.run(todo, on_result, job.write)
        except JobCancelled:
            pass  # results so far are kept; the message below says how to resume
        finally:
            with lib.lock:
                lib.save()
        if job.cancel_requested:
            return f"Paused - {done} of {total} analysed, {total - done} left (Resume in Settings > Analysis)"
        return f"{done - failed} songs analysed" + (f", {failed} failed" if failed else "")

    # ------------------------------------------------------------------ split recommendations
    def recommendations(self, key: str) -> dict:
        """Suggested groups of the genre's own songs for a new sub genre (nothing is changed)."""
        s = self.settings
        if not s.rec_enabled:
            raise ServiceError("Split recommendations are switched off (Settings > Split recommendations)")
        lib = self.require_library()
        pl = self._playlist(key)
        with lib.lock:
            tracks = [lib.tracks[t] for t in pl.members if t in lib.tracks and lib.has_file(lib.tracks[t])]
            payload_tracks = [{"id": t.id, "bpm": t.bpm, "energy": t.energy, "file": str(lib.vector_file(t.id))}
                              for t in tracks]
            coverage = {"songs": len(tracks), "bpm": sum(t.analysis == "done" for t in tracks),
                        "features": sum(t.features_status == "done" for t in tracks),
                        "styles": sum(t.styles_status == "done" for t in tracks)}
        signals = {"bpm": s.rec_bpm, "energy": s.rec_energy, "timbre": s.rec_timbre, "styles": s.rec_styles}
        labels = self.analyzer.model_dir / STYLE_MODEL_FILES[1]
        result = {"suggestions": [], "maps": {}}
        if len(tracks) >= 2 * s.rec_min_group:
            try:
                result = run_recommendations(self.deps, {
                    "tracks": payload_tracks, "signals": signals, "min_group": s.rec_min_group,
                    "labels_file": str(labels) if labels.exists() else None})
            except RecommendError as exc:
                raise ServiceError(str(exc)) from exc
        return {**result, "coverage": coverage, "signals": signals, "min_group": s.rec_min_group,
                "tasks": self.analysis_status()["tasks"]}

    def _playlist(self, key: str) -> Playlist:
        pl = self.require_library().find_playlist(key)
        if pl is None:
            raise ServiceError(f"Playlist '{key}' not found")
        return pl

    def submit_add_playlist(self, name: str, url: str, create_on_spotify: bool = False,
                            song_list: str | None = None) -> Job:
        lib = self.require_library()
        key = genres.normalize_key(name)
        if lib.find_playlist(key):
            raise ServiceError(f"A playlist '{key}' already exists")
        if song_list is not None:
            return self._submit_add_from_list(key, song_list)
        if url and not is_spotify_playlist_url(url):
            raise ServiceError("That does not look like a Spotify playlist link")
        if create_on_spotify:
            self.spotify.require()

        def run(job: Job) -> str:
            link, owner = url.strip(), ""
            if create_on_spotify:
                link = self._create_spotify_playlist(job, key, [])
                owner = self.spotify.account.user_id
            with lib.lock:
                pl = Playlist(key=key, folder=lib.folder_for_key(key), spotify_url=link, spotify_owner=owner)
                lib.playlists[key] = pl
                lib.abs_path(pl.folder).mkdir(parents=True, exist_ok=True)
                lib.save()
            job.write(f"Created {key} -> {pl.folder}")
            result = self.sync_playlist(job, pl) if url else f"{key} created"
            self.write_traktor(job, f"adding {key}")
            self.auto_analyze()
            return f"Stopped - {result}" if job.cancel_requested else result
        return self.jobs.submit(f"Add playlist {key}", run)

    def _submit_add_from_list(self, key: str, text: str) -> Job:
        """A new genre from a list of songs (one "artist - title" per line). YouTube decides
        what is downloaded; Spotify is asked afterwards, for the tags and the genre's playlist."""
        lib = self.require_library()
        lines = songlist.parse_lines(text)
        if not lines:
            raise ServiceError("The file contains no songs - write one song per line, e.g. Artist - Title")
        if len(lines) > songlist.MAX_LINES:
            raise ServiceError(f"The file has {len(lines)} songs - at most {songlist.MAX_LINES} can be added at once")

        def run(job: Job) -> str:
            with lib.lock:
                pl = Playlist(key=key, folder=lib.folder_for_key(key))
                lib.playlists[key] = pl
                lib.abs_path(pl.folder).mkdir(parents=True, exist_ok=True)
                lib.save()
            job.write(f"Created {key} -> {pl.folder}")

            job.write(f"--- Searching {len(lines)} songs on YouTube")
            results = self.spotdl.search_youtube(lines, job.write)
            found: dict[str, songlist.Found] = {}
            for line in lines:
                hit = songlist.pick_youtube(line, [songlist.Found.from_dict(c) for c in results.get(line) or []])
                if hit:
                    found[line] = hit
                    job.write(f"  {line} -> {hit.label} ({hit.url})")
                else:
                    job.write(f"  {line} -> nothing fitting on YouTube")
            job.check_cancelled()
            got = self._download_found(job, pl, lines, found)
            with lib.lock:
                problems = [f"{got['failed']} download errors"] if got["failed"] else []
                problems += [f"{got['unavailable']} not on YouTube"] if got["unavailable"] else []
                pl.last_error = ", ".join(problems)
                lib.save()

            linked = ""
            if self.spotify.connected and not job.cancel_requested:
                try:
                    link = self._create_spotify_playlist(job, key, list(pl.members))
                    with lib.lock:
                        pl.spotify_url, pl.spotify_owner, pl.last_synced = link, self.spotify.account.user_id, now_iso()
                        for tid in pl.members:
                            if lib.tracks[tid].spotify_id:
                                pl.members[tid] = SOURCE_SPOTIFY
                        lib.save()
                    linked = f", {sum(1 for s in pl.members.values() if s == SOURCE_SPOTIFY)} in the new Spotify playlist"
                except SpotifyAPIError as exc:
                    job.write(f"The Spotify playlist could not be created ({exc}) - use + SPOTIFY PLAYLIST later")
            elif not self.spotify.connected:
                job.write("No Spotify account connected: the genre has no Spotify playlist. Connect your account "
                          "in Settings before adding a list to get one.")
            self.write_traktor(job, f"adding {key}")
            self.auto_analyze()
            result = (f"{key}: {len(lines)} songs in the list, {got['downloaded']} downloaded"
                      + (f", {got['known']} already in the collection" if got["known"] else "")
                      + (f", {got['failed']} failed" if got["failed"] else "")
                      + (f", {got['unavailable']} not on YouTube" if got["unavailable"] else "") + linked
                      + (f" · NOT FOUND ({len(pl.not_found)}): {'; '.join(pl.not_found)}" if pl.not_found else ""))
            return f"Stopped - {result}" if job.cancel_requested else result
        return self.jobs.submit(f"Add playlist {key} from a list", run)

    def _download_found(self, job: Job, pl: Playlist, lines: list[str], found: dict[str, "songlist.Found"]) -> dict:
        """Download the songs of lines into a genre, as local members. found: the YouTube video
        of a line, which is what gets downloaded; Spotify gives the tags where it has the same
        recording. Lines without a song are kept in pl.not_found. Returns counts and
        'tracks' (line -> track id)."""
        lib = self.require_library()
        on_spotify = self._spotify_for_lines(job, lines, found)
        songs: dict[str, RemoteSong] = {}  # line -> what is downloaded for it
        lost: list[str] = []
        for line in lines:
            if line in on_spotify:
                raw = to_spotdl_song(on_spotify[line])
                if line in found:  # the YouTube result is downloaded, not what spotdl would pick
                    raw["download_url"] = found[line].url
                songs[line] = RemoteSong.from_dict(raw)
            elif line in found:
                songs[line] = RemoteSong.from_dict(songlist.youtube_song(found[line], line))
            else:
                lost.append(line)
        unique: dict[str, RemoteSong] = {}
        for song in songs.values():
            unique.setdefault(song.spotify_id, song)
        local = {s.spotify_id for line, s in songs.items() if line not in on_spotify}

        # asked for on purpose: also songs not found on YouTube before, or removed from the genre
        matched, to_download, known, _ = self._match_songs(
            lib, [s for s in unique.values() if s.spotify_id not in local], retry_unavailable=True)
        with lib.lock:
            for song in (s for s in unique.values() if s.spotify_id in local):
                track = lib.match(None, None, song.artists, song.title, song.duration)
                if track is not None and lib.has_file(track):
                    matched[song.spotify_id] = track.id
                else:
                    to_download.append(song)
            for song in unique.values():
                pl.blacklist.pop(song.spotify_id, None)
        order = {s.spotify_id: i for i, s in enumerate(unique.values())}
        to_download.sort(key=lambda s: order[s.spotify_id])
        for song in to_download:  # a song already known without file: this video, not an older link
            if song.spotify_id in known and song.raw.get("download_url"):
                known[song.spotify_id].youtube_url = song.raw["download_url"]
        in_collection = len(unique) - len(to_download)
        job.write(f"--- {in_collection} already in the collection, {len(to_download)} to download")
        failed, unavailable, downloaded = self._download_missing(job, lib, pl, to_download, known, matched)

        dropped: set[str] = set()
        tracks: dict[str, str] = {}
        with lib.lock:
            for line, song in songs.items():
                track = lib.tracks.get(matched.get(song.spotify_id, ""))
                if track is None:
                    continue
                if song.spotify_id in local and track.spotify_id == song.spotify_id:
                    if not lib.has_file(track):  # nothing to retry it with: not kept
                        lib.remove_track(track.id)
                        dropped.add(song.spotify_id)
                        continue
                    track.spotify_id, track.youtube_url = "", song.url
                pl.members.setdefault(track.id, SOURCE_LOCAL)
                tracks[line] = track.id
            lib.reindex()
            missing = lost + [line for line, s in songs.items() if s.spotify_id in dropped]
            pl.not_found = list(dict.fromkeys([*pl.not_found, *missing]))
            lib.save()
        for song in failed:
            job.write(f"FAILED to download: {', '.join(song.artists)} - {song.title} ({song.url})")
        for song in (s for s in to_download if s.spotify_id in unavailable):
            job.write(f"NOT ON YOUTUBE: {', '.join(song.artists)} - {song.title} ({song.url}) - "
                      f"give a YouTube link, or download it yourself and link the file")
        for line in lost:
            job.write(f"NOT FOUND: {line} - neither on YouTube nor on Spotify; check the spelling")
        return {"tracks": tracks, "downloaded": downloaded, "known": in_collection, "failed": len(failed),
                "unavailable": len(unavailable), "missing": missing}

    def submit_add_youtube(self, key: str, items: list[dict]) -> Job:
        """Add songs to a genre from YouTube links. The video is what gets downloaded; Spotify is
        asked afterwards, and a song it has goes into the genre's own Spotify playlist.
        items: {"url", "line"} - line: the entry of the genre's 'not found' list this link is for."""
        lib = self.require_library()
        pl = self._playlist(key)
        wanted: dict[str, str] = {}  # link -> line of the not-found list ("" = none)
        for item in items:
            text = str(item.get("url") or "").strip()
            if not text:
                continue
            link = youtube_url(text)
            if link is None:
                raise ServiceError(f"Not the link of a YouTube video: {text}")
            wanted.setdefault(link, str(item.get("line") or ""))
        if not wanted:
            raise ServiceError("Enter at least one YouTube link, e.g. https://www.youtube.com/watch?v=...")

        def run(job: Job) -> str:
            job.write(f"--- Reading {len(wanted)} YouTube links")
            info = self.spotdl.youtube_info(list(wanted), job.write)
            lines: list[str] = []
            found: dict[str, songlist.Found] = {}
            source: dict[str, str] = {}  # line -> link
            unreadable: list[str] = []
            for link, given in wanted.items():
                if not info.get(link):
                    unreadable.append(link)
                    job.write(f"  {link} -> could not be read (private, removed or blocked video?)")
                    continue
                video = songlist.Found.from_dict(info[link])
                video.link = link
                artists, title = (video.artists, video.title) if video.kind == "song" and video.artists \
                    else songlist.video_names(video, given)
                line = f"{', '.join(artists)} - {title}"
                if line not in found:
                    lines.append(line)
                found[line], source[line] = video, link
                job.write(f"  {link} -> {line}")
            job.check_cancelled()
            got = self._download_found(job, pl, lines, found) if lines else {"tracks": {}, "downloaded": 0, "known": 0,
                                                                              "failed": 0, "missing": []}
            added = [tid for tid in got["tracks"].values()]
            with lib.lock:
                done = {wanted[source[line]] for line in got["tracks"]}
                # a link names its video: what failed is reported here, not kept as "not found"
                pl.not_found = [x for x in pl.not_found if x not in done and x not in got["missing"]]
                lib.save()

            in_spotify = 0
            if pl.spotify_url and self.spotify.connected and not job.cancel_requested:
                try:
                    if self._owns_link(pl):
                        with lib.lock:
                            present = {lib.tracks[t].spotify_id for t, src in pl.members.items()
                                       if src == SOURCE_SPOTIFY and t in lib.tracks}
                            new = [t for t in added if lib.tracks[t].spotify_id and lib.tracks[t].spotify_id not in present]
                        self.spotify.add_tracks(playlist_id(pl.spotify_url), [lib.tracks[t].spotify_id for t in new])
                        with lib.lock:
                            for tid in added:
                                if lib.tracks[tid].spotify_id:
                                    pl.members[tid] = SOURCE_SPOTIFY
                            lib.save()
                        in_spotify = len(new)
                        job.write(f"Added {in_spotify} songs to the Spotify playlist {pl.spotify_url}")
                    else:
                        job.write("The linked Spotify playlist is not yours, so the songs are only added to the genre")
                except SpotifyAPIError as exc:
                    job.write(f"The songs could not be added to the Spotify playlist ({exc}) - they stay in the genre as local songs")
            problems = len(unreadable) + len(got["missing"])
            if not added:
                raise ServiceError("None of the links could be downloaded - see the log. Check the links, or try again later")
            self.write_traktor(job, f"adding songs from YouTube links to {key}")
            self.auto_analyze()
            return (f"{key}: {len(added)} songs added from YouTube links, {got['downloaded']} downloaded"
                    + (f", {in_spotify} added to the Spotify playlist" if in_spotify else "")
                    + (f", {problems} links failed - see the log" if problems else ""))
        return self.jobs.submit(f"Add YouTube links to {key}", run)

    def clear_not_found(self, key: str) -> dict:
        lib = self.require_library()
        pl = self._playlist(key)
        with lib.lock:
            pl.not_found = []
            lib.save()
        return {"ok": True}

    def _spotify_for_lines(self, job: Job, lines: list[str], found: dict[str, "songlist.Found"]) -> dict[str, dict]:
        """The Spotify song of each line, where Spotify has the recording that YouTube gave."""
        if not self.spotify.connected:
            job.write("--- Spotify account not connected: songs are tagged from YouTube only")
            return {}
        job.write(f"--- Looking up {len(lines)} songs on Spotify")
        hits: dict[str, dict] = {}
        for i, line in enumerate(lines):
            job.check_cancelled()
            job.progress = i / len(lines)
            try:
                hit = songlist.pick_spotify(line, self.spotify.search_tracks(songlist.search_text(line)), found.get(line))
            except SpotifyAPIError as exc:  # the downloads do not depend on Spotify
                job.write(f"Spotify search stopped ({exc}) - the remaining songs are tagged from YouTube only")
                break
            if hit:
                hits[line] = hit
                names = ", ".join(a.get("name", "") for a in hit.get("artists") or [])
                job.write(f"  {line} -> {names} - {hit.get('name', '')}")
            else:
                job.write(f"  {line} -> not on Spotify" + (" (in this version)" if line in found else ""))
        job.progress = None
        return hits

    def submit_edit_link(self, key: str, url: str) -> Job:
        pl = self._playlist(key)
        url = (url or "").strip()
        if url and not is_spotify_playlist_url(url):
            raise ServiceError("That does not look like a Spotify playlist link")

        def run(job: Job) -> str:
            lib = self.require_library()
            with lib.lock:
                # Changing the link never drops songs: existing ones stay as 'local'
                # until the new Spotify playlist contains them.
                if url != pl.spotify_url:
                    pl.members = {tid: SOURCE_LOCAL for tid in pl.members}
                    pl.spotify_owner = ""  # belongs to the old link
                pl.spotify_url = url
                lib.save()
            result = self.sync_playlist(job, pl) if url else f"{key}: link removed"
            self.write_traktor(job, f"link change of {key}")
            return result
        return self.jobs.submit(f"Change link of {key}", run)

    def spotify_playlist_info(self, key: str) -> dict:
        """Name of a genre's linked Spotify playlist and whether DJ Manager can add the prefix."""
        pl = self._playlist(key)
        pid = playlist_id(pl.spotify_url)
        if not pid:
            raise ServiceError(f"{key} is not linked to a Spotify playlist")
        self.spotify.require()
        info = self.spotify.playlist_info(pid)
        prefix = self.settings.spotify_playlist_prefix
        own = info["owner"] == self.spotify.account.user_id
        prefixed = not prefix.strip() or info["name"].startswith(prefix.rstrip())
        return {**info, "own": own, "prefixed": prefixed,
                "new_name": info["name"] if prefixed else prefix + info["name"]}

    def rename_spotify_playlist(self, key: str) -> dict:
        """Put the DJM prefix in front of the name of a linked playlist the user owns."""
        info = self.spotify_playlist_info(key)
        if not info["own"]:
            raise ServiceError("Only playlists of your own Spotify account can be renamed")
        if not info["prefixed"]:
            self.spotify.rename_playlist(playlist_id(self._playlist(key).spotify_url), info["new_name"])
        return {**info, "name": info["new_name"], "prefixed": True}

    def submit_remove_tracks(self, key: str, track_ids: list[str]) -> Job:
        pl = self._playlist(key)

        def run(job: Job) -> str:
            lib = self.require_library()
            with lib.lock:
                count = 0
                for tid in track_ids:
                    if pl.members.pop(tid, None) is None:
                        continue
                    count += 1
                    track = lib.tracks.get(tid)
                    if track and track.spotify_id:
                        pl.blacklist[track.spotify_id] = {"title": track.title, "artists": track.artists, "added_at": now_iso()}
                    if track and not lib.playlists_of(tid):
                        job.write(f"Not in any genre anymore (kept on disk, see Removed): {track.path}")
                lib.save()
            self.write_traktor(job, f"removing tracks from {key}")
            return f"{count} tracks removed from {key}"
        return self.jobs.submit(f"Remove tracks from {key}", run)

    def submit_unblacklist(self, key: str, spotify_ids: list[str]) -> Job:
        pl = self._playlist(key)

        def run(job: Job) -> str:
            lib = self.require_library()
            with lib.lock:
                for sid in spotify_ids:
                    pl.blacklist.pop(sid, None)
                lib.save()
            return f"{len(spotify_ids)} songs removed from the blacklist of {key} (added again on next update)"
        return self.jobs.submit(f"Edit blacklist of {key}", run)

    def submit_remove_playlist(self, key: str) -> Job:
        self._playlist(key)

        def run(job: Job) -> str:
            lib = self.require_library()
            with lib.lock:
                pl = lib.find_playlist(key)
                assert pl is not None
                del lib.playlists[pl.key]
                folder_rel = pl.folder.lower()
                removed_dir = lib.root / REMOVED_FOLDER / pl.key
                moved_other = moved_removed = 0

                def in_folder(rel: str) -> bool:
                    return PurePosixPath(rel).parent.as_posix().lower() == folder_rel

                for track in list(lib.tracks.values()):
                    for i, dup in enumerate(track.duplicates):
                        if in_folder(dup) and lib.abs_path(dup).exists():
                            new = move_file(lib.abs_path(dup), removed_dir)
                            track.duplicates[i] = lib.rel(new)
                            lib.record_move(dup, track.duplicates[i])
                    if not in_folder(track.path):
                        continue
                    src = lib.abs_path(track.path)
                    if not src.exists():
                        continue
                    others = sorted(lib.playlists_of(track.id), key=lambda p: p.key.lower())
                    if others:
                        dst_dir = lib.abs_path(others[0].folder)
                        moved_other += 1
                    else:
                        dst_dir = removed_dir
                        moved_removed += 1
                    new_rel = lib.rel(move_file(src, dst_dir))
                    lib.record_move(track.path, new_rel)
                    job.write(f"Moved {track.path} -> {new_rel}")
                    track.path = new_rel
                lib.reindex()
                lib.save()

                folder = lib.abs_path(pl.folder)
                leftovers = []
                if folder.is_dir():
                    leftovers = [p.name for p in folder.iterdir()]
                    if not leftovers:
                        folder.rmdir()
                        job.write(f"Deleted folder {pl.folder}")
                    else:
                        job.write(f"Folder {pl.folder} kept, it still contains: {', '.join(leftovers[:10])}")
            self.write_traktor(job, f"removing {key}")
            return f"{key} removed: {moved_other} tracks moved to other playlists, {moved_removed} moved to {REMOVED_FOLDER}"
        return self.jobs.submit(f"Remove playlist {key}", run)

    # ------------------------------------------------------------------ backups / deps / auth
    def submit_restore_backup(self, backup_id: str, restore_library: bool) -> Job:
        def run(job: Job) -> str:
            if traktor_running():
                raise TraktorError("Close Traktor before restoring a backup")
            lib = self.library
            nml = self.nml_path()
            if nml:
                self.backups.create(nml, lib.file if lib else None, "before restoring a backup", keep=self.settings.backups_to_keep)
            info = self.backups.restore(backup_id, lib.file if lib else None, restore_library)
            if restore_library:
                self.open_library()
            return f"Restored backup from {info.created_at}"
        return self.jobs.submit("Restore backup", run)

    def submit_deps(self, action: str, package: str | None = None, version: str | None = None,
                    snapshot_id: str | None = None) -> Job:
        def run(job: Job) -> str:
            if action == "install":
                versions = self.deps.install(package, version, job.write)
                return "Installed " + ", ".join(f"{k} {v}" for k, v in versions.items())
            if action == "restore":
                versions = self.deps.restore(snapshot_id or "", job.write)
                return "Restored " + ", ".join(f"{k} {v}" for k, v in versions.items())
            if action == "reinstall":
                self.deps.reinstall_venv(job.write)
                return "Dependency environment reinstalled"
            if action == "ffmpeg":
                self.deps.download_ffmpeg(job.write)
                return "ffmpeg downloaded"
            if action in ("good", "broken"):
                self.deps.mark_current(action)
                return f"Current dependency versions marked as {action}"
            raise ServiceError(f"Unknown action {action}")
        return self.jobs.submit(f"Dependencies: {action}", run)

    # ------------------------------------------------------------------ duplicates
    def _cue_data(self):
        """Traktor cue data per file, to keep the copy the user worked with."""
        nml = self.nml_path()
        if not nml or not nml.exists():
            return None
        try:
            return Collection(nml, mapper_for(self.settings, nml)).cue_data
        except TraktorError:
            return None

    def duplicate_report(self) -> dict:
        lib = self.require_library()
        with lib.lock:
            groups = dedupe.plan(lib, cue_data=self._cue_data())

        def copy(c):
            return {"path": c.path, "size": c.size, "duration": round(c.duration), "bitrate": c.bitrate,
                    "lossless": c.lossless, "cues": c.cues, "evidence": c.evidence}
        return {
            "groups": [{"track_id": g.track.id, "title": g.track.title, "artists": g.track.artist_line,
                        "playlists": [p.key for p in lib.playlists_of(g.track.id)],
                        "keep": copy(g.keep), "reason": g.reason,
                        "remove": [copy(c) for c in g.remove], "uncertain": [copy(c) for c in g.uncertain]}
                       for g in groups],
            "songs": len(groups),
            "certain_files": sum(len(g.remove) for g in groups),
            "certain_bytes": sum(c.size for g in groups for c in g.remove),
            "uncertain_files": sum(len(g.uncertain) for g in groups),
        }

    def submit_clean_duplicates(self, track_ids: list[str] | None = None, uncertain: list[str] | None = None) -> Job:
        """Move duplicate copies to the trash (certain ones, plus the selected uncertain ones)."""
        lib = self.require_library()
        nml = self.nml_path()
        if nml and nml.exists() and traktor_running():
            raise TraktorError("Close Traktor first - its references to the removed copies are updated right after")

        def run(job: Job) -> str:
            ids = set(track_ids) if track_ids else None
            with lib.lock:
                groups = dedupe.plan(lib, ids, cue_data=self._cue_data())
                job.write(f"Cleaning up {len(groups)} songs - copies go to the trash, one file per song is kept")
                try:
                    result = dedupe.clean(lib, groups, job.write, set(uncertain or []))
                finally:
                    lib.save()
            self.write_traktor(job, "cleaning up duplicates")
            mb = result["freed"] / 1e6
            return (f"{result['removed']} duplicate files moved to the trash ({mb:.0f} MB)"
                    + (f", {result['skipped']} skipped - see the log" if result["skipped"] else ""))
        return self.jobs.submit("Clean up duplicates", run, dedupe=True)

    def submit_retry_downloads(self, key: str) -> Job:
        """Download the genre's missing songs again, including those not found on YouTube before."""
        pl = self._playlist(key)
        if not pl.spotify_url and not self._missing_local_songs(pl):
            raise ServiceError(f"{key} has no songs to download")

        def run(job: Job) -> str:
            results = [self.sync_playlist(job, pl, retry_unavailable=True)] if pl.spotify_url else []
            local = self._missing_local_songs(pl)
            if local:
                job.write(f"--- {len(local)} added songs without a file")
                results.append(self._add_local_songs(job, pl, local, retry_unavailable=True))
            result = " · ".join(results)
            self.write_traktor(job, f"retrying downloads of {key}")
            self.auto_analyze()
            return result
        return self.jobs.submit(f"Retry downloads of {key}", run, dedupe=True)

    def submit_youtube_link(self, track_id: str, url: str, key: str | None = None) -> Job:
        """Download a song that has no file (e.g. not found on YouTube) from a link the user gives."""
        lib = self.require_library()
        track = lib.tracks.get(track_id)
        if track is None:
            raise ServiceError("Song not found")
        if lib.has_file(track):
            raise ServiceError("This song already has a file")
        if not track.spotify_id:
            raise ServiceError("Only songs from Spotify can be downloaded - link a file instead")
        link = youtube_url(url)
        if link is None:
            raise ServiceError("Enter the link of a YouTube video, e.g. https://www.youtube.com/watch?v=...")
        playlists = lib.playlists_of(track_id)
        target = next((p for p in playlists if key and p.key == key), playlists[0] if playlists else None)
        if target is None:
            raise ServiceError("The song is in no genre")

        def run(job: Job) -> str:
            with lib.lock:
                track.youtube_url = link  # kept: a failed download is retried with it
                lib.save()
            song = self._remote_song(track)
            failed, _, downloaded = self._download_missing(job, lib, target, [song], {song.spotify_id: track}, {})
            with lib.lock:
                if downloaded:
                    track.duration = read_info(lib.abs_path(track.path)).duration or track.duration
                lib.save()
            if not downloaded:
                raise ServiceError(f"Could not download {link} - see the log. Check the link, or try again later")
            self.write_traktor(job, "downloading a song from a YouTube link")
            self.auto_analyze()
            return f"Downloaded from your YouTube link: {track.path}"
        return self.jobs.submit(f"Download {track.title} from YouTube link", run)

    def submit_link_file(self, track_id: str, file: str, key: str | None = None) -> Job:
        """Use a file the user downloaded for a song that has none (e.g. not on YouTube)."""
        lib = self.require_library()
        track = lib.tracks.get(track_id)
        src = Path(file).expanduser()
        if track is None:
            raise ServiceError("Song not found")
        if lib.has_file(track):
            raise ServiceError("This song already has a file")
        if not src.is_file() or src.suffix.lower() not in AUDIO_EXTENSIONS:
            raise ServiceError("Choose an audio file (mp3, m4a, flac, wav, aiff, ...)")
        playlists = lib.playlists_of(track_id)
        target = next((p for p in playlists if key and p.key == key), playlists[0] if playlists else None)
        if target is None:
            raise ServiceError("The song is in no genre")

        def run(job: Job) -> str:
            with lib.lock:
                folder = lib.abs_path(target.folder)
                folder.mkdir(parents=True, exist_ok=True)
                wanted = folder / (safe_filename(f"{track.artist_line} - {track.title}") + src.suffix.lower())
                dst = wanted if src.resolve() == wanted.resolve() else unique_path(wanted)
                if dst != src:
                    shutil.move(str(src), str(dst))  # into the genre's folder, named like downloads
                tags = read_info(dst)
                track.path, track.mtime = lib.rel(dst), dst.stat().st_mtime
                track.rating = tags.rating if tags.rating is not None else track.rating
                track.duration = track.duration or tags.duration
                track.download_status, track.download_error = "", ""
                lib.reindex()
                lib.save()
            job.write(f"Linked {track.artist_line} - {track.title} -> {track.path}")
            self.write_traktor(job, "linking a file")
            self.auto_analyze()
            return f"File linked: {track.path}"
        return self.jobs.submit(f"Link file for {track.title}", run)

    def submit_create_spotify_playlist(self, key: str) -> Job:
        """Give a genre without link (e.g. an imported folder) its own Spotify playlist."""
        pl = self._playlist(key)
        if pl.spotify_url:
            raise ServiceError(f"{key} already has a Spotify playlist")
        self.spotify.require()

        def run(job: Job) -> str:
            lib = self.require_library()
            url = self._create_spotify_playlist(job, pl.key, list(pl.members))
            with lib.lock:
                pl.spotify_url, pl.spotify_owner = url, self.spotify.account.user_id
                for tid in pl.members:
                    if lib.tracks.get(tid) and lib.tracks[tid].spotify_id:
                        pl.members[tid] = SOURCE_SPOTIFY
                pl.last_synced = now_iso()
                lib.save()
            return f"{pl.key} is now linked to {url}"
        return self.jobs.submit(f"Create Spotify playlist for {key}", run)

    def submit_split(self, key: str, track_ids: list[str], sub_name: str) -> Job:
        """Move selected songs of a genre into a new sub genre.

        On Spotify two new playlists are created - one for the sub genre with the selected
        songs and one for the genre with the remaining songs. The previous playlist is left
        untouched (DJ Manager never deletes playlists). Files that live in the genre's folder
        move into the sub genre's folder; songs stored elsewhere stay where they are.
        """
        lib = self.require_library()
        pl = self._playlist(key)
        part = genres.normalize_part(sub_name)
        sub_key = genres.normalize_key(f"{pl.key}{genres.SEPARATOR}{part}") if part else ""
        if not sub_key:
            raise ServiceError("Enter a name for the new sub genre")
        if lib.find_playlist(sub_key):
            raise ServiceError(f"The genre '{sub_key}' already exists")
        selected = [t for t in track_ids if t in pl.members]
        if not selected:
            raise ServiceError("Select the songs for the new sub genre first")
        self.spotify.require()  # fail before anything changes

        def run(job: Job) -> str:
            if pl.spotify_url:
                job.write(f"Updating {pl.key} from Spotify first ...")
                self.sync_playlist(job, pl)
            job.check_cancelled()
            chosen = set(selected)
            moving = [t for t in pl.members if t in chosen]  # keeps playlist order
            staying = [t for t in pl.members if t not in chosen]
            gone = len(chosen) - len(moving)
            if gone:
                job.write(f"{gone} selected songs are no longer in {pl.key} on Spotify and are skipped")
            if not moving:
                raise ServiceError("None of the selected songs is in the playlist anymore")

            # From here on nothing is cancelled half-way: Spotify and the library stay consistent.
            sub_url = self._create_spotify_playlist(job, sub_key, moving)
            new_url = self._create_spotify_playlist(job, pl.key, staying)
            owner = self.spotify.account.user_id
            moved_files = 0
            with lib.lock:
                sources = dict(pl.members)
                sub = Playlist(key=sub_key, folder=lib.folder_for_key(sub_key), spotify_url=sub_url,
                               spotify_owner=owner, last_synced=now_iso())
                for tid in moving:
                    track = lib.tracks[tid]
                    sub.members[tid] = SOURCE_SPOTIFY if track.spotify_id else sources[tid]
                pl.members = {tid: (SOURCE_SPOTIFY if lib.tracks[tid].spotify_id else sources[tid]) for tid in staying}
                previous = pl.spotify_url
                pl.spotify_url, pl.spotify_owner, pl.last_synced = new_url, owner, now_iso()
                lib.playlists[sub_key] = sub
                sub_dir = lib.abs_path(sub.folder)
                sub_dir.mkdir(parents=True, exist_ok=True)
                folder = pl.folder.lower()
                for tid in moving:
                    track = lib.tracks[tid]
                    src = lib.abs_path(track.path)
                    if PurePosixPath(track.path).parent.as_posix().lower() != folder or not src.exists():
                        continue  # stored in another genre's folder - stays there
                    new_rel = lib.rel(move_file(src, sub_dir))
                    lib.record_move(track.path, new_rel)
                    track.path = new_rel
                    moved_files += 1
                lib.reindex()
                lib.save()
            job.write(f"Previous playlist of {pl.key} is unchanged on Spotify: {previous or '(none)'}")
            job.write(f"{moved_files} files moved to {sub.folder}/")
            self.write_traktor(job, f"splitting {pl.key}")
            return f"{sub_key} created with {len(moving)} songs, {len(staying)} stay in {pl.key}"
        return self.jobs.submit(f"Split {key}", run)

    # ------------------------------------------------------------------ discover
    def discover(self, key: str, track_ids: list[str]) -> dict:
        """Suggestions (from Deezer) for the selected songs of a genre."""
        lib = self.require_library()
        self._playlist(key)
        with lib.lock:
            tracks = [lib.tracks[t] for t in dict.fromkeys(track_ids) if t in lib.tracks]
            seeds = [Seed(t.artists, t.title, t.isrc, t.duration) for t in tracks if t.artists and t.title]
        if not seeds:
            raise ServiceError("Select the songs to find similar ones for first")

        def known(artists: list[str], title: str, duration: float) -> bool:
            return lib.match(None, None, artists, title, duration) is not None

        try:
            result = discover.suggest(self.deezer, seeds, known)
        except DiscoverError as exc:
            raise ServiceError(str(exc)) from exc
        result["used"] = min(len(seeds), discover.MAX_SEEDS)
        result["selected"] = len(seeds)
        return result

    def discover_preview(self, deezer_id: str) -> Path:
        try:
            return discover.cached_preview(self.deezer, deezer_id, paths.work_dir() / "previews")
        except (DiscoverError, ValueError) as exc:
            raise ServiceError(str(exc)) from exc

    def _spotify_song(self, deezer_id: str) -> tuple[str, RemoteSong | None]:
        """(label, the same song on Spotify) for a Deezer song."""
        track = self.deezer.track(deezer_id)
        artists, title = discover.song_artists(track), track.get("title", "")
        isrc, duration = track.get("isrc"), float(track.get("duration") or 0)
        label = f"{', '.join(artists)} - {title}"
        hits = self.spotify.search_tracks(f"isrc:{isrc}") if isrc else []
        hit = discover.pick_spotify(hits, isrc, artists, title, duration)
        if hit is None and artists:
            hits = self.spotify.search_tracks(f'track:"{track.get("title_short") or title}" artist:"{artists[0]}"')
            hit = discover.pick_spotify(hits, None, artists, title, duration)
        return label, RemoteSong.from_dict(to_spotdl_song(hit)) if hit else None

    def _owns_link(self, pl: Playlist) -> bool:
        pid = playlist_id(pl.spotify_url)
        if not pid:
            return False
        if not pl.spotify_owner:
            pl.spotify_owner = self.spotify.owner_of(pid)
        return pl.spotify_owner == self.spotify.account.user_id

    def submit_discover_add(self, key: str, deezer_ids: list[str]) -> Job:
        """Add suggested songs to a genre: the same songs are looked up on Spotify (by ISRC),
        added to the genre's linked playlist if it is the user's own, and downloaded."""
        lib = self.require_library()
        pl = self._playlist(key)
        ids = list(dict.fromkeys(str(i) for i in deezer_ids if str(i).isdigit()))
        if not ids:
            raise ServiceError("Tick the songs to add first")
        self.spotify.require()  # the Spotify song is needed to download and to keep it in sync

        def run(job: Job) -> str:
            job.write(f"Looking up {len(ids)} songs on Spotify ...")
            songs: list[RemoteSong] = []
            not_found: list[str] = []
            for did in ids:
                job.check_cancelled()
                try:
                    label, song = self._spotify_song(did)
                except DiscoverError as exc:
                    label, song = f"Deezer song {did} ({exc})", None
                if song is None:
                    not_found.append(label)
                    job.write(f"NOT ON SPOTIFY: {label} - skipped")
                    continue
                if song.spotify_id not in {s.spotify_id for s in songs}:
                    songs.append(song)
                    job.write(f"  {label} -> {song.url}")
            if not songs:
                raise ServiceError("None of the songs was found on Spotify")
            with lib.lock:
                for song in songs:  # adding a song on purpose undoes an earlier removal
                    pl.blacklist.pop(song.spotify_id, None)
                lib.save()
            skipped = f", {len(not_found)} not on Spotify" if not_found else ""

            if pl.spotify_url and self._owns_link(pl):
                with lib.lock:
                    present = {lib.tracks[t].spotify_id for t, src in pl.members.items()
                               if src == SOURCE_SPOTIFY and t in lib.tracks}
                new = [s.spotify_id for s in songs if s.spotify_id not in present]
                self.spotify.add_tracks(playlist_id(pl.spotify_url), new)
                job.write(f"Added {len(new)} songs to the Spotify playlist {pl.spotify_url}")
                result = self.sync_playlist(job, pl)
            else:
                if pl.spotify_url:
                    job.write("The linked Spotify playlist is not yours, so the songs are only added to the genre")
                result = self._add_local_songs(job, pl, songs)
            self.write_traktor(job, f"adding discovered songs to {key}")
            self.auto_analyze()
            return result + skipped
        return self.jobs.submit(f"Add discovered songs to {key}", run)

    def _add_local_songs(self, job: Job, pl: Playlist, songs: list[RemoteSong], retry_unavailable: bool = False) -> str:
        """Download songs into a genre without (an own) Spotify playlist; they become local members."""
        lib = self.require_library()
        matched, to_download, known, kept = self._match_songs(lib, songs, retry_unavailable)
        job.write(f"{len(matched) - len(known) - kept} already in the collection, {len(to_download)} to download")
        failed, unavailable, downloaded = self._download_missing(job, lib, pl, to_download, known, matched)
        with lib.lock:
            for song in songs:
                tid = matched.get(song.spotify_id)
                if tid:
                    pl.members.setdefault(tid, SOURCE_LOCAL)
            for song in failed:
                job.write(f"FAILED to download: {', '.join(song.artists)} - {song.title} ({song.url})")
            for song in (s for s in to_download if s.spotify_id in unavailable):
                job.write(f"NOT ON YOUTUBE: {', '.join(song.artists)} - {song.title} ({song.url}) - "
                          f"give a YouTube link, or download it yourself and link the file")
            lib.save()
        return (f"{pl.key}: {len(songs)} songs added, {downloaded} downloaded, {len(failed)} failed"
                + (f", {len(unavailable)} not on YouTube" if unavailable else ""))

    def _missing_local_songs(self, pl: Playlist) -> list[RemoteSong]:
        """Local members without a file that came from Spotify (added with DISCOVER)."""
        lib = self.require_library()
        songs = []
        for tid, src in pl.members.items():
            t = lib.tracks.get(tid)
            if src != SOURCE_LOCAL or not t or not t.spotify_id or lib.has_file(t):
                continue
            songs.append(self._remote_song(t))
        return songs

    @staticmethod
    def _remote_song(t: Track) -> RemoteSong:
        """A song of the library as spotdl needs it; spotdl reads the other tags from Spotify."""
        # every field of spotdl's Song has to be there; it fills the empty ones from Spotify
        return RemoteSong.from_dict({
            **{name: None for name in SONG_FIELDS},
            "song_id": t.spotify_id, "name": t.title, "artists": t.artists, "artist": t.artists[0] if t.artists else "",
            "album_name": t.album or None, "duration": t.duration, "isrc": t.isrc or None,
            "url": f"https://open.spotify.com/track/{t.spotify_id}"})

    def submit_spotify_connect(self) -> Job:
        def run(job: Job) -> str:
            name = self.spotify.login(job.write)
            return f"Spotify account connected: {name}"
        return self.account_jobs.submit("Connect Spotify account", run, dedupe=True)

    def submit_app_update(self) -> Job:
        return self.jobs.submit("Update DJ Manager", lambda job: self.updater.apply(job.write))

    def check_app_update_background(self) -> None:
        def run() -> None:
            try:
                self.updater.check()
            except Exception:  # offline, rate limited, ... - just try again next start
                pass
        threading.Thread(target=run, daemon=True).start()

    def startup(self) -> None:
        if self.settings.check_app_updates:
            self.check_app_update_background()
        if self.library and self.library.initialized and self.settings.scan_on_start:
            self.submit_rescan()  # finds songs added outside DJ Manager, then analyses them
        if self.library and self.settings.update_playlists_on_start and self.deps.is_installed() \
                and any(pl.spotify_url for pl in self.library.playlists.values()):
            self.submit_update_all()
        self.auto_analyze()  # resumes an interrupted analysis
