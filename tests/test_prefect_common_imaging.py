"""Tests around the prefect helpers for imaging and co-adding"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import flint.prefect.common.imaging as imaging_module
from flint.coadd.patchwork import PatchworkOptions
from flint.options import FieldOptions, FitsCubeOptions
from flint.prefect.common.imaging import (
    create_convol_linmos_images,
    create_convolve_linmos_cubes,
)


def test_task_remove_files_folders_is_retried() -> None:
    """A deletion that briefly fails on a shared filesystem is retried"""
    assert imaging_module.task_remove_files_folders.retries > 0


def test_create_convolve_linmos_cubes(monkeypatch) -> None:
    """The convolved channels are mosaicked with the field summary to orient the
    beams, and the plane removals are handed back apart from the cubes"""
    channel_groups = [[Path("beam00.ch0.fits"), Path("beam01.ch0.fits")]]
    convolved_channel_groups = [
        [Path("beam00.ch0.conv.fits"), Path("beam01.ch0.conv.fits")]
    ]

    transpose = MagicMock()
    transpose.submit.return_value.result.return_value = channel_groups
    convolve = MagicMock()
    convolve.map.return_value.result.return_value = convolved_channel_groups
    remove = MagicMock()
    remove.submit.side_effect = [
        "remove_planes",
        "remove_convolved_planes",
    ]
    stokes_cubes = MagicMock()
    stokes_cubes.return_value = {"i": MagicMock(futures=["image_cube", "weight_cube"])}

    for name, value in {
        "task_split_beam_cube_into_planes": MagicMock(),
        "task_transpose_and_sort_channel_images": transpose,
        "task_get_common_beam_from_images": MagicMock(),
        "task_convolve_images": convolve,
        "task_remove_files_folders": remove,
        "linmos_stokes_channel_groups_to_cubes": stokes_cubes,
    }.items():
        monkeypatch.setattr(imaging_module, name, value)

    patchwork_options = PatchworkOptions()
    results = create_convolve_linmos_cubes(
        wsclean_results=[],
        field_options=FieldOptions(pb_cutoff=0.2),
        fitscube_options=FitsCubeOptions(),
        patchwork_options=patchwork_options,
        field_summary="field_summary",  # type: ignore[arg-type]
    )

    assert results.cubes == ["image_cube", "weight_cube"]
    called_with = stokes_cubes.call_args.kwargs
    assert called_with["stokes_channel_groups"] == {"i": convolved_channel_groups}
    assert called_with["patchwork_options"] == patchwork_options
    assert called_with["pb_cutoff"] == 0.2
    assert called_with["field_summary"] == "field_summary"
    assert results.cleanup == ["remove_planes", "remove_convolved_planes"]
    remove_planes, remove_convolved_planes = remove.submit.call_args_list
    assert remove_planes.args == tuple(channel_groups[0])
    assert remove_convolved_planes.args == tuple(convolved_channel_groups[0])
    assert remove_convolved_planes.kwargs["wait_for"] == ["image_cube", "weight_cube"]


def test_create_convol_linmos_images(monkeypatch) -> None:
    """The residual and restored images are both mosaicked, and trimmed"""
    convolve = MagicMock()
    convolve.map.return_value = [[Path("beam00.conv.fits")], [Path("beam01.conv.fits")]]
    patchwork = MagicMock()
    patchwork.submit.side_effect = ["residual_mosaic", "image_mosaic"]

    for name, value in {
        "task_get_common_beam_from_results": MagicMock(),
        "task_convolve_image": convolve,
        "task_patchwork_images": patchwork,
    }.items():
        monkeypatch.setattr(imaging_module, name, value)

    mosaics = create_convol_linmos_images(
        wsclean_results=[],
        field_options=FieldOptions(linmos_residuals=True, pb_cutoff=0.2),
        field_summary="field_summary",  # type: ignore[arg-type]
        additional_linmos_suffix_str="noselfcal",
        patchwork_options=PatchworkOptions(),
    )

    assert mosaics == ["residual_mosaic", "image_mosaic"]
    residual, image = (call.kwargs for call in patchwork.submit.call_args_list)
    assert residual["suffix_str"] == "noselfcal.optimal.residual"
    assert image["suffix_str"] == "noselfcal.optimal"
    assert image["image_list"] == [Path("beam00.conv.fits"), Path("beam01.conv.fits")]
    assert image["pb_cutoff"] == 0.2
    assert image["field_summary"] == "field_summary"
    assert image["trim"]
    assert image["stokes_i_images"] is None


def test_create_convol_linmos_images_gives_patchwork_stokes_i(monkeypatch) -> None:
    """Stokes I results share the common beam, are convolved under a suffix of
    their own, and reach patchwork to remove leakage with"""
    common_beam = MagicMock()
    convolve = MagicMock()
    convolve.map.side_effect = ["stokes_v_convolved", "stokes_i_convolved"]
    patchwork = MagicMock()

    for name, value in {
        "task_get_common_beam_from_results": common_beam,
        "task_convolve_image": convolve,
        "task_patchwork_images": patchwork,
        "flatten_items": lambda items: items,
    }.items():
        monkeypatch.setattr(imaging_module, name, value)

    create_convol_linmos_images(
        wsclean_results=["v0", "v1"],  # type: ignore[list-item]
        field_options=FieldOptions(),
        patchwork_options=PatchworkOptions(),
        stokes_i_results=["i0", "i1"],  # type: ignore[list-item]
    )

    beam_inputs = common_beam.submit.call_args.kwargs["wsclean_results"]
    assert beam_inputs == ["v0", "v1", "i0", "i1"]
    stokes_v, stokes_i = (call.kwargs for call in convolve.map.call_args_list)
    assert stokes_v["wsclean_result"] == ["v0", "v1"]
    assert stokes_v["convol_suffix_str"] == "optimal.conv"
    assert stokes_i["wsclean_result"] == ["i0", "i1"]
    assert stokes_i["convol_suffix_str"] == "leakage.optimal.conv"
    assert stokes_i["beam_shape"] == stokes_v["beam_shape"]
    mosaicked = patchwork.submit.call_args.kwargs
    assert mosaicked["image_list"] == "stokes_v_convolved"
    assert mosaicked["stokes_i_images"] == "stokes_i_convolved"
