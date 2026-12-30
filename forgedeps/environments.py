"""Connect injected recipes and locked sources to the shared artifact protocol."""
from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess

from .artifacts import BuildRequest, Environment, Artifact
from . import deps_build as deps
from . import deps_sources as sources
from ._console import safe_print as print
from .home import prepare_home, resolve_home
from .leases import artifact_graph
from .packages import (Catalog, Package, PackageUnavailable, contract_mismatch, describe_target,
                       package_policy, portable_contract, target_mismatch)
from .process_environment import merge_environments
from .store import build_package, install_package, read_manifest, verify_artifact
from .toolchains import probe_toolchain
from .workspace_sources import locally_edited, prepare_source, pristine_content, verify_source


def _ordered(recipes, only):
    by_name = {recipe.name: recipe for recipe in recipes}
    if len(by_name) != len(recipes):
        raise ValueError('Dependency recipe names must be unique')
    selected = deps.dependency_selection(only, recipes)
    result, active, done = [], set(), set()
    def visit(name):
        if name in active:
            raise ValueError(f'Cyclic dependency recipes: {name}')
        if name in done:
            return
        active.add(name)
        for requirement in by_name[name].requires:
            visit(requirement)
        active.remove(name)
        done.add(name)
        result.append(by_name[name])
    for recipe in recipes:
        if recipe.name in selected:
            visit(recipe.name)
    return result




def recipe_flag_values(options):
    """Flag variables a recipe set through -D options, by name."""
    values = {}
    for option in options:
        if not option.startswith('-D'):
            continue
        name, _, value = option[2:].partition('=')
        name = name.split(':', 1)[0]
        if '_FLAGS' in name and value != '':
            values[name] = value
    return values


def merge_flag_value(recipe_value, replay_value):
    """Keep recipe defines and append the probed flags behind them."""
    recipe_value = (recipe_value or '').strip()
    replay_value = (replay_value or '').strip()
    if not recipe_value:
        return replay_value
    if not replay_value or replay_value in recipe_value:
        return recipe_value
    return recipe_value + ' ' + replay_value

def _setting_tokens(name, value):
    """Compare flag variables by token, every other setting exactly."""
    text = str(value)
    return tuple(text.split()) if '_FLAGS' in name else text


def _canonical_options(options, target):
    """Execute and identify the same effective settings at Python/CMake entries.

    The bridge spells out defaults which a Python caller can omit. Keep every
    unprobed recipe option, and replace only settings whose final values are
    recorded by the probe. Flag cache inputs, rather than toolchain-expanded
    normal values, must be replayed to avoid applying platform flags twice.
    """
    settings = target['cmake']
    names = set(_REPLAY_SETTINGS)
    names.update(name for name in settings if name.startswith('CMAKE_') and '_FLAGS' in name)
    if settings.get('CMAKE_CROSSCOMPILING') == 'TRUE':
        names.update(('CMAKE_SYSTEM_NAME', 'CMAKE_SYSTEM_VERSION', 'CMAKE_SYSTEM_PROCESSOR'))
    result = [option for option in options
              if not (option.startswith('-D') and
                      option[2:].split('=', 1)[0].split(':', 1)[0] in names)]
    for name in sorted(names):
        value = settings.get(name, '')
        is_flags = '_FLAGS' in name
        if is_flags:
            value = target.get('cmake_cache', {}).get(name, value)
        if value or is_flags:
            result.append(f'-D{name}={value}')
    return result


