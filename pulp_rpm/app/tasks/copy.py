import logging

from django.conf import settings
from django.db import transaction
from django.db.models import BooleanField
from django.db.models.expressions import RawSQL

from pulpcore.plugin.models import Content, RepositoryVersion
from pulpcore.plugin.util import get_domain_pk

from pulp_rpm.app.dependency_resolution import DependencyResolver
from pulp_rpm.app.dependency_sources import RepositoryVersionSource, SourceMode, has_modules
from pulp_rpm.app.depsolving import InstalledFilelistsRequired, LazyLoadingNotApplicable
from pulp_rpm.app.models import (
    Modulemd,
    Package,
    PackageCategory,
    PackageEnvironment,
    PackageGroup,
    RpmRepository,
    UpdateRecord,
)
from pulp_rpm.app.sql_utils import annotate_with_age, get_content_in_repoversion, safe_in

logger = logging.getLogger(__name__)


def normalize_dependency_config(config):
    """Merge entries that differ only in their content selection.

    Dependency solving maps each source repository version to exactly one destination, so
    entries sharing a source, destination and base version are one entry with the union of
    their selections. A source mapped to more than one destination is rejected.
    """
    merged = {}
    order = []
    for entry in config:
        key = (entry["source_repo_version"], entry["dest_repo"], entry.get("dest_base_version"))
        if key not in merged:
            merged[key] = dict(entry)
            order.append(key)
            continue
        target = merged[key]
        if target.get("content") is None or entry.get("content") is None:
            target["content"] = None
        else:
            target["content"] = list(dict.fromkeys(target["content"] + entry["content"]))

    destinations = {}
    for source_repo_version, dest_repo, dest_base_version in merged:
        destinations.setdefault(source_repo_version, set()).add((dest_repo, dest_base_version))
    if any(len(found) > 1 for found in destinations.values()):
        raise ValueError(
            "When dependency_solving is enabled, all config entries with the same "
            "source_repo_version must target the same dest_repo and dest_base_version."
        )
    return [merged[key] for key in order]


def _process_entry(entry):
    """Resolve one copy config entry into its source, destination and selection."""
    source_repo_version = RepositoryVersion.objects.get(pk=entry["source_repo_version"])
    dest_repo = RpmRepository.objects.get(pk=entry["dest_repo"])

    dest_version_provided = bool(entry.get("dest_base_version"))
    if dest_version_provided:
        dest_repo_version = RepositoryVersion.objects.get(pk=entry["dest_base_version"])
    else:
        dest_repo_version = dest_repo.latest_version()
    content_pks = entry.get("content")
    return (
        source_repo_version,
        dest_repo_version,
        dest_repo,
        content_pks,
        dest_version_provided,
    )


def _selection_with_children(repo_version, content_pks):
    """The selected content plus the content it references (advisories, groups, ...)."""
    selected = get_content_in_repoversion(repo_version).filter(safe_in("pk", content_pks))
    return selected | find_children_of_content(selected, repo_version)


def _resolve(config, lazy, dependency_upgrade, installed_files=False, prior_spend=0):
    """Resolve the dependency closure for every config entry."""
    candidates = {}
    installed = {}
    repo_mapping = {}
    libsolv_repo_names = {}
    base_versions = {}

    for entry in config:
        (
            source_repo_version,
            dest_repo_version,
            dest_repo,
            content_pks,
            dest_version_provided,
        ) = _process_entry(entry)

        repo_mapping[source_repo_version] = dest_repo_version
        base_versions[source_repo_version] = dest_version_provided

        selection_pks = None
        if content_pks is not None:
            selection_pks = list(
                _selection_with_children(source_repo_version, content_pks).values_list(
                    "pk", flat=True
                )
            )

        load_lazily = lazy and bool(selection_pks)
        if (
            load_lazily
            and not settings.SOLVER_LAZY_MODULES
            and (has_modules(source_repo_version) or has_modules(dest_repo_version))
        ):
            load_lazily = False
        source = RepositoryVersionSource(
            source_repo_version,
            SourceMode.SELECTION if load_lazily else SourceMode.FULL,
            selection_pks,
        )
        candidates[source.name] = source
        libsolv_repo_names[source.name] = source_repo_version
        installed_source = RepositoryVersionSource(
            dest_repo_version,
            SourceMode.INSTALLED if load_lazily else SourceMode.FULL,
        )
        existing = installed.get(dest_repo_version.pk)
        if existing is None or installed_source.mode is SourceMode.FULL:
            installed[dest_repo_version.pk] = installed_source

    resolver = DependencyResolver(
        list(candidates.items()),
        list(installed.values()),
        focus_installed=not dependency_upgrade,
        installed_files=installed_files,
        prior_spend=prior_spend,
    )
    try:
        resolved = resolver.resolve()
    except InstalledFilelistsRequired as exc:
        if installed_files:
            logger.info("Falling back to a full dependency-solving load: %s", exc)
            return _resolve(config, lazy=False, dependency_upgrade=dependency_upgrade)
        logger.info("Retrying the dependency-solving load with installed filelists: %s", exc)
        return _resolve(
            config,
            lazy=lazy,
            dependency_upgrade=dependency_upgrade,
            installed_files=True,
            prior_spend=resolver.spent,
        )
    except LazyLoadingNotApplicable as exc:
        if not lazy:
            raise
        logger.info("Falling back to a full dependency-solving load: %s", exc)
        return _resolve(config, lazy=False, dependency_upgrade=dependency_upgrade)
    return resolved, repo_mapping, libsolv_repo_names, base_versions


