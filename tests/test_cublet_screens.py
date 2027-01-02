"""Tests around the antenna screens of the cublet flow"""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple

import astropy.units as u
import numpy as np
import pytest
from africanus.coordinates import lm_to_radec
from astropy.coordinates import SkyCoord
from astropy.io import fits
from astropy.wcs import WCS
from capn_crunch import create_options_from_parser
from casacore.tables import table
from eye_patch.naming import FITSMaskNames

from flint.coadd.linmos import compute_pb_rotation_alpha
from flint.cublet.islands import CubletRegion
from flint.cublet.pointing import LogBeam, SolvedBeam, find_pointing
from flint.cublet.screens import (
    AntennaScreens,
    ScreenOptions,
    SkyComponents,
    earth_rotation_change,
    get_channel_widths,
    load_sky_components,
    predict_terms,
    screen_basis,
    solve_and_subtract_screens,
    split_times,
    write_island_gains,
    write_phase_h5parm,
)
from flint.imager.wsclean import _resolve_wsclean_key_value_to_cli_str
from flint.misc.holo import load_beam_response, sample_beam_response
from flint.misc.inject_pointing import (
    InjectPointingOptions,
    recover_pointing,
)
from flint.misc.inject_pointing import get_parser as get_injection_parser
from flint.ms import MS, get_freqs_from_ms, get_pol_axis_as_rad

NUM_ANTENNAS = 36


class Simulated(NamedTuple):
    ms: MS
    source_list: Path
    screens: AntennaScreens
    lm: np.ndarray


def uvw_of(baselines: np.ndarray, hour_angle: np.ndarray, dec: float) -> np.ndarray:
    """Baselines of shape (3, row) fixed to the Earth, as seen from a declination"""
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
    return uvw_of(baselines, hour_angle=hour_angle, dec=dec)


def smearing_of(ms_path: Path, uvw: np.ndarray, interval: np.ndarray) -> dict:
    """What the solver takes the data to be smeared by"""
    with table(f"{ms_path}/FIELD", ack=False) as tab:
        dec = np.squeeze(tab.getcol("PHASE_DIR"))[1]
    return {
        "channel_width": get_channel_widths(MS(path=Path(ms_path))),
        "uvw_change": earth_rotation_change(uvw, interval, declination=dec),
    }


def write_sources(path: Path, lm: np.ndarray, phase_centre: np.ndarray) -> Path:
    """Points of 5 Jy, 5/2 Jy, 5/3 Jy and so on"""
    lines = [
        "Format = Name, Type, Ra, Dec, I, SpectralIndex, LogarithmicSI, ReferenceFrequency='887500000', MajorAxis, MinorAxis, Orientation"
    ]
    for idx, radec in enumerate(lm_to_radec(lm, phase_centre)):
        sky = SkyCoord(*radec, unit="rad")
        ra = sky.ra.to_string("hourangle", sep=":", precision=6)
        dec = sky.dec.to_string("deg", sep=".", precision=6)
        lines.append(
            f"s0c{idx},POINT,{ra},{dec},{5 / (idx + 1)},[0.0],false,887500000,,,"
        )
    path.write_text("\n".join(lines) + "\n")
    return path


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

    source_list = write_sources(
        tmp_path / "sky-sources.txt", rng.uniform(-0.012, 0.012, (8, 2)), phase_centre
    )

    sky = load_sky_components(
        source_list, phase_centre=phase_centre, frequency=frequency
    )
    radius = float(np.linalg.norm(sky.lm, axis=1).max())
    with table(str(ms_example), ack=False, readonly=False) as tab:
        times, row_times = np.unique(tab.getcol("TIME"), return_inverse=True)
        coefficients = 1j * rng.normal(0, 0.5, (len(times), NUM_ANTENNAS, 3))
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
            phase=coefficients.imag,
            times=times,
            log_amplitude=np.zeros((0, NUM_ANTENNAS, 3)),
            amplitude_times=np.array([]),
            order=1,
            radius=radius,
            phase_centre=phase_centre,
            frequency=float(frequency.mean()),
            antenna_names=names,
            antenna_positions=positions,
        ),
        lm=sky.lm,
    )


