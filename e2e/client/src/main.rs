//! One RustDesk direct-IP connection (default port 21118), driven from the command line.

#[cfg(test)]
mod tests;

use base::{
    fs::{self, DataSource, DigestCheckResult, JobType, TransferJob},
    message_proto::{option_message::BoolOption, *},
};
use hbb_common::{
    anyhow::{anyhow, Context},
    bail,
    bytes::BytesMut,
    protobuf::Message as _,
    rand,
    rendezvous_proto::IdPk,
    serde_json::{json, Value},
    sha2::{Digest, Sha256},
    sodiumoxide::{
        self,
        crypto::{box_, secretbox, sign},
    },
    tcp,
    tokio::{
        self,
        net::TcpStream,
        time::{self, Instant},
    },
    whoami, ResultType, Stream,
};
use std::{
    collections::BTreeMap,
    io::{self, Read},
    net::SocketAddr,
    path::{Path, PathBuf},
    process::ExitCode,
    time::Duration,
};

/// What the host takes this client for: it picks message formats by the peer's version.
const CLIENT_VERSION: &str = "1.5.5";
const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
const CLOSE_TIMEOUT: Duration = Duration::from_secs(5);
const SEND_TIMEOUT_MS: u64 = 30_000;
/// The pace of the real client's file timer (`MILLI1`), one block per tick.
const BLOCK_INTERVAL: Duration = Duration::from_millis(1);
const INPUT_INTERVAL: Duration = Duration::from_millis(20);
/// The host stops sending frames of a screen that does not change.
const REFRESH_AFTER: Duration = Duration::from_secs(2);
const MOUSE_MOVES: i32 = 50;
const TYPED_TEXT: &str = "rustdeske2e";
const CLIPBOARD_TEXT: &str = "rustdesk-e2e-clipboard";
/// Marks the `TestDelay` that follows the last input; the host echoes it in order.
const INPUT_BARRIER: i64 = 0x0e2e;

const USAGE: &str = "usage: E2E_PASSWORD=... e2e-client --addr HOST:PORT \
--mode <download|upload|session> --remote PATH --local PATH --out FILE.json [--expect-secure]";

#[derive(Clone, Copy, Debug, PartialEq)]
enum Mode {
    Download,
    Upload,
    Session,
}

impl Mode {
    fn name(self) -> &'static str {
        match self {
            Mode::Download => "download",
            Mode::Upload => "upload",
            Mode::Session => "session",
        }
    }
}

#[derive(Debug)]
struct Args {
    addr: String,
    mode: Mode,
    remote: String,
    local: PathBuf,
    out: PathBuf,
    expect_secure: bool,
}

impl Args {
    fn parse(mut args: impl Iterator<Item = String>) -> ResultType<Self> {
        let mut values = BTreeMap::new();
        let mut expect_secure = false;
        while let Some(arg) = args.next() {
            match arg.as_str() {
                "--expect-secure" => expect_secure = true,
                "--addr" | "--mode" | "--remote" | "--local" | "--out" => {
                    let value = args.next().with_context(|| format!("{arg} needs a value"))?;
                    values.insert(arg, value);
                }
                _ => bail!("unknown argument {arg}"),
            }
        }
        let mut take = |name: &str| values.remove(name).filter(|v| !v.is_empty());
        let mode = match take("--mode").as_deref() {
            Some("download") => Mode::Download,
            Some("upload") => Mode::Upload,
            Some("session") => Mode::Session,
            _ => bail!("--mode must be download, upload or session"),
        };
        let addr = take("--addr").context("--addr is missing")?;
        let out = take("--out").context("--out is missing")?.into();
        let remote = take("--remote").unwrap_or_default();
        let local = PathBuf::from(take("--local").unwrap_or_default());
        if mode != Mode::Session && (remote.is_empty() || local.as_os_str().is_empty()) {
            bail!("--mode {} needs --remote and --local", mode.name());
        }
        Ok(Self {
            addr,
            mode,
            remote,
            local,
            out,
            expect_secure,
        })
    }
}

