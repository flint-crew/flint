"""Test whether pointing errors can be found in real data, by adding a known one.

What a few dishes that point away would change is added to the data, with the sources,
phases and amplitudes already found for it. The screens are then solved for again, and
the change in pointing compared with what was put in.

This tests the solver on real noise, flags and coverage. It can not show an error that
is there before and after, such as that of a model that misses flux. The same beam is
also used to add the error and to find it, so it says nothing of whether that beam is
right.
"""

from __future__ import annotations

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

import numpy as np
from capn_crunch import BaseOptions, add_options_to_parser, create_options_from_parser
from numpy.typing import NDArray

from flint.coadd.linmos import compute_pb_rotation_alpha
from flint.cublet.pointing import (
    LogBeam,
    SolvedBeam,
    find_pointing,
    local_axes,
    motion_of_beam,
    move_beam,
)
from flint.cublet.screens import (
    FEEDS,
    AntennaScreens,
    ScreenOptions,
    SkyComponents,
    add_column,
    earth_rotation_change,
    get_channel_widths,
    load_sky_components,
    predict_model,
    screen_basis,
    solve_and_subtract_screens,
)
from flint.logging import logger
from flint.misc.holo import load_beam_response
from flint.ms import MS, get_freqs_from_ms, get_pol_axis_as_rad
from flint.sky_model import get_beam_number


class InjectPointingOptions(BaseOptions):
    """Options of the pointing error that is added"""

    antennas: tuple[str, ...] = ()
    """Names of the antennas to move. Three that were solved for are picked if none are given"""
    offset_arcsec: tuple[float, float] = (30.0, 0.0)
    """How far to point them away, in l and m"""
    roll_deg: float = 0.0
    """How far to roll them, from north through east"""
    boresight_deg: tuple[float, float] | None = None
    """RA and Dec the dishes point at and roll about. The centre of the beam if not given"""
    min_response: float = 0.2
    """Sources where any channel of the beam has less response are not used to find the pointing. They are still moved"""
    injected_column: str = "INJECTED_DATA"
    """Column the data with the error added are written to"""
    residual_column: str = "INJECTED_RESIDUAL"
    """Column the solver writes what is left of them to"""
    max_workers: int = 8
    """Number of threads"""


class Recovery(NamedTuple):
    """What came back of an error that was added. NaN where there is no solution"""

    antennas: list[str]
    """The antennas that were moved"""
    expected: NDArray[np.floating]
    """The l and m the beam was moved by, in radians"""
    found: NDArray[np.floating]
    """The l and m found for those antennas, in radians, of shape (time, antenna, 2)"""
    others: NDArray[np.floating]
    """The same for the antennas that were left alone, which should not have moved"""

    @property
    def fraction(self) -> NDArray[np.floating]:
        """How much of the error came back for each antenna, along the way it was moved"""
        along = self.found @ self.expected / (self.expected @ self.expected)
        return np.nanmean(along, axis=0)


def pick_antennas(screens: AntennaScreens, names: tuple[str, ...]) -> list[int]:
    """Index of each antenna to move"""
    known = list(screens.antenna_names)
    if not names:
        solved = np.isfinite(screens.log_amplitude).all(axis=2).mean(axis=0)
        candidates = np.flatnonzero(solved > 0.9)
        if len(candidates) < 6:
            msg = "Too few antennas have amplitudes to pick from"
            raise ValueError(msg)
        return [int(part[0]) for part in np.array_split(candidates, 3)]
    missing = [name for name in names if name not in known]
    if missing:
        msg = f"No antennas called {missing}, only {known}"
        raise ValueError(msg)
    picked = [known.index(name) for name in names]
    if 2 * len(picked) > len(known):
        msg = "Offsets are from the mean of the array, so most of it has to stay put"
        raise ValueError(msg)
    return picked


def nearest_interval(times: NDArray, centres: NDArray) -> NDArray[np.integer]:
    """Index of the interval each time is in"""
    return np.abs(times[:, None] - centres).argmin(axis=1)


