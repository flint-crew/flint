"""Tests for self-calibration with DP3"""

from __future__ import annotations

from pathlib import Path

import h5py
import numpy as np
import pytest
from casacore.tables import table

import flint.selfcal.dp3 as selfcal_dp3
from flint.dp3 import DP3DDECalOptions, DP3GainCalOptions, add_weight_spectrum
from flint.options import MS
from flint.selfcal.dp3 import (
    dp3_selfcal_ms,
    get_corrections,
    get_soltabs,
    get_solve_type,
    get_weight_scales,
    normalise_amplitudes,
    scale_weights,
)


@pytest.fixture
def selfcal_ms(corrupted_ms: MS) -> MS:
    """The corrupted MS with what flagging before self-calibration expects of real data.

    That flagging takes zeros to be dropped data, so the UVWs are set from the antenna
    positions and the cross-hands are made small but not zero.
    """
    with table(str(corrupted_ms.path / "ANTENNA"), ack=False) as tab:
        positions = tab.getcol("POSITION")
    with table(str(corrupted_ms.path), readonly=False, ack=False) as tab:
        tab.putcol(
            "UVW",
            positions[tab.getcol("ANTENNA2")] - positions[tab.getcol("ANTENNA1")],
        )
        for column in ("DATA", "MODEL_DATA"):
            data = tab.getcol(column)
            data[..., 1:3] = 0.01 * data[..., 0:1]
            tab.putcol(column, data)

    return corrupted_ms


def assert_corrected_matches_model(ms: MS) -> None:
    """Unflagged corrected data matches the model."""
    with table(str(ms.path), ack=False) as tab:
        flags = tab.getcol("FLAG")
        corrected = tab.getcol("CORRECTED_DATA")[~flags]
        model = tab.getcol("MODEL_DATA")[~flags]
    assert corrected.size > 0
    assert np.allclose(corrected, model, atol=1e-3)


def scale_amplitudes(ms: MS, scale: float) -> None:
    """Multiply the data of every baseline by ``scale``, as antenna gains of its square root"""
    with table(str(ms.path), readonly=False, ack=False) as tab:
        tab.putcol("DATA", tab.getcol("DATA") * scale)


def write_h5parm(
    h5parm: Path,
    soltabs: dict[str, np.ndarray],
    pols: list[str] | None = None,
    axes: str | None = None,
    time: np.ndarray | None = None,
    ant: list[str] | None = None,
) -> Path:
    """An h5parm of the given soltabs, on time and antenna axes (plus polarisation if ``pols`` is set) unless ``axes`` is given."""
    axes = axes or ("time,ant,pol" if pols else "time,ant")
    with h5py.File(h5parm, "w") as solutions:
        for name, values in soltabs.items():
            soltab = solutions.create_group(f"sol000/{name}")
            val = soltab.create_dataset("val", data=values)
            val.attrs["AXES"] = np.bytes_(axes)
            soltab.create_dataset("weight", data=np.ones_like(values))
            if pols:
                soltab.create_dataset("pol", data=np.array(pols, dtype="S2"))
            if time is not None:
                soltab.create_dataset("time", data=time)
            if ant:
                soltab.create_dataset("ant", data=np.array(ant, dtype="S"))

    return h5parm


def test_dp3_selfcal_ms(selfcal_ms):
    cal_ms = dp3_selfcal_ms(selfcal_ms, selfcal_round=1)

    assert cal_ms.path.name == "SB39400.RACS_0635-31.beam0.small.round1.ms"
    assert cal_ms.column == "CORRECTED_DATA"
    assert cal_ms.h5parm is None
    assert get_soltabs(cal_ms.path.with_suffix(".h5")) == ["phase000"]
    assert_corrected_matches_model(cal_ms)


@pytest.mark.parametrize("rename_ms", [True, False])
def test_dp3_selfcal_ms_three_rounds(selfcal_ms, rename_ms):
    """Each round renames the last round's corrected data, and DP3 must still add the column"""
    ms = selfcal_ms
    for selfcal_round in (1, 2, 3):
        ms = dp3_selfcal_ms(ms, selfcal_round=selfcal_round, rename_ms=rename_ms)

    assert ms.path.name.endswith(".round3.ms")
    assert_corrected_matches_model(ms)


