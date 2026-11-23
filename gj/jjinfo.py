"""jj/git integration: resolve change anchors and operation ids."""

import os
import subprocess


class JjError(Exception):
    pass


def _run(args, cwd=None):
    p = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if p.returncode != 0:
        raise JjError(f"{' '.join(args)} failed: {p.stderr.strip()}")
    return p.stdout


def rev_template(rev, cwd=None):
    """Return (change_id, commit_id) for a jj rev (change id, commit id, @, ...)."""
    out = _run(["jj", "log", "-r", rev, "--no-graph",
                "-T", 'change_id ++ " " ++ commit_id ++ "\\n"'], cwd=cwd)
    line = out.strip().splitlines()[0] if out.strip() else ""
    parts = line.split()
    if len(parts) < 2:
        raise JjError(f"cannot resolve rev {rev!r}: {out!r}")
    return parts[0], parts[1]


def parent_commits(commit_id, cwd=None):
    """Parent commit ids of a commit (for rewrite-kind classification)."""
    out = _run(["jj", "log", "-r", commit_id, "--no-graph",
                "-T", 'parents.map(|c| c.commit_id()).join(",") ++ "\\n"'],
               cwd=cwd)
    line = out.strip().splitlines()[0] if out.strip() else ""
    return [p for p in line.split(",") if p]


def tree_hash(commit_id, cwd=None):
    """Content hash of the commit's tree.

    In a colocated git repo this is the git tree id of the commit.
    """
    try:
        return _run(["git", "rev-parse", f"{commit_id}^{{tree}}"], cwd=cwd).strip()
    except JjError:
        # Fallback: hash sorted (path, blob-hash) listing via jj file list.
        files = _run(["jj", "file", "list", "-r", commit_id], cwd=cwd).splitlines()
        import hashlib

        h = hashlib.sha256()
        for path in sorted(files):
            content = _run(["jj", "file", "show", "-r", commit_id, path], cwd=cwd)
            h.update(path.encode() + b"\0" + content.encode() + b"\0")
        return h.hexdigest()


def current_operation(cwd=None):
    """Latest jj operation id."""
    out = _run(["jj", "op", "log", "--limit", "1", "--no-graph", "-T", "id ++ \"\\n\""], cwd=cwd)
    op = out.strip().splitlines()[0] if out.strip() else ""
    if not op:
        raise JjError("no jj operation found")
    return op


def is_jj_repo(cwd=None):
    return os.path.isdir(os.path.join(cwd or os.getcwd(), ".jj"))
