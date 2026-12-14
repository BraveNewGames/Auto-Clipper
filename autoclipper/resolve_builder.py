"""Build one Resolve Studio compilation from a Stage 2 manifest."""

import argparse
import json
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from contextlib import ExitStack
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from textwrap import fill
from urllib.parse import unquote, urlsplit

from .media import FFMPEG_BIN
from .resolve_manifest import verify_source_media_identity
from .resolve_multicam_xml import multicam_xml, verify_multicam_xml
from .resolve_stage1 import append_clip, isolate_mic, read_item, require


EXPORT_PREFIX = "AutoClipper Export "
TEST_PROJECT_PREFIX = "AutoClipper Stage2 Test "
DIRECTOR_TEST_PREFIX = "AutoClipper DirectorA Test "
START_TIMECODE = "01:00:00:00"
REFERENCE_TRACK_NAME = "GROUP REFERENCE AUDIO"


def validate_manifest(manifest):
    """Preflight the complete plan before making contact with Resolve."""
    if manifest["schema_version"] != 1:
        raise ValueError("Expected a schema_version 1 Resolve manifest")
    if manifest["blockers"]:
        reasons = "; ".join(item["message"] for item in manifest["blockers"])
        raise ValueError(f"Manifest has blockers: {reasons}")
    fps = manifest["fps"]
    if type(fps) is not int or fps <= 0 or not manifest["segments"]:
        raise ValueError("Expected a positive integer fps and at least one segment")
    if not isinstance(manifest["session_id"], str) or not manifest["session_id"].strip():
        raise ValueError("Expected a nonempty session ID")

    mode = manifest.get("mode")
    review = mode == "director_review"
    edit = mode == "director_edit_plan"
    if edit and any(not manifest["edit_plan"].get(key) for key in ("plan_id", "revision_id")):
        raise ValueError("Edit manifest needs plan and revision IDs")
    if review:
        origin, review_end = manifest["review_session_frames"]
        if (type(origin) is not int or type(review_end) is not int or origin >= review_end
                or not manifest["segments"][0]["angles"] or not manifest["segments"][-1]["angles"]):
            raise ValueError("Review needs covered first and last segments")
    media = {}
    segment_ids = set()
    record = 0
    for segment in manifest["segments"]:
        length = segment["duration_frames"]
        if (type(length) is not int or type(segment["record_start_frame"]) is not int
                or length <= 0 or segment["record_start_frame"] != record):
            raise ValueError("Segments need adjacent record ranges")
        if review:
            if (origin + record != segment["session_start_frame"]
                    or segment["session_end_frame"] - segment["session_start_frame"] != length
                    or segment["kind"] != ("media" if segment["angles"] else "coverage_gap")):
                raise ValueError("Review segment differs from the declared session coverage")
        elif edit and segment["kind"] == "placeholder":
            if (segment["angles"] or any(key in segment for key in (
                    "session_start_frame", "session_end_frame", "session_start", "session_end", "audio_angle"))
                    or not isinstance(segment["title"], str) or not segment["title"].strip()
                    or segment.get("placeholder_reason") not in ("planned_missing_beat", "source_unavailable")):
                raise ValueError("Placeholder needs a label and no source coordinates")
        elif edit:
            if (segment["kind"] != "media" or not segment["angles"]
                    or type(segment["session_start_frame"]) is not int
                    or type(segment["session_end_frame"]) is not int
                    or segment["session_end_frame"] - segment["session_start_frame"] != length):
                raise ValueError("Expected bounded media or a labeled placeholder")
        elif not segment["angles"]:
            raise ValueError("Segments need at least one angle")
        if not edit and ("audio_angle" in segment or "reference_angle" in segment
                         or segment.get("kind") == "placeholder"):
            raise ValueError("Slates and independent audio choices require an edit plan")
        if "reference_angle" in segment and segment.get("reference_audio") is None:
            raise ValueError("A reference source needs its GROUP REFERENCE AUDIO placement")
        # Read marker identity during preflight, before making a project.
        marker_data(segment)
        if edit:
            if segment["segment_id"] in segment_ids:
                raise ValueError("Edit segment IDs must be unique")
            segment_ids.add(segment["segment_id"])
        record += length
        reference = segment.get("reference_audio")
        # Edit plans may take the group mix from the selected mic or a separately verified covering angle.
        sources = ([*segment["angles"], *(segment[key] for key in ("audio_angle", "reference_angle")
                                          if segment.get(key) is not None)]
                   if edit else segment["angles"])
        if reference is not None:
            if review or (edit and segment.get("kind") != "media") or not any(
                    angle["pov_id"] == reference.get("pov_id")
                    and angle["part_id"] == reference.get("part_id")
                    and angle["mp4_path"] == reference.get("mp4_path")
                    and angle["source_in_frame"] == reference.get("source_in_frame")
                    and angle["source_out_frame"] == reference.get("source_out_frame")
                    and angle.get("reference_track") == reference.get("track") for angle in sources):
                raise ValueError("Reference audio must match a covered verified angle")
            track = reference["track"]
            if (reference.get("record_start_frame") != segment["record_start_frame"]
                    or reference.get("duration_frames") != length or track.get("status") != "verified"
                    or track.get("mp4_audio_title") != "Track1"
                    or track.get("resolve_channels_status") != "expected"
                    or type(track.get("mp4_audio_ordinal")) is not int
                    or len(track.get("resolve_channels", [])) != 2):
                raise ValueError("Reference audio placement or mix mapping is unverified")
        povs = set()
        paths = set()
        angles = list(segment["angles"])
        for extra in sources[len(angles):]:
            if extra not in angles:
                angles.append(extra)
        for angle in angles:
            path = Path(angle["mp4_path"])
            if not path.is_absolute() or path.suffix.lower() != ".mp4":
                raise ValueError("Each angle needs an absolute MP4 path")
            path = path.resolve()
            pov = angle["pov_id"]
            name = angle["pov_name"]
            if pov in povs or path in paths or not isinstance(name, str) or not name.strip():
                raise ValueError("Each segment needs distinct, named POV sources")
            povs.add(pov)
            paths.add(path)
            first, last = angle["source_in_frame"], angle["source_out_frame"]
            if type(first) is not int or type(last) is not int or first < 0 or last - first != length:
                raise ValueError("Each angle must cover the whole segment in source frames")
            if (review or edit) and (type(angle.get("source_frame_count")) is not int
                                     or last > angle["source_frame_count"]):
                raise ValueError("Director angle exceeds verified source frames")
            mic = angle["mic"]
            track = mic["transcriber_track"]
            expected_track = mic.get("expected_owner_track", track)
            ordinal = mic.get("mp4_audio_ordinal", track)
            title = mic.get("mp4_audio_title")
            channels = mic["resolve_channels"]
            if (mic["status"] not in ("verified", "owner_confirmed") or type(track) is not int
                    or track <= 0 or type(expected_track) is not int or expected_track != track
                    or type(ordinal) is not int or ordinal <= 0
                    or mic.get("mp4_audio_channels", 2) != 2
                    or mic.get("resolve_channels_status", "expected") != "expected"
                    or (title is not None and not isinstance(title, str)) or len(channels) != 2
                    or any(type(ch) is not int or ch <= 0 for ch in channels) or channels[0] == channels[1]):
                raise ValueError(f"Unverified stereo mic for {name}")
            binding = (pov, name, expected_track, ordinal, title, tuple(channels))
            if media.setdefault(path, binding) != binding:
                raise ValueError(f"Conflicting POV or mic mappings for {path}")
    if review and origin + record != review_end:
        raise ValueError("Review length differs from the declared session coverage")
    return media


