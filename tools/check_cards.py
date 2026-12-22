#!/usr/bin/env python3
"""Contrôle des fiches de l'index des arks (dépôt ArchC-Language/arks-index).

Préparé dans ArchC-dev (campagne 7 — packages, 2026-12-22). archc n'est
pas public, l'action de l'index ne peut donc pas l'exécuter : ce script relit
les fiches lui-même. Sa lecture du FORMAT est tenue d'accord avec celle
d'archc (`ArkManifest::read_index`, spec §9.8.5 « The arks index ») par le
test de parité de `tests/modules/ark_manifest.cpp`, qui passe les mêmes
fiches aux deux lecteurs.

Usage :
  check_cards.py --format FICHE…              # le format seul (le test de parité)
  check_cards.py --base ANCIEN --head NOUVEAU  # une PR : format, nom de fichier,
                                               # adresse https, versions publiées intactes
  check_cards.py … --fetch                     # en plus : commit rapporté, sha256 recalculé
                                               # (réseau ; jamais dans un test)

Code de sortie : 0 si tout est accepté, 1 sinon (chaque refus sur sa ligne).
Aucune valeur d'une fiche ne passe par un shell ; une adresse qui commence
par `-` est refusée avant tout usage, et `--` précède toute adresse.
"""

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile

SUFFIX = ".ark"
FOLDER = "arks"
SCHEME = "https://"
MAX_NAME = 64


class Fault(Exception):
    pass


# --------------------------------------------------------------------------
# Le lexeur et le lecteur d'une fiche (miroir de ArkManifest::lex / read_index).
# --------------------------------------------------------------------------

def is_alpha(c):
    return c.isascii() and (c.isalpha() or c == "_")


def lex(s):
    out, i, line = [], 0, 1
    while i < len(s):
        c = s[i]
        if c in " \t\r\n":
            line += c == "\n"
            i += 1
            continue
        if s.startswith("//", i):
            while i < len(s) and s[i] != "\n":
                i += 1
            continue
        if s.startswith("/*", i):
            j = s.find("*/", i + 2)
            if j < 0:
                raise Fault(f"line {line}: a comment is not closed")
            line += s.count("\n", i, j)
            i = j + 2
            continue
        if c == '"':
            text, i, closed = "", i + 1, False
            while i < len(s) and s[i] != "\n":
                if s[i] == "\\" and i + 1 < len(s) and s[i + 1] in '"\\':
                    text += s[i + 1]
                    i += 2
                    continue
                if s[i] == '"':
                    closed = True
                    i += 1
                    break
                text += s[i]
                i += 1
            if not closed:
                raise Fault(f"line {line}: a string is not closed")
            out.append(("str", text, line))
            continue
        if c.isascii() and c.isdigit():
            j = i
            while j < len(s) and (s[j].isascii() and (s[j].isdigit() or is_alpha(s[j])) or s[j] in ".-"):
                j += 1
            out.append(("num", s[i:j], line))
            i = j
            continue
        if is_alpha(c):
            j = i
            while j < len(s) and (is_alpha(s[j]) or (s[j].isascii() and s[j].isdigit())):
                j += 1
            out.append(("word", s[i:j], line))
            i = j
            continue
        if c in ";,":
            out.append((c, c, line))
            i += 1
            continue
        if c in "=<>":
            op = c + ("=" if s.startswith("=", i + 1) else "")
            out.append(("op", op, line))
            i += len(op)
            continue
        raise Fault(f"line {line}: `{c}` is not read in an index card")
    out.append(("end", "", line))
    return out


def number(p):
    return p.isascii() and p.isdigit() and (p == "0" or p[0] != "0") and int(p) < 2 ** 32


def version_key(text):
    core, _, pre = text.partition("-")
    parts = core.split(".")
    if len(parts) != 3 or not all(number(p) for p in parts):
        raise Fault(f"`{text}`: a version is written MAJOR.MINOR.PATCH, numbers without leading zeros")
    if "-" in text:
        for ident in pre.split("."):
            if not ident or not all(ch.isascii() and (ch.isalnum() or ch == "-") for ch in ident):
                raise Fault(f"`{text}`: a pre-release identifier holds letters, digits or `-`")
            if ident.isdigit() and len(ident) > 1 and ident[0] == "0":
                raise Fault(f"`{text}`: a numeric pre-release identifier starts with a zero")
    return tuple(int(p) for p in parts), pre


