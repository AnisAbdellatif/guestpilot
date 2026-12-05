//! GET /ps and POST /ps/kill: the process list (filtered, by memory) and killing one.

use std::collections::HashMap;
use std::time::{Duration, Instant};

use desktop_kit::process::{self, ProcessInfo};
use serde::Deserialize;
use serde_json::{json, Map, Value};

use crate::api::Res;
use crate::check;

#[derive(Deserialize)]
pub struct KillReq {
    pid: u32,
    #[serde(default)]
    tree: bool,
}

/// CPU share per pid between two listings; a pid whose start time changed is a different process.
fn cpu_map(a: &[ProcessInfo], b: &[ProcessInfo], wall_ms: u64, cpus: u32) -> HashMap<u32, f64> {
    let before: HashMap<u32, &ProcessInfo> = a.iter().map(|p| (p.pid, p)).collect();
    b.iter()
        .filter_map(|p| {
            let old = before.get(&p.pid)?;
            (old.started == p.started).then_some(())?;
            Some((
                p.pid,
                process::cpu_percent(old.cpu_ms?, p.cpu_ms?, wall_ms, cpus),
            ))
        })
        .collect()
}

fn contains(hay: &str, needle: &str) -> bool {
    hay.to_lowercase().contains(&needle.to_lowercase())
}

fn round(v: f64, places: i32) -> f64 {
    let k = 10f64.powi(places);
    (v * k).round() / k
}

/// Filtered by name / user substring, biggest working set first, JSON without nulls.
fn shape(
    mut procs: Vec<ProcessInfo>,
    name: &str,
    user: &str,
    cpu: Option<&HashMap<u32, f64>>,
) -> Vec<Value> {
    procs.retain(|p| {
        contains(&p.name, name)
            && (user.is_empty() || p.user.as_deref().is_some_and(|u| contains(u, user)))
    });
    procs.sort_by_key(|a| std::cmp::Reverse(a.memory));
    procs
        .into_iter()
        .map(|p| {
            let mut o = Map::new();
            o.insert("pid".into(), json!(p.pid));
            o.insert("ppid".into(), json!(p.ppid));
            o.insert("name".into(), json!(p.name));
            let optional = [
                ("cmdline", p.cmdline.map(Value::from)),
                ("session", p.session.map(Value::from)),
                ("user", p.user.map(Value::from)),
                (
                    "cpu_s",
                    p.cpu_ms.map(|ms| json!(round(ms as f64 / 1000.0, 2))),
                ),
                (
                    "cpu_percent",
                    cpu.and_then(|c| c.get(&p.pid)).map(|v| json!(round(*v, 1))),
                ),
                (
                    "memory_mb",
                    p.memory.map(|b| json!(round(b as f64 / 1_048_576.0, 1))),
                ),
                ("started", p.started.map(Value::from)),
            ];
            o.extend(
                optional
                    .into_iter()
                    .filter_map(|(k, v)| Some((k.to_string(), v?))),
            );
            Value::Object(o)
        })
        .collect()
}

pub fn get(q: &HashMap<String, String>) -> Res<Value> {
    let sample = check::sample_ms(q.get("sample_ms").map(String::as_str))?;
    let first = process::list()?;
    let (procs, cpu) = if sample == 0 {
        (first, None)
    } else {
        let t = Instant::now();
        std::thread::sleep(Duration::from_millis(sample));
        let second = process::list()?;
        let wall = t.elapsed().as_millis() as u64;
        let cpus = std::thread::available_parallelism().map_or(1, |n| n.get() as u32);
        let map = cpu_map(&first, &second, wall, cpus);
        (second, Some(map))
    };
    let name = q.get("name").map_or("", String::as_str);
    let user = q.get("user").map_or("", String::as_str);
    Ok(Value::Array(shape(procs, name, user, cpu.as_ref())))
}

/// `from`, its parent, grandparent, ... (stops at a loop or a missing parent).
pub(crate) fn ancestry(rows: &[(u32, u32)], from: u32) -> Vec<u32> {
    let mut chain = vec![from];
    while let Some(&(_, parent)) = rows.iter().find(|r| r.0 == *chain.last().unwrap_or(&0)) {
        if parent == 0 || chain.contains(&parent) || chain.len() > 64 {
            break;
        }
        chain.push(parent);
    }
    chain
}

pub fn kill(r: KillReq) -> Res<Value> {
    let rows: Vec<(u32, u32)> = process::list()?.iter().map(|p| (p.pid, p.ppid)).collect();
    check::kill_guard(r.pid, r.tree, &ancestry(&rows, std::process::id()))?;
    process::kill(r.pid, r.tree)?;
    Ok(json!({ "ok": true }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(pid: u32, name: &str, user: Option<&str>, mem: Option<u64>) -> ProcessInfo {
        ProcessInfo {
            pid,
            ppid: 1,
            name: name.into(),
            cmdline: None,
            session: Some(1),
            user: user.map(Into::into),
            cpu_ms: Some(2500),
            memory: mem,
            started: Some(100),
        }
    }

    fn sample() -> Vec<ProcessInfo> {
        vec![
            p(1, "small.exe", Some("PC\\bob"), Some(1 << 20)),
            p(
                2,
                "Guestpilot-Agent.exe",
                Some("NT AUTHORITY\\SYSTEM"),
                Some(30 << 20),
            ),
            p(3, "guestpilot-agent.exe", None, None),
            p(4, "big.exe", Some("NT AUTHORITY\\SYSTEM"), Some(500 << 20)),
        ]
    }

    #[test]
    fn sorts_by_memory_and_filters_case_insensitively() {
        let all: Vec<u64> = shape(sample(), "", "", None)
            .iter()
            .map(|v| v["pid"].as_u64().unwrap())
            .collect();
        assert_eq!(all, [4, 2, 1, 3]);
        let h = shape(sample(), "GUESTPILOT-AGENT", "", None);
        assert_eq!(h.len(), 2);
        let s = shape(sample(), "", "system", None);
        assert_eq!(s.len(), 2);
        assert!(shape(sample(), "helper", "bob", None).is_empty());
    }

    #[test]
    fn omits_nulls_and_scales_units() {
        let v = &shape(sample(), "guestpilot-agent.exe", "", None)[1];
        assert_eq!(
            v,
            &json!({ "pid": 3, "ppid": 1, "name": "guestpilot-agent.exe", "session": 1, "cpu_s": 2.5, "started": 100 })
        );
        let v = &shape(sample(), "big", "", Some(&HashMap::from([(4, 12.34)])))[0];
        assert_eq!(
            (v["memory_mb"].clone(), v["cpu_percent"].clone()),
            (json!(500.0), json!(12.3))
        );
    }

    #[test]
    fn cpu_map_skips_reused_pids_and_unreadable_times() {
        let a = vec![
            p(1, "a", None, None),
            p(2, "b", None, None),
            p(3, "c", None, None),
        ];
        let mut b = a.clone();
        b[0].cpu_ms = Some(3500);
        b[1].started = Some(999);
        b[2].cpu_ms = None;
        let m = cpu_map(&a, &b, 1000, 2);
        assert_eq!(m.len(), 1);
        assert_eq!(m[&1], 50.0);
    }

    #[test]
    fn ancestry_walks_up_and_survives_loops() {
        let rows = [(10, 5), (5, 1), (1, 0)];
        assert_eq!(ancestry(&rows, 10), [10, 5, 1]);
        assert_eq!(ancestry(&[(1, 2), (2, 1)], 1), [1, 2]);
        assert_eq!(ancestry(&[], 7), [7]);
    }
}
