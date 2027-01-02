"""Direction dependent gains held as a smooth screen for each antenna (experimental).

The phase, or log amplitude, of an antenna is a low order polynomial over the beam.
Phases are solved for in short intervals of time, and amplitudes then in long ones
with those phases held. Only phases are ever applied. Amplitudes are saved to be
looked at. A model component is given the phase of its own position, so there are no
facets. Intervals of one kind share nothing, so each is a task of its own.

The model can be smeared as the data are, by the width of a channel and by the turn of
the Earth within an integration. Both dim a source far from the phase centre on long
baselines, which is the same as stretching it in the image. Components cleaned from
the data already hold that stretch, so smearing is off unless asked for.

Visibilities follow ``V_pq = g_p M_pq conj(g_q)`` with ``g = exp(log amplitude +
i phase)``, which is how DP3 and wsclean read the phases of an h5parm.
"""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any, Literal, NamedTuple

import numba
import numpy as np
from astropy.io import fits
from astropy.wcs import WCS
from numpy.typing import NDArray

from flint.cublet.islands import CubletRegion
from flint.logging import logger
from flint.ms import MS, get_freqs_from_ms
from flint.options import BaseOptions


class ScreenOptions(BaseOptions):
    """Options of the antenna screens"""

    antenna_screens: bool = False
    """Solve for a phase screen of each antenna, image each island with the phase at its centre, and subtract the model with the screens applied"""
    screen_model: Literal["phase", "amplitude", "phase+amplitude"] = "phase"
    """What the screens describe. Amplitudes are solved for and saved, but never applied"""
    screen_order: int = 1
    """Order of the polynomial over the beam. 0 is one value everywhere, 1 adds a gradient and 2 a curvature"""
    screen_interval: float = 60.0
    """Seconds of data each set of phase screens is solved with, rounded to whole integrations"""
    screen_amplitude_interval: float = 600.0
    """Seconds of data each set of amplitude screens is solved with, rounded to whole intervals of the phases"""
    screen_iterations: int = 15
    """Most iterations of the solver"""
    screen_prior: float = 1.0
    """Expected size of each screen term, in radians or log amplitude, which holds back terms the data do not constrain"""
    screen_smearing: bool = False
    """Smear the model by the width of a channel and the turn of the Earth in an integration. Only for components that are the sky as it is: those cleaned from the data hold the smearing in their shape, and it would be counted twice"""
    screen_uvlambda_min: float = 0.0
    """Shorter baselines are not solved with, in wavelengths. The model is still subtracted from them"""


