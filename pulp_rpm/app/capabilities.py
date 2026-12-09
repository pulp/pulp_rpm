import platform
import re

_RICH_DEPENDENCY_OPERATORS = {"with", "and", "or", "if", "unless", "without", "else"}
_COMPARISON_CHARS = frozenset("<>=!")

_ARCH_ALIASES = dict(
    zip(
        ("x86-64", "x86-32", "aarch-64", "ppc-64", "ppc-64p7", "ppc-64le", "s390-64"),
        ("x86_64", "i686", "aarch64", "ppc64", "ppc64p7", "ppc64le", "s390x"),
    )
)
_PAREN_CAPABILITY = re.compile(r"^(?P<base>[^()\s]+)\((?P<arch>[^()\s]+)\)$")


def _normalized_arch(arch):
    return _ARCH_ALIASES.get(arch, arch).replace("-", "_")


_KNOWN_ARCHES = {
    _normalized_arch(arch)
    for arch in (
        "noarch src nosrc x86_64 i386 i486 i586 i686 athlon aarch64 armv6hl armv7hl "
        "armv7l ppc ppc64 ppc64le ppc64p7 s390 s390x ia64 riscv64"
    ).split()
} | {_normalized_arch(platform.machine())}

NATIVE_ARCHES = {platform.machine(), "noarch", "src", "nosrc"}


def is_rich_dependency(dependency):
    return bool(dependency) and dependency.startswith("(")


def _rich_words(text):
    words = []
    word = []
    depth = group = 0
    for char in text:
        if char == "(":
            if word:
                depth += 1
                word.append(char)
            else:
                group += 1
        elif char == ")":
            if depth:
                depth -= 1
                word.append(char)
            elif group:
                group -= 1
            else:
                return None
        elif char in " \t,\n" and not depth and (not group or word):
            if word:
                words.append("".join(word))
                word = []
        else:
            word.append(char)
    if depth or group:
        return None
    if word:
        words.append("".join(word))
    return words


def rich_operand_leaves(dependency):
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
        elif word in _RICH_DEPENDENCY_OPERATORS:
            if expect_operand:
                return None
            expect_operand = True
        elif set(word) <= _COMPARISON_CHARS:
            if expect_operand:
                return None
            expect_version = True
        else:
            leaves.append(word)
            expect_operand = False
    if expect_operand or expect_version or not leaves:
        return None
    return tuple(dict.fromkeys(leaves))


def dependency_capabilities(dependency):
    if not dependency:
        return ()
    if is_rich_dependency(dependency):
        return rich_operand_leaves(dependency)
    if any(word in _RICH_DEPENDENCY_OPERATORS for word in dependency.split()):
        return None
    name = dependency.split()[0]
    return (name,) if name else ()


def capability_lookup_names(capability):
    names = {capability}
    match = _PAREN_CAPABILITY.match(capability) if capability else None
    if match:
        if _normalized_arch(match.group("arch")) in _KNOWN_ARCHES:
            names.add(match.group("base"))
    else:
        base, dot, suffix = capability.rpartition(".")
        if dot and _normalized_arch(suffix) in _KNOWN_ARCHES:
            names.add(base)
    return names


def eq_requirement(dependency):
    if not dependency or is_rich_dependency(dependency[0]):
        return None
    fields = tuple(dependency) + (None,) * (5 - len(dependency))
    name, flags, epoch, version, release = fields[:5]
    if not name or flags != "EQ" or not version:
        return None
    return (str(epoch) if epoch not in (None, "") else "0", version, release or "")
