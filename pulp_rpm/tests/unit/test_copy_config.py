"""Unit tests for the copy config normalization used by dependency solving."""

import pytest

from pulp_rpm.app.tasks.copy import normalize_dependency_config


def _entry(source, dest, content=None, base=None):
    entry = {"source_repo_version": source, "dest_repo": dest}
    if content is not None:
        entry["content"] = content
    if base is not None:
        entry["dest_base_version"] = base
    return entry


def test_entries_differing_only_in_selection_merge_into_one():
    """A source copied twice into the same destination resolves once, over the union."""
    config = [_entry(1, 10, ["a", "b"]), _entry(2, 10, ["c"]), _entry(1, 10, ["b", "d"])]

    assert normalize_dependency_config(config) == [
        _entry(1, 10, ["a", "b", "d"]),
        _entry(2, 10, ["c"]),
    ]


def test_copy_all_dominates_a_selection():
    """An entry without a selection copies everything, so the merged entry cannot be narrowed."""
    config = [_entry(1, 10, ["a"]), _entry(1, 10)]

    assert normalize_dependency_config(config) == [
        {"source_repo_version": 1, "dest_repo": 10, "content": None}
    ]


def test_explicit_null_selection_dominates_a_selection():
    """A null selection is copy-all, like an omitted one."""
    config = [_entry(1, 10, ["a"]), {"source_repo_version": 1, "dest_repo": 10, "content": None}]

    assert normalize_dependency_config(config) == [
        {"source_repo_version": 1, "dest_repo": 10, "content": None}
    ]


def test_identical_entries_merge_without_duplicating_content():
    """Repeating an entry is harmless."""
    config = [_entry(1, 10, ["a", "b"]), _entry(1, 10, ["a", "b"])]

    assert normalize_dependency_config(config) == [_entry(1, 10, ["a", "b"])]


def test_empty_selection_contributes_nothing():
    """An empty selection copies no content, so it does not widen the merged entry."""
    config = [_entry(1, 10, []), _entry(1, 10, ["a"])]

    assert normalize_dependency_config(config) == [_entry(1, 10, ["a"])]


def test_entries_are_preserved_in_order():
    """Normalization keeps the first occurrence order of the merged entries."""
    config = [_entry(1, 10, ["a"]), _entry(2, 20, ["b"]), _entry(1, 10, ["c"])]

    assert normalize_dependency_config(config) == [
        _entry(1, 10, ["a", "c"]),
        _entry(2, 20, ["b"]),
    ]


def test_a_source_paired_with_two_destinations_is_rejected():
    """The resolver keys candidates by source, so one source cannot feed two destinations."""
    config = [_entry(1, 10, ["a"]), _entry(1, 20, ["b"])]

    with pytest.raises(ValueError, match="same dest_repo and dest_base_version"):
        normalize_dependency_config(config)


def test_a_source_paired_with_two_base_versions_is_rejected():
    """Two bases of one destination are two destinations for a single source."""
    config = [_entry(1, 10, ["a"], base=100), _entry(1, 10, ["b"], base=101)]

    with pytest.raises(ValueError, match="same dest_repo and dest_base_version"):
        normalize_dependency_config(config)


def test_entries_are_not_mutated():
    """The caller's config can be reused, e.g. for the differential check."""
    first = _entry(1, 10, ["a"])
    second = _entry(1, 10, ["b"])
    config = [first, second]

    normalize_dependency_config(config)

    assert config == [first, second]
    assert first["content"] == ["a"]
