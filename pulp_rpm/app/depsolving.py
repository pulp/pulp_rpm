import collections
import logging
import platform
import re
from dataclasses import dataclass
from uuid import UUID

import solv
from django.conf import settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PackageUnit:
    """The package fields dependency solving needs, detached from the database row."""

    pk: UUID
    name: str
    epoch: str
    version: str
    release: str
    arch: str
    provides: tuple = ()
    requires: tuple = ()
    files: tuple = ()

    @classmethod
    def from_row(cls, row):
        return cls(*row)


@dataclass(frozen=True)
class ModuleUnit:
    """A modulemd or modulemd-defaults row, kept as the dict the converters expect."""

    pk: UUID
    kind: str  # "modulemd" or "defaults"
    data: dict


class LazyLoadingNotApplicable(Exception):
    """The selection cannot be solved from a partial pool; fall back to a full load."""


class LazyLoadingTooExpensive(LazyLoadingNotApplicable):
    """The lazy attempt reached the cost of the full load; abandon it at this phase."""

    def __init__(self, phase, *, spent, projected, budget):
        super().__init__(
            "lazy load abandoned at {}: {} work units spent, {} projected, {} available".format(
                phase, spent, projected, budget
            )
        )
        self.phase = phase
        self.spent = spent
        self.projected = projected
        self.budget = budget


class InstalledFilelistsRequired(Exception):
    """A path dependency needs installed filelists; retry the lazy solve with them."""


_RICH_DEPENDENCY_OPERATORS = {"with", "and", "or", "if", "unless", "without", "else"}
_COMPARISON_CHARS = frozenset("<>=!")

_ARCH_ALIASES = {
    "x86-64": "x86_64",
    "x86-32": "i686",
    "aarch-64": "aarch64",
    "ppc-64": "ppc64",
    "ppc-64p7": "ppc64p7",
    "ppc-64le": "ppc64le",
    "s390-64": "s390x",
}
_PAREN_CAPABILITY = re.compile(r"^(?P<base>[^()\s]+)\((?P<arch>[^()\s]+)\)$")


def _normalized_arch(arch):
    return _ARCH_ALIASES.get(arch, arch).replace("-", "_")


_KNOWN_ARCHES = {
    _normalized_arch(arch)
    for arch in (
        platform.machine(),
        "noarch",
        "src",
        "nosrc",
        "x86_64",
        "i386",
        "i486",
        "i586",
        "i686",
        "athlon",
        "aarch64",
        "armv6hl",
        "armv7hl",
        "armv7l",
        "ppc",
        "ppc64",
        "ppc64le",
        "ppc64p7",
        "s390",
        "s390x",
        "ia64",
        "riscv64",
    )
}


def is_rich_dependency(dependency):
    """Whether the dependency is an RPM rich (boolean) expression."""
    return bool(dependency) and dependency.startswith("(")


def is_resolvable_capability(dependency):
    """Whether a dependency can be looked up from the database."""
    if not dependency or is_rich_dependency(dependency):
        return False
    return not any(word in _RICH_DEPENDENCY_OPERATORS for word in dependency.split())


def capability_name(dependency):
    """The capability name of a dependency such as ``bash >= 5.1``."""
    return dependency.split()[0]


def _rich_words(text):
    """Split the inside of a rich dependency into words, or return None if unbalanced.

    Parentheses that open a nested group are structural; parentheses inside a capability
    (``perl(Foo)``, ``crate(foo/default)``) stay part of the word.
    """
    words = []
    depth = 0
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in " \t,\n":
            index += 1
            continue
        if char == "(":
            depth += 1
            index += 1
            continue
        if char == ")":
            depth -= 1
            if depth < 0:
                return None
            index += 1
            continue
        word = []
        balance = 0
        while index < length:
            char = text[index]
            if char == "(":
                balance += 1
                word.append(char)
                index += 1
            elif char == ")":
                if balance:
                    balance -= 1
                    word.append(char)
                    index += 1
                else:
                    break
            elif char in " \t,\n" and not balance:
                break
            else:
                word.append(char)
                index += 1
        if balance:
            return None
        if word:
            words.append("".join(word))
    if depth:
        return None
    return words


def rich_operand_leaves(dependency):
    """The leaf capability names of a rich dependency, or None if it cannot be parsed.

    Every operand is returned because the closure must make all of them available; libsolv
    applies the boolean semantics. Over-accepting a malformed chain only adds providers.
    """
    if not is_rich_dependency(dependency):
        return None
    text = dependency.strip()
    if not text.endswith(")"):
        return None
    words = _rich_words(text[1:-1])
    if words is None:
        return None

    leaves = []
    expect_operand = True
    expect_version = False
    for word in words:
        if expect_version:
            expect_version = False
            expect_operand = False
            continue
        if word in _RICH_DEPENDENCY_OPERATORS:
            if expect_operand:
                return None
            expect_operand = True
            continue
        if set(word) <= _COMPARISON_CHARS:
            if expect_operand:
                return None
            expect_version = True
            continue
        if not word.strip("()"):
            return None
        leaves.append(word)
        expect_operand = False
    if expect_operand or expect_version or not leaves:
        return None
    return tuple(dict.fromkeys(leaves))


def dependency_capabilities(dependency):
    """The leaf capabilities of a dependency, or None if it cannot be parsed."""
    if not dependency:
        return ()
    if is_rich_dependency(dependency):
        return rich_operand_leaves(dependency)
    if not is_resolvable_capability(dependency):
        return None
    name = capability_name(dependency)
    return (name,) if name else ()


