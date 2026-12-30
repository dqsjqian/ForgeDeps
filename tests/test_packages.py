"""Published packages: pinned selection, ABI matching, installation and publishing."""
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from forgedeps import Dependency, ProjectConfig
from forgedeps import deps_build as deps
from forgedeps.build_kit.session import leased_environment
from forgedeps.environments import build_environment, verify_environment, write_environment
from forgedeps.packages import (Package, Portable, _flags, contract_mismatch, describe_target, merge_index, pack,
                                target_mismatch, target_name)
from forgedeps.store import read_manifest

DEPLOYMENT = ("-DCMAKE_OSX_DEPLOYMENT_TARGET=13.0",) if sys.platform == "darwin" else ()
# MSVC records the path of every object file; other compilers leave nothing behind.
PATHS = dict(allow_embedded_paths=sys.platform == "win32")
# Nothing may be fetched from here: a test that needs the source fails loudly.
NOWHERE = "https://source.invalid/"

# Version 3.14 does not know CMAKE_MSVC_RUNTIME_LIBRARY; nghttp2 still asks for it.
BASE = '''cmake_minimum_required(VERSION 3.14)
project(Base C)
add_library(base STATIC base.c)
install(TARGETS base ARCHIVE DESTINATION lib)
install(FILES base.h DESTINATION include)
file(WRITE "${CMAKE_BINARY_DIR}/base.pc" "prefix=${CMAKE_INSTALL_PREFIX}\\nName: base\\nVersion: 1.0\\n")
install(FILES "${CMAKE_BINARY_DIR}/base.pc" DESTINATION lib/pkgconfig)
'''
APP = '''cmake_minimum_required(VERSION 3.21)
project(Widget CXX)
option(WIDGET_EXTRA "Add the extra component" OFF)
option(WIDGET_FANCY "Add the fancy component" OFF)
find_path(BASE_INCLUDE base.h REQUIRED)
add_library(widget STATIC widget.cpp)
target_include_directories(widget PRIVATE "${BASE_INCLUDE}")
install(TARGETS widget ARCHIVE DESTINATION lib)
install(FILES widget.hpp DESTINATION include)
if(WIDGET_EXTRA)
  add_library(extra STATIC extra.cpp)
  install(TARGETS extra ARCHIVE DESTINATION lib)
endif()
'''


def git(directory, *arguments):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.autocrlf=false",
                           "-C", str(directory), *arguments], check=True, capture_output=True, text=True).stdout.strip()


