# Send release candidate: placement D1 + delivery status + delegated signing D1-D5

Status: **candidate built, tested, migration rehearsed on a copy of the preview database. NOT deployed to the preview: held on a lineage conflict (below).** Live untouched.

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
