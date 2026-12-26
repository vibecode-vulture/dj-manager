from pathlib import Path
import xml.etree.ElementTree as ET

from djmanager.library import Library
from djmanager.traktor import Collection, PathMapper, PlaylistNode, TrackMeta

EXISTING = """<?xml version="1.0" encoding="UTF-8" standalone="no" ?>
<NML VERSION="19"><HEAD COMPANY="www.native-instruments.com" PROGRAM="Traktor"></HEAD>
<MUSICFOLDERS></MUSICFOLDERS>
<COLLECTION ENTRIES="1"><ENTRY TITLE="Old" ARTIST="A"><LOCATION DIR="{dir}" FILE="old.mp3" VOLUME="Z:" VOLUMEID="z:"></LOCATION>
<CUE_V2 NAME="Cue 1" TYPE="0" START="1000.0"></CUE_V2></ENTRY></COLLECTION>
<SETS ENTRIES="0"></SETS>
<PLAYLISTS><NODE TYPE="FOLDER" NAME="$ROOT"><SUBNODES COUNT="1">
<NODE TYPE="PLAYLIST" NAME="My own"><PLAYLIST ENTRIES="1" TYPE="LIST" UUID="abc"><ENTRY><PRIMARYKEY TYPE="TRACK" KEY="Z:{dir}old.mp3"></PRIMARYKEY></ENTRY></PLAYLIST></NODE>
</SUBNODES></NODE></PLAYLISTS><INDEXING></INDEXING></NML>"""


def tdir(path):
    return "/:" + "".join(f"{p}/:" for p in path.parts[1:])


def test_wine_mapping(wine, tmp_path):
    prefix, _ = wine
    mapper = PathMapper("wine", prefix)
    loc = mapper.location(tmp_path / "music" / "a b.mp3")
    assert loc.volume == "Z:"
    assert loc.dir == tdir(tmp_path / "music")
    inside = mapper.location(prefix / "drive_c" / "x" / "y.mp3")
    assert inside.volume == "C:" and inside.dir == "/:x/:" and inside.key == "C:/:x/:y.mp3"


def test_collection_roundtrip(wine, tmp_path):
    prefix, nml = wine
    music = tmp_path / "music"
    music.mkdir()
    nml.write_text(EXISTING.format(dir=tdir(music)), encoding="utf-8")
    (music / "new").mkdir()
    new_file = music / "new" / "song.mp3"
    new_file.write_bytes(b"x")

    col = Collection(nml, PathMapper("wine", prefix))
    assert col.ensure_entry(TrackMeta(new_file, "Song", "Artist", "Alb", 123.4))
    assert not col.ensure_entry(TrackMeta(new_file, "Song", "Artist"))
    assert col.move(music / "old.mp3", music / "new" / "old.mp3")
    col.set_managed_tree("DJ Manager", [
        PlaylistNode("techno", [new_file], [PlaylistNode("techno_acid", [new_file])]),
        PlaylistNode("house", []),
    ])
    col.save()

    root = ET.parse(nml).getroot()
    assert root.find("COLLECTION").get("ENTRIES") == "2"
    old = [e for e in root.iter("ENTRY") if e.get("TITLE") == "Old"][0]
    assert old.find("LOCATION").get("DIR") == tdir(music / "new")
    assert old.find("CUE_V2") is not None  # cue points survive moves
    keys = [pk.get("KEY") for pk in root.iter("PRIMARYKEY")]
    assert f"Z:{tdir(music / 'new')}old.mp3" in keys  # user's playlist follows the move
    top = root.find("PLAYLISTS/NODE/SUBNODES")
    names = [n.get("NAME") for n in top.findall("NODE")]
    assert names == ["My own", "DJ Manager"]
    managed = top.findall("NODE")[1]
    techno = managed.find("SUBNODES/NODE")
    assert techno.get("TYPE") == "FOLDER" and techno.get("NAME") == "techno"
    inner = [(n.get("TYPE"), n.get("NAME")) for n in techno.findall("SUBNODES/NODE")]
    assert inner == [("PLAYLIST", "techno"), ("PLAYLIST", "techno_acid")]
    uuid_before = techno.find("SUBNODES/NODE/PLAYLIST").get("UUID")

    # rewriting keeps UUIDs and does not duplicate the managed folder
    col = Collection(nml, PathMapper("wine", prefix))
    col.set_managed_tree("DJ Manager", [PlaylistNode("techno", [new_file], [PlaylistNode("techno_acid", [])])])
    col.save()
    root = ET.parse(nml).getroot()
    top = root.find("PLAYLISTS/NODE/SUBNODES")
    assert [n.get("NAME") for n in top.findall("NODE")] == ["My own", "DJ Manager"]
    assert top.findall("NODE")[1].find("SUBNODES/NODE/SUBNODES/NODE/PLAYLIST").get("UUID") == uuid_before


