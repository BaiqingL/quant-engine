//! Explicit, non-executable agent file. Never import its contents into the
//! environment, copy it into the ledger, or include field values in errors.

use super::{parse_eth_address, HlAgentSigner};
use std::fs::OpenOptions;
use std::io::Read;
use std::path::Path;
use zeroize::Zeroizing;

const MAX_BYTES: usize = 4096;

// systemd may keep a credential root-owned and give the dynamic service UID
// read access via a POSIX ACL. The group mode bits then describe the ACL
// *mask*, not the owning group's rights. Accept only that exact grant, in
// the manager's credential directory. Never copy plaintext into /run or disk.
#[cfg(target_os = "linux")]
fn private_systemd_grant(file: &std::fs::File, path: &Path, uid: u32) -> bool {
    use std::os::fd::AsRawFd;
    use std::os::unix::fs::MetadataExt;
    let Ok(meta) = file.metadata() else {
        return false;
    };
    let Some(directory) = std::env::var_os("CREDENTIALS_DIRECTORY") else {
        return false;
    };
    let dir = Path::new(&directory);
    if uid == 0
        || meta.uid() != 0
        || meta.gid() != 0
        || meta.mode() & 0o777 != 0o440
        || dir.parent() != Some(Path::new("/run/credentials"))
        || path != dir.join("hl-agent")
    {
        return false;
    }
    let mut acl = [0u8; 44];
    // SAFETY: the descriptor is borrowed from the already-open file. The
    // name is NUL-terminated and the output size matches the writable array.
    let count = unsafe {
        libc::fgetxattr(
            file.as_raw_fd(),
            c"system.posix_acl_access".as_ptr(),
            acl.as_mut_ptr().cast(),
            acl.len(),
        )
    };
    count == acl.len() as isize && exclusive_reader(&acl, uid)
}

#[cfg(target_os = "linux")]
fn exclusive_reader(acl: &[u8; 44], uid: u32) -> bool {
    // Linux uapi/linux/posix_acl_xattr.h. Version 2, then little-endian
    // (tag, permission, id) for owner, named user, group, mask and other.
    let expected = [
        (1u16, 4u16, u32::MAX),
        (2, 4, uid),
        (4, 0, u32::MAX),
        (16, 4, u32::MAX),
        (32, 0, u32::MAX),
    ];
    acl[..4] == 2u32.to_le_bytes()
        && acl[4..]
            .as_chunks::<8>()
            .0
            .iter()
            .zip(expected)
            .all(|(row, (tag, permission, id))| {
                row[..2] == tag.to_le_bytes()
                    && row[2..4] == permission.to_le_bytes()
                    && row[4..8] == id.to_le_bytes()
            })
}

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
        let uid = unsafe { libc::geteuid() };
        let private = meta.uid() == uid && meta.mode() & 0o077 == 0;
        #[cfg(target_os = "linux")]
        let private = private || private_systemd_grant(&file, path, uid);
        if !private {
            return Err("Use an owner-only agent file or a private systemd credential.".into());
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

    #[cfg(target_os = "linux")]
    #[test]
    fn systemd_credential_grants_read_access_only_to_the_service_uid() {
        let mut acl = [0u8; 44];
        acl[0] = 2;
        for (row, (tag, permission)) in acl[4..].as_chunks_mut::<8>().0.iter_mut().zip([
            (1, 4),
            (2, 4),
            (4, 0),
            (16, 4),
            (32, 0),
        ]) {
            row[0] = tag;
            row[2] = permission;
            row[4..].fill(0xff);
        }
        acl[16..20].copy_from_slice(&61345u32.to_le_bytes());
        assert!(exclusive_reader(&acl, 61345));
        assert!(!exclusive_reader(&acl, 61346));
        for index in [0, 4, 12, 14, 22, 30, 38] {
            let mut other = acl;
            other[index] ^= 4;
            assert!(!exclusive_reader(&other, 61345));
        }
    }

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
