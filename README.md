<h1 align="center"><img src="images/readme-hero.svg" width="100%" alt="ForgeDeps · Build once. Reuse verified artifacts."></h1>

<p align="center"><strong>Build dependencies in a shared workspace. Reuse a verified installation when all build inputs match.</strong><br>当源码、配方、工具链和选项一致时，多个工程可以共用同一份已验证的依赖产物。</p>

[Install](#guide-install)　·　[Project policy](#guide-project-policy)　·　[Packages](#guide-packages)　·　[Reuse rules](#guide-reuse-rules)　·　[Verify](#guide-verify)

The core contains generic source adapters, a CMake runner, a recipe protocol,
artifact verification and process locks. It contains **no third-party sources
or library-specific build recipes**. A project can supply its own recipes or
opt into a separate package such as [ForgeRecipes](https://github.com/dqsjqian/ForgeRecipes).
There is no dependency from the core package to that catalog.

<a id="guide-install"></a>

## Install and choose a workspace

Start with Python 3.14+, CMake 3.21+ and a C/C++ compiler. From this checkout,
install the working tree into a virtual environment and run the C++ example:

```sh
python3.14 -m venv .venv
. .venv/bin/activate
python -m pip install .
export FORGEDEPS_HOME="$PWD/build/forge-home"
mkdir -p "$FORGEDEPS_HOME"
python -m forgedeps home
cmake -S examples/hello-json -B build/hello-json -DPython3_EXECUTABLE="$(python -c 'import sys; print(sys.executable)')"
cmake --build build/hello-json --config Release
ctest --test-dir build/hello-json -C Release --output-on-failure
```

The first configure downloads the locked JSON archive into the example's
build directory. Reconfigure with `-DEXAMPLE_OFFLINE=ON` to reuse it. For a
shared installation, run `python -m forgedeps init <workspace>` once without
`FORGEDEPS_HOME`. Check the selected workspace with `python -m forgedeps home`.

### Bootstrapping a project from a fresh clone

`forgedeps/bootstrap.py` uses only the standard library, so a project can vendor
it next to its build script and call `ensure("requirements-build.txt")` before
importing ForgeDeps. On the first run it:

1. resolves the workspace (`FORGEDEPS_HOME`, then the registered workspace,
   then `~/.forgedeps`, which it registers);
2. creates `<workspace>/tools/python<X.Y>-<hash of the pins>/`, a virtual
   environment shared by every project with the same pins, and installs the
   pinned packages there without touching the user's interpreter;
3. installs CMake and Ninja into that environment only when they are not on
   `PATH`;
4. re-runs the original command with that environment.

A missing compiler is reported with the platform's install command instead of
being installed. `FORGEDEPS_BOOTSTRAP=0` turns the whole step off. With the
bootstrap from this checkout, `--offline` rejects missing tools or pins instead
of running pip. Update any vendored bootstrap file to get this behavior.

For a fully prepared build, `FORGEDEPS_OFFLINE=1` also applies to nested
ForgeDeps CLI calls. Shared recipes inherit the selected workspace and the
running Python interpreter; there is no need to export `PYTHONPATH` for an
installed wheel. This policy covers ForgeDeps, not arbitrary network access
by third-party build scripts.

When running from a ForgeDeps source checkout, its repository root is the default
workspace. An installed wheel has no repository root: use `init` once or set
`FORGEDEPS_HOME`. Resolution order is an explicit API/CLI path, `FORGEDEPS_HOME`,
the registered workspace, then a verified tool source checkout. The consumer's
working directory and Python's site-packages are never implicit workspaces.

```text
ForgeDeps/
├── forgedeps/                      # generic implementation
├── tests/
├── examples/
├── docs/
├── downloads/<library>/            # verified downloads and Git mirrors
├── sources/<library>/              # current editable source workspace
├── build/<library>/<target>/       # one current installed artifact
│   ├── include/
│   ├── lib/
│   ├── bin/
│   ├── share/licenses/
│   ├── manifest.json
│   └── build.log
├── state/
│   ├── sources/
│   ├── locks/
│   └── transactions/
└── tmp/                            # disposable toolchain probes
```

Examples of target labels are `macos-arm64-appleclang-release` and
`windows-x64-msvc-release`. The manifest records precise compiler versions and
ABI details; directory names do not contain build fingerprints. Each library
and target label has **one current installation**, not a growing version tree.
A verified header-only recipe can use the `headers` slot.

<a id="guide-project-policy"></a>

## Inject a project policy

A configuration module exports `CONFIG` or `make_config()`:

```python
from forgedeps import Dependency, ProjectConfig

CONFIG = ProjectConfig(name="my-project", recipes=(
    Dependency(name="example", version="", url="", sha256="", root="",
               kind="cmake", license="MIT", license_files=("LICENSE",),
               artifacts=("include/example.h", "lib/libexample.a")),
))
```

The project's schema-2 `dependencies.json` supplies the resolved version,
immutable Git revision and archive SHA256 for `example`. The project name and
configuration-module location are not artifact identity inputs. Identical
recipes in two projects can therefore reuse one installation.

```sh
forgedeps resolve --file dependencies.json --project-config recipes.py
forgedeps environment --file dependencies.json --project-config recipes.py \
  --output build/dependencies.json --build-config Release
forgedeps run --environment build/dependencies.json -- python scripts/build.py
```

`run` passes the child a temporary snapshot of the leased dependency graph.
Changing the original receipt cannot extend a running build's dependency set.
A nested `run` can select a subset, never an unrelated installation.

`environment` returns a list of prefixes and generation references. Consumers
use those prefixes with `find_package`, `find_library` or their build system's
normal imported-library support. They do not recompile the dependency or need
to copy its installed files into a second project-local dependency build.

Pass the same compiler, toolchain and `--cmake-option=-DNAME=VALUE` arguments
when checking a current environment:

```sh
forgedeps environment --check --file dependencies.json --project-config recipes.py \
  --output build/dependencies.json --build-config Release
```

This checks the lock, current source contents, recipe implementation, actual
toolchain and artifact files. It never fetches or replaces dependencies.
`verify-environment --environment FILE` checks the recorded artifact graph;
it does not reevaluate a project's current source selection.

The installed CMake module (`forgedeps cmake-dir`) exposes
`forgedeps_environment` and `forgedeps_use_environment`. The latter prepends
verified prefixes to `CMAKE_PREFIX_PATH` and tracks every manifest as a
configure dependency. Build drivers must hold an environment lease across
configure, build, tests and packaging. In Python:

```python
from pathlib import Path
from forgedeps import build_environment

selected = build_environment(Path("dependencies.json"), config=CONFIG)
with selected.lease():
    # Configure, build, test and package using selected.prefixes.
    pass
```

<a id="guide-packages"></a>

## Use published packages

A library's release can carry artifacts built for each target. Add
`"packages": "packages.json"` to its dependency entry and resolve again. Matching
artifacts are then downloaded and verified instead of compiled; a different compiler,
option or version still builds the locked source, and CMake says why.
See [published packages](docs/PACKAGES.md) for matching rules, policies and publishing.

<a id="guide-reuse-rules"></a>

## Reuse and replacement rules

The tool probes the real CMake compiler and compiles target objects without
executing them. It records compiler binary/version, target architecture and
platform, SDK/toolchain inputs, effective flags and runtime ABI. Device and
simulator builds are distinct. Recipe code, declared helper/patch/template
files, actual source contents and transitive artifact identities also enter
the receipt. Changing a compiler or option cannot silently reuse an old binary.

Readers share a process-owned lease. A writer locks the dependency graph before
replacing a slot, so it waits for active consumers. Installation uses the final
canonical prefix because package metadata can embed it. A failed build restores
the previous verified installation; a journal allows recovery after an abruptly
terminated writer. Changed installed files receive fresh timestamps so ordinary
incremental builds also rebuild after an upstream header with an old mtime changes.

Matching installations are verified and reused under shared locks. A nested
recipe process with an inherited environment receipt may only consume the
declared generations; changed inputs, missing dependencies and `--force` fail
immediately. Prepare those dependencies before entering the parent build session.
A first nested CMake configure can generate its own receipt from that selection.

After a terminated build, stop the entire old process tree and rerun the original
top-level build. The next writer recovers an `installing` journal under the slot's
exclusive lock, restoring any verified previous installation and preserving failed
output for diagnosis. Keep the transaction directory, its `previous` backup and
lock files intact; deleting them can discard recovery data or split active locks.

A source selection change replaces only an unchanged managed source workspace.
Local edits and unknown directories are preserved. An incompatible lock change
fails explicitly instead of relabelling the old source as the new version.
Use `--source NAME=PATH` to intentionally inject an editable checkout; its
contents are still hashed and snapshots are built outside the user's tree.

Two projects requiring different versions or options in the same readable slot
cannot use that slot simultaneously. Each gets its exact requested build after
current readers finish. There is no version-constraint solver, and packages come
only from indices pinned in a lock, not from a registry. A local installation is
tied to its canonical location; only a published package is relocatable.

A distributed application must package its needed runtime libraries and notices.
A running installed application must not depend on a mutable shared build slot
remaining at yesterday's generation after its build lease ends.

## Custom builders and compatibility

`BuildRequest` / `BuildContext` provide the lower-level injection protocol for
non-CMake builders. See [the recipe protocol](docs/RECIPE-PROTOCOL.md).
Library-specific providers, Configure mappings, source patches and compatibility
aliases belong to external recipe packages. The core's default resolver supports
GitHub; other providers are injected through `ProjectConfig.providers`.

The older `install` / `verify` APIs and CLI commands remain available for an
explicit project-local combined prefix. They do not provide cross-project binary
reuse. Custom kinds now require `ProjectConfig.builders`; the previous built-in
OpenSSL builder and SQLite/QuickJS providers moved to ForgeRecipes. Migrate to
`environment` for the shared store. Source-only `fetch-archive`, `fetch-file`
and `fetch-git` remain available as generic primitives.

Versions only change through explicit resolution/update. Explicit downstream
and prerelease tags are supported; automatic `latest` chooses stable upstream
releases. See [dependency maintenance](docs/DEPENDENCY-MAINTENANCE.md) for the
focused-fork policy and release verification.

<a id="guide-verify"></a>

## Verification

```sh
python -m unittest discover -s tests -t tests -p 'test_*.py'
```

CI runs on Linux, macOS and Windows with Python 3.14. Tests compile and
run independent consumers, exercise source/options changes and preserved mtimes,
and use separate processes for concurrent builds, readers and killed writers.
