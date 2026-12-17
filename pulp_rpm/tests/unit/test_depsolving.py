from unittest import mock

import pytest
import solv

from pulp_rpm.app.depsolving import Solver, module_to_solvable, rpm_to_solvable
from pulp_rpm.app.tasks.copy import _content_to_copy
from pulp_rpm.tests.unit.utils.content_factory import RepoContentFactory


def test_copy_all_does_not_resolve_children():
    content_in_repo = object()

    with mock.patch("pulp_rpm.app.tasks.copy.find_children_of_content") as find_children:
        selected = _content_to_copy(content_in_repo, None, object())

    assert selected is content_in_repo
    find_children.assert_not_called()


@pytest.mark.django_db
def test_repeated_version_loads_once():
    with RepoContentFactory(repo_name="load-once-source") as repo:
        repo.add_packages(["a", "b"])
    solver = Solver()

    first = solver.load_source_repo(repo.version)
    loaded = len(solver.mapping.get_repo(first).solvables)
    second = solver.load_source_repo(repo.version)

    assert first == second
    assert len(solver.mapping.get_repo(second).solvables) == loaded


def _rpm(name, version, release, arch, epoch="0"):
    return {
        "name": name,
        "epoch": epoch,
        "version": version,
        "release": release,
        "arch": arch,
        "provides": [],
        "requires": [],
        "files": [],
    }


def test_module_artifacts_link_exact_nevra():
    solver = Solver()
    pool = solver._pool
    pool.setarch("x86_64")
    repo = pool.add_repo("source")
    repo.add_repodata()
    rpms = {
        "artifact": rpm_to_solvable(repo, _rpm("foo", "1.0", "1.module+el9", "x86_64")),
        "other-release": rpm_to_solvable(repo, _rpm("foo", "1.0", "2.module+el9", "x86_64")),
        "other-arch": rpm_to_solvable(repo, _rpm("foo", "1.0", "1.module+el9", "i686")),
        "unrelated": rpm_to_solvable(repo, _rpm("bar", "1.0", "1.el9", "x86_64")),
    }
    pool.createwhatprovides()

    module = module_to_solvable(
        repo,
        {
            "name": "foo",
            "stream": "1",
            "version": 1,
            "context": "abcd",
            "arch": "x86_64",
            "dependencies": [],
            "artifacts": ["foo-0:1.0-1.module+el9.x86_64"],
        },
    )
    pool.createwhatprovides()

    linked = {s.id for s in pool.whatcontainsdep(solv.SOLVABLE_REQUIRES, module.nsvca_rel)}
    modular = {s.id for s in pool.whatprovides(pool.Dep("modular-package()"))}
    assert linked == {rpms["artifact"].id}
    assert modular == {rpms["artifact"].id}


def test_module_artifacts_match_like_matchdepid():
    """The indexed artifact lookup links what a full-pool matchdepid scan would link."""

    def with_provides(unit, *provides):
        unit["provides"] = [list(p) for p in provides]
        return unit

    solver = Solver()
    pool = solver._pool
    pool.setarch("x86_64")
    repo = pool.add_repo("source")
    repo.add_repodata()
    self_x86 = ("foo", "EQ", "0", "1.0", "1.module+el9", False)
    for unit in (
        with_provides(_rpm("foo", "1.0", "1.module+el9", "x86_64"), self_x86),
        # multilib sibling: its self-provide matches although the arch differs
        with_provides(_rpm("foo", "1.0", "1.module+el9", "i686"), self_x86),
        with_provides(
            _rpm("foo", "1.0", "2.module+el9", "x86_64"),
            ("foo", "EQ", "0", "1.0", "2.module+el9", False),
        ),
        # an unversioned provide matches any version
        with_provides(
            _rpm("foo-compat", "2.0", "1.el9", "x86_64"), ("foo", None, None, None, None, False)
        ),
        # source and foreign-arch packages are never linked
        with_provides(_rpm("foo", "1.0", "1.module+el9", "src"), self_x86),
        with_provides(_rpm("foo", "1.0", "1.module+el9", "aarch64"), self_x86),
        _rpm("bar", "1.0", "1.el9", "x86_64"),
    ):
        rpm_to_solvable(repo, unit)
    pool.createwhatprovides()

    rel = pool.rel2id(
        pool.rel2id(pool.str2id("foo"), pool.str2id("x86_64"), solv.REL_ARCH),
        pool.str2id("1.0-1.module+el9"),
        solv.REL_EQ,
    )
    expected = {
        s.id
        for s in pool.matchdepid(
            rel, solv.SOLVABLE_NAME | solv.SOLVABLE_ARCH | solv.SOLVABLE_EVR, solv.SOLVABLE_PROVIDES
        ).solvables()
    }

    module = module_to_solvable(
        repo,
        {
            "name": "foo",
            "stream": "1",
            "version": 1,
            "context": "abcd",
            "arch": "x86_64",
            "dependencies": [],
            "artifacts": ["foo-0:1.0-1.module+el9.x86_64"],
        },
    )
    pool.createwhatprovides()

    linked = {s.id for s in pool.whatcontainsdep(solv.SOLVABLE_REQUIRES, module.nsvca_rel)}
    assert linked == expected
    assert {str(pool.solvables[i]) for i in linked} == {
        "foo-0:1.0-1.module+el9.x86_64",
        "foo-0:1.0-1.module+el9.i686",
        "foo-compat-0:2.0-1.el9.x86_64",
    }
