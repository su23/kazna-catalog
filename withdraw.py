#!/usr/bin/env python3
"""Takes a bank's or brand's logo out of the catalog, as when its owner asks, or puts it back.

    python3 withdraw.py KEY                          withdraw the logo of every entry with this key
    python3 withdraw.py KEY KEY                      several at once
    python3 withdraw.py payees:KEY                   only the payee's, when a bank has the key too
    python3 withdraw.py marks:KEY                    the mark of a payment system or a wallet (marks/)
    python3 withdraw.py --restore KEY [--from COMMIT]  put back the logo it had, or the one COMMIT had

To take logos down in a hurry, many or all of them, use off.py, which runs this and the checks.

The entry stays, name, colours and all: only its picture becomes a neutral one:
neutral/{key}.png when there is one, else neutral/banks.png or neutral/payees.png. It is
replaced rather than removed because the app keeps a logo it has stored until the index names
another; an entry with no logo at all would leave the old one on every phone that has it.
Builds from 2.7.12 on read the key in the index's `off` instead, delete the logo they stored and
show letters. A mark (marks:KEY) has no neutral picture: its file goes, and the app shows its name.

Withdrawing overwrites packs/*/logos/{key}.png, deletes the copies in index/v2/logos/ of every
logo the key ever had, under its old names too (meta/renamed.json), and what is left in packs/ under
those names, lists their hashes in meta/withdrawn.json, so that build.py keeps them from coming
back, and bumps the packs' versions. Run python3 build.py and python3 credits.py after it, then the
checks.

It commits nothing, and the logo stays in git's history. Python 3 standard library only.
"""

import argparse
import datetime
import json
import re
import sys

sys.dont_write_bytecode = True
import build  # noqa: E402

ROOT = build.ROOT
# Published copies no pack ever had, which git log of the packs can't tell: a draft of Mizuno's logo.
DRAFTS = {"mizuno": ["11abfc8c00fa865b"]}


def fail(message):
    sys.exit(f"✗ {message}; nothing was changed")


def git(*args):
    done = build.git(*args)
    if done.returncode != 0:
        fail(f"git {args[0]}: {done.stderr.decode('utf-8', 'replace').strip()}")
    return done.stdout


def logo_hash(data):
    return build.keyed_hash(build.LOGO_HASH_KEY, data)


def read_packs():
    """[(pack id, type, {key: logo path})] of the logos the packs use."""
    packs = []
    for path in sorted(build.PACKS_DIR.glob("*/pack.json")):
        data = build.parse_json(path.read_text(encoding="utf-8"))
        logos = {entity["key"]: ROOT / entity["logo"][len(build.BASE_URL):]
                 for entity in data[data["type"]] if entity.get("logo", "").startswith(build.BASE_URL)}
        packs.append((data["id"], data["type"], logos))
    return packs


def read_marks():
    data = build.parse_json((build.MARKS_DIR / build.MARKS_FILE).read_text(encoding="utf-8"))
    return data["cards"] + data["wallets"]


def split(name, packs):
    """The pack type a name asks for ("" for either) and its key: payees:KEY, banks:KEY or KEY."""
    only, _, key = name.rpartition(":")
    if only == "marks":
        if not any(mark["key"] == key and "logo_of" not in mark for mark in read_marks()):
            fail(f"marks/marks.json has no {key!r} with a logo of its own")
        return only, key
    if only not in ("", "banks", "payees"):
        fail(f"{name}: write banks:{key}, payees:{key} or {key}")
    if not any(key in logos and only in ("", kind) for _, kind, logos in packs):
        fail(f"no pack has an entry {name!r} with a logo")
    return only, key


def past_logos(names, not_in):
    """The bytes of every version git has of the logos called `names` in any pack but `not_in`."""
    return past_files([*(f":(glob)packs/*/logos/{name}.png" for name in names),
                       *(f":(exclude)packs/{pack_id}/" for pack_id in not_in)])


def past_files(pathspecs):
    log = git("log", "--all", "--format=", "--raw", "--no-abbrev", "--no-renames", "--", *pathspecs)
    blobs = {blob for line in log.decode().splitlines() if line.startswith(":") for blob in line.split()[2:4]}
    return [git("cat-file", "blob", blob) for blob in sorted(blobs) if blob.strip("0")]


