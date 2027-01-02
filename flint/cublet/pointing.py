"""Turn the amplitude screens of beams into the motion of each dish, with the response of
the beams measured by holography.

A dish that points away, or is rolled about its axis, moves all of its beams as one
solid pattern. Rolled, a beam far from the axis is mostly moved sideways, and is turned
about its own centre by the same angle.
"""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple

import numpy as np
from numpy.typing import NDArray
from scipy.ndimage import map_coordinates, spline_filter

from flint.coadd.linmos import compute_pb_rotation_alpha
from flint.cublet.screens import AntennaScreens, load_sky_components, screen_basis
from flint.logging import logger
from flint.misc.holo import BeamResponse, load_beam_response
from flint.ms import MS, get_freqs_from_ms, get_pol_axis_as_rad
from flint.sky_model import get_beam_number


class SolvedBeam(NamedTuple):
    """The screens of a beam, and what they were solved with"""

    screens: AntennaScreens
    ms: MS
    source_list: Path
    beam: int | None = None
    """Beam of the holography. Found from the measurement set if None"""


class DishPointing(NamedTuple):
    """How each dish is moved from the mean of the array. NaN where not found"""

    times: NDArray[np.floating]
    offsets: NDArray[np.floating]
    """The l and m the dish points away by at the centre of the beams, in radians, of
    shape (time, antenna, 2)"""
    rotation: NDArray[np.floating]
    """Roll of the dish from north through east, in radians, of shape (time, antenna)"""
    misfit: NDArray[np.floating]
    """Typical log amplitude of a source that the motion does not explain, of shape
    (time, antenna)"""
    rotation_signal: float
    """The log amplitude that a roll of one radian adds and no offset can imitate. The
    noise in the amplitudes over this is the noise in the rotation"""


class LogBeam:
    """The log of the response of a beam, averaged over the band"""

    def __init__(
        self, response: BeamResponse, frequency: NDArray, alpha: float
    ) -> None:
        # How much of each plane is in each channel, as np.interp would have it
        mixing = np.stack(
            [
                np.interp(frequency, response.freqs_hz, plane)
                for plane in np.eye(len(response.freqs_hz))
            ],
            axis=1,
        )
        planes = np.tensordot(mixing, response.planes, axes=1)
        self.lowest = planes.min(axis=0)
        # Only keeps the log finite. Sources with so little response are not used
        logs = np.log(np.clip(planes, 1e-3, None)).mean(axis=0)
        # Smooth, as the slope of a beam read linearly jumps at every pixel
        self.spline = spline_filter(logs, order=3)
        self.response = response
        self.alpha = alpha

    def _pixels(self, lm: NDArray) -> NDArray:
        """Rotate to the frame of the holography, as linmos and ``sample_beam_response`` do"""
        east, north = lm[..., 0], lm[..., 1]
        x = east * np.cos(self.alpha) - north * np.sin(self.alpha)
        y = east * np.sin(self.alpha) + north * np.cos(self.alpha)
        scale, centre = self.response.pixel_scale_rad, self.response.centre_pixel
        return np.stack([y / scale[1] + centre[1], x / scale[0] + centre[0]])

    def __call__(self, lm: NDArray) -> NDArray[np.floating]:
        """Log of the response at each l and m"""
        return map_coordinates(
            self.spline, self._pixels(lm), order=3, prefilter=False, mode="nearest"
        )

    def lowest_response(self, lm: NDArray) -> NDArray[np.floating]:
        """The least response of any channel at each l and m, 0 off the cube"""
        return map_coordinates(self.lowest, self._pixels(lm), order=1, cval=0.0)


def local_axes(radec: NDArray) -> NDArray[np.floating]:
    """Unit vectors to the east, to the north and out towards a position"""
    ra, dec = radec
    return np.array(
        [
            [-np.sin(ra), np.cos(ra), 0.0],
            [-np.sin(dec) * np.cos(ra), -np.sin(dec) * np.sin(ra), np.cos(dec)],
            [np.cos(dec) * np.cos(ra), np.cos(dec) * np.sin(ra), np.sin(dec)],
        ]
    )


def motion_of_beam(beam_axes: NDArray, dish_axes: NDArray) -> NDArray[np.floating]:
    """How a beam moves with its dish: a matrix from the offset and roll of the dish to
    the l, m and roll of the beam"""
    dish_east, dish_north, dish_out = dish_axes
    east, north, out = beam_axes
    # A small turn of the sphere about each of these is one unit of each unknown
    turns = [dish_north, -dish_east, -dish_out]
    return np.array(
        [[east @ np.cross(t, out), north @ np.cross(t, out), -t @ out] for t in turns]
    ).T


