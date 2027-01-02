"""Tests around the antenna screens of the cublet flow"""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple

import numpy as np
import pytest
from africanus.coordinates import lm_to_radec
from astropy.coordinates import SkyCoord
from astropy.io import fits
from astropy.wcs import WCS
from casacore.tables import table
from eye_patch.naming import FITSMaskNames

from flint.cublet.islands import CubletRegion
from flint.cublet.screens import (
    AntennaScreens,
    ScreenOptions,
    interval_chunks,
    load_sky_components,
    predict_terms,
    screen_basis,
    solve_and_subtract_screens,
    write_island_gains,
    write_phase_h5parm,
)
from flint.imager.wsclean import _resolve_wsclean_key_value_to_cli_str
from flint.ms import MS

NUM_ANTENNAS = 36


class Simulated(NamedTuple):
    ms: MS
    source_list: Path
    screens: AntennaScreens
    lm: np.ndarray


def _simulated_uvw(tab: table, positions: np.ndarray, dec: float) -> np.ndarray:
    """The packaged measurement set has no baselines recorded"""
    times = tab.getcol("TIME")
    baselines = (
        positions[tab.getcol("ANTENNA1")] - positions[tab.getcol("ANTENNA2")]
    ).T
    hour_angle = (
        (times - times[0]) * 7.292e-5
        - 0.3
        - np.arctan2(positions[0, 1], positions[0, 0])
    )
    sin_ha, cos_ha = np.sin(hour_angle), np.cos(hour_angle)
    radial = cos_ha * baselines[0] - sin_ha * baselines[1]
    return np.stack(
        [
            sin_ha * baselines[0] + cos_ha * baselines[1],
            np.cos(dec) * baselines[2] - np.sin(dec) * radial,
            np.sin(dec) * baselines[2] + np.cos(dec) * radial,
        ],
        axis=1,
    )


@pytest.fixture
def simulated(ms_example, tmp_path) -> Simulated:
    """Eight sources, seen through a different gradient over each antenna and time"""
    rng = np.random.default_rng(1)
    with table(f"{ms_example}/FIELD", ack=False) as tab:
        phase_centre = np.squeeze(tab.getcol("PHASE_DIR"))
    with table(f"{ms_example}/SPECTRAL_WINDOW", ack=False) as tab:
        frequency = np.squeeze(tab.getcol("CHAN_FREQ"))
    with table(f"{ms_example}/ANTENNA", ack=False) as tab:
        names, positions = np.array(tab.getcol("NAME")), tab.getcol("POSITION")

    lines = [
        "Format = Name, Type, Ra, Dec, I, SpectralIndex, LogarithmicSI, ReferenceFrequency='887500000', MajorAxis, MinorAxis, Orientation"
    ]
    lm = rng.uniform(-0.012, 0.012, (8, 2))
    for idx, radec in enumerate(lm_to_radec(lm, phase_centre)):
        sky = SkyCoord(*radec, unit="rad")
        ra = sky.ra.to_string("hourangle", sep=":", precision=6)
        dec = sky.dec.to_string("deg", sep=".", precision=6)
        lines.append(
            f"s0c{idx},POINT,{ra},{dec},{5 / (idx + 1)},[0.0],false,887500000,,,"
        )
    source_list = tmp_path / "sky-sources.txt"
    source_list.write_text("\n".join(lines) + "\n")

    sky = load_sky_components(
        source_list, phase_centre=phase_centre, frequency=frequency
    )
    radius = float(np.linalg.norm(sky.lm, axis=1).max())
    with table(str(ms_example), ack=False, readonly=False) as tab:
        times, row_times = np.unique(tab.getcol("TIME"), return_inverse=True)
        coefficients = rng.normal(0, 0.5, (len(times), NUM_ANTENNAS, 3))
        uvw = _simulated_uvw(tab=tab, positions=positions, dec=phase_centre[1])
        data = np.zeros_like(tab.getcol("DATA"))
        for idx in range(len(times)):
            rows = row_times == idx
            data[rows] = predict_terms(
                uvw=uvw[rows],
                frequency=frequency,
                sky=sky,
                basis=screen_basis(sky.lm, order=1, radius=radius),
                coefficients=coefficients[idx],
                ant1=tab.getcol("ANTENNA1")[rows],
                ant2=tab.getcol("ANTENNA2")[rows],
            )[..., :1] * np.array([1, 0, 0, 1])
        tab.putcol("UVW", uvw)
        tab.putcol("DATA", data)
        tab.putcol("FLAG", np.zeros(data.shape, dtype=bool))
        tab.putcol("WEIGHT", np.ones((len(data), 4), dtype=np.float32))

    return Simulated(
        ms=MS(path=Path(ms_example), column="DATA"),
        source_list=source_list,
        screens=AntennaScreens(
            coefficients=coefficients,
            times=times,
            order=1,
            radius=radius,
            phase_centre=phase_centre,
            frequency=float(frequency.mean()),
            antenna_names=names,
            antenna_positions=positions,
        ),
        lm=sky.lm,
    )