def bump(pack_id, texts):
    """The pack's version, one up in pack.json and catalog.json, edited in place to keep their layout."""
    path = build.PACKS_DIR / pack_id / "pack.json"
    catalog = ROOT / "catalog.json"
    version = build.parse_json(path.read_text(encoding="utf-8"))["version"]
    for file, pattern in ((path, r'("version":\s*)\d+'),
                          (catalog, r'("id":\s*"%s",[^{}]*?"version":\s*)\d+' % re.escape(pack_id))):
        text = texts.get(file) or file.read_text(encoding="utf-8")
        text, count = re.subn(pattern, lambda m: f"{m[1]}{version + 1}", text, count=1)
        if not count:
            fail(f"{build.rel(file)}: no version found for {pack_id}")
        texts[file] = text
    today = datetime.date.today().isoformat()
    texts[catalog] = re.sub(r'("generated_at":\s*")[^"]*', lambda m: m[1] + today, texts[catalog], count=1)


def set_source(pack_id, key, entry, texts):
    """Puts `entry` under `key` in the pack's sources.json (None takes it out), leaving the rest as it is."""
    path = build.PACKS_DIR / pack_id / "sources.json"
    text = texts.get(path) or (path.read_text(encoding="utf-8") if path.exists() else "{}\n")
    data = build.parse_json(text)
    if key in data and entry is not None:
        start = re.search(r'^\s*%s:\s*' % re.escape(json.dumps(key)), text, re.M).end()
        _, end = json.JSONDecoder().raw_decode(text, start)
        value = json.dumps(entry, indent=2, ensure_ascii=False).replace("\n", "\n  ")
        text = text[:start] + value + text[end:]
    elif key in data or entry is not None:
        data.pop(key, None)
        if entry is not None:
            data[key] = entry
        text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    texts[path] = text


def save(files, texts, withdrawn, gone=()):
    texts[build.WITHDRAWN_FILE] = json.dumps(withdrawn, indent=2, sort_keys=True) + "\n"
    for path, data in files.items():
        path.write_bytes(data)
    for path, text in texts.items():
        path.write_text(text, encoding="utf-8")
    for path in gone:
        path.unlink(missing_ok=True)


def withdraw(keys, packs, withdrawn):
    if git("rev-parse", "--is-shallow-repository").strip() == b"true":
        fail("this is a shallow clone, which can't tell the logos a key had before; run git fetch --unshallow")
    neutral_hashes = {logo_hash(path.read_bytes()) for path in build.NEUTRAL_DIR.glob("*.png")}
    renamed = build.load_renamed()
    files, texts, today = {}, {}, datetime.date.today().isoformat()
    touched, left = {}, set()
    commit = git("rev-parse", "HEAD").decode().strip()
    for name in keys:
        only, key = split(name, packs)
        # A payment system's mark is an entry of its own: a brand may have its key, as discover does.
        for known in (name,) if only == "marks" else (key, f"banks:{key}", f"payees:{key}"):
            if known in withdrawn and (not only or known in (key, name)):
                fail(f"{known} is withdrawn already")
        if only == "marks":
            path = build.MARKS_DIR / "logos" / f"{key}.png"
            hashes = {logo_hash(data) for data in past_files([f":(glob)marks/logos/{key}.png"])}
            if path.exists():
                hashes.add(logo_hash(path.read_bytes()))
            left.add(path)
            withdrawn[name] = {"since": today, "commit": commit, "logos": sorted(hashes)}
            continue
        places = [(pack_id, kind, logos[key]) for pack_id, kind, logos in packs
                  if key in logos and only in ("", kind)]
        # Two companies can share a key, a bank and a shop: which of them asked has to be said.
        by_kind = {kind: {path.read_bytes() for _, of, path in places if of == kind} for _, kind, _ in places}
        if len(by_kind) > 1 and by_kind["banks"] != by_kind["payees"]:
            fail(f"{key} is a bank and a payee with different logos: name banks:{key}, payees:{key} or both")
        others = [pack_id for pack_id, kind, _ in packs if only not in ("", kind)]
        old_names = [old for old, new in renamed.items() if new == key]
        own = build.NEUTRAL_DIR / f"{key}.png"
        hashes = {logo_hash(data) for data in past_logos([key, *old_names], others)}
        left |= {path for old in old_names for path in build.PACKS_DIR.glob(f"*/logos/{old}.png")
                 if path.parts[-3] not in others}
        hashes.update(DRAFTS.get(key, ()))
        for pack_id, kind, path in places:
            hashes.add(logo_hash(path.read_bytes()))
            files[path] = (own if own.exists() else build.NEUTRAL_DIR / f"{kind}.png").read_bytes()
            touched[pack_id] = True
            set_source(pack_id, key, {"source": None, "kind": "neutral picture", "licence": "ours",
                                      "note": f"logo withdrawn {today}"}, texts)
        withdrawn[name] = {"since": today, "commit": commit, "logos": sorted(hashes - neutral_hashes)}

    # The same picture under another key would keep it published.
    taken = {h for name in keys for h in withdrawn[name]["logos"]}
    same = sorted({key for _, _, logos in packs for key, path in logos.items()
                   if path not in files and logo_hash(path.read_bytes()) in taken})
    if same:
        fail(f"the same logo is also on {', '.join(same)}: withdraw them together, or give them another logo first")
    for pack_id in touched:
        bump(pack_id, texts)
    copies = [path for path in (build.LOGO_DIR / f"{h}.png" for h in sorted(taken)) if path.exists()]
    save(files, texts, withdrawn, [*copies, *left])
    print(f"Withdrawn: {', '.join(keys)}. {len(files)} logo file(s) made neutral, "
          f"{len(copies)} copies and {len(left)} marks or files under old names deleted, "
          f"packs bumped: {', '.join(touched) or 'none'}")


