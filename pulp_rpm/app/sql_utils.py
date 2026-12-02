from collections.abc import Iterable

from django.db.models import F, Field, Q, Window
from django.db.models.functions import RowNumber
from django.db.models.lookups import Lookup

from pulpcore.plugin.models import Content
from pulpcore.plugin.util import get_domain_pk


class _AnyArray(Lookup):
    """PostgreSQL ``= ANY(%s)`` lookup. Passes the list as one array parameter."""

    lookup_name = "any_array"

    def get_prep_lookup(self):
        return [self.lhs.output_field.get_prep_value(v) for v in self.rhs]

    def as_sql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        return f"{lhs} = ANY(%s)", lhs_params + [list(self.rhs)]


Field.register_lookup(_AnyArray)


def safe_in(field_name: str, values: Iterable) -> Q:
    """Passes a non-query-set iterable of values a single array parameter.

    This ensures selections such as `pk__in=(1,2, ..., n)` doesn't generate a SQL with
    n query params (e.g, `WHERE pk in (%s, %s, ..., %s)`), but a single %s which is a
    postgres array of values. This prevent hitting the 65535 query param limit on the
    extended query protocol:

    <https://www.postgresql.org/docs/current/protocol-flow.html#PROTOCOL-FLOW-EXT-QUERY>

    Use this if you need to pass a potentially large list of materialized values into
    a `{field}__in` filter. If the values are purely from queryset, this is not required.

    Notes:
        * Doesn't work on "pk" for casted Content subclasses (e.g. PackageGroup, Package): there,
          pk is a foreign key (content_ptr), not a plain UUID field, and any_array isn't supported.
    """
    if not isinstance(values, (list, set, tuple, frozenset)):
        values_type = type(values)
        raise TypeError(
            f"This is designed to be used with in-memory iterable of values. Got: {values_type}"
        )
    return Q(**{f"{field_name}__any_array": list(values)})


def get_content_in_repoversion(repo_version, content_qs=None, pulp_type=None, cast=False):
    """Get content present in repo_version.

    Args:
        repo_version: RepositoryVersion to restrict to.
        content_qs: Base queryset to restrict, defaults to Content.objects.
        pulp_type: Restrict to this pulp_type.
        cast: If True, query the specific Content subclass for pulp_type instead of base
            Content rows, so its own fields (not just pk) are accessible on the results.
            Requires pulp_type.
    """
    if cast:
        if pulp_type is None:
            raise ValueError("cast=True requires pulp_type")
        content_qs = Content.get_model_for_pulp_type(pulp_type).objects

    content_qs = content_qs if content_qs is not None else Content.objects
    content_qs = repo_version.get_content(content_qs)
    content_qs = content_qs.filter(pulp_domain=get_domain_pk())
    if pulp_type is not None:
        content_qs = content_qs.filter(pulp_type=pulp_type)
    return content_qs


def annotate_with_age(qs):
    """Provide an "age" score for each Package object in the queryset.

    Annotate the Package objects with an "age". Age is calculated by partitioning the
    Packages by name and architecture and ordering the packages in each group by 'evr',
    which is the relative "age" within the group. The newest package gets age=1, second
    newest age=2, and so on.

    A second partition by architecture is important because there can be packages with
    the same name and version numbers but they are not interchangeable because they have
    differing arch, such as 'x86_64' and 'i686', or 'src' (SRPM) and any other arch.
    """
    return qs.annotate(
        age=Window(
            expression=RowNumber(),
            partition_by=[F("name"), F("arch")],
            order_by=F("evr").desc(),
        )
    )
