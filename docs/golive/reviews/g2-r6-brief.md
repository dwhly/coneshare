# G2 review, round 6 (confirming; scoped)
Same scope as g2-r5-brief.md. Round-5 verdict g2-r5.md: CHANGES-REQUIRED, one BLOCKER (oversized admin request silently replaced by `{}`, so a changed intent reused the old transition).
Fix in HEAD: relay admin request limit is 64 KiB and an oversized request returns 413 `too_large` BEFORE touching the gate; a malformed intent returns 400 `bad_intent` before touching the gate;
the CLI refuses an over-large intent before stopping anything. Tests: test_an_oversized_admin_request_is_refused_with_413_and_never_changes_the_gate, test_quiesce_records_the_intent_and_resume_clears_it, test_an_oversized_allowlist_is_refused_before_anything_stops.
Round-5 confirmations (allowlist check, ns cutoff) stand. Report only new BLOCKER/MAJOR in 3cd2b5ba..HEAD. Verdict first, under 250 words.
