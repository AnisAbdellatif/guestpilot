//! `--session`: the HTTPS server, running as SYSTEM in the user's session.

use std::convert::Infallible;
use std::net::{IpAddr, SocketAddr};
use std::path::Path;
use std::sync::Arc;
use std::time::Duration;

use bytes::Bytes;
#[cfg(windows)]
use desktop_kit::system::desktop;
use http_body_util::{BodyExt, Full, LengthLimitError, Limited};
use hyper::body::Incoming;
use hyper::header::AUTHORIZATION;
use hyper::server::conn::http1;
use hyper::service::service_fn;
use hyper::{Request, Response};
use hyper_util::rt::{TokioIo, TokioTimer};
use rustls::ServerConfig;
use tokio::net::TcpListener;
use tokio::sync::Semaphore;
use tokio_rustls::TlsAcceptor;
#[cfg(windows)]
use windows::core::w;
#[cfg(windows)]
use windows::Win32::Foundation::{GetLastError, ERROR_ALREADY_EXISTS};
#[cfg(windows)]
use windows::Win32::System::Threading::CreateMutexW;

use crate::api::{self, ApiErr};
use crate::{auth, router, tls};

const ADDR: &str = "0.0.0.0:47123";
#[cfg(windows)]
const TOKEN_PATH: &str = r"C:\ProgramData\utm-mcp\token";
#[cfg(target_os = "linux")]
const TOKEN_PATH: &str = "/var/lib/utm-mcp/token";

const MAX_INFLIGHT: usize = 64;

#[cfg(target_os = "macos")]
pub(crate) fn token_path() -> String {
    format!(
        "{}/Library/Application Support/utm-mcp/token",
        std::env::var("HOME").unwrap_or_default()
    )
}
#[cfg(not(target_os = "macos"))]
pub(crate) fn token_path() -> String {
    TOKEN_PATH.into()
}

#[derive(Clone, Copy)]
struct Opts {
    addr: SocketAddr,
    header_timeout: Duration,
    body_timeout: Duration,
    tls_timeout: Duration,
    max_conns: usize,
    max_inflight: usize,
    host_only: bool,
}

impl Default for Opts {
    fn default() -> Self {
        Self {
            addr: ADDR.parse().expect("valid ADDR"),
            header_timeout: Duration::from_secs(10),
            body_timeout: Duration::from_secs(30),
            tls_timeout: Duration::from_secs(10),
            max_conns: 128,
            max_inflight: MAX_INFLIGHT,
            host_only: true,
        }
    }
}

/// Only the host, reaching us over the VM network, may connect (lead 9).
fn host_peer(ip: IpAddr) -> bool {
    let ip = match ip {
        IpAddr::V6(v6) => v6.to_ipv4_mapped().map_or(IpAddr::V6(v6), IpAddr::V4),
        v4 => v4,
    };
    if ip.is_loopback() || ip.is_unspecified() {
        return false;
    }
    std::net::UdpSocket::bind((ip, 0)).is_err()
}

/// The previous child may still hold the port for a moment after a restart.
async fn bind(addr: SocketAddr) -> Option<TcpListener> {
    let deadline = tokio::time::Instant::now() + Duration::from_secs(10);
    loop {
        match TcpListener::bind(addr).await {
            Ok(listener) => return Some(listener),
            Err(_) if tokio::time::Instant::now() < deadline => {
                tokio::time::sleep(Duration::from_millis(250)).await;
            }
            Err(_) => return None,
        }
    }
}

pub fn run() {
    // Missing grants make macOS show its permission prompts here, in the user's session, for the user to confirm.
    #[cfg(target_os = "macos")]
    {
        desktop_kit::input::request_trust();
        desktop_kit::capture::request();
    }
    // Without this Windows hands us scaled-down coordinates; physical pixels match the VM's framebuffer.
    #[cfg(windows)]
    desktop_kit::display::set_dpi_aware();
    #[cfg(windows)]
    let _instance = match unsafe { CreateMutexW(None, true, w!("Global\\utm-helper")) } {
        Ok(h) if unsafe { GetLastError() } != ERROR_ALREADY_EXISTS => h,
        Ok(_) => return,
        Err(_) => std::process::exit(1),
    };
    let tok_path = token_path();
    let token: Arc<str> = match std::fs::read_to_string(&tok_path) {
        Ok(t) if !t.trim().is_empty() => t.trim().into(),
        _ => std::process::exit(1),
    };
    let Some(cert_dir) = Path::new(&tok_path).parent() else {
        std::process::exit(1);
    };
    let Ok(tls) = tls::load_or_create(cert_dir) else {
        std::process::exit(1);
    };
    let Ok(rt) = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()
    else {
        std::process::exit(1);
    };
    let opts = Opts::default();
    rt.block_on(async move {
        let Some(listener) = bind(opts.addr).await else {
            std::process::exit(1);
        };
        serve(listener, tls, token, opts).await;
    });
}