def marker_data(segment):
    base = {key: segment[key] for key in ("event_id", "suggestion_id", "title", "segment_id")}
    base.update({key: segment[key] for key in ("candidate_ids", "note_ids", "placeholder_reason") if key in segment})
    return base


def project_is_active(manager, project, name, *, project_id=None):
    current = manager.GetCurrentProject()
    return bool(current and current.GetName() == name
                and current.GetUniqueId() == (project_id if project_id is not None else project.GetUniqueId()))


def require_director_project_manager(manager):
    names = manager.GetProjectListInCurrentFolder()
    require(names is not None, "Could not enumerate projects in the current folder")
    current = manager.GetCurrentProject()
    if current:
        name = current.GetName()
        require(name == "Untitled Project" and name.casefold() not in {n.casefold() for n in names},
                "Director requires Project Manager. Save and close the active project first.")
        pool = current.GetMediaPool()
        root = pool.GetRootFolder() if pool else None
        require(current.GetTimelineCount() == 0 and root and root.GetClipList() == []
                and root.GetSubFolderList() == [],
                "Director requires Project Manager or its empty default Untitled Project.")
        project_id = require(current.GetUniqueId(), "Missing default project ID")
        require(project_is_active(manager, current, name, project_id=project_id),
                "Director project context changed before the project-manager operation")
    return names


def create_director_project(manager, name):
    media_dir = mkdtemp(prefix="autoclipper-export-media-")
    names = require_director_project_manager(manager)
    require(name.casefold() not in {n.casefold() for n in names}, f"Export project already exists: {name}")
    return require(manager.CreateProject(name, media_dir), "Resolve refused to create an export project")


def create_export_project(manager, name):
    current = manager.GetCurrentProject()
    active_name = current.GetName() if current else ""
    owned = any(active_name.startswith(prefix) and active_name[len(prefix):].strip()
                for prefix in (EXPORT_PREFIX, TEST_PROJECT_PREFIX, "AutoClipper Stage1 "))
    require(not current or active_name == "Untitled Project" or owned,
            "Save and close the active owner project before starting a Resolve export")
    if active_name == "Untitled Project":
        root = current.GetMediaPool().GetRootFolder()
        require(current.GetTimelineCount() == 0 and root.GetClipList() == [] and root.GetSubFolderList() == [],
                "The active Untitled Project contains work. Save and close it before exporting.")
    names = manager.GetProjectListInCurrentFolder()
    require(names is not None, "Could not enumerate projects in the current folder")
    require(name.casefold() not in {n.casefold() for n in [*names, active_name]},
            f"Export project already exists: {name}")
    project = require(manager.CreateProject(name, mkdtemp(prefix="autoclipper-export-media-")),
                      "Resolve refused to create an export project")
    require(project_is_active(manager, project, name), "New export project is not active")
    require(project.GetTimelineCount() == 0, "New export project already contains timelines")
    return project


def stereo_channels(mapping):
    tracks = list(mapping["track_mapping"].values())
    require(len(tracks) == 1 and tracks[0]["type"] == "stereo"
            and not tracks[0]["mute"] and len(tracks[0]["channel_idx"]) == 2,
            "Expected one unmuted stereo owner-mic pair")
    return tracks[0]["channel_idx"]


def _track_label(value):
    """Canonical form so 'Track2', 'Track 2' and 'track 02' compare equal."""
    label = str(value).strip().casefold()
    match = re.fullmatch(r"track\s*0*(\d+)", label)
    return f"track{match[1]}" if match else label


