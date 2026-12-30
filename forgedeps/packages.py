"""Published artifact packages: describe, pack, select and install.

A package is an artifact slot that was built somewhere else. It never replaces a
recipe. A consumer's lock pins the published index by SHA256, the index pins every
archive, and a package is used only when its source, recipe, options and target ABI
match the request. Anything else is built from source, exactly as without packages.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import gzip
import io
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shlex
import tarfile
import time
from typing import Mapping
from urllib.error import URLError

SCHEMA = 1
POLICIES = ("auto", "off", "require")


class PackageUnavailable(ValueError):
    """A pinned package cannot be fetched now; its recipe can still be built."""


@dataclass(frozen=True)
class Portable:
    """A recipe's statement that its installed result can be published.

    revision identifies everything that shapes the output and is not an option:
    build scripts, patches, install hooks. Change it whenever those change.
    """

    revision: str
    #: "C" libraries have one ABI per platform; "CXX" also binds the C++ toolchain.
    language: str = "CXX"
    #: CMake booleans which only add components. A package may offer more of them.
    features: tuple[str, ...] = ()
    #: Option -> feature: how a component was built; it must match to use that feature.
    scoped: Mapping[str, str] = field(default_factory=dict)
    #: Options that only say where this machine keeps an SDK.
    local: tuple[str, ...] = ()
    #: Option -> feature: a version the consumer must reach when it uses the feature.
    minimums: Mapping[str, str] = field(default_factory=dict)


# ── Contract: the machine-independent identity of one artifact ───────────────

def _definition(option):
    name, separator, value = option.removeprefix("-D").partition("=")
    if not option.startswith("-D") or not separator:
        return None
    return name.split(":", 1)[0], value


def _enabled(value):
    return value.upper() in ("ON", "YES", "TRUE", "Y", "1")


def portable_contract(dependency, requires: Mapping[str, dict | None]) -> dict | None:
    """Describe a locked dependency, or None when its result cannot be shared."""
    portable = dependency.portable
    if portable is None or any(requires.get(name) is None for name in dependency.requires):
        return None
    options, features, versions, scoped = {}, [], {}, {}
    for option in dependency.options:
        definition = _definition(option)
        if definition is None:
            return None
        name, value = definition
        if name in portable.local:
            continue
        if name in portable.minimums:
            versions[name] = {"value": value, "feature": portable.minimums[name]}
        elif name in portable.scoped:
            scoped[name] = {"value": value, "feature": portable.scoped[name]}
        elif name in portable.features:
            if _enabled(value):
                features.append(name)
        else:
            options[name] = value
    return {"name": dependency.name, "version": dependency.version, "language": portable.language,
            "header_only": dependency.header_only, "kind": dependency.kind, "recipe": portable.revision,
            "source": {"revision": dependency.revision, "sha256": dependency.sha256},
            "options": options, "features": sorted(set(features)), "scoped": scoped, "versions": versions,
            "requires": {name: requires[name] for name in dependency.requires}}


def _same_source(published, wanted):
    if published["sha256"] and wanted["sha256"]:
        return published["sha256"] == wanted["sha256"]
    return bool(published["revision"]) and published["revision"] == wanted["revision"]


def _numbers(value):
    return tuple(int(part) for part in re.findall(r"\d+", str(value)))


def contract_mismatch(published, wanted, *, nested=False) -> str:
    """Why a published artifact does not provide what was requested, or ''."""
    name = wanted["name"]
    if published["name"] != name or published["header_only"] != wanted["header_only"]:
        return f"{name} is not the published library"
    if not _same_source(published["source"], wanted["source"]):
        return f"{name} {wanted['version']} differs from the published {name} {published['version']}"
    if (published["kind"], published["recipe"]) != (wanted["kind"], wanted["recipe"]):
        return f"the {name} recipe differs from the published one"
    changed = sorted(key for key in {*published["options"], *wanted["options"]}
                     if published["options"].get(key) != wanted["options"].get(key))
    if changed:
        return f"{name} options differ: {', '.join(changed)}"
    # Features and Qt-like SDK versions concern the components a consumer links.
    # They do not change what another package saw when it was compiled.
    if not nested:
        missing = sorted(set(wanted["features"]) - set(published["features"]))
        if missing:
            return f"the {name} package lacks {', '.join(missing)}"
        for option, item in sorted(wanted["scoped"].items()):
            built = published["scoped"].get(option, {}).get("value")
            if item["feature"] in wanted["features"] and built != item["value"]:
                return f"the {name} package has {option}={built}, not {item['value']}"
        for option, item in sorted(wanted["versions"].items()):
            if item["feature"] not in wanted["features"]:
                continue
            built = published["versions"].get(option, {}).get("value", "")
            have, need = _numbers(item["value"]), _numbers(built)
            if not have or not need or have[0] != need[0] or have < need:
                return f"{option} {item['value'] or '(none)'} does not reach the package's {built or '(none)'}"
    for dependency, requirement in sorted(wanted["requires"].items()):
        if dependency not in published["requires"]:
            if nested:
                continue
            return f"the {name} package was built without {dependency}"
        reason = contract_mismatch(published["requires"][dependency], requirement, nested=True)
        if reason:
            return f"{name} was built against another dependency: {reason}"
    return ""


# ── Target: the ABI a binary was compiled for ────────────────────────────────

# Flags that change diagnostics, debug data or optimisation, never the ABI.
_NEUTRAL_FLAG = re.compile(
    r"-W(?![lpa],).*|-w|-pedantic.*|-g(gdb|dwarf|line-tables-only)?[-0-9]*|-O[0-3sz]?|-pipe|-f(PIC|PIE)"
    r"|-f(diagnostics-|no-omit-frame-pointer|color-diagnostics|ansi-escape-codes).*"
    r"|[-/](W[0-4X]|WX-|Wall|w[deo1-4]\d+|nologo|MP\d*|O[12dxst]|Ob[0-3]|Oi|Z[i7]|FS|utf-8|bigobj"
    r"|permissive-?|GR)")
# Platform selection is compared through the probed target instead.
_PLATFORM_FLAG = re.compile(r"-m(macosx|macos|iphoneos|ios|ios-simulator|iphonesimulator)-version-min=.*"
                            r"|--target=.*")
_PLATFORM_OPTION = ("-arch", "-isysroot", "-target", "--sysroot")


def _flags(*values):
    result, skip = set(), False
    for value in values:
        try:
            tokens = shlex.split(value)
        except ValueError:
            tokens = value.split()
        for token in tokens:
            if skip:
                skip = False
            elif token in _PLATFORM_OPTION:
                skip = True
            elif not _NEUTRAL_FLAG.fullmatch(token) and not _PLATFORM_FLAG.fullmatch(token):
                result.add(token)
    return sorted(result)


def describe_target(target: Mapping) -> dict:
    """Reduce a toolchain probe to the facts that decide link compatibility."""
    markers, cmake = target["abi"]["cxx"], target["cmake"]
    first = markers[0]
    # An undefined macro is stringified as its own name.
    number = lambda key: first.get(key, "") if first.get(key, "")[:1].isdigit() else ""
    configuration = target["configuration"].upper()
    runtime = ""
    if number("msvc"):
        # An unset MSVC_RUNTIME_LIBRARY and its spelled-out default are one ABI.
        runtime = ("dll" if number("msvc_dll_runtime") else "static") + ("-debug" if number("debug") else "")
    if number("msvc"):
        library = {"name": "msvc", "abi": number("msvc"), "version": number("msvc_stl")}
    elif number("libcpp"):
        library = {"name": "libc++", "abi": number("libcpp_abi"), "version": number("libcpp")}
    else:
        library = {"name": "libstdc++", "abi": number("glibcxx_cxx11_abi"), "version": number("glibcxx")}
    return {
        "platform": first["platform"],
        "architectures": sorted({item["arch"] for item in markers}),
        "configuration": target["configuration"],
        "compiler": {"id": target["cxx"]["id"], "version": target["cxx"]["version"]},
        "msvc": number("msvc"),
        "crt": first.get("crt", ""),
        "runtime": runtime,
        "iterator_debug": number("iterator_debug"),
        "exceptions": bool(number("exceptions") or number("msvc_exceptions")),
        "rtti": bool(number("rtti") or number("msvc_rtti")),
        "standard": cmake.get("CMAKE_CXX_STANDARD", ""),
        "library": library,
        "glibc": number("glibc"),
        "android_api": number("android_api"),
        "minimum_os": cmake.get("CMAKE_OSX_DEPLOYMENT_TARGET", ""),
        "visibility": [cmake.get(key, "") for key in (
            "CMAKE_C_VISIBILITY_PRESET", "CMAKE_CXX_VISIBILITY_PRESET", "CMAKE_VISIBILITY_INLINES_HIDDEN")],
        "lto": _enabled(cmake.get("CMAKE_INTERPROCEDURAL_OPTIMIZATION", "")),
        "flags": {language: _flags(cmake.get(f"CMAKE_{language}_FLAGS", ""),
                                   cmake.get(f"CMAKE_{language}_FLAGS_{configuration}", ""))
                  for language in ("C", "CXX")},
    }


def target_mismatch(published, actual, language) -> str:
    """Why a binary cannot be linked into this target, or ''."""
    for key, label in (("platform", "platform"), ("architectures", "architecture"),
                       ("configuration", "configuration"), ("crt", "C runtime"),
                       ("runtime", "MSVC runtime"), ("visibility", "symbol visibility"), ("lto", "LTO")):
        if published[key] != actual[key]:
            show = lambda value: ", ".join(value) if isinstance(value, list) else str(value)
            return f"{label} {show(actual[key]) or '(none)'}, package has {show(published[key]) or '(none)'}"
    if bool(published["msvc"]) != bool(actual["msvc"]):
        return "MSVC and MinGW binaries cannot be mixed"
    if _numbers(actual["glibc"]) < _numbers(published["glibc"]):
        return f"glibc {actual['glibc'] or '(none)'} is older than the package's {published['glibc']}"
    if _numbers(actual["android_api"]) < _numbers(published["android_api"]):
        return f"Android API {actual['android_api']} is below the package's {published['android_api']}"
    # No deployment target means the newest system the SDK supports.
    if actual["minimum_os"] and _numbers(actual["minimum_os"]) < _numbers(published["minimum_os"]):
        return f"deployment target {actual['minimum_os']} is below the package's {published['minimum_os']}"
    if published["flags"]["C"] != actual["flags"]["C"]:
        return _flag_difference("C", published, actual)
    if language == "C":
        # Microsoft supports linking older objects with an equal or newer toolset.
        if _numbers(actual["msvc"]) < _numbers(published["msvc"]):
            return f"MSVC {actual['msvc']} is older than the package's {published['msvc']}"
        return ""
    compiler, built = actual["compiler"], published["compiler"]
    if compiler["id"] != built["id"]:
        return f"compiler {compiler['id']}, package was built with {built['id']}"
    # C++23 is still a preview mode in MSVC, so its ABI is fixed per toolset only.
    if published["msvc"] != actual["msvc"]:
        return f"MSVC {actual['msvc']}, package was built with {published['msvc']}"
    if _numbers(compiler["version"])[:1] != _numbers(built["version"])[:1]:
        return f"{compiler['id']} {compiler['version']}, package was built with {built['version']}"
    # Without a request the recipe chooses its own standard, as it did for the package.
    if actual["standard"] not in ("", published["standard"]):
        return f"C++{actual['standard']}, package was built as C++{published['standard']}"
    library, provided = actual["library"], published["library"]
    if (library["name"], library["abi"]) != (provided["name"], provided["abi"]):
        return f"standard library {library['name']} {library['abi']}, package uses {provided['name']} {provided['abi']}"
    if library["name"] == "libstdc++" and _numbers(library["version"]) < _numbers(provided["version"]):
        return f"libstdc++ {library['version']} is older than the package's {provided['version']}"
    for key, label in (("exceptions", "exceptions"), ("rtti", "RTTI"), ("iterator_debug", "iterator debugging")):
        if published[key] != actual[key]:
            return f"{label} setting differs from the package"
    if published["flags"]["CXX"] != actual["flags"]["CXX"]:
        return _flag_difference("C++", published, actual, "CXX")
    return ""


def _flag_difference(label, published, actual, language="C"):
    difference = sorted(set(published["flags"][language]) ^ set(actual["flags"][language]))
    return f"{label} flags differ: {' '.join(difference)}"


def target_name(target: Mapping) -> str:
    """Readable archive suffix, for example macos-arm64-appleclang21."""
    architecture = "-".join(target["architectures"]).replace("x86_64", "x64")
    platform = target["platform"] + (target["android_api"] if target["platform"] == "android" else "")
    if target["msvc"]:
        compiler = "msvc" + target["msvc"]
    else:
        family = {"GNU": "gcc"}.get(target["compiler"]["id"], target["compiler"]["id"].lower())
        compiler = family + target["compiler"]["version"].split(".", 1)[0]
        if target["platform"] == "windows":
            compiler = f"mingw-{target['crt']}-{compiler}"
    return f"{platform}-{architecture}-{compiler}"


# ── Index and selection ──────────────────────────────────────────────────────

_ARCHIVE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*\.tar\.gz")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _relative(value):
    path = PurePosixPath(value)
    if (not isinstance(value, str) or not path.parts or path.is_absolute() or "\\" in value
            or any(part in (".", "..") or ":" in part for part in path.parts)):
        raise ValueError(f"Unsafe path in an artifact package: {value!r}")
    return path


def validate_index(value) -> list[dict]:
    if not isinstance(value, dict) or value.get("schema") != SCHEMA or not isinstance(value.get("packages"), list):
        raise ValueError("Unsupported artifact package index")
    for entry in value["packages"]:
        try:
            valid = (_ARCHIVE.fullmatch(entry["archive"]) and _DIGEST.fullmatch(entry["sha256"])
                     and entry["contract"]["name"] and _relative(entry["directory"])
                     and (entry["target"] is None) == entry["contract"]["header_only"])
        except (KeyError, TypeError) as error:
            raise ValueError("Invalid artifact package entry") from error
        if not valid:
            raise ValueError("Invalid artifact package entry")
    return value["packages"]


@dataclass(frozen=True)
class Package:
    """One published artifact together with the index that pins it."""

    index: Mapping
    entry: Mapping

    @property
    def name(self) -> str:
        return self.entry["contract"]["name"]

    @property
    def identity(self) -> dict:
        return {"archive": self.entry["sha256"], "directory": self.entry["directory"]}

    @property
    def label(self) -> str:
        return f"{self.name} {self.entry['contract']['version']} from {self.entry['archive']}"

    def record(self) -> dict:
        return {"index": dict(self.index), "entry": dict(self.entry)}

    @classmethod
    def from_manifest(cls, manifest: Mapping | None) -> "Package | None":
        record = (manifest or {}).get("package")
        return cls(record["index"], record["entry"]) if record else None

    def mismatch(self, contract, target) -> str:
        return (contract_mismatch(self.entry["contract"], contract) or
                (target_mismatch(self.entry["target"], target, contract["language"])
                 if self.entry["target"] is not None else ""))

    def fetch(self, home: Path, *, offline=False) -> Path:
        base = self.index["url"].rsplit("/", 1)[0]
        return _fetch(f"{base}/{self.entry['archive']}", self.entry["sha256"], home, offline)

    def extract(self, archive: Path, prefix: Path):
        """Unpack only this artifact; links and files must stay inside it."""
        root = _relative(self.entry["directory"]).parts
        found = False
        with tarfile.open(archive, "r:gz") as stream:
            for member in stream:
                parts = _relative(member.name).parts
                if parts[:len(root)] != root or len(parts) == len(root):
                    continue
                found = True
                relative = PurePosixPath(*parts[len(root):])
                destination = prefix / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                if member.isdir():
                    destination.mkdir(exist_ok=True)
                elif member.issym():
                    pointed = posixpath.normpath((relative.parent / member.linkname).as_posix())
                    if PurePosixPath(member.linkname).is_absolute() or pointed.split("/")[0] == "..":
                        raise ValueError(f"Artifact package link leaves its directory: {member.name}")
                    destination.symlink_to(member.linkname)
                elif member.isreg():
                    with stream.extractfile(member) as source, destination.open("xb") as output:
                        while block := source.read(1024 * 1024):
                            output.write(block)
                    destination.chmod(0o755 if member.mode & 0o111 else 0o644)
                else:
                    raise ValueError(f"Artifact package contains a special file: {member.name}")
        if not found:
            raise ValueError(f"{self.entry['archive']} does not contain {self.entry['directory']}")


def _fetch(url, sha256, home, offline) -> Path:
    from .source_cache import fetch_download
    directory = Path(home) / "downloads/packages"
    directory.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(3):
        try:
            return fetch_download(url, sha256, directory, offline=offline, archive=False)
        except ValueError as error:
            # A digest mismatch is an integrity failure, never a reason to continue.
            if "SHA256" in str(error):
                raise
            raise PackageUnavailable(str(error)) from error
        except (URLError, OSError) as error:
            if attempt == 2:
                raise PackageUnavailable(f"{url}: {error}") from error
            time.sleep(2 ** attempt)


class Catalog:
    """Every package index pinned by one lock file."""

    def __init__(self, indices, *, home, offline=False, policy="auto"):
        if policy not in POLICIES:
            raise ValueError(f"Package policy must be one of {', '.join(POLICIES)}: {policy!r}")
        self.indices = [] if policy == "off" else list(indices)
        self.home, self.offline, self.policy = home, offline, policy
        self._entries = None
        self.problems = []

    @classmethod
    def from_lock(cls, file: Path, **kwargs):
        from .deps_build import DependencyError, _entry_record, load_json
        indices = []
        for entry in load_json(file)["dependencies"].values():
            try:
                record = _entry_record(entry, allow_missing=True) or {}
            except DependencyError:
                continue  # Selected dependencies report their own invalid records.
            index = record.get("packages")
            if index and index not in indices:
                indices.append(index)
        return cls(indices, **kwargs)

    def pins(self, package: Package) -> bool:
        return any(index["sha256"] == package.index["sha256"] for index in self.indices)

    @property
    def entries(self) -> list[Package]:
        if self._entries is None:
            self._entries = []
            for index in self.indices:
                try:
                    path = _fetch(index["url"], index["sha256"], self.home, self.offline)
                except PackageUnavailable as error:
                    self.problems.append(str(error))
                    continue
                packages = validate_index(json.loads(path.read_text(encoding="utf-8")))
                self._entries.extend(Package(index, entry) for entry in packages)
        return self._entries

    def select(self, contract, target) -> tuple[Package | None, str]:
        """Return a usable package, or None and the closest candidate's reason."""
        candidates = [package for package in self.entries if package.name == contract["name"]]
        reasons = []
        for package in candidates:
            reason = package.mismatch(contract, target)
            if not reason:
                return package, ""
            built = package.entry["target"]
            distance = 0 if built is None or target is None else sum(
                built[key] != target[key] for key in ("platform", "architectures", "crt"))
            reasons.append((distance, reason))
        if reasons:
            return None, min(reasons, key=lambda item: item[0])[1]
        return None, "; ".join(self.problems)


