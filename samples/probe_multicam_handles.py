"""Prepare synthetic multicam media offline; run the scratch probe only in an approved window."""

import argparse
import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from tempfile import mkdtemp
from unittest.mock import patch

from autoclipper import resolve_builder as builder
from autoclipper.media import FFMPEG_BIN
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
            "fps": FPS, "blockers": [], "segments": segments}


def probe(resolve, pool, timeline, segment, clips, folder):
    """Create an independent probe clip inside the builder's new scratch project."""
    marks = []
    sources = []
    try:
        for angle in segment["angles"]:
            clip = clips[Path(angle["mp4_path"]).resolve()]
            marks.append((clip, clip.GetMarkInOut(), angle["part_id"]))
            sources.append(clip)
            first, last = angle["source_in_frame"], angle["source_out_frame"] - 1
            require(clip.SetMarkInOut(first, last), "Probe could not set source marks")
            observed = clip.GetMarkInOut()
            require(observed.get("video") == observed.get("audio") == {"in": first, "out": last},
                    "Probe source marks differ")
        items = pool.CreateMulticamClip(sources, {
            "name": "Full extents diagnostic", "startTimecode": builder.START_TIMECODE, "frameRate": FPS,
            "angleSyncMode": resolve.MULTICAM_ANGLE_SYNC_IN,
            "angleNameMode": resolve.MULTICAM_ANGLE_NAME_CLIP,
            "multicamAudioMode": resolve.MULTICAM_AUDIO_SOURCE,
            "useFullClipExtents": True, "createBinForSourceClips": False,
        })
    finally:
        builder.restore_source_marks(marks)
    require(items and len(items) == 1, "Probe expected one multicam")
    multicam = items[0]
    frames = multicam.GetClipProperty("Frames")
    inner = multicam.GetTimeline()
    print(f"Probe expected offset 48 and duration 96. Parent reports {frames} frames.", flush=True)
    if inner:
        for index in range(1, inner.GetTrackCount("video") + 1):
            print(json.dumps({"track": inner.GetTrackName("video", index), "origin": inner.GetStartFrame(),
                              "items": [read_item(item) for item in inner.GetItemListInTrack("video", index) or []]}))
    try:
        builder.read_multicam(multicam, segment, expected_extent=(48, 96))
    except RuntimeError:
        # This diagnostic placement starts at the media's first frame. It never
        # claims to be a synced edit. Leave it in scratch for owner inspection.
        if str(frames).isdigit() and int(frames) > 0:
            append_clip(pool, multicam, 0, int(frames), timeline.GetStartFrame(), 1)
            for version in ("EXPORT_FCPXML_1_10", "EXPORT_FCPXML_1_9", "EXPORT_FCPXML_1_8", "EXPORT_FCP_7_XML"):
                export_format = getattr(resolve, version, None)
                target = folder / (version + (".fcpxml" if "FCPXML" in version else ".xml"))
                if export_format is not None and timeline.Export(str(target), export_format, resolve.EXPORT_NONE):
                    print(f"Diagnostic export for manual inspection: {target}", flush=True)
                    break
        raise
    require(pool.DeleteClips([multicam]), "Could not remove probe clip from the new scratch project's media pool")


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
    original = builder.build_segment

    def probe_then_build(resolve, project, pool, timeline, segment, multicam_name, clips, fps):
        if segment is manifest["segments"][0]:
            require(builder.project_is_active(resolve.GetProjectManager(), project, name)
                    and project.SetCurrentTimeline(timeline),
                    "Probe requires its own new scratch project and timeline")
            probe(resolve, pool, timeline, segment, clips, folder)
        return original(resolve, project, pool, timeline, segment, multicam_name, clips, fps)

    with patch.object(builder, "build_segment", probe_then_build):
        print(json.dumps(builder.build_export(manifest, project_name=name), indent=2))


if __name__ == "__main__":
    main()