def capability_lookup_names(capability):
    """The capabilities to query for a dependency capability.

    Arch-qualified capabilities (``glibc(x86-64)``, ``foo.i686``) are also satisfied by the
    implicit ``name.arch`` provide, which is not stored in the provides column; query the base
    name as well. Extra providers are a safe superset of what a full solve considers.
    """
    names = {capability}
    if not capability:
        return names
    match = _PAREN_CAPABILITY.match(capability)
    if match:
        if _normalized_arch(match.group("arch")) in _KNOWN_ARCHES:
            names.add(match.group("base"))
        return names
    base, dot, suffix = capability.rpartition(".")
    if dot and _normalized_arch(suffix) in _KNOWN_ARCHES:
        names.add(base)
    return names


# The name for the repo inside libsolv which represents the combined set of target/destination
# repositories. Libsolv only supports one "installed" repo at a time, therefore we need to
# combine them and determine what units actually go where afterwards.
COMBINED_TARGET_REPO_NAME = "combined_target_repo"

# Constants for loading data from the database.
MODULE_FIELDS = [
    "pk",
    "name",
    "stream",
    "version",
    "context",
    "arch",
    "dependencies",
    "artifacts",
]

MODULE_DEFAULTS_FIELDS = [
    "pk",
    "module",
    "stream",
]


def parse_nevra(name):
    """Parse NEVRA.

    Original from Pulp 2.

    Args:
        name (str): NEVR "jay-3:3.10-4.fc3.x86_64"

    Returns: (tuple) Parsed NEVR (name: str, epoch: int, version: str, release: str, arch: str)
    """
    if name.count(".") < 1:
        raise ValueError("failed to parse nevra '%s' not a valid nevra" % name)

    arch_dot_pos = name.rfind(".")
    arch = name[arch_dot_pos + 1 :]

    return parse_nevr(name[:arch_dot_pos]) + (arch,)


def parse_nevr(name):
    """Parse NEVR.

    Originally from Pulp 2.

    Args:
        name (str): NEVR "jay-3:3.10-4.fc3"

    Returns: (tuple) Parsed NEVR (name: str, epoch: int, version: str, release: str)
    """
    if name.count("-") < 2:  # release or name is missing
        raise ValueError("failed to parse nevr '%s' not a valid nevr" % name)

    release_dash_pos = name.rfind("-")
    release = name[release_dash_pos + 1 :]
    name_epoch_version = name[:release_dash_pos]
    name_dash_pos = name_epoch_version.rfind("-")
    package_name = name_epoch_version[:name_dash_pos]

    epoch_version = name_epoch_version[name_dash_pos + 1 :].split(":")
    if len(epoch_version) == 1:
        epoch = 0
        version = epoch_version[0]
    elif len(epoch_version) == 2:
        epoch = int(epoch_version[0])
        version = epoch_version[1]
    else:
        # more than one ':'
        raise ValueError("failed to parse nevr '%s' not a valid nevr" % name)

    return package_name, epoch, version, release


def libsolv_formatted_evr(epoch, version, release):
    """Create an epoch-version-release string from the separate values.

    Pulp stores epoch-version-release separately, libsolv uses them together.
    Convert from Pulp separate values to a combined EVR formatted as libsolv expects.
    """
    # This function is sometimes used with dependencies, not just packages we know full details
    # about. So if there's no specific EVR information, we need to set EVR to None.
    if version is None:
        return None

    return "{}{}{}".format(
        "{}:".format(epoch) if epoch else "", version, "-{}".format(release) if release else ""
    )


def rpm_to_solvable(solv_repo, unit):
    """Convert a Pulp RPM dict to a libsolv solvable.

    Args:
        solv_repo (solv.Repo): The libsolv repository the unit is being created in.
        unit (dict): The unit being converted.

    Returns:
        (solv.Solvable) The solvable created.

    """
    solvable = solv_repo.add_solvable()

    def rpm_filelist_conversion(solvable, unit):
        """A specific, rpm-unit-type filelist attribute conversion."""
        repodata = solv_repo.first_repodata()

        for file_repr in unit.files:
            # file_repr = e.g. (None, '/usr/bin/', 'bash')
            file_dir = file_repr[1]
            file_name = file_repr[2]
            if not file_dir:
                # https://github.com/openSUSE/libsolv/issues/397
                continue
            dirname_id = repodata.str2dir(file_dir)
            repodata.add_dirstr(solvable.id, solv.SOLVABLE_FILELIST, dirname_id, file_name)

    def rpm_basic_deps(solvable, name, evr, arch):
        # Prv: $n . $a = $evr
        pool = solvable.repo.pool
        name_id = pool.str2id(name)
        evr_id = pool.str2id(evr)
        arch_id = pool.str2id(arch)
        rel = pool.rel2id(name_id, arch_id, solv.REL_ARCH)
        rel = pool.rel2id(rel, evr_id, solv.REL_EQ)
        solvable.add_deparray(solv.SOLVABLE_PROVIDES, rel)

    solvable.name = unit.name

    evr = libsolv_formatted_evr(unit.epoch, unit.version, unit.release)
    solvable.evr = evr

    arch = unit.arch or "noarch"
    solvable.arch = arch

    for attribute_name in ("requires", "provides"):
        for depunit in getattr(unit, attribute_name):
            rpm_dependency_conversion(solvable, depunit, attribute_name)

    rpm_filelist_conversion(solvable, unit)
    rpm_basic_deps(solvable, unit.name, evr, arch)

    return solvable


