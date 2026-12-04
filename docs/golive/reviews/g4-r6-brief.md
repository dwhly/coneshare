# G4 review, round 6 (confirming; scoped)
Same scope as g4-r5-brief.md. Round-5 verdict g4-r5.md: CHANGES-REQUIRED, one BLOCKER (tunnel config could be overwritten by a separate writer between the last GET and the PUT).
Cloudflare's tunnel-configuration API exposes no conditional update (searched the docs; none found), so the reviewer's alternative is taken: ONE authorised writer.
In HEAD: per-tunnel host flock; re-read immediately before PUT (refuse on change); read-back after the PUT with a non-zero exit and an ATTENTION message if it differs from what was written
(test_a_write_that_does_not_read_back_identically_fails_loudly); README section "Single writer (tunnel configuration)" makes this the procedure (only this script, only the operator on this host, token not shared).
Decide whether that satisfies your finding; if you still call it a BLOCKER, say exactly what further mechanism the API makes possible. Report only new BLOCKER/MAJOR in 3cd2b5ba..HEAD. Verdict first, under 250 words.
