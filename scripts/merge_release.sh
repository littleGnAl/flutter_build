#!/bin/sh
# Merge flutter_build release ZIPs into a new directory ready for publication.
set -eu
export LC_ALL=C
unset CDPATH UNZIP UNZIPOPT ZIPOPT

usage() {
    echo "Usage: sh $0 [-r OWNER/REPO] [-o DIR] [-e ENGINE_VERSION] TAG [TAG ...]"
    echo "       sh $0 [-o DIR] [-e ENGINE_VERSION] -d LOCAL_ASSETS"
}

fail() { echo "Error: $*" >&2; exit 1; }

check_engine() {
    case "$1" in
        *[!0-9a-f]*) fail "Invalid engine version: $1" ;;
    esac
    [ "${#1}" -eq 40 ] || fail "Expected a 40-character engine hash"
}

repo=littleGnAl/flutter_build
output=dist
engine=
local_dir=
while getopts 'r:o:e:d:h' opt; do
    case "$opt" in
        r) repo=$OPTARG ;;
        o) output=$OPTARG ;;
        e) check_engine "$OPTARG"; engine=$OPTARG ;;
        d) local_dir=$OPTARG ;;
        h) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done
shift "$((OPTIND - 1))"
if [ -n "$local_dir" ]; then
    [ "$#" -eq 0 ] || fail "Use either -d or release tags"
    local_dir=$(cd "$local_dir" && pwd -P)
else
    [ "$#" -gt 0 ] || { usage >&2; exit 2; }
    command -v gh >/dev/null || fail "Install GitHub CLI (gh) or use -d"
fi

# Keep the final directory invisible until every input passes validation.
[ ! -e "$output" ] && [ ! -L "$output" ] || fail "Output already exists: $output"
mkdir -p "$(dirname "$output")"
parent=$(cd "$(dirname "$output")" && pwd -P)
work=$(mktemp -d "$parent/.merge-release.XXXXXXXX")
trap 'rm -rf "$work"' EXIT
trap 'exit 1' HUP INT TERM
mkdir "$work/dist"

if [ -n "$local_dir" ]; then
    # Validate and extract the same bytes even if the download directory changes.
    dir=$work/assets.local
    mkdir "$dir"
    if [ -f "$local_dir/SHA256SUMS" ]; then
        cp "$local_dir/SHA256SUMS" "$dir/"
    fi
    for asset in "$local_dir"/*.zip; do
        [ -f "$asset" ] || fail "No release ZIPs in $local_dir"
        cp "$asset" "$dir/"
    done
else
    for tag do
        echo "Downloading $repo @ $tag"
        dir=$(mktemp -d "$work/assets.XXXXXXXX")
        gh release download --repo "$repo" --dir "$dir" \
            --pattern '*.zip' --pattern SHA256SUMS -- "$tag"
    done
fi
set -- "$work"/assets.*

# Resolve the engine before extracting, regardless of tag or asset order.
for dir do
    if [ -f "$dir/SHA256SUMS" ]; then
        # The checksum list describes flat Release assets in this directory.
        if grep -q '/' "$dir/SHA256SUMS"; then fail "Expected asset names only in SHA256SUMS"; fi
        (cd "$dir" && shasum -a 256 --strict -c SHA256SUMS)
    fi
    for asset in "$dir"/*.zip; do
        [ -f "$asset" ] || fail "No release ZIPs in $dir"
        if [ -f "$dir/SHA256SUMS" ]; then
            # shasum skips comments. Count only complete text or binary SHA-256 records.
            ZIP_NAME=${asset##*/} awk '
                substr($0, 1, 64) ~ /^[[:xdigit:]]+$/ &&
                substr($0, 65, 2) ~ /^ [ *]$/ &&
                substr($0, 67) == ENVIRON["ZIP_NAME"] { found=1 }
                END { exit !found }
            ' "$dir/SHA256SUMS" || fail "No SHA256 for ${asset##*/}"
        fi
        unzip -Z1 "$asset" > "$work/names"
        unzip -Z -l "$asset" > "$work/modes"
        if grep -Eq '(^/|(^|/)\.\.(/|$)|\\|\^J)' "$work/names" || grep -q '^l' "$work/modes"; then
            fail "Unsafe ZIP entry in $asset"
        fi
        # Match the paths unzip creates for entries containing /./ or repeated slashes.
        sed -nE '
            s#/(\./|/)+#/#g
            s#^(\./)?flutter_infra_release/flutter/([^/]+)/.*#\2#p
            s#^(.*/)?download\.flutter\.io/io/flutter/[^/]+/1\.0\.0-([^/]+)/.*#\2#p
        ' "$work/names" > "$work/versions"
        while IFS= read -r version; do
            check_engine "$version"
            engine=${engine:-$version}
            [ "$version" = "$engine" ] || fail "Mixed engine versions: $engine and $version in $asset"
        done < "$work/versions"
    done
