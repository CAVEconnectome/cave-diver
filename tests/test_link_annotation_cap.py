"""Neuroglancer link annotation ceiling.

One point annotation per synapse row, both directions, in a single
state document. Past ~25k the state stops being something the CAVE
state server wants to store or Neuroglancer wants to render, and the
old behavior was to build every annotation anyway. Sampling has to be
deterministic: a shared link that renders a different random subset on
every click is not a shareable artifact.
"""

from __future__ import annotations

import pandas as pd

from cave_data_viewer.api.services.links import (
    _ANNOTATION_SAMPLE_SEED,
    _MAX_LINK_ANNOTATIONS,
    _cap_annotations,
)


def _syn_df(n: int, offset: int = 0) -> pd.DataFrame:
    return pd.DataFrame({"idx": range(offset, offset + n)})


def test_under_the_cap_frames_pass_through_untouched():
    df_in, df_out = _syn_df(10), _syn_df(20)
    out_in, out_out, total, truncated = _cap_annotations(df_in, df_out)

    assert out_in is df_in and out_out is df_out
    assert total == 30
    assert truncated is False


def test_over_the_cap_samples_down_to_the_budget():
    df_in = _syn_df(_MAX_LINK_ANNOTATIONS)
    df_out = _syn_df(_MAX_LINK_ANNOTATIONS, offset=1_000_000)

    out_in, out_out, total, truncated = _cap_annotations(df_in, df_out)

    assert truncated is True
    assert total == 2 * _MAX_LINK_ANNOTATIONS
    assert len(out_in) + len(out_out) == _MAX_LINK_ANNOTATIONS
    # Even split for an even input split.
    assert len(out_in) == len(out_out) == _MAX_LINK_ANNOTATIONS // 2


def test_budget_is_split_proportionally():
    """A cell whose synapses are mostly inputs keeps that ratio."""
    df_in = _syn_df(90_000)
    df_out = _syn_df(10_000, offset=1_000_000)

    out_in, out_out, total, truncated = _cap_annotations(df_in, df_out)

    assert truncated is True
    assert total == 100_000
    assert len(out_in) + len(out_out) == _MAX_LINK_ANNOTATIONS
    assert abs(len(out_in) / _MAX_LINK_ANNOTATIONS - 0.9) < 0.01


def test_sampling_is_deterministic():
    df_in = _syn_df(60_000)
    first, _, _, _ = _cap_annotations(df_in, None)
    second, _, _, _ = _cap_annotations(df_in.copy(), None)
    assert first["idx"].tolist() == second["idx"].tolist()
    assert _ANNOTATION_SAMPLE_SEED == 0


def test_sampling_preserves_partner_contiguous_ordering():
    """`_resolve_dataframes` orders rows so a partner's synapses are
    contiguous; the sample must not shuffle that."""
    df_in = _syn_df(60_000)
    out_in, _, _, _ = _cap_annotations(df_in, None)
    assert out_in["idx"].tolist() == sorted(out_in["idx"].tolist())


def test_single_direction_gets_the_whole_budget():
    df_in = _syn_df(_MAX_LINK_ANNOTATIONS + 5_000)
    out_in, out_out, total, truncated = _cap_annotations(df_in, None)

    assert truncated is True
    assert out_out is None
    assert len(out_in) == _MAX_LINK_ANNOTATIONS
    assert total == _MAX_LINK_ANNOTATIONS + 5_000
