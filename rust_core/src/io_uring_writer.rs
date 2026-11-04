//! Checked atomic state writer. The historical FFI symbol is retained for ABI
//! compatibility; writes deliberately use std::io instead of an unchecked ring.
use std::fs::OpenOptions;
use std::io::Write;
use std::sync::atomic::{AtomicU64, Ordering};

static NEXT_TEMP: AtomicU64 = AtomicU64::new(0);

pub fn write_state_atomic(path_ptr: *const u8, path_len: usize, data_ptr: *const u8, data_len: usize) -> i64 {
    if path_ptr.is_null() || data_ptr.is_null() || path_len == 0
        || path_len > isize::MAX as usize || data_len > isize::MAX as usize {
        return -1;
    }
    // FFI caller must provide live buffers of the stated lengths.
    let path = unsafe { std::slice::from_raw_parts(path_ptr, path_len) };
    let data = unsafe { std::slice::from_raw_parts(data_ptr, data_len) };
    let path = match std::str::from_utf8(path) {
        Ok(path) => path,
        Err(_) => return -2,
    };
    let start = std::time::Instant::now();
    let tmp = format!("{}.{}.{}.tmp", path, std::process::id(), NEXT_TEMP.fetch_add(1, Ordering::Relaxed));
    let result = (|| -> std::io::Result<()> {
        let mut file = OpenOptions::new().write(true).create_new(true).open(&tmp)?;
        file.write_all(data)?;
        file.sync_all()?;
        std::fs::rename(&tmp, path)?;
        Ok(())
    })();
    if result.is_err() {
        let _ = std::fs::remove_file(&tmp);
        return -3;
    }
    start.elapsed().as_nanos().min(i64::MAX as u128).max(1) as i64
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rejects_null_buffers() {
        assert_eq!(write_state_atomic(std::ptr::null(), 1, std::ptr::null(), 1), -1);
    }
    #[test]
    fn reports_missing_parent() {
        let path = format!("/nonexistent-quant-{}/state", std::process::id());
        assert!(write_state_atomic(path.as_ptr(), path.len(), b"{}".as_ptr(), 2) < 0);
    }
}