# Settings replayed both into a recipe build and its nested environment. Keep
# this list shared so normal-variable defaults cannot create a second identity.
_REPLAY_SETTINGS = {
    'BUILD_SHARED_LIBS', 'CMAKE_POSITION_INDEPENDENT_CODE',
    'CMAKE_C_VISIBILITY_PRESET', 'CMAKE_CXX_VISIBILITY_PRESET', 'CMAKE_VISIBILITY_INLINES_HIDDEN',
    'CMAKE_INTERPROCEDURAL_OPTIMIZATION', 'CMAKE_MSVC_RUNTIME_LIBRARY',
    'CMAKE_MSVC_DEBUG_INFORMATION_FORMAT', 'CMAKE_SYSROOT', 'CMAKE_SYSROOT_COMPILE',
    'CMAKE_SYSROOT_LINK', 'CMAKE_OSX_SYSROOT', 'CMAKE_OSX_ARCHITECTURES',
    'CMAKE_OSX_DEPLOYMENT_TARGET', 'CMAKE_ANDROID_NDK', 'CMAKE_ANDROID_ARCH_ABI',
    'CMAKE_ANDROID_API', 'CMAKE_ANDROID_STL_TYPE', 'CMAKE_ANDROID_NDK_TOOLCHAIN_VERSION',
    'CMAKE_MAKE_PROGRAM', 'CMAKE_AR', 'CMAKE_RANLIB', 'CMAKE_LINKER',
    'CMAKE_RC_COMPILER', 'CMAKE_GENERATOR_INSTANCE', 'CMAKE_TOOLCHAIN_FILE',
    'CMAKE_VS_PLATFORM_TOOLSET', 'CMAKE_VS_WINDOWS_TARGET_PLATFORM_VERSION',
}
for _language in ('C', 'CXX'):
    _REPLAY_SETTINGS.update('CMAKE_' + _language + '_' + suffix for suffix in (
        'COMPILER_TARGET', 'COMPILER_EXTERNAL_TOOLCHAIN', 'COMPILER_LAUNCHER',
        'STANDARD', 'STANDARD_REQUIRED', 'EXTENSIONS'))


def _source_path_map(ctx):
    """Name source files after their library instead of this random directory.

    Assertions and debug data record __FILE__. Left alone, installed files would
    differ on every build and publish where they were built. Directory options are
    used because nested dependency selections compare the CMAKE_*_FLAGS variables.
    """
    compilers = [ctx.target[key] for key in ('c', 'cxx') if ctx.target.get(key)]
    if not compilers or any(item['id'] not in ('GNU', 'Clang', 'AppleClang') or item.get('frontend') == 'MSVC'
                            for item in compilers):
        return []
    name = ctx.prefix.parent.name
    script = ctx.build_dir / 'forgedeps-source-paths.cmake'
    script.write_text('include_guard(GLOBAL)\nadd_compile_options("$<$<COMPILE_LANGUAGE:C,CXX,OBJC,OBJCXX>:'
                      f'-ffile-prefix-map={ctx.source_snapshot.as_posix()}={name}>")\n', encoding='utf-8')
    return [f'-DCMAKE_PROJECT_INCLUDE={script}']


