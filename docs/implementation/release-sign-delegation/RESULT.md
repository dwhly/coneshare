# Send release candidate: placement D1 + delivery status + delegated signing D1-D5

Status: **deployed to the LIVE Dealroom stack (`fleet-dealroom-proto` on h-do1) on 2026-12-02, owner go 2026-11-30; see "Live deploy" at the end.** The preview stays on its own S2 lineage (not a target).

## Branch
- `release/sign-delegation` (`dwhly/coneshare`) from `agent/sign-delegation-d5` @ `cc8eec62`, then merged `agent/sign-autoplace` @ `97812b43` (clean) and `agent/sign-delivery-status` @ `94f00bd5` (one conflict in `dealroom_sign/requests.py`, resolved by keeping both sides: `people()` carries `send_status` and `signed_by`; `activity()` carries `sha256` and `is_resend`). Merge commit `e86971f0` (the code head; this RESULT is a later docs-only commit).
- Placement: no placement source file (`placement.py`, `placement_worker.py`, `simple_placement.py`, `simple_placement_worker.py`) differs from `8b8303ff`. Only `tests/test_placement_resources_r3.py` and docs changed. No STOP.

## Tests (at `e86971f0`)
- Every non-placement file plus `test_placement_resources_r3.py` through `c2a-r33/run_tests.py` (SQLite, Redis 127.0.0.1:16379): **1010 passed, 34 skipped (the PostgreSQL files), 0 failed** (counts of progress characters; `-q` prints no summary).
- PostgreSQL on `d3-test-pg` (D3/D4/D5 PG files plus the delegation SQLite files, 9 files): **370 passed, 0 failed**.

## Held: the preview runs a different lineage
The preview Send image `fleet-dealroom/send-web:preview-boardroom-s2-cf0aa21e` (`f5558114fb1d`) is built from `agent/board-room-s2` @ `cf0aa21e`, which is **not** in this branch (nor is the branch in it). The preview database has `dealroom.0005_boardroom`, `dealroom.0006_roomcommandreceipt` and `dealroom_sign.0004_boardstaffbinding_room_capabilities` applied; this release has `dealroom_sign.0004_signing_grants` instead and no board-room code. Deploying it to the preview would remove the Board-room routes the existing preview Board walk uses, and a combined branch needs a real merge (probe: conflicts in `dealroom/operations.json` and `dealroom_sign/urls.py`, plus two `0004` leaves in `dealroom_sign`). That is a product decision, not a conflict to resolve silently, so the preview was **not changed**.

Also needed for the preview, not yet done: poll and worker are on the internal-only network and have no egress for the TSA (the Compose file says "workers remain private-only"; `preflight-preview-boardroom.py` refuses env/network changes), so the TSA step needs the publish network on `send-poll`/`send-worker` or an egress proxy, and a preflight allowlist change.