def test_dp3_selfcal_ms_options(selfcal_ms):
    """Strategy options override the solver's defaults, and gaincal can be used"""
    cal_ms = dp3_selfcal_ms(
        selfcal_ms,
        mode="dp3gaincal",
        update_dp3_options={"caltype": "diagonal"},
    )
    assert get_soltabs(cal_ms.path.with_suffix(".h5")) == ["amplitude000", "phase000"]


@pytest.mark.parametrize(
    "mode, options",
    [("dp3gaincal", {"caltype": "diagonal"}), ("dp3ddecal", {"mode": "diagonal"})],
)
@pytest.mark.usefixtures("missing_integration")
def test_dp3_selfcal_ms_missing_integration(selfcal_ms, mode, options):
    """The empty time slot has no good solutions, which must not spoil the rest"""
    cal_ms = dp3_selfcal_ms(selfcal_ms, mode=mode, update_dp3_options=options)

    assert_corrected_matches_model(cal_ms)
    with table(str(cal_ms.path), ack=False) as tab:
        assert np.allclose(tab.getcol("WEIGHT"), 1.0, atol=1e-2)


def test_dp3_selfcal_ms_reuses_solutions(selfcal_ms, monkeypatch):
    """An h5parm left by an earlier attempt is applied without solving again"""
    dp3_selfcal_ms(selfcal_ms, selfcal_round=1)

    def no_solve(*_, **__):
        raise AssertionError("Solved again")

    monkeypatch.setattr(selfcal_dp3, "dp3_ddecal", no_solve)
    cal_ms = dp3_selfcal_ms(selfcal_ms, selfcal_round=1)
    assert cal_ms.column == "CORRECTED_DATA"


def test_dp3_selfcal_ms_skip(selfcal_ms):
    cal_ms = dp3_selfcal_ms(selfcal_ms, selfcal_round=2, skip_selfcal=True)
    assert cal_ms.path.name.endswith(".round2.ms")
    assert cal_ms.column == "DATA"
    assert not cal_ms.path.with_suffix(".h5").exists()


@pytest.mark.parametrize("normalise", [True, False])
def test_dp3_selfcal_ms_normalises_amplitudes(selfcal_ms, normalise):
    scale_amplitudes(selfcal_ms, scale=4.0)
    cal_ms = dp3_selfcal_ms(
        selfcal_ms,
        update_dp3_options={"mode": "diagonal"},
        update_dp3_selfcal_options={"normalise_amplitudes": normalise},
    )
    with h5py.File(cal_ms.path.with_suffix(".h5")) as solutions:
        mean = solutions["sol000/amplitude000/val"][:].mean()
    assert np.isclose(mean, 1.0 if normalise else 2.0, rtol=1e-3)


def test_normalise_amplitudes_is_repeatable(selfcal_ms):
    scale_amplitudes(selfcal_ms, scale=4.0)
    cal_ms = dp3_selfcal_ms(selfcal_ms, update_dp3_options={"mode": "diagonal"})
    with h5py.File(normalise_amplitudes(cal_ms.path.with_suffix(".h5"))) as solutions:
        mean = solutions["sol000/amplitude000/val"][:].mean()
    assert np.isclose(mean, 1.0, rtol=1e-3)


def test_get_soltabs_missing(tmp_path):
    assert get_soltabs(tmp_path / "missing.h5") == []
    (tmp_path / "broken.h5").write_text("not an h5parm")
    assert get_soltabs(tmp_path / "broken.h5") == []


def test_dp3_selfcal_ms_fulljones(selfcal_ms):
    cal_ms = dp3_selfcal_ms(selfcal_ms, update_dp3_options={"mode": "fulljones"})
    assert get_soltabs(cal_ms.path.with_suffix(".h5")) == ["amplitude000", "phase000"]
    assert_corrected_matches_model(cal_ms)


def test_get_solve_type():
    assert get_solve_type(DP3DDECalOptions(mode="rotation+diagonal")) == (
        "rotation+diagonal"
    )
    assert get_solve_type(DP3GainCalOptions(caltype="fulljones")) == "fulljones"
    with pytest.raises(ValueError, match="cannot apply leakage"):
        get_solve_type(DP3DDECalOptions(mode="leakage"))