def predict_model(
    simulated: Simulated, coefficients: np.ndarray | None = None
) -> np.ndarray:
    """Stokes I of the sources, through screens if given"""
    screens = simulated.screens
    if coefficients is None:
        coefficients = np.zeros_like(screens.phase)
    with table(f"{simulated.ms.path}/SPECTRAL_WINDOW", ack=False) as tab:
        frequency = np.squeeze(tab.getcol("CHAN_FREQ"))
    sky = load_sky_components(simulated.source_list, screens.phase_centre, frequency)
    with table(str(simulated.ms.path), ack=False) as tab:
        row_times = np.unique(tab.getcol("TIME"), return_inverse=True)[1]
        columns = [tab.getcol(key) for key in ("UVW", "ANTENNA1", "ANTENNA2")]
    model = np.zeros((len(row_times), len(frequency)), dtype=complex)
    for idx, coefficient in enumerate(coefficients):
        rows = row_times == idx
        uvw, ant1, ant2 = (column[rows] for column in columns)
        model[rows] = predict_terms(
            uvw=uvw,
            frequency=frequency,
            sky=sky,
            basis=screen_basis(sky.lm, order=1, radius=screens.radius),
            coefficients=coefficient,
            ant1=ant1,
            ant2=ant2,
        )[..., 0]
    return model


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
    assert found.log_amplitude.shape == (0, NUM_ANTENNAS, 3)
    difference = found.phase - simulated.screens.phase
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
    difference = AntennaScreens.load(screens_path).phase - simulated.screens.phase
    difference -= difference.mean(axis=1, keepdims=True)
    assert np.abs(difference).max() < 1e-4


def put_seen_through(
    simulated: Simulated, gains: np.ndarray, smeared: bool = False
) -> None:
    """Write the sources as seen with a (time, antenna, source, channel) gain"""
    with table(f"{simulated.ms.path}/SPECTRAL_WINDOW", ack=False) as tab:
        frequency = np.squeeze(tab.getcol("CHAN_FREQ"))
    sky = load_sky_components(
        simulated.source_list, simulated.screens.phase_centre, frequency=frequency
    )
    with table(str(simulated.ms.path), ack=False, readonly=False) as tab:
        row_times = np.unique(tab.getcol("TIME"), return_inverse=True)[1]
        ant1, ant2 = tab.getcol("ANTENNA1"), tab.getcol("ANTENNA2")
        uvw = tab.getcol("UVW")
        smearing = (
            smearing_of(simulated.ms.path, uvw, tab.getcol("INTERVAL"))
            if smeared
            else {}
        )
        stokes_i = 0
        for idx in range(len(sky.lm)):
            one = slice(idx, idx + 1)
            alone = predict_terms(
                uvw=uvw,
                frequency=frequency,
                sky=type(sky)(*(field[one] for field in sky)),
                basis=np.ones((1, 1)),
                coefficients=np.zeros((NUM_ANTENNAS, 1)),
                ant1=ant1,
                ant2=ant2,
                **smearing,
            )[..., 0]
            stokes_i = stokes_i + alone * (
                gains[row_times, ant1, idx] * np.conj(gains[row_times, ant2, idx])
            )
        tab.putcol(
            "DATA", (stokes_i[..., None] * np.array([1, 0, 0, 1])).astype(np.complex64)
        )


@pytest.fixture
def mispointed(simulated) -> tuple[Simulated, np.ndarray]:
    """The same sources without phase errors, where each dish points a little away
    from where it should, through a Gaussian beam rather than a screen"""
    rng = np.random.default_rng(3)
    screens = simulated.screens
    offsets = np.deg2rad(rng.normal(0, 2 / 60, (len(screens.times), NUM_ANTENNAS, 2)))
    fwhm = 1.09 * 299792458.0 / screens.frequency / 12
    with table(f"{simulated.ms.path}/SPECTRAL_WINDOW", ack=False) as tab:
        frequency = np.squeeze(tab.getcol("CHAN_FREQ"))
    sky = load_sky_components(
        simulated.source_list, screens.phase_centre, frequency=frequency
    )

    def log_beam(distance: np.ndarray) -> np.ndarray:
        return -2 * np.log(2) * np.sum(distance**2, axis=-1) / fwhm**2

    gains = np.exp(log_beam(sky.lm - offsets[:, :, None]) - log_beam(sky.lm))
    put_seen_through(simulated, gains=gains[..., None])
    return simulated, offsets