class AntennaScreens(NamedTuple):
    """The screens of every antenna of a beam"""

    phase: NDArray[np.floating]
    """Radians, of shape (time, antenna, term). NaN where no solution was found, and no
    times at all if not solved for"""
    times: NDArray[np.floating]
    """Centre of each interval of the phases, as in the TIME column"""
    log_amplitude: NDArray[np.floating]
    """As the phases, at the times of the amplitudes"""
    amplitude_times: NDArray[np.floating]
    """Centre of each interval of the amplitudes"""
    order: int
    """Order of the polynomial"""
    radius: float
    """The l and m that are 1 in the polynomial"""
    phase_centre: NDArray[np.floating]
    """RA and Dec the l and m are measured from, in radians"""
    frequency: float
    """Middle of the band, in Hz"""
    antenna_names: NDArray[np.str_]
    antenna_positions: NDArray[np.floating]

    def phases(self, lm: NDArray[np.floating]) -> NDArray[np.floating]:
        """Phase towards each direction, of shape (time, antenna, direction), which is 0
        where no solution was found"""
        basis = screen_basis(lm=lm, order=self.order, radius=self.radius)
        return np.nan_to_num(self.phase) @ basis.T

    def relative_log_amplitude(self) -> NDArray[np.floating]:
        """The log amplitudes less the mean of the array, which takes out the part of
        the errors in the flux of the model that all antennas share"""
        with warnings.catch_warnings():
            # An interval without any solution stays NaN
            warnings.simplefilter("ignore", RuntimeWarning)
            distance = np.abs(
                self.log_amplitude - np.nanmedian(self.log_amplitude, 1, keepdims=True)
            )
            spread = 1.48 * np.nanmedian(distance, axis=1, keepdims=True)
            # One wild antenna would otherwise move all the others
            # The first term is left out, as pointing away in any direction lowers it
            wild = (distance > 5 * spread)[..., 1:].any(axis=-1, keepdims=True)
            kept = np.where(wild, np.nan, self.log_amplitude)
            return self.log_amplitude - np.nanmean(kept, axis=1, keepdims=True)

    def pointing_offsets(self, dish_diameter: float = 12.0) -> NDArray[np.floating]:
        """The l and m each antenna points away from the mean of the array, in radians,
        of shape (time, antenna, 2).

        This takes the beam to be a Gaussian, whose log is a parabola, so moving it adds
        a slope. ``find_pointing`` uses the measured beam instead.
        """
        assert self.order > 0, "The screens have no slope"
        fwhm = 1.09 * 299792458.0 / self.frequency / dish_diameter
        slopes = self.relative_log_amplitude()[..., 1:3] / self.radius
        return slopes * fwhm**2 / (4 * np.log(2))

    def save(self, output: Path) -> Path:
        """Write the screens to a ``.npz`` file"""
        output.parent.mkdir(parents=True, exist_ok=True)
        np.savez(output, **self._asdict())
        return output

    @classmethod
    def load(cls, path: Path) -> AntennaScreens:
        """Read what ``save`` wrote"""
        with np.load(path) as saved:
            fields = {name: saved[name] for name in cls._fields}
        fields["order"] = int(fields["order"])
        fields["radius"] = float(fields["radius"])
        fields["frequency"] = float(fields["frequency"])
        return cls(**fields)


class SkyComponents(NamedTuple):
    """Model components, as the prediction reads them"""

    lm: NDArray[np.floating]
    """Direction of each component, of shape (component, 2)"""
    spectrum: NDArray[np.floating]
    """Flux density of each component, of shape (component, channel)"""
    shape: NDArray[np.floating]
    """FWHM of the axes, and the position angle, in radians. A point has axes of 0"""


def screen_basis(lm: NDArray, order: int, radius: float) -> NDArray[np.floating]:
    """Terms of the polynomial towards each direction, of shape (direction, term).
    The first is always 1."""
    x, y = np.atleast_2d(lm).T / radius
    return np.stack(
        [
            x ** (total - power) * y**power
            for total in range(order + 1)
            for power in range(total + 1)
        ],
        axis=1,
    )


@numba.njit(nogil=True, cache=True)
def _sinc(x):  # pragma: no cover
    return 1 - x * x / 6 if abs(x) < 1e-3 else np.sin(x) / x


@numba.njit(nogil=True, cache=True)
def _predict_terms(
    uvw,
    uvw_change,
    frequency,
    channel_width,
    lm,
    spectrum,
    shape,
    basis,
    log_gains,
    ant1,
    ant2,
):  # pragma: no cover
    num_rows, num_channels, num_terms = len(uvw), len(frequency), basis.shape[1]
    terms = np.zeros((num_rows, num_channels, num_terms), dtype=np.complex128)
    turns = 2 * np.pi / 299792458.0
    width = np.pi / (2 * np.sqrt(np.log(2.0)) * 299792458.0)

    for row in range(num_rows):
        u, v, w = uvw[row]
        du, dv, dw = uvw_change[row]
        for source in range(len(lm)):
            l, m = lm[source]  # noqa: E741
            n = np.sqrt(1 - l * l - m * m) - 1
            delay = turns * (u * l + v * m + w * n)
            drift = turns * (du * l + dv * m + dw * n)
            screen = log_gains[ant1[row], source] + np.conj(
                log_gains[ant2[row], source]
            )
            gain = np.exp(screen.real)

            major, minor, angle = shape[source]
            along = width * major * (u * np.sin(angle) + v * np.cos(angle))
            across = width * minor * (u * np.cos(angle) - v * np.sin(angle))
            extent = along * along + across * across

            for channel in range(num_channels):
                nu = frequency[channel]
                amplitude = gain * spectrum[source, channel]
                if extent > 0:
                    amplitude *= np.exp(-extent * nu * nu)
                # The phase runs evenly over a channel, and over an integration
                amplitude *= _sinc(delay * channel_width[channel] / 2)
                amplitude *= _sinc(drift * nu / 2)
                phase = delay * nu + screen.imag
                value = amplitude * complex(np.cos(phase), np.sin(phase))
                for term in range(num_terms):
                    terms[row, channel, term] += basis[source, term] * value
    return terms


