"""Unit tests for child detection in the copy task."""

import uuid

import pytest
from django.db import connection

from pulp_rpm.app.models import RpmRepository
from pulp_rpm.app.tasks.copy import _hash_join_only, copy_content
from pulp_rpm.tests.unit.utils.content_factory import RepoContentFactory


@pytest.mark.django_db
def test_children_of_every_selected_advisory_are_copied():
    """Each advisory in the selection contributes its referenced packages."""
    with RepoContentFactory(repo_name="multi-advisory") as repo:
        package_pks = repo.add_packages(["first-package", "second-package"])
        first_advisory = repo.add_advisory("ADV-1", package_names=["first-package"])
        second_advisory = repo.add_advisory("ADV-2", package_names=["second-package"])
    source_version = repo.version

    dest_repo = RpmRepository.objects.create(name=str(uuid.uuid4()))
    copy_content(
        [
            {
                "source_repo_version": source_version.pk,
                "dest_repo": dest_repo.pk,
                "content": [first_advisory, second_advisory],
            }
        ],
        dependency_solving=False,
    )

    copied = set(dest_repo.latest_version().content.values_list("pk", flat=True))
    assert set(package_pks) | {first_advisory, second_advisory} <= copied


@pytest.mark.django_db
def test_hash_join_only_is_scoped_to_the_block():
    """Child detection disables nested loops only while its queries run."""
    with connection.cursor() as cursor:
        cursor.execute("SHOW enable_nestloop")
        before = cursor.fetchone()[0]

    with _hash_join_only():
        with connection.cursor() as cursor:
            cursor.execute("SHOW enable_nestloop")
            assert cursor.fetchone()[0] == "off"

    with connection.cursor() as cursor:
        cursor.execute("SHOW enable_nestloop")
        assert cursor.fetchone()[0] == before
