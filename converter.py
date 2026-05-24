from __future__ import annotations

import argparse
import configparser
import io
import json
import os
import re
import struct
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

DEFAULT_TEMPO_US = 500_000
BASE_NOTES = {
    96: "kick",
    97: "snare",
}
TOM_EQUIVALENTS = {
    98: "tom_hi",
    99: "tom_mid",
    100: "tom_floor",
}
CYMBAL_EQUIVALENTS = {
    98: "hh_open",
    99: "ride",
    100: "crash_r",
}
OCTAVE_EQUIVALENTS = {
    98: 110,
    99: 111,
    100: 112,
}
STEM_FILE_TEMPLATE = "stems/full"
AUDIO_EXTENSIONS = [".ogg", ".wav", ".mp3"]
STEMS_IDS = ["guitar", "bass", "drums", "vocals", "piano", "other"]
DRUM_NOTE_TO_ID = {
    **BASE_NOTES,
    **TOM_EQUIVALENTS,
    110: "hh_open",
    111: "ride",
    112: "crash_r",
}
ARRANGEMENTS_DEFINITION = [
    {
        "id": "lead",
        "name": "Lead",
        "file": "arrangements/lead.json",
        "tuning": [-4, -4, -4, -4, -4, -4],
        "capo": 0,
    }
]
KIT_DEFINITION = [
    {"id": "kick", "name": "Kick"},
    {"id": "crash_l", "name": "Crash L"},
    {"id": "snare", "name": "Snare"},
    {"id": "hh_open", "name": "Hh Open"},
    {"id": "tom_low", "name": "Tom Low"},
    {"id": "tom_mid", "name": "Tom Mid"},
    {"id": "tom_hi", "name": "Tom Hi"},
    {"id": "crash_r", "name": "Crash R"},
    {"id": "china", "name": "China"},
    {"id": "ride", "name": "Ride"},
    {"id": "ride_bell", "name": "Ride Bell"},
    {"id": "splash", "name": "Splash"},
    {"id": "tom_floor", "name": "Tom Floor"},
]
COVER_NAMES = [
    "cover.png",
    "cover.jpg",
    "cover.jpeg",
    "album.png",
    "album.jpg",
    "album.jpeg",
    "banner.png",
    "banner.jpg",
    "banner.jpeg",
]

@dataclass
class MidiNoteEvent:
    tick: int
    note: int
    velocity: int

@dataclass
class MidiTrack:
    name: Optional[str]
    note_events: List[MidiNoteEvent]
    tempo_events: List[Tuple[int, int]]


def parse_song_ini(ini_path: Path) -> Dict[str, Optional[str]]:
    parser = configparser.ConfigParser(strict=False)
    parser.optionxform = str
    with ini_path.open("r", encoding="utf-8", errors="replace") as fp:
        parser.read_file(fp)

    if "song" not in parser:
        raise ValueError(f"Missing [song] section in {ini_path}")

    song = parser["song"]
    return {
        "title": song.get("name") or song.get("title") or song.get("songname") or ini_path.parent.name,
        "artist": song.get("artist", ""),
        "album": song.get("album", ""),
        "year": song.get("year", ""),
        "genre": song.get("genre", ""),
        "song_length_ms": song.get("song_length", ""),
    }


def find_midi_file(directory: Path) -> Path:
    candidates = [p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in {".mid", ".midi"}]
    if not candidates:
        raise FileNotFoundError("No MIDI file found in chart directory")
    for candidate in candidates:
        if candidate.name.lower() == "notes.mid":
            return candidate
    return sorted(candidates, key=lambda p: p.name)[0]


def read_variable_length(data: bytes, index: int) -> Tuple[int, int]:
    value = 0
    while True:
        if index >= len(data):
            raise ValueError("Unexpected end of MIDI data while reading variable length value")
        byte = data[index]
        index += 1
        value = (value << 7) | (byte & 0x7F)
        if not (byte & 0x80):
            break
    return value, index


