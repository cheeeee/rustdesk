# Sourced by the build scripts, which run from the root of the RustDesk checkout.
# In a container with a terminal, git would open a pager and wait for a key.
export GIT_PAGER=cat PAGER=cat
hbb=libs/hbb_common
hbb_sha=4aa4ed26519b15ede45ca3fa5b955c687b4cd3ae
patch_file=$PWD/e2e/hbb_common-bytes-codec.patch

# patch_tree <before|after>: hbb_common as RustDesk 1.5.5 pins it, without or with the patch.
patch_tree() {
  local have=before lines
  [ "$(git -C "$hbb" rev-parse HEAD)" = "$hbb_sha" ] || fail "unexpected hbb_common commit"
  grep -qF 'buf.extend_from_slice(&data);' "$hbb/src/bytes_codec.rs" && have=after
  case "$have:$1" in
    before:after) git -C "$hbb" apply "$patch_file" ;;
    after:before) git -C "$hbb" apply -R "$patch_file" ;;
  esac
  lines=$(git -C "$hbb" diff --numstat -- src/bytes_codec.rs | tr '\t' ' ')
  case "$1:$lines" in
    before: | "after:1 1 src/bytes_codec.rs") ;;
    *) fail "hbb_common is not in the state '$1': $lines" ;;
  esac
  echo "== hbb_common, $1 =="
  git -C "$hbb" diff
}

# The build date is compiled in. Without this the two libraries would differ even without the patch.
pin_build_date() {
  sed -i.bak 's/chrono::Local::now().format("%Y-%m-%d %H:%M")/"e2e"/' "$hbb/src/lib.rs"
  rm "$hbb/src/lib.rs.bak"
  grep -qF 'format!("{}", "e2e")' "$hbb/src/lib.rs" || fail "the build date was not pinned"
}
