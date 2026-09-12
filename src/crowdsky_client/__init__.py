"""crowdsky-client — a lightweight Python client for the CrowdSky data API.

Reading (personal API key, Bearer)::

    from crowdsky_client import Client
    c = Client(api_key="csk_…")            # or set CROWDSKY_API_KEY
    frames = c.frames_for_target(159.6998, 53.5095)
    fits_bytes = c.download_frame(frames[0]["id"])

Uploading raw sub-frames (account login, HTTP Basic)::

    c = Client(username="you", password="…")   # or set CROWDSKY_USERNAME/_PASSWORD
    report = c.upload_raw_frames(Path("M81_sub").glob("*.fit"))
    print(report.summary())
"""

from __future__ import annotations

from .client import (
    Client,
    CrowdSkyClient,
    CrowdSkyError,
    UploadReport,
    HEALPIX_NSIDE,
    HEALPIX_ORDER,
    MAX_FILE_BYTES,
    MAX_UPLOAD_FILES,
    MAX_UPLOAD_TOTAL_MB,
    RAW_EXTENSIONS,
)
from .chunks import ChunkGroup, chunk_key_for, group_frames

__version__ = "0.1.0"

__all__ = [
    "Client",
    "CrowdSkyClient",
    "CrowdSkyError",
    "UploadReport",
    "ChunkGroup",
    "chunk_key_for",
    "group_frames",
    "HEALPIX_NSIDE",
    "HEALPIX_ORDER",
    "MAX_FILE_BYTES",
    "MAX_UPLOAD_FILES",
    "MAX_UPLOAD_TOTAL_MB",
    "RAW_EXTENSIONS",
    "__version__",
]
