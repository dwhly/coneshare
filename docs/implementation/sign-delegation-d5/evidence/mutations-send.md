# D5 Send mutation checks (after the Gate 3 r1 fold)

Mutation run on frozen `edc274ac` (SQLite rows) and the same head (PostgreSQL rows, two real connections).

Each guard weakened one at a time on a frozen detached worktree, the named test run, the file restored byte-exact (`git diff` clean afterwards). Where a guard is shadowed by an independent second guard, both are removed together (M14, M28, M31).

| # | result | killed by | what was weakened | restore |
|---|---|---|---|---|
| M1 | KILLED | test_doc_types_grant_covers_only_listed_type_and_null_is_never_covered, test_most_specific_grant_wins_and_is_pinned | a doc_types grant covers every request | restored byte-exact |
| M2 | KILLED | test_doc_types_grant_covers_only_listed_type_and_null_is_never_covered | a request with no type is covered by a doc_types grant | restored byte-exact |
| M3 | KILLED | test_counterparties_grant_requires_all_outside_signers_listed_and_at_least_one | one listed outside signer is enough | restored byte-exact |
| M4 | KILLED | test_counterparties_grant_requires_all_outside_signers_listed_and_at_least_one | a request with no outside signer is covered by a counterparties grant | restored byte-exact |
| M6 | KILLED | test_counterparties_grant_requires_all_outside_signers_listed_and_at_least_one, test_doc_types_grant_covers_only_listed_type_and_null_is_never_covered | matching_grant skips the coverage check (the decision accepts out of scope) | restored byte-exact |
| M7 | KILLED | test_scope_recheck_uses_the_request_as_it_is_at_the_decision | the decision reuses the request facts read earlier instead of reading them fresh | restored byte-exact |
| M8 | KILLED | test_offers_invites_and_panel_follow_scope | the Sign-for offer ignores scope | restored byte-exact |
| M9 | KILLED | test_offers_invites_and_panel_follow_scope | invitations go to delegates whose grant does not cover the request | restored byte-exact |
| M10 | KILLED | test_renew_keeps_scope_and_never_widens | a renewal drops the scope lists | restored byte-exact |
| M11 | KILLED | test_candidates_is_read_only_no_write_queries_and_no_lazy_revoke | the lookup uses the writing validity check (lazy revoke) | restored byte-exact |
| M12 | KILLED | test_candidates_is_read_only_no_write_queries_and_no_lazy_revoke | the lookup lists grants whose bindings changed | restored byte-exact |
| M13 | KILLED | test_candidates_lists_covering_delegates_only | the lookup lists delegates whose grant does not cover the request | restored byte-exact |
| M14 | KILLED | test_candidates_lists_covering_delegates_only | the lookup lists expired grants (both independent expiry guards removed: the liveness check and the query filter) | restored byte-exact |
| M15 | KILLED | test_create_validates_scope_lists[body10], test_create_validates_scope_lists[body11], test_create_validates_scope_lists[body4], test_create_validates_scope_lists[body9] | a grant of one kind may carry the other kind's list | restored byte-exact |
| M16 | KILLED | test_create_stores_doc_type_and_revalidates_designations | Send does not revalidate the sender's designation | restored byte-exact |
| M17 | KILLED | test_legacy_request_sets_doc_type_once_and_refuses_changes | a replay can change the request's document type | restored byte-exact |
| M18 | KILLED | test_doc_types_grant_covers_only_listed_type_and_null_is_never_covered, test_scope_recheck_uses_the_request_as_it_is_at_the_decision | the denial for an out-of-scope request is not distinct | restored byte-exact |
| M19 | KILLED | test_candidates_picks_codes_and_reasons, test_check_designations_uses_the_same_coverage | the sender's pick reports out-of-scope as no grant | restored byte-exact |
| M20 | KILLED | test_check_designations_uses_the_same_coverage | a designation may name someone who is not a signer on the request | restored byte-exact |
| M21 | KILLED | test_doc_types_grant_covers_only_listed_type_and_null_is_never_covered | the panel does not say the grant does not cover this request | restored byte-exact |
| M23 | KILLED | test_board_colleagues_and_ccs_are_not_outside_signers | board colleagues count as outside signers | restored byte-exact |
| M24 | KILLED | test_board_colleagues_and_ccs_are_not_outside_signers | CC recipients count as outside signers | restored byte-exact |
| M25 | KILLED | test_create_stores_doc_type_and_revalidates_designations | doc_type or a designation is accepted without a board request | restored byte-exact |
| M26 | KILLED | test_command_stores_doc_type_and_replays_only_identical_inputs | doc_type is not part of the real request digest (a replay with another type is accepted) | restored byte-exact |
| M28 | KILLED | test_delegate_and_agent_cannot_create_or_change_a_grant | the grant route accepts the agent's service session (the view's own human check AND the registry's human-only flag both removed; each alone is shadowed by the other layer) | restored byte-exact |
| M29 | KILLED | test_one_off_grant_covers_only_its_own_slot_in_offers_and_invitations | a one-off grant covers every slot, not only its own (offers and invitations) | restored byte-exact |
| M5a | KILLED | test_damaged_scope_reaches_no_consumer[scope11], test_damaged_scope_reaches_no_consumer[scope12], test_damaged_scope_reaches_no_consumer[scope13], test_damaged_scope_reaches_no_consumer[scope14] … | a stored scope without the right version still grants | restored byte-exact |
| M5b | KILLED | test_damaged_scope_reaches_no_consumer[scope9], test_malformed_scope_covers_nothing[scope10] | a stored scope carrying both lists still grants | restored byte-exact |
| M5c | KILLED | test_damaged_scope_reaches_no_consumer[scope6], test_malformed_scope_covers_nothing[scope7] | a stored document-type list with an unknown type still grants | restored byte-exact |
| M5d | KILLED | test_malformed_counterparty_scope_covers_nothing[scope0] | a stored counterparty list with an invalid or non-canonical entry still grants | restored byte-exact |
| M5e | KILLED | test_malformed_counterparty_scope_covers_nothing[scope2], test_malformed_scope_covers_nothing[scope11] | a stored list with repeated entries still grants | restored byte-exact |
| M5f | KILLED | test_damaged_scope_reaches_no_consumer[scope12], test_damaged_scope_reaches_no_consumer[scope13], test_malformed_scope_covers_nothing[scope13], test_malformed_scope_covers_nothing[scope14] | JSON true or 1.0 is accepted as the stored version (Python 1 == True) | restored byte-exact |
| M31 | KILLED | test_candidates_lists_covering_delegates_only | the lookup lists a revoked grant (the liveness check and the query filter both removed) | restored byte-exact |
| M32 | KILLED | test_candidates_accepts_service_via_but_not_jwt_or_api_key_or_foreign_board_or_unknown_login | the lookup accepts an API key (a caller with no signed board context) | restored byte-exact |
| M33 | KILLED | test_delegate_and_agent_cannot_create_or_change_a_grant | the grant request body may name the principal | restored byte-exact |
| M34 | KILLED | test_a_lost_response_then_a_revocation_still_replays_the_created_request | an identical replay is re-admitted against the current grants (a lost response plus a revocation turns a created request into a refusal) | restored byte-exact |
| M35 | KILLED | test_candidates_checks_each_named_delegate_for_the_saved_picks | the lookup ignores the draft's other saved picks | restored byte-exact |
| M36 | KILLED | test_command_stores_doc_type_and_replays_only_identical_inputs | designated delegates are not part of the real request digest | restored byte-exact |
| M28a | SURVIVED |  | (single layer) only the view's own human check removed; the registry gate still refuses: an equivalent mutant, expected to survive | restored byte-exact |
| M7-pg | KILLED | test_scope_swap_on_a_second_connection_between_precheck_and_locks_is_denied | (PostgreSQL, two real connections) the decision reuses the request facts read earlier instead of reading them fresh | restored byte-exact |
| M6-pg | KILLED | test_revoke_and_narrower_replacement_between_precheck_and_locks_pins_nothing_stale, test_scope_swap_on_a_second_connection_between_precheck_and_locks_is_denied | (PostgreSQL) matching_grant skips the coverage check (the decision accepts out of scope) | restored byte-exact |

**40 killed of 41 rows.** The one survivor, M28a, is deliberate: removing only the grant view's own human check is masked by the registry's human-only gate (two independent layers), so M28 removes both and is killed.

History (r0, before the first Gate 3 round): M14, M28 and M29 first survived; M14 (redundant expiry guards) and M28 (two-layer masking) were changed to remove both guards, and M29 exposed a missing test (`test_one_off_grant_covers_only_its_own_slot_in_offers_and_invitations`). After Gate 3 r1: M5 was split into M5a-e for the stricter stored-scope validation; M31 (revoked grant in the lookup), M32 (API key admission to the lookup), M33 (the body naming the principal), M34 (replay re-admission), M35 (saved picks) and M36 (designations in the real digest) were added; M26 now runs against the real `command()`.
After Gate 3 r2: the stored version must be the integer 1 (JSON `true` and `1.0` are damage); M5a re-pointed and M5f added, both killed.