def restore(keys, packs, withdrawn, from_commit):
    files, copies, texts, touched = {}, {}, {}, {}
    for name in keys:
        only, key = split(name, packs)
        if name not in withdrawn:
            fail(f"{name} is not withdrawn")
        commit = from_commit or withdrawn[name].get("commit")
        if not commit or build.git("cat-file", "-e", f"{commit}^{{commit}}").returncode != 0:
            fail(f"{name}: no commit here has its logo; name one with --from")
        # The copies older indexes point at, too: build.py wants every one COMMIT published.
        for h in withdrawn.pop(name)["logos"]:
            copy = f"{build.INDEX_REL}/logos/{h}.png"
            old = build.git("show", f"{commit}:{copy}")
            if old.returncode == 0:
                copies[ROOT / copy] = old.stdout
        if only == "marks":
            files[build.MARKS_DIR / "logos" / f"{key}.png"] = git("show", f"{commit}:marks/logos/{key}.png")
            continue
        for pack_id, kind, logos in packs:
            if key not in logos or only not in ("", kind):
                continue
            files[logos[key]] = git("show", f"{commit}:{build.rel(logos[key])}")
            old = build.git("show", f"{commit}:packs/{pack_id}/sources.json")
            sources = build.parse_json(old.stdout.decode("utf-8")) if old.returncode == 0 else {}
            set_source(pack_id, key, sources.get(key), texts)
            touched[pack_id] = True
    neutral = {path.read_bytes() for path in build.NEUTRAL_DIR.glob("*.png")}
    if any(data in neutral for data in files.values()):
        fail("that commit has the neutral picture already; name a commit from before the logo was withdrawn")
    for pack_id in touched:
        bump(pack_id, texts)
    save({**files, **copies}, texts, withdrawn)
    print(f"Restored: {', '.join(keys)}. Packs bumped: {', '.join(touched) or 'none'}")


def main():
    parser = argparse.ArgumentParser(description="Withdraw logos from the catalog, or put them back.")
    parser.add_argument("keys", nargs="+", metavar="KEY",
                        help="bank or payee key; banks:KEY or payees:KEY for one of the two; marks:KEY for a mark")
    parser.add_argument("--restore", action="store_true", help="put the logos back")
    parser.add_argument("--from", dest="commit", metavar="COMMIT", help="the commit to take the logos from; the one each was withdrawn at if left out")
    args = parser.parse_args()
    if args.commit and not args.restore:
        parser.error("--from goes with --restore")
    withdrawn = build.load_withdrawn()
    if build.errors:
        fail(build.errors[0])
    keys = list(dict.fromkeys(args.keys))
    if args.restore:
        restore(keys, read_packs(), withdrawn, args.commit)
    else:
        withdraw(keys, read_packs(), withdrawn)
    print("Now run python3 build.py and python3 credits.py, then the checks: python3 validate.py, "
          "python3 build.py --check and python3 credits.py --check")


if __name__ == "__main__":
    main()
