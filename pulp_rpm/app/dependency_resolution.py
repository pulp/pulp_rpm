"""Resolve the dependency closure of a copy selection against content sources."""

import logging
import platform
from collections import deque

from pulp_rpm.app.dependency_sources import SourceMode
from pulp_rpm.app.depsolving import (
    COMBINED_TARGET_REPO_NAME,
    InstalledFilelistsRequired,
    LazyLoadingNotApplicable,
    SolvPolicy,
    capability_lookup_names,
    dependency_capabilities,
)

logger = logging.getLogger(__name__)

# libsolv's multilib and update rules are name-scoped: a full solve considers every arch of a
# name. Names holding only these arches need no same-name expansion.
NATIVE_ARCHES = {platform.machine(), "noarch", "src", "nosrc"}


def _installed_has_content(source):
    """Whether an installed source can contribute units; assume it can when unknown."""
    content_ids = getattr(getattr(source, "repo_version", None), "content_ids", None)
    if content_ids:
        return True
    content_pks = getattr(source, "content_pks", None)
    if content_pks is None:
        return True
    return bool(content_pks())


def _capabilities(unit):
    capabilities = []
    for dependency in unit.requires:
        if not dependency or not dependency[0]:
            continue
        leaves = dependency_capabilities(dependency[0])
        if leaves is None:
            raise LazyLoadingNotApplicable("unparseable dependency {}".format(dependency[0]))
        capabilities.extend(leaves)
    return capabilities


