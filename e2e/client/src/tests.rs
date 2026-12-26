//! The client against an in-process host over loopback TCP. The fake host answers in the order of
//! src/server/connection.rs and src/ui_cm_interface.rs and runs the same `base::fs` jobs.

use super::*;
use hbb_common::{
    protobuf::MessageField,
    tokio::{net::TcpListener, task::JoinHandle},
};

const PASSWORD: &str = "correct horse battery staple";
const HOST_VERSION: &str = "9.8.7";

#[derive(Clone, Copy, Default)]
struct FakeHost {
    secure: bool,
    /// Accepts the connection and never says anything.
    silent: bool,
    /// Video frames to send without being asked for a refresh.
    frames: u64,
    frames_per_refresh: u64,
}

#[derive(Default)]
struct Seen {
    login: Option<LoginRequest>,
    inputs: Vec<message::Union>,
    answered_test_delay: bool,
    closed: bool,
}

impl FakeHost {
    async fn start(self) -> (String, JoinHandle<ResultType<Seen>>) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap().to_string();
        let task = tokio::spawn(async move {
            let (stream, addr) = listener.accept().await?;
            self.serve(Stream::from(stream, addr)).await
        });
        (addr, task)
    }

    async fn serve(self, mut stream: Stream) -> ResultType<Seen> {
        let mut seen = Seen::default();
        if self.silent {
            while let Some(Ok(_)) = stream.next().await {}
            return Ok(seen);
        }
        if self.secure {
            identity_handshake(&mut stream).await?;
        }
        let hash = Hash {
            salt: "salt".to_owned(),
            challenge: "challenge".to_owned(),
            ..Default::default()
        };
        let mut msg = Message::new();
        msg.set_hash(hash.clone());
        stream.send(&msg).await?;
        let mut msg = Message::new();
        msg.set_test_delay(TestDelay::new());
        stream.send(&msg).await?;

        let mut read_jobs = Vec::new();
        let mut write_jobs = Vec::new();
        let mut frames = 0;
        let mut tick = time::interval(Duration::from_millis(1));
        loop {
            let bytes = tokio::select! {
                received = stream.next() => match received {
                    Some(bytes) => bytes?,
                    None => break,
                },
                _ = tick.tick() => {
                    fs::handle_read_jobs(&mut read_jobs, &mut stream).await?;
                    if frames > 0 {
                        frames -= 1;
                        let mut msg = Message::new();
                        msg.set_video_frame(VideoFrame::new());
                        stream.send(&msg).await?;
                    }
                    continue;
                }
            };
            match Message::parse_from_bytes(&bytes)?.union {
                Some(message::Union::LoginRequest(login)) => {
                    let mut res = LoginResponse::new();
                    // `verify_h1` and the address check of src/server/connection.rs.
                    let h1 = Sha256::digest(format!("{PASSWORD}{}", hash.salt));
                    let proof = Sha256::digest([&h1[..], hash.challenge.as_bytes()].concat());
                    if !hbb_common::is_ip_str(&login.username) {
                        res.set_error("Offline".to_owned());
                    } else if login.password[..] != proof[..] {
                        res.set_error("Wrong Password".to_owned());
                    } else {
                        res.set_peer_info(peer_info());
                    }
                    let accepted = res.has_peer_info();
                    let mut msg = Message::new();
                    msg.set_login_response(res);
                    stream.send(&msg).await?;
                    if accepted && login.has_file_transfer() {
                        stream.send(&fs::new_dir(0, "home".to_owned(), Vec::new())).await?;
                    } else if accepted {
                        frames = self.frames;
                    }
                    seen.login = Some(login);
                }
                Some(message::Union::TestDelay(delay)) => {
                    if delay.from_client {
                        let mut msg = Message::new();
                        msg.set_test_delay(delay);
                        stream.send(&msg).await?;
                    } else {
                        seen.answered_test_delay = true;
                    }
                }
                Some(message::Union::Misc(misc)) => match misc.union {
                    Some(misc::Union::CloseReason(_)) => {
                        seen.closed = true;
                        break;
                    }
                    Some(misc::Union::RefreshVideo(true)) => frames += self.frames_per_refresh,
                    _ => {}
                },
                Some(message::Union::FileAction(action)) => match action.union {
                    Some(file_action::Union::Send(send)) => {
                        let source = DataSource::FilePath(PathBuf::from(&send.path));
                        match TransferJob::new_read(
                            send.id,
                            JobType::Generic,
                            String::new(),
                            source,
                            send.file_num,
                            send.include_hidden,
                            false,
                            true,
                        ) {
                            Ok(job) => {
                                let files = job.files().clone();
                                stream.send(&fs::new_dir(send.id, send.path, files)).await?;
                                read_jobs.push(job);
                            }
                            Err(err) => stream.send(&fs::new_error(send.id, err, 0)).await?,
                        }
                    }
                    Some(file_action::Union::Receive(receive)) => write_jobs.push(
                        TransferJob::new_write(
                            receive.id,
                            JobType::Generic,
                            String::new(),
                            DataSource::FilePath(PathBuf::from(&receive.path)),
                            receive.file_num,
                            false,
                            false,
                            true,
                        )
                        .with_files(receive.files)?,
                    ),
                    Some(file_action::Union::SendConfirm(confirm)) => {
                        if let Some(job) = fs::get_job(confirm.id, &mut read_jobs) {
                            job.confirm(&confirm).await;
                        } else if let Some(job) = fs::get_job(confirm.id, &mut write_jobs) {
                            job.confirm(&confirm).await;
                        }
                    }
                    _ => {}
                },
                Some(message::Union::FileResponse(response)) => match response.union {
                    Some(file_response::Union::Digest(digest)) => {
                        let job = fs::get_job(digest.id, &mut write_jobs).unwrap();
                        let DataSource::FilePath(path) = &job.data_source else {
                            bail!("not a file")
                        };
                        let path = path.to_string_lossy().to_string();
                        job.set_digest(digest.file_size, digest.last_modified);
                        let msg = match fs::is_write_need_confirmation(false, &path, &digest)? {
                            DigestCheckResult::NeedConfirm(mut digest) => {
                                digest.is_upload = true;
                                let mut response = FileResponse::new();
                                response.set_digest(digest);
                                let mut msg = Message::new();
                                msg.set_file_response(response);
                                msg
                            }
                            _ => fs::new_send_confirm(send_from_start(&digest)),
                        };
                        stream.send(&msg).await?;
                    }
                    Some(file_response::Union::Block(block)) => {
                        let job = fs::get_job(block.id, &mut write_jobs).unwrap();
                        job.write(block).await?;
                    }
                    Some(file_response::Union::Done(done)) => {
                        let job = fs::remove_job(done.id, &mut write_jobs).unwrap();
                        job.finish_upload_file()?;
                        stream.send(&fs::new_done(done.id, done.file_num)).await?;
                    }
                    _ => {}
                },
                Some(input) => seen.inputs.push(input),
                None => {}
            }
        }
        Ok(seen)
    }
}

