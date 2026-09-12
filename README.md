# crowdsky-client

A lightweight Python client for the [CrowdSky](https://crowdsky.univie.ac.at) data API —
discover and download crowd-sourced Seestar S50 stacked frames, and bulk-upload your own raw
sub-frames for stacking. Built as the shared contract
between CrowdSky, the scientists writing [CrowdSci](https://crowdsci.univie.ac.at) analysis
modules, and the CrowdSci runner on Zeus, so a pipeline behaves identically on a laptop and in
production.

Deliberately light: it depends only on `requests`, `astropy`, and `astropy-healpix` — **not** the
stacking engine (opencv/astroalign/sep).

📖 **Full documentation:** [crowdsky-client.readthedocs.io](https://crowdsky-client.readthedocs.io) —
including a downloadable [47 Tucanae example notebook](https://crowdsky-client.readthedocs.io/en/latest/use_case.html).

## Install

```bash
pip install crowdsky-client
```

## Authenticate

Mint a personal API key at **`https://crowdsky.univie.ac.at/account.php`** (log in → Account →
Create key). The secret is shown once — store it safely. Pass it directly or via the
`CROWDSKY_API_KEY` environment variable.

```python
from crowdsky_client import Client

c = Client(api_key="csk_…")                     # or: export CROWDSKY_API_KEY=csk_…; Client()
```

## Use

```python
# All frames imaging a target (cone-search over NSIDE=128 RING tiles, deduped by id):
frames = c.frames_for_target(159.6998, 53.5095, radius_deg=0.75, filter_name="IRCUT")

# Frames in a single HEALPix tile with server-side filters:
frames = c.frames_by_healpix(49152, start="2026-07-01T00:00:00Z", min_exptime=120)

# Download a stacked FITS by its unique id (bytes, or straight to disk).
# It's a multi-extension FITS: colour planes in the RED/GREEN/BLUE image HDUs
# (not the primary HDU) plus a STAR-TAB extension with the Gaia cross-match.
fits_bytes = c.download_frame(frames[0]["id"])
c.download_frame_to(frames[0]["id"], "frame.fits")

# A frame's standalone SEP star file as JSON (Gaia cross-match is in the FITS STAR-TAB):
stars = c.star_data(frames[0]["id"])

# Public sky-coverage feed (no key needed) as an astropy Table:
coverage = c.sky_coverage()
```

Every data request sends `Authorization: Bearer <api_key>`; a revoked/expired/invalid key returns
HTTP 401, surfaced as `CrowdSkyError`.

## Upload raw frames

Uploading writes to *your* account, so it uses your ordinary CrowdSky **login** (HTTP Basic), not
the API key — set `CROWDSKY_USERNAME` / `CROWDSKY_PASSWORD` or pass them to `Client()`.

```python
from pathlib import Path
from crowdsky_client import Client

c = Client()                                    # reads CROWDSKY_USERNAME / _PASSWORD
report = c.upload_raw_frames(Path("M 81_sub").glob("*.fit"))
print(report.summary())
# 412 frames uploaded (1631 MB) in 12 chunk session(s) -> 12 stacking job(s);
# 658 frames already present (18 chunks), 0 skipped, 0 failed
```

`upload_raw_frames` groups your frames the way CrowdSky stacks them — one **chunk** per
`(15-minute block, HEALPix tile, telescope serial)` — and gives each chunk its own upload session,
finalized as soon as its frames are up. So the stacking worker starts on chunk 1 while chunk 30 is
still uploading, an interrupted run keeps every chunk it finished, and no chunk is ever split
across two sessions (which would stack the same 15 minutes twice, at half depth each).

Chunks already in your archive are skipped without uploading anything, matched on chunk key **and**
telescope serial — so a second Seestar imaging the same target at the same time still uploads.
Pass `overwrite=True` to re-upload and replace them, or `check_existing=False` to skip the lookup.

```python
report = c.upload_raw_frames(
    frames,
    scrub_location=True,        # strip SITELONG/SITELAT before publishing
    progress=lambda ev: print(ev["status"], ev.get("chunk_key") or ""),
)
report.job_ids          # stacking jobs queued
report.already_present  # chunks skipped as already stacked
report.failed           # frames the server rejected; the run continues past them
```

Server-side limits are respected automatically: 50 MB per file, 360 files and 5000 MB per session.
Oversized files are skipped locally; a chunk too large for one session is split and reported.

## Develop / test

```bash
pip install -e ".[dev]"
pytest
```

Tests run fully offline via an injected fake session — no network, no key required.