def inject_pointing(
    ms: MS,
    source_list: Path,
    screens: AntennaScreens,
    log_beams: list[tuple[NDArray, LogBeam]],
    motion: NDArray,
    antennas: list[int],
    output_column: str,
    smearing: bool = True,
    max_workers: int = 8,
) -> MS:
    """Add what moving the beam of some antennas changes, to a new column.

    ``log_beams`` has the beam of each group of channels, and ``motion`` is the l, m and
    roll of the beam. The change is smeared as the solver takes the data to be.
    """
    from casacore.tables import table

    frequency = get_freqs_from_ms(ms=ms)
    channel_width = get_channel_widths(ms=ms)
    sky = load_sky_components(source_list, screens.phase_centre, frequency)
    basis = screen_basis(sky.lm, order=screens.order, radius=screens.radius)

    changes = [
        (log_beam(move_beam(sky.lm, motion[None])[0]) - log_beam(sky.lm)) / 2
        for _, log_beam in log_beams
    ]

    def add_change(columns: tuple[NDArray, ...], log_gains: NDArray) -> NDArray:
        """One stretch of data that has the same gains"""
        data, uvw, ant1, ant2, interval = columns
        moved = np.isin(ant1, antennas) | np.isin(ant2, antennas)
        moved &= np.isfinite(uvw).all(axis=1)
        uvw_change = earth_rotation_change(
            uvw[moved], interval[moved], declination=screens.phase_centre[1]
        )
        for (channels, _), change in zip(log_beams, changes, strict=True):
            away = log_gains.copy()
            away[antennas] += change
            part = SkyComponents(sky.lm, sky.spectrum[:, channels], sky.shape)
            with_error, without = (
                predict_model(
                    uvw=uvw[moved],
                    frequency=frequency[channels],
                    sky=part,
                    log_gains=gains,
                    ant1=ant1[moved],
                    ant2=ant2[moved],
                    channel_width=channel_width[channels] if smearing else None,
                    uvw_change=uvw_change if smearing else None,
                )
                for gains in (away, log_gains)
            )
            for feed in FEEDS:
                data[np.ix_(moved, channels, [feed])] += (with_error - without)[
                    ..., None
                ]
        return data

    add_column(ms=ms, column=output_column)
    with (
        table(str(ms.path), ack=False, readonly=False) as tab,
        ThreadPoolExecutor(max_workers) as pool,
    ):
        times = tab.getcol("TIME")
        amplitude_idx = nearest_interval(times, screens.amplitude_times)
        gain_idx = [amplitude_idx]
        if len(screens.times):
            gain_idx.append(nearest_interval(times, screens.times))
        # Integrations share their gains, and are small enough to hold many of
        steps = np.any([np.diff(idx) != 0 for idx in (times, *gain_idx)], axis=0)
        starts = np.concatenate([[0], np.flatnonzero(steps) + 1])
        counts = np.diff([*starts, len(times)])

        for first in range(0, len(starts), max_workers):
            batch = list(zip(starts, counts, strict=True))[first : first + max_workers]
            work = []
            for start, count in batch:
                log_gains = np.nan_to_num(
                    screens.log_amplitude[amplitude_idx[start]]
                ).astype(complex)
                if len(screens.times):
                    log_gains += 1j * np.nan_to_num(screens.phase[gain_idx[1][start]])
                columns = tuple(
                    tab.getcol(key, startrow=int(start), nrow=int(count))
                    for key in (ms.column, "UVW", "ANTENNA1", "ANTENNA2", "INTERVAL")
                )
                work.append(pool.submit(add_change, columns, log_gains @ basis.T))
            for (start, count), result in zip(batch, work, strict=True):
                tab.putcol(
                    output_column, result.result(), startrow=int(start), nrow=int(count)
                )
    return ms.with_options(column=output_column)


