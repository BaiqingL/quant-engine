use std::{
    fs,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
};
use web3_quant_core::{engine::HftExecutionEngine, io_uring_writer::write_path_atomic};

#[test]
fn readers_only_observe_complete_replacements() {
    let root = std::env::temp_dir().join(format!("atomic-reader-{}", std::process::id()));
    fs::create_dir_all(&root).unwrap();
    let path = root.join("state.json");
    let a = vec![b'a'; 32_768];
    let b = vec![b'b'; 7];
    write_path_atomic(path.to_str().unwrap(), &a).unwrap();
    let done = Arc::new(AtomicBool::new(false));
    let reader = {
        let path = path.clone();
        let done = done.clone();
        let a = a.clone();
        let b = b.clone();
        std::thread::spawn(move || {
            while !done.load(Ordering::Acquire) {
                let bytes = fs::read(&path).unwrap();
                assert!(bytes == a || bytes == b);
            }
        })
    };
    for i in 0..50 {
        write_path_atomic(path.to_str().unwrap(), if i % 2 == 0 { &b } else { &a }).unwrap();
    }
    done.store(true, Ordering::Release);
    reader.join().unwrap();
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn startup_rejects_corrupt_or_retired_exposure_without_overwriting() {
    let path = std::env::temp_dir().join(format!("invalid-state-{}.json", std::process::id()));
    for bytes in [
        "{",
        "{}",
        r#"{"balances":{}}"#,
        r#"{"balances":{"hft_cash_usd":10,"spot_cash_usd":"bad"}}"#,
        r#"{"spot_positions":{"SOL":{}}}"#,
        r#"{"balances":"bad" , "hft_positions":42}"#,
    ] {
        fs::write(&path, bytes).unwrap();
        assert!(
            std::panic::catch_unwind(|| HftExecutionEngine::load_or_init_state(&path)).is_err()
        );
        assert_eq!(fs::read_to_string(&path).unwrap(), bytes);
    }
    fs::remove_file(path).unwrap();
}

#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
#[test]
fn direct_linux_io_uring_write_or_explicit_unavailable_kernel() {
    use std::os::fd::AsRawFd;
    let path = std::env::temp_dir().join(format!("direct-uring-{}", std::process::id()));
    let file = fs::File::create(&path).unwrap();
    match web3_quant_core::io_uring_writer::linux_uring::try_uring_writev(
        file.as_raw_fd(),
        b"native-uring",
    ) {
        Ok(()) => {
            file.sync_all().unwrap();
            assert_eq!(fs::read(&path).unwrap(), b"native-uring");
            eprintln!("io_uring kernel write verified");
        }
        Err(-10) => {
            eprintln!("io_uring_setup unavailable on this host; atomic fallback tested separately");
            assert!(
                std::env::var_os("REQUIRE_IO_URING").is_none(),
                "REQUIRE_IO_URING set but kernel setup unavailable"
            );
        }
        Err(code) => panic!("io_uring failed after setup: {code}"),
    }
    fs::remove_file(path).unwrap();
}