def predict_terms(
    uvw: NDArray,
    frequency: NDArray,
    sky: SkyComponents,
    basis: NDArray,
    coefficients: NDArray,
    ant1: NDArray,
    ant2: NDArray,
    channel_width: NDArray | None = None,
    uvw_change: NDArray | None = None,
) -> NDArray[np.complexfloating]:
    """Sum the components, each with the gain of its own position, once for each term
    of the screen and weighted by that term. Gives (row, channel, term).

    The first term is always 1, so the first sum is the model. The others are how the
    model changes with the screens. The model is smeared over a ``channel_width`` in
    Hz, and over the ``uvw_change`` of each baseline in its integration, if given.
    """
    return _predict_terms(
        uvw,
        np.zeros_like(uvw) if uvw_change is None else uvw_change,
        frequency,
        np.zeros_like(frequency) if channel_width is None else channel_width,
        sky.lm,
        sky.spectrum,
        sky.shape,
        basis,
        (coefficients @ basis.T).astype(np.complex128),
        ant1,
        ant2,
    )


class Visibilities(NamedTuple):
    """Stokes I of a stretch of time, and what is needed to predict it"""

    stokes_i: NDArray[np.complexfloating]
    weights: NDArray[np.floating]
    """0 where the data are not to be solved with"""
    uvw: NDArray[np.floating]
    ant1: NDArray[np.integer]
    ant2: NDArray[np.integer]
    uvw_change: NDArray[np.floating]
    """How far each baseline moves during its integration"""


class ScreenModel(NamedTuple):
    """The components, and the terms of the screen at each"""

    sky: SkyComponents
    basis: NDArray[np.floating]
    frequency: NDArray[np.floating]
    channel_width: NDArray[np.floating]
    declination: float
    """Of the phase centre, in radians"""
    smearing: bool

    def predict(self, vis: Visibilities, coefficients: NDArray) -> NDArray:
        """``predict_terms`` of the baselines of ``vis``"""
        return predict_terms(
            uvw=vis.uvw,
            frequency=self.frequency,
            sky=self.sky,
            basis=self.basis,
            coefficients=coefficients,
            ant1=vis.ant1,
            ant2=vis.ant2,
            channel_width=self.channel_width if self.smearing else None,
            uvw_change=vis.uvw_change if self.smearing else None,
        )


def earth_rotation_change(
    uvw: NDArray, interval: NDArray, declination: float
) -> NDArray[np.floating]:
    """How far each baseline moves, as seen from a phase centre at ``declination``, while
    the Earth turns for the ``interval`` seconds of its integration. In metres, of shape
    (row, 3)."""
    u, v, w = uvw.T
    sin_dec, cos_dec = np.sin(declination), np.cos(declination)
    turned = 7.2921e-5 * interval
    return turned[:, None] * np.stack(
        [w * cos_dec - v * sin_dec, u * sin_dec, -u * cos_dec], axis=1
    )


