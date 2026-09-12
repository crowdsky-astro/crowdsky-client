"""A thin HTTP client for pulling raw Seestar data from CrowdSky.

This is the shared contract between CrowdSky, the scientists writing CrowdSci
analysis modules, and the CrowdSci Zeus runner — all three code against these
method names/signatures, so keep them stable (propose changes explicitly rather
than silently diverging).

There are two independent credentials, because CrowdSky has two auth schemes:

- **Reading** uses a personal API key minted at ``<base_url>/account.php`` (or the
  shared CROWDSCI service key), sent as ``Authorization: Bearer <key>``. A personal
  key reads across the whole pooled archive.
- **Uploading** uses your ordinary account login (HTTP Basic), since raw frames are
  written to *your* account. An API key cannot upload, and a login cannot be used
  for the Bearer data endpoints.

Read endpoints wrapped (see CrowdSky ``docs/api-reference.md``):

- ``frames_by_healpix.php`` — frames covering one HEALPix RING NSIDE=128 tile,
  server-side filtered (:meth:`Client.frames_by_healpix`), plus the
  coordinate-driven convenience :meth:`Client.frames_for_target`.
- ``download_frame.php?id=…`` — a stacked FITS by its unique numeric id
  (:meth:`Client.download_frame` / :meth:`Client.download_frame_to`).
- ``frame_stars.php?id=…`` — a frame's standalone SEP star file as JSON
  (:meth:`Client.star_data`; the Gaia cross-match is in the FITS ``STAR-TAB`` instead).
- ``sky_coverage.php`` — the public Norder-7 coverage feed as an astropy Table
  (:meth:`Client.sky_coverage`).

Write endpoints wrapped:

- ``raw_upload.php?action=start|file|finalize`` — the three-step raw sub-frame
  upload (:meth:`Client.start_upload_session`, :meth:`Client.upload_raw_file`,
  :meth:`Client.finalize_upload`). :meth:`Client.upload_raw_frames` drives all
  three and splits a long file list across as many sessions as the server's
  per-session caps require.
- ``my_stacks.php`` — the caller's own stacks, used to skip chunk keys already
  uploaded (:meth:`Client.my_stacks`).

Network access is isolated here and the ``session`` is injectable, so modules and
the runner stay unit-testable offline.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from . import config

# HEALPix scheme shared with CrowdSky's sky_coverage / chunk_key tiling:
# RING ordering at NSIDE=128 (pixel ~27.5', finer than the Seestar FOV).
HEALPIX_NSIDE = 128
HEALPIX_ORDER = "ring"

# Upload caps enforced server-side in CrowdSky's ``web/config.php``. Mirrored here so
# :meth:`Client.upload_raw_frames` can split a long file list into conforming sessions
# up front instead of discovering the limit as an HTTP 409 mid-batch. If the server is
# configured lower, the 409 rollover in :meth:`Client.upload_raw_frames` still copes.
MAX_FILE_BYTES = 50 * 1024 * 1024  # MAX_FILE_SIZE — per file
MAX_UPLOAD_FILES = 360  # MAX_UPLOAD_FILES — per upload session
MAX_UPLOAD_TOTAL_MB = 5000  # MAX_UPLOAD_TOTAL_MB — per upload session
RAW_EXTENSIONS = (".fit", ".fits")  # ALLOWED_EXTENSIONS

_MB = 1024 * 1024

__all__ = [
    "Client",
    "CrowdSkyClient",
    "CrowdSkyError",
    "UploadReport",
    "HEALPIX_NSIDE",
    "HEALPIX_ORDER",
    "MAX_FILE_BYTES",
    "MAX_UPLOAD_FILES",
    "MAX_UPLOAD_TOTAL_MB",
    "RAW_EXTENSIONS",
]


class CrowdSkyError(RuntimeError):
    """Raised when a CrowdSky request fails.

    :ivar status_code: HTTP status of the failed response, when there was one
        (``None`` for client-side failures such as a missing credential). Callers
        branch on this — ``409`` in particular means an upload session hit its cap.
    :ivar payload: The decoded JSON error body, when the server sent one.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        payload: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


