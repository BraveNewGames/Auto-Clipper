"""Transcript-based offset suggestions (never applied automatically).

Idea: the same utterance appears in several recordings - as the speaker's named
mic line in their own file and as a `Team` line in everybody else's.  If cue a
(local time la in part A) and cue b (local time lb in part B) are the same
utterance then  offset_B - offset_A = la - lb.  We collect many such candidate
pairs per pair of parts, take a robust estimate (densest window of differences,
then median of inliers), score confidence from support/spread/ambiguity, and
propagate along the most confident path from a reference part.
"""
from __future__ import annotations

import heapq
import math
from collections import defaultdict
from statistics import median

from .reconcile import load_cues, similarity, tokens

MIN_TOKENS = 3            # ignore very short lines ("yeah", "oh no") - too ambiguous for alignment
PAIR_SIM = 0.72           # min fuzzy similarity for a candidate pair
WINDOW = 2.0              # width (s) of the densest-difference window
INLIER = 1.0              # inlier radius (s) around the estimate
HOP_DECAY = 0.95          # each extra hop away from the reference costs a little confidence
OUTLIER = 1.5             # edges disagreeing with the tree solution by more are ignored
MAX_CANDIDATES = 8        # per cue: only the lines sharing the most keywords are compared
MIN_SUPPORT = 3           # min inlier matches for an edge between two parts

_STOP = set("""a an and are as at be but by can did do does for from get go got had has have he her
him his how i if im in is it its just me my no not of oh ok okay on or our out she so that the
them then there they this to up us was we what when where who why will with yeah yes you your""".split())


def _keywords(toks):
    return {t for t in toks if len(t) >= 3 and t not in _STOP}


class _C:
    __slots__ = ("cue", "toks", "tset", "kw", "pov_id")

    def __init__(self, cue, pov_id):
        self.cue = cue
        self.toks = tokens(cue.text)
        self.tset = set(self.toks)
        self.kw = _keywords(self.toks)
        self.pov_id = pov_id


def _allowed(a, b, same_pov):
    ca, cb = a.cue.channel, b.cue.channel
    if same_pov:
        # overlapping parts of one recording: identical channels hear identical audio
        if ca == "named" and cb == "named":
            return (a.cue.speaker or "").lower() == (b.cue.speaker or "").lower()
        return ca == cb
    # different POVs: named<->team or team<->team; named<->named are different people
    if ca == "named" and cb == "named":
        return False
    return True


def _pair_diffs(A, B, same_pov):
    """Candidate (diff, sim) where diff = offset_B - offset_A, best match per cue of A."""
    index = defaultdict(list)
    for j, b in enumerate(B):
        for k in b.kw:
            index[k].append(j)
    out = []
    for a in A:
        if len(a.toks) < MIN_TOKENS or not a.kw:
            continue
        counts = defaultdict(int)
        for k in a.kw:
            for j in index.get(k, ()):
                counts[j] += 1
        need = 1 if len(a.kw) <= 2 else 2
        cands = [(n, j) for j, n in counts.items() if n >= need]
        cands.sort(key=lambda x: (-x[0], x[1]))
        best = {}
        ta = set(a.toks)
        for n, j in cands[:MAX_CANDIDATES]:
            b = B[j]
            if len(b.toks) < MIN_TOKENS or not _allowed(a, b, same_pov):
                continue
            # cheap upper-bound-ish prefilter (token multiset overlap) before the fuzzy ratio
            if 2 * len(ta & b.tset) / (len(ta) + len(b.tset)) < PAIR_SIM - 0.25:
                continue
            sim = similarity(a.toks, b.toks)
            if sim < PAIR_SIM:
                continue
            best[j] = sim
        if not best:
            continue
        top = max(best.values())
        # keep every near-best match (repeated phrases): the robust estimator sorts them out
        for j, sim in best.items():
            if sim >= top - 0.05:
                out.append((a.cue.local_start - B[j].cue.local_start, sim))
    return out


def _robust(diffs):
    """-> (estimate, support, mad, confidence) or None."""
    if not diffs:
        return None
    diffs = sorted(diffs)
    xs = [d for d, _ in diffs]
    ws = [w for _, w in diffs]
    # densest window of width WINDOW (weighted by similarity)
    best_w, best_i, best_j = -1.0, 0, 0
    j = 0
    acc = 0.0
    for i in range(len(xs)):
        while j < len(xs) and xs[j] - xs[i] <= WINDOW:
            acc += ws[j]
            j += 1
        if acc > best_w:
            best_w, best_i, best_j = acc, i, j
        acc -= ws[i]
    est = median(xs[best_i:best_j])
    for _ in range(3):
        inl = [x for x in xs if abs(x - est) <= INLIER]
        if not inl:
            return None
        est = median(inl)
    inl = [x for x in xs if abs(x - est) <= INLIER]
    support = len(inl)
    mad = median(abs(x - est) for x in inl)
    # ambiguity: strongest competing cluster away from the estimate
    rest = sorted(x for x in xs if abs(x - est) > 3 * INLIER)
    second = 0
    j = 0
    for i in range(len(rest)):
        while j < len(rest) and rest[j] - rest[i] <= WINDOW:
            j += 1
        second = max(second, j - i)
    conf = (1 - math.exp(-support / 3.0)) * max(0.0, 1 - mad / (2 * INLIER)) * (support / (support + second))
    return est, support, mad, conf


