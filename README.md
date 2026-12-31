<h1 align="center"><img src="images/readme-hero.zh.svg" width="100%" alt="ForgeDeps · 构建一次，复用已验证的产物。"></h1>

<p align="center"><strong>在共享工作区里构建依赖：源码、配方、工具链和选项都一致时，多个工程共用同一份已验证的依赖产物。</strong></p>

[English](README.en.md)　·　[安装](#guide-install)　·　[项目策略](#guide-project-policy)　·　[产物包](#guide-packages)　·　[复用规则](#guide-reuse-rules)　·　[验证](#guide-verify)

核心包含通用的源码适配器、CMake 运行器、配方协议、产物校验与进程锁，**不包含任何第三方源码或特定库的构建配方**。项目可以提供自己的配方，也可以接入独立的配方包，例如 [ForgeRecipes](https://github.com/dqsjqian/ForgeRecipes)。核心包不依赖这个配方库。

<a id="guide-install"></a>

## 安装并选择工作区

需要 Python 3.14+、CMake 3.21+ 和 C/C++ 编译器。在当前检出目录中，把工作树安装进虚拟环境并运行 C++ 示例：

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

首次配置会把锁定的 JSON 归档下载到示例的构建目录。加 `-DEXAMPLE_OFFLINE=ON` 重新配置可复用已下载的文件。要使用共享安装，不带 `FORGEDEPS_HOME` 运行一次 `python -m forgedeps init <workspace>`。用 `python -m forgedeps home` 查看当前选中的工作区。

### 在新克隆的项目里自动引导

`forgedeps/bootstrap.py` 只依赖标准库，项目可以把它放在构建脚本旁边，在导入 ForgeDeps 之前调用 `ensure("requirements-build.txt")`。首次运行会：

1. 解析工作区（`FORGEDEPS_HOME`，其次已注册的工作区，再次 `~/.forgedeps`，并注册它）；
2. 创建 `<workspace>/tools/python<X.Y>-<锁定版本的哈希>/`，这是所有使用相同锁定的项目共享的虚拟环境，把锁定的包装进去，不触碰用户的解释器；
3. 仅当 CMake 和 Ninja 不在 `PATH` 中时，把它们装进该环境；
4. 用该环境重新执行原命令。

缺少编译器时会报错并给出对应平台的安装命令，而不是自动安装。`FORGEDEPS_BOOTSTRAP=0` 可关闭整个步骤。使用当前检出的引导脚本时，`--offline` 在缺少工具或锁定不符时直接拒绝，不运行 pip。升级随项目附带的 bootstrap 文件才能获得这些行为。

完全准备好的构建中，`FORGEDEPS_OFFLINE=1` 也会作用于嵌套的 ForgeDeps CLI 调用。共享配方会继承选中的工作区和正在运行的 Python 解释器；安装好的 wheel 无需导出 `PYTHONPATH`。该策略只覆盖 ForgeDeps，不限制第三方构建脚本自身的网络访问。

从 ForgeDeps 源码检出运行时，仓库根目录就是默认工作区。安装好的 wheel 没有仓库根目录：先运行一次 `init`，或设置 `FORGEDEPS_HOME`。解析顺序依次为显式的 API/CLI 路径、`FORGEDEPS_HOME`、已注册的工作区、已验证的工具源码检出。消费方的当前目录和 Python 的 site-packages 永远不会成为隐式工作区。

```text
ForgeDeps/
├── forgedeps/                      # 通用实现
├── tests/
├── examples/
├── docs/
├── downloads/<library>/            # 已验证的下载与 Git 镜像
├── sources/<library>/              # 当前可编辑的源码工作区
├── build/<library>/<target>/       # 每个库、每个目标的一份当前安装产物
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
└── tmp/                            # 可丢弃的工具链探测目录
```

目标标签的示例有 `macos-arm64-appleclang-release` 和 `windows-x64-msvc-release`。清单记录精确的编译器版本和 ABI 细节；目录名不含构建指纹。每个库和每个目标标签只有**一份当前安装**，不是不断增长的版本树。经过校验的 header-only 配方可以使用 `headers` 槽位。

<a id="guide-project-policy"></a>

## 注入项目策略

配置模块导出 `CONFIG` 或 `make_config()`：

```python
from forgedeps import Dependency, ProjectConfig

CONFIG = ProjectConfig(name="my-project", recipes=(
    Dependency(name="example", version="", url="", sha256="", root="",
               kind="cmake", license="MIT", license_files=("LICENSE",),
               artifacts=("include/example.h", "lib/libexample.a")),
))
```

项目的 schema-2 `dependencies.json` 提供 `example` 解析后的版本、不可变的 Git revision 和归档 SHA256。项目名和配置模块路径不参与产物标识，因此两个项目里的相同配方可以复用同一份安装。

```sh
forgedeps resolve --file dependencies.json --project-config recipes.py
forgedeps environment --file dependencies.json --project-config recipes.py \
  --output build/dependencies.json --build-config Release
forgedeps run --environment build/dependencies.json -- python scripts/build.py
```

`run` 会交给子进程一份租用依赖图的临时快照。修改原始回执无法扩大正在运行的构建的依赖集合。嵌套的 `run` 只能选择子集，不能选择无关的安装。

`environment` 返回前缀列表和 generation 引用。消费方用这些前缀配合 `find_package`、`find_library` 或构建系统自己的导入库支持即可，不必重新编译依赖，也不必把依赖的安装文件复制到项目内再做一次构建。

检查当前环境时传入同样的编译器、工具链和 `--cmake-option=-DNAME=VALUE` 参数：

```sh
forgedeps environment --check --file dependencies.json --project-config recipes.py \
  --output build/dependencies.json --build-config Release
```

它会检查锁文件、当前源码内容、配方实现、实际工具链和产物文件，不会获取或替换依赖。`verify-environment --environment FILE` 检查记录在案的产物图，不重新评估项目当前的源码选择。

已安装的 CMake 模块（`forgedeps cmake-dir`）提供 `forgedeps_environment` 和 `forgedeps_use_environment`。后者把已验证的前缀加到 `CMAKE_PREFIX_PATH` 前面，并把每个清单记为配置依赖。构建驱动必须在配置、构建、测试和打包全程持有环境租约。在 Python 中：

```python
from pathlib import Path
from forgedeps import build_environment

selected = build_environment(Path("dependencies.json"), config=CONFIG)
with selected.lease():
    # Configure, build, test and package using selected.prefixes.
    pass
```

<a id="guide-packages"></a>

## 使用已发布的产物包

库的 Release 可以为各个目标附带预编译产物。在依赖条目中加入 `"packages": "packages.json"` 后重新解析：匹配的产物会被下载并校验，不再编译；编译器、选项或版本不同时仍会编译锁定的源码，CMake 会说明原因。匹配规则、策略与发布方法见[已发布的产物包](docs/PACKAGES.md)。

<a id="guide-reuse-rules"></a>

## 复用与替换规则

工具会探测真实的 CMake 编译器，并编译目标文件但不执行它们。回执会记录编译器路径/版本、目标架构与平台、SDK/工具链输入、生效的编译参数和运行库 ABI。真机与模拟器构建视为不同目标。配方代码、声明的辅助/补丁/模板文件、实际的源码内容以及传递依赖的产物标识也会进入回执。更换编译器或选项不会悄悄复用旧二进制。

读取方共享进程持有的租约。写入方在替换槽位前先锁定依赖图，因此会等待活跃的消费方。安装使用最终的规范前缀，因为包元数据可能会内嵌该路径。构建失败会恢复上一份已验证的安装；日志记录支持在写入方被突然终止后恢复。已变更的安装文件会获得新的时间戳，因此即使上游头文件改了内容但保留了旧 mtime，普通的增量构建也会重新编译。

匹配的安装会在共享锁下校验并复用。继承环境回执的嵌套配方进程只能使用声明的 generation；输入变化、缺少依赖和 `--force` 都会立即失败。请在进入父构建会话之前准备好这些依赖。嵌套的首次 CMake 配置可以根据该选择生成自己的回执。

构建被终止后，先停止整个旧进程树，再重新运行原来的顶层构建。下一个写入方会在槽位的独占锁下恢复处于 `installing` 状态的日志，还原上一份已验证的安装，并保留失败输出供排查。不要删除事务目录、其中的 `previous` 备份和锁文件，否则可能丢失恢复数据或拆散活跃的锁。

源码选择变化只会替换未被改动过的托管源码工作区，本地修改和未知目录会被保留。不兼容的锁变更会明确报错，而不会把旧源码重新标记成新版本。需要注入可编辑的检出目录时使用 `--source NAME=PATH`；其内容仍会被哈希，快照在用户目录之外构建。

两个项目如果在同一个可读槽位中要求不同版本或选项，就不能同时使用该槽位；各自的读取方结束后，它们会得到各自请求的精确构建。这里没有版本约束求解器，产物包也只来自锁文件中固定的索引，而不是注册表。本地安装与其规范路径绑定，只有已发布的产物包可以重定位。

分发的应用必须打包它需要的运行库与声明。已安装应用运行时不应依赖某个可变的共享构建槽在构建租约结束后仍保留昨天的 generation。

## 自定义构建器与兼容性

`BuildRequest` / `BuildContext` 为非 CMake 构建器提供底层注入协议，见[配方协议](docs/RECIPE-PROTOCOL.md)。特定库的 provider、Configure 映射、源码补丁和兼容别名属于外部配方包。核心的默认解析器支持 GitHub；其他 provider 通过 `ProjectConfig.providers` 注入。

旧的 `install` / `verify` API 和 CLI 命令仍然保留，用于显式地在项目内创建合并前缀，但它们不提供跨项目的二进制复用。自定义 kind 现在必须配置 `ProjectConfig.builders`；原先内置的 OpenSSL 构建器和 SQLite/QuickJS provider 已移到 ForgeRecipes。共享存储请迁移到 `environment`。仅获取源码的 `fetch-archive`、`fetch-file` 和 `fetch-git` 仍作为通用原语保留。

版本只通过显式的解析/更新来改变。支持显式的下游标签与预发布标签；自动的 `latest` 选择上游稳定的正式发布。聚焦 fork 的策略与发布校验见[依赖维护](docs/DEPENDENCY-MAINTENANCE.md)。

<a id="guide-verify"></a>

## 验证

```sh
python -m unittest discover -s tests -t tests -p 'test_*.py'
```

CI 在 Linux、macOS 和 Windows 上使用 Python 3.14 运行。测试会编译并运行独立的消费工程，覆盖源码/选项变更和保留的 mtime，并用独立进程验证并发构建、读取与被终止的写入方。
