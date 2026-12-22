//! Process identity on Linux: a pid plus its start time from /proc, so a
//! reused pid never passes as the bound target.

use freefall_client_core::privacy::ProcessProbe;

/// Field 22 (starttime, clock ticks since boot) of /proc/<pid>/stat. The
/// command name (field 2) is in parentheses and may hold spaces or ')', so
/// parse after the last ')'. A zombie or dead process (state Z or X) has
/// exited: its stat file only waits for the parent, so it has no start time.
pub fn start_time_from_stat(stat: &str) -> Option<u64> {
    let rest = &stat[stat.rfind(')')? + 1..];
    // rest starts at field 3 (state); starttime is field 22, so index 19 here.
    let mut fields = rest.split_whitespace();
    if matches!(fields.next()?, "Z" | "X" | "x") {
        return None;
    }
    fields.nth(18)?.parse().ok()
}

/// Reads /proc on Linux; on other systems it knows no process.
pub struct ProcProbe;

impl ProcessProbe for ProcProbe {
    fn start_time(&self, pid: u32) -> Option<u64> {
        if cfg!(target_os = "linux") {
            // Bytes, not a string: the name may not be valid UTF-8.
            let stat = std::fs::read(format!("/proc/{pid}/stat")).ok()?;
            start_time_from_stat(&String::from_utf8_lossy(&stat))
        } else {
            None
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_start_time_even_with_odd_command_names() {
        let stat = "4242 (my app) (x)) S 1 4242 4242 0 -1 4194560 1000 0 0 0 12 3 0 0 20 0 4 0 987654 123456789 2000";
        assert_eq!(start_time_from_stat(stat), Some(987654));
        assert_eq!(start_time_from_stat("garbage"), None);
        assert_eq!(start_time_from_stat("1 (x) S 1 2"), None);
    }

    /// The kernel cuts the name to 15 bytes, which can split a character:
    /// the stat line is then not valid UTF-8.
    #[cfg(target_os = "linux")]
    #[test]
    fn reads_a_process_whose_name_is_not_utf8() {
        use std::os::unix::process::CommandExt;
        let dir = std::env::temp_dir().join(format!("freefall-proc-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let link = dir.join("блокнот1"); // 15 bytes
        let split = dir.join("редакторы"); // 18 bytes, cut inside the 8th letter
        let mut seen = Vec::new();
        for path in [&link, &split] {
            std::os::unix::fs::symlink("/bin/sleep", path).unwrap();
            let mut child = std::process::Command::new(path).arg0("sleep").arg("30").spawn().unwrap();
            seen.push(ProcProbe.start_time(child.id()));
            child.kill().unwrap();
            child.wait().unwrap();
        }
        std::fs::remove_dir_all(&dir).unwrap();
        assert!(seen.iter().all(Option::is_some), "{seen:?}");
    }

    /// An exited process its parent has not reaped still has a stat file.
    #[cfg(target_os = "linux")]
    #[test]
    fn an_exited_but_unreaped_process_is_gone() {
        let mut child = std::process::Command::new("/bin/sleep").arg("30").spawn().unwrap();
        let pid = child.id();
        assert!(ProcProbe.start_time(pid).is_some());
        child.kill().unwrap();
        let mut after = ProcProbe.start_time(pid);
        for _ in 0..200 {
            if after.is_none() {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(10));
            after = ProcProbe.start_time(pid);
        }
        child.wait().unwrap();
        assert_eq!(after, None);
    }
}