def import_sources(pool, media, fps, created=None):
    clips = {}
    for path, (_, name, track, ordinal, title, channels) in media.items():
        items = pool.ImportMedia([str(path)])
        require(items and len(items) == 1, f"Expected one imported clip for {path}")
        clip = items[0]
        if created is not None:
            created.append(clip)
        require(Path(clip.GetClipProperty("File Path")).resolve() == path, f"Imported path differs for {path}")
        require(Fraction(clip.GetClipProperty("FPS")) == fps, f"Unexpected imported rate for {path}")
        audio = json.loads(clip.GetAudioMapping())
        inventory = audio["track_mapping"]
        matching = [key for key, entry in inventory.items()
                    if set(entry.get("channel_idx", [])) == set(channels)]
        key = str(ordinal)
        entry = inventory.get(key, {})
        labels = {str(entry[field]).strip().casefold() for field in ("name", "title", "track_name")
                  if entry.get(field)}
        track_labels = [re.fullmatch(r"track\s*0*(\d+)", label, re.I) for label in labels]
        title_conflicts = title and any(
            _track_label(label) not in {_track_label(title), _track_label(name), f"track{track}", "soundhandler"}
            for label in labels
        )
        embedded = audio.get("embedded_audio_channels", max(channels))
        require(matching == [key] and entry.get("channel_idx") == list(channels)
                and entry.get("type") == "stereo" and embedded >= max(channels)
                and not audio.get("linked_audio")
                and not title_conflicts and all(label is None or int(label[1]) == track for label in track_labels),
                f"Owner mic mismatch or ambiguity for {name} ({path}): "
                f"expected Resolve track {track} at inventory position {ordinal} "
                f"to uniquely map to embedded channels {list(channels)}")
        isolate_mic(clip, ordinal, list(channels))
        require(clip.SetName(name) and clip.GetName() == name, f"Could not set source clip name to {name}")
        clips[path] = clip
    return clips


def import_one_reference(pool, path, track, mic_clip, fps, created=None):
    """Import one separate reference item into the pool's current bin and map it to the mix pair."""
    items = pool.ImportMedia([str(path)])
    require(items and len(items) == 1, f"Could not import separate reference item for {path}")
    clip = items[0]
    if created is not None:
        created.append(clip)
    require(clip.GetUniqueId() != mic_clip.GetUniqueId(),
            f"Resolve reused the mic-mapped item for reference audio: {path}")
    require(Path(clip.GetClipProperty("File Path")).resolve() == path
            and Fraction(clip.GetClipProperty("FPS")) == fps,
            f"Reference media path or rate differs for {path}")
    mapping = json.loads(clip.GetAudioMapping())
    ordinal = str(track["mp4_audio_ordinal"])
    channels = track["resolve_channels"]
    matches = [key for key, value in mapping["track_mapping"].items()
               if value.get("channel_idx") == channels]
    require(matches == [ordinal] and mapping["track_mapping"][ordinal].get("type") == "stereo"
            and not mapping.get("linked_audio")
            and mapping.get("embedded_audio_channels", max(channels)) >= max(channels),
            f"Reference mix stream or channel mapping differs for {path}")
    isolate_mic(clip, track["mp4_audio_ordinal"], channels)
    require(clip.SetName(REFERENCE_TRACK_NAME) and clip.GetName() == REFERENCE_TRACK_NAME,
            f"Could not label reference item for {path}")
    return clip


def import_reference_sources(pool, segments, mic_clips, fps):
    references = {Path(ref["mp4_path"]).resolve(): ref["track"]
                  for segment in segments if (ref := segment.get("reference_audio"))}
    if not references:
        return {}
    root = require(pool.GetRootFolder(), "Export media pool root is unavailable")
    folder = require(pool.AddSubFolder(root, REFERENCE_TRACK_NAME), "Could not create reference audio bin")
    require(pool.SetCurrentFolder(folder), "Could not select reference audio bin")
    clips = {}
    try:
        for path, track in references.items():
            clips[path] = import_one_reference(pool, path, track, mic_clips[path], fps)
    finally:
        require(pool.SetCurrentFolder(root), "Could not restore source media bin")
    return clips


def append_reference(pool, timeline, segment, clips):
    ref = segment.get("reference_audio")
    if ref is None:
        return
    clip = clips[Path(ref["mp4_path"]).resolve()]
    require(int(clip.GetClipProperty("Frames")) >= ref["source_out_frame"],
            f"Reference source range exceeds media for {ref['part_id']}")
    append_clip(pool, clip, ref["source_in_frame"], ref["source_out_frame"],
                timeline.GetStartFrame() + ref["record_start_frame"], 2, audio_only=True)


def multicam_extent(angles_and_frames):
    """Return the edit's offset and the union of the full aligned sources."""
    lead = max(angle["source_in_frame"] for angle, _ in angles_and_frames)
    frames = lead + max(frames - angle["source_in_frame"] for angle, frames in angles_and_frames)
    return lead, frames


def multicam_source_frames(clips):
    return {path: int(clip.GetClipProperty("Frames")) for path, clip in clips.items()}


