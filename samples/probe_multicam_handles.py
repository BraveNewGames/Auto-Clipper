"""Prepare synthetic multicam media offline; run the scratch probe only in an approved window."""

import argparse
import json
import shutil
import subprocess
from datetime import datetime
from xml.etree import ElementTree as ET
from pathlib import Path
from tempfile import mkdtemp
from unittest.mock import patch

from autoclipper import resolve_builder as builder
from autoclipper.media import FFMPEG_BIN
from autoclipper.resolve_multicam_xml import export_fcpxml, verify_multicam_xml
from autoclipper.resolve_stage1 import append_clip, read_item, require


FPS = 24
# Recording intervals in session frames. A changes parts at frame 72.
RECORDINGS = {
    "A1": ("A", 0, 72, "navy", 660),
    "A2": ("A", 72, 192, "navy", 660),
    "B1": ("B", 24, 96, "maroon", 990),
}


def prepare():
    folder = Path(mkdtemp(prefix="autoclipper-handles-"))
    ffmpeg = shutil.which("ffmpeg") or str(FFMPEG_BIN / "ffmpeg.exe")
    for part, (_, start, end, color, pitch) in RECORDINGS.items():
        labels = f"{part}  SOURCE %{{n}}  SESSION %{{eif\\:n+{start}\\:d}}"
        click = f"0.5*sin(2*PI*{pitch}*t)*lt(mod(t,1),0.025)"
        subprocess.run([
            ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i", f"color={color}:s=640x360:r={FPS}",
            "-f", "lavfi", "-i", f"aevalsrc='{click}|{click}':s=48000",
            "-vf", f"drawtext=text='{labels}':fontsize=28:fontcolor=white:x=24:y=160",
            "-t", str((end - start) / FPS), "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-metadata:s:a:0", "handler_name=Track1", str(folder / f"{part}.mp4"),
        ], check=True, timeout=60)
    return folder


def manifest_for(folder):
    segments = []
    record = 0
    for number, (start, end, parts) in enumerate(((48, 72, ("A1", "B1")), (72, 84, ("A2", "B1"))), 1):
        angles = []
        for part in parts:
            pov, source_start, source_end, _, _ = RECORDINGS[part]
            angles.append({
                "pov_id": pov, "pov_name": pov, "part_id": part,
                "mp4_path": str(folder / f"{part}.mp4"),
                "source_in_frame": start - source_start, "source_out_frame": end - source_start,
                "handle_before_frames": start - source_start, "handle_after_frames": source_end - end,
                "mic": {"status": "verified", "transcriber_track": 1, "resolve_channels": [1, 2]},
            })
        segment_id = f"handles-{number}"
        segments.append({
            "segment_id": segment_id, "event_id": segment_id, "suggestion_id": segment_id,
            "title": f"Session frames {start} to {end - 1}", "piece": number, "pieces": 2,
            "record_start_frame": record, "duration_frames": end - start,
            "angles": angles, "unavailable": [],
        })
        record += end - start
    return {"schema_version": 1, "session_id": "Synthetic full handles",
            "fps": FPS, "blockers": [], "warnings": [], "segments": segments}


class ProbeCleanupError(Exception):
    """The real builder must not proceed if diagnostic cleanup was incomplete."""