@unittest.skipUnless(shutil.which("cmake") and shutil.which("git"), "CMake and Git are required")
class PackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="forgedeps-packages-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name).resolve()
        cls.sources = {}
        for name, files in {
            "base": {"LICENSE": "Base\n", "base.h": "#pragma once\n#ifdef __cplusplus\nextern \"C\"\n#endif\nint base(void);\n",
                     "base.c": "#if defined(_MSC_VER) && !defined(_DLL)\n#error static MSVC runtime\n#endif\n"
                               "int base(void) { return 40; }\n", "CMakeLists.txt": BASE},
            "widget": {"LICENSE": "Widget\n", "widget.hpp": "int widget();\n", "extra.cpp": "int extra() { return 1; }\n",
                       "widget.cpp": "#include <base.h>\nint widget() { return base() + 2; }\n", "CMakeLists.txt": APP},
        }.items():
            directory = cls.sources[name] = cls.root / "upstream" / name
            directory.mkdir(parents=True)
            for relative, text in files.items():
                (directory / relative).write_text(text, encoding="utf-8", newline="\n")
            git(directory, "init", "--quiet")
            git(directory, "add", ".")
            git(directory, "commit", "--quiet", "-m", "release")
        cls.entries = {}
        for name in cls.sources:
            spec = {"provider": "github", "repo": f"example/{name}", "artifact": "git"}
            cls.entries[name] = {**spec, "resolved": {
                "requested": "latest", "version": "1.0", "tag": "v1.0", "sha256": "", "url": NOWHERE + name,
                "revision": git(cls.sources[name], "rev-parse", "HEAD"), "request_hash": deps.request_hash(spec)}}
        # Publish once, with the extra component, exactly as a release workflow does.
        cls.published = cls.root / "release"
        cls.producer = build_environment(
            cls.lock("producer"), config=cls.config(extra=True), home=cls.home("producer"), jobs=2,
            source_overrides=cls.sources, cmake_options=(*DEPLOYMENT, "-DCMAKE_CXX_STANDARD=17"))
        cls.result = pack(cls.producer, cls.published, name="widget", version="1.0", **PATHS)
        merge_index([cls.result["fragment"]], cls.published / "packages.json")

    @classmethod
    def home(cls, name):
        path = cls.root / "homes" / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    @classmethod
    def lock(cls, name, index=None):
        path = cls.root / "projects" / name / "dependencies.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        entries = json.loads(json.dumps(cls.entries))
        if index is not None:
            entries["widget"]["resolved"]["packages"] = {"url": index.as_uri(), "sha256": deps.sha256(index)}
        path.write_text(json.dumps({"schema": 2, "dependencies": entries}), encoding="utf-8")
        return path

    @staticmethod
    def config(*, extra=False, fancy=False, revision="1"):
        flag = lambda value: "ON" if value else "OFF"
        common = dict(version="", url="", sha256="", license="MIT", license_files=("LICENSE",), root="", kind="cmake")
        return ProjectConfig(name="demo", recipes=(
            Dependency(name="base", artifacts=("lib/libbase.a", "include/base.h"),
                       portable=Portable(revision, language="C"), **common),
            Dependency(name="widget", artifacts=("lib/libwidget.a",), requires=("base",),
                       options=("-DWIDGET_EXTRA=" + flag(extra), "-DWIDGET_FANCY=" + flag(fancy)),
                       portable=Portable("1", features=("WIDGET_EXTRA", "WIDGET_FANCY")), **common)))

    def consume(self, name, *, index="default", config=None, **kwargs):
        lock = self.lock(name, self.published / "packages.json" if index == "default" else index)
        report = {}
        environment = build_environment(lock, config=config or self.config(), home=self.home(kwargs.pop("home", name)),
                                        jobs=2, cmake_options=kwargs.pop("cmake_options", DEPLOYMENT),
                                        report=report, **kwargs)
        return lock, environment, report

    def test_pinned_package_replaces_the_source_build(self):
        lock, environment, report = self.consume("plain")
        self.assertEqual({name: item["origin"] for name, item in report.items()},
                         {"base": "package", "widget": "package"})
        home = self.home("plain")
        self.assertFalse((home / "sources").exists() and any((home / "sources").iterdir()))
        base, widget = environment.artifacts
        self.assertIn("prefix=${pcfiledir}/../..", (base.prefix / "lib/pkgconfig/base.pc").read_text())
        self.assertTrue((widget.prefix / "share/licenses/widget/LICENSE").is_file())
        self.assertFalse((widget.prefix / "build.log").exists())
        receipt = lock.parent / "environment.json"
        write_environment(receipt, environment)
        kwargs = dict(config=self.config(), home=home, cmake_options=DEPLOYMENT)
        self.assertEqual(verify_environment(lock, receipt, **kwargs), environment)
        # Links and runs from another project through ordinary discovery.
        consumer = lock.parent / "consumer"
        consumer.mkdir()
        (consumer / "main.cpp").write_text("#include <widget.hpp>\nint main() { return widget() - 42; }\n")
        (consumer / "CMakeLists.txt").write_text('''cmake_minimum_required(VERSION 3.21)
project(Consumer CXX)
find_library(WIDGET widget REQUIRED)
find_library(BASE base REQUIRED)
find_path(INCLUDE widget.hpp REQUIRED)
add_executable(consumer main.cpp)
target_include_directories(consumer PRIVATE "${INCLUDE}")
target_link_libraries(consumer PRIVATE "${WIDGET}" "${BASE}")
enable_testing()
add_test(NAME runs COMMAND consumer)
''')
        build = consumer / "build"
        with environment.lease():
            for command in (["cmake", "-S", consumer, "-B", build, "-DCMAKE_BUILD_TYPE=Release", *DEPLOYMENT,
                             "-DCMAKE_PREFIX_PATH=" + ";".join(path.as_posix() for path in environment.prefixes)],
                            ["cmake", "--build", build, "--config", "Release"],
                            ["ctest", "--test-dir", build, "-C", "Release", "--no-tests=error"]):
                subprocess.run(list(map(str, command)), check=True, capture_output=True)
        (widget.prefix / "include/widget.hpp").write_text("changed\n")
        with self.assertRaisesRegex(ValueError, "modified"):
            verify_environment(lock, receipt, **kwargs)

    def test_projects_with_different_features_share_one_installation(self):
        _, first, _ = self.consume("small", home="shared")
        _, second, _ = self.consume("large", home="shared", config=self.config(extra=True))
        self.assertEqual(first, second)

    def test_missing_feature_or_changed_recipe_is_not_satisfied(self):
        with self.assertRaisesRegex(ValueError, "widget: the widget package lacks WIDGET_FANCY"):
            self.consume("fancy", config=self.config(fancy=True), packages="require")
        with self.assertRaisesRegex(ValueError, "base: the base recipe differs"):
            self.consume("recipe", config=self.config(revision="2"), packages="require")

    def test_source_build_is_the_fallback_and_is_shared_in_turn(self):
        # Appended to the defaults: replacing them would also drop MSVC's /EHsc.
        flags = (*DEPLOYMENT, "-DCMAKE_CXX_FLAGS_INIT=-DCUSTOM_ABI=1")
        _, environment, report = self.consume("fallback", source_overrides=self.sources, cmake_options=flags)
        self.assertEqual(report["base"]["origin"], "package")
        self.assertEqual(report["widget"]["origin"], "source")
        self.assertIn("-DCUSTOM_ABI=1", report["widget"]["detail"])
        self.assertEqual([item.name for item in environment.artifacts[1].requires], ["base"])
        # A build without packages replaces the slot; package users then accept it.
        _, built, _ = self.consume("source-only", home="mixed", index=None, source_overrides=self.sources)
        self.assertNotIn("package", read_manifest(built.artifacts[1].prefix))
        lock, reused, report = self.consume("mixed-consumer", home="mixed")
        self.assertEqual(reused, built)
        self.assertEqual(report["widget"]["detail"], "reused from this workspace")
        receipt = lock.parent / "environment.json"
        write_environment(receipt, reused)
        kwargs = dict(config=self.config(), home=self.home("mixed"), cmake_options=DEPLOYMENT)
        self.assertEqual(verify_environment(lock, receipt, **kwargs), reused)
        # A build session checks that selection again below its lease, as does a
        # nested project which knows nothing of packages.
        with leased_environment([receipt]) as child:
            variables = {key: child[key] for key in ("FORGEDEPS_ENVIRONMENT", "FORGEDEPS_ENVIRONMENTS")}
            self.assertEqual(verify_environment(lock, receipt, environment=variables, **kwargs), reused)
            selected = build_environment(self.lock("mixed-nested"), environment=variables, only="base", **kwargs)
            self.assertEqual(selected.artifacts, reused.artifacts[:1])
            # Sources edited since then are never accepted that way.
            with mock.patch("forgedeps.environments.locally_edited", return_value=True), self.assertRaises(ValueError):
                verify_environment(lock, receipt, environment=variables, **kwargs)

    def test_edited_sources_never_match_and_are_never_published(self):
        edited = self.root / "edited"
        shutil.copytree(self.sources["widget"], edited)
        (edited / "widget.cpp").write_text("#include <base.h>\nint widget() { return base(); }\n")
        _, environment, report = self.consume("edited", source_overrides={"widget": edited})
        self.assertEqual((report["base"]["origin"], report["widget"]["origin"]), ("package", "source"))
        with self.assertRaisesRegex(ValueError, "base cannot be published"):
            pack(environment, self.root / "refused", name="widget", version="1.0")
        with self.assertRaisesRegex(ValueError, "widget cannot be published"):
            pack(environment, self.root / "refused", name="widget", version="1.0", only=("widget",))

    def test_unavailable_package_builds_but_a_tampered_one_stops(self):
        broken = self.root / "broken"
        shutil.copytree(self.published, broken)
        archive = broken / Path(self.result["archive"]).name
        archive.unlink()
        _, _, report = self.consume("missing", index=broken / "packages.json", source_overrides=self.sources)
        self.assertEqual({item["origin"] for item in report.values()}, {"source"})
        with self.assertRaisesRegex(ValueError, "No usable package for base"):
            self.consume("missing-required", index=broken / "packages.json", packages="require")
        archive.write_bytes(b"not the published archive")
        with self.assertRaisesRegex(ValueError, "SHA256"):
            self.consume("tampered", index=broken / "packages.json", source_overrides=self.sources)
        self.assertFalse((self.home("tampered") / "build/base/headers").exists())

    def test_offline_reuses_the_cached_package_and_off_ignores_it(self):
        self.consume("cached")
        shutil.rmtree(self.home("cached") / "build")
        _, _, report = self.consume("cached", offline=True)
        self.assertEqual({item["origin"] for item in report.values()}, {"package"})
        _, environment, report = self.consume("cached", packages="off", source_overrides=self.sources)
        self.assertEqual(report, {})
        self.assertNotIn("package", read_manifest(environment.artifacts[0].prefix))

    def test_nested_build_accepts_only_what_its_parent_leased(self):
        lock, environment, _ = self.consume("parent")
        receipt = lock.parent / "environment.json"
        write_environment(receipt, environment)
        # The nested project locks the same source but knows nothing of packages.
        nested = self.lock("nested")
        kwargs = dict(home=self.home("parent"), cmake_options=DEPLOYMENT, only="base")
        with leased_environment([receipt]) as child:
            variables = {key: child[key] for key in ("FORGEDEPS_ENVIRONMENT", "FORGEDEPS_ENVIRONMENTS")}
            selected = build_environment(nested, config=self.config(), environment=variables, **kwargs)
            self.assertEqual(selected.artifacts, environment.artifacts[:1])
            with self.assertRaisesRegex(ValueError, "inputs changed"):
                build_environment(nested, config=self.config(revision="2"), environment=variables, **kwargs)

    def test_cmake_reports_where_each_library_came_from(self):
        lock = self.lock("cmake", self.published / "packages.json")
        project = lock.parent / "project"
        project.mkdir()
        (project / "recipes.py").write_text(
            "from forgedeps import Dependency, ProjectConfig\nfrom forgedeps.packages import Portable\n"
            f"CONFIG = {self.config()!r}\n".replace("env_prefix='DEMO'", "env_prefix=None"), encoding="utf-8")
        module = Path(deps.__file__).parent / "cmake/ForgeDeps.cmake"
        (project / "CMakeLists.txt").write_text(f'''cmake_minimum_required(VERSION 3.21)
project(Consumer C CXX)
include("{module.as_posix()}")
forgedeps_environment(FILE "{lock.as_posix()}" PROJECT_CONFIG "${{CMAKE_CURRENT_SOURCE_DIR}}/recipes.py"
    HOME "{self.home("cmake").as_posix()}" CONFIGURATION Release)
''', encoding="utf-8")
        command = ["cmake", "-S", str(project), "-B", str(project / "build"), *DEPLOYMENT,
                   "-DForgeDeps_PYTHON_EXECUTABLE=" + Path(sys.executable).as_posix(), "-DFORGEDEPS_PACKAGES=require"]
        output = subprocess.run(command, check=True, capture_output=True, text=True, encoding="utf-8").stdout
        self.assertRegex(output, r"-- ForgeDeps: base 1\.0: package \(base 1\.0 from widget-1\.0-")
        self.assertRegex(output, r"-- ForgeDeps: widget 1\.0: package")

    def test_archives_are_reproducible_and_free_of_build_paths(self):
        again = pack(self.producer, self.root / "again", name="widget", version="1.0", **PATHS)
        self.assertEqual(again["sha256"], self.result["sha256"])
        self.assertFalse(again["embedded_paths"] and sys.platform != "win32", again["embedded_paths"])
        with tarfile.open(self.result["archive"]) as stream:
            members = {member.name: member for member in stream}
            home = str(self.home("producer")).encode()
            for member in members.values():
                self.assertEqual((member.mtime, member.uid, member.uname), (0, 0, ""))
                if not member.name.endswith(".lib"):
                    self.assertNotIn(home, stream.extractfile(member).read())
        artifact = self.producer.artifacts[0]
        note = artifact.prefix / "include/base.h"
        original, manifest = note.read_bytes(), artifact.manifest.read_bytes()
        try:
            note.write_bytes(original + b"// " + home + b"\n")
            record = json.loads(manifest)
            record["files"]["include/base.h"]["sha256"] = deps.sha256(note)
            artifact.manifest.write_text(json.dumps(record), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "workspace's path: base/include/base.h"):
                pack(self.producer, self.root / "leaky", name="widget", version="1.0")
        finally:
            note.write_bytes(original)
            artifact.manifest.write_bytes(manifest)

    def test_hostile_archive_members_are_rejected(self):
        def archive(name, **attributes):
            path = self.root / "hostile.tar.gz"
            with tarfile.open(path, "w:gz") as stream:
                member = tarfile.TarInfo(name)
                for key, value in attributes.items():
                    setattr(member, key, value)
                stream.addfile(member, io.BytesIO(b""))
            return path
        entry = {"archive": "hostile.tar.gz", "sha256": "0" * 64, "directory": "a/base", "target": None,
                 "contract": {"name": "base", "header_only": True}}
        package = Package({"url": "file:///index", "sha256": "0" * 64}, entry)
        for index, path in enumerate((dict(name="a/base/../../escape"), dict(name="/a/base/file"),
                                      dict(name="a/base/link", type=tarfile.SYMTYPE, linkname="../../outside"),
                                      dict(name="a/base/link", type=tarfile.SYMTYPE, linkname="/etc/passwd"),
                                      dict(name="a/base/hard", type=tarfile.LNKTYPE, linkname="a/base/x"),
                                      dict(name="other/file"))):
            with self.subTest(path), self.assertRaises(ValueError):
                target = self.root / f"hostile-{index}"
                target.mkdir()
                package.extract(archive(**path), target)
        self.assertFalse((self.root / "escape").exists())