def parse_midi_tracks(midi_path: Path) -> Tuple[int, List[MidiTrack]]:
    raw = midi_path.read_bytes()
    if len(raw) < 14 or raw[:4] != b"MThd":
        raise ValueError(f"Invalid MIDI header in {midi_path}")

    header_length = struct.unpack_from(
        ">I", raw, 4
    )[0]
    if header_length != 6:
        raise ValueError("Unexpected MIDI header length")

    format_type, track_count, division = struct.unpack_from(
        ">HHH", raw, 8
    )
    if division & 0x8000:
        raise ValueError("SMPTE timecode MIDI files are not supported")

    ppq = division
    pos = 14
    tracks: List[MidiTrack] = []
    for _ in range(track_count):
        if pos + 8 > len(raw) or raw[pos:pos + 4] != b"MTrk":
            raise ValueError("Expected MTrk chunk not found")
        length = struct.unpack_from(
            ">I", raw, pos + 4
        )[0]
        pos += 8
        track_data = raw[pos:pos + length]
        pos += length

        track_name: Optional[str] = None
        note_events: List[MidiNoteEvent] = []
        tempo_events: List[Tuple[int, int]] = []

        index = 0
        tick = 0
        running_status: Optional[int] = None
        while index < len(track_data):
            delta, index = read_variable_length(track_data, index)
            tick += delta
            status = track_data[index]
            if status == 0xFF:
                index += 1
                meta_type = track_data[index]
                index += 1
                length_value, index = read_variable_length(track_data, index)
                meta_data = track_data[index:index + length_value]
                index += length_value
                if meta_type == 0x03:
                    track_name = meta_data.decode("utf-8", errors="replace")
                elif meta_type == 0x51 and len(meta_data) == 3:
                    tempo = int.from_bytes(meta_data, byteorder="big")
                    tempo_events.append((tick, tempo))
                continue

            if status == 0xF0 or status == 0xF7:
                index += 1
                length_value, index = read_variable_length(track_data, index)
                index += length_value
                continue

            if status < 0x80:
                if running_status is None:
                    raise ValueError("Running status encountered without previous status byte")
                status = running_status
            else:
                index += 1
                running_status = status

            event_type = status & 0xF0
            channel = status & 0x0F
            if event_type in {0x80, 0x90, 0xA0, 0xB0, 0xE0}:
                if index + 2 > len(track_data):
                    raise ValueError("Unexpected end of MIDI event data")
                param1 = track_data[index]
                param2 = track_data[index + 1]
                index += 2
            elif event_type in {0xC0, 0xD0}:
                if index + 1 > len(track_data):
                    raise ValueError("Unexpected end of MIDI event data")
                param1 = track_data[index]
                param2 = None
                index += 1
            else:
                raise ValueError(f"Unsupported MIDI event type: 0x{event_type:X}")

            if event_type == 0x90 and param2 != 0:
                note_events.append(MidiNoteEvent(tick=tick, note=param1, velocity=param2))
            elif event_type == 0x80 or (event_type == 0x90 and param2 == 0):
                pass

        tracks.append(MidiTrack(name=track_name, note_events=note_events, tempo_events=tempo_events))

    return ppq, tracks


def select_drum_track(tracks: Sequence[MidiTrack]) -> MidiTrack:
    if not tracks:
        raise ValueError("No MIDI tracks were found")

    normalized = []
    for track in tracks:
        key = (track.name or "").upper()
        normalized.append((key, track))

    for key, track in normalized:
        if "PART DRUMS" in key or "DRUM" in key:
            return track

    for _, track in normalized:
        if any(True for note in track.note_events if note.note in DRUM_NOTE_TO_ID):
            return track

    return tracks[0]


def build_tempo_map(tracks: Sequence[MidiTrack]) -> List[Tuple[int, int]]:
    tempo_events: List[Tuple[int, int]] = []
    for track in tracks:
        tempo_events.extend(track.tempo_events)
    tempo_events.sort(key=lambda item: item[0])
    if not tempo_events or tempo_events[0][0] != 0:
        tempo_events.insert(0, (0, DEFAULT_TEMPO_US))
    return tempo_events


