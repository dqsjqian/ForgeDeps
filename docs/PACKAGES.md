# Published packages

A package is an installed artifact that a release workflow built once, so that each
consumer does not have to. It never replaces the recipe. When anything about a package
does not match, ForgeDeps builds the locked source exactly as it does without packages.

## Use packages

Name the index asset in the dependency declaration and resolve it once:

```json
"mira": {
  "provider": "github", "repo": "dqsjqian/Mira", "tag_prefix": "v",
  "artifact": "release-asset", "asset": "Mira-{version}.tar.gz",
  "packages": "packages.json"
}
```

```sh
forgedeps resolve --file dependencies.json --update --only mira
```

The lock now records the index URL and its SHA256. The index records the SHA256 of every
archive, so one reviewed lock change pins all targets. An index may also contain the
dependencies it was built with: Mira's index supplies OpenSSL to any project that locks
the same OpenSSL release.

`environment` (and `forgedeps_environment` in CMake) reports each decision:

```text
-- ForgeDeps: openssl 4.1.1: package (openssl 4.1.1 from mira-1.7.0-macos-arm64-appleclang21.tar.gz)
-- ForgeDeps: aria 3.5.1: source (ARIA_SDK_QT_VERSION 6.11.0 does not reach the package's 6.12.1)
```

| Policy | Behaviour |
| --- | --- |
| `auto` (default) | Use a matching package; build the source otherwise |
| `require` | Fail when a published library has no matching package |
| `off` | Always build the source |

Set it with `--packages`, `-DFORGEDEPS_PACKAGES=` in CMake, or `FORGEDEPS_PACKAGES` in the
environment. An unreachable download falls back to the source under `auto`. A checksum
mismatch always stops the build. `--offline` uses packages already in the workspace.

## What has to match

- **Source**: the locked archive hash, or the full Git revision. Locally edited sources
  and source overrides are always built. A clean checkout of the locked revision counts
  as the locked source.
- **Recipe**: the revision declared by the recipe package, and every option.
- **Features**: a package may contain more components than requested, never fewer.
  Projects with different subsets share one installation. Request components by name in
  `find_package`; a call without components loads everything the package contains.
- **Dependencies**: the versions the package was compiled against.
- **Target**: platform, architecture, configuration, C runtime, ABI-relevant flags,
  visibility and LTO. The deployment target, Android API level and glibc must be at least
  the package's.
- **C++ libraries** also need the same compiler family and major version, language
  standard and standard library. MSVC's C++23 mode is still a preview without a stable
  ABI, so its packages are bound to one `_MSC_VER`.
- **C libraries** have one ABI per platform. They accept any compiler there, and any MSVC
  toolset at least as new as the package's.

Only Release packages are published. Other configurations build from source.

## Publish packages

A recipe opts in by describing what its options mean:

```python
from forgedeps.packages import Portable

Dependency(name="example", ...,
           portable=Portable("1", features=("EXAMPLE_ENABLE_TLS",)))
```

Change the revision whenever a build script, patch or hook changes the result. Build each
target, then combine the fragments:

```sh
forgedeps environment --file dependencies.json --project-config recipes.py \
  --output build/environment.json --cmake-option=-DCMAKE_OSX_DEPLOYMENT_TARGET=13.0
forgedeps pack --environment build/environment.json --output dist \
  --name example --package-version 1.2.3
forgedeps pack-index --output dist/packages.json dist/*.json
```

Attach the archives and `packages.json` to the release that the sources come from. Every
archive holds one directory per library. Each directory is an ordinary relocatable prefix
with its license files, so a project without ForgeDeps can add it to `CMAKE_PREFIX_PATH`.

`pack` needs the unmodified locked source and an explicit deployment target on Apple
platforms. It refuses files which contain the workspace path. MSVC records object paths in
every library; publish those from a build machine and pass `--allow-embedded-paths`.
