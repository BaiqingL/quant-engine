//! Linux `x86_64` `io_uring` (`SYS_io_uring_setup` = 425, `SYS_io_uring_enter` = 426,
//! `IORING_OP_WRITEV` = 2) atomic state writer with safe fallback to `std::fs::OpenOptions`
//! with `sync_all` and `rename`, recording `io_uring_flush_ns` in `GLOBAL_TICK_TELEMETRY` and
//! publishing both `data/portfolio_state.json` and `/dev/shm/q5_portfolio_state.json`.

use crate::schema::GLOBAL_TICK_TELEMETRY;
use std::fs::OpenOptions;
use std::io::Write;
#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
use std::io::{Seek, SeekFrom};
use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Instant;

pub const DEFAULT_DISK_STATE_PATH: &str = "data/portfolio_state.json";
pub const SHM_STATE_PATH: &str = "/dev/shm/q5_portfolio_state.json";

static NEXT_TEMP: AtomicU64 = AtomicU64::new(0);

#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
pub mod linux_uring {
    use std::cell::RefCell;
    use std::ptr;
    use std::sync::atomic::{AtomicU32, Ordering};

    const SYS_IO_URING_SETUP: libc::c_long = 425;
    const SYS_IO_URING_ENTER: libc::c_long = 426;
    const IORING_OP_WRITEV: u8 = 2;
    const IORING_ENTER_GETEVENTS: u32 = 1;

    const IORING_OFF_SQ_RING: libc::off_t = 0;
    const IORING_OFF_CQ_RING: libc::off_t = 0x8000000;
    const IORING_OFF_SQES: libc::off_t = 0x10000000;

    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    pub struct IoSqRingOffsets {
        pub head: u32,
        pub tail: u32,
        pub ring_mask: u32,
        pub ring_entries: u32,
        pub flags: u32,
        pub dropped: u32,
        pub array: u32,
        pub resv1: u32,
        pub user_addr: u64,
    }

    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    pub struct IoCqRingOffsets {
        pub head: u32,
        pub tail: u32,
        pub ring_mask: u32,
        pub ring_entries: u32,
        pub overflow: u32,
        pub cqes: u32,
        pub flags: u32,
        pub resv1: u32,
        pub user_addr: u64,
    }

    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    pub struct IoUringParams {
        pub sq_entries: u32,
        pub cq_entries: u32,
        pub flags: u32,
        pub sq_thread_cpu: u32,
        pub sq_thread_idle: u32,
        pub features: u32,
        pub wq_fd: u32,
        pub resv: [u32; 3],
        pub sq_off: IoSqRingOffsets,
        pub cq_off: IoCqRingOffsets,
    }

    #[repr(C)]
    #[derive(Clone, Copy)]
    pub struct IoUringSqe {
        pub opcode: u8,
        pub flags: u8,
        pub ioprio: u16,
        pub fd: i32,
        pub off: u64,
        pub addr: u64,
        pub len: u32,
        pub rw_flags: u32,
        pub user_data: u64,
        pub buf_index: u16,
        pub personality: u16,
        pub splice_fd_in: i32,
        pub pad2: [u64; 2],
    }

    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    pub struct IoUringCqe {
        pub user_data: u64,
        pub res: i32,
        pub flags: u32,
    }

    struct PersistentRing {
        ring_fd: libc::c_int,
        sq_ptr: *mut u8,
        sq_sz: usize,
        cq_ptr: *mut u8,
        cq_sz: usize,
        sqes_ptr: *mut IoUringSqe,
        sqes_sz: usize,
        params: IoUringParams,
        pending: Option<(Box<[u8]>, Box<libc::iovec>)>,
    }

