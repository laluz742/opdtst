#!/usr/bin/env python3
"""
Lokale Modell-Diagnose fuer grosse Wohnungsbau-Projekte (IFC + DXF/DWG).

Liest ausschliesslich Struktur, Metadaten, Psets, Wand-/Oeffnungstypen,
Sanitaer-/Kuechenobjekte sowie DWG/DXF-Moeblierungsbloecke & Raumstempel aus
(keine schwere 3D-Tessellierung -> schnell auch bei 500-MB-IFCs).

Ergebnis: Kompakte `project_diagnostics.json` (< 50 KB), die sicher geteilt
werden kann, um das Regel- und Block-Mapping exakt auf das Projekt anzupassen.
"""

from __future__ import annotations

import argparse
import collections
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def safe_str(val: Any) -> str:
    return "" if val is None else str(val).strip()


def get_psets_fast(elem: Any, ifcopenshell_element_util: Any) -> Dict[str, Dict[str, Any]]:
    try:
        return ifcopenshell_element_util.get_psets(elem, psets_only=True) or {}
    except Exception:
        return {}


def get_placement_xyz(elem: Any, ifcopenshell_placement_util: Any, unit_scale: float) -> Optional[Tuple[float, float, float]]:
    try:
        if not getattr(elem, "ObjectPlacement", None):
            return None
        m = ifcopenshell_placement_util.get_local_placement(elem.ObjectPlacement)
        return (
            round(float(m[0][3]) * unit_scale, 3),
            round(float(m[1][3]) * unit_scale, 3),
            round(float(m[2][3]) * unit_scale, 3),
        )
    except Exception:
        return None