def build_segment(resolve, project, pool, timeline, segment, multicam_name, clips, fps, created=None,
                  progress=None):
    sources = []
    source_frames = {}
    for angle in segment["angles"]:
        path = Path(angle["mp4_path"]).resolve()
        clip = clips[path]
        first, last = angle["source_in_frame"], angle["source_out_frame"]
        frames = int(clip.GetClipProperty("Frames"))
        source_frames[path] = frames
        require(frames >= last, f"Source range exceeds media for {angle['part_id']}")
        sources.append((clip, first, last - 1, angle["part_id"]))

    modified = []
    try:
        for clip, first, last, part_id in sources:
            original = clip.GetMarkInOut()
            require(isinstance(original, dict), f"Could not read preexisting source marks for {part_id}")
            modified.append((clip, original, part_id))
            require(clip.SetMarkInOut(first, last), f"Could not set source marks for {part_id}")
            marks = clip.GetMarkInOut()
            expected = {"in": first, "out": last}
            require(marks.get("video") == marks.get("audio") == expected,
                    f"Source mark readback differs for {part_id}")
        items = pool.CreateMulticamClip([clip for clip, *_ in sources], {
            "name": multicam_name,
            "startTimecode": START_TIMECODE,
            "frameRate": fps,
            "angleSyncMode": resolve.MULTICAM_ANGLE_SYNC_IN,
            "angleNameMode": resolve.MULTICAM_ANGLE_NAME_CLIP,
            "multicamAudioMode": resolve.MULTICAM_AUDIO_SOURCE,
            "useFullClipExtents": True,
            "createBinForSourceClips": False,
        })
    except BaseException as original:
        try:
            restore_source_marks(modified)
        except Exception as restore_error:
            # The restore failure happened after, not because of, the original error.
            original.cleanup_failures = [*getattr(original, "cleanup_failures", []), restore_error]
        raise
    else:
        if created is not None and items:
            created.extend(items)
        restore_source_marks(modified)
    require(items and len(items) == 1, f"Resolve did not create one multicam for {multicam_name}")
    multicam = items[0]
    length = segment["duration_frames"]
    # When the SDK hides the angles, this append is provisional. Both callers
    # verify the exported structure before saving the timeline.
    lead, _, _ = read_multicam(multicam, segment, source_frames=source_frames)
    require(project.SetCurrentTimeline(timeline), "Could not activate the export timeline")
    offset = segment["record_start_frame"]
    record = timeline.GetStartFrame() + offset
    audio = segment.get("audio_angle")
    if progress:
        progress("Placing clips")
    append_clip(pool, multicam, lead, lead + length, record, 1, with_audio=audio is None)
    if audio is not None:
        source = clips[Path(audio["mp4_path"]).resolve()]
        require(int(source.GetClipProperty("Frames")) >= audio["source_out_frame"],
                "Selected audio range exceeds source media")
        append_clip(pool, source, audio["source_in_frame"], audio["source_out_frame"], record, 1, audio_only=True)
    marker = marker_data(segment)
    note = f"Event {marker['event_id']} | Suggestion {marker['suggestion_id']} | {marker['title']}"
    require(timeline.AddMarker(offset, "Blue", marker["title"] or marker["event_id"], note,
                               length, json.dumps(marker)),
            f"Could not add marker for {multicam_name}")