def _check_against_full_resolution(config, resolved, dependency_upgrade):
    """Fail when resolving lazily produced different units than resolving fully."""
    full, _, _, _ = _resolve(config, lazy=False, dependency_upgrade=dependency_upgrade)
    lazy_units = {(repo_name, pk) for repo_name, pks in resolved.items() for pk in pks}
    full_units = {(repo_name, pk) for repo_name, pks in full.items() for pk in pks}
    if lazy_units != full_units:
        raise RuntimeError(
            "Lazy dependency resolution diverged from the full resolution: "
            "{} unit(s) missing, {} unit(s) unexpected".format(
                len(full_units - lazy_units), len(lazy_units - full_units)
            )
        )


def find_children_of_content(content, src_repo_version):
    """Finds the content referenced directly by other content and returns it all together.

    Finds RPMs referenced by Advisory/Errata content.

    Args:
        content (Queryset): Content for which to resolve children
        src_repo_version (pulpcore.models.RepositoryVersion): Source repo version

    Returns: Queryset of Content objects that are children of the intial set of content
    """
    child_types = (
        UpdateRecord.get_pulp_type(),
        PackageCategory.get_pulp_type(),
        PackageEnvironment.get_pulp_type(),
        PackageGroup.get_pulp_type(),
    )
    if not content.filter(pulp_type__in=child_types).exists():
        return Content.objects.none()

    # Content that were selected to be copied
    advisory_ids = content.filter(pulp_type=UpdateRecord.get_pulp_type()).only("pk")
    packagecategory_ids = content.filter(pulp_type=PackageCategory.get_pulp_type()).only("pk")
    packageenvironment_ids = content.filter(pulp_type=PackageEnvironment.get_pulp_type()).only("pk")
    packagegroup_ids = content.filter(pulp_type=PackageGroup.get_pulp_type()).only("pk")

    # Content in the source repository version
    package_ids = get_content_in_repoversion(
        src_repo_version, pulp_type=Package.get_pulp_type()
    ).only("pk")
    module_ids = get_content_in_repoversion(
        src_repo_version, pulp_type=Modulemd.get_pulp_type()
    ).only("pk")

    # pulp_type is required alongside pk: django-lifecycle (BaseModel) needs it per instance to
    # evaluate its hooks, and omitting it here would trigger a refresh_from_db() per row instead.
    advisories = UpdateRecord.objects.filter(pk__in=advisory_ids).only("pk", "pulp_type")
    packages = Package.objects.filter(pk__in=package_ids)
    packagecategories = PackageCategory.objects.filter(pk__in=packagecategory_ids)
    packageenvironments = PackageEnvironment.objects.filter(pk__in=packageenvironment_ids)
    packagegroups = PackageGroup.objects.filter(pk__in=packagegroup_ids).only(
        "pk", "packages", "pulp_type"
    )
    modules = Modulemd.objects.filter(pk__in=module_ids)

    children = set()

    # --- Advisories: resolve the packages and modules they reference ---
    domain_pk = get_domain_pk()
    for advisory in advisories.iterator():
        package_nevras = advisory.get_pkglist()
        if package_nevras:
            # Uses a single unnest()-zipped array comparison (avoid param blow)
            names, epochs, versions, releases, arches = zip(*package_nevras)
            matching_packages = (
                packages.filter(pulp_domain=domain_pk)
                .annotate(
                    _nevra_match=RawSQL(
                        '("rpm_package"."name", "rpm_package"."epoch", "rpm_package"."version", '
                        '"rpm_package"."release", "rpm_package"."arch") IN '
                        "(SELECT * FROM unnest(%s::text[], %s::text[], %s::text[], "
                        "%s::text[], %s::text[]))",
                        (list(names), list(epochs), list(versions), list(releases), list(arches)),
                        output_field=BooleanField(),
                    )
                )
                .filter(_nevra_match=True)
            )
            children.update(matching_packages.values_list("pk", flat=True))

        module_nsvcas = advisory.get_module_list()
        if module_nsvcas:
            # Uses a single unnest()-zipped array comparison (avoid param blow)
            names, streams, versions, contexts, arches = zip(*module_nsvcas)
            matching_modules = (
                modules.filter(pulp_domain=domain_pk)
                .annotate(
                    _nsvca_match=RawSQL(
                        '("rpm_modulemd"."name", "rpm_modulemd"."stream", '
                        '"rpm_modulemd"."version", "rpm_modulemd"."context", '
                        '"rpm_modulemd"."arch") IN '
                        "(SELECT * FROM unnest(%s::text[], %s::text[], %s::text[], "
                        "%s::text[], %s::text[]))",
                        (list(names), list(streams), list(versions), list(contexts), list(arches)),
                        output_field=BooleanField(),
                    )
                )
                .filter(_nsvca_match=True)
            )
            children.update(matching_modules.values_list("pk", flat=True))

    # --- PackageCategories & PackageEnvironments: resolve the PackageGroups they reference ---
    # (must go before the PackageGroups section below, which needs the full group set)
    packagegroup_names = set()
    for packagecategory in packagecategories.iterator():
        for group_id in packagecategory.group_ids:
            packagegroup_names.add(group_id["name"])

    for packageenvironment in packageenvironments.iterator():
        for group_id in packageenvironment.group_ids:
            packagegroup_names.add(group_id["name"])
        for group_id in packageenvironment.option_ids:
            packagegroup_names.add(group_id["name"])

    child_package_groups = PackageGroup.objects.filter(
        safe_in("name", packagegroup_names), pk__in=get_content_in_repoversion(src_repo_version)
    ).only("pk", "packages", "pulp_type")
    children.update(child_package_groups.values_list("pk", flat=True))
    packagegroups = packagegroups.union(child_package_groups)

    # --- PackageGroups: resolve the packages they reference ---
    packagegroup_package_names = set()
    for packagegroup in packagegroups.iterator():
        packagegroup_package_names |= set(pkg["name"] for pkg in packagegroup.packages)

    # TODO: do modular/nonmodular need to be taken into account?
    existing_package_names = (
        Package.objects.filter(
            safe_in("name", packagegroup_package_names),
            pk__in=content,
        )
        .values_list("name", flat=True)
        .distinct()
    )

    missing_package_names = packagegroup_package_names - set(existing_package_names)

    needed_packages = annotate_with_age(
        Package.objects.filter(
            safe_in("name", missing_package_names),
            pk__in=get_content_in_repoversion(src_repo_version),
        )
    )

    # Pick the latest version of each package available which isn't already present
    # in the content set.
    for pk, age in needed_packages.values_list("pk", "age").iterator():
        if age == 1:
            children.add(pk)

    return Content.objects.filter(safe_in("pk", children))


