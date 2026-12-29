#!/bin/sh
# Build and smoke-test locally; record the immutable image ID only on success.
set -eu
cd "$(dirname "$0")/.."
mkdir -p .agent-harness
build_dir=$(mktemp -d)
image_file="$build_dir/image.txt"
trap 'rm -rf "$build_dir"' EXIT

docker build --iidfile "$image_file" -t agent-harness-browser:local browser
image=$(cat "$image_file")
docker run --rm --network none --entrypoint sh "$image" -ec '
    agent-browser open "data:text/html,<h1>Browser ready</h1>"
    agent-browser snapshot | grep -q "Browser ready"
    agent-browser close
'
docker save agent-harness-browser:local -o "$build_dir/image.tar"
sbx --no-input template load "$build_dir/image.tar"
cp "$image_file" .agent-harness/browser-image.txt
printf 'Browser image pinned: %s\n' "$image"