def test_dp3_selfcal_ms_refuses_solves_it_cannot_apply(tmp_path):
    """The solve type is checked before the measurement set is copied"""
    with pytest.raises(ValueError, match="cannot apply"):
        dp3_selfcal_ms(
            MS(path=tmp_path / "missing.ms"), update_dp3_options={"mode": "tec+delay"}
        )


def test_get_corrections_undoes_the_diagonal_before_the_rotation(tmp_path):
    h5parm = write_h5parm(
        tmp_path / "solutions.h5",
        {name: np.ones((2, 3)) for name in ("rotation000", "phase000", "amplitude000")},
    )
    corrections = get_corrections(h5parm, "rotation+diagonal")
    assert corrections.correction == ["amplitude000", "phase000", "rotation000"]


def test_get_corrections_fulljones(tmp_path):
    h5parm = write_h5parm(
        tmp_path / "solutions.h5",
        {"amplitude000": np.ones((2, 3, 4)), "phase000": np.zeros((2, 3, 4))},
        pols=["XX", "XY", "YX", "YY"],
    )
    corrections = get_corrections(h5parm, "fulljones")
    assert corrections.correction == ["fulljones"]
    assert corrections.soltab == ["amplitude000", "phase000"]


def test_normalise_amplitudes_groups(tmp_path):
    """Each frequency, direction and feed is divided by its own median, pooling times and antennas"""
    # Antennas at 1, 2 and 16 times their group's level: the median is 2, where the
    # geometric mean would be 3.17, the mean 6.33 and the root mean square 9.3
    pattern = np.array([1.0, 2.0, 16.0]).reshape(1, 3, 1, 1, 1)
    freq, direction, feed = np.meshgrid(
        np.arange(2), np.arange(2), np.arange(2), indexing="ij"
    )
    levels = (1 + freq + 10 * direction + 100 * feed).transpose(1, 0, 2)[np.newaxis]
    amplitudes = np.broadcast_to(levels[:, np.newaxis] * pattern, (2, 3, 2, 2, 2))
    h5parm = write_h5parm(
        tmp_path / "solutions.h5",
        {"amplitude000": amplitudes.copy()},
        pols=["XX", "YY"],
        axes="time,ant,dir,freq,pol",
    )

    with h5py.File(normalise_amplitudes(h5parm)) as solutions:
        normalised = solutions["sol000/amplitude000/val"][:]
    assert np.allclose(normalised, np.broadcast_to(pattern / 2, normalised.shape))


def test_normalise_amplitudes_fulljones_rows(tmp_path):
    """Cross-hands give no factor of their own, but are divided by their row's feed"""
    amplitudes = np.empty((2, 3, 4))
    amplitudes[..., :] = [2.0, 0.2, 0.4, 4.0]
    h5parm = write_h5parm(
        tmp_path / "solutions.h5",
        {"amplitude000": amplitudes},
        pols=["XX", "XY", "YX", "YY"],
    )

    with h5py.File(normalise_amplitudes(h5parm)) as solutions:
        normalised = solutions["sol000/amplitude000/val"][:]
    assert np.allclose(normalised, [1.0, 0.1, 0.1, 1.0])


def test_normalise_amplitudes_needs_two_good_solutions(tmp_path):
    h5parm = write_h5parm(
        tmp_path / "solutions.h5", {"amplitude000": np.full((1, 1), 3.0)}
    )

    with h5py.File(normalise_amplitudes(h5parm)) as solutions:
        assert solutions["sol000/amplitude000/val"][:] == pytest.approx(3.0)


def test_get_weight_scales(tmp_path):
    """The scale is the mean square amplitude over frequency, for the two parallel hands"""
    # On time, antenna, polarisation and frequency axes, written in another order
    amplitudes = np.ones((2, 3, 4, 2))
    amplitudes[:, 1, 0, :] = [1.0, 3.0]
    amplitudes[:, 2, 3, :] = [np.nan, 2.0]
    amplitudes[0, 0, 0, :] = np.nan
    amplitudes[:, :, 1:3, :] = 50.0
    h5parm = write_h5parm(
        tmp_path / "solutions.h5",
        {"amplitude000": amplitudes.transpose(3, 2, 0, 1)},
        pols=["XX", "XY", "YX", "YY"],
        axes="freq,pol,time,ant",
    )

    with h5py.File(h5parm) as solutions:
        scales = get_weight_scales(solutions["sol000/amplitude000"])

    expected = np.ones((2, 3, 2))
    expected[:, 1, 0] = 5.0
    expected[:, 2, 1] = 4.0
    assert np.allclose(scales, expected)


