"""Unit tests for dependency solving in the copy task."""

import re
import uuid
from unittest import mock

import pytest
from django.test import override_settings

from pulp_rpm.app.depsolving import Solver
from pulp_rpm.app.models import RpmRepository
from pulp_rpm.app.tasks.copy import copy_content
from pulp_rpm.tests.unit.utils.content_factory import RepoContentFactory
from pulp_rpm.tests.unit.utils.query_recorder import QueryRecorder

# Queries pulpcore issues with one parameter per content unit; not our code to fix.
IGNORE_CALL_SITES = [
    re.compile(r"pulpcore/app/models/repository\.py:\d+ in __exit__"),
]


def _queries(recorder):
    return [
        query
        for query in recorder.queries
        if query.statement_type == "SELECT"
        and not any(
            pattern.search(site) for pattern in IGNORE_CALL_SITES for site in query.call_site
        )
    ]


def _copy_one_package_with_solving(package_count):
    with RepoContentFactory(repo_name=f"solve-scale-{uuid.uuid4()}") as repo:
        prefix = uuid.uuid4().hex
        package_pks = repo.add_packages([f"{prefix}-pkg-{i}" for i in range(package_count)])
    version = repo.version
    dest_repo = RpmRepository.objects.create(name=str(uuid.uuid4()))
    config = [
        {
            "source_repo_version": version.pk,
            "dest_repo": dest_repo.pk,
            "content": [package_pks[0]],
        }
    ]
    recorder = QueryRecorder()
    with recorder:
        copy_content(config, dependency_solving=True)
    return recorder


@pytest.mark.django_db
def test_copy_all_with_solving_skips_child_expansion():
    """Copy-all already contains every child, so child resolution must be skipped."""
    with RepoContentFactory(repo_name=f"copyall-{uuid.uuid4()}") as repo:
        prefix = uuid.uuid4().hex
        package_names = [f"{prefix}-pkg-{i}" for i in range(5)]
        package_pks = repo.add_packages(package_names)
        repo.add_advisory(f"{prefix}-adv", package_names=package_names)
    source_version = repo.version
    source_pks = set(source_version.content.values_list("pk", flat=True))

    dest_repo = RpmRepository.objects.create(name=str(uuid.uuid4()))
    config = [{"source_repo_version": source_version.pk, "dest_repo": dest_repo.pk}]

    with mock.patch(
        "pulp_rpm.app.tasks.copy.find_children_of_content",
        side_effect=AssertionError("copy-all must not resolve child content"),
    ):
        copy_content(config, dependency_solving=True)

    resolved = set(dest_repo.latest_version().content.values_list("pk", flat=True))
    assert resolved == source_pks
    assert set(package_pks) <= resolved


@pytest.mark.django_db
def test_solving_load_parameters_do_not_scale_with_repository_size():
    """Loading a repository version for the solver must not bind one parameter per unit."""
    SMALL_COUNT = 20
    LARGE_COUNT = 200
    THRESHOLD_FACTOR = 1.1

    small = _queries(_copy_one_package_with_solving(SMALL_COUNT))
    large = _queries(_copy_one_package_with_solving(LARGE_COUNT))

    assert len(small) == len(large), "the solving path issued a different number of queries"

    failures = []
    for small_query, large_query in zip(small, large):
        growth = large_query.num_params / max(small_query.num_params, 1)
        if growth >= THRESHOLD_FACTOR:
            failures.append(
                {
                    **large_query.summary,
                    "growth_rate": round(growth, 2),
                }
            )

    assert not failures, failures


@pytest.mark.django_db
def test_solver_debug_data_is_opt_in():
    """Debug dumps are written only when SOLVER_DEBUG_LOGS is enabled."""

    def copy_one(prefix):
        with RepoContentFactory(repo_name=f"debug-{prefix}") as repo:
            package_pks = repo.add_packages([f"{prefix}-pkg"])
        dest_repo = RpmRepository.objects.create(name=str(uuid.uuid4()))
        config = [
            {
                "source_repo_version": repo.version.pk,
                "dest_repo": dest_repo.pk,
                "content": [package_pks[0]],
            }
        ]
        copy_content(config, dependency_solving=True)

    with mock.patch("pulp_rpm.app.depsolving.write_solver_debug_data") as writer:
        copy_one(uuid.uuid4().hex)
    writer.assert_not_called()

    with override_settings(SOLVER_DEBUG_LOGS=True):
        with mock.patch("pulp_rpm.app.depsolving.write_solver_debug_data") as writer:
            copy_one(uuid.uuid4().hex)
    writer.assert_called_once()


def _copy_repo_with_solving(prefix, modules=()):
    with RepoContentFactory(repo_name=f"index-{prefix}") as repo:
        package_pks = repo.add_packages([f"{prefix}-pkg"])
        if modules:
            repo.add_modulemds(list(modules))
    dest_repo = RpmRepository.objects.create(name=str(uuid.uuid4()))
    config = [
        {
            "source_repo_version": repo.version.pk,
            "dest_repo": dest_repo.pk,
            "content": [package_pks[0]],
        }
    ]
    copy_content(config, dependency_solving=True)


@pytest.mark.django_db
def test_whatprovides_index_is_built_once_per_load_phase():
    """The pool index is built for module defaults and at finalize, not per unit."""
    with mock.patch.object(Solver, "_create_whatprovides", autospec=True) as build:
        _copy_repo_with_solving(uuid.uuid4().hex)
    assert build.call_count == 1

    with mock.patch.object(Solver, "_create_whatprovides", autospec=True) as build:
        _copy_repo_with_solving(uuid.uuid4().hex, modules=["mod-a"])
    assert build.call_count == 2


@pytest.mark.django_db
def test_repeated_repository_versions_load_once():
    """A version repeated across config entries must not be converted twice."""
    prefix = uuid.uuid4().hex
    with RepoContentFactory(repo_name=f"dedupe-{prefix}") as repo:
        package_pks = repo.add_packages([f"{prefix}-pkg"])
    dest_repo = RpmRepository.objects.create(name=str(uuid.uuid4()))
    entry = {
        "source_repo_version": repo.version.pk,
        "dest_repo": dest_repo.pk,
        "content": [package_pks[0]],
    }

    with mock.patch.object(
        Solver, "_add_unit_to_solver", autospec=True, wraps=Solver._add_unit_to_solver
    ) as add_unit:
        copy_content([entry, entry], dependency_solving=True)

    assert add_unit.call_count == 1
    resolved = set(dest_repo.latest_version().content.values_list("pk", flat=True))
    assert resolved == {package_pks[0]}
