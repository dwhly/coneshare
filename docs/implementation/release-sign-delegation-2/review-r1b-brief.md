Code review request (release branch). This is an ordinary product review of a Django service called "Send" that
manages e-signature workflows together with a Documenso-based service called "Sign". An executive's assistant may sign
on the executive's behalf when the executive has authorised it; Send also checks that Sign's finished PDFs carry a valid
seal and a trusted RFC 3161 timestamp before it files or mails them. All data is fictional.

Please review by reading the code, the tests and the recorded runs. Do not use web search; everything is in local
files. Do not write files, and do not build your own network or PDF experiments; you may use read-only git commands.

Code: your current directory is a checkout of the branch at commit 69c4ebfd. Review the range 93a5226b..69c4ebfd.
The full text diff (binary fixtures omitted) is /root/.hermes/cache/scratch/dg2-review-r1.diff.
Recorded runs and notes: /root/worktrees/send-release-dg/docs/implementation/release-sign-delegation-2/evidence
Design documents: /root/worktrees/fd-edd-delegation/docs/edd/EDD-sign-delegated-signing.md and
EDD-sign-delegated-signing-amend-1.md

Changes in the range (each written test-first; the failing runs on the base commit are in the evidence folder):
1. Seal checks (backend/dealroom_sign/timestamps.py and storage.py). When Sign is configured with a timestamp
   authority it writes: the seal, then a /DSS validation-data revision, then one /DocTimeStamp, then another /DSS
   revision (PAdES B-LTA). Send's two checks used to hold every such document. The product owner's rule: accept a
   correctly formed document timestamp that covers the whole sealed revision, validates against the configured
   (pinned) root certificates, and has the correct message imprint; keep every other rule; any other byte change after
   the seal must still be refused. `timestamps.sealed_revision` describes the accepted layout. `storage.verify_seal`
   keeps its previous pdfsig rule first and only falls back to the layout check followed by pdfsig on the sealed
   revision alone. The test fixtures are real Sign output (fictional envelopes). evidence/refusal-reasons.txt lists,
   for each modified-file test case, which rule refuses it.
   Open point for your judgement: the final /DSS revision after the document timestamp is not covered by any signature
   (that is inherent to the B-LTA layout). The tail rule limits it to the catalog's /DSS change, one DSS dictionary that
   only references objects already covered, and its cross-reference stream, at exact offsets, with nothing after the
   last %%EOF. Text inside that DSS dictionary (VRI keys, /TU dates) is therefore not covered.
2. Settings (dealroom_sign/config.py, backend/settings.py): SIGN_DELEGATION_CERTIFICATE (JSON object) and
   SIGN_IMAGE_DIGEST read from the environment and strictly validated; invalid values stop start-up; absent means the
   feature stays off.
3. Access log (docker.dist/runtime/gunicorn.conf.py): the format records method, status, size and time only, never the
   request path, query or referrer, because recipient links carry personal codes. Taken from another branch.
4. Fix for a live report: a second signer's personal link, opened in a browser that already held the first signer's
   session, returned HTTP 500 on /s/session/consent. A PostgreSQL test reproduces it as a lock-order deadlock: the
   session rotation (`new_session`) locked the signer row before the workflow row, while reconciliation locks the
   workflow row first and then each signer row. The fix takes the workflow row first (NO KEY UPDATE) in new_session,
   consent, verify_code, consume_handoff and revoke (counterparty.py).
5. End-to-end test tests/test_pinned_image_e2e.py with its throwaway compose project (docs/.../e2e). It ran against the
   real Sign image f81e3066 that is live today. Every step passed: authorisation granted, signature on the executive's
   behalf, Sign's seal with the document timestamp accepted by both checks, both files' timestamps checked
   independently, the on-behalf note visible on the signed page, a stalled job correctly parked, authorisation
   withdrawn, a later attempt refused, the request voided and cancelled in Sign. Only the last check fails: that Sign
   image's signing certificate does not print the on-behalf line (the Sign change that adds it is on another branch and
   not in the live image). So the feature will stay switched off for that image.
   evidence/e2e-release-69c4ebfd-pinned-sign-f81e3066.json and .txt are the run on the release image.

Please answer, with file:line references:
(a) Is there any modification after the seal that changes page content, form fields, annotations or signatures, or a
    document timestamp from an unconfigured root, with a wrong imprint, or not covering the whole sealed revision, that
    either check would accept? Is the behaviour for documents without a document timestamp unchanged?
(b) Is the open point in 1 acceptable for this setting (Send downloads the PDF from its own Sign service on an internal
    network and records its SHA-256)? If not, what is the smallest stricter rule that still accepts Sign's real output?
(c) Does the lock-order change remove the deadlock without creating a new ordering conflict with Void, reconciliation,
    the on-behalf decision and its worker, verify_code, consume_handoff or guard_principal_write?
(d) Do the settings and `provisioned()` stay off when anything is missing or malformed?
(e) Does the end-to-end test check what its docstring says, and is failing on the missing Sign line the right outcome?
(f) Anything else that should stop this image from going live with the timestamp authority on (the on-behalf feature
    staying off)?

List findings by severity (BLOCKER / MAJOR / MINOR) with file:line, then end with exactly one line:
VERDICT: APPROVED | APPROVED-WITH-SHOULD-ADDRESS | FIX-FIRST
