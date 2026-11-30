from logging import getLogger

import createrepo_c as cr
from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex, OpClass
from django.db import models

from pulpcore.plugin.models import Content
from pulpcore.plugin.util import get_domain_pk

from pulp_rpm.app.constants import (
    CHECKSUM_CHOICES,
    CHECKSUM_TYPES,
    CR_PACKAGE_ATTRS,
    PULP_PACKAGE_ATTRS,
)
from pulp_rpm.app.shared_utils import format_nevra, format_nevra_short, format_nvra

# avoid calling into dynaconf many times
ALLOWED_CONTENT_CHECKSUMS = settings.ALLOWED_CONTENT_CHECKSUMS
KEEP_CHANGELOG_LIMIT = settings.KEEP_CHANGELOG_LIMIT

log = getLogger(__name__)


class _RpmrepoPackageAdapter:
    """Expose rpmrepo_metadata package attributes under createrepo_c names."""

    # rpmrepo_metadata returns the same Python string object for repeated directory paths.
    files_are_interned = True

    def __init__(self, package):
        self.package = package

    @property
    def files(self):
        # createrepo_c represents a regular file with an empty string, whereas the Rust
        # binding uses None.
        return [
            (file_type or "", parent_dir, name)
            for file_type, parent_dir, name in self.package.files_split
        ]

    @property
    def epoch(self):
        epoch = self.package.epoch
        return str(epoch) if epoch is not None else None

    @property
    def pkgId(self):
        return self.package.pkgid

    @property
    def rpm_header_start(self):
        return self.package.rpm_header_range[0]

    @property
    def rpm_header_end(self):
        return self.package.rpm_header_range[1]

    @property
    def rpm_packager(self):
        return self.package.packager

    def nevra(self):
        return self.package.nevra()

    def __getattr__(self, name):
        return getattr(self.package, name)


# Hard to move this due to circular import problems
class RpmVersionField(models.Field):
    """Model Field for the EVR sort key (single BYTEA encoding epoch+version+release)."""

    def db_type(self, connection):
        return "bytea"


