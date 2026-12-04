# G2 review, round 5 (confirming; scoped)
Same scope rules as g2-r4-brief.md. Your round-4 verdict is g2-r4.md (CHANGES-REQUIRED: 2 BLOCKER, 1 MAJOR). Fixes are in the HEAD commit:
1. recover now requires the committed pilot allowlist to equal the recorded normalised allowlist (intent carries `allow`, relay normalises lower-case/sorted).
2. Relay: a quiesce with a DIFFERENT intent (mode, expect_epoch or allow) rotates the transition id; resume must carry the recorded target epoch (expect_epoch+1) else 409 epoch_mismatch.
3. Timestamps compared chronologically at ns precision via ts_key(); `--since` uses the later of (since, StartedAt) by that key.
Tests: python3 -m pytest deploy/do1 deploy/sign-relay (new tests for each). Confirm each FIXED/NOT FIXED and report only new BLOCKER/MAJOR defects in this diff. r3 items 3-10 stay carried, unrated.
Output: verdict first, numbered findings with severity, file:line, input, smallest fix. Under 350 words.