def test_get_weight_scales_polarisations(tmp_path):
    """A table with no polarisation axis scales both feeds alike, and one with two scales each"""
    scalar = write_h5parm(
        tmp_path / "scalar.h5", {"amplitude000": np.full((1, 2), 3.0)}
    )
    diagonal = write_h5parm(
        tmp_path / "diagonal.h5",
        {"amplitude000": np.broadcast_to([2.0, 3.0], (1, 2, 2)).copy()},
        pols=["XX", "YY"],
    )

    with h5py.File(scalar) as solutions:
        scales = get_weight_scales(solutions["sol000/amplitude000"])
    assert np.allclose(scales, np.full((1, 2, 2), 9.0))
    with h5py.File(diagonal) as solutions:
        scales = get_weight_scales(solutions["sol000/amplitude000"])
    assert np.allclose(scales, np.broadcast_to([4.0, 9.0], (1, 2, 2)))


def test_scale_weights(corrupted_ms, tmp_path):
    """Each correlation is scaled by the gains of its two antennas' feeds at the nearest solution time"""
    with table(str(corrupted_ms.path / "ANTENNA"), ack=False) as tab:
        names = tab.getcol("NAME")
    with table(str(corrupted_ms.path), ack=False) as tab:
        times = tab.getcol("TIME")
        first, second = tab.getcol("ANTENNA1"), tab.getcol("ANTENNA2")
        assert np.allclose(tab.getcol("WEIGHT"), 1.0)

    # Two solutions: one for the first integration and one for the rest. The last
    # antenna has no solution.
    steps = np.unique(times)
    solution_times = np.array([steps[0], steps[1:].mean()])
    low, high = 3, 5
    amplitudes = np.ones((2, len(names) - 1, 2))
    amplitudes[0, low, :] = 0.5
    amplitudes[:, high, 0] = 2.0
    h5parm = write_h5parm(
        tmp_path / "solutions.h5",
        {"amplitude000": amplitudes, "phase000": np.zeros_like(amplitudes)},
        pols=["XX", "YY"],
        time=solution_times,
        ant=names[:-1],
    )

    assert scale_weights(corrupted_ms, h5parm) == corrupted_ms

    with table(str(corrupted_ms.path), ack=False) as tab:
        weights = tab.getcol("WEIGHT")
    early = times == steps[0]
    on_low = (first == low) | (second == low)
    on_high = (first == high) | (second == high)
    cross = first != second
    last = len(names) - 1
    assert np.allclose(weights[~on_low & ~on_high], 1.0)
    assert ((first == last) | (second == last))[~on_low & ~on_high].any()
    assert np.allclose(weights[early & on_low & ~on_high & cross], 0.25)
    assert np.allclose(weights[early & on_low & ~cross], 0.0625)
    assert np.allclose(weights[~early & on_low & ~on_high], 1.0)
    assert np.allclose(weights[(first == high) & cross & ~on_low], [4, 4, 1, 1])
    assert np.allclose(weights[(second == high) & cross & ~on_low], [4, 1, 4, 1])


@pytest.mark.parametrize("update_weights", [True, False])
def test_dp3_selfcal_ms_scales_weights(selfcal_ms, update_weights):
    """An antenna with a gain of a half keeps a quarter of the weight on its baselines"""
    low = 3
    with table(str(selfcal_ms.path), readonly=False, ack=False) as tab:
        gains = np.where(tab.getcol("ANTENNA1") == low, 0.5, 1.0)
        gains = gains * np.where(tab.getcol("ANTENNA2") == low, 0.5, 1.0)
        tab.putcol("DATA", tab.getcol("DATA") * gains[:, None, None])

    # The second pass is a rerun of the round, which must not scale the weights again
    for _ in range(2):
        cal_ms = dp3_selfcal_ms(
            selfcal_ms,
            mode="dp3gaincal",
            update_dp3_options={"caltype": "diagonal"},
            update_dp3_selfcal_options={"update_weights": update_weights},
        )

    with table(str(cal_ms.path), ack=False) as tab:
        weights = tab.getcol("WEIGHT")
    expected = gains[:, None] ** 2 if update_weights else 1.0
    assert np.allclose(weights, expected, rtol=1e-2)


