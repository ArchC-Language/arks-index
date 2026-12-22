# arks-index — the public index of Arch-C arks

An **ark** is an Arch-C package: a git repository whose root holds a reference
file `ref.am` (the bundles it exports) and, if it depends on other arks, an
`arks.manager`. This repository is the index that `archc install`,
`archc update` and `archc add` read when an `arks.manager` writes
`ark "name";` with no origin (language spec, §9.8.5).

## Layout

```
arks/
  json-std.ark
  http-lite.ark
tools/check_cards.py              the card checker
.github/workflows/check.yml       runs it on every pull request
LICENSE        (CC0)
```

One file per ark: `arks/<name>.ark`. archc reads it over HTTPS at
`https://raw.githubusercontent.com/ArchC-Language/arks-index/main/arks/<name>.ark`,
only during `install` / `update` / `add`, and keeps a local cache for
`--offline`. A compilation never reads the index.

## A card

```
name "json-std";
git "https://github.com/someone/json-std.git";
version 1.2.0 commit "<40 hex>" sha256 "<64 hex>";
version 1.1.0 commit "<40 hex>" sha256 "<64 hex>" retired "the parser loses escapes";
```

- `name`: 1 to 64 characters, lowercase letters, digits and `-`, neither
  first nor last; it is the file name without `.ark`. `_` is refused.
- `git`: the `https://` address of the repository. It never changes once
  published.
- `version MAJOR.MINOR.PATCH`: one line per published version, with its
  `commit` (40 or 64 lowercase hex digits) and its `sha256`. A pre-release
  (`2.0.0-beta.1`) is published the same way; archc only picks it when an
  `arks.manager` asks for it with `==`.
- `retired "reason"`: the version is never chosen again by a resolution. A lock
  that already holds it keeps working, with a warning.
- `//` and `/* … */` comments are allowed.

### The `sha256`

It is the fingerprint of the content of the commit, as archc computes it
(`archc install` refuses a content whose fingerprint differs): the SHA-256 of
its file list, the sequence, sorted by relative path (bytes), of

- `"f " path NUL size NUL sha256-of-content NUL` for a regular file (the
  SHA-256 in lowercase hexadecimal);
- `"l " path NUL target NUL` for a symbolic link;

`.git` excluded; empty folders, modes and dates ignored. It is the same on
macOS and Linux. `check_cards.py --fetch` computes it for you.

## Rules for a pull request

The action (`.github/workflows/check.yml`) runs `check_cards.py` on every pull
request, with no secret. A pull request is accepted when:

1. every card is well formed (the same reading as archc);
2. its file name is its `name`, and its `git` is an `https://` address;
3. a published card is never removed, its `git` never changes, a published
   version is never removed nor changed (`commit`, `sha256`); the only edit
   allowed on a published version is adding `retired "…"`, which is never
   taken back;
4. each NEW version's commit is fetched and its content has the stated
   `sha256`.

An ark of the index depends only on arks of the index: its `arks.manager`
writes no `from git`, `from source` or local `from "…"` origin.

## Security

Installing an ark never runs anything it contains: no script, no git hook, no
submodule. A remote ark is fetched over HTTPS only; an address or a name that
starts with `-` is refused before any use. The fingerprint is checked before
the content is used.
