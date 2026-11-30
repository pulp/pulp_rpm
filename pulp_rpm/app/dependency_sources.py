"""Content sources that feed repository units to the dependency solver."""

import logging
from enum import Enum

from pulpcore.plugin.models import Content

from pulp_rpm.app import models
from pulp_rpm.app.depsolving import (
    MODULE_DEFAULTS_FIELDS,
    MODULE_FIELDS,
    ModuleUnit,
    PackageUnit,
    jsonpath_escape,
    parse_nevra,
)
from pulp_rpm.app.sql_utils import get_content_in_repoversion, safe_in

logger = logging.getLogger(__name__)

PACKAGE_FIELDS = (
    "pk",
    "name",
    "epoch",
    "version",
    "release",
    "arch",
    "provides",
    "requires",
    "files",
)
INSTALLED_FIELDS = ("pk", "name", "epoch", "version", "release", "arch", "provides", "requires")
INSTALLED_FILE_FIELDS = INSTALLED_FIELDS + ("files",)
PROVIDER_BATCH_SIZE = 50


class SourceMode(str, Enum):
    """How much of a repository version a source exposes."""

    FULL = "full"
    SELECTION = "selection"
    INSTALLED = "installed"


def has_modules(repo_version):
    """Whether a repository version carries module metadata."""
    for pulp_type in (models.Modulemd.get_pulp_type(), models.ModulemdDefaults.get_pulp_type()):
        if get_content_in_repoversion(repo_version, pulp_type=pulp_type, cast=True).exists():
            return True
    return False