@pytest.mark.parametrize("screen_model", ("amplitude", "phase+amplitude"))
def test_amplitude_screens_find_pointing(mispointed, tmp_path, screen_model) -> None:
    """The pointing of each dish is found, and nothing is corrected for it"""
    simulated, offsets = mispointed
    _, screens_path = solve_and_subtract_screens(
        ms=simulated.ms,
        source_list=simulated.source_list,
        output_column="RESIDUAL",
        output_screens=tmp_path / "screens.npz",
        screen_options=ScreenOptions(
            screen_interval=5.0,
            screen_amplitude_interval=5.0,
            screen_model=screen_model,
        ),
    )

    screens = AntennaScreens.load(screens_path)
    expected = offsets - offsets.mean(axis=1, keepdims=True)
    error = np.rad2deg(screens.pointing_offsets() - expected) * 3600
    # The phases are solved for first, and so without the amplitudes
    assert np.abs(error).max() < (1 if screen_model == "amplitude" else 8)
    assert np.abs(screens.phase).max(initial=0) < 0.03

    sky_model = predict_model(simulated)
    with table(str(simulated.ms.path), ack=False) as tab:
        left = tab.getcol("DATA")[..., 0] - sky_model
        # As what the amplitudes do to the phases is subtracted with them
        tolerance = (
            5e-3 if screen_model == "amplitude" else 0.02 * np.abs(sky_model).max()
        )
        assert np.abs(left).max() > 0.01
        assert np.allclose(tab.getcol("RESIDUAL")[..., 0], left, atol=tolerance)


def test_amplitudes_held_longer_than_phases(simulated, tmp_path) -> None:
    """Phases that change with every integration do not reach amplitudes that are the
    same for all of them, and only the phases are subtracted"""
    rng = np.random.default_rng(4)
    log_amplitude = rng.normal(0, 0.02, (NUM_ANTENNAS, 3))
    phase = simulated.screens.phase
    with table(str(simulated.ms.path), ack=False, readonly=False) as tab:
        data = predict_model(simulated, coefficients=log_amplitude + 1j * phase)
        data = data[..., None] * np.array([1, 0, 0, 1])
        tab.putcol("DATA", data.astype(np.complex64))

    _, screens_path = solve_and_subtract_screens(
        ms=simulated.ms,
        source_list=simulated.source_list,
        output_column="RESIDUAL",
        output_screens=tmp_path / "screens.npz",
        screen_options=ScreenOptions(
            screen_interval=5.0,
            screen_amplitude_interval=3600.0,
            screen_model="phase+amplitude",
        ),
    )

    found = AntennaScreens.load(screens_path)
    assert len(found.times) == len(simulated.screens.times) > 1
    assert found.log_amplitude.shape == (1, NUM_ANTENNAS, 3)
    assert np.allclose(found.log_amplitude[0], log_amplitude, atol=2e-3)
    difference = found.phase - phase
    difference -= difference.mean(axis=1, keepdims=True)
    assert np.abs(difference).max() < 0.02
    with table(str(simulated.ms.path), ack=False) as tab:
        left = data[..., 0] - predict_model(simulated, coefficients=1j * phase)
        scale = np.abs(data).max()
        assert np.allclose(tab.getcol("RESIDUAL")[..., 0], left, atol=0.02 * scale)


def test_bad_antennas_are_not_solutions(simulated, tmp_path) -> None:
    """An antenna that is flagged, or only holds noise, is NaN and leaves the others
    alone. So does a flagged row without a baseline"""
    rng = np.random.default_rng(6)
    with table(str(simulated.ms.path), ack=False, readonly=False) as tab:
        ant1, ant2 = tab.getcol("ANTENNA1"), tab.getcol("ANTENNA2")
        data, flag, uvw = (tab.getcol(key) for key in ("DATA", "FLAG", "UVW"))
        flag[(ant1 == 3) | (ant2 == 3)] = True
        noisy = (ant1 == 7) | (ant2 == 7)
        noise = rng.normal(0, 3, (2, *data[noisy].shape))
        data[noisy] = noise[0] + 1j * noise[1]
        row = np.flatnonzero((ant1 == 0) & (ant2 == 1))[0]
        uvw[row], flag[row] = np.nan, True
        for key, values in (("DATA", data), ("FLAG", flag), ("UVW", uvw)):
            tab.putcol(key, values)

    _, screens_path = solve_and_subtract_screens(
        ms=simulated.ms,
        source_list=simulated.source_list,
        output_column="RESIDUAL",
        output_screens=tmp_path / "screens.npz",
        screen_options=ScreenOptions(
            screen_interval=5.0,
            screen_amplitude_interval=3600.0,
            screen_model="phase+amplitude",
        ),
    )
    found = AntennaScreens.load(screens_path)
    assert np.isnan(found.phase[:, 3]).all()
    assert np.array_equal(
        np.flatnonzero(np.isnan(found.log_amplitude[0]).any(axis=-1)), [3, 7]
    )
    offsets = np.rad2deg(found.pointing_offsets()[0]) * 60
    assert np.nanmax(np.abs(offsets)) < 0.3
    # What can not be solved for is left uncorrected
    assert np.array_equal(
        found.phases(simulated.lm)[:, 3], np.zeros((len(found.times), 8))
    )


