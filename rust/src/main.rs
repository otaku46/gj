//! gj-rs — Rust port of the gj CLI/ledger contract.
//! Parity target: `python3 -m gj <cmd>` (gj/cli.py + gj/store.py).

mod canon;
mod cmds;
mod jjinfo;
mod ledger;
mod premise;
mod records;
mod why;

use cmds::{Args, CmdError};
use serde_json::Value;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

fn main() -> ExitCode {
    let argv: Vec<String> = std::env::args().skip(1).collect();
    let cwd = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    let Some(cmd) = argv.first() else {
        usage();
        return ExitCode::from(64);
    };
    let rest = &argv[1..];
    let result: Result<Value, CmdError> = dispatch(cmd, rest, &cwd);
    match result {
        Ok(v) => {
            println!("{}", serde_json::to_string_pretty(&v).unwrap());
            ExitCode::SUCCESS
        }
        Err(e) => {
            eprintln!("gj-rs: {e}");
            ExitCode::from(1)
        }
    }
}

fn usage() {
    eprintln!(
        "usage: gj-rs <cmd> [args]\n\
         \x20 init | decide | confirm | grant | revoke | observe | premise | status\n\
         \x20 conflicts | conflict | defeats | resolves | acknowledges\n\
         \x20 evidence | evidence-event | why <change>\n\
         \x20 verify | revinfo <rev>"
    );
}

/// Per-command argument contract, mirroring the Python argparse setup in
/// gj/cli.py main(). Validated BEFORE any jj observation or ledger write:
/// unknown options, stray positionals, missing values, and absent required
/// options are all rejected up front.
struct Spec {
    /// value-taking --options
    opts: &'static [&'static str],
    /// store_true flags
    bools: &'static [&'static str],
    /// (min, max) positional arguments
    pos: (usize, usize),
    /// options argparse marks required=True
    req: &'static [&'static str],
}

const ACTOR: &[&str] = &["actor"];

fn spec_for(cmd: &str) -> Option<Spec> {
    use Spec as S;
    Some(match cmd {
        "init" => S { opts: ACTOR, bools: &[], pos: (0, 0), req: &[] },
        "decide" => S {
            opts: &[
                "event-id", "reason", "claim", "level", "conclusion",
                "proposal", "compared-json", "author", "outcome",
                "item-reason", "milestone", "milestone-flag",
                "actor", "evidence-cmd", "evidence-claim",
                "evidence-method", "conflict",
            ],
            bools: &["replayable"],
            pos: (0, 0),
            req: &["reason"],
        },
        "confirm" => S {
            opts: &["actor", "token"], bools: &[], pos: (1, 1), req: &[],
        },
        "grant" => S {
            opts: &["to", "ops", "judgment", "actor", "token"],
            bools: &[], pos: (0, 0), req: &["to", "judgment"],
        },
        "revoke" => S {
            opts: &["authority", "judgment", "actor", "token"],
            bools: &[], pos: (0, 0), req: &["authority", "judgment"],
        },
        "observe" => S {
            opts: &["rev", "actor"], bools: &[], pos: (0, 0), req: &[],
        },
        "premise" => S {
            opts: &["key", "ast"], bools: &[], pos: (1, 1), req: &[],
        },
        "status" => S { opts: ACTOR, bools: &[], pos: (0, 0), req: &[] },
        "conflicts" => S { opts: &[], bools: &[], pos: (0, 0), req: &[] },
        "conflict" => S {
            opts: &["participants", "kind", "actor", "token"],
            bools: &[], pos: (0, 0), req: &["participants", "kind"],
        },
        "defeats" => S {
            opts: &["from", "to", "actor", "token"],
            bools: &[], pos: (0, 0), req: &["from", "to"],
        },
        "resolves" => S {
            opts: &["judgment", "conflict", "selected", "actor", "token"],
            bools: &[], pos: (0, 0),
            req: &["judgment", "conflict", "selected"],
        },
        "acknowledges" => S {
            opts: &["judgment", "conflict", "actor", "token"],
            bools: &[], pos: (0, 0), req: &["judgment", "conflict"],
        },
        "evidence" => S { opts: &[], bools: &[], pos: (1, 1), req: &[] },
        "evidence-event" => S {
            opts: &["kind", "reason", "resource", "attestation",
                   "verification", "actor", "token"],
            bools: &[], pos: (1, 1), req: &["kind"],
        },
        "why" => S { opts: ACTOR, bools: &[], pos: (1, 1), req: &[] },
        "verify" => S { opts: &[], bools: &[], pos: (0, 0), req: &[] },
        "revinfo" => S { opts: &[], bools: &[], pos: (1, 1), req: &[] },
        _ => return None,
    })
}