def move_beam(lm: NDArray, motion: NDArray) -> NDArray[np.floating]:
    """Where each of the (source, 2) ``lm`` is in a beam that has moved by each (case, 3)
    l, m and roll, of shape (case, source, 2)"""
    east, north = np.moveaxis(lm - motion[:, None, :2], -1, 0)
    cos, sin = np.cos(motion[:, 2:]), np.sin(motion[:, 2:])
    return np.stack([east * cos - north * sin, east * sin + north * cos], axis=-1)


class BeamFit:
    """Compares the screens of one beam with what moving the beam does to them"""

    def __init__(
        self, solved: SolvedBeam, holofile: Path, axes: NDArray, min_response: float
    ) -> None:
        screens, ms = solved.screens, solved.ms
        frequency = get_freqs_from_ms(ms=ms)
        beam = get_beam_number(ms.path) if solved.beam is None else solved.beam
        self.log_beam = LogBeam(
            response=load_beam_response(holofile=holofile, beam=beam),
            frequency=frequency,
            alpha=compute_pb_rotation_alpha(pol_axis=get_pol_axis_as_rad(ms=ms)),
        )
        self.motion = motion_of_beam(local_axes(screens.phase_centre), axes)

        sky = load_sky_components(solved.source_list, screens.phase_centre, frequency)
        flux = np.abs(sky.spectrum.mean(axis=1))
        used = self.log_beam.lowest_response(sky.lm) >= min_response
        logger.info(f"Beam {beam}: using {used.sum()} of {len(used)} components")
        unused = np.sum(flux[~used] ** 2) / np.sum(flux**2)
        if unused > 0.01:
            logger.warning(
                f"Beam {beam}: components under {min_response=} hold {unused:.0%} of the weight of the solve, and may bias the pointing"
            )
        self.lm, self.flux = sky.lm[used], flux[used]

        # The solver is moved by a source as the square of its flux. The beam goes
        # through the same fit as the data, as a moved beam is not quite a polynomial.
        # A change common to all sources says nothing of a motion, so is taken out
        terms = screen_basis(self.lm, order=screens.order, radius=screens.radius)[:, 1:]
        terms = terms - np.average(terms, axis=0, weights=self.flux**2)
        fit = self.flux[:, None] * terms
        if np.linalg.matrix_rank(fit) < fit.shape[1]:
            msg = f"Beam {beam} has too few components to fit a screen to"
            raise ValueError(msg)
        self.rotated, self.scale = np.linalg.qr(fit)
        self.still = self.log_beam(self.lm)

    def measured(self, log_amplitude: NDArray) -> NDArray[np.floating]:
        """Screens of shape (case, term), so that each value has the same noise"""
        return log_amplitude[:, 1:] @ self.scale.T

    def expected(self, motion: NDArray) -> NDArray[np.floating]:
        """What ``measured`` is for each (case, unknown) motion of the dish"""
        moved = motion @ self.motion[:, : motion.shape[1]].T
        # Half, as an antenna gives the voltage and the holography is of power
        change = (self.log_beam(move_beam(self.lm, moved)) - self.still) / 2
        return change * self.flux @ self.rotated