def test_new_entries_are_older_than_their_file_so_traktor_reads_the_cover(tmp_path):
    """Traktor reads tags and cover art only from files newer than their entry."""
    import os
    from datetime import datetime, timezone

    song = tmp_path / "song.mp3"
    song.write_bytes(b"x")
    changed = datetime(2026, 3, 1, 0, 30, 15, tzinfo=timezone.utc)  # just after midnight
    os.utime(song, (changed.timestamp(), changed.timestamp()))

    col = Collection(tmp_path / "collection.nml", PathMapper("wine", tmp_path / "prefix"))
    assert col.ensure_entry(TrackMeta(song, "Song", "Artist"))
    entry = col.collection.find("ENTRY")
    year, month, day = (int(x) for x in entry.get("MODIFIED_DATE").split("/"))
    seconds = int(entry.get("MODIFIED_TIME"))
    stamp = datetime(year, month, day, seconds // 3600, seconds % 3600 // 60, seconds % 60, tzinfo=timezone.utc)
    assert (changed - stamp).total_seconds() == 24 * 3600
    assert entry.find("INFO").get("COVERARTID") is None  # Traktor creates its own cover cache


def mp3_file(path, cover: bool):
    """A minimal MP3 (silent MPEG frames), optionally with embedded cover art."""
    from mutagen.id3 import APIC, ID3, TIT2

    path.write_bytes((b"\xff\xfb\x90\x00" + b"\x00" * 413) * 8)
    tags = ID3()
    tags.add(TIT2(encoding=3, text="Song"))
    if cover:
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=b"\xff\xd8\xff\xe0jpeg"))
    tags.save(path)
    return path


def test_has_cover(tmp_path):
    from djmanager.audio import has_cover

    assert has_cover(mp3_file(tmp_path / "with.mp3", cover=True))
    assert not has_cover(mp3_file(tmp_path / "without.mp3", cover=False))
    assert not has_cover(tmp_path / "missing.mp3")


def test_existing_entries_without_cover_are_repaired_once(env):
    """Entries written up to 0.5 were newer than their files: Traktor never read the cover."""
    from conftest import wait

    svc, fake, music, nml = env
    lib = svc.require_library()
    files = sorted(lib.file_of(lib.tracks[tid]) for tid in lib.member_ids())  # the two songs
    with_cover, without = mp3_file(files[0], cover=True), mp3_file(files[1], cover=False)
    mapper = PathMapper("wine", nml.parents[6])

    def entries():
        col = Collection(nml, mapper)
        return col, {p: col.entries[mapper.key(p).lower()] for p in (with_cover, without)}

    wait(svc.submit_write_traktor())
    col, found = entries()
    for entry in found.values():  # as 0.5 wrote them: stamped "now", cue points added in Traktor
        entry.set("MODIFIED_DATE", "2099/1/1")
        ET.SubElement(entry, "CUE_V2", {"NAME": "Cue 1"})
    col.save()
    lib.covers_repaired = False

    job = wait(svc.submit_write_traktor())
    assert "cover art of 1 songs" in job.result
    col, found = entries()
    assert not col.needs_cover(with_cover)
    assert found[with_cover].get("MODIFIED_DATE") != "2099/1/1"
    assert found[with_cover].find("CUE_V2") is not None
    assert found[without].get("MODIFIED_DATE") == "2099/1/1"  # no cover in the file - left alone

    found[with_cover].set("MODIFIED_DATE", "2099/1/1")  # e.g. edited in Traktor afterwards
    col.save()
    wait(svc.submit_write_traktor())
    assert entries()[1][with_cover].get("MODIFIED_DATE") == "2099/1/1"  # repaired only once
    assert Library.load(music).covers_repaired


def test_mac_locations(tmp_path):
    volumes = tmp_path / "Volumes"
    (volumes / "DJ SSD").mkdir(parents=True)
    (volumes / "System Disk").symlink_to("/")
    mapper = PathMapper("mac", volumes=volumes)
    loc = mapper.location(Path("/Users/me/Music/techno/Surgeon - Klonk.mp3"))
    assert (loc.volume, loc.dir, loc.file) == ("System Disk", "/:Users/:me/:Music/:techno/:", "Surgeon - Klonk.mp3")
    ext = mapper.location(volumes / "DJ SSD" / "Music" / "a.mp3")
    assert (ext.volume, ext.dir, ext.file) == ("DJ SSD", "/:Music/:", "a.mp3")
    same = mapper.location(volumes / "System Disk" / "Users" / "a.mp3")
    assert (same.volume, same.dir) == ("System Disk", "/:Users/:")
    assert PathMapper("mac", volumes=tmp_path / "none").location(Path("/a.mp3")).volume == "Macintosh HD"
