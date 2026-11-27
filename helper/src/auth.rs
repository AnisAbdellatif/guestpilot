/// Constant-time equality, so response timing doesn't leak how much of the token matched.
pub fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    let mut diff = (a.len() != b.len()) as u8;
    for i in 0..a.len().max(b.len()) {
        diff |= a.get(i).copied().unwrap_or(0) ^ b.get(i).copied().unwrap_or(0);
    }
    diff == 0
}

/// True when `header` is exactly `Bearer <token>`.
pub fn bearer_ok(header: Option<&str>, token: &str) -> bool {
    let want = format!("Bearer {token}");
    ct_eq(header.unwrap_or("").as_bytes(), want.as_bytes())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ct_eq_compares_content_and_length() {
        assert!(ct_eq(b"abc", b"abc"));
        assert!(!ct_eq(b"abc", b"abd"));
        assert!(!ct_eq(b"abc", b"abcd"));
        assert!(!ct_eq(b"", b"a"));
        assert!(ct_eq(b"", b""));
    }

    #[test]
    fn bearer_needs_exact_scheme_and_token() {
        assert!(bearer_ok(Some("Bearer s3cret"), "s3cret"));
        assert!(!bearer_ok(Some("Bearer other"), "s3cret"));
        assert!(!bearer_ok(Some("s3cret"), "s3cret"));
        assert!(!bearer_ok(None, "s3cret"));
    }
}
