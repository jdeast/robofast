"""The morning report's spectrum postage stamps (robofast/morning_stamps.py;
docs/morning_report.md, "Plots"). Synthetic frames in tmp_path: no share."""

from __future__ import annotations

import json
import sys
import threading

import numpy as np
import pytest

from robofast.devices.kiwispec_fits import write_si_raw
from robofast.morning import main
from robofast.morning_stamps import Region, choose_frames, night_dirs, read_stamp

NIGHT = "n20261215"
#: A small detector, and a stamp in it with two traces (rows 20 and 30).
NY, NX = 60, 70
REGION = "10:41,5:36"


def frame(seed: int, traces=(20, 30)) -> np.ndarray:
    rng = np.random.default_rng(seed)
    pix = rng.integers(500, 520, size=(NY, NX)).astype(np.uint16)
    for y in traces:
        pix[y] = 5000
    return pix


def write_legal(path, pixels, cards) -> None:
    from astropy.io import fits

    hdu = fits.PrimaryHDU(pixels.astype(np.uint16))  # BITPIX 16, BZERO 32768
    for k, v in cards.items():
        hdu.header[k] = v
    hdu.writeto(path)


def test_read_stamp_reads_both_raw_and_legal_files(tmp_path):
    pix = frame(1)
    write_si_raw(tmp_path / "raw.fits", pix, {"IMAGETYP": "science", "OBJECT": "HIP1"})
    write_legal(tmp_path / "legal.fits", pix, {"IMAGETYP": "dark", "OBJECT": "Dark"})
    region = Region.parse(REGION)
    for name, kind in (("raw.fits", "science"), ("legal.fits", "dark")):
        cards, got = read_stamp(tmp_path / name, region)
        assert cards["IMAGETYP"] == kind
        assert got.shape == (31, 31)
        np.testing.assert_array_equal(got, pix[10:41, 5:36])


def test_region_parse():
    assert Region.parse("905:987,950:1051") == Region()  # the default, labelled
    r = Region.parse(REGION)
    assert (r.y0, r.y1, r.x0, r.x1, r.labels) == (10, 41, 5, 36, ())
    for bad in ("10:5,0:3", "1:2", "a:b,c:d"):
        with pytest.raises(ValueError):
            Region.parse(bad)


def test_night_dirs_include_the_next_utc_day(tmp_path):
    assert night_dirs(tmp_path, "n20261231") == [
        tmp_path / "n20261231",
        tmp_path / "n20270101",
        tmp_path,
    ]


def test_choose_frames_caps_and_keeps_each_calibration_kinds_ends():
    sc = [{"file": f"{NIGHT}.Bias.{i:04d}.fits", "kind": "bias", "object": "Bias",
           "start_utc": f"2026-12-15T23:{i:02d}:00+00:00"} for i in range(10)]  # fmt: skip
    sc += [{"file": f"{NIGHT}.HIP{i}.{100 + i:04d}.fits", "kind": "science",
            "start_utc": f"2026-12-16T0{i // 10}:{i % 10:02d}:00+00:00"}
           for i in range(50)]  # fmt: skip
    got = choose_frames(sc, NIGHT, max_frames=12)
    files = [f["file"] for f in got]
    assert len(got) == 12
    assert [f for f in files if ".Bias." in f] == [
        f"{NIGHT}.Bias.0000.fits",
        f"{NIGHT}.Bias.0009.fits",
    ]
    sci = [f for f in files if ".HIP" in f]
    assert sci[0] == f"{NIGHT}.HIP0.0100.fits" and sci[-1] == f"{NIGHT}.HIP49.0149.fits"


def write_night(tmp_path):
    """The KiwiSpec share as it is (12-16): ``n20261215``'s afternoon bias
    sits in ``n20261215/`` but its night's frames in ``n20261216/`` (the
    directory is the UTC date, the prefix the sequencer's night), next to a
    frame of the next night that no sidecar names; one sidecar's file is
    missing, one truncated."""
    raw = tmp_path / "raw"
    (raw / "n20261215").mkdir(parents=True)
    (raw / "n20261216").mkdir()
    sidecars = tmp_path / "data" / "minerva" / "kiwispec" / NIGHT
    sidecars.mkdir(parents=True)
    frames = [
        ("n20261215", "Bias.0001", "bias", "Bias", "2026-12-15T23:00:00", ()),
        ("n20261216", "HIP10531.0002", "science", "HIP10531", "2026-12-16T03:00:00", (20, 30)),
        ("n20261216", "fibhunt-T1.test.0003", "test", "fibhunt", "2026-12-16T04:00:00", (20,)),
        (None, "HIP7170.0004", "science", "HIP7170", "2026-12-16T05:00:00", ()),  # missing
        ("n20261216", "HIP9724.0005", "science", "HIP9724", "2026-12-16T06:00:00", (30,)),
    ]
    for i, (d, stem, kind, obj, t, traces) in enumerate(frames):
        name = f"{NIGHT}.{stem}.fits"
        (sidecars / f"{name}.json").write_text(json.dumps(
            {"file": name, "kind": kind, "object": obj, "start_utc": t + "+00:00",
             "night": NIGHT}))  # fmt: skip
        if d is not None:
            imagetyp = "test" if kind == "test" else kind
            write_si_raw(raw / d / name, frame(i, traces), {"IMAGETYP": imagetyp, "OBJECT": obj})
    # Truncated: the header and a few rows only.
    bad = raw / "n20261216" / f"{NIGHT}.HIP9724.0005.fits"
    bad.write_bytes(bad.read_bytes()[: 2880 * 2 + 200])
    # The next night's frame, which no sidecar of n20261215 names.
    write_si_raw(raw / "n20261216" / "n20261216.Bias.0001.fits", frame(9), {"IMAGETYP": "bias"})
    return raw


