"""Direction dependent gains held as a smooth screen for each antenna (experimental).

The phase of an antenna is a low order polynomial over the beam, and is solved for
in short intervals of time. A model component is given the phase of its own position,
so there are no facets. Intervals share nothing, so each is a task of its own: it
predicts the model, solves for the screens, and writes the data less the model.

Visibilities follow ``V_pq = g_p M_pq conj(g_q)`` with ``g = exp(i phase)``, which is
how DP3 and wsclean read the phases of an h5parm.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, NamedTuple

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
    screen_order: int = 1
    """Order of the polynomial over the beam. 0 is a phase alone, 1 adds a gradient and 2 a curvature"""
    screen_interval: float = 60.0
    """Seconds of data each set of screens is solved with"""
    screen_cell: float = 5.0
    """Components within a cell of this many arcminutes share a phase. Each cell needs the memory of a model column"""
    screen_iterations: int = 15
    """Most iterations of the solver"""
    screen_prior: float = 1.0
    """Expected size of each screen term, in radians, which holds back terms the data do not constrain"""
    screen_uvlambda_min: float = 0.0
    """Shorter baselines are not solved with, in wavelengths. The model is still subtracted from them"""


class AntennaScreens(NamedTuple):
    """The screens of every antenna of a beam"""

    coefficients: NDArray[np.floating]
    """Radians, of shape (time, antenna, term)"""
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
        return (
            self.coefficients
            @ screen_basis(lm=lm, order=self.order, radius=self.radius).T
        )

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


class SkyCells(NamedTuple):
    """Model components, and the cell of sky each is in"""

    components: dict[str, NDArray]
    """Arguments of the ``codex-africanus`` prediction, one entry for each component"""
    cell_of: NDArray[np.integer]
    """Cell of each component"""
    lm: NDArray[np.floating]
    """Centre of each cell, of shape (cell, 2)"""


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


def _differential(
    coefficients: NDArray, basis: NDArray, ant1: NDArray, ant2: NDArray
) -> NDArray[np.complexfloating]:
    """The gain of each baseline towards each direction, of shape (row, direction)"""
    phases = coefficients @ basis.T
    return np.exp(1j * (phases[ant1] - phases[ant2])).astype(np.complex64)


def corrupt_and_sum(
    model: NDArray,
    coefficients: NDArray,
    basis: NDArray,
    ant1: NDArray,
    ant2: NDArray,
) -> NDArray[np.complexfloating]:
    """Give each direction of a (row, channel, direction) model its gain, and add them"""
    gains = _differential(coefficients, basis, ant1, ant2)
    return np.einsum("rcd,rd->rc", model, gains, optimize=True)


def solve_screens(
    data: NDArray,
    weights: NDArray,
    model: NDArray,
    basis: NDArray,
    ant1: NDArray,
    ant2: NDArray,
    num_antennas: int,
    iterations: int = 15,
    prior: float = 1.0,
    tolerance: float = 1e-4,
) -> NDArray[np.floating]:
    """Fit the screens of all antennas together, towards all directions at once, to
    one interval of Stokes I.

    ``data`` and ``weights`` are (row, channel), and ``model`` adds a direction. The
    result is (antenna, term). A visibility only depends on the two antennas of its
    baseline, so the normal equations of this Gauss-Newton fit are sums of small blocks.
    """
    num_terms = basis.shape[1]
    coefficients = np.zeros((num_antennas, num_terms))
    # Autocorrelations know nothing of the phase
    weights = np.where((ant1 != ant2)[:, None], weights, 0.0)
    used = weights > 0
    if not used.any():
        return coefficients

    def residual_of(trial: NDArray) -> tuple[NDArray, NDArray]:
        gains = _differential(trial, basis, ant1, ant2)
        # One sum over directions for each term. That of the first term is the model
        terms = (model * gains[:, None, :]) @ basis.astype(np.float32)
        return terms, np.where(used, data - terms[..., 0], 0.0)

    def cost_of(residual: NDArray, trial: NDArray) -> float:
        chi = float(np.sum(weights * np.abs(residual) ** 2)) / variance
        return chi + float(np.sum(trial**2)) / prior**2

    terms, residual = residual_of(coefficients)
    for _ in range(iterations):
        # Weights are only right relative to each other, so scale by the scatter seen
        variance = float(np.sum(weights * np.abs(residual) ** 2)) / (2 * used.sum())
        if variance == 0:
            break

        scale = weights / variance
        row_matrix = np.einsum(
            "rc,rcj,rck->rjk", scale, terms.conj(), terms, optimize=True
        ).real
        row_vector = np.einsum(
            "rc,rcj,rc->rj", scale, (1j * terms).conj(), residual, optimize=True
        ).real

        matrix = np.zeros((num_antennas, num_antennas, num_terms, num_terms))
        np.add.at(matrix, (ant1, ant1), row_matrix)
        np.add.at(matrix, (ant2, ant2), row_matrix)
        np.add.at(matrix, (ant1, ant2), -row_matrix)
        np.add.at(matrix, (ant2, ant1), -row_matrix)
        vector = np.zeros((num_antennas, num_terms))
        np.add.at(vector, ant1, row_vector)
        np.add.at(vector, ant2, -row_vector)

        size = num_antennas * num_terms
        normal = matrix.transpose(0, 2, 1, 3).reshape(size, size)
        # Also fixes the phase common to all antennas, which no baseline sees
        normal[np.diag_indices(size)] += 1 / prior**2
        step = np.linalg.solve(
            normal, (vector - coefficients / prior**2).ravel()
        ).reshape(num_antennas, num_terms)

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

    return coefficients


def load_sky_cells(source_list: Path, phase_centre: NDArray, cell: float) -> SkyCells:
    """Read a wsclean source list, grouping its components into cells of sky.

    Cells follow position and not island, as the number of an island only holds
    within a cycle. ``cell`` is the width in radians.
    """
    from africanus.coordinates import radec_to_lm
    from crystalball.wsclean import import_from_wsclean

    model = import_from_wsclean(str(source_list))
    lm = radec_to_lm(model.radec, phase_centre)
    _, cell_of = np.unique(np.round(lm / cell), axis=0, return_inverse=True)
    cell_of = cell_of.reshape(-1)
    counts = np.bincount(cell_of)
    centres = np.stack(
        [np.bincount(cell_of, weights=lm[:, axis]) / counts for axis in (0, 1)], axis=1
    )
    logger.info(f"{len(lm)} components are in {len(centres)} cells")
    return SkyCells(
        components={
            "lm": lm,
            "source_type": model.source_type,
            "flux": model.flux,
            "coeffs": model.spi,
            "log_poly": model.log_poly,
            "ref_freq": model.ref_freq,
            "gauss_shape": model.gauss_shape,
        },
        cell_of=cell_of,
        lm=centres,
    )


def predict_cells(
    uvw: NDArray, frequency: NDArray, sky: SkyCells
) -> NDArray[np.complexfloating]:
    """Predict each cell on its own, giving (row, channel, cell). No gains are applied"""
    from africanus.rime import wsclean_predict

    num_cells = len(sky.lm)
    model = np.zeros((len(uvw), len(frequency), num_cells), dtype=np.complex64)
    for cell in range(num_cells):
        chosen = sky.cell_of == cell
        model[..., cell] = wsclean_predict(
            uvw,
            frequency=frequency,
            **{name: values[chosen] for name, values in sky.components.items()},
        )[..., 0]
    return model


def solve_and_subtract_block(
    data: NDArray,
    flag: NDArray,
    weight: NDArray,
    uvw: NDArray,
    ant1: NDArray,
    ant2: NDArray,
    frequency: NDArray,
    sky: SkyCells,
    basis: NDArray,
    num_antennas: int,
    options: ScreenOptions,
) -> tuple[NDArray, NDArray]:
    """One interval: the data less the corrupted model, and the coefficients found"""
    model = predict_cells(uvw=uvw, frequency=frequency, sky=sky)

    feeds = [0, -1]  # XX and YY
    unusable = flag[..., feeds].any(axis=-1) | ~np.isfinite(data[..., feeds]).all(-1)
    stokes_i = np.where(unusable, 0, data[..., feeds].mean(axis=-1))
    uvlambda = np.linalg.norm(uvw, axis=1)[:, None] * frequency / 299792458.0
    usable = ~unusable & (uvlambda >= options.screen_uvlambda_min)
    weights = np.where(usable, weight[:, feeds].mean(axis=1)[:, None], 0.0)

    coefficients = solve_screens(
        data=stokes_i,
        weights=weights,
        model=model,
        basis=basis,
        ant1=ant1,
        ant2=ant2,
        num_antennas=num_antennas,
        iterations=options.screen_iterations,
        prior=options.screen_prior,
    )
    residual = data.copy()
    residual[..., feeds] -= corrupt_and_sum(
        model=model, coefficients=coefficients, basis=basis, ant1=ant1, ant2=ant2
    )[..., None]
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
    that model, corrupted by the screens, to ``output_column``.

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

    sky = load_sky_cells(
        source_list=source_list,
        phase_centre=phase_centre,
        cell=np.deg2rad(screen_options.screen_cell / 60),
    )
    # Scaled so that every term is about 1 at most over the model
    radius = max(float(np.linalg.norm(sky.lm, axis=1).max()), 1e-4)
    basis = screen_basis(lm=sky.lm, order=screen_options.screen_order, radius=radius)

    chunks = interval_chunks(times=times, interval=screen_options.screen_interval)
    logger.info(f"Solving {len(chunks)} intervals with {basis.shape[1]} screen terms")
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
