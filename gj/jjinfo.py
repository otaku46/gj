"""jj/git integration: resolve change anchors and operation ids."""

import os
import re
import subprocess


class JjError(Exception):
    def __init__(self, msg, stderr=None):
        super().__init__(msg)
        # stderr of the failing jj/git invocation, kept SEPARATE from the
        # message: rev classification must only inspect jj's own
        # diagnostics, never caller-supplied revset text echoed in args.
        self.stderr = stderr if stderr is not None else ""


class RevNotFound(JjError):
    """The rev genuinely does not resolve (missing/abandoned)."""


class RevAmbiguous(JjError):
    """The rev resolved to more than one revision."""


# jj stderr phrasing for unresolvable/ambiguous revs (observed on jj
# 0.42: "Error: Revision `x` doesn't exist", "Revset `x` didn't resolve
# to any revisions", "Revset `x` resolved to more than one revision").
# Classification is narrowed to diagnostics that NAME a revision
# context — an unrelated jj failure whose stderr happens to contain a
# marker phrase (e.g. a missing file "doesn't exist") must not enter
# the not-found fallback (R9).
_NOTFOUND_MARKERS = ("doesn't exist", "didn't resolve to any revisions")
_AMBIG_MARKERS = ("resolved to more than one", "is ambiguous")
_PARSE_MARKERS = ("failed to parse revset", "failed to parse")
_REV_CONTEXTS = ("revision", "revset", "change id", "commit id")

# jj change/commit ids are lowercase alphanumeric (k-z change ids, hex or
# k-z commit ids depending on backend) — 32..64 chars.
_ID_RE = re.compile(r"[a-z0-9]{32,64}")


def _classify_rev_error(exc):
    """Classify a failed rev-resolution jj call by its STDERR only.

    The exception message embeds the full command line (including the
    caller's revset), so scanning it would let a malformed revset that
    happens to contain a marker phrase (e.g. `x doesn't exist`) trigger
    the not-found fallback. Parse errors are observation failures, not
    resolution outcomes."""
    err = getattr(exc, "stderr", "") or ""
    low = err.lower()
    if any(m in low for m in _PARSE_MARKERS):
        return exc
    if not any(m in low for m in _REV_CONTEXTS):
        return exc
    if any(m in low for m in _NOTFOUND_MARKERS):
        return RevNotFound(str(exc), stderr=err)
    if any(m in low for m in _AMBIG_MARKERS):
        return RevAmbiguous(str(exc), stderr=err)
    return exc


def _run(args, cwd=None):
    p = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if p.returncode != 0:
        raise JjError(f"{' '.join(args)} failed: {p.stderr.strip()}",
                      stderr=p.stderr)
    return p.stdout


def _one_rev(out, rev):
    """Exactly one (change_id, commit_id) line — a revset matching
    several commits is ambiguous, never silently first-match. A single
    malformed row is an observation error, not a resolution outcome."""
    lines = [l for l in out.strip().splitlines() if l.strip()]
    if len(lines) != 1:
        if not lines:
            raise RevNotFound(f"cannot resolve rev {rev!r}: {out!r}")
        raise RevAmbiguous(
            f"rev {rev!r} resolved to {len(lines)} revisions")
    parts = lines[0].split()
    if len(parts) != 2 or not all(
            _ID_RE.fullmatch(p) for p in parts):
        raise JjError(f"malformed rev resolution for {rev!r}: {out!r}")
    return parts[0], parts[1]


def rev_template(rev, cwd=None):
    """Return (change_id, commit_id) for a jj rev (change id, commit id, @, ...)."""
    try:
        out = _run(["jj", "log", "--ignore-working-copy", "-r", rev,
                    "--no-graph",
                    "-T", 'change_id ++ " " ++ commit_id ++ "\\n"'], cwd=cwd)
    except JjError as e:
        raise _classify_rev_error(e)
    return _one_rev(out, rev)


def rev_template_at_op(rev, operation, cwd=None):
    """(change_id, commit_id) for `rev` resolved AT `operation`.

    Pins the commit coordinate to the same op observation as the
    operation id (PL-5): a concurrent jj command cannot make the pair
    disagree."""
    try:
        out = _run(["jj", "--at-op", operation, "log", "-r", rev,
                    "--no-graph",
                    "-T", 'change_id ++ " " ++ commit_id ++ "\\n"'], cwd=cwd)
    except JjError as e:
        raise _classify_rev_error(e)
    return _one_rev(out, rev)


