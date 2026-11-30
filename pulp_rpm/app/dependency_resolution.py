"""Resolve the dependency closure of a copy selection against content sources."""

import platform
from collections import deque

from pulp_rpm.app import models
from pulp_rpm.app.dependency_sources import PROVIDER_BATCH_SIZE, SourceMode
from pulp_rpm.app.depsolving import (
    COMBINED_TARGET_REPO_NAME,
    InstalledFilelistsRequired,
    LazyLoadingNotApplicable,
    LazyLoadingTooExpensive,
    SolvPolicy,
    capability_lookup_names,
    dependency_capabilities,
)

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


def _provider_query_cost(capabilities):
    """The number of provider lookups these capabilities issue against one source.

    A name batch is one statement; path capabilities share one provides lookup and one file scan.
    """
    paths = sum(1 for capability in capabilities if capability.startswith("/"))
    names = len(capabilities) - paths
    batches = (names + PROVIDER_BATCH_SIZE - 1) // PROVIDER_BATCH_SIZE if names else 0
    return batches + (2 if paths else 0)


def _source_full_load_units(source):
    """The work units a full load of this source costs, or None when it cannot be estimated."""
    repo_version = getattr(source, "repo_version", None)
    counts = getattr(repo_version, "counts", None)
    if counts is None:
        return None
    rows = dict(counts.filter(count_type="P").values_list("content_type", "count"))
    packages = rows.get(models.Package.get_pulp_type())
    if packages is None:
        content_ids = getattr(repo_version, "content_ids", None)
        return len(content_ids) if content_ids is not None else None
    modules = rows.get(models.Modulemd.get_pulp_type(), 0) + rows.get(
        models.ModulemdDefaults.get_pulp_type(), 0
    )
    return packages + modules


class WorkBudget:
    """Cost allowance for a lazy attempt, measured in the work a full load would spend.

    A loaded package or module row costs one unit, the same rate the full-load estimate
    counts them at. Provider queries are weighted into the same units, so the decision does
    not depend on wall clock time.
    """

    # A provider lookup is a round trip plus query planning; a load is one row conversion.
    # Real resolves measure ~3-5 ms per lookup against ~0.5-1 ms per loaded row, so a lookup
    # costs several rows. Price it at the conservative end: the abort has to come early enough
    # that exploration abandoned part-way costs less than the full load it falls back to.
    QUERY_WEIGHT = 20

    def __init__(self, full_units, prior_spent=0):
        self.full_units = full_units
        self.spent = prior_spent
        self.queries = 0

    def add_units(self):
        self.spent += 1

    def add_queries(self, count):
        self.queries += count
        self.spent += count * self.QUERY_WEIGHT

    def affordable(self, queries=0):
        return self.spent + queries * self.QUERY_WEIGHT <= self.full_units

    def ensure(self, phase, queries=0):
        projected = self.spent + queries * self.QUERY_WEIGHT
        if projected > self.full_units:
            raise LazyLoadingTooExpensive(
                phase, spent=self.spent, projected=projected, budget=self.full_units
            )


class DependencyResolver:
    """Compute the dependency closure of a selection and map it back to repository units.

    With full sources the whole versions are loaded and a single solve runs. With a selection
    source or an installed index, the installed set and the missing providers are filled in
    on demand, so the pool scales with the closure instead of the repository size.
    """

    # Each solver round can reveal capabilities outside the closure; deeper chains use a full load.
    MAX_ITERATIONS = 20
    MAX_LAZY_CAPABILITIES = 1000
    # Batched provider lookups made exploring a closure cheap, so these bound a pathological
    # fan-out rather than the typical attempt; the work budget decides when to stop.
    MAX_LAZY_EXPANDED_CAPABILITIES = 5000
    MAX_LAZY_EXPANDED_UNITS = 5000
    MAX_LAZY_INSTALLED_CAPABILITIES = 2000
    MAX_FILELIST_RETRY_CAPABILITIES = 500
    # The retry reloads every installed provider with its filelist, so bound what it would reload.
    MAX_FILELIST_RETRY_UNITS = 500
    MAX_LAZY_NAME_GROUPS = 2000
    MAX_LAZY_NAME_GROUP_UNITS = 5000

    def __init__(
        self, candidates, installed, focus_installed=True, installed_files=False, prior_spend=0
    ):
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
        self._budget = None
        if self.lazy:
            full_units = self._full_load_units()
            if full_units:
                self._budget = WorkBudget(full_units, prior_spent=prior_spend)

    @property
    def spent(self):
        """The work units spent by this attempt, for a follow-up attempt's budget."""
        return self._budget.spent if self._budget is not None else 0

    def _full_load_units(self):
        """The work units a full load of every source and destination would spend."""
        total = 0
        for source in [source for _, source in self.candidates] + list(self.installed):
            units = _source_full_load_units(source)
            if units is None:
                return None
            total += units
        return total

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
        if self._budget is not None:
            self._budget.ensure("selection load")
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
        if self._budget is not None:
            self._budget.add_units()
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
        queries = 0
        if self._budget is not None:
            queries = sum(
                _provider_query_cost(names) + _provider_query_cost(paths)
                for source in self.installed
                if source.mode is not SourceMode.FULL
            )
            self._budget.ensure("installed prefetch", queries=queries)
            self._budget.add_queries(queries)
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
                    if self._budget is not None and not self._budget.affordable(queries=queries):
                        raise LazyLoadingNotApplicable(
                            "installed filelists needed for a large closure"
                        )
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
        if self._budget is not None:
            sources = sum(
                1 for _, source in self.candidates if source.mode is not SourceMode.FULL
            ) + sum(1 for source in self.installed if source.mode is not SourceMode.FULL)
            queries = ((len(pending) + PROVIDER_BATCH_SIZE - 1) // PROVIDER_BATCH_SIZE) * sources
            self._budget.ensure("name groups", queries=queries)
            self._budget.add_queries(queries)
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
            for unit in source.units_named(pending, with_files=True):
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

        Path capabilities are deferred to the end of the round: a file scan reads the whole
        version, so one scan per source answers every path the round discovered.
        """
        queue = deque(names)
        while queue:
            pending_paths = {}
            while queue:
                batch = self._take_capabilities(queue)
                for start in range(0, len(batch), PROVIDER_BATCH_SIZE):
                    chunk = batch[start : start + PROVIDER_BATCH_SIZE]
                    names_chunk = [c for c in chunk if not c.startswith("/")]
                    paths = [c for c in chunk if c.startswith("/")]
                    if names_chunk:
                        self._charge_queries(names_chunk)
                    for repo_name, source in self.candidates:
                        if source.mode is SourceMode.FULL:
                            continue
                        if paths:
                            pending_paths.setdefault((repo_name, source), set()).update(paths)
                        if names_chunk:
                            self._add_expanded(source, names_chunk, repo_name, queue)
            for (repo_name, source), paths in pending_paths.items():
                self._charge_queries(sorted(paths), sources=[source])
                self._add_expanded(source, sorted(paths), repo_name, queue)

    def _charge_queries(self, capabilities, sources=None):
        """Charge the provider lookups this batch issues, aborting when the budget cannot pay."""
        if self._budget is None:
            return
        if sources is None:
            sources = [source for _, source in self.candidates]
        queries = sum(
            _provider_query_cost(capabilities)
            for source in sources
            if source.mode is not SourceMode.FULL
        )
        self._budget.ensure("expansion", queries=queries)
        self._budget.add_queries(queries)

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
