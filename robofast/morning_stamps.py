"""The morning report's spectrum postage stamps (docs/morning_report.md,
"Plots"): ``stamps-<night>.png``, a grid of small cutouts of the night's
KiwiSpec frames, as legacy minerva-control's ``Plot_fits.py`` drew them
(101 px wide, a 5-95 % stretch, each titled by its file), so a glance
shows which fibers were lit and whether a frame is blank or saturated.

Which frames: the spectrograph's sidecars (``*.fits.json``, read by
:func:`robofast.morning.gather`) list what the night produced, so the
stamps follow them, not the raw directory: every science frame and the
first and last frame of each calibration kind, at most ``max_frames`` (the
science frames evenly sampled when there are more). Without sidecars, the
raw directories' ``<night>.*.fits`` files stand in.

Where: the KiwiSpec PC's data share (``--raw-dir``), read only. Its night
directories are named for the UTC date of the night's end while the files
carry the sequencer's night label (``n20261216/`` holds ``n20261215.*``),
and the afternoon's calibrations land in the night's own directory, so a
file is looked for in both ``<night>/`` and the next day's directory (and
``raw_dir`` itself).

Only the stamp's rows are read (one seek and one read of ``rows x NAXIS1``
pixels after the header), from either form of the raw file: SI Image's
``SIMPLE = F`` file of big-endian unsigned 16-bit pixels, or the legal
FITS file robofast rewrites it into (robofast/devices/kiwispec_fits.py).
The share goes over a tunnel, so all reads share a time budget; a frame not
found, unreadable, or not read within the budget is drawn as an empty
stamp that says why, listed in the notes, and the report goes out anyway.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

__all__ = ["Region", "choose_frames", "night_dirs", "read_stamp", "stamps_figure"]

BLOCK = 2880
CARD = 80
#: Calibration kinds (a sidecar's ``kind``, or a raw file name's second field).
CALIBRATIONS = frozenset({"bias", "dark", "flat", "thar", "arc"})
#: Bytes and dtype of a legal FITS BITPIX.
_BITPIX = {8: ">u1", 16: ">i2", 32: ">i4", 64: ">i8", -32: ">f4", -64: ">f8"}


@dataclass(frozen=True)
class Region:
    """The stamp: rows ``y0:y1`` and columns ``x0:x1`` (0-based numpy
    ``[y, x]``, end exclusive). The default holds one order's four MINERVA
    fiber traces mid-detector and nothing of its neighbours. Measured on
    n20261219.HIP10531.0007 at column 1000: T4 row 923, T3 ~938, T2 954,
    T1 969; the orders are ~74 rows apart (the next order down has T1 at
    895, the next up T4 at ~997) and the traces fall ~3.5 rows per 100
    columns, so rows 905:987 keep >= 8 rows clear of both neighbours across
    columns 950:1051 (the old 894:995 drew the next order's T1 along the
    bottom edge)."""

    y0: int = 905
    y1: int = 987
    x0: int = 950
    x1: int = 1051
    #: Rows to label on the stamps' left edge (the traces, at column 1000).
    labels: tuple[tuple[str, int], ...] = (("T4", 923), ("T3", 938), ("T2", 954), ("T1", 969))

    @classmethod
    def parse(cls, text: str) -> Region:
        """``"y0:y1,x0:x1"`` (labels kept only when the default region)."""
        try:
            ys, xs = text.split(",")
            y0, y1 = (int(v) for v in ys.split(":"))
            x0, x1 = (int(v) for v in xs.split(":"))
        except ValueError as exc:
            raise ValueError(f"stamp region {text!r}: want y0:y1,x0:x1") from exc
        if not (0 <= y0 < y1 and 0 <= x0 < x1):
            raise ValueError(f"stamp region {text!r}: empty or negative")
        r = cls(y0, y1, x0, x1)
        return r if r == cls() else cls(y0, y1, x0, x1, labels=())

    def __str__(self) -> str:
        return f"[{self.y0}:{self.y1}, {self.x0}:{self.x1}]"


def night_dirs(raw_dir: str | Path, night: str) -> list[Path]:
    """Where ``night``'s raw files may be: its own directory, the next
    UTC day's (module doc), and ``raw_dir`` itself."""
    root = Path(raw_dir)
    dirs = [root / night]
    try:
        nxt = datetime.strptime(night, "n%Y%m%d") + timedelta(days=1)
        dirs.append(root / nxt.strftime("n%Y%m%d"))
    except ValueError:
        pass
    return [*dirs, root]


def _kind_from_name(name: str) -> str:
    parts = name.split(".")
    second = parts[1].lower() if len(parts) > 2 else ""
    if "test" in name.lower():
        return "test"
    return second if second in CALIBRATIONS else "science"


