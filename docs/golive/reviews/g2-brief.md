# Review brief: go-live G2 (real outgoing signer email through AmForge Google Workspace)

You are the cross-family code reviewer (gate: APPROVED / APPROVED-WITH-SHOULD-ADDRESS / CHANGES-REQUIRED). Read-only. Review the diff
`git diff 803a9a92..HEAD` restricted to the G2 files below, plus the owner amendment A1 (EDD at
/root/worktrees/fd-edd-golive/docs/edd/EDD-sign-go-live-outside.md, sections D1 and "Owner amendment A1").

Owner decisions (Dan, 2026-12-02): no Postmark. Signer invitations go out through AmForge Google Workspace using the existing domain-wide
delegation on h-af. Gmail send is deliberately NOT in dwd.py; the send path is a separate allowlisted tool importing only `access_token`/`_audit`.
Dealroom composes; a small reviewed relay sends through the Gmail API as the sender mailbox (default dwhaley@amforge.com, name "AmForge Sign").
Delivery evidence = Gmail message id + bounce detection by polling the mailbox for DSNs. Three modes: off, pilot allowlist, open. Live stays OFF.

G2 files: backend/dealroom_sign/{mail_mode.py, mail_relay.py, counterparty_mail.py (send_effect, is_external, external_hold, poll_delivery, copy_status),
models.py, migrations/0008_*, workflows.py (command: stamp at release), views.py (released_by_human), management/commands/{sign_mail_mode.py, sign_poll.py},
templates/dealroom_sign/emails/mail.{txt,html}, tests/test_golive_g2.py}, backend/backend/settings.py,
deploy/sign-relay/{relay.py, approved.json, test_relay.py}, deploy/do1/{sign-mail-mode, test_sign_mail_mode.py}.
Templates for the relay: /root/worktrees/fd-c1b/tools/smoke-relay/relay.py and /root/worktrees/dealroom-sign-edd/deploy/af-mail/send_draft.py (both previously approved).

Look hard for: any path by which mail reaches a non-allowlisted or non-human-released recipient; a second send path; double-send or lost-send windows
(uncertain outcomes must never auto-retry); stale-epoch / off->open races; the relay accepting anything other than one clean message from the one mailbox;
header/MIME injection; bearer or secret leakage into logs/audit; DSN parsing that could mis-attribute a bounce; the link contract; any weakening of dwd.py's rules.
Run tests if useful: `/root/.hermes/cache/scratch/t.sh dealroom_sign/tests/test_golive_g2.py` (docker) and
`cd deploy/sign-relay && uv run --with pytest python -m pytest -q`, same for deploy/do1. Known baseline: 10 pre-existing failures in test_workflows/test_gate3_routes (no Redis in the test runner) fail identically on 803a9a92.

Output: a verdict line, then numbered findings with severity (BLOCKER / MAJOR / SHOULD-ADDRESS / NIT), file:line, and the fix you want. Be concrete.
