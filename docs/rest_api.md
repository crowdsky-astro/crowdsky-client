# REST API endpoints

The client is a thin wrapper over six HTTP endpoints under
`https://crowdsky.univie.ac.at/api/`. You rarely need to call them directly, but they are documented
here so the contract is explicit and debuggable (e.g. with `curl`). The authoritative reference is
CrowdSky's own `docs/api-reference.md`.

## Authentication

Two schemes, because reading and writing are different privileges.

**Bearer** — the three read endpoints take a token that is *either* a personal API key *or*
CrowdSky's shared service key; both grant read access across all pooled frames:

```
Authorization: Bearer csk_1a2b3c4d…
```

A revoked, expired, or unknown key returns **HTTP 401**. `sky_coverage.php` is public (no key).

**HTTP Basic** — `raw_upload.php` and `my_stacks.php` authenticate as an *account*
(username-or-email + password, checked against the `users` table), because they write to and read
from your own data rather than the pooled archive:

```
Authorization: Basic <base64(username:password)>
```

An API key cannot upload, and a login is not accepted on the Bearer endpoints. The client reads the
login from `CROWDSKY_USERNAME` / `CROWDSKY_PASSWORD`.

## `GET /api/frames_by_healpix.php`

Lists stacked frames (all users) whose tile matches one HEALPix RING pixel. Wrapped by
{meth}`~crowdsky_client.Client.frames_by_healpix`; the cone-search
{meth}`~crowdsky_client.Client.frames_for_target` calls it once per covering pixel and dedups.

| Param | Required | Description |
|-------|----------|-------------|
| `healpix` | yes | RING pixel index at NSIDE=128 (0–196607). |
| `start` / `end` | no | ISO-8601 UTC bounds on `date_obs_start` (inclusive). |
| `filter` | no | Exact `filter_name` (`LP`, `IRCUT`). *(client arg: `filter_name`)* |
| `eq_mode` | no | Exact `0`/`1` match. |
| `min_sqm` | no | Keep frames with `sqm ≥ value`. |
| `min_exptime` | no | Keep frames with `total_exptime ≥ value` (seconds). |

**Response** — `200` JSON array (empty `[]` if nothing matches), ordered by `date_obs_start`; each
object carries the frame fields described in {doc}`background` plus a `download_url`.

```bash
curl -s -H "Authorization: Bearer $CROWDSKY_API_KEY" \
  "https://crowdsky.univie.ac.at/api/frames_by_healpix.php?healpix=49152&min_exptime=120"
```

## `GET /api/download_frame.php`

Downloads stacked FITS by numeric `stacked_frames.id` (all users), proxied from cloud storage.
Wrapped by {meth}`~crowdsky_client.Client.download_frame` and
{meth}`~crowdsky_client.Client.download_frame_to`.

| Param | Required | Description |
|-------|----------|-------------|
| `id` | yes | One id, or several comma-separated. |

- **Single id** → streams the FITS (`Content-Type: application/fits`), body begins `SIMPLE  =`.
- **Multiple ids** → `200` JSON array of `{id, chunk_key, object_name, filename, file_size_bytes,
  download_url}` (metadata only; fetch each file by its own single-id request).

`id` (not `chunk_key`) is the handle because a chunk key is not unique across users.

## `GET /api/frame_stars.php`

Returns one frame's standalone star file as JSON, proxied from storage. Wrapped by
{meth}`~crowdsky_client.Client.star_data`.

| Param | Required | Description |
|-------|----------|-------------|
| `id` | yes | A single `stacked_frames.id`. |

**Response** — `200` `application/json`: `{"width", "height", "stars": [...]}`, where each star has
the **SEP detection** fields (`x`, `y`, `flux`, `a`, `b`, `flag`, `peak`, `ra`, `dec`). `404` if the
frame has no star file.

```{note}
The Gaia cross-match (`gaia_id`, `gaia_gmag`, `match_dist_arcsec`) is **not** in this JSON — it lives
in the `STAR-TAB` extension of the stacked FITS (`download_frame`). See {doc}`background`.
```

## `GET /api/sky_coverage.php`

Public feed (no auth) of per-tile coverage as an ECSV table: one row per (HEALPix RING tile, filter)
with cumulative exposure, observation counts, and first/last-observed timestamps. Wrapped by
{meth}`~crowdsky_client.Client.sky_coverage`, which parses it into an `astropy.table.Table`.

```bash
curl -s "https://crowdsky.univie.ac.at/api/sky_coverage.php" | head
```

## `POST /api/raw_upload.php`

Uploads raw sub-frames for stacking. **HTTP Basic.** One endpoint, three actions selected by
`?action=`; {meth}`~crowdsky_client.Client.upload_raw_frames` drives all three.

| Action | POST fields | Wrapped by | Returns |
|--------|-------------|------------|---------|
| `start` | — | {meth}`~crowdsky_client.Client.start_upload_session` | `{session_token, session_id}` |
| `file` | `session_token`, `file` (multipart) | {meth}`~crowdsky_client.Client.upload_raw_file` | `{ok, filename, chunk_key, date_obs}` |
| `finalize` | `session_token`, `scrub_location`, `overwrite` | {meth}`~crowdsky_client.Client.finalize_upload` | `{ok, jobs, job_ids, chunks, skipped}` |

`finalize` groups the session's frames by `chunk_key` + telescope and queues one stacking job per
group. With `overwrite=0` (default) any group already in your archive is left alone and its chunk
key listed in `skipped`; with `overwrite=1` the existing stack is deleted and re-queued.

**Limits.** A file must be `.fit`/`.fits`, carry a `DATE-OBS` header, and be **≤ 50 MB**. A session
holds at most **360 files** and **5000 MB**; beyond either, `action=file` returns **409 Conflict**
and you must finalize and start a new session. These are `MAX_FILE_SIZE`, `MAX_UPLOAD_FILES` and
`MAX_UPLOAD_TOTAL_MB` in CrowdSky's `config.php`, mirrored as module constants here.

```{warning}
Keep one chunk's frames inside one session. `finalize` dedups against `stacked_frames`, which is
still empty while the worker is running, so a chunk split over two sessions gets **two** stacking
jobs and ends up stacked twice at partial depth.
{meth}`~crowdsky_client.Client.upload_raw_frames` prevents this by giving each chunk its own
session.
```

Sessions left un-finalized are swept by the server's cleanup cron after 24 h.

## `GET /api/my_stacks.php`

Your own stacked frames. **HTTP Basic.** Wrapped by {meth}`~crowdsky_client.Client.my_stacks`.

| Param | Required | Description |
|-------|----------|-------------|
| `object` | no | Exact `object_name` match. |

**Response** — `200` JSON array, one object per stack, including `chunk_key` and `telescope_id`.
Together those two fields are the identity CrowdSky dedups on, which is what makes them useful
before an upload: the same `chunk_key` legitimately appears once per Seestar when several are
imaging one target at the same time.