def probe(resolve, project, pool, timeline, segment, clips, folder, *, full_extents):
    """Capture the raw diagnostic readings before checking the full-extents hypothesis."""
    label = "Full extents" if full_extents else "Equal margins"
    diagnostic = require(pool.CreateEmptyTimeline(f"{label} diagnostic", builder.START_TIMECODE),
                         f"Could not create {label} diagnostic timeline")
    items = []
    try:
        require(project.SetCurrentTimeline(diagnostic), f"Could not select {label} diagnostic timeline")
        angles = segment["angles"]
        source_frames = builder.multicam_source_frames(clips)
        lead, extent = builder.multicam_extent(
            [(angle, source_frames[Path(angle["mp4_path"]).resolve()]) for angle in angles])
        before = min(angle["handle_before_frames"] for angle in angles)
        after = min(angle["handle_after_frames"] for angle in angles)
        length = segment["duration_frames"]
        expected_start = lead if full_extents else before
        expected_frames = extent if full_extents else before + length + after
        marks = []
        sources = []
        try:
            for angle in angles:
                clip = clips[Path(angle["mp4_path"]).resolve()]
                original = clip.GetMarkInOut()
                require(isinstance(original, dict), f"Probe could not read source marks for {angle['part_id']}")
                marks.append((clip, original, angle["part_id"]))
                sources.append(clip)
                first, last = angle["source_in_frame"], angle["source_out_frame"] - 1
                if not full_extents:
                    first -= before
                    last += after
                require(clip.SetMarkInOut(first, last), "Probe could not set source marks")
                observed = clip.GetMarkInOut()
                require(observed.get("video") == observed.get("audio") == {"in": first, "out": last},
                        "Probe source marks differ")
            items = pool.CreateMulticamClip(sources, {
                "name": label, "startTimecode": builder.START_TIMECODE, "frameRate": FPS,
                "angleSyncMode": resolve.MULTICAM_ANGLE_SYNC_IN,
                "angleNameMode": resolve.MULTICAM_ANGLE_NAME_CLIP,
                "multicamAudioMode": resolve.MULTICAM_AUDIO_SOURCE,
                "useFullClipExtents": full_extents, "createBinForSourceClips": False,
            }) or []
        finally:
            try:
                builder.restore_source_marks(marks)
            except RuntimeError as exc:
                raise ProbeCleanupError("Could not restore diagnostic source marks") from exc
        require(len(items) == 1, f"Expected one {label} multicam")
        multicam = items[0]
        frames = multicam.GetClipProperty("Frames")
        inner = multicam.GetTimeline()
        print(json.dumps({
            "probe": label, "GetTimeline": "exposed" if inner else "hidden",
            "reported_frames": frames, "expected_frames": expected_frames, "expected_source_start": expected_start,
            "source_frame_counts": {str(path): count for path, count in source_frames.items()},
            "equal_margins": {"before": before, "after": after},
            "expected_angles": [{"path": angle["mp4_path"],
                                 "source_start": 0 if full_extents else angle["source_in_frame"] - before,
                                 "offset": lead - angle["source_in_frame"] if full_extents else 0,
                                 "duration": source_frames[Path(angle["mp4_path"]).resolve()] if full_extents
                                 else expected_frames} for angle in angles],
        }), flush=True)
        require(str(frames).isdigit() and int(frames) > 0, f"{label} has no readable duration")
        # A duration mismatch still yields a raw export of the diagnostic clip.
        # If the requested range cannot fit, capture the entire clip from frame zero.
        fits = expected_start + length <= int(frames)
        first, last = (expected_start, expected_start + length) if fits else (0, int(frames))
        append_clip(pool, multicam, first, last, diagnostic.GetStartFrame(), 1, with_audio=True)
        for kind in ("video", "audio"):
            item, = diagnostic.GetItemListInTrack(kind, 1)
            print(json.dumps({"probe": label, "track": kind, "append_start": first,
                              "append_end": last, "observed": read_item(item)}), flush=True)
        raw_folder = folder / label.replace(" ", "-").lower()
        raw_folder.mkdir()
        path = export_fcpxml(resolve, diagnostic, raw_folder)
        print(f"{label} raw FCPXML: {path}", flush=True)
        if inner:
            for index in range(1, inner.GetTrackCount("video") + 1):
                print(json.dumps({"track": inner.GetTrackName("video", index), "origin": inner.GetStartFrame(),
                                  "items": [read_item(item) for item in inner.GetItemListInTrack("video", index) or []]}))
        if full_extents:
            builder.read_multicam(multicam, segment, source_frames=source_frames)
            verify_multicam_xml(ET.parse(path).getroot(), FPS, segment, label, lead, source_frames)
            for kind in ("video", "audio"):
                item, = diagnostic.GetItemListInTrack(kind, 1)
                observed = item.GetSourceStartFrame()
                require(observed in (lead, lead - 1), f"{label} {kind} getter differs: {observed}")
            print("Full-extents diagnostic agrees with the expected layout.", flush=True)
    finally:
        # These are objects created by this call in the newly created project.
        try:
            require(project.SetCurrentTimeline(timeline), "Could not return to the scratch build timeline")
            require(pool.DeleteTimelines([diagnostic]), f"Could not clean up {label} diagnostic timeline")
            if items:
                require(pool.DeleteClips(items), f"Could not clean up {label} diagnostic multicam")
        except RuntimeError as exc:
            raise ProbeCleanupError(str(exc)) from exc

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved-live-window", action="store_true",
                        help="Connect only after the owner opens the approved Resolve test window.")
    args = parser.parse_args()
    folder = prepare()
    print(f"Synthetic MP4s: {folder}", flush=True)
    manifest = manifest_for(folder)
    builder.validate_manifest(manifest)
    if not args.approved_live_window:
        return

    # The Director test prefix enforces Project Manager or a verified empty
    # default project. The builder refuses a name collision and reloads only
    # the new project it just created and saved.
    name = f"{builder.DIRECTOR_TEST_PREFIX}{datetime.now():%Y%m%d-%H%M%S}"
    print(f"Requested scratch project: {name}", flush=True)
    original = builder.build_segment

    def probe_then_build(resolve, project, pool, timeline, segment, multicam_name, clips, fps):
        if segment is manifest["segments"][0]:
            require(builder.project_is_active(resolve.GetProjectManager(), project, name)
                    and project.SetCurrentTimeline(timeline),
                    "Probe requires its own new scratch project and timeline")
            # Use an interior edit for the diagnostic so the equal-margin case
            # has room to measure both edges. The real split edit stays intact.
            diagnostic_segment = {
                **segment, "duration_frames": 12,
                "angles": [{**angle, "source_out_frame": angle["source_in_frame"] + 12,
                            "handle_after_frames": angle["handle_after_frames"] + 12}
                           for angle in segment["angles"]],
            }
            try:
                probe(resolve, project, pool, timeline, diagnostic_segment, clips, folder, full_extents=True)
            except (RuntimeError, OSError, ET.ParseError, KeyError, ValueError, TypeError) as exc:
                print(f"Full-extents diagnostic incomplete or mismatched: {exc}", flush=True)
                try:
                    probe(resolve, project, pool, timeline, diagnostic_segment, clips, folder, full_extents=False)
                except (RuntimeError, OSError, ET.ParseError, KeyError, ValueError, TypeError) as fallback_error:
                    print(f"Equal-margin diagnostic incomplete: {fallback_error}", flush=True)
            print("Running the real builder against the split edit.", flush=True)
        return original(resolve, project, pool, timeline, segment, multicam_name, clips, fps)

    # The Director prefix protects the project-manager entry point. The
    # companion review receipt is out of scope for this synthetic edit.
    with (patch.object(builder, "build_segment", probe_then_build),
          patch("autoclipper.director_poc.receipt.record_review_receipt")):
        print(json.dumps(builder.build_export(manifest, project_name=name), indent=2))


if __name__ == "__main__":
    main()
