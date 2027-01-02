# 0013 File storage: a local S3-compatible object store

Status: accepted (2026-12-21). Amended the same day after review: keys are prefixed by tenant, the API signs URLs only
after a tenant check, and the disk fallback is defined. Amended 2026-12-24 (1.2): server chosen (SeaweedFS), upload cap
set, the API writes uploads without reading them.

## Context
- **What gets stored:** uploads are untrusted. They are stored once, read by the parse driver (ADR 0010) and never
  executed. Parse artefacts, such as page images, are stored too.
- **Scope:** the MVP is local only and uses public datasets. No backend is deployed (ADR 0003).
- **Why a server rather than a folder:** object storage behind an S3 API is a common pattern for files in web systems
  (general knowledge). Running a real S3-compatible server locally exercises presigned URLs and per-service
  credentials before any cloud bucket exists.
- **Licence rule:** ADR 0005 rules out GPL and AGPL dependencies. Candidate servers have mixed licences: SeaweedFS,
  MinIO and Garage are all checked in 1.2. None of these licences was verified for this ADR.

## Options
1. **Do nothing:** store only a path to the user's original file. The file can change or vanish, which breaks
   reproducibility.
2. Local disk or a Docker volume, files named by SHA-256 hash, behind a small interface. The simplest option.
3. Postgres `bytea`. Transactional, but it bloats the database and its backups.
4. **A local S3-compatible server in Compose, behind the same interface.**
5. A cloud bucket free tier (for example Cloudflare R2). Needs an account, credentials and budget rules, with no
   deployed backend yet.

## Decision
Option 4:
- **`BlobStore` interface:** `put`, `get`, `exists` and `presign`. Keys are `{tenant_id}/{sha256}`: identical uploads
  deduplicate within a tenant only, so `exists` reveals nothing across tenants and deleting one tenant's file never
  affects another. A hash mismatch on read flags corruption.
- **Buckets:** `uploads` (immutable) and `artefacts`.
- **Credentials scoped per service:**
  - API: write `uploads`, and read `artefacts` only to sign page-image URLs;
  - parse driver: read `uploads`, write `artefacts`;
  - extract worker: read `artefacts`;
  - parser: nothing (ADR 0010);
  - web UI: never holds credentials. It gets short-lived presigned URLs for page images, which the API signs only after
    loading the artefact row under the caller's tenant (RLS, ADR 0017). Expiry is a **proposal** set in S4.