def package_policy(value=None) -> str:
    return value or os.environ.get("FORGEDEPS_PACKAGES") or "auto"


# ── Publishing ───────────────────────────────────────────────────────────────

def _spellings(path: Path):
    text = Path(path).as_posix()
    native = text.replace("/", "\\")
    return {spelling.encode() for spelling in (text, native, native.replace("\\", "\\\\"))}


def _relocatable(relative: PurePosixPath, data: bytes, prefix: Path) -> bytes:
    """pkg-config files are the one installed format that spells out its prefix."""
    if relative.suffix != ".pc":
        return data
    up = "/".join([".."] * (len(relative.parts) - 1))
    for spelling in sorted(_spellings(prefix), key=len, reverse=True):
        data = data.replace(spelling, b"${pcfiledir}/" + up.encode())
    return data


def pack(environment, output: Path, *, name: str, version: str, only=(), allow_embedded_paths=False) -> dict:
    """Write one archive for the leased artifacts and return its index fragment."""
    from .store import read_manifest
    selected = [artifact for artifact in environment.artifacts if not only or artifact.name in only]
    if not selected or set(only) - {artifact.name for artifact in selected}:
        raise ValueError("Select artifacts that belong to this environment")
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    with environment.lease():
        portables, targets = {}, []
        for artifact in selected:
            portable = read_manifest(artifact.prefix).get("portable")
            if not portable:
                raise ValueError(f"{artifact.name} cannot be published: it needs a portable recipe "
                                 "and the unmodified locked source")
            portables[artifact.name] = portable
            if portable["target"] is not None:
                targets.append(portable["target"])
        if not targets or len({target_name(target) for target in targets}) != 1:
            raise ValueError("A package needs compiled artifacts for exactly one target")
        if targets[0]["platform"] in ("macos", "ios", "iossimulator") and not targets[0]["minimum_os"]:
            raise ValueError("Set CMAKE_OSX_DEPLOYMENT_TARGET before publishing an Apple package")
        stem = f"{name}-{version}-{target_name(targets[0])}"
        archive = output / (stem + ".tar.gz")
        if not _ARCHIVE.fullmatch(archive.name):
            raise ValueError(f"Unsafe package name: {archive.name}")
        home = selected[0].prefix.parent.parent.parent
        members, embedded, entries = {}, [], []
        for artifact in selected:
            directory = f"{stem}/{artifact.name}"
            for relative, item in read_manifest(artifact.prefix)["files"].items():
                if relative == "build.log" or item.get("directory"):
                    continue
                member = f"{directory}/{relative}"
                if "link" in item:
                    members[member] = (item["link"], None)
                    continue
                data = _relocatable(PurePosixPath(relative), (artifact.prefix / relative).read_bytes(),
                                    artifact.prefix)
                if any(spelling in data for spelling in _spellings(home)):
                    embedded.append(f"{artifact.name}/{relative}")
                members[member] = (data, bool(item["executable"]))
            entries.append({"archive": archive.name, "directory": directory, **portables[artifact.name]})
        if embedded and not allow_embedded_paths:
            raise ValueError("Published files contain this workspace's path: " + ", ".join(sorted(embedded)[:12]))
        description = json.dumps({"schema": SCHEMA, "packages": entries}, indent=2, sort_keys=True) + "\n"
        members[f"{stem}/package.json"] = (description.encode(), False)
        _write_archive(archive, members)
    from .store import _sha
    digest = _sha(archive)
    fragment = {"schema": SCHEMA, "packages": [
        {**entry, "sha256": digest, "size": archive.stat().st_size} for entry in entries]}
    validate_index(fragment)
    (output / (stem + ".json")).write_text(json.dumps(fragment, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"archive": str(archive), "sha256": digest, "fragment": str(output / (stem + ".json")),
            "embedded_paths": sorted(embedded)}


def _write_archive(path, members):
    """Equal inputs produce equal bytes: no clock, owner or file-system order."""
    with path.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed, \
            tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as stream:
        for name, (data, executable) in sorted(members.items()):
            member = tarfile.TarInfo(name)
            if executable is None:
                member.type, member.linkname = tarfile.SYMTYPE, data
                stream.addfile(member)
                continue
            member.size, member.mode = len(data), 0o755 if executable else 0o644
            stream.addfile(member, io.BytesIO(data))


def merge_index(fragments, output: Path) -> dict:
    """Combine per-target fragments into the index consumers pin."""
    packages, seen = [], set()
    for fragment in fragments:
        for entry in validate_index(json.loads(Path(fragment).read_text(encoding="utf-8"))):
            key = (entry["archive"], entry["directory"])
            if key in seen:
                raise ValueError(f"Duplicate package: {entry['directory']}")
            seen.add(key)
            packages.append(entry)
    if not packages:
        raise ValueError("A package index needs at least one fragment")
    index = {"schema": SCHEMA, "packages": sorted(packages, key=lambda item: item["directory"])}
    Path(output).write_text(json.dumps(index, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"index": str(output), "packages": len(packages)}