def _even(items: list[Any], n: int) -> list[Any]:
    if n <= 0:
        return []
    if len(items) <= n:
        return items
    if n == 1:
        return [items[0]]
    step = (len(items) - 1) / (n - 1)
    return [items[round(i * step)] for i in range(n)]


def choose_frames(
    sidecars: list[dict[str, Any]],
    night: str,
    dirs: list[Path] = (),
    *,
    max_frames: int = 36,
    per_calibration: int = 2,
) -> list[dict[str, Any]]:
    """The frames to stamp (module doc): ``{"file", "kind", "object"}``
    in time order. Without sidecars, the files ``<night>.*.fits`` in
    ``dirs`` (listed, not read)."""
    frames: dict[str, dict[str, Any]] = {}
    for sc in sidecars:
        f = sc.get("file")
        if not f:
            continue
        name = Path(str(f)).name
        frames[name] = {
            "file": name,
            "kind": str(sc.get("kind") or _kind_from_name(name)).lower(),
            "object": sc.get("object"),
            "_t": str(sc.get("start_utc") or ""),
        }
    if not frames:
        for d in dirs[:2]:
            try:
                names = sorted(p.name for p in d.glob(f"{night}.*.fits"))
            except OSError:
                continue
            for name in names:
                parts = name.split(".")
                obj = parts[1] if len(parts) > 2 else None
                frames.setdefault(name, {"file": name, "kind": _kind_from_name(name),
                                         "object": obj, "_t": ""})  # fmt: skip
    ordered = sorted(frames.values(), key=lambda f: (f["_t"], f["file"]))
    by_kind: dict[str, list[dict[str, Any]]] = {}
    for f in ordered:
        by_kind.setdefault(f["kind"], []).append(f)
    cals: list[dict[str, Any]] = []
    for kind, fs in by_kind.items():
        if kind == "science":
            continue
        cals += _even(fs, per_calibration)  # 2: the first and the last
    cals = cals[:max_frames]
    science = _even(by_kind.get("science", []), max_frames - len(cals))
    keep = {id(f) for f in cals + science}
    return [{k: v for k, v in f.items() if k != "_t"} for f in ordered if id(f) in keep]


def read_stamp(path: str | Path, region: Region) -> tuple[dict[str, Any], np.ndarray]:
    """``(header cards, pixels)`` of ``region`` in a KiwiSpec frame (module
    doc), reading only the header and the region's rows."""
    from astropy.io import fits

    with open(path, "rb") as fh:
        head = b""
        while True:
            block = fh.read(BLOCK)
            if len(block) < BLOCK:
                raise ValueError("no END card in the header")
            head += block
            cards = [block[i : i + 8] for i in range(0, BLOCK, CARD)]
            if b"END     " in cards:
                break
            if len(head) > 200 * BLOCK:
                raise ValueError("header too long")
        header = fits.Header.fromstring(head.decode("ascii", "replace"))
        nx, ny = int(header["NAXIS1"]), int(header["NAXIS2"])
        bitpix = int(header["BITPIX"])
        legal = header.get("SIMPLE") is True
        if legal:
            if bitpix not in _BITPIX:
                raise ValueError(f"BITPIX {bitpix}")
            dtype = np.dtype(_BITPIX[bitpix])
        elif abs(bitpix) == 16:  # SI Image: unsigned 16-bit, whatever BITPIX says
            dtype = np.dtype(">u2")
        else:
            raise ValueError(f"non-standard file with BITPIX {bitpix}")
        y0, y1 = min(region.y0, ny), min(region.y1, ny)
        if y1 <= y0 or region.x0 >= nx:
            raise ValueError(f"stamp {region} outside the {nx} x {ny} frame")
        fh.seek(len(head) + y0 * nx * dtype.itemsize)
        need = (y1 - y0) * nx * dtype.itemsize
        body = fh.read(need)
        if len(body) < need:
            raise ValueError(f"truncated: {len(body)} of {need} bytes")
    rows = np.frombuffer(body, dtype=dtype).reshape(y1 - y0, nx)
    pix = rows[:, region.x0 : min(region.x1, nx)].astype(np.float64)
    if legal:
        pix = pix * float(header.get("BSCALE", 1)) + float(header.get("BZERO", 0))
    cards = {k: header.get(k) for k in ("IMAGETYP", "OBJECT", "EXPTIME") if k in header}
    return cards, pix


def _locate(name: str, dirs: list[Path]) -> Path | None:
    for d in dirs:
        p = d / name
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def _read_all(
    frames: list[dict[str, Any]], dirs: list[Path], region: Region, results: list[dict[str, Any]]
) -> None:
    """Read each frame's stamp into ``results`` (in a thread: module doc)."""
    for f in frames:
        r = dict(f)
        p = _locate(f["file"], dirs)
        if p is None:
            r["error"] = "not found"
        else:
            r["path"] = str(p)
            try:
                r["header"], r["pixels"] = read_stamp(p, region)
            except Exception as exc:  # any bad file: said, and the next one read
                r["error"] = f"unreadable ({type(exc).__name__}: {exc})"[:160]
        results.append(r)