def inspect_ifc(ifc_path: Path, max_samples: int = 8) -> Dict[str, Any]:
    import ifcopenshell
    import ifcopenshell.util.element as ifc_elem
    import ifcopenshell.util.placement as ifc_place
    import ifcopenshell.util.unit as ifc_unit

    t0 = time.time()
    print(f"[IFC] Oeffne {ifc_path} ({ifc_path.stat().st_size / (1024*1024):.1f} MB) ...")
    model = ifcopenshell.open(str(ifc_path))
    unit_scale = float(ifc_unit.calculate_unit_scale(model))  # converts file length unit -> meters

    projects = model.by_type("IfcProject")
    sites = model.by_type("IfcSite")
    buildings = model.by_type("IfcBuilding")
    storeys = model.by_type("IfcBuildingStorey")

    # Spatial hierarchy
    storey_list = []
    for st in storeys:
        # Count contained elements quickly
        contained_count = 0
        for rel in getattr(st, "ContainsElements", []) or []:
            contained_count += len(rel.RelatedElements or [])
        parent_bldg = None
        for rel in getattr(st, "Decomposes", []) or []:
            if rel.RelatingObject and rel.RelatingObject.is_a("IfcBuilding"):
                parent_bldg = safe_str(rel.RelatingObject.Name) or rel.RelatingObject.GlobalId
        elev_m = None
        if st.Elevation is not None:
            elev_m = round(float(st.Elevation) * unit_scale, 3)
        storey_list.append({
            "global_id": st.GlobalId,
            "building": parent_bldg,
            "name": safe_str(st.Name),
            "long_name": safe_str(getattr(st, "LongName", "")),
            "elevation_m": elev_m,
            "contained_elements": contained_count,
        })
    storey_list.sort(key=lambda s: (s["building"] or "", s["elevation_m"] if s["elevation_m"] is not None else 0.0))

    # Spaces check
    spaces = model.by_type("IfcSpace")
    space_samples = []
    for sp in spaces[:max_samples]:
        space_samples.append({
            "global_id": sp.GlobalId,
            "name": safe_str(sp.Name),
            "long_name": safe_str(getattr(sp, "LongName", "")),
            "object_type": safe_str(getattr(sp, "ObjectType", "")),
            "psets": list(get_psets_fast(sp, ifc_elem).keys())[:6],
        })

    # Walls analysis (types, IsExternal, LoadBearing, AcousticRating, FireRating)
    walls = model.by_type("IfcWall")
    wall_type_counts = collections.Counter()
    wall_flags = {
        "has_is_external": 0,
        "has_load_bearing": 0,
        "has_acoustic_rating": 0,
        "has_fire_rating": 0,
    }
    bbox = {"min_x": math.inf, "max_x": -math.inf, "min_y": math.inf, "max_y": -math.inf, "min_z": math.inf, "max_z": -math.inf}

    wall_sample_limit = min(len(walls), 2500)  # fast even on 500MB models
    for idx, w in enumerate(walls):
        wtype = ifc_elem.get_type(w)
        type_label = safe_str(wtype.Name) if wtype else (safe_str(getattr(w, "ObjectType", "")) or safe_str(w.Name) or "Unbenannt")
        wall_type_counts[type_label] += 1

        if idx < wall_sample_limit:
            psets = get_psets_fast(w, ifc_elem)
            wc = psets.get("Pset_WallCommon", {})
            if "IsExternal" in wc:
                wall_flags["has_is_external"] += 1
            if "LoadBearing" in wc:
                wall_flags["has_load_bearing"] += 1
            if "AcousticRating" in wc and wc["AcousticRating"] not in (None, ""):
                wall_flags["has_acoustic_rating"] += 1
            if "FireRating" in wc and wc["FireRating"] not in (None, ""):
                wall_flags["has_fire_rating"] += 1

            xyz = get_placement_xyz(w, ifc_place, unit_scale)
            if xyz:
                bbox["min_x"] = min(bbox["min_x"], xyz[0])
                bbox["max_x"] = max(bbox["max_x"], xyz[0])
                bbox["min_y"] = min(bbox["min_y"], xyz[1])
                bbox["max_y"] = max(bbox["max_y"], xyz[1])
                bbox["min_z"] = min(bbox["min_z"], xyz[2])
                bbox["max_z"] = max(bbox["max_z"], xyz[2])

    # Doors & Windows
    doors = model.by_type("IfcDoor")
    door_ops = collections.Counter()
    door_types = collections.Counter()
    for d in doors[:1500]:
        dt = ifc_elem.get_type(d)
        door_types[safe_str(dt.Name) if dt else (safe_str(d.Name) or "Unbenannt")] += 1
        op = safe_str(getattr(d, "OperationType", "")) or safe_str(getattr(dt, "OperationType", "") if dt else "")
        if op:
            door_ops[op] += 1

    windows = model.by_type("IfcWindow")
    win_types = collections.Counter()
    win_sill_keys = collections.Counter()
    for win in windows[:1500]:
        wt = ifc_elem.get_type(win)
        win_types[safe_str(wt.Name) if wt else (safe_str(win.Name) or "Unbenannt")] += 1
        psets = get_psets_fast(win, ifc_elem)
        for pset_name, props in psets.items():
            for k in props.keys():
                if re.search(r"sill|br[üu]stung|brh|height", k, re.I):
                    win_sill_keys[f"{pset_name}.{k}"] += 1

    # Sanitary, Furniture & Kitchen objects
    fixture_classes = [
        "IfcSanitaryTerminal",
        "IfcFurniture",
        "IfcFurnishingElement",
        "IfcFlowTerminal",
        "IfcElectricAppliance",
        "IfcBuildingElementProxy",
    ]
    fixture_summary = {}
    for cls in fixture_classes:
        try:
            elems = model.by_type(cls)
        except Exception:
            elems = []
        if not elems:
            continue
        type_counter = collections.Counter()
        for e in elems[:2000]:
            et = ifc_elem.get_type(e)
            lbl = safe_str(et.Name) if et else (safe_str(getattr(e, "ObjectType", "")) or safe_str(e.Name) or cls)
            type_counter[lbl] += 1
        fixture_summary[cls] = {
            "count": len(elems),
            "top_types": type_counter.most_common(15),
        }

    # Check IfcRelSpaceBoundary availability
    try:
        space_boundaries_count = len(model.by_type("IfcRelSpaceBoundary"))
    except Exception:
        space_boundaries_count = 0

    clean_bbox = None if math.isinf(bbox["min_x"]) else {k: round(v, 2) for k, v in bbox.items()}

    return {
        "file_name": ifc_path.name,
        "file_size_mb": round(ifc_path.stat().st_size / (1024 * 1024), 2),
        "schema": model.schema,
        "length_unit_to_meters": unit_scale,
        "parse_seconds": round(time.time() - t0, 2),
        "project_name": safe_str(projects[0].Name) if projects else "",
        "site_count": len(sites),
        "buildings": [{"global_id": b.GlobalId, "name": safe_str(b.Name)} for b in buildings],
        "storeys": storey_list,
        "spaces": {
            "count": len(spaces),
            "has_space_boundaries": space_boundaries_count,
            "samples": space_samples,
        },
        "walls": {
            "count": len(walls),
            "sampled": wall_sample_limit,
            "pset_wall_common_coverage": wall_flags,
            "top_types": wall_type_counts.most_common(30),
        },
        "doors": {
            "count": len(doors),
            "operation_types": door_ops.most_common(15),
            "top_types": door_types.most_common(15),
        },
        "windows": {
            "count": len(windows),
            "sill_height_properties": win_sill_keys.most_common(15),
            "top_types": win_types.most_common(15),
        },
        "sanitary_kitchen_furniture": fixture_summary,
        "approx_wall_origin_bbox_m": clean_bbox,
    }


