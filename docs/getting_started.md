# Getting started

## Install

```bash
pip install crowdsky-client
```

Pulls only `requests`, `astropy`, and `astropy-healpix`. Requires Python ≥ 3.11.

## Get an API key

Programmatic access uses a **personal API key**, minted from your CrowdSky account:

1. Log in at [https://crowdsky.univie.ac.at](https://crowdsky.univie.ac.at).
2. Open **Account** in the top navigation.
3. Under *Create a new key*, give it a name (e.g. `laptop` or `zeus-runner`), optionally set an
   expiry, and click **Create key**.
4. Copy the secret (`csk_…`) **immediately** — it is stored only as a hash and is never shown
   again. If you lose it, revoke it and mint a new one.

A key reads across the **whole pooled archive** (every contributor's frames), which is the point
of the shared citizen-science dataset. You can hold several named keys and revoke any of them at
any time from the same page.

## Authenticate the client

Pass the key explicitly:

```python
from crowdsky_client import Client

c = Client(api_key="csk_1a2b3c4d…")
```

…or, preferred, set it in the environment and let the client pick it up:

```bash
export CROWDSKY_API_KEY="csk_1a2b3c4d…"
```

```python
from crowdsky_client import Client

c = Client()                          # reads CROWDSKY_API_KEY
```

The base URL defaults to `https://crowdsky.univie.ac.at`; override it with the `base_url` argument
or the `CROWDSKY_API_URL` environment variable (useful against a staging instance).

## First queries

```python
# Every frame imaging a target, deduped across neighbouring sky tiles:
frames = c.frames_for_target(6.0224, -72.0814, radius_deg=0.75)   # 47 Tuc / NGC 104
print(len(frames), "frames")
print(frames[0].keys())

# Frames in one HEALPix tile, with server-side quality filters:
frames = c.frames_by_healpix(49152, filter_name="IRCUT", min_exptime=120)

# Download a stacked FITS by its unique id (bytes, or straight to disk):
data = c.download_frame(frames[0]["id"])
c.download_frame_to(frames[0]["id"], "frame.fits")

# The frame's SEP + Gaia star table, and the public coverage map:
stars = c.star_data(frames[0]["id"])
coverage = c.sky_coverage()          # astropy Table, no key required
```

For a complete worked example — querying 47 Tuc, downloading a frame and its star table, and
overplotting Gaia-matched vs unmatched detections — see {doc}`use_case`.

## Uploading your own raw frames

Uploading writes to *your* account, so it authenticates with your ordinary CrowdSky **login**, not
the API key. The two are independent — hold either or both:

```bash
export CROWDSKY_USERNAME="your-username"      # or the email you signed up with
export CROWDSKY_PASSWORD="…"
```

```python
from pathlib import Path
from crowdsky_client import Client

c = Client()                                  # reads CROWDSKY_USERNAME / _PASSWORD
report = c.upload_raw_frames(sorted(Path("M 81_sub").glob("*.fit")))
print(report.summary())
```

{meth}`~crowdsky_client.Client.upload_raw_frames` handles the batching for you. Everything below
follows from one idea: the unit CrowdSky stacks is a **chunk** — all frames from one telescope, in
one 15-minute block, on one HEALPix tile — and the client works in those same units.

deflist
: **One session per chunk.** Each chunk is uploaded and finalized on its own, so the stacking
  worker starts on chunk 1 while chunk 30 is still going up, and an interrupted run keeps every
  chunk it finished.
: **Chunks are never split.** A session's `finalize` dedups against already-*stacked* frames, so a
  chunk spread over two sessions would be queued twice and stacked twice at half depth.
: **Already-uploaded chunks are skipped** without sending their bytes, matched on chunk key *and*
  telescope serial. Two Seestars on the same target at the same time share a chunk key and must
  stay separate stacks, so the serial is part of the identity.
: **Server limits are respected.** 50 MB per file, 360 files and 5000 MB per session. Oversized or
  non-FITS files are skipped locally and listed in the report.

```python
report = c.upload_raw_frames(
    frames,
    overwrite=False,        # True re-uploads and replaces chunks you already have
    check_existing=True,    # False skips the my_stacks lookup and uploads everything
    scrub_location=True,    # strip SITELONG/SITELAT before publishing
    progress=print,         # a dict per file, chunk, and finalize
)

report.n_uploaded        # frames sent
report.job_ids           # stacking jobs queued
report.already_present   # [{chunk_key, telescope_id, n_files}, …] skipped as already stacked
report.skipped           # [{path, reason}, …]
report.failed            # [{path, error}, …] — the run continues past these
```

To see what an upload *would* do without sending anything, group the files yourself:

```python
from crowdsky_client import group_frames

for g in group_frames(frames):
    print(g.chunk_key, g.telescope_id, len(g))
```

## Errors

Every request raises {class}`~crowdsky_client.CrowdSkyError` on failure. The common cases:

deflist
: **HTTP 401** — key missing, revoked, expired, or its owner deactivated. Mint a fresh key. On an
  upload it means the login was wrong, not the key.
: **`CrowdSkyError: … needs a Bearer key`** — no `api_key` and no `CROWDSKY_API_KEY` in the
  environment.
: **`CrowdSkyError: … needs your account login`** — an upload with no `CROWDSKY_USERNAME` /
  `CROWDSKY_PASSWORD`. The API key cannot upload.
: **Empty list** — the query succeeded but nothing matched (not an error).

Failures raised inside {meth}`~crowdsky_client.Client.upload_raw_frames` are caught per file and
collected in `report.failed` instead of aborting the run. The exception carries `status_code` and
the server's message, so you can branch on it:

```python
try:
    c.upload_raw_file(token, path)
except CrowdSkyError as exc:
    if exc.status_code == 409:
        ...     # session full — finalize it and start another
```

```python
from crowdsky_client import Client, CrowdSkyError

try:
    frames = Client().frames_for_target(6.0224, -72.0814)
except CrowdSkyError as exc:
    print("CrowdSky request failed:", exc)
```

## Offline testing

The HTTP session is injectable, so downstream code stays unit-testable without a network or a key —
pass any object with a `requests`-like `.get()`:

```python
client = Client(api_key="test", base_url="https://example", session=my_fake_session)
```

See `client/tests/test_client.py` in the repository for the pattern.