def predict_model(
    uvw: NDArray,
    frequency: NDArray,
    sky: SkyComponents,
    log_gains: NDArray,
    ant1: NDArray,
    ant2: NDArray,
    channel_width: NDArray | None = None,
    uvw_change: NDArray | None = None,
) -> NDArray[np.complexfloating]:
    """Sum the components, of shape (row, channel), each with any (antenna, component)
    log gain rather than that of a screen. Smeared as ``predict_terms`` is."""
    return _predict_terms(
        uvw,
        np.zeros_like(uvw) if uvw_change is None else uvw_change,
        frequency,
        np.zeros_like(frequency) if channel_width is None else channel_width,
        sky.lm,
        sky.spectrum,
        sky.shape,
        np.ones((len(sky.lm), 1)),
        log_gains.astype(np.complex128),
        ant1,
        ant2,
    )[..., 0]


def solve_screens(
    blocks: list[Visibilities],
    model: ScreenModel,
    factor: complex,
    num_antennas: int,
    held: list[NDArray] | None = None,
    iterations: int = 15,
    prior: float = 1.0,
    tolerance: float = 1e-4,
) -> NDArray[np.floating]:
    """Fit one set of (antenna, term) screens, for all antennas together, to all blocks.

    ``factor`` is what a screen does to the log of a gain: 1j for a phase, and 1 for a
    log amplitude. ``held`` is a log gain for each block that is already known. A
    visibility only depends on the two antennas of its baseline, so the normal
    equations of this Gauss-Newton fit are sums of small matrices, and no more than one
    block has to be predicted at a time.

    An antenna without data, or that does not settle, is NaN. All are if many do not.
    """
    num_terms = model.basis.shape[1]
    coefficients = np.zeros((num_antennas, num_terms))
    held = held or [coefficients] * len(blocks)

    data_of_antenna = np.zeros(num_antennas)
    for vis in blocks:
        used = (vis.weights > 0).sum(axis=1)
        np.add.at(data_of_antenna, vis.ant1, used)
        np.add.at(data_of_antenna, vis.ant2, used)
    if not data_of_antenna.any():
        return np.full_like(coefficients, np.nan)

    def evaluate(trial: NDArray) -> tuple[float, NDArray, NDArray]:
        """Chi-squared, and the normal equations, before they are scaled by the noise"""
        chi = 0.0
        matrix = np.zeros((num_antennas, num_antennas, num_terms, num_terms))
        vector = np.zeros((num_antennas, num_terms))
        for vis, known in zip(blocks, held, strict=True):
            terms = model.predict(vis, factor * trial + known)
            residual = np.where(vis.weights > 0, vis.stokes_i - terms[..., 0], 0.0)
            chi += float(np.sum(vis.weights * np.abs(residual) ** 2))
            # How each visibility changes with the screens of its two antennas
            sides = ((vis.ant1, factor), (vis.ant2, np.conj(factor)))
            for antenna, change in sides:
                weighted = vis.weights[..., None] * np.conj(change * terms)
                np.add.at(
                    vector, antenna, np.einsum("rcj,rc->rj", weighted, residual).real
                )
                for other, other_change in sides:
                    product = (weighted.mT @ terms) * other_change
                    np.add.at(matrix, (antenna, other), product.real)
        return chi, matrix, vector

    size = num_antennas * num_terms
    chi, matrix, vector = evaluate(coefficients)
    moving = np.zeros(num_antennas)
    for _ in range(iterations):
        # Weights are only right relative to each other, so scale by the scatter seen
        variance = chi / data_of_antenna.sum()
        if variance == 0:
            break

        normal = matrix.transpose(0, 2, 1, 3).reshape(size, size) / variance
        # Also fixes the phase common to all antennas, which no baseline sees
        normal[np.diag_indices(size)] += 1 / prior**2
        step = np.linalg.solve(
            normal, (vector / variance - coefficients / prior**2).ravel()
        ).reshape(coefficients.shape)
        moving = np.abs(step).max(axis=1)
        if moving.max() < tolerance:
            coefficients = coefficients + step
            break

        cost = chi / variance + np.sum(coefficients**2) / prior**2
        for _ in range(6):
            trial = coefficients + step
            trial_chi, trial_matrix, trial_vector = evaluate(trial)
            if trial_chi / variance + np.sum(trial**2) / prior**2 < cost:
                break
            step = step / 2
        else:
            break
        coefficients, chi, matrix, vector = trial, trial_chi, trial_matrix, trial_vector

    # The gain of one antenna that only holds noise drifts on without end, which the
    # others do not mind. If many are on the move the fit is lost
    lost = moving > 100 * tolerance
    if lost.mean() > 0.25:
        return np.full_like(coefficients, np.nan)
    coefficients[lost | (data_of_antenna == 0)] = np.nan
    return coefficients


