#!/usr/bin/env bash
set -euo pipefail

output=$(realpath -m -- "${1:?supply the output .tar.gz path}")
[[ ! -e "$output" ]] || { echo "Output already exists: $output" >&2; exit 1; }
repo=$(cd -- "$(dirname -- "$0")/../.." && pwd)
temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT
name=AliSDR-Worker-Linux-x64
bundle="$temp/$name"
mkdir -p "$bundle/runtime"

archive=cpython-3.13.18+20261201-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz
curl --fail --location --retry 3 "https://github.com/astral-sh/python-build-standalone/releases/download/20261201/$archive" -o "$temp/python.tar.gz"
echo "6b9a3ca15bd1a14613d89ad374d7bd2e020e7a5ac7df2ad0159fd10d8605a182  $temp/python.tar.gz" | sha256sum --check
tar -xzf "$temp/python.tar.gz" --strip-components=1 -C "$bundle/runtime"

requirements="$bundle/runtime/bin/alisdr-cuda-requirements.txt"
cp "$repo/packaging/windows-worker/alisdr-cuda-requirements.txt" "$requirements"
"$bundle/runtime/bin/python3" -I -m pip install --only-binary=:all: --no-cache-dir 'mutagen>=1.47' tzdata -r "$requirements"
cp -R "$repo/alisdr" "$bundle/"
cp "$repo/LICENSE" "$repo/packaging/linux-worker/README.txt" "$bundle/"
install -m 755 "$repo/packaging/linux-worker/start-worker" "$bundle/start-worker"
install -m 755 "$repo/packaging/linux-worker/install-service.sh" "$bundle/install-service.sh"
cp "$repo/packaging/linux-worker/alisdr-worker.service" "$bundle/"
tar -czf "$output" -C "$temp" "$name"

# Exercise the extracted archive from a different directory without a GPU.
mkdir "$temp/extracted"
tar -xzf "$output" -C "$temp/extracted"
worker="$temp/extracted/$name"
"$worker/start-worker" --help
cd "$worker"
./runtime/bin/python3 -s -c 'import ctypes; from alisdr.playback.transcription_engine import _preload_cuda_libs; _preload_cuda_libs(); [ctypes.CDLL(lib) for lib in ("libcublas.so.12", "libcudnn.so.9", "libnvrtc.so.12")]'
if [[ ${ALISDR_TEST_SERVICE:-0} == 1 ]]; then
    ./runtime/bin/python3 "$repo/tests/smoke_worker_service.py" "$worker"
fi
