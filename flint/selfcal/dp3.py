"""Self-calibration with DP3, solving against the model column and applying the solutions."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeAlias

import numpy as np
from casacore.tables import table

from flint.dp3 import (
    DP3ApplyCalOptions,
    DP3DDECalOptions,
    DP3GainCalOptions,
    add_weight_spectrum,
    dp3_applycal,
    dp3_ddecal,
    dp3_gaincal,
    has_weight_spectrum,
)
from flint.logging import logger
from flint.options import MS, BaseOptions
from flint.selfcal.casa import copy_and_clean_ms_casagain
from flint.utils import zip_folder

if TYPE_CHECKING:
    from collections.abc import Iterator

    import h5py

DP3SolveMode: TypeAlias = Literal["dp3ddecal", "dp3gaincal"]


class DP3SelfCalOptions(BaseOptions):
    """Flint's own settings for a round of DP3 self-calibration"""

    normalise_amplitudes: bool = True
    """Normalise amplitude solutions so self-calibration keeps the flux scale (see the DP3 docs)"""
    update_weights: bool = True
    """Scale the weights by the amplitude solutions that are applied (see the DP3 docs)"""
    weight_to_weight_spectrum: bool = False
    """Copy WEIGHT into a new WEIGHT_SPECTRUM column at the first amplitude round, the only column DP3 can scale weights in (see the DP3 docs)"""


def get_soltabs(h5parm: Path) -> list[str]:
    """The names of the solution tables in an h5parm, or none if it is missing or empty."""
    import h5py

    if not h5parm.exists():
        return []
    try:
        with h5py.File(h5parm, "r") as solutions:
            return sorted(
                name
                for solset in solutions.values()
                for name, soltab in solset.items()
                if isinstance(soltab, h5py.Group) and "val" in soltab
            )
    except OSError:
        return []


def get_solve_type(options: DP3DDECalOptions | DP3GainCalOptions) -> str:
    """Find what a round solves for, refusing it if self-calibration cannot apply the solutions.

    This is ``mode`` for DDECal and ``caltype`` for GainCal. Only the types listed
    here can be applied by DP3 applycal; any other, such as ``leakage``, is refused.

    Args:
        options (DP3DDECalOptions | DP3GainCalOptions): The solver options of the round

    Raises:
        ValueError: Raised if self-calibration cannot apply what the round solves for

    Returns:
        str: What the round solves for, e.g. ``scalarphase``
    """
    solve_type = (
        options.mode if isinstance(options, DP3DDECalOptions) else options.caltype
    )
    applicable = (
        "scalar",
        "scalarphase",
        "scalaramplitude",
        "diagonal",
        "diagonalphase",
        "diagonalamplitude",
        "fulljones",
        "tec",
        "tec+phase",
        "rotation",
        "rotation+diagonal",
    )
    if solve_type not in applicable:
        msg = f"Self-calibration cannot apply {solve_type} solutions. Solve for one of {applicable}"

        raise ValueError(msg)

    return solve_type


def get_corrections(h5parm: Path, solve_type: str) -> DP3ApplyCalOptions:
    """The applycal corrections for a round's solutions, in the order that undoes them."""
    # TEC solves also write their fit errors, which are not a correction
    soltabs = [name for name in get_soltabs(h5parm) if not name.startswith("error")]
    # DP3 can only apply full-Jones solutions as one correction
    if solve_type == "fulljones":
        return DP3ApplyCalOptions(correction=["fulljones"], soltab=soltabs)
    # DP3 solves rotation+diagonal as the diagonal times the rotation, so the
    # diagonal has to be undone first
    return DP3ApplyCalOptions(
        correction=sorted(soltabs, key=lambda name: name.startswith("rotation"))
    )


def get_axes(soltab: h5py.Group) -> list[str]:
    """The axis names of a solution table, in the order of its ``val`` array."""
    axes = soltab["val"].attrs["AXES"]

    return (axes.decode() if isinstance(axes, bytes) else axes).split(",")


def get_amplitude_soltabs(solutions: h5py.File) -> Iterator[tuple[str, h5py.Group]]:
    """The name and group of each amplitude table in an open h5parm."""
    import h5py

    for solset in solutions.values():
        for name, soltab in solset.items():
            if name.startswith("amplitude") and isinstance(soltab, h5py.Group):
                yield name, soltab


def get_row_hands(soltab: h5py.Group, axes: list[str]) -> np.ndarray:
    """For each polarisation, the index of the parallel hand of its row feed: XX and XY both map to XX."""
    if "pol" not in axes:
        return np.zeros(1, dtype=int)
    pols = list(soltab["pol"].asstr()[:])

    return np.array([pols.index(pol[0] * 2) for pol in pols])


