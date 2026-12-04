# G2 review, round 4 (confirming; scoped)
Same brief as g2-brief.md. Round 3 (g2-r3.md) was CHANGES-REQUIRED. HEAD is 3cd2b5ba; the fixes are in 57114fa8.
Scope: ONLY (a) whether r3 item 1 (BLOCKER, recover reopening the previous mode) and r3 item 2 (ack from previous generation) are FIXED, and
(b) new BLOCKER/MAJOR defects introduced by diff b1c99f38..3cd2b5ba. Do not re-litigate other r3 items; r3 items 3-10 (outer mode file race, 60 s deadline /
scan on request path, preflight inventory, MIME header strictness, free-text links, DSN polling, pre-completion receipt wording, dry-run budget) are
NOT part of this round: list them as "carried, unchanged" in one line and do not rate them again.
Fixes: relay intent (target mode+epoch) persisted with the relay transition id; `recover` verifies that specific write committed (or completes it) before
resuming; resume with a lost response is idempotent; dispatcher ack is read scoped to the inspected generation's StartedAt.
Tests: deploy/do1/test_sign_mail_mode.py, deploy/sign-relay/test_relay.py (python3 -m pytest deploy/do1 deploy/sign-relay). Do not run network experiments. Web search off.
Output: verdict first (APPROVED / APPROVED-WITH-SHOULD-ADDRESS / CHANGES-REQUIRED), then numbered findings with severity, file:line, exact input, smallest fix. Under 500 words.
