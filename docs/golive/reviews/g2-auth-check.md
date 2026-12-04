# G2 external authentication check (2026-12-04)
One email through the SAME reviewed relay (deploy/sign-relay/relay.py, sha256 46a6ba9f..., identical to e43567cd/b971a8df; run from the scratch copy /root/relay-accept-test2 on h-af, 127.0.0.1 only, mode file `pilot` = [dwhaley@lagoon.org], `--max-per-day 1`, `--live`; not installed; live switch untouched).
A dry run through the same relay (validation only) returned 202 `dry_run` first. Then exactly one live send:

- From: "Dan Whaley via AmForge Sign" <dwhaley@amforge.com>   To: dwhaley@lagoon.org (Dan's own mailbox, only)   Subject: AmForge Sign test (authentication check)
- Relay reply: 200 {"gmail_id": "1a240063626b341e"}; relay state `sent`, sent_at 2026-12-04T07:47:59Z.

Received at Fastmail (dwhaley@lagoon.org), read read-only with `himalaya message read --preview` (no flag changes): the receiver's own Authentication-Results:

| check | result | detail |
|---|---|---|
| SPF | **pass** | smtp.mailfrom=dwhaley@amforge.com, helo mail-oa1-f52.google.com, client-ip 209.85.160.52; mechanism `include:_spf.google.com` matched |
| DKIM | **pass** | 2048-bit rsa-sha256, header.d=**amforge-com.20260707.gappssmtp.com**, selector 20260707 (Google's per-domain gappssmtp key, not an amforge.com-signed key) |
| DMARC | **pass** | header.from=amforge.com, policy p=quarantine, disposition none |
| iprev | pass | mail-oa1-f52.google.com |

Reading: DMARC passes through SPF alignment (mfrom amforge.com). The DKIM signature is valid but its `d=` is the gappssmtp.com subdomain, so it is NOT DKIM-aligned with amforge.com. If Dan wants DKIM alignment, enable Google Workspace DKIM signing for amforge.com (Admin console -> Gmail -> Authenticate email, generate the `google._domainkey` record); today there is no TXT at `google._domainkey.amforge.com`. ARC: arc=none (expected, first hop).