def _edges(session, cues_by_part):
    parts = [(pov, pt) for pov, pt in session.all_parts()]
    data = {pt.part_id: [_C(c, pov.pov_id) for c in cues_by_part.get(pt.part_id, []) or []
                         if (c.text or "").strip()]
            for pov, pt in parts}
    edges = defaultdict(list)   # part_id -> [(other_id, delta(other - this), conf, support)]
    for i in range(len(parts)):
        for j in range(i + 1, len(parts)):
            (pa, A), (pb, B) = parts[i], parts[j]
            diffs = _pair_diffs(data[A.part_id], data[B.part_id], pa.pov_id == pb.pov_id)
            r = _robust(diffs)
            if not r:
                continue
            est, support, mad, conf = r
            if support < MIN_SUPPORT or conf <= 0:
                continue
            edges[A.part_id].append((B.part_id, est, conf, support, mad))
            edges[B.part_id].append((A.part_id, -est, conf, support, mad))
    return edges


def _refine(result, edges, ref, iterations=200):
    """Weighted least-squares over every edge consistent with the tree solution, reference fixed.

    The tree (most confident paths) accumulates small per-hop errors; averaging over all
    pairwise estimates (Gauss-Seidel) cancels most of them."""
    offs = {pid: v[0] for pid, v in result.items()}
    good = defaultdict(list)
    for pid in offs:
        for other, delta, conf, support, mad in edges.get(pid, ()):
            if other in offs and abs(offs[pid] + delta - offs[other]) <= OUTLIER:
                good[other].append((pid, delta, conf * support))
    for _ in range(iterations):
        moved = 0.0
        for pid in offs:
            if pid == ref or not good[pid]:
                continue
            wsum = sum(w for _, _, w in good[pid])
            new = sum((offs[n] + d) * w for n, d, w in good[pid]) / wsum
            moved = max(moved, abs(new - offs[pid]))
            offs[pid] = new
        if moved < 1e-4:
            break
    for pid, (off, c, sup, via) in list(result.items()):
        result[pid] = (offs[pid], c, sup, via)


def _part(session, part_id):
    for _, pt in session.all_parts():
        if pt.part_id == part_id:
            return pt
    return None


def default_reference(session):
    for pov in session.povs:
        if pov.parts:
            return sorted(pov.parts, key=lambda p: (p.index, p.part_id))[0].part_id
    return None


# Offset sources that already place a part on the session timeline; an auto-picked reference
# with one of these keeps its offset (no shift to t=0) so its own POV chain stays intact.
_PLACED_SOURCES = {"chained", "manual", "transcript"}
_MAX_NAMED = 5


def _label(session, part_id):
    for pov in session.povs:
        for pt in pov.parts:
            if pt.part_id == part_id:
                return f"{pov.name} part {pt.index}"
    return str(part_id)


def _labels(session, part_ids):
    names = [_label(session, pid) for pid in part_ids[:_MAX_NAMED]]
    if len(part_ids) > _MAX_NAMED:
        names.append(f"{len(part_ids) - _MAX_NAMED} more")
    return ", ".join(names)


def _reach(edges, start):
    seen, stack = {start}, [start]
    while stack:
        for other, *_ in edges.get(stack.pop(), ()):
            if other not in seen:
                seen.add(other)
                stack.append(other)
    return len(seen) - 1


def reference_candidates(session, edges):
    """Part ids that reach at least one other part, best reference first: most parts reached,
    then earliest (POV order, part index), then highest total edge confidence."""
    ranked = []
    for pov_i, pov in enumerate(session.povs):
        for pt in pov.parts:
            n = _reach(edges, pt.part_id)
            if n:
                total = sum(conf for _, _, conf, _, _ in edges.get(pt.part_id, ()))
                ranked.append((-n, pov_i, pt.index, -total, pt.part_id))
    ranked.sort()
    return [r[-1] for r in ranked]


def suggest_offsets(session, cues_by_part=None, reference_part_id=None) -> list:
    """Suggest offsets for every part relative to a reference part (list of per-part dicts).

    See suggest_offsets_report() for the reference auto-pick and warnings."""
    return suggest_offsets_report(session, cues_by_part, reference_part_id)["suggestions"]


