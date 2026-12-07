from unittest import mock

import pytest

from pulp_rpm.app.depsolving import Solver
from pulp_rpm.app.tasks.copy import _content_to_copy
from pulp_rpm.tests.unit.utils.content_factory import RepoContentFactory


def test_copy_all_does_not_resolve_children():
    content_in_repo = object()

    with mock.patch("pulp_rpm.app.tasks.copy.find_children_of_content") as find_children:
        selected = _content_to_copy(content_in_repo, None, object())

    assert selected is content_in_repo
    find_children.assert_not_called()


@pytest.mark.django_db
def test_repeated_version_loads_once():
    with RepoContentFactory(repo_name="load-once-source") as repo:
        repo.add_packages(["a", "b"])
    solver = Solver()

    first = solver.load_source_repo(repo.version)
    loaded = len(solver.mapping.get_repo(first).solvables)
    second = solver.load_source_repo(repo.version)

    assert first == second
    assert len(solver.mapping.get_repo(second).solvables) == loaded
