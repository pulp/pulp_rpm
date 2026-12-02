"""Unit tests for dependency solving in the copy task."""

import re
import uuid
from unittest import mock

import pytest
from django.test import override_settings

from pulp_rpm.app.dependency_resolution import DependencyResolver
from pulp_rpm.app.dependency_sources import RepositoryVersionSource, SourceMode
from pulp_rpm.app.depsolving import (
    COMBINED_TARGET_REPO_NAME,
    ModuleUnit,
    PackageUnit,
    SolvPolicy,
    dependency_capabilities,
)
from pulp_rpm.app.models import RpmRepository
from pulp_rpm.app.tasks.copy import _resolve, copy_content
from pulp_rpm.tests.unit.utils.content_factory import RepoContentFactory
from pulp_rpm.tests.unit.utils.query_recorder import QueryRecorder

# Queries pulpcore issues with one parameter per content unit; not our code to fix.
IGNORE_CALL_SITES = [
    re.compile(r"pulpcore/app/models/repository\.py:\d+ in __exit__"),
]


def _queries(recorder):
    return recorder.get_queries(
        lambda query: (
            query.statement_type == "SELECT"
            and not any(
                pattern.search(site) for pattern in IGNORE_CALL_SITES for site in query.call_site
            )
        )
    )


def _new_dest_repo():
    return RpmRepository.objects.create(name=str(uuid.uuid4()))


def _unlimited_budget():
    """Let a closure-mechanism test run lazily on a fixture too small for the cost planner."""
    return mock.patch.object(DependencyResolver, "_full_load_units", return_value=None)


def _copy_one_package_with_solving(package_count):
    with RepoContentFactory(repo_name=f"solve-scale-{uuid.uuid4()}") as repo:
        prefix = uuid.uuid4().hex
        package_pks = repo.add_packages([f"{prefix}-pkg-{i}" for i in range(package_count)])
    version = repo.version
    dest_repo = _new_dest_repo()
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
        repo.add_packages(package_names)
        repo.add_advisory(f"{prefix}-adv", package_names=package_names)
    source_version = repo.version
    source_pks = set(source_version.content.values_list("pk", flat=True))

    dest_repo = _new_dest_repo()
    config = [{"source_repo_version": source_version.pk, "dest_repo": dest_repo.pk}]

    with mock.patch(
        "pulp_rpm.app.tasks.copy.find_children_of_content",
        side_effect=AssertionError("copy-all must not resolve child content"),
    ):
        copy_content(config, dependency_solving=True)

    resolved = set(dest_repo.latest_version().content.values_list("pk", flat=True))
    assert resolved == source_pks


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
        dest_repo = _new_dest_repo()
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


@pytest.mark.django_db
def test_whatprovides_index_is_built_once_per_load_phase():
    """The pool index is built for module defaults and at finalize, not per unit."""

    def copy_all(prefix, modules=()):
        with RepoContentFactory(repo_name=f"index-{prefix}") as repo:
            repo.add_packages([f"{prefix}-pkg"])
            if modules:
                repo.add_modulemds(list(modules))
        dest_repo = _new_dest_repo()
        copy_content(
            [{"source_repo_version": repo.version.pk, "dest_repo": dest_repo.pk}],
            dependency_solving=True,
        )

    with mock.patch.object(
        SolvPolicy, "create_whatprovides", autospec=True, wraps=SolvPolicy.create_whatprovides
    ) as build:
        copy_all(uuid.uuid4().hex)
    assert build.call_count == 1

    with mock.patch.object(
        SolvPolicy, "create_whatprovides", autospec=True, wraps=SolvPolicy.create_whatprovides
    ) as build:
        copy_all(uuid.uuid4().hex, modules=["mod-a"])
    assert build.call_count == 2


@pytest.mark.django_db
def test_repeated_repository_versions_load_once():
    """A version repeated across config entries must not be converted twice."""
    prefix = uuid.uuid4().hex
    with RepoContentFactory(repo_name=f"dedupe-{prefix}") as repo:
        package_pks = repo.add_packages([f"{prefix}-pkg"])
    dest_repo = _new_dest_repo()
    entry = {"source_repo_version": repo.version.pk, "dest_repo": dest_repo.pk}

    with mock.patch.object(SolvPolicy, "add", autospec=True, wraps=SolvPolicy.add) as add:
        copy_content([entry, entry], dependency_solving=True)

    assert add.call_count == 1
    resolved = set(dest_repo.latest_version().content.values_list("pk", flat=True))
    assert resolved == set(package_pks)


@pytest.mark.django_db
def test_selected_module_artifacts_reads_only_the_selected_modules():
    """The artifact lookup must select the chosen modules in SQL, not scan every module row."""
    prefix = uuid.uuid4().hex
    with RepoContentFactory(repo_name=f"module-artifacts-{prefix}") as repo:
        _, (selected_pk, _) = repo.add_modulemds(
            [f"{prefix}-selected", f"{prefix}-other"],
            metadata={
                f"{prefix}-selected": {"artifacts": [f"{prefix}-selected-1:1.0-1.noarch"]},
                f"{prefix}-other": {"artifacts": [f"{prefix}-other-1:1.0-1.noarch"]},
            },
        )
    source = RepositoryVersionSource(repo.version, SourceMode.SELECTION, [selected_pk])

    recorder = QueryRecorder()
    with recorder:
        artifacts = source.selected_module_artifacts()

    assert artifacts == {f"{prefix}-selected-1:1.0-1.noarch"}
    (module_query,) = recorder.get_queries(lambda query: "rpm_modulemd" in query.sql)
    # Three bind the version scope; the fourth is the selected module, so no other row is read.
    assert module_query.num_params == 4


@pytest.mark.django_db
def test_batched_provider_lookup_answers_a_capability_batch_with_one_query():
    """A source resolves a whole capability batch by name and provides in one query."""
    prefix = uuid.uuid4().hex
    named, provider = f"{prefix}-named", f"{prefix}-provider"
    cap = f"{prefix}-cap"
    metadata = {provider: {"provides": [[cap, "EQ", "0", "1.0", "1", False]]}}
    with RepoContentFactory(repo_name=f"batch-{prefix}") as repo:
        named_pk, provider_pk = repo.add_packages([named, provider], metadata=metadata)
    source = RepositoryVersionSource(repo.version, SourceMode.SELECTION, [named_pk])

    recorder = QueryRecorder()
    with recorder:
        units = source.providers([named, cap, f"{prefix}-missing"])

    assert {unit.pk for unit in units} == {named_pk, provider_pk}
    lookups = recorder.get_queries(lambda query: "?|" in query.sql)
    assert len(lookups) == 1