def recover_pointing(
    ms: MS,
    source_list: Path,
    screens_path: Path,
    holofile: Path,
    inject_options: InjectPointingOptions,
    screen_options: ScreenOptions,
    beam: int | None = None,
) -> Recovery:
    """Add a pointing error to the data, and see how much of it the solver finds.

    Args:
        ms (MS): The data, tracking the column that ``screens_path`` was solved from
        source_list (Path): The components it was solved with
        screens_path (Path): Screens with amplitudes, of order 1 or more
        holofile (Path): Holography cube of the same footprint and band
        inject_options (InjectPointingOptions): The error to add
        screen_options (ScreenOptions): As the screens were solved with. Their model and order are read from the screens
        beam (int | None, optional): Beam of the cube. Found from the measurement set if None. Defaults to None.

    Returns:
        Recovery: What was put in, and what came back
    """
    import dask

    written = {inject_options.injected_column, inject_options.residual_column}
    if ms.column in written or len(written) != 2:
        msg = "The column that is read and the two that are written have to differ"
        raise ValueError(msg)
    screens = AntennaScreens.load(screens_path)
    if not len(screens.amplitude_times):
        msg = f"{screens_path} holds no amplitudes"
        raise ValueError(msg)

    antennas = pick_antennas(screens, names=inject_options.antennas)
    names = [str(screens.antenna_names[idx]) for idx in antennas]
    beam = get_beam_number(ms.path) if beam is None else beam
    beam_axes = local_axes(screens.phase_centre)
    boresight = inject_options.boresight_deg
    dish_axes = (
        beam_axes if boresight is None else local_axes(np.deg2rad(np.array(boresight)))
    )
    offset = np.deg2rad(np.array(inject_options.offset_arcsec) / 3600)
    motion = motion_of_beam(beam_axes, dish_axes) @ np.array(
        [*offset, np.deg2rad(inject_options.roll_deg)]
    )
    if not motion[:2].any():
        msg = "The beam is not moved, so there is nothing to find"
        raise ValueError(msg)

    # The beam changes over the band, which the solver knows nothing of
    frequency = get_freqs_from_ms(ms=ms)
    response = load_beam_response(holofile=holofile, beam=beam)
    alpha = compute_pb_rotation_alpha(pol_axis=get_pol_axis_as_rad(ms=ms))
    groups = np.array_split(np.arange(len(frequency)), min(8, len(frequency)))
    log_beams = [(idx, LogBeam(response, frequency[idx], alpha)) for idx in groups]

    logger.info(f"Moving the beam of {names} by {np.rad2deg(motion[:2]) * 3600} arcsec")
    injected = inject_pointing(
        ms=ms,
        source_list=source_list,
        screens=screens,
        log_beams=log_beams,
        motion=motion,
        antennas=antennas,
        output_column=inject_options.injected_column,
        smearing=not screen_options.screen_no_smearing,
        max_workers=inject_options.max_workers,
    )
    with dask.config.set(num_workers=inject_options.max_workers):
        _, injected_path = solve_and_subtract_screens(
            ms=injected,
            source_list=source_list,
            output_column=inject_options.residual_column,
            output_screens=screens_path.with_suffix(".injected.npz"),
            screen_options=screen_options.with_options(
                screen_model="phase+amplitude" if len(screens.times) else "amplitude",
                screen_order=screens.order,
            ),
        )
    again = AntennaScreens.load(injected_path)
    if len(again.amplitude_times) != len(screens.amplitude_times):
        msg = "The intervals are not those the screens were solved with"
        raise ValueError(msg)

    before, after = (
        find_pointing(
            [SolvedBeam(each, ms, source_list, beam)],
            holofile=holofile,
            min_response=inject_options.min_response,
        ).offsets
        for each in (screens, again)
    )
    change = after - before
    others = np.delete(change, antennas, axis=1)
    # Moving some dishes also moves the mean of the array that all are measured from
    shift = np.nanmean(others, axis=1, keepdims=True)
    recovery = Recovery(
        antennas=names,
        expected=motion[:2],
        found=change[:, antennas] - shift,
        others=others - shift,
    )

    for idx, name in enumerate(names):
        east, north = np.rad2deg(np.nanmean(recovery.found[:, idx], axis=0)) * 3600
        solved = np.isfinite(recovery.found[:, idx, 0]).sum()
        logger.info(
            f"{name}: found {east:.1f} {north:.1f} arcsec in {solved} of {len(change)} intervals, {recovery.fraction[idx]:.0%} of what was added"
        )
    moved = np.rad2deg(np.nanstd(recovery.others)) * 3600
    logger.info(f"The other antennas moved by {moved:.1f} arcsec rms")
    return recovery


def get_parser() -> ArgumentParser:
    parser = ArgumentParser(
        description="Add a known pointing error to real data, and see whether it is found again. Writes two columns to the measurement set"
    )
    parser.add_argument("ms", type=Path, help="Measurement set of one beam")
    parser.add_argument(
        "source_list", type=Path, help="Components the screens were solved with"
    )
    parser.add_argument(
        "screens", type=Path, help="Screens with amplitudes, from the cublet flow"
    )
    parser.add_argument("holofile", type=Path, help="Holography cube")
    parser.add_argument(
        "--column", default="CORRECTED_DATA", help="Column the screens were solved from"
    )
    parser.add_argument(
        "--beam",
        type=int,
        default=None,
        help="Beam of the holography cube. Found from the measurement set if not given",
    )
    parser = add_options_to_parser(parser=parser, options_class=InjectPointingOptions)
    return add_options_to_parser(parser=parser, options_class=ScreenOptions)


def cli() -> None:
    args = get_parser().parse_args()
    recover_pointing(
        ms=MS(path=args.ms, column=args.column),
        source_list=args.source_list,
        screens_path=args.screens,
        holofile=args.holofile,
        inject_options=create_options_from_parser(
            parser_namespace=args, options_class=InjectPointingOptions
        ),
        screen_options=create_options_from_parser(
            parser_namespace=args, options_class=ScreenOptions
        ),
        beam=args.beam,
    )


if __name__ == "__main__":
    cli()
