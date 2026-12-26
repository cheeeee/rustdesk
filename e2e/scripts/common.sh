# Sourced by the other scripts. They reconfigure the machine and wipe RustDesk's settings, so they
# run only on a throwaway runner.
if [ "${GITHUB_ACTIONS:-}" != true ]; then
  echo "refusing to run outside GitHub Actions" >&2
  exit 1
fi

fail() {
  echo "::error::$*"
  exit 1
}

sha256() {
  if command -v sha256sum >/dev/null; then sha256sum "$@"; else shasum -a 256 "$@"; fi
}
