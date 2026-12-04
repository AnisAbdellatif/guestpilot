//! Validates a Linux session user's display, bus, runtime dir and Xauthority before root uses them.

use std::fs::{self, DirBuilder, OpenOptions};
use std::io::{Read, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::Path;

const MAX_XAUTH_BYTES: usize = 64 * 1024;

fn valid_display(v: &str) -> bool {
    let Some(rest) = v.strip_prefix(':') else {
        return false;
    };
    let digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
    match rest.split_once('.') {
        Some((d, s)) => digits(d) && digits(s),
        None => digits(rest),
    }
}

fn valid_wayland_display(v: &str) -> bool {
    !v.is_empty()
        && v != "."
        && v != ".."
        && v.bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
}

fn valid_session_type(v: &str) -> bool {
    matches!(v, "x11" | "wayland" | "tty" | "mir" | "unspecified")
}

fn valid_dbus_addr(uid: u32, v: &str) -> bool {
    let prefix = format!("unix:path=/run/user/{uid}/bus");
    if v == prefix {
        return true;
    }
    let Some(rest) = v.strip_prefix(&prefix) else {
        return false;
    };
    let Some(hex) = rest.strip_prefix(",guid=") else {
        return false;
    };
    !hex.is_empty() && hex.bytes().all(|b| b.is_ascii_hexdigit())
}

fn runtime_dir(uid: u32, base: &Path) -> Option<String> {
    let path = base.join(uid.to_string());
    let meta = fs::symlink_metadata(&path).ok()?;
    if meta.file_type().is_dir() && meta.uid() == uid {
        path.to_str().map(str::to_owned)
    } else {
        None
    }
}

fn ensure_run_dir(run_dir: &Path) -> Option<()> {
    if fs::symlink_metadata(run_dir).is_err() {
        DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(run_dir)
            .ok()?;
    }
    let meta = fs::symlink_metadata(run_dir).ok()?;
    let euid = unsafe { libc::geteuid() };
    if !meta.file_type().is_dir() || meta.uid() != euid {
        return None;
    }
    fs::set_permissions(run_dir, fs::Permissions::from_mode(0o700)).ok()?;
    Some(())
}

fn copy_xauth(uid: u32, src: &str, run_dir: &Path) -> Option<String> {
    let f = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(src)
        .ok()?;
    let meta = f.metadata().ok()?;
    if !meta.file_type().is_file() || meta.uid() != uid || meta.len() > MAX_XAUTH_BYTES as u64 {
        return None;
    }
    let mut bytes = Vec::with_capacity(meta.len() as usize);
    f.take(MAX_XAUTH_BYTES as u64 + 1)
        .read_to_end(&mut bytes)
        .ok()?;
    if bytes.len() > MAX_XAUTH_BYTES {
        return None;
    }

    ensure_run_dir(run_dir)?;
    let dst = run_dir.join(format!("xauth-{uid}"));
    let tmp = run_dir.join(format!("xauth-{uid}.tmp"));
    let _ = fs::remove_file(&tmp);
    let write_res = (|| -> std::io::Result<()> {
        let mut out = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(&tmp)?;
        out.set_permissions(fs::Permissions::from_mode(0o600))?;
        out.write_all(&bytes)?;
        out.flush()?;
        Ok(())
    })();
    if write_res.is_err() {
        let _ = fs::remove_file(&tmp);
        return None;
    }
    if fs::rename(&tmp, &dst).is_err() {
        let _ = fs::remove_file(&tmp);
        return None;
    }
    dst.to_str().map(str::to_owned)
}

/// Returns only validated session display, runtime, bus and copied Xauthority vars for `uid`.
pub fn sanitize(uid: u32, env: &[(String, String)], run_dir: &Path) -> Vec<(String, String)> {
    let mut out: Vec<(String, String)> = Vec::new();
    let set = |out: &mut Vec<(String, String)>, key: &str, val: String| {
        out.retain(|(k, _)| k != key);
        out.push((key.to_owned(), val));
    };
    for (k, v) in env {
        match k.as_str() {
            "DISPLAY" if valid_display(v) => set(&mut out, "DISPLAY", v.clone()),
            "WAYLAND_DISPLAY" if valid_wayland_display(v) => {
                set(&mut out, "WAYLAND_DISPLAY", v.clone());
            }
            "XDG_SESSION_TYPE" if valid_session_type(v) => {
                set(&mut out, "XDG_SESSION_TYPE", v.clone());
            }
            "DBUS_SESSION_BUS_ADDRESS" if valid_dbus_addr(uid, v) => {
                set(&mut out, "DBUS_SESSION_BUS_ADDRESS", v.clone());
            }
            "XAUTHORITY" => {
                if let Some(copy) = copy_xauth(uid, v, run_dir) {
                    set(&mut out, "XAUTHORITY", copy);
                } else {
                    out.retain(|(ek, _)| ek != "XAUTHORITY");
                }
            }
            _ => {}
        }
    }
    if let Some(dir) = runtime_dir(uid, Path::new("/run/user")) {
        set(&mut out, "XDG_RUNTIME_DIR", dir);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicU64, Ordering};

    struct TmpDir(PathBuf);

    impl TmpDir {
        fn new(tag: &str) -> Self {
            static N: AtomicU64 = AtomicU64::new(0);
            let n = N.fetch_add(1, Ordering::Relaxed);
            let p =
                std::env::temp_dir().join(format!("utm-sessenv-{tag}-{}-{n}", std::process::id()));
            let _ = fs::remove_dir_all(&p);
            fs::create_dir_all(&p).unwrap();
            Self(p)
        }
    }

    impl Drop for TmpDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    fn uid() -> u32 {
        unsafe { libc::geteuid() }
    }

    fn kv(pairs: &[(&str, &str)]) -> Vec<(String, String)> {
        pairs
            .iter()
            .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
            .collect()
    }

    fn get<'a>(env: &'a [(String, String)], key: &str) -> Option<&'a str> {
        env.iter().find(|(k, _)| k == key).map(|(_, v)| v.as_str())
    }

    #[test]
    fn display_accepts_only_local_digits() {
        let tmp = TmpDir::new("disp");
        let run = tmp.0.join("run");
        for good in [":0", ":10", ":0.0", ":12.34"] {
            let out = sanitize(uid(), &kv(&[("DISPLAY", good)]), &run);
            assert_eq!(get(&out, "DISPLAY"), Some(good), "{good}");
        }
        for bad in [
            "evil.com:0",
            "localhost:10.0",
            ":",
            ":.0",
            ":0.",
            ":0.0.0",
            ":a",
            "",
        ] {
            let out = sanitize(uid(), &kv(&[("DISPLAY", bad)]), &run);
            assert_eq!(get(&out, "DISPLAY"), None, "{bad}");
        }
    }

    #[test]
    fn wayland_and_session_type_are_validated() {
        let tmp = TmpDir::new("wl");
        let run = tmp.0.join("run");
        for good in ["wayland-0", "wayland_1.sock"] {
            let out = sanitize(uid(), &kv(&[("WAYLAND_DISPLAY", good)]), &run);
            assert_eq!(get(&out, "WAYLAND_DISPLAY"), Some(good), "{good}");
        }
        for bad in ["/run/user/1000/wayland-0", "../x", ".", "..", "", "a b"] {
            let out = sanitize(uid(), &kv(&[("WAYLAND_DISPLAY", bad)]), &run);
            assert_eq!(get(&out, "WAYLAND_DISPLAY"), None, "{bad}");
        }
        for good in ["x11", "wayland", "tty", "mir", "unspecified"] {
            let out = sanitize(uid(), &kv(&[("XDG_SESSION_TYPE", good)]), &run);
            assert_eq!(get(&out, "XDG_SESSION_TYPE"), Some(good), "{good}");
        }
        for bad in ["X11", "evil", ""] {
            let out = sanitize(uid(), &kv(&[("XDG_SESSION_TYPE", bad)]), &run);
            assert_eq!(get(&out, "XDG_SESSION_TYPE"), None, "{bad}");
        }
    }

    #[test]
    fn dbus_allows_only_user_bus_and_optional_hex_guid() {
        let tmp = TmpDir::new("dbus");
        let run = tmp.0.join("run");
        let u = uid();
        let plain = format!("unix:path=/run/user/{u}/bus");
        let with_guid = format!("{plain},guid=0123456789abcdefABCDEF");
        for good in [&plain, &with_guid] {
            let out = sanitize(u, &kv(&[("DBUS_SESSION_BUS_ADDRESS", good)]), &run);
            assert_eq!(get(&out, "DBUS_SESSION_BUS_ADDRESS"), Some(good.as_str()));
        }
        let wrong_uid = format!("unix:path=/run/user/{}/bus", u + 1);
        let bad_guid = format!("{plain},guid=zzzz");
        let empty_guid = format!("{plain},guid=");
        let semi = format!("{plain};unixexec:path=/bin/sh");
        for bad in [
            "unixexec:path=/bin/sh",
            &wrong_uid,
            &bad_guid,
            &empty_guid,
            &semi,
        ] {
            let out = sanitize(u, &kv(&[("DBUS_SESSION_BUS_ADDRESS", bad)]), &run);
            assert_eq!(get(&out, "DBUS_SESSION_BUS_ADDRESS"), None, "{bad}");
        }
    }

    #[test]
    fn xdg_runtime_dir_ignores_user_value_and_checks_real_dir() {
        let tmp = TmpDir::new("rt");
        let u = uid();
        let run = tmp.0.join("run");
        let out = sanitize(u, &kv(&[("XDG_RUNTIME_DIR", "/tmp/evil")]), &run);
        assert_ne!(get(&out, "XDG_RUNTIME_DIR"), Some("/tmp/evil"));

        let base = tmp.0.join("run_user");
        fs::create_dir_all(&base).unwrap();
        let target = tmp.0.join("real_target");
        fs::create_dir_all(&target).unwrap();
        let link = base.join(u.to_string());
        std::os::unix::fs::symlink(&target, &link).unwrap();
        assert_eq!(runtime_dir(u, &base), None);

        fs::remove_file(&link).unwrap();
        fs::write(&link, b"not a dir").unwrap();
        assert_eq!(runtime_dir(u, &base), None);

        fs::remove_file(&link).unwrap();
        fs::create_dir_all(&link).unwrap();
        assert_eq!(
            runtime_dir(u, &base),
            Some(link.to_string_lossy().into_owned())
        );
        assert_eq!(runtime_dir(u + 1, &base), None);
    }

    #[test]
    fn xauthority_copies_valid_cookie_and_rejects_symlinks_foreign_and_oversized() {
        let tmp = TmpDir::new("xauth");
        let u = uid();
        let run = tmp.0.join("run");
        let cookie = tmp.0.join("cookie");
        let bytes =
            b"\x01\x00\x00\x04host\x00\x010\x00\x12MIT-MAGIC-COOKIE-1\x00\x100123456789abcdef";
        fs::write(&cookie, bytes).unwrap();
        let cstr = cookie.to_str().unwrap();

        let out = sanitize(
            u,
            &kv(&[("XAUTHORITY", cstr), ("LD_PRELOAD", "/pwn.so")]),
            &run,
        );
        assert_eq!(get(&out, "LD_PRELOAD"), None);
        let dst = PathBuf::from(get(&out, "XAUTHORITY").expect("valid cookie copied"));
        assert_eq!(dst, run.join(format!("xauth-{u}")));
        assert_eq!(fs::read(&dst).unwrap(), bytes);
        assert_eq!(
            fs::metadata(&dst).unwrap().permissions().mode() & 0o777,
            0o600
        );
        assert_eq!(
            fs::metadata(&run).unwrap().permissions().mode() & 0o777,
            0o700
        );

        // Foreign-uid check (file owned by u, session claims u + 1)
        let out_foreign = sanitize(u + 1, &kv(&[("XAUTHORITY", cstr)]), &run);
        assert_eq!(get(&out_foreign, "XAUTHORITY"), None);

        // Symlinked XAUTHORITY rejected
        let link = tmp.0.join("link");
        std::os::unix::fs::symlink(&cookie, &link).unwrap();
        let out_link = sanitize(u, &kv(&[("XAUTHORITY", link.to_str().unwrap())]), &run);
        assert_eq!(get(&out_link, "XAUTHORITY"), None);

        // Oversized (> 64 KiB) rejected
        let big = tmp.0.join("big");
        fs::write(&big, vec![b'A'; MAX_XAUTH_BYTES + 1]).unwrap();
        let out_big = sanitize(u, &kv(&[("XAUTHORITY", big.to_str().unwrap())]), &run);
        assert_eq!(get(&out_big, "XAUTHORITY"), None);
    }
}