def valid_name(n):
    if not 1 <= len(n) <= MAX_NAME:
        return "an ark name holds 1 to 64 characters"
    if not all(c.isascii() and (c.islower() or c.isdigit() or c == "-") for c in n):
        return "an ark name holds only lowercase letters, digits and `-`"
    if n[0] == "-" or n[-1] == "-":
        return "an ark name does not start or end with `-`"
    return ""


def valid_location(w):
    if not w or w[0] == "-":
        return "an address is not empty and does not start with `-`"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in w):
        return "an address holds no control character"
    if w.startswith(SCHEME):
        return "" if len(w) > len(SCHEME) else "an `https://` address names a host"
    if "://" in w or "::" in w:
        return "a remote ark is fetched over `https://` only"
    return ""


def hex_of(w, sizes):
    return len(w) in sizes and all(c in "0123456789abcdef" for c in w)


def read_card(text):
    """La fiche lue : {name, git, releases: [{version, key, commit, sha256, retired, line}]}."""
    t, at = lex(text), [0]

    def peek():
        return t[at[0]]

    def take(kind, what):
        k = peek()
        if k[0] != kind:
            raise Fault(f"line {k[2]}: {what} is expected")
        at[0] += 1
        return k[1]

    def end():
        take(";", "`;`")

    card = {"name": "", "git": "", "releases": []}
    while peek()[0] != "end":
        kind, word, line = peek()
        if kind == "word" and word in ("name", "git"):
            if card[word]:
                raise Fault(f"line {line}: `{word}` is written once")
            at[0] += 1
            value = take("str", f"the string of `{word}`")
            why = valid_name(value) if word == "name" else valid_location(value)
            if why:
                raise Fault(f"line {line}: {why}")
            card[word] = value
            end()
            continue
        if not (kind == "word" and word == "version"):
            raise Fault(f"line {line}: a statement of an index card is `name`, `git` or `version`")
        at[0] += 1
        v = take("num", "MAJOR.MINOR.PATCH after `version`")
        rel = {"version": v, "key": version_key(v), "line": line, "retired": None}
        for field, sizes in (("commit", (40, 64)), ("sha256", (64,))):
            if peek()[:2] != ("word", field):
                raise Fault(f"line {line}: a released version states its `{field}`")
            at[0] += 1
            value = take("str", f"the string of `{field}`")
            if not hex_of(value, sizes):
                raise Fault(f"line {line}: `{field}` is written in lowercase hexadecimal digits")
            rel[field] = value
        if peek()[:2] == ("word", "retired"):
            at[0] += 1
            rel["retired"] = take("str", "the reason of `retired`")
        end()
        if any(r["key"] == rel["key"] for r in card["releases"]):
            raise Fault(f"line {line}: the version {v} is released twice")
        card["releases"].append(rel)
    if not card["name"] or not card["git"]:
        raise Fault("an index card states its `name` and its `git` address")
    return card


def load(path):
    with open(path, "rb") as f:
        data = f.read()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Fault("the card is not UTF-8 text")
    return read_card(text)


# --------------------------------------------------------------------------
# La politique de l'index (au-delà du format).
# --------------------------------------------------------------------------

def check_policy(rel_path, card, old):
    base = os.path.basename(rel_path)
    if os.path.dirname(rel_path) != FOLDER or not base.endswith(SUFFIX):
        raise Fault(f"a card lives in `{FOLDER}/<name>{SUFFIX}`")
    if base[: -len(SUFFIX)] != card["name"]:
        raise Fault(f"the file is named `{base}` but the card names `{card['name']}`")
    if not card["git"].startswith(SCHEME):
        raise Fault("the `git` address of an indexed ark is an `https://` address")
    if old is None:
        return
    if old["git"] != card["git"]:
        raise Fault("the `git` address of a published card does not change")
    now = {r["key"]: r for r in card["releases"]}
    for r in old["releases"]:
        n = now.get(r["key"])
        if n is None:
            raise Fault(f"the published version {r['version']} is removed")
        if (n["commit"], n["sha256"]) != (r["commit"], r["sha256"]):
            raise Fault(f"the published version {r['version']} changes its commit or sha256")
        if r["retired"] is not None and n["retired"] is None:
            raise Fault(f"the retired version {r['version']} is published again")