def normalise_soltab(soltab: h5py.Group, name: str) -> h5py.Group:
    """Divide an amplitude table by the median of each of its groups.

    A soltab holds ``val`` and ``weight`` arrays of one shape, with the axis names
    in ``val.attrs["AXES"]``, drawn from ``time,ant,dir,freq,pol`` in any order. A
    polarisation such as ``XX`` or ``XY`` names a row feed and a column feed.

    Each frequency, direction and feed gets one factor: the median of its good
    parallel-hand amplitudes over all times and antennas. A cross-hand is divided
    by its row feed's factor. A group with fewer than two good amplitudes is left alone.

    Args:
        soltab (h5py.Group): The amplitude table, opened for writing. Its ``val`` is overwritten in place
        name (str): How to refer to the table in log messages

    Returns:
        h5py.Group: The same ``soltab``, with its ``val`` normalised
    """
    axes = get_axes(soltab)
    values = soltab["val"][:]
    good = np.isfinite(values) & (soltab["weight"][:] > 0)

    row_hands = get_row_hands(soltab, axes)
    is_parallel = row_hands == np.arange(len(row_hands))
    pol_axis = axes.index("pol") if "pol" in axes else None
    if pol_axis is not None:
        shape = [1] * values.ndim
        shape[pol_axis] = len(row_hands)
        good &= is_parallel.reshape(shape)

    pooled = tuple(axes.index(axis) for axis in ("time", "ant") if axis in axes)
    samples = np.ma.masked_where(~good, values)
    median = np.ma.filled(np.ma.median(samples, axis=pooled, keepdims=True), 1.0)
    count = samples.count(axis=pooled, keepdims=True)
    if pol_axis is not None:
        short = np.count_nonzero(np.compress(is_parallel, count, axis=pol_axis) < 2)
        median = np.take(median, row_hands, axis=pol_axis)
        count = np.take(count, row_hands, axis=pol_axis)
    else:
        short = np.count_nonzero(count < 2)
    if short:
        logger.warning(
            f"{short} groups of {name} have fewer than two good amplitudes and keep their scale"
        )

    soltab["val"][:] = values / np.where(count >= 2, median, 1.0)

    return soltab


def normalise_amplitudes(h5parm: Path) -> Path:
    """Normalise each amplitude table in an h5parm, in place, so self-calibration keeps the flux scale.

    Each frequency solution, direction and feed gets its own factor, the median of
    its good parallel-hand amplitudes across times and antennas. Groups with fewer
    than two good solutions are left alone. See the DP3 docs for why.

    Args:
        h5parm (Path): The solutions to normalise

    Returns:
        Path: The same h5parm
    """
    import h5py

    with h5py.File(h5parm, "r+") as solutions:
        for name, soltab in get_amplitude_soltabs(solutions):
            normalise_soltab(soltab, name=f"{h5parm}:{name}")

    return h5parm


def get_weight_scales(soltab: h5py.Group) -> np.ndarray:
    """The mean square amplitude of each time, antenna and feed of an amplitude table.

    Frequency and direction are averaged over, leaving out bad solutions. Where
    none are good the scale is one.

    Args:
        soltab (h5py.Group): The amplitude table, with ``time`` and ``ant`` among its axes

    Returns:
        np.ndarray: The scales, of shape (time, ant, 2)
    """
    axes = get_axes(soltab)
    values = soltab["val"][:]
    good = np.isfinite(values) & (soltab["weight"][:] > 0)
    squares = np.ma.masked_where(~good, values**2)
    if "pol" not in axes:
        squares, axes = squares[..., np.newaxis], [*axes, "pol"]

    kept = [axes.index(axis) for axis in ("time", "ant", "pol")]
    pooled = [index for index in range(squares.ndim) if index not in kept]
    squares = squares.transpose(*kept, *pooled)
    scales = squares.reshape(*squares.shape[:3], -1).mean(axis=-1).filled(1.0)

    # The first and last polarisations are the parallel hands, be there one, two or four
    return scales[..., [0, -1]]


def scale_weights(ms: MS, h5parm: Path) -> MS:
    """Scale ``WEIGHT`` by the amplitude solutions applied to the data, so data that was scaled up counts for less.

    Each correlation of a row is multiplied by the mean square amplitudes of its
    two antennas' feeds, at the nearest solution time. DP3 itself only updates
    ``WEIGHT_SPECTRUM``, which it is asked to do where that column exists. See the DP3 docs.

    Args:
        ms (MS): The measurement set the solutions were applied to, with the correlations XX, XY, YX and YY
        h5parm (Path): The solutions that were applied

    Returns:
        MS: The same measurement set, with ``WEIGHT`` scaled
    """
    import h5py

    with table(str(ms.path / "ANTENNA"), ack=False) as tab:
        names = tab.getcol("NAME")

    with (
        h5py.File(h5parm, "r") as solutions,
        table(str(ms.path), readonly=False, ack=False) as tab,
    ):
        times, weights = tab.getcol("TIME"), tab.getcol("WEIGHT")
        antennas = tab.getcol("ANTENNA1"), tab.getcol("ANTENNA2")

        factors = np.ones(weights.shape)
        for _, soltab in get_amplitude_soltabs(solutions):
            scales = get_weight_scales(soltab)
            # An antenna DP3 did not solve for looks up the ones added at the end
            scales = np.concatenate([scales, np.ones_like(scales[:, :1])], axis=1)
            solved = list(soltab["ant"].asstr()[:])
            lookup = np.array(
                [solved.index(name) if name in solved else -1 for name in names]
            )
            solution_times = soltab["time"][:]
            slots = np.searchsorted(
                (solution_times[1:] + solution_times[:-1]) / 2, times
            )
            first, second = (scales[slots, lookup[antenna]] for antenna in antennas)
            factors *= first[:, [0, 0, 1, 1]] * second[:, [0, 1, 0, 1]]

        logger.info(
            f"Scaling WEIGHT of {ms.path} by {factors.min():.3g} to {factors.max():.3g}"
        )
        tab.putcol("WEIGHT", (weights * factors).astype(weights.dtype))

    return ms


