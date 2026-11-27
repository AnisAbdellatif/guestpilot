"""Text to QEMU key combos for a given keyboard layout.

qcodes name physical key positions, so typing a character means pressing the key that
produces it on the guest's layout. Tables come from Unicode CLDR (scripts/gen_layouts.py).
"""

import json
from functools import cache
from importlib.resources import files

DEFAULT = "en-us"
_ALWAYS = {"\n": ["ret"], "\t": ["tab"]}

# Windows keyboard layout id (low word of the KLID) -> our layout name
_WIN = {
    0x0409: "en-us", 0x0809: "en-gb", 0x0407: "de", 0x0C07: "de", 0x0807: "de-ch", 0x040C: "fr",
    0x080C: "fr-be", 0x100C: "fr-ch", 0x0C0C: "fr-ca", 0x040A: "es", 0x0C0A: "es", 0x0410: "it",
    0x0816: "pt", 0x0416: "pt-br", 0x0413: "nl", 0x0406: "da", 0x0414: "no", 0x0814: "no",
    0x041D: "sv", 0x040B: "fi", 0x0415: "pl", 0x0405: "cz", 0x040E: "hu", 0x041F: "tr",
    0x0419: "ru", 0x040F: "is", 0x0425: "et", 0x0424: "sl", 0x0427: "lt", 0x0426: "lv",
}
# xkb layout -> our layout name, where they differ
_XKB = {"us": "en-us", "gb": "en-gb", "at": "de", "be": "fr-be", "ca": "fr-ca", "br": "pt-br",
        "dk": "da", "se": "sv", "ee": "et", "si": "sl"}


@cache
def layouts() -> dict[str, dict[str, list[str]]]:
    return json.loads(files(__package__).joinpath("layouts.json").read_text(encoding="utf-8"))


def from_klid(klid: str) -> str | None:
    """Layout name for a Windows KLID such as '0000040c'; None for variants (Dvorak, ...) we lack."""
    try:
        n = int(klid, 16)
    except ValueError:
        return None
    return _WIN.get(n) if n >> 16 == 0 else None


def from_xkb(layout: str, variant: str = "") -> str | None:
    if layout == "ch":
        return "fr-ch" if variant == "fr" else "de-ch"
    name = _XKB.get(layout, layout)
    return name if name in layouts() and not variant.startswith("dvorak") else None


def combos_for(text: str, layout: str = DEFAULT) -> list[str]:
    """Key combos that type `text` on `layout`, e.g. 'Hi!' on en-us -> ['shift-h', 'i', 'shift-1']."""
    table = layouts().get(layout)
    if table is None:
        raise ValueError(f"unknown layout {layout!r}; known: {', '.join(layouts())}")
    out, missing = [], []
    for ch in text.replace("\r\n", "\n"):
        strokes = _ALWAYS.get(ch) or table.get(ch)
        if strokes is None:
            missing.append(ch)
        else:
            out += strokes
    if missing:
        raise ValueError(f"layout {layout} can't type {''.join(dict.fromkeys(missing))!r}; use vm_paste")
    return out