def test_lost_fit_is_not_a_solution(simulated, tmp_path) -> None:
    """A solver that runs out of steps gives no phases, and the model is subtracted
    without any"""
    ms, screens_path = solve_and_subtract_screens(
        ms=simulated.ms,
        source_list=simulated.source_list,
        output_column="RESIDUAL",
        output_screens=tmp_path / "screens.npz",
        screen_options=ScreenOptions(screen_interval=5.0, screen_iterations=1),
    )
    assert np.isnan(AntennaScreens.load(screens_path).phase).all()
    model = predict_model(simulated)
    with table(str(ms.path), ack=False) as tab:
        left = tab.getcol("DATA")[..., 0] - model
        assert np.allclose(tab.getcol("RESIDUAL")[..., 0], left, atol=1e-4)


def test_relative_log_amplitude_ignores_wild(simulated) -> None:
    values = np.random.default_rng(0).normal(0, 0.01, (2, NUM_ANTENNAS, 3))
    values[0, 5] = 30.0
    values[0, 6] = np.nan
    screens = simulated.screens._replace(log_amplitude=values)
    relative = screens.relative_log_amplitude()
    others = np.delete(np.arange(NUM_ANTENNAS), [5, 6])
    assert np.allclose(relative[0, others].mean(axis=0), 0)
    assert np.isnan(relative[0, 6]).all()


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
    coefficients = rng.normal(0, 1, (6, 6)) * 1j + rng.normal(0, 0.1, (6, 6))
    sky = load_sky_components(source_list, phase_centre, frequency)
    basis = screen_basis(sky.lm, order=2, radius=0.01)

    expected = np.zeros((40, 5, 6), dtype=complex)
    model = import_from_wsclean(str(source_list))
    gains = np.exp(coefficients @ basis.T)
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


def test_smearing_matches_average() -> None:
    """The smeared model is the mean of the model over the channel and the integration,
    with the baselines turned by the Earth and not by the rates the smearing uses"""
    rng = np.random.default_rng(5)
    dec, hour_angle, integration = -0.8, 0.4, 10.0
    baselines = rng.normal(0, 2500, (3, 30))
    frequency, channel_width = np.array([8.5e8, 1.0e9]), np.array([1e6, 2e6])
    lm = rng.uniform(-0.017, 0.017, (5, 2))
    sky = SkyComponents(lm=lm, spectrum=np.ones((5, 2)), shape=np.zeros((5, 3)))
    ant1, ant2 = np.zeros((2, 30), dtype=int)
    shared = {
        "sky": sky,
        "basis": np.ones((5, 1)),
        "coefficients": np.zeros((1, 1)),
        "ant1": ant1,
        "ant2": ant2,
    }

    steps = (np.arange(31) + 0.5) / 31 - 0.5
    expected = np.mean(
        [
            predict_terms(
                uvw=uvw_of(
                    baselines, np.full(30, hour_angle + 7.2921e-5 * dt), dec=dec
                ),
                frequency=frequency + offset,
                **shared,
            )
            for dt in steps * integration
            for offset in steps[:, None] * channel_width
        ],
        axis=0,
    )
    uvw = uvw_of(baselines, np.full(30, hour_angle), dec=dec)
    sharp = predict_terms(uvw=uvw, frequency=frequency, **shared)
    smeared = predict_terms(
        uvw=uvw,
        frequency=frequency,
        channel_width=channel_width,
        uvw_change=earth_rotation_change(uvw, np.full(30, integration), dec),
        **shared,
    )
    assert np.abs(sharp - expected).max() > 0.2
    assert np.abs(smeared - expected).max() < 0.005


@pytest.mark.parametrize("screen_smearing", (True, False))
def test_smearing_is_asked_for(simulated, tmp_path, screen_smearing) -> None:
    """Smeared data are only all taken away by a model that is smeared too"""
    gains = np.ones((len(simulated.screens.times), NUM_ANTENNAS, 8, 1))
    put_seen_through(simulated, gains=gains, smeared=True)
    ms, _ = solve_and_subtract_screens(
        ms=simulated.ms,
        source_list=simulated.source_list,
        output_column="RESIDUAL",
        output_screens=tmp_path / "screens.npz",
        screen_options=ScreenOptions(
            screen_interval=5.0, screen_smearing=screen_smearing
        ),
    )
    with table(str(ms.path), ack=False) as tab:
        crosses = tab.getcol("ANTENNA1") != tab.getcol("ANTENNA2")
        left = np.abs(tab.getcol("RESIDUAL")[crosses]).max()
    assert left < 1e-3 if screen_smearing else left > 0.01


