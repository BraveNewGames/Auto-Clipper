# Resolve multicam handles handoff

Auto-Clipper builds a full-extents multicam for each selected segment, synced on its source In marks, and places the original edit range at the verified offset. Extending either edge reveals the available recordings. A late-starting or early-ending angle can go black beyond its coverage. Split recordings remain separate source parts.

## Commits

- `7592a59` adds full source extents and preserves the original edit range.
- `ca086dc` adds FCPXML verification when Resolve hides the inner timeline.
- `e8aa056` fixes the synthetic probe fixture and bypasses its companion-only receipt.
- The branch tip corrects the FCPXML angle-offset origin and adds the two-segment regression fixture.
- The branch also contains `5ee7e50`, the offset-suggester reference fix from the owner's local master. It is absent from the original `origin/master` baseline `e7fd84c`.

## Live evidence and remaining checks

Resolve Studio 21.2.0.6 hid the multicam's inner timeline. For the 24 fps synthetic diagnostic, Resolve reported the expected 96 parent frames and both source-start getters returned the expected frame 48. The raw FCPXML 1.9 showed full-length angles with the expected relative offsets for both built segments. Resolve writes angle offsets from zero and the parent clip start as multicam timecode plus lead-in. The first live build stopped at the original verifier's coordinate check, before save or reopen. The corrected verifier has offline regression coverage.

Pending live checks include the corrected verifier, save and reopened readback, angle switching by eye, extending both edges, audio by ear, Group Reference Audio, fixed-mic segments, add-to-open export, and real recordings. The raw export ordered the first segment A, B and the second B, A, even though both manifest entries list A, B. Check whether Resolve's angle numbers and switch shortcuts follow that order. Earliest-source ordering is a hypothesis.

The equal-margin diagnostic also aligned structurally. Moving all In marks earlier by the same margin and all Out marks later by the same margin preserved the edit offset. The fixture yielded 24 frames before and 12 after. Each shared margin is limited by the available frames on the shortest side among the angles. At a split boundary one margin may be zero. This fallback is probe-only.

## Run on NAS-DV

Use PowerShell at the repository root with FFmpeg on PATH and the installed Resolve scripting module available to Python. The following sets the SDK paths for this shell on a default Windows installation.

```powershell
$env:PYTHONPATH = Join-Path $env:ProgramData 'Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting\Modules'
$env:RESOLVE_SCRIPT_LIB = Join-Path $env:ProgramFiles 'Blackmagic Design\DaVinci Resolve\fusionscript.dll'
$log = Join-Path ([System.IO.Path]::GetTempPath()) ("autoclipper-handles-" + [guid]::NewGuid() + ".log")
python -u -m samples.probe_multicam_handles --approved-live-window *> $log
Get-Content -LiteralPath $log
```

Run live only in a window approved by the owner, with Resolve already at Project Manager and their project saved and closed. The probe uses synthetic media in the system temp directory and creates one new `AutoClipper DirectorA Test` scratch project. It records raw diagnostic readings and FCPXML paths in the log. Keep production projects, recordings and preferences untouched. If the probe fails, retain the log and raw exports, stop Resolve calls and check with the owner before another attempt.

## Owner checklist

1. Verify the scratch timeline opens after save and reopen. Switch angles and check that the burned-in session frames agree across angles at frames 48?71 and 72?83. A changes recording parts at frame 72. Try the same angle shortcut in both clips and check which POV appears.
2. Make room around the clips and drag both edges. The burned-in frames should continue through the extension. Check that B goes black after session frame 95 in the second clip while A continues.
3. Listen while switching angles. The pitch should follow the chosen POV and the clicks should stay on the same beat.
4. Use separately approved scratch tests for Group Reference Audio, fixed-mic segments, add-to-open, and real recordings.
