//! A container's `/proc` describes the whole machine; the status has to show
//! the limit its users share instead.
use sbm_parser::linux::{parse_cpu, parse_mem, parse_swap};
use sbm_parser::types::cpu_used_percent;

fn host_cpu(cores: usize) -> String {
    let mut raw = String::from("cpu 900 0 100 9000 0 0 0 0 0 0\n");
    for i in 0..cores {
        raw.push_str(&format!("cpu{i} 90 0 10 900 0 0 0 0 0 0\n"));
    }
    raw
}

fn cpu(max: &str, uptime: &str, user: u64, sys: u64) -> String {
    format!(
        "{}__SBM_CGROUP__\n{max}\n{uptime} 5.00\nusage_usec {}\nuser_usec {user}\nsystem_usec {sys}\nnr_periods 1\n",
        host_cpu(64),
        user + sys
    )
}

const HOST_MEM: &str = "MemTotal: 527433728 kB\nMemFree: 75497472 kB\nMemAvailable: 397410304 kB\nSwapTotal: 8 kB\nSwapFree: 4 kB\n";

#[test]
fn cpu_is_a_share_of_the_container_quota() {
    // Ten seconds at 20 cores is 200 core-seconds, of which 50 were used.
    let before = parse_cpu(&cpu("2000000 100000", "1000.00", 100_000_000, 20_000_000));
    let after = parse_cpu(&cpu("2000000 100000", "1010.00", 140_000_000, 30_000_000));
    assert_eq!(after.len(), 21, "the total and one per shared core");
    assert_eq!((after[0].id.as_str(), after[20].id.as_str()), ("cpu", "cpu19"));
    assert!((cpu_used_percent(&before[0], &after[0]) - 25.0).abs() < 0.01);
}

#[test]
fn a_fractional_quota_still_has_a_core() {
    let cores = parse_cpu(&cpu("50000 100000", "1000.00", 0, 0));
    assert_eq!(cores.len(), 2);
    assert_eq!(cores[0].idle, 50_000);
}

#[test]
fn memory_is_the_container_limit_less_what_it_can_reclaim() {
    let raw = format!(
        "{HOST_MEM}__SBM_CGROUP__\n85899345920\n48012779520\nanon 40572583936\nfile 5494226944\ninactive_file 467353600\nactive_file 3276972032\nslab_reclaimable 910269336\n"
    );
    let mem = parse_mem(&raw).unwrap();
    assert_eq!(mem.total, 80 * 1024 * 1024);
    assert_eq!(mem.free, (85899345920 - 48012779520) / 1024);
    assert_eq!(mem.avail - mem.free, (467353600 + 3276972032 + 910269336) / 1024);
    assert_eq!(parse_swap(&raw).unwrap().total, 8);
}

#[test]
fn no_limit_or_an_unreadable_one_leaves_the_machine() {
    let host = parse_cpu(&host_cpu(64));
    for max in ["max 100000", "6400000 100000", "2000000 0", "0 100000", ""] {
        assert_eq!(parse_cpu(&cpu(max, "1000.00", 1, 1)), host, "{max}");
    }
    let machine = parse_mem(HOST_MEM).unwrap();
    for tail in ["", "max\n1024\n", "549755813888000\n1024\n", "1073741824\n"] {
        assert_eq!(
            parse_mem(&format!("{HOST_MEM}__SBM_CGROUP__\n{tail}")).unwrap(),
            machine,
            "{tail}"
        );
    }
}

/// The commands against this very machine, whichever kind it is.
#[cfg(target_os = "linux")]
#[test]
fn the_commands_run_and_parse_here() {
    use sbm_parser::commands;
    let run = |key: &str| {
        let spec = commands::LINUX.iter().find(|c| c.key == key).unwrap();
        let out = std::process::Command::new("sh").args(["-c", spec.cmd]).output().unwrap();
        String::from_utf8(out.stdout).unwrap()
    };
    let (cores, mem) = (parse_cpu(&run(commands::CPU)), parse_mem(&run(commands::MEM)).unwrap());
    println!("{} cores, {} MiB total, {} MiB available", cores.len() - 1, mem.total / 1024, mem.avail / 1024);
    assert!(cores.len() > 1 && mem.total > 0 && mem.avail <= mem.total);
}