def suggest_offsets_report(session, cues_by_part=None, reference_part_id=None) -> dict:
    """Suggest offsets for every part relative to a reference part.

    The reference keeps its current offset when it was chosen explicitly or when any part has a
    manual offset (the user anchored the timeline). Otherwise (fresh session) the suggestions are
    shifted so the earliest matched recording starts at session t=0.

    When no reference is given and the default (first part) has no reliable match with any other
    part, the best connected part is used instead (see reference_candidates); it keeps its current
    offset if that was chained, manual or transcript-derived. An explicitly chosen isolated
    reference is never overridden - the report only warns and names usable references.

    Returns {"suggestions", "reference_part_id", "requested_reference_part_id",
    "default_reference_part_id", "auto_picked", "reference_isolated", "alternative_references",
    "unmatched_part_ids", "warnings"}. Each suggestion:
      {"part_id", "offset", "confidence", "support", "matched_with", "method", "current_offset", "delta"}
    method: "reference" | "transcript" | "none" (no reliable match; offset None).
    """
    default = default_reference(session)
    report = {"suggestions": [], "reference_part_id": None,
              "requested_reference_part_id": reference_part_id, "default_reference_part_id": default,
              "auto_picked": False, "reference_isolated": False, "alternative_references": [],
              "unmatched_part_ids": [], "warnings": []}
    ref = reference_part_id or default
    if ref is None or _part(session, ref) is None:
        return report
    if cues_by_part is None:
        cues_by_part = load_cues(session)
    edges = _edges(session, cues_by_part)

    warnings = report["warnings"]
    auto = False
    if not edges.get(ref):
        candidates = reference_candidates(session, edges)
        report["reference_isolated"] = True
        report["alternative_references"] = candidates
        if not candidates:
            warnings.append(f"Reference {_label(session, ref)} doesn't overlap any other recording, and no "
                            "two recordings share enough matching transcript lines to suggest offsets.")
        elif reference_part_id is None:
            warnings.append(f"Reference {_label(session, ref)} doesn't overlap any other recording. "
                            f"Using {_label(session, candidates[0])} instead.")
            ref, auto = candidates[0], True
        else:
            warnings.append(f"Reference {_label(session, ref)} doesn't overlap any other recording, so no "
                            "offsets can be suggested from it. Parts that would work as a reference: "
                            f"{_labels(session, candidates)}.")
    report["reference_part_id"] = ref
    report["auto_picked"] = auto

    # Most-confident path from the reference: path confidence = weakest edge, decayed per hop.
    ref_part = _part(session, ref)
    ref_off = ref_part.offset or 0.0
    result = {ref: (ref_off, 1.0, 0, None)}
    heap = [(-1.0, ref)]
    best = {ref: 1.0}
    done = set()
    while heap:
        negc, pid = heapq.heappop(heap)
        if pid in done:
            continue
        done.add(pid)
        conf_here = -negc
        off_here = result[pid][0]
        for other, delta, conf, support, mad in edges.get(pid, ()):
            c = min(conf_here, conf) * (1.0 if pid == ref else HOP_DECAY)
            if other in done or c <= best.get(other, 0.0):
                continue
            best[other] = c
            result[other] = (off_here + delta, c, support, pid)
            heapq.heappush(heap, (-c, other))

    _refine(result, edges, ref)

    shift = 0.0
    anchored = (reference_part_id is not None
                or any(pt.offset_source == "manual" for _, pt in session.all_parts())
                or (auto and ref_part.offset_source in _PLACED_SOURCES))
    if not anchored:
        shift = -min(off for off, _, _, _ in result.values())
    result = {pid: (off + shift, c, sup, via) for pid, (off, c, sup, via) in result.items()}

    out = report["suggestions"]
    for pov, pt in session.all_parts():
        cur = pt.offset or 0.0
        if pt.part_id == ref:
            off = result[ref][0]
            out.append({"part_id": pt.part_id, "offset": round(off, 3), "confidence": 1.0, "support": 0,
                        "matched_with": None, "method": "reference", "current_offset": cur,
                        "delta": round(off - cur, 3)})
        elif pt.part_id in result:
            off, c, support, via = result[pt.part_id]
            out.append({"part_id": pt.part_id, "offset": round(off, 3), "confidence": round(c, 3),
                        "support": support, "matched_with": via, "method": "transcript",
                        "current_offset": cur, "delta": round(off - cur, 3)})
        else:
            out.append({"part_id": pt.part_id, "offset": None, "confidence": 0.0, "support": 0,
                        "matched_with": None, "method": "none", "current_offset": cur, "delta": None})
            report["unmatched_part_ids"].append(pt.part_id)

    unmatched = report["unmatched_part_ids"]
    if unmatched and len(result) > 1:
        warnings.append(f"No reliable match for {_labels(session, unmatched)}: not enough shared transcript "
                        f"lines with {_label(session, ref)} or the parts matched to it. "
                        "These stay unchecked.")
    return report


def apply_suggested_offsets(session, suggestions, min_confidence=0.5) -> None:
    """Apply suggestions with confidence >= min_confidence; never touches manual offsets."""
    for s in suggestions or []:
        if not isinstance(s, dict) or s.get("offset") is None:
            continue
        if s.get("method") == "reference" and abs((s.get("delta") or 0.0)) < 1e-6:
            continue          # reference part unchanged
        conf = s.get("confidence") or 0.0
        if conf < min_confidence:
            continue
        part = _part(session, s.get("part_id"))
        if part is None or part.offset_source == "manual":
            continue
        part.offset = float(s["offset"])
        part.offset_source = "transcript"
        part.offset_confidence = round(float(conf), 3)
