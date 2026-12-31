#!/usr/bin/env python3
"""Builds the app's catalog index (format 2) from packs/ and meta/, the tax files from tax/
and the public holidays from holidays/.

    python3 build.py                  write index/v2/banks.json, index/v2/brands.json, the
                                      index/v2/marks.json, the hashed logo copies in
                                      index/v2/logos/ and each
                                      index/v2/interest-tax-<country>.json and
                                      index/v2/holidays.json, then print sizes
    python3 build.py --check          write nothing; exit 1 if the index is stale or anything
                                      below is wrong
    python3 build.py --check --base origin/main
                                      look for vanished keys against that commit's index
                                      instead of HEAD's (before a push, or in CI)

Both modes fail on: a pack missing from meta/packs.json, an unknown category, an override
for a key no pack has, shared payee copies that differ, a missing logo, a budget exceeded,
a key published in the committed index that vanished without a meta/renamed.json entry, a
name published there that is gone from its entry (a brand keeps it in n, a, o or r, a bank in
n or a), a translit brand whose names aren't one Latin name in every language, a logo copy
committed at the base that is gone, a logo in meta/withdrawn.json that is still published, a MIN_APP_BUILD that isn't on the app's scale, or a tax file
in tax/ that the app would turn down (see check_tax). They warn
when a name override changes an en name, and when a brand that had countries at the base is
international now.

Packs stay the authoring format: pack.json and catalog.json v1 are read, never written. The
index is generated, deterministic and committed, because GitHub Pages serves the repository as
it is. Python 3 standard library only.
"""

import argparse
import datetime
import gzip
import hashlib
import hmac
import json
import re
import subprocess
import sys
import unicodedata
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent
PACKS_DIR = ROOT / "packs"
META_DIR = ROOT / "meta"
INDEX_DIR = ROOT / "index" / "v2"
LOGO_DIR = INDEX_DIR / "logos"
INDEX_REL = "index/v2"
# Logos taken down at their owner's request (withdraw.py), and the pictures shown in their place.
MARKS_DIR = ROOT / "marks"
MARKS_FILE = "marks.json"
WITHDRAWN_FILE = META_DIR / "withdrawn.json"
NEUTRAL_DIR = ROOT / "neutral"

FORMAT = 2
# The oldest app that may read the index, counted on the version both platforms share:
# major * 1,000,000 + minor * 1,000 + patch, so 1.13.0 is 1013000 (catalogAppBuild in the app).
# 0 lets every build in. Not a store build number: 1.12.18 is 66 on Android and 50 on iOS, and
# every build that reads index v2 counts as 1012018 or more, so a 66 here would turn no one away.
MIN_APP_BUILD = 0
MIN_APP_VERSION_SCALE = 1_000_000
BASE_URL = "https://catalog.kazna.app/"
LOGO_PATH = "index/v2/logos/{h}.png"

# h = the first 16 hex digits of HMAC-SHA256(key, PNG bytes); the app checks logos with its own
# hmacSha256. rev = the same over the canonical JSON of a file without rev and updated.
LOGO_HASH_KEY = b"kazna-logo-v1"
INDEX_HASH_KEY = b"kazna-index-v1"
HASH_DIGITS = 16

# Every category is named in these languages.
CATEGORY_LANGUAGES = ("en", "ru", "de", "es", "fr")

# Raw and gzipped size limits; a warning from WARN_AT of either.
BUDGETS = {
    "banks.json": (120 * 1024, 30 * 1024),
    "brands.json": (450 * 1024, 100 * 1024),
    MARKS_FILE: (8 * 1024, 2 * 1024),
}
WARN_AT = 0.8
GZIP_LEVEL = 6

# The app drops a logo bigger than this (MAX_LOGO_BYTES in the app's LogoBytes.kt).
MAX_LOGO_BYTES = 256 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# The files whose last commit dates the index (`updated`). sources.json and catalog.json don't
# change what the index says, so they don't move the date.
INPUT_PATHSPECS = ("packs/*/pack.json", "packs/*/logos/*", "marks/marks.json", "marks/logos/*", "meta")

KEY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
SLUG_PATTERN = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
COUNTRY_PATTERN = re.compile(r"^[A-Z]{2}$")
CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")
COLOR_PATTERN = re.compile(r"^#[0-9A-F]{6}$")
ICON_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
LANGUAGE_PATTERN = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")

errors = []
warnings = []


def error(message):
    errors.append(message)


def warn(message):
    warnings.append(message)


# ---------------------------------------------------------------------------------------------
# JSON

def _reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"the key {key!r} appears twice in one object")
        result[key] = value
    return result


def parse_json(text):
    return json.loads(text, object_pairs_hook=_reject_duplicate_keys)


