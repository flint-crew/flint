"""Tests for running DP3 steps"""

from __future__ import annotations

import io
import logging
import os
import subprocess
import sys
from pathlib import Path
from socket import gethostname

import numpy as np
import pytest
from casacore.tables import table
from pydantic import ValidationError

from flint.dp3 import (
    DP3AOFlaggerOptions,
    DP3ApplyCalOptions,
    DP3DDECalOptions,
    DP3GainCalOptions,
    DP3PreFlaggerOptions,
    add_output_column,
    add_weight_spectrum,
    create_dp3_parset,
    dp3_applycal,
    dp3_ddecal,
    dp3_flag,
    dp3_gaincal,
    dp3_solve_apply,
    get_parser,
    has_weight_spectrum,
    options_to_parset,
    read_lines,
    run_dp3,
)
from flint.exceptions import DP3Error
from flint.options import MS
from flint.utils import get_packaged_resource_path


def assert_corrected_matches_model(ms: MS) -> None:
    with table(str(ms.path), ack=False) as tab:
        assert not tab.getcol("FLAG").any()
        corrected = tab.getcol(ms.column)
        model = tab.getcol("MODEL_DATA")
    assert np.allclose(corrected, model, atol=1e-3)


def test_options_to_parset():
    parset = options_to_parset(
        "flag",
        DP3PreFlaggerOptions(corrtype="auto", blmax=10.0, chan=["0..7", "280..287"]),
    )
    assert parset == {
        "flag.corrtype": "auto",
        "flag.blmax": "10.0",
        "flag.chan": "[0..7,280..287]",
    }

    parset = options_to_parset("cal", DP3DDECalOptions(propagatesolutions=False))
    assert parset["cal.propagatesolutions"] == "false"
    assert parset["cal.mode"] == "scalarphase"
    assert "cal.maxiter" not in parset

    parset = options_to_parset(
        "cal",
        DP3DDECalOptions(
            smoothnessconstraint=5e7,
            smoothnessspectralexponent=-1,
            datause="dual",
            uvmmin=200,
        ),
    )
    assert parset["cal.smoothnessconstraint"] == "50000000.0"
    assert parset["cal.smoothnessspectralexponent"] == "-1.0"
    assert parset["cal.datause"] == "dual"
    assert parset["cal.uvmmin"] == "200.0"

    parset = options_to_parset("cal", DP3GainCalOptions(uvmmin=200))
    assert parset["cal.uvmmin"] == "200.0"


def test_create_dp3_parset():
    ms = MS(path=Path("some.ms"), column="CORRECTED_DATA")
    parset = create_dp3_parset(
        ms, ["a", "b"], output_column="NEW_DATA", model_column="MODEL_DATA"
    )
    assert parset == {
        "msin": "some.ms",
        "msout": ".",
        "steps": "[a,b]",
        "msin.datacolumn": "CORRECTED_DATA",
        "msout.datacolumn": "NEW_DATA",
        "msin.extradatacolumns": "[MODEL_DATA]",
    }
    assert "msin.datacolumn" not in create_dp3_parset(MS(path=Path("some.ms")), ["a"])


def test_applycal_parset(monkeypatch, tmp_path):
    parsets = []
    monkeypatch.setattr("flint.dp3.run_dp3", parsets.append)
    monkeypatch.setattr("flint.dp3.add_output_column", lambda ms, column: ms)
    h5parm = tmp_path / "sol.h5"
    h5parm.touch()

    ms = dp3_applycal(
        MS(path=Path("some.ms"), h5parm=h5parm),
        options=DP3ApplyCalOptions(correction=["amplitude000", "phase000"]),
    )

    assert ms.column == "CORRECTED_DATA"
    # The solutions are applied, so are no longer waiting on the measurement set
    assert ms.h5parm is None
    parset = parsets[0]
    assert parset["applycal.parmdb"] == str(h5parm)
    assert parset["applycal.steps"] == "[c0,c1]"
    assert parset["applycal.c0.correction"] == "amplitude000"
    assert parset["applycal.c1.correction"] == "phase000"
    assert "applycal.correction" not in parset


