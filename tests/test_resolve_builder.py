import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree.ElementTree import Element, ElementTree, SubElement, fromstring

from autoclipper.resolve_multicam_xml import asset_path, multicam_xml, verify_multicam_xml

from autoclipper.models import Part, POV, Review, Session, Suggestion
from autoclipper.resolve_builder import (build_export, build_segment, describe_failure, import_reference_sources,
                                         import_sources, main, read_export, reference_xml_matches)
from autoclipper.resolve_manifest import build_manifest, build_review_manifest, compile_edit_plan, source_mapping_digest

from director_fixtures import confirmed_mics, synthetic_probe


def make_manifest(root):
    def angle(pov, part, first, channels):
        return {
            "pov_id": pov, "pov_name": pov.upper(), "part_id": part, "part_index": 1,
            "mp4_path": str(root / f"{part}.mp4"),
            "source_in_frame": first, "source_out_frame": first + 60,
            "handle_before_frames": 12, "handle_after_frames": 30,
            "mic": {"status": "verified", "transcriber_track": 2 if pov == "a" else 3, "speaker": pov.upper(),
                    "mp4_audio_stream_index": 2, "resolve_channels": channels, "evidence": "synthetic"},
        }

    segments = []
    for index in range(4):
        event = max(1, index)
        segments.append({
            "segment_id": f"event-{event}-{index}", "event_id": f"event-{event}",
            "suggestion_id": f"pick-{event}", "reviewer": "synthetic", "title": f"Moment {event}",
            "range_source": "approved", "piece": index + 1 if index < 2 else 1,
            "pieces": 2 if index < 2 else 1, "session_start": float(index), "session_end": index + 1.0,
            "record_start_frame": index * 60, "duration_frames": 60,
            "angles": [
                angle("a", "a1" if index == 0 else "a2", 70 + index * 60, [3, 4]),
                angle("b", "b1", 120 + index * 60, [5, 6]),
            ],
            "unavailable": [{"pov_id": "c", "pov_name": "C", "reason": "recording_gap"}],
        })
    return {
        "schema_version": 1, "session_id": "synthetic-session", "session_folder": str(root),
        "created_at": "2026-01-01T00:00:00Z", "fps": 60, "blockers": [], "warnings": [],
        "segments": segments,
    }


def add_fixture_media_mapping(manifest):
    paths = {angle["mp4_path"] for segment in manifest["segments"]
             for angle in (*segment["angles"], *([segment["audio_angle"]] if segment.get("audio_angle") else []))}
    rows = []
    for path in sorted(paths):
        stat = Path(path).stat()
        rows.append({"media": {"mp4_path": path}, "file_identity": [stat.st_size, stat.st_mtime_ns]})
    manifest["source_mapping"] = {"version": 1, "parts": rows}
    manifest["source_mapping_digest"] = source_mapping_digest(manifest)


def fake_resolve():
    sdk, manager = Mock(), Mock()
    resolve = sdk.scriptapp.return_value
    resolve.GetProjectManager.return_value = manager
    resolve.MULTICAM_ANGLE_SYNC_IN = "in"
    resolve.MULTICAM_ANGLE_NAME_CLIP = "clip"
    resolve.MULTICAM_AUDIO_SOURCE = "source"
    project, reopened = Mock(), Mock()
    project.GetUniqueId.return_value = reopened.GetUniqueId.return_value = "scratch-project-id"
    pool = project.GetMediaPool.return_value
    timeline, reopened_timeline = pool.CreateEmptyTimeline.return_value, Mock()
    state = {"current": None, "media": [], "reference_media": [], "video": [], "audio": [],
             "audio2": [], "markers": {}, "append_starts": {}, "reference_folder": None, "current_folder": "root"}
    manager.GetCurrentProject.side_effect = lambda: state["current"]
    manager.GetProjectListInCurrentFolder.return_value = []
    project.GetTimelineCount.return_value = 0
    reopened.GetTimelineCount.return_value = 1
    reopened.GetTimelineByIndex.return_value = reopened_timeline
    reopened.GetMediaPool.return_value.GetRootFolder.return_value.GetClipList.side_effect = (
        lambda: list(state["media"])
    )
    root_folder = pool.GetRootFolder.return_value
    root_folder.GetClipList.side_effect = lambda: list(state["media"])
    root_folder.GetSubFolderList.side_effect = lambda: ([state["reference_folder"]]
                                                        if state["reference_folder"] else [])
    reopened.GetMediaPool.return_value.GetRootFolder.return_value = root_folder
    def add_folder(_root, name):
        folder = Mock()
        folder.GetName.return_value = name
        folder.GetClipList.side_effect = lambda: list(state["reference_media"])
        state["reference_folder"] = folder
        return folder
    pool.AddSubFolder.side_effect = add_folder
    pool.SetCurrentFolder.side_effect = lambda folder: state.update(
        current_folder="root" if folder is root_folder else "reference") or True
    for item in (timeline, reopened_timeline):
        item.GetName.return_value = "synthetic-session"
        item.GetUniqueId.return_value = "review-timeline-id"
        item.GetSettings.return_value = {"timelineFrameRate": "60"}
        item.GetStartFrame.return_value = 216000
        item.GetStartTimecode.return_value = "01:00:00:00"
        item.GetItemListInTrack.side_effect = lambda kind, index: list(
            state["audio2"] if kind == "audio" and index == 2 else state[kind])
        item.GetMarkerCustomData.side_effect = lambda offset: state["markers"][offset]
        item.GetTrackCount.side_effect = lambda kind: 2 if kind == "audio" and state["reference_folder"] else 1
        item.SetTrackName.side_effect = lambda kind, index, name: state.update(track_name=name) or True
        item.GetTrackName.side_effect = lambda kind, index: state.get("track_name", "")
        item.GetTrackSubType.return_value = "stereo"
        item.GetIsTrackEnabled.return_value = True

    def create_project(name, _):
        project.GetName.return_value = reopened.GetName.return_value = name
        state["current"] = project
        return project

    def close_project(closing):
        assert closing is project and state["current"] is project
        state["current"] = None
        return True

    def load_project(name):
        assert state["current"] is None and name == project.GetName.return_value
        state["current"] = reopened
        return reopened

    def import_media(paths):
        path, = paths
        clip = Mock()
        properties = {"File Path": path, "FPS": "60", "Frames": "500" if path.endswith("b1.mp4") else "600", "Online Status": "Online"}
        clip.GetClipProperty.side_effect = properties.get
        clip.GetAudioMapping.return_value = json.dumps({"track_mapping": {
            "1": {"channel_idx": [1, 2], "mute": False, "type": "stereo"},
            "2": {"channel_idx": [3, 4], "mute": False, "type": "stereo"},
            "3": {"channel_idx": [5, 6], "mute": False, "type": "stereo"},
        }})
        clip.GetMarkInOut.return_value = {"video": {"in": 9, "out": 20}, "audio": {}} if path.endswith(
            "a1.mp4",
        ) else {"video": {}, "audio": {}}

        def set_name(name):
            clip.GetName.return_value = name
            return True

        def set_mapping(mapping):
            clip.GetAudioMapping.return_value = mapping
            return True

        def set_marks(first, last, kind="all"):
            marks = dict(clip.GetMarkInOut.return_value)
            for key in ("video", "audio") if kind == "all" else (kind,):
                marks[key] = {"in": first, "out": last}
            clip.GetMarkInOut.return_value = marks
            return True

        def clear_marks():
            clip.GetMarkInOut.return_value = {"video": {}, "audio": {}}
            return True

        clip.SetName.side_effect = set_name
        clip.SetAudioMapping.side_effect = set_mapping
        clip.SetMarkInOut.side_effect = set_marks
        clip.ClearMarkInOut.side_effect = clear_marks
        state["reference_media" if state["current_folder"] == "reference" else "media"].append(clip)
        return [clip]

    def create_multicam(sources, options):
        clip = Mock()
        clip.GetName.return_value = options["name"]
        marks = [source.GetMarkInOut()["video"] for source in sources]
        lead = max(mark["in"] for mark in marks)
        inner = clip.GetTimeline.return_value
        inner.GetStartFrame.return_value = 216000
        inner.GetTrackCount.return_value = len(sources)
        angles = []
        for source, mark in zip(sources, marks):
            item = Mock()
            frames = int(source.GetClipProperty("Frames"))
            record = 216000 + lead - mark["in"]
            item.GetMediaPoolItem.return_value = source
            item.GetStart.return_value = record
            item.GetEnd.return_value = record + frames
            item.GetDuration.return_value = frames
            item.GetSourceStartFrame.return_value = 0
            item.GetSourceEndFrame.return_value = frames - 1
            angles.append(item)
        inner.GetItemListInTrack.side_effect = lambda _kind, index: [angles[index - 1]]
        inner.GetTrackName.side_effect = lambda _kind, index: sources[index - 1].GetName()
        total = max(item.GetEnd() for item in angles) - 216000
        props = {"Type": "Multicam", "File Path": "", "Frames": str(total)}
        clip.GetClipProperty.side_effect = props.get
        return [clip]

    def append(infos):
        info, = infos
        start = info["recordFrame"]
        length = info["endFrame"] - info["startFrame"]
        source_start = info["startFrame"]
        streams = {1: ("video",), 2: ("audio",)}.get(info.get("mediaType"), ("video", "audio"))
        items = []
        for kind in streams:
            item = Mock()
            item.GetMediaPoolItem.return_value = info["mediaPoolItem"]
            item.GetStart.return_value = start
            item.GetEnd.return_value = start + length
            item.GetDuration.return_value = length
            item.GetSourceStartFrame.return_value = source_start
            state["append_starts"][item] = source_start
            item.GetSourceEndFrame.return_value = source_start + length - 2
            item.GetSourceAudioChannelMapping.return_value = json.dumps({
                "track_mapping": {"1": {"channel_idx": [1, 2], "mute": False, "type": "stereo"}},
            })
            state["audio2" if kind == "audio" and info["trackIndex"] == 2 else kind].append(item)
            items.append(item)
        return items

    def mark(frame, _color, _name, _note, _duration, data):
        state["markers"][frame] = data
        return True

    manager.CreateProject.side_effect = create_project
    manager.SaveProject.side_effect = lambda: state["current"] is project
    manager.CloseProject.side_effect = close_project
    manager.LoadProject.side_effect = load_project
    pool.ImportMedia.side_effect = import_media
    pool.CreateMulticamClip.side_effect = create_multicam
    pool.AppendToTimeline.side_effect = append
    timeline.AddMarker.side_effect = mark
    return sdk, manager, state, project, reopened


