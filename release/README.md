# 下载并合并 Release 产物

从 GitHub Release 的 **Assets** 下载 `merge_release.sh`，在脚本所在目录运行下列命令。无需克隆构建仓库。脚本把同一 Engine 版本的附件合并到本地目录，默认输出到 `dist/`，不会上传文件或修改 Flutter SDK。

## 环境依赖

- macOS 或 Linux，安装 `sh`、`unzip` 和 `zip`（Info-ZIP）。
- 在线下载需要 [GitHub CLI](https://cli.github.com/)。可用 `gh auth login` 登录，CI 可设置只读的 `GH_TOKEN`。
- 如果附件包含 `SHA256SUMS`，还需要 `shasum`。请为下载、解压和输出预留磁盘空间。

## 快速开始

将 `TAG` 换成当前 Release 的标签。Android 附件通常包含 Maven 路径，脚本可从 `1.0.0-<ENGINE_VERSION>` 读取版本。

```sh
TAG='替换为 Android Release 标签'
sh ./merge_release.sh "$TAG"
```

单独合并当前的 iOS 或 Dart SDK 附件时，需要用 `-e` 指定目标 Flutter 发行分支锁定的 40 位 Engine 版本。也可以直接填入这串值。

```sh
ENGINE_VERSION=$(cat /path/to/flutter/bin/internal/engine.version)
TAG='替换为 iOS 或 Dart SDK Release 标签'
sh ./merge_release.sh -e "$ENGINE_VERSION" -o dist-sdk "$TAG"
```

## 合并多个 Release

选择与目标 Flutter 版本配套的 Android、iOS 和 Dart SDK 标签。脚本会先扫描所有附件中的 Engine 版本，标签顺序不限。

```sh
ANDROID_TAG='替换为 Android 标签'
IOS_TAG='替换为 iOS 标签'
DART_TAG='替换为 Dart SDK 标签'
sh ./merge_release.sh -o dist-mobile "$ANDROID_TAG" "$IOS_TAG" "$DART_TAG"
```

建议同时传入 `-e "$ENGINE_VERSION"` 核对目标版本。iOS 和 Dart SDK 包本身没有 Engine 标识，脚本无法验证它们的源码是否匹配。发布前请核对构建记录中的 Flutter、Engine 和 Dart 修订版本。

## 合并本地产物

把需要合并的 Release ZIP 放在同一个目录下，保留各附件的文件名。跳过 GitHub 自动生成的 `Source code (zip)`。离线合并无需安装 `gh`。

```sh
sh ./merge_release.sh -d ./downloads -o dist-local
```

若附件不含 Engine 版本，同样需要传入 `-e`。如有 `SHA256SUMS`，请将它和 ZIP 放在一起。校验文件应覆盖目录内的所有 ZIP，使用 `shasum -a 256 *.zip` 的输出格式。校验失败、检测到不同的 Engine 版本或同一路径内容冲突时，脚本会停止并清理临时文件。

## 命令行参数

| 参数 | 说明 |
| --- | --- |
| `-r OWNER/REPO` | 在线下载的来源仓库，默认 `littleGnAl/flutter_build` |
| `-o DIR` | 输出目录，默认 `dist`。为避免覆盖，重跑时请指定新的目录 |
| `-e ENGINE_VERSION` | 指定或核对完整的 Engine 版本，不能使用短哈希或 Dart 修订版本 |
| `-d DIR` | 读取本地目录下的 ZIP 和可选的 `SHA256SUMS`，与在线标签二选一 |
| `-h` | 显示用法 |

## 合并后的目录结构

以下示例使用默认输出目录。实际文件取决于所选附件。

```text
dist/
├── flutter_infra_release/
│   └── flutter/<ENGINE_VERSION>/
│       ├── dart-sdk-darwin-arm64.zip
│       ├── dart-sdk-darwin-x64.zip
│       ├── android-arm64-release/artifacts.zip
│       ├── ios/artifacts.zip
│       ├── ios-profile/artifacts.zip
│       └── ios-release/artifacts.zip
└── download.flutter.io/
    └── io/flutter/arm64_v8a_release/1.0.0-<ENGINE_VERSION>/
```

- Android 产物移除构建变体的外层目录。共享的 `android-javadoc.zip` 取自 `armv7a-debug`，各架构的 `impeller_sdk.zip` 取自对应的 Debug 包。
- iOS 按构建模式归档为 `artifacts.zip`。已有的内部 ZIP 保持原样。
- Dart SDK 按架构重新打包，恢复工具的可执行权限，ZIP 顶层为 `dart-sdk/`。当前 Dart 工作流只构建 macOS 的 arm64 和 x64 版本。

## 发布合并后的产物（可选）

### 上传产物

选择支持直接通过 HTTPS 下载文件的对象存储、制品仓库或静态文件服务器。将 `dist/flutter_infra_release/` 上传到下载地址下，保留 `flutter_infra_release/` 这一层。以 macOS arm64 为例，Flutter 会请求以下地址。

```text
https://artifacts.example.com/flutter_infra_release/flutter/<ENGINE_VERSION>/dart-sdk-darwin-arm64.zip
```

Android Maven 依赖位于 `dist/download.flutter.io/io/flutter/`。可将 `io/flutter/` 下的产物按原有流程发布到 Maven 仓库，并确保 Gradle 能解析对应版本。若使用 Flutter 默认的 Maven 地址，还需在下载地址下提供 `download.flutter.io/`。

### 上传示例（Nexus Raw Repository）

以下示例仅上传 Flutter 文件。先设置 `NEXUS_USERNAME` 和 `NEXUS_PASSWORD`，再将 `BASE_URL` 换成自己的 Raw Hosted 仓库地址。使用其他服务时可通过其 CLI、API 或管理控制台保留相同的目录结构。

```sh
BASE_URL='https://nexus.example.com/repository/flutter'
(
  set -eu
  cd dist
  test -d flutter_infra_release
  find flutter_infra_release -type f | while IFS= read -r file; do
    curl --fail --show-error --silent \
      --user "$NEXUS_USERNAME:$NEXUS_PASSWORD" \
      --upload-file "$file" "$BASE_URL/$file"
  done
)
```

### 配置 Flutter SDK

确认目标 Flutter 发行分支已将 `bin/internal/engine.version` 提交到 Git，且文件内容与上传目录中的版本一致。将 [FLUTTER_STORAGE_BASE_URL](https://docs.flutter.dev/community/china) 设为下载根地址，使用上面的 Nexus 示例时可直接设置为 `"$BASE_URL"`。

```sh
export FLUTTER_STORAGE_BASE_URL='https://artifacts.example.com'
```

### 验证下载

在一份尚未初始化缓存的目标 Flutter SDK 根目录运行以下命令。核对下载地址，并确认 `revision` 与构建自定义 Dart SDK 的 Git 提交一致。

```sh
./bin/flutter --version
cat bin/cache/dart-sdk/revision
./bin/flutter precache --android
```

验证 iOS 时在 macOS 上改用 `./bin/flutter precache --ios`。下载根地址会影响其他 Flutter 资源，请确保客户端能直接读取所需文件，并补齐目标平台需要的通用资源。脚本仅整理所选附件。