@dataclass
class UploadReport:
    """Outcome of a :meth:`Client.upload_raw_frames` run.

    :ivar uploaded: One dict per accepted frame — ``path``, ``filename``,
        ``chunk_key``, ``date_obs``, ``size_bytes``, ``session_token``.
    :ivar skipped: Files not sent — ``path`` and ``reason``. Either locally invalid
        (wrong extension, missing, empty, over the 50 MB per-file cap) or belonging to
        a chunk already in your archive.
    :ivar failed: Files the server or network rejected — ``path`` and ``error``.
    :ivar already_present: One dict per chunk skipped as already stacked —
        ``chunk_key``, ``telescope_id``, ``n_files``.
    :ivar sessions: One finalize response per upload session, each with the
        ``session_token`` plus the server's ``jobs`` / ``job_ids`` / ``chunks`` /
        ``skipped`` (``skipped`` lists chunk keys the *server* also declined to
        re-stack — normally empty once the client-side check has run).
    """

    uploaded: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    failed: list[dict[str, Any]] = field(default_factory=list)
    already_present: list[dict[str, Any]] = field(default_factory=list)
    sessions: list[dict[str, Any]] = field(default_factory=list)

    @property
    def n_uploaded(self) -> int:
        return len(self.uploaded)

    @property
    def n_skipped(self) -> int:
        return len(self.skipped)

    @property
    def n_failed(self) -> int:
        return len(self.failed)

    @property
    def bytes_uploaded(self) -> int:
        return sum(int(u.get("size_bytes", 0)) for u in self.uploaded)

    @property
    def job_ids(self) -> list[int]:
        """Every stacking job created, flattened across sessions."""
        return [jid for s in self.sessions for jid in s.get("job_ids", [])]

    @property
    def chunks(self) -> list[str]:
        """Every chunk key the uploaded frames grouped into, flattened."""
        return [c for s in self.sessions for c in s.get("chunks", [])]

    @property
    def skipped_chunks(self) -> list[str]:
        """Chunk keys the server declined to re-stack (already in your archive)."""
        return [c for s in self.sessions for c in s.get("skipped", [])]

    @property
    def ok(self) -> bool:
        """True when nothing failed (files skipped by local validation don't count)."""
        return not self.failed

    @property
    def n_already_present(self) -> int:
        """Frames not sent because their chunk was already stacked."""
        return sum(int(c.get("n_files", 0)) for c in self.already_present)

    def summary(self) -> str:
        return (
            f"{self.n_uploaded} frames uploaded ({self.bytes_uploaded / _MB:.0f} MB) "
            f"in {len(self.sessions)} chunk session(s) -> {len(self.job_ids)} stacking "
            f"job(s); {self.n_already_present} frames already present "
            f"({len(self.already_present)} chunks), "
            f"{self.n_skipped - self.n_already_present} skipped, {self.n_failed} failed"
        )

    def __str__(self) -> str:  # pragma: no cover - cosmetic
        return f"<UploadReport {self.summary()}>"


