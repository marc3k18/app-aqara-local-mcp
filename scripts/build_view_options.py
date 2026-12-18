#!/usr/bin/env python3
"""Turn the Aqara app device pages into ``overrides.json`` entries.

``aqara_device_page`` shows the page layout of one device (see ``aqara_local_mcp/views.py``).
This script keeps, for each model, the resource ids of those layouts that the MCP does not
know yet and writes one catalogue entry for each.

Input (``--dump``): ``{model: {"control": layout or null, "detail": layout or null}}``.
``--known``: ``{model: [resource ids the MCP already shows]}``.
Output: ``{model: {rid: entry}}`` ready to merge under ``models`` in overrides.json.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))
from aqara_local_mcp.views import build  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dump", required=True)
    parser.add_argument("--known", required=True)
    parser.add_argument("--out", default="-")
    args = parser.parse_args()
    with open(args.dump, encoding="utf-8") as fh:
        dump = json.load(fh)
    with open(args.known, encoding="utf-8") as fh:
        known = json.load(fh)
    text = json.dumps(build(dump, known), indent=1, ensure_ascii=False, sort_keys=True)
    if args.out == "-":
        print(text)
    else:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
