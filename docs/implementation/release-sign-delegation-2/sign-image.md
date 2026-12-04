# RESULT: Sign image with the delegation certificate line

**Branch:** `release/sign-delegation` @ `d32e5b4e723a0f41fb8b5c0fc50783fe185266f5` = live base `3a6672dda` + exactly `4a21bcba2`, `4c53b38e9`, `d32e5b4e7`.
Remote: `dwhly/documenso` rejects `release/sign-delegation` (a branch named `release` exists: "directory file conflict"), so it was pushed as **`release-sign-delegation`**; `git ls-remote origin refs/heads/release-sign-delegation` -> `d32e5b4e7...`.
Live image base: `fleet-dealroom/sign:proto-c1b-3a6672dda` (`sha256:f81e3066...`, compose label project fleet-dealroom-proto, RESULT-tsa-delegation SIGN_SOURCE_URL .../tree/3a6672dda).

## Fork ceiling (vs `d3b7f7c6`, minus `chief/spike/first-party-directories.txt`)
| | files | lines |
|---|---|---|
| base 3a6672dda | 29 | 782 |
| release head | **29** | **798** |
| ceiling | 30 | 822 |
Delta: 0 new upstream files, +16 upstream lines (`generate-certificate-pdf.ts` +6/-1, `render-certificate.ts` +9).

## Tests
`node --experimental-strip-types --test chief/certificate/*.test.ts`: 7 pass, 0 fail.

## Image
Built as `deploy/do1/build-images.sh` `build_sign` does (npm ci + turbo build in node:24-bookworm, `chief/docker/prepare-context.sh`, `docker build`, `check-image-ee.py` passed, skia-canvas native PDF OK), from the release worktree `/root/worktrees/sign-release-delegation`.
- Tag `fleet-dealroom/sign:release-sign-delegation-d32e5b4e7`
- Digest/ID `sha256:e593a6929fc9efa1b5e35f22cb1cc2474d9571fdba87b4ca23199f2253415936` (local only, not pushed to a registry)
- Build needed `--ulimit nofile` and `sysctl fs.inotify.max_user_instances=512` (was 128, all in use by other host processes; EMFILE in vite watch). That sysctl change is runtime only, not persisted.

## e2e on `fleet-e2e-dg2` (throwaway)
- The parallel worker was idle: last run log 07:20, none running, no recent service logs.
- Only the `sign` service was swapped. **Replaced image: `sha256:f81e3066dde9d52f606bb36974fb24f53bb3d858b8d141c9143623bcc76ef4db` (`fleet-dealroom/sign:proto-c1b-3a6672dda`).** Other services untouched. Restore: `SIGN_IMAGE=fleet-dealroom/sign:proto-c1b-3a6672dda` with the same `docker compose -p fleet-e2e-dg2 up -d --no-deps sign`.
- Env unchanged: `NEXT_PRIVATE_SIGNING_TIMESTAMP_AUTHORITY=http://timestamp.digicert.com`, local p12 transport, same seal cert. Sealing and DocTimeStamp work on the new image (`storage.verify_seal`, `timestamps.verify_seal`, tokens on both artifacts all asserted and passed).
- **New config the line needs:** `FLEET_DELEGATION_TEAM_IDS=<managed Sign team ids>` on the Sign service (the fork emits no line for a team not listed). Without it: no line (run 1). Set for the e2e via an override file outside the project dir (`/root/.hermes/cache/scratch/sb/override.yml`, team 3). **Live compose/sign.env needs it before deploy.**
- The e2e runner was executed with a transient `-e SIGN_IMAGE_DIGEST/SIGN_DELEGATION_CERTIFICATE` for the new digest; `env/send.env` and send-web unchanged (send-web still pins the old digest).
- Result (run `e2e-619c6481`, fictional Dan Example / Becki Example, `*.e2e.test`):
  - Old image earlier (07:19 run, `e2e-78bbc2ac`): Sign certificate delegate_line/grant/hash all False.
  - New image: Sign certificate (`out/e2e-619c6481-sign-certificate.pdf`) now contains `Authentication level: Board sign-in (Tailscale), authorized delegate`, `Signed by Becki Example (<email>) for Dan Example - authorized delegate, grant DG-KRBB2QVY (All requests; granted 2026-12-04 by Dan Example)`, and `Document as sent - SHA-256 a2e684c6...`.
  - The exact string `Signed for Dan Example by Becki Example (authorized)` is the **mark** (sealed PDF page and the Dealroom delegation certificate), present before and after. It is not Sign's own certificate wording.
- **Caveat: the pytest still FAILS** (`test_sign_for_lifecycle_against_pinned_image`, last assertion only). Sign wraps the line by character in a narrow column (`wrap: 'char'`), so `pdftotext -layout` interleaves it with the adjacent Device column ("...Becki Example (becki.619 ... c6481@e2e.test) for Dan Example"); the test's substring check for `Signed by Becki Example (<email>) for Dan Example` and the grant id therefore fails (`hash_line` True, the other two False). `pdftotext` (non-layout/raw) reads it correctly. Every earlier step passed. Fix is either layout in `render-certificate.ts` (give the line the full width, so it is one run) or a less layout-dependent check in Send. Not changed here (would exceed "exactly those commits").
- Logs: `/root/work/fleet-e2e-dg2/out/run-sign-delegation-new-image.log` (no team env), `...-image-2.log`.

## Not done / state left
- No live deploy; `fleet-dealroom-proto` untouched. `fleet-e2e-dg2-sign-1` is left running the new image.
- This RESULT file is uncommitted in `send-release-dg` (kept off the Sign branch so it stays exactly the three commits).
