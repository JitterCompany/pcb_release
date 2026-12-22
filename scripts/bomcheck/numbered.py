"""Symbols whose pin names only number the pins, confirmed by a person.

A numbers-only datasheet table checks the numbering of a part. When its symbol
also names the pins, bomcheck asks what checks the names. For a generic symbol
(a connector whose pins are called Pin_1, P1, A1 ...) the answer is that the
names are numbering too: a person says so once per symbol, in
attestations/numbered_symbols.toml, and the question goes away.

    [[symbol]]
    name = "Connector_Generic:Conn_02x05_Odd_Even"
    by   = "A. Person"
    on   = "2026-12-22"

A symbol is the same on every board, so the file belongs in the component
library, like footprints.toml. A board reads its own file first, then the
libraries'.
"""
import os

import atomic
import tomlite

FILE = "numbered_symbols.toml"
HEADER = ("# Symbols whose pin names only number the pins, confirmed by a person.\n"
          "# Format: scripts/bomcheck/numbered.py.\n")


def path_of(att):
    return os.path.join(att, FILE)


def load(att):
    """{symbol} a person confirmed. Entries without `by` do not count."""
    path = path_of(att)
    if not os.path.isfile(path):
        return set()
    return {str(d.get("name", "")).strip()
            for d in tomlite.load(path).get("symbol") or [] if d.get("by")}


def load_all(att, project):
    """The board's confirmations and the component libraries'."""
    import library as LIB
    out = set(load(att))
    for root in LIB.read_roots(project) if project else []:
        out |= load(os.path.join(root, "attestations"))
    return out


def add(att, name, by, on):
    path = path_of(att)
    text = open(path, encoding="utf-8").read() if os.path.isfile(path) else HEADER
    q = tomlite.quote
    entry = ["", "[[symbol]]", f"name = {q(name)}", f"by   = {q(by)}", f"on   = {q(on)}"]
    atomic.write_text(path, text.rstrip("\n") + "\n" + "\n".join(entry) + "\n")
