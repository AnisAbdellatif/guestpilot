//! Windows single-instance mutex with an ACL that a standard user cannot squat on.

#[cfg(windows)]
use windows::core::PCWSTR;
#[cfg(windows)]
use windows::Win32::Foundation::{
    CloseHandle, GetLastError, LocalFree, ERROR_ALREADY_EXISTS, ERROR_SUCCESS, HANDLE, HLOCAL,
};
#[cfg(windows)]
use windows::Win32::Security::Authorization::{
    ConvertStringSecurityDescriptorToSecurityDescriptorW, GetSecurityInfo, SDDL_REVISION_1,
    SE_KERNEL_OBJECT,
};
#[cfg(windows)]
use windows::Win32::Security::{
    IsWellKnownSid, WinLocalSystemSid, OWNER_SECURITY_INFORMATION, PSECURITY_DESCRIPTOR, PSID,
    SECURITY_ATTRIBUTES,
};
#[cfg(windows)]
use windows::Win32::System::Threading::CreateMutexW;

/// Owner LocalSystem (a standard user cannot set it) and a protected DACL allowing Generic All solely to `SY`.
pub const SDDL: &str = "O:SYD:P(A;;GA;;;SY)";

#[cfg(windows)]
pub enum Instance {
    First(HANDLE),
    Running,
}

#[cfg(windows)]
struct LocalSd(PSECURITY_DESCRIPTOR);

#[cfg(windows)]
impl Drop for LocalSd {
    fn drop(&mut self) {
        if !self.0.is_invalid() {
            unsafe {
                let _ = LocalFree(Some(HLOCAL(self.0 .0)));
            }
        }
    }
}

#[cfg(windows)]
fn owned_by_system(h: HANDLE) -> bool {
    let mut owner = PSID::default();
    let mut raw_sd = PSECURITY_DESCRIPTOR::default();
    let rc = unsafe {
        GetSecurityInfo(
            h,
            SE_KERNEL_OBJECT,
            OWNER_SECURITY_INFORMATION,
            Some(&mut owner),
            None,
            None,
            None,
            Some(&mut raw_sd),
        )
    };
    let _sd = LocalSd(raw_sd);
    rc == ERROR_SUCCESS
        && !owner.is_invalid()
        && unsafe { IsWellKnownSid(owner, WinLocalSystemSid).as_bool() }
}

/// Acquires `name` with a SYSTEM-only DACL, ignoring pre-created handles owned by non-SYSTEM squatters.
#[cfg(windows)]
pub fn acquire(name: PCWSTR) -> Instance {
    let wide: Vec<u16> = SDDL.encode_utf16().chain([0]).collect();
    let mut raw_sd = PSECURITY_DESCRIPTOR::default();
    if unsafe {
        ConvertStringSecurityDescriptorToSecurityDescriptorW(
            PCWSTR(wide.as_ptr()),
            SDDL_REVISION_1,
            &mut raw_sd,
            None,
        )
    }
    .is_err()
    {
        return Instance::First(HANDLE::default());
    }
    let sd_guard = LocalSd(raw_sd);
    let sa = SECURITY_ATTRIBUTES {
        nLength: std::mem::size_of::<SECURITY_ATTRIBUTES>() as u32,
        lpSecurityDescriptor: raw_sd.0,
        bInheritHandle: false.into(),
    };
    let (res, err) = unsafe {
        let r = CreateMutexW(Some(&sa), true, name);
        (r, GetLastError())
    };
    drop(sd_guard);
    match res {
        Ok(h) if err != ERROR_ALREADY_EXISTS => Instance::First(h),
        Ok(h) if owned_by_system(h) => {
            unsafe {
                let _ = CloseHandle(h);
            }
            Instance::Running
        }
        Ok(h) => Instance::First(h),
        Err(_) => Instance::First(HANDLE::default()),
    }
}

#[cfg(test)]
mod tests {
    use super::SDDL;

    #[test]
    fn sddl_denies_everyone_but_local_system() {
        assert_eq!(SDDL, "O:SYD:P(A;;GA;;;SY)");
        assert!(SDDL.starts_with("O:SYD:P("));
        for sid in ["WD", "AU", "BA", "IU", "BU", "AN"] {
            assert!(!SDDL.contains(sid), "{sid}");
        }
    }
}