    impl PersistentRing {
        unsafe fn new() -> Result<Self, i32> {
            let mut params = IoUringParams::default();
            let fd = libc::syscall(SYS_IO_URING_SETUP, 8u32, &mut params as *mut IoUringParams)
                as libc::c_int;
            if fd < 0 {
                return Err(-10);
            }
            let sq_sz = (params.sq_off.array as usize) + (params.sq_entries as usize) * 4;
            let cq_sz = (params.cq_off.cqes as usize)
                + (params.cq_entries as usize) * std::mem::size_of::<IoUringCqe>();
            let sqes_sz = (params.sq_entries as usize) * std::mem::size_of::<IoUringSqe>();
            let prot = libc::PROT_READ | libc::PROT_WRITE;
            let flags = libc::MAP_SHARED | libc::MAP_POPULATE;

            let sq_ptr = libc::mmap(ptr::null_mut(), sq_sz, prot, flags, fd, IORING_OFF_SQ_RING);
            if sq_ptr == libc::MAP_FAILED {
                libc::close(fd);
                return Err(-11);
            }
            let cq_ptr = libc::mmap(ptr::null_mut(), cq_sz, prot, flags, fd, IORING_OFF_CQ_RING);
            if cq_ptr == libc::MAP_FAILED {
                libc::munmap(sq_ptr, sq_sz);
                libc::close(fd);
                return Err(-12);
            }
            let sqes_raw = libc::mmap(ptr::null_mut(), sqes_sz, prot, flags, fd, IORING_OFF_SQES);
            if sqes_raw == libc::MAP_FAILED {
                libc::munmap(cq_ptr, cq_sz);
                libc::munmap(sq_ptr, sq_sz);
                libc::close(fd);
                return Err(-13);
            }

            Ok(Self {
                ring_fd: fd,
                sq_ptr: sq_ptr as *mut u8,
                sq_sz,
                cq_ptr: cq_ptr as *mut u8,
                cq_sz,
                sqes_ptr: sqes_raw as *mut IoUringSqe,
                sqes_sz,
                params,
                pending: None,
            })
        }

        unsafe fn submit_writev(&mut self, fd: libc::c_int, data: &[u8]) -> Result<(), i32> {
            // Keep buffers alive until completion, including interrupted/error syscalls.
            let owned = data.to_vec().into_boxed_slice();
            let iov = Box::new(libc::iovec {
                iov_base: owned.as_ptr() as *mut libc::c_void,
                iov_len: owned.len(),
            });
            self.pending = Some((owned, iov));
            let iov = &*self.pending.as_ref().unwrap().1;

            let sq_tail_ptr = self.sq_ptr.add(self.params.sq_off.tail as usize) as *mut AtomicU32;
            let sq_mask = *(self.sq_ptr.add(self.params.sq_off.ring_mask as usize) as *const u32);
            let sq_array = self.sq_ptr.add(self.params.sq_off.array as usize) as *mut u32;

            let tail = (*sq_tail_ptr).load(Ordering::Relaxed);
            let idx = tail & sq_mask;
            let sqe = &mut *self.sqes_ptr.add(idx as usize);
            *sqe = std::mem::zeroed();
            sqe.opcode = IORING_OP_WRITEV;
            sqe.fd = fd;
            sqe.off = 0;
            sqe.addr = (iov as *const libc::iovec) as u64;
            sqe.len = 1;
            sqe.user_data = 0x5135;

            *sq_array.add(idx as usize) = idx;
            (*sq_tail_ptr).store(tail.wrapping_add(1), Ordering::Release);

            let mut ret = libc::syscall(
                SYS_IO_URING_ENTER,
                self.ring_fd,
                1u32,
                1u32,
                IORING_ENTER_GETEVENTS,
                ptr::null::<libc::sigset_t>(),
                0usize,
            );
            while ret < 0 && std::io::Error::last_os_error().raw_os_error() == Some(libc::EINTR) {
                ret = libc::syscall(
                    SYS_IO_URING_ENTER,
                    self.ring_fd,
                    0u32,
                    1u32,
                    IORING_ENTER_GETEVENTS,
                    ptr::null::<libc::sigset_t>(),
                    0usize,
                );
            }
            if ret < 0 {
                return Err(-14);
            }

            let cq_head_ptr = self.cq_ptr.add(self.params.cq_off.head as usize) as *mut AtomicU32;
            let cq_tail_ptr = self.cq_ptr.add(self.params.cq_off.tail as usize) as *const AtomicU32;
            let cq_mask = *(self.cq_ptr.add(self.params.cq_off.ring_mask as usize) as *const u32);
            let cqes_ptr = self.cq_ptr.add(self.params.cq_off.cqes as usize) as *const IoUringCqe;

            let cq_head = (*cq_head_ptr).load(Ordering::Relaxed);
            let cq_tail = (*cq_tail_ptr).load(Ordering::Acquire);
            if cq_head == cq_tail {
                return Err(-15);
            }
            let cqe = *cqes_ptr.add((cq_head & cq_mask) as usize);
            (*cq_head_ptr).store(cq_head.wrapping_add(1), Ordering::Release);

            self.pending = None;
            if cqe.res < 0 || (cqe.res as usize) != data.len() {
                return Err(-16);
            }
            Ok(())
        }
    }

