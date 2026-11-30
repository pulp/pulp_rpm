"""Content sources that feed repository units to the dependency solver."""

from enum import Enum

from pulpcore.plugin.models import Content
from pulpcore.plugin.util import get_domain_pk

from pulp_rpm.app import models
from pulp_rpm.app.depsolving import (
    MODULE_DEFAULTS_FIELDS,
    MODULE_FIELDS,
    ModuleUnit,
    PackageUnit,
    parse_nevra,
)
from pulp_rpm.app.sql_utils import get_content_in_repoversion, safe_in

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
# The capability names of a package's provides, in the shape the GIN index answers with `?|`.
PROVIDES_NAMES_SQL = "jsonb_path_query_array(rpm_package.provides, '$[*][0]')"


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
        self._lookup_ids = None
        # Provider lookups repeat rows across capabilities and rounds; keep what was built.
        self._unit_cache = {}

    @property
    def name(self):
        return "{}: version={}".format(self.repo_version.repository.name, self.repo_version.number)

    def _lookup_packages(self):
        """The package queryset for name and provides lookups.

        Scoping every narrow lookup through the version's content-id array costs a hash of that
        array per query. Look the candidates up against the domain instead and discard rows
        outside the version; the id set is the same scope the full load uses, and it is an order
        of magnitude smaller than the rows a full load would convert. The local domain column
        keeps the domain filter on the package table, so the provides index answers the lookup
        instead of the planner scanning the domain's content rows.
        """
        if self._lookup_ids is None:
            self._lookup_ids = frozenset(self.repo_version.content_ids)
        return models.Package.objects.filter(_pulp_domain=get_domain_pk())

    def _in_version(self, pk):
        return self._lookup_ids is None or pk in self._lookup_ids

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
        artifacts = set()
        modules = (
            get_content_in_repoversion(
                self.repo_version, pulp_type=models.Modulemd.get_pulp_type(), cast=True
            )
            .filter(pk__in=self._selection_pks)
            .values_list("artifacts", flat=True)
        )
        for module_artifacts in modules.iterator(chunk_size=1000):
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
            return []
        units = []
        for chunk in _batches(sorted(names)):
            packages = self._lookup_packages().filter(name__in=chunk)
            for unit in self._units(packages, PACKAGE_FIELDS):
                key = (
                    unit.name,
                    int(unit.epoch or 0),
                    unit.version,
                    unit.release,
                    unit.arch or "noarch",
                )
                if key in wanted:
                    units.append(unit)
        return units

    def content_pks(self):
        if self._selection_pks is not None:
            return set(self._selection_pks)
        return set(get_content_in_repoversion(self.repo_version).values_list("pk", flat=True))

    def units_named(self, names, with_files=False):
        """Every unit of the version with one of these package names.

        ``with_files`` selects the field list for installed sources; the version filter is the
        same one every other lookup uses.
        """
        fields = INSTALLED_FILE_FIELDS if with_files else INSTALLED_FIELDS
        units = []
        for chunk in _batches(sorted(set(names))):
            packages = self._lookup_packages().filter(name__in=chunk)
            units.extend(self._units(packages, fields))
        return _dedupe_units(units)

    def providers(self, capabilities, with_files=False):
        """Units of this source that satisfy any of the capabilities.

        Path capabilities share one file scan, which costs the whole version regardless of how
        many paths it answers, so they are looked up together instead of per batch.
        """
        names = set()
        paths = set()
        for capability in capabilities:
            (paths if capability.startswith("/") else names).add(capability)

        units = []
        for chunk in _batches(sorted(names)):
            units.extend(self._named_providers(chunk, with_files=with_files))
        if paths:
            units.extend(self._path_providers(sorted(paths)))
        return _dedupe_units(units)

    def _named_providers(self, capabilities, with_files=False):
        """Units matching these capabilities by name or by provides, in one query.

        The expression index covers ``?|`` and the name index covers ``= ANY``, so a whole batch
        is answered by one statement; rows outside the version are discarded by the caller.
        """
        fields = INSTALLED_FILE_FIELDS if with_files else INSTALLED_FIELDS
        matching = self._lookup_packages().extra(
            where=[f"(rpm_package.name = ANY(%s) OR {PROVIDES_NAMES_SQL} ?| %s)"],
            params=[list(capabilities), list(capabilities)],
        )
        return self._units(matching, fields)

    def _path_providers(self, paths):
        """Units providing any of these path capabilities, plus the packages owning the files."""
        matching = self._lookup_packages().extra(
            where=[f"{PROVIDES_NAMES_SQL} ?| %s"], params=[list(paths)]
        )
        units = self._units(matching, INSTALLED_FILE_FIELDS)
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
        """Build the in-version units a lookup matched, fetching each row at most once.

        Lookups run against the domain, so the matched rows include other repositories; resolve
        their ids first and materialize only the ones this version holds. A package also matches
        every capability it provides, so the candidate rows are cached across batches.
        """
        wanted = [pk for pk in set(matching.values_list("pk", flat=True)) if self._in_version(pk)]
        if not wanted:
            return []
        if self.mode is SourceMode.INSTALLED:
            rows = models.Package.objects.filter(pk__in=wanted).values_list(*installed_fields)
            return [_installed_unit(row) for row in rows.iterator(chunk_size=1000)]

        missing = [pk for pk in wanted if pk not in self._unit_cache]
        if missing:
            rows = models.Package.objects.filter(pk__in=missing).values_list(*PACKAGE_FIELDS)
            for row in rows.iterator(chunk_size=1000):
                unit = PackageUnit.from_row(row)
                self._unit_cache[unit.pk] = unit
        return [self._unit_cache[pk] for pk in wanted if pk in self._unit_cache]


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
    return _unique_units(units, build=lambda unit: unit)


def _batches(items):
    for start in range(0, len(items), PROVIDER_BATCH_SIZE):
        yield items[start : start + PROVIDER_BATCH_SIZE]
