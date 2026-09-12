"""Local chunk grouping, mirroring how CrowdSky splits an upload into stacking jobs.

CrowdSky stacks one **group** at a time, where a group is one 15-minute block of one
HEALPix tile *from one telescope* — ``finalize`` does
``GROUP BY chunk_key, fits_telescope_id``, and its dedup check is
``WHERE chunk_key = ? AND user_id = ? AND telescope_id <=> ?``. The telescope is part
of the identity because one observer can run several Seestars on the same target at
the same time: the same ``chunk_key`` then legitimately appears once per serial, and
collapsing them would merge two telescopes' frames into one stack.

The server derives all of this itself on upload, so a client never *has* to. We do it
anyway so :meth:`~crowdsky_client.Client.upload_raw_frames` can (a) upload and finalize
one group at a time — letting the worker start stacking while the rest still uploads —
and (b) skip groups already stacked without sending their frames at all.

The key format is ``YYYYMMDD.CC_HPnnnnnn`` (UTC date, 15-min block 0–95, RING NSIDE=128
pixel) and must match the server byte for byte — see CrowdSky ``web/fits_utils.php``.
Frames with no RA/Dec get the bare ``YYYYMMDD.CC`` form, as there.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .client import HEALPIX_NSIDE, HEALPIX_ORDER

__all__ = ["ChunkGroup", "chunk_key_for", "group_frames", "read_frame_header"]

_SECONDS_PER_CHUNK = 900  # 15 minutes; 96 blocks per day


@dataclass(frozen=True)
class ChunkGroup:
    """The frames CrowdSky will stack into one image.

    :ivar chunk_key: ``YYYYMMDD.CC_HPnnnnnn``, or ``None`` when it couldn't be derived
        locally (unreadable file, no ``DATE-OBS``) — the server has the last word on
        those.
    :ivar telescope_id: The ``TELESCOP`` header, e.g. ``"S50_a3497936"``. ``None`` when
        absent, matching the server's NULL-safe grouping.
    :ivar paths: The frames in the group, in the order given.
    """

    chunk_key: str | None
    telescope_id: str | None
    paths: tuple[Path, ...]

    @property
    def key(self) -> tuple[str | None, str | None]:
        """The identity CrowdSky dedups on: ``(chunk_key, telescope_id)``."""
        return (self.chunk_key, self.telescope_id)

    def __len__(self) -> int:
        return len(self.paths)

    def total_bytes(self) -> int:
        return sum(p.stat().st_size for p in self.paths)

    def label(self) -> str:
        return f"{self.chunk_key or '?'}/{self.telescope_id or '?'}"


def read_frame_header(path: Any) -> dict[str, Any]:
    """Read a raw frame's primary header. Only the header block is touched."""
    from astropy.io import fits

    with fits.open(path, memmap=False) as hdul:
        return dict(hdul[0].header)


def _quiet_header(path: Any) -> dict[str, Any] | None:
    """Header of ``path``, or ``None`` if it can't be read.

    Probing arbitrary files, so astropy's verification warnings are noise — a
    malformed or non-FITS file is simply answered with ``None``. Callers who want the
    warnings can use :func:`read_frame_header` directly.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return read_frame_header(path)
    except Exception:
        return None


def chunk_key_for(path: Any, header: dict[str, Any] | None = None) -> str | None:
    """The chunk key CrowdSky will assign to this frame, or ``None``.

    ``None`` means we couldn't derive it locally — unreadable file, or no usable
    ``DATE-OBS``.

    :param header: A header already read via :func:`read_frame_header`, to avoid
        opening the file twice.
    """
    hdr = header if header is not None else _quiet_header(path)
    if hdr is None:
        return None

    date_obs = hdr.get("DATE-OBS")
    if not date_obs:
        return None

    try:
        # DATE-OBS is UTC by FITS convention and carries no zone suffix; the server
        # parses it as UTC too (`strtotime($dateObs . ' UTC')`). Note this is *not* the
        # local time in a Seestar filename — they differ by the observer's UTC offset,
        # which can put a frame in a different block than its name suggests.
        stamp = datetime.fromisoformat(str(date_obs).strip().rstrip("Z"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    stamp = stamp.astimezone(timezone.utc)

    seconds = stamp.hour * 3600 + stamp.minute * 60 + stamp.second
    key = f"{stamp:%Y%m%d}.{seconds // _SECONDS_PER_CHUNK:02d}"

    ra, dec = _as_float(hdr.get("RA")), _as_float(hdr.get("DEC"))
    if ra is None or dec is None:
        return key  # server omits the _HP suffix too, and excludes it from coverage

    import astropy.units as u
    from astropy_healpix import HEALPix

    hp = HEALPix(nside=HEALPIX_NSIDE, order=HEALPIX_ORDER)
    pixel = int(hp.lonlat_to_healpix(ra * u.deg, dec * u.deg))
    return f"{key}_HP{pixel:06d}"


def telescope_id_for(path: Any, header: dict[str, Any] | None = None) -> str | None:
    """The ``TELESCOP`` header (the Seestar serial), or ``None`` if absent."""
    hdr = header if header is not None else _quiet_header(path)
    if hdr is None:
        return None
    value = hdr.get("TELESCOP")
    return str(value) if value not in (None, "") else None


def group_frames(paths: Iterable[Any]) -> list[ChunkGroup]:
    """Group frames into the units CrowdSky stacks, preserving first-seen order.

    One group per ``(chunk_key, telescope_id)`` — see the module docstring for why the
    telescope is part of the key. Each header is read once.

    Frames whose chunk key can't be derived are collected into a single trailing group
    with ``chunk_key=None``, split by telescope; the server will work out their real
    keys at ``finalize`` (or reject them).
    """
    ordered: dict[tuple[str | None, str | None], list[Path]] = {}
    unknown: dict[str | None, list[Path]] = {}

    for raw in paths:
        p = Path(raw)
        header = _quiet_header(p)
        key = chunk_key_for(p, header=header)
        scope = telescope_id_for(p, header=header)
        if key is None:
            unknown.setdefault(scope, []).append(p)
        else:
            ordered.setdefault((key, scope), []).append(p)

    groups = [ChunkGroup(k, s, tuple(v)) for (k, s), v in ordered.items()]
    groups += [ChunkGroup(None, s, tuple(v)) for s, v in unknown.items()]
    return groups


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