class MatchingTests(unittest.TestCase):
    def target(self, **changes):
        base = {"platform": "linux", "architectures": ["x86_64"], "configuration": "Release",
                "compiler": {"id": "GNU", "version": "16.2.0"}, "msvc": "", "crt": "", "runtime": "",
                "iterator_debug": "", "exceptions": True, "rtti": True, "standard": "23",
                "library": {"name": "libstdc++", "abi": "1", "version": "20260807"}, "glibc": "2.41",
                "android_api": "", "minimum_os": "", "visibility": ["", "", ""], "lto": False,
                "flags": {"C": ["-DNDEBUG"], "CXX": ["-DNDEBUG"]}}
        return {**base, **changes}

    def test_cxx_needs_the_same_toolchain_and_c_only_the_same_platform(self):
        clang = self.target(compiler={"id": "Clang", "version": "23.1.8"})
        older = self.target(library={"name": "libstdc++", "abi": "1", "version": "20260430"})
        for actual, reason in ((clang, "compiler Clang"), (older, "is older"),
                               (self.target(compiler={"id": "GNU", "version": "17.1.0"}), "GNU 17"),
                               (self.target(standard="26"), r"C\+\+26"), (self.target(rtti=False), "RTTI"),
                               (self.target(flags={"C": ["-DNDEBUG"], "CXX": ["-DNDEBUG", "-fsanitize=address"]}),
                                "fsanitize")):
            with self.subTest(reason):
                self.assertRegex(target_mismatch(self.target(), actual, "CXX"), reason)
                self.assertEqual(target_mismatch(self.target(), actual, "C"), "")
        self.assertEqual(target_mismatch(self.target(), self.target(standard=""), "CXX"), "")
        for changes, reason in ((dict(glibc="2.39"), "glibc"), (dict(platform="android"), "platform"),
                                (dict(architectures=["arm64"]), "architecture"), (dict(configuration="Debug"), "Debug"),
                                (dict(lto=True), "LTO"), (dict(flags={"C": [], "CXX": []}), "C flags")):
            with self.subTest(reason):
                self.assertRegex(target_mismatch(self.target(), self.target(**changes), "C"), reason)

    def test_msvc_cxx_is_bound_to_its_toolset_while_c_accepts_newer_linkers(self):
        def msvc(version, runtime="dll"):
            return self.target(platform="windows", compiler={"id": "MSVC", "version": "19.52.37029.0"}, msvc=version,
                               crt="ucrt", glibc="", runtime=runtime,
                               library={"name": "msvc", "abi": version, "version": "202612"})
        self.assertRegex(target_mismatch(msvc("1952"), msvc("1953"), "CXX"), "MSVC 1953")
        self.assertEqual(target_mismatch(msvc("1952"), msvc("1953"), "C"), "")
        self.assertRegex(target_mismatch(msvc("1952"), msvc("1951"), "C"), "older")
        self.assertRegex(target_mismatch(msvc("1952"), msvc("1952", "static"), "C"), "runtime")
        mingw = self.target(platform="windows", crt="ucrt", glibc="")
        self.assertRegex(target_mismatch(msvc("1952"), mingw, "C"), "runtime|MinGW")
        self.assertRegex(target_mismatch(mingw, self.target(platform="windows", crt="msvcrt", glibc=""), "C"), "C runtime")

    def test_deployment_targets_and_names(self):
        apple = dict(platform="macos", architectures=["arm64"], glibc="", compiler={"id": "AppleClang", "version": "21.0.0"},
                     library={"name": "libc++", "abi": "1", "version": "220106"})
        published = self.target(**apple, minimum_os="13.0")
        self.assertEqual(target_mismatch(published, self.target(**apple), "CXX"), "")
        self.assertEqual(target_mismatch(published, self.target(**apple, minimum_os="15"), "CXX"), "")
        self.assertRegex(target_mismatch(published, self.target(**apple, minimum_os="12.3"), "CXX"), "deployment target")
        self.assertEqual(target_name(published), "macos-arm64-appleclang21")
        self.assertEqual(target_name(self.target()), "linux-x64-gcc16")
        self.assertEqual(target_name(self.target(platform="android", architectures=["arm64"], android_api="24",
                                                 compiler={"id": "Clang", "version": "22.0.1"})), "android24-arm64-clang22")
        self.assertEqual(target_name(self.target(platform="windows", crt="ucrt")), "windows-x64-mingw-ucrt-gcc16")
        self.assertEqual(target_name(self.target(platform="windows", crt="ucrt", msvc="1952")), "windows-x64-msvc1952")

    def test_flags_keep_only_what_can_change_the_abi(self):
        self.assertEqual(_flags("-O3 -g -Wall -Werror=format -DNDEBUG -arch arm64 -isysroot '/A B' -fPIC "
                                "-mmacosx-version-min=13.0"), ["-DNDEBUG"])
        self.assertEqual(_flags("/DWIN32 /D_WINDOWS /EHsc /W3 /GR /O2 /Ob2 /DNDEBUG /utf-8 /MP8 /wd4996"),
                         ["/DNDEBUG", "/DWIN32", "/D_WINDOWS", "/EHsc"])
        self.assertEqual(_flags("-Wl,-z,now -Wp,-DX -fsanitize=address -march=native /GR-"),
                         ["-Wl,-z,now", "-Wp,-DX", "-fsanitize=address", "-march=native", "/GR-"])

    def test_sdk_version_matters_only_to_projects_using_that_feature(self):
        def contract(qt, version, **changes):
            return {"name": "sdk", "version": "1.0", "language": "CXX", "header_only": False, "kind": "git", "recipe": "1",
                    "source": {"revision": "a" * 40, "sha256": ""}, "options": {}, "requires": {},
                    "scoped": {"QT_STYLE": {"value": "ON", "feature": "QT"}}, "features": ["QT"] if qt else [],
                    "versions": {"QT_VERSION": {"value": version, "feature": "QT"}}, **changes}
        published = contract(True, "6.12.1")
        self.assertEqual(contract_mismatch(published, contract(True, "6.12.1")), "")
        self.assertEqual(contract_mismatch(published, contract(True, "6.13.0")), "")
        self.assertRegex(contract_mismatch(published, contract(True, "6.11.3")), "does not reach")
        self.assertRegex(contract_mismatch(published, contract(True, "7.0.0")), "does not reach")
        self.assertEqual(contract_mismatch(published, contract(False, "")), "")
        plain = {"QT_STYLE": {"value": "OFF", "feature": "QT"}}
        self.assertRegex(contract_mismatch(published, contract(True, "6.12.1", scoped=plain)), "has QT_STYLE=ON, not OFF")
        self.assertEqual(contract_mismatch(published, contract(False, "", scoped=plain)), "")
        archive = contract(True, "6.12.1", source={"revision": "a" * 40, "sha256": "b" * 64})
        self.assertEqual(contract_mismatch(published, archive), "")
        self.assertRegex(contract_mismatch(archive, contract(True, "6.12.1", source={"revision": "a" * 40, "sha256": "c" * 64})),
                         "differs from the published")
        newer = contract(False, "", requires={"tls": contract(False, "", name="tls", recipe="2")})
        built = contract(False, "", requires={"tls": contract(False, "", name="tls")})
        self.assertRegex(contract_mismatch(built, newer), "another dependency: the tls recipe")
        self.assertRegex(contract_mismatch(published, newer), "without tls")

    def test_resolution_pins_the_published_index(self):
        digest = "d" * 64
        def github(path):
            if "/releases/tags/" in path:
                return {"tag_name": "v1.0", "assets": [
                    {"name": "packages.json", "digest": "sha256:" + digest,
                     "browser_download_url": "https://github.com/o/r/releases/download/v1.0/packages.json"}]}
            return {"object": {"type": "commit", "sha": "a" * 40}}
        context = SimpleNamespace(github_json=github)
        spec = {"provider": "github", "repo": "o/r", "artifact": "git", "packages": "packages.json"}
        record = deps.resolve_github(spec, "1.0", context)
        self.assertEqual(record["packages"], {"sha256": digest,
                                              "url": "https://github.com/o/r/releases/download/v1.0/packages.json"})
        self.assertNotIn("packages", deps.resolve_github({**spec, "packages": "absent.json"}, "1.0", context))
        base = {"version": "1.0", "requested": "1.0", "url": "https://x/y", "revision": "a" * 40, "source": spec}
        deps.validate_record({**base, "packages": record["packages"]})
        for wrong in ({"url": "http://x/i.json", "sha256": digest}, {"url": "https://x/i.json"}, "packages.json"):
            with self.subTest(wrong), self.assertRaises(deps.DependencyError):
                deps.validate_record({**base, "packages": wrong})


if __name__ == "__main__":
    unittest.main()
