# e2e-client

Drives one direct-IP RustDesk session (port 21118) from the command line, on the project's own
`message_proto`, `Stream` and `fs::TransferJob`. It lives in `<checkout>/e2e/client` and is its own
cargo workspace. Its codec is the one in `<checkout>/libs/hbb_common`: to measure the sending side
of the client (upload), build it once in each checkout.

    cargo build --release --locked --manifest-path e2e/client/Cargo.toml
    E2E_PASSWORD=... e2e/client/target/release/e2e-client --addr 127.0.0.1:21118 \
        --mode download --remote /tmp/payload.zip --local /tmp/got.zip --out download.json

| Mode | What happens | Fails unless |
| --- | --- | --- |
| `download` | the host sends the single file `--remote` to `--local`, replacing it | all bytes arrived and were saved |
| `upload` | `--local` goes to `--remote`, a full file path, replacing it | the host reported the file as saved |
| `session` | 50 mouse moves, a typed line, a clipboard text; video comes back | 100 frames arrive and the host echoes the message sent after the last input, within 60 s |

Exit code 0 means success, 1 a failed run, 2 wrong arguments. The JSON goes to `--out` and stdout:

- `seconds`, `client_cpu_ms`: from the confirmation of the file to its completion, without login
  and hashing; in `session`, the whole exchange.
- `bytes`: file size; in `session`, the size of all messages received. `frames`: video messages.
- `sha256_local`: the local file. Compare it with the file on the host. Empty in `session`.
- `secured`: always `false` on the direct port, where no released host starts the key exchange.
  `--expect-secure` makes that an error, so do not pass it there.

Notes for the caller:

- Name the payload `*.zip`: other names make the sender try zstd on every block, which adds CPU
  time that has nothing to do with the codec.
- Sender and host pace files at one 128 KiB block per millisecond. Compare CPU time, not speed.
- Uploads need the host's connection manager (`--cm`), which writes the files.
- `session` types `rustdeske2e` and Return into the focused window, sets the clipboard to
  `rustdesk-e2e-clipboard` and leaves the pointer at a quarter of the display's width and height.
- A still screen yields few frames. After 2 s without one the client asks for a video refresh and
  prints how often it did; something that moves on the screen makes a better test.

Tests, against an in-process host: `cargo test --manifest-path e2e/client/Cargo.toml`. They use
`finish_upload_file`, which `base` in 1.5.5 does not have yet, so run them in a newer checkout.