def test_solve_and_subtract_screens(simulated, tmp_path) -> None:
    """The screens put in are found, nothing is left, and the data are not touched"""
    with table(str(simulated.ms.path), ack=False) as tab:
        before = tab.getcol("DATA")

    ms, screens_path = solve_and_subtract_screens(
        ms=simulated.ms,
        source_list=simulated.source_list,
        output_column="RESIDUAL",
        output_screens=tmp_path / "screens.npz",
        screen_options=ScreenOptions(screen_interval=5.0),
    )

    assert ms.column == "RESIDUAL"
    with table(str(ms.path), ack=False) as tab:
        crosses = tab.getcol("ANTENNA1") != tab.getcol("ANTENNA2")
        residual = tab.getcol("RESIDUAL")[crosses]
        assert np.array_equal(tab.getcol("DATA"), before)
    assert np.abs(before).max() > 1
    assert np.abs(residual).max() < 1e-4

    found = AntennaScreens.load(screens_path)
    assert np.allclose(found.times, simulated.screens.times)
    difference = found.coefficients - simulated.screens.coefficients
    # No baseline sees what is common to all antennas
    difference -= difference.mean(axis=1, keepdims=True)
    assert np.abs(difference).max() < 1e-4


def test_solve_on_cluster(simulated, tmp_path) -> None:
    """The same is found when the intervals are solved in other processes"""
    from dask.distributed import Client, LocalCluster

    with (
        LocalCluster(
            n_workers=2, threads_per_worker=1, dashboard_address=None
        ) as cluster,
        Client(cluster) as client,
    ):
        ms, _ = solve_and_subtract_screens(
            ms=simulated.ms,
            source_list=simulated.source_list,
            output_column="RESIDUAL",
            output_screens=tmp_path / "screens.npz",
            screen_options=ScreenOptions(screen_interval=5.0),
            dask_client=client,
        )

    with table(str(ms.path), ack=False) as tab:
        crosses = tab.getcol("ANTENNA1") != tab.getcol("ANTENNA2")
        assert np.abs(tab.getcol("RESIDUAL")[crosses]).max() < 1e-4


def test_solve_ignores_flagged(simulated, tmp_path) -> None:
    """Flagged and missing data do not reach the solution"""
    with table(str(simulated.ms.path), ack=False, readonly=False) as tab:
        data, flag = tab.getcol("DATA"), tab.getcol("FLAG")
        data[::7, 10:20] = 1e4
        flag[::7, 10:20] = True
        data[::5, 30] = np.nan
        tab.putcol("DATA", data)
        tab.putcol("FLAG", flag)

    _, screens_path = solve_and_subtract_screens(
        ms=simulated.ms,
        source_list=simulated.source_list,
        output_column="RESIDUAL",
        output_screens=tmp_path / "screens.npz",
        screen_options=ScreenOptions(screen_interval=5.0),
    )
    difference = (
        AntennaScreens.load(screens_path).coefficients - simulated.screens.coefficients
    )
    difference -= difference.mean(axis=1, keepdims=True)
    assert np.abs(difference).max() < 1e-4


def test_solve_refuses_to_overwrite(simulated, tmp_path) -> None:
    with pytest.raises(ValueError, match="is the column that is read"):
        solve_and_subtract_screens(
            ms=simulated.ms,
            source_list=simulated.source_list,
            output_column="DATA",
            output_screens=tmp_path / "screens.npz",
            screen_options=ScreenOptions(),
        )


def test_h5parm_matches_dp3(simulated, tmp_path) -> None:
    """DP3 takes the gains of a direction back out of data that only holds it"""
    pytest.importorskip("dp3")
    from flint.dp3 import dp3_applycal

    screens = simulated.screens
    lm = simulated.lm[[3]]
    phases = screens.phases(lm=lm)[..., 0]
    with table(str(simulated.ms.path), ack=False, readonly=False) as tab:
        row_times = np.unique(tab.getcol("TIME"), return_inverse=True)[1]
        gains = np.exp(1j * phases)
        baseline_gains = gains[row_times, tab.getcol("ANTENNA1")] * np.conj(
            gains[row_times, tab.getcol("ANTENNA2")]
        )
        data = np.ones_like(tab.getcol("DATA")) * baseline_gains[:, None, None]
        tab.putcol("DATA", data)
    h5parm = write_phase_h5parm(
        screens=screens,
        radec=lm_to_radec(lm, screens.phase_centre)[0],
        output=tmp_path / "gains.h5",
    )

    ms = dp3_applycal(simulated.ms, h5parm=h5parm, output_column="CORRECTED")

    assert np.abs(data - 1).max() > 0.5
    with table(str(ms.path), ack=False) as tab:
        assert np.allclose(tab.getcol("CORRECTED"), 1, atol=1e-5)


