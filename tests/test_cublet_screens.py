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
from casacore.tables import table
from eye_patch.naming import FITSMaskNames

from flint.coadd.linmos import compute_pb_rotation_alpha
from flint.cublet.islands import CubletRegion
from flint.cublet.pointing import LogBeam, holography_pointing_offsets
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
from flint.misc.holo import load_beam_response, sample_beam_response
from flint.ms import MS, get_freqs_from_ms, get_pol_axis_as_rad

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


def predict_model(
    simulated: Simulated, coefficients: np.ndarray | None = None
) -> np.ndarray:
    """Stokes I of the sources, through screens if given"""
    screens = simulated.screens
    if coefficients is None:
        coefficients = np.zeros_like(screens.coefficients)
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


def put_seen_through(simulated: Simulated, gains: np.ndarray) -> None:
    """Write the sources as seen with a (time, antenna, source, channel) gain"""
    with table(f"{simulated.ms.path}/SPECTRAL_WINDOW", ack=False) as tab:
        frequency = np.squeeze(tab.getcol("CHAN_FREQ"))
    sky = load_sky_components(
        simulated.source_list, simulated.screens.phase_centre, frequency=frequency
    )
    with table(str(simulated.ms.path), ack=False, readonly=False) as tab:
        row_times = np.unique(tab.getcol("TIME"), return_inverse=True)[1]
        ant1, ant2 = tab.getcol("ANTENNA1"), tab.getcol("ANTENNA2")
        stokes_i = 0
        for idx in range(len(sky.lm)):
            one = slice(idx, idx + 1)
            alone = predict_terms(
                uvw=tab.getcol("UVW"),
                frequency=frequency,
                sky=type(sky)(*(field[one] for field in sky)),
                basis=np.ones((1, 1)),
                coefficients=np.zeros((NUM_ANTENNAS, 1)),
                ant1=ant1,
                ant2=ant2,
            )[..., 0]
            stokes_i = stokes_i + alone * (
                gains[row_times, ant1, idx] * gains[row_times, ant2, idx]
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
        screen_options=ScreenOptions(screen_interval=5.0, screen_model=screen_model),
    )

    screens = AntennaScreens.load(screens_path)
    expected = offsets - offsets.mean(axis=1, keepdims=True)
    assert np.allclose(screens.pointing_offsets(), expected, atol=np.deg2rad(1 / 3600))
    assert np.abs(screens.coefficients.imag).max() < 1e-3

    sky_model = predict_model(simulated)
    with table(str(simulated.ms.path), ack=False) as tab:
        left = tab.getcol("DATA")[..., 0] - sky_model
        assert np.abs(left).max() > 0.01
        assert np.allclose(tab.getcol("RESIDUAL")[..., 0], left, atol=5e-3)


def test_phase_and_amplitude_together(simulated, tmp_path) -> None:
    """Both are found when both are there, and only the phases are subtracted"""
    rng = np.random.default_rng(4)
    amplitudes = rng.normal(0, 0.05, simulated.screens.coefficients.shape)
    truth = simulated.screens.coefficients + amplitudes
    with table(str(simulated.ms.path), ack=False, readonly=False) as tab:
        data = predict_model(simulated, coefficients=truth)[..., None]
        tab.putcol("DATA", (data * np.array([1, 0, 0, 1])).astype(np.complex64))

    _, screens_path = solve_and_subtract_screens(
        ms=simulated.ms,
        source_list=simulated.source_list,
        output_column="RESIDUAL",
        output_screens=tmp_path / "screens.npz",
        screen_options=ScreenOptions(
            screen_interval=5.0, screen_model="phase+amplitude"
        ),
    )

    found = AntennaScreens.load(screens_path).coefficients
    assert np.allclose(found.real, truth.real, atol=1e-4)
    phases = found.imag - truth.imag
    assert np.allclose(phases, phases.mean(axis=1, keepdims=True), atol=1e-4)
    with table(str(simulated.ms.path), ack=False) as tab:
        left = data[..., 0] - predict_model(simulated, coefficients=1j * truth.imag)
        assert np.allclose(tab.getcol("RESIDUAL")[..., 0], left, atol=5e-3)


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


@pytest.fixture
def holofile(tmp_path) -> Path:
    """Holography of a beam that is no Gaussian: long in one direction, lopsided, and
    narrower at higher frequencies"""
    pixel = np.deg2rad(2.0 / 60)
    frequencies = np.linspace(7.4e8, 1.1e9, 7)
    y, x = np.mgrid[-60:61, -60:61] * pixel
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
    header["CTYPE1"], header["CRPIX1"], header["CDELT1"] = "RA---SIN", 61, -2 / 60
    header["CTYPE2"], header["CRPIX2"], header["CDELT2"] = "DEC--SIN", 61, 2 / 60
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


def test_holography_pointing_offsets(simulated, holofile, tmp_path) -> None:
    """Dishes that point away through the measured beam are found with it, and less
    well when it is taken to be a Gaussian"""
    rng = np.random.default_rng(5)
    screens = simulated.screens
    offsets = np.deg2rad(rng.normal(0, 1 / 60, (len(screens.times), NUM_ANTENNAS, 2)))
    frequency = get_freqs_from_ms(simulated.ms)
    alpha = compute_pb_rotation_alpha(get_pol_axis_as_rad(simulated.ms))
    response = load_beam_response(holofile, beam=0)
    centre = SkyCoord(*screens.phase_centre, unit="rad")

    def power(lm: np.ndarray) -> np.ndarray:
        """Few channels, as the sampler takes one position at a time"""
        few = np.linspace(frequency[0], frequency[-1], 9)
        radec = lm_to_radec(lm.reshape(-1, 2), screens.phase_centre)
        sampled = [
            sample_beam_response(
                response,
                beam_centre=centre,
                position=SkyCoord(*position, unit="rad"),
                freqs=few * u.Hz,
                alpha=alpha,
            )
            for position in radec
        ]
        return np.array([np.interp(frequency, few, each) for each in sampled]).reshape(
            *lm.shape[:-1], -1
        )

    # In the order the components are read, which is by flux
    lm = load_sky_components(
        simulated.source_list, screens.phase_centre, frequency=frequency
    ).lm
    gains = np.sqrt(power(lm - offsets[:, :, None]) / power(lm))
    put_seen_through(simulated, gains=gains)

    _, screens_path = solve_and_subtract_screens(
        ms=simulated.ms,
        source_list=simulated.source_list,
        output_column="RESIDUAL",
        output_screens=tmp_path / "screens.npz",
        screen_options=ScreenOptions(
            screen_interval=5.0, screen_model="phase+amplitude"
        ),
    )
    found = AntennaScreens.load(screens_path)
    expected = offsets - offsets.mean(axis=1, keepdims=True)
    measured = holography_pointing_offsets(
        found,
        ms=simulated.ms,
        source_list=simulated.source_list,
        holofile=holofile,
        beam=0,
    )
    error = np.rad2deg(np.std(measured - expected)) * 60
    gaussian_error = np.rad2deg(np.std(found.pointing_offsets() - expected)) * 60
    print(f"POINTING {error=} {gaussian_error=}")
    assert error < 0.05
    assert gaussian_error > 3 * error


def test_holography_needs_amplitudes(simulated, holofile) -> None:
    with pytest.raises(ValueError, match="no slope in amplitude"):
        holography_pointing_offsets(
            simulated.screens,
            ms=simulated.ms,
            source_list=simulated.source_list,
            holofile=holofile,
            beam=0,
        )