def rpm_dependency_conversion(solvable, unit, attr_name, dependency_key=None):
    """Set the solvable dependencies.

    The dependencies of a unit are stored as a list of dictionaries,
    containing following values:
            name: <unit name> or a rich dep string; mandatory
            version: version of the dependency; optional
            epoch: epoch of the dependency; optional
            release: release of the dependency; optional
            flags: AND/OR; optional; if missing meaning by default AND

    These values are parsed by librpm.
    There are two cases how libsolv addresses the dependencies:

    * rich: the name of the dependency contains all required information:
        '(foo >= 1.0-3 AND bar != 0.9)'
        all the other attribute values are ignored

    * generic: the name, version, epoch, release and flags attributes
        are processed explicitly

    The dependency list is either of the provides, requires or the weak
    dependencies, the current case being stored under self.attr_name.

    Libsolv tracks a custom Dep object to represent a dependency of a
    solvable object; these are created in the pool object:

        dependency = pool.Dep('foo')

    The relationship to the solvable is tracked by a Rel pool object:

        relationship = pool.Rel(solv.REL_AND, pool.Dep(evr))

    where the evr is the 'epoch:version-release' string. The relationship
    is then recorded on the solvable explicitly by:

        solvable.add_deparray(solv.SOLVABLE_PROVIDES, relationship)

    If no explict relationship is provided in the flags attribute,
    the dependency can be used directly:

        solvable.add_deparray(solv.SOLVABLE_PROVIDES, dependency)

    Args:
        solvable (solvable): a libsolv solvable object
        unit (dict): the content unit to get the dependencies from

    """
    unit_name = unit[0]
    unit_flags = unit[1]
    unit_evr = libsolv_formatted_evr(unit[2], unit[3], unit[4])

    # e.g SOLVABLE_PROVIDES, SOLVABLE_REQUIRES...
    keyname = dependency_key or getattr(solv, "SOLVABLE_{}".format(attr_name.upper()))
    pool = solvable.repo.pool
    if unit_name.startswith("("):
        # the Rich/Boolean dependencies have just the 'name' attribute
        # this is always in the form: '(foo >= 1.2 with foo < 2.0)'
        dep = pool.parserpmrichdep(unit_name)
    else:
        # generic dependencies provide at least a solvable name
        dep = pool.Dep(unit_name)
        if unit_flags:
            # in case the flags unit attribute is populated, use it as
            # a solv.Rel object to denote solvable--dependency
            # relationship dependency in this case is a relationship
            # towards the dependency made from the 'flags', e.g:
            # solv.REL_EQ, and the evr fields
            if unit_flags == "EQ":
                rel_flags = solv.REL_EQ
            elif unit_flags == "LT":
                rel_flags = solv.REL_LT
            elif unit_flags == "GT":
                rel_flags = solv.REL_GT
            elif unit_flags == "LE":
                rel_flags = solv.REL_EQ | solv.REL_LT
            elif unit_flags == "GE":
                rel_flags = solv.REL_EQ | solv.REL_GT
            else:
                raise ValueError("Unsupported dependency flags %s" % unit_flags)
            dep = dep.Rel(rel_flags, pool.Dep(unit_evr))
    # register the constructed solvable dependency
    solvable.add_deparray(keyname, dep)


def module_to_solvable(solv_repo, unit, nevra_index=None):
    """Convert a Pulp Module in dict representation to a libsolv solvable.

    Args:
        solv_repo (solv.Repo): The repository the unit is being added into
        unit (pulp_rpm.plugins.models.Model): The unit being converted
        nevra_index (dict): Optional index of NEVRA -> RPM solvables, used instead of matchdepid.

    Returns: (solv.Solvable) The solvable created.
    """
    solvable = solv_repo.add_solvable()
    pool = solvable.repo.pool

    def module_solvable_name(unit):
        """
        Create a solvable name from module attributes.

        e.g. module:<name>:<stream>:<version>:<context>
        """
        return "module:{name}:{stream}:{version!s}:{context}".format(
            name=unit.get("name"),
            stream=unit.get("stream"),
            version=unit.get("version"),
            context=unit.get("context"),
        )

    def module_basic_deps(pool, solvable, solvable_name, name, stream, version, arch):
        """
        Create the basic module `Provides:` relations.
        """
        # Prv: module:$n:$s:$v:$c . $a
        solvable.nsvca_rel = pool.rel2id(
            pool.str2id(solvable_name), pool.str2id(arch), solv.REL_ARCH
        )
        solvable.add_deparray(solv.SOLVABLE_PROVIDES, solvable.nsvca_rel)

        # Prv: module()
        dep = pool.Dep("module()")
        solvable.add_deparray(solv.SOLVABLE_PROVIDES, dep)

        # Prv: module($n)
        dep_n = pool.Dep("module({})".format(name))
        solvable.add_deparray(solv.SOLVABLE_PROVIDES, dep_n)

        # Prv: module($n:$s)
        dep_ns = pool.Dep("module({}:{})".format(name, stream))
        solvable.add_deparray(solv.SOLVABLE_PROVIDES, dep_ns)

        # Prv: module($n:$s) = $v
        dep_ns_v = dep_n.Rel(solv.REL_EQ, pool.Dep(str(version)))
        solvable.add_deparray(solv.SOLVABLE_PROVIDES, dep_ns_v)

    def module_artifacts_conversion(pool, module_solvable, name, evr, arch, key=None):
        # propagate Req: module:$n:$s:$v:$c . $a to the modular RPM i.e
        # make the rpm require this module
        targets = None
        if nevra_index is not None and key is not None:
            targets = nevra_index.get(key, ())
        if targets is None:
            name_id = pool.str2id(name)
            evr_id = pool.str2id(evr)
            arch_id = pool.str2id(arch)

            # $n.$a = $evr
            rel = pool.rel2id(name_id, arch_id, solv.REL_ARCH)
            rel = pool.rel2id(rel, evr_id, solv.REL_EQ)
            selection = pool.matchdepid(
                rel,
                solv.SOLVABLE_NAME | solv.SOLVABLE_ARCH | solv.SOLVABLE_EVR,
                solv.SOLVABLE_PROVIDES,
            )
            targets = selection.solvables()

        modular = None
        for rpm_solvable in targets:
            # Make the artifact require this module
            rpm_solvable.add_deparray(solv.SOLVABLE_REQUIRES, module_solvable.nsvca_rel)
            # Provide: modular-package()
            if modular is None:
                modular = pool.Dep("modular-package()")
            rpm_solvable.add_deparray(solv.SOLVABLE_PROVIDES, modular)

    solvable_name = module_solvable_name(unit)
    solvable.name = solvable_name
    solvable.evr = ""

    arch = unit.get("arch", "noarch")
    solvable.arch = arch

    name = unit.get("name")
    stream = unit.get("stream")
    version = unit.get("version")

    module_basic_deps(pool, solvable, solvable_name, name, stream, version, arch)

    for artifact in unit.get("artifacts", []):
        nevra_tuple = parse_nevra(artifact)
        artifact_name = nevra_tuple[0]
        artifact_epoch = nevra_tuple[1]
        artifact_version = nevra_tuple[2]
        artifact_release = nevra_tuple[3]
        artifact_arch = nevra_tuple[4] if nevra_tuple[4] else "noarch"
        artifact_evr = libsolv_formatted_evr(artifact_epoch, artifact_version, artifact_release)

        key = (
            artifact_name,
            int(artifact_epoch or 0),
            artifact_version,
            artifact_release,
            artifact_arch,
        )
        module_artifacts_conversion(
            pool, solvable, artifact_name, artifact_evr, artifact_arch, key=key
        )

    module_dependencies_conversion(pool, solvable, unit.get("dependencies", []))

    return solvable


