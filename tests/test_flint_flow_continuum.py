"""Tests around the continuum flint flow"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from prefect import task
from prefect.cache_policies import NO_CACHE
from prefect.logging import disable_run_logger
from prefect.testing.utilities import prefect_test_harness

import flint.prefect.common.predict as predict_module
import flint.prefect.flows.continuum_pipeline as continuum_flow
from flint.configuration import FORMAT_VERSION
from flint.ms import MS
from flint.naming import extract_components_from_name, get_selfcal_ms_name
from flint.options import FieldOptions
from flint.prefect.common.imaging import ConvolvedLinmosCubes
from flint.prefect.flows.continuum_pipeline import (
    _check_field_options,
    process_science_fields,
)


@dataclass
class FakeSummary:
    ms: MS


@dataclass
class FakeResult:
    ms: MS


class SubmitRecorder:
    """Stands in for a task, noting the order the flow submits it in"""

    def __init__(self, name: str, task_: Any, submitted: list[str]) -> None:
        self.name = name
        self.task = task_
        self.submitted = submitted

    def map(self, **kwargs: Any) -> Any:
        self.submitted.append(self.name)
        return self.task.map(**kwargs)

    def submit(self, **kwargs: Any) -> Any:
        self.submitted.append(self.name)
        return self.task.submit(**kwargs)


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_process_science_fields_dataflow(tmp_path, monkeypatch, cleanup_fails) -> None:
    """Each beam is carried through every round on its own, and no convolution or
    linmos is submitted before the last imaging and self-calibration job. A failed
    clean-up fails the flow, but the products are still archived. Round 1 solves
    with DP3 and round 2 with CASA, as the strategy asks"""
    beams = (0, 1)
    calls: dict[str, list[dict[str, Any]]] = {}
    submitted: list[str] = []

    def fake(name: str, returns: Any = None) -> Any:
        """A task that notes its inputs, and returns what ``returns`` makes of them"""

        @task(name=name, cache_policy=NO_CACHE)
        def _fake(**kwargs: Any) -> Any:
            calls.setdefault(name, []).append(kwargs)
            return returns(**kwargs) if callable(returns) else returns

        return _fake

    def copy_casda(casda_ms: MS, output_directory: Path, **_: Any) -> MS:
        beam = extract_components_from_name(name=casda_ms.path).beam
        return MS(path=output_directory / f"SB40470.RACS_1237+00.beam{beam}.ms")

    def gaincal(ms: MS | FakeResult, selfcal_round: int, **_: Any) -> MS:
        ms = MS.cast(ms)
        return ms.with_options(
            path=get_selfcal_ms_name(in_ms_path=ms.path, selfcal_round=selfcal_round)
        )

    def linmos(**kwargs: Any) -> list[Any]:
        submitted.append("linmos")
        calls.setdefault("convol_linmos", []).append(kwargs)
        return [fake("linmos_images", returns="parset").submit()]

    def remove_planes(**_: Any) -> None:
        if cleanup_fails:
            raise OSError("Stale file handle")

    def cubes(**_: Any) -> ConvolvedLinmosCubes:
        submitted.append("cubes")
        return ConvolvedLinmosCubes(
            cubes=[], cleanup=[fake("remove_planes", returns=remove_planes).submit()]
        )

    science_path = tmp_path / "40470"
    container = tmp_path / "container.sif"
    science_mss = tuple(
        MS(
            path=science_path
            / f"scienceData.RACS_1237+00.SB40470.RACS_1237+00.beam{beam:02d}_averaged_cal.leakage.ms"
        )
        for beam in beams
    )
    gaincal_task = fake("gaincal", returns=gaincal)
    dp3_task = fake("dp3", returns=gaincal)
    imaging_strategy = tmp_path / "strategy.yaml"
    imaging_strategy.write_text(
        yaml.dump(
            {
                "version": FORMAT_VERSION,
                "defaults": {"dp3ddecal": {"solint": 6}},
                "selfcal": {
                    0: {},
                    1: {"dp3ddecal": {"mode": "diagonal"}},
                    2: {"gaincal": {}},
                },
                "stokesv": {"patchwork": {}},
            }
        )
    )
    holofile = tmp_path / "holography.fits"
    holofile.touch()
    wsclean_task = fake(
        "wsclean", returns=lambda in_ms, **_: FakeResult(MS.cast(in_ms))
    )

    for name, value in {
        "verify_reference_catalogues": lambda reference_directory: True,
        "find_mss": lambda mss_parent_path, expected_ms_count: science_mss,
        "task_copy_and_preprocess_casda_askap_ms": fake("copy", returns=copy_casda),
        "task_flag_ms_shadow": fake("shadow", returns=lambda ms, **_: ms),
        "task_describe_ms": fake(
            "describe", returns=lambda ms, attach_ms: FakeSummary(ms)
        ),
        "task_wsclean_imager": SubmitRecorder("image", wsclean_task, submitted),
        "task_gaincal_applycal_ms": SubmitRecorder("selfcal", gaincal_task, submitted),
        "task_dp3_selfcal_ms": SubmitRecorder("selfcal", dp3_task, submitted),
        "task_create_beam_summary": fake("beam_summary", returns="beam_summary"),
        "task_run_bane_and_aegean": fake("aegean", returns="aegean"),
        "task_update_with_options": fake("update", returns="summary"),
        "task_create_field_summary": fake("field_summary", returns="summary"),
        "task_update_field_summary": fake("update_field_summary", returns="summary"),
        "task_create_image_mask_model": fake("mask", returns="mask"),
        "task_zip_ms": fake("zip"),
        "task_archive_sbid": fake("archive"),
        "create_convol_linmos_images": linmos,
        "create_convolve_linmos_cubes": cubes,
        "validation_items": lambda **_: None,
    }.items():
        monkeypatch.setattr(continuum_flow, name, value)
    monkeypatch.setattr(predict_module, "task_create_sky_model", fake("skymodel"))
    monkeypatch.setattr(
        predict_module,
        "task_addmodel_to_ms",
        fake("addmodel", returns=lambda ms, **_: ms),
    )
    monkeypatch.setattr(predict_module, "task_gaincal_applycal_ms", gaincal_task)

    field_options = FieldOptions(
        rounds=2,
        wsclean_container=container,
        casa_container=container,
        calibrate_container=container,
        aegean_container=container,
        run_aegean=True,
        use_beam_masks=True,
        reference_catalogue_directory=tmp_path,
        run_skymodel_calibration=True,
        stokes_v_imaging=True,
        holofile=holofile,
        zip_ms=True,
        coadd_cubes=True,
        sbid_archive_path=tmp_path / "archive",
        imaging_strategy=imaging_strategy,
    )
    # The flow fails, and so raises here, should any of its tasks fail
    with prefect_test_harness(), disable_run_logger():
        if cleanup_fails:
            with pytest.raises(RuntimeError, match="Stale file handle"):
                process_science_fields(
                    science_path=science_path,
                    split_path=tmp_path / "out",
                    field_options=field_options,
                )
        else:
            process_science_fields(
                science_path=science_path,
                split_path=tmp_path / "out",
                field_options=field_options,
            )

    assert len(calls["archive"]) == 1

    def names(call_name: str, key: str) -> set[str]:
        return {MS.cast(call[key]).path.name for call in calls[call_name]}

    def beam_names(*suffixes: str) -> set[str]:
        return {
            f"SB40470.RACS_1237+00.beam{beam:02d}{suffix}"
            for beam in beams
            for suffix in suffixes
        }

    first_linmos = submitted.index("linmos")
    assert {"image", "selfcal"}.isdisjoint(submitted[first_linmos:])
    assert submitted[-1] == "cubes"

    assert names("gaincal", "ms") == beam_names(".ms", ".round1.ms")
    assert {call["selfcal_round"] for call in calls["gaincal"]} == {0, 2}
    assert names("dp3", "ms") == beam_names(".round0.ms")
    for call in calls["dp3"]:
        assert call["selfcal_round"] == 1
        assert call["mode"] == "dp3ddecal"
        assert call["update_dp3_options"] == {"solint": 6, "mode": "diagonal"}
    # Stokes-I in every round, then Stokes-V through the final Stokes-I results
    assert names("wsclean", "in_ms") == beam_names(
        ".round0.ms", ".round1.ms", ".round2.ms"
    )
    stokes_v = [
        call for call in calls["wsclean"] if isinstance(call["in_ms"], FakeResult)
    ]
    assert {call["in_ms"].ms.path.name for call in stokes_v} == beam_names(".round2.ms")
    assert names("zip", "in_item") == beam_names(".round2.ms")
    # patchwork removes the Stokes-V leakage with the final Stokes-I images
    *round_mosaics, stokes_v_mosaic = calls["convol_linmos"]
    assert stokes_v_mosaic["patchwork_options"] is not None
    assert stokes_v_mosaic["stokes_i_results"] is round_mosaics[-1]["wsclean_results"]

    (field_summary_call,) = calls["field_summary"]
    assert field_summary_call["mss"] is None
    assert len(field_summary_call["ms_summaries"]) == len(beams)
    assert {
        (call["round"], call["linmos_command"])
        for call in calls["update_field_summary"]
    } == {(None, "parset"), (2, "parset")}


def test_pixel_scale() -> None:
    """wsclean names units its own way, and means degrees when none is named"""
    arcsec = [
        continuum_flow._pixel_scale(scale).to_value("arcsec")
        for scale in ("2.5asec", "2.5arcsec", "0.5amin", "0.01")
    ]
    assert arcsec == pytest.approx([2.5, 2.5, 30, 36])


def test_check_field_options_stokes_v_grid(tmp_path) -> None:
    """With a holography cube the Stokes-I leakage is removed from Stokes-V,
    which needs the two imaged on one grid"""
    holofile = tmp_path / "holography.fits"
    holofile.touch()
    strategy = tmp_path / "strategy.yaml"
    raw_mss = [MS(path=Path("2022-04-14_100122_0.ms"))]

    def check(stokesv: dict[str, Any]) -> None:
        strategy.write_text(
            yaml.dump(
                {
                    "version": FORMAT_VERSION,
                    "defaults": {},
                    "selfcal": {0: {"wsclean": {"size": 6000}}},
                    "stokesv": stokesv,
                }
            )
        )
        field_options = FieldOptions(
            rounds=0,
            stokes_v_imaging=True,
            holofile=holofile,
            imaging_strategy=strategy,
        )
        _check_field_options(field_options=field_options, science_mss=raw_mss)

    check({"wsclean": {"size": 6000}})
    # The default scale of 2.5asec, written another way
    check({"wsclean": {"size": 6000, "scale": "2.5arcsec"}})
    with pytest.raises(ValueError, match="different grid"):
        check({"wsclean": {"size": 4000}})
    with pytest.raises(ValueError, match="different grid"):
        check({"wsclean": {"size": 6000, "scale": "5asec"}})


def test_check_field_options_skymodel_requirements(tmp_path, monkeypatch) -> None:
    """run_skymodel_calibration requires a verified reference catalogue directory,
    and both calibrate_container and casa_container"""
    catalogues_valid: list[bool] = []
    monkeypatch.setattr(
        continuum_flow,
        "verify_reference_catalogues",
        lambda reference_directory: catalogues_valid[-1],
    )
    raw_mss = [MS(path=Path("2022-04-14_100122_0.ms"))]
    _check_field_options(field_options=FieldOptions(rounds=0), science_mss=raw_mss)

    container = tmp_path / "container.sif"
    field_options = FieldOptions(
        rounds=0,
        run_skymodel_calibration=True,
        calibrate_container=container,
        casa_container=container,
    )
    with pytest.raises(ValueError, match="reference_catalogue_directory"):
        _check_field_options(field_options=field_options, science_mss=raw_mss)

    field_options = field_options.with_options(reference_catalogue_directory=tmp_path)
    catalogues_valid.append(False)
    with pytest.raises(ValueError, match="reference_catalogue_directory"):
        _check_field_options(field_options=field_options, science_mss=raw_mss)

    catalogues_valid.append(True)
    _check_field_options(field_options=field_options, science_mss=raw_mss)

    for missing in ("calibrate_container", "casa_container"):
        with pytest.raises(ValueError, match=missing):
            _check_field_options(
                field_options=field_options.with_options(**{missing: None}),
                science_mss=raw_mss,
            )

    with pytest.raises(ValueError, match="Holography cube"):
        _check_field_options(
            field_options=field_options.with_options(
                holofile=tmp_path / "missing.fits"
            ),
            science_mss=raw_mss,
        )


def test_check_field_options_casa_only_for_gaincal_rounds(tmp_path) -> None:
    """The CASA container is needed only when a self-calibration round uses gaincal"""
    imaging_strategy = tmp_path / "strategy.yaml"
    strategy: dict[str, Any] = {
        "version": FORMAT_VERSION,
        "defaults": {},
        "selfcal": {0: {}, 1: {"dp3ddecal": {}}, 2: {"dp3gaincal": {}}},
    }
    imaging_strategy.write_text(yaml.dump(strategy))
    raw_mss = [MS(path=Path("2022-04-14_100122_0.ms"))]
    field_options = FieldOptions(rounds=2, imaging_strategy=imaging_strategy)
    _check_field_options(field_options=field_options, science_mss=raw_mss)

    with pytest.raises(ValueError, match="CASA Container"):
        _check_field_options(
            field_options=field_options.with_options(rounds=1, imaging_strategy=None),
            science_mss=raw_mss,
        )

    strategy["selfcal"][2] = {"gaincal": {}}
    imaging_strategy.write_text(yaml.dump(strategy))
    with pytest.raises(ValueError, match="CASA Container"):
        _check_field_options(field_options=field_options, science_mss=raw_mss)


@pytest.mark.parametrize("rounds", [0, 2])
def test_check_field_options_casa_for_casda_mss(tmp_path, rounds) -> None:
    """CASDA measurement sets are preprocessed with CASA, whatever self-calibration solves with"""
    imaging_strategy = tmp_path / "strategy.yaml"
    imaging_strategy.write_text(
        yaml.dump(
            {
                "version": FORMAT_VERSION,
                "defaults": {},
                "selfcal": {0: {}, 1: {"dp3ddecal": {}}, 2: {"dp3gaincal": {}}},
            }
        )
    )
    field_options = FieldOptions(rounds=rounds, imaging_strategy=imaging_strategy)
    casda_mss = [
        MS(
            path=Path(
                "scienceData.RACS_1237+00.SB40470.RACS_1237+00.beam00_averaged_cal.leakage.ms"
            )
        )
    ]

    with pytest.raises(ValueError, match="CASDA"):
        _check_field_options(field_options=field_options, science_mss=casda_mss)

    _check_field_options(
        field_options=field_options.with_options(casa_container=tmp_path / "casa.sif"),
        science_mss=casda_mss,
    )