def test_applycal_parset_fulljones(monkeypatch, tmp_path):
    """The soltabs a full-Jones correction reads are set on the step, which its sub-step inherits"""
    parsets = []
    monkeypatch.setattr("flint.dp3.run_dp3", parsets.append)
    monkeypatch.setattr("flint.dp3.add_output_column", lambda ms, column: ms)
    h5parm = tmp_path / "sol.h5"
    h5parm.touch()

    dp3_applycal(
        MS(path=Path("some.ms")),
        h5parm=h5parm,
        options=DP3ApplyCalOptions(
            correction=["fulljones"], soltab=["amplitude000", "phase000"]
        ),
    )

    parset = parsets[0]
    assert parset["applycal.steps"] == "[c0]"
    assert parset["applycal.c0.correction"] == "fulljones"
    assert parset["applycal.soltab"] == "[amplitude000,phase000]"


def test_applycal_needs_h5parm():
    with pytest.raises(ValueError, match="No h5parm"):
        dp3_applycal(MS(path=Path("some.ms")))


def test_calibration_needs_model_column():
    with pytest.raises(ValueError, match="No model column"):
        dp3_ddecal(MS(path=Path("some.ms")))


@pytest.mark.parametrize(
    "options_class, kwargs",
    [
        (DP3DDECalOptions, {"mode": "scalarphse"}),
        (DP3DDECalOptions, {"solint": -1}),
        (DP3DDECalOptions, {"maxiter": 0}),
        (DP3DDECalOptions, {"tolerance": 0}),
        (DP3GainCalOptions, {"caltype": "rotation"}),
        (DP3GainCalOptions, {"nchan": -1}),
        (DP3PreFlaggerOptions, {"corrtype": "both"}),
        (DP3PreFlaggerOptions, {"blmin": -1.0}),
        (DP3PreFlaggerOptions, {"blmin": 10.0, "blmax": 5.0}),
        (DP3PreFlaggerOptions, {"uvmmin": 10.0, "uvmmax": 10.0}),
        (DP3PreFlaggerOptions, {"chan": ["7..0"]}),
        (DP3PreFlaggerOptions, {"chan": ["a"]}),
        (DP3PreFlaggerOptions, {"chan": ["0, 1"]}),
        (DP3AOFlaggerOptions, {"strategy": Path("missing.lua")}),
        (DP3AOFlaggerOptions, {"memoryperc": 0}),
        (DP3AOFlaggerOptions, {"timewindow": 0}),
        (DP3ApplyCalOptions, {"correction": []}),
        (DP3ApplyCalOptions, {"correction": ["phase000,amplitude000"]}),
        (DP3ApplyCalOptions, {"solset": "sol 000"}),
        (DP3ApplyCalOptions, {"interpolation": "cubic"}),
    ],
)
def test_invalid_options(options_class, kwargs):
    with pytest.raises(ValidationError):
        options_class(**kwargs)


def test_strategy_must_be_lua(tmp_path):
    strategy = tmp_path / "strategy.txt"
    strategy.touch()
    with pytest.raises(ValidationError, match="lua"):
        DP3AOFlaggerOptions(strategy=strategy)


def test_valid_options():
    DP3PreFlaggerOptions(corrtype="cross", blmin=1.0, blmax=2.0, chan=["0..7", "287"])
    DP3DDECalOptions(mode="tec+phase+delay", solint=0, maxiter=50, tolerance=1e-4)
    DP3GainCalOptions(caltype="fulljones")
    DP3ApplyCalOptions(correction=["rotationmeasure000"], interpolation="linear")


def test_missing_inputs(corrupted_ms, tmp_path):
    with pytest.raises(ValueError, match="NOT_A_COLUMN"):
        dp3_ddecal(corrupted_ms.with_options(model_column="NOT_A_COLUMN"))
    with pytest.raises(ValueError, match="NOT_A_COLUMN"):
        dp3_flag(corrupted_ms.with_options(column="NOT_A_COLUMN"))
    with pytest.raises(FileNotFoundError):
        dp3_applycal(corrupted_ms, tmp_path / "missing.h5")


def test_dp3_flag(corrupted_ms):
    with table(str(corrupted_ms.path), readonly=False, ack=False) as tab:
        input_flags = np.zeros(tab.getcol("FLAG").shape, dtype=bool)
        input_flags[tab.getcol("TIME") == tab.getcell("TIME", 0), 20:40] = True
        tab.putcol("FLAG", input_flags)

    dp3_flag(
        corrupted_ms,
        aoflagger_options=DP3AOFlaggerOptions(),
        preflagger_options=DP3PreFlaggerOptions(corrtype="auto"),
    )

    with table(str(corrupted_ms.path), ack=False) as tab:
        flags = tab.getcol("FLAG")
        autos = tab.getcol("ANTENNA1") == tab.getcol("ANTENNA2")
    assert flags[autos].all()
    assert flags[input_flags].all()
    assert flags.any()