def tick_to_seconds(tick: int, tempo_map: Sequence[Tuple[int, int]], ppq: int) -> float:
    if tick < 0:
        raise ValueError("Negative tick value")
    elapsed = 0.0
    last_tick = 0
    current_tempo = DEFAULT_TEMPO_US
    for tempo_tick, tempo_us in tempo_map:
        if tempo_tick > tick:
            break
        elapsed += (tempo_tick - last_tick) * current_tempo / 1_000_000.0 / ppq
        last_tick = tempo_tick
        current_tempo = tempo_us
    elapsed += (tick - last_tick) * current_tempo / 1_000_000.0 / ppq
    return elapsed


def build_drum_hits(note_events: Sequence[MidiNoteEvent], tempo_map: Sequence[Tuple[int, int]], ppq: int) -> List[Dict[str, object]]:
    by_tick: Dict[int, Dict[int, int]] = {}
    for event in note_events:
        tick_map = by_tick.setdefault(event.tick, {})
        tick_map[event.note] = max(tick_map.get(event.note, 0), event.velocity)

    hits: List[Dict[str, object]] = []
    for tick in sorted(by_tick):
        notes = by_tick[tick]
        time_seconds = tick_to_seconds(tick, tempo_map, ppq)

        for base, tom_name in TOM_EQUIVALENTS.items():
            octave_note = OCTAVE_EQUIVALENTS[base]
            if base not in notes:
                continue
            if octave_note in notes:
                hits.append({"t": round(time_seconds, 6), "p": tom_name, "v": notes[base]})
            else:
                hits.append({"t": round(time_seconds, 6), "p": CYMBAL_EQUIVALENTS[base], "v": notes[base]})

        for base, octave_note in OCTAVE_EQUIVALENTS.items():
            if octave_note in notes and base not in notes:
                hits.append({"t": round(time_seconds, 6), "p": CYMBAL_EQUIVALENTS[base], "v": notes[octave_note]})

        for note, instrument in BASE_NOTES.items():
            if note not in notes:
                continue
            hits.append({"t": round(time_seconds, 6), "p": instrument, "v": notes[note]})

    hits.sort(key=lambda item: (item["t"], item["p"]))
    return hits


