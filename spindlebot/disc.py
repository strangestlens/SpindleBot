"""
Disc-detection helpers for music-import.sh.

CLI usage (called by shell scripts):
    python -m spindlebot.disc check <album_dir>   # print WAIT:have:need if incomplete
    python -m spindlebot.disc count <album_dir>   # print integer disc count
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

from spindlebot.core.albums import album_key

# All audio file extensions that beets can import.
# Used by disc.py, pretag.py, staging.py, and music-import.sh.
AUDIO_EXTENSIONS: frozenset[str] = frozenset({
    "flac", "mp3", "m4a", "aac", "ogg", "opus",
    "wav", "aif", "aiff", "wv", "ape", "wma",
})


def find_audio_files(album_dir: str | Path) -> list[Path]:
    """Return a sorted list of audio files directly inside album_dir."""
    album_dir = Path(album_dir)
    return sorted(
        p for p in album_dir.iterdir()
        if p.is_file() and p.suffix.lower().lstrip(".") in AUDIO_EXTENSIONS
    )


def _parse_disc_tags(f) -> tuple[int, int]:
    """
    Return (discnumber, disctotal) from a mutagen file object.

    Handles both Vorbis comment style (FLAC, OGG, Opus) and ID3 style
    (MP3, M4A) gracefully, defaulting to (1, 1) if tags are absent or
    unreadable.
    """
    if f is None or not f.tags:
        return 1, 1

    tags = f.tags

    # Vorbis comment style: dict-like, lowercase keys, list values.
    # mutagen.flac.FLAC, mutagen.oggvorbis.OggVorbis, mutagen.opus.Opus all use this.
    vorbis_dt = tags.get("disctotal") or tags.get("totaldiscs")
    vorbis_dn = tags.get("discnumber") or tags.get("disc")
    if vorbis_dt is not None or vorbis_dn is not None:
        try:
            dt = int(str((vorbis_dt or ["1"])[0]).strip())
            dn = int(str((vorbis_dn or ["1"])[0]).strip())
            return dn, dt
        except (ValueError, IndexError, TypeError):
            return 1, 1

    # ID3 style (MP3, M4A via mutagen.id3): TPOS frame = "discnum/disctotal"
    tpos = tags.get("TPOS")
    if tpos is not None:
        try:
            raw = str(tpos).strip()
            parts = raw.split("/")
            dn = int(parts[0]) if parts[0].strip().isdigit() else 1
            dt = int(parts[1]) if len(parts) > 1 and parts[1].strip().isdigit() else 1
            return dn, dt
        except (ValueError, IndexError):
            return 1, 1

    return 1, 1


def _coerce_files(album_dir_or_files: str | Path | list[Path]) -> list[Path]:
    """Accept a directory (path) or an explicit list of audio files.

    A directory is expanded via find_audio_files; a list is used as-is. This
    lets callers scope disc logic to ONE album's files even when the Import
    directory is a flat mix of several albums' rips.
    """
    if isinstance(album_dir_or_files, (str, Path)):
        return find_audio_files(album_dir_or_files)
    return list(album_dir_or_files)


def _read_disc_tags(album_dir_or_files: str | Path | list[Path]) -> tuple[set[int], set[int]]:
    """Return (disc_totals, disc_numbers) sets read from the given audio files.

    Accepts either a directory (all its audio files) or an explicit file list.
    """
    import mutagen  # local import so the module loads without mutagen installed

    disc_totals: set[int] = set()
    disc_numbers: set[int] = set()

    for path in _coerce_files(album_dir_or_files):
        try:
            f = mutagen.File(str(path))
            dn, dt = _parse_disc_tags(f)
            disc_totals.add(dt)
            disc_numbers.add(dn)
        except Exception:
            pass

    return disc_totals, disc_numbers


def _read_album_tags(path: Path) -> tuple[str | None, str | None, str | None]:
    """Best-effort (albumartist, album, mb_albumid) for grouping. Never raises."""
    import mutagen  # local import so the module loads without mutagen installed

    try:
        mf = mutagen.File(str(path), easy=True)
    except Exception:
        return None, None, None
    if mf is None:
        return None, None, None

    def first(key):
        val = mf.get(key)
        return val[0] if val else None

    albumartist = first("albumartist") or first("artist")
    album = first("album")
    mb_albumid = first("musicbrainz_albumid")
    return albumartist, album, mb_albumid


# A settings line is "Key : Value". The key is required to be slash-free so an
# identity line carrying a colon ("Artist / Album : Subtitle") is not mistaken
# for one. Deliberately unbounded in length: a cap would let a long-keyed
# setting slip past, and its value could then be read as the identity.
_SETTINGS_KEY = re.compile(r"^[^/]+ : ")


def normalize_for_match(value: str) -> str:
    """Casefolded, whitespace-collapsed artist or album for log↔tag matching."""
    return " ".join(value.split()).casefold()


def parse_xld_log(log_path: str | Path) -> tuple[str, str] | None:
    """Return (artist, album) from an XLD log header, or None if unreadable.

    XLD writes the rip identity as a bare ``Artist / Album`` line in the header
    block, before the ``Key : Value`` settings section::

        X Lossless Decoder version 20250302 (157.2)

        XLD extraction logfile from 2026-08-09 22:46:09 -0400

        Pink Floyd / Animals (2018 remix)

    Parsed from the BODY rather than the filename on purpose: XLD substitutes
    lookalike characters for "/" and ":" when building filenames, so the stem
    does not round-trip to the tag value.
    """
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    for line in text.splitlines()[:20]:
        line = line.strip()
        if not line or line.startswith(("X Lossless", "XLD ")):
            continue
        # The settings block ("Used drive : …") begins right below the header.
        # Stop rather than skip: past this point nothing is the identity, and
        # a setting whose VALUE holds a slash (a drive model, say) must never
        # be mistaken for one. The key is required to be slash-free so that
        # "Artist / Album : Subtitle" is read as an identity, not a setting —
        # an album title may legitimately contain " : ".
        if _SETTINGS_KEY.match(line):
            break
        if " / " not in line:
            continue
        artist, _, album = line.partition(" / ")
        artist, album = artist.strip(), album.strip()
        if artist and album:
            return artist, album
    return None


def group_by_album(album_dir: str | Path) -> dict[str, list[Path]]:
    """Group a directory's audio files by deterministic album_key.

    Uses the same album_key() grouping used across the DB layer (mb_albumid →
    albumartist+album). Files whose tags are wholly unreadable/absent fall into
    a single group keyed by the empty-tags album_key, so an untagged pile still
    imports as one unit rather than being silently dropped. Preserves sorted
    file order within each group.
    """
    groups: dict[str, list[Path]] = {}
    for path in find_audio_files(album_dir):
        albumartist, album, mb_albumid = _read_album_tags(path)
        key = album_key(albumartist, album, mb_albumid)
        groups.setdefault(key, []).append(path)
    return groups


def xld_batch_problem(logs: list[Path], files: list[Path]) -> str | None:
    """Compare the latest reports with the audio tracks on each disc."""
    reports: dict[str | Path, list[tuple[int, str]]] = {}
    for path in logs:
        try:
            modified = path.stat().st_mtime_ns
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return "cannot read the rip log"
        if not text.lstrip("\ufeff\n\r ").startswith("X Lossless Decoder"):
            continue
        match = re.search(r"AccurateRip Summary \(DiscID:\s*([^\s)]+)\)", text)
        key = match.group(1) if match else path
        reports.setdefault(key, []).append((modified, text))

    expected_counts = []
    for attempts in reports.values():
        latest = max(mtime for mtime, _ in attempts)
        counts = set()
        for mtime, text in attempts:
            if mtime != latest:
                continue
            problem = _report_problem(text)
            if problem:
                return problem
            # A validated report has one Track section per audio track.
            # The extra TOC entry on an Enhanced CD has no audio section.
            counts.add(len(set(re.findall(r"^Track\s+(\d+)\s*$", text, re.MULTILINE))))
        if len(counts) != 1:
            return "ambiguous XLD retry reports"
        expected_counts.append(counts.pop())
    if not expected_counts:
        return None

    import mutagen

    by_disc: dict[int, list[int | None]] = {}
    for path in files:
        try:
            audio = mutagen.File(str(path), easy=True)
            disc, _ = _parse_disc_tags(audio)
            track = (audio.get("tracknumber") or [None])[0]
            number = int(str(track).split("/")[0]) if track is not None else None
        except (OSError, ValueError, TypeError, AttributeError, mutagen.MutagenError):
            return "cannot verify XLD track tags"
        by_disc.setdefault(disc, []).append(number)
    # DiscIDs do not encode the album's disc order. Match the per-disc
    # cardinalities and reject gaps or duplicates in numbered audio.
    if sorted(map(len, by_disc.values())) != sorted(expected_counts):
        return "audio files do not match the XLD track counts per disc"
    for tracks in by_disc.values():
        if any(t is not None for t in tracks) and set(tracks) != set(range(1, len(tracks) + 1)):
            return "audio track numbers are missing or duplicated"
    return None


def xld_log_problem(log_path: str | Path, *, available_tracks: int | None = None) -> str | None:
    """Explain a cancelled/incomplete XLD rip; unrelated logs stay compatible.

    XLD writes a normal footer and even "No errors occurred" after cancellation.
    Check cancellation and the actual extracted track sections against the TOC
    before treating the log as a completion marker.
    """
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "cannot read the rip log"
    return _report_problem(text, available_tracks=available_tracks)


def _report_problem(text: str, *, available_tracks: int | None = None) -> str | None:
    if not text.lstrip("\ufeff\n\r ").startswith("X Lossless Decoder"):
        return None
    if "cancelled by user" in text.casefold() or "canceled by user" in text.casefold():
        return "XLD rip was cancelled"
    if "End of status report" not in text:
        return "XLD report is unfinished"
    if "some errors occurred" in text.casefold() or re.search(
        r"^\s*(?:Read error|Damaged sector count)\s*:\s*[1-9]\d*", text, re.MULTILINE
    ):
        return "XLD reports extraction errors"
    expected = set(re.findall(r"^\s*(\d+)\s*\|\s*\d+:\d+:\d+\s*\|", text, re.MULTILINE))
    extracted = {str(int(n)) for n in re.findall(r"^Track\s+(\d+)\s*$", text, re.MULTILINE)}
    expected = {str(int(n)) for n in expected}
    if not expected or not extracted:
        return "XLD report lacks a readable TOC or extracted tracks"
    # CD Extra appends a data session 11,400 sectors after the audio lead-out.
    # XLD lists that data track in the TOC but extracts only the audio. Require
    # AccurateRip's complete-audio confirmation as well as the exact session
    # gap, so skipping an ordinary final audio track still fails validation.
    # https://musicbrainz.org/doc/Disc_ID_Calculation
    toc = [tuple(map(int, row)) for row in re.findall(
        r"^\s*(\d+)\s*\|\s*\d+:\d+:\d+\s*\|\s*\d+:\d+:\d+"
        r"\s*\|\s*(\d+)\s*\|\s*(\d+)\s*$", text, re.MULTILINE
    )]
    verified = {str(int(n)) for n in re.findall(
        r"^\s*Track\s+(\d+)\s*:\s*OK\b", text, re.MULTILINE
    )}
    if len(toc) >= 2:
        last, previous = toc[-1], toc[-2]
        audio_tracks = expected - {str(last[0])}
        if (
            last[1] - previous[2] - 1 == 11400
            and extracted == audio_tracks == verified
            and "All tracks accurately ripped." in text
        ):
            expected = audio_tracks
    if expected and extracted != expected:
        return f"XLD extracted {len(extracted)} of {len(expected)} tracks"
    if expected and available_tracks is not None and available_tracks != len(expected):
        return f"only {available_tracks} of {len(expected)} audio files are present"
    return None


def check_wait(album_dir_or_files: str | Path | list[Path]) -> str | None:
    """
    Return "WAIT:have:need" if discs are missing, None if import can proceed.

    Holds only when every audio file agrees on disctotal > 1 and we don't
    have all discs yet.  If empty or tags are unreadable, returns None (let
    beets attempt the import rather than blocking forever).

    Accepts a directory or an explicit file list; when a mixed Import holds
    several albums, callers must pass ONE album's files so disc totals aren't
    conflated across albums.
    """
    disc_totals, disc_numbers = _read_disc_tags(album_dir_or_files)
    if not disc_totals:
        return None
    if len(disc_totals) == 1:
        disctotal = disc_totals.pop()
        if disctotal > 1 and len(disc_numbers) < disctotal:
            return f"WAIT:{len(disc_numbers)}:{disctotal}"
    return None


def count_discs(album_dir_or_files: str | Path | list[Path]) -> int:
    """Return the number of unique disc numbers across the given audio files.

    Accepts a directory or an explicit file list; pass ONE album's files so
    the count reflects that album, not everything present in a mixed Import.
    """
    _, disc_numbers = _read_disc_tags(album_dir_or_files)
    return len(disc_numbers) if disc_numbers else 1


def main(argv: list[str] | None = None) -> int:
    args = (argv if argv is not None else sys.argv)[1:]
    if len(args) < 2:
        print("Usage: python -m spindlebot.disc check|count <album_dir>", file=sys.stderr)
        return 1

    command, album_dir = args[0], args[1]

    if command == "check":
        result = check_wait(album_dir)
        if result:
            print(result)
        return 0

    if command == "count":
        print(count_discs(album_dir))
        return 0

    print(f"Unknown command: {command}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