def test_dp3_flag_on_stokes(corrupted_ms, tmp_path):
    """The packaged strategy can flag on Stokes parameters, which the measurement set does not hold"""
    packaged = Path(
        get_packaged_resource_path(package="flint.data.aoflagger", filename="ASKAP.lua")
    ).read_text()
    polarizations = "flag_polarizations = input:get_polarizations()"
    assert polarizations in packaged
    strategy = tmp_path / "stokes.lua"
    strategy.write_text(
        packaged.replace(polarizations, "flag_polarizations = { 'Q', 'U', 'V' }")
    )

    rfi_channels = slice(100, 104)
    with table(str(corrupted_ms.path), readonly=False, ack=False) as tab:
        shape = tab.getcol("DATA").shape
        rng = np.random.default_rng(42)
        data = 0.05 * (rng.standard_normal(shape) + 1j * rng.standard_normal(shape))
        data[:, :, [0, 3]] += 1.0
        # In XX alone, so that it shows in Stokes Q
        data[:, rfi_channels, 0] += 1000.0
        tab.putcol("DATA", data.astype(np.complex64))

    dp3_flag(corrupted_ms, aoflagger_options=DP3AOFlaggerOptions(strategy=strategy))

    with table(str(corrupted_ms.path), ack=False) as tab:
        flags = tab.getcol("FLAG")
    assert flags[:, rfi_channels].mean() > 0.9
    assert not flags.all()


def test_dp3_ddecal_and_applycal(corrupted_ms):
    solved_ms = dp3_ddecal(corrupted_ms, DP3DDECalOptions())
    assert solved_ms.h5parm == corrupted_ms.path.with_suffix(".ddecal.h5")
    assert solved_ms.h5parm.exists()

    ms = dp3_applycal(solved_ms)
    assert ms.column == "CORRECTED_DATA"
    assert ms.h5parm is None
    assert_corrected_matches_model(ms)


def test_dp3_gaincal(corrupted_ms):
    ms = dp3_gaincal(corrupted_ms, DP3GainCalOptions())
    assert ms.h5parm == corrupted_ms.path.with_suffix(".gaincal.h5")
    assert ms.h5parm.exists()
    assert ms.column == corrupted_ms.column

    with table(str(corrupted_ms.path), ack=False) as tab:
        assert "CORRECTED_DATA" not in tab.colnames()


@pytest.mark.parametrize("options", [DP3DDECalOptions(), DP3GainCalOptions()])
def test_dp3_solve_apply(corrupted_ms, options):
    ms = dp3_solve_apply(corrupted_ms, options)
    assert ms.column == "CORRECTED_DATA"
    assert ms.h5parm is None
    assert_corrected_matches_model(ms)


@pytest.mark.parametrize("options", [DP3DDECalOptions(), DP3GainCalOptions()])
def test_dp3_solve_apply_missing_integration(missing_integration, options):
    """DP3 fills the gap with a time slot that has no rows, so no model to read"""
    ms = dp3_solve_apply(missing_integration, options)
    assert_corrected_matches_model(ms)


def test_add_output_column_after_renames(corrupted_ms):
    """A renamed column keeps its data manager's name, which the next column must not reuse"""
    for _ in range(3):
        assert add_output_column(corrupted_ms, "CORRECTED_DATA") == corrupted_ms
        # A second call finds the column and leaves it alone
        add_output_column(corrupted_ms, "CORRECTED_DATA")

        with table(str(corrupted_ms.path), readonly=False, ack=False) as tab:
            added = tab.getdminfo("CORRECTED_DATA")
            data = tab.getdminfo("DATA")
            assert added["TYPE"] == data["TYPE"]
            assert added["NAME"] != data["NAME"]
            tab.removecols("DATA")
            tab.renamecol("CORRECTED_DATA", "DATA")