struct Limits {
    login: Duration,
    /// How long a file transfer may go without a block or a confirmation.
    idle: Duration,
    session: Duration,
    frames: u64,
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            login: Duration::from_secs(30),
            idle: Duration::from_secs(60),
            session: Duration::from_secs(60),
            frames: 100,
        }
    }
}

#[derive(Debug, Default)]
struct Report {
    peer_version: String,
    secured: bool,
    bytes: u64,
    seconds: f64,
    sha256_local: String,
    frames: u64,
    client_cpu_ms: u64,
}

impl Report {
    fn to_json(&self, mode: Mode, error: Option<String>) -> Value {
        json!({
            "mode": mode.name(),
            "ok": error.is_none(),
            "error": error,
            "peer_version": self.peer_version,
            "secured": self.secured,
            "bytes": self.bytes,
            "seconds": self.seconds,
            "sha256_local": self.sha256_local,
            "frames": self.frames,
            "client_cpu_ms": self.client_cpu_ms,
        })
    }
}

/// Wall and CPU time of the part of a run that is measured.
struct Clock {
    wall: Instant,
    cpu: Duration,
}

impl Clock {
    fn start() -> ResultType<Self> {
        Ok(Self {
            wall: Instant::now(),
            cpu: cpu_time()?,
        })
    }

    fn stop(&self, report: &mut Report) -> ResultType<()> {
        report.seconds = self.wall.elapsed().as_secs_f64();
        report.client_cpu_ms = cpu_time()?.saturating_sub(self.cpu).as_millis() as u64;
        Ok(())
    }
}

/// User and system time of this process, all threads.
#[cfg(unix)]
fn cpu_time() -> ResultType<Duration> {
    use hbb_common::libc;
    let mut usage = unsafe { std::mem::zeroed::<libc::rusage>() };
    if unsafe { libc::getrusage(libc::RUSAGE_SELF, &mut usage) } != 0 {
        return Err(io::Error::last_os_error()).context("getrusage failed");
    }
    let part = |t: libc::timeval| Duration::new(t.tv_sec as u64, t.tv_usec as u32 * 1000);
    Ok(part(usage.ru_utime) + part(usage.ru_stime))
}

/// User and system time of this process, all threads.
#[cfg(windows)]
fn cpu_time() -> ResultType<Duration> {
    use winapi::{
        shared::minwindef::FILETIME,
        um::processthreadsapi::{GetCurrentProcess, GetProcessTimes},
    };
    let zero = FILETIME {
        dwLowDateTime: 0,
        dwHighDateTime: 0,
    };
    let (mut created, mut exited, mut kernel, mut user) = (zero, zero, zero, zero);
    let ok = unsafe {
        GetProcessTimes(
            GetCurrentProcess(),
            &mut created,
            &mut exited,
            &mut kernel,
            &mut user,
        )
    };
    if ok == 0 {
        return Err(io::Error::last_os_error()).context("GetProcessTimes failed");
    }
    let ticks = |t: FILETIME| (u64::from(t.dwHighDateTime) << 32) | u64::from(t.dwLowDateTime);
    Ok(Duration::from_nanos((ticks(kernel) + ticks(user)) * 100))
}

/// The connection to the RustDesk host under test.
struct Host {
    stream: Stream,
    addr: SocketAddr,
    rx_bytes: u64,
    received: BTreeMap<&'static str, u64>,
}

impl Host {
    async fn connect(addr: &str) -> ResultType<Self> {
        let tcp = time::timeout(CONNECT_TIMEOUT, TcpStream::connect(addr))
            .await
            .map_err(|_| anyhow!("timed out"))
            .and_then(|res| res.map_err(Into::into))
            .with_context(|| format!("failed to connect to {addr}"))?;
        tcp.set_nodelay(true)?;
        let (addr, local_addr) = (tcp.peer_addr()?, tcp.local_addr()?);
        let mut stream = Stream::from(tcp, local_addr);
        stream.set_send_timeout(SEND_TIMEOUT_MS);
        Ok(Self {
            stream,
            addr,
            rx_bytes: 0,
            received: BTreeMap::new(),
        })
    }