def module_dependencies_conversion(pool, module_solvable, dependency_list):
    """
    Process the module dependency list.

    So for example for following input:
        dependency_list = [{'gtk': ['1'], 'foo': ['1']}]

    The resulting solv.Dep expression will be:
        ((module(gtk) with module(gtk:1)) and (module(foo) with module(foo:1)))

    This Dep expression is then applied to the REQUIRES: deparray of the module solvable.

    Args:
        pool (solv.Pool): The libsolv pool that owns the module
        module_solvable (solv.Solvable): A solvable representing the module
        dependency_list (list): List of dictionaries representing modulemd dependency data.
    """
    # A near exact copy of the algorithm here:
    # https://pagure.io/fm-orchestrator/blob/db03f0a7f530cc2bf2f8971f085a9e6b71595d70/f/
    # module_build_service/mmd_resolver.py#_53

    def stream_dep(name, stream):
        """
        Create a libsolv Dep from a name and stream.

        Every name:stream combination from dict in `deps` list is expressed as `solv.Dep`
        instance and is represented internally in solv with "module(name:stream)".
        This is parallel to RPM-world "Provides: perl(foo)" or "Requires: perl(foo)",
        but in this method, we are only constructing the condition after the "Provides:"
        or "Requires:". This method creates such solve.Dep().
        """
        return pool.Dep("module({}:{})".format(name, stream))

    def dep_or_rel(dep, op, rel):
        """
        Helper method for creating reps and relational deps.

        There are relations between modules in `deps`. For example:
          deps = [{'gtk': ['1'], 'foo': ['1']}]" means "gtk:1 and foo:1" are both required.
          deps = [{'gtk': ['1', '2']}"] means "gtk:1 or gtk:2" are required.

        This method helps creating such relations using following syntax:
          dep_or_rel(solv.Dep, solve.REL_OR, stream_dep(name, stream))
          dep_or_rel(solv.Dep, solve.REL_AND, stream_dep(name, stream))
          dep_or_rel(solv.Dep, solve.REL_WITH, stream_dep(name, stream))
          dep_or_rel(solv.Dep, solve.REL_WITHOUT, stream_dep(name, stream))
        """
        return dep.Rel(op, rel) if dep is not None else rel

    # Check each dependency dict in dependency_list and generate the solv requirements.
    reqs = None
    for dep_dict in dependency_list:
        require = None
        if "requires" not in dep_dict:
            continue

        dep_dict = dep_dict["requires"]

        for name, streams in dep_dict.items():
            if name == "platform":
                # no need to fake the platform (streams) later on
                continue

            # The req_pos will store solv.Dep expression for "positive" requirements.
            # That is the case of 'gtk': ['1', '2'].
            # The req_neg will store negative requirements like 'gtk': ['-1', '-2'].
            req_pos = req_neg = None

            # For each stream in `streams` for this dependency, generate the
            # module(name:stream) solv.Dep and add REL_OR relations between them.
            for stream in streams:
                stream = str(stream)
                if stream.startswith("-"):
                    req_neg = dep_or_rel(req_neg, solv.REL_OR, stream_dep(name, stream[1:]))
                else:
                    req_pos = dep_or_rel(req_pos, solv.REL_OR, stream_dep(name, stream))

            # Generate the module(name) solv.Dep.
            req = pool.Dep("module({})".format(name))

            # Use the REL_WITH for positive requirements and REL_WITHOUT for negative
            # requirements.
            if req_pos is not None:
                req = req.Rel(solv.REL_WITH, req_pos)
            elif req_neg is not None:
                req = req.Rel(solv.REL_WITHOUT, req_neg)

            # And in the end use AND between the last name:[streams] and the current one.
            require = dep_or_rel(require, solv.REL_AND, req)

        # NOTE: In the original algorithm, this was an OR operation. We don't want only one
        # set of deps (for one platform), we want the deps for all platforms. Hence, solv.REL_AND.
        reqs = dep_or_rel(reqs, solv.REL_AND, require)

    module_solvable.add_deparray(solv.SOLVABLE_REQUIRES, reqs)