def test_add_weight_spectrum(corrupted_ms):
    """Every channel starts with its row's weight, and a second call leaves the column alone"""
    with table(str(corrupted_ms.path), readonly=False, ack=False) as tab:
        weights = np.arange(tab.nrows() * 4, dtype=np.float32).reshape(-1, 4)
        tab.putcol("WEIGHT", weights)
    assert not has_weight_spectrum(corrupted_ms)

    assert add_weight_spectrum(corrupted_ms) == corrupted_ms
    assert has_weight_spectrum(corrupted_ms)

    with table(str(corrupted_ms.path), readonly=False, ack=False) as tab:
        spectrum = tab.getcol("WEIGHT_SPECTRUM")
        assert spectrum.dtype == np.float32
        assert spectrum.shape == tab.getcol("DATA").shape
        assert (spectrum == weights[:, None]).all()
        assert tab.getdminfo("WEIGHT_SPECTRUM")["TYPE"] == tab.getdminfo("DATA")["TYPE"]
        tab.putcol("WEIGHT_SPECTRUM", spectrum + 1)

    add_weight_spectrum(corrupted_ms)
    with table(str(corrupted_ms.path), ack=False) as tab:
        assert (tab.getcol("WEIGHT_SPECTRUM") == spectrum + 1).all()


@pytest.mark.parametrize("filled_rows", [0, 1000])
def test_add_weight_spectrum_finishes_the_fill(corrupted_ms, filled_rows):
    """A column left empty, or part filled by a run that was cut short, is filled to the end"""
    add_output_column(corrupted_ms, "WEIGHT_SPECTRUM", value_type="float")
    with table(str(corrupted_ms.path), readonly=False, ack=False) as tab:
        if filled_rows:
            channels = tab.getcell("DATA", 0).shape[0]
            weights = tab.getcol("WEIGHT", 0, filled_rows)
            spectrum = weights[:, None].repeat(channels, axis=1)
            tab.putcol("WEIGHT_SPECTRUM", spectrum, 0, filled_rows)
    assert not has_weight_spectrum(corrupted_ms)

    add_weight_spectrum(corrupted_ms)

    with table(str(corrupted_ms.path), ack=False) as tab:
        assert (tab.getcol("WEIGHT_SPECTRUM") == tab.getcol("WEIGHT")[:, None]).all()


def test_run_dp3_logs_output(corrupted_ms, caplog, tmp_path, monkeypatch):
    # A dp3.py in the working directory must not be run in place of DP3
    (tmp_path / "dp3.py").write_text("raise ImportError('not DP3')")
    monkeypatch.chdir(tmp_path)
    parset = create_dp3_parset(corrupted_ms, ["count"])

    with caplog.at_level(logging.INFO, logger="flint"):
        assert run_dp3(parset) == parset

    assert "Finishing processing" in caplog.text
    assert gethostname() in caplog.text
    assert "0%....10....20....30....40....50" in caplog.messages


def test_read_lines_splits_progress_bar():
    bar = "0%....10....20....30....40....50....60....70....80....90....100%"
    steps = [bar[: 2 + 6 * tens] for tens in range(1, 10)]

    lines = list(read_lines(io.StringIO(f"Processing\n\n{bar}\n 10% flagged\nDone")))

    assert steps[0] == "0%....10"
    assert lines == ["Processing", "", *steps, bar, " 10% flagged", "Done"]


def test_run_dp3_raises_on_failure(tmp_path):
    parset = {"msin": str(tmp_path / "missing.ms"), "msout": ".", "steps": "[]"}

    with pytest.raises(DP3Error, match="No such MS"):
        run_dp3(parset)


def test_dp3_finds_measures_data(corrupted_ms):
    """DP3 runs in a fresh interpreter that has not imported casacore itself"""
    env = {
        k: v for k, v in os.environ.items() if k not in ("AIPSPATH", "CASACORE_DATADIR")
    }
    code = (
        "from flint.dp3 import dp3_ddecal; from flint.options import MS; "
        f"dp3_ddecal(MS(path='{corrupted_ms.path}', model_column='MODEL_DATA'))"
    )

    subprocess.run([sys.executable, "-c", code], env=env, check=True)


def test_cli_parser():
    args = get_parser().parse_args(["ddecal", "some.ms", "--mode", "diagonal"])
    assert args.task == "ddecal"
    assert args.mode == "diagonal"


@pytest.mark.parametrize(
    "argv",
    [
        ["ddecal", "some.ms", "--mode", "scalarphse"],
        ["gaincal", "some.ms", "--caltype", "rotation"],
        ["applycal", "some.ms", "sol.h5", "--interpolation", "cubic"],
    ],
)
def test_cli_rejects_unknown_choices(argv):
    with pytest.raises(SystemExit):
        get_parser().parse_args(argv)