    async fn send(&mut self, msg: &Message) -> ResultType<()> {
        self.stream
            .send(msg)
            .await
            .context("failed to send to the host")
    }

    /// Answers what the real client answers on its own and returns every other message. Not part
    /// of `next()` so that a `select!` only ever cancels the read, never an answer half sent.
    async fn accept(
        &mut self,
        received: Option<Result<BytesMut, io::Error>>,
    ) -> ResultType<Option<Message>> {
        let bytes = received
            .context("the host closed the connection")?
            .context("failed to receive from the host")?;
        self.rx_bytes += bytes.len() as u64;
        let msg = Message::parse_from_bytes(&bytes).context("malformed message from the host")?;
        *self.received.entry(kind(&msg)).or_default() += 1;
        match &msg.union {
            // The host drops a peer that says nothing for 30 s; a download sends nothing else.
            Some(message::Union::TestDelay(t)) if !t.from_client => {
                self.send(&msg).await?;
                Ok(None)
            }
            Some(message::Union::Misc(misc)) => match &misc.union {
                Some(misc::Union::CloseReason(reason)) => {
                    bail!("the host closed the session: {reason:?}")
                }
                _ => Ok(Some(msg)),
            },
            _ => Ok(Some(msg)),
        }
    }

    async fn next(&mut self, deadline: Instant, what: &str) -> ResultType<Message> {
        loop {
            let received = time::timeout_at(deadline, self.stream.next())
                .await
                .map_err(|_| anyhow!("timed out waiting for {what}"))?;
            let msg = self.accept(received).await;
            if let Some(msg) = msg.with_context(|| format!("while waiting for {what}"))? {
                return Ok(msg);
            }
        }
    }

    /// `Client::secure_connection` without its identity check: nothing vouches for the signing
    /// key of a host reached by IP, so this encrypts the connection but authenticates nobody.
    async fn key_exchange(&mut self, signed: &SignedId) -> ResultType<()> {
        let id_pk = signed
            .id
            .get(sign::SIGNATUREBYTES..)
            .context("the host's signed identity is too short")?;
        let id_pk = IdPk::parse_from_bytes(id_pk).context("malformed identity of the host")?;
        let their_pk =
            box_::PublicKey::from_slice(&id_pk.pk).context("wrong length of the host's key")?;
        let (our_pk, our_sk) = box_::gen_keypair();
        let key = secretbox::gen_key();
        let nonce = box_::Nonce([0u8; box_::NONCEBYTES]);
        let sealed_key = box_::seal(&key.0, &nonce, &their_pk, &our_sk);
        let picked = tcp::kx_version_for(id_pk.kx_version);
        let mut msg = Message::new();
        msg.set_public_key(PublicKey {
            asymmetric_value: our_pk.0.to_vec().into(),
            symmetric_value: sealed_key.into(),
            kx_version: picked,
            ..Default::default()
        });
        self.send(&msg).await?;
        self.stream.set_negotiated_key(
            key,
            true,
            &tcp::KxTranscript {
                initiator_pk: &our_pk.0,
                responder_pk: &id_pk.pk,
                advertised: id_pk.kx_version,
                picked,
            },
        )
    }