def find_pointing(
    beams: list[SolvedBeam],
    holofile: Path,
    solve_rotation: bool = False,
    min_response: float = 0.2,
    max_offset_arcmin: float = 10.0,
    iterations: int = 20,
) -> DishPointing:
    """Find the one motion of each dish that best gives the amplitude screens of all
    ``beams``, which have to be of the same observation.

    The holography is of the whole array, so all antennas are taken to have its beams.

    Args:
        beams (list[SolvedBeam]): The beams, with amplitude screens of order 1 or more
        holofile (Path): Holography cube of the same footprint and band
        solve_rotation (bool, optional): Solve for the roll of each dish as well. Defaults to False.
        min_response (float, optional): Sources where any channel has less response are not used. Defaults to 0.2.
        max_offset_arcmin (float, optional): An antenna that seems to point further away is taken as not solved. Defaults to 10.0.
        iterations (int, optional): Most steps of the fit. Defaults to 20.

    Returns:
        DishPointing: The motion of each dish in each interval of the amplitudes
    """
    first = beams[0].screens
    for solved in beams:
        screens = solved.screens
        if screens.order < 1 or not len(screens.amplitude_times):
            msg = f"The screens of {solved.ms.path} hold no slope in amplitude"
            raise ValueError(msg)
        if not (
            np.array_equal(screens.antenna_names, first.antenna_names)
            and len(screens.amplitude_times) == len(first.amplitude_times)
            and np.allclose(screens.amplitude_times, first.amplitude_times, atol=5)
        ):
            msg = "The beams do not share their antennas and intervals"
            raise ValueError(msg)
    num_unknowns = 3 if solve_rotation else 2
    if (
        sum(solved.screens.log_amplitude.shape[2] - 1 for solved in beams)
        < num_unknowns
    ):
        msg = "A roll needs more than one beam, or screens of order 2"
        raise ValueError(msg)

    centres = np.array([local_axes(solved.screens.phase_centre)[2] for solved in beams])
    x, y, z = centres.mean(axis=0)
    axes = local_axes(np.array([np.arctan2(y, x), np.arctan2(z, np.hypot(x, y))]))
    fits = [
        BeamFit(solved, holofile=holofile, axes=axes, min_response=min_response)
        for solved in beams
    ]

    # A dish has to be there in every beam, so that all are from the mean of the same
    known = np.all(
        [np.isfinite(b.screens.log_amplitude).all(axis=-1) for b in beams], axis=0
    )
    measured = []
    for solved, fit in zip(beams, fits, strict=True):
        screens = solved.screens
        kept = np.where(known[..., None], screens.log_amplitude, np.nan)
        relative = screens._replace(log_amplitude=kept).relative_log_amplitude()
        measured.append(fit.measured(relative[known]))
    target = np.concatenate(measured, axis=1)

    def expected(motion: NDArray) -> NDArray:
        return np.concatenate([fit.expected(motion) for fit in fits], axis=1)

    nudges = np.array([np.deg2rad(0.1 / 60)] * 2 + [np.deg2rad(0.1)])[:num_unknowns]
    limits = np.array([np.deg2rad(max_offset_arcmin / 60)] * 2 + [np.deg2rad(10)])
    limits = limits[:num_unknowns]

    def slopes(motion: NDArray) -> NDArray:
        """How ``expected`` changes, of shape (case, value, unknown)"""
        return np.stack(
            [
                (expected(motion + nudge) - expected(motion - nudge)) / 2 / nudge.sum()
                for nudge in np.diag(nudges)
            ],
            axis=-1,
        )

    # Turns the flux weighted values back to a log amplitude
    total_flux = np.linalg.norm(np.concatenate([fit.flux for fit in fits]))

    motion = np.zeros((len(target), num_unknowns))
    for _ in range(iterations):
        change = np.linalg.pinv(slopes(motion))
        step = (change @ (target - expected(motion))[..., None])[..., 0]
        before, motion = motion, np.clip(motion + step, -limits, limits)
        if np.all(np.abs(motion - before) < 1e-3 * nudges):
            break
    found = (np.abs(motion) < limits).all(axis=1)
    found &= (np.abs(motion - before) < 0.1 * nudges).all(axis=1)
    if not found.all():
        logger.warning(f"No motion gives the screens in {(~found).sum()} cases")

    rotation_signal = 0.0
    if solve_rotation:
        still = slopes(np.zeros((1, 3)))[0]
        offset_only = still[:, :2] @ np.linalg.pinv(still[:, :2])
        imitated = offset_only @ still[:, 2]
        rotation_signal = float(np.linalg.norm(still[:, 2] - imitated) / total_flux)
        logger.info(
            f"A roll of 1 degree changes the log amplitudes by {np.deg2rad(rotation_signal):.2g} beyond what an offset can"
        )

    misfit = np.linalg.norm(target - expected(motion), axis=1) / total_flux

    def unpack(values: NDArray) -> NDArray:
        """Back to (time, antenna), with NaN where there is no solution"""
        full = np.full((*known.shape, *values.shape[1:]), np.nan)
        values = values.copy()
        values[~found] = np.nan
        full[known] = values
        return full

    return DishPointing(
        times=first.amplitude_times,
        offsets=unpack(motion[:, :2]),
        rotation=unpack(motion[:, 2] if solve_rotation else np.zeros(len(motion))),
        misfit=unpack(misfit),
        rotation_signal=rotation_signal,
    )