## Done without touching the running stack
- Backup of the preview send-db: `/root/backups/preview-send-db-20261202T080318Z.sql` (mode 600, 668,749 bytes).
- Image built from `e86971f0`: `fleet-dealroom/send-web:release-sign-delegation-e86971f0` = `sha256:b218b81ab6a1...` (Dockerfile: the S2 runtime base `1bf4d0a7`, old python tree removed, `pip install -r requirements.txt` for pyHanko, backend copied; recipe in the agent's scratch, reproduce from the lines below).
- Migration rehearsal on a **copy** of the preview DB (database `rehearsal_rel` inside the preview send-db container, restored from the backup above; the live preview database was not read-write touched): `d3_schema_preflight` -> "fresh install, 0005 will apply"; `migrate` applied `dealroom_sign.0004_signing_grants`, `0005_delegated_signing`, `0006_artifact_timestamps`, `0007_scoped_grants`, all OK. (`DROP DATABASE rehearsal_rel` is still to do.)

## Not run (waiting on the decision above)
TSA reachability from send-web, TSA/placement env, preview deploy, and the end-to-end check (grant, delegated sign-for, timestamp on sealed PDF and certificate, revoke/refusal, Void, simple placement, `send_status`). TSA reachable: **not tested**.

## Rollback (when deployed)
- Image: re-pin the Send anchor in `compose.preview-boardroom.yml` back to `sha256:f5558114fb1d57cceb0e347083aef56e381bd57ab88a909d27f8b2aba41cabe8` (`fleet-dealroom/send-web:preview-boardroom-s2-cf0aa21e`) and recreate send-web/poll/worker (project `fleet-dealroom-preview-boardroom` only).
- DB: stop send-web/poll/worker, then `docker exec fleet-dealroom-preview-boardroom-send-db-1 psql -U glue -d postgres -c 'DROP DATABASE glue' -c 'CREATE DATABASE glue'` and `docker exec -i ... psql -U glue -d glue < /root/backups/preview-send-db-20261202T080318Z.sql`, then start the old image.

## Steps for live (after preview passes)
1. Back up the live send-db. 2. Build the image from the pushed release SHA. 3. Compose `migrate-send` command: `gosu coneshare python manage.py d3_schema_preflight && exec gosu coneshare python manage.py migrate --noinput` (D3 RESULT). 4. TSA env on send-web/poll/worker (`SIGN_TSA_URL`, `SIGN_TSA_ROOTS` with a mounted PEM bundle, egress to the TSA host for all three) and `NEXT_PRIVATE_SIGNING_TIMESTAMP_AUTHORITY` on Sign (D4 RESULT). 5. `PLACEMENT_SIMPLE_ENABLED=1`, model step off. 6. Regenerate `operations.json`/`tool_map.json` if the registry changed.

## Live deploy (2026-12-02, h-do1, project `fleet-dealroom-proto`)
Owner go: "go for all" (2026-11-30). The preview is a different lineage and was not a target.

### Before
- Compose: `/root/worktrees/fd-c1b/deploy/do1/compose.proto.yml` + `/root/work/sign-product/tenant/amforge/compose.tenant.yml` (room: `+ /root/work/room-proto/compose.room-proto.yml`).
- send-web / send-poll / send-worker: `fleet-dealroom/send-web:proto-c1b-6c42f99b` = `sha256:2489bf4b20b184e62cdd462787b74f000c1d9809531584933419fc8836bd7f2e` (also tagged `fleet-dealroom/send-web:rollback-pre-sign-delegation`).
- send-mcp: `fleet-dealroom/send-mcp:current` = `sha256:2626b1e85899ed5a4d0cbbc8874cebf52e2222ce7d7824b010bacfdad3d44664`.
- send-web-room: `fleet-dealroom/send-web:proto-c1b-8b64db61` = `sha256:3f26416fa9cf09187c1367da137c1a62d1500aa10e0704ea9f33826a74445434`.
- Migrations: `dealroom` 0001-0004, `dealroom_sign` 0001-0003.

### Backup and rehearsal
- `pg_dump -U glue -d glue` of the live send-db (umask 077): `/root/backups/live-send-db-20261202T083818Z.sql`, mode 600, 4,989,620 bytes, 79 `COPY` blocks, sha256 `dbf5a28cd1d286baa101b69cb74dea19df2142f07ca2da9edb8f806d438c5072`.
- Restored into `rehearsal_live` on the same server with `ON_ERROR_STOP=1`: 0 errors; 87 migration rows, 41 requests and 82 workflows, the same as live.
- New image on an isolated `docker run --network fleet-dealroom-proto_private`, `DATABASE_URL` pointing at `rehearsal_live`, Redis pointed at a dead address: `d3_schema_preflight` printed "fresh install, 0005 will apply", then `migrate` applied `dealroom_sign.0004_signing_grants`, `0005_delegated_signing`, `0006_artifact_timestamps` and `0007_scoped_grants`, all OK. A second preflight-then-migrate run was a clean no-op. `rehearsal_live` was dropped.

### What changed
- `compose.proto.yml` (backup `compose.proto.yml.bak-pre-sign-delegation`): the default `x-send` image is now `fleet-dealroom/send-web:release-sign-delegation-e86971f0`. The `send-migrate` command is now `sh -ec 'python manage.py d3_schema_preflight && exec python manage.py migrate --noinput'`; the entrypoint runs it under `gosu coneshare`.
- `proto/send.env` (backup `proto/send.env.bak-pre-sign-delegation`, 0600): `PLACEMENT_SIMPLE_ENABLED=1` was added. The model step stays off (`PLACE_MODEL`/`OPENROUTER_API_KEY` unset), and `SIGN_TSA_URL` is NOT set (owner rule Q9). The compose env-key diff against the running containers showed that one key added and nothing removed.
- Deploy env: `SEND_SOURCE_URL=https://github.com/dwhly/coneshare/tree/e86971f0`. Sign is unchanged (`SIGN_IMAGE=fleet-dealroom/sign:proto-c1b-3a6672dda`, `SIGN_SOURCE_URL=…/documenso/tree/3a6672dda`).
- Sequence (T0 08:44:39Z): stop send-poll and send-worker, then `compose run --rm --no-deps send-migrate` (preflight: "fresh install, 0005 will apply"; 0004-0007 OK), then `up -d --no-deps --force-recreate send-web send-poll send-worker` (08:45:04Z).
- `operations.json`, `tool_map.json` and `mcp-server/coneshare_mcp/dealroom_tools.json` are committed in the release tree, so there was nothing to regenerate.
- **Not changed, on purpose:** sign, sign-db, mailpit, send-db, send-redis, SMTP.
  - **send-mcp** runs its own image (`python -m coneshare_mcp.server`), not send-web. Pinning send-web there would break it, so it stays on `send-mcp:current` (`fa090b5`). Its tool registry predates the release, so the new delegation tools aren't on MCP yet. Follow-up: rebuild send-mcp from the release `mcp-server/`.
  - **send-web-room** runs the room prototype (`8b64db61`, room r1-r5), which is NOT in this release's lineage. Pinning the release image there would remove the room prototype, so it stays as is. It served 0 requests in the 72 h before the deploy. Risk: its old code doesn't know the new NOT NULL columns (`SignatureRequest.delegation_revision`, `BoardStaffBinding.authority_epoch`, `CounterpartyEffect.delivery`, `ExecutedArtifact.tsa_serial`), so a room-container write that creates those rows can fail. Sealing and mail run in send-poll/send-worker, which are on the new image. Follow-up: rebase the room prototype onto the release.

### After
- send-web / send-poll / send-worker: `fleet-dealroom/send-web:release-sign-delegation-e86971f0` = `sha256:b218b81ab6a1a0bb14d1ce558028e43ca40cd16c00decd11bb26e609e0cd2cf6`, 0 restarts. send-mcp and send-web-room are unchanged (digests above).
- `showmigrations`: `dealroom_sign` 0001-0007 [X] and `dealroom` 0001-0004 [X].

### Verify (all PASS)
- Containers: all 10 running, 0 restarts. From 08:45:00Z to 08:49:35Z (over 4 min) there are 0 `traceback|exception|error|critical` lines in send-web, send-poll, send-worker, send-mcp, send-web-room, sign and send-db.
- Local HTTP: `:8990/signing/` 200, `:8991/signin` 200, `:8996/` 302 (room), `:8994/` 403 (keyless recipient front door, by design).
- Live board (h-af `127.0.0.1:8794`, service token + pilot actor, read-only GETs): `/healthz` 200, `/api/views/sign/sign/overview` 200, `/api/views/sign/sign/requests` 200 (2 items), `/api/views/sign/signatures` 200, and request detail 200. These match the pre-deploy baseline.
- Board draft `1d34be30-342b-4c00-b808-5755a8771dc0` (sent) maps to workflow `d23e602d-edab-477d-a863-809c6ec9835f`, which is Send request `88053ddd-3247-4d1b-8015-a4dd42ba5075`. It still reads `awaiting_signature` / `NOT_SIGNED` / `NOT_OPENED`. `send_status` was `null` before; it is now `NOT_SENT`, both in the board list and detail and in `Workflow.signer_projection.sendStatus` after the first poll (08:46:10Z).
- Delegation is dormant: `sign_for.provisioned()` is False and `SIGN_TSA_URL` is unset in send-web, send-poll and send-worker, so every slot reads `not_delegable` (Q9).
- Simple placement, offline, inside the new send-web container: `placement.place` was run on the D1 fictional cases (`dealroom_sign/tests/placement_d1_cases.py`, signer "Avery Example"; real worker path; the model client is a Mock that must not be called).
  - `closing-False-1-False`, `closing-False-1-True`, `closing-True-1-False` and `closing-True-2-False` are all `placed`, `simple-v1`, `c2a.33`, with native boxes exactly as expected and the model not called.
  - The negatives `wrong-closing-name` and `second-closing` hold (`bare`/`no_identity`).
- No email was sent; nothing was written through the board.

### Rollback (not needed; ready)
```
cd /root/worktrees/fd-c1b/deploy/do1
docker stop fleet-dealroom-proto-send-web-1 fleet-dealroom-proto-send-poll-1 fleet-dealroom-proto-send-worker-1
docker exec fleet-dealroom-proto-send-db-1 psql -U glue -d postgres -c 'DROP DATABASE glue WITH (FORCE)' -c 'CREATE DATABASE glue'
docker exec -i fleet-dealroom-proto-send-db-1 psql -q -v ON_ERROR_STOP=1 -U glue -d glue < /root/backups/live-send-db-20261202T083818Z.sql
cp -p compose.proto.yml.bak-pre-sign-delegation compose.proto.yml; cp -p proto/send.env.bak-pre-sign-delegation proto/send.env
SEND_WEB_IMAGE=fleet-dealroom/send-web:rollback-pre-sign-delegation SEND_SOURCE_URL=https://github.com/dwhly/coneshare/tree/6c42f99b \
SIGN_IMAGE=fleet-dealroom/sign:proto-c1b-3a6672dda SIGN_SOURCE_URL=https://github.com/dwhly/documenso/tree/3a6672dda \
docker compose -p fleet-dealroom-proto -f compose.proto.yml -f /root/work/sign-product/tenant/amforge/compose.tenant.yml up -d --no-deps --force-recreate send-web send-poll send-worker
```
The DB restore is required: the old code can't insert into the new NOT NULL columns. Rows written after 08:38:18Z would be lost, so diff `dealroom_sign_*` counts against the dump before restoring.

### Left open
- `DROP DATABASE rehearsal_rel` on the preview send-db (`fleet-dealroom-preview-boardroom-send-db-1`) did NOT run: the approval gate blocked it (no approval channel). Run it from an interactive turn: `docker exec fleet-dealroom-preview-boardroom-send-db-1 psql -U glue -d postgres -c 'DROP DATABASE rehearsal_rel'`.
- The `fd-c1b` deploy edits (`compose.proto.yml`) are not committed in the fleet-dealroom repo (branch `agent/c1b-deploy`).
- TSA on live (egress for send-poll/send-worker, `SIGN_TSA_URL`/`SIGN_TSA_ROOTS`, Sign `NEXT_PRIVATE_SIGNING_TIMESTAMP_AUTHORITY`) plus delegation provisioning (`SIGN_DELEGATION_CERTIFICATE.tested_image_digest`, `SIGN_IMAGE_DIGEST`) come next and need owner review.
- Rebuild send-mcp and rebase the room prototype (see above).
