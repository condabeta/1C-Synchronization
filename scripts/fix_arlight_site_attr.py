#!/usr/bin/env python
"""Decode Arlight product characteristics on the live site (oc_product_description.attr).

The site renders «Технические характеристики» from oc_product_description.attr — an
HTML string of `Название: значение ; …` pairs. Arlight's import writes the raw code
for enumerated/colour parameters (`Цвет покрытия: #ffffff`, `Тип управления: 17`) and
leaves empty ranges (`Ток нагрузки: .. A`). This tool rewrites each attr with the
proper labels from Arlight's parameters.xml and drops empty ranges.

Run it AFTER each Arlight characteristics import re-introduces codes.

Workflow (the site DB is server-only, so this works off an export):

  1. On the server, export the current attr:
       mysql --defaults-extra-file=~/.mycnf_tmp svetoyar_pro -N -e "
         SELECT pd.product_id, pd.language_id,
                COALESCE(NULLIF(p.sku,''),p.model) AS sku,
                REPLACE(REPLACE(REPLACE(pd.attr,'\\t',' '),'\\r',' '),'\\n',' ')
         FROM oc_product_description pd JOIN oc_product p ON p.product_id=pd.product_id
         WHERE pd.attr IS NOT NULL AND pd.attr<>''" > product_attr.tsv
     Download product_attr.tsv.

  2. Generate the fix:
       python scripts/fix_arlight_site_attr.py \
         --params "parameters.xml" --attr-tsv product_attr.tsv --out arlight_attr_fix.sql

  3. Upload arlight_attr_fix.sql to the server (verify the byte size matches!) and apply:
       mysql --defaults-extra-file=~/.mycnf_tmp svetoyar_pro < arlight_attr_fix.sql

The SQL creates a backup table (oc_product_description_bak_attr_<date>) and ends with a
one-line rollback. Only rows that actually change are emitted. Single quotes are doubled
('') so it is safe under both default and NO_BACKSLASH_ESCAPES/ANSI SQL modes.
"""
from __future__ import annotations

import argparse
import re
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

EMPTY_RANGE = re.compile(r"^\.\.\s*[^\d]*$")  # '.. A', '.. °C', '..' -> drop the row


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def load_param_map(params_path: Path) -> dict[str, dict[str, str]]:
    """(parameter name, lowercased) -> {option code -> label} from parameters.xml."""
    pmap: dict[str, dict[str, str]] = {}
    for _, el in ET.iterparse(str(params_path), events=("end",)):
        if _local(el.tag) != "parameter":
            continue
        name = None
        opts: dict[str, str] = {}
        for child in el:
            if _local(child.tag) == "name":
                name = (child.text or "").strip()
            elif _local(child.tag) == "select":
                for opt in child:
                    if _local(opt.tag) == "option":
                        code = (opt.attrib.get("value") or "").strip()
                        label = (opt.text or "").strip()
                        if code != "":
                            opts[code] = label
        if name:
            pmap.setdefault(name.lower(), {}).update(opts)
        el.clear()
    return pmap


def fix_attr(attr: str, pmap: dict[str, dict[str, str]]) -> tuple[str, bool]:
    body = re.sub(r"(&lt;br&gt;|<br\s*/?>)", "", attr)
    out: list[str] = []
    changed = False
    for part in body.split(";"):
        part = part.strip()
        if not part:
            continue
        if ":" not in part:
            out.append(part)
            continue
        name, val = part.split(":", 1)
        name, val = name.strip(), val.strip()
        if "(прайс)" in name:  # already a label, straight from the price sheet
            out.append(f"{name}: {val}")
            continue
        if EMPTY_RANGE.match(val):  # both bounds empty -> hide the row
            changed = True
            continue
        label = pmap.get(name.lower(), {}).get(val)
        if label is not None and label != val:
            val = label
            changed = True
        out.append(f"{name}: {val}")
    return " ; ".join(out), changed


def sql_escape(value: str) -> str:
    # Double the single quote: valid in default AND NO_BACKSLASH_ESCAPES/ANSI modes.
    return value.replace("'", "''")


def main() -> int:
    ap = argparse.ArgumentParser(description="Decode Arlight site characteristics (attr).")
    ap.add_argument("--params", required=True, type=Path, help="Arlight parameters.xml")
    ap.add_argument("--attr-tsv", required=True, type=Path,
                    help="export: product_id<TAB>language_id<TAB>sku<TAB>attr")
    ap.add_argument("--out", required=True, type=Path, help="SQL file to write")
    args = ap.parse_args()

    pmap = load_param_map(args.params)
    print(f"parameters with options: {len(pmap):,}")

    changes: list[tuple[str, str, str]] = []  # (product_id, language_id, new_attr)
    pids: set[str] = set()
    scanned = 0
    with args.attr_tsv.open(encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line:
                continue
            cols = line.split("\t", 3)
            if len(cols) < 4:
                continue
            pid, lang, _sku, attr = cols
            scanned += 1
            new, changed = fix_attr(attr, pmap)
            if changed and new != attr:
                changes.append((pid, lang, new))
                pids.add(pid)

    print(f"scanned: {scanned:,} | changed: {len(changes):,} rows / {len(pids):,} products")
    if not changes:
        print("nothing to change — no fix written.")
        return 0

    bak = f"oc_product_description_bak_attr_{date.today():%Y%m%d}"
    idlist = ",".join(sorted(pids, key=int))
    with args.out.open("w", encoding="utf-8", newline="\n") as o:
        o.write("-- Arlight «Технические характеристики»: decode codes->labels, drop empty ranges.\n")
        o.write(f"-- {len(changes)} rows / {len(pids)} products. Reversible.\n\n")
        o.write("SET NAMES utf8mb4;\n\n")
        o.write(f"DROP TABLE IF EXISTS {bak};\n")
        o.write(f"CREATE TABLE {bak} AS\n")
        o.write(f"  SELECT product_id, language_id, attr FROM oc_product_description WHERE product_id IN ({idlist});\n\n")
        for pid, lang, new in changes:
            o.write(f"UPDATE oc_product_description SET attr='{sql_escape(new)}' "
                    f"WHERE product_id={int(pid)} AND language_id={int(lang)};\n")
        o.write(f"\n-- rollback: UPDATE oc_product_description d JOIN {bak} b\n")
        o.write("--   ON b.product_id=d.product_id AND b.language_id=d.language_id SET d.attr=b.attr;\n")

    print(f"wrote: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
