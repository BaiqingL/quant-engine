//! Inspect a named Unified agent through public /info requests only.

use std::process::ExitCode;
use web3_quant_core::hl_exchange::HlLiveExecutor;

fn main() -> ExitCode {
    let mut args = std::env::args_os().skip(1);
    let (Some(path), None) = (args.next(), args.next()) else {
        eprintln!("Usage: hl_account_check <path to owner-only agent file>");
        return ExitCode::FAILURE;
    };
    match HlLiveExecutor::inspect_agent_file(path.as_ref()) {
        Ok(report) => {
            println!(
                "{}",
                serde_json::to_string_pretty(&report).expect("serialize account report")
            );
            ExitCode::SUCCESS
        }
        Err(reason) => {
            eprintln!("Account check failed. {reason}");
            ExitCode::FAILURE
        }
    }
}
