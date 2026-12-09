"""Unit tests for RPM dependency capability parsing."""

from pulp_rpm.app.capabilities import (
    capability_lookup_names,
    dependency_capabilities,
    is_rich_dependency,
)


def test_plain_capability():
    assert dependency_capabilities("bash") == ("bash",)
    assert dependency_capabilities("bash >= 5.1") == ("bash",)


def test_arch_qualified_capability_is_also_looked_up_by_name():
    assert capability_lookup_names("glibc(x86-64)") == {"glibc(x86-64)", "glibc"}
    assert capability_lookup_names("foo.i686") == {"foo.i686", "foo"}
    assert capability_lookup_names("plain") == {"plain"}


def test_rich_dependency_operands():
    assert is_rich_dependency("(foo and bar)")
    assert dependency_capabilities("(foo if bar)") == ("foo", "bar")
    assert dependency_capabilities("(foo and (bar or baz))") == ("foo", "bar", "baz")
    assert dependency_capabilities("(perl(Foo) with perl(Bar))") == (
        "perl(Foo)",
        "perl(Bar)",
    )


def test_unparseable_rich_dependency_returns_none():
    assert dependency_capabilities("(foo and") is None
    assert dependency_capabilities("(foo and bar))") is None
    assert dependency_capabilities("()") is None


def test_empty_dependency_has_no_capabilities():
    assert dependency_capabilities("") == ()
    assert dependency_capabilities(None) == ()
