"""Tests around flagging shadowed antennas, and where the flows do so"""

from __future__ import annotations

from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock

import pytest

from flint.configuration import Strategy
from flint.flagging import flag_ms_shadow
from flint.ms import MS
from flint.options import (
    BandpassOptions,
    FieldOptions,
    PolFieldOptions,
    RACSAllOptions,
)
from flint.prefect.flows import (
    bandpass_pipeline,
    continuum_pipeline,
    polarisation_pipeline,
    racs_all_continuum_selfcal,
)

CASDA_NAME = (
    "scienceData.RACS_1237+00.SB{sbid}.RACS_1237+00.beam00_averaged_cal.leakage.ms"
)


def test_flag_ms_shadow_command(tmp_path, monkeypatch) -> None:
    """Antennas with zero UVWs are left out, and symlinks do not reach the container"""
    run = MagicMock()
    monkeypatch.setattr("flint.sclient.run_singularity_command", run)

    ms_path = tmp_path / "real" / "input.ms"
    ms_path.mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real")
    ms = MS(path=tmp_path / "link" / "input.ms", column="DATA")

    assert flag_ms_shadow(ms=ms, casa_container=tmp_path / "casa.sif") == ms

    assert run.call_args.kwargs["image"] == tmp_path / "casa.sif"
    assert run.call_args.kwargs["bind_dirs"] == ms_path.resolve().parent
    assert run.call_args.kwargs["command"] == (
        f"casa -c flagdata(vis='{ms_path.resolve()}',mode='shadow',tolerance=0.0,"
        "uvrange='>0.01m',flagbackup=False)"
    )


def test_flag_ms_shadow_without_container(monkeypatch) -> None:
    """Nothing is run without a CASA container"""
    run = MagicMock()
    monkeypatch.setattr("flint.sclient.run_singularity_command", run)

    ms = MS(path=Path("input.ms"))
    assert flag_ms_shadow(ms=ms, casa_container=None) == ms
    run.assert_not_called()


class StopFlow(Exception):
    """Ends a flow early"""


class Recorder:
    """Stands in for every task of a flow, noting each call and what it returned"""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, module: ModuleType, stop_at: str = ""
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any], MagicMock]] = []
        for name in [name for name in vars(module) if name.startswith("task_")]:
            run = self._fake(name=name, stop=name == stop_at)
            monkeypatch.setattr(module, name, MagicMock(map=run, submit=run))

    def _fake(self, name: str, stop: bool) -> Any:
        def run(*args: Any, **kwargs: Any) -> MagicMock:
            if stop:
                raise StopFlow
            output = MagicMock(name=name)
            self.calls.append((name, kwargs, output))
            return output

        return run

    def assert_shadow_follows(self, name: str, container: Path, times: int) -> None:
        """Each call of a task hands its output straight to the shadow flagging"""
        names = [call[0] for call in self.calls]
        assert names.count(name) == names.count("task_flag_ms_shadow") == times
        for (previous, _, output), (following, kwargs, _) in zip(
            self.calls, self.calls[1:]
        ):
            if previous == name:
                assert following == "task_flag_ms_shadow"
                assert kwargs == {"ms": output, "casa_container": container}


def test_bandpass_flow_flags_shadowing(tmp_path, monkeypatch) -> None:
    """Every round of aoflagger is followed by the shadow flagging, then calibrated"""
    recorder = Recorder(monkeypatch, bandpass_pipeline)
    container = tmp_path / "casa.sif"

    bandpass_pipeline.run_bandpass_stage(
        bandpass_mss=[],
        output_split_bandpass_path=tmp_path,
        bandpass_options=BandpassOptions(
            casa_container=container, flag_calibrate_rounds=2
        ),
        model_path=tmp_path,
    )

    recorder.assert_shadow_follows("task_flag_ms_aoflagger", container, times=3)
    shadow_outputs = [
        output for name, _, output in recorder.calls if name == "task_flag_ms_shadow"
    ]
    calibrated = [
        kwargs["ms"]
        for name, kwargs, _ in recorder.calls
        if name == "task_create_calibrate_cmd"
    ]
    assert calibrated == shadow_outputs


