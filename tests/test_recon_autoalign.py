import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from autoclipper.autoalign import suggest_offsets, suggest_offsets_report, apply_suggested_offsets
from autoclipper.reconcile import build_session_transcript

from recon_util import synthetic_session, make_session, cue, LINES


class AutoAlignTests(unittest.TestCase):
    def scrambled(self, seed):
        session, cues, truth = synthetic_session(seed=seed)
        true = {pt.part_id: pt.offset for _, pt in session.all_parts()}
        for _, pt in session.all_parts():
            pt.offset = 0.0
        return session, cues, true

    def test_recovers_offsets_within_half_second(self):
        for seed in (1, 2, 7):
            session, cues, true = self.scrambled(seed)
            sugg = suggest_offsets(session, cues)
            self.assertEqual(len(sugg), 7)
            by = {s["part_id"]: s for s in sugg}
            self.assertEqual(by["cindy-p1"]["method"], "reference")
            for pid, off in true.items():
                self.assertIsNotNone(by[pid]["offset"], (seed, pid))
                self.assertLess(abs(by[pid]["offset"] - off), 0.5, (seed, pid, by[pid]))
                if pid != "cindy-p1":
                    self.assertGreaterEqual(by[pid]["confidence"], 0.5, (seed, pid, by[pid]))
            # never applied automatically
            self.assertTrue(all(pt.offset == 0.0 for _, pt in session.all_parts()))

    def test_apply_respects_manual_and_threshold(self):
        session, cues, true = self.scrambled(1)
        session.part_by_id("rika-p1").offset_source = "manual"
        session.part_by_id("rika-p1").offset = 29.0
        sugg = suggest_offsets(session, cues)
        apply_suggested_offsets(session, sugg)
        self.assertEqual(session.part_by_id("rika-p1").offset, 29.0)
        self.assertEqual(session.part_by_id("rika-p1").offset_source, "manual")
        p = session.part_by_id("andres-p2")
        self.assertAlmostEqual(p.offset, 330.0, delta=0.5)
        self.assertEqual(p.offset_source, "transcript")
        self.assertIsNotNone(p.offset_confidence)
        # reconciliation after alignment attributes speakers again
        lines = build_session_transcript(session, cues)
        self.assertGreater(sum(1 for l in lines if l.speaker), 100)

    def test_min_confidence_blocks_apply(self):
        session, cues, true = self.scrambled(2)
        sugg = suggest_offsets(session, cues)
        apply_suggested_offsets(session, sugg, min_confidence=1.01)
        self.assertTrue(all(pt.offset == 0.0 for _, pt in session.all_parts()))

    def test_reference_keeps_its_offset(self):
        session, cues, true = self.scrambled(1)
        session.part_by_id("didi-p1").offset = 100.0
        sugg = {s["part_id"]: s for s in suggest_offsets(session, cues, reference_part_id="didi-p1")}
        self.assertEqual(sugg["didi-p1"]["offset"], 100.0)
        self.assertAlmostEqual(sugg["cindy-p1"]["offset"], 55.0, delta=0.5)
        self.assertAlmostEqual(sugg["andres-p1"]["offset"], 67.5, delta=0.5)

    def test_unmatched_part_reports_none(self):
        s = make_session([("Cindy", [("cindy-p1", 0.0, 100.0)]), ("Bob", [("bob-p1", 0.0, 100.0)])])
        cues = {"cindy-p1": [cue("cindy-p1", "cindy", 1, 5, 7, "named", "something entirely unique here", "Cindy")],
                "bob-p1": [cue("bob-p1", "bob", 1, 5, 7, "named", "a different sentence altogether", "Bob")]}
        sugg = {x["part_id"]: x for x in suggest_offsets(s, cues)}
        self.assertEqual(sugg["bob-p1"]["method"], "none")
        self.assertIsNone(sugg["bob-p1"]["offset"])
        apply_suggested_offsets(s, list(sugg.values()))
        self.assertEqual(s.part_by_id("bob-p1").offset_source, "default")

    def test_simple_pair_named_team(self):
        s = make_session([("Cindy", [("cindy-p1", 0.0, 100.0)]), ("Andres", [("andres-p1", 0.0, 100.0)])])
        lines = ["Throw the zombie down the slide", "Grab the ladder before it falls",
                 "The whole bridge just collapsed", "Bring the rope over here please"]
        cc, ac = [], []
        for i, t in enumerate(lines):
            cc.append(cue("cindy-p1", "cindy", i + 1, 20 + 10 * i, 22 + 10 * i, "named", t, "Cindy"))
            ac.append(cue("andres-p1", "andres", i + 1, 8 + 10 * i + (0.2 if i % 2 else -0.2), 10 + 10 * i, "team", t.lower()))
        sugg = {x["part_id"]: x for x in suggest_offsets(s, {"cindy-p1": cc, "andres-p1": ac})}
        self.assertAlmostEqual(sugg["andres-p1"]["offset"], 12.0, delta=0.3)
        self.assertEqual(sugg["andres-p1"]["support"], 4)


