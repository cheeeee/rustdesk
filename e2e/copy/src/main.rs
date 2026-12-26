// Appending a payload as BytesCodec::encode does, best of 300, with the compiler of the release.
use bytes::{Bytes, BytesMut};
use std::time::Instant;
#[inline(never)] fn before(b: &mut BytesMut, d: Bytes) { b.extend(d); }
#[inline(never)] fn after(b: &mut BytesMut, d: Bytes) { b.extend_from_slice(&d); }
fn main() {
    for kib in [5usize, 40, 128, 2048] {
        let d = Bytes::from((0..kib * 1024).map(|i| (i * 31) as u8).collect::<Vec<_>>());
        let run = |f: fn(&mut BytesMut, Bytes)| { let mut b = BytesMut::with_capacity(d.len() + 64); let mut best = f64::MAX;
            for _ in 0..300 { b.clear(); let c = d.clone(); let t = Instant::now(); f(&mut b, c); best = best.min(t.elapsed().as_secs_f64()); assert_eq!(b.len(), d.len()); }
            assert!(b[..] == d[..]); best * 1e9 / d.len() as f64 };
        let (x, y) = (run(before), run(after));
        println!("COPY {} {kib} KiB: extend {x:.2} ns/B, extend_from_slice {y:.3} ns/B, x{:.0}", std::env::args().nth(1).unwrap_or_default(), x / y);
    }
}