@pytest.mark.parametrize(
    "ms_name", [CASDA_NAME.format(sbid=40470), "2022-04-14_100122_0.ms"]
)
def test_continuum_flow_flags_shadowing(tmp_path, monkeypatch, ms_name) -> None:
    """Both CASDA and raw measurement sets are flagged after aoflagger"""
    recorder = Recorder(monkeypatch, continuum_pipeline)
    monkeypatch.setattr(continuum_pipeline, "find_existing_solutions", MagicMock())
    container = tmp_path / "casa.sif"

    continuum_pipeline.preprocess_science_mss(
        science_mss=[MS(path=tmp_path / ms_name)],
        field_options=FieldOptions(
            casa_container=container, flagger_container=tmp_path / "aoflagger.sif"
        ),
        output_path=tmp_path,
        bandpass_path=tmp_path,
    )

    recorder.assert_shadow_follows("task_flag_ms_aoflagger", container, times=1)


def test_continuum_flow_flags_shadowing_without_aoflagger(
    tmp_path, monkeypatch
) -> None:
    """CASDA measurement sets are still flagged when aoflagger is skipped"""
    recorder = Recorder(monkeypatch, continuum_pipeline)
    container = tmp_path / "casa.sif"

    continuum_pipeline.preprocess_science_mss(
        science_mss=[MS(path=tmp_path / CASDA_NAME.format(sbid=40470))],
        field_options=FieldOptions(casa_container=container),
        output_path=tmp_path,
    )

    recorder.assert_shadow_follows(
        "task_copy_and_preprocess_casda_askap_ms", container, times=1
    )


def test_racs_all_flow_flags_shadowing(tmp_path, monkeypatch) -> None:
    """Shadowing is flagged after aoflagger, and before anything uses the data"""
    (tmp_path / "output").mkdir()
    recorder = Recorder(
        monkeypatch, racs_all_continuum_selfcal, stop_at="task_potato_peel"
    )
    # The flow makes its output directory where it is run
    monkeypatch.chdir(tmp_path / "output")
    container = tmp_path / "container.sif"
    container.touch()
    data = {}
    for band, sbid in {"low": 1, "mid": 2, "high": 3}.items():
        data[f"{band}_data"] = tmp_path / str(sbid)
        (data[f"{band}_data"] / CASDA_NAME.format(sbid=sbid)).mkdir(parents=True)

    with pytest.raises(StopFlow):
        racs_all_continuum_selfcal.process_racs_all_continuum.fn(
            racs_all_options=RACSAllOptions(
                **data,
                expected_ms=1,
                wsclean_container=container,
                casa_container=container,
                flagger_container=container,
                potato_container=container,
            ),
        )

    recorder.assert_shadow_follows("task_flag_ms_aoflagger", container, times=1)


def test_polarisation_flow_flags_shadowing(tmp_path, monkeypatch) -> None:
    """CASDA measurement sets are flagged once preprocessed"""
    recorder = Recorder(
        monkeypatch, polarisation_pipeline, stop_at="task_create_field_summary"
    )
    monkeypatch.setattr(
        polarisation_pipeline,
        "load_and_copy_strategy",
        lambda **_: Strategy({"defaults": {}}),
    )
    monkeypatch.setattr(
        polarisation_pipeline,
        "find_mss",
        lambda **_: (MS(path=tmp_path / CASDA_NAME.format(sbid=40470)),),
    )
    container = tmp_path / "casa.sif"

    with pytest.raises(StopFlow):
        polarisation_pipeline.process_science_fields_pol.fn(
            flint_ms_directory=tmp_path,
            pol_field_options=PolFieldOptions(casa_container=container),
        )

    recorder.assert_shadow_follows("task_preprocess_askap_ms", container, times=1)