@pytest.mark.django_db
def test_batched_provider_lookup_discards_packages_outside_the_version():
    """The domain-wide batch still only exposes units the version holds."""
    prefix = uuid.uuid4().hex
    cap = f"{prefix}-cap"
    inside, outside = f"{prefix}-inside", f"{prefix}-outside"
    metadata = {
        name: {"provides": [[cap, "EQ", "0", "1.0", "1", False]]} for name in (inside, outside)
    }
    with RepoContentFactory(repo_name=f"batch-scope-a-{prefix}") as repo:
        inside_pk = repo.add_packages([inside], metadata=metadata)[0]
    with RepoContentFactory(repo_name=f"batch-scope-b-{prefix}") as other:
        other.add_packages([outside], metadata=metadata)
    source = RepositoryVersionSource(repo.version, SourceMode.SELECTION, [inside_pk])

    assert {unit.pk for unit in source.providers([cap])} == {inside_pk}


@pytest.mark.django_db
def test_batched_path_provider_uses_the_provides_arm():
    """A path capability provided by a package is found through the batched provides lookup."""
    prefix = uuid.uuid4().hex
    provider = f"{prefix}-provider"
    path = f"/usr/bin/{prefix}-tool"
    metadata = {provider: {"provides": [[path, "EQ", "", "", "", False]]}}
    with RepoContentFactory(repo_name=f"batch-path-{prefix}") as repo:
        (provider_pk,) = repo.add_packages([provider], metadata=metadata)
    source = RepositoryVersionSource(repo.version, SourceMode.SELECTION, [provider_pk])

    assert {unit.pk for unit in source.providers([path])} == {provider_pk}


@pytest.mark.django_db
def test_path_providers_share_one_file_scan():
    """Every path capability of a lookup is answered by the same file scan."""
    prefix = uuid.uuid4().hex
    first, second = f"{prefix}-first", f"{prefix}-second"
    path_a, path_b = f"/usr/bin/{prefix}-a", f"/usr/bin/{prefix}-b"
    metadata = {
        first: {"files": [[None, "/usr/bin/", f"{prefix}-a"]]},
        second: {"files": [[None, "/usr/bin/", f"{prefix}-b"]]},
    }
    with RepoContentFactory(repo_name=f"batch-files-{prefix}") as repo:
        first_pk, second_pk = repo.add_packages([first, second], metadata=metadata)
    source = RepositoryVersionSource(repo.version, SourceMode.SELECTION, [first_pk])

    recorder = QueryRecorder()
    with recorder:
        units = source.providers([path_a, path_b])

    assert {unit.pk for unit in units} == {first_pk, second_pk}
    scans = recorder.get_queries(lambda query: "jsonb_array_elements" in query.sql)
    assert len(scans) == 1


@pytest.mark.django_db
def test_lazy_loading_fetches_dependencies_on_demand():
    """A selective copy loads only the selection and adds missing providers on demand."""
    prefix = uuid.uuid4().hex
    dep_name = f"{prefix}-dep"
    root_name = f"{prefix}-root"
    metadata = {
        root_name: {"requires": [[dep_name, "", "", "", "", False]]},
        dep_name: {"provides": [[dep_name, "EQ", "0", "1.0", "1", False]]},
    }
    with RepoContentFactory(repo_name=f"lazy-{prefix}") as repo:
        root_pk, dep_pk = repo.add_packages([root_name, dep_name], metadata=metadata)
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    dest_repo = _new_dest_repo()
    config = [
        {
            "source_repo_version": repo.version.pk,
            "dest_repo": dest_repo.pk,
            "content": [root_pk],
        }
    ]

    with mock.patch.object(
        RepositoryVersionSource,
        "providers",
        autospec=True,
        wraps=RepositoryVersionSource.providers,
    ) as providers:
        copy_content(config, dependency_solving=True)

    assert providers.called
    resolved = set(dest_repo.latest_version().content.values_list("pk", flat=True))
    assert {root_pk, dep_pk} <= resolved


@pytest.mark.django_db
def test_lazy_loading_finds_file_providers():
    """Lazy provider lookup must match file paths owned by packages."""
    prefix = uuid.uuid4().hex
    dep_name = f"{prefix}-dep"
    root_name = f"{prefix}-root"
    tool_name = f"{prefix}-tool"
    metadata = {
        root_name: {"requires": [[f"/usr/bin/{tool_name}", "", "", "", "", False]]},
        dep_name: {"files": [[None, "/usr/bin/", tool_name]]},
    }
    with RepoContentFactory(repo_name=f"lazy-file-{prefix}") as repo:
        root_pk, dep_pk = repo.add_packages([root_name, dep_name], metadata=metadata)
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    dest_repo = _new_dest_repo()
    config = [
        {
            "source_repo_version": repo.version.pk,
            "dest_repo": dest_repo.pk,
            "content": [root_pk],
        }
    ]

    copy_content(config, dependency_solving=True)

    resolved = set(dest_repo.latest_version().content.values_list("pk", flat=True))
    assert {root_pk, dep_pk} <= resolved