@transaction.atomic
def copy_content(config, dependency_solving, dependency_upgrade=False):
    """
    Copy content from one repo to another.

    Args:
        config: Details of how the copy should be performed.
        dependency_solving: Use dependency solving to find additional content units to copy.
        dependency_upgrade: Resolve dependencies to latest compatible versions instead of
            preferring versions already in the destination.

    Config format details:
        source_repo_version_pk: repository version primary key to copy units from
        dest_repo_pk: repository primary key to copy units into
        criteria: a dict that maps type to a list of criteria to filter content by. Note that this
            criteria MUST be validated before being passed to this task.
        content_pks: a list of content pks to copy from source to destination
    """

    if not dependency_solving:
        # No Dependency Solving Branch
        # ============================
        for entry in config:
            (
                source_repo_version,
                dest_repo_version,
                dest_repo,
                content_pks,
                dest_version_provided,
            ) = _process_entry(entry)

            content_in_repo = get_content_in_repoversion(source_repo_version)
            if content_pks is None:
                content_to_copy = content_in_repo
            else:
                content_to_copy = _selection_with_children(source_repo_version, content_pks)

            base_version = dest_repo_version if dest_version_provided else None
            with dest_repo.new_version(base_version=base_version) as new_version:
                new_version.add_content(content_to_copy)
    else:
        # Dependency Solving Branch
        # =========================

        config = normalize_dependency_config(config)
        solve_lazily = settings.SOLVER_LAZY_LOADING
        content_to_copy, repo_mapping, libsolv_repo_names, base_versions = _resolve(
            config,
            lazy=solve_lazily,
            dependency_upgrade=dependency_upgrade,
        )
        if solve_lazily and settings.SOLVER_DIFFERENTIAL_CHECK:
            _check_against_full_resolution(config, content_to_copy, dependency_upgrade)

        # Group units by destination repository before creating new versions.
        # Each config entry loaded its own instance of the destination repository, so
        # calling new_version() once per entry would reuse the same stale next_version
        # and violate the unique (repository, number) constraint on RepositoryVersion.
        # The viewset ensures entries sharing a destination share a dest_base_version.
        dest_content = {}
        for from_repo, units in content_to_copy.items():
            src_repo_version = libsolv_repo_names.get(from_repo)
            if src_repo_version is None:
                # Installed units are solver context, not content to copy.
                continue
            dest_repo_version = repo_mapping[src_repo_version]
            base_version = dest_repo_version if base_versions[src_repo_version] else None
            dest_repo = dest_repo_version.repository
            if dest_repo.pk not in dest_content:
                dest_content[dest_repo.pk] = {
                    "repo": dest_repo,
                    "base_version": base_version,
                    "units": set(),
                }
            dest_content[dest_repo.pk]["units"].update(units)
        for d in dest_content.values():
            if not d["units"]:
                continue
            with d["repo"].new_version(base_version=d["base_version"]) as new_version:
                new_version.add_content(Content.objects.filter(pk__in=d["units"]))
