# G2 relay acceptance: one real test email (2026-12-04)

Relay code: deploy/sign-relay/relay.py at b971a8df (reviewed APPROVED at e43567cd; later commits are docs only). Run from a scratch copy on h-af
(/root/relay-accept-test), 127.0.0.1 only, mode file `pilot` = [dwhaley@amforge.com], `--max-per-day 1`, `--live`. Not installed; the live switch untouched.
A dry run through the same relay (validation only, no Gmail call) returned 202 `dry_run` first. Then exactly one live send:

- From: "Dan Whaley via AmForge Sign" <dwhaley@amforge.com>   To: dwhaley@amforge.com (only)   Subject: AmForge Sign relay acceptance test (no action needed)
- Relay reply: 200 {"gmail_id": "1a23fc91abc2349f"}; relay state `sent`, sent_at 2026-12-04T06:41:14Z.
- Gmail replaced the Message-ID we supplied (<relaytest-...@amforge.com>) with its own; the relay recorded it (rfc_id) for bounce matching, as designed.
- Read back read-only through the h-af DWD (GET only; format=metadata/full): ONE message, labels SENT + INBOX (Gmail does not make a second copy for a self-addressed send).
  Headers present: Received (gmailapi.google.com, HTTPREST), From, To, Subject, Date, Message-Id, MIME-Version, Content-Type; multipart/alternative text/plain + text/html.
  **No Authentication-Results, Received-SPF, DKIM-Signature or ARC headers exist: a same-mailbox API send is not evaluated by SPF/DKIM/DMARC.**
  So there is no received SPF/DKIM/DMARC verdict to record. Getting one needs a message to an external mailbox, which this approval (one email, to dwhaley@amforge.com only) did not allow.
- DNS posture (informational, not a received result): SPF `v=spf1 include:_spf.google.com include:_spf.mx.cloudflare.net ~all`; DMARC `p=quarantine; rua=...; fo=1`;
  MX smtp.google.com; no TXT at selector `google._domainkey` (the Workspace DKIM selector in use was not determined).
