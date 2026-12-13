"""Build catalogue.json from the Aqara LANLink model packages (absent42, MIT).

Usage: build_catalogue.py <models dir> <output json> <source commit>

Each model package holds a generated ``data.json`` and a hand-maintained
``overrides.py``. The shipped overrides are applied on top of data.json, as the
integration does at runtime: an entry set to ``None`` drops a trait or setting,
a ``TraitSpec(...)`` / ``SettingSpec(...)`` call replaces or adds one.
overrides.py is read with ``ast`` and never imported or executed.
``CAPABILITIES`` (PTZ) is ignored: this server has no camera streaming or PTZ.
The ``composites`` block of data.json (settings that pack several fields in one
value: schedules, time windows, detection regions) is kept: each one becomes a
setting with ``"composite": "<codec>"`` (see ``aqara_local_mcp/composites.py``).
"""
import ast
import collections
import json
import pathlib
import sys

KEEP = ("name", "trait_code", "function_code", "data_type", "unit", "min_value", "max_value", "step",
        "enum_values", "writable", "readable", "on_value", "off_value", "resource_code", "press_value")


def _clean(spec: dict) -> dict:
    e = {k: spec[k] for k in KEEP if k in spec and spec[k] not in (None, "", {})}
    if spec.get("platform") == "button":
        e["platform"] = "button"
    return e


def _literal(node: ast.AST):
    try:
        return ast.literal_eval(node)
    except ValueError:
        return None


def read_overrides(path: pathlib.Path) -> dict[str, dict[str, dict | None]]:
    """Return {"traits": {path: spec|None}, "settings": {rid: spec|None}} from overrides.py."""
    out: dict[str, dict] = {"traits": {}, "settings": {}}
    if not path.exists():
        return out
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name, value = node.target.id, node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name, value = node.targets[0].id, node.value
        else:
            continue
        kind = {"OVERRIDES": "traits", "SETTINGS_OVERRIDES": "settings"}.get(name)
        if kind is None or not isinstance(value, ast.Dict):
            continue
        for k, v in zip(value.keys, value.values):
            key = _literal(k)
            if not isinstance(key, str):
                continue
            if isinstance(v, ast.Constant) and v.value is None:
                out[kind][key] = None
            elif isinstance(v, ast.Call):
                spec = {kw.arg: _literal(kw.value) for kw in v.keywords if kw.arg}
                out[kind][key] = spec
    return out


def main() -> None:
    src = pathlib.Path(sys.argv[1]); out = pathlib.Path(sys.argv[2]); commit = sys.argv[3]
    models = {}
    by_res = collections.defaultdict(collections.Counter)
    applied = collections.Counter()
    for f in sorted(src.glob("*/data.json")):
        d = json.loads(f.read_text())
        tr = {}
        for path, t in (d.get("traits") or {}).items():
            e = _clean(t); e["kind"] = "trait"; tr[path] = e
            parts = path.split(".")
            if len(parts) == 3 and t.get("trait_code"):
                by_res[parts[1] + "." + parts[2]][(t["trait_code"], t.get("name", ""))] += 1
        for rid, s in (d.get("settings") or {}).items():
            e = _clean(s); e["kind"] = "setting"; e["writable"] = True; tr[rid] = e
        ov = read_overrides(f.parent / "overrides.py")
        for kind, entries in (("trait", ov["traits"]), ("setting", ov["settings"])):
            for key, spec in entries.items():
                applied[f"{kind} {'drop' if spec is None else 'set'}"] += 1
                if spec is None:
                    tr.pop(key, None)
                    continue
                e = {**{k: v for k, v in tr.get(key, {}).items()}, **_clean(spec)}
                e["kind"] = kind
                if kind == "setting":
                    e["writable"] = True
                tr[key] = e
        for rid, comp in (d.get("composites") or {}).items():
            e = dict(tr.get(rid) or {})
            e.setdefault("name", comp.get("name") or rid)
            e.update({"kind": "setting", "writable": True, "composite": comp["codec"]})
            tr[rid] = e
            applied["composite"] += 1
        entry = {"display_name": d.get("display_name", ""), "device_types": d.get("device_types", []), "traits": tr}
        for m in d.get("models") or [d.get("model")]:
            if m:
                models[m] = entry
    generic = {r: {"trait_code": c.most_common(1)[0][0][0], "name": c.most_common(1)[0][0][1]} for r, c in by_res.items()}
    out.write_text(json.dumps({
        "_source": ("Generated from custom_components/aqara_lanlink/device/models/*/data.json and overrides.py, "
                    f"Aqara LANLink by Dan Gibson (absent42), MIT license, commit {commit}"),
        "models": models, "generic_by_group_resource": generic}, ensure_ascii=False, separators=(",", ":")))
    print(len(models), "models,", len(generic), "generic resources, overrides applied:", dict(applied))


if __name__ == "__main__":
    main()