class DependencyResolver:
    """Compute the dependency closure of a selection and map it back to repository units.

    With full sources the whole versions are loaded and a single solve runs. With a selection
    source or an installed index, the installed set and the missing providers are filled in
    on demand, so the pool scales with the closure instead of the repository size.
    """

    # Each solver round can reveal capabilities outside the closure; deeper chains use a full load.
    MAX_ITERATIONS = 20
    MAX_LAZY_CAPABILITIES = 1000
    # A complete closure reproduces the full solve's provider choices, so bound it and fall back.
    # Growing past these is cheaper to abandon: later provider fetches cost more than the closure
    # saves, so the attempt is cut short and the full load runs.
    MAX_LAZY_EXPANDED_CAPABILITIES = 1000
    MAX_LAZY_EXPANDED_UNITS = 1500
    MAX_LAZY_INSTALLED_CAPABILITIES = 2000
    MAX_FILELIST_RETRY_CAPABILITIES = 500
    # The retry reloads every installed provider with its filelist, so bound what it would reload.
    MAX_FILELIST_RETRY_UNITS = 500
    MAX_LAZY_NAME_GROUPS = 2000
    MAX_LAZY_NAME_GROUP_UNITS = 5000
    EXPANSION_BATCH_SIZE = 50

    def __init__(self, candidates, installed, focus_installed=True, installed_files=False):
        self.candidates = candidates  # [(libsolv repo name, source)]
        self.installed = installed  # [source]
        self.focus_installed = focus_installed
        self.installed_files = installed_files
        self.policy = SolvPolicy()
        self._passthrough = {}
        self._needed = deque()
        self._expanded = set()
        self._retried = set()
        self._expanded_units = 0
        self._installed_expanded = set()
        self._installed_units = 0
        self._installed_without_files = set()
        self._loaded_arches = {}
        self._name_groups_seeded = set()
        self._name_group_units = 0
        self._installed_empty = not any(
            _installed_has_content(source)
            for source in installed
            if source.mode is SourceMode.INSTALLED
        )

    @property
    def lazy(self):
        return any(source.mode is not SourceMode.FULL for _, source in self.candidates) or any(
            source.mode is SourceMode.INSTALLED for source in self.installed
        )

    def resolve(self):
        self._load()
        if not self.lazy:
            solver, problems = self._solve_once()
            return self.policy.result(solver, problems, self._passthrough)
        return self._resolve_lazily()

    def _add_unit(self, unit, repo_name):
        if self.policy.mapping.get_solvable(unit.pk, repo_name) is not None:
            return False
        if self.lazy:
            for dependency in getattr(unit, "requires", ()):
                if dependency and dependency[0] and dependency_capabilities(dependency[0]) is None:
                    raise LazyLoadingNotApplicable(
                        "unparseable dependency {}".format(dependency[0])
                    )
        self.policy.add(unit, repo_name)
        name = getattr(unit, "name", None)
        arch = getattr(unit, "arch", None)
        if name and arch is not None:
            self._loaded_arches.setdefault(name, set()).add(arch)
        return True

    def _load(self):
        selected_artifacts = set()
        for repo_name, source in self.candidates:
            if source.mode is SourceMode.FULL:
                self._load_version(repo_name, source)
            else:
                self._load_selection_version(repo_name, source)
                selected_artifacts |= source.selected_module_artifacts()
            self._passthrough[repo_name] = source.content_pks()

        for source in self.installed:
            if source.mode is SourceMode.FULL:
                self._load_version(COMBINED_TARGET_REPO_NAME, source)
            else:
                self._load_module_metadata(COMBINED_TARGET_REPO_NAME, source)
                for unit in source.units_for_artifacts(selected_artifacts):
                    self._add_unit(unit, COMBINED_TARGET_REPO_NAME)
                    self._needed.extend(_capabilities(unit))

    def _load_selection_version(self, repo_name, source):
        for unit in source.packages():
            self._add_unit(unit, repo_name)
            self._needed.extend(_capabilities(unit))
        self._load_module_metadata(repo_name, source)
        for unit in source.selected_module_artifact_units():
            self._add_unit(unit, repo_name)
            self._needed.extend(_capabilities(unit))

    def _load_module_metadata(self, repo_name, source):
        modules_loaded = False
        for unit in source.module_units():
            self._add_unit(unit, repo_name)
            modules_loaded = True
        if modules_loaded:
            self.policy.create_whatprovides()
        for unit in source.module_default_units():
            if not modules_loaded:
                self.policy.create_whatprovides()
                modules_loaded = True
            self._add_unit(unit, repo_name)

    def _solve_once(self, jobs=None):
        self.policy.finalize()
        if jobs is None:
            jobs = self.policy.install_jobs(self._passthrough)
        return self.policy.solve(jobs, self.focus_installed)

    def _load_version(self, repo_name, source):
        for unit in source.packages():
            self._add_unit(unit, repo_name)

        provides_ready = False
        for unit in source.module_units():
            self._add_unit(unit, repo_name)
            provides_ready = True
        if provides_ready:
            self.policy.create_whatprovides()
        for unit in source.module_default_units():
            if not provides_ready:
                self.policy.create_whatprovides()
                provides_ready = True
            self._add_unit(unit, repo_name)

    def _resolve_lazily(self):
        jobs = self.policy.install_jobs(self._passthrough)
        for _ in range(self.MAX_ITERATIONS):
            self._prefetch_installed()
            self._expand_name_groups()

            solver, problems = self._solve_once(jobs)
            missing = self.policy.missing_capabilities(problems) - self._expanded - self._retried
            if not missing:
                if self._expand_name_groups():
                    continue
                return self.policy.result(solver, problems, self._passthrough)
            if len(missing) > self.MAX_LAZY_CAPABILITIES:
                raise LazyLoadingNotApplicable("too many unresolved capabilities")

            names = []
            for dependency in missing:
                leaves = dependency_capabilities(dependency)
                if leaves is None:
                    raise LazyLoadingNotApplicable(dependency)
                self._retried.add(dependency)
                for leaf in leaves:
                    names.extend(sorted(capability_lookup_names(leaf)))
            self._needed.extend(missing)
            self._expand_candidates(names)
        raise LazyLoadingNotApplicable("iteration limit")

    def _prefetch_installed(self):
        """Add the installed providers for capabilities not looked up yet."""
        names = []
        paths = []
        seen = set()
        while self._needed:
            dependency = self._needed.popleft()
            leaves = dependency_capabilities(dependency)
            if leaves is None:
                raise LazyLoadingNotApplicable(dependency)
            for leaf in leaves:
                for name in capability_lookup_names(leaf):
                    if not name or name in self._installed_expanded or name in seen:
                        continue
                    seen.add(name)
                    (paths if name.startswith("/") else names).append(name)
        if not names and not paths:
            return
        if self._installed_empty:
            return
        self._installed_expanded.update(names)
        self._installed_expanded.update(paths)
        if len(self._installed_expanded) > self.MAX_LAZY_INSTALLED_CAPABILITIES:
            raise LazyLoadingNotApplicable("too many expanded installed capabilities")
        for source in self.installed:
            if source.mode is SourceMode.FULL:
                continue
            for unit in source.providers(names, with_files=self.installed_files):
                if self._add_unit(unit, COMBINED_TARGET_REPO_NAME):
                    self._installed_units += 1
                    if not self.installed_files:
                        self._installed_without_files.add(unit.pk)
                    self._needed.extend(_capabilities(unit))
            for unit in source.providers(paths):
                if self._add_unit(unit, COMBINED_TARGET_REPO_NAME):
                    self._installed_units += 1
                    self._needed.extend(_capabilities(unit))
                elif unit.pk in self._installed_without_files:
                    # The unit is in the pool without its filelist, so the solver cannot see
                    # that it owns this path; retry the solve with installed filelists.
                    if (
                        len(self._installed_expanded) > self.MAX_FILELIST_RETRY_CAPABILITIES
                        or self._installed_units > self.MAX_FILELIST_RETRY_UNITS
                    ):
                        raise LazyLoadingNotApplicable(
                            "installed filelists needed for a large closure"
                        )
                    raise InstalledFilelistsRequired(
                        "installed file provider {} has no filelist".format(unit.name)
                    )

    def _expand_name_groups(self):
        """Load every arch of the names a full solve would consider name-scoped.

        libsolv's multilib and update rules inspect same-name packages, so a partial pool needs
        those groups for names holding non-native units, and for every loaded name on an upgrade.
        """
        pending = {
            name
            for name, arches in self._loaded_arches.items()
            if name not in self._name_groups_seeded
            and (not self.focus_installed or any(arch not in NATIVE_ARCHES for arch in arches))
        }
        if not pending:
            return False
        if len(self._name_groups_seeded) + len(pending) > self.MAX_LAZY_NAME_GROUPS:
            raise LazyLoadingNotApplicable("too many expanded name groups")
        pending = sorted(pending)
        for repo_name, source in self.candidates:
            if source.mode is SourceMode.FULL:
                continue
            for unit in source.units_named(pending):
                if not self._add_unit(unit, repo_name):
                    continue
                self._name_group_units += 1
                if self._name_group_units > self.MAX_LAZY_NAME_GROUP_UNITS:
                    raise LazyLoadingNotApplicable("too many expanded name group units")
                self._needed.extend(_capabilities(unit))
        for source in self.installed:
            if source.mode is SourceMode.FULL:
                continue
            for unit in source.units_named(pending, installed=True, with_files=True):
                if not self._add_unit(unit, COMBINED_TARGET_REPO_NAME):
                    continue
                self._name_group_units += 1
                if self._name_group_units > self.MAX_LAZY_NAME_GROUP_UNITS:
                    raise LazyLoadingNotApplicable("too many expanded name group units")
                self._needed.extend(_capabilities(unit))
        self._name_groups_seeded.update(pending)
        return True

    def _expand_candidates(self, names):
        """Fetch every candidate provider reachable from these capabilities.

        The solver only asks for capabilities its current pool cannot satisfy, so expanding the
        closure of exactly those keeps the pool small when the destination already provides them.
        """
        queue = deque(names)
        while queue:
            batch = self._take_capabilities(queue)
            for start in range(0, len(batch), self.EXPANSION_BATCH_SIZE):
                chunk = batch[start : start + self.EXPANSION_BATCH_SIZE]
                for repo_name, source in self.candidates:
                    if source.mode is not SourceMode.FULL:
                        self._add_expanded(source, chunk, repo_name, queue)

    def _take_capabilities(self, queue):
        names = []
        seen = set()
        while queue:
            dependency = queue.popleft()
            leaves = dependency_capabilities(dependency)
            if leaves is None:
                raise LazyLoadingNotApplicable(dependency)
            for leaf in leaves:
                for name in capability_lookup_names(leaf):
                    if not name or name in self._expanded or name in seen:
                        continue
                    seen.add(name)
                    names.append(name)
        self._expanded.update(names)
        if len(self._expanded) > self.MAX_LAZY_EXPANDED_CAPABILITIES:
            raise LazyLoadingNotApplicable("too many expanded capabilities")
        return names

    def _add_expanded(self, source, capabilities, repo_name, queue):
        for unit in source.providers(capabilities):
            if not self._add_unit(unit, repo_name):
                continue
            self._expanded_units += 1
            if self._expanded_units > self.MAX_LAZY_EXPANDED_UNITS:
                raise LazyLoadingNotApplicable("too many expanded units")
            requires = _capabilities(unit)
            self._needed.extend(requires)
            queue.extend(requires)
