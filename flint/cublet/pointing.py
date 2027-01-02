"""Turn the amplitude screens of a beam into pointing offsets with its measured response"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from numpy.typing import NDArray
from scipy.ndimage import map_coordinates, spline_filter

from flint.coadd.linmos import compute_pb_rotation_alpha
from flint.cublet.screens import AntennaScreens, load_sky_components, screen_basis
from flint.logging import logger
from flint.misc.holo import BeamResponse, load_beam_response
from flint.ms import MS, get_freqs_from_ms, get_pol_axis_as_rad
from flint.sky_model import get_beam_number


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


def match_slopes(
    log_beam: LogBeam,
    lm: NDArray,
    fitter: NDArray,
    slopes: NDArray,
    iterations: int = 20,
) -> NDArray[np.floating]:
    """Find how far the beam has to move to give each of the (case, 2) ``slopes``.

    ``fitter`` gives the slopes of the screen that best fits a log amplitude at each
    source. The beam goes through the same fit that the data did, so that it does not
    matter that a plane is not quite what a moved beam looks like. A case that is not
    matched is NaN.
    """
    still = log_beam(lm)

    def slopes_of(offsets: NDArray) -> NDArray:
        # Half, as an antenna gives the voltage and the holography is of power
        moved = log_beam(lm - offsets[:, None])
        return (moved - still) / 2 @ fitter.T

    nudge = np.deg2rad(0.1 / 60)
    offsets = np.zeros_like(slopes)
    missed = slopes - slopes_of(offsets)
    for _ in range(iterations):
        change = np.stack(
            [
                (slopes_of(offsets + nudge * axis) - slopes_of(offsets - nudge * axis))
                / (2 * nudge)
                for axis in np.eye(2)
            ],
            axis=-1,
        )
        step = np.linalg.solve(change, missed[..., None])[..., 0]
        offsets = offsets + step
        missed = slopes - slopes_of(offsets)
        if np.abs(step).max() < np.deg2rad(0.01 / 3600):
            break

    matched = np.abs(missed).max(axis=-1) < 1e-5
    if not matched.all():
        logger.warning(f"No pointing gives the screen in {np.sum(~matched)} cases")
    return np.where(matched[:, None], offsets, np.nan)


def holography_pointing_offsets(
    screens: AntennaScreens,
    ms: MS,
    source_list: Path,
    holofile: Path,
    beam: int | None = None,
    min_response: float = 0.2,
) -> NDArray[np.floating]:
    """The l and m each antenna points away from the mean of the array, in radians, of
    shape (time, antenna, 2), from the response of the beam measured by holography.

    The holography is of the whole array, so antennas are taken to have the same beam.

    Args:
        screens (AntennaScreens): Screens with amplitudes, of order 1 or more
        ms (MS): The measurement set they were solved with
        source_list (Path): The components they were solved with
        holofile (Path): Holography cube of the same footprint and band
        beam (int | None, optional): Beam of the cube. Found from the measurement set if None. Defaults to None.
        min_response (float, optional): Sources where any channel has less response are not used. Defaults to 0.2.

    Returns:
        NDArray: The offsets, NaN where no pointing gives the screen
    """
    if screens.order < 1 or not np.any(screens.coefficients.real):
        msg = "The screens hold no slope in amplitude to find a pointing from"
        raise ValueError(msg)

    frequency = get_freqs_from_ms(ms=ms)
    beam = get_beam_number(ms_path=ms.path) if beam is None else beam
    log_beam = LogBeam(
        response=load_beam_response(holofile=holofile, beam=beam),
        frequency=frequency,
        alpha=compute_pb_rotation_alpha(pol_axis=get_pol_axis_as_rad(ms=ms)),
    )

    sky = load_sky_components(
        source_list=source_list, phase_centre=screens.phase_centre, frequency=frequency
    )
    used = log_beam.lowest_response(sky.lm) >= min_response
    logger.info(f"Using {used.sum()} of {len(used)} components of {source_list}")
    lm = sky.lm[used]
    # The solver is moved by a source as the square of its flux
    flux = np.abs(sky.spectrum[used].mean(axis=1))[:, None]
    weighted = flux * screen_basis(lm=lm, order=screens.order, radius=screens.radius)
    if np.linalg.matrix_rank(weighted) < weighted.shape[1]:
        msg = f"Too few components have a response over {min_response=} to fit a screen"
        raise ValueError(msg)
    fitter = (np.linalg.pinv(weighted) * flux.T)[1:3]

    slopes = screens.amplitude_slopes()
    offsets = match_slopes(
        log_beam=log_beam, lm=lm, fitter=fitter, slopes=slopes.reshape(-1, 2)
    )
    return offsets.reshape(slopes.shape)