class Client:
    """Client for the CrowdSky data API.

    :param api_key: Personal API key (Bearer), for the read endpoints. Falls back to
        ``$CROWDSKY_API_KEY``.
    :param base_url: CrowdSky base URL. Falls back to ``$CROWDSKY_API_URL`` then the
        production default ``https://crowdsky.univie.ac.at``.
    :param username: Account username or email, for the upload endpoints (HTTP Basic).
        Falls back to ``$CROWDSKY_USERNAME``.
    :param password: Account password, for the upload endpoints. Falls back to
        ``$CROWDSKY_PASSWORD``.
    :param session: An injectable ``requests.Session``-like object (for tests).
    :param timeout: Per-request timeout in seconds.

    Reading and uploading need different credentials; supply only the ones you use.
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        *,
        username: str | None = None,
        password: str | None = None,
        session: Any = None,
        timeout: int = 120,
    ) -> None:
        api_key = api_key or config.get(config.API_KEY_ENV)
        base_url = base_url or config.get(config.BASE_URL_ENV) or config.DEFAULT_BASE_URL

        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.username = username or config.get(config.USERNAME_ENV)
        self.password = password or config.get(config.PASSWORD_ENV)
        self.timeout = timeout
        if session is None:
            import requests  # imported lazily so the module imports without requests

            session = requests.Session()
        self.session = session

    @staticmethod
    def _fail(verb: str, path: str, resp: Any) -> CrowdSkyError:
        """Build a CrowdSkyError carrying the status and the server's ``error`` text."""
        status = getattr(resp, "status_code", None)
        payload = None
        detail = ""
        try:
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("error"):
                detail = f": {payload['error']}"
        except Exception:  # non-JSON body (PHP fatal, proxy error page, ...)
            payload = None
        return CrowdSkyError(
            f"CrowdSky {verb} {path} -> HTTP {status}{detail}",
            status_code=status,
            payload=payload,
        )

    def _get(
        self,
        path: str,
        *,
        bearer: bool = False,
        basic: bool = False,
        stream: bool = False,
        **params: Any,
    ):
        # Drop params the caller left as None so we only send what was set.
        params = {k: v for k, v in params.items() if v is not None}
        kwargs: dict[str, Any] = {"params": params, "timeout": self.timeout, "stream": stream}
        if basic:
            kwargs["auth"] = self._basic_auth(f"GET {path}")
        if bearer:
            if not self.api_key:
                raise CrowdSkyError(
                    f"CrowdSky GET {path} needs a Bearer key (set CROWDSKY_API_KEY)."
                )
            kwargs["headers"] = {"Authorization": f"Bearer {self.api_key}"}
        resp = self.session.get(f"{self.base_url}/api/{path}", **kwargs)
        if getattr(resp, "status_code", 200) != 200:
            raise self._fail("GET", path, resp)
        return resp

    def _basic_auth(self, what: str) -> tuple[str, str]:
        if not self.username or not self.password:
            raise CrowdSkyError(
                f"CrowdSky {what} needs your account login "
                f"(set {config.USERNAME_ENV} / {config.PASSWORD_ENV}, or pass "
                f"username=/password= to Client). The Bearer API key cannot upload."
            )
        return (self.username, self.password)

    def _post(
        self,
        path: str,
        *,
        action: str | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
    ):
        """POST with HTTP Basic auth — the scheme the upload endpoints require."""
        auth = self._basic_auth(f"POST {path}")
        resp = self.session.post(
            f"{self.base_url}/api/{path}",
            params={"action": action} if action else None,
            data=data,
            files=files,
            auth=auth,
            timeout=self.timeout,
        )
        if getattr(resp, "status_code", 200) != 200:
            raise self._fail("POST", path, resp)
        return resp

    # --- Discovery -----------------------------------------------------------

    def frames_by_healpix(
        self,
        healpix: int,
        *,
        start: str | None = None,
        end: str | None = None,
        filter_name: str | None = None,
        eq_mode: int | None = None,
        min_sqm: float | None = None,
        min_exptime: float | None = None,
    ) -> list[dict[str, Any]]:
        """Frames covering one RING NSIDE=128 tile, with server-side filters.

        ``filter_name`` maps to the endpoint's ``filter`` query param (avoids
        shadowing the Python builtin). Returns the JSON array (empty when nothing
        matches).
        """
        resp = self._get(
            "frames_by_healpix.php",
            bearer=True,
            healpix=healpix,
            start=start,
            end=end,
            filter=filter_name,
            eq_mode=eq_mode,
            min_sqm=min_sqm,
            min_exptime=min_exptime,
        )
        data = resp.json()
        return data if isinstance(data, list) else []

    def frames_for_target(
        self,
        ra_deg: float,
        dec_deg: float,
        radius_deg: float = 0.75,
        **filters: Any,
    ) -> list[dict[str, Any]]:
        """All frames imaging a sky position, deduped by unique ``id``.

        A single NSIDE=128 tile (~27.5') is smaller than the Seestar FOV, so frames
        imaging the target may have their pointing centre in a neighbouring tile. We
        cone-search the covering RING pixels (radius ~ the FOV) and union
        :meth:`frames_by_healpix` over them. ``**filters`` are passed through
        (``start`` / ``end`` / ``filter_name`` / ...). Returns rows sorted by
        ``date_obs_start``.
        """
        import astropy.units as u
        from astropy_healpix import HEALPix

        hp = HEALPix(nside=HEALPIX_NSIDE, order=HEALPIX_ORDER)
        pixels = hp.cone_search_lonlat(ra_deg * u.deg, dec_deg * u.deg, radius_deg * u.deg)

        by_id: dict[Any, dict[str, Any]] = {}
        for pix in pixels:
            for row in self.frames_by_healpix(int(pix), **filters):
                by_id[row.get("id", id(row))] = row
        return sorted(by_id.values(), key=lambda r: str(r.get("date_obs_start", "")))

    # --- Data ----------------------------------------------------------------

    def download_frame(self, frame_id: int | str) -> bytes:
        """Download one stacked FITS file (bytes) by its unique ``stacked_frames.id``."""
        resp = self._get("download_frame.php", bearer=True, stream=True, id=frame_id)
        return resp.content

    def download_frame_to(self, frame_id: int | str, path: Any) -> Any:
        """Stream one stacked FITS file to ``path`` on disk; returns the Path.

        Streams in chunks (like the worker's downloader) so large files never fully
        buffer in memory. Falls back to ``resp.content`` for sessions without
        ``iter_content`` (e.g. test fakes).
        """
        resp = self._get("download_frame.php", bearer=True, stream=True, id=frame_id)
        p = Path(path)
        if p.parent and not p.parent.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "wb") as fh:
            if hasattr(resp, "iter_content"):
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        fh.write(chunk)
            else:
                fh.write(resp.content)
        return p

    def star_data(self, frame_id: int | str) -> dict[str, Any]:
        """Return a frame's standalone star file as JSON.

        Shape: ``{"width", "height", "stars": [...]}``, where each star carries the
        SEP-detection fields (``x``, ``y``, ``flux``, ``a``, ``b``, ``flag``,
        ``peak``, ``ra``, ``dec``).

        Note: the **Gaia cross-match** (``gaia_id``, ``gaia_gmag``,
        ``match_dist_arcsec``) is *not* in this JSON — it lives in the ``STAR-TAB``
        binary-table extension of the stacked FITS (:meth:`download_frame`). And
        these are *detected sources*, not forced photometry.
        """
        return self._get("frame_stars.php", bearer=True, id=frame_id).json()

    # --- Upload (account login, not the API key) -----------------------------

    def start_upload_session(self) -> dict[str, Any]:
        """Open a raw-upload session; returns ``{"session_token", "session_id"}``.

        A session is the unit the server's caps apply to: at most
        :data:`MAX_UPLOAD_FILES` frames and :data:`MAX_UPLOAD_TOTAL_MB` MB combined.
        Sessions left un-finalized are swept by the server's cleanup cron after 24 h.
        """
        return self._post("raw_upload.php", action="start").json()

    def upload_raw_file(self, session_token: str, path: Any) -> dict[str, Any]:
        """Upload one raw sub-frame into an open session.

        Returns ``{"ok", "filename", "chunk_key", "date_obs"}``. The server needs a
        ``DATE-OBS`` header to derive the chunk key and rejects the file (400) without
        one. Raises :class:`CrowdSkyError` with ``status_code == 409`` when the session
        has hit a cap — the signal to finalize it and open a new one.
        """
        p = Path(path)
        with open(p, "rb") as fh:
            resp = self._post(
                "raw_upload.php",
                action="file",
                data={"session_token": session_token},
                files={"file": (p.name, fh, "application/octet-stream")},
            )
        return resp.json()

    def finalize_upload(
        self,
        session_token: str,
        *,
        scrub_location: bool = False,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Close a session and create the stacking jobs.

        Groups the session's frames by ``chunk_key`` + telescope and queues one job per
        group. Returns ``{"ok", "jobs", "job_ids", "chunks", "skipped"}``.

        :param scrub_location: Strip ``SITELONG`` / ``SITELAT`` before publishing.
        :param overwrite: Re-stack chunk keys you already have. The default (``False``)
            lists them under ``skipped`` and leaves your existing stacks alone.
        """
        return self._post(
            "raw_upload.php",
            action="finalize",
            data={
                "session_token": session_token,
                "scrub_location": 1 if scrub_location else 0,
                "overwrite": 1 if overwrite else 0,
            },
        ).json()

    def upload_raw_frames(
        self,
        paths: Iterable[Any],
        *,
        scrub_location: bool = False,
        overwrite: bool = False,
        check_existing: bool = True,
        max_files: int = MAX_UPLOAD_FILES,
        max_total_mb: float = MAX_UPLOAD_TOTAL_MB,
        retries: int = 2,
        progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> UploadReport:
        """Upload many raw frames, one stacking chunk per upload session.

        The batching layer over :meth:`start_upload_session` /
        :meth:`upload_raw_file` / :meth:`finalize_upload`. Frames are grouped locally
        into the units CrowdSky stacks — one ``(chunk_key, telescope_id)`` pair, see
        :mod:`crowdsky_client.chunks` — and each group gets its own session, finalized
        as soon as its frames are up. Three things follow from that:

        - **The worker starts early.** Chunk 1 is queued and stacking while chunk 30 is
          still uploading, instead of everything waiting on one 5 GB session.
        - **An interrupted run keeps its progress.** Every completed chunk is already
          finalized; only the chunk in flight is lost, and re-running skips the rest.
        - **No half-depth stacks.** A session's ``finalize`` queues jobs for the chunks
          it contains, and its dedup check reads ``stacked_frames`` — still empty while
          the worker runs. Splitting one chunk over two sessions would therefore queue
          two jobs for it and stack the same 15 minutes twice, each at partial depth.

        Unless ``overwrite`` is set, groups you have already stacked are skipped without
        uploading anything: :meth:`my_stacks` is fetched once and matched on
        ``(chunk_key, telescope_id)``. The telescope is part of that identity because
        several Seestars can image one target at once — same chunk key, different
        serial, and they must stay separate stacks.

        Locally invalid files (wrong extension, missing, empty, over the 50 MB per-file
        cap) are recorded in :attr:`UploadReport.skipped` and never sent. Per-file
        network errors and 5xx responses are retried ``retries`` times with exponential
        backoff; anything still failing lands in :attr:`UploadReport.failed` and the run
        continues to the next chunk. A 409 rolls over to a fresh session and retries the
        file once.

        :param overwrite: Re-upload and re-stack groups already in your archive,
            replacing them. The default skips them.
        :param check_existing: Set ``False`` to skip the :meth:`my_stacks` lookup and
            upload everything, letting the server's own dedup drop the duplicates at
            ``finalize``. Costs the bandwidth; useful only if the lookup is a problem.
        :param max_files: Per-session frame cap. A group larger than this must be split
            across sessions — reported via a ``status="split"`` progress event.
        :param max_total_mb: Per-session combined-size cap, same treatment.
        :param progress: Called with a dict per event. Per file: ``index``, ``total``,
            ``path``, ``status`` (``uploaded`` / ``skipped`` / ``failed``), plus
            ``chunk_key`` or ``reason`` / ``error``. Per group: ``status="chunk_start"``
            before its frames go up, ``status="finalized"`` with the finalize result
            after, ``status="split"`` if the group exceeds a session cap.
        :returns: An :class:`UploadReport`.
        """
        from .chunks import group_frames

        report = UploadReport()
        files = [Path(p) for p in paths]
        total = len(files)
        seen = 0

        def emit(**event: Any) -> None:
            if progress is not None:
                progress(event)

        def emit_file(path: Path, status: str, **extra: Any) -> None:
            nonlocal seen
            seen += 1
            emit(index=seen, total=total, path=path, status=status, **extra)

        # 1. Local validation, before anything touches the network.
        valid: list[Path] = []
        for path in files:
            reason = _reject_reason(path)
            if reason is None:
                valid.append(path)
            else:
                report.skipped.append({"path": path, "reason": reason})
                emit_file(path, "skipped", reason=reason)

        # 2. Group into the units the server stacks.
        groups = group_frames(valid)
        emit(status="grouped", n_groups=len(groups), n_files=len(valid))

        # 3. Drop groups already stacked. Keyed on (chunk_key, telescope_id) exactly as
        #    the server's own dedup is, so two Seestars on one target stay distinct.
        if check_existing and not overwrite and groups:
            already = {
                (row.get("chunk_key"), row.get("telescope_id") or None)
                for row in self.my_stacks()
            }
            keep = []
            for group in groups:
                if group.chunk_key is not None and group.key in already:
                    report.already_present.append(
                        {
                            "chunk_key": group.chunk_key,
                            "telescope_id": group.telescope_id,
                            "n_files": len(group),
                        }
                    )
                    for path in group.paths:
                        reason = f"already stacked as {group.label()}"
                        report.skipped.append({"path": path, "reason": reason})
                        emit_file(path, "skipped", reason=reason, chunk_key=group.chunk_key)
                else:
                    keep.append(group)
            groups = keep

        token: str | None = None
        n_in_session = 0
        mb_in_session = 0.0

        def close_session() -> None:
            nonlocal token, n_in_session, mb_in_session
            # An empty session would be rejected (400 "No files in this session") and has
            # no jobs to queue; leave it for the server's 24 h cleanup.
            if token is not None and n_in_session > 0:
                result = self.finalize_upload(
                    token, scrub_location=scrub_location, overwrite=overwrite
                )
                report.sessions.append({"session_token": token, **result})
                emit(status="finalized", session_token=token, result=result)
            token = None
            n_in_session = 0
            mb_in_session = 0.0

        def upload_one(path: Path, size_bytes: int) -> None:
            nonlocal token, n_in_session, mb_in_session
            size_mb = size_bytes / _MB

            # Only bites inside a group too big for one session; a new group always
            # starts on a fresh session anyway.
            if token is not None and (
                n_in_session >= max_files or mb_in_session + size_mb > max_total_mb
            ):
                close_session()
            if token is None:
                token = self.start_upload_session()["session_token"]

            try:
                result = self._upload_with_retry(token, path, retries)
            except CrowdSkyError as exc:
                # Server said the session is full before our own accounting did. Roll over
                # and give the file one more chance in a fresh session.
                if exc.status_code == 409 and n_in_session > 0:
                    close_session()
                    token = self.start_upload_session()["session_token"]
                    try:
                        result = self._upload_with_retry(token, path, retries)
                    except CrowdSkyError as retry_exc:
                        report.failed.append({"path": path, "error": str(retry_exc)})
                        emit_file(path, "failed", error=str(retry_exc))
                        return
                else:
                    report.failed.append({"path": path, "error": str(exc)})
                    emit_file(path, "failed", error=str(exc))
                    return

            n_in_session += 1
            mb_in_session += size_mb
            report.uploaded.append(
                {
                    "path": path,
                    "filename": result.get("filename", path.name),
                    "chunk_key": result.get("chunk_key"),
                    "date_obs": result.get("date_obs"),
                    "size_bytes": size_bytes,
                    "session_token": token,
                }
            )
            emit_file(path, "uploaded", chunk_key=result.get("chunk_key"))

        # 4. One session per group, finalized before moving on.
        for group in groups:
            sizes = [p.stat().st_size for p in group.paths]
            group_mb = sum(sizes) / _MB
            emit(
                status="chunk_start",
                chunk_key=group.chunk_key,
                telescope_id=group.telescope_id,
                n_files=len(group),
                total_mb=group_mb,
            )

            # A group larger than a whole session can't be kept intact. Rare — it needs
            # >360 frames or >5 GB inside 15 minutes from one telescope — but say so
            # rather than silently producing the duplicate stacks this exists to prevent.
            if len(group) > max_files or group_mb > max_total_mb:
                emit(
                    status="split",
                    chunk_key=group.chunk_key,
                    telescope_id=group.telescope_id,
                    n_files=len(group),
                    total_mb=group_mb,
                )

            for path, size_bytes in zip(group.paths, sizes):
                upload_one(path, size_bytes)
            close_session()

        return report

    def _upload_with_retry(self, token: str, path: Path, retries: int) -> dict[str, Any]:
        """:meth:`upload_raw_file` with backoff on transient failures only.

        4xx responses are the server's verdict on the file (or the session) and are
        re-raised immediately — retrying them would just repeat the rejection.
        """
        last: BaseException | None = None
        for attempt in range(retries + 1):
            try:
                return self.upload_raw_file(token, path)
            except CrowdSkyError as exc:
                if exc.status_code is None or exc.status_code < 500:
                    raise
                last = exc
            except OSError as exc:  # connection reset, timeout, unreadable file
                last = exc
            if attempt < retries:
                time.sleep(2**attempt)
        raise CrowdSkyError(f"CrowdSky upload of {path.name} failed after {retries} retries: {last}")

    def my_stacks(self, object_name: str | None = None) -> list[dict[str, Any]]:
        """Your own stacked frames (HTTP Basic, not the API key).

        Useful before an upload: the ``chunk_key`` values here are what
        :meth:`finalize_upload` dedups against, so you can skip frames whose chunk is
        already stacked instead of uploading them and having the job skipped.

        :param object_name: Optional exact-match filter on ``object_name``.
        """
        data = self._get("my_stacks.php", basic=True, object=object_name).json()
        return data if isinstance(data, list) else []

    # --- Convenience ---------------------------------------------------------

    def sky_coverage(self):
        """Return the public Norder-7 sky-coverage feed as an ``astropy.table.Table``.

        Public (no key required). One row per (HEALPix RING tile, filter) with
        cumulative exposure and last-observed time.
        """
        from astropy.io import ascii as _ascii

        resp = self._get("sky_coverage.php")
        text = resp.text if hasattr(resp, "text") else resp.content.decode("utf-8")
        return _ascii.read(text, format="ecsv")


def _reject_reason(path: Path) -> str | None:
    """Why the server would refuse this file, decided locally. ``None`` means send it.

    Cheap checks only — extension, existence, size. Header validity (``DATE-OBS``, FITS
    magic) is the server's call; we don't parse FITS here to keep astropy off the upload
    path.
    """
    if path.suffix.lower() not in RAW_EXTENSIONS:
        return f"not a raw FITS file (expected one of {', '.join(RAW_EXTENSIONS)})"
    if not path.is_file():
        return "file not found"
    size = path.stat().st_size
    if size == 0:
        return "file is empty"
    if size > MAX_FILE_BYTES:
        return f"{size / _MB:.1f} MB exceeds the {MAX_FILE_BYTES // _MB} MB per-file limit"
    return None


# Back-compat alias: the code lifted from CrowdSci referred to CrowdSkyClient.
CrowdSkyClient = Client
