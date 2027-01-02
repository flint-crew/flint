"""Direction dependent gains held as a smooth screen for each antenna (experimental).

The phase, or log amplitude, of an antenna is a low order polynomial over the beam,
and is solved for in intervals of time. Only phases are ever applied. Amplitudes are
saved to be looked at. A model component is given the phase of its own position,
so there are no facets. Intervals share nothing, so each is a task of its own: it
predicts the model, solves for the screens, and writes the data less the model.

Visibilities follow ``V_pq = g_p M_pq conj(g_q)`` with ``g = exp(log amplitude +
i phase)``, which is how DP3 and wsclean read the phases of an h5parm.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, NamedTuple

import numba
import numpy as np
from astropy.io import fits
from astropy.wcs import WCS
from numpy.typing import NDArray

from flint.cublet.islands import CubletRegion
from flint.logging import logger
from flint.ms import MS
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
    """Seconds of data each set of screens is solved with"""
    screen_iterations: int = 15
    """Most iterations of the solver"""
    screen_prior: float = 1.0
    """Expected size of each screen term, in radians or log amplitude, which holds back terms the data do not constrain"""
    screen_uvlambda_min: float = 0.0
    """Shorter baselines are not solved with, in wavelengths. The model is still subtracted from them"""


class AntennaScreens(NamedTuple):
    """The screens of every antenna of a beam"""

    coefficients: NDArray[np.complexfloating]
    """Log amplitude, and phase in radians as the imaginary part, of shape (time, antenna, term)"""
    times: NDArray[np.floating]
    """Centre of each interval, as in the TIME column"""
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
        """Phase towards each direction, of shape (time, antenna, direction)"""
        basis = screen_basis(lm=lm, order=self.order, radius=self.radius)
        return self.coefficients.imag @ basis.T

    def amplitude_slopes(self) -> NDArray[np.floating]:
        """Slope of the log amplitude of each antenna, less the mean of the array, of
        shape (time, antenna, 2) for a step of ``radius`` in l and m.

        The mean is taken out as errors in the flux of the model look the same to
        every antenna.
        """
        assert self.order > 0, "The screens have no slope"
        slopes = self.coefficients.real[..., 1:3]
        return slopes - slopes.mean(axis=1, keepdims=True)

    def pointing_offsets(self, dish_diameter: float = 12.0) -> NDArray[np.floating]:
        """The l and m each antenna points away from the mean of the array, in radians,
        of shape (time, antenna, 2).

        This takes the beam to be a Gaussian, whose log is a parabola, so moving it adds
        a slope. ``holography_pointing_offsets`` uses the measured beam instead.
        """
        fwhm = 1.09 * 299792458.0 / self.frequency / dish_diameter
        return self.amplitude_slopes() / self.radius * fwhm**2 / (4 * np.log(2))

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
def _predict_terms(
    uvw, frequency, lm, spectrum, shape, basis, log_gains, ant1, ant2
):  # pragma: no cover
    num_rows, num_channels, num_terms = len(uvw), len(frequency), basis.shape[1]
    terms = np.zeros((num_rows, num_channels, num_terms), dtype=np.complex128)
    turns = 2 * np.pi / 299792458.0
    width = np.pi / (2 * np.sqrt(np.log(2.0)) * 299792458.0)

    for row in range(num_rows):
        u, v, w = uvw[row]
        for source in range(len(lm)):
            l, m = lm[source]  # noqa: E741
            n = np.sqrt(1 - l * l - m * m) - 1
            delay = turns * (u * l + v * m + w * n)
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
) -> NDArray[np.complexfloating]:
    """Sum the components, each with the gain of its own position, once for each term
    of the screen and weighted by that term. Gives (row, channel, term).

    The first term is always 1, so the first sum is the model. The others are how the
    model changes with the screens.
    """
    return _predict_terms(
        uvw,
        frequency,
        sky.lm,
        sky.spectrum,
        sky.shape,
        basis,
        (coefficients @ basis.T).astype(np.complex128),
        ant1,
        ant2,
    )


def solve_screens(
    data: NDArray,
    weights: NDArray,
    predict: Callable[[NDArray], NDArray],
    ant1: NDArray,
    ant2: NDArray,
    num_antennas: int,
    num_terms: int,
    screen_model: str = "phase",
    iterations: int = 15,
    prior: float = 1.0,
    tolerance: float = 1e-4,
) -> tuple[NDArray[np.complexfloating], NDArray[np.complexfloating]]:
    """Fit the screens of all antennas together, with the whole model, to one interval
    of Stokes I. Gives the (antenna, term) coefficients, and the model seen through them.

    ``data`` and ``weights`` are (row, channel), and ``predict`` is ``predict_terms`` of
    the coefficients. A visibility only depends on the two antennas of its baseline, so
    the normal equations of this Gauss-Newton fit are sums of small blocks.
    """
    # What a log amplitude and a phase each do to the log of a gain
    factors = np.array(
        {"phase": [1j], "amplitude": [1.0], "phase+amplitude": [1.0, 1j]}[screen_model]
    )
    num_unknowns = len(factors) * num_terms
    coefficients = np.zeros((num_antennas, num_terms), dtype=np.complex128)
    # Autocorrelations know nothing of the phase, and hold the noise of the receiver
    weights = np.where((ant1 != ant2)[:, None], weights, 0.0)
    used = weights > 0

    def residual_of(trial: NDArray) -> tuple[NDArray, NDArray]:
        terms = predict(trial)
        return terms, np.where(used, data - terms[..., 0], 0.0)

    def cost_of(residual: NDArray, trial: NDArray) -> float:
        chi = float(np.sum(weights * np.abs(residual) ** 2)) / variance
        return chi + float(np.sum(np.abs(trial) ** 2)) / prior**2

    terms, residual = residual_of(coefficients)
    if not used.any():
        return coefficients, terms[..., 0]

    for _ in range(iterations):
        # Weights are only right relative to each other, so scale by the scatter seen
        variance = float(np.sum(weights * np.abs(residual) ** 2)) / (2 * used.sum())
        if variance == 0:
            break

        scale = weights / variance
        # How each visibility changes with the unknowns of its two antennas
        slopes = [
            (terms[..., None, :] * factor[:, None]).reshape(*used.shape, num_unknowns)
            for factor in (factors, factors.conj())
        ]
        matrix = np.zeros((num_antennas, num_antennas, num_unknowns, num_unknowns))
        vector = np.zeros((num_antennas, num_unknowns))
        for antenna, slope in zip((ant1, ant2), slopes, strict=True):
            weighted = scale[..., None] * slope.conj()
            np.add.at(vector, antenna, np.einsum("rcj,rc->rj", weighted, residual).real)
            for other, other_slope in zip((ant1, ant2), slopes, strict=True):
                np.add.at(matrix, (antenna, other), (weighted.mT @ other_slope).real)

        size = num_antennas * num_unknowns
        normal = matrix.transpose(0, 2, 1, 3).reshape(size, size)
        # Also fixes the phase common to all antennas, which no baseline sees
        normal[np.diag_indices(size)] += 1 / prior**2
        split = (-1, len(factors), num_terms)
        current = (coefficients[:, None] * factors[:, None].conj()).real
        step = np.linalg.solve(normal, vector.ravel() - current.ravel() / prior**2)
        step = (step.reshape(split) * factors[:, None]).sum(axis=1)

        cost = cost_of(residual, coefficients)
        for _ in range(6):
            trial = coefficients + step
            trial_terms, trial_residual = residual_of(trial)
            if cost_of(trial_residual, trial) < cost:
                break
            step = step / 2
        else:
            break
        coefficients, terms, residual = trial, trial_terms, trial_residual
        if np.abs(step).max() < tolerance:
            break

    return coefficients, terms[..., 0]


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


def solve_and_subtract_block(
    data: NDArray,
    flag: NDArray,
    weight: NDArray,
    uvw: NDArray,
    ant1: NDArray,
    ant2: NDArray,
    frequency: NDArray,
    sky: SkyComponents,
    basis: NDArray,
    num_antennas: int,
    options: ScreenOptions,
) -> tuple[NDArray, NDArray]:
    """One interval: the data less the model with its phases, and the coefficients found"""
    feeds = [0, -1]  # XX and YY
    unusable = flag[..., feeds].any(axis=-1) | ~np.isfinite(data[..., feeds]).all(-1)
    stokes_i = np.where(unusable, 0, data[..., feeds].mean(axis=-1))
    uvlambda = np.linalg.norm(uvw, axis=1)[:, None] * frequency / 299792458.0
    usable = ~unusable & (uvlambda >= options.screen_uvlambda_min)
    weights = np.where(usable, weight[:, feeds].mean(axis=1)[:, None], 0.0)

    def predict(trial: NDArray) -> NDArray:
        return predict_terms(
            uvw=uvw,
            frequency=frequency,
            sky=sky,
            basis=basis,
            coefficients=trial,
            ant1=ant1,
            ant2=ant2,
        )

    coefficients, model = solve_screens(
        data=stokes_i,
        weights=weights,
        predict=predict,
        ant1=ant1,
        ant2=ant2,
        num_antennas=num_antennas,
        num_terms=basis.shape[1],
        screen_model=options.screen_model,
        iterations=options.screen_iterations,
        prior=options.screen_prior,
    )
    if options.screen_model != "phase":
        model = predict(1j * coefficients.imag)[..., 0]
    residual = data.copy()
    residual[..., feeds] -= model[..., None]
    return residual.astype(data.dtype), coefficients


def interval_chunks(times: NDArray, interval: float) -> tuple[int, ...]:
    """Rows in each interval of ``interval`` seconds. Rows have to be in order of time"""
    if np.any(np.diff(times) < 0):
        msg = "The rows of the measurement set are not in order of time"
        raise ValueError(msg)
    # The margin keeps an integration on the edge from rounding into the one before
    _, counts = np.unique(
        np.floor((times - times[0]) / interval + 1e-6), return_counts=True
    )
    return tuple(int(count) for count in counts)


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
    from casacore.tables import makecoldesc, table
    from daskms import xds_from_ms, xds_to_table

    if output_column == ms.column:
        msg = f"{output_column=} is the column that is read"
        raise ValueError(msg)

    with table(str(ms.path), ack=False, readonly=False) as tab:
        if output_column not in tab.colnames():
            description = makecoldesc(ms.column, tab.getcoldesc(ms.column))
            description["name"] = output_column
            tab.addcols(description)
        times = tab.getcol("TIME")
        for key in ("FIELD_ID", "DATA_DESC_ID"):
            if len(np.unique(tab.getcol(key))) != 1:
                msg = f"{ms.path} has more than one {key}"
                raise ValueError(msg)
    with table(f"{ms.path}/FIELD", ack=False) as tab:
        phase_centre = np.squeeze(tab.getcol("PHASE_DIR"))
    with table(f"{ms.path}/SPECTRAL_WINDOW", ack=False) as tab:
        frequency = np.squeeze(tab.getcol("CHAN_FREQ"))
    with table(f"{ms.path}/ANTENNA", ack=False) as tab:
        antenna_names = np.array(tab.getcol("NAME"))
        antenna_positions = tab.getcol("POSITION")

    sky = load_sky_components(
        source_list=source_list, phase_centre=phase_centre, frequency=frequency
    )
    # Scaled so that every term is about 1 at most over the model
    radius = max(float(np.linalg.norm(sky.lm, axis=1).max()), 1e-4)
    basis = screen_basis(lm=sky.lm, order=screen_options.screen_order, radius=radius)

    chunks = interval_chunks(times=times, interval=screen_options.screen_interval)
    logger.info(
        f"Solving {len(chunks)} intervals with {len(sky.lm)} components and {basis.shape[1]} screen terms"
    )
    (dataset,) = xds_from_ms(
        str(ms.path),
        columns=[ms.column, "FLAG", "WEIGHT", "UVW", "ANTENNA1", "ANTENNA2"],
        chunks={"row": chunks},
    )
    columns = [dataset[ms.column].data, dataset.FLAG.data]
    columns = [column.rechunk({1: -1, 2: -1}).to_delayed() for column in columns]
    columns += [
        dataset[name].data.to_delayed()
        for name in ("WEIGHT", "UVW", "ANTENNA1", "ANTENNA2")
    ]
    columns = [blocks.ravel() for blocks in columns]

    solve_block = dask.delayed(solve_and_subtract_block, nout=2)
    shared_sky = dask.delayed(sky, traverse=False)
    solved = [
        solve_block(
            *block,
            frequency=frequency,
            sky=shared_sky,
            basis=basis,
            num_antennas=len(antenna_names),
            options=screen_options,
        )
        for block in zip(*columns, strict=True)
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
    work = [written, [coefficients for _, coefficients in solved]]
    if dask_client is not None:
        _, found = dask_client.gather(dask_client.compute(work))
    else:
        _, found = dask.compute(*work)

    edges = np.cumsum([0, *chunks])
    screens = AntennaScreens(
        coefficients=np.stack(found),
        times=np.array(
            [
                times[start:stop].min() / 2 + times[start:stop].max() / 2
                for start, stop in zip(edges[:-1], edges[1:], strict=True)
            ]
        ),
        order=screen_options.screen_order,
        radius=radius,
        phase_centre=phase_centre,
        frequency=float(frequency.mean()),
        antenna_names=antenna_names,
        antenna_positions=antenna_positions,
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