    /// `login` carries what depends on the session type: its scope and options.
    async fn login(
        &mut self,
        mut login: LoginRequest,
        password: &str,
        expect_secure: bool,
        limit: Duration,
    ) -> ResultType<PeerInfo> {
        let deadline = Instant::now() + limit;
        let hash = loop {
            match self.next(deadline, "the password challenge").await?.union {
                Some(message::Union::SignedId(signed)) => self.key_exchange(&signed).await?,
                Some(message::Union::Hash(hash)) => break hash,
                Some(message::Union::LoginResponse(res)) if res.has_error() => {
                    bail!("the host refused the connection: {}", res.error())
                }
                _ => {}
            }
        };
        if expect_secure && !self.stream.is_secured() {
            bail!("--expect-secure: the host did not start the key exchange");
        }
        // The host compares this with its own ID unless it is an IP address.
        login.username = self.addr.to_string();
        login.password = password_proof(password, &hash).into();
        login.my_id = "e2e-client".to_owned();
        login.my_name = "e2e-client".to_owned();
        login.my_platform = whoami::platform().to_string();
        login.session_id = rand::random();
        login.version = CLIENT_VERSION.to_owned();
        let mut msg = Message::new();
        msg.set_login_request(login);
        self.send(&msg).await?;

        let peer_info = loop {
            let msg = self.next(deadline, "the login response").await?;
            if let Some(message::Union::LoginResponse(mut res)) = msg.union {
                if res.has_error() {
                    bail!("the host refused the login: {}", res.error());
                }
                break res.take_peer_info();
            }
        };
        // An installed Windows host with several user sessions starts nothing before this.
        if let Some(sessions) = peer_info.windows_sessions.as_ref() {
            let mut misc = Misc::new();
            misc.set_selected_sid(sessions.current_sid);
            self.send(&misc_message(misc)).await?;
        }
        Ok(peer_info)
    }

    async fn download(
        &mut self,
        remote: &str,
        local: &Path,
        limits: &Limits,
        report: &mut Report,
    ) -> ResultType<()> {
        let id = fs::get_next_job_id();
        let mut job = TransferJob::new_write(
            id,
            JobType::Generic,
            remote.to_owned(),
            DataSource::FilePath(local.to_owned()),
            0,
            true,
            true,
            true,
        );
        self.send(&fs::new_send(
            id,
            JobType::Generic,
            remote.to_owned(),
            0,
            true,
        ))
        .await?;
        let mut clock = Clock::start()?;
        loop {
            let deadline = Instant::now() + limits.idle;
            let response = loop {
                let msg = self.next(deadline, "file data").await?;
                if let Some(message::Union::FileResponse(response)) = msg.union {
                    break response.union;
                }
            };
            match response {
                Some(file_response::Union::Dir(dir)) if dir.id == id => {
                    check_single_file(&dir.entries)?;
                    job.set_files(dir.entries)?;
                }
                Some(file_response::Union::Digest(digest)) if digest.id == id => {
                    job.set_digest(digest.file_size, digest.last_modified);
                    let confirm = send_from_start(&digest);
                    // A file already there has to be confirmed locally too, or the job refuses it.
                    if !matches!(
                        job.download_digest(false, &digest)?,
                        DigestCheckResult::NoSuchFile
                    ) {
                        job.confirm(&confirm).await;
                    }
                    clock = Clock::start()?;
                    self.send(&fs::new_send_confirm(confirm)).await?;
                }
                Some(file_response::Union::Block(block)) if block.id == id => {
                    job.write(block).await.context("failed to write the file")?;
                }
                Some(file_response::Union::Done(done)) if done.id == id => break,
                Some(file_response::Union::Error(err)) if err.id == id => {
                    bail!("the host failed to send the file: {}", err.error)
                }
                // The directory listing that follows every file-transfer login.
                _ => {}
            }
        }
        job.finish_download().context("failed to save the file")?;
        clock.stop(report)?;
        report.bytes = job.finished_size();
        if job.finished_size() != job.total_size() {
            bail!(
                "received {} bytes of {}",
                job.finished_size(),
                job.total_size()
            );
        }
        Ok(())
    }