- **Choosing the server (1.2):**
  - criteria: a permissive licence (no AGPL, ADR 0005); S3 compatibility for the calls we use; per-identity access
    policies (each service's keys limited to its buckets and actions) and presigned URLs; maintained releases; a small
    footprint in Compose;
  - **if no candidate passes, fall back to option 2** behind the same interface. Disk has no per-service keys or
    presigning, so only the trusted services mount the folder (never the parser), and the API streams page images
    itself after the same tenant check.
- **Upload size cap:** 20 MB (set in 1.2, `INTAKE_UPLOAD_MAX_BYTES`). The API refuses a larger `Content-Length` before
  it parses the body, and checks the file's real size after.

## Outcome of the 1.2 check (2026-12-24)
- **Licences**, read on 2026-12-24 from the GitHub API (`https://api.github.com/repos/seaweedfs/seaweedfs`,
  `https://api.github.com/repos/minio/minio`) and Garage's licence file
  (`https://git.deuxfleurs.fr/Deuxfleurs/garage/raw/branch/main/LICENSE`): SeaweedFS Apache-2.0 (release 4.59,
  2026-12-21); MinIO AGPL-3.0, with `"archived": true` in the API response; Garage AGPL-3.0. SeaweedFS is the only
  candidate that passes.
- **Chosen:** SeaweedFS 4.59, pinned by digest, as two Compose services sharing one network namespace:
  - `objects` runs `weed mini` (master, volume, filer) bound to 127.0.0.1 inside that namespace, with the admin
    interface kept on loopback, WebDAV, the message broker, the vector engine and the Iceberg and Lance ports off,
    and telemetry off. Those components take no keys, so no other container may reach them;
  - `s3` is the S3 gateway, the only listener on 0.0.0.0 (port 8333, published on the host's 127.0.0.1).
  - The image is large (about 1.1 GB unpacked), which is acceptable locally.
- **Per-service keys:** `uv run intake-dev credentials` writes random keys to the gitignored `infra/local/` folder:
  SeaweedFS's identity file and one key file per service. Nothing is committed; CI generates fresh keys per run. The
  identity file is bind-mounted with `create_host_path: false`, so Compose refuses to start without it, and the
  gateway's health check fails if an anonymous request is accepted.
- **Identities** are SeaweedFS's per-bucket actions: `api` has `Write:uploads` and `Read:artefacts`, `parse_driver`
  `Read:uploads` and `Write:artefacts`, `extract` `Read:artefacts`. The API puts uploads without reading them back
  (keys are content hashes, so a repeat put stores identical bytes).
- **What the tests show** (`apps/api/tests/test_blobstore.py`, against the real server):
  - each service can get and put only in the buckets above; no service can list a bucket or create one;
  - anonymous PUT, DELETE, list and GET get 403, and so do a tampered presigned URL and a presigned URL for a bucket
    the signer can't read;
  - from another container on the Compose network only port 8333 answers; the filer, master, volume and admin ports
    are closed;
  - a read whose bytes don't match the key's hash raises a corruption error;
  - an unreachable store raises a retryable error, and an upload then returns 503 with no document row; refused
    calls (wrong keys, missing bucket) are not retryable and an upload returns 500.
- **Known gap:** SeaweedFS's `Write` action includes overwrite and delete, so the API key can replace or delete an
  upload: `uploads` is immutable by convention, not by permission. A replaced upload is caught on read by the hash
  check; a deleted one fails the parse as missing. A strict expected-failure test marks the gap; follow-up 14
  (S5.1) tries SeaweedFS's policy-based IAM (`s3:PutObject` only) or object lock.

## Amendment 2026-12-24: validate reads artefacts
The validate worker gets `Read:artefacts` (maintainer decision 2026-12-24): the D36 grounding check needs the parsed
text, which lives in the object store. It gets no write access and no access to `uploads`. Its keys are generated
by `intake-dev credentials` like the others.

## Amendment 2026-12-24: the importer writes uploads (maintainer decision 2026-12-24)
The `importer` (ADR 0017: the only role that creates documents in `public-samples`) gets `Write:uploads` for the
dataset documents it imports, and nothing else: no reads, no artefacts, no listing. Its keys come from
`intake-dev credentials` like the others. Reading parsed text for evals is not granted to it here: until a decision,
the eval adapter reads as the `extract` role scoped to `public-samples`, an interim the maintainer accepted on
2026-12-24 for the dev machine (follow-up 61).

## Consequences
- **Easier:** practice with the S3 API, presigned URLs and per-service credentials that carry over to any cloud.
  Moving to a cloud bucket later should be mostly configuration plus a review of credentials and policies (not
  tested).
- **Harder:** one more service in Compose, with a licence and maintenance check, and backups that cover two stores
  (Postgres and objects).
- **Failure behaviour:** if the object store is down, uploads fail fast with a clear error and no document row is
  created; stages retry with backoff (ADR 0015).
- **Regret risk in 12 months:** the chosen server changes licence or stops being maintained. Mitigation: the interface
  keeps the server replaceable.

## Cost
- $0 at 1x, 10x and 100x locally.
- A deployed backend would need a cloud bucket, which is not costed here. A future hosting ADR covers it.

## Revisit when
- No candidate passes the 1.2 licence check.
- A deployed backend is approved.
- Stored data exceeds 20 GB locally (a planning threshold).

## Amendment 2026-12-27: `maintenance` lists and deletes uploads and artefacts (maintainer decision A12, follow-up 18)

The orphan sweep (`maintenance.sweep_orphans`) deletes objects no row points at. `maintenance` now holds object-store
keys with `List` and `Write` on `uploads` and `artefacts` (`devsetup.S3_ACTIONS`) and no `Read`: it never reads a
document's bytes. SeaweedFS 4.59 has no delete-only action, so `Write` also lets these keys put or overwrite an object
(the same known gap as the API's, follow-up 14); a test with the real store checks that they list and delete and that a
read is refused (`test_the_maintenance_keys_list_and_delete_but_never_read`).

**The race between the sweep and a writer**, closed in the database (migration 0026; the xfailed test is now a passing
one, `apps/api/tests/test_orphan_sweep.py`). SeaweedFS honours `If-Match` on DeleteObject but ignores the
last-modified and size preconditions, and a re-put of the same bytes keeps the same ETag (checked by hand against the
local store on 2026-12-27), so a conditional delete can't tell a re-put object from the orphan. Instead:
- the sweep takes a transaction-scoped advisory lock on the object's bucket and key, checks again that no row holds it,
  and records a tombstone in `swept_objects` in the same transaction, then deletes the object;
- a trigger on `documents` and `artefacts` inserts takes the same lock and refuses a row whose object was swept in the
  last 5 minutes (SQLSTATE 40001, a transient error: the upload answers 503 and nothing is created; the client
  retries and puts the object again);
- tombstones older than twice the window are pruned by the sweep.
Residual: a writer that stalls more than 5 minutes between its put and its row can still end with a row whose object
is gone (follow-up 306).

**Schedule:** the maintenance worker runs the sweep in delete mode every 10 minutes (`ORPHAN_SWEEP_CRON`, a first
value), one bucket at a time with a cursor per bucket that resumes on the next run of the same worker process (a
restart starts each bucket from the beginning), and only when the maintenance service has its object-store keys
(otherwise it logs that the sweep is off). Objects younger than the grace period (`ORPHAN_GRACE_S`: 1 h for uploads,
24 h for artefacts, first values) are never touched.

## Outcome note 2026-12-30: the API's keys are put-only on `uploads` (follow-up 14)

The known gap above, narrowed. SeaweedFS 4.59 identities also take IAM policies by name (`policyNames`, defined in
the identity file's `policies`), checked on a scratch 4.59 container with no network, not the dev store. Seen there:
once an identity names a policy, its `actions` are ignored, and `s3:HeadBucket` needs `s3:ListBucket`.
- `intake-dev credentials` now gives `api` no actions and one policy, `intake-put-uploads` (`devsetup.S3_POLICIES`):
  `s3:PutObject` on `uploads/*` and `s3:GetObject` on `artefacts/*`. The API can put and overwrite an upload but
  can't delete, read or list it; it still reads artefacts and signs page-image URLs for them. The other identities
  keep their actions, unchanged.
- The readiness probe (`BlobStore.ping`) is a one-byte ranged GET of a key no object has (`PING_KEY`), answered
  `NoSuchKey`, instead of HeadBucket, which the policy would refuse; a missing bucket or refused keys are still errors
  retrying can't fix. If an object exists there, its body is closed unread and a WARNING logged. This is
  SeaweedFS-specific: AWS S3 answers a missing key with 403 to keys without `s3:ListBucket`, so the probe would need
  changing for another store.
- Overwrite stays possible (S3 has no create-only right short of object lock), and is still caught on read by the
  hash check. The importer's and maintenance's `Write` still includes delete (the amendments of 2026-12-24 and
  2026-12-27 above).
- Tests: `test_blobstore.py::test_api_cannot_delete_uploads` (no longer an expected failure),
  `test_devsetup.py::test_the_api_puts_uploads_through_a_put_only_policy`; the whole of `test_blobstore.py` but the
  container-network test passed against the scratch store with this identity file, through mini's gateway and through a
  separate `weed s3 -config` gateway as `compose.yaml` runs it. An existing dev store keeps its old
  identity file until `uv run intake-dev credentials` is run again (keys are kept) and `objects` and `s3` restart.