/// The host's half of the key exchange, as in src/server.rs.
async fn identity_handshake(stream: &mut Stream) -> ResultType<()> {
    let (_, sign_sk) = sign::gen_keypair();
    let (our_pk, our_sk) = box_::gen_keypair();
    let id_pk = IdPk {
        id: "host".to_owned(),
        pk: our_pk.0.to_vec().into(),
        kx_version: tcp::KX_VERSION_LATEST,
        ..Default::default()
    };
    let mut msg = Message::new();
    msg.set_signed_id(SignedId {
        id: sign::sign(&id_pk.write_to_bytes()?, &sign_sk).into(),
        ..Default::default()
    });
    stream.send(&msg).await?;
    let reply = stream.next().await.context("no reply")??;
    let reply = Message::parse_from_bytes(&reply)?;
    let their = reply.public_key();
    let key = tcp::Encrypt::decode(&their.symmetric_value, &their.asymmetric_value, &our_sk)?;
    stream.set_negotiated_key(
        key,
        false,
        &tcp::KxTranscript {
            initiator_pk: &their.asymmetric_value,
            responder_pk: &our_pk.0,
            advertised: tcp::KX_VERSION_LATEST,
            picked: their.kx_version,
        },
    )
}

fn display() -> DisplayInfo {
    DisplayInfo {
        x: -100,
        y: 40,
        width: 800,
        height: 600,
        ..Default::default()
    }
}

fn peer_info() -> PeerInfo {
    PeerInfo {
        version: HOST_VERSION.to_owned(),
        displays: vec![display()],
        ..Default::default()
    }
}