class RepositoryVersionSource:
    """A repository version exposed to the solver.

    ``FULL`` enumerates the whole version, ``SELECTION`` only the selected units and resolves
    further providers from the database, and ``INSTALLED`` answers provider lookups against the
    version without materializing it.
    """

    def __init__(self, repo_version, mode, selection_pks=None):
        self.repo_version = repo_version
        self.mode = mode
        self._selection_pks = list(selection_pks) if selection_pks is not None else None

    @property
    def name(self):
        return "{}: version={}".format(self.repo_version.repository.name, self.repo_version.number)

    def _packages(self):
        return get_content_in_repoversion(
            self.repo_version, pulp_type=models.Package.get_pulp_type(), cast=True
        )

    def packages(self):
        if self.mode is SourceMode.FULL:
            yield from self._all_packages()
        elif self.mode is SourceMode.SELECTION:
            selection = Content.objects.filter(safe_in("pk", self._selection_pks)).values("pk")
            packages = self._packages().filter(pk__in=selection)
            for row in packages.values_list(*PACKAGE_FIELDS).iterator(chunk_size=1000):
                yield PackageUnit.from_row(row)

    def _all_packages(self):
        for row in self._packages().values_list(*PACKAGE_FIELDS).iterator(chunk_size=5000):
            yield PackageUnit.from_row(row)

    def module_units(self):
        """All module metadata of the version, in every source mode."""
        modules = get_content_in_repoversion(
            self.repo_version, pulp_type=models.Modulemd.get_pulp_type(), cast=True
        ).values(*MODULE_FIELDS)
        for row in modules.iterator(chunk_size=5000):
            yield ModuleUnit(row["pk"], "modulemd", row)

    def module_default_units(self):
        """All module defaults of the version, in every source mode."""
        defaults = get_content_in_repoversion(
            self.repo_version, pulp_type=models.ModulemdDefaults.get_pulp_type(), cast=True
        ).values(*MODULE_DEFAULTS_FIELDS)
        for row in defaults.iterator(chunk_size=5000):
            yield ModuleUnit(row["pk"], "defaults", row)

    def selected_module_artifacts(self):
        """Artifact NEVRAs of the selected module metadata."""
        if self.mode is not SourceMode.SELECTION or not self._selection_pks:
            return set()
        selected = set(self._selection_pks)
        artifacts = set()
        modules = get_content_in_repoversion(
            self.repo_version, pulp_type=models.Modulemd.get_pulp_type(), cast=True
        ).values_list("pk", "artifacts")
        for pk, module_artifacts in modules.iterator(chunk_size=1000):
            if pk in selected:
                artifacts.update(module_artifacts or ())
        return artifacts

    def selected_module_artifact_units(self):
        """Package units named by the artifacts of the selected module metadata."""
        yield from self.units_for_artifacts(self.selected_module_artifacts())

    def units_for_artifacts(self, artifacts):
        wanted = set()
        names = set()
        for artifact in artifacts:
            name, epoch, version, release, arch = parse_nevra(artifact)
            wanted.add((name, int(epoch or 0), version, release, arch or "noarch"))
            names.add(name)
        if not wanted:
            return
        for chunk in _batches(sorted(names)):
            packages = self._packages().filter(name__in=chunk)
            for row in packages.values_list(*PACKAGE_FIELDS).iterator(chunk_size=1000):
                unit = PackageUnit.from_row(row)
                key = (
                    unit.name,
                    int(unit.epoch or 0),
                    unit.version,
                    unit.release,
                    unit.arch or "noarch",
                )
                if key in wanted:
                    yield unit

    def content_pks(self):
        if self._selection_pks is not None:
            return set(self._selection_pks)
        return set(get_content_in_repoversion(self.repo_version).values_list("pk", flat=True))

    def units_named(self, names, installed=False, with_files=False):
        """Every unit of the version with one of these package names."""
        units = []
        for chunk in _batches(sorted(set(names))):
            packages = self._packages().filter(safe_in("name", chunk))
            if installed:
                fields = INSTALLED_FILE_FIELDS if with_files else INSTALLED_FIELDS
                units.extend(
                    _unique_units(
                        packages.values_list(*fields).iterator(chunk_size=1000),
                        build=_installed_unit,
                    )
                )
            else:
                units.extend(
                    _unique_units(packages.values_list(*PACKAGE_FIELDS).iterator(chunk_size=1000))
                )
        return _dedupe_units(units)

    def providers(self, capabilities, with_files=False):
        """Units of this source that satisfy any of the capabilities."""
        names = set()
        paths = set()
        for capability in capabilities:
            (paths if capability.startswith("/") else names).add(capability)

        units = []
        for chunk in _batches(sorted(names)):
            units.extend(self._named_providers(chunk, with_files=with_files))
        for chunk in _batches(sorted(paths)):
            units.extend(self._path_providers(chunk))
        return _dedupe_units(units)

    def _named_providers(self, capabilities, with_files=False):
        # One capability per query: a wide OR of JSONPath predicates makes the planner scan
        # every package row to evaluate the predicates instead of using the GIN index.
        fields = INSTALLED_FILE_FIELDS if with_files else INSTALLED_FIELDS
        units = []
        for capability in capabilities:
            packages = self._packages()
            matching = packages.filter(name=capability) | packages.extra(
                where=["provides @? %s"], params=[_capability_jsonpath(capability)]
            )
            units.extend(self._units(matching, fields))
        return _dedupe_units(units)

    def _path_providers(self, paths):
        units = []
        for path in paths:
            matching = self._packages().extra(
                where=["provides @? %s"], params=[_capability_jsonpath(path)]
            )
            units.extend(self._units(matching, INSTALLED_FILE_FIELDS))
        files = self._packages().extra(
            where=[
                "EXISTS (SELECT 1 FROM jsonb_array_elements(files) AS f "
                "WHERE ((f->>1) || (f->>2)) = ANY(%s))"
            ],
            params=[list(paths)],
        )
        units.extend(self._units(files, INSTALLED_FILE_FIELDS))
        return _dedupe_units(units)

    def _units(self, matching, installed_fields):
        if self.mode is SourceMode.INSTALLED:
            return _unique_units(
                matching.values_list(*installed_fields).iterator(chunk_size=1000),
                build=_installed_unit,
            )
        return _unique_units(matching.values_list(*PACKAGE_FIELDS).iterator(chunk_size=1000))


def _installed_unit(row):
    """Build a unit from an ``INSTALLED_FIELDS`` row, which may carry files as a last column."""
    files = tuple(row[8] or ()) if len(row) > len(INSTALLED_FIELDS) else ()
    return PackageUnit(
        row[0],
        *row[1:6],
        provides=tuple(row[6] or ()),
        requires=tuple(row[7] or ()),
        files=files,
    )


def _unique_units(rows, build=PackageUnit.from_row):
    units = []
    seen = set()
    for row in rows:
        unit = build(row)
        if unit.pk not in seen:
            seen.add(unit.pk)
            units.append(unit)
    return units


def _dedupe_units(units):
    seen = set()
    unique = []
    for unit in units:
        if unit.pk not in seen:
            seen.add(unit.pk)
            unique.append(unit)
    return unique


def _batches(items):
    for start in range(0, len(items), PROVIDER_BATCH_SIZE):
        yield items[start : start + PROVIDER_BATCH_SIZE]


def _capability_jsonpath(capability):
    return 'strict $[*] ? (@[0] == "{}")'.format(jsonpath_escape(capability))
