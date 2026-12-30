#!/usr/bin/env python3
"""Prepares this catalog as a repository with no history, where a logo taken down can't be found.

    python3 fresh_history.py DIR

Only for a serious claim: taking a logo down (off.py) ends its use at once, but the old file stays in
git's public history. This writes the committed files of HEAD into DIR, a new repository of one
commit, checks them there and prints the steps left, which are made by hand on GitHub. It changes
nothing here and pushes nothing. What it costs: the history itself, and off.py --back for what was
taken down before, whose pictures only the old repository has. Keep that one, private.
"""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

STEPS = """
Left to do, by hand, in this order:
  1. GitHub › this repository › Settings › General: rename it to kazna-catalog-old, then
     Danger Zone › Change visibility › Private. The catalog is offline from here to step 4;
     the app goes on with what it has.
  2. Create a new public repository, kazna-catalog, empty.
  3. cd {dir}
     git remote add origin git@github.com:OWNER/kazna-catalog.git
     git push -u origin main
  4. New repository › Settings › Pages: branch main, folder /; custom domain catalog.kazna.app;
     Enforce HTTPS once it is offered.
  5. Check https://catalog.kazna.app/index/v2/banks.json, and that a withdrawn logo is a 404.
  6. Forks and copies others made stay theirs: look at the old repository's Insights › Forks first.
"""


def run(*command, cwd, **more):
    return subprocess.run(command, cwd=cwd, check=True, **more)


def main():
    if len(sys.argv) != 2 or sys.argv[1].startswith("-"):
        sys.exit(__doc__)
    target = Path(sys.argv[1]).resolve()
    if target.exists():
        sys.exit(f"✗ {target} is there already")
    if run("git", "status", "--porcelain", cwd=ROOT, capture_output=True).stdout.strip():
        sys.exit("✗ there are changes not committed; commit or undo them first")
    target.mkdir(parents=True)
    archive = run("git", "archive", "HEAD", cwd=ROOT, capture_output=True).stdout
    run("tar", "-xf", "-", cwd=target, input=archive)
    # The commits a restore would go back to aren't there.
    withdrawn = target / "meta" / "withdrawn.json"
    data = json.loads(withdrawn.read_text(encoding="utf-8"))
    for entry in data.values():
        entry.pop("commit", None)
    withdrawn.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    run("git", "init", "-q", "-b", "main", cwd=target)
    for name in ("user.name", "user.email"):
        value = subprocess.run(["git", "config", name], cwd=ROOT, capture_output=True, text=True).stdout.strip()
        if value:
            run("git", "config", name, value, cwd=target)
    run("git", "add", "-A", cwd=target)
    run("git", "commit", "-qm", "Kazna catalog", cwd=target)
    # Dated by the one commit it has now.
    run(sys.executable, "build.py", cwd=target, stdout=subprocess.DEVNULL)
    run("git", "add", "-A", cwd=target)
    run("git", "commit", "-q", "--amend", "--no-edit", cwd=target)
    run("git", "reflog", "expire", "--expire=now", "--all", cwd=target)
    run("git", "gc", "-q", "--prune=now", cwd=target)
    for command in (["validate.py"], ["build.py", "--check"], ["credits.py", "--check"]):
        run(sys.executable, *command, cwd=target, stdout=subprocess.DEVNULL)
    print(f"{target}: one commit, every check passed.")
    print(STEPS.format(dir=target))


if __name__ == "__main__":
    main()
