"""Real consumer-independent builds through an externally injected recipe."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace

from forgedeps import Dependency, ProjectConfig
from forgedeps import deps_build as deps
from forgedeps.environments import build_environment, read_environment, verify_environment, write_environment
from forgedeps.build_kit.session import leased_environment


@unittest.skipUnless(shutil.which('cmake'), 'CMake unavailable')
class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='forgedeps-environment-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / 'shared'
        self.home.mkdir()
        self.source = self.root / 'vendor'
        self.source.mkdir()
        (self.source / 'LICENSE').write_text('Fixture license\n')
        (self.source / 'fixture.h').write_text('int fixture(void);\n')
        (self.source / 'fixture.c').write_text('int fixture(void) { return 42; }\n')
        (self.source / 'fixture.pc').write_text('prefix=${pcfiledir}/../..\nName: fixture\nVersion: 1.0\n')
        (self.source / 'CMakeLists.txt').write_text('''cmake_minimum_required(VERSION 3.21)
project(Fixture C)
add_library(fixture STATIC fixture.c)
install(TARGETS fixture ARCHIVE DESTINATION lib)
install(FILES fixture.h DESTINATION include)
install(FILES fixture.pc DESTINATION lib/pkgconfig)
''')
        self.recipe = Dependency(name='fixture', version='', url='', sha256='',
                                 license='MIT', license_files=('LICENSE',), root='', kind='cmake',
                                 artifacts=('include/fixture.h', 'lib/libfixture.a',
                                            'lib/pkgconfig/fixture.pc'))
        spec = {'provider': 'github', 'repo': 'example/fixture', 'artifact': 'archive'}
        record = {'requested': 'latest', 'version': '1.0', 'revision': 'a' * 40,
                  'tag': 'v1.0', 'url': 'https://example.invalid/fixture.tar.gz',
                  'sha256': 'b' * 64, 'request_hash': deps.request_hash(spec)}
        self.lock = self.root / 'project-one/dependencies.json'
        self.lock.parent.mkdir()
        self.lock.write_text(json.dumps({'schema': 2, 'dependencies': {
            'fixture': {**spec, 'resolved': record}}}))
        self.kwargs = dict(home=self.home, source_overrides={'fixture': self.source}, jobs=1)

    def test_real_build_reused_between_projects_and_changed_source_rejected(self):
        first_config = ProjectConfig(name='first-consumer', recipes=(self.recipe,))
        first = build_environment(self.lock, config=first_config, **self.kwargs)
        prefix = first.prefixes[0]
        manifest = (prefix / 'manifest.json').read_bytes()
        receipt = self.root / 'first.json'
        write_environment(receipt, first)
        other = self.root / 'other-consumer/dependencies.json'
        other.parent.mkdir()
        shutil.copyfile(self.lock, other)
        second = build_environment(other, config=replace(first_config, name='other-consumer'), **self.kwargs)
        self.assertEqual(first, second)
        self.assertEqual(manifest, (prefix / 'manifest.json').read_bytes())
        self.assertEqual(len(list((self.home / 'build/fixture').iterdir())), 1)
        # Use the actual static archive from the shared prefix in another CMake project.
        consumer = self.root / 'consumer'
        consumer.mkdir()
        (consumer / 'main.c').write_text('#include "fixture.h"\nint main(void) { return fixture() != 42; }\n')
        (consumer / 'CMakeLists.txt').write_text('''cmake_minimum_required(VERSION 3.21)
project(Consumer C)
find_path(FIXTURE_INCLUDE fixture.h REQUIRED)
find_library(FIXTURE_LIBRARY NAMES fixture REQUIRED)
add_executable(consumer main.c)
target_include_directories(consumer PRIVATE "${FIXTURE_INCLUDE}")
target_link_libraries(consumer PRIVATE "${FIXTURE_LIBRARY}")
enable_testing()
add_test(NAME actual-shared-library COMMAND consumer)
''')
        with first.lease():
            subprocess.run(['cmake', '-S', str(consumer), '-B', str(consumer / 'build'),
                            '-DCMAKE_PREFIX_PATH=' + str(prefix)], check=True, capture_output=True)
            subprocess.run(['cmake', '--build', str(consumer / 'build'), '--config', 'Release'],
                           check=True, capture_output=True)
            subprocess.run(['ctest', '--test-dir', str(consumer / 'build'), '-C', 'Release',
                            '--output-on-failure'], check=True, capture_output=True)
        verify_environment(self.lock, receipt, config=first_config, **self.kwargs)
        source = self.source / 'fixture.c'
        timestamp = source.stat().st_mtime_ns
        source.write_text('int fixture(void) { return 43; }\n')
        os.utime(source, ns=(timestamp, timestamp))
        with self.assertRaisesRegex(ValueError, 'inputs changed'):
            verify_environment(self.lock, receipt, config=first_config, **self.kwargs)
        self.assertEqual(manifest, (prefix / 'manifest.json').read_bytes())
        changed = build_environment(self.lock, config=first_config, **self.kwargs)
        self.assertEqual(changed.prefixes, first.prefixes)
        self.assertNotEqual(changed.artifacts[0].fingerprint, first.artifacts[0].fingerprint)
        with self.assertRaisesRegex(ValueError, 'generation changed'):
            with first.lease():
                pass

    def test_nested_process_inherits_workspace_interpreter_and_offline_policy(self):
        from unittest.mock import patch
        config = ProjectConfig(name='nested', recipes=(self.recipe,))
        script = self.source / 'CMakeLists.txt'
        with script.open('a', encoding='utf-8') as out:
            out.write('''
file(WRITE "${CMAKE_BINARY_DIR}/selection.txt"
    "$ENV{FORGEDEPS_HOME}\\n$ENV{FORGEDEPS_PYTHON_EXECUTABLE}\\n$ENV{FORGEDEPS_OFFLINE}\\n")
install(FILES "${CMAKE_BINARY_DIR}/selection.txt" DESTINATION share)
''')
        with patch.dict(os.environ, FORGEDEPS_HOME=str(self.root / 'other'),
                        FORGEDEPS_PYTHON_EXECUTABLE='wrong-python', FORGEDEPS_OFFLINE='0'):
            selected = build_environment(self.lock, config=config, offline=True, **self.kwargs)
            values = (selected.prefixes[0] / 'share/selection.txt').read_text().splitlines()
            self.assertEqual(values, [str(self.home), sys.executable, '1'])
            self.assertEqual(os.environ['FORGEDEPS_PYTHON_EXECUTABLE'], 'wrong-python')
            self.assertEqual(selected, build_environment(self.lock, config=config, **self.kwargs))

    def test_cycles_fail_before_source_or_toolchain_work(self):
        cyclic = replace(self.recipe, requires=('fixture',))
        with self.assertRaisesRegex(ValueError, 'Cyclic'):
            build_environment(self.lock, config=ProjectConfig(name='cycle', recipes=(cyclic,)), **self.kwargs)

    def test_nested_strict_cpp_configure_reuses_prepared_dependency(self):
        # AriaAgent prepares the graph before Mira's CMakeLists makes C++23
        # strict and forwards its effective PIC/empty flag values to the bridge.
        config = ProjectConfig(name='outer', recipes=(self.recipe,))
        options = ('-DCMAKE_CXX_STANDARD=23', '-DCMAKE_CXX_STANDARD_REQUIRED=ON')
        selected = build_environment(self.lock, config=config, cmake_options=options, **self.kwargs)
        artifact = selected.artifacts[0]
        manifest = artifact.manifest.read_bytes()
        parent = self.root / 'nested-strict'
        parent.mkdir()
        recipe = parent / 'recipes.py'
        recipe.write_text('from forgedeps import Dependency, ProjectConfig\n'
                          f'CONFIG = ProjectConfig(name="inner", recipes=({self.recipe!r},))\n')
        module = Path(__file__).resolve().parents[1] / 'forgedeps/cmake/ForgeDeps.cmake'
        (parent / 'CMakeLists.txt').write_text(f'''cmake_minimum_required(VERSION 3.21)
project(Nested LANGUAGES C CXX)
set(CMAKE_CXX_STANDARD 23)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)
include("{module.as_posix()}")
forgedeps_environment(FILE "{self.lock.as_posix()}" PROJECT_CONFIG "{recipe.as_posix()}"
    ONLY fixture PROFILE mira HOME "{self.home.as_posix()}"
    SOURCE_OVERRIDES "fixture={self.source.as_posix()}")
''')
        command = ['cmake', '-S', str(parent), '-B', str(parent / 'build'),
                   '-G', json.loads(manifest)['inputs']['target']['cmake']['CMAKE_GENERATOR'],
                   '-DCMAKE_BUILD_TYPE=Release', f'-DForgeDeps_PYTHON_EXECUTABLE={sys.executable}']
        environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        with leased_environment([selected], env=environment) as child_env:
            for _ in range(2):  # First configure generates a receipt; second checks it.
                result = subprocess.run(command, env=child_env, capture_output=True, text=True, timeout=45)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(read_environment(parent / 'build/forgedeps-environment.json'), selected)
                self.assertEqual(artifact.manifest.read_bytes(), manifest)
            changed = subprocess.run([*command, '-DCMAKE_C_FLAGS=-DFIXTURE_ABI_CHANGE=1'],
                                     env=child_env, capture_output=True, text=True, timeout=45)
            self.assertNotEqual(changed.returncode, 0)
            self.assertIn('Artifact inputs changed', changed.stdout + changed.stderr)
            self.assertEqual(artifact.manifest.read_bytes(), manifest)
        self.assertEqual(list((self.home / 'state/transactions').iterdir()), [])

    def test_first_cmake_configure_and_cached_configure_share_identity(self):
        parent = self.root / 'cmake-parent'
        parent.mkdir()
        config = parent / 'recipes.py'
        config.write_text('from forgedeps import Dependency, ProjectConfig\n'
                          'CONFIG = ProjectConfig(name="fixture", recipes=(Dependency('
                          'name="fixture", version="", url="", sha256="", root="", '
                          'kind="cmake", license="MIT", license_files=("LICENSE",), '
                          'artifacts=("include/fixture.h", "lib/libfixture.a")),))\n')
        module = Path(__file__).resolve().parents[1] / 'forgedeps/cmake/ForgeDeps.cmake'
        (parent / 'CMakeLists.txt').write_text(f'''cmake_minimum_required(VERSION 3.21)
project(Parent LANGUAGES C CXX)
include("{module.as_posix()}")
forgedeps_environment(FILE "{self.lock.as_posix()}" PROJECT_CONFIG "{config.as_posix()}"
    HOME "{self.home.as_posix()}" SOURCE_OVERRIDES "fixture={self.source.as_posix()}")
''')
        command = ['cmake', '-S', str(parent), '-B', str(parent / 'build'),
                   '-DCMAKE_BUILD_TYPE=Release', f'-DForgeDeps_PYTHON_EXECUTABLE={sys.executable}']
        environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        first = subprocess.run(command, env=environment, capture_output=True, text=True)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        receipt = parent / 'build/forgedeps-environment.json'
        selected = read_environment(receipt)
        before = receipt.read_bytes()
        with selected.lease():
            check = subprocess.run(command, env={**environment, 'FORGEDEPS_ENVIRONMENT': str(receipt)},
                                   capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertEqual(before, receipt.read_bytes())
        # Mira's first nested TLS configure has no output receipt yet. It
        # must generate one by consuming the parent's generation, without
        # attempting to acquire an exclusive lock on that same dependency.
        nested = parent / 'fresh-nested-build'
        fresh = [*command[:command.index('-B') + 1], str(nested),
                 *command[command.index('-B') + 2:]]
        manifests = {artifact.manifest: artifact.manifest.read_bytes() for artifact in selected.artifacts}
        with selected.lease():
            first_nested = subprocess.run(fresh, env={**environment,
                'FORGEDEPS_ENVIRONMENT': str(receipt),
                'FORGEDEPS_ENVIRONMENTS': json.dumps([str(receipt)])},
                capture_output=True, text=True, timeout=30)
        self.assertEqual(first_nested.returncode, 0, first_nested.stdout + first_nested.stderr)
        self.assertEqual(read_environment(nested / 'forgedeps-environment.json'), selected)
        self.assertEqual(manifests, {path: path.read_bytes() for path in manifests})

    def test_two_configures_in_one_cmake_process_reuse_the_same_generation(self):
        parent = self.root / 'nested-project'
        parent.mkdir()
        policy = parent / 'recipes.py'
        policy.write_text('from forgedeps import Dependency, ProjectConfig\n'
                          f'CONFIG = ProjectConfig(name="nested", recipes=({self.recipe!r},))\n')
        module = Path(__file__).resolve().parents[1] / 'forgedeps/cmake/ForgeDeps.cmake'
        (parent / 'CMakeLists.txt').write_text(f'''cmake_minimum_required(VERSION 3.21)
project(Nested C CXX)
include("{module.as_posix()}")
foreach(name outer inner)
    forgedeps_environment(FILE "{self.lock.as_posix()}" PROJECT_CONFIG "{policy.as_posix()}"
        HOME "{self.home.as_posix()}" SOURCE_OVERRIDES "fixture={self.source.as_posix()}"
        OUTPUT "${{CMAKE_BINARY_DIR}}/${{name}}.json")
endforeach()
file(WRITE "${{CMAKE_BINARY_DIR}}/paths.txt" "$ENV{{PKG_CONFIG_PATH}}")
''')
        build = parent / 'build'
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        command = ['cmake', '-S', str(parent), '-B', str(build), '-DCMAKE_BUILD_TYPE=Release',
                   f'-DForgeDeps_PYTHON_EXECUTABLE={sys.executable}']
        previous = None
        for folder in ('host one', 'host two'):
            env['PKG_CONFIG_PATH'] = str(self.root / folder)
            result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            outer = read_environment(build / 'outer.json')
            self.assertEqual(outer, read_environment(build / 'inner.json'))
            self.assertNotEqual(previous, outer)
            previous = outer
            self.assertEqual((build / 'paths.txt').read_text().split(os.pathsep),
                             [str(outer.prefixes[0] / 'lib/pkgconfig'), env['PKG_CONFIG_PATH']])

    def test_use_environment_puts_recipe_pkgconfig_before_ambient_toolchain(self):
        # pkg-config searches $ENV{PKG_CONFIG_PATH} before the directories
        # derived from CMAKE_PREFIX_PATH, so a host toolchain entry there
        # would otherwise outrank the selected recipe graph and a stock
        # .pc file would win (Mira linked the toolchain nghttp2 1.68.1
        # instead of the recipe 1.70.0-mira.1 exactly this way).
        config = ProjectConfig(name='pkgconfig-consumer', recipes=(self.recipe,))
        selected = build_environment(self.lock, config=config, **self.kwargs)
        prefix = selected.prefixes[0]
        pkgconfig = prefix / 'lib' / 'pkgconfig'
        self.assertTrue((pkgconfig / 'fixture.pc').is_file())
        toolchain = self.root / 'host toolchain'
        toolchain_pkgconfig = toolchain / 'lib' / 'pkgconfig'
        toolchain_pkgconfig.mkdir(parents=True)
        (toolchain_pkgconfig / 'fixture.pc').write_text(
            'prefix=${pcfiledir}/../..\nName: fixture\nVersion: 9.9\n')
        receipt = self.root / 'pkgconfig.json'
        write_environment(receipt, selected)
        consumer = self.root / 'pkgconfig-consumer'
        consumer.mkdir()
        module = Path(__file__).resolve().parents[1] / 'forgedeps/cmake/ForgeDeps.cmake'
        (consumer / 'CMakeLists.txt').write_text(f'''cmake_minimum_required(VERSION 3.21)
project(PkgconfigOrder C)
include("{module.as_posix()}")
forgedeps_use_environment(FILE "{receipt.as_posix()}")
file(WRITE "${{CMAKE_CURRENT_BINARY_DIR}}/pkgconfig-path.txt" "$ENV{{PKG_CONFIG_PATH}}")
''')
        environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]),
                           FORGEDEPS_PYTHON_EXECUTABLE=sys.executable,
                           PKG_CONFIG_PATH=str(toolchain_pkgconfig))
        with selected.lease():
            result = subprocess.run(['cmake', '-S', str(consumer), '-B', str(consumer / 'build'),
                                     '-DPython3_EXECUTABLE=missing-python'],
                                    env=environment, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        entries = (consumer / 'build' / 'pkgconfig-path.txt').read_text().split(os.pathsep)
        self.assertEqual(entries[0], str(pkgconfig))
        self.assertIn(str(toolchain_pkgconfig), entries[1:])


if __name__ == '__main__':
    unittest.main()