def test_write_island_gains(simulated, tmp_path) -> None:
    """The facet covers the whole window of the island"""
    ra, dec = np.rad2deg(simulated.screens.phase_centre)
    wcs = WCS(naxis=2)
    wcs.wcs.ctype = ["RA---SIN", "DEC--SIN"]
    wcs.wcs.crval = [ra, dec]
    wcs.wcs.crpix = [300.0, -200.0]
    wcs.wcs.cdelt = [-2.5 / 3600, 2.5 / 3600]
    mask_fits = tmp_path / "island.mask.fits"
    fits.writeto(mask_fits, np.ones((64, 64), np.float32), header=wcs.to_header())
    region = CubletRegion(
        idx=1,
        centre=(32, 32),
        size=64,
        shift=("0h", "0d"),
        super_weight=0.1,
        peak=1.0,
        fits_mask=FITSMaskNames(mask_fits=mask_fits),
    )

    options = write_island_gains(
        screens=simulated.screens, region=region, output_dir=tmp_path / "gains"
    )

    polygon = options["facet_regions"].read_text().splitlines()[1]
    corners = np.array(
        polygon.split("(")[1].split(")")[0].split(","), dtype=float
    ).reshape(-1, 2)
    x, y = wcs.all_world2pix(corners, 0).T
    assert x.min() < 0 and y.min() < 0 and x.max() > 63 and y.max() > 63
    h5parm, soltab = options["apply_facet_solutions"]
    assert Path(h5parm).exists()
    command = _resolve_wsclean_key_value_to_cli_str(
        "apply_facet_solutions", (h5parm, soltab)
    )
    assert command.cmd == f"-apply-facet-solutions {h5parm} phase000"


def test_predict_terms(tmp_path) -> None:
    """The sum matches codex-africanus given one component at a time, with the gain of
    the exact position of each, for points and Gaussians"""
    from africanus.rime import wsclean_predict
    from crystalball.wsclean import import_from_wsclean

    source_list = tmp_path / "sources.txt"
    source_list.write_text(
        "Format = Name, Type, Ra, Dec, I, SpectralIndex, LogarithmicSI, ReferenceFrequency='9e8', MajorAxis, MinorAxis, Orientation\n"
        "a,POINT,12:00:30.0,-30.10.00.0,2.0,[0.5,-0.2],false,9e8,,,\n"
        "b,GAUSSIAN,12:00:30.1,-30.10.01.0,1.5,[-0.3,0.1],false,9e8,40.0,15.0,35.0\n"
        "c,GAUSSIAN,11:58:00.0,-29.40.00.0,1.0,[0.0,0.0],false,9e8,20.0,20.0,0.0\n"
    )
    rng = np.random.default_rng(2)
    phase_centre = np.deg2rad([180.0, -30.0])
    frequency = np.linspace(8e8, 1e9, 5)
    uvw = rng.normal(0, 800, (40, 3))
    ant1, ant2 = rng.integers(0, 6, (2, 40))
    coefficients = rng.normal(0, 1, (6, 6))
    sky = load_sky_components(source_list, phase_centre, frequency)
    basis = screen_basis(sky.lm, order=2, radius=0.01)

    expected = np.zeros((40, 5, 6), dtype=complex)
    model = import_from_wsclean(str(source_list))
    gains = np.exp(1j * coefficients @ basis.T)
    for idx in range(3):
        one = slice(idx, idx + 1)
        visibilities = wsclean_predict(
            uvw,
            sky.lm[one],
            model.source_type[one],
            model.flux[one],
            model.spi[one],
            model.log_poly[one],
            model.ref_freq[one],
            model.gauss_shape[one],
            frequency,
        )
        gain = gains[ant1, idx] * np.conj(gains[ant2, idx])
        expected += visibilities * gain[:, None, None] * basis[idx]

    found = predict_terms(uvw, frequency, sky, basis, coefficients, ant1, ant2)
    assert np.allclose(found, expected, rtol=1e-9, atol=1e-9)
    assert np.abs(found).max() > 1


def test_screen_basis() -> None:
    lm = np.array([[0.0, 0.0], [0.02, 0.01]])
    assert np.allclose(
        screen_basis(lm, order=2, radius=0.01),
        [[1, 0, 0, 0, 0, 0], [1, 2, 1, 4, 2, 1]],
    )


def test_interval_chunks() -> None:
    times = np.repeat(np.arange(6) * 10.0, 4)
    assert interval_chunks(times, interval=20.0) == (8, 8, 8)
    assert interval_chunks(times, interval=1e6) == (24,)
    with pytest.raises(ValueError, match="not in order of time"):
        interval_chunks(times[::-1], interval=20.0)