def load_sky_components(
    source_list: Path, phase_centre: NDArray, frequency: NDArray
) -> SkyComponents:
    """Read a wsclean source list"""
    from africanus.coordinates import radec_to_lm
    from africanus.model.wsclean import spectra
    from crystalball.wsclean import import_from_wsclean

    model = import_from_wsclean(str(source_list))
    gaussian = model.source_type == "GAUSSIAN"
    return SkyComponents(
        lm=radec_to_lm(model.radec, phase_centre),
        spectrum=spectra(
            model.flux, model.spi, model.log_poly, model.ref_freq, frequency
        ),
        shape=np.where(gaussian[:, None], model.gauss_shape, 0.0),
    )


FEEDS = [0, -1]  # XX and YY


def select_visibilities(
    columns: tuple[NDArray, ...], model: ScreenModel, uvlambda_min: float
) -> Visibilities:
    """Stokes I, and the weight of what is fit to be solved with"""
    data, flag, flag_row, weight, uvw, ant1, ant2, interval = columns
    frequency = model.frequency
    weight = weight[:, FEEDS].mean(axis=1)
    usable = ~flag[..., FEEDS].any(axis=-1)
    usable &= np.isfinite(data[..., FEEDS]).all(axis=-1)
    # Autocorrelations know nothing of the phase, and hold the noise of the receiver
    rows = (ant1 != ant2) & ~flag_row & np.isfinite(weight) & np.isfinite(uvw).all(1)
    uvw = np.where(np.isfinite(uvw), uvw, 0.0)
    uvlambda = np.linalg.norm(uvw, axis=1)[:, None] * frequency / 299792458.0
    usable &= rows[:, None] & (uvlambda >= uvlambda_min)
    return Visibilities(
        stokes_i=np.where(usable, data[..., FEEDS].mean(axis=-1), 0),
        weights=np.where(usable, weight[:, None], 0.0),
        uvw=uvw,
        ant1=ant1,
        ant2=ant2,
        uvw_change=earth_rotation_change(
            uvw, interval=interval, declination=model.declination
        ),
    )


def solve_phases_and_subtract(
    columns: tuple[NDArray, ...],
    model: ScreenModel,
    num_antennas: int,
    options: ScreenOptions,
) -> tuple[NDArray, NDArray]:
    """One interval of phases: the data less the model with the phases, and the phases.

    Where no phases are found, or none are asked for, the model is subtracted as it is.
    """
    vis = select_visibilities(columns, model, options.screen_uvlambda_min)
    phase = np.zeros((num_antennas, model.basis.shape[1]))
    if "phase" in options.screen_model:
        phase = solve_screens(
            blocks=[vis],
            model=model,
            factor=1j,
            num_antennas=num_antennas,
            iterations=options.screen_iterations,
            prior=options.screen_prior,
        )
    data = columns[0]
    residual = data.copy()
    residual[..., FEEDS] -= model.predict(vis, 1j * np.nan_to_num(phase))[..., :1]
    return residual.astype(data.dtype), phase