def module_defaults_unit_to_solvable(solv_repo, unit):
    """Convert a Pulp Module Default dict to a libsolv solvable.

    Args:
        solv_repo (solv.Repo): The repository the unit is being added into.
        unit (pulp_rpm.plugins.models.Model): The unit being converted.

    Returns: (solv.Solvable) The solvable created.
    """
    solvable = solv_repo.add_solvable()
    solvable.evr = ""
    # a module default has no arch, use 'noarch'
    solvable.arch = "noarch"

    name = unit.get("module")
    stream = unit.get("stream")

    solvable.name = "module-default:{}".format(name)

    pool = solvable.repo.pool

    def module_defaults_basic_deps(solvable, name, stream):
        """
        Links a module and its default with dependencies.
        """
        # we are making all modules require the module-default regardless of they are default
        # since the module-default can cary profile information
        module_depid = pool.Dep("module({})".format(name), 0)

        module_default_depid = pool.Dep(solvable.name)
        if not module_depid:
            return

        # tell libsolv that this solvable provides the module-default for the module name
        solvable.add_deparray(solv.SOLVABLE_PROVIDES, module_default_depid)

        for module in pool.whatprovides(module_depid):
            # module default metadata doesn't have to specify a stream, we only want to make
            # module:name:stream:{ver}:{ctx} provide the default when it does. However, in either
            # case we want the modules to require the module-default because it can carry
            # important profile information.
            if stream:
                # mark the related module so it can be queried as
                # '(module() with module-default())' i.e such that it's easy visible through
                # a pool.whatprovides that it has a default
                module.add_deparray(solv.SOLVABLE_PROVIDES, pool.Dep("module-default()"))

        # Note: Since we're copying the module default metadata as-is without modification or
        # regeneration, that means that "profiles" may be copied for streams that do not exist.
        # We think this is probably OK but if it is not, the solution is to "require" all streams
        # for which a profile exists.

    module_defaults_basic_deps(solvable, name, stream)

    return solvable


class UnitSolvableMapping:
    """Map libsolv solvables to Pulp units and repositories.

    Translate between what libsolv understands, solvable IDs in a pool, and what Pulp understands,
    units and repositories.
    """

    def __init__(self):
        """Mapping Init."""
        # Stores data in the form (pulp_unit_id, pulp_repo_id): solvable
        self._mapping_unit_to_solvable = {}
        # Stores data in the form solvable_id: (pulp_unit_id, pulp_repo_id)
        self._mapping_solvable_to_unit = {}
        # Stores data in the form pulp_repo_id: libsolv_repo_id
        self._mapping_repos = {}

    def register(self, unit_id, solvable, repo_id):
        """Store the matching of a unit-repo pair to a solvable inside of the mapping."""
        if not self.get_repo(str(repo_id)):
            raise ValueError(
                "Attempting to register unit {} to unregistered repo {}".format(unit_id, repo_id)
            )

        self._mapping_solvable_to_unit.setdefault(solvable.id, (unit_id, repo_id))
        self._mapping_unit_to_solvable.setdefault((unit_id, repo_id), solvable)

        logger.debug("Loaded unit %s, %s as %s", unit_id, solvable, repo_id)

    def register_repo(self, repo_id, libsolv_repo):
        """Store the repo (Pulp) - repo (libsolv) pair."""
        return self._mapping_repos.setdefault(str(repo_id), libsolv_repo)

    def get_repo(self, repo_id):
        """Return the repo from the mapping."""
        return self._mapping_repos.get(repo_id)

    def get_unit_id(self, solvable):
        """Get the (unit, repo_id) pair for a given solvable."""
        return self._mapping_solvable_to_unit.get(solvable.id)

    def get_solvable(self, unit_id, repo_id):
        """Fetch the libsolv solvable associated with a unit-repo pair."""
        return self._mapping_unit_to_solvable.get((unit_id, repo_id))

    def get_repo_units(self, repo_id):
        """Get back unit ids of all units that were in a repo based on the mapping."""
        return set(
            unit_id
            for (unit_id, unit_repo_id) in self._mapping_unit_to_solvable.keys()
            if unit_repo_id == repo_id
        )

    def get_units_from_solvables(self, solvables):
        """Map a list of solvables into their Pulp units, keyed by the repo they came from."""
        repo_unit_map = collections.defaultdict(set)
        for solvable in solvables:
            unit_id, repo_id = self.get_unit_id(solvable)
            repo_unit_map[repo_id].add(unit_id)

        return repo_unit_map