def load_json(path):
    """The parsed file, or None after recording why it could not be read."""
    try:
        return parse_json(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        error(f"{rel(path)}: file not found")
    except (ValueError, UnicodeDecodeError) as e:
        error(f"{rel(path)}: not valid JSON: {e}")
    return None


def rel(path):
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def canonical(value):
    """Sorted keys, no spaces, non-ASCII as is: the form `rev` is computed over."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def render(document):
    """The file text: canonical JSON with one line per item of each list of objects.

    Still valid, deterministic JSON, but a diff shows which bank or brand changed.
    """
    items = sorted(document.items())
    lines = ["{"]
    for i, (name, value) in enumerate(items):
        comma = "," if i < len(items) - 1 else ""
        label = json.dumps(name, ensure_ascii=False)
        if isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
            lines.append(f"{label}:[")
            last = len(value) - 1
            lines += [canonical(item) + ("," if j < last else "") for j, item in enumerate(value)]
            lines.append("]" + comma)
        else:
            lines.append(f"{label}:{canonical(value)}{comma}")
    lines.append("}")
    return "\n".join(lines) + "\n"


def keyed_hash(key, data):
    return hmac.new(key, data, hashlib.sha256).hexdigest()[:HASH_DIGITS]


def index_rev(document):
    body = {name: value for name, value in document.items() if name not in ("rev", "updated")}
    return keyed_hash(INDEX_HASH_KEY, canonical(body).encode("utf-8"))


# ---------------------------------------------------------------------------------------------
# Small shape checks for meta/ (the files are ours, so these only catch typos)

def is_text(value):
    return isinstance(value, str) and value.strip() != ""


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def check_fields(where, value, allowed, required=()):
    if not isinstance(value, dict):
        error(f"{where}: expected an object")
        return False
    for name in sorted(set(value) - set(allowed)):
        error(f"{where}: unknown field {name!r}")
    for name in required:
        if name not in value:
            error(f"{where}: missing {name!r}")
    return all(name in value for name in required)


def check_countries(where, value):
    """True when `value` is a list of distinct ISO country codes ([] = international)."""
    if not isinstance(value, list) or not all(isinstance(c, str) and COUNTRY_PATTERN.match(c) for c in value):
        error(f"{where}: countries must be a list of ISO codes such as \"RU\", or [] for international")
        return False
    if len(set(value)) != len(value):
        error(f"{where}: a country is listed twice")
        return False
    return True


def check_names(where, value, languages=()):
    if not isinstance(value, dict) or not value:
        error(f"{where}: expected names by language")
        return False
    ok = True
    for language, text in value.items():
        if not LANGUAGE_PATTERN.match(language) or not is_text(text):
            error(f"{where}: bad name {language!r}: {text!r}")
            ok = False
    for language in languages:
        if language not in value:
            error(f"{where}: no {language!r} name")
            ok = False
    return ok


def check_aliases(where, value, field="aliases", noun="an alias"):
    if not isinstance(value, list) or not all(is_text(a) for a in value):
        error(f"{where}: {field} must be a list of non-empty strings")
        return False
    if len(set(value)) != len(value):
        error(f"{where}: {noun} is listed twice")
        return False
    return True


def check_trimmed(where, texts):
    """True when no text starts or ends with a space; names in meta/ are compared exactly."""
    padded = [text for text in texts if text != text.strip()]
    for text in padded:
        error(f"{where}: «{text}» starts or ends with a space")
    return not padded


def _is_latin_letter(ch):
    # Modifier letters (ʼ) carry no script of their own.
    return unicodedata.category(ch) == "Lm" or unicodedata.name(ch, "").startswith("LATIN ")


def is_latin_name(text):
    """A name written in Latin letters: at least one letter, and every letter Latin ("S7 Airlines", "H&M")."""
    letters = [ch for ch in text if ch.isalpha()]
    return bool(letters) and all(_is_latin_letter(ch) for ch in letters)


def has_other_script(text):
    """Whether a name has a letter outside the Latin script («Эппл», «Узум Market»)."""
    return any(ch.isalpha() and not _is_latin_letter(ch) for ch in text)


# ---------------------------------------------------------------------------------------------
# Packs and meta

class Pack:
    def __init__(self, pack_id, data):
        self.id = pack_id
        self.type = data["type"]
        self.entities = data[self.type]
        self.rank = None
        self.countries = []
        self.category = None


def load_packs():
    packs = {}
    for folder in sorted(PACKS_DIR.iterdir()):
        if not folder.is_dir() or folder.name.startswith("."):
            continue
        path = folder / "pack.json"
        data = load_json(path)
        if data is None:
            continue
        if not isinstance(data, dict) or data.get("type") not in ("payees", "banks") \
                or not isinstance(data.get(data.get("type")), list):
            error(f"{rel(path)}: needs a type of payees or banks and a list of them")
            continue
        if data.get("id") != folder.name:
            error(f"{rel(path)}: id is {data.get('id')!r} but the folder is {folder.name!r}")
            continue
        pack = Pack(folder.name, data)
        seen = set()
        for i, entity in enumerate(pack.entities):
            key = entity.get("key") if isinstance(entity, dict) else None
            if not isinstance(key, str) or not KEY_PATTERN.match(key):
                error(f"{rel(path)}: entry {i} has no usable key")
                continue
            if key in seen:
                error(f"{rel(path)}: key {key!r} appears twice")
            seen.add(key)
            if not check_names(f"{rel(path)}: {key}", entity.get("name"), ("en",)):
                continue
            # Optional entity fields of the v2 contract; meta/entities.json overrides them.
            if "aliases" in entity:
                check_aliases(f"{rel(path)}: {key}", entity["aliases"])
            if "countries" in entity and entity["countries"] is not None:
                check_countries(f"{rel(path)}: {key}", entity["countries"])
            if "match" in entity and entity["match"] != "pick":
                error(f"{rel(path)}: {key}: match must be \"pick\"")
        packs[pack.id] = pack
    return packs


def load_categories():
    data = load_json(META_DIR / "categories.json")
    categories = {}
    if data is None:
        return categories
    if not isinstance(data, list):
        error("meta/categories.json: expected a list of categories")
        return categories
    ranks = {}
    for i, item in enumerate(data):
        where = f"meta/categories.json[{i}]"
        if not check_fields(where, item, ("id", "rank", "icon", "color", "n"), ("id", "rank", "icon", "color", "n")):
            continue
        cid = item["id"]
        where = f"meta/categories.json: {cid}"
        ok = True
        if not isinstance(cid, str) or not SLUG_PATTERN.match(cid):
            error(f"{where}: id must be kebab-case")
            ok = False
        elif cid in categories:
            error(f"{where}: listed twice")
            ok = False
        if not is_int(item["rank"]) or item["rank"] < 1:
            error(f"{where}: rank must be a whole number from 1")
            ok = False
        elif item["rank"] in ranks:
            error(f"{where}: rank {item['rank']} is also {ranks[item['rank']]}'s")
            ok = False
        if not isinstance(item["icon"], str) or not ICON_PATTERN.match(item["icon"]):
            error(f"{where}: icon must be a short id such as \"cart\"")
            ok = False
        if not isinstance(item["color"], str) or not COLOR_PATTERN.match(item["color"]):
            error(f"{where}: color must be #RRGGBB in capitals")
            ok = False
        ok = check_names(where, item["n"], CATEGORY_LANGUAGES) and ok
        if ok:
            ranks[item["rank"]] = cid
            categories[cid] = item
    return categories


def load_pack_meta(packs, categories):
    data = load_json(META_DIR / "packs.json")
    if data is None:
        return False
    if not isinstance(data, dict):
        error("meta/packs.json: expected an object of packs by id")
        return False
    complete = True
    ranks = {}
    for pack_id, item in data.items():
        where = f"meta/packs.json: {pack_id}"
        pack = packs.get(pack_id)
        if pack is None:
            error(f"{where}: there is no packs/{pack_id}/pack.json")
            continue
        if not check_fields(where, item, ("rank", "countries", "category"), ("rank", "countries")):
            complete = False
            continue
        if not is_int(item["rank"]) or item["rank"] < 1:
            error(f"{where}: rank must be a whole number from 1")
            complete = False
        elif item["rank"] in ranks:
            error(f"{where}: rank {item['rank']} is also {ranks[item['rank']]}'s")
            complete = False
        else:
            ranks[item["rank"]] = pack_id
            pack.rank = item["rank"]
        if check_countries(where, item["countries"]):
            pack.countries = item["countries"]
        category = item.get("category")
        if pack.type == "payees":
            if category is None:
                error(f"{where}: a payee pack needs a category, its entries' default")
                complete = False
            elif category not in categories:
                error(f"{where}: unknown category {category!r}")
                complete = False
            else:
                pack.category = category
        elif category is not None:
            error(f"{where}: a bank pack has no category")
    for pack_id in sorted(set(packs) - set(data)):
        error(f"meta/packs.json: pack {pack_id!r} is missing; every pack needs a rank and countries")
        complete = False
    return complete


# name: names by language, merged over the pack's in the index only (pack.json, and so every build
# that reads packs, keeps its own). former: the names a brand went by before a rebrand (`o`).
# translit: true marks a name override as a Latinisation of names written in another script.
# listed_with: the payee pack whose entries the brand comes after in the index, for a brand of
# several countries whose own pack ranks before the packs of the countries it is a guest in.
ENTITY_FIELDS = ("category", "countries", "aliases", "pick", "full_bleed", "name", "former", "translit", "listed_with")


def load_entity_meta(banks_by_key, brand_keys, categories, payee_pack_ids):
    data = load_json(META_DIR / "entities.json")
    overrides = {}
    if data is None:
        return overrides
    if not isinstance(data, dict):
        error("meta/entities.json: expected an object of overrides by key")
        return overrides
    for key, item in data.items():
        where = f"meta/entities.json: {key}"
        is_bank, is_brand = key in banks_by_key, key in brand_keys
        if not is_bank and not is_brand:
            error(f"{where}: no pack has this key")
            continue
        if not check_fields(where, item, ENTITY_FIELDS):
            continue
        ok = True
        if "category" in item:
            if not is_brand:
                error(f"{where}: category is for brands, and this key is a bank")
                ok = False
            elif item["category"] not in categories:
                error(f"{where}: unknown category {item['category']!r}")
                ok = False
        if "countries" in item:
            ok = check_countries(where, item["countries"]) and ok
        if "aliases" in item:
            ok = check_aliases(where, item["aliases"]) and ok
        if "name" in item:
            if check_names(f"{where}: name", item["name"]):
                ok = check_trimmed(f"{where}: name", item["name"].values()) and ok
            else:
                ok = False
        if "former" in item:
            if not is_brand:
                error(f"{where}: former is for brands, and this key is a bank; "
                      "a bank's earlier names go in its aliases (banks.json has no o)")
                ok = False
            elif check_aliases(where, item["former"], "former", "a former name"):
                ok = check_trimmed(f"{where}: former", item["former"]) and ok
            else:
                ok = False
        for flag in ("pick", "full_bleed", "translit"):
            if flag in item and item[flag] is not True:
                error(f"{where}: {flag} is either true or left out")
                ok = False
        if "pick" in item and not is_brand:
            error(f"{where}: pick is for brands, and this key is a bank")
            ok = False
        if "translit" in item:
            if not is_brand:
                error(f"{where}: translit is for brands, and this key is a bank")
                ok = False
            if "name" not in item:
                error(f"{where}: translit: true marks a name override as a Latinisation, and there is no name")
                ok = False
        if "listed_with" in item:
            if not is_brand:
                error(f"{where}: listed_with is for brands, and this key is a bank")
                ok = False
            elif not isinstance(item["listed_with"], str) or item["listed_with"] not in payee_pack_ids:
                error(f"{where}: listed_with {item['listed_with']!r} is not a payee pack")
                ok = False
        if is_bank and is_brand and set(item) & {"countries", "aliases", "full_bleed", "name"}:
            warn(f"{where}: the key is both a bank and a brand, so this applies to both")
        if ok:
            overrides[key] = item
    return overrides


def load_regions():
    data = load_json(META_DIR / "regions.json")
    if data is None:
        return None
    where = "meta/regions.json"
    if not check_fields(where, data, ("reserve", "regions", "country_names"), ("reserve", "regions", "country_names")):
        return None
    ok = True
    reserve = data["reserve"]
    if not isinstance(reserve, list) or not all(isinstance(c, str) and CURRENCY_PATTERN.match(c) for c in reserve):
        error(f"{where}: reserve must be a list of currency codes")
        ok = False
    regions = data["regions"]
    if not isinstance(regions, dict) or not all(
            CURRENCY_PATTERN.match(currency) and isinstance(country, str) and COUNTRY_PATTERN.match(country)
            for currency, country in regions.items()):
        error(f"{where}: regions maps a currency code to a country code")
        ok = False
    names = data["country_names"]
    if not isinstance(names, dict):
        error(f"{where}: country_names maps a country code to names by language")
        ok = False
    else:
        for country, by_language in names.items():
            if not COUNTRY_PATTERN.match(country):
                error(f"{where}: {country!r} is not a country code")
                ok = False
            ok = check_names(f"{where}: {country}", by_language) and ok
    return data if ok else None


def load_renamed():
    data = load_json(META_DIR / "renamed.json")
    if data is None:
        return {}
    if not isinstance(data, dict) or not all(
            isinstance(new, str) and KEY_PATTERN.match(old) and KEY_PATTERN.match(new) for old, new in data.items()):
        error("meta/renamed.json: expected an object of old key -> new key")
        return {}
    return data


def load_withdrawn():
    """meta/withdrawn.json: key, or banks:key, payees:key or marks:key -> {"since", "logos", "commit"}.

    `logos` are the hashes of every logo it had, `commit` the last one that still has them, which
    withdraw.py --restore goes back to; an entry written by hand may lack it.
    """
    data = load_json(WITHDRAWN_FILE)
    if data is None:
        return {}
    ok = isinstance(data, dict)
    for key, entry in data.items() if ok else ():
        where = f"{rel(WITHDRAWN_FILE)}: {key}"
        if not check_fields(where, entry, ("since", "logos", "commit"), ("since", "logos")):
            ok = False
        elif not isinstance(entry["logos"], list) or not all(
                isinstance(h, str) and re.fullmatch(r"[0-9a-f]{%d}" % HASH_DIGITS, h) for h in entry["logos"]):
            error(f"{where}: logos must be a list of logo hashes")
            ok = False
    if not ok:
        error(f"{rel(WITHDRAWN_FILE)}: expected an object of key -> since and logos; use withdraw.py")
        return {}
    return data


def is_withdrawn(withdrawn, kind, key):
    # A mark is always named marks:key: paypal alone is the bank and the payee, never a wallet's mark.
    return (kind != "marks" and key in withdrawn) or f"{kind}:{key}" in withdrawn


def off_list(withdrawn, kind, keys):
    """An index file's `off`: the keys whose logos are taken down, ["*"] for every one, None for none.

    The app (2.7.12 and later) deletes the logos it has stored of these and shows letters and names.
    Earlier builds don't read it: they get the neutral picture each such entry has for a logo.
    """
    off = sorted({key for key in keys if is_withdrawn(withdrawn, kind, key)})
    return None if not off else ["*"] if len(off) == len(set(keys)) else off


def check_withdrawn(withdrawn, entries, marks):
    """No withdrawn logo is published: not by an entry, not as a file a pack or the index has.

    `entries` is [(kind, entry)], the kind being the pack's type: banks or payees.
    """
    if not withdrawn:
        return
    neutral = {keyed_hash(LOGO_HASH_KEY, path.read_bytes()) for path in NEUTRAL_DIR.glob("*.png")}
    known = {name for kind, entry in entries for name in (entry["k"], f"{kind}:{entry['k']}")}
    known |= {f"marks:{mark['key']}" for group in marks.values() for mark in group}
    for key in sorted(set(withdrawn) - known):
        error(f"{rel(WITHDRAWN_FILE)}: {key!r} is in no pack, nor in marks/")
    for kind, entry in entries:
        if is_withdrawn(withdrawn, kind, entry["k"]) and entry.get("h") not in neutral:
            error(f"{entry['k']}: its logo is withdrawn, but it has one that isn't from neutral/. "
                  "To put a logo back, use withdraw.py --restore")
    # Every file in the packs, not only those an entry names: Pages publishes them all.
    files = {}
    for path in sorted([*PACKS_DIR.glob("*/logos/*.png"), *(MARKS_DIR / "logos").glob("*.png")]):
        files.setdefault(keyed_hash(LOGO_HASH_KEY, path.read_bytes()), []).append(rel(path))
    for key, entry in sorted(withdrawn.items()):
        for h in entry["logos"]:
            for path in files.get(h, ()):
                error(f"{path}: this is the withdrawn logo of {key!r}")
            if (LOGO_DIR / f"{h}.png").exists():
                error(f"{INDEX_REL}/logos/{h}.png: this is the withdrawn logo of {key!r}; delete it")


# ---------------------------------------------------------------------------------------------
# Logos

class Logos:
    """Every logo the index references, by hash."""

    def __init__(self):
        self.files = {}  # h -> bytes
        self.sources = {}  # h -> first source path

    def add(self, where, url):
        """The hash of the logo at `url`, or None after recording why it can't be used."""
        if not isinstance(url, str) or not url.startswith(BASE_URL):
            error(f"{where}: logo {url!r} is not under {BASE_URL}")
            return None
        path = (ROOT / url[len(BASE_URL):]).resolve()
        if PACKS_DIR.resolve() not in path.parents and MARKS_DIR.resolve() not in path.parents:
            error(f"{where}: logo {url} is not a pack's file, nor one of marks/")
            return None
        try:
            data = path.read_bytes()
        except OSError:
            error(f"{where}: logo file {rel(path)} does not exist")
            return None
        if not data.startswith(PNG_SIGNATURE):
            error(f"{where}: {rel(path)} is not a PNG")
            return None
        if len(data) > MAX_LOGO_BYTES:
            error(f"{where}: {rel(path)} is {len(data) // 1024} KB; the app drops logos over {MAX_LOGO_BYTES // 1024} KB")
            return None
        h = keyed_hash(LOGO_HASH_KEY, data)
        known = self.files.get(h)
        if known is not None and known != data:
            error(f"{where}: {rel(path)} and {self.sources[h]} differ but share the hash {h}")
            return None
        self.files[h] = data
        self.sources.setdefault(h, rel(path))
        return h


# ---------------------------------------------------------------------------------------------
# Building

def website(url):
    """"https://www.tbank.ru/insurance/" -> "www.tbank.ru/insurance": no scheme, no end slash."""
    return re.sub(r"^[A-Za-z][A-Za-z0-9+.-]*://", "", url).rstrip("/")


def solid_color(background):
    if isinstance(background, str) and background.startswith("solid:"):
        return background[len("solid:"):].upper()
    return None


def merge_names(key, noun, names, override):
    """The pack's `names` with a meta/entities.json `name` override merged over them, by language,
    and the pack names the override replaced that are none of the merged names: the brand's `r`.

    The index is all that changes: pack.json, and every build that reads packs, keeps its names.
    """
    if not override:
        return names, []
    merged = dict(names)
    merged.update(override)
    replaced = []
    for language, text in names.items():
        if merged[language] != text and text not in merged.values() and text not in replaced:
            replaced.append(text)
    where = f"meta/entities.json: {key}"
    if merged == names:
        warn(f"{where}: the name override changes none of the {noun}'s names; drop it")
    elif merged.get("en") != names.get("en"):
        warn(f"{where}: the name override changes the {noun}'s en name, «{names.get('en')}» -> «{merged.get('en')}». "
             "en is the name every language without its own shows, and builds that read packs keep the old one; "
             "make sure that is meant")
    return merged, replaced


def build_banks(bank_packs, overrides, logos):
    banks = []
    for pack in bank_packs:
        for entity in pack.entities:
            key = entity["key"]
            override = overrides.get(key, {})
            # Banks have no `r`: a name the override replaces stays searchable only as an alias,
            # which the vanished-name check asks for once the old name has been published.
            names, _ = merge_names(key, "bank", entity["name"], override.get("name"))
            entry = {"k": key, "p": pack.id, "n": names}
            group = entity.get("brand")
            if group is not None and group != key:
                entry["b"] = group
            aliases = override.get("aliases", entity.get("aliases"))
            if aliases:
                entry["a"] = aliases
            if "countries" in override:
                countries = override["countries"]
            elif "countries" in entity:
                countries = entity["countries"] or []
            else:
                countries = pack.countries
            if countries:
                entry["c"] = countries
            if "logo" in entity:
                h = logos.add(f"packs/{pack.id}: {key}", entity["logo"])
                if h:
                    entry["h"] = h
            if override.get("full_bleed"):
                entry["f"] = 1
            background = solid_color(entity.get("card_background"))
            if background:
                entry["bg"] = background
            if entity.get("accent_color"):
                entry["ac"] = entity["accent_color"].upper()
            if entity.get("closed"):
                entry["x"] = 1
            banks.append(entry)
    return banks


def load_marks():
    """marks/marks.json: the marks of payment systems (cards) and wallets the app shows (2.7.12)."""
    data = load_json(MARKS_DIR / MARKS_FILE)
    where = rel(MARKS_DIR / MARKS_FILE)
    if data is None or not check_fields(where, data, ("cards", "wallets"), ("cards", "wallets")):
        return {"cards": [], "wallets": []}
    seen = set()
    for group, marks in data.items():
        for mark in marks if isinstance(marks, list) else ():
            if not check_fields(f"{where}: {group}", mark, ("key", "id", "name", "logo_of"), ("key", "id", "name")):
                return {"cards": [], "wallets": []}
            if not KEY_PATTERN.match(mark["key"]) or mark["key"] in seen:
                error(f"{where}: {mark['key']!r} is not a key, or is there twice")
            seen.add(mark["key"])
    return data


def build_marks(marks, entries, withdrawn, logos):
    """marks.json's groups. A mark with `logo_of` ("banks:paypal") is that entry's logo, and goes with it."""
    by_name = {f"{kind}:{entry['k']}": (kind, entry) for kind, entry in entries}
    sources = (load_json(MARKS_DIR / "sources.json") or {}) if marks["cards"] or marks["wallets"] else {}
    built, off, used = {}, set(), set()
    for group, items in marks.items():
        built[group] = []
        for mark in items:
            entry = {"k": mark["key"], "id": mark["id"], "n": mark["name"]}
            built[group].append(entry)
            other = mark.get("logo_of")
            if other is not None and other not in by_name:
                error(f"marks/{MARKS_FILE}: {mark['key']}: logo_of {other!r} is no entry of the packs")
                continue
            if is_withdrawn(withdrawn, "marks", mark["key"]) or \
                    (other and is_withdrawn(withdrawn, by_name[other][0], by_name[other][1]["k"])):
                off.add(mark["key"])
            elif other:
                if by_name[other][1].get("h"):
                    entry["h"] = by_name[other][1]["h"]
            else:
                used.add(mark["key"])
                h = logos.add(f"marks: {mark['key']}", f"{BASE_URL}marks/logos/{mark['key']}.png")
                if h:
                    entry["h"] = h
                if not isinstance(sources.get(mark["key"]), dict):
                    error(f"marks/sources.json: no source recorded for {mark['key']}")
    for path in sorted((MARKS_DIR / "logos").glob("*.png")):
        if path.stem not in used:
            error(f"{rel(path)}: no mark in marks/{MARKS_FILE} uses it")
    every = [mark["k"] for group in built.values() for mark in group]
    if off:
        built["off"] = ["*"] if len(off) == len(every) else sorted(off)
    return built


def check_bank_groups(banks):
    """A group is its main entry (key = group) plus the entries whose b names it."""
    by_key = {bank["k"]: bank for bank in banks}
    members = {}
    for bank in banks:
        if "b" in bank:
            members.setdefault(bank["b"], []).append(bank["k"])
    for group, keys in sorted(members.items()):
        main = by_key.get(group)
        if main is not None and "b" in main:
            error(f"bank group {group!r}: {group} is the group's main entry but itself belongs to {main['b']!r}")
        if main is None and len(keys) < 2:
            warn(f"bank group {group!r}: only {keys[0]} is in it, and no bank has the key {group!r}")


def build_brands(payee_packs, overrides, categories, logos, international_why=None):
    """The brand entries in index order. `international_why`, when given, gets each international
    brand's key mapped to what made it international, for the lost-countries warning."""
    ranks = {pack.id: pack.rank for pack in payee_packs}
    copies = {}
    for pack in payee_packs:
        for position, entity in enumerate(pack.entities):
            copies.setdefault(entity["key"], []).append((pack, position, entity))

    brands = []
    for key, found in copies.items():
        first_pack, position, first = found[0]
        first_logo = logos.add(f"packs/{first_pack.id}: {key}", first["logo"]) if "logo" in first else None
        for pack, _, entity in found[1:]:
            fields = sorted(
                field for field in set(first) | set(entity)
                if field != "logo" and canonical(first.get(field)) != canonical(entity.get(field))
            )
            other_logo = logos.add(f"packs/{pack.id}: {key}", entity["logo"]) if "logo" in entity else None
            if other_logo != first_logo:
                fields.append("logo file")
            if fields:
                error(f"payee {key!r} differs between {first_pack.id} and {pack.id}: {', '.join(fields)}; "
                      "a shared key must be identical in every pack")

        override = overrides.get(key, {})
        category = override.get("category") or first.get("category") or first_pack.category
        if category not in categories:
            error(f"packs/{first_pack.id}: {key}: unknown category {category!r}")
            continue
        defaults = sorted({pack.category for pack, _, _ in found})
        if len(defaults) > 1 and "category" not in override and "category" not in first:
            warn(f"payee {key!r} is in packs with different categories ({', '.join(defaults)}); "
                 f"it takes {category!r} from {first_pack.id}. Set it in meta/entities.json to be sure.")

        if "countries" in override:
            countries = override["countries"]
            why = "because meta/entities.json gives it countries []"
        elif "countries" in first:
            countries = first["countries"] or []
            why = f"because packs/{first_pack.id} gives it countries {canonical(first['countries'])}"
        else:
            # The union over the packs; an international pack makes the brand international.
            countries = []
            why = None
            for pack, _, _ in found:
                if not pack.countries:
                    countries = []
                    why = (f"because {pack.id}, an international pack, lists it: one international pack makes "
                           "the brand international (the union rule)")
                    break
                countries += [c for c in pack.countries if c not in countries]
        if not countries and international_why is not None:
            international_why[key] = why

        names, replaced = merge_names(key, "brand", first["name"], override.get("name"))
        entry = {"k": key, "p": first_pack.id, "n": names, "g": category}
        if len(found) > 1:
            entry["ps"] = [pack.id for pack, _, _ in found]
        aliases = override.get("aliases", first.get("aliases"))
        if aliases:
            entry["a"] = aliases
        former = override.get("former")
        if former:
            current = [text for text in former if text in names.values()]
            if current:
                error(f"meta/entities.json: {key}: «{current[0]}» is one of its names now, so it can't be a former one")
            entry["o"] = former
        if replaced:
            entry["r"] = replaced
        if override.get("translit"):
            shown = set(names.values())
            if len(shown) != 1 or not is_latin_name(next(iter(shown))):
                named = ", ".join(f"{language} «{text}»" for language, text in sorted(names.items()))
                # When the override itself is one Latin name, point at the pack's names that differ.
                targets = set(override["name"].values())
                target = next(iter(targets)) if len(targets) == 1 else None
                from_pack = [language for language in sorted(names)
                             if language not in override["name"] and names[language] != target] \
                    if target is not None and is_latin_name(target) else []
                hint = (f" ({', '.join(from_pack)} from the pack: override {'it' if len(from_pack) == 1 else 'them'}"
                        " too)" if from_pack else "")
                error(f"meta/entities.json: {key}: translit: true needs one Latin name, the same in every "
                      f"language, and its names are {named}{hint}")
            # The transliterations: replaced names written in another script. A Latin name it
            # replaced (an en change, a spelling fix) stays in `r` only, so a rename never reads it.
            transliterations = [text for text in replaced if has_other_script(text)]
            if transliterations:
                entry["t"] = transliterations
        if countries:
            entry["c"] = countries
        if first.get("mcc"):
            entry["m"] = first["mcc"]
        if first.get("website"):
            entry["w"] = website(first["website"])
        if first_logo:
            entry["h"] = first_logo
        if override.get("full_bleed"):
            entry["f"] = 1
        if override.get("pick") or first.get("match") == "pick":
            entry["pick"] = 1
        # Its own pack's place, or after every entry of the pack it is listed with.
        listed_with = override.get("listed_with")
        place = (ranks[listed_with], 1, first_pack.rank, position) if listed_with else (first_pack.rank, 0, 0, position)
        brands.append(((categories[category]["rank"], *place), entry))

    brands.sort(key=lambda item: item[0])
    return [entry for _, entry in brands]


def split_renamed(renamed, bank_keys, brand_keys):
    for_banks, for_brands = {}, {}
    for old, new in sorted(renamed.items()):
        where = f"meta/renamed.json: {old}"
        if old == new:
            error(f"{where}: renamed to itself")
        elif old in bank_keys or old in brand_keys:
            error(f"{where}: {old!r} is still a key in the packs, so it can't be renamed")
        elif new not in bank_keys and new not in brand_keys:
            error(f"{where}: {new!r} is in no pack; point it at the key that replaced it")
        else:
            if new in bank_keys:
                for_banks[old] = new
            if new in brand_keys:
                for_brands[old] = new
    return for_banks, for_brands


# ---------------------------------------------------------------------------------------------
# git

def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True)