@pytest.mark.django_db
def test_lazy_matches_full_for_multilib_selections():
    """A non-native selection pulls the same native counterparts as a full solve."""
    prefix = uuid.uuid4().hex
    root_name = f"{prefix}-root"
    lib_name = f"{prefix}-lib"
    root_metadata = {
        root_name: {
            "arch": "i686",
            "requires": [[f"{lib_name}(x86-32)", "", "", "", "", False]],
        }
    }
    lib32 = {
        lib_name: {
            "arch": "i686",
            "pkgId": f"{prefix}-lib32",
            "provides": [
                [lib_name, "EQ", "0", "1.0", "1", False],
                [f"{lib_name}(x86-32)", "EQ", "0", "1.0", "1", False],
            ],
        }
    }
    lib64 = {
        lib_name: {
            "arch": "x86_64",
            "pkgId": f"{prefix}-lib64",
            "provides": [[lib_name, "EQ", "0", "1.0", "1", False]],
        }
    }
    with RepoContentFactory(repo_name=f"lazy-arch-{prefix}") as repo:
        root_pk = repo.add_packages([root_name], metadata=root_metadata)[0]
        repo.add_packages([lib_name], metadata=lib32)
        repo.add_packages([lib_name], metadata=lib64)
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    source_version = repo.version
    full_dest = _new_dest_repo()
    lazy_dest = _new_dest_repo()

    full_units = _resolved_source_units(
        _selection_config(source_version, root_pk, full_dest, full_dest.latest_version()),
        lazy=False,
    )
    with (
        # This fixture is too small for the cost planner to prefer lazy; the test covers the
        # closure mechanism, so give the attempt an unlimited budget.
        mock.patch.object(DependencyResolver, "_full_load_units", return_value=None),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        lazy_units = _resolved_source_units(
            _selection_config(source_version, root_pk, lazy_dest, lazy_dest.latest_version())
        )

    assert resolve.call_count == 1
    assert lazy_units == full_units
    assert (_source_name(source_version), str(root_pk)) in lazy_units


@pytest.mark.django_db
def test_lazy_fetches_all_providers_for_required_capabilities():
    """The closure must include providers the solver might prefer once their deps are present."""
    prefix = uuid.uuid4().hex
    cap_a, cap_b, cap_d, cap_x = (f"{prefix}-{name}" for name in ("capA", "capB", "capD", "capX"))
    root_name = f"{prefix}-root"
    preferred_name = f"{prefix}-aaa"
    fallback_name = f"{prefix}-zzz"
    other_b_name = f"{prefix}-bbb"
    other_a_name = f"{prefix}-ccc"
    d_name = f"{prefix}-ddd"
    metadata = {
        root_name: {"requires": [[cap_x, "", "", "", "", False], [cap_b, "", "", "", "", False]]},
        preferred_name: {
            "provides": [[cap_x, "EQ", "0", "1.0", "1", False]],
            "requires": [[cap_a, "", "", "", "", False], [cap_d, "", "", "", "", False]],
        },
        fallback_name: {
            "provides": [
                [cap_x, "EQ", "0", "1.0", "1", False],
                [cap_a, "EQ", "0", "1.0", "1", False],
                [cap_b, "EQ", "0", "1.0", "1", False],
            ]
        },
        other_b_name: {"provides": [[cap_b, "EQ", "0", "1.0", "1", False]]},
        other_a_name: {"provides": [[cap_a, "EQ", "0", "1.0", "1", False]]},
        d_name: {"provides": [[cap_d, "EQ", "0", "1.0", "1", False]]},
    }
    with RepoContentFactory(repo_name=f"closure-{prefix}") as repo:
        root_pk, preferred_pk, _, other_b_pk, other_a_pk, d_pk = repo.add_packages(
            [root_name, preferred_name, fallback_name, other_b_name, other_a_name, d_name],
            metadata=metadata,
        )
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    full_dest = _new_dest_repo()
    lazy_dest = _new_dest_repo()

    with override_settings(SOLVER_LAZY_LOADING=False):
        copy_content(
            [
                {
                    "source_repo_version": repo.version.pk,
                    "dest_repo": full_dest.pk,
                    "content": [root_pk],
                }
            ],
            dependency_solving=True,
        )
    with (
        _unlimited_budget(),
        mock.patch.object(
            RepositoryVersionSource,
            "providers",
            autospec=True,
            wraps=RepositoryVersionSource.providers,
        ) as providers,
    ):
        copy_content(
            [
                {
                    "source_repo_version": repo.version.pk,
                    "dest_repo": lazy_dest.pk,
                    "content": [root_pk],
                }
            ],
            dependency_solving=True,
        )

    full_pks = set(full_dest.latest_version().content.values_list("pk", flat=True))
    lazy_pks = set(lazy_dest.latest_version().content.values_list("pk", flat=True))
    assert lazy_pks == full_pks
    assert {root_pk, preferred_pk, other_b_pk, other_a_pk, d_pk} <= lazy_pks
    assert any(
        call.args[0].mode is SourceMode.SELECTION and cap_a in call.args[1]
        for call in providers.call_args_list
    )


def _installed_destination(names, metadata=None):
    """A destination repository holding these packages as its base version."""
    factory = RepoContentFactory(repo_name=f"base-{uuid.uuid4().hex}")
    with factory as repo:
        repo.add_packages(names, metadata=metadata)
    return repo.get_repository(), repo.version


def _resolved_source_units(config, lazy=True, upgrade=False):
    resolved, _, _, _ = _resolve(config, lazy=lazy, dependency_upgrade=upgrade)
    return {
        (repo_name, str(pk))
        for repo_name, pks in resolved.items()
        if repo_name != COMBINED_TARGET_REPO_NAME
        for pk in pks
    }


def _source_name(source_version):
    return RepositoryVersionSource(source_version, SourceMode.FULL).name


def _selection_config(source_version, root_pk, dest_repo, dest_base):
    return [
        {
            "source_repo_version": source_version.pk,
            "dest_repo": dest_repo.pk,
            "dest_base_version": dest_base.pk,
            "content": [root_pk],
        }
    ]


@pytest.mark.django_db
def test_lazy_prefers_installed_provider_for_a_missing_capability():
    """A capability already installed in the destination must come from there, not the source."""
    prefix = uuid.uuid4().hex
    cap = f"{prefix}-cap"
    root_name = f"{prefix}-root"
    source_alt = f"{prefix}-source-alt"
    installed_name = f"{prefix}-installed"
    metadata = {
        root_name: {"requires": [[cap, "", "", "", "", False]]},
        source_alt: {"provides": [[cap, "EQ", "0", "1.0", "1", False]]},
        installed_name: {"provides": [[cap, "EQ", "0", "1.0", "1", False]]},
    }
    with RepoContentFactory(repo_name=f"installed-provider-{prefix}") as repo:
        root_pk, _ = repo.add_packages([root_name, source_alt], metadata=metadata)
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    source_version = repo.version
    dest_repo, dest_base = _installed_destination([installed_name], metadata=metadata)

    with mock.patch.object(
        DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
    ) as resolve:
        units = _resolved_source_units(
            _selection_config(source_version, root_pk, dest_repo, dest_base)
        )

    assert resolve.call_count == 1
    assert units == {(_source_name(source_version), str(root_pk))}


@pytest.mark.django_db
def test_lazy_follows_requires_of_installed_providers():
    """An installed provider is only a valid counterpart if its own requirements are present."""
    prefix = uuid.uuid4().hex
    cap = f"{prefix}-cap"
    dep = f"{prefix}-dep"
    root_name = f"{prefix}-root"
    source_alt = f"{prefix}-source-alt"
    installed_name = f"{prefix}-installed"
    metadata = {
        root_name: {"requires": [[cap, "", "", "", "", False]]},
        source_alt: {"provides": [[cap, "EQ", "0", "1.0", "1", False]]},
        installed_name: {
            "provides": [[cap, "EQ", "0", "1.0", "1", False]],
            "requires": [[dep, "", "", "", "", False]],
        },
        dep: {"provides": [[dep, "EQ", "0", "1.0", "1", False]]},
    }
    with RepoContentFactory(repo_name=f"installed-requires-{prefix}") as repo:
        root_pk = repo.add_packages([root_name, source_alt], metadata=metadata)[0]
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    source_version = repo.version
    dest_repo, dest_base = _installed_destination([installed_name, dep], metadata=metadata)

    with mock.patch.object(
        DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
    ) as resolve:
        units = _resolved_source_units(
            _selection_config(source_version, root_pk, dest_repo, dest_base)
        )

    assert resolve.call_count == 1
    assert units == {(_source_name(source_version), str(root_pk))}


def test_units_with_rich_dependencies_are_accepted_lazily():
    """Rich dependency operands are enumerated by the closure, not rejected."""
    unit = PackageUnit(
        uuid.uuid4(),
        "rich",
        "0",
        "1.0",
        "1",
        "noarch",
        requires=(("(a and b)", "", "", "", "", False),),
    )

    class InstalledSource:
        mode = SourceMode.INSTALLED

    resolver = DependencyResolver([], [InstalledSource()])

    assert resolver._add_unit(unit, COMBINED_TARGET_REPO_NAME) is True


@pytest.mark.parametrize("focus_installed, arch", [(True, "i686"), (False, "x86_64")])
def test_name_groups_load_the_other_arches(focus_installed, arch):
    """libsolv's multilib and update rules are name-scoped; migration needs the whole group."""
    prefix = uuid.uuid4().hex
    name = f"{prefix}-lib"
    selected = PackageUnit(
        uuid.uuid4(), name, "0", "1.0", "1", arch, provides=((name, "EQ", "0", "1.0", "1", False),)
    )
    native = PackageUnit(
        uuid.uuid4(),
        name,
        "0",
        "1.0",
        "1",
        "x86_64",
        provides=((name, "EQ", "0", "1.0", "1", False),),
    )

    class Candidate:
        mode = SourceMode.SELECTION

        def units_named(self, names):
            return [selected, native] if name in names else []

    resolver = DependencyResolver([("repo", Candidate())], [], focus_installed=focus_installed)
    assert resolver._add_unit(selected, "repo") is True

    assert resolver._expand_name_groups() is True
    assert resolver.policy.mapping.get_solvable(native.pk, "repo") is not None


def test_installed_providers_queue_their_requires():
    """The installed closure must follow an installed provider's own requirements."""

    def dependency(name):
        return (name, "EQ", "0", "1.0", "1", False)

    installed = PackageUnit(
        uuid.uuid4(),
        "installed",
        "0",
        "1.0",
        "1",
        "noarch",
        provides=(dependency("cap"),),
        requires=(("dep", "", "", "", "", False),),
    )
    target = PackageUnit(
        uuid.uuid4(),
        "dep",
        "0",
        "1.0",
        "1",
        "noarch",
        provides=(dependency("dep"),),
    )

    class InstalledSource:
        mode = SourceMode.INSTALLED

        def providers(self, capabilities, with_files=False):
            return [
                unit
                for unit in (installed, target)
                if any(provide[0] in capabilities for provide in unit.provides)
            ]

    resolver = DependencyResolver([], [InstalledSource()])
    resolver._needed.append("cap")

    resolver._prefetch_installed()

    leaves = {
        leaf for capability in resolver._needed for leaf in dependency_capabilities(capability)
    }
    assert "dep" in leaves


@pytest.mark.django_db
def test_lazy_matches_full_for_non_native_dependency_providers():
    """Only explicitly selected non-native units need the multilib fallback."""
    # s390x is non-native on every builder arch; i686 is installable on x86_64.
    prefix = uuid.uuid4().hex
    root_name = f"{prefix}-root"
    provider_name = f"{prefix}-provider"
    metadata = {
        root_name: {"requires": [[f"{provider_name}(s390x)", "", "", "", "", False]]},
        provider_name: {
            "arch": "s390x",
            "provides": [[f"{provider_name}(s390x)", "EQ", "0", "1.0", "1", False]],
        },
    }
    with RepoContentFactory(repo_name=f"lazy-native-{prefix}") as repo:
        root_pk = repo.add_packages([root_name, provider_name], metadata=metadata)[0]
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    source_version = repo.version
    full_dest = _new_dest_repo()
    lazy_dest = _new_dest_repo()

    full_units = _resolved_source_units(
        _selection_config(source_version, root_pk, full_dest, full_dest.latest_version()),
        lazy=False,
    )
    with (
        _unlimited_budget(),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        lazy_units = _resolved_source_units(
            _selection_config(source_version, root_pk, lazy_dest, lazy_dest.latest_version())
        )

    assert resolve.call_count == 1
    assert lazy_units == full_units == {(_source_name(source_version), str(root_pk))}


@pytest.mark.django_db
def test_lazy_fetches_every_operand_of_a_rich_dependency():
    """A provider's rich requirement brings all of its operands into the closure."""
    prefix = uuid.uuid4().hex
    cap = f"{prefix}-cap"
    root_name = f"{prefix}-root"
    provider_name = f"{prefix}-provider"
    a_name, b_name = f"{prefix}-a", f"{prefix}-b"
    metadata = {
        root_name: {"requires": [[cap, "", "", "", "", False]]},
        provider_name: {
            "provides": [[cap, "EQ", "0", "1.0", "1", False]],
            "requires": [[f"({a_name} and {b_name})", "", "", "", "", False]],
        },
        a_name: {"provides": [[a_name, "EQ", "0", "1.0", "1", False]]},
        b_name: {"provides": [[b_name, "EQ", "0", "1.0", "1", False]]},
    }
    with RepoContentFactory(repo_name=f"lazy-rich-{prefix}") as repo:
        root_pk, provider_pk, a_pk, b_pk = repo.add_packages(
            [root_name, provider_name, a_name, b_name], metadata=metadata
        )
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    source_version = repo.version
    full_dest = _new_dest_repo()
    lazy_dest = _new_dest_repo()

    full_units = _resolved_source_units(
        _selection_config(source_version, root_pk, full_dest, full_dest.latest_version()),
        lazy=False,
    )
    with (
        _unlimited_budget(),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        lazy_units = _resolved_source_units(
            _selection_config(source_version, root_pk, lazy_dest, lazy_dest.latest_version())
        )

    assert resolve.call_count == 1
    assert lazy_units == full_units
    expected = {
        (_source_name(source_version), str(pk)) for pk in (root_pk, provider_pk, a_pk, b_pk)
    }
    assert expected <= lazy_units


@pytest.mark.django_db
def test_lazy_retries_with_installed_filelists():
    """A path owned by a name-loaded installed provider retries lazily with filelists."""
    prefix = uuid.uuid4().hex
    cap = f"{prefix}-cap"
    tool = f"{prefix}-tool"
    root_name = f"{prefix}-root"
    provider_name = f"{prefix}-provider"
    metadata = {
        root_name: {
            "requires": [
                [cap, "", "", "", "", False],
                [f"/usr/bin/{tool}", "", "", "", "", False],
            ]
        },
        provider_name: {
            "provides": [[cap, "EQ", "0", "1.0", "1", False]],
            "files": [[None, "/usr/bin/", tool]],
        },
    }
    with RepoContentFactory(repo_name=f"lazy-installed-files-{prefix}") as repo:
        root_pk = repo.add_packages([root_name], metadata=metadata)[0]
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    source_version = repo.version
    full_metadata = {provider_name: {**metadata[provider_name], "pkgId": f"{prefix}-provider-full"}}
    lazy_metadata = {provider_name: {**metadata[provider_name], "pkgId": f"{prefix}-provider-lazy"}}
    full_dest, full_base = _installed_destination([provider_name], metadata=full_metadata)
    lazy_dest, lazy_base = _installed_destination([provider_name], metadata=lazy_metadata)

    full_units = _resolved_source_units(
        _selection_config(source_version, root_pk, full_dest, full_base), lazy=False
    )
    with (
        # The retry is what this test covers; keep the planner from vetoing the small fixture.
        mock.patch.object(DependencyResolver, "_full_load_units", return_value=None),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
        mock.patch.object(
            DependencyResolver,
            "_resolve_lazily",
            autospec=True,
            wraps=DependencyResolver._resolve_lazily,
        ) as lazy_runs,
    ):
        lazy_units = _resolved_source_units(
            _selection_config(source_version, root_pk, lazy_dest, lazy_base)
        )

    assert resolve.call_count == 2
    assert lazy_runs.call_count == 2
    assert lazy_units == full_units == {(_source_name(source_version), str(root_pk))}


@pytest.mark.django_db
def test_lazy_filelist_retry_falls_back_for_a_large_installed_closure():
    """Retrying reloads every installed provider with filelists; past a budget the full load runs."""
    prefix = uuid.uuid4().hex
    cap = f"{prefix}-cap"
    tool = f"{prefix}-tool"
    root_name = f"{prefix}-root"
    provider_name = f"{prefix}-provider"
    metadata = {
        root_name: {
            "requires": [
                [cap, "", "", "", "", False],
                [f"/usr/bin/{tool}", "", "", "", "", False],
            ]
        },
        provider_name: {
            "provides": [[cap, "EQ", "0", "1.0", "1", False]],
            "files": [[None, "/usr/bin/", tool]],
        },
    }
    with RepoContentFactory(repo_name=f"lazy-filelist-budget-{prefix}") as repo:
        root_pk = repo.add_packages([root_name], metadata=metadata)[0]
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    dest_repo, dest_base = _installed_destination([provider_name], metadata=metadata)

    with (
        mock.patch.object(DependencyResolver, "_full_load_units", return_value=None),
        mock.patch.object(DependencyResolver, "MAX_FILELIST_RETRY_UNITS", 0),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
        mock.patch.object(
            DependencyResolver,
            "_resolve_lazily",
            autospec=True,
            wraps=DependencyResolver._resolve_lazily,
        ) as lazy_runs,
    ):
        units = _resolved_source_units(
            _selection_config(repo.version, root_pk, dest_repo, dest_base)
        )

    assert resolve.call_count == 2
    assert lazy_runs.call_count == 1
    assert units == {(_source_name(repo.version), str(root_pk))}


@pytest.mark.django_db
def test_lazy_installed_budget_falls_back_to_full():
    """A destination closure that grows too large is abandoned in favour of a full load."""
    prefix = uuid.uuid4().hex
    caps = [f"{prefix}-cap{i}" for i in range(2)]
    root_name = f"{prefix}-root"
    metadata = {root_name: {"requires": [[cap, "", "", "", "", False] for cap in caps]}}
    for cap in caps:
        metadata[cap] = {"provides": [[cap, "EQ", "0", "1.0", "1", False]]}
    with RepoContentFactory(repo_name=f"lazy-installed-budget-{prefix}") as repo:
        root_pk = repo.add_packages([root_name], metadata=metadata)[0]
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    dest_repo, dest_base = _installed_destination(caps, metadata=metadata)

    with (
        mock.patch.object(DependencyResolver, "_full_load_units", return_value=None),
        mock.patch.object(DependencyResolver, "MAX_LAZY_INSTALLED_CAPABILITIES", 1),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        copy_content(
            _selection_config(repo.version, root_pk, dest_repo, dest_base),
            dependency_solving=True,
        )

    assert resolve.call_count == 2
    resolved = set(dest_repo.latest_version().content.values_list("pk", flat=True))
    assert root_pk in resolved


@pytest.mark.django_db
@pytest.mark.parametrize(
    "attribute, limit",
    [("MAX_LAZY_EXPANDED_CAPABILITIES", 1), ("MAX_LAZY_EXPANDED_UNITS", 1)],
)
def test_lazy_expansion_budget_falls_back_to_full(attribute, limit):
    """An oversized closure is abandoned in favour of a full load instead of growing without end."""
    prefix = uuid.uuid4().hex
    chain = [f"{prefix}-d{i}" for i in range(3)]
    root_name = f"{prefix}-root"
    metadata = {root_name: {"requires": [[chain[0], "", "", "", "", False]]}}
    for current, following in zip(chain, chain[1:]):
        metadata[current] = {"requires": [[following, "", "", "", "", False]]}
    with RepoContentFactory(repo_name=f"budget-{prefix}") as repo:
        root_pk = repo.add_packages([root_name], metadata=metadata)[0]
        repo.add_packages(chain, metadata=metadata)
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    dest_repo = _new_dest_repo()

    with (
        mock.patch.object(DependencyResolver, "_full_load_units", return_value=None),
        mock.patch.object(DependencyResolver, attribute, limit),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        copy_content(
            [
                {
                    "source_repo_version": repo.version.pk,
                    "dest_repo": dest_repo.pk,
                    "content": [root_pk],
                }
            ],
            dependency_solving=True,
        )

    assert resolve.call_count == 2
    resolved = set(dest_repo.latest_version().content.values_list("pk", flat=True))
    assert root_pk in resolved
    assert len(resolved) >= len(chain) + 1


@pytest.mark.django_db
def test_rich_dependency_with_absent_operands_matches_full():
    """An unsatisfiable rich dependency leaves the same result as a full solve."""
    prefix = uuid.uuid4().hex
    root_name = f"{prefix}-root"
    metadata = {root_name: {"requires": [[f"({prefix}-a and {prefix}-b)", "", "", "", "", False]]}}
    with RepoContentFactory(repo_name=f"absent-rich-{prefix}") as repo:
        root_pk = repo.add_packages([root_name], metadata=metadata)[0]
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    source_version = repo.version
    full_dest = _new_dest_repo()
    lazy_dest = _new_dest_repo()

    full_units = _resolved_source_units(
        _selection_config(source_version, root_pk, full_dest, full_dest.latest_version()),
        lazy=False,
    )
    with (
        _unlimited_budget(),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        lazy_units = _resolved_source_units(
            _selection_config(source_version, root_pk, lazy_dest, lazy_dest.latest_version())
        )

    assert resolve.call_count == 1
    assert lazy_units == full_units == {(_source_name(source_version), str(root_pk))}


@pytest.mark.django_db
def test_lazy_resolution_is_checked_against_the_full_one():
    """With the differential check enabled, a lazy copy also resolves fully and compares."""
    prefix = uuid.uuid4().hex
    dep_name = f"{prefix}-dep"
    root_name = f"{prefix}-root"
    metadata = {
        root_name: {"requires": [[dep_name, "", "", "", "", False]]},
        dep_name: {"provides": [[dep_name, "EQ", "0", "1.0", "1", False]]},
    }
    with RepoContentFactory(repo_name=f"check-{prefix}") as repo:
        root_pk, dep_pk = repo.add_packages([root_name, dep_name], metadata=metadata)
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    dest_repo = _new_dest_repo()
    config = [
        {
            "source_repo_version": repo.version.pk,
            "dest_repo": dest_repo.pk,
            "content": [root_pk],
        }
    ]

    with override_settings(SOLVER_DIFFERENTIAL_CHECK=True):
        with mock.patch("pulp_rpm.app.tasks.copy._resolve", wraps=_resolve) as resolve:
            copy_content(config, dependency_solving=True)

    assert resolve.call_count == 2
    resolved = set(dest_repo.latest_version().content.values_list("pk", flat=True))
    assert {root_pk, dep_pk} <= resolved


@pytest.mark.django_db
def test_differential_check_fails_on_divergence():
    """A lazy resolution that differs from the full one must fail the task."""
    lazy_result = {"source": {uuid.uuid4()}}
    full_result = {"source": {uuid.uuid4()}}

    with override_settings(SOLVER_DIFFERENTIAL_CHECK=True):
        with mock.patch(
            "pulp_rpm.app.tasks.copy._resolve",
            side_effect=[
                (lazy_result, {}, {}, {}),
                (full_result, {}, {}, {}),
            ],
        ):
            with pytest.raises(RuntimeError, match="diverged"):
                copy_content([], dependency_solving=True)


@pytest.mark.django_db
def test_module_defaults_link_to_their_module():
    """A defaults row names its module and provides the module-default capability."""
    policy = SolvPolicy()
    module = ModuleUnit(
        uuid.uuid4(),
        "modulemd",
        {
            "pk": uuid.uuid4(),
            "name": "mod",
            "stream": "s1",
            "version": "1",
            "context": "c1",
            "arch": "noarch",
            "dependencies": [],
            "artifacts": [],
        },
    )
    policy.add(module, "repo")
    policy.create_whatprovides()
    policy.add(
        ModuleUnit(
            uuid.uuid4(),
            "defaults",
            {"pk": uuid.uuid4(), "module": "mod", "stream": "s1"},
        ),
        "repo",
    )
    policy.create_whatprovides()

    pool = policy._pool
    defaults = pool.whatprovides(pool.Dep("module-default:mod"))
    assert [solvable.name for solvable in defaults] == ["module-default:mod"]
    modules_with_default = pool.whatprovides(pool.Dep("module-default()"))
    assert [solvable.name for solvable in modules_with_default] == ["module:mod:s1:1:c1"]


@pytest.mark.django_db
def test_lazy_module_selection_installs_its_artifacts():
    """Selecting module metadata copies the linked artifact packages lazily."""
    prefix = uuid.uuid4().hex
    module_name = f"{prefix}-mod"
    package_name = f"{prefix}-pkg"
    artifact = f"{package_name}-1.0-1.noarch"
    with RepoContentFactory(repo_name=f"lazy-module-{prefix}") as repo:
        package_pk = repo.add_packages([package_name])[0]
        _, module_pks = repo.add_modulemds(
            [module_name], metadata={module_name: {"artifacts": [artifact]}}
        )
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    source_version = repo.version
    full_dest = _new_dest_repo()
    lazy_dest = _new_dest_repo()
    module_pk = module_pks[0]

    full_units = _resolved_source_units(
        _selection_config(source_version, module_pk, full_dest, full_dest.latest_version()),
        lazy=False,
    )
    with mock.patch.object(
        DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
    ) as resolve:
        lazy_units = _resolved_source_units(
            _selection_config(source_version, module_pk, lazy_dest, lazy_dest.latest_version())
        )

    assert resolve.call_count == 1
    assert lazy_units == full_units
    expected = {(_source_name(source_version), str(pk)) for pk in (module_pk, package_pk)}
    assert expected <= lazy_units


@pytest.mark.django_db
def test_lazy_module_dependency_installs_the_other_module():
    """A module stream dependency is installed in both solve modes."""
    prefix = uuid.uuid4().hex
    module_a = f"{prefix}-a"
    module_b = f"{prefix}-b"
    dependencies = [{"requires": {module_b: ["stream0"]}}]
    with RepoContentFactory(repo_name=f"lazy-module-deps-{prefix}") as repo:
        _, module_pks = repo.add_modulemds(
            [module_a, module_b],
            metadata={module_a: {"dependencies": dependencies}},
        )
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    source_version = repo.version
    full_dest = _new_dest_repo()
    lazy_dest = _new_dest_repo()
    module_a_pk, module_b_pk = module_pks

    full_units = _resolved_source_units(
        _selection_config(source_version, module_a_pk, full_dest, full_dest.latest_version()),
        lazy=False,
    )
    with mock.patch.object(
        DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
    ) as resolve:
        lazy_units = _resolved_source_units(
            _selection_config(source_version, module_a_pk, lazy_dest, lazy_dest.latest_version())
        )

    assert resolve.call_count == 1
    assert lazy_units == full_units
    expected = {(_source_name(source_version), str(pk)) for pk in (module_a_pk, module_b_pk)}
    assert expected <= lazy_units


@pytest.mark.django_db
def test_lazy_upgrade_matches_full():
    """An upgrade copy resolves the newer dependency lazily as a full solve does."""
    prefix = uuid.uuid4().hex
    root_name = f"{prefix}-root"
    dep_name = f"{prefix}-dep"
    metadata = {
        root_name: {"requires": [[dep_name, "", "", "", "", False]]},
        dep_name: {
            "version": "2.0",
            "pkgId": f"{prefix}-dep2",
            "provides": [[dep_name, "EQ", "0", "2.0", "1", False]],
        },
    }
    with RepoContentFactory(repo_name=f"lazy-upgrade-{prefix}") as repo:
        root_pk, dep_pk = repo.add_packages([root_name, dep_name], metadata=metadata)
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    source_version = repo.version
    dest_repo, dest_base = _installed_destination(
        [dep_name],
        metadata={
            dep_name: {
                "version": "1.0",
                "pkgId": f"{prefix}-dep1",
                "provides": [[dep_name, "EQ", "0", "1.0", "1", False]],
            }
        },
    )
    config = _selection_config(source_version, root_pk, dest_repo, dest_base)

    full_units = _resolved_source_units(config, lazy=False, upgrade=True)
    with (
        _unlimited_budget(),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        lazy_units = _resolved_source_units(config, lazy=True, upgrade=True)

    assert resolve.call_count == 1
    assert lazy_units == full_units
    expected = {(_source_name(source_version), str(pk)) for pk in (root_pk, dep_pk)}
    assert expected <= lazy_units


@pytest.mark.django_db
def test_cost_budget_falls_back_when_lazy_cannot_beat_the_full_load():
    """A lazy attempt that is projected to cost more than the full load is abandoned."""
    prefix = uuid.uuid4().hex
    root_name = f"{prefix}-root"
    dep_name = f"{prefix}-dep"
    metadata = {
        root_name: {"requires": [[dep_name, "", "", "", "", False]]},
        dep_name: {"provides": [[dep_name, "EQ", "0", "1.0", "1", False]]},
    }
    with RepoContentFactory(repo_name=f"cost-budget-{prefix}") as repo:
        root_pk = repo.add_packages([root_name], metadata=metadata)[0]
        repo.add_packages([dep_name], metadata=metadata)
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(20)])
    dest_repo = _new_dest_repo()

    with (
        mock.patch.object(DependencyResolver, "_full_load_units", return_value=1),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        copy_content(
            _selection_config(repo.version, root_pk, dest_repo, dest_repo.latest_version()),
            dependency_solving=True,
        )

    assert resolve.call_count == 2
    resolved = set(dest_repo.latest_version().content.values_list("pk", flat=True))
    assert root_pk in resolved


@pytest.mark.django_db
def test_cost_budget_keeps_a_cheap_lazy_closure():
    """A closure far smaller than the full load resolves lazily without falling back."""
    prefix = uuid.uuid4().hex
    root_name = f"{prefix}-root"
    dep_name = f"{prefix}-dep"
    metadata = {
        root_name: {"requires": [[dep_name, "", "", "", "", False]]},
        dep_name: {"provides": [[dep_name, "EQ", "0", "1.0", "1", False]]},
    }
    with RepoContentFactory(repo_name=f"cost-cheap-{prefix}") as repo:
        root_pk, dep_pk = repo.add_packages([root_name, dep_name], metadata=metadata)
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(200)])
    dest_repo = _new_dest_repo()

    with mock.patch.object(
        DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
    ) as resolve:
        copy_content(
            _selection_config(repo.version, root_pk, dest_repo, dest_repo.latest_version()),
            dependency_solving=True,
        )

    assert resolve.call_count == 1
    resolved = set(dest_repo.latest_version().content.values_list("pk", flat=True))
    assert {root_pk, dep_pk} <= resolved


@pytest.mark.django_db
def test_lazy_falls_back_past_the_iteration_limit():
    """A closure that needs another solver round than allowed abandons lazily."""
    prefix = uuid.uuid4().hex
    dep_name = f"{prefix}-dep"
    root_name = f"{prefix}-root"
    metadata = {
        root_name: {"requires": [[dep_name, "", "", "", "", False]]},
        dep_name: {"provides": [[dep_name, "EQ", "0", "1.0", "1", False]]},
    }
    with RepoContentFactory(repo_name=f"iteration-{prefix}") as repo:
        root_pk, dep_pk = repo.add_packages([root_name, dep_name], metadata=metadata)
    dest = _new_dest_repo()

    with (
        _unlimited_budget(),
        mock.patch.object(DependencyResolver, "MAX_ITERATIONS", 1),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        copy_content(
            _selection_config(repo.version, root_pk, dest, dest.latest_version()),
            dependency_solving=True,
        )

    assert resolve.call_count == 2
    assert {root_pk, dep_pk} <= set(dest.latest_version().content.values_list("pk", flat=True))


@pytest.mark.django_db
def test_lazy_falls_back_with_too_many_unresolved_capabilities():
    """A round that exposes more missing capabilities than allowed abandons lazily."""
    prefix = uuid.uuid4().hex
    root_name = f"{prefix}-root"
    cap_a, cap_b = f"{prefix}-cap-a", f"{prefix}-cap-b"
    lib_a, lib_b = f"{prefix}-lib-a", f"{prefix}-lib-b"
    metadata = {
        root_name: {"requires": [[cap_a, "", "", "", "", False], [cap_b, "", "", "", "", False]]},
        lib_a: {"provides": [[cap_a, "EQ", "0", "1.0", "1", False]]},
        lib_b: {"provides": [[cap_b, "EQ", "0", "1.0", "1", False]]},
    }
    with RepoContentFactory(repo_name=f"unresolved-{prefix}") as repo:
        root_pk, lib_a_pk, lib_b_pk = repo.add_packages(
            [root_name, lib_a, lib_b], metadata=metadata
        )
    dest = _new_dest_repo()

    with (
        _unlimited_budget(),
        mock.patch.object(DependencyResolver, "MAX_LAZY_CAPABILITIES", 1),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        copy_content(
            _selection_config(repo.version, root_pk, dest, dest.latest_version()),
            dependency_solving=True,
        )

    assert resolve.call_count == 2
    # The i686 providers are not installable on this host; the fallback must still copy the root.
    assert root_pk in set(dest.latest_version().content.values_list("pk", flat=True))


@pytest.mark.django_db
def test_lazy_falls_back_past_the_name_group_cap():
    """A closure that would seed more name groups than allowed abandons lazily."""
    prefix = uuid.uuid4().hex
    root_name = f"{prefix}-root"
    lib_a, lib_b = f"{prefix}-lib-a", f"{prefix}-lib-b"
    metadata = {
        root_name: {"requires": [[lib_a, "", "", "", "", False], [lib_b, "", "", "", "", False]]},
        lib_a: {
            "arch": "i686",
            "provides": [[lib_a, "EQ", "0", "1.0", "1", False]],
        },
        lib_b: {
            "arch": "i686",
            "provides": [[lib_b, "EQ", "0", "1.0", "1", False]],
        },
    }
    with RepoContentFactory(repo_name=f"namegroups-{prefix}") as repo:
        root_pk, lib_a_pk, lib_b_pk = repo.add_packages(
            [root_name, lib_a, lib_b], metadata=metadata
        )
    dest = _new_dest_repo()

    with (
        _unlimited_budget(),
        mock.patch.object(DependencyResolver, "MAX_LAZY_NAME_GROUPS", 0),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        copy_content(
            _selection_config(repo.version, root_pk, dest, dest.latest_version()),
            dependency_solving=True,
        )

    assert resolve.call_count == 2
    # The i686 providers are not installable on this host; the fallback must still copy the root.
    assert root_pk in set(dest.latest_version().content.values_list("pk", flat=True))


@pytest.mark.django_db
def test_lazy_falls_back_past_the_name_group_unit_cap():
    """A name group that would load more units than allowed abandons lazily."""
    prefix = uuid.uuid4().hex
    lib_name = f"{prefix}-lib"
    with RepoContentFactory(repo_name=f"namegroupunits-{prefix}") as repo:
        lib_pk = repo.add_packages([lib_name], metadata={lib_name: {"arch": "i686"}})[0]
        repo.add_packages(
            [lib_name],
            metadata={
                lib_name: {
                    "arch": "x86_64",
                    "version": "2.0",
                    "pkgId": f"{prefix}-lib-native",
                }
            },
        )
    dest = _new_dest_repo()

    with (
        _unlimited_budget(),
        mock.patch.object(DependencyResolver, "MAX_LAZY_NAME_GROUP_UNITS", 0),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        copy_content(
            _selection_config(repo.version, lib_pk, dest, dest.latest_version()),
            dependency_solving=True,
        )

    assert resolve.call_count == 2
    assert lib_pk in set(dest.latest_version().content.values_list("pk", flat=True))


@pytest.mark.django_db
def test_unparseable_dependency_falls_back_to_full():
    """A requirement the tokenizer cannot parse abandons the lazy attempt."""
    prefix = uuid.uuid4().hex
    dep_name = f"{prefix}-dep"
    root_name = f"{prefix}-root"
    metadata = {
        root_name: {"requires": [[dep_name, "", "", "", "", False]]},
        dep_name: {"provides": [[dep_name, "EQ", "0", "1.0", "1", False]]},
    }
    with RepoContentFactory(repo_name=f"unparseable-{prefix}") as repo:
        root_pk, dep_pk = repo.add_packages([root_name, dep_name], metadata=metadata)
    dest = _new_dest_repo()

    with (
        _unlimited_budget(),
        mock.patch("pulp_rpm.app.dependency_resolution.dependency_capabilities", return_value=None),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        copy_content(
            _selection_config(repo.version, root_pk, dest, dest.latest_version()),
            dependency_solving=True,
        )

    assert resolve.call_count == 2
    assert {root_pk, dep_pk} <= set(dest.latest_version().content.values_list("pk", flat=True))


@pytest.mark.django_db
@pytest.mark.parametrize("flags", ["EQ", "GE", "LT"])
def test_lazy_matches_full_for_versioned_requirements(flags):
    """Versioned requirements resolve identically lazily and fully."""
    prefix = uuid.uuid4().hex
    dep_name = f"{prefix}-dep"
    root_name = f"{prefix}-root"
    metadata = {
        root_name: {"requires": [[dep_name, flags, "0", "1.0", "1", False]]},
        dep_name: {
            "version": "2.0",
            "provides": [[dep_name, "EQ", "0", "2.0", "1", False]],
        },
    }
    with RepoContentFactory(repo_name=f"versioned-{prefix}") as repo:
        root_pk = repo.add_packages([root_name, dep_name], metadata=metadata)[0]
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(10)])
    full_dest, lazy_dest = _new_dest_repo(), _new_dest_repo()

    full_units = _resolved_source_units(
        _selection_config(repo.version, root_pk, full_dest, full_dest.latest_version()), lazy=False
    )
    with _unlimited_budget():
        lazy_units = _resolved_source_units(
            _selection_config(repo.version, root_pk, lazy_dest, lazy_dest.latest_version())
        )

    assert lazy_units == full_units


@pytest.mark.django_db
def test_lazy_matches_full_for_rpmlib_requirements():
    """rpmlib requirements resolve identically lazily and fully."""
    prefix = uuid.uuid4().hex
    root_name = f"{prefix}-root"
    metadata = {root_name: {"requires": [["rpmlib(CompressedFileNames)", "", "", "", "", False]]}}
    with RepoContentFactory(repo_name=f"rpmlib-{prefix}") as repo:
        root_pk = repo.add_packages([root_name], metadata=metadata)[0]
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(10)])
    full_dest, lazy_dest = _new_dest_repo(), _new_dest_repo()

    full_units = _resolved_source_units(
        _selection_config(repo.version, root_pk, full_dest, full_dest.latest_version()), lazy=False
    )
    with _unlimited_budget():
        lazy_units = _resolved_source_units(
            _selection_config(repo.version, root_pk, lazy_dest, lazy_dest.latest_version())
        )

    assert lazy_units == full_units


@pytest.mark.django_db
def test_empty_selection_copies_nothing():
    """An explicit empty selection resolves to nothing and creates no version."""
    prefix = uuid.uuid4().hex
    with RepoContentFactory(repo_name=f"empty-{prefix}") as repo:
        repo.add_packages([f"{prefix}-pkg"])
    dest = _new_dest_repo()

    config = [{"source_repo_version": repo.version.pk, "dest_repo": dest.pk, "content": []}]
    with mock.patch.object(
        DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
    ):
        copy_content(config, dependency_solving=True)

    assert dest.latest_version().content.count() == 0


@pytest.mark.django_db
def test_selection_load_budget_falls_back():
    """A selection that alone costs more than the full load abandons lazily."""
    prefix = uuid.uuid4().hex
    with RepoContentFactory(repo_name=f"selection-budget-{prefix}") as repo:
        first, second = repo.add_packages([f"{prefix}-a", f"{prefix}-b"])
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(10)])
    dest = _new_dest_repo()

    with (
        mock.patch.object(DependencyResolver, "_full_load_units", return_value=1),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        copy_content(
            [
                {
                    "source_repo_version": repo.version.pk,
                    "dest_repo": dest.pk,
                    "content": [first, second],
                }
            ],
            dependency_solving=True,
        )

    assert resolve.call_count == 2
    assert {first, second} <= set(dest.latest_version().content.values_list("pk", flat=True))


@pytest.mark.django_db
def test_installed_prefetch_budget_falls_back():
    """A prefetch whose provider queries exceed the budget abandons lazily."""
    prefix = uuid.uuid4().hex
    cap = f"{prefix}-cap"
    root_name = f"{prefix}-root"
    provider_name = f"{prefix}-provider"
    metadata = {
        root_name: {"requires": [[cap, "", "", "", "", False]]},
        provider_name: {"provides": [[cap, "EQ", "0", "1.0", "1", False]]},
    }
    with RepoContentFactory(repo_name=f"prefetch-budget-{prefix}") as repo:
        root_pk = repo.add_packages([root_name], metadata=metadata)[0]
        repo.add_packages([f"{prefix}-filler-{i}" for i in range(10)])
    dest_repo, dest_base = _installed_destination([provider_name], metadata=metadata)

    with (
        mock.patch.object(DependencyResolver, "_full_load_units", return_value=5),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        copy_content(
            _selection_config(repo.version, root_pk, dest_repo, dest_base),
            dependency_solving=True,
        )

    assert resolve.call_count == 2
    assert root_pk in set(dest_repo.latest_version().content.values_list("pk", flat=True))


@pytest.mark.django_db
def test_name_group_budget_falls_back():
    """A name group whose lookups exceed the budget abandons lazily."""
    prefix = uuid.uuid4().hex
    lib_name = f"{prefix}-lib"
    with RepoContentFactory(repo_name=f"namegroup-budget-{prefix}") as repo:
        lib_pk = repo.add_packages([lib_name], metadata={lib_name: {"arch": "i686"}})[0]
    dest = _new_dest_repo()

    with (
        mock.patch.object(DependencyResolver, "_full_load_units", return_value=5),
        mock.patch.object(
            DependencyResolver, "resolve", autospec=True, wraps=DependencyResolver.resolve
        ) as resolve,
    ):
        copy_content(
            _selection_config(repo.version, lib_pk, dest, dest.latest_version()),
            dependency_solving=True,
        )

    assert resolve.call_count == 2
    assert lib_pk in set(dest.latest_version().content.values_list("pk", flat=True))


@pytest.mark.django_db
def test_provider_units_are_built_once():
    """A package matching several capabilities is fetched and built once."""
    prefix = uuid.uuid4().hex
    provider = f"{prefix}-provider"
    cap_a, cap_b = f"{prefix}-cap-a", f"{prefix}-cap-b"
    metadata = {
        provider: {
            "provides": [
                [cap_a, "EQ", "0", "1.0", "1", False],
                [cap_b, "EQ", "0", "1.0", "1", False],
            ]
        }
    }
    with RepoContentFactory(repo_name=f"unit-cache-{prefix}") as repo:
        (provider_pk,) = repo.add_packages([provider], metadata=metadata)
    source = RepositoryVersionSource(repo.version, SourceMode.SELECTION, [provider_pk])

    with mock.patch.object(
        PackageUnit, "from_row", autospec=True, wraps=PackageUnit.from_row
    ) as build:
        units = source.providers([cap_a, cap_b])

    assert {unit.pk for unit in units} == {provider_pk}
    assert build.call_count == 1