class SolvPolicy:
    """Owns the libsolv pool and turns unit additions into a solution."""

    def __init__(self):
        self._finalized = False
        self._pool = solv.Pool()
        self._pool.setarch()  # prevent https://github.com/openSUSE/libsolv/issues/267
        self._pool.set_flag(solv.Pool.POOL_FLAG_IMPLICITOBSOLETEUSESCOLORS, 1)
        self.mapping = UnitSolvableMapping()
        self._repos = []
        self._nevra_index = {}
        self._module_artifacts = {}

    def repo(self, repo_name):
        """The libsolv repo for a Pulp repository version, created on first use."""
        repo = self.mapping.get_repo(repo_name)
        if repo is None:
            repo = self._pool.add_repo(repo_name)
            self.mapping.register_repo(repo_name, repo)
            self._repos.append(repo)
        return repo

    def add(self, unit, repo_name):
        """Add a package or module unit to the pool under its repository version."""
        repo = self.repo(repo_name)
        if self.mapping.get_solvable(unit.pk, repo_name) is not None:
            return
        if repo.first_repodata() is None:
            repo.add_repodata()
        if isinstance(unit, ModuleUnit):
            if unit.kind == "modulemd":
                solvable = module_to_solvable(repo, unit.data, nevra_index=self._nevra_index)
                self._remember_module_artifacts(unit.data, solvable)
            else:
                solvable = module_defaults_unit_to_solvable(repo, unit.data)
        else:
            solvable = rpm_to_solvable(repo, unit)
            self._nevra_index.setdefault(
                (
                    unit.name,
                    int(unit.epoch or 0),
                    unit.version,
                    unit.release,
                    unit.arch or "noarch",
                ),
                [],
            ).append(solvable)
            self._attach_module_requires(solvable, unit)
        self.mapping.register(unit.pk, solvable, repo_name)
        self._finalized = False

    def _remember_module_artifacts(self, data, solvable):
        """Index a module's artifacts so packages materialized later can require it."""
        module_rel = self._pool.rel2id(
            self._pool.str2id(solvable.name), self._pool.str2id(solvable.arch), solv.REL_ARCH
        )
        for artifact in data.get("artifacts", ()):
            name, epoch, version, release, arch = parse_nevra(artifact)
            key = (name, int(epoch or 0), version, release, arch or "noarch")
            self._module_artifacts.setdefault(key, []).append(module_rel)

    def _attach_module_requires(self, solvable, unit):
        matches = self._module_artifacts.get(
            (unit.name, int(unit.epoch or 0), unit.version, unit.release, unit.arch or "noarch")
        )
        if not matches:
            return
        modular = self._pool.Dep("modular-package()")
        for module_rel in matches:
            solvable.add_deparray(solv.SOLVABLE_REQUIRES, module_rel)
            solvable.add_deparray(solv.SOLVABLE_PROVIDES, modular)

    def create_whatprovides(self):
        self._pool.createwhatprovides()

    def finalize(self):
        """Build the indexes a solve needs, with the installed set in place."""
        for repo in self._repos:
            repo.internalize()
        installed = self.mapping.get_repo(COMBINED_TARGET_REPO_NAME)
        if installed is not None:
            self._pool.installed = installed
        self._pool.addfileprovides()
        self.create_whatprovides()
        self._finalized = True

    def install_jobs(self, selected):
        """Install jobs for the explicitly selected units, keyed by repository version name."""
        flags = solv.Job.SOLVER_INSTALL | solv.Job.SOLVER_SOLVABLE
        jobs = []
        for repo_name, pks in selected.items():
            for pk in pks:
                solvable = self.mapping.get_solvable(pk, repo_name)
                if solvable is None:
                    continue
                if solvable.name.startswith("module:"):
                    module_dep = self._pool.rel2id(
                        self._pool.str2id(solvable.name),
                        self._pool.str2id(solvable.arch),
                        solv.REL_ARCH,
                    )
                    jobs.append(self._pool.Job(flags, solvable.id))
                    for artifact in self._pool.whatcontainsdep(solv.SOLVABLE_REQUIRES, module_dep):
                        jobs.append(self._pool.Job(flags, artifact.id))
                else:
                    jobs.append(self._pool.Job(flags, solvable.id))
        return jobs

    def solve(self, jobs, focus_installed):
        """Solve the jobs, preferring versions already in the installed set."""
        assert self._finalized, "The solver must be finalized before solving"
        solver = self._pool.Solver()
        solver.set_flag(solv.Solver.SOLVER_FLAG_FOCUS_INSTALLED, int(focus_installed))
        if not focus_installed:
            solver.set_flag(solv.Solver.SOLVER_FLAG_FOCUS_BEST, 1)
        return solver, solver.solve(jobs)

    @staticmethod
    def missing_capabilities(raw_problems):
        """Capabilities from solver problems that the pool does not provide."""
        missing = set()
        missing_rule_types = (
            solv.Solver.SOLVER_RULE_JOB_NOTHING_PROVIDES_DEP,
            solv.Solver.SOLVER_RULE_JOB_UNKNOWN_PACKAGE,
            solv.Solver.SOLVER_RULE_PKG_NOTHING_PROVIDES_DEP,
            solv.Solver.SOLVER_RULE_PKG_REQUIRES,
        )
        for problem in raw_problems:
            for rule in problem.findallproblemrules():
                infos = rule.allinfos()
                if not infos:
                    info = rule.info()
                    infos = [info] if info else []
                for info in infos:
                    if info.type in missing_rule_types and info.dep:
                        dependency = str(info.dep)
                        missing.add(
                            dependency
                            if is_rich_dependency(dependency)
                            else capability_name(dependency)
                        )
        return missing

    def result(self, solver, raw_problems, passthrough):
        """Map the solution back to Pulp unit pks, per repository version."""
        # The solver ignores problems and proceeds associating any new solvables; report the
        # "real" dependency issues (typically some variant of "can't find the package").
        dependency_warnings = self._build_warnings(raw_problems)
        if dependency_warnings:
            logger.warning(
                "Encountered problems solving dependencies, copy may be incomplete: {}".format(
                    ", ".join(dependency_warnings)
                )
            )

        transaction = solver.transaction()
        if settings.SOLVER_DEBUG_LOGS:
            write_solver_debug_data(solver, raw_problems, self.mapping, full=False)

        solved_units = self.mapping.get_units_from_solvables(set(transaction.newsolvables()))
        for repo_name, pks in passthrough.items():
            solved_units[repo_name] |= pks
        return solved_units

    @staticmethod
    def _build_warnings(problems):
        """Builds a list of 'warnable' depsolving errors.

        "install" problems aren't relevant to "is the repo-version resulting from this copy
        dependency-complete", so we choose to ignore them, as they only hide 'real'
        depsolving issues while alarming the user.
        """
        warn_on = [
            solv.Solver.SOLVER_RULE_JOB_NOTHING_PROVIDES_DEP,
            solv.Solver.SOLVER_RULE_JOB_UNKNOWN_PACKAGE,
            solv.Solver.SOLVER_RULE_PKG,
        ]
        warnings = []
        for problem in problems:
            for problem_rule in problem.findallproblemrules():
                for info in problem_rule.allinfos():
                    if info.type in warn_on:
                        warnings.append(str(info))
        return warnings


