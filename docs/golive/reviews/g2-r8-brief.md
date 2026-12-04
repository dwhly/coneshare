# G2 review, round 8 (confirming; scoped)
Round 7 (g2-r7.md) was CHANGES-REQUIRED with four MAJOR findings; all four are fixed in HEAD with failing-first tests. Report only new or still-open BLOCKER/MAJOR in `94d39fe6..HEAD`.
1. Watchdog blind after a close-framed reply: both clients now keep their own socket reference and re-check the deadline after the body read. Tests: `test_a_trickling_connection_close_body_cannot_outlive_the_deadline` (relay), `test_a_trickling_connection_close_relay_body_cannot_outlive_the_deadline` (Send).
2. Bounce lost to a concurrent send: matching now happens under the final lock against CURRENT state; a parseable failure report that matches nothing YET is kept in `dsn_unmatched` and re-read for 10 min before being dropped. Tests: `test_a_bounce_for_a_message_sent_during_the_scan_is_matched_not_lost`, `..._not_yet_known_is_retried...`, `..._dropped_after_the_grace_period`.
3. Contradictory DSN: any recipient with two different (Action, Status) outcomes across ALL blocks makes the report ambiguous. Test: `test_a_failed_block_contradicted_by_a_delivered_block...` (a different recipient delivering is not a contradiction).
4. Preflight credential isolation: every container except the sole poller, not just the named services. Test: `test_no_container_other_than_the_sole_poller_may_hold_the_relay_credential`.
Verdict first, under 200 words.
