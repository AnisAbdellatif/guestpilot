//! Pure job bookkeeping: ids, log slicing on UTF-8 boundaries, running / exited status.

/// A log stops growing here; the pipe is still drained so the program never blocks.
pub const LOG_CAP: u64 = 64 << 20;

/// Days since 1970-01-01 as (year, month, day), proleptic Gregorian.
fn civil(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (yoe + era * 400 + i64::from(m <= 2), m, d)
}

/// `YYYYMMDD-HHMMSS-<4 hex>` (UTC), sortable by start time.
pub fn make_id(unix_secs: u64, rnd: u16) -> String {
    let (y, m, d) = civil((unix_secs / 86_400) as i64);
    let s = unix_secs % 86_400;
    format!(
        "{y:04}{m:02}{d:02}-{:02}{:02}{:02}-{rnd:04x}",
        s / 3600,
        s % 3600 / 60,
        s % 60
    )
}

/// True only for ids `make_id` can produce, so an id is safe to put in a file name.
pub fn valid_id(id: &str) -> bool {
    let b = id.as_bytes();
    b.len() == 20
        && b.iter().enumerate().all(|(i, c)| match i {
            8 | 15 => *c == b'-',
            16.. => matches!(c, b'0'..=b'9' | b'a'..=b'f'),
            _ => c.is_ascii_digit(),
        })
}

/// How many bytes of `buf` to hand out as text: everything except a UTF-8 character cut off at
/// the end (the rest arrives in the next read). `last` means no more bytes will come.
pub fn consume(buf: &[u8], last: bool) -> usize {
    let len = buf.len();
    if last {
        return len;
    }
    for back in 1..=len.min(3) {
        let b = buf[len - back];
        if b & 0xC0 == 0x80 {
            continue;
        }
        let need = match b {
            0xC0..=0xDF => 2,
            0xE0..=0xEF => 3,
            0xF0..=0xF7 => 4,
            _ => 1,
        };
        return if need > back { len - back } else { len };
    }
    len
}

/// (running, exit code) from the exit file's content and whether the pid is still alive.
pub fn status(exit: Option<i32>, alive: bool) -> (bool, Option<i32>) {
    match exit {
        Some(code) => (false, Some(code)),
        None => (alive, None),
    }
}

/// Kill authorization requires two known, equal start times, unlike best-effort status.
pub fn verified_process(recorded: Option<u64>, now: Option<u64>) -> bool {
    matches!((recorded, now), (Some(a), Some(b)) if a == b)
}

/// Non-destructive status: an unreadable start time may still be our process.
pub fn same_process(recorded: Option<u64>, now: Option<u64>) -> bool {
    match (recorded, now) {
        (Some(a), Some(b)) => a == b,
        _ => true,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ids_are_utc_timestamps_with_hex_suffix() {
        assert_eq!(make_id(1_700_000_000, 0xab), "20231114-221320-00ab");
        assert_eq!(make_id(0, 0xffff), "19700101-000000-ffff");
        assert_eq!(make_id(951_782_400, 1), "20000229-000000-0001");
    }

    #[test]
    fn made_ids_are_valid_and_hostile_ones_are_not() {
        assert!(valid_id(&make_id(1_700_000_000, 0x1f)));
        for bad in [
            "",
            "..\\..\\token",
            "20231114-221320-00AB",
            "20231114-221320-00a",
            "20231114-221320-00abc",
            "20231114_221320-00ab",
            "2023111x-221320-00ab",
            "20231114-221320-00ab.log",
            "20231114-221320-00ab\0",
        ] {
            assert!(!valid_id(bad), "{bad:?}");
        }
    }

    #[test]
    fn consume_holds_back_a_split_character() {
        let s = "aé€😀".as_bytes();
        assert_eq!(consume(s, false), s.len());
        for cut in 1..s.len() {
            let n = consume(&s[..cut], false);
            assert!(std::str::from_utf8(&s[..n]).is_ok(), "cut {cut}");
        }
        assert_eq!(consume(&s[..2], false), 1);
        assert_eq!(consume(&s[..2], true), 2);
        assert_eq!(consume(b"", false), 0);
        assert_eq!(consume(&[0xff, 0xfe], false), 2);
    }

    #[test]
    fn four_byte_chunks_advance_across_unicode() {
        let bytes = "aé€😀b😀".as_bytes();
        let mut offset = 0;
        let mut output = String::new();
        while offset < bytes.len() {
            let end = (offset + 4).min(bytes.len());
            let take = consume(&bytes[offset..end], end == bytes.len());
            assert!(take > 0);
            output.push_str(std::str::from_utf8(&bytes[offset..offset + take]).unwrap());
            offset += take;
        }
        assert_eq!(output, "aé€😀b😀");
        assert_eq!(consume(&[0xf0, 0x9f], false), 0);
        assert_eq!(consume(&[0xf0, 0x9f], true), 2);
    }

    #[test]
    fn kill_requires_known_equal_start_times() {
        assert!(verified_process(Some(5), Some(5)));
        for (a, b) in [
            (None, None),
            (None, Some(5)),
            (Some(5), None),
            (Some(5), Some(9)),
        ] {
            assert!(!verified_process(a, b));
        }
    }

    #[test]
    fn status_prefers_the_exit_file() {
        assert_eq!(status(Some(0), true), (false, Some(0)));
        assert_eq!(status(Some(-1), false), (false, Some(-1)));
        assert_eq!(status(None, true), (true, None));
        assert_eq!(status(None, false), (false, None));
    }

    #[test]
    fn a_reused_pid_has_another_start_time() {
        assert!(same_process(Some(5), Some(5)));
        assert!(!same_process(Some(5), Some(9)));
        assert!(same_process(None, Some(9)));
        assert!(same_process(Some(5), None));
    }
}