    impl Drop for PersistentRing {
        fn drop(&mut self) {
            unsafe {
                libc::munmap(self.sqes_ptr as *mut libc::c_void, self.sqes_sz);
                libc::munmap(self.cq_ptr as *mut libc::c_void, self.cq_sz);
                libc::munmap(self.sq_ptr as *mut libc::c_void, self.sq_sz);
                libc::close(self.ring_fd);
            }
        }
    }

    thread_local! {
        static THREAD_RING: RefCell<Option<Result<PersistentRing, i32>>> = const { RefCell::new(None) };
    }

    pub fn try_uring_writev(fd: libc::c_int, data: &[u8]) -> Result<(), i32> {
        THREAD_RING.with(|cell| {
            let mut opt = cell.borrow_mut();
            if opt.is_none() {
                *opt = Some(unsafe { PersistentRing::new() });
            }
            let result = match opt.as_mut().unwrap() {
                Ok(ring) => unsafe { ring.submit_writev(fd, data) },
                Err(code) => Err(*code),
            };
            if let Err(code) = result {
                // Closing the ring cancels/drains outstanding IO before owned buffers drop.
                *opt = Some(Err(code));
            }
            result
        })
    }
}

fn write_single_file_atomic(path: &Path, data: &[u8]) -> std::io::Result<()> {
    let mut tmp = path.as_os_str().to_os_string();
    tmp.push(format!(
        ".{}.{}.tmp",
        std::process::id(),
        NEXT_TEMP.fetch_add(1, Ordering::Relaxed)
    ));
    let mut created_tmp = false;
    let result = (|| -> std::io::Result<()> {
        let mut file = OpenOptions::new().write(true).create_new(true).open(&tmp)?;
        created_tmp = true;
        #[cfg(not(all(target_os = "linux", target_arch = "x86_64")))]
        let wrote_via_uring = false;
        #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
        let mut wrote_via_uring = false;

        #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
        {
            use std::os::unix::io::AsRawFd;
            if !data.is_empty() {
                if linux_uring::try_uring_writev(file.as_raw_fd(), data).is_ok() {
                    wrote_via_uring = true;
                } else {
                    file.set_len(0)?;
                    file.seek(SeekFrom::Start(0))?;
                }
            }
        }

        if !wrote_via_uring {
            file.write_all(data)?;
        }
        file.sync_all()?;
        drop(file);
        std::fs::rename(&tmp, path)?;
        // Persist the directory entry as well as the file contents.
        let parent = path
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        std::fs::File::open(parent)?.sync_all()?;
        Ok(())
    })();

    if result.is_err() && created_tmp {
        let _ = std::fs::remove_file(&tmp);
    }
    result
}

fn is_default_portfolio_path(path: &Path) -> bool {
    path.ends_with(DEFAULT_DISK_STATE_PATH)
}

/// Writes `data` atomically to `path` via `io_uring` (`IORING_OP_WRITEV`) with safe `std::fs`
/// fallback, mirrors `data/portfolio_state.json` to `/dev/shm/q5_portfolio_state.json`, and
/// records `io_uring_flush_ns` in `GLOBAL_TICK_TELEMETRY`.
pub fn write_path_atomic(path: impl AsRef<Path>, data: &[u8]) -> Result<u64, i64> {
    let path = path.as_ref();
    if path.as_os_str().is_empty() {
        return Err(-1);
    }
    let start = Instant::now();
    if write_single_file_atomic(path, data).is_err() {
        return Err(-3);
    }
    if is_default_portfolio_path(path) && Path::new("/dev/shm").is_dir() {
        write_single_file_atomic(Path::new(SHM_STATE_PATH), data).map_err(|_| -4i64)?;
    }
    let flush_ns = start.elapsed().as_nanos().min(i64::MAX as u128).max(1) as u64;
    GLOBAL_TICK_TELEMETRY.record_io_uring_flush_ns(flush_ns);
    Ok(flush_ns)
}

/// Publish one snapshot to explicit disk and mirror paths. Each rename is atomic;
/// the two files are not a cross-filesystem transaction. Time includes both writes.
pub fn write_state_pair_atomic(path: &Path, mirror: &Path, data: &[u8]) -> Result<u64, String> {
    write_state_pair_atomic_detailed(path, mirror, data).map_err(|error| error.message)
}