def _walk_dxf_entities(
    entities: Any,
    doc: Any,
    parent_matrix: Any,
    layer_counts: collections.Counter,
    block_counts: collections.Counter,
    room_text_samples: List[Dict[str, Any]],
    bbox: Dict[str, float],
    depth: int = 0,
    max_depth: int = 6,
) -> None:
    from ezdxf.math import Matrix44, Vec3

    for ent in entities:
        dxftype = ent.dxftype()
        layer = safe_str(getattr(ent.dxf, "layer", ""))
        layer_counts[layer] += 1

        if dxftype == "INSERT":
            bname = safe_str(ent.dxf.name)
            block_counts[f"{bname} [Layer: {layer}]"] += 1
            try:
                local_m = ent.matrix44()
                world_m = local_m * parent_matrix
                pt = parent_matrix.transform(Vec3(ent.dxf.insert))
                if not (abs(pt.x) < 1e-6 and abs(pt.y) < 1e-6 and depth == 0):
                    bbox["min_x"] = min(bbox["min_x"], float(pt.x))
                    bbox["max_x"] = max(bbox["max_x"], float(pt.x))
                    bbox["min_y"] = min(bbox["min_y"], float(pt.y))
                    bbox["max_y"] = max(bbox["max_y"], float(pt.y))
            except Exception:
                world_m = parent_matrix

            # Recurse into container/floorplan blocks (avoid infinite loops)
            if depth < max_depth and bname in doc.blocks:
                blk = doc.blocks.get(bname)
                if blk is not None:
                    # Only recurse if block contains nested INSERTs or TEXT/MTEXT (container block)
                    sub_ents = list(blk)
                    has_nested = any(e.dxftype() in ("INSERT", "TEXT", "MTEXT") for e in sub_ents)
                    if has_nested:
                        _walk_dxf_entities(
                            sub_ents, doc, world_m,
                            layer_counts, block_counts, room_text_samples, bbox,
                            depth=depth + 1, max_depth=max_depth,
                        )
        elif dxftype in ("TEXT", "MTEXT"):
            try:
                raw = ent.plain_text() if dxftype == "MTEXT" else ent.dxf.text
                txt = re.sub(r"\s+", " ", safe_str(raw))
                pt = parent_matrix.transform(Vec3(ent.dxf.insert))
                bbox["min_x"] = min(bbox["min_x"], float(pt.x))
                bbox["max_x"] = max(bbox["max_x"], float(pt.x))
                bbox["min_y"] = min(bbox["min_y"], float(pt.y))
                bbox["max_y"] = max(bbox["max_y"], float(pt.y))
                if txt and len(room_text_samples) < 40:
                    if re.search(r"wohn|küch|kuech|schlaf|kind|bad|wc|flur|diele|abstell|hwr|balkon|loggia|we\s*\d|zimmer|m²|m2", txt, re.I):
                        room_text_samples.append({
                            "text": txt[:80],
                            "layer": layer,
                            "x": round(float(pt.x), 2),
                            "y": round(float(pt.y), 2),
                        })
            except Exception:
                pass