def test_screen_basis() -> None:
    lm = np.array([[0.0, 0.0], [0.02, 0.01]])
    assert np.allclose(
        screen_basis(lm, order=2, radius=0.01),
        [[1, 0, 0, 0, 0, 0], [1, 2, 1, 4, 2, 1]],
    )


def test_split_times() -> None:
    times = np.repeat(np.arange(6) * 10.0, 4)
    counts, centres = split_times(times, interval=20.0)
    assert counts == (8, 8, 8)
    assert np.allclose(centres, [5, 25, 45])
    assert split_times(times, interval=1e6)[0] == (24,)
    with pytest.raises(ValueError, match="not in order of time"):
        split_times(times[::-1], interval=20.0)


@pytest.mark.parametrize("interval", (60.0, 600.0))
def test_split_times_of_askap(interval) -> None:
    """Integrations do not fit a whole number of times in a minute, and every one still
    is nearest to the centre of its own interval"""
    times = np.repeat(4.9e9 + np.arange(1000) * 9.9532795, 3)
    counts, centres = split_times(times, interval=interval)
    assert set(counts[:-1]) == {3 * round(interval / 9.9532795)}
    nearest = np.abs(times[:, None] - centres).argmin(axis=1)
    assert np.array_equal(nearest, np.repeat(np.arange(len(counts)), counts))
    assert np.isclose(centres[0], times[: counts[0]].mean())


def test_split_times_with_gaps() -> None:
    """The centre nearest each time is that of its own interval, even where an interval
    is only partly filled"""
    times = np.array([0.0, 10, 20, 30, 40, 50, 60, 200, 290, 300])
    counts, centres = split_times(times, interval=60.0)
    assert counts == (6, 1, 1, 1, 1)
    nearest = np.abs(times[:, None] - centres).argmin(axis=1)
    assert np.array_equal(nearest, np.repeat(np.arange(len(counts)), counts))


@pytest.fixture
def holofile(tmp_path) -> Path:
    """Holography of a beam that is no Gaussian: long in one direction, lopsided, and
    narrower at higher frequencies"""
    pixel = np.deg2rad(1.0 / 60)
    frequencies = np.linspace(7.4e8, 1.1e9, 7)
    y, x = np.mgrid[-120:121, -120:121] * pixel
    x = -x
    planes = []
    for frequency in frequencies:
        fwhm = 1.09 * 299792458.0 / frequency / 12
        along, across = (x + y) / np.sqrt(2) / 1.15, (x - y) / np.sqrt(2) / 0.9
        radius = (along**2 + across**2) / fwhm**2
        planes.append(
            np.exp(-4 * np.log(2) * radius * (1 + 0.25 * radius) - 0.5 * x**3 / fwhm**3)
        )
    header = fits.Header()
    header["CTYPE1"], header["CRPIX1"], header["CDELT1"] = "RA---SIN", 121, -1 / 60
    header["CTYPE2"], header["CRPIX2"], header["CDELT2"] = "DEC--SIN", 121, 1 / 60
    header["CTYPE3"], header["CRPIX3"] = "FREQ", 1
    header["CRVAL3"], header["CDELT3"] = frequencies[0], np.diff(frequencies)[0]
    path = tmp_path / "holography.fits"
    fits.writeto(path, np.array(planes)[None, None].astype(np.float32), header)
    return path


def test_log_beam_matches_sampler(holofile) -> None:
    """The beam is rotated and read as it is for the sky model and linmos"""
    response = load_beam_response(holofile, beam=0)
    frequency = np.linspace(8e8, 1e9, 20)
    centre = np.deg2rad([120.0, -40.0])
    lm = np.deg2rad([[0.5, 0.1], [-0.3, 0.4], [0.0, -0.6]])
    log_beam = LogBeam(response, frequency=frequency, alpha=0.7)
    for direction, found in zip(lm, log_beam(lm), strict=True):
        sampled = sample_beam_response(
            response,
            beam_centre=SkyCoord(*centre, unit="rad"),
            position=SkyCoord(*lm_to_radec(direction[None], centre)[0], unit="rad"),
            freqs=frequency * u.Hz,
            alpha=0.7,
        )
        assert np.isclose(found, np.log(sampled).mean(), atol=2e-3)


