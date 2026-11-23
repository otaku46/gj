"""Python AST signature provider for premises.

Extracts a canonical signature string for a function/method so that
`gj status` can detect contract-level drift (signature changed) instead of
any file modification. Signature = name + args (annotations and defaults
included) + return annotation, rendered as Python-ish source text.
"""

import ast


def _ann(node):
    return ": " + ast.unparse(node) if node is not None else ""


def _param(name, annotation, default):
    ann = _ann(annotation)
    s = name + ann
    if default is not None:
        s += (" = " if ann else "=") + ast.unparse(default)
    return s


def _arg_parts(args):
    pos = list(args.posonlyargs) + list(args.args)
    defaults = [None] * (len(pos) - len(args.defaults)) + list(args.defaults)
    parts = [_param(a.arg, a.annotation, d) for a, d in zip(pos, defaults)]
    if args.vararg is not None:
        a = args.vararg
        parts.append("*" + _param(a.arg, a.annotation, None))
    elif args.kwonlyargs:
        parts.append("*")
    for arg, d in zip(args.kwonlyargs, args.kw_defaults):
        parts.append(_param(arg.arg, arg.annotation, d))
    if args.kwarg is not None:
        a = args.kwarg
        parts.append("**" + _param(a.arg, a.annotation, None))
    return parts


def signature_of_source(source: str, func_name: str):
    """Return canonical signature text, or None if func_name not found."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name == func_name:
            args = ", ".join(_arg_parts(node.args))
            ret = " -> " + ast.unparse(node.returns) if node.returns is not None else ""
            prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
            return f"{prefix}{node.name}({args}){ret}"
    return None


def signature_of_file(path: str, func_name: str):
    with open(path, encoding="utf-8") as f:
        return signature_of_source(f.read(), func_name)