fn limits() -> Limits {
    Limits {
        login: Duration::from_secs(20),
        idle: Duration::from_secs(20),
        session: Duration::from_secs(20),
        frames: 100,
    }
}

/// A directory of its own for each test, removed when the test ends.
struct TestDir(PathBuf);

impl TestDir {
    fn new(name: &str) -> Self {
        let dir = std::env::temp_dir().join(format!("e2e-client-{name}-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        Self(dir)
    }

    fn file(&self, name: &str, content: &[u8]) -> PathBuf {
        let path = self.0.join(name);
        std::fs::write(&path, content).unwrap();
        path
    }
}

impl Drop for TestDir {
    fn drop(&mut self) {
        std::fs::remove_dir_all(&self.0).ok();
    }
}

/// Several blocks and an incomplete last one.
fn random_payload() -> Vec<u8> {
    let mut payload = vec![0u8; 10 * 128 * 1024 + 4321];
    rand::RngCore::fill_bytes(&mut rand::thread_rng(), &mut payload);
    payload
}

fn args(mode: Mode, addr: String, remote: &Path, local: &Path) -> Args {
    Args {
        addr,
        mode,
        remote: remote.to_string_lossy().to_string(),
        local: local.to_owned(),
        out: PathBuf::new(),
        expect_secure: false,
    }
}

fn session_args(addr: String) -> Args {
    args(Mode::Session, addr, Path::new(""), Path::new(""))
}

#[tokio::test]
async fn download_replaces_the_local_file() {
    for secure in [false, true] {
        let dir = TestDir::new(&format!("download-{secure}"));
        let payload = random_payload();
        let remote = dir.file("remote.zip", &payload);
        let local = dir.file("local.zip", b"stale");
        let host = FakeHost {
            secure,
            ..Default::default()
        };
        let (addr, task) = host.start().await;
        let mut args = args(Mode::Download, addr, &remote, &local);
        args.expect_secure = secure;
        let mut report = Report::default();
        run(&args, PASSWORD, &limits(), &mut report).await.unwrap();

        assert_eq!(std::fs::read(&local).unwrap(), payload);
        assert_eq!(report.bytes, payload.len() as u64);
        assert_eq!(report.sha256_local, format!("{:x}", Sha256::digest(&payload)));
        assert_eq!(report.peer_version, HOST_VERSION);
        assert_eq!(report.secured, secure);
        assert!(report.seconds > 0.0);
        let seen = task.await.unwrap().unwrap();
        assert!(seen.answered_test_delay && seen.closed);
    }
}

#[tokio::test]
async fn upload_creates_and_replaces_the_remote_file() {
    for (secure, stale) in [(false, false), (true, true)] {
        let dir = TestDir::new(&format!("upload-{secure}"));
        let payload = random_payload();
        let local = dir.file("local.zip", &payload);
        let remote = dir.0.join("remote.zip");
        if stale {
            dir.file("remote.zip", b"stale");
        }
        let host = FakeHost {
            secure,
            ..Default::default()
        };
        let (addr, task) = host.start().await;
        let args = args(Mode::Upload, addr, &remote, &local);
        let mut report = Report::default();
        run(&args, PASSWORD, &limits(), &mut report).await.unwrap();

        assert_eq!(std::fs::read(&remote).unwrap(), payload);
        assert_eq!(report.bytes, payload.len() as u64);
        assert_eq!(report.sha256_local, format!("{:x}", Sha256::digest(&payload)));
        assert_eq!(report.secured, secure);
        assert!(task.await.unwrap().unwrap().closed);
    }
}

#[tokio::test]
async fn download_reports_the_error_of_the_host() {
    let dir = TestDir::new("missing");
    let (addr, _task) = FakeHost::default().start().await;
    let args = args(
        Mode::Download,
        addr,
        &dir.0.join("missing"),
        &dir.0.join("local"),
    );
    let err = run(&args, PASSWORD, &limits(), &mut Report::default())
        .await
        .unwrap_err();
    assert!(format!("{err:#}").contains("Not exists"), "{err:#}");
}

#[tokio::test]
async fn wrong_password_fails_and_is_not_reported() {
    let (addr, _task) = FakeHost::default().start().await;
    let wrong = "not the password";
    let mut report = Report::default();
    let err = run(&session_args(addr), wrong, &limits(), &mut report)
        .await
        .unwrap_err();
    let json = report.to_json(Mode::Session, Some(format!("{err:#}")));
    assert!(json["error"].as_str().unwrap().contains("Wrong Password"));
    assert_eq!(json["ok"], false);
    assert!(!json.to_string().contains(wrong));
}

#[tokio::test]
async fn session_delivers_input_and_counts_frames() {
    let host = FakeHost {
        frames: 120,
        ..Default::default()
    };
    let (addr, task) = host.start().await;
    let mut report = Report::default();
    run(&session_args(addr), PASSWORD, &limits(), &mut report)
        .await
        .unwrap();
    assert!(report.frames >= 100, "{report:?}");

    let seen = task.await.unwrap().unwrap();
    let mut pointer = None;
    let mut typed = String::new();
    let mut clipboard = None;
    for input in seen.inputs {
        match input {
            message::Union::MouseEvent(event) => pointer = Some((event.x, event.y)),
            message::Union::KeyEvent(event) => match event.union {
                Some(key_event::Union::Chr(c)) => typed.push(char::from_u32(c).unwrap()),
                Some(key_event::Union::ControlKey(_)) => typed.push('\n'),
                other => panic!("unexpected key {other:?}"),
            },
            message::Union::Clipboard(cb) => clipboard = Some(cb.content),
            other => panic!("unexpected input {other:?}"),
        }
    }
    assert_eq!(pointer, Some((100, 190)));
    assert_eq!(typed, format!("{TYPED_TEXT}\n"));
    assert_eq!(clipboard.as_deref(), Some(CLIPBOARD_TEXT.as_bytes()));
    let login = seen.login.unwrap();
    assert!(login.union.is_none());
    assert_ne!(login.option, MessageField::none());
}

#[tokio::test]
async fn session_asks_a_still_screen_for_more_frames() {
    let host = FakeHost {
        frames: 5,
        frames_per_refresh: 100,
        ..Default::default()
    };
    let (addr, _task) = host.start().await;
    let mut report = Report::default();
    run(&session_args(addr), PASSWORD, &limits(), &mut report)
        .await
        .unwrap();
    assert!(report.frames >= 100, "{report:?}");
}

#[tokio::test]
async fn session_without_enough_frames_fails() {
    let host = FakeHost {
        frames: 5,
        ..Default::default()
    };
    let (addr, _task) = host.start().await;
    let limits = Limits {
        session: Duration::from_secs(4),
        ..limits()
    };
    let mut report = Report::default();
    let err = run(&session_args(addr), PASSWORD, &limits, &mut report)
        .await
        .unwrap_err();
    assert!(format!("{err:#}").contains("5 of 100 video frames"), "{err:#}");
    assert_eq!(report.frames, 5);
}

#[tokio::test]
async fn silent_host_times_out() {
    let host = FakeHost {
        silent: true,
        ..Default::default()
    };
    let (addr, _task) = host.start().await;
    let limits = Limits {
        login: Duration::from_millis(200),
        ..limits()
    };
    let err = run(&session_args(addr), PASSWORD, &limits, &mut Report::default())
        .await
        .unwrap_err();
    assert!(format!("{err:#}").contains("timed out"), "{err:#}");
}

#[tokio::test]
async fn expect_secure_stops_before_the_login_on_a_plain_connection() {
    let (addr, task) = FakeHost::default().start().await;
    let mut args = session_args(addr);
    args.expect_secure = true;
    let err = run(&args, PASSWORD, &limits(), &mut Report::default())
        .await
        .unwrap_err();
    assert!(format!("{err:#}").contains("--expect-secure"), "{err:#}");
    assert!(task.await.unwrap().unwrap().login.is_none());
}

#[test]
fn arguments() {
    let parse = |args: &str| Args::parse(args.split_whitespace().map(str::to_owned));
    let args = parse("--addr 127.0.0.1:21118 --mode session --out o.json").unwrap();
    assert_eq!(args.mode, Mode::Session);
    assert!(!args.expect_secure);
    let args = parse(
        "--addr 127.0.0.1:21118 --mode upload --remote r --local l --out o --expect-secure",
    )
    .unwrap();
    assert_eq!((args.remote.as_str(), args.expect_secure), ("r", true));
    assert!(parse("--addr 127.0.0.1:21118 --mode download --out o.json").is_err());
    assert!(parse("--addr 127.0.0.1:21118 --mode session").is_err());
    assert!(parse("--mode session --out o --password x").is_err());
}
