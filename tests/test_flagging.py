"""Test utilities related to flagging measurement set operations"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from casacore.tables import table

from flint.containers import KNOWN_CONTAINER_LOOKUP, get_known_container_path
from flint.flagging import (
    flag_ms_aoflagger,
    flag_ms_zero_uvws,
    flag_sparse_channels,
    get_all_chans_flagged_by_baseline,
    nan_zero_extreme_flag_ms,
    set_all_chans_flagged_by_baseline,
)
from flint.ms import MS
from flint.sclient import pull_container


def test_get_all_chans_flagged_by_baseline(ms_example) -> None:
    """Test that the function correctly identifies channels that are flagged across all timesteps per baseline"""

    with table(str(ms_example), ack=False, readonly=False) as tab:
        original_flags = tab.getcol("FLAG")
        original_flags = np.zeros_like(original_flags, dtype=bool)
        original_flags[:, 110:120, :] = (
            True  # Flag the first channel for all timesteps of the first baseline
        )

        tab.putcol("FLAG", original_flags)

    result = get_all_chans_flagged_by_baseline(ms=ms_example)

    assert isinstance(result, dict)

    for baseline, channels in result.items():
        assert isinstance(baseline, tuple)
        assert isinstance(channels, np.ndarray)
        assert channels.dtype == bool
        assert channels.shape[0] == original_flags.shape[1]
        assert np.all(channels[110:120])


def test_set_all_chans_flagged_by_baseline(ms_example) -> None:
    """Test that the function correctly sets channels flagged across all timesteps per baseline"""

    with table(str(ms_example), ack=False, readonly=False) as tab:
        original_flags = tab.getcol("FLAG")
        original_flags = np.zeros_like(original_flags, dtype=bool)
        tab.putcol("FLAG", original_flags)

    baseline_flags = get_all_chans_flagged_by_baseline(ms=ms_example)
    for baseline, channels in baseline_flags.items():
        baseline_flags[baseline][:] = False
        baseline_flags[baseline][110:120] = True

    ms_modified = set_all_chans_flagged_by_baseline(
        ms=ms_example, baseline_flags=baseline_flags
    )

    with table(str(ms_modified.path), ack=False) as tab:
        modified_flags = tab.getcol("FLAG")

    assert np.all(modified_flags[:, 110:120, :])


@pytest.mark.parametrize("chunk_size", (100000, 300))
def test_flag_sparse_channels(ms_example, chunk_size: int) -> None:
    """A channel with too little valid data is flagged outright, and one with
    enough is left as it was, however many rows are handled at a time"""
    with table(str(ms_example), ack=False, readonly=False) as tab:
        flags = np.zeros_like(tab.getcol("FLAG"), dtype=bool)
        rows = flags.shape[0]
        # 20% and 50% of the data left valid
        flags[: int(rows * 0.8), 10:20, :] = True
        flags[: int(rows * 0.5), 30:40, :] = True
        tab.putcol("FLAG", flags)

    expected = flags.copy()
    expected[:, 10:20, :] = True

    for _ in range(2):
        ms = flag_sparse_channels(
            ms=ms_example, min_valid_fraction=0.3, chunk_size=chunk_size
        )
        with table(str(ms.path), ack=False) as tab:
            assert np.array_equal(tab.getcol("FLAG"), expected)


@pytest.mark.parametrize("min_valid_fraction", (0, 30))
def test_flag_sparse_channels_needs_a_fraction(
    ms_example, min_valid_fraction: float
) -> None:
    """A percentage given by mistake would flag everything, so it is refused"""
    with pytest.raises(ValueError, match="fraction"):
        flag_sparse_channels(ms=ms_example, min_valid_fraction=min_valid_fraction)


def test_flag_ms_zero_uvws(ms_example):
    flag_ms_zero_uvws(ms=ms_example)

    with table(str(ms_example), ack=False) as tab:
        uvws = tab.getcol("UVW")
        flags = tab.getcol("FLAG")

        uvw_mask = np.all(uvws == 0, axis=1)

        assert np.all(flags[uvw_mask] == True)  # noQA: E712


def test_add_flag_ms_zero_uvws(ms_example):
    with table(str(ms_example), readonly=False, ack=False) as tab:
        uvws = tab.getcol("UVW")
        uvws[:1, :] = 0

        tab.putcol("UVW", uvws)

    flag_ms_zero_uvws(ms=ms_example)

    with table(str(ms_example), ack=False) as tab:
        uvws = tab.getcol("UVW")

        flags = tab.getcol("FLAG")

        uvw_mask = np.all(uvws == 0, axis=1)

        assert np.sum(uvw_mask) > 0
        assert np.all(flags[uvw_mask] == True)  # noQA: E712


def test_nan_zero_extreme_flag_ms(ms_example):
    """Makes sure that flagging the NaNs, UVWs of zero and
    extreme outliers works. Was added after introducing the
    chunking"""
    with table(str(ms_example), readonly=False, ack=False) as tab:
        uvws = tab.getcol("UVW")
        uvws[:10, :] = 0

        tab.putcol("UVW", uvws)

    nan_zero_extreme_flag_ms(ms=ms_example)

    with table(str(ms_example), ack=False) as tab:
        uvws = tab.getcol("UVW")

        flags = tab.getcol("FLAG")

        uvw_mask = np.all(uvws == 0, axis=1)

        assert np.sum(uvw_mask) > 0
        assert np.all(flags[uvw_mask] == True)  # noQA: E712


def test_nan_zero_extreme_flag_ms_with_chunks(ms_example):
    """Makes sure that flagging the NaNs, UVWs of zero and
    extreme outliers works. Was added after introducing the
    chunking.

    Same as above test but with chunk size"""
    with table(str(ms_example), readonly=False, ack=False) as tab:
        uvws = tab.getcol("UVW")
        uvws[:20, :] = 0

        tab.putcol("UVW", uvws)

    nan_zero_extreme_flag_ms(ms=ms_example, chunk_size=1)

    with table(str(ms_example), ack=False) as tab:
        uvws = tab.getcol("UVW")

        flags = tab.getcol("FLAG")

        uvw_mask = np.all(uvws == 0, axis=1)

        assert np.sum(uvw_mask) > 0
        assert np.all(flags[uvw_mask] == True)  # noQA: E712


def test_nan_zero_extreme_flag_ms_with_chunks_and_datanan(ms_example):
    """Makes sure that flagging the NaNs, UVWs of zero and
    extreme outliers works. Was added after introducing the
    chunking.

    Same as above test but with chunk size and naning data when flags are true"""
    with table(str(ms_example), readonly=False, ack=False) as tab:
        uvws = tab.getcol("UVW")
        uvws[:20, :] = 0
        original_data = tab.getcol("DATA")
        tab.putcol("UVW", uvws)

    nan_zero_extreme_flag_ms(ms=ms_example, chunk_size=1, nan_data_on_flag=True)

    with table(str(ms_example), ack=False) as tab:
        uvws = tab.getcol("UVW")

        flags = tab.getcol("FLAG")
        data = tab.getcol("DATA")
        uvw_mask = np.all(uvws == 0, axis=1)

        assert np.sum(np.isnan(data)) == np.sum(flags)
        assert np.sum(np.isnan(data)) > np.sum(np.isnan(original_data))
        assert np.sum(uvw_mask) > 0
        assert np.all(flags[uvw_mask] == True)  # noQA: E712


# Vontainer related options
# if which("singularity") is None:
#     pytest.skip("Singularity is not installed", allow_module_level=True)


@pytest.mark.slow
@pytest.mark.require_singularity
def test_aoflagger(flint_containers, ms_example) -> None:
    """Ensure we can run a aoflagger recipe"""

    aoflagger_path = get_known_container_path(
        container_directory=flint_containers, name="aoflagger"
    )
    assert isinstance(aoflagger_path, Path)
    assert aoflagger_path.exists()

    ms = MS(path=ms_example, column="DATA")

    with table(str(ms.path), readonly=False) as tab:
        orig_flags = tab.getcol("FLAG")
        tab.putcol("FLAG", np.zeros_like(orig_flags))
        # Reset the flags to ensure aoflagger does the
        # right set of things
        pre_flag = np.sum(orig_flags)

    flag_ms = flag_ms_aoflagger(ms=ms, container=aoflagger_path)

    assert isinstance(flag_ms, MS)
    assert flag_ms.path == ms.path

    with table(str(ms.path), readonly=True) as tab:
        # uvws shape is (row, coord)
        uvws = tab.getcol("UVW")
        # flags shapoe is {row, channel, pol}
        flags = tab.getcol("FLAG")
        post_flag = np.sum(flags)
        u = uvws[:, 0]
        assert np.all(u[~flags[:, 0, 0]] != 0)

    assert pre_flag == post_flag


@pytest.fixture(scope="session")
def aoflagger_image(tmp_path_factory) -> Path:
    """Pull the aoflagger container once for the session"""
    aoflagger = KNOWN_CONTAINER_LOOKUP["aoflagger"]

    return pull_container(
        container_directory=Path(tmp_path_factory.mktemp("aoflagger")),
        uri=f"{aoflagger.uri}:{aoflagger.tag}",
        file_name=aoflagger.file_name,
    )


@pytest.mark.require_singularity
def test_aoflagger_keeps_input_flags(ms_example, aoflagger_image) -> None:
    """Flags set on the way in survive aoflagger, even over part of the time,
    and the interference it finds is added to them"""
    rfi_channels = slice(100, 104)
    with table(str(ms_example), readonly=False, ack=False) as tab:
        crosses = tab.getcol("ANTENNA1") != tab.getcol("ANTENNA2")
        shape = tab.getcol("DATA").shape

        rng = np.random.default_rng(42)
        data = 0.05 * (rng.standard_normal(shape) + 1j * rng.standard_normal(shape))
        data[:, :, [0, 3]] += 1.0
        data[:, rfi_channels] += 1000.0

        input_flags = np.zeros(shape, dtype=bool)
        input_flags[tab.getcol("TIME") == tab.getcell("TIME", 0), 20:40] = True

        tab.putcol("DATA", data.astype(np.complex64))
        tab.putcol("FLAG", input_flags)
        # The packaged UVWs are all zero, which flint flags outright
        tab.putcol("UVW", np.ones((len(tab), 3)))

    flag_ms_aoflagger(ms=MS(path=ms_example, column="DATA"), container=aoflagger_image)

    with table(str(ms_example), ack=False) as tab:
        flags = tab.getcol("FLAG")

    assert flags[input_flags].all()
    # aoflagger only looks at the cross-correlations
    assert flags[crosses][:, rfi_channels].mean() > 0.9
    assert not flags.all()
