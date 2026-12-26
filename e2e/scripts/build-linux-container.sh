#!/bin/bash
# The library build of the 1.5.5 release, inside its Ubuntu 18.04 container.
set -euo pipefail
version=1.75.0
target=x86_64-unknown-linux-gnu
git config --global --add safe.directory "*"
cd /opt
wget -q -O rust.tar.gz "https://static.rust-lang.org/dist/rust-$version-$target.tar.gz"
echo "473978b6f8ff216389f9e89315211c6b683cf95a966196e7914b46e8cf0d74f6  rust.tar.gz" | sha256sum -c -
tar -zxf rust.tar.gz
rm rust.tar.gz
"rust-$version-$target/install.sh" >/dev/null
rm -rf "rust-$version-$target"

cd /workspace
export VCPKG_ROOT=/opt/artifacts/vcpkg GITHUB_ACTIONS=true
# vcpkg built ffmpeg on the newer runner, for a glibc that has fcntl64. This container's does not.
echo '#include <fcntl.h>
int fcntl64(int fd, int cmd, long arg) { return fcntl(fd, cmd, arg); }' >/opt/fcntl64.c
gcc -O2 -fPIC -c /opt/fcntl64.c -o /opt/fcntl64.o
export RUSTFLAGS="-C link-arg=/opt/fcntl64.o"
bash e2e/scripts/build-upload.sh "$1"
chmod -R a+rwX e2e-out