def hide_multicam_timelines(sdk, state, project, timelines, *, failure=None, floor_parent=False):
    """Export XML from the fake Resolve layout while hiding its native angle timelines."""
    resolve = sdk.scriptapp.return_value
    pool = project.GetMediaPool()
    create = pool.CreateMulticamClip.side_effect
    hidden = {}
    paths = []

    def make(sources, options):
        multicam, = create(sources, options)
        hidden[multicam] = multicam.GetTimeline()
        multicam.GetTimeline.return_value = None
        return [multicam]

    def export(target, export_type, _subtype):
        if export_type != resolve.EXPORT_FCPXML_1_9 or failure == "missing":
            return False
        paths.append(Path(target))
        if failure == "unparseable":
            Path(target).write_text("<fcpxml><resources>", encoding="utf-8")
            return True

        def seconds(frames):
            return f"{Fraction(frames, 60)}s"

        root = Element("fcpxml", version="1.9")
        resources = SubElement(root, "resources")
        project_node = SubElement(root, "project")
        sequence = SubElement(project_node, "sequence", tcStart="3600s")
        spine = SubElement(sequence, "spine")
        for i, video in enumerate(state["video"]):
            media_item = video.GetMediaPoolItem()
            inner = hidden[media_item]
            media = SubElement(resources, "media", id=f"mc{i}")
            multicam = SubElement(media, "multicam", tcStart="3600s")
            original_start = state["append_starts"][video]
            SubElement(spine, "mc-clip", ref=f"mc{i}", start=seconds(216000 + original_start + (failure == "parent")),
                       offset=seconds(video.GetStart()), duration=seconds(video.GetDuration()))
            if failure == "linked_audio":
                spine[-1].set("audioStart", seconds(216000 + original_start + 1))
            if floor_parent:
                video.GetSourceStartFrame.return_value = original_start - 1
            for index in range(1, inner.GetTrackCount("video") + 1):
                item, = inner.GetItemListInTrack("video", index)
                clip = item.GetMediaPoolItem()
                ref = f"asset{i}-{index}"
                asset = SubElement(resources, "asset", id=ref, start="0s", duration=seconds(item.GetDuration()))
                SubElement(asset, "media-rep", kind="original-media", src=Path(clip.GetClipProperty("File Path")).as_uri())
                angle = SubElement(multicam, "mc-angle", name=inner.GetTrackName("video", index))
                start = item.GetStart() - inner.GetStartFrame()
                if start > 0:
                    SubElement(angle, "gap", start="3600s", offset="0s", duration=seconds(start))
                SubElement(angle, "asset-clip", ref=ref, start="0s",
                           offset=seconds(start + (failure == "angle")), duration=seconds(item.GetDuration()))
        ElementTree(root).write(target, encoding="utf-8")
        return True

    pool.CreateMulticamClip.side_effect = make
    for timeline in timelines:
        timeline.Export.side_effect = export
    return paths


