"""Tests for parsing RPM rich dependencies and arch-qualified capability lookup."""

import pytest
import solv

from pulp_rpm.app.depsolving import (
    capability_lookup_names,
    dependency_capabilities,
    rich_operand_leaves,
)

RICH_CASES = [
    ("(a and b)", ("a", "b")),
    ("(a or b)", ("a", "b")),
    ("(a if b)", ("a", "b")),
    ("(a if b else c)", ("a", "b", "c")),
    ("(a unless b)", ("a", "b")),
    ("(a with b)", ("a", "b")),
    ("(a without b)", ("a", "b")),
    ("((hiding and attic) if light-treason)", ("hiding", "attic", "light-treason")),
    (
        "(bobloblaw >= 1.1 if maritimelaw else anyone < 0.5.1-2)",
        ("bobloblaw", "maritimelaw", "anyone"),
    ),
    (
        "(glibc-gconv-extra(x86-64) = 2.34-266.el9_8 if redhat-rpm-config)",
        ("glibc-gconv-extra(x86-64)", "redhat-rpm-config"),
    ),
    (
        "(crate(bindgen/default) >= 0.72.0 with crate(bindgen/default) < 0.73.0~)",
        ("crate(bindgen/default)",),
    ),
    (
        "(python3.9dist(sip) < 7 with python3.9dist(sip) >= 6.3)",
        ("python3.9dist(sip)",),
    ),
    (
        "(perl(Foo) or rpmlib(CompressedFileNames))",
        ("perl(Foo)", "rpmlib(CompressedFileNames)"),
    ),
    ("(job or money > 9000)", ("job", "money")),
]

INVALID_CASES = [
    "a and b",
    "(a and)",
    "(and a)",
    "(a",
    "a)",
    "()",
    "(a >= )",
    "((a)",
    "(a))",
    "(a) b",
]


@pytest.mark.parametrize("expression, expected", RICH_CASES)
def test_rich_operand_leaves(expression, expected):
    assert rich_operand_leaves(expression) == expected


@pytest.mark.parametrize("expression", INVALID_CASES)
def test_unparseable_rich_dependencies_return_none(expression):
    assert rich_operand_leaves(expression) is None


def test_rich_leaves_match_libsolv_acceptance():
    """Every accepted expression also parses with libsolv's RPM rich parser."""
    pool = solv.Pool()
    for expression, expected in RICH_CASES:
        assert pool.parserpmrichdep(expression) is not None
        assert rich_operand_leaves(expression) == expected


def test_libsolv_round_trip_keeps_the_operands():
    pool = solv.Pool()
    for expression, expected in RICH_CASES:
        canonical = str(pool.parserpmrichdep(expression))
        assert rich_operand_leaves(canonical) == expected


def test_simple_dependencies_use_the_capability_name():
    assert dependency_capabilities("bash >= 5.1") == ("bash",)
    assert dependency_capabilities("bash") == ("bash",)
    assert dependency_capabilities("") == ()
    assert dependency_capabilities("foo and bar") is None


@pytest.mark.parametrize(
    "capability, expected",
    [
        ("glibc(x86-64)", {"glibc(x86-64)", "glibc"}),
        ("foo(x86-32)", {"foo(x86-32)", "foo"}),
        ("foo(aarch-64)", {"foo(aarch-64)", "foo"}),
        ("foo.aarch64", {"foo.aarch64", "foo"}),
        ("foo.i686", {"foo.i686", "foo"}),
        ("perl(Foo)", {"perl(Foo)"}),
        ("rpmlib(CompressedFileNames)", {"rpmlib(CompressedFileNames)"}),
        ("python3.9dist(sip)", {"python3.9dist(sip)"}),
        ("crate(bindgen/default)", {"crate(bindgen/default)"}),
        ("libc.so.6()(64bit)", {"libc.so.6()(64bit)"}),
        ("glibc", {"glibc"}),
    ],
)
def test_capability_lookup_names(capability, expected):
    assert capability_lookup_names(capability) == expected