def render_placeholder(folder, segment, fps):
    """Create one silent labeled slate. Keep its scratch media for project reopen."""
    label = "MISSING FOOTAGE\n" + fill(segment["title"], width=38)
    (folder / "label.txt").write_text(label, encoding="utf-8")
    target = folder / "placeholder.mp4"
    executable = shutil.which("ffmpeg") or FFMPEG_BIN / "ffmpeg.exe"
    source = f"color=c=0x151a27:s=1280x720:r={fps}"
    draw = ("drawtext=textfile=label.txt:expansion=none:fontcolor=white:fontsize=48:"
            "line_spacing=14:x=(w-tw)/2:y=(h-th)/2")
    try:
        subprocess.run([str(executable), "-v", "error", "-nostdin", "-f", "lavfi", "-i", source,
                        "-vf", draw, "-frames:v", str(segment["duration_frames"]), "-an", "-c:v", "libx264",
                        "-pix_fmt", "yuv420p", str(target)], cwd=folder, capture_output=True, check=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Could not render a labeled slate with the installed ffmpeg") from exc
    return target


def build_placeholder(project, pool, timeline, segment, path, created=None):
    clips = pool.ImportMedia([str(path)])
    if created is not None and clips:
        created.extend(clips)
    require(clips and len(clips) == 1, "Could not import the missing-footage slate")
    clip = clips[0]
    name = f"MISSING FOOTAGE: {segment['title']}"
    require(clip.SetName(name), "Could not label the missing-footage slate")
    length = segment["duration_frames"]
    require(int(clip.GetClipProperty("Frames")) == length, "Slate duration differs from the plan")
    require(project.SetCurrentTimeline(timeline), "Could not activate the edit timeline")
    offset = segment["record_start_frame"]
    append_clip(pool, clip, 0, length, timeline.GetStartFrame() + offset, 1)
    require(timeline.AddMarker(offset, "Red", name, segment["placeholder_reason"], length,
                               json.dumps(marker_data(segment))), "Could not label the missing beat")


def restore_source_marks(modified):
    failures = []
    for clip, original, part_id in reversed(modified):
        try:
            require(clip.ClearMarkInOut(), "Could not clear temporary marks")
            for kind in ("video", "audio"):
                marks = original.get(kind)
                if marks:
                    require(clip.SetMarkInOut(marks["in"], marks["out"], kind), f"Could not restore {kind} marks")
            restored = clip.GetMarkInOut()
            require(all((restored.get(kind) or {}) == (original.get(kind) or {})
                        for kind in ("video", "audio")), "Restored marks differ")
        except (AttributeError, KeyError, RuntimeError, TypeError) as exc:
            failures.append(f"{part_id}: {exc}")
    require(not failures, f"Could not restore source marks: {', '.join(failures)}")


def read_multicam(multicam, segment, *, source_frames=None):
    require(multicam, "Timeline item is missing its multicam media")
    name = multicam.GetName()
    reported = multicam.GetClipProperty("Frames")
    require(multicam.GetClipProperty("Type") == "Multicam" and str(reported).isdigit(),
            f"Invalid multicam type or frame count for {name}: {reported!r}")
    expected = {Path(angle["mp4_path"]).resolve(): angle for angle in segment["angles"]}
    expected_extent = None
    if source_frames is not None:
        extents = [(angle, source_frames[path]) for path, angle in expected.items()]
        require(all(frames >= angle["source_out_frame"] for angle, frames in extents),
                f"Source range exceeds media for {name}")
        expected_extent = multicam_extent(extents)
        require(int(reported) == expected_extent[1],
                f"Multicam {name} has {reported} frames; expected {expected_extent[1]}")
    timeline = multicam.GetTimeline()
    if not timeline:
        require(expected_extent is not None, f"Missing original source frame counts for {name}")
        return (*expected_extent, None)
    require(timeline.GetTrackCount("video") == len(expected), f"Multicam angle count differs for {name}")
    rows = []
    extents = []
    for index in range(1, len(expected) + 1):
        items = timeline.GetItemListInTrack("video", index)
        require(items and len(items) == 1, f"Expected one source item per angle in {name}")
        item = items[0]
        row = read_item(item)
        angle = expected.pop(Path(row["path"]).resolve(), None)
        require(angle, f"Unexpected angle media in {name}: {row['path']}")
        frames = int(item.GetMediaPoolItem().GetClipProperty("Frames"))
        if source_frames is not None:
            require(frames == source_frames[Path(row["path"]).resolve()],
                    f"Source frame count differs in {name} angle {angle['pov_name']}")
        row["angle_name"] = timeline.GetTrackName("video", index)
        extents.append((angle, frames))
        rows.append(row)

    lead, frames = multicam_extent(extents)
    require(int(reported) == frames and (expected_extent is None or expected_extent == (lead, frames)),
            f"Multicam {name} extent differs: expected lead {lead}, duration {frames}; reported {reported}")
    origin = timeline.GetStartFrame()
    for row, (angle, source_frames) in zip(rows, extents):
        record = origin + lead - angle["source_in_frame"]
        require(angle["source_out_frame"] <= source_frames
                and row["source_start"] == 0 and row["source_end"] in (source_frames - 1, source_frames)
                and row["duration"] == source_frames
                and row["record_start"] == record and row["record_end"] == record + source_frames
                and row["angle_name"] == angle["pov_name"],
                f"Multicam {name} angle {angle['pov_name']} differs: expected full {source_frames} frames "
                f"at record frame {record}, read {row}")
    return lead, frames, rows


def reference_xml_matches(timeline, ref, record_start, length):
    """Confirm a one-frame source-start getter discrepancy via FCP 7 XML."""
    import DaVinciResolveScript

    resolve = DaVinciResolveScript.scriptapp("Resolve")
    with TemporaryDirectory(prefix="autoclipper-reference-readback-") as folder:
        path = Path(folder) / "timeline.xml"
        try:
            if not timeline.Export(str(path), resolve.EXPORT_FCP_7_XML, resolve.EXPORT_NONE):
                return False
            root = ET.parse(path).getroot()
            audio = root.find("./sequence/media/audio")
            tracks = audio.findall("track") if audio is not None else []
            if len(tracks) < 2:
                return False
            offset = record_start - timeline.GetStartFrame()
            matching = [item for item in tracks[1].findall("clipitem")
                        if int(item.findtext("start")) == offset
                        and int(item.findtext("end")) == offset + length]
            if len(matching) != 1:
                return False
            item = matching[0]
            if (int(item.findtext("in")) != ref["source_in_frame"]
                    or int(item.findtext("out")) != ref["source_out_frame"]):
                return False
            file_ref = item.find("file")
            file_id = file_ref.get("id") if file_ref is not None else None
            paths = [file_item.findtext("pathurl") for file_item in root.iter("file")
                     if file_item.get("id") == file_id and file_item.findtext("pathurl")]
            if len(paths) != 1:
                return False
            source = unquote(urlsplit(paths[0]).path)
            if re.match(r"^/[A-Za-z]:/", source):
                source = source[1:]
            return Path(source).resolve() == Path(ref["mp4_path"]).resolve()
        except (OSError, ET.ParseError, TypeError, ValueError, RuntimeError):
            return False


def read_export(timeline, segments, names, placeholders=None, *, resolve=None, fps=None, source_frames=None):
    with ExitStack() as exports:
        return _read_export(timeline, segments, names, placeholders, resolve, fps, source_frames, exports)


def _read_export(timeline, segments, names, placeholders, resolve, fps, source_frames, exports):
    xml = None
    placeholders = placeholders or {}
    record = timeline.GetStartFrame()
    tracks = {kind: sorted(timeline.GetItemListInTrack(kind, 1) or [], key=lambda item: item.GetStart())
              for kind in ("video", "audio")}
    expected_audio = sum(bool(segment["angles"]) for segment in segments)
    require(len(tracks["video"]) == expected_audio + len(placeholders) and len(tracks["audio"]) == expected_audio,
            "Export must have one video and one audio item per segment")
    has_reference = any("reference_audio" in segment for segment in segments)
    references = []
    if has_reference:
        require(timeline.GetTrackCount("audio") >= 2
                and timeline.GetTrackName("audio", 2) == REFERENCE_TRACK_NAME
                and timeline.GetTrackSubType("audio", 2) == "stereo"
                and timeline.GetIsTrackEnabled("audio", 2),
                "GROUP REFERENCE AUDIO track name, stereo format, presence or enabled state differs")
        references = sorted(timeline.GetItemListInTrack("audio", 2) or [], key=lambda item: item.GetStart())
        require(len(references) == sum(segment.get("reference_audio") is not None for segment in segments),
                "Reference audio item count differs from the manifest")
    reference_items = iter(references)
    videos, audios = iter(tracks["video"]), iter(tracks["audio"])
    rows = []
    for segment, name in zip(segments, names):
        start = record + segment["record_start_frame"]
        length = segment["duration_frames"]
        if segment.get("kind") == "placeholder":
            video = next(videos)
            row = read_item(video)
            marker = json.loads(timeline.GetMarkerCustomData(segment["record_start_frame"]))
            require(Path(row["path"]).resolve() == placeholders[segment["segment_id"]]
                    and row["record_start"] == start and row["record_end"] == start + length
                    and row["duration"] == length and row["source_start"] == 0
                    and marker == marker_data(segment), "Missing-footage slate differs from the plan")
            rows.append({**segment, "record_start_frame": start, "video": row})
            continue
        if not segment["angles"]:
            rows.append({**segment, "record_start_frame": start})
            continue
        video, audio = next(videos), next(audios)
        multicam = video.GetMediaPoolItem()
        selected_audio = segment.get("audio_angle")
        lead, frames, angles = read_multicam(multicam, segment, source_frames=source_frames)
        angle_evidence = "sdk"
        if angles is None:
            require(resolve is not None and fps, f"FCPXML export is required to verify {name}")
            if xml is None:
                xml = exports.enter_context(multicam_xml(resolve, timeline))
            angles = verify_multicam_xml(xml, fps, segment, name, lead, source_frames)
            angle_evidence = "fcpxml"
        video_row, audio_row = read_item(video), read_item(audio)
        parent_rows = [(video, video_row)]
        if selected_audio is None:
            parent_rows.append((audio, audio_row))
        for item, row in parent_rows:
            media = item.GetMediaPoolItem()
            source_start = row["source_start"]
            # Resolve can floor a source start getter. An exact XML reading can
            # corroborate this specific one-frame discrepancy.
            start_matches = source_start == lead or (angle_evidence == "fcpxml" and lead > 0
                                                     and source_start == lead - 1)
            require(media and media.GetUniqueId() == multicam.GetUniqueId() and media.GetName() == name
                    and media.GetClipProperty("Type") == "Multicam"
                    and int(media.GetClipProperty("Frames")) == frames
                    and row["record_start"] == start and row["record_end"] == start + length
                    and row["duration"] == length and start_matches,
                    f"Parent range differs for {name}: expected source start {lead}, got {source_start}")
            if source_start != lead:
                row.update(source_start_getter=source_start, source_start=lead)
        if selected_audio is not None:
            actual = audio_row
            media_item = audio.GetMediaPoolItem()
            expected = {"path": selected_audio["mp4_path"],
                        "source_start": selected_audio["source_in_frame"],
                        "record_start": start, "record_end": start + length,
                        "duration": length, "name": "not checked", "type": "not checked"}
            observed = {key: actual[key] for key in expected if key != "type"}
            observed["type"] = media_item.GetClipProperty("Type") if media_item else None
            require(Path(actual["path"]).resolve() == Path(selected_audio["mp4_path"]).resolve()
                    and actual["record_start"] == start and actual["record_end"] == start + length
                    and actual["duration"] == length and actual["source_start"] == selected_audio["source_in_frame"],
                    f"Selected microphone source or placement differs for {name}: "
                    f"expected={expected}, actual={observed}")
        audio_mapping = json.loads(audio.GetSourceAudioChannelMapping())
        stereo_channels(audio_mapping)
        marker = json.loads(timeline.GetMarkerCustomData(segment["record_start_frame"]))
        require(marker == marker_data(segment), f"Marker readback differs for {name}")
        timing = {key: segment[key] for key in ("kind", "session_start_frame", "session_end_frame", "audio_angle")
                  if key in segment}
        reference_row = None
        if ref := segment.get("reference_audio"):
            item = next(reference_items)
            media_item = item.GetMediaPoolItem()
            reference_row = read_item(item)
            expected = {"path": ref["mp4_path"], "source_start": ref["source_in_frame"],
                        "record_start": start, "record_end": start + length,
                        "duration": length, "name": REFERENCE_TRACK_NAME, "type": "not Multicam"}
            observed = {key: reference_row[key] for key in expected if key != "type"}
            observed["type"] = media_item.GetClipProperty("Type") if media_item else None
            identity_and_record = (media_item and media_item.GetClipProperty("Type") != "Multicam"
                                   and media_item.GetName() == REFERENCE_TRACK_NAME
                                   and Path(reference_row["path"]).resolve() == Path(ref["mp4_path"]).resolve()
                                   and reference_row["record_start"] == start
                                   and reference_row["record_end"] == start + length
                                   and reference_row["duration"] == length)
            source_matches = reference_row["source_start"] == ref["source_in_frame"]
            if (identity_and_record and not source_matches
                    and reference_row["source_start"] == ref["source_in_frame"] - 1
                    and reference_row["source_end"] == ref["source_out_frame"]):
                source_matches = reference_xml_matches(timeline, ref, start, length)
            require(identity_and_record and source_matches,
                    f"Reference audio source or placement differs for {name}: "
                    f"expected={expected}, actual={observed}")
            channels = ref["track"]["resolve_channels"]
            require(stereo_channels(json.loads(media_item.GetAudioMapping())) == channels
                    and stereo_channels(json.loads(item.GetSourceAudioChannelMapping())) == channels,
                    f"Reference audio channel mapping differs for {name}")
            reference_row.update(pov_id=ref["pov_id"], part_id=ref["part_id"],
                                 channels=channels, track_name=REFERENCE_TRACK_NAME)
        rows.append({
            **marker, **timing, "multicam": name, "record_start_frame": start, "duration_frames": length,
            "video": video_row, "audio": audio_row, "audio_mapping": audio_mapping,
            "angles": angles, "angle_evidence": angle_evidence,
            "multicam_source_start": lead, "multicam_frames": frames,
            "planned_angles": segment["angles"], "unavailable": segment["unavailable"],
            **({"reference_audio": reference_row} if has_reference else {}),
        })
    return rows


def build_export(manifest, *, dry_run=False, project_name=None, add_to_open=False, timeline_name=None,
                 progress=None):
    """Return the plan or a structured readback of the saved and reopened export.

    add_to_open (rough cuts only) adds a timeline to the open Auto-Clipper project instead of creating one.
    """
    media = validate_manifest(manifest)
    if add_to_open and project_name is not None:
        raise ValueError("Adding to the open project cannot be combined with a new project name")
    export_name = re.escape(f"{EXPORT_PREFIX}{manifest['session_id']} ")
    if project_name is not None and not re.fullmatch(
            rf"(?:{TEST_PROJECT_PREFIX}|{DIRECTOR_TEST_PREFIX}|{export_name})\d{{8}}-\d{{6}}", project_name):
        raise ValueError("Explicit project name must be a timestamped Stage2 Test, DirectorA Test or Export name")
    warnings = list(manifest["warnings"]) + [
        {"code": "short_segment", "event_id": segment["event_id"], "segment_id": segment["segment_id"],
         "message": f"Short multicam segment ({segment['duration_frames']} frames)."}
        for segment in manifest["segments"] if segment["angles"] and segment["duration_frames"] < manifest["fps"]
    ]
    if dry_run:
        return {"mode": "dry-run", "manifest": manifest, "warnings": warnings}
    if add_to_open:
        from .resolve_add_timeline import add_timeline_to_open_project

        result = add_timeline_to_open_project(manifest, timeline_name, progress=progress)
        result["warnings"] = warnings
        result["limitations"] = [
            "Added to the open project and verified from the live project after saving; it was not closed or reopened.",
            "Source audio provides one switchable owner-mic pair. Game audio is not identified by manifest v1.",
        ]
        return result
    mapped_director = manifest.get("mode") in {"director_review", "director_edit_plan"}
    if not mapped_director:
        for path in media:
            if not path.is_file():
                raise ValueError(f"MP4 is missing: {path}")

    slates = {}
    for segment in manifest["segments"]:
        if segment.get("kind") == "placeholder":
            folder = Path(mkdtemp(prefix="autoclipper-missing-footage-"))
            slates[segment["segment_id"]] = render_placeholder(folder, segment, manifest["fps"]).resolve()

    if mapped_director:
        verify_source_media_identity(manifest, media)

    import DaVinciResolveScript

    resolve = require(DaVinciResolveScript.scriptapp("Resolve"), "Resolve is unavailable")
    manager = require(resolve.GetProjectManager(), "Resolve project manager is unavailable")
    session = manifest["session_id"]
    name = project_name or f"{EXPORT_PREFIX}{session} {datetime.now():%Y%m%d-%H%M%S}"
    director = mapped_director or name.startswith(DIRECTOR_TEST_PREFIX)
    project_id = None
    if director:
        project = create_director_project(manager, name)
        project_id = require(project.GetUniqueId(), "Missing new Director project ID")
        require(project_is_active(manager, project, name, project_id=project_id),
                "New Director project is not active")
        require(project.GetTimelineCount() == 0, "New Director project already contains timelines")
    else:
        project = create_export_project(manager, name)
    fps = manifest["fps"]
    require(project.SetSettings({"timelineFrameRate": str(fps)}), "Could not set export frame rate")
    pool = require(project.GetMediaPool(), "Export media pool is unavailable")
    timeline = require(pool.CreateEmptyTimeline(session, START_TIMECODE), "Could not create export timeline")
    require(Fraction(timeline.GetSettings()["timelineFrameRate"]) == fps, "Export timeline rate differs")
    if progress:
        progress("Importing media")
    clips = import_sources(pool, media, fps)
    segments = manifest["segments"]
    reference_clips = (import_reference_sources(pool, segments, clips, fps)
                       if manifest.get("mode") != "director_review" else {})
    if any("reference_audio" in segment for segment in segments):
        require(timeline.AddTrack("audio", "stereo"), "Could not add stereo GROUP REFERENCE AUDIO track")
        require(timeline.SetTrackName("audio", 2, REFERENCE_TRACK_NAME)
                and timeline.GetTrackName("audio", 2) == REFERENCE_TRACK_NAME
                and timeline.GetTrackSubType("audio", 2) == "stereo",
                "Could not label stereo GROUP REFERENCE AUDIO track")
        require(timeline.SetTrackEnable("audio", 2, True)
                and timeline.GetIsTrackEnabled("audio", 2),
                "Could not enable GROUP REFERENCE AUDIO track")
    names = [f"{index:03d} {segment['segment_id']}" for index, segment in enumerate(segments, 1)]
    multicam_total = sum(bool(segment["angles"]) for segment in segments)
    multicam_index = 0
    for segment, multicam_name in zip(segments, names):
        if segment["angles"]:
            multicam_index += 1
            if progress:
                progress(f"Building multicam {multicam_index} of {multicam_total}")
            build_segment(resolve, project, pool, timeline, segment, multicam_name, clips, fps,
                          progress=progress)
            append_reference(pool, timeline, segment, reference_clips)
        elif segment.get("kind") == "placeholder":
            if progress:
                progress("Placing clips")
            build_placeholder(project, pool, timeline, segment, slates[segment["segment_id"]])
    source_frames = multicam_source_frames(clips)
    if progress:
        progress("Exporting FCPXML for verification")
    read_export(timeline, segments, names, slates, resolve=resolve, fps=fps, source_frames=source_frames)
    require(project_is_active(manager, project, name, project_id=project_id), "Export project is no longer active")
    if progress:
        progress("Saving project")
    require(manager.SaveProject(), f"Could not save {name}")
    require(project_is_active(manager, project, name, project_id=project_id), "Export project changed before reload")
    require(manager.CloseProject(project), f"Saved {name}, but could not close it for verification")
    if director:
        require_director_project_manager(manager)
    if progress:
        progress("Reopening and checking")
    reopened = require(manager.LoadProject(name), f"Saved {name}, but could not reopen it for verification")
    if director:
        require(reopened.GetUniqueId() == project_id, "Reopened Director project ID differs")
    require(project_is_active(manager, reopened, name, project_id=project_id), "Reopened export is not active")
    require(reopened.GetTimelineCount() == 1, "Reopened project must contain exactly one timeline")
    timeline = require(reopened.GetTimelineByIndex(1), "Reopened project has no timeline")
    require(timeline.GetName() == session and Fraction(timeline.GetSettings()["timelineFrameRate"]) == fps,
            "Reopened timeline name or frame rate differs")
    require(reopened.SetCurrentTimeline(timeline), "Could not activate the reopened export timeline")

    root = reopened.GetMediaPool().GetRootFolder()
    persisted = {}
    for clip in root.GetClipList() or []:
        path = clip.GetClipProperty("File Path")
        if path and Path(path).resolve() in media:
            key = Path(path).resolve()
            require(key not in persisted and key.is_file(), f"Unexpected duplicate or offline source: {key}")
            _, pov_name, _, _, _, channels = media[key]
            status = clip.GetClipProperty("Online Status")
            require(clip.GetName() == pov_name and "offline" not in str(status).casefold(),
                    f"Reopened media name or online status differs for {key}")
            require(stereo_channels(json.loads(clip.GetAudioMapping())) == list(channels),
                    f"Reopened mic mapping differs for {key}")
            persisted[key] = {"path": str(key), "pov_name": pov_name, "mic_channels": list(channels)}
    require(persisted.keys() == media.keys(), "Reopened export is missing source media")
    if reference_clips:
        folder = next((item for item in root.GetSubFolderList() or []
                       if item.GetName() == REFERENCE_TRACK_NAME), None)
        require(folder, "Reopened reference audio bin is missing")
        reference_paths = {Path(clip.GetClipProperty("File Path")).resolve() for clip in folder.GetClipList() or []}
        require(reference_paths == reference_clips.keys(), "Reopened reference media differs")
        for clip in folder.GetClipList() or []:
            path = Path(clip.GetClipProperty("File Path")).resolve()
            track = next(segment["reference_audio"]["track"] for segment in segments
                         if segment.get("reference_audio") and Path(segment["reference_audio"]["mp4_path"]).resolve() == path)
            require(clip.GetName() == REFERENCE_TRACK_NAME
                    and stereo_channels(json.loads(clip.GetAudioMapping())) == track["resolve_channels"],
                    f"Reopened reference mapping differs for {path}")
    rows = read_export(timeline, segments, names, slates, resolve=resolve, fps=fps, source_frames=source_frames)
    limitations = [
        "Source audio provides one switchable owner-mic pair. Game audio is not identified by manifest v1.",
    ]
    identity = {}
    if name.startswith(DIRECTOR_TEST_PREFIX):
        identity = {"project_id": require(reopened.GetUniqueId(), "Missing project ID"),
                    "timeline_id": require(timeline.GetUniqueId(), "Missing timeline ID")}
    review = {key: manifest[key] for key in ("mode", "review_session_frames", "uncovered_edges", "edit_plan")
              if key in manifest}
    result = {"project": name, "timeline": session, "fps": fps, "reopened": True, **identity, **review,
              "sources": list(persisted.values()), "segments": rows,
              "warnings": warnings, "limitations": limitations}
    if identity and manifest.get("mode") != "director_edit_plan":
        from .director_poc.receipt import record_review_receipt

        record_review_receipt(manifest, result, timeline)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--add-to-open", action="store_true",
                        help="Rough cuts only: add a timeline to the open Auto-Clipper project (no new project)")
    parser.add_argument("--timeline-name", help="Base timeline name for --add-to-open (made unique)")
    parser.add_argument("--project", help="Optional new project name: AutoClipper Stage2 Test YYYYMMDD-HHMMSS "
                                          "or AutoClipper Export <session_id> YYYYMMDD-HHMMSS")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Print the plan without contacting Resolve")
    mode.add_argument("--execute", action="store_true",
                      help="Approved Resolve window only. Save and close the active owner project first.")
    parser.add_argument("--result-file", type=Path,
                        help="Also write the JSON result to this new file (for callers such as the UI)")
    parser.add_argument("--progress-file", type=Path, help="Write build phases for the UI")
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        if args.result_file is not None and args.result_file.exists():
            raise ValueError(f"Result file already exists: {args.result_file}")
        def progress(phase):
            if args.progress_file is not None:
                try:
                    with args.progress_file.open("a", encoding="utf-8") as stream:
                        stream.write(phase + "\n")
                except OSError:
                    pass  # Display status must not change the build outcome.

        result = build_export(manifest, dry_run=args.dry_run, project_name=args.project,
                              add_to_open=args.add_to_open, timeline_name=args.timeline_name,
                              progress=progress if args.progress_file is not None else None)
        if args.result_file is not None:
            from .store import _write_json
            _write_json(args.result_file, result)
        print(json.dumps(result, indent=2))
    except (AttributeError, ImportError, KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        parser.exit(1, describe_failure(exc))


def describe_failure(exc):
    """Original error first, then its causes, then later cleanup failures, each labelled."""
    lines = [f"Resolve export stopped: {exc}"]
    cause = exc.__cause__
    while cause is not None:
        lines.append(f"Caused by: {cause}")
        cause = cause.__cause__
    lines.extend(f"Cleanup also failed: {failure}" for failure in getattr(exc, "cleanup_failures", []))
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
