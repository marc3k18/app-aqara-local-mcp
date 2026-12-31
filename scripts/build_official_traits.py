#!/usr/bin/env python3
"""Build data/official_traits.json from Aqara's public data model specification.

Source: aqara/aqara-developer-docs (GitHub), file
versioned_docs/version-Beta/aqara-developer/aqara-data-model-specification/aqara-data-model-tags.mdx

Each "#### <Code> Trait (<Label>) {#ref_<Code>}" section gives a trait ID, a short
description and a "Present Value" parameter (type, access). The table lets the server
name trait paths that the LANLink catalogue does not know (last number of a path =
trait ID in decimal), whatever the model.

Usage: build_official_traits.py <path to aqara-data-model-tags.mdx> [<commit>]
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "src" / "aqara_local_mcp" / "data" / "official_traits.json"

_SECTION = re.compile(r"^#### ([A-Za-z0-9]+) Trait(?: \(([^)]*)\))? \{#ref_\1\}\s*$", re.M)
_ROW = re.compile(r"<tr>(.*?)</tr>", re.S)
_CELL = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
_TAG = re.compile(r"<[^>]+>")
_UNIT = re.compile(r"Unit:\s*([^.;,)]+)")
_ENUM = re.compile(r"^#{3,5} ([A-Za-z0-9]+Enum(?:8|16)) Type \{#ref_\1\}\s*$", re.M)


def enums(text: str) -> dict[str, dict[str, str]]:
    """<Name>Enum8 type -> {decimal value: description}."""
    out: dict[str, dict[str, str]] = {}
    marks = list(_ENUM.finditer(text))
    for i, m in enumerate(marks):
        body = text[m.end(): marks[i + 1].start() if i + 1 < len(marks) else len(text)]
        body = re.split(r"^#{1,5} ", body, maxsplit=1, flags=re.M)[0]
        values = {}
        for row in _ROW.findall(body):
            cells = _cells(row)
            if len(cells) >= 2 and re.fullmatch(r"0x[0-9A-Fa-f]+", cells[0]):
                values[str(int(cells[0], 16))] = (cells[2] if len(cells) > 2 and cells[2] else cells[1])[:60]
        if values:
            out.setdefault(m.group(1), values)
    return out


def _cells(row: str) -> list[str]:
    return [_TAG.sub("", c).strip() for c in _CELL.findall(row)]


def _words(code: str) -> str:
    """ChipTemperature -> Chip temperature; LQI stays LQI; OSDTimeFormat -> OSD time format."""
    parts = re.findall(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+", code)
    if not parts:
        return code
    out = [parts[0]] + [p if p.isupper() and len(p) > 1 else p.lower() for p in parts[1:]]
    return " ".join(out)


def parse(text: str) -> dict[str, dict]:
    traits: dict[str, dict] = {}
    types = enums(text)
    marks = list(_SECTION.finditer(text))
    for i, m in enumerate(marks):
        body = text[m.end(): marks[i + 1].start() if i + 1 < len(marks) else len(text)]
        body = re.split(r"^#{1,4} ", body, maxsplit=1, flags=re.M)[0]
        code, label = m.group(1), (m.group(2) or "").strip()
        trait_id = None
        present = None
        for row in _ROW.findall(body):
            cells = _cells(row)
            if len(cells) == 2 and re.fullmatch(r"0x[0-9A-Fa-f]{4}", cells[0]) and cells[1] == code:
                trait_id = int(cells[0], 16)
            elif len(cells) >= 6 and cells[1] == "Present Value" and present is None:
                present = cells
        if trait_id is None or str(trait_id) in traits:
            continue
        desc = " ".join(_TAG.sub("", body.split("<table>", 1)[0]).split())
        entry = {"trait_code": code, "name": label or _words(code)}
        if desc:
            entry["description"] = desc[:240]
        if present:
            entry["data_type"] = present[2]
            entry["access"] = present[5]
            if present[2] in types:
                entry["enum_values"] = types[present[2]]
        if unit := _UNIT.search(desc):
            entry["unit"] = unit.group(1).strip()
        traits[str(trait_id)] = entry
    return traits


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    traits = parse(Path(sys.argv[1]).read_text(encoding="utf-8"))
    commit = sys.argv[2] if len(sys.argv) > 2 else "unknown"
    data = {
        "_source": "aqara/aqara-developer-docs, aqara-data-model-tags.mdx (Aqara data model "
                   f"specification), commit {commit}",
        "traits": dict(sorted(traits.items(), key=lambda kv: int(kv[0]))),
    }
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{len(traits)} traits -> {OUT}")


if __name__ == "__main__":
    main()
