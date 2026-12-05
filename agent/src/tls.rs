//! Self-signed TLS identity (`cert.pem` + `key.pem`) in the helper state directory.

use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::Arc;

use rcgen::{CertificateParams, DistinguishedName, DnType, KeyPair, PKCS_ECDSA_P256_SHA256};
use rustls::pki_types::pem::{PemObject, SectionKind};
use rustls::pki_types::{CertificateDer, PrivateKeyDer};
use rustls::ServerConfig;

const CERT_FILE: &str = "cert.pem";
const KEY_FILE: &str = "key.pem";

/// Loads `cert.pem` and `key.pem` from `dir`, or generates a new self-signed ECDSA P-256 pair.
pub fn load_or_create(dir: &Path) -> io::Result<Arc<ServerConfig>> {
    if let Some(cfg) = try_load(dir) {
        return Ok(cfg);
    }
    generate_and_save(dir)
}

fn try_load(dir: &Path) -> Option<Arc<ServerConfig>> {
    let cert_bytes = fs::read(dir.join(CERT_FILE)).ok()?;
    let key_bytes = fs::read(dir.join(KEY_FILE)).ok()?;
    let sections = <(SectionKind, Vec<u8>)>::pem_slice_iter(&cert_bytes)
        .collect::<Result<Vec<_>, _>>()
        .ok()?;
    if sections.len() != 1 || sections[0].0 != SectionKind::Certificate {
        return None;
    }
    let cert = CertificateDer::from(sections.into_iter().next()?.1);
    let key = PrivateKeyDer::from_pem_slice(&key_bytes).ok()?;
    build_config(vec![cert], key).ok()
}

fn generate_and_save(dir: &Path) -> io::Result<Arc<ServerConfig>> {
    fs::create_dir_all(dir)?;
    let key_pair = KeyPair::generate_for(&PKCS_ECDSA_P256_SHA256).map_err(io::Error::other)?;
    let mut params =
        CertificateParams::new(vec!["guestpilot-agent".to_string()]).map_err(io::Error::other)?;
    params.distinguished_name = DistinguishedName::new();
    params
        .distinguished_name
        .push(DnType::CommonName, "guestpilot-agent");
    let cert = params.self_signed(&key_pair).map_err(io::Error::other)?;

    let key_pem = key_pair.serialize_pem();
    let cert_pem = cert.pem();
    // Write the private key first so a crash never leaves a cert pointing at a stale key.
    write_atomic(&dir.join(KEY_FILE), key_pem.as_bytes())?;
    write_atomic(&dir.join(CERT_FILE), cert_pem.as_bytes())?;

    let key = PrivateKeyDer::from_pem_slice(key_pem.as_bytes()).map_err(io::Error::other)?;
    build_config(vec![cert.der().clone()], key).map_err(io::Error::other)
}

pub(crate) fn provider() -> Arc<rustls::crypto::CryptoProvider> {
    // rustls 0.23.48 deprecated ring::default_provider for lacking PQ; ring is mandated here over aws-lc-rs.
    #[allow(deprecated)]
    Arc::new(rustls::crypto::ring::default_provider())
}

fn build_config(
    certs: Vec<CertificateDer<'static>>,
    key: PrivateKeyDer<'static>,
) -> Result<Arc<ServerConfig>, rustls::Error> {
    let mut cfg = ServerConfig::builder_with_provider(provider())
        .with_safe_default_protocol_versions()?
        .with_no_client_auth()
        .with_single_cert(certs, key)?;
    cfg.alpn_protocols = vec![b"http/1.1".to_vec()];
    Ok(Arc::new(cfg))
}

fn write_atomic(path: &Path, data: &[u8]) -> io::Result<()> {
    let mut tmp_name = path.as_os_str().to_os_string();
    tmp_name.push(".tmp");
    let tmp = PathBuf::from(tmp_name);
    let _ = fs::remove_file(&tmp);

    let mut opts = OpenOptions::new();
    opts.write(true).create(true).truncate(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    let mut file = opts.open(&tmp)?;
    file.write_all(data)?;
    file.sync_all()?;
    drop(file);
    fs::rename(&tmp, path)
}

#[cfg(test)]
mod tests {
    use super::*;

    struct TempDir(PathBuf);

    impl TempDir {
        fn new(tag: &str) -> Self {
            let dir = std::env::temp_dir().join(format!("utm-tls-{tag}-{}", std::process::id()));
            let _ = fs::remove_dir_all(&dir);
            fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn creates_and_reuses_cert_and_key() {
        let dir = TempDir::new("reuse");
        let cfg = load_or_create(&dir.0).unwrap();
        assert_eq!(cfg.alpn_protocols, vec![b"http/1.1".to_vec()]);

        let cert_path = dir.0.join(CERT_FILE);
        let key_path = dir.0.join(KEY_FILE);
        assert!(cert_path.exists());
        assert!(key_path.exists());

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = fs::metadata(&key_path).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o600);
        }

        let first_cert = fs::read(&cert_path).unwrap();
        let first_key = fs::read(&key_path).unwrap();
        load_or_create(&dir.0).unwrap();
        assert_eq!(fs::read(&cert_path).unwrap(), first_cert);
        assert_eq!(fs::read(&key_path).unwrap(), first_key);
    }

    #[test]
    fn replaces_garbage_cert() {
        let dir = TempDir::new("garbage");
        load_or_create(&dir.0).unwrap();
        let first_cert = fs::read(dir.0.join(CERT_FILE)).unwrap();

        fs::write(dir.0.join(CERT_FILE), b"not a pem certificate").unwrap();
        load_or_create(&dir.0).unwrap();
        let replaced_cert = fs::read(dir.0.join(CERT_FILE)).unwrap();
        assert_ne!(replaced_cert, b"not a pem certificate");
        assert_ne!(replaced_cert, first_cert);
    }

    #[test]
    fn replaces_mismatched_key_and_cert() {
        let dir_a = TempDir::new("mismatch-a");
        let dir_b = TempDir::new("mismatch-b");
        load_or_create(&dir_a.0).unwrap();
        load_or_create(&dir_b.0).unwrap();

        let cert_a = fs::read(dir_a.0.join(CERT_FILE)).unwrap();
        let key_b = fs::read(dir_b.0.join(KEY_FILE)).unwrap();
        fs::write(dir_a.0.join(KEY_FILE), &key_b).unwrap();

        load_or_create(&dir_a.0).unwrap();
        assert_ne!(fs::read(dir_a.0.join(CERT_FILE)).unwrap(), cert_a);
        assert_ne!(fs::read(dir_a.0.join(KEY_FILE)).unwrap(), key_b);
    }
}