def last_input_date(pathspecs=INPUT_PATHSPECS, what="packs/ or meta/"):
    """The date of the last commit that touched `pathspecs`, or today with changes pending."""
    today = datetime.date.today().isoformat()
    try:
        pending = git("status", "--porcelain", "--untracked-files=all", "--", *pathspecs)
        if pending.returncode == 0 and pending.stdout.strip():
            return today, f"{what} have uncommitted changes, so updated is today"
        log = git("log", "-1", "--format=%cs", "--", *pathspecs)
        date = log.stdout.decode().strip() if log.returncode == 0 else ""
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            return date, None
    except OSError:
        pass
    warn(f"git could not date the last change to {what}, so updated is today")
    return today, None


def committed_index(base, name):
    """The index file `name` as committed at `base`, None when there is none, or False when git failed."""
    try:
        found = git("rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    except OSError:
        return False
    if found.returncode != 0:
        return False
    shown = git("show", f"{base}:{INDEX_REL}/{name}")
    if shown.returncode != 0:
        return None
    try:
        return parse_json(shown.stdout.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        warn(f"{INDEX_REL}/{name} at {base} is not valid JSON, so vanished keys were not checked against it")
        return None


# The names an entry published that must not just disappear from it, and the fields that keep
# them. A brand keeps its former (o) and replaced (r) names for good, so a renamed brand is still
# found by its old name, and a pack's payee still titled the old way still reads as the pack's.
# Banks have no o or r: a bank's old name stays one of its aliases, which also keeps a bank of
# the user's titled that way a shadow of the catalog's bank.
PUBLISHED_NAMES = {"banks": ("n",), "brands": ("n", "o", "r")}
KEPT_NAMES = {"banks": ("n", "a"), "brands": ("n", "a", "o", "r")}


def entry_names(entry, fields):
    """The texts of an index entry's name fields (`n` by language, the others lists), in order, each once."""
    found = []
    for field in fields:
        value = entry.get(field)
        texts = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
        found += [text for text in texts if isinstance(text, str) and text not in found]
    return found


def listed(texts):
    return ", ".join(f"«{text}»" for text in texts)


def check_published(base, documents, international_why):
    """Compared with the index committed at `base`: a key never just disappears, nor does a renamed
    entry or a name; and a brand that had countries there and is international now is pointed out.

    A key renamed since is followed to its new key, whose entry must keep the old key's names.
    """
    notes = []
    for name, (document, list_name) in documents.items():
        old = committed_index(base, name)
        if old is False:
            warn(f"{base!r} is not a commit here (or git is missing), so vanished keys and names were not checked")
            return notes
        if old is None:
            notes.append(f"{name}: no committed index at {base} yet, so no published keys or names to keep")
            continue
        by_key = {entry["k"]: entry for entry in document[list_name]}
        renamed = document["renamed"]
        old_list = old.get(list_name)
        old_entries = [entry for entry in (old_list if isinstance(old_list, list) else [])
                       if isinstance(entry, dict) and isinstance(entry.get("k"), str)]
        for key in sorted({entry["k"] for entry in old_entries} - set(by_key)):
            if key not in renamed:
                error(f"{INDEX_REL}/{name}: {key!r} was published at {base} and is gone; "
                      "add it to meta/renamed.json with the key that replaced it")
        old_renamed = old.get("renamed", {})
        for key in sorted(set(old_renamed) - set(renamed)):
            error(f"{INDEX_REL}/{name}: the renamed entry {key!r} -> {old_renamed[key]!r} was published at {base} "
                  "and is gone; keep it in meta/renamed.json")

        for entry in old_entries:
            key = entry["k"]
            now = by_key.get(key) or by_key.get(renamed.get(key))
            if now is None:
                continue  # a vanished key, an error of its own above
            label = key if now["k"] == key else f"{key} (now {now['k']})"
            kept = set(entry_names(now, KEPT_NAMES[list_name]))
            gone = [text for text in entry_names(entry, PUBLISHED_NAMES[list_name]) if text not in kept]
            if gone:
                said = (f"the name {listed(gone)} published at {base} is gone" if len(gone) == 1
                        else f"the names {listed(gone)} published at {base} are gone")
                if list_name == "brands":
                    advice = ("a brand keeps every name it published in its n, a, o or r. A name override in "
                              "meta/entities.json puts the pack names it replaces in r by itself; otherwise add the "
                              "old name to the brand's aliases there, or to its former names for a rebrand")
                else:
                    advice = ("a bank keeps every name it published in its n or a (banks.json has no o or r): "
                              "add the old name to the bank's aliases in meta/entities.json")
                error(f"{INDEX_REL}/{name}: {label}: {said}; {advice}")
            if list_name == "banks":
                lost = [text for text in entry_names(entry, ("a",)) if text not in kept]
                if lost:
                    said = (f"the alias {listed(lost)} published at {base} is gone" if len(lost) == 1
                            else f"the aliases {listed(lost)} published at {base} are gone")
                    warn(f"{INDEX_REL}/{name}: {label}: {said}. If it was the bank's name once, keep it: "
                         "a bank of the user's titled so stops counting as the catalog bank's shadow")
            had = entry.get("c")
            if list_name == "brands" and isinstance(had, list) and had and not now.get("c"):
                why = international_why.get(now["k"]) or "as it has no countries"
                warn(f"{INDEX_REL}/{name}: {label} had countries ({', '.join(map(str, had))}) at {base} and is "
                     f"international now, {why}. If that isn't meant, give it its countries in meta/entities.json")
    return notes


def check_published_logos(base, withdrawn):
    """A logo copy committed at `base` is still here, referenced or not, unless it was withdrawn.

    An older index, or the snapshot bundled in an app already shipped, may still point at it, and
    a copy deleted from the repository is a 404 there and a letter plate in place of the logo. A
    clean-up of unreferenced copies, or a `rm -rf index/v2` before a build, would otherwise pass.
    When git can't tell, check_published_keys has warned already.
    """
    try:
        listed = git("ls-tree", "-r", "-z", "--name-only", f"{base}^{{commit}}", "--", f"{INDEX_REL}/logos")
    except OSError:
        return
    if listed.returncode != 0:
        return
    names = [name for name in listed.stdout.decode("utf-8", "surrogateescape").split("\0") if name]
    taken_down = {h for entry in withdrawn.values() for h in entry["logos"]}
    gone = [name for name in names if not (ROOT / name).exists() and PurePosixPath(name).stem not in taken_down]
    if gone:
        shown = ", ".join(PurePosixPath(name).name for name in gone[:4]) + (", ..." if len(gone) > 4 else "")
        counted = (f"1 logo copy published at {base} is" if len(gone) == 1
                   else f"{len(gone)} logo copies published at {base} are")
        error(f"{INDEX_REL}/logos: {counted} gone ({shown}); copies are never deleted, except by withdraw.py. "
              f"Bring them back with git checkout {base} -- {INDEX_REL}/logos")


def check_min_app_build():
    """MIN_APP_BUILD is 0 or on the app's own scale, where every build that reads index v2 is 1012018 or more."""
    if not is_int(MIN_APP_BUILD) or not (MIN_APP_BUILD == 0 or MIN_APP_BUILD >= MIN_APP_VERSION_SCALE):
        error(f"MIN_APP_BUILD is {MIN_APP_BUILD!r}: it is 0, or the oldest app version as "
              "major * 1,000,000 + minor * 1,000 + patch (1.13.0 = 1013000), never a store build number")


# ---------------------------------------------------------------------------------------------
# The tax on interest (app 2.4.0): a file a country in tax/, edited by hand, served as
# index/v2/interest-tax-<country>.json with format, updated and rev added. The app has the
# arithmetic of each country it knows (its InterestTaxRegime); the file has the numbers, so that a
# new rate, threshold or date reaches the app with no new build. What needs new arithmetic needs a
# new build too: raise the file's min_app_build to it, and older builds keep the rules they ship.
# Amounts are whole units of the currency (2400000 is 2.4 mln roubles), rates in basis points.

TAX_DIR = ROOT / "tax"
TAX_FORMAT = 1
TAX_BUDGET = (16 * 1024, 4 * 1024)
TAX_NAME_PATTERN = re.compile(r"^interest-tax-[a-z]{2}\.json$")
TAX_FIELDS = ("country", "currency", "law", "min_app_build", "due", "notices", "years")
TAX_SPAN_FIELDS = ("from", "to", "exempt", "free_base", "free_rate_year", "withholding", "bands", "other_with_salary", "long_deposit_months",
                   "due", "notices", "note")


def check_tax_day(where, value):
    """A day of the year after the one taxed: {"month": 12, "day": 1}."""
    if not check_fields(where, value, ("month", "day"), ("month", "day")):
        return
    month, day = value["month"], value["day"]
    try:
        if not (is_int(month) and is_int(day)):
            raise ValueError
        datetime.date(2001, month, day)
    except ValueError:
        error(f"{where}: {month!r}-{day!r} is not a day of a year (not 29 February either)")


def check_tax_bands(where, bands):
    """Rates from the lowest income up: each band but the last ends at a higher up_to; the last goes on."""
    if not isinstance(bands, list) or not bands:
        error(f"{where}: bands must be a list of at least one band")
        return
    below = 0
    for i, band in enumerate(bands):
        at = f"{where}.bands[{i}]"
        if not check_fields(at, band, ("up_to", "bps"), ("bps",)):
            continue
        if not is_int(band["bps"]) or not 0 <= band["bps"] <= 10000:
            error(f"{at}: bps must be 0 to 10000 (13% is 1300)")
        if i == len(bands) - 1:
            if "up_to" in band:
                error(f"{at}: the last band has no up_to: it takes everything above the one before")
        elif not is_int(band.get("up_to")) or band["up_to"] <= below:
            error(f"{at}: up_to must be a whole amount above the band before's ({below})")
        else:
            below = band["up_to"]


def check_tax(path, document):
    """What the app checks before it takes a tax file, so that a file it would turn down never ships."""
    where = rel(path)
    if not check_fields(where, document, TAX_FIELDS, ("country", "currency", "due", "notices", "years")):
        return
    country, currency = document["country"], document["currency"]
    if not (isinstance(country, str) and COUNTRY_PATTERN.match(country)):
        error(f"{where}: country must be an ISO code such as \"RU\"")
    elif path.name != f"interest-tax-{country.lower()}.json":
        error(f"{where}: the file of {country} is interest-tax-{country.lower()}.json")
    if not (isinstance(currency, str) and CURRENCY_PATTERN.match(currency)):
        error(f"{where}: currency must be an ISO code such as \"RUB\"")
    if "law" in document and not is_text(document["law"]):
        error(f"{where}: law must be a non-empty text")
    min_app = document.get("min_app_build", 0)
    if not is_int(min_app) or not (min_app == 0 or min_app >= MIN_APP_VERSION_SCALE):
        error(f"{where}: min_app_build is {min_app!r}: 0, or the oldest app version as "
              "major * 1,000,000 + minor * 1,000 + patch (2.4.0 = 2004000)")
    check_tax_day(f"{where}.due", document["due"])
    check_tax_day(f"{where}.notices", document["notices"])
    spans = document["years"]
    if not isinstance(spans, list) or not spans:
        error(f"{where}: years must be a list of at least one span")
        return
    next_year = None
    for i, span in enumerate(spans):
        at = f"{where}.years[{i}]"
        if not check_fields(at, span, TAX_SPAN_FIELDS, ("from",)):
            continue
        start, end, last = span["from"], span.get("to"), i == len(spans) - 1
        if not is_int(start) or not 1990 <= start <= 2200:
            error(f"{at}: from must be a year")
            next_year = None
            continue
        if next_year is not None and start != next_year:
            error(f"{at}: starts in {start}, but the span before ends in {next_year - 1}: the years run on with no gap")
        if last:
            if end is not None:
                error(f"{at}: the last span goes on: it has no to")
        elif not is_int(end) or end < start:
            error(f"{at}: to must be a year no earlier than from")
        next_year = end + 1 if is_int(end) else None
        for flag in ("exempt", "other_with_salary"):
            if flag in span and not isinstance(span[flag], bool):
                error(f"{at}: {flag} must be true or false")
        if "note" in span and not is_text(span["note"]):
            error(f"{at}: note must be a non-empty text")
        for day in ("due", "notices"):
            if day in span:
                check_tax_day(f"{at}.{day}", span[day])
        if span.get("exempt") is True:
            for name in ("free_base", "free_rate_year", "withholding", "bands", "other_with_salary", "long_deposit_months"):
                if name in span:
                    error(f"{at}: an exempt span has no {name}")
            continue
        if "bands" not in span:
            error(f"{at}: missing 'bands'")
        else:
            check_tax_bands(at, span["bands"])
        if not is_int(span.get("free_base", 0)) or span.get("free_base", 0) < 0:
            error(f"{at}: free_base must be a whole amount, 0 or more")
        months = span.get("long_deposit_months")
        if months is not None and (not is_int(months) or not 1 <= months <= 120):
            error(f"{at}: long_deposit_months must be 1 to 120, or left out for no carry")
        if span.get("free_rate_year", "current") not in ("current", "previous"):
            error(f"{at}: free_rate_year is \"current\" (the year taxed, as when left out) or \"previous\" (the year before it)")
        if "withholding" in span:
            held = span["withholding"]
            if check_fields(f"{at}.withholding", held, ("bps", "free"), ("bps", "free")):
                if not is_int(held["bps"]) or not 0 <= held["bps"] <= 10000:
                    error(f"{at}.withholding: bps must be 0 to 10000 (13% is 1300)")
                if held["free"] not in ("per_bank", "none"):
                    error(f"{at}.withholding: free is \"per_bank\" (each bank takes the free amount off what it paid) or \"none\"")


def build_tax():
    """The tax files as the app reads them, by name: {} when tax/ has none."""
    documents = {}
    if not TAX_DIR.is_dir():
        return documents
    for path in sorted(TAX_DIR.iterdir()):
        if path.name.startswith("."):
            continue
        if not TAX_NAME_PATTERN.match(path.name):
            error(f"{rel(path)}: a tax file is named interest-tax-<country>.json")
            continue
        source = load_json(path)
        if source is None:
            continue
        check_tax(path, source)
        if not isinstance(source, dict):
            continue
        updated, _ = last_input_date((f"tax/{path.name}",), rel(path))
        document = dict(source, format=TAX_FORMAT, updated=updated)
        document.setdefault("min_app_build", 0)
        document["rev"] = index_rev(document)
        documents[path.name] = document
    return documents


# ---------------------------------------------------------------------------------------------
# Public holidays (app 2.7.5): a file a country in holidays/, edited by hand, built into one
# index/v2/holidays.json for every country. A country has its days as rules (a date, a day from
# Easter, the n-th weekday of a month), worked out here into dates, so that the app needs no
# arithmetic of its own; and, where each year's calendar is an act of its own (Russia), the years
# approved so far, which go before the rules. holidays/names.json names every day in the app's
# languages.

HOLIDAY_DIR = ROOT / "holidays"
HOLIDAY_FILE = "holidays.json"
HOLIDAY_FORMAT = 1
HOLIDAY_BUDGET = (96 * 1024, 16 * 1024)
HOLIDAY_YEARS = range(2026, 2037)
HOLIDAY_FIELDS = ("country", "law", "weekend", "easter", "rules", "days", "years")
HOLIDAY_STATUSES = ("approved", "law", "provisional")
HOLIDAY_DAY_FIELDS = ("date", "easter", "month", "weekday", "nth", "name", "days", "on_sunday", "on_weekend", "from", "to")
MONTH_DAY_PATTERN = re.compile(r"^\d{2}-\d{2}$")
ONE_DAY = datetime.timedelta(days=1)


def easter_sunday(year, orthodox=False):
    """Easter Sunday in the Gregorian calendar: the western one, or the Orthodox one."""
    if orthodox:
        a, b, c = year % 4, year % 7, year % 19
        d = (19 * c + 15) % 30
        e = (2 * a + 4 * b - d + 34) % 7
        month, day = divmod(d + e + 114, 31)
        # 13 days between the Julian calendar and the Gregorian one, 1900 to 2099.
        return datetime.date(year, month, day + 1) + datetime.timedelta(days=13)
    a, b, c = year % 19, year // 100, year % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    k = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * k) // 451
    month, day = divmod(h + k - 7 * m + 114, 31)
    return datetime.date(year, month, day + 1)


def month_day(year, text):
    return datetime.date(year, int(text[:2]), int(text[3:]))


def holiday_rule_date(rule, year, orthodox):
    if "date" in rule:
        return month_day(year, rule["date"])
    if "easter" in rule:
        return easter_sunday(year, orthodox) + datetime.timedelta(days=rule["easter"])
    if rule["nth"] < 0:
        last = datetime.date(year, rule["month"] + 1, 1) - ONE_DAY if rule["month"] < 12 else datetime.date(year, 12, 31)
        return last - datetime.timedelta(days=(last.isoweekday() - rule["weekday"]) % 7 + 7 * (-rule["nth"] - 1))
    first = datetime.date(year, rule["month"], 1)
    return first + datetime.timedelta(days=(rule["weekday"] - first.isoweekday()) % 7 + 7 * (rule["nth"] - 1))


def holidays_by_rule(source, year):
    """{date: name} of `year` by the country's rules, with the days a weekend moves."""
    orthodox, weekend = source.get("easter") == "orthodox", source.get("weekend", [6, 7])
    days, moving = {}, []
    for rule in source["days"]:
        if not rule.get("from", year) <= year <= rule.get("to", year):
            continue
        first = holiday_rule_date(rule, year, orthodox)
        for i in range(rule.get("days", 1)):
            day = first + i * ONE_DAY
            if rule.get("on_sunday") == "day_before" and day.isoweekday() == 7:
                day -= ONE_DAY
            days.setdefault(day, rule["name"])
            if (rule.get("on_sunday") == "next_working" and day.isoweekday() == 7) or (
                    rule.get("on_weekend") == "next_working" and day.isoweekday() in weekend):
                moving.append((day, rule["name"]))
    # After every day is known: the day off lands past the others, as 4 May 2027 in Serbia.
    for day, name in sorted(moving):
        while day in days or day.isoweekday() in weekend:
            day += ONE_DAY
        days[day] = "day_off_moved"
    return {day: name for day, name in days.items() if day.year == year}


def holiday_ranges(days):
    """[["01-01", "01-06", name], …]: days running on under one name as one range."""
    ranges = []
    for day, name in sorted(days.items()):
        if ranges and ranges[-1][2] == name and ranges[-1][1] + ONE_DAY == day:
            ranges[-1][1] = day
        else:
            ranges.append([day, day, name])
    return [[a.strftime("%m-%d"), name] if a == b else [a.strftime("%m-%d"), name, b.strftime("%m-%d")]
            for a, b, name in ranges]


def check_holiday_rule(where, rule, names):
    if not check_fields(where, rule, HOLIDAY_DAY_FIELDS, ("name",)):
        return
    if rule["name"] not in names:
        error(f"{where}: {rule['name']!r} is not in holidays/names.json")
    kinds = [kind for kind in ("date", "easter", "nth") if kind in rule]
    if len(kinds) != 1:
        error(f"{where}: a day has one of date, easter, or month + weekday + nth")
    elif kinds == ["date"]:
        try:
            month_day(2027, rule["date"] if MONTH_DAY_PATTERN.match(rule["date"]) else "xx-xx")
        except (TypeError, ValueError):
            error(f"{where}: {rule['date']!r} is not a day such as \"05-09\"")
    elif kinds == ["easter"] and not is_int(rule["easter"]):
        error(f"{where}: easter is the number of days from Easter Sunday")
    elif kinds == ["nth"] and not (is_int(rule["nth"]) and rule["nth"] in (1, 2, 3, 4, -1)
                                   and is_int(rule.get("month")) and 1 <= rule["month"] <= 12
                                   and is_int(rule.get("weekday")) and 1 <= rule["weekday"] <= 7):
        error(f"{where}: month 1 to 12, weekday 1 (Monday) to 7, nth 1 to 4 or -1 for the last")
    if not is_int(rule.get("days", 1)) or not 1 <= rule.get("days", 1) <= 14:
        error(f"{where}: days must be 1 to 14")
    if rule.get("on_sunday", "next_working") not in ("next_working", "day_before"):
        error(f"{where}: on_sunday is next_working or day_before")
    if rule.get("on_weekend", "next_working") != "next_working":
        error(f"{where}: on_weekend is next_working")
    for name in ("from", "to"):
        if name in rule and not is_int(rule[name]):
            error(f"{where}: {name} must be a year")


def holiday_year_of_act(where, year, entry, names):
    """A year approved by an act, as the app reads it; None after recording what is wrong."""
    if not check_fields(where, entry, ("status", "act", "off", "work"), ("status", "off")):
        return None
    if entry["status"] not in HOLIDAY_STATUSES:
        error(f"{where}: status is one of {', '.join(HOLIDAY_STATUSES)}")
    if "act" in entry and not is_text(entry["act"]):
        error(f"{where}: act must be a non-empty text")
    days = {}
    try:
        for first, last, name in entry["off"]:
            day, end = month_day(year, first), month_day(year, last)
            if end < day:
                raise ValueError(f"{first} to {last}")
            if name not in names:
                error(f"{where}: {name!r} is not in holidays/names.json")
            while day <= end:
                if day in days:
                    error(f"{where}: {day} is off twice")
                days[day] = name
                day += ONE_DAY
        work = []
        for day, for_day in entry.get("work", []):
            worked, instead = month_day(year, day), month_day(year, for_day)
            if worked in days or worked.isoweekday() not in (6, 7):
                error(f"{where}: {worked} can't be worked: it is a weekday, or off by the same act")
            if instead not in days:
                error(f"{where}: {worked} is worked for {instead}, which is not off")
            work.append([day, for_day])
    except (TypeError, ValueError) as e:
        error(f"{where}: off is [first, last, name] and work is [day, the day it is worked for]: {e}")
        return None
    document = {"s": entry["status"], "off": holiday_ranges(days)}
    if work:
        document["work"] = sorted(work)
    if "act" in entry:
        document["act"] = entry["act"]
    return document


def check_published_holidays(base, document):
    """A country published at `base` stays, and so does every year of it: ledgers have picked it."""
    committed = committed_index(base, HOLIDAY_FILE)
    if not isinstance(committed, dict):
        return
    now = {country["c"]: set(country["y"]) for country in document["countries"]}
    for country in committed.get("countries", []):
        gone = set(country["y"]) - now.get(country["c"], set())
        if gone:
            error(f"{INDEX_REL}/{HOLIDAY_FILE}: {country['c']} {', '.join(sorted(gone))} was published at {base} and is gone")


def build_holidays():
    """holidays.json as the app reads it, or None when holidays/ has none or is wrong."""
    if not HOLIDAY_DIR.is_dir():
        return None
    names = load_json(HOLIDAY_DIR / "names.json")
    if not isinstance(names, dict):
        return None
    for key, name in names.items():
        if not isinstance(name, dict) or sorted(name) != sorted(CATEGORY_LANGUAGES) or not all(map(is_text, name.values())):
            error(f"holidays/names.json: {key!r} must be named in {', '.join(CATEGORY_LANGUAGES)}")
    before = len(errors)
    countries, used = [], set()
    for path in sorted(HOLIDAY_DIR.glob("*.json")):
        if path.name == "names.json":
            continue
        where, source = rel(path), load_json(path)
        if source is None or not check_fields(where, source, HOLIDAY_FIELDS, ("country", "law", "days")):
            continue
        country = source["country"]
        if not (isinstance(country, str) and COUNTRY_PATTERN.match(country)) or path.name != f"{country.lower()}.json":
            error(f"{where}: country must be the ISO code the file is named by")
            continue
        weekend = source.get("weekend", [6, 7])
        if not isinstance(weekend, list) or not weekend or not all(is_int(d) and 1 <= d <= 7 for d in weekend):
            error(f"{where}: weekend is a list of days, 1 (Monday) to 7")
        if source.get("rules", "law") not in HOLIDAY_STATUSES:
            error(f"{where}: rules is the status of a year worked out by them: {', '.join(HOLIDAY_STATUSES)}")
        for i, rule in enumerate(source["days"]):
            check_holiday_rule(f"{where}.days[{i}]", rule, names)
        if len(errors) > before:
            continue
        years = {}
        acts = source.get("years", {})
        for year in HOLIDAY_YEARS:
            if str(year) in acts:
                years[str(year)] = holiday_year_of_act(f"{where}.years.{year}", year, acts[str(year)], names)
            else:
                years[str(year)] = {"s": source.get("rules", "law"), "off": holiday_ranges(holidays_by_rule(source, year))}
        for text in sorted(set(acts) - set(years)):
            error(f"{where}: {text} is not one of the years built, {HOLIDAY_YEARS[0]} to {HOLIDAY_YEARS[-1]}")
        for entry in years.values():
            used.update(item[1] for item in (entry or {}).get("off", []))
        countries.append({"c": country, "w": weekend, "law": source["law"], "y": years})
    if len(errors) > before:
        return None
    for key in sorted(set(names) - used):
        warn(f"holidays/names.json: no country has {key!r}")
    updated, _ = last_input_date(("holidays",), "holidays/")
    document = {"format": HOLIDAY_FORMAT, "updated": updated, "min_app_build": 0,
                "names": names, "countries": countries}
    document["rev"] = index_rev(document)
    return document


# ---------------------------------------------------------------------------------------------
# Output

def gzip_size(data):
    return len(gzip.compress(data, compresslevel=GZIP_LEVEL, mtime=0))


def check_budget(name, raw, packed):
    raw_limit, gzip_limit = BUDGETS[name]
    for label, size, limit in (("raw", raw, raw_limit), ("gzipped", packed, gzip_limit)):
        if size > limit:
            error(f"{INDEX_REL}/{name}: {kb(size)} {label}, over its budget of {kb(limit)}")
        elif size > limit * WARN_AT:
            warn(f"{INDEX_REL}/{name}: {kb(size)} {label}, over {round(WARN_AT * 100)}% of its budget of {kb(limit)}")


def kb(size):
    return f"{size / 1024:.1f} KB"


def size_line(name, raw, packed, what):
    raw_limit, gzip_limit = BUDGETS[name]
    return (f"  {INDEX_REL}/{name:<12} {what:<36} {kb(raw):>9} raw ({raw / raw_limit:4.0%} of {kb(raw_limit)}), "
            f"{kb(packed):>8} gzipped ({packed / gzip_limit:4.0%} of {kb(gzip_limit)})")


def report_and_exit(check, lines):
    for line in lines:
        print(line)
    if warnings:
        print(f"\nWarnings ({len(warnings)}):")
        for message in warnings:
            print(f"  ! {message}")
    if errors:
        print(f"\nErrors ({len(errors)}):")
        for message in errors:
            print(f"  ✗ {message}")
        print(f"\n{'Check' if check else 'Build'} FAILED: {len(errors)} error(s), {len(warnings)} warning(s)"
              + ("" if check else "; nothing was written"))
        sys.exit(1)
    print(f"\n{'Check passed' if check else 'Built'}: {len(warnings)} warning(s)")
    sys.exit(0)


class Resolved:
    """What packs/ and meta/ say, resolved into the index's bank and brand entries."""

    def __init__(self, **fields):
        self.__dict__.update(fields)


def resolve():
    """Reads packs/ and meta/ and builds the index entries, writing nothing and asking git nothing.

    Returns (Resolved, None), or (None, why) when the errors are such that building on would only
    bury them under follow-on complaints. Every problem found is in `errors` and `warnings`.
    validate.py calls this too, so both scripts see the same entries.
    """
    packs = load_packs()
    categories = load_categories()
    meta_complete = load_pack_meta(packs, categories)
    regions = load_regions()
    renamed = load_renamed()
    withdrawn = load_withdrawn()
    if errors or not meta_complete or regions is None:
        return None, "Packs or meta/ have errors, so the index was not built."

    ordered = sorted(packs.values(), key=lambda pack: pack.rank)
    bank_packs = [pack for pack in ordered if pack.type == "banks"]
    payee_packs = [pack for pack in ordered if pack.type == "payees"]

    banks_by_key = {}
    for pack in bank_packs:
        for entity in pack.entities:
            if entity["key"] in banks_by_key:
                error(f"bank key {entity['key']!r} is in {banks_by_key[entity['key']]} and {pack.id}; "
                      "a bank key must be in one pack only")
            banks_by_key.setdefault(entity["key"], pack.id)
    brand_keys = {entity["key"] for pack in payee_packs for entity in pack.entities}
    overrides = load_entity_meta(banks_by_key, brand_keys, categories, {pack.id for pack in payee_packs})
    if errors:
        return None, "meta/entities.json or the bank keys have errors, so the index was not built."

    logos = Logos()
    banks = build_banks(bank_packs, overrides, logos)
    check_bank_groups(banks)
    international_why = {}
    brands = build_brands(payee_packs, overrides, categories, logos, international_why)
    renamed_banks, renamed_brands = split_renamed(renamed, set(banks_by_key), brand_keys)
    entries = [("banks", entry) for entry in banks] + [("payees", entry) for entry in brands]
    marks_source = load_marks()
    check_withdrawn(withdrawn, entries, marks_source)
    marks = build_marks(marks_source, entries, withdrawn, logos)
    for kind, entry in entries:
        if is_withdrawn(withdrawn, kind, entry["k"]):
            entry.pop("f", None)  # the neutral picture is no full-bleed tile

    used = {brand["g"] for brand in brands}
    for cid in sorted(set(categories) - used):
        warn(f"meta/categories.json: no brand is in {cid!r}")

    return Resolved(
        categories=categories, regions=regions, bank_packs=bank_packs, payee_packs=payee_packs,
        logos=logos, banks=banks, brands=brands, renamed_banks=renamed_banks, renamed_brands=renamed_brands,
        international_why=international_why, withdrawn=withdrawn, marks=marks,
    ), None


def main():
    parser = argparse.ArgumentParser(description="Build the v2 catalog index from packs/ and meta/.")
    parser.add_argument("--check", action="store_true",
                        help="write nothing; fail if the committed index is stale or anything is wrong")
    parser.add_argument("--base", default="HEAD",
                        help="commit whose index the published keys are compared with (default: HEAD)")
    args = parser.parse_args()

    resolved, problem = resolve()
    if resolved is None:
        report_and_exit(args.check, [problem])
    categories, regions, logos = resolved.categories, resolved.regions, resolved.logos
    bank_packs, payee_packs = resolved.bank_packs, resolved.payee_packs
    banks, brands = resolved.banks, resolved.brands
    renamed_banks, renamed_brands = resolved.renamed_banks, resolved.renamed_brands

    updated, updated_note = last_input_date()
    common = {
        "format": FORMAT,
        "updated": updated,
        "min_app_build": MIN_APP_BUILD,
        "base_url": BASE_URL,
        "logo_path": LOGO_PATH,
    }
    banks_doc = dict(common, reserve=regions["reserve"], regions=regions["regions"],
                     country_names=regions["country_names"], renamed=renamed_banks, banks=banks)
    category_list = [
        {"id": cid, "rank": item["rank"], "icon": item["icon"], "color": item["color"], "n": item["n"]}
        for cid, item in sorted(categories.items(), key=lambda pair: pair[1]["rank"])
    ]
    brands_doc = dict(common, categories=category_list, renamed=renamed_brands, brands=brands)
    marks_doc = dict(common, **resolved.marks)
    for document, kind, entries in ((banks_doc, "banks", banks), (brands_doc, "payees", brands)):
        off = off_list(resolved.withdrawn, kind, [entry["k"] for entry in entries if "h" in entry])
        if off:
            document["off"] = off
    for document in (banks_doc, brands_doc, marks_doc):
        document["rev"] = index_rev(document)

    documents = {"banks.json": (banks_doc, "banks"), "brands.json": (brands_doc, "brands")}
    notes = check_published(args.base, documents, resolved.international_why)
    check_published_logos(args.base, resolved.withdrawn)
    check_min_app_build()

    texts = {name: render(document).encode("utf-8") for name, (document, _) in documents.items()}
    texts[MARKS_FILE] = render(marks_doc).encode("utf-8")
    sizes = {name: (len(data), gzip_size(data)) for name, data in texts.items()}
    for name, (raw, packed) in sizes.items():
        check_budget(name, raw, packed)

    tax_documents = build_tax()
    tax_texts = {name: render(document).encode("utf-8") for name, document in tax_documents.items()}
    for name, data in tax_texts.items():
        raw, packed = len(data), gzip_size(data)
        if raw > TAX_BUDGET[0] or packed > TAX_BUDGET[1]:
            error(f"{INDEX_REL}/{name}: {kb(raw)} raw, {kb(packed)} gzipped, over its budget of "
                  f"{kb(TAX_BUDGET[0])} and {kb(TAX_BUDGET[1])}")
    texts.update(tax_texts)
    holidays = build_holidays()
    if holidays is not None:
        data = render(holidays).encode("utf-8")
        raw, packed = len(data), gzip_size(data)
        if raw > HOLIDAY_BUDGET[0] or packed > HOLIDAY_BUDGET[1]:
            error(f"{INDEX_REL}/{HOLIDAY_FILE}: {kb(raw)} raw, {kb(packed)} gzipped, over its budget of "
                  f"{kb(HOLIDAY_BUDGET[0])} and {kb(HOLIDAY_BUDGET[1])}")
        check_published_holidays(args.base, holidays)
        texts[HOLIDAY_FILE] = data
    elif (INDEX_DIR / HOLIDAY_FILE).exists() and not errors:
        error(f"{INDEX_REL}/{HOLIDAY_FILE}: holidays/ has nothing to build it from; a published file is never taken away")
    if INDEX_DIR.is_dir():
        for path in sorted(INDEX_DIR.glob("interest-tax-*.json")):
            if path.name not in tax_texts:
                error(f"{rel(path)}: tax/ has no {path.name}; a published tax file is never taken away")

    # Logo copies are immutable: never rewritten, only added; only withdraw.py deletes any.
    missing_logos = []
    for h, data in sorted(logos.files.items()):
        path = LOGO_DIR / f"{h}.png"
        if not path.exists():
            missing_logos.append(h)
        elif path.read_bytes() != data:
            error(f"{rel(path)}: its bytes are not the logo with that hash; logo copies are never rewritten")
    unreferenced = 0
    if LOGO_DIR.is_dir():
        for path in sorted(LOGO_DIR.iterdir()):
            if path.name.startswith("."):
                continue
            if not re.fullmatch(r"[0-9a-f]{%d}\.png" % HASH_DIGITS, path.name):
                warn(f"{rel(path)}: not a hashed logo name")
            elif path.stem not in logos.files:
                unreferenced += 1
                if keyed_hash(LOGO_HASH_KEY, path.read_bytes()) != path.stem:
                    error(f"{rel(path)}: its bytes don't match its name")

    stale = []
    if args.check:
        for name, data in texts.items():
            path = INDEX_DIR / name
            if not path.exists() or path.read_bytes() != data:
                stale.append(f"{INDEX_REL}/{name}")
        if missing_logos:
            stale.append(f"{len(missing_logos)} logo(s) in {INDEX_REL}/logos/")
        if stale:
            error(f"the index is stale ({', '.join(stale)}); run python3 build.py and commit the result")

    if not errors and not args.check:
        INDEX_DIR.mkdir(parents=True, exist_ok=True)
        LOGO_DIR.mkdir(parents=True, exist_ok=True)
        for name, data in texts.items():
            path = INDEX_DIR / name
            if not path.exists() or path.read_bytes() != data:
                path.write_bytes(data)
        for h in missing_logos:
            (LOGO_DIR / f"{h}.png").write_bytes(logos.files[h])

    shared = sum(1 for brand in brands if "ps" in brand)
    by_category = {}
    for brand in brands:
        by_category[brand["g"]] = by_category.get(brand["g"], 0) + 1
    logo_bytes = sum(len(data) for data in logos.files.values())
    lines = [
        f"Index v2: format {FORMAT}, updated {updated}" + (f" ({updated_note})" if updated_note else ""),
        f"  rev: banks {banks_doc['rev']}, brands {brands_doc['rev']}",
        size_line("banks.json", *sizes["banks.json"],
                  f"{len(banks)} banks from {len(bank_packs)} packs"),
        size_line("brands.json", *sizes["brands.json"],
                  f"{len(brands)} brands from {len(payee_packs)} packs"),
        size_line(MARKS_FILE, *sizes[MARKS_FILE],
                  f"{len(marks_doc['cards'])} card and {len(marks_doc['wallets'])} wallet marks"),
        "  Taken down: " + ", ".join(
            f"{name} {'all' if document.get('off') == ['*'] else len(document.get('off', ()))}"
            for name, document in (("banks", banks_doc), ("brands", brands_doc), ("marks", marks_doc))),
        f"  {INDEX_REL}/logos/     {len(logos.files)} logos referenced, {logo_bytes / 1024 / 1024:.1f} MB; "
        + (f"{len(missing_logos)} to add" if args.check else f"{len(missing_logos)} added")
        + f", {unreferenced} older copies kept",
        f"  {shared} brand keys are shared between packs; "
        f"renamed: {len(renamed_banks)} bank(s), {len(renamed_brands)} brand(s)",
        "  Brands with replaced names (r): {}, with transliterations (t): {}, with former names (o): {}".format(
            *(sum(1 for brand in brands if field in brand) for field in ("r", "t", "o"))),
        "  Brands by category: " + ", ".join(
            f"{cid} {by_category.get(cid, 0)}"
            for cid, _ in sorted(categories.items(), key=lambda pair: pair[1]["rank"])),
    ] + [
        f"  {INDEX_REL}/{name}: rev {document['rev']}, updated {document['updated']}, "
        f"{len(document['years'])} span(s) from {document['years'][0].get('from')}"
        for name, document in tax_documents.items() if isinstance(document.get("years"), list) and document["years"]
    ] + ([
        f"  {INDEX_REL}/{HOLIDAY_FILE}: rev {holidays['rev']}, updated {holidays['updated']}, "
        f"{len(holidays['countries'])} countries, {kb(len(texts[HOLIDAY_FILE]))} raw, "
        f"{kb(gzip_size(texts[HOLIDAY_FILE]))} gzipped"
    ] if holidays else []) + [f"  {note}" for note in notes]
    report_and_exit(args.check, lines)


if __name__ == "__main__":
    main()
