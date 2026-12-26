"""A genre from a text file: YouTube decides what is downloaded, Spotify links what it has."""

import pytest

from conftest import FakeSpotifyServer, connected_api, traktor_playlists, wait
from djmanager import songlist
from djmanager.service import ServiceError
from djmanager.songlist import Found, pick_spotify, pick_youtube


def yt(video, title, artist, duration=200, kind="song"):
    return {"video_id": video.ljust(11, "x"), "title": title, "artists": [artist], "album": "", "duration": duration,
            "cover": "", "kind": kind}


def sp(sid, title, artist, seconds=200):
    return {"id": sid.ljust(22, "x"), "name": title, "type": "track", "artists": [{"name": artist}],
            "duration_ms": seconds * 1000, "album": {"name": "Album", "id": "al"}, "external_ids": {"isrc": "ISRC" + sid}}


def test_parse_lines():
    text = "\ufeff# my list\n1. Phuture - Acid Tracks\n\n  Surgeon   -  Klonk \nAcid Tracks - Phuture\n---\n"
    assert songlist.parse_lines(text) == ["Phuture - Acid Tracks", "Surgeon - Klonk"]


def test_pick_youtube_takes_the_version_asked_for():
    found = [Found.from_dict(c) for c in [
        yt("live", "Around the World (Live)", "Daft Punk"), yt("edit", "Around the World (Radio Edit)", "Daft Punk"),
        yt("plain", "Around the World", "Daft Punk"), yt("other", "Da Funk", "Daft Punk")]]
    assert pick_youtube("Daft Punk - Around the World", found).video_id.startswith("plain")
    assert pick_youtube("Around the World Daft Punk", found).video_id.startswith("plain")  # title first
    assert pick_youtube("Daft Punk - Around the World (Live)", found).video_id.startswith("live")
    assert pick_youtube("Daft Punk - Revolution 909", found) is None
    # a catalogue song is preferred to a video, a fitting video to nothing
    video = Found.from_dict(yt("vid", "Daft Punk - Around the World (Official Video)", "Some Channel", kind="video"))
    assert pick_youtube("Daft Punk - Around the World", [video] + found).video_id.startswith("plain")
    assert pick_youtube("Daft Punk - Around the World", [video]) is video
    assert songlist.video_names(video, "x") == (["Daft Punk"], "Around the World")


def test_pick_spotify_needs_the_same_recording():
    hits = [sp("edit", "Around the World - Radio Edit", "Daft Punk", 242), sp("album", "Around the World", "Daft Punk", 429),
            sp("wrong", "Around the World", "ATC", 215)]
    album = Found.from_dict(yt("a", "Around the World", "Daft Punk", 430))
    assert pick_spotify("Daft Punk - Around the World", hits, album)["id"].startswith("album")
    assert pick_spotify("Daft Punk - Around the World", hits, Found.from_dict(yt("a", "Around the World", "Daft Punk", 300))) is None
    assert pick_spotify("Daft Punk - Around the World", hits, None)["id"].startswith("album")  # closest name
    assert pick_spotify("Daft Punk - Da Funk", hits, None) is None


def test_youtube_song_needs_no_spotify_lookup():
    raw = songlist.youtube_song(Found.from_dict(yt("abc", "Klonk", "Surgeon")), "Surgeon - Klonk")
    # spotdl asks Spotify when one of these is empty
    assert all(raw[f] is not None for f in ("genres", "disc_count", "tracks_count", "track_number", "album_id", "album_artist"))
    assert raw["download_url"] == "https://music.youtube.com/watch?v=abcxxxxxxxx" and raw["song_id"].isalnum()


LIST = "Daft Punk - Around the World\nNobody - Only On Youtube\nGhost - Only On Spotify\nTypo - Nowhere\n"


def add_list(env, connected=True):
    svc, fake, music, nml = env
    server = FakeSpotifyServer()
    if connected:
        svc.spotify = connected_api(svc.settings, server)
    server.catalog = [sp("world", "Around the World", "Daft Punk", 430), sp("ghost", "Only On Spotify", "Ghost")]
    fake.youtube = {"Daft Punk - Around the World": [yt("edit", "Around the World (Radio Edit)", "Daft Punk", 242),
                                                     yt("world", "Around the World", "Daft Punk", 430)],
                    "Nobody - Only On Youtube": [yt("nobody", "Only On Youtube", "Nobody")]}
    job = wait(svc.submit_add_playlist("house_french", "", song_list=LIST))
    return svc, fake, server, job


