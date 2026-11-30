import uuid

import pytest

from pulpcore.plugin.models import Content

from pulp_rpm.app.dependency_sources import RepositoryVersionSource, SourceMode
from pulp_rpm.tests.unit.utils.content_factory import RepoContentFactory


def _remove_from_a_new_version(repo, pk):
    with repo.get_repository().new_version() as version:
        version.remove_content(Content.objects.filter(pk=pk))
    return repo.get_repository().latest_version()


@pytest.mark.django_db
def test_provider_lookups_are_filtered_to_the_version():
    """Lookups run against the domain and discard rows outside the version."""
    with RepoContentFactory(repo_name=f"version-filter-{uuid.uuid4().hex}") as repo:
        keep_pk, removed_pk = repo.add_packages(["keep", "removed"])
    version = _remove_from_a_new_version(repo, removed_pk)

    source = RepositoryVersionSource(version, SourceMode.SELECTION, [keep_pk])
    assert set(source._lookup_packages().values_list("pk", flat=True)) >= {keep_pk, removed_pk}
    assert [unit.pk for unit in source.providers(["keep"])] == [keep_pk]
    assert source.providers(["removed"]) == []
    assert [unit.pk for unit in source.units_named(["keep", "removed"])] == [keep_pk]