async fn serve(listener: TcpListener, tls: Arc<ServerConfig>, token: Arc<str>, opts: Opts) {
    let conns = Arc::new(Semaphore::new(opts.max_conns));
    let inflight = Arc::new(Semaphore::new(opts.max_inflight));
    let acceptor = TlsAcceptor::from(tls);
    loop {
        let (stream, peer) = match listener.accept().await {
            Ok(conn) => conn,
            Err(_) => {
                tokio::time::sleep(Duration::from_millis(100)).await;
                continue;
            }
        };
        if opts.host_only && !host_peer(peer.ip()) {
            continue;
        }
        let Ok(conn_permit) = conns.clone().try_acquire_owned() else {
            continue;
        };
        let acceptor = acceptor.clone();
        let token = token.clone();
        let inflight = inflight.clone();
        tokio::spawn(async move {
            let _conn_permit = conn_permit;
            let Ok(Ok(tls_stream)) =
                tokio::time::timeout(opts.tls_timeout, acceptor.accept(stream)).await
            else {
                return;
            };
            let svc = service_fn(move |req| {
                handle(req, token.clone(), inflight.clone(), opts.body_timeout)
            });
            let _ = http1::Builder::new()
                .timer(TokioTimer::new())
                .header_read_timeout(opts.header_timeout)
                .max_buf_size(16 * 1024)
                .keep_alive(true)
                .serve_connection(TokioIo::new(tls_stream), svc)
                .await;
        });
    }
}