def _cmake_build(ctx):
    target = ctx.target
    options = list(ctx.options['cmake_options'])
    settings = target.get('cmake', {})
    cmake = target.get('tools', {}).get('cmake', {}).get('path', 'cmake')
    command = [cmake, '-S', str(ctx.source_snapshot), '-B', str(ctx.build_dir), *_source_path_map(ctx)]
    # Installation location and dependency search are protocol-controlled.
    # A recipe can add libraries through requires, never another mutable SDK.
    for option in options:
        name = option.removeprefix('-D').split('=', 1)[0].split(':', 1)[0]
        if name in ('CMAKE_INSTALL_PREFIX', 'CMAKE_PREFIX_PATH'):
            raise ValueError(f'{name} is managed by ForgeDeps; inject dependency recipes instead')
    # Artifact names are part of a recipe's contract and must not depend on
    # the configuration: projects such as zlib (libzsd.a) and curl
    # (libcurl-d.a) add a Debug postfix unless it is cleared explicitly.
    command += ['-DCMAKE_POSITION_INDEPENDENT_CODE=ON', '-DBUILD_SHARED_LIBS=OFF',
                '-DCMAKE_FIND_USE_PACKAGE_REGISTRY=OFF',
                '-DCMAKE_FIND_USE_SYSTEM_PACKAGE_REGISTRY=OFF',
                '-DCMAKE_DEBUG_POSTFIX=',
                *options]
    if 'MSVC' in {settings.get(f'CMAKE_{language}_{kind}_ID')
                  for language in ('C', 'CXX') for kind in ('COMPILER', 'SIMULATE')}:
        # The probed flags leave the runtime to CMAKE_MSVC_RUNTIME_LIBRARY. Projects
        # written for CMake 3.14 or older ignore it and would silently use /MT.
        command.append('-DCMAKE_POLICY_DEFAULT_CMP0091=NEW')
    # Pin the configuration that was actually probed. In particular, normal
    # variables set by toolchain files and environment-initialized flags are
    # not necessarily cache entries that a later project can reconstruct.
    replay = set(_REPLAY_SETTINGS)
    if settings.get('CMAKE_CROSSCOMPILING') == 'TRUE':
        replay.update(('CMAKE_SYSTEM_NAME', 'CMAKE_SYSTEM_VERSION', 'CMAKE_SYSTEM_PROCESSOR'))
    added_flags = recipe_flag_values(options)
    for key, value in sorted(settings.items()):
        is_flags = key.startswith('CMAKE_') and '_FLAGS' in key
        # Empty flags must also be pinned, rather than reinitialized from a
        # different environment. Empty optional CMake properties mean unset.
        if is_flags or (key in replay and value):
            if is_flags:
                # NDK and other toolchains prepend platform flags to these
                # cache inputs. Replaying the final normal value doubles them.
                value = target.get('cmake_cache', {}).get(key, value)
                # A recipe that puts its own defines in a flag variable (curl
                # needs NGTCP2_STATICLIB for static QUIC backends) must keep
                # them: emitting the probed value alone overwrote them, and the
                # consumer then linked dllimport stubs against a static library.
                if key in added_flags:
                    value = merge_flag_value(added_flags[key], value)
            command.append(f'-D{key}:STRING={value}')
    generator = settings.get('CMAKE_GENERATOR')
    if generator:
        command += ['-G', generator]
    for key, argument in (('CMAKE_GENERATOR_PLATFORM', '-A'), ('CMAKE_GENERATOR_TOOLSET', '-T')):
        if settings.get(key):
            command += [argument, settings[key]]
    for language, key in (('C', 'c'), ('CXX', 'cxx')):
        compiler = target.get(key)
        if compiler:
            command.append(f'-DCMAKE_{language}_COMPILER:FILEPATH=' + compiler['path'])
            quote = subprocess.list2cmdline if os.name == 'nt' else shlex.join
            command.append(f'-DCMAKE_{language}_COMPILER_ARG1:STRING=' + quote(compiler.get('arguments', [])))
    # A header-only recipe carries the synthetic "Headers" identity. Real CMake
    # configurations are required for the build itself: multi-config generators
    # (Visual Studio, Xcode) know only their own names, and MSBuild rejects the
    # synthetic one in a try-compile with MSB8013.
    configuration = 'Release' if ctx.configuration == 'Headers' else ctx.configuration
    command += [f'-DCMAKE_BUILD_TYPE={configuration}',
                f'-DCMAKE_TRY_COMPILE_CONFIGURATION={configuration}',
                '-DCMAKE_PREFIX_PATH=' + ';'.join(str(path) for path in ctx.dependency_prefixes),
                f'-DCMAKE_INSTALL_PREFIX={ctx.prefix}']
    if settings.get('CMAKE_CROSSCOMPILING') == 'TRUE' and ctx.dependency_prefixes:
        # Cross builds move every search path below their root paths, except
        # paths already inside one. Without this no dependency can be found.
        command.append('-DCMAKE_FIND_ROOT_PATH=' + ';'.join(str(path) for path in ctx.dependency_prefixes))
    ctx.run(command)
    ctx.run([cmake, '--build', ctx.build_dir, '--parallel', str(ctx.jobs), '--config', configuration])
    ctx.run([cmake, '--install', ctx.build_dir, '--config', configuration])


def build_cmake(ctx):
    """Run the generic CMake adapter from an externally injected builder."""
    return _cmake_build(ctx)