def solve_amplitudes(
    blocks: list[tuple[NDArray, ...]],
    phases: list[NDArray],
    model: ScreenModel,
    num_antennas: int,
    options: ScreenOptions,
) -> NDArray:
    """One interval of amplitudes, from the blocks of data and phases within it"""
    selected = []
    for columns, phase in zip(blocks, phases, strict=True):
        vis = select_visibilities(columns, model, options.screen_uvlambda_min)
        # Phases that are not known would look like a loss of amplitude
        known = np.isfinite(phase).all(axis=1)
        weights = vis.weights * (known[vis.ant1] & known[vis.ant2])[:, None]
        selected.append(vis._replace(weights=weights))

    log_amplitude = solve_screens(
        blocks=selected,
        model=model,
        factor=1.0,
        num_antennas=num_antennas,
        held=[1j * np.nan_to_num(phase) for phase in phases],
        iterations=options.screen_iterations,
        prior=options.screen_prior,
    )
    # Calibrated data this far out is of an antenna that does not see the sky
    log_amplitude[np.abs(log_amplitude[:, 0]) > np.log(2)] = np.nan
    return log_amplitude


def split_times(times: NDArray, interval: float) -> tuple[tuple[int, ...], NDArray]:
    """How many of ``times`` are in each interval of about ``interval`` seconds, and the
    centre of each. They have to be in order.

    The interval is rounded to whole integrations, and every time is nearer to the
    centre of its own interval than to any other, as solutions are looked up by the
    nearest time.
    """
    if np.any(np.diff(times) < 0):
        msg = "The rows of the measurement set are not in order of time"
        raise ValueError(msg)
    gaps = np.diff(np.unique(times))
    integration = float(np.median(gaps)) if len(gaps) else interval
    interval = max(round(interval / integration), 1) * integration
    # The first time is the middle of an integration, not the start of the interval
    start = times[0] - integration / 2
    slots, counts = np.unique(np.floor((times - start) / interval), return_counts=True)
    centres = start + (slots + 0.5) * interval
    return tuple(int(count) for count in counts), centres


def get_channel_widths(ms: MS) -> NDArray[np.floating]:
    """Width of each channel, in Hz"""
    from casacore.tables import table

    with table(f"{ms.path}/SPECTRAL_WINDOW", ack=False) as tab:
        return np.abs(np.squeeze(tab.getcol("CHAN_WIDTH"), axis=0))


def add_column(ms: MS, column: str) -> None:
    """Add a column that is like the one the measurement set tracks, if not there"""
    from casacore.tables import makecoldesc, table

    with table(str(ms.path), ack=False, readonly=False) as tab:
        if column not in tab.colnames():
            description = makecoldesc(ms.column, tab.getcoldesc(ms.column))
            description["name"] = column
            tab.addcols(description)