async fn handle(
    req: Request<Incoming>,
    token: Arc<str>,
    inflight: Arc<Semaphore>,
    body_timeout: Duration,
) -> Result<Response<Full<Bytes>>, Infallible> {
    let auth = req
        .headers()
        .get(AUTHORIZATION)
        .and_then(|v| v.to_str().ok());
    if !auth::bearer_ok(auth, &token) {
        return Ok(api::response(Err(ApiErr::msg(401, "unauthorized"))));
    }
    let (parts, body) = req.into_parts();
    let url = parts.uri.path_and_query().map_or_else(
        || parts.uri.path().to_string(),
        |pq| pq.as_str().to_string(),
    );
    let body = match tokio::time::timeout(body_timeout, Limited::new(body, api::MAX_BODY).collect())
        .await
    {
        Ok(Ok(collected)) => collected.to_bytes(),
        Ok(Err(e)) if e.is::<LengthLimitError>() => {
            return Ok(api::response(Err(ApiErr::msg(413, "body too large"))));
        }
        Ok(Err(e)) => {
            return Ok(api::response(Err(api::bad(format!(
                "cannot read the body: {e}"
            )))));
        }
        Err(_) => return Ok(api::response(Err(api::bad("body read timeout")))),
    };
    let Ok(permit) = inflight.try_acquire_owned() else {
        return Ok(api::response(Err(ApiErr::msg(503, "busy"))));
    };
    let req = api::Req {
        method: parts.method,
        url,
        body,
    };
    let (tx, rx) = tokio::sync::oneshot::channel();
    if std::thread::Builder::new()
        .spawn(move || {
            let _p = permit;
            #[cfg(windows)]
            let _com = {
                let attached = if api::split_url(&req.url).0 == "/clipboard" {
                    desktop::attach_default()
                } else {
                    desktop::attach_input()
                };
                match attached {
                    Ok(_) => router::Com::init(),
                    Err(e) => {
                        let _ = tx.send(api::response(Err(api::fail(e))));
                        return;
                    }
                }
            };
            let r = router::route(&req);
            let _ = tx.send(api::response(r));
        })
        .is_err()
    {
        return Ok(api::response(Err(ApiErr::msg(503, "busy"))));
    }
    Ok(rx
        .await
        .unwrap_or_else(|_| api::response(Err(api::fail("worker stopped")))))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::future::poll_fn;
    use std::path::PathBuf;
    use std::pin::Pin;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use tokio::io::{AsyncRead, AsyncWrite, ReadBuf};
    use tokio::net::TcpStream;
    use tokio_rustls::client::TlsStream;
    use tokio_rustls::TlsConnector;

    static NEXT_DIR: AtomicUsize = AtomicUsize::new(0);

    struct TempDir(PathBuf);

    impl TempDir {
        fn new(tag: &str) -> Self {
            let n = NEXT_DIR.fetch_add(1, Ordering::Relaxed);
            let dir =
                std::env::temp_dir().join(format!("utm-server-{tag}-{}-{n}", std::process::id()));
            let _ = std::fs::remove_dir_all(&dir);
            std::fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    #[derive(Debug)]
    struct AcceptAnyCert;

    impl rustls::client::danger::ServerCertVerifier for AcceptAnyCert {
        fn verify_server_cert(
            &self,
            _end_entity: &rustls::pki_types::CertificateDer<'_>,
            _intermediates: &[rustls::pki_types::CertificateDer<'_>],
            _server_name: &rustls::pki_types::ServerName<'_>,
            _ocsp_response: &[u8],
            _now: rustls::pki_types::UnixTime,
        ) -> Result<rustls::client::danger::ServerCertVerified, rustls::Error> {
            Ok(rustls::client::danger::ServerCertVerified::assertion())
        }

        fn verify_tls12_signature(
            &self,
            _message: &[u8],
            _cert: &rustls::pki_types::CertificateDer<'_>,
            _dss: &rustls::DigitallySignedStruct,
        ) -> Result<rustls::client::danger::HandshakeSignatureValid, rustls::Error> {
            Ok(rustls::client::danger::HandshakeSignatureValid::assertion())
        }

        fn verify_tls13_signature(
            &self,
            _message: &[u8],
            _cert: &rustls::pki_types::CertificateDer<'_>,
            _dss: &rustls::DigitallySignedStruct,
        ) -> Result<rustls::client::danger::HandshakeSignatureValid, rustls::Error> {
            Ok(rustls::client::danger::HandshakeSignatureValid::assertion())
        }

        fn supported_verify_schemes(&self) -> Vec<rustls::SignatureScheme> {
            tls::provider()
                .signature_verification_algorithms
                .supported_schemes()
        }
    }

    fn test_opts(max_inflight: usize) -> Opts {
        Opts {
            addr: "127.0.0.1:0".parse().unwrap(),
            header_timeout: Duration::from_millis(250),
            body_timeout: Duration::from_secs(1),
            tls_timeout: Duration::from_secs(1),
            max_conns: 16,
            max_inflight,
            host_only: false,
        }
    }

    async fn spawn_test_server(
        tag: &str,
        opts: Opts,
    ) -> (SocketAddr, tokio::task::JoinHandle<()>, TempDir) {
        let dir = TempDir::new(tag);
        let tls = tls::load_or_create(&dir.0).unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let handle = tokio::spawn(serve(listener, tls, Arc::from("secret"), opts));
        (addr, handle, dir)
    }

    async fn tls_connect(addr: SocketAddr) -> TlsStream<TcpStream> {
        let cfg = rustls::ClientConfig::builder_with_provider(tls::provider())
            .with_safe_default_protocol_versions()
            .unwrap()
            .dangerous()
            .with_custom_certificate_verifier(Arc::new(AcceptAnyCert))
            .with_no_client_auth();
        let connector = TlsConnector::from(Arc::new(cfg));
        let tcp = TcpStream::connect(addr).await.unwrap();
        let name = rustls::pki_types::ServerName::try_from("utm-helper").unwrap();
        connector.connect(name, tcp).await.unwrap()
    }

    async fn write_all(s: &mut TlsStream<TcpStream>, mut data: &[u8]) -> std::io::Result<()> {
        while !data.is_empty() {
            let n = poll_fn(|cx| Pin::new(&mut *s).poll_write(cx, data)).await?;
            if n == 0 {
                return Err(std::io::Error::from(std::io::ErrorKind::WriteZero));
            }
            data = &data[n..];
        }
        poll_fn(|cx| Pin::new(&mut *s).poll_flush(cx)).await
    }

    async fn read_to_end(s: &mut TlsStream<TcpStream>) -> std::io::Result<Vec<u8>> {
        let mut out = Vec::new();
        let mut buf = [0u8; 4096];
        loop {
            let mut rb = ReadBuf::new(&mut buf);
            match poll_fn(|cx| Pin::new(&mut *s).poll_read(cx, &mut rb)).await {
                Ok(()) if rb.filled().is_empty() => return Ok(out),
                Ok(()) => out.extend_from_slice(rb.filled()),
                Err(e) if out.is_empty() => return Err(e),
                Err(_) => return Ok(out),
            }
        }
    }

    #[tokio::test]
    async fn info_requires_token_and_returns_json() {
        let (addr, handle, _dir) = spawn_test_server("auth", test_opts(MAX_INFLIGHT)).await;

        let mut s = tls_connect(addr).await;
        write_all(
            &mut s,
            b"GET /info HTTP/1.1\r\nHost: utm-helper\r\nConnection: close\r\n\r\n",
        )
        .await
        .unwrap();
        let resp = String::from_utf8_lossy(&read_to_end(&mut s).await.unwrap()).into_owned();
        assert!(resp.starts_with("HTTP/1.1 401"), "got {resp:?}");

        let mut s = tls_connect(addr).await;
        write_all(
            &mut s,
            b"GET /info HTTP/1.1\r\nHost: utm-helper\r\nAuthorization: Bearer secret\r\nConnection: close\r\n\r\n",
        )
        .await
        .unwrap();
        let resp = String::from_utf8_lossy(&read_to_end(&mut s).await.unwrap()).into_owned();
        assert!(resp.starts_with("HTTP/1.1 200"), "got {resp:?}");
        let (_, body) = resp.split_once("\r\n\r\n").unwrap();
        let v: serde_json::Value = serde_json::from_str(body).unwrap();
        assert!(v.is_object(), "expected JSON object, got {v:?}");

        handle.abort();
    }

    #[tokio::test]
    async fn oversized_headers_rejected_or_closed() {
        let (addr, handle, _dir) = spawn_test_server("hdr-cap", test_opts(MAX_INFLIGHT)).await;

        let mut s = tls_connect(addr).await;
        let pad = "a".repeat(20 * 1024);
        let req = format!(
            "GET /info HTTP/1.1\r\nHost: utm-helper\r\nAuthorization: Bearer secret\r\nX-Pad: {pad}\r\nConnection: close\r\n\r\n"
        );
        let _ = write_all(&mut s, req.as_bytes()).await;
        let res = tokio::time::timeout(Duration::from_secs(2), read_to_end(&mut s))
            .await
            .expect("server must not hang on oversized headers");
        if let Ok(bytes) = res {
            if !bytes.is_empty() {
                let text = String::from_utf8_lossy(&bytes);
                assert!(text.starts_with("HTTP/1.1 431"), "got {text:?}");
            }
        }

        handle.abort();
    }

    #[tokio::test]
    async fn idle_tls_connection_closes_on_header_timeout() {
        let opts = test_opts(MAX_INFLIGHT);
        let max_wait = opts.header_timeout + Duration::from_secs(1);
        let (addr, handle, _dir) = spawn_test_server("idle", opts).await;

        let mut s = tls_connect(addr).await;
        let res = tokio::time::timeout(max_wait, read_to_end(&mut s))
            .await
            .expect("server must close idle TLS connection before header_timeout + 1s");
        if let Ok(bytes) = res {
            assert!(bytes.is_empty(), "unexpected bytes: {bytes:?}");
        }

        handle.abort();
    }

    #[test]
    fn host_peer_filters_loopback_and_unspecified() {
        assert!(!host_peer("127.0.0.1".parse().unwrap()));
        assert!(!host_peer("::1".parse().unwrap()));
        assert!(!host_peer("::ffff:127.0.0.1".parse().unwrap()));
        assert!(!host_peer("0.0.0.0".parse().unwrap()));
        assert!(host_peer("192.0.2.1".parse().unwrap()));
    }

    #[tokio::test]
    async fn inflight_cap_returns_503() {
        let (addr, handle, _dir) = spawn_test_server("cap", test_opts(0)).await;

        let mut s = tls_connect(addr).await;
        write_all(
            &mut s,
            b"GET /info HTTP/1.1\r\nHost: utm-helper\r\nAuthorization: Bearer secret\r\nConnection: close\r\n\r\n",
        )
        .await
        .unwrap();
        let resp = String::from_utf8_lossy(&read_to_end(&mut s).await.unwrap()).into_owned();
        assert!(resp.starts_with("HTTP/1.1 503"), "got {resp:?}");

        handle.abort();
    }
}
