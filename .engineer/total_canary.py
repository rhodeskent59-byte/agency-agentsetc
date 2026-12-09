#!/usr/bin/env python3
"""One synthetic Claude canary, with fixed independent Docker checks."""
import argparse
import ast
import json
import os
from pathlib import Path

from engineer01_structured import Contract, claude, docker_runner, parse_candidate, verify

ORIGINAL = """def total(xs):
    s = 0
    for i in range(len(xs) - 1):
        s += xs[i]
    return s
"""
KNOWN_EDIT = "def total(xs):\n    return sum(xs)\n"
HARNESS = """
if __name__ == "__main__":
    import json
    import sys
    print(json.dumps(total(json.loads(sys.argv[1]))))
"""
TASK = "Fix total(xs) to add every integer, including the final integer, and keep returning zero for an empty list."
CASES = [
    Contract(kind, name, (json.dumps(xs),), "", 0, str(expected) + "\n")
    for kind, name, xs, expected in (
        ("acceptance", "last-item", [2, 3, 5], 10),
        ("acceptance", "singleton", [9], 9),
        ("regression", "empty", [], 0),
        ("regression", "zero-last", [3, -1, 0], 2),
    )
]

def bind_candidate(raw):
    candidate = parse_candidate(raw)
    nodes = ast.parse(candidate).body
    if len(nodes) != 1 or not isinstance(nodes[0], ast.FunctionDef):
        raise ValueError("Only the total function is allowed, never tests or a harness.")
    node = nodes[0]
    args = node.args
    if (node.name != "total" or node.decorator_list or node.returns or getattr(node, "type_params", [])
        or args.posonlyargs or [a.arg for a in args.args] != ["xs"] or args.args[0].annotation
        or args.vararg or args.kwonlyargs or args.kwarg or args.defaults):
        raise ValueError("Keep the signature total(xs) unchanged.")
    return json.dumps({"source": candidate + HARNESS})

def main():
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true")
    mode.add_argument("--allow-claude", action="store_true", help="May charge your Anthropic account.")
    p.add_argument("--model")
    p.add_argument("--out", required=True)
    a = p.parse_args()
    if a.offline:
        generator = lambda *_: json.dumps({"source": KNOWN_EDIT})
    else:
        key = os.getenv("ANTHROPIC_API_KEY", "").strip()
        model = a.model or os.getenv("ANTHROPIC_MODEL", "")
        if not key or not model:
            p.error("Set ANTHROPIC_API_KEY securely and supply a structured-output Claude model.")
        generator = claude(model, key)
    directory = Path(a.out)
    directory.mkdir(mode=0o700)
    def propose(task, _wrapped, feedback):
        # The fixed harness and expected results are not sent to the provider.
        return bind_candidate(generator(task, ORIGINAL, feedback))
    result, diff = verify(ORIGINAL + HARNESS, TASK, CASES, docker_runner, propose,
                          attempts=1 if a.offline else 3)
    result["provider"] = "offline-candidate" if a.offline else "Claude"
    (directory / "receipt.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    if diff:
        filename = "verified.patch" if result["verdict"] == "Verified" else "unverified.patch"
        (directory / filename).write_text(diff, encoding="utf-8")
    print(result["verdict"] + ": " + result["reason"])
    return 0 if result["verdict"] == "Verified" else 1

if __name__ == "__main__":
    raise SystemExit(main())
