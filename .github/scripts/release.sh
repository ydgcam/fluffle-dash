#!/usr/bin/env bash
# Turn a pushed release tag into a GitHub Release (run by .github/workflows/release.yml).
#   fluffle-vX.Y.Z / glance-vX.Y.Z: build that package's wheel and sdist into dist/ and attach them.
#   tk-vX.Y.Z: a release with no files (the plugin is installed from the repo itself).
# The tag must be annotated, with the package's changelog section as its message (made with
# `git tag -a --cleanup=verbatim` so its "## version" heading survives), and its version
# must equal the package's own version, or nothing is released.
# Usage: release.sh <tag> [--dry-run]   (--dry-run prints the plan and skips the build and gh)
set -euo pipefail
tag="${1:?usage: release.sh <tag> [--dry-run]}"
dry="${2:-}"

case "$tag" in
    fluffle-v* | glance-v* | tk-v*) ;;
    *) echo "release: not a release tag: $tag" >&2; exit 1 ;;
esac
pkg="${tag%%-v*}"
version="${tag#"$pkg"-v}"
if ! printf '%s' "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$'; then
    echo "release: $tag: version is not X.Y.Z" >&2
    exit 1
fi

if [ "$pkg" = tk ]; then
    have="$(jq -r .version plugin/.claude-plugin/plugin.json)"
else
    have="$(python3 -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["project"]["version"])' "$pkg/pyproject.toml")"
fi
if [ "$have" != "$version" ]; then
    echo "release: $tag does not match $pkg's version $have" >&2
    exit 1
fi

if [ "$(git cat-file -t "refs/tags/$tag")" != tag ]; then
    echo "release: $tag is not an annotated tag; its message is the release notes" >&2
    exit 1
fi
notes="$(mktemp)"
git tag -l --format='%(contents)' "$tag" > "$notes"
if [ ! -s "$notes" ] || ! grep -q '[^[:space:]]' "$notes"; then
    echo "release: $tag has an empty message" >&2
    exit 1
fi

files=()
if [ "$pkg" != tk ]; then
    rm -rf dist
    if [ -z "$dry" ]; then
        uv build --package "$pkg" -o dist
        files=(dist/*.whl dist/*.tar.gz)
        for f in "${files[@]}"; do
            [ -f "$f" ] || { echo "release: the build made no $f" >&2; exit 1; }
        done
    fi
fi

if [ -n "$dry" ]; then
    echo "package=$pkg version=$version build=$([ "$pkg" = tk ] && echo none || echo "wheel+sdist")"
    cat "$notes"
    exit 0
fi
gh release create "$tag" --verify-tag --title "$tag" --notes-file "$notes" ${files[@]+"${files[@]}"}