fn validate_args(cmd: &str, args: &cmds::Args) -> Result<(), CmdError> {
    let spec = spec_for(cmd)
        .ok_or_else(|| CmdError::Msg(format!("unknown command: {cmd}")))?;
    for key in args.opts.keys() {
        if !spec.opts.contains(&key.as_str()) {
            return Err(CmdError::Msg(format!(
                "unrecognized arguments: --{key}"
            )));
        }
    }
    for key in &args.flags {
        if !spec.bools.contains(&key.as_str()) {
            return Err(CmdError::Msg(format!(
                "unrecognized arguments: --{key}"
            )));
        }
    }
    let n = args.positional.len();
    if n < spec.pos.0 || n > spec.pos.1 {
        return Err(CmdError::Msg(if spec.pos.0 == spec.pos.1 {
            format!("unrecognized arguments: expected {} positional", spec.pos.0)
        } else {
            format!("unrecognized arguments: expected at most {} positional", spec.pos.1)
        }));
    }
    for key in spec.req {
        if !args.opts.contains_key(*key) {
            return Err(CmdError::Msg(format!(
                "the following arguments are required: --{key}"
            )));
        }
    }
    Ok(())
}

fn dispatch(cmd: &str, rest: &[String], cwd: &Path) -> Result<Value, CmdError> {
    // --replayable is the only store_true flag in the Python CLI
    let args = cmds::parse_args(rest, &["replayable"])
        .map_err(CmdError::Msg)?;
    validate_args(cmd, &args)?;
    match cmd {
        "init" => cmds::cmd_init(cwd, &args),
        "decide" => cmds::cmd_decide(cwd, &args),
        "confirm" => cmds::cmd_confirm(cwd, &args),
        "grant" => cmds::cmd_grant(cwd, &args),
        "revoke" => cmds::cmd_revoke(cwd, &args),
        "observe" => cmds::cmd_observe(cwd, &args),
        "premise" => cmds::cmd_premise(cwd, &args),
        "status" => cmds::cmd_status(cwd, &args),
        "conflicts" => {
            let ledger = ledger::find(cwd)?;
            cmds::cmd_conflicts(&ledger)
        }
        "conflict" => cmds::cmd_conflict(cwd, &args),
        "defeats" => cmds::cmd_defeats(cwd, &args),
        "resolves" => cmds::cmd_resolves(cwd, &args),
        "acknowledges" => cmds::cmd_acknowledges(cwd, &args),
        "evidence" => {
            let ledger = ledger::find(cwd)?;
            cmds::cmd_evidence(&ledger, &args)
        }
        "evidence-event" => cmds::cmd_evidence_event(cwd, &args),
        "why" => run_why(cwd, &args),
        "verify" => run_verify(cwd),
        "revinfo" => run_revinfo(cwd, args.positional.first().map(String::as_str).unwrap_or("")),
        _ => {
            usage();
            Err(CmdError::Msg(format!("unknown command: {cmd}")))
        }
    }
}

/// `gj why` — mirrors cmd_why: auto-observe jj (_sync_jj) first, then the
/// pure derivation at the post-sync head.
fn run_why(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let target = args
        .positional
        .first()
        .cloned()
        .ok_or_else(|| CmdError::Msg("why requires a change argument".into()))?;
    let mut ledger = ledger::find(cwd)?;
    let actor = args.actor();
    let root = jjinfo::jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    cmds::sync_jj(&mut ledger, &repo_root, &actor, "@")?;
    why::cmd_why(&ledger, &target).map_err(Into::into)
}

/// Recompute ObjectIds for every stored object (canon parity check).
fn run_verify(cwd: &Path) -> Result<Value, CmdError> {
    let ledger = ledger::find(cwd)?;
    let (checked, bad) = ledger.verify_objects()?;
    if bad.is_empty() {
        Ok(serde_json::json!({"objects": checked, "mismatched": bad}))
    } else {
        Err(CmdError::Ledger(ledger::LedgerError(format!(
            "{} object id mismatches",
            bad.len()
        ))))
    }
}

/// Restore the visible object set at an explicit revision and report a
/// type histogram + record count (parity with store.visible_objects).
fn run_revinfo(cwd: &Path, rev: &str) -> Result<Value, CmdError> {
    if rev.is_empty() {
        return Err(CmdError::Msg("revinfo requires a revision".into()));
    }
    let ledger = ledger::find(cwd)?;
    let objs = ledger.visible_objects(Some(rev))?;
    let mut hist: std::collections::BTreeMap<String, usize> =
        std::collections::BTreeMap::new();
    for (rt, _) in objs.map.values() {
        *hist.entry(rt.clone()).or_default() += 1;
    }
    Ok(serde_json::json!({"revision": rev, "objects": objs.map.len(),
                          "types": hist}))
}