# Descriptions copied from the libsolv documentation
# https://github.com/openSUSE/libsolv/blob/master/doc/libsolv-bindings.txt
def write_solver_debug_data(solver, problems, mapping, full=False):
    """Dump the state of the solver including actions decided upon and problems encountered."""
    from pathlib import Path

    from pulpcore.plugin.models import Task

    debugdata_dir = Path("/var/tmp/pulp") / str(Task.current().pulp_id)
    debugdata_dir.mkdir(parents=True, exist_ok=True)
    logger.info("Writing solver debug data to {}".format(debugdata_dir))

    transaction = solver.transaction()
    summary_path = debugdata_dir / "depsolving_summary.txt"

    reason_desc_map = {
        solv.Solver.SOLVER_REASON_UNRELATED: (
            "SOLVER_REASON_UNRELATED",
            "The package status did not change as it was not related to any job.",
        ),
        solv.Solver.SOLVER_REASON_UNIT_RULE: (
            "SOLVER_REASON_UNIT_RULE",
            "The package was installed/erased/kept because of a unit rule, "
            "i.e. a rule where all literals but one were false.",
        ),
        solv.Solver.SOLVER_REASON_KEEP_INSTALLED: (
            "SOLVER_REASON_KEEP_INSTALLED",
            "The package was chosen when trying to keep as many packages installed as possible.",
        ),
        solv.Solver.SOLVER_REASON_RESOLVE_JOB: (
            "SOLVER_REASON_RESOLVE_JOB",
            "The decision happened to fulfill a job rule.",
        ),
        solv.Solver.SOLVER_REASON_UPDATE_INSTALLED: (
            "SOLVER_REASON_UPDATE_INSTALLED",
            "The decision happened to fulfill a package update request.",
        ),
        solv.Solver.SOLVER_REASON_RESOLVE: (
            "SOLVER_REASON_RESOLVE",
            "The package was installed to fulfill package dependencies.",
        ),
        solv.Solver.SOLVER_REASON_WEAKDEP: (
            "SOLVER_REASON_WEAKDEP",
            "The package was installed because of a weak dependency (Recommends or Supplements).",
        ),
        solv.Solver.SOLVER_REASON_RECOMMENDED: (
            "SOLVER_REASON_RECOMMENDED",
            "The package was installed because of a weak dependency (Recommends or Supplements).",
        ),
        solv.Solver.SOLVER_REASON_SUPPLEMENTED: (
            "SOLVER_REASON_SUPPLEMENTED",
            "The package was installed because of a weak dependency (Recommends or Supplements).",
        ),
    }

    rule_desc_map = {
        solv.Solver.SOLVER_RULE_UNKNOWN: (
            "SOLVER_RULE_UNKNOWN",
            "A rule of an unknown class. You should never encounter those.",
        ),
        solv.Solver.SOLVER_RULE_PKG: ("SOLVER_RULE_PKG", "A package dependency rule."),
        solv.Solver.SOLVER_RULE_UPDATE: (
            "SOLVER_RULE_UPDATE",
            "A rule to implement the update policy of installed packages. Every installed "
            "package has an update rule that consists of the packages that may replace the "
            "installed package.",
        ),
        solv.Solver.SOLVER_RULE_FEATURE: (
            "SOLVER_RULE_FEATURE",
            "Feature rules are fallback rules used when an update rule is disabled. They "
            "include all packages that may replace the installed package ignoring the update "
            "policy, i.e. they contain downgrades, arch changes and so on. Without them, the "
            "solver would simply erase installed packages if their update rule gets disabled.",
        ),
        solv.Solver.SOLVER_RULE_JOB: (
            "SOLVER_RULE_JOB",
            "Job rules implement the job given to the solver.",
        ),
        solv.Solver.SOLVER_RULE_DISTUPGRADE: (
            "SOLVER_RULE_DISTUPGRADE",
            "These are simple negative assertions that make sure that only packages are kept "
            "that are also available in one of the repositories.",
        ),
        solv.Solver.SOLVER_RULE_INFARCH: (
            "SOLVER_RULE_INFARCH",
            "Infarch rules are also negative assertions, they disallow the installation of "
            "packages when there are packages of the same name but with a better architecture.",
        ),
        solv.Solver.SOLVER_RULE_CHOICE: (
            "SOLVER_RULE_CHOICE",
            "Choice rules are used to make sure that the solver prefers updating to installing "
            "different packages when some dependency is provided by multiple packages with "
            "different names. The solver may always break choice rules, so you will not see them "
            "when a problem is found.",
        ),
        solv.Solver.SOLVER_RULE_LEARNT: (
            "SOLVER_RULE_LEARNT",
            "These rules are generated by the solver to keep it from running into the same "
            "problem multiple times when it has to backtrack. They are the main reason why "
            "a sat solver is faster than other dependency solver implementations.",
        ),
        # Special dependency rule types:
        solv.Solver.SOLVER_RULE_PKG_NOT_INSTALLABLE: (
            "SOLVER_RULE_PKG_NOT_INSTALLABLE",
            "This rule was added to prevent the installation of a package of an architecture "
            "that does not work on the system.",
        ),
        solv.Solver.SOLVER_RULE_PKG_NOTHING_PROVIDES_DEP: (
            "SOLVER_RULE_PKG_NOTHING_PROVIDES_DEP",
            "The package contains a required dependency which was not provided by any package.",
        ),
        solv.Solver.SOLVER_RULE_PKG_REQUIRES: (
            "SOLVER_RULE_PKG_REQUIRES",
            "Similar to SOLVER_RULE_PKG_NOTHING_PROVIDES_DEP, but in this case some packages "
            "provided the dependency but none of them could be installed due to other "
            "dependency issues.",
        ),
        solv.Solver.SOLVER_RULE_PKG_SELF_CONFLICT: (
            "SOLVER_RULE_PKG_SELF_CONFLICT",
            "The package conflicts with itself. This is not allowed by older rpm versions.",
        ),
        solv.Solver.SOLVER_RULE_PKG_CONFLICTS: (
            "SOLVER_RULE_PKG_CONFLICTS",
            "To fulfill the dependencies two packages need to be installed, but one of the "
            "packages contains a conflict with the other one.",
        ),
        solv.Solver.SOLVER_RULE_PKG_SAME_NAME: (
            "SOLVER_RULE_PKG_SAME_NAME",
            "The dependencies can only be fulfilled by multiple versions of a package, but "
            "installing multiple versions of the same package is not allowed.",
        ),
        solv.Solver.SOLVER_RULE_PKG_OBSOLETES: (
            "SOLVER_RULE_PKG_OBSOLETES",
            "To fulfill the dependencies two packages need to be installed, but one of the "
            "packages obsoletes the other one.",
        ),
        solv.Solver.SOLVER_RULE_PKG_IMPLICIT_OBSOLETES: (
            "SOLVER_RULE_PKG_IMPLICIT_OBSOLETES",
            "To fulfill the dependencies two packages need to be installed, but one of the "
            "packages has provides a dependency that is obsoleted by the other one. See the "
            "POOL_FLAG_IMPLICITOBSOLETEUSESPROVIDES flag.",
        ),
        solv.Solver.SOLVER_RULE_PKG_INSTALLED_OBSOLETES: (
            "SOLVER_RULE_PKG_INSTALLED_OBSOLETES",
            "To fulfill the dependencies a package needs to be installed that is obsoleted "
            "by an installed package. See the POOL_FLAG_NOINSTALLEDOBSOLETES flag.",
        ),
        solv.Solver.SOLVER_RULE_JOB_NOTHING_PROVIDES_DEP: (
            "SOLVER_RULE_JOB_NOTHING_PROVIDES_DEP",
            "The user asked for installation of a package providing a specific dependency, but "
            "no available package provides it.",
        ),
        solv.Solver.SOLVER_RULE_JOB_UNKNOWN_PACKAGE: (
            "SOLVER_RULE_JOB_UNKNOWN_PACKAGE",
            "The user asked for installation of a package with a specific name, but no available "
            "package has that name.",
        ),
        solv.Solver.SOLVER_RULE_JOB_PROVIDED_BY_SYSTEM: (
            "SOLVER_RULE_JOB_PROVIDED_BY_SYSTEM",
            "The user asked for the erasure of a dependency that is provided by the system "
            "(i.e. for special hardware or language dependencies), this cannot be done with "
            "a job.",
        ),
        solv.Solver.SOLVER_RULE_JOB_UNSUPPORTED: (
            "SOLVER_RULE_JOB_UNSUPPORTED",
            "The user asked for something that is not yet implemented, e.g. the installation "
            "of all packages at once.",
        ),
    }

    with summary_path.open("wt") as summary:
        print("Problems Encountered:", file=summary)
        print("=====================", file=summary)
        for problem in problems:
            print(str(problem), file=summary)
        print(file=summary)

        print("Packages transferred:", file=summary)
        print("=====================", file=summary)
        print(file=summary)

        for solvable in transaction.newsolvables():
            reason, rule = solver.describe_decision(solvable)

            print(
                "{name}-{evr}.{arch}".format(
                    name=solvable.name, evr=solvable.evr, arch=solvable.arch
                ),
                file=summary,
            )

            reason_name, reason_description = reason_desc_map[reason]
            unit_id, from_repo = mapping.get_unit_id(solvable)
            print(
                "    Pulp Content unit '{}' from repo '{}'".format(unit_id, from_repo), file=summary
            )
            print("    Reason: {} - {}".format(reason_name, reason_description), file=summary)
            print("    Rules:", file=summary)
            for info in rule.allinfos():
                rule_name, rule_description = rule_desc_map[info.type]
                print("        {} - {}".format(rule_name, rule_description), file=summary)
                if info.solvable:
                    pkg = str(info.solvable)
                    dep = str(info.dep)
                    print(
                        "            Because package '{}' requires '{}'".format(pkg, dep),
                        file=summary,
                    )

            print(file=summary)

    if full:
        solver.write_testcase(str(debugdata_dir))