# --------------------------------------------------------------------------
# --fetch : le commit rapporté, l'empreinte recalculée (miroir de
# Packages::Tree::fingerprint).
# --------------------------------------------------------------------------

def fingerprint(root):
    entries = []
    for d, dirs, files in os.walk(root, followlinks=False):
        for n in files + [x for x in dirs if os.path.islink(os.path.join(d, x))]:
            p = os.path.join(d, n)
            entries.append((os.path.relpath(p, root).replace(os.sep, "/"), p))
    h = hashlib.sha256()
    for rel, p in sorted(entries, key=lambda e: e[0].encode()):
        if os.path.islink(p):
            h.update(b"l " + rel.encode() + b"\0" + os.readlink(p).encode() + b"\0")
        elif os.path.isfile(p):
            with open(p, "rb") as f:
                data = f.read()
            digest = hashlib.sha256(data).hexdigest().encode()
            h.update(b"f " + rel.encode() + b"\0" + str(len(data)).encode() + b"\0" + digest + b"\0")
        else:
            raise Fault(f"`{rel}` is not a regular file nor a link")
    return h.hexdigest()


GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "HOME": tempfile.gettempdir(), "PATH": os.environ.get("PATH", "")}


def git(*args, cwd=None):
    r = subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "protocol.allow=never",
                        "-c", "protocol.https.allow=always", *args],
                       cwd=cwd, env=GIT_ENV, stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
    if r.returncode != 0:
        raise Fault("git failed: " + r.stderr.decode("utf-8", "replace").strip().splitlines()[-1:][0]
                    if r.stderr.strip() else "git failed")


def check_fetch(card, fresh):
    for r in fresh:
        work = tempfile.mkdtemp(prefix="arks-index-")
        try:
            repo = os.path.join(work, "repo")
            git("init", "--quiet", repo)
            git("fetch", "--quiet", "--depth", "1", "--no-recurse-submodules", "--", card["git"], r["commit"],
                cwd=repo)
            git("-c", "advice.detachedHead=false", "checkout", "--quiet", "FETCH_HEAD", cwd=repo)
            shutil.rmtree(os.path.join(repo, ".git"))
            got = fingerprint(repo)
            if got != r["sha256"]:
                raise Fault(f"version {r['version']}: the content of the commit has the sha256 {got}")
        finally:
            shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------

def cards_in(root):
    folder = os.path.join(root, FOLDER)
    if not os.path.isdir(folder):
        return {}
    return {os.path.join(FOLDER, n): os.path.join(folder, n) for n in sorted(os.listdir(folder))}


def main(argv):
    if argv[:1] == ["--format"]:
        bad = 0
        for p in argv[1:]:
            try:
                load(p)
                print(f"{p}: accepted")
            except Fault as e:
                bad += 1
                print(f"{p}: refused: {e}")
        return 1 if bad else 0
    fetch = "--fetch" in argv
    args = [a for a in argv if a != "--fetch"]
    if len(args) != 4 or args[0] != "--base" or args[2] != "--head":
        print(__doc__)
        return 2
    old_cards, new_cards = cards_in(args[1]), cards_in(args[3])
    bad = 0
    for rel in sorted(set(old_cards) - set(new_cards)):
        bad += 1
        print(f"{rel}: refused: a published card is never removed")
    for rel, path in new_cards.items():
        try:
            card = load(path)
            old = load(old_cards[rel]) if rel in old_cards else None
            check_policy(rel, card, old)
            if fetch:
                known = {r["key"] for r in (old["releases"] if old else [])}
                check_fetch(card, [r for r in card["releases"] if r["key"] not in known])
            print(f"{rel}: accepted")
        except (Fault, OSError, subprocess.TimeoutExpired) as e:
            bad += 1
            print(f"{rel}: refused: {e}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