def parent_commits(commit_id, cwd=None):
    """Parent commit ids of a commit (for rewrite-kind classification)."""
    out = _run(["jj", "log", "--ignore-working-copy", "-r", commit_id,
                "--no-graph",
                "-T", 'parents.map(|c| c.commit_id()).join(",") ++ "\\n"'],
               cwd=cwd)
    line = out.strip().splitlines()[0] if out.strip() else ""
    return [p for p in line.split(",") if p]


def tree_hash_scoped(commit_id, cwd=None):
    """(tree_id, scheme) of the commit's tree.

    scheme is "git" for a git tree id read with replace refs disabled,
    or "fallback" for the sorted (path, blob) SHA-256 digest. Identities
    are only comparable within the same scheme (R11).
    """
    env = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1")
    p = subprocess.run(["git", "rev-parse", f"{commit_id}^{{tree}}"],
                       cwd=cwd, capture_output=True, text=True, env=env)
    if p.returncode == 0:
        return p.stdout.strip(), "git"
    # Fallback: hash sorted (path, blob-hash) listing via jj file list.
    # NUL-separated: paths may contain newlines, NUL cannot appear in
    # a filename, so the listing is unambiguous (N2-R28).
    files = [p for p in _run(
        ["jj", "file", "list", "--ignore-working-copy",
         "-r", commit_id, "-T", 'path ++ "\\x00"'],
        cwd=cwd).split("\x00") if p]
    import hashlib

    h = hashlib.sha256()
    for path in sorted(files):
        content = _run(["jj", "file", "show", "--ignore-working-copy",
                        "-r", commit_id, _fileset_literal(path)], cwd=cwd)
        h.update(path.encode() + b"\0" + content.encode() + b"\0")
    return h.hexdigest(), "fallback"


def tree_hash(commit_id, cwd=None):
    """Content hash of the commit's tree.

    In a colocated git repo this is the git tree id of the commit.
    GIT_NO_REPLACE_OBJECTS disables replace refs so a local replacement
    cannot give one commit another commit's tree identity (R9/CA-2).
    """
    return tree_hash_scoped(commit_id, cwd=cwd)[0]


def current_op_info(cwd=None):
    """(operation id, description) of the latest jj operation — one op-log
    read so both coordinates come from the same observation point."""
    out = _run(["jj", "--ignore-working-copy", "op", "log", "--limit", "1",
                "--no-graph", "-T",
                "id ++ \" \" ++ description ++ \"\\n\""], cwd=cwd)
    line = out.rstrip("\n").splitlines()[0] if out.strip() else ""
    op, _, desc = line.partition(" ")
    if not op:
        raise JjError("no jj operation found")
    return op, desc


def op_log(cwd=None, limit=1000):
    """[(operation id, [parent operation ids], description)] newest-first
    from `jj op log`. Parent ids let callers validate that walked ops are
    genuine ancestors of the current operation before publishing rewrite
    mappings (CA-3)."""
    out = _run(["jj", "--ignore-working-copy", "op", "log",
                "--limit", str(limit), "--no-graph",
                "-T", 'id ++ "|" ++ parents.map(|p| p.id()).join(",")'
                ' ++ "|" ++ description.first_line() ++ "\\n"'], cwd=cwd)
    ops = []
    for line in out.splitlines():
        parts = line.split("|", 2)
        if len(parts) == 3 and parts[0]:
            parents = [p for p in parts[1].split(",") if p]
            ops.append((parts[0], parents, parts[2]))
    return ops


def op_ancestor(ancestor, descendant, cwd=None, limit=10000):
    """True when `ancestor` is a PROPER ancestor of `descendant` in the
    jj op graph — a parent-edge walk from `descendant`. False when the
    ops are equal/unrelated or the walk cannot reach `ancestor` inside
    the fetched op-log window (N2-R4 issuance check)."""
    if ancestor == descendant:
        return False
    ops = {o: ps for o, ps, _d in op_log(cwd=cwd, limit=limit)}
    if ancestor not in ops or descendant not in ops:
        return False
    seen = set()
    stack = list(ops.get(descendant) or [])
    while stack:
        cur = stack.pop()
        if cur == ancestor:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(ops.get(cur) or [])
    return False


