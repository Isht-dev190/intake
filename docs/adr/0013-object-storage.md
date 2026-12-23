# 0013 File storage: a local S3-compatible object store

Status: accepted (2026-12-21). Amended the same day after review: keys are prefixed by tenant, the API signs URLs only
after a tenant check, and the disk fallback is defined.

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
- **Upload size cap:** 20 MB (**proposal**, set in 1.2).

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