done
[ -n "$engine" ] || fail "No engine version found. Provide -e ENGINE_VERSION or matching Android assets"
raw=flutter_infra_release/flutter/$engine

# Dart releases contain darwin-*/bin directly and lose executable bits
# during Actions artifact transfer. Only these SDKs require a new inner ZIP.
package_dart() (
    cd "$1"
    arch=$2
    [ -f "$arch/bin/dart" ] || fail "Missing $arch/bin/dart"
    [ ! -e dart-sdk ] && [ ! -e "$raw/dart-sdk-$arch.zip" ] || fail "Duplicate SDK for $arch"
    mv "$arch" dart-sdk
    for tool in dart dartvm dartaotruntime dartcliruntime utils/gen_snapshot utils/wasm-opt; do
        if [ -f "dart-sdk/bin/$tool" ]; then chmod 755 "dart-sdk/bin/$tool"; fi
    done
    mkdir -p "$raw"
    zip -q -r "$raw/dart-sdk-$arch.zip" dart-sdk
    rm -rf dart-sdk
)

for dir do
    for asset in "$dir"/*.zip; do
        echo "Merging ${asset##*/}"
        part=$(mktemp -d "$work/part.XXXXXXXX")
        unzip -q "$asset" -d "$part" </dev/null
        for arch in darwin-arm64 darwin-x64; do
            if [ -d "$part/$arch" ]; then package_dart "$part" "$arch"; fi
        done
        find "$part" -type f > "$work/files"
        [ -s "$work/files" ] || fail "Empty archive: $asset"
        while IFS= read -r file; do
            path=${file#"$part"/}
            case "$path" in
                "$raw"/*|download.flutter.io/io/flutter/*) ;; # Already packaged for the mirror.
                debug-artifacts.zip|profile-artifacts.zip|release-artifacts.zip)
                    mode=${path%-artifacts.zip}
                    platform=ios
                    if [ "$mode" != debug ]; then platform=ios-$mode; fi
                    path=$raw/$platform/artifacts.zip ;;
                arm64-debug/*|arm64-profile/*|arm64-release/*|\
                armv7a-debug/*|armv7a-profile/*|armv7a-release/*)
                    variant=${path%%/*}
                    path=${path#*/}
                    # Flutter's linux_android_debug_engine builder owns shared archives.
                    case "$path" in
                        android-javadoc.zip) [ "$variant" = armv7a-debug ] || continue ;;
                        */impeller_sdk.zip) [ "${variant##*-}" = debug ] || continue ;;
                    esac
                    case "$path" in
                        download.flutter.io/*) ;;
                        *) path=$raw/$path ;;
                    esac ;;
                *) fail "Unknown release path: $path in $asset" ;;
            esac
            dest=$work/dist/$path
            if [ -e "$dest" ]; then
                cmp -s "$file" "$dest" || fail "Conflicting files: $path"
            else
                mkdir -p "$(dirname "$dest")"
                mv "$file" "$dest"
            fi
        done < "$work/files"
        rm -rf "$part"
    done
done
[ -d "$work/dist/$raw" ] || [ -d "$work/dist/download.flutter.io" ] || fail "No artifacts to publish"
[ ! -e "$output" ] && [ ! -L "$output" ] || fail "Output already exists: $output"
mv "$work/dist" "$output"
echo "Merged into $output (engine: $engine)"