def file_at_commit(commit_id, path, cwd=None):
    """Raw bytes of `path` in `commit_id`, or None when the path is
    absent from that commit. Other jj failures raise JjError."""
    p = subprocess.run(
        ["jj", "file", "show", "--ignore-working-copy",
         "-r", commit_id, "--", path],
        cwd=cwd, capture_output=True)
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace")
        if "no such path" in err.lower() or "not found" in err.lower():
            return None
        raise JjError(f"jj file show {path!r} failed: {err.strip()}")
    return p.stdout


def change_state_at_op(change_id, operation, cwd=None):
    """("unique", commit) | ("absent"|"ambiguous"|"error", None) —
    the resolution state of `change_id` at `operation`, distinguishing
    a genuinely absent change from divergence or a read failure
    (N2-R29). `commit_at_op` collapses all of those to None; callers
    that must prove NON-existence need the distinction."""
    try:
        out = _run(["jj", "--at-op", operation, "log", "-r", change_id,
                    "--no-graph", "-T", 'commit_id ++ "\\n"'], cwd=cwd)
    except JjError as e:
        # a revset that does not resolve at this op is genuine absence;
        # divergence or a read failure is NOT absence (N2-R29)
        try:
            raise _classify_rev_error(e)
        except RevNotFound:
            return ("absent", None)
        except RevAmbiguous:
            return ("ambiguous", None)
        except JjError:
            return ("error", None)
    lines = [l.strip() for l in out.splitlines() if l.strip()]
    if len(lines) == 1:
        return ("unique", lines[0])
    if not lines:
        return ("absent", None)
    return ("ambiguous", None)


def commit_at_op(change_id, operation, cwd=None):
    """Commit id of `change_id` as seen at `operation`, or None when the
    change cannot be resolved UNIQUELY at that op — absent, unresolvable,
    or divergent (multiple visible commits for one change id) all mean
    the version cannot be established (N1/CA-3)."""
    try:
        out = _run(["jj", "--at-op", operation, "log", "-r", change_id,
                    "--no-graph", "-T", 'commit_id ++ "\\n"'], cwd=cwd)
    except JjError:
        return None
    lines = [l.strip() for l in out.splitlines() if l.strip()]
    return lines[0] if len(lines) == 1 else None


def current_operation(cwd=None):
    """Latest jj operation id."""
    return current_op_info(cwd=cwd)[0]


def is_jj_repo(cwd=None):
    return os.path.isdir(os.path.join(cwd or os.getcwd(), ".jj"))


def conflicted_paths(commit_id, cwd=None):
    """Repo paths whose tree entry is a merge conflict at `commit_id`,
    via the stable `jj file list` template (`conflict` flag).
    NUL-separated: a path may itself contain a newline, while NUL can
    never appear in a filename — the listing stays unambiguous
    (N2-R28)."""
    out = _run(["jj", "file", "list", "--ignore-working-copy",
                "-r", commit_id,
                "-T", 'if(conflict, path ++ "\\x00", "")'], cwd=cwd)
    return sorted(p for p in out.split("\x00") if p)