    async fn upload(
        &mut self,
        local: &Path,
        remote: &str,
        limits: &Limits,
        report: &mut Report,
    ) -> ResultType<()> {
        let id = fs::get_next_job_id();
        let job = TransferJob::new_read(
            id,
            JobType::Generic,
            remote.to_owned(),
            DataSource::FilePath(local.to_owned()),
            0,
            true,
            false,
            true,
        )
        .with_context(|| format!("failed to read {}", local.display()))?;
        check_single_file(job.files())?;
        let total_size = job.total_size();
        let request = fs::new_receive(id, remote.to_owned(), 0, job.files().clone(), total_size);
        self.send(&request).await?;
        let mut jobs = vec![job];
        let mut clock = Clock::start()?;
        let mut confirmed = false;
        let mut deadline = Instant::now() + limits.idle;
        let mut tick = time::interval(BLOCK_INTERVAL);
        tick.set_missed_tick_behavior(time::MissedTickBehavior::Delay);
        loop {
            // False while the job waits for the host to accept the file, and after the last block.
            let sending = jobs
                .first()
                .map_or(false, |job| job.file_confirmed() || !job.file_is_waiting());
            let msg = tokio::select! {
                received = self.stream.next() => self.accept(received).await?,
                _ = tick.tick(), if sending => {
                    fs::handle_read_jobs(&mut jobs, &mut self.stream)
                        .await
                        .context("failed to send the file")?;
                    deadline = Instant::now() + limits.idle;
                    continue;
                }
                _ = time::sleep_until(deadline) => bail!(
                    "timed out waiting for the host to {} the file; its connection manager (--cm) \
                     does the writing, check that it runs",
                    if confirmed { "save" } else { "accept" }
                ),
            };
            let confirm = match msg.and_then(|msg| msg.union) {
                Some(message::Union::FileAction(action)) => match action.union {
                    Some(file_action::Union::SendConfirm(confirm)) => Some(confirm),
                    _ => None,
                },
                Some(message::Union::FileResponse(response)) => match response.union {
                    // The file exists on the host, which asks whether to overwrite it.
                    Some(file_response::Union::Digest(digest)) if digest.id == id => {
                        let confirm = send_from_start(&digest);
                        self.send(&fs::new_send_confirm(confirm.clone())).await?;
                        Some(confirm)
                    }
                    Some(file_response::Union::Done(done)) if done.id == id => break,
                    Some(file_response::Union::Error(err)) if err.id == id => {
                        bail!("the host failed to save the file: {}", err.error)
                    }
                    _ => None,
                },
                _ => None,
            };
            if let Some(confirm) = confirm {
                if let Some(job) = fs::get_job(confirm.id, &mut jobs) {
                    job.confirm(&confirm).await;
                    confirmed = true;
                    clock = Clock::start()?;
                }
            }
        }
        clock.stop(report)?;
        if !jobs.is_empty() {
            bail!("the host reported the file as saved before all of it was sent");
        }
        report.bytes = total_size;
        Ok(())
    }

    async fn session(
        &mut self,
        display: &DisplayInfo,
        limits: &Limits,
        report: &mut Report,
    ) -> ResultType<()> {
        let clock = Clock::start()?;
        let rx_bytes = self.rx_bytes;
        let result = self.exchange_input_and_video(display, limits, report).await;
        report.bytes = self.rx_bytes - rx_bytes;
        clock.stop(report)?;
        result
    }

    async fn exchange_input_and_video(
        &mut self,
        display: &DisplayInfo,
        limits: &Limits,
        report: &mut Report,
    ) -> ResultType<()> {
        let mut inputs = inputs(display).into_iter();
        let deadline = Instant::now() + limits.session;
        let mut last_frame = Instant::now();
        let mut acknowledged = false;
        let mut refreshes = 0;
        let mut tick = time::interval(INPUT_INTERVAL);
        tick.set_missed_tick_behavior(time::MissedTickBehavior::Delay);
        while !acknowledged || report.frames < limits.frames {
            let msg = tokio::select! {
                received = self.stream.next() => self.accept(received).await?,
                _ = tick.tick() => {
                    if let Some(input) = inputs.next() {
                        self.send(&input).await?;
                    } else if last_frame.elapsed() >= REFRESH_AFTER {
                        let mut misc = Misc::new();
                        misc.set_refresh_video(true);
                        self.send(&misc_message(misc)).await?;
                        refreshes += 1;
                        last_frame = Instant::now();
                    }
                    None
                }
                _ = time::sleep_until(deadline) => bail!(
                    "{} of {} video frames within {} s, input {}, {} refreshes requested",
                    report.frames,
                    limits.frames,
                    limits.session.as_secs(),
                    if acknowledged { "acknowledged" } else { "not acknowledged" },
                    refreshes
                ),
            };
            match msg.and_then(|msg| msg.union) {
                Some(message::Union::VideoFrame(_)) => {
                    report.frames += 1;
                    last_frame = Instant::now();
                }
                Some(message::Union::TestDelay(t)) if t.time == INPUT_BARRIER => {
                    acknowledged = true;
                }
                _ => {}
            }
        }
        eprintln!(
            "sent {MOUSE_MOVES} mouse moves, {} keys and a clipboard text, all read by the host; \
             {refreshes} video refreshes requested",
            TYPED_TEXT.len() + 1
        );
        Ok(())
    }