def yaml_safe_scalar(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if re.match(r"^[A-Za-z0-9 _\-\.]+$", text):
        return text
    return json.dumps(text)


def dump_manifest_yaml(metadata: Dict[str, object], stems_definition: Sequence[Dict[str, str]]) -> str:
    lines: List[str] = []
    for key in ["title", "artist", "album", "year", "duration", "genre", "cover"]:
        if key not in metadata or metadata[key] is None:
            continue
        lines.append(f"{key}: {yaml_safe_scalar(metadata[key])}")

    lines.append("stems:")
    for stem in stems_definition:
        lines.append(f"- id: {yaml_safe_scalar(stem['id'])}")
        lines.append(f"  file: {yaml_safe_scalar(stem['file'])}")
        lines.append(f"  default: '{stem['default']}'")

    lines.append("arrangements:")
    for arrangement in ARRANGEMENTS_DEFINITION:
        lines.append(f"- id: {yaml_safe_scalar(arrangement['id'])}")
        lines.append(f"  name: {yaml_safe_scalar(arrangement['name'])}")
        lines.append(f"  file: {yaml_safe_scalar(arrangement['file'])}")
        lines.append("  tuning:")
        for tune in arrangement["tuning"]:
            lines.append(f"  - {tune}")
        lines.append(f"  capo: {arrangement['capo']}")

    lines.append("drum_tab: drum_tab.json")
    return "\n".join(lines) + "\n"


def locate_cover_file(directory: Path) -> Optional[Path]:
    for name in COVER_NAMES:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def find_audio_file(directory: Path) -> Optional[Path]:
    ogg_files = [file for file in sorted(directory.iterdir(), key=lambda p: p.name) if file.is_file() and file.suffix.lower() == ".ogg"]
    if ogg_files:
        return ogg_files[0]
    for file in sorted(directory.iterdir(), key=lambda p: p.name):
        if file.is_file() and file.suffix.lower() in AUDIO_EXTENSIONS:
            return file
    return None


def make_stems_definition(stem_file: str) -> List[Dict[str, str]]:
    return [{"id": stem_id, "file": stem_file, "default": "on"} for stem_id in STEMS_IDS]


def arrangement_json_text(arrangement: Dict[str, object]) -> str:
    return json.dumps(
        {
            "id": arrangement["id"],
            "name": arrangement["name"],
            "tuning": arrangement["tuning"],
            "capo": arrangement["capo"],
            "notes": [],
            "sections": [],
        },
        indent=2,
    )


def format_output_path(source_dir: Path, explicit_output: Optional[Path]) -> Path:
    if explicit_output:
        return explicit_output
    safe_name = re.sub(r"[<>:/\\\"\|\?\*]+", "_", source_dir.name).strip()
    if not safe_name:
        safe_name = "converted"
    return source_dir.with_name(safe_name + ".sloppak")


def create_sloppak(
    chart_dir: Path,
    output_path: Path,
    manifest: str,
    drum_tab: str,
    stems_audio_path: Optional[Path] = None,
    stems_audio_arcname: Optional[str] = None,
    cover_path: Optional[Path] = None,
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.yaml", manifest)
        archive.writestr("drum_tab.json", drum_tab)
        for arrangement in ARRANGEMENTS_DEFINITION:
            archive.writestr(arrangement["file"], arrangement_json_text(arrangement))
        if stems_audio_path is not None and stems_audio_arcname is not None:
            archive.write(stems_audio_path, arcname=stems_audio_arcname)
        if cover_path is not None:
            archive.write(cover_path, arcname=cover_path.name)


def convert_chart(chart_dir: Path, output_path: Path) -> Path:
    chart_dir = chart_dir.resolve()
    if not chart_dir.is_dir():
        raise FileNotFoundError(f"Chart directory not found: {chart_dir}")

    ini_file = chart_dir / "song.ini"
    if not ini_file.is_file():
        raise FileNotFoundError(f"song.ini missing from chart directory: {chart_dir}")

    song_info = parse_song_ini(ini_file)
    midi_file = find_midi_file(chart_dir)
    ppq, tracks = parse_midi_tracks(midi_file)
    tempo_map = build_tempo_map(tracks)
    drum_track = select_drum_track(tracks)
    hits = build_drum_hits(drum_track.note_events, tempo_map, ppq)

    duration = None
    if song_info.get("song_length_ms"):
        try:
            duration = round(int(song_info["song_length_ms"]) / 1000.0, 3)
        except ValueError:
            duration = None
    if duration is None and hits:
        duration = round(max(hit["t"] for hit in hits), 3)

    manifest_data: Dict[str, object] = {
        "title": song_info.get("title", ""),
        "artist": song_info.get("artist", ""),
        "album": song_info.get("album", ""),
    }
    if song_info.get("year"):
        try:
            manifest_data["year"] = int(song_info["year"])
        except ValueError:
            manifest_data["year"] = song_info["year"]
    if song_info.get("genre"):
        manifest_data["genre"] = song_info.get("genre")
    if duration is not None:
        manifest_data["duration"] = duration

    cover_file = locate_cover_file(chart_dir)
    if cover_file is not None:
        manifest_data["cover"] = cover_file.name

    audio_file = find_audio_file(chart_dir)
    stem_file_name = f"{STEM_FILE_TEMPLATE}{audio_file.suffix.lower()}" if audio_file is not None else f"{STEM_FILE_TEMPLATE}.ogg"
    stems_definition = make_stems_definition(stem_file_name)

    manifest_text = dump_manifest_yaml(manifest_data, stems_definition)
    drum_tab_text = json.dumps(
        {"version": 1, "name": "Drums", "kit": KIT_DEFINITION, "hits": hits},
        indent=2,
    )

    create_sloppak(
        chart_dir,
        output_path,
        manifest_text,
        drum_tab_text,
        stems_audio_path=audio_file,
        stems_audio_arcname=stem_file_name if audio_file is not None else None,
        cover_path=cover_file,
    )
    return output_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert a Phase Shift drum chart folder into a Slopsmith .sloppak package."
    )
    parser.add_argument("chart_folder", type=Path, help="Path to a Phase Shift chart folder")
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=None,
        help="Optional output .sloppak path",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        output_path = format_output_path(args.chart_folder, args.output)
        created = convert_chart(args.chart_folder, output_path)
        print(f"Created sloppak: {created}")
        return 0
    except Exception as exc:
        print(f"Error: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