def split_birth(change_id, operation, cwd=None):
    """(split_op, before_op, parent_change, split_commit) when
    `change_id` was born by a jj `split` on `operation` or one of its
    op-ancestors; else None.

    A split child is a NEW change id: it resolves UNIQUELY at the
    split op and is explicitly ABSENT at that op's parents — absence
    is proven, not inferred from a collapsed None, so divergence or a
    read failure at the parent op leaves the origin unknown
    (N2-R28/R29). An unrelated change first observed at the same
    operation resolves at the op's parents too and is never claimed.
    The parent change is the change of the commit named in the op
    description; when it cannot be resolved no origin is reported.
    `split_commit` is the child's commit AT the split op — the birth
    coordinate the origin record's destination anchor realizes."""
    try:
        ops = op_log(cwd=cwd)
    except JjError:
        return None
    opmap = {o: (ps, d) for o, ps, d in ops}
    if operation not in opmap:
        return None
    order = {o: i for i, (o, _, _) in enumerate(ops)}
    seen = {operation}
    stack = [operation]
    cands = []
    while stack:
        cur = stack.pop()
        if cur not in opmap:
            continue
        ps, desc = opmap[cur]
        if "split" in desc.lower():
            cands.append(cur)
        for p in ps:
            if p not in seen:
                seen.add(p)
                stack.append(p)
    for sop in sorted(cands, key=lambda o: order.get(o, 1 << 30)):
        ps, desc = opmap[sop]
        if len(ps) != 1:
            continue
        st, scommit = change_state_at_op(change_id, sop, cwd=cwd)
        if st != "unique":
            continue
        pst, _ = change_state_at_op(change_id, ps[0], cwd=cwd)
        if pst != "absent":
            continue
        m = re.search(r"split commit ([0-9a-fA-F]{40,64})", desc)
        parent_change = None
        if m:
            try:
                parent_change, _c = rev_template_at_op(
                    m.group(1), sop, cwd=cwd)
            except (JjError, ValueError):
                parent_change = None
        if parent_change is None:
            continue
        return sop, ps[0], parent_change, scommit
    return None


def _split_conflict_terms(inner):
    """Split a `jj debug tree` Conflicted([...]) body into top-level
    terms — commas inside File{...}/FileId("...") nesting do not split."""
    parts, depth, cur = [], 0, []
    for ch in inner:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return [p.strip() for p in parts if p.strip()]


def _fileset_literal(path):
    """Exact repo-relative file path as a jj fileset literal
    (`root-file:"..."`), so glob metacharacters in `path` cannot widen
    the match to other entries."""
    esc = path.replace("\\", "\\\\").replace('"', '\\"')
    return f'root-file:"{esc}"'


def tree_entry(commit_id, path, cwd=None):
    """("absent"|"file"|"conflict"|"other", payload) — the tree state
    of exactly `path` at `commit_id`, via `jj debug tree` with a
    fileset literal (at most one entry). The entry is matched as a
    whole string, never line-wise, so paths containing newlines stay
    unambiguous (N2-R28). Payload: file -> FileId hex, conflict ->
    term dicts, other -> raw entry text."""
    out = _run(["jj", "debug", "tree", "--ignore-working-copy",
                "-r", commit_id, _fileset_literal(path)], cwd=cwd)
    s = out[:-1] if out.endswith("\n") else out
    if not s:
        return ("absent", None)
    prefix = path + ":"
    if not s.startswith(prefix):
        raise JjError(
            f"jj debug tree entry for {path!r} reports "
            f"{s.split(':', 1)[0][:80]!r}")
    rest = s[len(prefix):].strip()
    m = re.search(r"Conflicted\(\[(.*)\]\)", rest)
    if m:
        terms = []
        for t in _split_conflict_terms(m.group(1)):
            if t == "None":
                terms.append({"object": None})
                continue
            fm = re.fullmatch(
                r'Some\(File \{ id: FileId\("([0-9a-fA-F]+)"\), '
                r"executable: (?:true|false), copy_id: CopyId\(\"\"\) \}\)",
                t)
            if not fm:
                raise JjError(
                    f"unsupported conflict term for {path!r}: {t[:120]!r}")
            terms.append({"object": fm.group(1)})
        if not terms:
            raise JjError(f"empty conflict term list for {path!r}")
        return ("conflict", terms)
    fm = re.search(r'FileId\("([0-9a-fA-F]+)"\)', rest)
    if fm and "File {" in rest:
        return ("file", fm.group(1))
    return ("other", rest[:200])


def conflict_terms(commit_id, path, cwd=None):
    """Side terms of the merge conflict at `path` in `commit_id`.

    `jj debug tree` is the only jj surface exposing the conflict value
    itself. Each term is `None` (absent side) or
    `Some(File { id: FileId("<git-blob-sha1>"), ... })`; the term order
    is jj-internal and carries no side semantics beyond position.
    Returns [{"object": hex|None}] in that order. Anything else —
    non-file terms, unparsable output — is an observation error, never
    a silently dropped side."""
    kind, payload = tree_entry(commit_id, path, cwd=cwd)
    if kind != "conflict":
        raise JjError(
            f"jj debug tree for {path!r} at {commit_id[:12]} is "
            f"{kind}, not a conflict")
    return payload