@pytest.mark.parametrize("by_option", [True, False])
def test_dp3_selfcal_ms_weight_spectrum(selfcal_ms, by_option):
    """DP3 scales WEIGHT_SPECTRUM whether the round adds it or it was there already"""
    low = 3
    with table(str(selfcal_ms.path), readonly=False, ack=False) as tab:
        gains = np.where(tab.getcol("ANTENNA1") == low, 0.5, 1.0)
        gains = gains * np.where(tab.getcol("ANTENNA2") == low, 0.5, 1.0)
        tab.putcol("DATA", tab.getcol("DATA") * gains[:, None, None])
    if not by_option:
        add_weight_spectrum(selfcal_ms)

    # The second pass is a rerun of the round, which must not scale the weights again
    for _ in range(2):
        cal_ms = dp3_selfcal_ms(
            selfcal_ms,
            mode="dp3gaincal",
            update_dp3_options={"caltype": "diagonal"},
            update_dp3_selfcal_options={"weight_to_weight_spectrum": by_option},
        )

    with table(str(cal_ms.path), ack=False) as tab:
        spectrum, weights = tab.getcol("WEIGHT_SPECTRUM"), tab.getcol("WEIGHT")
    assert np.allclose(spectrum, gains[:, None, None] ** 2, rtol=1e-2)
    assert np.allclose(weights, gains[:, None] ** 2, rtol=1e-2)


def test_dp3_selfcal_ms_weight_spectrum_waits_for_amplitudes(selfcal_ms):
    """A phase-only round has no weights to scale, so the column is not added yet"""
    cal_ms = dp3_selfcal_ms(
        selfcal_ms, update_dp3_selfcal_options={"weight_to_weight_spectrum": True}
    )

    with table(str(cal_ms.path), ack=False) as tab:
        assert "WEIGHT_SPECTRUM" not in tab.colnames()


def test_dp3_selfcal_ms_rotation_diagonal(selfcal_ms):
    """A polarised source corrupted by diagonal times rotation gains, which is DP3's form, is recovered"""
    rng = np.random.default_rng(1)
    nant = 36
    phases = np.exp(1j * rng.uniform(-1, 1, (nant, 2)))
    diagonal = np.zeros((nant, 2, 2), dtype=complex)
    diagonal[:, [0, 1], [0, 1]] = rng.uniform(0.8, 1.2, (nant, 2)) * phases
    theta = rng.uniform(-0.5, 0.5, nant)
    rotation = np.array(
        [[np.cos(theta), -np.sin(theta)], [np.sin(theta), np.cos(theta)]]
    )
    gains = diagonal @ rotation.transpose(2, 0, 1)
    # Rotation can not be seen against an unpolarised source
    model = np.array([[1.3, 0.2], [0.2, 0.7]], dtype=complex)

    with table(str(selfcal_ms.path), readonly=False, ack=False) as tab:
        ant1, ant2 = tab.getcol("ANTENNA1"), tab.getcol("ANTENNA2")
        shape = tab.getcol("DATA").shape
        data = gains[ant1] @ model @ gains[ant2].conj().transpose(0, 2, 1)
        tab.putcol(
            "DATA", np.broadcast_to(data.reshape(-1, 1, 4), shape).astype(np.complex64)
        )
        tab.putcol(
            "MODEL_DATA", np.broadcast_to(model.reshape(4), shape).astype(np.complex64)
        )

    cal_ms = dp3_selfcal_ms(
        selfcal_ms,
        # The default solver stalls on the degeneracies of a single polarised source
        update_dp3_options={
            "mode": "rotation+diagonal",
            "solveralgorithm": "lbfgs",
            "maxiter": 100,
            "tolerance": 1e-8,
        },
        update_dp3_selfcal_options={"normalise_amplitudes": False},
    )
    assert_corrected_matches_model(cal_ms)


def test_dp3_selfcal_ms_tec_phase(selfcal_ms):
    cal_ms = dp3_selfcal_ms(selfcal_ms, update_dp3_options={"mode": "tec+phase"})
    assert cal_ms.column == "CORRECTED_DATA"
    h5parm = cal_ms.path.with_suffix(".h5")
    assert get_soltabs(h5parm) == ["error000", "phase000", "tec000"]
    assert get_corrections(h5parm, "tec+phase").correction == ["phase000", "tec000"]