def solve_and_subtract_screens(
    ms: MS,
    source_list: Path,
    output_column: str,
    output_screens: Path,
    screen_options: ScreenOptions,
    dask_client: Any | None = None,
) -> tuple[MS, Path]:
    """Solve for the screens of a beam with its whole model, and write the data less
    that model, with the phases of the screens, to ``output_column``.

    Nothing is ever corrected in the data, as no one correction is right for every
    direction. ``ms`` has to track the data from before any model was subtracted.
    """
    import dask
    import dask.array as da
    from casacore.tables import table
    from daskms import xds_from_ms, xds_to_table

    if output_column == ms.column:
        msg = f"{output_column=} is the column that is read"
        raise ValueError(msg)
    with_phase = "phase" in screen_options.screen_model
    with_amplitude = "amplitude" in screen_options.screen_model
    if (
        with_amplitude
        and screen_options.screen_amplitude_interval < screen_options.screen_interval
    ):
        msg = "The interval of the amplitudes is shorter than that of the phases"
        raise ValueError(msg)

    add_column(ms=ms, column=output_column)
    with table(str(ms.path), ack=False) as tab:
        times = tab.getcol("TIME")
        for key in ("FIELD_ID", "DATA_DESC_ID"):
            if len(np.unique(tab.getcol(key))) != 1:
                msg = f"{ms.path} has more than one {key}"
                raise ValueError(msg)
    with table(f"{ms.path}/FIELD", ack=False) as tab:
        phase_centre = np.squeeze(tab.getcol("PHASE_DIR"))
    frequency = get_freqs_from_ms(ms=ms)
    with table(f"{ms.path}/ANTENNA", ack=False) as tab:
        antenna_names = np.array(tab.getcol("NAME"))
        antenna_positions = tab.getcol("POSITION")

    sky = load_sky_components(
        source_list=source_list, phase_centre=phase_centre, frequency=frequency
    )
    # Scaled so that every term is about 1 at most over the model
    radius = max(float(np.linalg.norm(sky.lm, axis=1).max()), 1e-4)
    basis = screen_basis(lm=sky.lm, order=screen_options.screen_order, radius=radius)

    chunks, block_times = split_times(times, interval=screen_options.screen_interval)
    logger.info(
        f"Solving {len(chunks)} intervals with {len(sky.lm)} components and {basis.shape[1]} screen terms"
    )
    # Measured at about 25 ns for each component of a visibility, a third more when
    # smeared, and about 6 passes
    passes = 6 * (with_phase + with_amplitude) + 1
    hours = 25e-9 * len(times) * len(frequency) * len(sky.lm) * passes / 3600
    logger.info(f"Expecting this to take in the order of {hours:.1f} core hours")
    (dataset,) = xds_from_ms(
        str(ms.path),
        columns=[
            ms.column,
            *("FLAG", "FLAG_ROW", "WEIGHT", "UVW", "ANTENNA1", "ANTENNA2"),
            "INTERVAL",
        ],
        chunks={"row": chunks},
    )
    columns = [dataset[ms.column].data, dataset.FLAG.data]
    columns = [column.rechunk({1: -1, 2: -1}).to_delayed() for column in columns]
    columns += [
        dataset[name].data.to_delayed()
        for name in ("FLAG_ROW", "WEIGHT", "UVW", "ANTENNA1", "ANTENNA2", "INTERVAL")
    ]
    blocks = list(zip(*(column.ravel() for column in columns), strict=True))

    shared = {
        "model": dask.delayed(
            ScreenModel(
                sky=sky,
                basis=basis,
                frequency=frequency,
                channel_width=get_channel_widths(ms=ms),
                declination=float(phase_centre[1]),
                smearing=screen_options.screen_smearing,
            ),
            traverse=False,
        ),
        "num_antennas": len(antenna_names),
        "options": screen_options,
    }
    solved = [
        dask.delayed(solve_phases_and_subtract, nout=2)(block, **shared)
        for block in blocks
    ]
    phases = [phase for _, phase in solved]
    amplitudes, amplitude_times = [], np.array([])
    if with_amplitude:
        counts, amplitude_times = split_times(
            block_times, interval=screen_options.screen_amplitude_interval
        )
        edges = np.cumsum([0, *counts])
        amplitudes = [
            dask.delayed(solve_amplitudes)(
                blocks[start:stop], phases[start:stop], **shared
            )
            for start, stop in zip(edges[:-1], edges[1:], strict=True)
        ]
    data = dataset[ms.column]
    residual = da.concatenate(
        [
            da.from_delayed(block, shape=(rows, *data.shape[1:]), dtype=data.dtype)
            for (block, _), rows in zip(solved, chunks, strict=True)
        ]
    )
    writes = xds_to_table(
        dataset.assign(**{output_column: (data.dims, residual)}),
        str(ms.path),
        [output_column],
    )
    # A dask-ms dataset can not be unpickled from another process, but its arrays can
    written = [
        variable.data
        for write in (writes if isinstance(writes, list) else [writes])
        for variable in write.data_vars.values()
    ]
    assert written, "Nothing would be written"
    work = [written, phases, amplitudes]
    if dask_client is not None:
        _, phases, amplitudes = dask_client.gather(dask_client.compute(work))
    else:
        _, phases, amplitudes = dask.compute(*work)

    shape = (-1, len(antenna_names), basis.shape[1])
    screens = AntennaScreens(
        phase=np.reshape(phases if with_phase else [], shape),
        times=block_times if with_phase else np.array([]),
        log_amplitude=np.reshape(amplitudes, shape),
        amplitude_times=amplitude_times,
        order=screen_options.screen_order,
        radius=radius,
        phase_centre=phase_centre,
        frequency=float(frequency.mean()),
        antenna_names=antenna_names,
        antenna_positions=antenna_positions,
    )
    for name, values in (
        ("phases", screens.phase),
        ("amplitudes", screens.log_amplitude),
    ):
        missing = np.isnan(values).any(axis=-1)
        if missing.any():
            logger.warning(
                f"No {name} found for {missing.all(axis=1).sum()} of {len(missing)} intervals, and {missing.mean():.1%} of antennas and intervals"
            )
    return ms.with_options(column=output_column), screens.save(output=output_screens)


