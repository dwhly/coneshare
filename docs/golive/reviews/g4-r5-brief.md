# G4 review, round 5 (confirming; scoped)
Same scope rules as g4-r4-brief.md. Your round-4 verdict is g4-r4.md (CHANGES-REQUIRED: 2 BLOCKER, 1 MAJOR). Fixes are in the HEAD commit (deploy/sign-public/tunnel_setup.py):
1. --apply against an existing tunnel requires --expect-tunnel-id equal to the discovered id before ANY write (ingress, DNS, token).
2. The PUT body preserves the pinned remote warp-routing value; the config is re-read under a per-tunnel flock immediately before the PUT and the write is refused if it changed; tests assert the complete request body, the no-op rerun, and the race.
3. Token replacement: unique 0600 temp file in the destination dir, write loop until complete (no progress -> refuse), fsync, atomic replace, cleanup on failure; tests for short writes and no-progress.
Tests: python3 -m pytest deploy/sign-public. Confirm each FIXED/NOT FIXED and report only new BLOCKER/MAJOR defects in this diff. Carried items stay unrated.
Output: verdict first, numbered findings with severity, file:line, input, smallest fix. Under 350 words.
