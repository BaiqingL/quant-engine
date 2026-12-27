//! Explicit, non-executable agent file. Never import its contents into the
//! environment, copy it into the ledger, or include field values in errors.

use super::{parse_eth_address, HlAgentSigner};
use std::fs::OpenOptions;
use std::io::Read;
use std::path::Path;
use zeroize::Zeroizing;

const MAX_BYTES: usize = 4096;

pub(super) fn read_agent(path: &Path) -> Result<HlAgentSigner, String> {
    let mut options = OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    }
    let file = options.open(path).map_err(|_| "Cannot open agent file.")?;
    let meta = file.metadata().map_err(|_| "Cannot inspect agent file.")?;
    if !meta.is_file() {
        return Err("Expected a regular agent file.".into());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        // SAFETY: geteuid takes no arguments and has no memory preconditions.
        if meta.uid() != unsafe { libc::geteuid() } || meta.mode() & 0o077 != 0 {
            return Err(
                "The agent file must be owned by this user and private (0600 or 0400).".into(),
            );
        }
    }
    let mut input = Zeroizing::new(Vec::with_capacity(MAX_BYTES + 1));
    file.take((MAX_BYTES + 1) as u64)
        .read_to_end(&mut input)
        .map_err(|_| "Cannot read agent file.")?;
    if input.len() > MAX_BYTES {
        return Err("Agent file exceeds 4 KiB.".into());
    }
    parse(std::str::from_utf8(&input).map_err(|_| "Invalid agent file encoding.")?)
}

fn parse(text: &str) -> Result<HlAgentSigner, String> {
    let mut addr = None;
    let mut key = None;
    for line in text.lines().map(str::trim) {
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let (name, value) = line
            .strip_prefix("export ")
            .unwrap_or(line)
            .split_once('=')
            .ok_or("Expected one KEY=value per line in agent file.")?;
        let value = value.trim();
        let value = ['"', '\'']
            .into_iter()
            .find_map(|q| value.strip_prefix(q)?.strip_suffix(q))
            .unwrap_or(value);
        match name.trim() {
            "WALLET_ADDR" if addr.is_none() => addr = Some(value),
            "PRIVATE_KEY" if key.is_none() => key = Some(value),
            _ => return Err("Expected only one WALLET_ADDR and one PRIVATE_KEY.".into()),
        }
    }
    let address = parse_eth_address(addr.ok_or("Missing WALLET_ADDR.")?)
        .map_err(|_| "Invalid WALLET_ADDR.")?;
    let signer = HlAgentSigner::from_hex_key(key.ok_or("Missing PRIVATE_KEY.")?)
        .map_err(|_| "Invalid PRIVATE_KEY.")?;
    if parse_eth_address(signer.agent_address())? != address {
        return Err("WALLET_ADDR must be the public agent address matching PRIVATE_KEY.".into());
    }
    Ok(signer)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::hl_exchange::tests::SDK_TEST_PRIV_KEY;

    fn fixture() -> String {
        let signer = HlAgentSigner::from_hex_key(SDK_TEST_PRIV_KEY).unwrap();
        format!(
            "# public SDK test vector\nexport WALLET_ADDR='{}'\r\nPRIVATE_KEY=\"{}\"\r\n",
            signer.agent_address(),
            SDK_TEST_PRIV_KEY
        )
    }

    #[test]
    fn file_aliases_are_data_and_never_echo_private_material() {
        let input = fixture();
        assert!(parse(&input).is_ok());
        for invalid in [
            String::new(),
            format!("{input}PRIVATE_KEY=duplicate"),
            format!("{input}EXECUTION_MODE=LIVE"),
            format!("{input}$(false)"),
            format!(
                "WALLET_ADDR=0x{}\nPRIVATE_KEY={SDK_TEST_PRIV_KEY}",
                "ab".repeat(20)
            ),
            "WALLET_ADDR=example\nPRIVATE_KEY=do-not-log".into(),
        ] {
            let err = parse(&invalid).err().expect("input must be rejected");
            assert!(!err.contains(SDK_TEST_PRIV_KEY) && !err.contains("do-not-log"));
        }
    }

    #[cfg(unix)]
    #[test]
    fn only_regular_owner_private_agent_files_are_accepted() {
        use std::os::unix::fs::{symlink, PermissionsExt};
        let root = std::env::temp_dir().join(format!(
            "hl-file-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir(&root).unwrap();
        let file = root.join("test.env");
        std::fs::write(&file, fixture()).unwrap();
        std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o644)).unwrap();
        assert!(read_agent(&file).is_err());
        std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o600)).unwrap();
        assert!(read_agent(&file).is_ok());
        symlink(&file, root.join("symlink")).unwrap();
        assert!(read_agent(&root.join("symlink")).is_err());
        assert!(read_agent(&root).is_err());
        std::fs::remove_dir_all(root).unwrap();
    }
}
