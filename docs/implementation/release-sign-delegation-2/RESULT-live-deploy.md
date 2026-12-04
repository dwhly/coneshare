# Live deploy: Send release-sign-delegation-2 + Sign release-sign-delegation, timestamps ON, delegation ON (2026-12-04)

Host h-do1, project `fleet-dealroom-proto` (compose `compose.proto.yml` + `/root/work/sign-product/tenant/amforge/compose.tenant.yml`).
Owner go: "go for all". Supersedes the TSA blockers in `RESULT-tsa-delegation-20261204.md` (Send's seal checks now accept
Sign's seal + trailing `/DocTimeStamp`; Send reads the delegation record from the environment).

## Step 0: pinned e2e (fleet-e2e-dg2)
- `test_sign_for_lifecycle_against_pinned_image` failed only on Sign's display-only certificate line (amendment A1): Sign
  wraps it by character, and both `pdftotext -layout` and poppler's default (non-layout) order interleave it with the
  Device column (checked on poppler 22.12 in the image and 24.02 on the host: the plain mode splits the email around
  "Device:"). The check now reads `pdftotext -raw` (content-stream order) with all whitespace removed and still
  requires `Signed by <delegate> (<delegate email>) for <principal>` followed on the same line by
  `authorized delegate, grant <id>` (stricter than before: the grant must follow the line, not just appear anywhere).
- Red: the same test with the expected delegate changed to "Becky Example" -> `1 failed` (`delegate_line False, grant_on_line False`).
- Green: full e2e `1 passed` (81 s) on Send `8b9303e2` + Sign `sha256:e593a692...`; timestamps on sealed PDF and
  delegation certificate, fence, revoke refusal and Void all passed.
- coneshare `release/sign-delegation-2` @ `a29ff142` (test + evidence only; the image stays `8b9303e2`).

## Step 1: backups (mode 600)
- send-db: `/root/backups/live-send-db-20261204T093905Z.sql` (5,025,964 bytes, sha256 `9ce462faafb66c27...`, 84 COPY, "dump complete").
- sign-db: `/root/backups/sign-db-20261204T093905Z.sql` (50,377,011 bytes, sha256 `b6164ca2efb41330...`, 54 COPY, "dump complete").
- `fleet-dealroom-backup.service`: generation `20261204T093922Z-71a844`, `last_attempt.result = verified`, off-host copy 169,961,771 bytes.

## Step 2: what changed
| | before | after |
|---|---|---|
| send-web / send-poll / send-worker | `send-web:release-sign-delegation-e86971f0` = `sha256:b218b81ab6a1...` | `send-web:release-sign-delegation-2-8b9303e2` = `sha256:80fbbe738fffd926e96d057eb68977bf5fd7f353d84c3bc649fa8f655ad98256` |
| sign | `sign:proto-c1b-3a6672dda` = `sha256:f81e3066dde9...` | `sign:release-sign-delegation-d32e5b4e7` = `sha256:e593a6929fc9efa1b5e35f22cb1cc2474d9571fdba87b4ca23199f2253415936` |
| send-mcp, send-web-room, dbs, redis, mailpit, egress-proxy | unchanged | unchanged |

Rollback tags: `fleet-dealroom/send-web:rollback-pre-sign-delegation-2` (= b218b81a), `fleet-dealroom/sign:rollback-pre-sign-delegation-2` (= f81e3066).
- `compose.proto.yml` (backup `compose.proto.yml.bak-pre-sign-delegation-2`): x-send default image -> the new Send tag;
  sign default image -> the new Sign tag (was `sign:current`); sign env `NEXT_PRIVATE_SIGNING_TIMESTAMP_AUTHORITY=http://timestamp.digicert.com`
  and `FLEET_DELEGATION_TEAM_IDS='3'` (Sign team 3 = the AmForge team named in `BOARD_SIGN_BOARDS[fleet-preview].team_ids`).
- `proto/send.env` (backup `proto/send.env.bak-pre-sign-delegation-2`, 0600): `SIGN_TSA_URL=http://timestamp.digicert.com`,
  `SIGN_TSA_ROOTS=/run/tsa/roots.pem` (already mounted in web/poll/worker), `SIGN_TSA_TIMEOUT=20`,
  `SIGN_SEAL_SHA256=afdaa882...fe09` (SHA-256 of the DER seal certificate in `secrets/signing.p12`, the file Sign mounts;
  same p12 hash inside the container; matches the earlier RESULT), `SIGN_DELEGATION_CERTIFICATE={include_signing_certificate: true,
  playwright_pdf: false, tested_image_digest: sha256:e593a692...}`, `SIGN_IMAGE_DIGEST=sha256:e593a692...`.
  **Also** `BOARD_SIGN_BOARDS[fleet-preview]` gained `delegation_enabled: true` and `public_url: https://h-af.tailb554cd.ts.net:9794`:
  Send's `sign_for.enabled_board()` reads this key, and the board code (h-af, bc77d70) has no `delegation_enabled` reader,
  so without it delegation would stay off whatever the board config says.
- Deploy env: `SEND_SOURCE_URL=https://github.com/dwhly/coneshare/tree/8b9303e2`, `SIGN_SOURCE_URL=https://github.com/dwhly/documenso/tree/d32e5b4e7` (both 200).
- Env-key diff (`releases/envdiff-sign-delegation-2.py`, names only): web/poll/worker +6 keys (the TSA/seal/delegation ones),
  changed only `BOARD_SIGN_BOARDS`, `FLEET_SOURCE_URL`; sign +2 keys, changed only `FLEET_SOURCE_URL`. `c1b-preflight.py`: PASS.
- Sequence: 09:46:32Z stop send-poll, send-worker; `compose run --rm --no-deps send-migrate`: "d3 preflight: amended schema
  verified", "No migrations to apply" (release-2 adds none; `dealroom_sign` 0001-0007); 09:47:09-21Z
  `up -d --no-deps --force-recreate sign send-web send-poll send-worker`.

## Step 3: verify
- All four new containers running the new image IDs; 0 traceback/exception/error lines (and no Sign level>=40) in send-web,
  send-poll, send-worker, sign, egress-proxy from 09:47:15Z to 09:53Z+ (watched > 3 min); :8990 200, :8991/signin 200, Mailpit 200.
- **send-poll RestartCount 3 is the agent's own fault, not the deploy's:** a diagnostic `docker exec ... manage.py shell`
  into send-poll (mem_limit 192m) pushed the cgroup over its limit and the kernel OOM-killed the poller three times
  (09:48:32/44/55Z). No further kills since; poll then reconciled the acceptance envelope. Run Django shells in send-web only.
- `provisioned()` True, `timestamps.ready()` True, `enabled_board('fleet-preview')` True in send-web and send-worker.
- Live acceptance (`live_acceptance_tsa.py`, fictional `tsa-accept-cea33c7d`, two `@amforge.test` identities, Mailpit only):
  workflow `1abb0264` **done** (not held, `last_error` empty), kinds audit/certificate/sealed_pdf, TSA time 2026-12-04T09:52:50Z
  serial `a0bc5512cc1c540a2461a12f8f13e864`, document timestamp present, `storage.verify_seal` True and
  `timestamps.verify_seal` serial match (with the seal identity pin set) -> **PASS**. Egress relay logged the TSA POSTs (200).
- Real requests: 41 requests / 82 workflows, states {quarantined 14, done 22, awaiting_signature 5}, 0 read errors, and the
  same people/status digest `9a2ebe34cee389b8` before and after. Board draft `1d34be30` -> workflow `d23e602d` -> request
  `88053ddd`: awaiting_signature, SIGNER NOT_SIGNED, **send_status NOT_SENT**, read through the live board API (200) too.
- Delegation gate on live: both open AmForge slots pass the board and provisioning gates; neither is delegable yet for
  slot reasons (one: the name on the request differs from the principal's board name; one: the signer is not a single
  board person). Dan creates his own grants; none were created.
- Sign `BackgroundJob` PENDING 132 = `internal.execute-webhook` rows dating back to 2026-11-14 (pre-existing pattern), not new.

## Step 4: board (h-af)
- The brief's path `/root/.config/hermes-board-current-proto/config.yaml` does not exist; the `hermes-board-current-proto`
  unit runs `--config /root/.config/hermes-board-current/config.yaml` (the live AmForge board, :8794 / https :9794).
  Added `dealroom.delegation_enabled: true` there (backup `config.yaml.bak-pre-sign-delegation-2`). The running board code
  does not read this key (informational); the effective switch is Send's `BOARD_SIGN_BOARDS` above.
- Restarted 09:55:33Z: active, `/healthz` 200 (loopback and tailnet https), 0 traceback/exception/error lines.
- The board's delegation API (`/api/views/sign/sign/delegation/grants`) refuses the service token by design (403 "requires a
  verified human session"), so "enabled" was proven on the Send side (above), not by impersonating a human.

## Rollback (not needed; everything passed)
```
cd /root/worktrees/fd-c1b/deploy/do1
cp -p compose.proto.yml.bak-pre-sign-delegation-2 compose.proto.yml; cp -p proto/send.env.bak-pre-sign-delegation-2 proto/send.env
export SEND_WEB_IMAGE=fleet-dealroom/send-web:rollback-pre-sign-delegation-2 SIGN_IMAGE=fleet-dealroom/sign:rollback-pre-sign-delegation-2 \
  SEND_SOURCE_URL=https://github.com/dwhly/coneshare/tree/e86971f0 SIGN_SOURCE_URL=https://github.com/dwhly/documenso/tree/3a6672dda
F="-p fleet-dealroom-proto -f compose.proto.yml -f /root/work/sign-product/tenant/amforge/compose.tenant.yml"
docker compose $F up -d --no-deps --force-recreate sign send-web send-poll send-worker
ssh root@100.115.171.106 'cp -p /root/.config/hermes-board-current/config.yaml.bak-pre-sign-delegation-2 /root/.config/hermes-board-current/config.yaml && systemctl restart hermes-board-current-proto'
```
No migration ran, so no DB restore is needed (same schema 0001-0007 on both images). If ever wanted: stop send-web/poll/worker,
`DROP DATABASE glue WITH (FORCE)`, recreate, `psql < /root/backups/live-send-db-20261204T093905Z.sql` (sign:
`/root/backups/sign-db-20261204T093905Z.sql`). Grants/delegated signings made after go-live would be lost by a restore.

## Cleanup
- Removed: project `fleet-e2e-dg2` (`down -v`: containers, both networks, `send-data` volume). The run dir
  `/root/work/fleet-e2e-dg2/` (logs, PDFs, its env/secrets) remains on disk.
- **Not removed:** container `fleet-e2e-pg` — `docker rm -f -v fleet-e2e-pg` was blocked by the approval gate (no approval
  channel); not retried. Remove it from an interactive session.
- `fs.inotify.max_user_instances=512` is runtime only (not in /etc/sysctl.*); it reverts to 128 on reboot.
- Mail untouched: Mailpit only, no relay, outgoing-mail switch unchanged.

## Notes for the owner
- `deploy/do1/secrets/signing.p12` (the seal key) is mode 644 on h-do1. Not changed here.
- During discovery the agent's own tool output once showed the `BOARD_SIGN_PROXY_KEY` value from `docker inspect`
  (not sent anywhere else). Rotate it if that matters.