def sampled_power(simulated: Simulated, holofile: Path, lm: np.ndarray) -> np.ndarray:
    """The beam at each l and m, with an axis of channels, as the sky model has it"""
    frequency = get_freqs_from_ms(simulated.ms)
    phase_centre = simulated.screens.phase_centre
    # Few channels, as the sampler takes one position at a time
    few = np.linspace(frequency[0], frequency[-1], 9)
    response = load_beam_response(holofile, beam=0)
    alpha = compute_pb_rotation_alpha(get_pol_axis_as_rad(simulated.ms))
    sampled = [
        sample_beam_response(
            response,
            beam_centre=SkyCoord(*phase_centre, unit="rad"),
            position=SkyCoord(*position, unit="rad"),
            freqs=few * u.Hz,
            alpha=alpha,
        )
        for position in lm_to_radec(lm.reshape(-1, 2), phase_centre)
    ]
    return np.array([np.interp(frequency, few, each) for each in sampled]).reshape(
        *lm.shape[:-1], -1
    )


def test_holography_pointing_offsets(simulated, holofile, tmp_path) -> None:
    """Dishes that point away through the measured beam are found with it, and less
    well when it is taken to be a Gaussian"""
    rng = np.random.default_rng(5)
    screens = simulated.screens
    offsets = np.deg2rad(rng.normal(0, 1 / 60, (len(screens.times), NUM_ANTENNAS, 2)))
    frequency = get_freqs_from_ms(simulated.ms)

    # In the order the components are read, which is by flux
    lm = load_sky_components(
        simulated.source_list, screens.phase_centre, frequency=frequency
    ).lm
    gains = np.sqrt(
        sampled_power(simulated, holofile, lm - offsets[:, :, None])
        / sampled_power(simulated, holofile, lm)
    )
    put_seen_through(simulated, gains=gains)

    _, screens_path = solve_and_subtract_screens(
        ms=simulated.ms,
        source_list=simulated.source_list,
        output_column="RESIDUAL",
        output_screens=tmp_path / "screens.npz",
        screen_options=ScreenOptions(
            screen_interval=5.0,
            screen_amplitude_interval=5.0,
            screen_model="phase+amplitude",
        ),
    )
    found = AntennaScreens.load(screens_path)
    expected = offsets - offsets.mean(axis=1, keepdims=True)
    pointing = find_pointing(
        [SolvedBeam(found, ms=simulated.ms, source_list=simulated.source_list, beam=0)],
        holofile=holofile,
    )
    measured = pointing.offsets
    assert np.array_equal(pointing.rotation, np.zeros(measured.shape[:2]))
    error = np.rad2deg(np.std(measured - expected)) * 60
    gaussian_error = np.rad2deg(np.std(found.pointing_offsets() - expected)) * 60
    assert error < 0.05
    assert gaussian_error > 3 * error


@pytest.fixture
def rolled_beams(simulated, holofile, tmp_path):
    """Makes the amplitude screens of beams of dishes that point away and are rolled, by
    turning the sky with rotation matrices"""
    response = load_beam_response(holofile, beam=0)
    frequency = get_freqs_from_ms(simulated.ms)
    alpha = compute_pb_rotation_alpha(get_pol_axis_as_rad(simulated.ms))
    boresight = SkyCoord(*simulated.screens.phase_centre, unit="rad")

    def make(places: list, offsets: np.ndarray, rolls: np.ndarray, order: int = 1):
        rng = np.random.default_rng(7)
        beams = []
        for idx, (east, north) in enumerate(places):
            centre = boresight.spherical_offsets_by(east * u.deg, north * u.deg)
            phase_centre = np.array([centre.ra.rad, centre.dec.rad])
            source_list = write_sources(
                tmp_path / f"beam{idx}-sources.txt",
                rng.uniform(-0.012, 0.012, (12, 2)),
                phase_centre,
            )
            sky = load_sky_components(source_list, phase_centre, frequency)
            positions = SkyCoord(*lm_to_radec(sky.lm, phase_centre).T, unit="rad")

            def log_power(offset: np.ndarray, roll: float) -> np.ndarray:
                """The sky as the dish has it, where nothing but the sky has moved"""
                pointed = boresight.spherical_offsets_by(*(offset * u.rad))
                frame = pointed.skyoffset_frame(rotation=roll * u.rad)
                seen = positions.transform_to(frame)
                seen = SkyCoord(seen.lon, seen.lat, frame=boresight.skyoffset_frame())
                few = np.linspace(frequency[0], frequency[-1], 9) * u.Hz
                return np.array(
                    [
                        np.log(
                            sample_beam_response(
                                response, centre, position, freqs=few, alpha=alpha
                            )
                        ).mean()
                        for position in seen.icrs
                    ]
                )

            still = log_power(np.zeros(2), 0.0)
            flux = sky.spectrum.mean(axis=1)[:, None]
            basis = screen_basis(sky.lm, order=order, radius=0.02)
            fitter = np.linalg.pinv(flux * basis) * flux.T
            log_amplitude = [
                fitter @ (log_power(offset, roll) - still) / 2
                for offset, roll in zip(offsets, rolls, strict=True)
            ]
            screens = simulated.screens._replace(
                log_amplitude=np.array(log_amplitude)[None],
                amplitude_times=np.array([0.0]),
                phase_centre=phase_centre,
                order=order,
                radius=0.02,
                antenna_names=simulated.screens.antenna_names[: len(offsets)],
            )
            beams.append(
                SolvedBeam(screens, ms=simulated.ms, source_list=source_list, beam=0)
            )
        return beams

    return make