def dp3_selfcal_ms(
    ms: MS,
    selfcal_round: int = 1,
    mode: DP3SolveMode = "dp3ddecal",
    update_dp3_options: dict[str, Any] | None = None,
    update_dp3_selfcal_options: dict[str, Any] | None = None,
    archive_input_ms: bool = False,
    skip_selfcal: bool = False,
    rename_ms: bool = False,
) -> MS:
    """Self-calibrate a measurement set with DP3 into a new ``roundN`` measurement set.

    The latest corrected data is solved against the model column, and the solutions
    are written to an h5parm beside the new measurement set. Should that h5parm
    already exist, from an earlier attempt, it is applied without solving again.

    Args:
        ms (MS): The measurement set, with the latest corrected data as its column and its model column set
        selfcal_round (int, optional): The self-calibration round, used to name the outputs. Defaults to 1.
        mode (DP3SolveMode, optional): Solve with ``ddecal`` or ``gaincal``. Defaults to "dp3ddecal".
        update_dp3_options (dict[str, Any] | None, optional): Overrides for the solver's default options. Defaults to None.
        update_dp3_selfcal_options (dict[str, Any] | None, optional): Overrides for the default ``DP3SelfCalOptions``. Defaults to None.
        archive_input_ms (bool, optional): Zip the input measurement set once copied. Ignored if ``rename_ms``. Defaults to False.
        skip_selfcal (bool, optional): Make the new measurement set without calibrating it. Defaults to False.
        rename_ms (bool, optional): Rename the input measurement set rather than copy it. Defaults to False.

    Raises:
        ValueError: Raised if self-calibration cannot apply what the round solves for

    Returns:
        MS: The new measurement set, with ``CORRECTED_DATA`` as its column
    """
    options_class = DP3DDECalOptions if mode == "dp3ddecal" else DP3GainCalOptions
    options = options_class().with_options(**(update_dp3_options or {}))
    solve_type = get_solve_type(options)
    selfcal_options = DP3SelfCalOptions().with_options(
        **(update_dp3_selfcal_options or {})
    )
    logger.info(
        f"Self-calibrating {ms.path} with {mode}: {options=} {selfcal_options=}"
    )

    cal_ms = copy_and_clean_ms_casagain(
        ms=ms, selfcal_round=selfcal_round, rename_ms=rename_ms
    )
    if archive_input_ms and not rename_ms:
        zip_folder(in_path=ms.path)

    if skip_selfcal:
        logger.info(f"{skip_selfcal=}, not calibrating the MS. ")
        return cal_ms

    h5parm = cal_ms.path.with_suffix(".h5")
    if get_soltabs(h5parm):
        logger.warning(f"Found an earlier {h5parm=}. Not solving again!")
    else:
        h5parm.unlink(missing_ok=True)
        solve = dp3_ddecal if mode == "dp3ddecal" else dp3_gaincal
        solve(cal_ms, options, h5parm=h5parm)
    # Normalising twice changes nothing, so a restart can safely do it again
    if selfcal_options.normalise_amplitudes:
        normalise_amplitudes(h5parm)

    has_amplitudes = any(name.startswith("amplitude") for name in get_soltabs(h5parm))
    scale = selfcal_options.update_weights and has_amplitudes
    if scale and selfcal_options.weight_to_weight_spectrum:
        cal_ms = add_weight_spectrum(cal_ms)
    corrections = get_corrections(h5parm, solve_type)
    # Imagers read WEIGHT_SPECTRUM in place of WEIGHT, so where it is filled DP3 must
    # scale it, whether or not this round is the one that asked for it to be added.
    if scale and has_weight_spectrum(cal_ms):
        corrections = corrections.with_options(updateweights=True)
    cal_ms = dp3_applycal(cal_ms, h5parm=h5parm, options=corrections)
    # WEIGHT is scaled last. Once applycal has made CORRECTED_DATA a rerun of this round
    # stops or starts from a fresh copy, so the weights are never scaled twice.
    if scale:
        cal_ms = scale_weights(cal_ms, h5parm)

    return cal_ms
