# Wohnungsbau TGA-Automatisierung (Lokal-CLI für große IFC- & DWG-Projekte)

Dieses Paket läuft **komplett lokal auf eurem Rechner** (z. B. auf einer 500-MB-IFC + 2D-Grundrissen) – ohne Modell-Upload.

## Voraussetzungen (einmalig)

Python 3.10–3.12 installieren, dann im Ordner `wohnungsbau_tga_cli`:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

> **Hinweis zu DWGs:** `ezdxf` liest `.dxf`-Dateien direkt. Falls eure Grundrisse als `.dwg` vorliegen, konvertiert sie einmalig verlustfrei nach `.dxf` (z. B. kostenlos mit dem **ODA File Converter** im Batch-Modus oder „Speichern unter → DXF“ in AutoCAD/BricsCAD).

---

## Schritt 1: Modell-Diagnose erzeugen (< 50 KB)

Analysiert eure große IFC + DXF-Grundrisse in Sekunden und schreibt eine kleine JSON-Diagnose (keine Geometrie-Massen):

```powershell
python inspect_project.py `
  --ifc "C:\Projekt\Architektur_Gesamt.ifc" `
  --dxf-dir "C:\Projekt\Grundrisse_DXF" `
  --out project_diagnostics.json
```

**Was du danach tun kannst:** Lade nur die kleine `project_diagnostics.json` (< 50 KB) im Chat hoch. Damit sehen wir sofort eure exakten Wandtypen, `IfcSpace`-Struktur, Sanitär-/Küchenklassen, DWG-Möblierungsblöcke und den Koordinaten-Abgleich – und können das Mapping exakt auf euer Projekt zuschneiden.

---

## Schritt 2: Automatische Platzierung & IFC4-/Revit-Export

Du kannst zuerst **ein einzelnes Geschoss** zum Prüfen rechnen (`--storey`) und danach das gesamte Projekt:

```powershell
python run_placement.py `
  --ifc "C:\Projekt\Architektur_Gesamt.ifc" `
  --dxf-dir "C:\Projekt\Grundrisse_DXF" `
  --bausoll bausoll_example.json `
  --revit-map revit_family_mapping.example.json `
  --storey "1. OG" `
  --out-dir .\output
```

### Erzeugte Ausgaben im Ordner `output/`
1. **`tga_elektro_modell.ifc`** – Prüffähiges IFC4-Teilmodell auf identischen Projektkoordinaten (`IfcOutlet`, `IfcSwitchingDevice`, `IfcLightFixture`, `IfcSensor` inkl. `Pset_TGA_Automatisierung`). Direkt als Fachmodell über eure Architektur-IFC in Solibri / BIMcollab / Revit ladbar.
2. **`revit_placement.json`** – BIM-neutrale Platzierungsliste inkl. Host-Wand-GUID, Weltkoordinaten, Wandnormale, OKFF-Höhe, Stromkreis, Norm-Begründung und bereits gemappten Revit-Familiennamen (`revit_family_mapping.example.json`).
3. **`mengenliste_bom.csv`** – Excel-fertige Mengenliste (Semikolon-getrennt, UTF-8 BOM).
4. **`konfliktbericht.json`** – Human-in-the-Loop-Prüfliste (z. B. Wandknappheit, DIN 4109 Schallschutz-UP-Dosen, DIN VDE 0100-701 Bad-Schutzbereiche, DIN 18040-2 Eckabstände).

---

## Interaktiver Web-Prototyp (Demo ohne Installation)

Unter `web_prototype/index.html` liegt zusätzlich der interaktive Browser-Prototyp (Bausoll-Extraktion, 3 Wohnungsbau-Grundrisse, 36-WE-Batch und IFC4/JSON/CSV-Export) – einfach direkt im Browser öffnen.
