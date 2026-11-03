//! Persistent thread-local Linux `io_uring` async state writer with atomic POSIX `.tmp` rename.

#[cfg(target_os = "linux")]
mod linux_uring {
    use std::cell::RefCell;
    use std::fs::OpenOptions;
    use std::os::unix::io::AsRawFd;
    use std::ptr;

    const SYS_IO_URING_SETUP: usize = 425;
    const SYS_IO_URING_ENTER: usize = 426;
    const IORING_OP_WRITE: u8 = 23;
    const IORING_ENTER_GETEVENTS: u32 = 1;

    #[repr(C)]
    #[derive(Default)]
    struct IoSqRingOffsets {
        head: u32, tail: u32, ring_mask: u32, ring_entries: u32,
        flags: u32, dropped: u32, array: u32, resv1: u32, user_addr: u64,
    }

    #[repr(C)]
    #[derive(Default)]
    struct IoCqRingOffsets {
        head: u32, tail: u32, ring_mask: u32, ring_entries: u32,
        overflow: u32, cqes: u32, flags: u32, resv1: u32, user_addr: u64,
    }

    #[repr(C)]
    #[derive(Default)]
    struct IoUringParams {
        sq_entries: u32, cq_entries: u32, flags: u32, sq_thread_cpu: u32,
        sq_thread_idle: u32, features: u32, wq_fd: u32, resv: [u32; 3],
        sq_off: IoSqRingOffsets, cq_off: IoCqRingOffsets,
    }

    #[repr(C)]
    struct IoUringSqe {
        opcode: u8, flags: u8, ioprio: u16, fd: i32, off: u64, addr: u64,
        len: u32, rw_flags: u32, user_data: u64, buf_index: u16,
        personality: u16, splice_fd_in: i32, pad2: [u64; 2],
    }

    extern "C" {
        fn syscall(num: usize, ...) -> isize;
        fn mmap(addr: *mut u8, length: usize, prot: i32, flags: i32, fd: i32, offset: i64) -> *mut u8;
    }

    const PROT_READ_WRITE: i32 = 0x1 | 0x2;
    const MAP_SHARED_POPULATE: i32 = 0x01 | 0x08000;

    struct PersistentRing {
        ring_fd: i32,
        sq_ptr: *mut u8,
        cq_ptr: *mut u8,
        sqes_ptr: *mut IoUringSqe,
        params: IoUringParams,
    }

    impl PersistentRing {
        unsafe fn new() -> Result<Self, i32> {
            let mut params = IoUringParams::default();
            let fd = syscall(SYS_IO_URING_SETUP, 8u32, &mut params as *mut IoUringParams) as i32;
            if fd < 0 {
                return Err(-10);
            }
            let sq_sz = (params.sq_off.array as usize) + (params.sq_entries as usize) * 4;
            let cq_sz = (params.cq_off.cqes as usize) + (params.cq_entries as usize) * 16;
            let sq_ptr = mmap(ptr::null_mut(), sq_sz, PROT_READ_WRITE, MAP_SHARED_POPULATE, fd, 0);
            let cq_ptr = mmap(ptr::null_mut(), cq_sz, PROT_READ_WRITE, MAP_SHARED_POPULATE, fd, 0x8000000);
            let sqes_ptr = mmap(
                ptr::null_mut(),
                (params.sq_entries as usize) * std::mem::size_of::<IoUringSqe>(),
                PROT_READ_WRITE,
                MAP_SHARED_POPULATE,
                fd,
                0x10000000,
            ) as *mut IoUringSqe;
            Ok(Self { ring_fd: fd, sq_ptr, cq_ptr, sqes_ptr, params })
        }

        unsafe fn submit_write(&self, fd: i32, data: &[u8]) -> Result<(), i32> {
            let sq_tail_ptr = self.sq_ptr.add(self.params.sq_off.tail as usize) as *mut u32;
            let sq_mask = *(self.sq_ptr.add(self.params.sq_off.ring_mask as usize) as *const u32);
            let sq_array = self.sq_ptr.add(self.params.sq_off.array as usize) as *mut u32;

            let tail = *sq_tail_ptr;
            let idx = tail & sq_mask;
            let sqe = &mut *self.sqes_ptr.add(idx as usize);
            *sqe = std::mem::zeroed();
            sqe.opcode = IORING_OP_WRITE;
            sqe.fd = fd;
            sqe.addr = data.as_ptr() as u64;
            sqe.len = data.len() as u32;
            sqe.user_data = 1;

            *sq_array.add(idx as usize) = idx;
            std::sync::atomic::fence(std::sync::atomic::Ordering::Release);
            *sq_tail_ptr = tail.wrapping_add(1);

            let ret = syscall(SYS_IO_URING_ENTER, self.ring_fd, 1u32, 1u32, IORING_ENTER_GETEVENTS, ptr::null::<u8>(), 0usize);
            if ret < 0 {
                return Err(-11);
            }
            let cq_head_ptr = self.cq_ptr.add(self.params.cq_off.head as usize) as *mut u32;
            *cq_head_ptr = (*cq_head_ptr).wrapping_add(1);
            Ok(())
        }
    }

    thread_local! {
        static THREAD_RING: RefCell<Option<PersistentRing>> = RefCell::new(None);
    }

    pub fn uring_write_file(path: &str, data: &[u8]) -> Result<u64, i32> {
        let t0 = std::time::Instant::now();
        let file = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(true)
            .open(path)
            .map_err(|_| -1)?;
        let fd = file.as_raw_fd();

        THREAD_RING.with(|cell| {
            let mut opt = cell.borrow_mut();
            if opt.is_none() {
                *opt = Some(unsafe { PersistentRing::new()? });
            }
            if let Some(ref ring) = *opt {
                unsafe { ring.submit_write(fd, data)? };
            }
            Ok(t0.elapsed().as_nanos() as u64)
        })
    }
}

pub fn write_state_atomic(path_ptr: *const u8, path_len: usize, data_ptr: *const u8, data_len: usize) -> i64 {
    if path_ptr.is_null() || data_ptr.is_null() || path_len == 0 {
        return -1;
    }
    let path_slice = unsafe { std::slice::from_raw_parts(path_ptr, path_len) };
    let data_slice = unsafe { std::slice::from_raw_parts(data_ptr, data_len) };
    let path_str = match std::str::from_utf8(path_slice) {
        Ok(s) => s,
        Err(_) => return -2,
    };

    #[cfg(target_os = "linux")]
    {
        let pid = std::process::id();
        let ns_id = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let shm_tmp = format!("/dev/shm/q5_portfolio_state.json.{}.{}.tmp", pid, ns_id);
        if linux_uring::uring_write_file(&shm_tmp, data_slice).is_ok() {
            let _ = std::fs::rename(&shm_tmp, "/dev/shm/q5_portfolio_state.json");
        }
        let tmp_path = format!("{}.{}.{}.uring.tmp", path_str, pid, ns_id);
        match linux_uring::uring_write_file(&tmp_path, data_slice) {
            Ok(ns) => {
                let _ = std::fs::rename(&tmp_path, path_str);
                ns as i64
            }
            Err(code) => code as i64,
        }
    }
    #[cfg(not(target_os = "linux"))]
    {
        -99
    }
}
