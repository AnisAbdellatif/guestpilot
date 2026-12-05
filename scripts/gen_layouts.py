#!/usr/bin/env python3
"""Generates src/guestpilot/layouts.json: per keyboard layout, the QEMU key combos that type each
character. Adapted from cometdesk's scripts/gen-layouts.py.

Source: Unicode CLDR release-43 Windows keyboard data (Unicode License v3, see
src/guestpilot/CLDR-LICENSE). xkb's standard layouts match these for the keys we type, so they
also serve Linux guests. Dead-key characters get a following Space; characters that only exist
as dead-key compositions (e.g. â = ^ then a) get both strokes.

Usage: python3 scripts/gen_layouts.py   (caches downloads in .cldr-cache/)
"""

import json
import os
import re
import urllib.request
import xml.etree.ElementTree as ET

TAG = "release-43"
BASE = f"https://raw.githubusercontent.com/unicode-org/cldr/{TAG}"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
CACHE = os.path.join(ROOT, ".cldr-cache")
OUT = os.path.join(ROOT, "src", "guestpilot")

# Our layout name -> CLDR locale of the standard Windows layout.
LAYOUTS = {
    "en-us": "en", "en-gb": "en-GB", "de": "de", "de-ch": "de-CH", "fr": "fr",
    "fr-be": "fr-BE", "fr-ch": "fr-CH", "fr-ca": "fr-CA", "es": "es", "it": "it",
    "pt": "pt-PT", "pt-br": "pt", "nl": "nl", "da": "da", "no": "nb", "sv": "sv",
    "fi": "fi", "pl": "pl", "cz": "cs", "hu": "hu", "tr": "tr", "ru": "ru", "is": "is",
    "et": "et", "sl": "sl", "lt": "lt", "lv": "lv",
}

# ISO key position -> QEMU qcode
QCODES = {"E00": "grave_accent", "E11": "minus", "E12": "equal", "D11": "bracket_left",
          "D12": "bracket_right", "D13": "backslash", "C10": "semicolon", "C11": "apostrophe",
          "C12": "backslash", "B00": "less", "B08": "comma", "B09": "dot", "B10": "slash",
          "A03": "spc"}
for i, d in enumerate("1234567890"):
    QCODES[f"E{i + 1:02d}"] = d
for row, letters in (("D", "qwertyuiop"), ("C", "asdfghjkl"), ("B", "zxcvbnm")):
    for i, l in enumerate(letters):
        QCODES[f"{row}{i + 1:02d}"] = l

SHIFT, ALTGR = 1, 2


def fetch(path: str) -> str:
    local = os.path.join(CACHE, path.replace("/", "_"))
    if not os.path.exists(local):
        os.makedirs(CACHE, exist_ok=True)
        with urllib.request.urlopen(f"{BASE}/{path}") as r, open(local, "wb") as f:
            f.write(r.read())
    with open(local, encoding="utf-8") as f:
        return f.read()


def unescape(s: str) -> str:
    return re.sub(r"\\u\{([0-9A-Fa-f]+)\}", lambda m: chr(int(m.group(1), 16)), s)


def level(modifiers: str) -> int | None:
    """Modifier bits of a keyMap's simplest pressable alternative; None to skip it.
    AltGr is `altR` or `ctrl+alt` on Windows."""
    best = None
    for alt in (modifiers or "").split(" "):
        mods, rest = 0, set()
        for m in alt.split("+"):
            if not m or m.endswith("?"):
                continue
            if m in ("shift", "shiftL", "shiftR"):
                mods |= SHIFT
            elif m == "altR":
                rest.add("altgr")
            else:
                rest.add(m)
        if rest in ({"altgr"}, {"ctrl", "alt"}):
            mods |= ALTGR
            rest = set()
        if not rest and (best is None or bin(mods).count("1") < bin(best).count("1")):
            best = mods
    return best


def combo(code: str, mods: int) -> str:
    return "-".join([*(["shift"] if mods & SHIFT else []), *(["alt_r"] if mods & ALTGR else []), code])


def parse(xml: str) -> dict[str, list[str]]:
    root = ET.fromstring(re.sub(r"<!DOCTYPE[^>]*>", "", xml))
    direct: dict[str, tuple[str, int]] = {}
    for km in root.iter("keyMap"):
        mods = level(km.get("modifiers", ""))
        if mods is None:
            continue
        for m in km.iter("map"):
            code, to = QCODES.get(m.get("iso")), unescape(m.get("to", ""))
            if code is None or len(to) != 1:
                continue
            best = direct.get(to)
            if best is None or bin(mods).count("1") < bin(best[1]).count("1"):
                direct[to] = (code, mods)
    dead, composed = set(), {}
    for tr in root.iter("transform"):
        frm, to = unescape(tr.get("from", "")), unescape(tr.get("to", ""))
        if len(frm) == 2 and len(to) == 1:
            dead.add(frm[0])
            composed.setdefault(to, frm)
    table = {ch: [combo(*s), "spc"] if ch in dead else [combo(*s)] for ch, s in direct.items()}
    for ch, (d, base) in composed.items():
        if ch not in table and d in direct and base in direct:
            table[ch] = [combo(*direct[d]), combo(*direct[base])]
    return dict(sorted(table.items()))


def main() -> None:
    out = {name: parse(fetch(f"keyboards/windows/{loc}-t-k0-windows.xml")) for name, loc in LAYOUTS.items()}
    with open(os.path.join(OUT, "layouts.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    with open(os.path.join(OUT, "CLDR-LICENSE"), "w", encoding="utf-8") as f:
        f.write(fetch("unicode-license.txt"))
    print(f"{len(out)} layouts -> {OUT}/layouts.json")


if __name__ == "__main__":
    main()
