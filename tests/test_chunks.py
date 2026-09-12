"""Tests for local chunk-key computation.

These must agree with CrowdSky's ``computeChunkKey`` (``web/fits_utils.php``) exactly —
the key is a string the server also derives, and a mismatch would silently defeat the
chunk-aware session packing in :meth:`Client.upload_raw_frames`. The expected values
below were confirmed against the live server.
"""

import pytest

from crowdsky_client.chunks import (
    chunk_key_for,
    group_frames,
    read_frame_header,
    telescope_id_for,
)


def write_fits(
    path,
    *,
    date_obs="2026-02-27T21:58:46.374484",
    ra=149.55834,
    dec=69.181111,
    telescope="S50_a3497936",
    nbytes=None,
):
    from astropy.io import fits

    data = None
    if nbytes:
        import numpy as np

        data = np.zeros(nbytes, dtype=np.uint8)
    hdu = fits.PrimaryHDU(data=data)
    if date_obs is not None:
        hdu.header["DATE-OBS"] = date_obs
    if ra is not None:
        hdu.header["RA"] = ra
    if dec is not None:
        hdu.header["DEC"] = dec
    if telescope is not None:
        hdu.header["TELESCOP"] = telescope
    hdu.header["FILTER"] = "LP"
    hdu.writeto(path, overwrite=True)
    return path


def test_matches_the_servers_key_for_a_real_frame(tmp_path):
    # A real M 81 sub-frame: the live server assigned 20260227.87_HP006478.
    p = write_fits(tmp_path / "a.fit")
    assert chunk_key_for(p) == "20260227.87_HP006478"


def test_block_index_is_the_15_minute_block_of_the_utc_day(tmp_path):
    # 21:58:46 UTC -> 79126 s -> 79126 // 900 = 87; 22:00:41 -> 79241 -> 88.
    early = write_fits(tmp_path / "early.fit", date_obs="2026-02-27T21:58:46")
    late = write_fits(tmp_path / "late.fit", date_obs="2026-02-27T22:00:41")
    assert chunk_key_for(early).startswith("20260227.87_")
    assert chunk_key_for(late).startswith("20260227.88_")


def test_midnight_and_last_block_edges(tmp_path):
    first = write_fits(tmp_path / "first.fit", date_obs="2026-02-27T00:00:00")
    last = write_fits(tmp_path / "last.fit", date_obs="2026-02-27T23:59:59")
    assert chunk_key_for(first).startswith("20260227.00_")
    assert chunk_key_for(last).startswith("20260227.95_")


def test_date_obs_is_read_not_inferred_from_filename(tmp_path):
    # Seestar filenames carry *local* time; DATE-OBS is UTC. A CET frame named 22:59
    # is 21:59 UTC and belongs to block 87, not 91.
    p = write_fits(tmp_path / "Light_M 81_20260227-225915.fit", date_obs="2026-02-27T21:59:15")
    assert chunk_key_for(p).startswith("20260227.87_")


def test_trailing_z_is_accepted(tmp_path):
    plain = write_fits(tmp_path / "plain.fit", date_obs="2026-02-27T21:58:46")
    zulu = write_fits(tmp_path / "zulu.fit", date_obs="2026-02-27T21:58:46Z")
    assert chunk_key_for(zulu) == chunk_key_for(plain)


def test_no_coordinates_gives_the_bare_key(tmp_path):
    # Server omits the _HP suffix when RA/DEC are absent; such frames are excluded
    # from the sky-coverage feed.
    p = write_fits(tmp_path / "nocoord.fit", ra=None, dec=None)
    assert chunk_key_for(p) == "20260227.87"


@pytest.mark.parametrize("date_obs", [None, "", "not-a-date"])
def test_unusable_date_obs_gives_none(tmp_path, date_obs):
    p = write_fits(tmp_path / "bad.fit", date_obs=date_obs)
    assert chunk_key_for(p) is None


def test_unreadable_file_gives_none(tmp_path):
    p = tmp_path / "junk.fit"
    p.write_bytes(b"not a FITS file at all")
    assert chunk_key_for(p) is None


def test_header_can_be_passed_in_to_avoid_a_second_read(tmp_path):
    p = write_fits(tmp_path / "a.fit")
    header = read_frame_header(p)
    assert chunk_key_for(p, header=header) == "20260227.87_HP006478"


def test_telescope_id_reads_the_telescop_header(tmp_path):
    assert telescope_id_for(write_fits(tmp_path / "a.fit")) == "S50_a3497936"
    assert telescope_id_for(write_fits(tmp_path / "b.fit", telescope=None)) is None


# --- Grouping --------------------------------------------------------------


def test_group_frames_collects_frames_of_the_same_block(tmp_path):
    same = [
        write_fits(tmp_path / f"s{i}.fit", date_obs=f"2026-02-27T21:5{i}:00") for i in range(3)
    ]
    other = write_fits(tmp_path / "o.fit", date_obs="2026-02-27T22:05:00")

    groups = {g.chunk_key: g for g in group_frames(same + [other])}
    assert len(groups) == 2
    assert sorted(p.name for p in groups["20260227.87_HP006478"].paths) == [
        "s0.fit", "s1.fit", "s2.fit"
    ]
    assert [p.name for p in groups["20260227.88_HP006478"].paths] == ["o.fit"]


def test_group_frames_separates_different_tiles(tmp_path):
    m81 = write_fits(tmp_path / "m81.fit")
    elsewhere = write_fits(tmp_path / "far.fit", ra=10.0, dec=-20.0)
    assert len(group_frames([m81, elsewhere])) == 2  # same block, different tile


def test_two_seestars_on_one_target_stay_separate_groups(tmp_path):
    # Same 15-min block, same tile, different serial: CrowdSky stacks these separately
    # (GROUP BY chunk_key, fits_telescope_id) and so must we.
    a = [write_fits(tmp_path / f"a{i}.fit", telescope="S50_a3497936") for i in range(2)]
    b = [write_fits(tmp_path / f"b{i}.fit", telescope="S50_98ac1c17") for i in range(3)]

    groups = group_frames(a + b)
    assert len(groups) == 2
    assert {g.chunk_key for g in groups} == {"20260227.87_HP006478"}  # one chunk key...
    assert {g.telescope_id for g in groups} == {"S50_a3497936", "S50_98ac1c17"}
    assert sorted(len(g) for g in groups) == [2, 3]


def test_group_key_is_chunk_and_telescope(tmp_path):
    group = group_frames([write_fits(tmp_path / "a.fit")])[0]
    assert group.key == ("20260227.87_HP006478", "S50_a3497936")
    assert group.label() == "20260227.87_HP006478/S50_a3497936"


def test_missing_telescope_groups_under_none(tmp_path):
    frames = [write_fits(tmp_path / f"n{i}.fit", telescope=None) for i in range(2)]
    groups = group_frames(frames)
    assert len(groups) == 1
    assert groups[0].telescope_id is None


def test_ungroupable_files_collect_into_a_trailing_group(tmp_path):
    good = write_fits(tmp_path / "good.fit")
    bad1 = tmp_path / "bad1.fit"
    bad1.write_bytes(b"junk")
    bad2 = tmp_path / "bad2.fit"
    bad2.write_bytes(b"junk")

    groups = group_frames([good, bad1, bad2])
    assert [g.chunk_key for g in groups] == ["20260227.87_HP006478", None]
    assert len(groups[-1]) == 2  # both unknowns in one session, server decides