def inspect_dxf_dir(dxf_dir: Path, max_files: int = 12) -> Dict[str, Any]:
    import ezdxf
    from ezdxf.math import Matrix44

    # Case-insensitive deduplication (important on Windows!)
    seen_dxf = {}
    for p in dxf_dir.iterdir():
        if p.is_file() and p.suffix.lower() == ".dxf":
            seen_dxf[str(p.resolve()).lower()] = p
    dxf_files = sorted(seen_dxf.values(), key=lambda p: p.name.lower())

    seen_dwg = {}
    for p in dxf_dir.iterdir():
        if p.is_file() and p.suffix.lower() == ".dwg":
            seen_dwg[str(p.resolve()).lower()] = p
    dwg_files = sorted(seen_dwg.values(), key=lambda p: p.name.lower())

    result: Dict[str, Any] = {
        "directory": str(dxf_dir),
        "dxf_count": len(dxf_files),
        "dwg_count": len(dwg_files),
        "dwg_notice": (
            "Es wurden .dwg-Dateien ohne entsprechende .dxf-Dateien gefunden. "
            "Bitte fuer die automatische Auswertung mit ODA File Converter oder AutoCAD/BricsCAD nach DXF konvertieren."
            if dwg_files and not dxf_files else ""
        ),
        "files": [],
    }

    unit_map = {0: "unitless", 1: "in", 2: "ft", 4: "mm", 5: "cm", 6: "m"}
    unit_to_m = {4: 0.001, 5: 0.01, 6: 1.0}

    for fpath in dxf_files[:max_files]:
        print(f"[DXF] Analysiere {fpath.name} (inkl. verschachtelter Bloecke) ...")
        try:
            doc = ezdxf.readfile(str(fpath))
            msp = doc.modelspace()
        except Exception as exc:
            result["files"].append({"file_name": fpath.name, "error": str(exc)})
            continue

        insunits = doc.header.get("$INSUNITS", 0)
        scale_m = unit_to_m.get(insunits, 1.0)
        layer_counts: collections.Counter = collections.Counter()
        block_counts: collections.Counter = collections.Counter()
        room_text_samples: List[Dict[str, Any]] = []
        bbox = {"min_x": math.inf, "max_x": -math.inf, "min_y": math.inf, "max_y": -math.inf}

        _walk_dxf_entities(
            list(msp), doc, Matrix44(),
            layer_counts, block_counts, room_text_samples, bbox,
            depth=0, max_depth=6,
        )

        xrefs = []
        for blk in doc.blocks:
            if getattr(blk, "is_xref", False) or getattr(blk.dxf, "xref_path", ""):
                xrefs.append({
                    "block_name": safe_str(blk.name),
                    "xref_path": safe_str(getattr(blk.dxf, "xref_path", "")),
                })

        clean_bbox_raw = None if math.isinf(bbox["min_x"]) else {k: round(v, 2) for k, v in bbox.items()}
        clean_bbox_m = None if clean_bbox_raw is None else {k: round(v * scale_m, 2) for k, v in clean_bbox_raw.items()}
        result["files"].append({
            "file_name": fpath.name,
            "insunits_code": insunits,
            "insunits_name": unit_map.get(insunits, str(insunits)),
            "xrefs": xrefs,
            "top_layers": layer_counts.most_common(40),
            "top_blocks_furniture_symbols": block_counts.most_common(50),
            "sample_room_texts": room_text_samples,
            "bbox_raw_units": clean_bbox_raw,
            "bbox_meters": clean_bbox_m,
        })

    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Lokale IFC + DXF Modell-Diagnose (< 50 KB JSON)")
    parser.add_argument("--ifc", type=Path, default=None, help="Pfad zur Architektur-IFC (auch 500 MB+)")
    parser.add_argument("--dxf-dir", type=Path, default=None, help="Optional: Ordner mit DXF-Grundrissen")
    parser.add_argument("--out", type=Path, default=Path("project_diagnostics.json"), help="Ausgabepfad fuer Diagnose-JSON")
    args = parser.parse_args()

    if not args.ifc and not args.dxf_dir:
        print("Fehler: Mindestens --ifc oder --dxf-dir muss angegeben werden.", file=sys.stderr)
        sys.exit(1)

    report: Dict[str, Any] = {
        "tool": "wohnungsbau_tga_cli/inspect_project.py",
    }

    if args.ifc:
        if not args.ifc.exists():
            print(f"Fehler: IFC-Datei nicht gefunden: {args.ifc}", file=sys.stderr)
            sys.exit(1)
        report["ifc"] = inspect_ifc(args.ifc)

    if args.dxf_dir and args.dxf_dir.exists():
        report["dxf"] = inspect_dxf_dir(args.dxf_dir)
    elif args.dxf_dir:
        report["dxf"] = {"error": f"Ordner nicht gefunden: {args.dxf_dir}"}

    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    size_kb = args.out.stat().st_size / 1024
    print(f"\n[OK] Diagnose geschrieben: {args.out} ({size_kb:.1f} KB)")
    print("-> Diese kleine JSON-Datei kannst du direkt im Chat hochladen, um das Mapping exakt anzupassen.")


if __name__ == "__main__":
    main()