def _builder_for(dependency, config):
    record = asdict(dependency)
    post_build = record.pop('post_build')
    post_install = record.pop('post_install')
    record.pop('builder_inputs')
    record.pop('portable')  # Describes the result to others; not a build input.
    builder = config.builders.get(dependency.kind)
    if builder is None and dependency.kind not in ('cmake', 'generated', 'git'):
        raise ValueError(f'No external builder registered for recipe kind: {dependency.kind}')
    assets = {}
    for name in (dependency.patch, *dependency.extra_files):
        if name:
            if config.patches_dir is None:
                raise ValueError(f'Missing external recipe assets directory: {name}')
            assets[name] = (Path(config.patches_dir) / name).read_bytes().hex()

    def build(ctx):
        # Capture content and callbacks, never config objects, consumer paths or
        # package installation paths. Two consumers obtain the same identity.
        dep = deps.Dependency(**record)
        if dep.patch:
            patch = ctx.build_dir / 'recipe.patch'
            patch.write_bytes(bytes.fromhex(assets[dep.patch]))
            deps.apply_patch(ctx.source_snapshot, patch)
        for name in dep.extra_files:
            (ctx.source_snapshot / name).write_bytes(bytes.fromhex(assets[name]))
        if dep.cmake_lists:
            (ctx.source_snapshot / 'CMakeLists.txt').write_text(dep.cmake_lists, encoding='utf-8')
        if builder is not None:
            builder(ctx)
        else:
            _cmake_build(ctx)
        licenses = ctx.prefix / 'share/licenses' / dep.name
        licenses.mkdir(parents=True, exist_ok=True)
        for relative in (*dep.license_files, 'NOTICE', 'NOTICE.txt'):
            origin = ctx.source_snapshot / relative
            if not origin.is_file():
                if relative in dep.license_files:
                    raise ValueError(f'Required license missing: {dep.name}/{relative}')
                continue
            shutil.copyfile(origin, licenses / origin.name)
        if post_install is not None:
            post_install(ctx.prefix, ctx.source_snapshot, dep)
        if post_build is not None:
            post_build(ctx.prefix, ctx.source_snapshot, dep)
        missing = [path for path in dep.artifacts if not deps.artifact_present(ctx.prefix, path)]
        if missing:
            raise ValueError(f'{dep.name} missing expected artifacts: {missing}')
    return build


def _check_settings(target, expected):
    for name, value in (expected or {}).items():
        actual = str(target.get('cmake', {}).get(name, ''))
        # Flag strings are whitespace-separated tokens. CMake keeps a
        # trailing space on some MSVC defaults (``/Zi /Ob0 /Od ``) in a
        # configured project but not in the probe, which is the same ABI.
        if _setting_tokens(name, actual) != _setting_tokens(name, value):
            raise ValueError(f'Consumer {name} differs from the dependency toolchain probe '
                             f'(consumer {value!r}, probe {actual!r}); express additional ABI '
                             'settings through CMake cache options or an explicit toolchain '
                             'input, then rebuild the environment')


class _Published:
    """Satisfy dependencies from pinned packages, or explain why one is built."""

    def __init__(self, catalog, *, home, parent, expected, force, report):
        self.catalog, self.home, self.nested = catalog, home, parent is not None
        self.leased = artifact_graph(parent.artifacts) if self.nested and catalog.policy != 'off' else {}
        self.expected, self.force, self.report = expected, force, report

    def _note(self, dependency, origin, detail):
        self.report[dependency.name] = {'origin': origin, 'version': dependency.version, 'detail': detail}

    @staticmethod
    def _manifest(prefix):
        return read_manifest(prefix) if (prefix / 'manifest.json').is_file() else None

    @staticmethod
    def _shared(manifest, contract, target):
        """A slot another project built from the same contract is as good as a package."""
        portable = (manifest or {}).get('portable')
        return bool(portable) and not contract_mismatch(portable['contract'], contract) and (
            portable['target'] is None or
            not target_mismatch(portable['target'], target, contract['language']))

    def artifact(self, dependency, contract, probe):
        """Return the accepted artifact, or None when the recipe has to run."""
        if contract is None:
            if self.catalog.indices:
                self._note(dependency, 'source', '')
            return None
        # A nested build consumes what its parent leased. The parent's lock, not
        # the nested project's own, decided to trust the package behind it.
        if not self.catalog.indices and not self.leased:
            return None
        target = None if dependency.header_only else describe_target(probe())
        label = 'headers' if dependency.header_only else probe()['label']
        prefix = Path(self.home) / 'build' / dependency.name / label
        if self.expected is not None or prefix in self.leased:
            return self._existing(dependency, contract, target, prefix)
        if self.force or self.nested or not self.catalog.indices:
            return None
        package, reason = self.catalog.select(contract, target)
        if package is not None and locally_edited(dependency, home=self.home):
            package, reason = None, 'the shared source workspace has local edits'
        if package is not None:
            try:
                manifest = self._manifest(prefix)
                if self._shared(manifest, contract, target):
                    result = verify_artifact(prefix)
                    self._note(dependency, 'source', 'reused from this workspace')
                    return result
            except ValueError:
                pass  # Its own dependencies moved on; the package has none to track.
            try:
                result = install_package(package, label=label, artifacts=dependency.artifacts,
                                         home=self.home, offline=self.catalog.offline)
                self._note(dependency, 'package', package.label)
                return result
            except PackageUnavailable as error:
                reason = str(error)
        published = any(item.name == dependency.name for item in self.catalog.entries)
        if self.catalog.policy == 'require' and (published or self.catalog.problems):
            raise ValueError(f'No usable package for {dependency.name}: {reason}')
        self._note(dependency, 'source', reason)
        return None

    def _existing(self, dependency, contract, target, prefix):
        artifact = self.leased.get(prefix)
        if artifact is None and self.expected is not None:
            artifact = self.expected.get(dependency.name)
        if artifact is None or artifact.prefix != prefix:
            return None
        manifest = self._manifest(prefix)
        package = Package.from_manifest(manifest)
        if package is None:
            # Accept a source build on the terms under which this lock, or the
            # parent holding the lease, selected it. Anything else has to match
            # the exact inputs, which also names what changed.
            selected = prefix in self.leased or self.catalog.select(contract, target)[0]
            if (selected and self._shared(manifest, contract, target)
                    and not locally_edited(dependency, home=self.home)):
                return verify_artifact(artifact)
            return None
        if prefix not in self.leased and not self.catalog.pins(package):
            raise ValueError(f'Artifact inputs changed; rebuild the environment: {prefix}\n'
                             f'  {package.label} is not pinned by this lock')
        reason = package.mismatch(contract, target)
        if reason:
            raise ValueError(f'Artifact inputs changed; rebuild the environment: {prefix}\n  {reason}')
        self._note(dependency, 'package', package.label)
        return verify_artifact(artifact)