PLACES = [(-2.5, -1.0), (2.5, 1.5), (0.5, -2.0), (-0.5, 2.0)]


def test_find_pointing_with_roll(rolled_beams, holofile) -> None:
    """The offset and roll of each dish are found from four beams, and the screens are
    not explained without the roll"""
    rng = np.random.default_rng(8)
    offsets = np.deg2rad(rng.normal(0, 0.5 / 60, (8, 2)))
    rolls = np.deg2rad(rng.normal(0, 0.2, 8))
    beams = rolled_beams(PLACES, offsets, rolls)

    found = find_pointing(beams, holofile=holofile, solve_rotation=True)
    without = find_pointing(beams, holofile=holofile)

    roll_error = np.rad2deg(found.rotation[0] - (rolls - rolls.mean()))
    offset_error = np.rad2deg(found.offsets[0] - (offsets - offsets.mean(axis=0))) * 60
    assert np.abs(roll_error).max() < 0.02
    assert np.abs(offset_error).max() < 0.05
    assert without.misfit.mean() > 5 * found.misfit.mean()
    assert np.array_equal(without.rotation, np.zeros((1, 8)))


def test_one_beam_with_roll(rolled_beams, holofile) -> None:
    """One beam needs curved screens to show a roll, which its shape alone gives"""
    rolls = np.deg2rad([1.0, -1.0, 0.5, -0.5])
    offsets = np.zeros((4, 2))
    flat = rolled_beams([(0, 0)], offsets, rolls)
    with pytest.raises(ValueError, match="A roll needs more than one beam"):
        find_pointing(flat, holofile=holofile, solve_rotation=True)

    curved = rolled_beams([(0, 0)], offsets, rolls, order=2)
    found = find_pointing(curved, holofile=holofile, solve_rotation=True)
    assert np.allclose(np.rad2deg(found.rotation[0]), np.rad2deg(rolls), atol=0.2)


def test_find_pointing_marks_wild_dishes(rolled_beams, holofile) -> None:
    """One dish that no motion explains does not stop or move the others"""
    rng = np.random.default_rng(8)
    offsets = np.deg2rad(rng.normal(0, 0.5 / 60, (8, 2)))
    beams = rolled_beams(PLACES, offsets, np.zeros(8))
    for solved in beams:
        solved.screens.log_amplitude[0, 2] = 5.0
    beams[1].screens.log_amplitude[0, 4] = np.nan

    found = find_pointing(beams, holofile=holofile, solve_rotation=True)
    good = [0, 1, 3, 5, 6, 7]
    assert np.isnan(found.offsets[0, [2, 4]]).all()
    expected = offsets[good] - offsets[good].mean(axis=0)
    assert np.allclose(found.offsets[0, good], expected, atol=np.deg2rad(0.05 / 60))


def test_find_pointing_needs_amplitudes(simulated, holofile) -> None:
    beam = SolvedBeam(simulated.screens, simulated.ms, simulated.source_list, beam=0)
    with pytest.raises(ValueError, match="no slope in amplitude"):
        find_pointing([beam], holofile=holofile)


INJECTED_SCREENS = ScreenOptions(
    screen_interval=5.0,
    screen_amplitude_interval=3600.0,
    screen_model="phase+amplitude",
)


@pytest.fixture
def solved_screens(simulated, tmp_path) -> Path:
    """The screens a flow would have left"""
    _, path = solve_and_subtract_screens(
        ms=simulated.ms,
        source_list=simulated.source_list,
        output_column="RESIDUAL",
        output_screens=tmp_path / "screens.npz",
        screen_options=INJECTED_SCREENS,
    )
    return path