def isolated_first_part_session():
    """Andres p1 is recorded before anyone else (no overlap); everyone joins at Andres p2.

    True session offsets: andres-p1 0, andres-p2 300 (chained), cindy-p1 305, didi-p1 298.
    Bob shares no lines with anybody. Cindy/Didi/Bob offsets are still unset (0, default)."""
    s = make_session([("Andres", [("andres-p1", 0.0, 300.0), ("andres-p2", 300.0, 400.0)]),
                      ("Cindy", [("cindy-p1", 0.0, 400.0)]), ("Didi", [("didi-p1", 0.0, 400.0)]),
                      ("Bob", [("bob-p1", 0.0, 400.0)])])
    s.part_by_id("andres-p2").offset_source = "chained"
    true = {"andres-p2": 300.0, "cindy-p1": 305.0, "didi-p1": 298.0}
    owner = {"cindy-p1": "Cindy", "didi-p1": "Didi"}
    cues = {pid: [] for pid in ("andres-p1", "andres-p2", "cindy-p1", "didi-p1", "bob-p1")}
    for i, text in enumerate(LINES[:8]):
        t = 310.0 + 15 * i
        speaker = "Cindy" if i % 2 == 0 else "Didi"
        for pid, off in true.items():
            named = owner.get(pid) == speaker
            cues[pid].append(cue(pid, pid.split("-")[0], i + 1, t - off, t - off + 2,
                                 "named" if named else "team", text, speaker if named else None))
    # two coincidental matches only (< MIN_SUPPORT) + private chatter
    for i, text in enumerate(LINES[:2] + LINES[30:34]):
        cues["andres-p1"].append(cue("andres-p1", "andres", i + 1, 20 + 30 * i, 22 + 30 * i, "named", text, "Andres"))
    for i, text in enumerate(LINES[20:26]):
        cues["bob-p1"].append(cue("bob-p1", "bob", i + 1, 10 + 20 * i, 12 + 20 * i, "named", text, "Bob"))
    return s, cues, true