    /// Ends the session as the real client does and waits for the host to hang up, so that its
    /// work for this connection is over when the caller reads its CPU time.
    async fn close(mut self) {
        let mut misc = Misc::new();
        misc.set_close_reason(String::new());
        if self.send(&misc_message(misc)).await.is_err() {
            return;
        }
        let hung_up = time::timeout(CLOSE_TIMEOUT, async {
            while let Some(Ok(_)) = self.stream.next().await {}
        });
        if hung_up.await.is_err() {
            eprintln!("the host kept the connection open after the close message");
        }
    }
}

fn kind(msg: &Message) -> &'static str {
    match &msg.union {
        Some(message::Union::VideoFrame(_)) => "video_frame",
        Some(message::Union::AudioFrame(_)) => "audio_frame",
        Some(message::Union::CursorData(_)) => "cursor_data",
        Some(message::Union::CursorId(_)) => "cursor_id",
        Some(message::Union::CursorPosition(_)) => "cursor_position",
        Some(message::Union::Clipboard(_) | message::Union::MultiClipboards(_)) => "clipboard",
        Some(message::Union::TestDelay(_)) => "test_delay",
        Some(message::Union::FileResponse(_)) => "file_response",
        Some(message::Union::FileAction(_)) => "file_action",
        Some(message::Union::MessageBox(_)) => "message_box",
        Some(message::Union::Misc(_)) => "misc",
        _ => "other",
    }
}

fn misc_message(misc: Misc) -> Message {
    let mut msg = Message::new();
    msg.set_misc(misc);
    msg
}

/// As `handle_hash` in src/client.rs computes it and `verify_h1` on the host checks it.
fn password_proof(password: &str, hash: &Hash) -> Vec<u8> {
    let mut hasher = Sha256::new();
    hasher.update(password);
    hasher.update(&hash.salt);
    let h1 = hasher.finalize();
    let mut hasher = Sha256::new();
    hasher.update(h1);
    hasher.update(&hash.challenge);
    hasher.finalize().to_vec()
}

fn check_single_file(files: &[FileEntry]) -> ResultType<()> {
    // The path itself names a single file, so its entry has no name.
    if files.len() != 1 || !files[0].name.is_empty() {
        bail!("the source path is not a single file");
    }
    Ok(())
}

fn send_from_start(digest: &FileTransferDigest) -> FileTransferSendConfirmRequest {
    FileTransferSendConfirmRequest {
        id: digest.id,
        file_num: digest.file_num,
        union: Some(file_transfer_send_confirm_request::Union::OffsetBlk(0)),
        ..Default::default()
    }
}

/// Where the pointer rests after the last mouse move.
fn final_pointer(display: &DisplayInfo) -> (i32, i32) {
    (
        display.x + display.width / 4,
        display.y + display.height / 4,
    )
}