def test_genre_from_a_song_list(env):
    svc, fake, server, job = add_list(env)
    lib, pl = svc.library, svc.library.playlists["house_french"]
    by = {t.title: t for t in (lib.tracks[i] for i in pl.members)}
    assert list(by) == ["Around the World", "Only On Youtube", "Only On Spotify"]  # order of the list

    world, nobody, ghost = by["Around the World"], by["Only On Youtube"], by["Only On Spotify"]
    # on both: the YouTube result is what is downloaded, Spotify gives the id
    assert fake.links[world.spotify_id] == "https://music.youtube.com/watch?v=worldxxxxxx"
    assert world.spotify_id == "world".ljust(22, "x") and pl.members[world.id] == "spotify"
    # only on YouTube: downloaded all the same, a local song without Spotify id
    assert lib.has_file(nobody) and nobody.spotify_id == "" and pl.members[nobody.id] == "local"
    assert nobody.youtube_url == "https://music.youtube.com/watch?v=nobodyxxxxx"
    assert nobody.path == "house/french/Nobody - Only On Youtube.mp3"
    # only on Spotify: spotdl searches it itself
    assert lib.has_file(ghost) and fake.links[ghost.spotify_id] is None

    # the new Spotify playlist is linked and holds the songs Spotify has
    created = next(p for p in server.playlists.values() if p["name"].endswith("house_french"))
    assert created["items"] == [world.spotify_id, ghost.spotify_id]
    assert pl.spotify_url and pl.spotify_owner == "dj"
    assert pl.not_found == ["Typo - Nowhere"] and pl.last_error == ""
    assert any(line.startswith("NOT FOUND: Typo - Nowhere") for line in job.log)
    assert len(traktor_playlists(env[3])["house_french"]) == 3

    wait(svc.submit_sync("house_french"))  # an update keeps the song Spotify does not have
    assert set(pl.members) == {world.id, nobody.id, ghost.id} and fake.downloaded.count(world.spotify_id) == 1


def test_song_list_without_spotify_account(env):
    svc, fake, server, job = add_list(env, connected=False)
    lib, pl = svc.library, svc.library.playlists["house_french"]
    titles = [lib.tracks[i].title for i in pl.members]
    assert titles == ["Around the World", "Only On Youtube"]  # everything YouTube has
    assert not pl.spotify_url and all(not lib.tracks[i].spotify_id and lib.has_file(lib.tracks[i]) for i in pl.members)
    assert pl.not_found == ["Ghost - Only On Spotify", "Typo - Nowhere"]


def test_song_list_failed_download_and_known_songs(env):
    svc, fake, music, nml = env
    fake.youtube = {"Surgeon - Klonk": [yt("klonk", "Klonk", "Surgeon", 0)], "Nobody - Broken": [yt("broken", "Broken", "Nobody")]}
    fake.fail.add(songlist.pseudo_id("brokenxxxxx"))
    wait(svc.submit_add_playlist("techno_tools", "", song_list="Surgeon - Klonk\nNobody - Broken"))
    lib, pl = svc.library, svc.library.playlists["techno_tools"]
    assert [lib.tracks[i].path for i in pl.members] == ["techno/Surgeon - Klonk.mp3"]  # already there: not downloaded
    assert fake.downloaded == [] and not [t for t in lib.tracks.values() if t.title == "Broken"]
    assert "1 download errors" in pl.last_error


def test_song_list_must_contain_songs(env):
    with pytest.raises(ServiceError, match="no songs"):
        env[0].submit_add_playlist("techno_tools", "", song_list="# nothing\n\n")


def video(vid, title, artist, duration=200, kind="song"):
    return f"https://www.youtube.com/watch?v={vid.ljust(11, 'x')}", yt(vid, title, artist, duration, kind)


def test_not_found_songs_are_listed_and_can_get_a_link(env):
    svc, fake, server, job = add_list(env)
    pl = svc.library.playlists["house_french"]
    assert pl.not_found == ["Typo - Nowhere"] and "NOT FOUND (1): Typo - Nowhere" in job.result
    link, info = video("nowhere", "Nowhere", "Typo")
    fake.videos[link] = info
    wait(svc.submit_add_youtube("house_french", [{"url": link, "line": "Typo - Nowhere"}]))
    assert pl.not_found == []
    track = next(t for t in svc.library.tracks.values() if t.title == "Nowhere")
    assert svc.library.has_file(track) and pl.members[track.id] == "local" and track.youtube_url


def test_add_youtube_links_to_a_linked_genre(env):
    svc, fake, server, job = add_list(env)
    lib, pl = svc.library, svc.library.playlists["house_french"]
    server.catalog.append(sp("funk", "Da Funk", "Daft Punk", 330))
    funk, funk_info = video("funk", "Da Funk", "Daft Punk", 329)
    clip, clip_info = video("clip", "Somebody - Rare Dub (Official Video)", "Some Channel", 300, kind="video")
    gone, _ = video("gone", "x", "x")
    fake.videos.update({funk: funk_info, clip: clip_info})
    job = wait(svc.submit_add_youtube("house_french", [{"url": "https://youtu.be/funkxxxxxxx?t=3"}, {"url": clip}, {"url": gone}]))
    by = {t.title: t for t in (lib.tracks[i] for i in pl.members)}
    # on Spotify: the given video is downloaded, the song joins the genre's Spotify playlist
    assert fake.links[by["Da Funk"].spotify_id] == funk and pl.members[by["Da Funk"].id] == "spotify"
    created = next(p for p in server.playlists.values() if p["name"].endswith("house_french"))
    assert created["items"][-1] == by["Da Funk"].spotify_id
    # not on Spotify: a local song named after the video
    dub = by["Rare Dub"]
    assert dub.artists == ["Somebody"] and not dub.spotify_id and pl.members[dub.id] == "local" and lib.has_file(dub)
    assert "1 links failed" in job.result and pl.not_found == ["Typo - Nowhere"]
    wait(svc.submit_sync("house_french"))
    assert by["Da Funk"].id in pl.members and dub.id in pl.members


def test_add_youtube_links_needs_links(env):
    svc = env[0]
    with pytest.raises(ServiceError, match="Not the link"):
        svc.submit_add_youtube("techno_acid", [{"url": "https://example.com/x"}])
    with pytest.raises(ServiceError, match="at least one"):
        svc.submit_add_youtube("techno_acid", [{"url": " "}])