class IsolatedReferenceTests(unittest.TestCase):
    def test_shifted_reference_is_applied_with_other_offsets(self):
        s = make_session([("Bob", [("bob-p1", 0.0, 100.0)]),
                          ("Cindy", [("cindy-p1", 0.0, 100.0)]),
                          ("Didi", [("didi-p1", 0.0, 100.0)])])
        cues = {"bob-p1": [], "cindy-p1": [], "didi-p1": []}
        for i, line in enumerate(LINES[:6]):
            t = 20 + i * 10
            cues["cindy-p1"].append(cue("cindy-p1", "cindy", i, t - 7, t - 6, "team", line))
            cues["didi-p1"].append(cue("didi-p1", "didi", i, t, t + 1, "named", line, "Didi"))
        report = suggest_offsets_report(s, cues)
        by = {x["part_id"]: x for x in report["suggestions"]}
        self.assertEqual(report["reference_part_id"], "cindy-p1")
        self.assertEqual((by["cindy-p1"]["offset"], by["cindy-p1"]["delta"]), (7.0, 7.0))
        self.assertEqual(by["didi-p1"]["offset"], 0.0)
        apply_suggested_offsets(s, [by["cindy-p1"], by["didi-p1"]])
        self.assertEqual((s.part_by_id("cindy-p1").offset, s.part_by_id("didi-p1").offset), (7.0, 0.0))

    def test_auto_pick_prefers_chained_part_when_isolated_pov_is_first(self):
        s, cues, _ = isolated_first_part_session()
        s.povs.insert(0, s.povs.pop())  # Bob is the default isolated reference.
        report = suggest_offsets_report(s, cues)
        self.assertEqual(report["reference_part_id"], "andres-p2")
        by = {x["part_id"]: x for x in report["suggestions"]}
        self.assertEqual(by["andres-p2"]["offset"], 300.0)
        apply_suggested_offsets(s, report["suggestions"])
        self.assertEqual(s.part_by_id("andres-p2").offset, 300.0)
        self.assertEqual(s.part_by_id("andres-p2").offset_source, "chained")

    def test_default_isolated_reference_is_replaced(self):
        s, cues, true = isolated_first_part_session()
        r = suggest_offsets_report(s, cues)
        self.assertTrue(r["reference_isolated"])
        self.assertTrue(r["auto_picked"])
        self.assertEqual(r["default_reference_part_id"], "andres-p1")
        self.assertEqual(r["reference_part_id"], "andres-p2")      # earliest part reaching the most others
        self.assertEqual(r["alternative_references"][0], "andres-p2")
        self.assertNotIn("bob-p1", r["alternative_references"])
        self.assertIn("Reference Andres part 1 doesn't overlap any other recording. Using Andres part 2 instead.",
                      r["warnings"])
        by = {x["part_id"]: x for x in r["suggestions"]}
        self.assertEqual(by["andres-p2"]["method"], "reference")
        for pid in ("cindy-p1", "didi-p1"):
            self.assertEqual(by[pid]["method"], "transcript")
            self.assertEqual(by[pid]["matched_with"] is not None, True)
            self.assertGreaterEqual(by[pid]["confidence"], 0.5)
        for pid in ("andres-p1", "bob-p1"):
            self.assertEqual(by[pid]["method"], "none")
            self.assertIsNone(by[pid]["offset"])
        self.assertEqual(r["unmatched_part_ids"], ["andres-p1", "bob-p1"])
        self.assertTrue(any("No reliable match for Andres part 1, Bob part 1" in w for w in r["warnings"]))
        # list API is unchanged
        self.assertEqual(suggest_offsets(s, cues), r["suggestions"])
        # never applied automatically
        self.assertEqual([pt.offset for _, pt in s.all_parts()], [0.0, 300.0, 0.0, 0.0, 0.0])

    def test_auto_picked_chained_reference_keeps_offset(self):
        # Without anchoring, the earliest matched part (andres-p2) would be shifted to 0:00,
        # landing on top of andres-p1 and breaking the Andres chain.
        s, cues, true = isolated_first_part_session()
        by = {x["part_id"]: x for x in suggest_offsets(s, cues)}
        self.assertEqual(by["andres-p2"]["offset"], 300.0)
        self.assertEqual(by["andres-p2"]["delta"], 0.0)
        for pid, off in true.items():
            self.assertAlmostEqual(by[pid]["offset"], off, delta=0.3, msg=pid)
        apply_suggested_offsets(s, list(by.values()))
        self.assertEqual(s.part_by_id("andres-p1").offset, 0.0)
        self.assertEqual(s.part_by_id("andres-p2").offset, 300.0)
        self.assertEqual(s.part_by_id("andres-p2").offset_source, "chained")
        self.assertAlmostEqual(s.part_by_id("cindy-p1").offset, 305.0, delta=0.3)
        self.assertEqual(s.part_by_id("bob-p1").offset_source, "default")

    def test_auto_picked_unplaced_reference_still_shifts_to_zero(self):
        s, cues, true = isolated_first_part_session()
        s.part_by_id("andres-p2").offset_source = "default"
        by = {x["part_id"]: x for x in suggest_offsets(s, cues)}
        self.assertAlmostEqual(min(by[p]["offset"] for p in true), 0.0, delta=1e-6)
        self.assertAlmostEqual(by["cindy-p1"]["offset"] - by["didi-p1"]["offset"], 7.0, delta=0.3)

    def test_explicit_isolated_reference_is_kept_and_warned(self):
        s, cues, true = isolated_first_part_session()
        r = suggest_offsets_report(s, cues, reference_part_id="andres-p1")
        self.assertFalse(r["auto_picked"])
        self.assertTrue(r["reference_isolated"])
        self.assertEqual(r["reference_part_id"], "andres-p1")
        self.assertEqual(r["alternative_references"], ["andres-p2", "cindy-p1", "didi-p1"])
        by = {x["part_id"]: x for x in r["suggestions"]}
        self.assertEqual(by["andres-p1"]["method"], "reference")
        self.assertTrue(all(x["method"] == "none" for pid, x in by.items() if pid != "andres-p1"))
        self.assertEqual(len(r["warnings"]), 1)
        w = r["warnings"][0]
        self.assertIn("Reference Andres part 1 doesn't overlap any other recording", w)
        self.assertIn("Andres part 2, Cindy part 1, Didi part 1", w)
        self.assertNotIn("Bob", w)

    def test_explicit_connected_reference_unchanged(self):
        s, cues, true = isolated_first_part_session()
        r = suggest_offsets_report(s, cues, reference_part_id="cindy-p1")
        self.assertFalse(r["auto_picked"])
        self.assertFalse(r["reference_isolated"])
        by = {x["part_id"]: x for x in r["suggestions"]}
        self.assertEqual(by["cindy-p1"]["offset"], 0.0)               # explicit reference keeps its offset
        self.assertAlmostEqual(by["andres-p2"]["offset"], -5.0, delta=0.3)
        self.assertAlmostEqual(by["didi-p1"]["offset"], -7.0, delta=0.3)

    def test_connected_default_reference_unchanged(self):
        session, cues, _ = synthetic_session(seed=1)
        for _, pt in session.all_parts():
            pt.offset = 0.0
        r = suggest_offsets_report(session, cues)
        self.assertEqual(r["reference_part_id"], "cindy-p1")
        self.assertFalse(r["auto_picked"])
        self.assertFalse(r["reference_isolated"])
        self.assertEqual(r["warnings"], [])
        self.assertEqual(r["unmatched_part_ids"], [])
        self.assertEqual(r["suggestions"], suggest_offsets(session, cues))

    def test_nothing_connected_warns(self):
        s = make_session([("Cindy", [("cindy-p1", 0.0, 100.0)]), ("Bob", [("bob-p1", 0.0, 100.0)])])
        cues = {"cindy-p1": [cue("cindy-p1", "cindy", 1, 5, 7, "named", "something entirely unique here", "Cindy")],
                "bob-p1": [cue("bob-p1", "bob", 1, 5, 7, "named", "a different sentence altogether", "Bob")]}
        r = suggest_offsets_report(s, cues)
        self.assertFalse(r["auto_picked"])
        self.assertEqual(r["reference_part_id"], "cindy-p1")
        self.assertEqual(r["alternative_references"], [])
        self.assertEqual(len(r["warnings"]), 1)
        self.assertIn("no two recordings share enough matching transcript lines", r["warnings"][0])


if __name__ == "__main__":
    unittest.main()