class Package(Content):
    """
    The "Package" content type. Formerly "rpm" in Pulp 2.

    Maps directly to the fields provided by createrepo_c.
    https://github.com/rpm-software-management/createrepo_c/

    Fields:
        name (Text):
            Name of the package
        epoch (Text):
            The package's epoch
        version (Text):
            The version of the package. For example, '2.8.0'
        release (Text):
            The release of a particular version of the package. Although this field
            can technically be anything, packaging guidelines usually require it to
            be an integer followed by the platform, e.g. '1.el7' or '3.f24'. This field
            is incremented by the packager whenever a new release of the same version
            is created.
        arch (Text):
            The target architecture for a package. For example, 'x86_64', 'i686', or 'noarch'.

        pkgId (Text):
            Checksum of the package file
        checksum_type (Text):
            Type of checksum, e.g. 'sha256', 'md5'

        summary (Text):
            Short description of the packaged software
        description (Text):
            In-depth description of the packaged software
        url (Text):
            URL with more information about the packaged software. This could be the project's
            website or its code repository.

        changelogs (JSON):
            Changelogs that package contains - see comments below
        files (JSON):
            Files that package contains - see comments below

        requires (JSON):
            Capabilities the package requires - see comments below
        provides (JSON):
            Capabilities the package provides - see comments below
        conflicts (JSON):
            Capabilities the package conflicts with - see comments below
        obsoletes (JSON):
            Capabilities the package obsoletes - see comments below
        suggests (JSON):
            Capabilities the package suggests - see comments below
        enhances (JSON):
            Capabilities the package enhances - see comments below
        recommends (JSON):
            Capabilities the package recommends - see comments below
        supplements (JSON):
            Capabilities the package supplements - see comments below

        location_base (Text):
            Base location of this package
        location_href (Text):
            Relative location of package to the repodata

        rpm_buildhost (Text):
            Hostname of the system that built the package
        rpm_group (Text):
            RPM group (See: http://fedoraproject.org/wiki/RPMGroups)
        rpm_license (Text):
            License term applicable to the package software (GPLv2, etc.)
        rpm_packager (Text):
            Person or persons responsible for creating the package
        rpm_sourcerpm (Text):
            Name of the source package (srpm) the package was built from
        rpm_vendor (Text):
            Name of the organization that produced the package
        rpm_header_start (BigInteger):
            First byte of the header
        rpm_header_end (BigInteger):
            Last byte of the header
        is_modular (Bool):
            Flag to identify if the package is modular

        size_archive (BigInteger):
            Size, in bytes, of the archive portion of the original package file
        size_installed (BigInteger):
            Total size, in bytes, of every file installed by this package
        size_package (BigInteger):
            Size, in bytes, of the package

        time_build (BigInteger):
             Time the package was built in seconds since the epoch.
        time_file (BigInteger):
            The mtime of the package file in seconds since the epoch; this is the 'file' time
            attribute in the primary XML.

        signing_keys (ArrayField):
            List of signing key fingerprints used to sign the package.
    """

    PROTECTED_FROM_RECLAIM = False

    TYPE = "package"

    # Required metadata
    name = models.CharField(max_length=255)
    epoch = models.CharField(max_length=10)
    version = models.CharField(max_length=255)
    release = models.CharField(max_length=255)
    arch = models.CharField(max_length=20)

    # Currently filled by a database trigger - consider eventually switching to generated column
    evr = RpmVersionField(db_column="evr_v2")

    pkgId = models.TextField(db_index=True)  # formerly "checksum" in Pulp 2
    checksum_type = models.TextField(choices=CHECKSUM_CHOICES)

    # Optional metadata
    summary = models.TextField()
    description = models.TextField()
    url = models.TextField()

    # A JSON-encoded list of dictionaries, each of which represents a single changelog.
    # Each changelog dict contains the following fields:
    #
    #   date (int):     date of changelog - seconds since epoch
    #   author (str):   author of the changelog
    #   changelog (str: changelog text
    changelogs = models.JSONField(default=list)

    # A JSON-encoded list of tuples / arrays, each of which represents a single file.
    # Each file tuple contains the following fields:
    #
    #   type (str):     one of "" (regular file), "dir", "ghost"
    #   path (str):     path to file
    #   name (str):     filename
    files = models.JSONField(default=list)

    # Each of these is a JSON-encoded list of dictionaries, each of which represents a dependency.
    # Each dependency dict contains the following fields:
    #
    #   name (str):     name
    #   flags (str):    flags
    #   epoch (str):    epoch
    #   version (str):  version
    #   release (str):  release
    #   pre (bool):     preinstall
    requires = models.JSONField(default=list)
    provides = models.JSONField(default=list)
    conflicts = models.JSONField(default=list)
    obsoletes = models.JSONField(default=list)
    suggests = models.JSONField(default=list)
    enhances = models.JSONField(default=list)
    recommends = models.JSONField(default=list)
    supplements = models.JSONField(default=list)

    location_base = models.TextField()
    location_href = models.TextField()

    rpm_buildhost = models.TextField()
    rpm_group = models.TextField()
    rpm_license = models.TextField()
    rpm_packager = models.TextField()
    rpm_sourcerpm = models.TextField()
    rpm_vendor = models.TextField()
    rpm_header_start = models.BigIntegerField(null=True)
    rpm_header_end = models.BigIntegerField(null=True)

    size_archive = models.BigIntegerField(null=True)
    size_installed = models.BigIntegerField(null=True)
    size_package = models.BigIntegerField(null=True)

    time_build = models.BigIntegerField(null=True)
    time_file = models.BigIntegerField(null=True)

    # not part of createrepo_c metadata
    is_modular = models.BooleanField(default=False)
    signing_keys = ArrayField(models.TextField(), default=None, null=True)

    # createrepo_c treats 'nosrc' arch (opensuse specific use) as 'src' so it can seem that two
    # packages are the same when they are not. By adding 'location_href' here we can recognize this.
    # E.g. glibc-2.26.11.3.2.nosrc.rpm vs glibc-2.26.11.3.2.src.rpm
    repo_key_fields = ("name", "version", "release", "arch", "location_href")

    _pulp_domain = models.ForeignKey("core.Domain", default=get_domain_pk, on_delete=models.PROTECT)

    @property
    def filename(self):
        """
        Create a filename for an RPM based upon its NEVRA information.
        """
        return self.nvra + ".rpm"

    @property
    def nevra(self):
        """
        Package NEVRA string (Name-Epoch-Version-Release-Architecture).
        """
        return format_nevra(
            name=self.name,
            epoch=self.epoch,
            version=self.version,
            release=self.release,
            arch=self.arch,
        )

    @property
    def nvra(self):
        """
        Package NVRA string (Name-Version-Release-Architecture).
        """
        return format_nvra(
            name=self.name,
            version=self.version,
            release=self.release,
            arch=self.arch,
        )

    @property
    def nevra_short(self):
        """
        Package NEVRA in filename shortened format (epoch omitted if 0).
        """
        return format_nevra_short(
            name=self.name,
            epoch=self.epoch,
            version=self.version,
            release=self.release,
            arch=self.arch,
        )

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        unique_together = (
            "_pulp_domain",
            "name",
            "epoch",
            "version",
            "release",
            "arch",
            "checksum_type",
            "pkgId",
        )
        indexes = [
            models.Index(fields=["name", "arch", "evr"]),
            GinIndex(
                OpClass(
                    models.Func(
                        models.F("provides"),
                        models.Value("$[*][0]"),
                        function="jsonb_path_query_array",
                    ),
                    name="jsonb_ops",
                ),
                name="rpm_package_provides_gin",
            ),
        ]
        permissions = [
            ("upload_rpm_packages", "Can upload RPM packages using synchronous API."),
        ]

    class ReadonlyMeta:
        readonly = ["evr"]

    @classmethod
    def createrepo_to_dict(cls, package, tuple_cache=None, string_cache=None, signing_keys=None):
        """
        Convert createrepo_c package object to dict for instantiating Package object.

        Args:
            package(createrepo_c.Package): a RPM/SRPM package to convert
            tuple_cache(dict): A dictionary used to intern file entry tuples - helpful to avoid
                duplicate objects in memory by converting them into shallow refcounted "copies"
                of existing objects
            string_cache(dict): A dictionary used to intern strings - helpful to avoid
                duplicate strings in memory by converting them into shallow refcounted "copies"
                of existing strings

        Returns:
            dict: all data for RPM/SRPM content creation

        """
        changelogs = package.changelogs

        # make sure the changelogs are sorted by date
        changelogs.sort(key=lambda t: t[1])

        if KEEP_CHANGELOG_LIMIT is not None:
            # always keep at least one changelog, even if the limit is set to 0
            changelog_limit = KEEP_CHANGELOG_LIMIT or 1
            # changelogs are listed in chronological order, grab the last N changelogs from the list
            changelogs = changelogs[-changelog_limit:]

        uninterned_files = getattr(package, CR_PACKAGE_ATTRS.FILES, [])
        seen = set()
        deduplicated_files = []
        has_duplicates = False

        files_are_interned = getattr(package, "files_are_interned", False)
        if string_cache is None and not files_are_interned:
            string_cache = {}

        for file_entry in uninterned_files:
            # length of this tuple could be 3 or 4 depending on whether the file digest is included
            # see https://github.com/pulp/pulp_rpm/issues/4328
            no_file_digest = len(file_entry) == 3
            if no_file_digest:
                typ, parent_dir, name = file_entry
            else:
                # currently this should ONLY happen during upload
                typ, parent_dir, name, digest = file_entry
            # check if the "parent_dir" string exists in our cache. If it does, we replace it
            # with the cached copy, to take advantage of Python's refcounting behavior. We do
            # this separately from the tuple itself, because the parent_dir path is frequently
            # long and repeated.
            if string_cache is not None:
                parent_dir = string_cache.setdefault(parent_dir, parent_dir)
            file_entry = (typ, parent_dir, name)

            if tuple_cache is not None:
                # check if the file entry exists in our cache. If it does, we replace it with the
                # cached copy, to take advantage of Python's refcounting behavior.
                file_entry = tuple_cache.setdefault(file_entry, file_entry)

            if file_entry in seen:
                has_duplicates = True
            else:
                seen.add(file_entry)
                deduplicated_files.append(file_entry)

        if has_duplicates:
            log.warning(f"Package {package.nevra()} lists some files more than once")

        return {
            PULP_PACKAGE_ATTRS.ARCH: getattr(package, CR_PACKAGE_ATTRS.ARCH),
            PULP_PACKAGE_ATTRS.CHANGELOGS: changelogs,
            PULP_PACKAGE_ATTRS.CHECKSUM_TYPE: getattr(
                CHECKSUM_TYPES, getattr(package, CR_PACKAGE_ATTRS.CHECKSUM_TYPE).upper()
            ),
            PULP_PACKAGE_ATTRS.CONFLICTS: getattr(package, CR_PACKAGE_ATTRS.CONFLICTS, []),
            PULP_PACKAGE_ATTRS.DESCRIPTION: getattr(package, CR_PACKAGE_ATTRS.DESCRIPTION) or "",
            PULP_PACKAGE_ATTRS.ENHANCES: getattr(package, CR_PACKAGE_ATTRS.ENHANCES, []),
            # it is possible but rare for packages to have no epoch metadata at all,
            # and RpmVersionField wants a numeric value
            PULP_PACKAGE_ATTRS.EPOCH: getattr(package, CR_PACKAGE_ATTRS.EPOCH) or "0",
            PULP_PACKAGE_ATTRS.FILES: deduplicated_files,
            PULP_PACKAGE_ATTRS.LOCATION_BASE: "",  # TODO, delete this entirely
            PULP_PACKAGE_ATTRS.LOCATION_HREF: getattr(package, CR_PACKAGE_ATTRS.LOCATION_HREF),
            PULP_PACKAGE_ATTRS.NAME: getattr(package, CR_PACKAGE_ATTRS.NAME),
            PULP_PACKAGE_ATTRS.OBSOLETES: getattr(package, CR_PACKAGE_ATTRS.OBSOLETES, []),
            PULP_PACKAGE_ATTRS.PKGID: getattr(package, CR_PACKAGE_ATTRS.PKGID),
            PULP_PACKAGE_ATTRS.PROVIDES: getattr(package, CR_PACKAGE_ATTRS.PROVIDES, []),
            PULP_PACKAGE_ATTRS.RECOMMENDS: getattr(package, CR_PACKAGE_ATTRS.RECOMMENDS, []),
            PULP_PACKAGE_ATTRS.RELEASE: getattr(package, CR_PACKAGE_ATTRS.RELEASE),
            PULP_PACKAGE_ATTRS.REQUIRES: getattr(package, CR_PACKAGE_ATTRS.REQUIRES, []),
            PULP_PACKAGE_ATTRS.RPM_BUILDHOST: getattr(package, CR_PACKAGE_ATTRS.RPM_BUILDHOST)
            or "",
            PULP_PACKAGE_ATTRS.RPM_GROUP: getattr(package, CR_PACKAGE_ATTRS.RPM_GROUP) or "",
            PULP_PACKAGE_ATTRS.RPM_HEADER_END: getattr(package, CR_PACKAGE_ATTRS.RPM_HEADER_END),
            PULP_PACKAGE_ATTRS.RPM_HEADER_START: getattr(
                package, CR_PACKAGE_ATTRS.RPM_HEADER_START
            ),
            PULP_PACKAGE_ATTRS.RPM_LICENSE: getattr(package, CR_PACKAGE_ATTRS.RPM_LICENSE) or "",
            PULP_PACKAGE_ATTRS.RPM_PACKAGER: getattr(package, CR_PACKAGE_ATTRS.RPM_PACKAGER) or "",
            PULP_PACKAGE_ATTRS.RPM_SOURCERPM: getattr(package, CR_PACKAGE_ATTRS.RPM_SOURCERPM)
            or "",
            PULP_PACKAGE_ATTRS.RPM_VENDOR: getattr(package, CR_PACKAGE_ATTRS.RPM_VENDOR) or "",
            PULP_PACKAGE_ATTRS.SIZE_ARCHIVE: getattr(package, CR_PACKAGE_ATTRS.SIZE_ARCHIVE),
            PULP_PACKAGE_ATTRS.SIZE_INSTALLED: getattr(package, CR_PACKAGE_ATTRS.SIZE_INSTALLED),
            PULP_PACKAGE_ATTRS.SIZE_PACKAGE: getattr(package, CR_PACKAGE_ATTRS.SIZE_PACKAGE),
            PULP_PACKAGE_ATTRS.SUGGESTS: getattr(package, CR_PACKAGE_ATTRS.SUGGESTS, []),
            PULP_PACKAGE_ATTRS.SUMMARY: getattr(package, CR_PACKAGE_ATTRS.SUMMARY) or "",
            PULP_PACKAGE_ATTRS.SUPPLEMENTS: getattr(package, CR_PACKAGE_ATTRS.SUPPLEMENTS, []),
            PULP_PACKAGE_ATTRS.TIME_BUILD: getattr(package, CR_PACKAGE_ATTRS.TIME_BUILD),
            PULP_PACKAGE_ATTRS.TIME_FILE: getattr(package, CR_PACKAGE_ATTRS.TIME_FILE),
            PULP_PACKAGE_ATTRS.URL: getattr(package, CR_PACKAGE_ATTRS.URL) or "",
            PULP_PACKAGE_ATTRS.VERSION: getattr(package, CR_PACKAGE_ATTRS.VERSION),
            PULP_PACKAGE_ATTRS.SIGNING_KEYS: signing_keys or [],
        }

    @classmethod
    def rpmrepo_to_dict(cls, package, tuple_cache=None, string_cache=None, signing_keys=None):
        """Convert an rpmrepo_metadata package object to a Package initialization dictionary."""
        return cls.createrepo_to_dict(
            _RpmrepoPackageAdapter(package),
            tuple_cache=tuple_cache,
            string_cache=string_cache,
            signing_keys=signing_keys,
        )

    def to_createrepo_c(self):
        """
        Convert Package object to a createrepo_c package object.

        Currently it works under assumption that Package attributes' names are exactly the same
        as createrepo_c ones.

        Returns:
            createrepo_c.Package: package itself in a format of a createrepo_c package object

        """

        def list_to_createrepo_c(lst):
            """
            Convert list to createrepo_c format.

            Createrepo_c expects list of tuples, not list of lists.
            The assumption is that there are no nested lists, which is true for the data on the
            Package model at the moment.

            Args:
                lst(list): a list

            Returns:
                list: list of strings and/or tuples

            """
            createrepo_c_list = []
            for item in lst:
                if isinstance(item, list):
                    createrepo_c_list.append(tuple(item))
                else:
                    createrepo_c_list.append(item)

            return createrepo_c_list

        package = cr.Package()
        package.arch = getattr(self, PULP_PACKAGE_ATTRS.ARCH)
        package.changelogs = list_to_createrepo_c(getattr(self, PULP_PACKAGE_ATTRS.CHANGELOGS))
        package.checksum_type = getattr(
            CHECKSUM_TYPES, getattr(self, PULP_PACKAGE_ATTRS.CHECKSUM_TYPE).upper()
        )
        package.conflicts = list_to_createrepo_c(getattr(self, PULP_PACKAGE_ATTRS.CONFLICTS))
        package.description = getattr(self, PULP_PACKAGE_ATTRS.DESCRIPTION)
        package.enhances = list_to_createrepo_c(getattr(self, PULP_PACKAGE_ATTRS.ENHANCES))
        package.epoch = getattr(self, PULP_PACKAGE_ATTRS.EPOCH)
        package.files = list_to_createrepo_c(getattr(self, PULP_PACKAGE_ATTRS.FILES))
        package.location_base = ""  # TODO: delete this entirely
        package.location_href = getattr(self, PULP_PACKAGE_ATTRS.LOCATION_HREF)
        package.name = getattr(self, PULP_PACKAGE_ATTRS.NAME)
        package.obsoletes = list_to_createrepo_c(getattr(self, PULP_PACKAGE_ATTRS.OBSOLETES))
        package.pkgId = getattr(self, PULP_PACKAGE_ATTRS.PKGID)
        package.provides = list_to_createrepo_c(getattr(self, PULP_PACKAGE_ATTRS.PROVIDES))
        package.recommends = list_to_createrepo_c(getattr(self, PULP_PACKAGE_ATTRS.RECOMMENDS))
        package.release = getattr(self, PULP_PACKAGE_ATTRS.RELEASE)
        package.requires = list_to_createrepo_c(getattr(self, PULP_PACKAGE_ATTRS.REQUIRES))
        package.rpm_buildhost = getattr(self, PULP_PACKAGE_ATTRS.RPM_BUILDHOST)
        package.rpm_group = getattr(self, PULP_PACKAGE_ATTRS.RPM_GROUP)
        package.rpm_header_end = getattr(self, PULP_PACKAGE_ATTRS.RPM_HEADER_END)
        package.rpm_header_start = getattr(self, PULP_PACKAGE_ATTRS.RPM_HEADER_START)
        package.rpm_license = getattr(self, PULP_PACKAGE_ATTRS.RPM_LICENSE)
        package.rpm_packager = getattr(self, PULP_PACKAGE_ATTRS.RPM_PACKAGER)
        package.rpm_sourcerpm = getattr(self, PULP_PACKAGE_ATTRS.RPM_SOURCERPM)
        package.rpm_vendor = getattr(self, PULP_PACKAGE_ATTRS.RPM_VENDOR)
        package.size_archive = getattr(self, PULP_PACKAGE_ATTRS.SIZE_ARCHIVE)
        package.size_installed = getattr(self, PULP_PACKAGE_ATTRS.SIZE_INSTALLED)
        package.size_package = getattr(self, PULP_PACKAGE_ATTRS.SIZE_PACKAGE)
        package.suggests = list_to_createrepo_c(getattr(self, PULP_PACKAGE_ATTRS.SUGGESTS))
        package.summary = getattr(self, PULP_PACKAGE_ATTRS.SUMMARY)
        package.supplements = list_to_createrepo_c(getattr(self, PULP_PACKAGE_ATTRS.SUPPLEMENTS))
        package.time_build = getattr(self, PULP_PACKAGE_ATTRS.TIME_BUILD)
        package.time_file = getattr(self, PULP_PACKAGE_ATTRS.TIME_FILE)
        package.url = getattr(self, PULP_PACKAGE_ATTRS.URL)
        package.version = getattr(self, PULP_PACKAGE_ATTRS.VERSION)
        return package
