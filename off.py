#!/usr/bin/env python3
"""The off switch: takes logos down everywhere at once, or puts them back, ready to commit.

    python3 off.py KEY [KEY ...]   one brand or several: tbank, payees:atb, marks:visa
    python3 off.py networks        the marks of every payment system
    python3 off.py all             every logo in the catalog
    python3 off.py --back WHAT     put back what was taken down: the same words

It runs withdraw.py, build.py, credits.py and their checks. A key whose very logo another key has
takes that one down too, for it is the same owner's picture. Nothing is committed: commit
everything it changed, the same day, and push. The app (2.7.12 and later) deletes the logos from
the phone at its next look at the index, within a day, and shows letters and names; older builds
get the neutral pictures. The same from a phone: GitHub › Actions › Take logos down › Run workflow.
"""

import argparse
import subprocess
import sys

sys.dont_write_bytecode = True
import build  # noqa: E402
import withdraw  # noqa: E402


def every_name(packs):
    """Every entry of the packs as withdraw.py wants it named: by its kind where a bank and a payee share a key."""
    kinds = {}
    for _, kind, logos in packs:
        for key in logos:
            kinds.setdefault(key, set()).add(kind)
    return [name for key in sorted(kinds)
            for name in ([key] if len(kinds[key]) == 1 else [f"banks:{key}", f"payees:{key}"])]


def marks(group=None):
    data = build.parse_json((build.MARKS_DIR / build.MARKS_FILE).read_text(encoding="utf-8"))
    groups = [data[group]] if group else data.values()
    return [f"marks:{mark['key']}" for items in groups for mark in items if "logo_of" not in mark]


def with_the_same_logo(names, packs, withdrawn):
    """`names`, and every other entry whose logo is one of theirs."""
    known = {}
    for name in every_name(packs):
        only, _, key = name.rpartition(":")
        known[name] = {path.read_bytes() for _, kind, logos in packs
                       if only in ("", kind) for k, path in logos.items() if k == key}
    names = list(names)
    for name in names:  # grows as it goes
        only, _, key = name.rpartition(":")
        if only == "marks":
            continue
        pictures = set().union(*(known[n] for n in known if n in (name, f"banks:{name}", f"payees:{name}")), set())
        for other, theirs in known.items():
            kind, _, other_key = other.rpartition(":")
            if theirs & pictures and other not in names and other_key not in names and not off(other, withdrawn):
                print(f"{other} has the same logo, so it goes too")
                names.append(other)
    return names


def off(name, withdrawn):
    return name in withdrawn or name.rpartition(":")[2] in withdrawn and not name.startswith("marks:")


def run(*command):
    print(f"$ python3 {' '.join(command)}", flush=True)
    if subprocess.run([sys.executable, *command], cwd=build.ROOT).returncode != 0:
        sys.exit("✗ stopped: put it right, or go back with git checkout . && git clean -fd index packs marks")


def main():
    parser = argparse.ArgumentParser(description="Take logos down everywhere at once, or put them back.")
    parser.add_argument("what", nargs="+", metavar="WHAT", help="keys, networks or all")
    parser.add_argument("--back", action="store_true", help="put them back")
    args = parser.parse_args()
    if build.git("status", "--porcelain", "--", "packs", "marks", "meta", "index").stdout.strip():
        sys.exit("✗ packs/, marks/, meta/ or index/ have changes not committed; commit or undo them first")
    packs, withdrawn = withdraw.read_packs(), build.load_withdrawn()
    if build.errors:
        sys.exit(f"✗ {build.errors[0]}")

    names = []
    for what in args.what:
        if args.back:
            names += ([*withdrawn] if what == "all" else [m for m in marks("cards") if m in withdrawn] if what == "networks"
                      else [n for n in (what, f"banks:{what}", f"payees:{what}") if n in withdrawn] or [what])
        else:
            names += ([*every_name(packs), *marks()] if what == "all" else marks("cards") if what == "networks" else [what])
    names = list(dict.fromkeys(names))
    if not args.back:
        if set(args.what) & {"all", "networks"}:
            names = [name for name in names if not off(name, withdrawn)]
        names = with_the_same_logo(names, packs, withdrawn)
    if not names:
        sys.exit("Nothing to do: that is so already")

    # Called, not run: every key at once is more than a command line holds.
    if args.back:
        withdraw.restore(names, packs, withdrawn, None)
    else:
        withdraw.withdraw(names, packs, withdrawn)
    for command in (["build.py"], ["credits.py"], ["validate.py"], ["build.py", "--check"], ["credits.py", "--check"]):
        run(*command)
    print(f"\n{'Back' if args.back else 'Taken down'}: {len(names)}. Commit packs/, marks/, meta/, catalog.json, "
          "credits.html and index/ together, and push.")


if __name__ == "__main__":
    main()
