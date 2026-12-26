#!/usr/bin/env python3
"""
Automatisierte Elektro-TGA-Platzierung fuer den Wohnungsbau (IFC + DXF -> IFC4 + Revit-JSON + CSV).

Liest:
- Architektur-IFC (Waende, Tueren, Fenster, Sanitaer/Kueche, optional IfcSpace)
- Optional: DXF-Grundrisse (Moeblierungsbloecke: Bett, Schrank, TV/Sofa, Esstisch, Schreibtisch + Raumstempel)
- Bausoll-JSON (aus Baubeschreibung / Raumbuch)
- Optional: Revit-Familien-Mapping-JSON (fuer spaetere direkte pyRevit/Dynamo-Uebergabe)

Erzeugt im Ausgabeordner:
1. tga_elektro_modell.ifc   (IFC4-Teilmodell auf identischen Koordinaten)
2. revit_placement.json     (BIM-neutrale Platzierungsdaten + Revit-Familien-Mapping)
3. mengenliste_bom.csv      (Excel-fertige Mengenermittlung)
4. konfliktbericht.json     (Human-in-the-Loop Pruef- & Konfliktliste)
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import ifcopenshell
import ifcopenshell.guid
import ifcopenshell.util.element as ifc_elem
import ifcopenshell.util.placement as ifc_place
import ifcopenshell.util.unit as ifc_unit
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import polygonize


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------
@dataclass
class WallSeg:
    guid: str
    name: str
    wall_type: str  # 'aussen' | 'trennwand' | 'innen'
    p1: Tuple[float, float]
    p2: Tuple[float, float]
    length: float
    thickness: float
    z_base: float = 0.0
    z_top: float = 2.60


@dataclass
class Opening:
    guid: str
    kind: str  # 'door' | 'window'
    x: float
    y: float
    width: float
    sill_height: float = 0.0
    z_base: float = 0.0
    ux: float = 1.0
    uy: float = 0.0
    operation_type: str = ""
    host_wall_guid: Optional[str] = None


@dataclass
class FixtureObj:
    source: str  # 'ifc' | 'dxf'
    kind: str    # 'bathtub'|'shower'|'vanity'|'wc'|'kitchen'|'bed'|'wardrobe'|'tv'|'sofa'|'dining_table'|'desk'
    name: str
    x: float
    y: float
    w: float
    h: float


@dataclass
class RoomZone:
    room_id: str
    raw_name: str
    room_type: str
    storey_name: str
    building_name: str
    elevation_m: float
    polygon: Polygon
    clear_height: float = 2.60
    storey_elevation_m: float = 0.0


@dataclass
class PlacedDevice:
    device_id: str
    type_code: str
    label: str
    category: str  # 'socket'|'switch'|'light'|'data'|'special'
    building: str
    storey: str
    room_name: str
    room_type: str
    host_wall_guid: Optional[str]
    wall_type: str
    x: float
    y: float
    z_okff: float
    z_world: float
    nx: float
    ny: float
    gangs: int
    circuit: str
    norm_rule: str
    warning: Optional[str] = None
    revit_family: Optional[str] = None
    revit_type: Optional[str] = None
    storey_elev: float = 0.0


# ---------------------------------------------------------------------------
# Helpers & Classification
# ---------------------------------------------------------------------------
def safe_str(val: Any) -> str:
    return "" if val is None else str(val).strip()


def normalize_room_type(raw: str) -> str:
    s = raw.lower()
    if re.search(r"wohn|essen|studio", s):
        return "wohnen"
    if re.search(r"küch|kuech|koch", s):
        return "kueche"
    if re.search(r"schlaf|eltern", s):
        return "schlafen"
    if re.search(r"kind|büro|buero|arbeit|gast|\bzimmer\b", s):
        return "kind"
    if re.search(r"gäste-?wc|gaeste-?wc|\bwc\b", s) and "bad" not in s:
        return "wc"
    if re.search(r"bad|dusch", s):
        return "bad"
    if re.search(r"flur|diele|eingang|korridor", s):
        return "flur"
    if re.search(r"abstell|hwr|hauswirtschaft|kammer", s):
        return "abstell"
    if re.search(r"balkon|loggia|terrasse", s):
        return "balkon"
    return "wohnen"


def classify_fixture_keyword(name: str) -> Optional[str]:
    s = name.lower()
    if re.search(r"waschmaschine|wama|washing", s):
        return "washing_machine"
    if re.search(r"wanne|badewanne|bathtub|tub", s):
        return "bathtub"
    if re.search(r"dusch|shower", s):
        return "shower"
    if re.search(r"waschtisch|waschbecken|lavabo|basin|vanity|sink", s):
        return "vanity"
    if re.search(r"küch|kuech|kitchen|herd|spüle|spuele|zeile|konzeptküche", s):
        return "kitchen"
    if re.search(r"bett|bed", s):
        return "bed"
    if re.search(r"schrank|kleiderschrank|garderobe|wardrobe|closet|regal", s):
        return "wardrobe"
    if re.search(r"\btv\b|fernseh|media|sideboard|lowboard", s):
        return "tv"
    if re.search(r"sofa|couch|sitzgruppe", s):
        return "sofa"
    if re.search(r"esstisch|dining|tisch", s):
        return "dining_table"
    if re.search(r"schreibtisch|desk|arbeitsplatz", s):
        return "desk"
    if re.search(r"\bwc\b|toilet|klosett", s):
        return "wc"
    return None


def is_ignored_non_room_wall(wall: Any) -> bool:
    """Filter out decorative/roof/insulation/cladding walls (e.g. Archicad Attika, Profilierung, MiWo)."""
    wtype = ifc_elem.get_type(wall)
    text = " ".join([
        safe_str(wall.Name),
        safe_str(getattr(wall, "ObjectType", "")),
        safe_str(wtype.Name) if wtype else "",
    ]).lower()
    return bool(re.search(
        r"attika|wandprofilierung|dämmung\s*miwo|daemmung\s*miwo|prio\s*niedrig\s*50|niedrige\s*priorit|lichtschacht",
        text,
    ))


def classify_wall_type(wall: Any, psets: Dict[str, Dict[str, Any]], thickness: float = 0.15) -> str:
    wc = psets.get("Pset_WallCommon", {})
    if wc.get("IsExternal") is True:
        return "aussen"

    wtype = ifc_elem.get_type(wall)
    text = " ".join([
        safe_str(wall.Name),
        safe_str(getattr(wall, "ObjectType", "")),
        safe_str(wtype.Name) if wtype else "",
        safe_str(wc.get("AcousticRating", "")),
        safe_str(wc.get("FireRating", "")),
    ]).lower()

    if re.search(r"außen|aussen|fassade|external|^wa_|wa_opd|wdvs", text):
        return "aussen"
    if re.search(r"wohnungstrenn|trennwand|wtw|trh|treppenhaus|schall|f90|rei90|brandwand|wi_03_ks|wi_05_stb|wu-beton|stahlbeton", text):
        return "trennwand"
    if wc.get("LoadBearing") is True and thickness >= 0.20:
        return "trennwand"
    return "innen"


def _unwrap_solid(item: Any, depth: int = 0) -> Any:
    if depth > 8 or item is None:
        return None
    if item.is_a("IfcExtrudedAreaSolid"):
        return item
    if item.is_a("IfcBooleanResult"):
        return _unwrap_solid(getattr(item, "FirstOperand", None), depth + 1)
    if item.is_a("IfcMappedItem"):
        src = getattr(item, "MappingSource", None)
        rep = getattr(src, "MappedRepresentation", None) if src else None
        for sub in (getattr(rep, "Items", None) or []):
            found = _unwrap_solid(sub, depth + 1)
            if found is not None:
                return found
    return None


def extract_wall_2d_segment(wall: Any, unit_scale: float) -> Optional[WallSeg]:
    """Extract 2D centerline (p1, p2) from wall ObjectPlacement + Axis/Body representation."""
    if not getattr(wall, "ObjectPlacement", None) or is_ignored_non_room_wall(wall):
        return None
    mat = ifc_place.get_local_placement(wall.ObjectPlacement)
    ox = float(mat[0][3]) * unit_scale
    oy = float(mat[1][3]) * unit_scale
    oz = float(mat[2][3]) * unit_scale
    ux, uy = float(mat[0][0]), float(mat[1][0])  # local X axis in world XY
    vx, vy = float(mat[0][1]), float(mat[1][1])  # local Y axis in world XY

    length = 0.0
    thickness = 0.15
    wall_height = 0.0
    z_offset_local = 0.0
    axis_pts: Optional[Tuple[Tuple[float, float], Tuple[float, float]]] = None

    rep = getattr(wall, "Representation", None)
    if rep and getattr(rep, "Representations", None):
        for r in rep.Representations:
            if r.RepresentationIdentifier == "Axis":
                for item in r.Items or []:
                    if item.is_a("IfcPolyline") and len(item.Points) >= 2:
                        p0 = item.Points[0].Coordinates
                        p1 = item.Points[-1].Coordinates
                        x1 = ox + (float(p0[0]) * ux + float(p0[1]) * vx) * unit_scale
                        y1 = oy + (float(p0[0]) * uy + float(p0[1]) * vy) * unit_scale
                        x2 = ox + (float(p1[0]) * ux + float(p1[1]) * vx) * unit_scale
                        y2 = oy + (float(p1[0]) * uy + float(p1[1]) * vy) * unit_scale
                        ln = math.hypot(x2 - x1, y2 - y1)
                        if ln > 0.1:
                            axis_pts = ((x1, y1), (x2, y2))
                            length = ln
            elif r.RepresentationIdentifier == "Body":
                for item in r.Items or []:
                    solid = _unwrap_solid(item)
                    if solid and solid.SweptArea:
                        if getattr(solid, "Depth", None):
                            wall_height = max(wall_height, float(solid.Depth) * unit_scale)
                        if getattr(solid, "Position", None) and getattr(solid.Position, "Location", None):
                            coords = solid.Position.Location.Coordinates
                            if len(coords) >= 3:
                                z_offset_local = float(coords[2]) * unit_scale
                        prof = solid.SweptArea
                        if prof.is_a("IfcRectangleProfileDef"):
                            length = max(length, float(prof.XDim) * unit_scale)
                            thickness = float(prof.YDim) * unit_scale
                        elif prof.is_a("IfcArbitraryClosedProfileDef"):
                            curve = prof.OuterCurve
                            if curve.is_a("IfcPolyline"):
                                xs = [float(p.Coordinates[0]) * unit_scale for p in curve.Points]
                                ys = [float(p.Coordinates[1]) * unit_scale for p in curve.Points]
                                if xs and ys:
                                    dx, dy = max(xs) - min(xs), max(ys) - min(ys)
                                    if max(dx, dy) > length:
                                        length = max(dx, dy)
                                    if min(dx, dy) > 0.02:
                                        thickness = min(dx, dy)
                                    if axis_pts is None and max(dx, dy) > 0.15:
                                        if dx >= dy:
                                            ym = 0.5 * (min(ys) + max(ys))
                                            p1_l, p2_l = (min(xs), ym), (max(xs), ym)
                                        else:
                                            xm = 0.5 * (min(xs) + max(xs))
                                            p1_l, p2_l = (xm, min(ys)), (xm, max(ys))
                                        axis_pts = (
                                            (ox + p1_l[0] * ux + p1_l[1] * vx, oy + p1_l[0] * uy + p1_l[1] * vy),
                                            (ox + p2_l[0] * ux + p2_l[1] * vx, oy + p2_l[0] * uy + p2_l[1] * vy),
                                        )

    if length < 0.15 or wall_height < 0.5:
        qtos = ifc_elem.get_psets(wall, qtos_only=True) or {}
        for q in qtos.values():
            if length < 0.15 and "Length" in q and q["Length"]:
                length = float(q["Length"]) * unit_scale
            if "Width" in q and q["Width"]:
                thickness = float(q["Width"]) * unit_scale
            if wall_height < 0.5 and "Height" in q and q["Height"]:
                wall_height = float(q["Height"]) * unit_scale

    if length < 0.15:
        return None

    z_base = round(oz + z_offset_local, 3)
    z_top = round(z_base + (wall_height if wall_height >= 1.5 else 2.60), 3)

    psets = ifc_elem.get_psets(wall, psets_only=True) or {}
    p1_w, p2_w = axis_pts if axis_pts else ((ox, oy), (ox + ux * length, oy + uy * length))
    return WallSeg(
        guid=wall.GlobalId,
        name=safe_str(wall.Name),
        wall_type=classify_wall_type(wall, psets, thickness),
        p1=p1_w,
        p2=p2_w,
        length=math.hypot(p2_w[0] - p1_w[0], p2_w[1] - p1_w[1]),
        thickness=thickness,
        z_base=z_base,
        z_top=z_top,
    )


def extract_space_polygon(space: Any, unit_scale: float) -> Optional[Polygon]:
    if not getattr(space, "ObjectPlacement", None):
        return None
    mat = ifc_place.get_local_placement(space.ObjectPlacement)
    ox, oy = float(mat[0][3]) * unit_scale, float(mat[1][3]) * unit_scale
    ux, uy = float(mat[0][0]), float(mat[1][0])
    vx, vy = float(mat[0][1]), float(mat[1][1])

    rep = getattr(space, "Representation", None)
    if rep and getattr(rep, "Representations", None):
        for r in rep.Representations:
            for item in r.Items or []:
                prof = item.SweptArea if item.is_a("IfcExtrudedAreaSolid") else None
                if prof and prof.is_a("IfcRectangleProfileDef"):
                    hx = float(prof.XDim) * unit_scale * 0.5
                    hy = float(prof.YDim) * unit_scale * 0.5
                    pos = prof.Position.Location.Coordinates if prof.Position and prof.Position.Location else (0.0, 0.0)
                    cx, cy = float(pos[0]) * unit_scale, float(pos[1]) * unit_scale
                    corners = [(cx - hx, cy - hy), (cx + hx, cy - hy), (cx + hx, cy + hy), (cx - hx, cy + hy)]
                    wpts = [(ox + lx * ux + ly * vx, oy + lx * uy + ly * vy) for lx, ly in corners]
                    poly = Polygon(wpts)
                    if poly.is_valid and poly.area > 0.5:
                        return poly
                elif prof and prof.is_a("IfcArbitraryClosedProfileDef"):
                    curve = prof.OuterCurve
                    if curve.is_a("IfcPolyline"):
                        wpts = []
                        for p in curve.Points:
                            lx = float(p.Coordinates[0]) * unit_scale
                            ly = float(p.Coordinates[1]) * unit_scale
                            wpts.append((ox + lx * ux + ly * vx, oy + lx * uy + ly * vy))
                        if len(wpts) >= 3:
                            poly = Polygon(wpts).buffer(0)
                            if poly.is_valid and poly.area > 0.5:
                                return poly
    return None


def _cluster_exploded_dxf_geoms(
    geoms_by_group: Dict[str, List[Any]],
) -> List[FixtureObj]:
    """Cluster exploded 2D lines/polylines on Archicad furniture & sanitary layers into fixture bounding boxes."""
    from shapely.ops import unary_union

    out: List[FixtureObj] = []
    for group_kind, geoms in geoms_by_group.items():
        if not geoms:
            continue
        merged = unary_union([g.buffer(0.06) for g in geoms])
        polys = list(merged.geoms) if merged.geom_type == "MultiPolygon" else ([merged] if merged.geom_type == "Polygon" else [])
        for idx, p in enumerate(polys):
            minx, miny, maxx, maxy = p.bounds
            w = max(0.0, (maxx - minx) - 0.12)
            h = max(0.0, (maxy - miny) - 0.12)
            long_s, short_s = max(w, h), min(w, h)
            cx, cy = (minx + maxx) * 0.5, (miny + maxy) * 0.5
            if long_s < 0.35 or long_s > 4.5 or short_s < 0.25:
                continue

            if group_kind == "sanitary":
                if 1.45 <= long_s <= 2.05 and 0.62 <= short_s <= 0.95:
                    kind = "bathtub"
                elif 0.72 <= short_s <= 1.35 and 0.72 <= long_s <= 1.45 and (long_s / max(short_s, 0.01)) < 1.35:
                    kind = "shower"
                elif 0.40 <= long_s <= 1.10 and 0.32 <= short_s <= 0.65:
                    kind = "vanity"
                else:
                    continue
                out.append(FixtureObj(source="dxf", kind=kind, name=f"DXF_Sanitaer_{kind}_{idx}", x=cx, y=cy, w=w, h=h))
            elif group_kind == "furniture":
                if 1.80 <= long_s <= 2.30 and 1.35 <= short_s <= 2.20:
                    kind = "bed"
                elif 0.90 <= long_s <= 3.60 and 0.42 <= short_s <= 0.75:
                    kind = "wardrobe"
                elif 1.10 <= long_s <= 2.40 and 0.76 <= short_s <= 1.25:
                    kind = "dining_table"
                else:
                    continue
                out.append(FixtureObj(source="dxf", kind=kind, name=f"DXF_Moebel_{kind}_{idx}", x=cx, y=cy, w=w, h=h))
    return out


def _collect_dxf_recursive(
    entities: Any,
    doc: Any,
    parent_matrix: Any,
    scale: float,
    fixtures: List[FixtureObj],
    room_stamps: List[Tuple[str, float, float]],
    exploded_geoms: Dict[str, List[Any]],
    depth: int = 0,
    max_depth: int = 6,
) -> None:
    from ezdxf.math import Vec3

    default_dims = {
        "bed": (2.0, 1.8), "wardrobe": (1.6, 0.6), "tv": (1.4, 0.45),
        "sofa": (2.1, 0.9), "dining_table": (1.6, 0.9), "desk": (1.4, 0.7),
        "bathtub": (1.7, 0.75), "shower": (0.9, 0.9), "vanity": (0.7, 0.5),
        "kitchen": (2.4, 0.6), "wc": (0.45, 0.6), "washing_machine": (0.65, 0.65),
    }

    for ent in entities:
        dt = ent.dxftype()
        layer = safe_str(getattr(ent.dxf, "layer", ""))
        layer_low = layer.lower()

        if dt == "INSERT":
            bname = safe_str(ent.dxf.name)
            try:
                world_m = ent.matrix44() * parent_matrix
                pt = parent_matrix.transform(Vec3(ent.dxf.insert))
            except Exception:
                world_m = parent_matrix
                pt = Vec3(0, 0, 0)

            kind = classify_fixture_keyword(f"{bname} {layer}")
            if kind:
                dw, dh = default_dims.get(kind, (0.8, 0.6))
                fixtures.append(FixtureObj(
                    source="dxf", kind=kind, name=bname,
                    x=float(pt.x) * scale, y=float(pt.y) * scale, w=dw, h=dh
                ))
            elif depth < max_depth and bname in doc.blocks:
                blk = doc.blocks.get(bname)
                if blk is not None:
                    sub_ents = list(blk)
                    if any(e.dxftype() in ("INSERT", "TEXT", "MTEXT", "LINE", "LWPOLYLINE") for e in sub_ents):
                        _collect_dxf_recursive(sub_ents, doc, world_m, scale, fixtures, room_stamps, exploded_geoms, depth + 1, max_depth)

        elif dt in ("TEXT", "MTEXT"):
            try:
                raw = ent.plain_text() if dt == "MTEXT" else ent.dxf.text
                txt = re.sub(r"\s+", " ", safe_str(raw))
                is_stamp_layer = "raumstempel" in layer_low or "raum" in layer_low
                if txt and (is_stamp_layer or re.search(r"wohn|küch|kuech|schlaf|kind|bad|wc|flur|diele|abstell|hwr|balkon|loggia|terrasse|\bzimmer\b", txt, re.I)):
                    pt = parent_matrix.transform(Vec3(ent.dxf.insert))
                    room_stamps.append((txt, float(pt.x) * scale, float(pt.y) * scale))
            except Exception:
                pass

        elif dt in ("LINE", "LWPOLYLINE") and (re.search(r"moebel|möbel", layer_low) or re.search(r"sanit[äa]r", layer_low)):
            group_key = "sanitary" if re.search(r"sanit[äa]r", layer_low) else "furniture"
            try:
                if dt == "LINE":
                    p0 = parent_matrix.transform(Vec3(ent.dxf.start))
                    p1 = parent_matrix.transform(Vec3(ent.dxf.end))
                    if math.hypot(p1.x - p0.x, p1.y - p0.y) * scale > 0.03:
                        exploded_geoms[group_key].append(LineString([(p0.x * scale, p0.y * scale), (p1.x * scale, p1.y * scale)]))
                elif dt == "LWPOLYLINE":
                    pts = [parent_matrix.transform(Vec3(x, y, 0)) for x, y, *_ in ent.get_points("xy")]
                    if len(pts) >= 2:
                        coords = [(p.x * scale, p.y * scale) for p in pts]
                        if ent.closed and coords[0] != coords[-1]:
                            coords.append(coords[0])
                        exploded_geoms[group_key].append(LineString(coords))
            except Exception:
                pass


def load_dxf_enrichment(dxf_dir: Optional[Path], dxf_scale_override: Optional[float] = None) -> Tuple[List[FixtureObj], List[Tuple[str, float, float]]]:
    """Read furniture INSERT blocks, exploded furniture/sanitary layers, and room TEXT/MTEXT stamps from DXF files."""
    if not dxf_dir or not dxf_dir.exists():
        return [], []

    import ezdxf
    from ezdxf.math import Matrix44

    fixtures: List[FixtureObj] = []
    room_stamps: List[Tuple[str, float, float]] = []
    exploded_geoms: Dict[str, List[Any]] = {"furniture": [], "sanitary": []}
    unit_to_m = {4: 0.001, 5: 0.01, 6: 1.0}

    seen = {}
    for p in dxf_dir.iterdir():
        if p.is_file() and p.suffix.lower() == ".dxf":
            seen[str(p.resolve()).lower()] = p
    dxf_files = sorted(seen.values(), key=lambda p: p.name.lower())

    for fpath in dxf_files:
        try:
            doc = ezdxf.readfile(str(fpath))
            msp = doc.modelspace()
        except Exception as exc:
            print(f"[DXF-Warnung] Konnte {fpath.name} nicht lesen: {exc}")
            continue

        scale = dxf_scale_override if dxf_scale_override else unit_to_m.get(doc.header.get("$INSUNITS", 6), 1.0)
        _collect_dxf_recursive(list(msp), doc, Matrix44(), scale, fixtures, room_stamps, exploded_geoms, 0, 6)

    clustered = _cluster_exploded_dxf_geoms(exploded_geoms)
    fixtures.extend(clustered)
    return fixtures, room_stamps


# ---------------------------------------------------------------------------
# Placement Engine (per Room)
# ---------------------------------------------------------------------------
def subtract_intervals(base: List[Tuple[float, float]], blocked: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
    res = list(base)
    for b0, b1 in blocked:
        nxt = []
        for a0, a1 in res:
            if b1 <= a0 or b0 >= a1:
                nxt.append((a0, a1))
            else:
                if b0 > a0:
                    nxt.append((a0, b0))
                if b1 < a1:
                    nxt.append((b1, a1))
        res = nxt
    return [(a, b) for a, b in res if b - a > 0.12]


def place_devices_for_room(
    room: RoomZone,
    walls: List[WallSeg],
    openings: List[Opening],
    fixtures: List[FixtureObj],
    bausoll: Dict[str, Any],
    revit_map: Dict[str, Any],
    seq_counter: List[int],
) -> Tuple[List[PlacedDevice], List[Dict[str, Any]]]:
    meta = bausoll["project_meta"]
    spec = bausoll["rooms"].get(room.room_type, bausoll["rooms"]["wohnen"])
    heights = meta["heights_m"]
    corner_margin = float(meta.get("corner_margin_m", 0.25))
    door_clearance = float(meta.get("door_clearance_m", 0.22))
    party_policy = meta.get("party_wall_policy", "avoid_with_acoustic_box")
    block_under_window = bool(meta.get("window_block_under_sill", True))

    devices: List[PlacedDevice] = []
    conflicts: List[Dict[str, Any]] = []

    poly = room.polygon
    centroid = poly.centroid

    # Find walls bordering this room (within 0.35 m of room boundary)
    boundary = poly.boundary
    room_walls: List[Tuple[WallSeg, LineString, float, float]] = []
    for w in walls:
        line = LineString([w.p1, w.p2])
        if line.distance(boundary) < 0.35:
            # Clip wall line to room buffer so we only place inside this room's span
            clipped = line.intersection(poly.buffer(0.35))
            if clipped.is_empty:
                continue
            if clipped.geom_type == "MultiLineString":
                clipped = max(clipped.geoms, key=lambda g: g.length)
            if clipped.geom_type != "LineString" or clipped.length < 0.30:
                continue
            # Compute inward normal pointing toward room centroid
            c0, c1 = clipped.coords[0], clipped.coords[-1]
            dx, dy = c1[0] - c0[0], c1[1] - c0[1]
            ln = math.hypot(dx, dy)
            if ln < 1e-6:
                continue
            nx, ny = -dy / ln, dx / ln
            mid = clipped.interpolate(0.5, normalized=True)
            if (centroid.x - mid.x) * nx + (centroid.y - mid.y) * ny < 0:
                nx, ny = -nx, -ny
            room_walls.append((w, clipped, nx, ny))

    room_doors = [o for o in openings if o.kind == "door" and poly.buffer(0.45).contains(Point(o.x, o.y))]
    room_windows = [o for o in openings if o.kind == "window" and poly.buffer(0.45).contains(Point(o.x, o.y))]

    # Determine exact local OKFF and ceiling height for THIS room (handles multi-building ensembles on shared UG!)
    def _median(vals: List[float]) -> float:
        s = sorted(vals)
        mid_i = len(s) // 2
        return s[mid_i] if len(s) % 2 == 1 else 0.5 * (s[mid_i - 1] + s[mid_i])

    if room_doors:
        room_okff_z = round(_median([d.z_base for d in room_doors]), 3)
    elif room_walls:
        room_okff_z = round(_median([rw[0].z_base for rw in room_walls]), 3)
    else:
        room_okff_z = room.elevation_m

    if room_walls:
        top_candidates = [rw[0].z_top - room_okff_z for rw in room_walls if 2.05 <= (rw[0].z_top - room_okff_z) <= 5.80]
        room_clear_h = round(_median(top_candidates), 3) if top_candidates else room.clear_height
    else:
        room_clear_h = room.clear_height

    def add_dev(type_code: str, label: str, category: str, host_wall_guid: Optional[str], wall_type: str,
                x: float, y: float, z_okff: float, nx: float, ny: float, gangs: int, circuit: str,
                norm_rule: str, warning: Optional[str] = None) -> None:
        seq_counter[0] += 1
        rmap = revit_map.get(type_code, {})
        devices.append(PlacedDevice(
            device_id=f"EL-{seq_counter[0]:04d}",
            type_code=type_code,
            label=label,
            category=category,
            building=room.building_name,
            storey=room.storey_name,
            room_name=room.raw_name,
            room_type=room.room_type,
            host_wall_guid=host_wall_guid,
            wall_type=wall_type,
            x=round(x, 3),
            y=round(y, 3),
            z_okff=round(z_okff, 3),
            z_world=round(room_okff_z + z_okff, 3),
            nx=round(nx, 3),
            ny=round(ny, 3),
            gangs=gangs,
            circuit=circuit,
            norm_rule=norm_rule,
            warning=warning,
            revit_family=rmap.get("revit_family"),
            revit_type=rmap.get("revit_type"),
            storey_elev=room.storey_elevation_m,
        ))

    # Filter fixtures belonging to this room
    room_fixtures = [f for f in fixtures if poly.buffer(0.25).contains(Point(f.x, f.y))]
    wet_fixtures = [f for f in room_fixtures if f.kind in ("bathtub", "shower")]
    wardrobes = [f for f in room_fixtures if f.kind == "wardrobe"]

    def is_in_wet_zone(px: float, py: float) -> bool:
        if room.room_type != "bad":
            return False
        for wf in wet_fixtures:
            wbox = box(wf.x - wf.w * 0.5, wf.y - wf.h * 0.5, wf.x + wf.w * 0.5, wf.y + wf.h * 0.5)
            if Point(px, py).distance(wbox) < 0.60:
                return True
        return False

    # --- 1. Ceiling lights (center or above dining table) & RWM ---
    dining = next((f for f in room_fixtures if f.kind == "dining_table"), None)
    n_lights = int(spec.get("lights", 1))
    ceiling_lights = max(1, n_lights - 1) if room.room_type == "bad" else n_lights
    for i in range(ceiling_lights):
        if i == 0 and dining and room.room_type == "wohnen":
            lx, ly = dining.x, dining.y
            rule = f"DWG-Moeblierung Esstisch · Deckenbrennstelle ueber Esstisch (Decke OKFF +{room_clear_h:.2f} m)"
        else:
            lx, ly = centroid.x + (i * 0.8 if ceiling_lights > 1 else 0.0), centroid.y
            rule = f"DIN 18015-2 · Deckenbrennstelle ({n_lights} Stk., Decke OKFF +{room_clear_h:.2f} m)"
        add_dev("DL", "Deckenbrennstelle", "light", None, "decke", lx, ly, room_clear_h, 0.0, 0.0, 1, "SK-LICHT-WE", rule)

    specials = spec.get("specials", [])
    if any("rwm" in s.lower() for s in specials) or room.room_type in ("schlafen", "kind", "flur"):
        add_dev("RWM", "Rauchwarnmelder (DIN 14676)", "special", None, "decke",
                centroid.x + 0.45, centroid.y, room_clear_h, 0.0, 0.0, 1, "AUTARK-10J",
                f"DIN 14676 / LBO · Deckenmontage (Decke OKFF +{room_clear_h:.2f} m)")

    # --- 2. Compute usable wall segments per wall ---
    wall_candidates = []
    wall_prio = {"innen": 0, "aussen": 1, "trennwand": 2}

    for w, seg_line, nx, ny in room_walls:
        if party_policy == "forbid" and w.wall_type == "trennwand":
            continue
        seg_len = seg_line.length
        if seg_len <= 2 * corner_margin + 0.12:
            continue

        blocked: List[Tuple[float, float]] = []
        # Block doors
        for d in room_doors:
            if seg_line.distance(Point(d.x, d.y)) < 0.45:
                proj = seg_line.project(Point(d.x, d.y))
                blocked.append((proj - d.width * 0.5 - door_clearance, proj + d.width * 0.5 + door_clearance))

        # Block windows
        for win in room_windows:
            if seg_line.distance(Point(win.x, win.y)) < 0.45:
                if win.sill_height < 0.45 or block_under_window or heights["socket_general"] > win.sill_height - 0.10:
                    proj = seg_line.project(Point(win.x, win.y))
                    blocked.append((proj - win.width * 0.5 - 0.12, proj + win.width * 0.5 + 0.12))

        # Block wardrobes (from DWG furniture!)
        for wb in wardrobes:
            wbox = box(wb.x - wb.w * 0.5, wb.y - wb.h * 0.5, wb.x + wb.w * 0.5, wb.y + wb.h * 0.5)
            if seg_line.distance(wbox) < 0.35:
                proj = seg_line.project(Point(wb.x, wb.y))
                span = max(wb.w, wb.h) * 0.5 + 0.08
                blocked.append((proj - span, proj + span))

        # Block wet zones (DIN VDE 0100-701 Schutzbereich 2)
        if room.room_type == "bad":
            for wf in wet_fixtures:
                wbox = box(wf.x - wf.w * 0.5, wf.y - wf.h * 0.5, wf.x + wf.w * 0.5, wf.y + wf.h * 0.5)
                if seg_line.distance(wbox) < 0.65:
                    proj = seg_line.project(Point(wf.x, wf.y))
                    span = max(wf.w, wf.h) * 0.5 + 0.62
                    blocked.append((proj - span, proj + span))

        usable = subtract_intervals([(corner_margin, seg_len - corner_margin)], blocked)
        for u0, u1 in usable:
            wall_candidates.append({
                "wall": w, "line": seg_line, "nx": nx, "ny": ny,
                "prio": wall_prio.get(w.wall_type, 1), "u0": u0, "u1": u1, "len": u1 - u0, "used": []
            })

    wall_candidates.sort(key=lambda c: (c["prio"], -c["len"]))

    # --- 3. Light switch next to primary door ---
    if room_doors and int(spec.get("switches", 1)) > 0:
        door = room_doors[0]
        door_wall = min(room_walls, key=lambda rw: rw[1].distance(Point(door.x, door.y)), default=None)
        if door_wall:
            w, seg_line, nx, ny = door_wall
            proj = seg_line.project(Point(door.x, door.y))
            # True world-space lock-side direction from IFC door local X-axis + OperationType
            # IFC4: SINGLE_SWING_LEFT -> hinge at -X, lock at +X; SINGLE_SWING_RIGHT -> hinge at +X, lock at -X
            c0, c1 = seg_line.coords[0], seg_line.coords[-1]
            s_dx, s_dy = c1[0] - c0[0], c1[1] - c0[1]
            s_ln = max(math.hypot(s_dx, s_dy), 1e-6)
            s_ux, s_uy = s_dx / s_ln, s_dy / s_ln

            op_low = door.operation_type.lower()
            lock_sign = -1.0 if "right" in op_low else 1.0
            lock_wx, lock_wy = door.ux * lock_sign, door.uy * lock_sign
            prefer_plus = (lock_wx * s_ux + lock_wy * s_uy) >= 0.0

            cand_minus = proj - door.width * 0.5 - 0.18
            cand_plus = proj + door.width * 0.5 + 0.18
            if prefer_plus:
                t_sw = cand_plus if cand_plus < seg_line.length - 0.14 else max(0.14, cand_minus)
            else:
                t_sw = cand_minus if cand_minus > 0.14 else min(seg_line.length - 0.14, cand_plus)
            pt = seg_line.interpolate(t_sw)
            if is_in_wet_zone(pt.x, pt.y):
                conflicts.append({
                    "storey": room.storey_name, "room": room.raw_name, "severity": "error", "norm": "DIN VDE 0100-701",
                    "message": "Lichtschalter im Bad laege im Schutzbereich 2 (< 0,60 m zu Wanne/Dusche) – aussen im Flur platzieren."
                })
            else:
                sw_code = "SCH_WECHSEL" if int(spec.get("switches", 1)) > 1 else "SCH_AUS"
                add_dev(sw_code, "Lichtschalter (Tuerbereich)", "switch", w.guid, w.wall_type,
                        pt.x, pt.y, heights["switch"], nx, ny, 1, "SK-LICHT-WE",
                        f"DIN 18015-3 · 18 cm neben Tuerzarge, OKFF {heights['switch']:.2f} m")

    # --- 4. Jalousietaster beside windows ---
    if meta.get("jalo_taster_required") and room.room_type in ("wohnen", "schlafen", "kind"):
        for idx, win in enumerate(room_windows):
            w_match = min(room_walls, key=lambda rw: rw[1].distance(Point(win.x, win.y)), default=None)
            if w_match:
                w, seg_line, nx, ny = w_match
                proj = seg_line.project(Point(win.x, win.y))
                t_jt = min(seg_line.length - 0.18, proj + win.width * 0.5 + 0.20)
                pt = seg_line.interpolate(t_jt)
                add_dev("JT", f"Jalousietaster Fenster {idx + 1}", "switch", w.guid, w.wall_type,
                        pt.x, pt.y, heights["switch"], nx, ny, 1, "SK-JALO-WE",
                        f"Bausoll (Raffstore/Rollladen) · Neben Fenster, OKFF {heights['switch']:.2f} m")

    # --- 5. Remaining sockets & IKT (with DWG furniture intelligence!) ---
    rem_sockets = int(spec.get("sockets", 1))
    rem_data = int(spec.get("data_tv", 0))

    # 5a. Bathroom vanity
    vanity = next((f for f in room_fixtures if f.kind == "vanity"), None)
    if room.room_type in ("bad", "wc") and vanity and room_walls:
        w, seg_line, nx, ny = min(room_walls, key=lambda rw: rw[1].distance(Point(vanity.x, vanity.y)))
        proj = seg_line.project(Point(vanity.x, vanity.y))
        pt_m = seg_line.interpolate(proj)
        if room.room_type == "bad":
            add_dev("WL_BAD", "Spiegel-Wandleuchte", "light", w.guid, w.wall_type,
                    pt_m.x, pt_m.y, heights.get("wall_light_bath", 1.95), nx, ny, 1, "SK-LICHT-BAD",
                    "DIN 18015-2 Bad · Spiegelbeleuchtung ueber Waschtisch")
        # Vanity sockets outside Schutzbereich 2
        for offset in (-0.42, 0.42):
            t_v = max(0.18, min(seg_line.length - 0.18, proj + offset))
            pt_v = seg_line.interpolate(t_v)
            if not is_in_wet_zone(pt_v.x, pt_v.y) and rem_sockets > 0:
                gangs = min(rem_sockets, 2)
                add_dev("SD_BAD_2F" if gangs >= 2 else "SD_1F", f"Waschtisch-Steckdose ({gangs}-fach, FI 30 mA)",
                        "socket", w.guid, w.wall_type, pt_v.x, pt_v.y, heights["socket_worktop"], nx, ny, gangs,
                        "SK-BAD-FI30", "DIN VDE 0100-701 geprueft (> 0,60 m ausserhalb Schutzbereich 2)")
                rem_sockets -= gangs
                break

    # 5b. Kitchen worktop + dedicated circuits
    kitchen = next((f for f in room_fixtures if f.kind == "kitchen"), None)
    if room.room_type == "kueche" and room_walls:
        if kitchen:
            kw, kline, knx, kny = min(room_walls, key=lambda rw: rw[1].distance(Point(kitchen.x, kitchen.y)))
        else:
            kw, kline, knx, kny = max(room_walls, key=lambda rw: rw[1].length)
        klen = kline.length
        # Worktop sockets
        groups = 3 if rem_sockets >= 5 else 2
        for g in range(groups):
            if rem_sockets <= 0:
                break
            gangs = rem_sockets if g == groups - 1 else math.ceil(rem_sockets / (groups - g))
            pt = kline.interpolate(klen * ((g + 1) / (groups + 1)))
            add_dev("SD_AP_2F" if gangs >= 2 else "SD_1F", f"Arbeitsplatten-Steckdose ({gangs}-fach)",
                    "socket", kw.guid, kw.wall_type, pt.x, pt.y, heights["socket_worktop"], knx, kny, gangs,
                    "SK-KUECHE-AP", f"DIN 18015-2 Kueche · Arbeitsbereich OKFF {heights['socket_worktop']:.2f} m")
            rem_sockets -= gangs
        # Dedicated kitchen appliances
        for code, lbl, z_h, frac, circ in [
            ("HAD_3P", "Herdanschlussdose 3~ 400V", 0.30, 0.50, "SK-HERD-3P"),
            ("GSP", "Geschirrspueler (Einzelkreis)", 0.30, 0.28, "SK-GSP"),
            ("KS", "Kuehlschrank (Einzelkreis)", 0.30, 0.78, "SK-KS"),
            ("DAH", "Dunstabzugshaube", 2.10, 0.55, "SK-KUECHE-AP"),
        ]:
            pt = kline.interpolate(klen * frac)
            add_dev(code, lbl, "special", kw.guid, kw.wall_type, pt.x, pt.y, z_h, knx, kny, 1, circ,
                    f"DIN 18015-2 Kueche · Einzelstromkreis ({circ})")

    # 5c. DWG Bed -> Bedside sockets
    bed = next((f for f in room_fixtures if f.kind == "bed"), None)
    if bed and room_walls and rem_sockets >= 2:
        bw, bline, bnx, bny = min(room_walls, key=lambda rw: rw[1].distance(Point(bed.x, bed.y)))
        if not (party_policy == "forbid" and bw.wall_type == "trennwand"):
            proj = bline.project(Point(bed.x, bed.y))
            half_span = max(bed.w, bed.h) * 0.5 + 0.20
            for t_side, side_lbl in [(proj - half_span, "links"), (proj + half_span, "rechts")]:
                if rem_sockets <= 0 or t_side < corner_margin or t_side > bline.length - corner_margin:
                    continue
                gangs = 2 if rem_sockets >= 4 else 1
                pt = bline.interpolate(t_side)
                add_dev("SD_2F" if gangs == 2 else "SD_1F", f"Nachttisch-Steckdose {side_lbl} ({gangs}-fach)",
                        "socket", bw.guid, bw.wall_type, pt.x, pt.y, heights.get("socket_bedside", 0.65),
                        bnx, bny, gangs, f"SK-{room.room_type.upper()}",
                        "DWG-Moeblierung Bett · Beidseitige Nachttisch-Kombination")
                rem_sockets -= gangs

    # 5d. Media / TV + IKT cluster (prefer wall closest to DWG TV block!)
    if rem_data > 0 and wall_candidates:
        tv = next((f for f in room_fixtures if f.kind == "tv"), None)
        if tv:
            best_seg = min(wall_candidates, key=lambda c: c["line"].distance(Point(tv.x, tv.y)))
            t_mid = max(best_seg["u0"], min(best_seg["u1"], best_seg["line"].project(Point(tv.x, tv.y))))
            media_rule = "DWG-Moeblierung TV-Wand · Mediencluster direkt an TV-Position"
        else:
            best_seg = wall_candidates[0]
            t_mid = 0.5 * (best_seg["u0"] + best_seg["u1"])
            media_rule = "DIN 18015-2 Medienzone · Laengste freie Wand"

        best_seg["used"].append(t_mid)
        pt = best_seg["line"].interpolate(t_mid)
        add_dev("IKT_MM", f"Multimediadose ({rem_data}x RJ45 + Koax)", "data",
                best_seg["wall"].guid, best_seg["wall"].wall_type, pt.x, pt.y,
                heights["socket_general"], best_seg["nx"], best_seg["ny"], rem_data, "IKT-MMV", media_rule)
        rem_data = 0

        if rem_sockets >= 2:
            gangs = 3 if rem_sockets >= 3 else 2
            t_sd = t_mid + 0.25 if t_mid + 0.25 <= best_seg["u1"] else max(best_seg["u0"], t_mid - 0.25)
            best_seg["used"].append(t_sd)
            pt_sd = best_seg["line"].interpolate(t_sd)
            add_dev("SD_3F" if gangs == 3 else "SD_2F", f"Medien-Steckdosenkombination ({gangs}-fach)",
                    "socket", best_seg["wall"].guid, best_seg["wall"].wall_type, pt_sd.x, pt_sd.y,
                    heights["socket_general"], best_seg["nx"], best_seg["ny"], gangs,
                    f"SK-{room.room_type.upper()}", media_rule)
            rem_sockets -= gangs

    # 5e. Distribute remaining general sockets across usable walls
    safety = 0
    while rem_sockets > 0 and safety < 40:
        safety += 1
        placed = False
        for seg in wall_candidates:
            slots = max(1, int(seg["len"] / 1.1))
            for k in range(slots):
                cand_t = seg["u0"] + seg["len"] * ((k + 1) / (slots + 1))
                if any(abs(u - cand_t) < 0.65 for u in seg["used"]):
                    continue
                seg["used"].append(cand_t)
                gangs = 2 if rem_sockets >= 2 and len(wall_candidates) <= 2 else 1
                pt = seg["line"].interpolate(cand_t)
                wt = seg["wall"].wall_type
                warn = "Schallschutz-UP-Dose (Wohnungstrennwand)" if wt == "trennwand" else None
                add_dev("SD_2F" if gangs == 2 else "SD_1F", f"Steckdose ({gangs}-fach)",
                        "socket", seg["wall"].guid, wt, pt.x, pt.y, heights["socket_general"],
                        seg["nx"], seg["ny"], gangs, f"SK-{room.room_type.upper()}",
                        f"DIN 18015-2/3 · Freie {wt}-Wand, OKFF {heights['socket_general']:.2f} m", warning=warn)
                rem_sockets -= gangs
                placed = True
                break
            if placed:
                break
        if not placed:
            break

    # Room-level conflict checks
    party_count = sum(1 for d in devices if d.wall_type == "trennwand")
    if party_count > 0:
        conflicts.append({
            "storey": room.storey_name, "room": room.raw_name, "severity": "warning", "norm": "DIN 4109 / Schallschutz",
            "message": f"{party_count} Auslass/Auslaesse auf Wohnungstrennwand – Schallschutz-UP-Dosen vorsehen und Versatz pruefen."
        })
    if rem_sockets > 0:
        conflicts.append({
            "storey": room.storey_name, "room": room.raw_name, "severity": "error", "norm": "Geometrie / Wandkapazitaet",
            "message": f"{rem_sockets} geforderte Steckdose(n) konnten nicht automatisch platziert werden (zu wenig freie Wandflaeche)."
        })

    return devices, conflicts


# ---------------------------------------------------------------------------
# IFC4 Exporter (Valid IFC4 Sub-Model on Identical Project Coordinates)
# ---------------------------------------------------------------------------
def write_ifc4_submodel(out_path: Path, devices: List[PlacedDevice], project_name: str, revit_map: Dict[str, Any]) -> None:
    f = ifcopenshell.file(schema="IFC4")

    owner = f.create_entity("IfcOwnerHistory")
    origin = f.create_entity("IfcCartesianPoint", (0.0, 0.0, 0.0))
    z_dir = f.create_entity("IfcDirection", (0.0, 0.0, 1.0))
    x_dir = f.create_entity("IfcDirection", (1.0, 0.0, 0.0))
    world_axis = f.create_entity("IfcAxis2Placement3D", origin, z_dir, x_dir)
    ctx = f.create_entity("IfcGeometricRepresentationContext", None, "Model", 3, 1e-5, world_axis, None)
    body_ctx = f.create_entity("IfcGeometricRepresentationSubContext", "Body", "Model", None, None, None, None, ctx, None, "MODEL_VIEW", None)
    unit_m = f.create_entity("IfcSIUnit", None, "LENGTHUNIT", None, "METRE")
    units = f.create_entity("IfcUnitAssignment", [unit_m])

    project = f.create_entity("IfcProject", ifcopenshell.guid.new(), owner, f"{project_name} - Elektro TGA", None, None, None, None, [ctx], units)
    site_place = f.create_entity("IfcLocalPlacement", None, world_axis)
    site = f.create_entity("IfcSite", ifcopenshell.guid.new(), owner, "Projektgelaende", None, None, site_place, None, None, "ELEMENT", None, None, None, None, None)
    f.create_entity("IfcRelAggregates", ifcopenshell.guid.new(), owner, None, None, project, [site])

    # Create reusable color-coded 3D geometry maps (IfcRepresentationMap) per (category, type_code)
    cat_rgb = {
        "socket":  (0.15, 0.39, 0.92),  # Blue
        "switch":  (0.05, 0.58, 0.53),  # Teal
        "light":   (0.90, 0.62, 0.05),  # Amber
        "data":    (0.49, 0.23, 0.93),  # Purple
        "special": (0.88, 0.11, 0.28),  # Red
    }
    style_cache: Dict[str, Any] = {}
    rep_map_cache: Dict[str, Any] = {}
    id_transform = f.create_entity("IfcCartesianTransformationOperator3D", None, None, origin, 1.0, None)

    def get_surface_style(cat: str) -> Any:
        if cat not in style_cache:
            r, g, b = cat_rgb.get(cat, (0.2, 0.4, 0.9))
            rgb = f.create_entity("IfcColourRgb", None, r, g, b)
            rendering = f.create_entity("IfcSurfaceStyleRendering", rgb, 0.0, None, None, None, None, None, None, "NOTDEFINED")
            style_cache[cat] = f.create_entity("IfcSurfaceStyle", f"Style_{cat}", "BOTH", [rendering])
        return style_cache[cat]

    def get_rep_map(d: PlacedDevice) -> Any:
        key = f"{d.category}_{d.type_code}_{d.gangs}_{d.wall_type == 'decke'}"
        if key in rep_map_cache:
            return rep_map_cache[key]

        if d.wall_type == "decke":
            # Ceiling disk (Deckenleuchte / RWM)
            rad = 0.16 if d.category == "light" else 0.08
            h_ext = 0.06
            prof = f.create_entity("IfcCircleProfileDef", "AREA", None, None, rad)
            pos = f.create_entity("IfcAxis2Placement3D", f.create_entity("IfcCartesianPoint", (0.0, 0.0, -h_ext)), z_dir, x_dir)
            solid = f.create_entity("IfcExtrudedAreaSolid", prof, pos, z_dir, h_ext)
        else:
            # Wall-mounted box protruding into the room along local +X (wall normal)
            if d.type_code == "WL_BAD":
                depth, width, height = 0.08, 0.45, 0.08
            elif d.category == "socket":
                depth, width, height = 0.07, 0.08 * max(1, min(d.gangs, 3)), 0.08
            elif d.category == "switch":
                depth, width, height = 0.06, 0.09, 0.09
            elif d.category == "data":
                depth, width, height = 0.07, 0.09, 0.09
            else:
                depth, width, height = 0.08, 0.11, 0.11
            prof = f.create_entity("IfcRectangleProfileDef", "AREA", None, None, depth, width)
            pos = f.create_entity("IfcAxis2Placement3D", f.create_entity("IfcCartesianPoint", (depth * 0.5, 0.0, -height * 0.5)), z_dir, x_dir)
            solid = f.create_entity("IfcExtrudedAreaSolid", prof, pos, z_dir, height)

        f.create_entity("IfcStyledItem", solid, [get_surface_style(d.category)], None)
        shape_rep = f.create_entity("IfcShapeRepresentation", body_ctx, "Body", "SweptSolid", [solid])
        rmap = f.create_entity("IfcRepresentationMap", world_axis, shape_rep)
        rep_map_cache[key] = rmap
        return rmap

    # Wall half-thickness offset so 3D symbols sit on the visible room-side face of walls
    wall_face_offset = {"aussen": 0.26, "trennwand": 0.15, "innen": 0.07, "decke": 0.0}

    # Group devices by building -> storey
    tree: Dict[str, Dict[str, List[PlacedDevice]]] = {}
    for d in devices:
        tree.setdefault(d.building, {}).setdefault(d.storey, []).append(d)

    bldg_entities = []
    for bname, storeys in tree.items():
        b_place = f.create_entity("IfcLocalPlacement", site_place, world_axis)
        bldg = f.create_entity("IfcBuilding", ifcopenshell.guid.new(), owner, bname, None, None, b_place, None, None, "ELEMENT", None, None, None)
        bldg_entities.append(bldg)

        storey_entities = []
        for sname, sdevs in storeys.items():
            elev = round(sdevs[0].storey_elev, 3) if sdevs else 0.0
            s_axis = f.create_entity("IfcAxis2Placement3D", f.create_entity("IfcCartesianPoint", (0.0, 0.0, elev)), z_dir, x_dir)
            s_place = f.create_entity("IfcLocalPlacement", b_place, s_axis)
            storey = f.create_entity("IfcBuildingStorey", ifcopenshell.guid.new(), owner, sname, None, None, s_place, None, None, "ELEMENT", elev)
            storey_entities.append(storey)

            elem_entities = []
            for d in sdevs:
                ifc_cls = revit_map.get(d.type_code, {}).get("ifc_class") or (
                    "IfcOutlet" if d.category in ("socket", "data") else
                    "IfcSwitchingDevice" if d.category == "switch" else
                    "IfcLightFixture" if d.category == "light" else "IfcOutlet"
                )
                has_n = (abs(d.nx) + abs(d.ny)) > 0.01
                ref_dir = f.create_entity("IfcDirection", (d.nx, d.ny, 0.0)) if has_n else x_dir
                off = wall_face_offset.get(d.wall_type, 0.08) if has_n else 0.0
                px = round(d.x + d.nx * off, 3)
                py = round(d.y + d.ny * off, 3)
                pz_rel = round(d.z_world - elev, 3)
                pt = f.create_entity("IfcCartesianPoint", (px, py, pz_rel))
                d_axis = f.create_entity("IfcAxis2Placement3D", pt, z_dir, ref_dir)
                d_place = f.create_entity("IfcLocalPlacement", s_place, d_axis)

                mapped = f.create_entity("IfcMappedItem", get_rep_map(d), id_transform)
                rep = f.create_entity("IfcShapeRepresentation", body_ctx, "Body", "MappedRepresentation", [mapped])
                prod_shape = f.create_entity("IfcProductDefinitionShape", None, None, [rep])

                el = f.create_entity(
                    ifc_cls,
                    ifcopenshell.guid.new(),
                    owner,
                    f"{d.type_code} | {d.label}",
                    d.norm_rule,
                    d.type_code,
                    d_place,
                    prod_shape,
                    d.device_id,
                    "USERDEFINED",
                )
                # Attach custom PropertySet for BIM coordination & Revit import
                props = [
                    f.create_entity("IfcPropertySingleValue", "TypCode", None, f.create_entity("IfcLabel", d.type_code), None),
                    f.create_entity("IfcPropertySingleValue", "Raum", None, f.create_entity("IfcLabel", d.room_name), None),
                    f.create_entity("IfcPropertySingleValue", "Stromkreis", None, f.create_entity("IfcLabel", d.circuit), None),
                    f.create_entity("IfcPropertySingleValue", "OKFF_m", None, f.create_entity("IfcReal", float(d.z_okff)), None),
                    f.create_entity("IfcPropertySingleValue", "Wandtyp", None, f.create_entity("IfcLabel", d.wall_type), None),
                    f.create_entity("IfcPropertySingleValue", "HostWandGUID", None, f.create_entity("IfcLabel", d.host_wall_guid or ""), None),
                    f.create_entity("IfcPropertySingleValue", "RevitFamilie", None, f.create_entity("IfcLabel", d.revit_family or ""), None),
                    f.create_entity("IfcPropertySingleValue", "RevitTyp", None, f.create_entity("IfcLabel", d.revit_type or ""), None),
                ]
                pset = f.create_entity("IfcPropertySet", ifcopenshell.guid.new(), owner, "Pset_TGA_Automatisierung", None, props)
                f.create_entity("IfcRelDefinesByProperties", ifcopenshell.guid.new(), owner, None, None, [el], pset)
                elem_entities.append(el)

            if elem_entities:
                f.create_entity("IfcRelContainedInSpatialStructure", ifcopenshell.guid.new(), owner, None, None, elem_entities, storey)

        if storey_entities:
            f.create_entity("IfcRelAggregates", ifcopenshell.guid.new(), owner, None, None, bldg, storey_entities)

    if bldg_entities:
        f.create_entity("IfcRelAggregates", ifcopenshell.guid.new(), owner, None, None, site, bldg_entities)

    f.write(str(out_path))


# ---------------------------------------------------------------------------
# Gap-Tolerant Room Reconstruction & Debug 2D SVG
# ---------------------------------------------------------------------------
def _reconstruct_rooms_from_walls(walls: List[WallSeg]) -> List[Polygon]:
    """Reconstruct closed room polygons even when wall centerlines have 5-35 cm T-junction gaps."""
    from shapely.ops import unary_union

    if not walls:
        return []

    wall_solids = []
    for w in walls:
        buf = max(w.thickness * 0.5, 0.12) + 0.14
        wall_solids.append(LineString([w.p1, w.p2]).buffer(buf, cap_style=3, join_style=2))

    merged = unary_union(wall_solids)
    outer_polys = list(merged.geoms) if merged.geom_type == "MultiPolygon" else ([merged] if merged.geom_type == "Polygon" else [])

    rooms_out: List[Polygon] = []
    for op in outer_polys:
        for ring in op.interiors:
            hole = Polygon(ring)
            if not hole.is_valid:
                hole = hole.buffer(0)
            expanded = hole.buffer(0.16, join_style=2)
            if expanded.geom_type == "Polygon" and 1.2 <= expanded.area <= 140.0:
                rooms_out.append(expanded)

    if not rooms_out:
        wall_lines = [LineString([w.p1, w.p2]) for w in walls]
        for poly in polygonize(wall_lines):
            if 1.2 <= poly.area <= 140.0:
                rooms_out.append(poly)

    return rooms_out


def _write_debug_svg(
    out_path: Path,
    walls: List[WallSeg],
    rooms: List[RoomZone],
    devices: List[PlacedDevice],
) -> None:
    """Write a lightweight 2D overview SVG of walls, reconstructed rooms, and placed devices."""
    xs = [p[0] for w in walls for p in (w.p1, w.p2)] + [d.x for d in devices]
    ys = [p[1] for w in walls for p in (w.p1, w.p2)] + [d.y for d in devices]
    if not xs or not ys:
        return
    minx, maxx = min(xs) - 1.0, max(xs) + 1.0
    miny, maxy = min(ys) - 1.0, max(ys) + 1.0
    span_x = max(maxx - minx, 1.0)
    span_y = max(maxy - miny, 1.0)
    scale = min(1800.0 / span_x, 1800.0 / span_y)
    svg_w = round(span_x * scale, 1)
    svg_h = round(span_y * scale, 1)

    def tx(x: float) -> float:
        return round((x - minx) * scale, 1)

    def ty(y: float) -> float:
        return round((maxy - y) * scale, 1)

    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {svg_w} {svg_h}" style="background:#f8fafc;font-family:sans-serif">',
        f'<text x="16" y="24" font-size="14" font-weight="600" fill="#0f172a">Debug-Grundriss: {len(rooms)} Raeume · {len(walls)} Waende · {len(devices)} Bauteile</text>',
    ]
    for r in rooms:
        pts = " ".join(f"{tx(x)},{ty(y)}" for x, y in r.polygon.exterior.coords)
        c = r.polygon.centroid
        lines.append(f'<polygon points="{pts}" fill="#dbeafe" fill-opacity="0.45" stroke="#3b82f6" stroke-width="0.8"/>')
        lines.append(f'<text x="{tx(c.x)}" y="{ty(c.y)}" text-anchor="middle" font-size="8" fill="#1e3a8a">{r.raw_name[:22]}</text>')
    for w in walls:
        col = "#d97706" if w.wall_type == "trennwand" else ("#0f172a" if w.wall_type == "aussen" else "#64748b")
        sw = 2.2 if w.wall_type in ("aussen", "trennwand") else 1.2
        lines.append(f'<line x1="{tx(w.p1[0])}" y1="{ty(w.p1[1])}" x2="{tx(w.p2[0])}" y2="{ty(w.p2[1])}" stroke="{col}" stroke-width="{sw}"/>')
    cat_col = {"socket": "#2563eb", "switch": "#0d9488", "light": "#d97706", "data": "#7c3aed", "special": "#e11d48"}
    for d in devices:
        col = cat_col.get(d.category, "#2563eb")
        lines.append(f'<circle cx="{tx(d.x)}" cy="{ty(d.y)}" r="2.6" fill="{col}"><title>{d.device_id} {d.type_code} ({d.room_name}, OKFF {d.z_okff}m)</title></circle>')
    lines.append("</svg>")
    out_path.write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Main Pipeline
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(description="Automatisierte Elektro-TGA-Platzierung (IFC + DXF -> IFC4 + Revit-JSON + CSV)")
    parser.add_argument("--ifc", required=True, type=Path, help="Pfad zur Architektur-IFC")
    parser.add_argument("--bausoll", required=True, type=Path, help="Pfad zur Bausoll-JSON")
    parser.add_argument("--dxf-dir", type=Path, default=None, help="Optional: Ordner mit DXF-Grundrissen (Moeblierung & Raumstempel)")
    parser.add_argument("--dxf-scale", type=float, default=None, help="Optional: Skalierungsfaktor DXF -> Meter (z.B. 0.001 fuer mm)")
    parser.add_argument("--revit-map", type=Path, default=None, help="Optional: Revit-Familien-Mapping-JSON")
    parser.add_argument("--storey", type=str, default=None, help="Optional: Nur Geschosse mit diesem Teilstring verarbeiten (z.B. '1. OG')")
    parser.add_argument("--out-dir", type=Path, default=Path("output"), help="Ausgabeordner")
    args = parser.parse_args()

    t0 = time.time()
    bausoll = json.loads(args.bausoll.read_text(encoding="utf-8"))
    revit_map = json.loads(args.revit_map.read_text(encoding="utf-8")) if (args.revit_map and args.revit_map.exists()) else {}

    print(f"[1/4] Lade Architektur-IFC: {args.ifc} ...")
    model = ifcopenshell.open(str(args.ifc))
    unit_scale = float(ifc_unit.calculate_unit_scale(model))

    print("[2/4] Lade DXF-Moeblierung & Raumstempel (falls angegeben) ...")
    dxf_fixtures, dxf_stamps = load_dxf_enrichment(args.dxf_dir, args.dxf_scale)
    print(f"      -> {len(dxf_fixtures)} Moeblierungsobjekte, {len(dxf_stamps)} Raumstempel aus DXF")

    all_devices: List[PlacedDevice] = []
    all_conflicts: List[Dict[str, Any]] = []
    seq_counter = [0]

    storeys = model.by_type("IfcBuildingStorey")
    print(f"[3/4] Verarbeite Geschosse ({len(storeys)} gesamt) ...")

    for st in storeys:
        sname = safe_str(st.Name) or st.GlobalId
        if args.storey and args.storey.lower() not in sname.lower():
            continue

        bname = "Gebaeude_1"
        for rel in getattr(st, "Decomposes", []) or []:
            if rel.RelatingObject and rel.RelatingObject.is_a("IfcBuilding"):
                bname = safe_str(rel.RelatingObject.Name) or bname
        elev_m = round(float(st.Elevation) * unit_scale, 3) if st.Elevation is not None else 0.0

        # Gather elements in this storey
        contained = []
        for rel in getattr(st, "ContainsElements", []) or []:
            contained.extend(rel.RelatedElements or [])

        walls: List[WallSeg] = []
        openings: List[Opening] = []
        ifc_fixtures: List[FixtureObj] = []

        for el in contained:
            if el.is_a("IfcWall"):
                ws = extract_wall_2d_segment(el, unit_scale)
                if ws:
                    walls.append(ws)
            elif el.is_a("IfcDoor") or el.is_a("IfcWindow"):
                if getattr(el, "ObjectPlacement", None):
                    m = ifc_place.get_local_placement(el.ObjectPlacement)
                    ox, oy = float(m[0][3]) * unit_scale, float(m[1][3]) * unit_scale
                    oz = float(m[2][3]) * unit_scale
                    d_ux, d_uy = float(m[0][0]), float(m[1][0])
                    width = float(getattr(el, "OverallWidth", 0.9) or 0.9) * unit_scale
                    if width > 10.0:  # guard against mixed units
                        width *= 0.001
                    # Prefer true center of relating IfcOpeningElement if available
                    for rel_fill in getattr(el, "FillsVoids", []) or []:
                        op_el = getattr(rel_fill, "RelatingOpeningElement", None)
                        if op_el and getattr(op_el, "ObjectPlacement", None):
                            om = ifc_place.get_local_placement(op_el.ObjectPlacement)
                            ox = float(om[0][3]) * unit_scale
                            oy = float(om[1][3]) * unit_scale
                            break
                    op_type = safe_str(getattr(el, "OperationType", ""))
                    sill_h = max(0.0, oz - elev_m) if el.is_a("IfcWindow") else 0.0
                    if el.is_a("IfcWindow"):
                        wpsets = ifc_elem.get_psets(el, psets_only=True) or {}
                        for props in wpsets.values():
                            for pk, pv in props.items():
                                if re.search(r"br[üu]stung\s*fertig|sillheight", pk, re.I) and isinstance(pv, (int, float)):
                                    val = float(pv)
                                    if val > 50.0:
                                        val *= 0.001
                                    elif val > 5.0:
                                        val *= 0.01
                                    sill_h = max(0.0, val)
                                    break
                    openings.append(Opening(
                        guid=el.GlobalId, kind="door" if el.is_a("IfcDoor") else "window",
                        x=ox, y=oy, width=width, sill_height=sill_h, z_base=round(oz, 3),
                        ux=d_ux, uy=d_uy, operation_type=op_type
                    ))
            elif el.is_a("IfcSanitaryTerminal") or el.is_a("IfcFurniture") or el.is_a("IfcFurnishingElement") or el.is_a("IfcFlowTerminal"):
                et = ifc_elem.get_type(el)
                lbl = f"{safe_str(el.Name)} {safe_str(et.Name) if et else ''} {safe_str(getattr(el, 'ObjectType', ''))}"
                kind = classify_fixture_keyword(lbl)
                if kind and getattr(el, "ObjectPlacement", None):
                    m = ifc_place.get_local_placement(el.ObjectPlacement)
                    ifc_fixtures.append(FixtureObj(
                        source="ifc", kind=kind, name=safe_str(el.Name) or kind,
                        x=float(m[0][3]) * unit_scale, y=float(m[1][3]) * unit_scale, w=0.9, h=0.75
                    ))

        # Gather rooms: prefer IfcSpace, fallback to polygonized walls + DXF room stamps
        rooms: List[RoomZone] = []
        for rel in getattr(st, "IsDecomposedBy", []) or []:
            for obj in rel.RelatedObjects or []:
                if obj.is_a("IfcSpace"):
                    poly = extract_space_polygon(obj, unit_scale)
                    if poly:
                        rname = safe_str(getattr(obj, "LongName", "")) or safe_str(obj.Name) or obj.GlobalId
                        rooms.append(RoomZone(
                            room_id=obj.GlobalId, raw_name=rname, room_type=normalize_room_type(rname),
                            storey_name=sname, building_name=bname, elevation_m=elev_m, polygon=poly,
                            storey_elevation_m=elev_m
                        ))

        if not rooms and walls:
            reconstructed = _reconstruct_rooms_from_walls(walls)
            matched_stamps_count = 0
            for idx, poly in enumerate(reconstructed):
                matched_stamp = next((txt for txt, sx, sy in dxf_stamps if poly.contains(Point(sx, sy))), None)
                if matched_stamp:
                    matched_stamps_count += 1
                    rname = matched_stamp
                    rtype = normalize_room_type(rname)
                else:
                    in_fix = [f.kind for f in ifc_fixtures if poly.buffer(0.25).contains(Point(f.x, f.y))]
                    if "bathtub" in in_fix or "shower" in in_fix or "vanity" in in_fix:
                        rname, rtype = f"Bad_{idx + 1}", "bad"
                    elif "kitchen" in in_fix:
                        rname, rtype = f"Kueche_Wohnen_{idx + 1}", "kueche"
                    elif "washing_machine" in in_fix:
                        rname, rtype = f"HWR_{idx + 1}", "abstell"
                    else:
                        rname, rtype = f"Raum_{idx + 1}", "wohnen"
                rooms.append(RoomZone(
                    room_id=f"POLY-{idx + 1}", raw_name=rname, room_type=rtype,
                    storey_name=sname, building_name=bname, elevation_m=elev_m, polygon=poly,
                    storey_elevation_m=elev_m
                ))
            print(f"      -> {bname} / {sname}: {len(walls)} Waende -> {len(rooms)} Raeume rekonstruiert ({matched_stamps_count} mit DXF-Raumstempel), {len(openings)} Oeffnungen, {len(ifc_fixtures)} IFC-Ausstattungen")
        else:
            print(f"      -> {bname} / {sname}: {len(rooms)} IfcSpace-Raeume, {len(walls)} Waende, {len(openings)} Oeffnungen")

        combined_fixtures = ifc_fixtures + dxf_fixtures
        storey_devices: List[PlacedDevice] = []
        for r in rooms:
            r_devs, r_confs = place_devices_for_room(r, walls, openings, combined_fixtures, bausoll, revit_map, seq_counter)
            storey_devices.extend(r_devs)
            all_devices.extend(r_devs)
            all_conflicts.extend(r_confs)

        # Write 2D debug SVG per processed storey for instant browser inspection
        args.out_dir.mkdir(parents=True, exist_ok=True)
        safe_sname = re.sub(r"[^A-Za-z0-9_-]+", "_", sname)
        _write_debug_svg(args.out_dir / f"debug_plan_{safe_sname}.svg", walls, rooms, storey_devices)

    # Export all 4 deliverables
    args.out_dir.mkdir(parents=True, exist_ok=True)
    ifc_out = args.out_dir / "tga_elektro_modell.ifc"
    json_out = args.out_dir / "revit_placement.json"
    csv_out = args.out_dir / "mengenliste_bom.csv"
    conf_out = args.out_dir / "konfliktbericht.json"

    print(f"[4/4] Schreibe Ausgaben nach {args.out_dir} ...")
    write_ifc4_submodel(ifc_out, all_devices, bausoll["project_meta"].get("project_name", "Wohnungsbau"), revit_map)
    json_out.write_text(json.dumps([asdict(d) for d in all_devices], indent=2, ensure_ascii=False), encoding="utf-8")
    conf_out.write_text(json.dumps(all_conflicts, indent=2, ensure_ascii=False), encoding="utf-8")

    with csv_out.open("w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.writer(fp, delimiter=";")
        writer.writerow(["ID", "Gebaeude", "Geschoss", "Raum", "TypCode", "Bezeichnung", "Einsaetze", "Wandtyp", "Stromkreis", "X_m", "Y_m", "OKFF_m", "Z_Welt_m", "RevitFamilie", "RevitTyp", "Hinweis", "Regel"])
        for d in all_devices:
            writer.writerow([d.device_id, d.building, d.storey, d.room_name, d.type_code, d.label, d.gangs, d.wall_type, d.circuit, d.x, d.y, d.z_okff, d.z_world, d.revit_family or "", d.revit_type or "", d.warning or "", d.norm_rule])

    print(f"\n[FERTIG] {len(all_devices)} Bauteile platziert, {len(all_conflicts)} Pruefhinweise in {time.time() - t0:.2f} s.")
    print(f"  - IFC4-Teilmodell : {ifc_out}")
    print(f"  - Revit-JSON      : {json_out}")
    print(f"  - Mengenliste CSV : {csv_out}")
    print(f"  - Konfliktbericht : {conf_out}")
    print(f"  - Debug-2D-Plan   : {args.out_dir / 'debug_plan_*.svg'} (einfach im Browser oeffnen)")


if __name__ == "__main__":
    main()

