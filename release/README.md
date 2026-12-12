# Download and merge Flutter release artifacts

## Purpose

Flutter uses the engine version pinned in `bin/internal/engine.version` to locate the Dart SDK
and platform artifacts for a release. This project publishes the Android engine, iOS engine,
and Dart SDK in separate [GitHub releases](https://github.com/littleGnAl/flutter_build/releases).

Each release includes this guide and `merge_release.sh`. If you maintain a custom Flutter SDK,
use the script to organize the files under `dist/` in the layout Flutter expects. You can
inspect the result locally or [publish it to your own server](#publish-the-merged-artifacts-optional).
The script leaves your Flutter SDK unchanged.

## Requirements

- Run the script on macOS or Linux with `sh` and the Info-ZIP utilities `zip` and `unzip`.
- To download assets by tag, install the [GitHub CLI](https://cli.github.com/) and sign in
  with `gh auth login`. In CI, you can supply a read-only `GH_TOKEN`.
- If the assets include `SHA256SUMS`, the script uses `shasum` to verify the ZIPs.

## Quick start

Download `merge_release.sh` from **Assets** on the release page. Open a terminal in the
directory where you saved it. You can run the script without cloning this repository.

The examples below cover one release at a time. You can also
[combine multiple releases](#merge-multiple-releases) in one command. If you already have
the ZIPs, [merge them locally](#merge-local-artifacts) without `gh`.

Replace the sample tags and paths with your own. Each example creates `dist/`. If it already
exists, pass `-o dist-mobile` before the tags to write to a new directory.

### Android

Copy the tag from the Android release page. The script reads the engine hash from the
Maven version `1.0.0-<ENGINE_VERSION>`. If the release lacks this information, supply
the hash with `-e` as shown in the next example.

```sh
TAG='<android-release-tag>'
sh ./merge_release.sh "$TAG"
```

### iOS or Dart SDK

The iOS and Dart SDK ZIPs omit the engine hash. Use `-e` to supply the 40-character hash
pinned by your target Flutter release. Replace `/path/to/flutter` with your Flutter checkout
or set `ENGINE_VERSION` directly.

```sh
ENGINE_VERSION=$(cat /path/to/flutter/bin/internal/engine.version)
TAG='<ios-or-dart-sdk-release-tag>'
sh ./merge_release.sh -e "$ENGINE_VERSION" "$TAG"
```

## Merge multiple releases

Pass the tags together in any order. The script compares each engine hash it finds with
the value you supply through `-e`. Since the iOS and Dart SDK ZIPs omit that hash, check
the build logs to confirm that their source revisions match your target Flutter release.

```sh
ENGINE_VERSION=$(cat /path/to/flutter/bin/internal/engine.version)
ANDROID_TAG='<android-release-tag>'
IOS_TAG='<ios-release-tag>'
DART_TAG='<dart-sdk-release-tag>'
sh ./merge_release.sh -e "$ENGINE_VERSION" "$ANDROID_TAG" "$IOS_TAG" "$DART_TAG"
```

## Merge local artifacts

Place the release ZIPs directly in `./downloads/` and keep their original filenames.
Skip GitHub's **Source code (zip)** archive. If the publisher provides `SHA256SUMS`, put it
in the same directory. It must list every ZIP in the format produced by `shasum -a 256 *.zip`.

```sh
ENGINE_VERSION=$(cat /path/to/flutter/bin/internal/engine.version)
sh ./merge_release.sh -e "$ENGINE_VERSION" -d ./downloads
```

If any ZIP contains the engine hash, you can skip the first line and omit `-e "$ENGINE_VERSION"`.
The script validates and extracts temporary copies so that changes to the originals cannot
affect the merge after validation. Allow space on the output volume for one extra copy of
the ZIPs as well as the extracted files.

## Command-line options

Place options before the release tags.

| Option | Description |
| --- | --- |
| `-r OWNER/REPO` | Download from a GitHub repository. Defaults to `littleGnAl/flutter_build`. |
| `-o DIR` | Create a new output directory. Defaults to `dist/`. Existing directories are never overwritten. |
| `-e ENGINE_VERSION` | Supply or verify the full engine hash. Use 40 lowercase hexadecimal characters. |
| `-d DIR` | Read local ZIPs and an optional `SHA256SUMS` file. Omit release tags in this mode. |
| `-h` | Show usage. |

## Output directory layout

A successful merge prints the output directory and engine hash. The contents depend on
which assets you selected. A combined release might include these files.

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
- **iOS** — The script keeps each inner ZIP intact and names it `artifacts.zip` in the
  directory for its build mode.
- **Dart SDK** — The script restores executable permissions for SDK tools and creates one
  ZIP per architecture with `dart-sdk/` at the root. The current workflow builds macOS arm64 and x64 only.

If a checksum fails, engine hashes differ, or two files with different contents map to the
same path, the script stops and removes its temporary files. Check the selected releases
and the reported filename before retrying.

## Publish the merged artifacts (optional)

### Upload the artifacts

Use an object store, artifact repository, or static file server that supports direct HTTPS
downloads. If you used `-o`, substitute your output directory for `dist/` below.

| Local directory | Where to publish |
| --- | --- |
| `dist/flutter_infra_release/` | Keep `flutter_infra_release/` directly under the download root. |
| `dist/download.flutter.io/io/flutter/` | Publish `io/flutter/` to the Maven repository your Gradle build uses. |

If you use Flutter's default Maven URL, also serve `download.flutter.io/` under the download root.

For example, with `https://artifacts.example.com` as the download root, Flutter on macOS
arm64 requests the Dart SDK at this URL.

```text
https://artifacts.example.com/flutter_infra_release/flutter/<ENGINE_VERSION>/dart-sdk-darwin-arm64.zip
```

### Example upload to a Nexus raw repository

This example uploads only `flutter_infra_release/`. Set `UPLOAD_URL` to the URL of your
Nexus raw hosted repository. Store the upload credentials for that host in
[`~/.netrc`](https://curl.se/docs/manpage.html#--netrc). Run `chmod 600 ~/.netrc` so only
your account can read or write the file.

```sh
(
  set -eu
  cd dist
  export UPLOAD_URL='https://nexus.example.com/repository/flutter'
  find flutter_infra_release -type f -exec sh -ec '
    for file do
      curl --fail --silent --show-error --netrc \
        --upload-file "$file" "$UPLOAD_URL/$file"
    done
  ' sh {} +
)
```

### Configure the Flutter SDK

Check that your Flutter release branch tracks `bin/internal/engine.version` in Git and
that its contents match the uploaded engine directory name. Set
[`FLUTTER_STORAGE_BASE_URL`](https://docs.flutter.dev/community/china) to your download root,
without a trailing slash or `flutter_infra_release/`.

```sh
export FLUTTER_STORAGE_BASE_URL='https://artifacts.example.com'
```

If you use the Nexus repository above for downloads, the root includes `/repository/flutter`.
Flutter also uses this address for other resources. Make sure clients can download the
files directly and that the server provides any additional resources your platforms need.

### Verify downloads

To verify the macOS Dart SDK, start with a fresh checkout of your Flutter release on a Mac.
An empty cache forces Flutter to download the SDK. Run these commands from the checkout
root in the same shell where you set the download URL.

```sh
./bin/flutter --version
cat bin/cache/engine.stamp
cat bin/cache/dart-sdk/revision
```

Check that `engine.stamp` matches `bin/internal/engine.version` and that `revision` matches
the Git commit used to build your custom Dart SDK. Then run `./bin/flutter precache --android`
or `./bin/flutter precache --ios` for the platform you published.