def test_regression_20261216_stamps_follow_the_sidecars_across_dirs(tmp_path):
    """JDE 12-12: the morning report shows legacy's spectrum stamps. The raw
    directory is named for the UTC date, the files for the sequencer's
    night: the stamps come from both directories, chosen by the sidecars;
    a missing and an unreadable file are skipped with a note and the
    report still goes out, with the stamps attached."""
    pytest.importorskip("matplotlib")
    raw = write_night(tmp_path)
    before = sorted((p.relative_to(raw), p.stat().st_mtime_ns) for p in raw.rglob("*"))
    got = tmp_path / "sent.json"
    notifier = tmp_path / "notifier.json"
    argv = [sys.executable, "-c", f"import sys; open({str(got)!r}, 'w').write(sys.stdin.read())"]
    notifier.write_text(json.dumps({"sinks": {"cmd": {"type": "command", "argv": argv}}}))
    out = tmp_path / "reports"
    args = ["--night", NIGHT, "--data-root", str(tmp_path / "data"), "--out", str(out),
            "--raw-dir", str(raw), "--stamp-region", REGION,
            "--notifier", str(notifier)]  # fmt: skip
    assert main(args) == 0
    png = out / f"stamps-{NIGHT}.png"
    assert png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    rep = json.loads((out / f"report-{NIGHT}.json").read_text())
    st = rep["plots"]["stamps"]
    assert st["frames"] == 5 and st["drawn"] == 3
    assert st["test_frames"] == [f"{NIGHT}.fibhunt-T1.test.0003.fits"]
    assert st["notes"][0] == f"{NIGHT}.HIP7170.0004.fits: not found"
    assert st["notes"][1].startswith(
        f"{NIGHT}.HIP9724.0005.fits: unreadable (ValueError: truncated"
    )
    assert len(st["notes"]) == 2  # the next night's file is not chosen
    md = (out / f"report-{NIGHT}.md").read_text()
    assert f"![stamps-{NIGHT}](stamps-{NIGHT}.png)" in md
    assert "Spectrum stamps: 3 of 5 frames (rows/columns [10:41, 5:36])" in md
    assert f"- {NIGHT}.HIP7170.0004.fits: not found" in md
    sent = json.loads(got.read_text())
    assert f"stamps-{NIGHT}.png" in [p.rsplit("/", 1)[1] for p in sent["attachments"]]
    # Read only: the share is as it was.
    assert sorted((p.relative_to(raw), p.stat().st_mtime_ns) for p in raw.rglob("*")) == before


def test_without_sidecars_the_raw_files_stand_in(tmp_path):
    pytest.importorskip("matplotlib")
    from robofast.morning_stamps import stamps_figure

    raw = write_night(tmp_path)
    png, info = stamps_figure([], NIGHT, raw, tmp_path / "s.png", region=Region.parse(REGION))
    assert png is not None
    # The four files of n20261215 on the share (not the next night's).
    assert info["frames"] == 4 and info["drawn"] == 3


def test_a_share_that_hangs_does_not_hold_the_report(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    from robofast import morning_stamps

    raw = write_night(tmp_path)
    release = threading.Event()
    real = morning_stamps.read_stamp
    calls = []

    def hang(path, region):
        calls.append(path)
        if len(calls) > 1:
            release.wait(30)
        return real(path, region)

    monkeypatch.setattr(morning_stamps, "read_stamp", hang)
    try:
        png, info = morning_stamps.stamps_figure(
            [], NIGHT, raw, tmp_path / "s.png", region=Region.parse(REGION), budget_s=0.5
        )
    finally:
        release.set()
    assert png is not None and info["drawn"] == 1
    assert info["notes"][0] == "the share did not answer within 0.5 s: 1 of 4 frames read"
    assert sum("not read (time budget)" in n for n in info["notes"]) == 3


def test_without_raw_dir_no_stamps(tmp_path):
    pytest.importorskip("matplotlib")
    write_night(tmp_path)
    out = tmp_path / "reports"
    assert main(["--night", NIGHT, "--data-root", str(tmp_path / "data"), "--out", str(out)]) == 0
    assert not (out / f"stamps-{NIGHT}.png").exists()
    assert "stamps" not in json.loads((out / f"report-{NIGHT}.json").read_text())["plots"]


def test_regression_20261220_the_default_stamp_holds_one_order_only():
    """JDE 12-20: the stamps were too tall and showed the next order's T1
    along the bottom edge. Trace rows measured on n20261219.HIP10531.0007
    (column 1000): this order T4 923, T2 954, T1 969; next order down T1
    895; next order up T4 ~997; slope -3.5 rows per 100 columns."""
    r = Region()

    def row(at_1000: float, col: int) -> float:
        return at_1000 - 0.035 * (col - 1000)

    for col in (r.x0, r.x1 - 1):
        for own in (923, 938, 954, 969):
            assert r.y0 + 8 <= row(own, col) < r.y1 - 8
        assert row(895, col) + 2 < r.y0  # next order's T1 (trace half-width ~2)
        assert row(997, col) - 2 >= r.y1  # next order's T4
    assert [y for _, y in r.labels] == [923, 938, 954, 969]
