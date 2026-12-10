"""Verify the simple, unretimed multicam layout exported by Resolve as FCPXML."""

import re
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from tempfile import mkdtemp
from urllib.parse import unquote, urlsplit

from .resolve_stage1 import require


def export_fcpxml(resolve, timeline, folder):
    """Try the FCPXML versions exposed by this SDK, preserving diagnostic output."""
    for version in ("1_13", "1_12", "1_11", "1_10", "1_9", "1_8", "1_7", "1_6", "1_5", "1_4", "1_3"):
        export_format = getattr(resolve, f"EXPORT_FCPXML_{version}", None)
        if export_format is None:
            continue
        path = folder / f"timeline-{version}.fcpxml"
        if timeline.Export(str(path), export_format, resolve.EXPORT_NONE) and path.is_file():
            return path
    raise RuntimeError("Resolve did not produce an FCPXML file")


@contextmanager
def multicam_xml(resolve, timeline):
    folder = Path(mkdtemp(prefix="autoclipper-multicam-readback-"))
    try:
        path = export_fcpxml(resolve, timeline, folder)
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError, KeyError, TypeError, ValueError, RuntimeError) as exc:
        raise RuntimeError(f"Multicam FCPXML verification failed: {exc}. Diagnostic folder: {folder}") from exc
    yield root
    try:
        path.unlink()
        if not any(folder.iterdir()):
            folder.rmdir()
    except OSError:
        pass


def one(nodes, description):
    require(len(nodes) == 1, f"Expected exactly one {description}, found {len(nodes)}")
    return nodes[0]


def frame_time(node, attr, fps, default=None):
    value = node.get(attr, default)
    require(value and re.fullmatch(r"-?\d+(?:/\d+)?s", value), f"Missing or invalid {node.tag} {attr}: {value}")
    try:
        frames = Fraction(value[:-1]) * fps
    except ZeroDivisionError as exc:
        raise ValueError(f"Invalid time denominator for {node.tag} {attr}: {value}") from exc
    require(frames.denominator == 1, f"Sub-frame {node.tag} {attr}: {value}")
    return int(frames)


def asset_path(asset):
    originals = [rep for rep in asset.findall("media-rep") if rep.get("kind") == "original-media"]
    uri = one(originals, "original-media representation").get("src") if originals else asset.get("src")
    url = urlsplit(uri or "")
    require(url.scheme == "file" and not url.query and not url.fragment,
            f"Unsupported original-media URL: {uri}")
    path = unquote(url.path)
    if url.netloc and url.netloc != "localhost":
        path = f"//{url.netloc}{path}"
    elif re.match(r"^/[A-Za-z]:/", path):
        path = path[1:]
    require(Path(path).is_absolute(), f"Original-media URL has no absolute path: {uri}")
    return Path(path).resolve()


def verify_multicam_xml(root, fps, segment, name, lead, source_frames):
    """Require a primary mc-clip, one media resource and one full source per angle.

    Supported angle items are direct asset-clips or the Stage 1 clip/video
    structure, with optional gaps. Timing comes from rational FCPXML seconds.
    Unknown wrappers, transforms in time, and ambiguous references fail closed.
    """
    require(root.tag == "fcpxml", "Expected an fcpxml document")
    sequence = one(root.findall(".//project/sequence"), "project sequence")
    resources = one(root.findall("resources"), "resources element")
    offset = frame_time(sequence, "tcStart", fps, "0s") + segment["record_start_frame"]
    instance = one([clip for clip in sequence.findall("./spine/mc-clip")
                    if frame_time(clip, "offset", fps) == offset and clip.get("lane", "0") == "0"],
                   f"primary mc-clip at frame {offset} for {name}")
    resource = one([node for node in resources if node.get("id") == instance.attrib["ref"]],
                   f"resource for {name}")
    require(resource.tag == "media", f"mc-clip for {name} does not reference media")
    multicam = one(resource.findall("multicam"), f"multicam resource for {name}")
    origin = frame_time(multicam, "tcStart", fps, "0s")
    parent_start = frame_time(instance, "start", fps, "0s")
    length = segment["duration_frames"]
    require(instance.find("timeMap") is None and parent_start == origin + lead
            and frame_time(instance, "duration", fps) == length,
            f"Parent source start or duration differs in FCPXML for {name}")
    if segment.get("audio_angle") is None:
        require(("audioStart" not in instance.attrib or frame_time(instance, "audioStart", fps) == parent_start)
                and ("audioDuration" not in instance.attrib or frame_time(instance, "audioDuration", fps) == length),
                f"Linked multicam audio range differs in FCPXML for {name}")
    expected = {Path(angle["mp4_path"]).resolve(): angle for angle in segment["angles"]}
    rows = []
    for track in multicam.findall("mc-angle"):
        require(all(node.tag in ("clip", "asset-clip", "gap") for node in track),
                f"Unsupported angle structure for {name}")
        clip = one([node for node in track if node.tag != "gap"], f"source clip in {name} angle")
        require(clip.find(".//timeMap") is None, f"Retimed angle in {name}")
        source = one(clip.findall("video"), f"video source for {name}") if clip.tag == "clip" else clip
        asset = one([node for node in resources if node.get("id") == source.attrib["ref"]],
                    f"angle asset for {name}")
        require(asset.tag == "asset", f"Angle in {name} does not reference a source asset")
        path = asset_path(asset)
        angle = expected.pop(path, None)
        require(angle and track.get("name") == angle["pov_name"], f"Unexpected angle name or media in {name}: {path}")
        first = frame_time(source, "start", fps, "0s") - frame_time(asset, "start", fps, "0s")
        # Resolve FCPXML 1.9 uses zero-relative offsets inside mc-angle.
        # Only the parent mc-clip start includes the multicam timecode origin.
        record = frame_time(clip, "offset", fps)
        expected_record = lead - angle["source_in_frame"]
        duration = frame_time(clip, "duration", fps)
        frames = source_frames[path]
        if source is not clip:
            require(frame_time(source, "offset", fps) == frame_time(clip, "start", fps, "0s")
                    and frame_time(source, "duration", fps) == duration,
                    f"Nested video range differs in {name} angle {angle['pov_name']}")
        require(first == 0 and duration == frames
                and record == expected_record,
                f"Angle {angle['pov_name']} differs in {name}: "
                f"expected full {frames} frames at {expected_record}, "
                f"exported source start {first}, duration {duration}, offset {record}")
        for gap in track.findall("gap"):
            gap_start = frame_time(gap, "offset", fps)
            gap_end = gap_start + frame_time(gap, "duration", fps)
            require(len(gap) == 0 and gap_end > gap_start
                    and (gap_end <= record or gap_start >= record + duration),
                    f"Gap obscures angle layout in {name}")
        rows.append({"name": asset.get("name", path.name), "path": str(path), "angle_name": angle["pov_name"],
                     "source_start": first, "source_end": frames, "duration": duration,
                     "record_start": record, "record_end": record + duration})
    require(not expected, f"Missing angle sources in {name}: {', '.join(map(str, expected))}")
    return rows