def build_environment(file: Path, *, config: deps.ProjectConfig, home=None,
                      profile='tests', tls_backend='auto', only='', offline=False,
                      c=None, cxx=None, toolchain=None, configuration='Release',
                      cmake_options=(), environment=None, source_overrides=None,
                      jobs=None, force=False, expected_settings=None, packages=None,
                      report=None, _verify=None) -> Environment:
    """Build a locked, injected dependency graph into one shared workspace.

    No lock update or discovery is implicit. Run resolve to change a selection.
    Source overrides are explicit editable inputs and still get content hashed.
    Artifacts published by a dependency are used when the lock pins their index
    and they match; packages ('auto', 'off', 'require') selects that policy and
    report receives, per dependency, where its artifact came from and why.
    """
    root = prepare_home(home) if _verify is None else resolve_home(home)
    selected = config.effective_configure()(config.recipes, profile, tls_backend)
    recipes = _ordered(list(selected), only)
    resolution = deps.read_resolved(Path(file), [dep.name for dep in recipes])
    recipes = deps.locked_recipes(resolution, recipes, config)
    expected = {} if _verify is None else {artifact.name: artifact for artifact in _verify.artifacts}
    if _verify is not None and (len(expected) != len(_verify.artifacts)
                               or set(expected) != {dep.name for dep in recipes}):
        raise ValueError('Dependency environment selection differs from the requested recipe graph')
    overrides = dict(source_overrides or {})
    if set(overrides) - {dep.name for dep in recipes}:
        raise ValueError('Source overrides must name a selected dependency')
    from .build_kit.session import parent_environment
    parent = parent_environment(merge_environments(os.environ, environment or {}))
    published = _Published(
        Catalog.from_lock(Path(file), home=root, offline=offline or _verify is not None,
                          policy=package_policy(packages)),
        home=root, parent=parent, expected=expected if _verify is not None else None, force=force,
        report=report if report is not None else {})
    artifacts, targets, contracts = {}, {}, {}
    by_name = {dep.name: dep for dep in recipes}
    packaged = set()

    def requirements(dep):
        # A package keeps no references to local generations. Name what a
        # builder would otherwise have reached through that dependency.
        names = list(dep.requires)
        for name in names:
            if name in packaged:
                names.extend(item for item in by_name[name].requires if item not in names)
        return tuple(artifacts[name] for name in names)

    def probe(options):
        if options not in targets:
            targets[options] = probe_toolchain(
                configuration=configuration, c=c, cxx=cxx, toolchain=toolchain,
                cmake_options=options, environment=environment, home=root)
            _check_settings(targets[options], expected_settings)
        return targets[options]

    for dep in recipes:
        contract = portable_contract(dep, contracts)
        if dep.name in overrides and not sources.at_revision(
                Path(overrides[dep.name]).resolve(strict=True), dep.revision):
            contract = None  # Edited or unrelated source: nobody published this.
        contracts[dep.name] = contract
        accepted = published.artifact(dep, contract, lambda: probe(tuple(cmake_options)))
        if accepted is not None:
            artifacts[dep.name] = accepted
            if not accepted.requires:
                packaged.add(dep.name)
            continue
        expected_source = None
        if dep.name in overrides:
            source = Path(overrides[dep.name]).resolve(strict=True)
        elif _verify is not None:
            source = verify_source(dep, home=root)
        else:
            source, expected_source = prepare_source(dep, home=root, offline=offline, with_identity=True)
            if expected_source != pristine_content(dep, home=root):
                contracts[dep.name] = contract = None  # Built from the user's own edits.
        options = [] if dep.header_only else list(cmake_options)
        if dep.uses_libdir:
            options.append('-DCMAKE_INSTALL_LIBDIR=lib')
        options.extend(dep.options)
        # Recipe flags are real build inputs too. Probe the effective recipe
        # settings; never overwrite a recipe's ABI flags with a global probe.
        target = {}
        if not dep.header_only:
            target = probe(tuple(options))
            options = _canonical_options(options, target)
            target = {**target, 'cmake_options': options}
        build_env = merge_environments(target.get('environment', {}), environment or {})
        # Ambient tool locations are defaults only; an explicit value wins and
        # never joins a case-variant duplicate inherited from the process.
        ambient = {name: os.environ[name] for name in ('MSYS2_ROOT', 'PERL', 'MAKE')
                   if name in os.environ}
        build_env = merge_environments(ambient, build_env)
        inputs = {str(index) + '/' + Path(path).name: Path(path)
                  for index, path in enumerate(dep.builder_inputs)}
        request = BuildRequest(
            name=dep.name, source=source, builder=_builder_for(dep, config),
            recipe_input_files=inputs, target={} if dep.header_only else target,
            options={'cmake_options': options}, environment={} if dep.header_only else build_env,
            requires=requirements(dep),
            header_only=dep.header_only, configuration='Headers' if dep.header_only else configuration,
            jobs=jobs or min(os.cpu_count() or 1, 8), expected_source_content=expected_source,
            offline=offline,
            portable=None if contract is None else {
                'contract': contract, 'target': None if dep.header_only else describe_target(target)})
        if _verify is not None:
            from .store import verify_request
            artifacts[dep.name] = verify_request(request, expected[dep.name], home=root)
        else:
            artifacts[dep.name] = build_package(request, home=root, force=force)
    result = Environment(tuple(artifacts.values()))
    if _verify is None:
        with result.lease():
            pass
    for name, item in (published.report if _verify is None else {}).items():
        print(f"{name} {item['version']}: {item['origin']}{' (' + item['detail'] + ')' if item['detail'] else ''}")
    return result


def write_environment(path: Path, environment: Environment):
    deps.atomic_json(Path(path), {'schema': 1, **environment.to_dict()})


def read_environment(path: Path) -> Environment:
    record = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(record, dict) or record.get('schema') != 1:
        raise ValueError('Invalid dependency environment')
    return Environment(tuple(Artifact.from_dict(item) for item in record['refs']))


def verify_environment(file: Path, receipt: Path | Environment, **kwargs) -> Environment:
    """Verify current lock, recipes, source contents, toolchain and artifact bytes.

    This never builds, replaces or fetches a dependency. A real toolchain probe
    may create temporary files under the workspace's tmp directory.
    """
    expected = receipt if isinstance(receipt, Environment) else read_environment(receipt)
    with expected.lease():
        result = build_environment(file, _verify=expected, **kwargs)
        # Optional build-driver context also prevents an uncovered child
        # configure from trying to write while its parent holds reader leases.
        from .build_kit.session import assert_parent_covers_environment
        assert_parent_covers_environment(result)
        return result