def test_recover_pointing(simulated, solved_screens, holofile) -> None:
    """The error that is added is what the beam sampler gives, all of it is found, and
    the data are not touched"""
    with table(str(simulated.ms.path), ack=False) as tab:
        before = tab.getcol("DATA")
        names = simulated.screens.antenna_names[[4, 20]]
    recovery = recover_pointing(
        ms=simulated.ms,
        source_list=simulated.source_list,
        screens_path=solved_screens,
        holofile=holofile,
        inject_options=InjectPointingOptions(
            antennas=tuple(names), offset_arcsec=(30.0, -20.0)
        ),
        screen_options=INJECTED_SCREENS,
        beam=0,
    )
    assert recovery.antennas == list(names)
    assert np.allclose(recovery.fraction, 1, atol=0.05)
    assert np.allclose(recovery.found, recovery.expected, atol=np.deg2rad(2 / 3600))
    assert np.abs(recovery.others).max() < np.deg2rad(1 / 3600)

    screens = simulated.screens
    lm = load_sky_components(
        simulated.source_list, screens.phase_centre, get_freqs_from_ms(simulated.ms)
    ).lm
    moved = np.zeros((len(screens.times), NUM_ANTENNAS, 1, 2))
    moved[:, [4, 20]] = np.deg2rad([30 / 3600, -20 / 3600])
    gains = (
        np.sqrt(
            sampled_power(simulated, holofile, lm - moved)
            / sampled_power(simulated, holofile, lm)
        )
        * np.exp(1j * screens.phases(lm))[..., None]
    )
    with table(str(simulated.ms.path), ack=False) as tab:
        assert np.array_equal(tab.getcol("DATA"), before)
        injected = tab.getcol("INJECTED_DATA")
        crosses = tab.getcol("ANTENNA1") != tab.getcol("ANTENNA2")
    put_seen_through(simulated, gains=gains)
    with table(str(simulated.ms.path), ack=False) as tab:
        expected = tab.getcol("DATA")
    added = np.abs(expected - before)[crosses].max()
    assert added > 0.01
    assert np.abs(injected - expected)[crosses].max() < 0.1 * added


def test_recover_pointing_roll(simulated, solved_screens, holofile) -> None:
    """Rolled about a boresight to the south, the beam moves sideways"""
    ra, dec = np.rad2deg(simulated.screens.phase_centre)
    recovery = recover_pointing(
        ms=simulated.ms,
        source_list=simulated.source_list,
        screens_path=solved_screens,
        holofile=holofile,
        inject_options=InjectPointingOptions(
            offset_arcsec=(0.0, 0.0), roll_deg=0.3, boresight_deg=(ra, dec - 2)
        ),
        screen_options=INJECTED_SCREENS,
        beam=0,
    )
    assert len(recovery.antennas) == 3
    # North goes to the east
    sideways = np.sin(np.deg2rad(2)) * np.deg2rad(0.3)
    assert np.allclose(recovery.expected, [sideways, 0], atol=1e-7)
    # The beam also turns about its own centre, which a fit of offsets alone mistakes
    # for a little more or less of one
    assert np.allclose(recovery.fraction, 1, atol=0.1)


def test_recover_pointing_refuses(simulated, solved_screens, holofile) -> None:
    """Nothing is written over the data, and only antennas that exist are moved"""
    shared = {
        "ms": simulated.ms,
        "source_list": simulated.source_list,
        "screens_path": solved_screens,
        "holofile": holofile,
        "screen_options": INJECTED_SCREENS,
        "beam": 0,
    }
    with pytest.raises(ValueError, match="have to differ"):
        recover_pointing(
            inject_options=InjectPointingOptions(injected_column="DATA"), **shared
        )
    with pytest.raises(ValueError, match="No antennas called"):
        recover_pointing(
            inject_options=InjectPointingOptions(antennas=("nope",)), **shared
        )
    with pytest.raises(ValueError, match="nothing to find"):
        recover_pointing(
            inject_options=InjectPointingOptions(offset_arcsec=(0.0, 0.0)), **shared
        )


def test_inject_pointing_parser() -> None:
    args = get_injection_parser().parse_args(
        ["a.ms", "sources.txt", "screens.npz", "holo.fits"]
        + ["--antennas", "ak01", "ak02", "--offset-arcsec", "-30", "10"]
        + ["--screen-amplitude-interval", "300"]
    )
    options = create_options_from_parser(
        parser_namespace=args, options_class=InjectPointingOptions
    )
    assert options.antennas == ("ak01", "ak02")
    assert options.offset_arcsec == (-30.0, 10.0)
    screen_options = create_options_from_parser(
        parser_namespace=args, options_class=ScreenOptions
    )
    assert screen_options.screen_amplitude_interval == 300