def _is_test(r: dict[str, Any]) -> bool:
    imagetyp = str((r.get("header") or {}).get("IMAGETYP") or "")
    return "test" in r["file"].lower() or imagetyp.strip().lower() == "test"


def stamps_figure(
    sidecars: list[dict[str, Any]],
    night: str,
    raw_dir: str | Path,
    path: str | Path,
    *,
    region: Region | None = None,
    max_frames: int = 36,
    budget_s: float = 180.0,
) -> tuple[Path | None, dict[str, Any]]:
    """The stamps of ``night`` (module doc) to ``path``: the file (None if
    no frame was chosen) and what was done (``frames``, ``drawn``,
    ``region``, ``notes``: each frame skipped and why)."""
    from robofast.morning_plots import _save, plt  # matplotlib: the plots extra

    region = region or Region()
    dirs = night_dirs(raw_dir, night)
    frames = choose_frames(sidecars, night, dirs, max_frames=max_frames)
    info: dict[str, Any] = {"raw_dir": str(raw_dir), "region": str(region),
                            "frames": len(frames), "drawn": 0, "notes": []}  # fmt: skip
    if not frames:
        info["notes"].append(f"no spectrograph frames of {night}")
        return None, info
    results: list[dict[str, Any]] = []
    worker = threading.Thread(
        target=_read_all, args=(frames, dirs, region, results), daemon=True, name="stamps"
    )
    t0 = time.monotonic()
    worker.start()
    worker.join(budget_s)
    got = list(results)  # the worker may still append: a snapshot
    if worker.is_alive():
        info["notes"].append(
            f"the share did not answer within {budget_s:g} s: {len(got)} of"
            f" {len(frames)} frames read"
        )
    done = {r["file"] for r in got}
    got += [{**f, "error": "not read (time budget)"} for f in frames if f["file"] not in done]
    info["read_seconds"] = round(time.monotonic() - t0, 1)
    for r in got:
        if r.get("error"):
            info["notes"].append(f"{r['file']}: {r['error']}")
    info["drawn"] = sum(1 for r in got if "pixels" in r)
    info["test_frames"] = [r["file"] for r in got if _is_test(r)]

    n = len(got)
    ncol = min(n, 6)
    nrow = math.ceil(n / ncol)
    fig, axes = plt.subplots(
        nrow, ncol, figsize=(1.85 * ncol + 0.3, 2.05 * nrow + 0.6), squeeze=False,
        layout="constrained",
    )  # fmt: skip
    for ax in axes.flat[n:]:
        ax.axis("off")
    for i, (ax, r) in enumerate(zip(axes.flat, got, strict=False)):
        hdr = r.get("header") or {}
        what = str(hdr.get("OBJECT") or r.get("object") or "")
        imagetyp = str(hdr.get("IMAGETYP") or r.get("kind") or "")
        label = imagetyp if imagetyp.lower() == what.lower() or not what else f"{imagetyp} {what}"
        test = _is_test(r)
        name = r["file"].removesuffix(".fits")
        ax.set_title(
            f"{name}\n{'TEST ' if test and 'test' not in label.lower() else ''}{label}"[:80],
            fontsize=6,
            color="#c0392b" if test else "black",
        )
        ax.set_xticks([])
        if "pixels" in r:
            pix = r["pixels"]
            lo, hi = np.nanpercentile(pix, [5, 95]) if pix.size else (0, 1)
            ax.imshow(pix, cmap="gray", vmin=lo, vmax=hi if hi > lo else lo + 1,
                      origin="lower", interpolation="nearest", aspect="equal")  # fmt: skip
            if test:
                for side in ax.spines.values():
                    side.set_color("#c0392b")
                    side.set_linewidth(2)
        else:
            ax.set_facecolor("#eeeeee")
            ax.text(0.5, 0.5, r["error"].split(" (")[0], ha="center", va="center",
                    fontsize=7, transform=ax.transAxes, color="#c0392b")  # fmt: skip
        labels = [(t, y - region.y0) for t, y in region.labels if region.y0 <= y < region.y1]
        if i % ncol == 0 and labels and "pixels" in r:
            ax.set_yticks([y for _, y in labels], [t for t, _ in labels], fontsize=6)
        else:
            ax.set_yticks([])
    fig.suptitle(
        f"spectrograph frames, {night}: rows {region.y0}:{region.y1}, columns"
        f" {region.x0}:{region.x1}; 5-95% stretch; {info['drawn']} of {n} drawn"
        + ("; red = test frame" if info["test_frames"] else ""),
        fontsize=8,
    )
    return _save(fig, path), info
