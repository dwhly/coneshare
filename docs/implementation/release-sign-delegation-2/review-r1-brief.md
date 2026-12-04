You are reviewing a release branch of a Django service ("Send", the Coneshare fork that manages e-signature workflows
with a Documenso fork called "Sign"). An assistant (the "delegate") may sign for an executive (the "principal") who
authorised them; Send also verifies Sign's sealed PDFs and RFC 3161 timestamps before filing or mailing anything.
Fictional data only. Do not use web search; everything is in local files. Review by reading the code, tests and the
recorded runs; you may run read-only git commands. Do not write files.

Repository (your cwd): the Send worktree, branch release/sign-delegation-2. Review exactly the range
93a5226b..69c4ebfd (5 commits). Full diff without the binary fixtures: /root/.hermes/cache/scratch/dg2-review-r1.diff
Evidence directory: /root/worktrees/send-release-dg/docs/implementation/release-sign-delegation-2/evidence (red runs on the base, refusal reasons, the
end-to-end run). Design of record for delegated signing (read as needed):
/root/worktrees/fd-edd-delegation/docs/edd/EDD-sign-delegated-signing.md and EDD-sign-delegated-signing-amend-1.md.

What changed (each was written test-first; red evidence on 93a5226b is in the evidence dir):
1. Seal checks (backend/dealroom_sign/timestamps.py, storage.py). With a TSA configured, Sign seals the PDF and then
   appends: a /DSS revision, one /DocTimeStamp, and another /DSS revision (PAdES B-LTA). Both of Send's checks refused
   that (storage.verify_seal runs pdfsig, which cannot validate a DocTimeStamp; timestamps.verify_seal required the seal
   to cover the whole file). The owner's decision: accept a correctly formed document timestamp that covers the whole
   sealed revision, verifies against the PINNED roots and has the correct imprint; weaken nothing else; any other byte
   change after the seal must still fail. New `timestamps.sealed_revision` encodes the accepted layout; storage keeps its
   old pdfsig path first and only falls back to the layout check + pdfsig on the sealed revision alone. The fixtures are
   real Sign output (tests/fixtures/sign_seal). `evidence/refusal-reasons.txt` shows which rule refuses each tampered case.
   Known residual we ask you to judge: bytes inside the uncovered final /DSS revision (VRI dictionary keys, /TU strings,
   comments inside those objects) are not covered by any signature; the tail check restricts that revision to the
   catalog's /DSS change, one DSS dictionary referencing only already-covered objects, and its xref stream, with exact
   object offsets and nothing after %%EOF.
2. Settings (dealroom_sign/config.py, backend/settings.py): SIGN_DELEGATION_CERTIFICATE (JSON) and SIGN_IMAGE_DIGEST
   from the environment, strictly parsed; malformed refuses to start; absent = not provisioned.
3. Gunicorn access-log format (docker.dist/runtime/gunicorn.conf.py) cherry-picked from another branch: no request line,
   path, query or referrer (capability URLs are bearers). The image build copies this file over the runtime config.
4. Bug: a second recipient's personal link opened in a browser that held another recipient's session answered 500 on
   /s/session/consent. Reproduced on PostgreSQL (test_second_recipient_session_pg.py): `new_session` locked SignerAccess
   then Workflow (select_related + select_for_update), reconciliation locks Workflow then each SignerAccess; deadlock
   detected, recipient request aborted. Fix (counterparty.py): Workflow first (NO KEY UPDATE) in new_session, consent,
   verify_code, consume_handoff and revoke.
5. The pinned-image end-to-end test (tests/test_pinned_image_e2e.py) and its throwaway compose harness (docs/.../e2e).
   It ran against the real live Sign image f81e3066 in a throwaway project: every step passed (grant, sign-for, seal with
   DocTimeStamp accepted by both checks, both artifacts' timestamps independently verified, the mark on the sealed page,
   a stalled dispatch fenced, revoke, refusal, Void with native cancel) EXCEPT the final assertion: that Sign image's
   certificate has no delegation line (the Sign commits that add it, sign-delegation-d3 d32e5b4e7, are not in the live
   image). The test therefore fails on that image, by design, and delegation will NOT be provisioned for it.
   evidence/e2e-candidate-pinned-sign-f81e3066.json and .txt.

Suites (on a frozen tree at 69c4ebfd): see /root/worktrees/send-release-dg/docs/implementation/release-sign-delegation-2/evidence/suites-69c4ebfd.txt if
present; otherwise judge from the code and the targeted runs.

Questions (give concrete counterexamples with exact inputs where you find a problem):
(a) Can any byte change after the seal that alters what the document shows, its form fields, annotations or signatures,
    or a document timestamp that is untrusted, has the wrong imprint, or does not cover the whole sealed revision, pass
    storage.verify_seal or timestamps.verify_seal? Is the no-DocTimeStamp path exactly as before?
(b) Is the uncovered-tail residual acceptable for this threat model (Send fetches the PDF from its own Sign over an
    internal network and stores its SHA-256)? If not, what minimal stricter rule would still accept Sign's real output?
(c) Does the lock-order fix remove the deadlock without introducing a new lock-order cycle (consider revoke, Void,
    reconcile, the sign-for decision and dispatcher, verify_code, consume_handoff, guard_principal_write)?
(d) Do the settings parse and `provisioned()` fail closed?
(e) Does the e2e test prove what its docstring claims? Is failing on the missing Sign certificate line the right call?
(f) Anything else that blocks deploying this Send image live with the TSA on (delegation staying off)?

Reply with your findings ordered by severity (BLOCKER / MAJOR / MINOR), each with file:line, then one final line:
VERDICT: APPROVED | APPROVED-WITH-SHOULD-ADDRESS | FIX-FIRST