/// Mouse moves, a typed line and a clipboard text, then the message the host echoes once it has
/// read all of them.
fn inputs(display: &DisplayInfo) -> Vec<Message> {
    let mut messages = Vec::new();
    let (x, y) = final_pointer(display);
    for left in (0..MOUSE_MOVES).rev() {
        let mut msg = Message::new();
        // The mask 0 is a plain move without buttons.
        msg.set_mouse_event(MouseEvent {
            x: x + left * display.width / (2 * MOUSE_MOVES),
            y: y + left * display.height / (2 * MOUSE_MOVES),
            ..Default::default()
        });
        messages.push(msg);
    }
    let keys = TYPED_TEXT
        .chars()
        .map(|c| key_event::Union::Chr(c as u32))
        .chain([key_event::Union::ControlKey(ControlKey::Return.into())]);
    for key in keys {
        let mut msg = Message::new();
        msg.set_key_event(KeyEvent {
            press: true,
            mode: KeyboardMode::Legacy.into(),
            union: Some(key),
            ..Default::default()
        });
        messages.push(msg);
    }
    let mut msg = Message::new();
    msg.set_clipboard(Clipboard {
        content: CLIPBOARD_TEXT.into(),
        format: ClipboardFormat::Text.into(),
        ..Default::default()
    });
    messages.push(msg);
    let mut msg = Message::new();
    msg.set_test_delay(TestDelay {
        time: INPUT_BARRIER,
        from_client: true,
        ..Default::default()
    });
    messages.push(msg);
    messages
}

fn session_options() -> OptionMessage {
    OptionMessage {
        image_quality: ImageQuality::Best.into(),
        show_remote_cursor: BoolOption::Yes.into(),
        disable_audio: BoolOption::Yes.into(),
        // The one codec every host encodes in software.
        supported_decoding: Some(SupportedDecoding {
            ability_vp9: 1,
            ..Default::default()
        })
        .into(),
        ..Default::default()
    }
}

fn sha256_file(path: &Path) -> ResultType<String> {
    let mut file = std::fs::File::open(path)?;
    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; 1 << 20];
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(format!("{:x}", hasher.finalize()))
}

async fn work(
    host: &mut Host,
    args: &Args,
    password: &str,
    limits: &Limits,
    report: &mut Report,
) -> ResultType<()> {
    let mut login = LoginRequest::new();
    if args.mode == Mode::Session {
        login.option = Some(session_options()).into();
    } else {
        login.set_file_transfer(FileTransfer::new());
    }
    let peer = host
        .login(login, password, args.expect_secure, limits.login)
        .await?;
    report.peer_version = peer.version.clone();
    match args.mode {
        Mode::Download => {
            host.download(&args.remote, &args.local, limits, report)
                .await
        }
        Mode::Upload => {
            host.upload(&args.local, &args.remote, limits, report)
                .await
        }
        Mode::Session => {
            let display = peer
                .displays
                .get(peer.current_display as usize)
                .context("the host reported no display")?;
            host.session(display, limits, report).await
        }
    }
}

async fn run(
    args: &Args,
    password: &str,
    limits: &Limits,
    report: &mut Report,
) -> ResultType<()> {
    sodiumoxide::init().map_err(|_| anyhow!("failed to initialize libsodium"))?;
    let mut host = Host::connect(&args.addr).await?;
    let result = work(&mut host, args, password, limits, report).await;
    report.secured = host.stream.is_secured();
    eprintln!("messages received: {:?}", host.received);
    host.close().await;
    result?;
    if args.mode != Mode::Session {
        report.sha256_local = sha256_file(&args.local)
            .with_context(|| format!("failed to hash {}", args.local.display()))?;
    }
    Ok(())
}

fn run_blocking(args: &Args, report: &mut Report) -> ResultType<()> {
    let password = std::env::var("E2E_PASSWORD")
        .ok()
        .filter(|password| !password.is_empty())
        .context("E2E_PASSWORD is not set")?;
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()?
        .block_on(run(args, &password, &Limits::default(), report))
}

fn main() -> ExitCode {
    let args = match Args::parse(std::env::args().skip(1)) {
        Ok(args) => args,
        Err(err) => {
            eprintln!("{err:#}\n{USAGE}");
            return ExitCode::from(2);
        }
    };
    let mut report = Report::default();
    let result = run_blocking(&args, &mut report);
    let succeeded = result.is_ok();
    let json = report.to_json(args.mode, result.err().map(|err| format!("{err:#}")));
    println!("{json}");
    if let Err(err) = std::fs::write(&args.out, format!("{json:#}\n")) {
        eprintln!("failed to write {}: {err}", args.out.display());
        return ExitCode::FAILURE;
    }
    if succeeded {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}
