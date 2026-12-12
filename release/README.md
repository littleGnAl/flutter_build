# Download and merge release artifacts

## Purpose

The Android, iOS, and Dart SDK workflows attach this README and `merge_release.sh` to their
GitHub releases.
If you maintain a custom Flutter SDK, use this guide to combine artifacts from these separate
builds into the directory layout Flutter expects for a single engine version.

The script writes the merged files to `dist/` by default. It leaves your Flutter SDK untouched
and does not upload any files. The [optional publishing guide](#publish-the-merged-artifacts-optional)
shows how to host the files and verify that Flutter downloads the Dart SDK for the engine version
pinned in `bin/internal/engine.version`.

## Requirements

- On macOS or Linux, install `sh` and the Info-ZIP utilities `unzip` and `zip`.
- To download assets, install the [GitHub CLI](https://cli.github.com/) and sign in with
  `gh auth login`. In CI, you can set `GH_TOKEN` to a read-only token.
- If the release includes `SHA256SUMS`, install `shasum`.
- Allow enough disk space for downloads, extraction, and the merged files.

## Quick start

Download `merge_release.sh` from the **Assets** section of the GitHub release. Run the commands
below from the directory where you saved the script. You can use it without cloning the repository.

Replace `<android-release-tag>` with the tag shown on the Android release page.
The script usually finds the engine version in the Maven path `1.0.0-<ENGINE_VERSION>`.

```sh
TAG='<android-release-tag>'
sh ./merge_release.sh "$TAG"
```

For an iOS or Dart SDK release on its own, use `-e` to supply the full 40-character engine hash
pinned by your Flutter release branch. Read it from your Flutter checkout as shown below,
or set `ENGINE_VERSION` directly.

```sh
ENGINE_VERSION=$(cat /path/to/flutter/bin/internal/engine.version)
TAG='<ios-or-dart-sdk-release-tag>'
sh ./merge_release.sh -e "$ENGINE_VERSION" -o dist-sdk "$TAG"
```

## Merge multiple releases

Choose Android, iOS, and Dart SDK tags built for the same Flutter release. You can pass the tags
in any order. The script scans all archives for engine versions before extracting them.

```sh
ANDROID_TAG='<android-release-tag>'
IOS_TAG='<ios-release-tag>'
DART_TAG='<dart-sdk-release-tag>'
sh ./merge_release.sh -o dist-mobile "$ANDROID_TAG" "$IOS_TAG" "$DART_TAG"
```

Add `-e "$ENGINE_VERSION"` before the tags to check any detected version against your target.
The current iOS and Dart SDK archives contain no engine identifier, so the script cannot verify
their compatibility. Before publishing, check the Flutter, engine, and Dart revisions in the build logs.

## Merge local artifacts

Place the release ZIPs in one directory and keep their original filenames. Skip GitHub's
automatically generated `Source code (zip)` archive. This offline mode works without `gh`.

The script copies the local ZIPs and optional checksum file to a temporary directory before
validation. Allow space for one extra copy of the ZIPs on the output volume. Changes to the
source files after this copy do not affect the merge.

```sh
sh ./merge_release.sh -d ./downloads -o dist-local
```

If none of the archives contains an engine version, supply it with `-e`. If you have a
`SHA256SUMS` file, place it alongside the ZIPs. It must cover every ZIP in the directory
and use the format produced by `shasum -a 256 *.zip`.

The script stops and removes temporary files if a checksum fails, engine versions differ,
or two files with different contents map to the same output path.

## Command-line options

| Option | Description |
| --- | --- |
| `-r OWNER/REPO` | Download assets from this repository. Defaults to `littleGnAl/flutter_build`. |
| `-o DIR` | Write to a new directory. Defaults to `dist`. Choose a different path if the directory already exists. |
| `-e ENGINE_VERSION` | Supply or verify the full 40-character engine hash. Short hashes and Dart revisions are invalid here. |
| `-d DIR` | Read ZIPs and an optional `SHA256SUMS` file from a local directory. Omit release tags in this mode. |
| `-h` | Show usage. |

## Output directory layout

The files in the output depend on the selected assets. This example uses the default output directory.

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

- **Android** — The script removes the outer build variant directory. It takes the shared
  `android-javadoc.zip` from `armv7a-debug` and each architecture's `impeller_sdk.zip` from its debug build.
- **iOS** — The script places each build mode's archive in its own directory as `artifacts.zip`,
  preserving the original ZIP contents.
- **Dart SDK** — The script restores executable permissions for SDK tools and creates one ZIP per
  architecture with `dart-sdk/` at the root. The current Dart workflow builds macOS arm64 and x64 only.

## Publish the merged artifacts (optional)

### Upload the artifacts

Use an object store, artifact repository, or static file server that supports direct HTTPS downloads.
Upload `dist/flutter_infra_release/` to the download root, keeping the `flutter_infra_release/` directory.
For example, Flutter on macOS arm64 requests the Dart SDK at the following URL.

```text
https://artifacts.example.com/flutter_infra_release/flutter/<ENGINE_VERSION>/dart-sdk-darwin-arm64.zip
```

Android Maven artifacts are under `dist/download.flutter.io/io/flutter/`. Use your existing Maven
publishing process for `io/flutter/` and verify that Gradle can resolve the required versions.
If you use Flutter's default Maven URL, also serve `download.flutter.io/` under the download root.

### Example upload to a Nexus raw repository

This example uploads only the Flutter files. Set `NEXUS_USERNAME` and `NEXUS_PASSWORD`, then replace
`BASE_URL` with the URL of your Nexus raw hosted repository. For other services, use their CLI, API,
or web console to preserve the same directory layout.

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

### Configure the Flutter SDK

Check that your Flutter release branch tracks `bin/internal/engine.version` in Git and that its
contents match the uploaded engine directory name. Set
[`FLUTTER_STORAGE_BASE_URL`](https://docs.flutter.dev/community/china) to the download root.
For the Nexus example above, you can use `"$BASE_URL"`.

```sh
export FLUTTER_STORAGE_BASE_URL='https://artifacts.example.com'
```

### Verify downloads

Run these commands from the root of a fresh Flutter SDK checkout with an empty cache.
Check the download URL and confirm that `revision` matches the Git commit used to build
your custom Dart SDK.

```sh
./bin/flutter --version
cat bin/cache/dart-sdk/revision
./bin/flutter precache --android
```

To verify iOS downloads, run `./bin/flutter precache --ios` on macOS.
Flutter also uses this download root for other resources. The script merges only the assets you
select, so make sure clients can download any additional resources your target platforms require.
