# G4 review, round 4 (confirming; scoped)
Same brief as g4-brief.md. Round 3 (g4-r3.md) was CHANGES-REQUIRED. HEAD is 3cd2b5ba; the fixes are in 57114fa8.
Scope: ONLY (a) whether r3 item 2 (BLOCKER, tunnel_setup ownership pins: full-config prior comparison incl. warp-routing, exact tunnel id for writes to existing
tunnels, atomic token replacement) is FIXED, and (b) new BLOCKER/MAJOR defects introduced by diff b1c99f38..3cd2b5ba in deploy/sign-public.
r3 item 1 (redacted gunicorn format needs an image rebuild) is tracked in release/sign-delegation-2 by a parallel worker: not a blocker for this branch.
Other r3 items (3 edge verification, 4 mutation suite, 5-7 should-address) are carried, unchanged: list them in one line, do not rate them again.
Tests: python3 -m pytest deploy/sign-public. No network experiments. Web search off.
Output: verdict first (APPROVED / APPROVED-WITH-SHOULD-ADDRESS / CHANGES-REQUIRED), then numbered findings with severity, file:line, exact input, smallest fix. Under 500 words.