def write_phase_h5parm(
    screens: AntennaScreens, radec: NDArray, output: Path, name: str = "island"
) -> Path:
    """Write the phase of every antenna towards one direction, as ``phase000``"""
    import h5py
    from africanus.coordinates import radec_to_lm

    lm = radec_to_lm(np.atleast_2d(radec), screens.phase_centre)
    phases = screens.phases(lm=lm)[..., 0]
    # Axes of one value are kept, as wsclean looks up a direction and a frequency
    values = phases[:, None, :, None]
    axes = np.bytes_("time,freq,ant,dir")

    output.parent.mkdir(parents=True, exist_ok=True)
    with h5py.File(output, "w") as h5parm:
        solset = h5parm.create_group("sol000")
        solset.attrs["h5parm_version"] = np.bytes_("1.0")
        antennas = np.array(
            list(zip(screens.antenna_names, screens.antenna_positions, strict=True)),
            dtype=[("name", "S16"), ("position", "<f4", (3,))],
        )
        solset.create_dataset("antenna", data=antennas)
        source = np.array(
            [(name, np.squeeze(radec))], dtype=[("name", "S128"), ("dir", "<f4", (2,))]
        )
        solset.create_dataset("source", data=source)
        soltab = solset.create_group("phase000")
        soltab.attrs["TITLE"] = np.bytes_("phase")
        soltab.create_dataset("time", data=screens.times)
        soltab.create_dataset("freq", data=np.array([screens.frequency]))
        soltab.create_dataset("ant", data=antennas["name"])
        soltab.create_dataset("dir", data=source["name"])
        for key, array in (("val", values), ("weight", np.ones_like(values))):
            soltab.create_dataset(key, data=array).attrs["AXES"] = axes

    return output


def write_island_gains(
    screens: AntennaScreens, region: CubletRegion, output_dir: Path
) -> dict[str, Any]:
    """Write the gains of an island, and the one facet that covers its window.
    Returns the wsclean options that apply them."""
    masks = region.fits_mask
    mask_fits = masks and (masks.mask_fits or masks.scale_mask_fits)
    assert mask_fits is not None, "The mask of the island gives the sky of its window"
    wcs = WCS(fits.getheader(mask_fits)).celestial

    def sky_position(x: float, y: float) -> tuple[float, float]:
        position = wcs.pixel_to_world(x, y).icrs
        return float(position.ra.deg), float(position.dec.deg)

    centre = sky_position(region.size // 2, region.size // 2)
    # Beyond the window, so that no pixel of its edge is left out of the facet
    low, high = -5, region.size + 4
    corners = [
        sky_position(x, y)
        for x, y in ((low, low), (high, low), (high, high), (low, high))
    ]
    vertices = ",".join(f"{value:.8f}" for corner in corners for value in corner)

    output_dir.mkdir(parents=True, exist_ok=True)
    facet = output_dir / "facet.reg"
    facet.write_text(
        'fk5\npolygon({}) # text="island"\npoint({:.8f},{:.8f})\n'.format(
            vertices, *centre
        )
    )
    h5parm = write_phase_h5parm(
        screens=screens, radec=np.deg2rad(centre), output=output_dir / "island.h5"
    )
    return {
        "facet_regions": facet,
        "apply_facet_solutions": (str(h5parm), "phase000"),
    }
