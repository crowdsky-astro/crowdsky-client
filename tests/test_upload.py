"""Offline tests for raw-frame upload: Basic auth, per-chunk sessions, dedup, caps.

No network — a fake server records every call and lets each test decide what it says.
The behaviour under test is :meth:`Client.upload_raw_frames`: one upload session per
stacking chunk (finalized immediately so the worker can start), skipping chunks already
in the archive, and keeping the frames of one chunk out of two sessions.
"""

import pytest

from crowdsky_client import Client, CrowdSkyError, UploadReport
from test_chunks import write_fits

# The chunk key the server assigns to a default write_fits() frame.
CHUNK = "20260227.87_HP006478"
SCOPE = "S50_a3497936"


class _Resp:
    def __init__(self, payload=None, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _FakeServer:
    """Fake CrowdSky: upload sessions, an optional file cap, and a my_stacks archive."""

    def __init__(self, *, cap_files=None, on_file=None, existing=()):
        self.calls = []
        self.cap_files = cap_files
        self.on_file = on_file  # callable(filename, n_in_session) -> _Resp | None
        self.existing = list(existing)
        self._n = 0
        self.per_session = {}  # token -> [filenames]

    # --- read side (my_stacks) ---
    def get(self, url, params=None, timeout=None, stream=False, headers=None, auth=None):
        self.calls.append({"action": "my_stacks", "params": params, "auth": auth})
        return _Resp(self.existing)

    # --- write side (raw_upload) ---
    def post(self, url, params=None, data=None, files=None, auth=None, timeout=None):
        action = (params or {}).get("action")
        self.calls.append({"action": action, "data": dict(data or {}), "auth": auth})

        if action == "start":
            self._n += 1
            token = f"tok{self._n}"
            self.per_session[token] = []
            return _Resp({"session_token": token, "session_id": self._n})

        if action == "file":
            token = data["session_token"]
            name = files["file"][0]
            files["file"][1].read()
            if self.on_file is not None:
                override = self.on_file(name, len(self.per_session[token]))
                if override is not None:
                    return override
            if self.cap_files is not None and len(self.per_session[token]) >= self.cap_files:
                return _Resp({"error": "Upload limit reached: max files per upload."}, 409)
            self.per_session[token].append(name)
            return _Resp({"ok": True, "filename": name, "chunk_key": CHUNK,
                          "date_obs": "2026-02-27T21:58:46"})

        if action == "finalize":
            token = data["session_token"]
            return _Resp({"ok": True, "jobs": 1, "job_ids": [self._n],
                          "chunks": [CHUNK], "skipped": []})

        return _Resp({"error": "Unknown action."}, 400)

    def actions(self):
        return [c["action"] for c in self.calls]

    def sessions(self):
        return [v for v in self.per_session.values() if v]


def chunk(tmp_path, prefix, n, *, minute="21:58", telescope=SCOPE, nbytes=None):
    """n frames sharing one (chunk_key, telescope) group."""
    return [
        write_fits(
            tmp_path / f"{prefix}{i}.fit",
            date_obs=f"2026-02-27T{minute}:{i:02d}",
            telescope=telescope,
            nbytes=nbytes,
        )
        for i in range(n)
    ]


def _client(sess, **kw):
    kw.setdefault("username", "user")
    kw.setdefault("password", "pw")
    return Client(base_url="https://crowdsky.example", session=sess, **kw)


# --- Auth ------------------------------------------------------------------


def test_upload_sends_basic_auth_not_bearer(tmp_path):
    sess = _FakeServer()
    _client(sess, api_key="csk_should_not_be_used").upload_raw_frames(chunk(tmp_path, "a", 1))
    assert all(c["auth"] == ("user", "pw") for c in sess.calls)


def test_upload_without_login_raises():
    client = Client(api_key="csk_key", base_url="https://crowdsky.example", session=_FakeServer())
    with pytest.raises(CrowdSkyError, match="account login"):
        client.start_upload_session()


def test_login_falls_back_to_env(monkeypatch):
    monkeypatch.setenv("CROWDSKY_USERNAME", "env-user")
    monkeypatch.setenv("CROWDSKY_PASSWORD", "env-pw")
    sess = _FakeServer()
    Client(base_url="https://crowdsky.example", session=sess).start_upload_session()
    assert sess.calls[0]["auth"] == ("env-user", "env-pw")


# --- One session per chunk -------------------------------------------------


def test_each_chunk_gets_its_own_session_finalized_immediately(tmp_path):
    # Three chunks -> three start/finalize cycles, each closed before the next opens, so
    # the worker can begin stacking chunk 1 while chunk 3 is still uploading.
    frames = (
        chunk(tmp_path, "a", 2, minute="21:58")
        + chunk(tmp_path, "b", 2, minute="22:16")
        + chunk(tmp_path, "c", 2, minute="22:31")
    )
    sess = _FakeServer()
    report = _client(sess).upload_raw_frames(frames, check_existing=False)

    assert sess.actions() == ["start", "file", "file", "finalize"] * 3
    assert [len(s) for s in sess.sessions()] == [2, 2, 2]
    assert len(report.sessions) == 3
    assert report.n_uploaded == 6
    assert report.ok


def test_two_seestars_on_one_target_upload_as_separate_chunks(tmp_path):
    # Same 15 minutes, same tile, two serials: two groups, two sessions, two jobs.
    frames = chunk(tmp_path, "a", 2, telescope="S50_a3497936")
    frames += chunk(tmp_path, "b", 3, telescope="S50_98ac1c17")

    sess = _FakeServer()
    report = _client(sess).upload_raw_frames(frames, check_existing=False)

    assert len(report.sessions) == 2
    assert sorted(len(s) for s in sess.sessions()) == [2, 3]


def test_frames_of_one_chunk_never_span_two_sessions(tmp_path):
    frames = chunk(tmp_path, "a", 4) + chunk(tmp_path, "b", 4, minute="22:16")
    sess = _FakeServer()
    report = _client(sess).upload_raw_frames(frames, check_existing=False)

    by_session = {}
    for u in report.uploaded:
        by_session.setdefault(u["session_token"], set()).add(u["path"].name[0])
    assert all(len(prefixes) == 1 for prefixes in by_session.values())


def test_finalize_passes_scrub_and_overwrite_flags(tmp_path):
    sess = _FakeServer()
    _client(sess).upload_raw_frames(
        chunk(tmp_path, "a", 1), scrub_location=True, overwrite=True
    )
    final = [c for c in sess.calls if c["action"] == "finalize"][0]
    assert final["data"]["scrub_location"] == 1
    assert final["data"]["overwrite"] == 1


# --- Skipping what is already on the server --------------------------------


def test_skips_chunks_already_stacked_without_uploading(tmp_path):
    sess = _FakeServer(existing=[{"chunk_key": CHUNK, "telescope_id": SCOPE}])
    report = _client(sess).upload_raw_frames(chunk(tmp_path, "a", 3))

    assert report.n_uploaded == 0
    assert report.n_already_present == 3
    assert report.already_present == [
        {"chunk_key": CHUNK, "telescope_id": SCOPE, "n_files": 3}
    ]
    # Nothing was sent: only the my_stacks lookup happened.
    assert sess.actions() == ["my_stacks"]


def test_skip_is_telescope_aware(tmp_path):
    # The archive has this chunk from one Seestar; the other Seestar's frames of the
    # same 15 minutes are a different stack and must still upload.
    sess = _FakeServer(existing=[{"chunk_key": CHUNK, "telescope_id": "S50_a3497936"}])
    frames = chunk(tmp_path, "a", 2, telescope="S50_a3497936")
    frames += chunk(tmp_path, "b", 3, telescope="S50_98ac1c17")

    report = _client(sess).upload_raw_frames(frames)

    assert report.n_uploaded == 3
    assert report.n_already_present == 2
    assert [u["path"].name[0] for u in report.uploaded] == ["b", "b", "b"]


def test_null_telescope_matches_null_telescope(tmp_path):
    # my_stacks reports NULL telescope_id as None; frames without TELESCOP must match it
    # (the server's dedup uses the NULL-safe <=>).
    sess = _FakeServer(existing=[{"chunk_key": CHUNK, "telescope_id": None}])
    report = _client(sess).upload_raw_frames(chunk(tmp_path, "a", 2, telescope=None))
    assert report.n_uploaded == 0
    assert report.n_already_present == 2


def test_overwrite_uploads_even_when_already_present(tmp_path):
    sess = _FakeServer(existing=[{"chunk_key": CHUNK, "telescope_id": SCOPE}])
    report = _client(sess).upload_raw_frames(chunk(tmp_path, "a", 2), overwrite=True)

    assert report.n_uploaded == 2
    assert report.already_present == []
    # overwrite makes the pre-check pointless — the server replaces the stack anyway.
    assert "my_stacks" not in sess.actions()


def test_check_existing_false_skips_the_lookup(tmp_path):
    sess = _FakeServer(existing=[{"chunk_key": CHUNK, "telescope_id": SCOPE}])
    report = _client(sess).upload_raw_frames(chunk(tmp_path, "a", 2), check_existing=False)

    assert report.n_uploaded == 2
    assert "my_stacks" not in sess.actions()


def test_unknown_chunk_keys_are_never_skipped_as_existing(tmp_path):
    # A file we couldn't parse has chunk_key None; that must not match anything.
    bad = tmp_path / "bad.fit"
    bad.write_bytes(b"junk")
    sess = _FakeServer(existing=[{"chunk_key": None, "telescope_id": None}])
    report = _client(sess).upload_raw_frames([bad])
    assert report.n_uploaded == 1
    assert report.already_present == []


# --- Session caps ----------------------------------------------------------


def test_oversized_chunk_is_split_but_reported(tmp_path):
    # A chunk bigger than a whole session can't be kept intact; the run must say so
    # rather than silently queueing two half-depth stacks of the same 15 minutes.
    events = []
    sess = _FakeServer()
    report = _client(sess).upload_raw_frames(
        chunk(tmp_path, "a", 5), max_files=2, check_existing=False, progress=events.append
    )

    split = [e for e in events if e["status"] == "split"]
    assert len(split) == 1
    assert split[0]["chunk_key"] == CHUNK and split[0]["n_files"] == 5
    assert [len(s) for s in sess.sessions()] == [2, 2, 1]
    assert report.n_uploaded == 5


def test_oversized_chunk_splits_on_the_size_cap(tmp_path):
    sess = _FakeServer()
    frames = chunk(tmp_path, "a", 4, nbytes=1024 * 1024)
    report = _client(sess).upload_raw_frames(
        frames, max_total_mb=2.5, check_existing=False
    )
    assert report.n_uploaded == 4
    assert len(sess.sessions()) > 1


def test_server_409_rolls_over_to_a_new_session(tmp_path):
    # Client thinks the chunk fits; the server actually caps at 2. The 409 must roll
    # over and the frame must still land, not be lost.
    sess = _FakeServer(cap_files=2)
    report = _client(sess).upload_raw_frames(chunk(tmp_path, "a", 5), check_existing=False)

    assert report.n_uploaded == 5
    assert report.n_failed == 0
    assert [len(s) for s in sess.sessions()] == [2, 2, 1]


def test_409_on_a_fresh_session_is_reported_not_looped(tmp_path):
    sess = _FakeServer(on_file=lambda name, n: _Resp({"error": "Upload limit reached"}, 409))
    report = _client(sess).upload_raw_frames(chunk(tmp_path, "a", 2), check_existing=False)

    assert report.n_uploaded == 0
    assert report.n_failed == 2
    assert "409" in report.failed[0]["error"]
    assert report.sessions == []  # nothing landed, so nothing was finalized


# --- Local validation ------------------------------------------------------


def test_skips_non_fits_missing_and_empty(tmp_path):
    good = chunk(tmp_path, "a", 1)[0]
    jpg = tmp_path / "Light_M 81.jpg"
    jpg.write_bytes(b"\xff\xd8\xff")
    empty = tmp_path / "empty.fit"
    empty.write_bytes(b"")
    missing = tmp_path / "gone.fit"

    sess = _FakeServer()
    report = _client(sess).upload_raw_frames([good, jpg, empty, missing], check_existing=False)

    assert report.n_uploaded == 1
    reasons = {s["path"].name: s["reason"] for s in report.skipped}
    assert "not a raw FITS file" in reasons["Light_M 81.jpg"]
    assert reasons["empty.fit"] == "file is empty"
    assert reasons["gone.fit"] == "file not found"
    assert sess.actions().count("file") == 1


def test_skips_file_over_the_per_file_cap(tmp_path, monkeypatch):
    from crowdsky_client import client as client_mod

    monkeypatch.setattr(client_mod, "MAX_FILE_BYTES", 2 * 1024 * 1024)
    big = tmp_path / "big.fit"
    big.write_bytes(b"\0" * (3 * 1024 * 1024))

    report = _client(_FakeServer()).upload_raw_frames([big], check_existing=False)
    assert report.n_uploaded == 0
    assert report.skipped[0]["reason"] == "3.0 MB exceeds the 2 MB per-file limit"


# --- Failure handling ------------------------------------------------------


def test_one_bad_file_does_not_abort_the_run(tmp_path):
    frames = chunk(tmp_path, "a", 3)
    bad = frames[1].name

    sess = _FakeServer(
        on_file=lambda name, n: _Resp({"error": "FITS header missing DATE-OBS."}, 400)
        if name == bad
        else None
    )
    report = _client(sess).upload_raw_frames(frames, check_existing=False)

    assert report.n_uploaded == 2
    assert report.n_failed == 1
    assert "DATE-OBS" in report.failed[0]["error"]
    assert not report.ok
    assert len(report.sessions) == 1  # the surviving frames still got a job


def test_a_failed_chunk_does_not_stop_later_chunks(tmp_path):
    frames = chunk(tmp_path, "a", 2) + chunk(tmp_path, "b", 2, minute="22:16")
    sess = _FakeServer(
        on_file=lambda name, n: _Resp({"error": "bad frame"}, 400)
        if name.startswith("a")
        else None
    )
    report = _client(sess).upload_raw_frames(frames, check_existing=False)

    assert report.n_failed == 2
    assert report.n_uploaded == 2
    assert len(report.sessions) == 1


def test_5xx_is_retried_then_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    seen = {"n": 0}

    def on_file(name, n):
        seen["n"] += 1
        return _Resp({"error": "upstream hiccup"}, 502) if seen["n"] == 1 else None

    sess = _FakeServer(on_file=on_file)
    report = _client(sess).upload_raw_frames(
        chunk(tmp_path, "a", 1), retries=2, check_existing=False
    )
    assert report.n_uploaded == 1
    assert seen["n"] == 2


def test_4xx_is_not_retried(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    seen = {"n": 0}

    def on_file(name, n):
        seen["n"] += 1
        return _Resp({"error": "Invalid FITS file (bad header)."}, 400)

    sess = _FakeServer(on_file=on_file)
    report = _client(sess).upload_raw_frames(
        chunk(tmp_path, "a", 1), retries=3, check_existing=False
    )
    assert report.n_failed == 1
    assert seen["n"] == 1  # the server's verdict on the file — no point repeating it


def test_error_carries_status_code_and_server_message(tmp_path):
    sess = _FakeServer(on_file=lambda n, i: _Resp({"error": "Session expired."}, 404))
    client = _client(sess)
    token = client.start_upload_session()["session_token"]
    with pytest.raises(CrowdSkyError) as exc:
        client.upload_raw_file(token, chunk(tmp_path, "a", 1)[0])
    assert exc.value.status_code == 404
    assert "Session expired." in str(exc.value)


# --- Progress --------------------------------------------------------------


def test_progress_reports_grouping_chunk_starts_files_and_finalize(tmp_path):
    events = []
    frames = chunk(tmp_path, "a", 2) + chunk(tmp_path, "b", 1, minute="22:16")
    _client(_FakeServer()).upload_raw_frames(
        frames, check_existing=False, progress=events.append
    )

    assert [e["status"] for e in events] == [
        "grouped",
        "chunk_start", "uploaded", "uploaded", "finalized",
        "chunk_start", "uploaded", "finalized",
    ]
    assert events[0] == {"status": "grouped", "n_groups": 2, "n_files": 3}
    assert events[1]["chunk_key"] == CHUNK and events[1]["n_files"] == 2
    assert events[2]["index"] == 1 and events[2]["total"] == 3
    assert events[-1]["result"]["ok"] is True


# --- Report ----------------------------------------------------------------


def test_report_aggregates_across_sessions():
    report = UploadReport(
        uploaded=[{"size_bytes": 100}, {"size_bytes": 200}],
        already_present=[{"chunk_key": "a", "telescope_id": "T", "n_files": 5}],
        sessions=[
            {"job_ids": [1, 2], "chunks": ["a", "b"], "skipped": ["b"]},
            {"job_ids": [3], "chunks": ["c"], "skipped": []},
        ],
    )
    assert report.job_ids == [1, 2, 3]
    assert report.chunks == ["a", "b", "c"]
    assert report.skipped_chunks == ["b"]
    assert report.bytes_uploaded == 300
    assert report.n_already_present == 5
    assert report.ok


# --- my_stacks -------------------------------------------------------------


def test_my_stacks_uses_basic_auth():
    sess = _FakeServer(existing=[{"id": 1, "chunk_key": CHUNK}])
    rows = _client(sess).my_stacks(object_name="M 81")
    assert rows[0]["chunk_key"] == CHUNK
    assert sess.calls[0]["auth"] == ("user", "pw")
    assert sess.calls[0]["params"] == {"object": "M 81"}