#[derive(Debug)]
pub struct StatePublicationError {
    /// True only after the primary write, rename and parent-directory sync all
    /// succeeded. False does not assert that a failed rename/sync left no file.
    pub primary_published: bool,
    pub message: String,
}

pub fn write_state_pair_atomic_detailed(
    path: &Path,
    mirror: &Path,
    data: &[u8],
) -> Result<u64, StatePublicationError> {
    let start = Instant::now();
    write_single_file_atomic(path, data).map_err(|error| StatePublicationError {
        primary_published: false,
        message: format!("Primary portfolio durability is unconfirmed: {error}"),
    })?;
    write_single_file_atomic(mirror, data).map_err(|error| StatePublicationError {
        primary_published: true,
        message: format!("Primary portfolio is durable; mirror publication failed: {error}"),
    })?;
    let ns = start.elapsed().as_nanos().min(u64::MAX as u128).max(1) as u64;
    GLOBAL_TICK_TELEMETRY.record_io_uring_flush_ns(ns);
    Ok(ns)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_empty_path() {
        assert_eq!(write_path_atomic("", b"{}"), Err(-1));
    }

    #[test]
    fn reports_missing_parent() {
        let path = format!("/nonexistent-quant-{}/state", std::process::id());
        assert!(write_path_atomic(&path, b"{}").is_err());
    }

    #[test]
    fn explicit_mirror_failure_is_reported_after_disk_publication() {
        let root = std::env::temp_dir().join(format!("mirror-error-{}", std::process::id()));
        std::fs::create_dir_all(&root).unwrap();
        let disk = root.join("state.json");
        let mirror = root.join("missing/mirror.json");
        let error =
            write_state_pair_atomic_detailed(&disk, &mirror, b"{} replacement").unwrap_err();
        assert!(error.primary_published);
        assert!(error.message.contains("mirror publication failed"));
        assert_eq!(std::fs::read(&disk).unwrap(), b"{} replacement");
        std::fs::remove_dir_all(root).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn primary_failure_does_not_claim_confirmed_durability_or_write_mirror() {
        let root = std::env::temp_dir().join(format!("primary-error-{}", std::process::id()));
        std::fs::create_dir_all(&root).unwrap();
        let mirror = root.join("mirror.json");
        let error = write_state_pair_atomic_detailed(&root, &mirror, b"snapshot").unwrap_err();
        assert!(!error.primary_published);
        assert!(error.message.contains("durability is unconfirmed"));
        assert!(!mirror.exists());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn explicit_paths_preserve_non_utf8_filenames() {
        use std::os::unix::ffi::OsStringExt;
        let root = std::env::temp_dir().join(format!("atomic-path-{}", std::process::id()));
        std::fs::create_dir_all(&root).unwrap();
        let disk = root.join(std::ffi::OsString::from_vec(b"state-\xff.json".to_vec()));
        let mirror = root.join(std::ffi::OsString::from_vec(b"mirror-\xfe.json".to_vec()));
        write_state_pair_atomic(&disk, &mirror, b"exact paths").unwrap();
        assert_eq!(std::fs::read(&disk).unwrap(), b"exact paths");
        assert_eq!(std::fs::read(&mirror).unwrap(), b"exact paths");
        write_path_atomic(&disk, b"single exact path").unwrap();
        assert_eq!(std::fs::read(&disk).unwrap(), b"single exact path");
        assert_eq!(std::fs::read_dir(&root).unwrap().count(), 2);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn writes_atomically_and_updates_global_tick_telemetry() {
        let tmp_dir = std::env::temp_dir().join(format!("q5_uring_test_{}", std::process::id()));
        let _ = std::fs::create_dir_all(&tmp_dir);
        let file_path = tmp_dir.join("portfolio_state.json");
        let payload = br#"{"version":"1.0","mode":"PAPER"}"#;
        let ns = write_path_atomic(&file_path, payload).unwrap();
        assert!(ns > 0);
        assert_eq!(std::fs::read(&file_path).unwrap(), payload);
        assert!(GLOBAL_TICK_TELEMETRY.io_uring_flush_ns() > 0);
        let _ = std::fs::remove_dir_all(&tmp_dir);
    }
}