class ResolveBuilderTests(unittest.TestCase):
    def test_fcpxml_accepts_unc_media_host(self):
        asset = Element("asset", src="file://nas-dv/recordings/clip%20one.mp4")
        self.assertEqual(asset_path(asset), Path(r"\\nas-dv\recordings\clip one.mp4").resolve())

    def test_fcpxml_cleanup_error_does_not_fail_verified_readback(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "timeline.fcpxml"
            path.write_text("<fcpxml/>", encoding="utf-8")
            with (patch("autoclipper.resolve_multicam_xml.mkdtemp", return_value=folder),
                  patch("autoclipper.resolve_multicam_xml.export_fcpxml", return_value=path),
                  patch.object(Path, "unlink", side_effect=OSError("cleanup failed"))):
                with multicam_xml(None, None) as root:
                    self.assertEqual(root.tag, "fcpxml")

    def test_fcpxml_does_not_relabel_verification_error(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "timeline.fcpxml"
            path.write_text("<fcpxml/>", encoding="utf-8")
            with (patch("autoclipper.resolve_multicam_xml.mkdtemp", return_value=folder),
                  patch("autoclipper.resolve_multicam_xml.export_fcpxml", return_value=path)):
                with self.assertRaisesRegex(ValueError, "marker mismatch") as caught:
                    with multicam_xml(None, None):
                        raise ValueError("marker mismatch")
            self.assertEqual(str(caught.exception), "marker mismatch")

    def test_resolve_1_9_angle_offsets_are_relative_to_zero_in_both_segments(self):
        from samples.probe_multicam_handles import manifest_for

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            xml = (Path(__file__).with_name("fixtures") / "multicam_handles_1_9.fcpxml").read_text()
            source_frames = {}
            for part, frames in (("A1", 72), ("A2", 120), ("B1", 72)):
                path = (root / f"{part}.mp4").resolve()
                xml = xml.replace(f"{part}_URI", path.as_uri())
                source_frames[path] = frames
            exported = fromstring(xml)
            first, second = manifest_for(root)["segments"]
            for segment, expected in ((first, [("A", 0, 72), ("B", 24, 72)]),
                                      (second, [("B", 0, 72), ("A", 48, 120)])):
                rows = verify_multicam_xml(exported, 24, segment, segment["segment_id"], 48, source_frames)
                self.assertEqual([(row["angle_name"], row["record_start"], row["duration"])
                                  for row in rows], expected)
            asset = exported.find(".//mc-angle/asset-clip")
            asset.set("offset", "3600s")
            with self.assertRaisesRegex(RuntimeError, "Angle A differs"):
                verify_multicam_xml(exported, 24, first, "handles-1", 48, source_frames)

    def test_hidden_angles_use_one_fcpxml_per_readback_and_verify_after_reopen(self):
        sdk, manager, state, project, reopened = fake_resolve()
        pool = project.GetMediaPool()
        paths = hide_multicam_timelines(sdk, state, project,
                                        [pool.CreateEmptyTimeline(), reopened.GetTimelineByIndex(1)],
                                        floor_parent=True)
        with tempfile.TemporaryDirectory() as folder:
            manifest = make_manifest(Path(folder))
            for name in ("a1", "a2", "b1"):
                (Path(folder) / f"{name}.mp4").touch()
            with (patch.dict(sys.modules, {"DaVinciResolveScript": sdk}),
                  patch("autoclipper.resolve_multicam_xml.mkdtemp",
                        side_effect=lambda **kw: tempfile.mkdtemp(dir=folder, **kw))):
                report = build_export(manifest, project_name="AutoClipper Stage2 Test 20260101-000000")
            manager.SaveProject.assert_called_once()
            self.assertEqual(len(paths), 2)
            self.assertTrue(all(not path.exists() for path in paths))
            row = report["segments"][0]
            self.assertEqual(row["angle_evidence"], "fcpxml")
            self.assertEqual((row["video"]["source_start"], row["video"]["source_start_getter"]), (120, 119))
            self.assertEqual([(angle["record_start"], angle["record_end"]) for angle in row["angles"]],
                             [(50, 650), (0, 500)])

    def test_build_progress_follows_import_multicam_save_and_reopen(self):
        sdk, manager, _, _, _ = fake_resolve()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = make_manifest(root)
            manifest["segments"] = manifest["segments"][:2]
            for name in ("a1", "a2", "b1"):
                (root / f"{name}.mp4").touch()
            phases = []
            with patch.dict(sys.modules, {"DaVinciResolveScript": sdk}):
                build_export(manifest, progress=phases.append)
            self.assertEqual(phases, ["Importing media", "Building multicam 1 of 2", "Placing clips",
                                      "Building multicam 2 of 2", "Placing clips",
                                      "Exporting FCPXML for verification", "Saving project",
                                      "Reopening and checking"])
            manager.SaveProject.assert_called_once()

    def test_hidden_angles_require_matching_parseable_export(self):
        for failure, message in (("angle", "Angle A differs"), ("parent", "Parent source start"),
                                 ("linked_audio", "Linked multicam audio range differs"), ("missing", "did not produce"), ("unparseable", "no element found")):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as folder:
                sdk, manager, state, project, _ = fake_resolve()
                pool = project.GetMediaPool()
                paths = hide_multicam_timelines(sdk, state, project, [pool.CreateEmptyTimeline()], failure=failure)
                manifest = make_manifest(Path(folder))
                for name in ("a1", "a2", "b1"):
                    (Path(folder) / f"{name}.mp4").touch()
                with (patch.dict(sys.modules, {"DaVinciResolveScript": sdk}),
                      patch("autoclipper.resolve_multicam_xml.mkdtemp",
                            side_effect=lambda **kw: tempfile.mkdtemp(dir=folder, **kw)),
                      self.assertRaisesRegex(RuntimeError, message) as caught):
                    build_export(manifest, project_name="AutoClipper Stage2 Test 20260101-000000")
                pool.AppendToTimeline.assert_called()
                manager.SaveProject.assert_not_called()
                if failure in ("missing", "unparseable"):
                    self.assertIn("Diagnostic folder:", str(caught.exception))
                else:
                    self.assertNotIn("Multicam FCPXML verification failed:", str(caught.exception))
                if failure != "missing":
                    self.assertTrue(paths[0].is_file())

    def test_full_extents_fail_before_append_and_restore_marks(self):
        for failure, message in (("duration", "expected 650"), ("placement", "angle A differs")):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as folder:
                sdk, _, _, project, _ = fake_resolve()
                pool = project.GetMediaPool()
                segment = make_manifest(Path(folder))["segments"][0]
                clips = {}
                for angle in segment["angles"]:
                    path = Path(angle["mp4_path"]).resolve()
                    clip, = pool.ImportMedia([str(path)])
                    clip.SetName(angle["pov_name"])
                    clips[path] = clip
                originals = [clip.GetMarkInOut() for clip in clips.values()]
                create = pool.CreateMulticamClip.side_effect

                def mismatched(sources, options):
                    multicam, = create(sources, options)
                    if failure == "duration":
                        multicam.GetClipProperty.side_effect = {"Type": "Multicam", "Frames": "649"}.get
                    else:
                        multicam.GetTimeline().GetItemListInTrack("video", 1)[0].GetStart.return_value += 1
                    return [multicam]

                pool.CreateMulticamClip.side_effect = mismatched
                created = []
                with self.assertRaisesRegex(RuntimeError, message):
                    build_segment(sdk.scriptapp(), project, pool, pool.CreateEmptyTimeline(),
                                  segment, "test multicam", clips, 60, created=created)
                pool.AppendToTimeline.assert_not_called()
                self.assertEqual(len(created), 1)
                self.assertEqual([clip.GetMarkInOut() for clip in clips.values()], originals)

    def test_full_extents_with_no_handles(self):
        sdk, _, _, project, _ = fake_resolve()
        pool = project.GetMediaPool()
        segment = make_manifest(Path.cwd())["segments"][0]
        angle = segment["angles"][0]
        segment["angles"] = [dict(angle, source_in_frame=0, source_out_frame=600,
                                  handle_before_frames=0, handle_after_frames=0)]
        segment["duration_frames"] = 600
        path = Path(angle["mp4_path"]).resolve()
        clip, = pool.ImportMedia([str(path)])
        clip.SetName(angle["pov_name"])
        build_segment(sdk.scriptapp(), project, pool, pool.CreateEmptyTimeline(),
                      segment, "test multicam", {path: clip}, 60)
        placement, = pool.AppendToTimeline.call_args.args[0]
        self.assertEqual((placement["startFrame"], placement["endFrame"]), (0, 600))

    def test_reference_start_getter_discrepancy_needs_matching_xml(self):
        sdk, _, state, project, reopened = fake_resolve()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = make_manifest(root)
            manifest["segments"] = manifest["segments"][:1]
            for angle in manifest["segments"][0]["angles"]:
                Path(angle["mp4_path"]).touch()
            segment = manifest["segments"][0]
            angle = segment["angles"][0]
            track = {"status": "verified", "mp4_audio_stream_index": 1,
                     "mp4_audio_ordinal": 1, "mp4_audio_title": "Track1",
                     "resolve_channels": [1, 2], "resolve_channels_status": "expected"}
            angle["reference_track"] = track
            segment["reference_audio"] = {
                "pov_id": angle["pov_id"], "pov_name": angle["pov_name"],
                "part_id": angle["part_id"], "mp4_path": angle["mp4_path"],
                "source_in_frame": angle["source_in_frame"],
                "source_out_frame": angle["source_out_frame"],
                "record_start_frame": 0, "duration_frames": 60, "track": track}
            with patch.dict(sys.modules, {"DaVinciResolveScript": sdk}), patch(
                    "autoclipper.resolve_builder.mkdtemp", return_value=folder):
                build_export(manifest)
            ref = segment["reference_audio"]
            ref.update(source_in_frame=31113, source_out_frame=31173)
            item = state["audio2"][0]
            item.GetSourceStartFrame.return_value = 31112
            item.GetSourceEndFrame.return_value = 31173
            timeline = reopened.GetTimelineByIndex(1)
            name = f"001 {segment['segment_id']}"
            with patch("autoclipper.resolve_builder.reference_xml_matches", return_value=True) as xml:
                read_export(timeline, [segment], [name])
                xml.assert_called_once_with(timeline, ref, 216000, 60)
            with patch("autoclipper.resolve_builder.reference_xml_matches", return_value=False):
                with self.assertRaisesRegex(RuntimeError, "source_start.*31113.*31112"):
                    read_export(timeline, [segment], [name])
            for source_start, source_end, duration in ((31112, 31172, 60),
                                                       (31111, 31173, 60),
                                                       (31112, 31173, 59)):
                with self.subTest(source_start=source_start, source_end=source_end,
                                  duration=duration), patch(
                        "autoclipper.resolve_builder.reference_xml_matches", return_value=True) as xml:
                    item.GetSourceStartFrame.return_value = source_start
                    item.GetSourceEndFrame.return_value = source_end
                    item.GetDuration.return_value = duration
                    with self.assertRaisesRegex(RuntimeError, "Reference audio source or placement differs"):
                        read_export(timeline, [segment], [name])
                    xml.assert_not_called()

    def test_reference_xml_confirms_exact_source_and_record_range(self):
        sdk = Mock()
        resolve = sdk.scriptapp.return_value
        resolve.EXPORT_FCP_7_XML = "fcp7"
        resolve.EXPORT_NONE = "none"
        timeline = Mock()
        timeline.GetStartFrame.return_value = 216000
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "Andres P2.mp4"
            ref = {"mp4_path": str(source), "source_in_frame": 31113,
                   "source_out_frame": 33093}

            xml_in = 31113
            xml_out = 33093
            xml_start = 50100
            xml_end = 52080
            xml_path = source
            xml_track = 2
            xml_copies = 1

            def export(path, _type, _subtype):
                clip = (f'<clipitem><start>{xml_start}</start><end>{xml_end}</end>'
                        f'<in>{xml_in}</in><out>{xml_out}</out><file id="source"/>'
                        '</clipitem>')
                tracks = ['<track>' + (clip * xml_copies if index == xml_track else '')
                          + '</track>' for index in (1, 2)]
                Path(path).write_text(
                    '<xmeml><sequence><media><audio>' + ''.join(tracks)
                    + '</audio></media></sequence>'
                    + f'<file id="source"><pathurl>{xml_path.as_uri()}</pathurl></file></xmeml>',
                    encoding="utf-8")
                return True

            timeline.Export.side_effect = export
            with patch.dict(sys.modules, {"DaVinciResolveScript": sdk}):
                self.assertTrue(reference_xml_matches(timeline, ref, 266100, 1980))
                for wrong in ("in_early", "in_late", "out_early", "out_late",
                              "start", "end", "path", "track", "duplicate"):
                    with self.subTest(wrong=wrong):
                        xml_in, xml_out, xml_start, xml_end = 31113, 33093, 50100, 52080
                        xml_path, xml_track, xml_copies = source, 2, 1
                        if wrong == "in_early":
                            xml_in = 31112
                        elif wrong == "in_late":
                            xml_in = 31114
                        elif wrong == "out_early":
                            xml_out = 33092
                        elif wrong == "out_late":
                            xml_out = 33094
                        elif wrong == "start":
                            xml_start = 50101
                        elif wrong == "end":
                            xml_end = 52079
                        elif wrong == "path":
                            xml_path = Path(folder) / "other.mp4"
                        elif wrong == "track":
                            xml_track = 1
                        else:
                            xml_copies = 2
                        self.assertFalse(reference_xml_matches(timeline, ref, 266100, 1980))

                xml_in, xml_out, xml_start, xml_end = 31113, 33093, 50100, 52080
                xml_path, xml_track, xml_copies = source, 2, 1

                def export_false(path, _type, _subtype):
                    export(path, _type, _subtype)
                    return False

                timeline.Export.side_effect = export_false
                self.assertFalse(reference_xml_matches(timeline, ref, 266100, 1980))
                timeline.Export.side_effect = RuntimeError("Resolve export failed")
                self.assertFalse(reference_xml_matches(timeline, ref, 266100, 1980))

    def test_reference_audio_uses_separate_item_and_track_after_reopen(self):
        sdk, _, state, project, _ = fake_resolve()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = make_manifest(root)
            manifest["segments"] = manifest["segments"][:1]
            for angle in manifest["segments"][0]["angles"]:
                (Path(angle["mp4_path"])).touch()
            segment = manifest["segments"][0]
            angle = segment["angles"][0]
            track = {"status": "verified", "mp4_audio_stream_index": 1,
                     "mp4_audio_ordinal": 1, "mp4_audio_title": "Track1",
                     "resolve_channels": [1, 2], "resolve_channels_status": "expected"}
            angle["reference_track"] = track
            segment["reference_audio"] = {
                "pov_id": angle["pov_id"], "pov_name": angle["pov_name"],
                "part_id": angle["part_id"], "mp4_path": angle["mp4_path"],
                "source_in_frame": angle["source_in_frame"],
                "source_out_frame": angle["source_out_frame"],
                "record_start_frame": 0, "duration_frames": 60, "track": track}
            with patch.dict(sys.modules, {"DaVinciResolveScript": sdk}), patch(
                    "autoclipper.resolve_builder.mkdtemp", return_value=folder):
                result = build_export(manifest)
            self.assertEqual(len(state["audio"]), 1)
            self.assertEqual(len(state["audio2"]), 1)
            self.assertEqual(state["track_name"], "GROUP REFERENCE AUDIO")
            project.GetMediaPool.return_value.CreateEmptyTimeline.return_value.AddTrack.assert_called_once_with(
                "audio", "stereo")
            ref = result["segments"][0]["reference_audio"]
            self.assertEqual((ref["path"], ref["source_start"], ref["record_start"], ref["channels"]),
                             (angle["mp4_path"], angle["source_in_frame"], 216000, [1, 2]))
            self.assertEqual(len(state["media"]), 2)
            self.assertEqual(len(state["reference_media"]), 1)

    def test_reference_import_rejects_reused_mic_item(self):
        pool, clip = Mock(), Mock()
        path = Path("source.mp4").resolve()
        pool.ImportMedia.return_value = [clip]
        angle = {"mp4_path": str(path), "reference_track": {"mp4_audio_ordinal": 1}}
        segment = {"reference_audio": {"mp4_path": str(path), "track": angle["reference_track"]}}
        with self.assertRaisesRegex(RuntimeError, "reused the mic-mapped item"):
            import_reference_sources(pool, [segment], {path: clip}, 60)

    def test_session_to_manifest_to_builder_dry_run(self):
        sdk = Mock()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            transcripts = root / "_Transcripts"
            session = Session(session_id="synthetic-integration", folder=str(root), povs=[
                POV("alpha", "Alpha", [Part("a1", 1, "a1.mkv", duration=2, offset=0),
                                       Part("a2", 2, "a2.mkv", duration=5, offset=2)]),
                POV("beta", "Beta", [Part("b1", 1, "b1.mkv", duration=2, offset=0)]),
            ])
            for part, name in (("a1", "Alpha"), ("a2", "Alpha"), ("b1", "Beta")):
                (root / f"{part}.mp4").touch()
                dest = transcripts / part
                dest.mkdir(parents=True)
                (dest / f"{part}.json").write_text(
                    json.dumps({
                        "speaker_tracks": [{"track": 2, "speaker": name, "speaker_template": "{Recorder}",
                                            "index": 7, "title": "Track2"}],
                        "recorder": {"name": name, "source": "filename", "tracks": [2]},
                    }),
                    encoding="utf-8",
                )
            for sid, first, last in (("later", 4, 5), ("split", 1, 3), ("early", 0.25, 0.75)):
                session.suggestions.append(Suggestion(sid, "synthetic", event_id=f"ev-{sid}",
                                                       title=sid, start=first, end=last))
                session.reviews[sid] = Review("keep")
            inventory = [
                {"index": 0, "codec_type": "video", "r_frame_rate": "60/1"},
                {"index": 1, "codec_type": "audio", "channels": 1, "tags": {"title": "Track1"}},
                {"index": 7, "codec_type": "audio", "channels": 2, "tags": {"title": "Track2"}},
            ]
            path = root / "manifest.json"
            output = io.StringIO()
            def probe(path):
                duration = "5" if path.stem == "a2" else "2"
                return [{**inventory[0], "duration": duration}, *inventory[1:]]

            with (patch("autoclipper.resolve_manifest.probe_streams", side_effect=probe),
                  patch.dict(sys.modules, {"DaVinciResolveScript": sdk}), redirect_stdout(output)):
                manifest = build_manifest(session)
                self.assertEqual(manifest["blockers"], [])
                path.write_text(json.dumps(manifest), encoding="utf-8")
                main([str(path), "--dry-run"])
                segments = json.loads(output.getvalue())["manifest"]["segments"]
                self.assertEqual([s["suggestion_id"] for s in segments], ["early", "split", "split", "later"])
                self.assertEqual([(s["record_start_frame"], s["duration_frames"]) for s in segments],
                                 [(0, 30), (30, 60), (90, 60), (150, 60)])
                self.assertEqual([{a["part_id"] for a in s["angles"]} for s in segments],
                                 [{"a1", "b1"}, {"a1", "b1"}, {"a2"}, {"a2"}])
                self.assertEqual({v["pov_id"] for v in segments[2]["unavailable"]}, {"beta"})
                self.assertTrue(all(a["mic"]["resolve_channels"] == [2, 3]
                                    for s in segments for a in s["angles"]))

                (root / "a2.mp4").unlink()
                blocked = build_manifest(session)
                self.assertIn("mp4_missing", {item["code"] for item in blocked["blockers"]})
                path.write_text(json.dumps(blocked), encoding="utf-8")
                with self.assertRaises(SystemExit) as stopped, patch("sys.stderr", new_callable=io.StringIO) as err:
                    main([str(path), "--dry-run"])
                self.assertEqual(stopped.exception.code, 1)
                self.assertIn("Manifest has blockers", err.getvalue())
        sdk.scriptapp.assert_not_called()

    def test_dry_run_and_blockers_never_contact_resolve(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = make_manifest(root)
            path = root / "manifest.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            output = io.StringIO()
            with patch.dict(sys.modules, {"DaVinciResolveScript": None}), redirect_stdout(output):
                main([str(path), "--dry-run"])
                self.assertEqual(json.loads(output.getvalue())["manifest"], manifest)
                manifest["blockers"] = [{"code": "mic_unmapped", "message": "Missing confirmed mic"}]
                with self.assertRaisesRegex(ValueError, "Missing confirmed mic"):
                    build_export(manifest)

    def test_result_file_holds_only_the_json_result(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = make_manifest(root)
            path = root / "manifest.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            result = root / "readback.json"
            with patch.dict(sys.modules, {"DaVinciResolveScript": None}), redirect_stdout(io.StringIO()):
                main([str(path), "--dry-run", "--result-file", str(result)])
                self.assertEqual(json.loads(result.read_text(encoding="utf-8"))["manifest"], manifest)
                with self.assertRaises(SystemExit), patch("sys.stderr", new_callable=io.StringIO) as err:
                    main([str(path), "--dry-run", "--result-file", str(result)])
                self.assertIn("Result file already exists", err.getvalue())
                manifest["blockers"] = [{"code": "mic_unmapped", "message": "Missing confirmed mic"}]
                path.write_text(json.dumps(manifest), encoding="utf-8")
                failed = root / "failed.json"
                with self.assertRaises(SystemExit), patch("sys.stderr", new_callable=io.StringIO):
                    main([str(path), "--dry-run", "--result-file", str(failed)])
                self.assertFalse(failed.exists())

    def test_director_edit_build_keeps_selected_mic_and_silent_slate_after_reopen(self):
        sdk, _, state, project, _ = fake_resolve()
        pool = project.GetMediaPool.return_value
        import_media = pool.ImportMedia.side_effect
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = make_manifest(root)
            for name in ("a1", "a2", "b1", "placeholder"):
                (root / f"{name}.mp4").touch()
            segments = manifest["segments"]
            manifest.update(mode="director_edit_plan", edit_plan={"plan_id": "demo", "revision_id": "r1"})
            for segment in segments:
                start = segment["record_start_frame"]
                segment.update(kind="media", session_start_frame=start, session_end_frame=start + 60)
                for angle in segment["angles"]:
                    angle["source_frame_count"] = 600
            video, audio = segments[0]["angles"]
            segments[0].update(angles=[video], audio_angle=audio, note_ids=["note-1"])
            slate = segments[1]
            for field in ("session_start", "session_end", "session_start_frame", "session_end_frame"):
                del slate[field]
            slate.update(kind="placeholder", angles=[], placeholder_reason="planned_missing_beat", candidate_ids=[])
            add_fixture_media_mapping(manifest)

            def import_with_slate(paths):
                clips = import_media(paths)
                if Path(paths[0]).name == "placeholder.mp4":
                    clip, = clips
                    properties = clip.GetClipProperty.side_effect
                    clip.GetClipProperty.side_effect = lambda key: "60" if key == "Frames" else properties(key)
                return clips

            pool.ImportMedia.side_effect = import_with_slate
            with (patch.dict(sys.modules, {"DaVinciResolveScript": sdk}),
                  patch("autoclipper.resolve_builder.mkdtemp", return_value=folder),
                  patch("autoclipper.resolve_builder.render_placeholder", return_value=root / "placeholder.mp4")
                  as render):
                result = build_export(manifest)
            self.assertEqual(result["edit_plan"]["revision_id"], "r1")
            self.assertEqual(result["segments"][0]["audio"]["path"], str(root / "b1.mp4"))
            self.assertEqual(result["segments"][0]["audio"]["source_start"], 120)
            self.assertEqual(result["segments"][0]["note_ids"], ["note-1"])
            self.assertEqual(result["segments"][1]["video"]["record_start"], 216060)
            self.assertEqual(result["segments"][1]["video"]["name"], "MISSING FOOTAGE: Moment 1")
            self.assertEqual(len(state["video"]), 4)
            self.assertEqual(len(state["audio"]), 3)
            render.assert_called_once_with(root, slate, 60)

    def test_director_review_preserves_blank_interior_frames_after_reopen(self):
        sdk, _, _, project, _ = fake_resolve()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = make_manifest(root)
            for name in ("a1", "a2", "b1"):
                (root / f"{name}.mp4").touch()
            segments = manifest["segments"]
            manifest.update(mode="director_review", review_session_frames=[120, 360], uncovered_edges=[])
            for segment in segments:
                start = 120 + segment["record_start_frame"]
                segment.update(kind="media", session_start_frame=start,
                               session_end_frame=start + segment["duration_frames"])
                for angle in segment["angles"]:
                    angle["source_frame_count"] = 600
            segments[1].update(kind="coverage_gap", angles=[])
            add_fixture_media_mapping(manifest)
            with (patch.dict(sys.modules, {"DaVinciResolveScript": sdk}),
                  patch("autoclipper.resolve_builder.mkdtemp", return_value=folder)):
                result = build_export(manifest)
            self.assertEqual(result["review_session_frames"], [120, 360])
            self.assertEqual([r["record_start_frame"] for r in result["segments"]],
                             [216000, 216060, 216120, 216180])
            self.assertEqual(result["segments"][1]["kind"], "coverage_gap")
            self.assertEqual(project.GetMediaPool.return_value.AppendToTimeline.call_count, 3)

    def test_director_build_records_reopened_scratch_identity(self):
        sdk, _, _, _, reopened = fake_resolve()
        reopened.GetUniqueId.return_value = "scratch-project-id"
        reopened.GetTimelineByIndex.return_value.GetUniqueId.return_value = "review-timeline-id"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = make_manifest(root)
            for name in ("a1", "a2", "b1"):
                (root / f"{name}.mp4").touch()
            with (patch.dict(sys.modules, {"DaVinciResolveScript": sdk}),
                  patch("autoclipper.resolve_builder.mkdtemp", return_value=folder)):
                result = build_export(manifest, project_name="AutoClipper DirectorA Test 20261120-010203")
        self.assertEqual(result["project_id"], "scratch-project-id")
        self.assertEqual(result["timeline_id"], "review-timeline-id")

    def test_director_media_size_or_mtime_change_stops_both_build_modes_before_sdk_import(self):
        for mode in ("review", "edit"):
            for change in ("size", "mtime"):
                with self.subTest(mode=mode, change=change), tempfile.TemporaryDirectory() as folder:
                    root = Path(folder)
                    mp4 = root / "a1.mp4"
                    mp4.write_bytes(b"fixture")
                    source = Session(session_id="synthetic-session", folder=folder, povs=[
                        POV("alpha", "Alpha", [Part("a1", video_path=mp4.name, duration=2)])
                    ])
                    confirmations = confirmed_mics(source)
                    with synthetic_probe(source, 60):
                        if mode == "review":
                            manifest = build_review_manifest(source, confirmations=confirmations)
                        else:
                            manifest = compile_edit_plan(source, {
                                "plan_id": "draft", "session_id": source.session_id, "fps": 60,
                                "revision_id": "r1", "revision_history": [],
                                "entries": [{"entry_id": "cut", "kind": "source", "title": "Fixture",
                                             "session_in": 12, "session_out_exclusive": 24}],
                            }, confirmations=confirmations)
                    previous = mp4.stat()
                    if change == "size":
                        mp4.write_bytes(b"different size")
                        os.utime(mp4, ns=(previous.st_atime_ns, previous.st_mtime_ns))
                    else:
                        os.utime(mp4, ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000_000))
                    sdk = Mock()
                    with (patch.dict(sys.modules, {"DaVinciResolveScript": sdk}),
                          patch("builtins.__import__", wraps=__import__) as imports,
                          self.assertRaisesRegex(ValueError, "source media changed.*Rebuild.*recompile")):
                        build_export(manifest)
                    self.assertNotIn("DaVinciResolveScript", [call.args[0] for call in imports.call_args_list])
                    sdk.scriptapp.assert_not_called()

    def test_director_refuses_same_name_reopened_project_with_another_id(self):
        sdk, manager, _, project, reopened = fake_resolve()
        reopened.GetUniqueId.return_value = "different-project-id"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = make_manifest(root)
            for stem in ("a1", "a2", "b1"):
                (root / f"{stem}.mp4").touch()
            name = "AutoClipper DirectorA Test 20261120-010203"
            with (patch.dict(sys.modules, {"DaVinciResolveScript": sdk}),
                  patch("autoclipper.resolve_builder.mkdtemp", return_value=folder),
                  patch("autoclipper.director_poc.receipt.record_review_receipt") as record_receipt,
                  self.assertRaisesRegex(RuntimeError, "Reopened Director project ID differs")):
                build_export(manifest, project_name=name)
        self.assertEqual(reopened.GetName(), name)
        self.assertNotEqual(reopened.GetUniqueId(), project.GetUniqueId())
        manager.LoadProject.assert_called_once_with(name)
        reopened.GetTimelineByIndex.assert_not_called()
        reopened.SetCurrentTimeline.assert_not_called()
        record_receipt.assert_not_called()

    def test_multicam_compilation_saves_and_verifies_after_reopen(self):
        sdk, manager, state, project, reopened = fake_resolve()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = make_manifest(root)
            short = manifest["segments"][1]
            short["duration_frames"] = 6
            short["angles"] = short["angles"][1:]
            short["angles"][0]["source_out_frame"] = short["angles"][0]["source_in_frame"] + 6
            short["unavailable"].append({"pov_id": "a", "pov_name": "A", "reason": "recording_gap"})
            for later in manifest["segments"][2:]:
                later["record_start_frame"] -= 54
            for name in ("a1", "a2", "b1"):
                (root / f"{name}.mp4").touch()
            with (patch.dict(sys.modules, {"DaVinciResolveScript": sdk}),
                  patch("autoclipper.resolve_builder.mkdtemp", return_value=folder)):
                report = build_export(manifest, project_name="AutoClipper Stage2 Test 20260101-000000")
            self.assertTrue(report["reopened"])
            self.assertIs(state["current"], reopened)
            manager.SaveProject.assert_called_once_with()
            manager.CloseProject.assert_called_once_with(project)
            manager.LoadProject.assert_called_once_with(report["project"])
            self.assertEqual(report["project"], "AutoClipper Stage2 Test 20260101-000000")
            self.assertEqual([row["record_start_frame"] for row in report["segments"]],
                             [216000, 216060, 216066, 216126])
            self.assertEqual([row["suggestion_id"] for row in report["segments"]],
                             ["pick-1", "pick-1", "pick-2", "pick-3"])
            self.assertEqual(report["segments"][0]["unavailable"][0]["reason"], "recording_gap")
            self.assertEqual(report["segments"][1]["duration_frames"], 6)
            self.assertEqual(len(report["segments"][1]["planned_angles"]), 1)
            first, single = report["segments"][:2]
            self.assertEqual((first["multicam_source_start"], first["multicam_frames"]), (120, 650))
            self.assertEqual(first["video"]["source_start"], 120)
            self.assertEqual(first["audio"]["source_start"], 120)
            self.assertEqual([(angle["record_start"], angle["record_end"]) for angle in first["angles"]],
                             [(216050, 216650), (216000, 216500)])
            self.assertEqual((single["multicam_source_start"], single["multicam_frames"]), (180, 500))
            state["video"][0].GetSourceStartFrame.return_value = 119
            with self.assertRaisesRegex(RuntimeError, "expected source start 120, got 119"):
                read_export(reopened.GetTimelineByIndex(1), manifest["segments"],
                            [row["multicam"] for row in report["segments"]])
            self.assertIn("short_segment", {warning["code"] for warning in report["warnings"]})
            pool = project.GetMediaPool.return_value
            self.assertEqual(pool.ImportMedia.call_count, 3)
            self.assertEqual(pool.CreateEmptyTimeline.call_count, 1)
            self.assertEqual(pool.CreateMulticamClip.call_count, 4)
            options = pool.CreateMulticamClip.call_args.args[1]
            self.assertIs(options["useFullClipExtents"], True)
            self.assertEqual([options[key] for key in ("angleSyncMode", "angleNameMode", "multicamAudioMode")],
                             ["in", "clip", "source"])
            self.assertEqual([clip.SetAudioMapping.call_count for clip in state["media"]], [1, 1, 1])
            self.assertEqual([clip.SetMarkInOut.call_count for clip in state["media"]], [2, 4, 2])
            self.assertEqual([clip.ClearMarkInOut.call_count for clip in state["media"]], [1, 4, 2])
            self.assertEqual(state["media"][0].GetMarkInOut(), {"video": {"in": 9, "out": 20}, "audio": {}})
            self.assertEqual(state["media"][1].GetMarkInOut(), {"video": {}, "audio": {}})

    def test_mic_inventory_must_match_expected_track_before_remapping(self):
        pool = Mock()
        path = Path("source.mp4").resolve()
        clip = Mock()
        pool.ImportMedia.return_value = [clip]
        clip.GetClipProperty.side_effect = {"File Path": str(path), "FPS": "60"}.__getitem__
        expected = {"type": "stereo", "channel_idx": [3, 4]}
        for inventory in (
            {"1": expected},
            {"2": expected, "3": expected},
            {"2": {**expected, "title": "Track3"}},
        ):
            with self.subTest(inventory=inventory):
                clip.GetAudioMapping.return_value = json.dumps({"track_mapping": inventory})
                with self.assertRaisesRegex(RuntimeError, "expected Resolve track 2"):
                    import_sources(pool, {path: ("pov", "Player", 2, 2, "Track2", (3, 4))}, 60)
        clip.SetAudioMapping.assert_not_called()

    def test_mic_inventory_uses_mp4_ordinal_and_checks_owner_track_title(self):
        pool = Mock()
        path = Path("source.mp4").resolve()
        clip = Mock()
        pool.ImportMedia.return_value = [clip]
        clip.GetClipProperty.side_effect = {"File Path": str(path), "FPS": "60"}.__getitem__
        clip.GetName.return_value = "Player"
        track = {"type": "stereo", "channel_idx": [3, 4], "mute": False, "title": "Track4"}
        original = {"track_mapping": {"2": track}}
        remapped = {"track_mapping": {"1": track}}
        clip.GetAudioMapping.side_effect = list(map(json.dumps, (original, original, remapped)))
        self.assertEqual(import_sources(pool, {path: ("pov", "Player", 4, 2, "Track4", (3, 4))}, 60),
                         {path: clip})
        self.assertEqual(json.loads(clip.SetAudioMapping.call_args.args[0]), remapped)

    def test_multicam_creation_failure_restores_marks(self):
        sdk, manager, state, project, _ = fake_resolve()
        project.GetMediaPool.return_value.CreateMulticamClip.side_effect = RuntimeError("create failed")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = make_manifest(root)
            for name in ("a1", "a2", "b1"):
                (root / f"{name}.mp4").touch()
            with (patch.dict(sys.modules, {"DaVinciResolveScript": sdk}),
                  patch("autoclipper.resolve_builder.mkdtemp", return_value=folder)):
                with self.assertRaisesRegex(RuntimeError, "create failed"):
                    build_export(manifest)
        self.assertEqual(state["media"][0].GetMarkInOut(), {"video": {"in": 9, "out": 20}, "audio": {}})
        self.assertEqual(state["media"][1].GetMarkInOut(), {"video": {}, "audio": {}})
        manager.SaveProject.assert_not_called()

    def test_restore_failure_preserves_original_build_error(self):
        sdk, manager, _, project, _ = fake_resolve()
        failure = RuntimeError("create failed")
        cleanup = RuntimeError("restore failed")
        project.GetMediaPool.return_value.CreateMulticamClip.side_effect = failure
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = make_manifest(root)
            for name in ("a1", "a2", "b1"):
                (root / f"{name}.mp4").touch()
            with (patch.dict(sys.modules, {"DaVinciResolveScript": sdk}),
                  patch("autoclipper.resolve_builder.mkdtemp", return_value=folder),
                  patch("autoclipper.resolve_builder.restore_source_marks", side_effect=cleanup),
                  self.assertRaises(RuntimeError) as raised):
                build_export(manifest)
        self.assertIs(raised.exception, failure)
        self.assertIsNone(raised.exception.__cause__)
        self.assertEqual(raised.exception.cleanup_failures, [cleanup])
        self.assertEqual(describe_failure(raised.exception),
                         "Resolve export stopped: create failed\nCleanup also failed: restore failed\n")
        manager.SaveProject.assert_not_called()

    def test_cli_failure_labels_causes_in_order(self):
        root = RuntimeError("root cause")
        middle = RuntimeError("middle")
        middle.__cause__ = root
        top = ValueError("top")
        top.__cause__ = middle
        self.assertEqual(describe_failure(top), "Resolve export stopped: top\nCaused by: middle\n"
                                                "Caused by: root cause\n")
        self.assertEqual(describe_failure(RuntimeError("plain")), "Resolve export stopped: plain\n")

    def test_mic_title_accepts_equivalent_track_forms(self):
        path = Path("source.mp4").resolve()
        for label in ("Track2", "Track 2", "track 2", "TRACK2", "Track 02"):
            with self.subTest(label=label):
                pool = Mock()
                clip = Mock()
                pool.ImportMedia.return_value = [clip]
                clip.GetClipProperty.side_effect = {"File Path": str(path), "FPS": "60"}.__getitem__
                clip.GetName.return_value = "Player"
                track = {"type": "stereo", "channel_idx": [3, 4], "mute": False, "title": label}
                original = {"track_mapping": {"2": track}}
                remapped = {"track_mapping": {"1": track}}
                clip.GetAudioMapping.side_effect = list(map(json.dumps, (original, original, remapped)))
                self.assertEqual(import_sources(pool, {path: ("pov", "Player", 2, 2, "Track2", (3, 4))}, 60),
                                 {path: clip})
        for label in ("Track 3", "track3", "Game", "Track 2b"):
            with self.subTest(mismatch=label):
                pool = Mock()
                clip = Mock()
                pool.ImportMedia.return_value = [clip]
                clip.GetClipProperty.side_effect = {"File Path": str(path), "FPS": "60"}.__getitem__
                clip.GetAudioMapping.return_value = json.dumps(
                    {"track_mapping": {"2": {"type": "stereo", "channel_idx": [3, 4], "title": label}}})
                with self.assertRaisesRegex(RuntimeError, "expected Resolve track 2"):
                    import_sources(pool, {path: ("pov", "Player", 2, 2, "Track2", (3, 4))}, 60)
                clip.SetAudioMapping.assert_not_called()

    def test_explicit_export_project_name_must_match_session(self):
        with tempfile.TemporaryDirectory() as folder:
            manifest = make_manifest(Path(folder))
            session = manifest["session_id"]
            plan = build_export(manifest, dry_run=True, project_name=f"AutoClipper Export {session} 20260101-000000")
            self.assertEqual(plan["mode"], "dry-run")
            for name in ("AutoClipper Export other 20260101-000000", f"AutoClipper Export {session} now",
                         "Owner Edit"):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Explicit project name"):
                    build_export(manifest, dry_run=True, project_name=name)

    def test_director_requires_project_manager_or_verified_default(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = make_manifest(root)
            for name in ("a1", "a2", "b1"):
                (root / f"{name}.mp4").touch()
            project_name = "AutoClipper DirectorA Test 20261120-010203"
            for active_name in ("AutoClipper Export Owner", "AutoClipper Stage2 Test Owner",
                                "AutoClipper Stage1 Owner", "Untitled Project", None):
                with self.subTest(active_name=active_name):
                    sdk, manager, state, _, _ = fake_resolve()
                    if active_name is not None:
                        owner = Mock()
                        owner.GetName.return_value = active_name
                        owner.GetUniqueId.return_value = "owner-project-id"
                        owner.GetTimelineCount.return_value = 0
                        pool_root = owner.GetMediaPool.return_value.GetRootFolder.return_value
                        pool_root.GetClipList.return_value = []
                        pool_root.GetSubFolderList.return_value = []
                        state["current"] = owner
                    with (patch.dict(sys.modules, {"DaVinciResolveScript": sdk}),
                          patch("autoclipper.resolve_builder.mkdtemp", return_value=folder)):
                        if active_name not in ("Untitled Project", None):
                            with self.assertRaisesRegex(RuntimeError, "Director requires Project Manager"):
                                build_export(manifest, project_name=project_name)
                            manager.CreateProject.assert_not_called()
                            manager.SaveProject.assert_not_called()
                        else:
                            if active_name == "Untitled Project":
                                manager.GetProjectListInCurrentFolder.return_value = [active_name]
                                with self.assertRaisesRegex(RuntimeError, "Director requires Project Manager"):
                                    build_export(manifest, project_name=project_name)
                                manager.CreateProject.assert_not_called()
                                manager.GetProjectListInCurrentFolder.return_value = []
                            self.assertTrue(build_export(manifest, project_name=project_name)["reopened"])
                            manager.CreateProject.assert_called_once()

    def test_owner_checkout_and_failed_reopen(self):
        sdk, manager, state, _, _ = fake_resolve()
        with tempfile.TemporaryDirectory() as folder:
            manifest = make_manifest(Path(folder))
            for name in ("a1", "a2", "b1"):
                (Path(folder) / f"{name}.mp4").touch()
            owner = Mock()
            owner.GetName.return_value = "Owner Edit"
            state["current"] = owner
            with (patch.dict(sys.modules, {"DaVinciResolveScript": sdk}),
                  patch("autoclipper.resolve_builder.mkdtemp", return_value=folder)):
                with self.assertRaisesRegex(RuntimeError, "close the active owner project"):
                    build_export(manifest)
                manager.CreateProject.assert_not_called()
                manager.SaveProject.assert_not_called()
                state["current"] = None
                manager.LoadProject.side_effect = None
                manager.LoadProject.return_value = None
                with self.assertRaisesRegex(RuntimeError, "could not reopen"):
                    build_export(manifest)
            manager.SaveProject.assert_called_once_with()
            manager.CloseProject.assert_called_once()

    def test_existing_export_name_is_refused(self):
        sdk, manager, _, _, _ = fake_resolve()
        manager.GetProjectListInCurrentFolder.return_value = [
            "autoclipper export synthetic-session 20260101-000000",
        ]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = make_manifest(root)
            for name in ("a1", "a2", "b1"):
                (root / f"{name}.mp4").touch()
            with (patch.dict(sys.modules, {"DaVinciResolveScript": sdk}),
                  patch("autoclipper.resolve_builder.datetime") as clock):
                clock.now.return_value = datetime(2026, 1, 1)
                with self.assertRaisesRegex(RuntimeError, "already exists"):
                    build_export(manifest)
        manager.CreateProject.assert_not_called()
        manager.SaveProject.assert_not_called()
        manager.LoadProject.assert_not_called()
