"""STEP/IGES → GLB converter using OpenCascade (pythonocc-core).

Reads a CAD file, tessellates each shape, and exports a GLB binary
plus a metadata JSON describing the part tree.

Usage:
    python convert.py input.step --quality standard --output-dir /out
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from component_ids import add_node_extras, split_product_name

logger = logging.getLogger("occt-converter")

# Quality tiers: name → deflection parameter for BRepMesh_IncrementalMesh
QUALITY_TIERS = {
    "preview": 0.5,
    "standard": 0.1,
    "fine": 0.01,
}


def _color_rgb(c) -> tuple[float, float, float] | None:
    """Extract an (r,g,b) 0-1 tuple from an OCC colour, or None if absent.

    STEP colours are the single source of truth — whatever the model defines
    (including grays) is honoured verbatim; no colour is fabricated. Returns
    None only when the part carries no colour object at all.
    """
    if c is None:
        return None
    try:
        return (float(c.Red()), float(c.Green()), float(c.Blue()))
    except Exception:  # noqa: BLE001 — not a colour object
        return None


def _read_step(path: str):
    """Read a STEP file and return the root shape."""
    from OCC.Core.IFSelect import IFSelect_RetDone
    from OCC.Core.STEPControl import STEPControl_Reader

    reader = STEPControl_Reader()
    status = reader.ReadFile(path)
    if status != IFSelect_RetDone:
        raise RuntimeError(f"Failed to read STEP file: {path} (status={status})")
    reader.TransferRoots()
    return reader.OneShape()


def _read_iges(path: str):
    """Read an IGES file and return the root shape."""
    from OCC.Core.IFSelect import IFSelect_RetDone
    from OCC.Core.IGESControl import IGESControl_Reader

    reader = IGESControl_Reader()
    status = reader.ReadFile(path)
    if status != IFSelect_RetDone:
        raise RuntimeError(f"Failed to read IGES file: {path} (status={status})")
    reader.TransferRoots()
    return reader.OneShape()


def _read_cad_file(path: str):
    """Read STEP or IGES based on file extension."""
    ext = Path(path).suffix.lower()
    if ext in (".step", ".stp"):
        return _read_step(path)
    elif ext in (".iges", ".igs"):
        return _read_iges(path)
    else:
        raise ValueError(f"Unsupported file format: {ext}")


def _read_step_named(path: str) -> list[tuple]:
    """Read a STEP file via the XDE layer, returning [(shape, product_name), ...].

    STEP assemblies carry a product name per component (e.g. "fuselage",
    "front_left_motor"). The plain STEPControl_Reader discards these, so parts
    end up anonymous (Part_1..N). This uses pythonocc's XDE helper to recover
    them. Returns [] when no names are available (older STEP, IGES) so the
    caller can fall back to anonymous solid enumeration.
    """
    import contextlib
    import io

    try:
        from OCC.Extend.DataExchange import read_step_file_with_names_colors
    except Exception as exc:  # noqa: BLE001 — helper unavailable in this build
        logger.warning("XDE named-read unavailable (%s); using anonymous parts", exc)
        return []

    try:
        # The helper prints progress to stdout; suppress so it can't corrupt
        # the JSON written to stdout by the CLI path.
        with contextlib.redirect_stdout(io.StringIO()):
            shape_dict = read_step_file_with_names_colors(path)
    except Exception as exc:  # noqa: BLE001 — fall back to anonymous solids
        logger.warning("XDE named read failed (%s); using anonymous parts", exc)
        return []

    named: list[tuple] = []
    for shape, label in shape_dict.items():
        if shape is None or shape.IsNull():
            continue
        if isinstance(label, (tuple, list)):
            name = label[0]
            color = _color_rgb(label[1]) if len(label) > 1 else None
        else:
            name, color = label, None
        name = str(name).strip() if name else ""
        if not name:
            continue
        named.append((shape, name, color))
    return named


def _read_step_coloured(path: str) -> list[tuple]:
    """[(placed shape, part name, colour), ...]: the face-aware reader, without face colours."""
    return [(s, n, c) for s, n, c, _faces in _read_step_coloured_faces(path)]


def _read_step_coloured_faces(path: str) -> list[tuple]:
    """Read a STEP through XDE: [(placed shape, name, colour, face colours), ...], one per leaf.

    ``read_step_file_with_names_colors`` only finds a colour set on the shape's own
    label, so two common layouts came out grey: a colour on an assembly instance or
    the part it refers to (how CadQuery and FreeCAD write part colours), and colours
    on faces only (how KiCad writes every component in a board export). Here a part
    takes the colour of its instance, its referred shape or the nearest coloured
    assembly above it; failing those, its area-weighted dominant face colour. STEP
    colours stay the only source: a part with none is returned with ``None``.

    Each leaf is named after its part: the top-level component it sits under (the
    assembly's own part names), else its own label. Returns [] on any failure so
    the caller falls back to the previous reader.

    ``face colours`` (FORGE-975) is a list with one entry per face of the part, in
    ``_face_index`` order: the colour the STEP gives that face, or the colour of the
    shell or solid it belongs to, else ``None``. It is ``None`` for a part whose
    coloured faces all share one colour, which the part colour already shows. A KiCad
    model is one part coloured face by face (a module's grey shield, black board and
    gold pads); the dominant colour alone painted the whole module grey.
    """
    try:
        from OCC.Core.BRepGProp import brepgprop
        from OCC.Core.GProp import GProp_GProps
        from OCC.Core.Quantity import Quantity_Color
        from OCC.Core.STEPCAFControl import STEPCAFControl_Reader
        from OCC.Core.TDF import TDF_Label, TDF_LabelSequence
        from OCC.Core.TDocStd import TDocStd_Document
        from OCC.Core.TopAbs import TopAbs_FACE
        from OCC.Core.TopExp import TopExp_Explorer
        from OCC.Core.TopLoc import TopLoc_Location
        from OCC.Core.XCAFDoc import (
            XCAFDoc_ColorGen,
            XCAFDoc_ColorSurf,
            XCAFDoc_ColorTool,
            XCAFDoc_DocumentTool,
        )
    except Exception as exc:  # noqa: BLE001 - this build lacks XDE
        logger.warning("XDE colour read unavailable (%s)", exc)
        return []

    try:
        doc = TDocStd_Document("pythonocc-doc")
        reader = STEPCAFControl_Reader()
        reader.SetColorMode(True)
        reader.SetNameMode(True)
        if reader.ReadFile(path) != 1 or not reader.Transfer(doc):
            return []
        shapes = XCAFDoc_DocumentTool.ShapeTool(doc.Main())
        colours = XCAFDoc_DocumentTool.ColorTool(doc.Main())

        def rgb(c) -> tuple[float, float, float]:
            return (c.Red(), c.Green(), c.Blue())

        # This pythonocc build only takes the static form for a label's colour.
        def label_colour(label):
            for kind in (XCAFDoc_ColorSurf, XCAFDoc_ColorGen):
                c = Quantity_Color()
                try:
                    if XCAFDoc_ColorTool.GetColor(label, kind, c):
                        return rgb(c)
                except Exception:  # noqa: BLE001 - no colour readable on this label
                    return None
            return None

        def instance_colour(shape):
            for kind in (XCAFDoc_ColorSurf, XCAFDoc_ColorGen):
                c = Quantity_Color()
                try:
                    if colours.GetInstanceColor(shape, kind, c):
                        return rgb(c)
                except Exception:  # noqa: BLE001
                    return None
            return None

        def face_colour(label):
            """The area-weighted dominant colour of the part's coloured sub-shapes."""
            area: dict[tuple[float, float, float], float] = {}
            subs = TDF_LabelSequence()
            shapes.GetSubShapes(label, subs)
            for i in range(subs.Length()):
                sub = subs.Value(i + 1)
                colour = label_colour(sub)
                if colour is None:
                    continue
                props = GProp_GProps()
                brepgprop.SurfaceProperties(shapes.GetShape(sub), props)
                area[colour] = area.get(colour, 0.0) + props.Mass()
            return max(area, key=area.get) if area else None

        def face_colours(label, shape, base) -> list | None:
            """One colour per face of ``shape`` (``_face_index`` order), or None if all one colour.

            A face takes its own colour, else its shell's or solid's, else ``base`` (the
            part's own colour, which a face colour overrides as STEP intends).
            """
            index = _face_index(shape)
            coloured: list = [base] * index.Size()
            subs = TDF_LabelSequence()
            shapes.GetSubShapes(label, subs)
            # A colour on a solid or shell first, then on single faces, so the face wins.
            entries = []
            for i in range(subs.Length()):
                sub = subs.Value(i + 1)
                colour = label_colour(sub)
                if colour is None:
                    continue
                sub_shape = shapes.GetShape(sub)
                entries.append((sub_shape.ShapeType() == TopAbs_FACE, sub_shape, colour))
            for _is_face, sub_shape, colour in sorted(entries, key=lambda e: e[0]):
                explorer = TopExp_Explorer(sub_shape, TopAbs_FACE)
                while explorer.More():
                    at = index.FindIndex(explorer.Current())
                    if at:
                        coloured[at - 1] = colour
                    explorer.Next()
            distinct = {c for c in coloured if c is not None}
            return coloured if len(distinct) > 1 else None

        def name_of(label) -> str:
            try:
                return str(label.GetLabelName() or "").strip()
            except Exception:  # noqa: BLE001 - an unnamed label
                return ""

        out: list[tuple] = []

        def walk(label, loc, colour, part_name, depth) -> None:
            if shapes.IsAssembly(label):
                comps = TDF_LabelSequence()
                shapes.GetComponents(label, comps)
                for i in range(comps.Length()):
                    comp = comps.Value(i + 1)
                    ref = TDF_Label()
                    if not shapes.GetReferredShape(comp, ref):
                        ref = comp
                    here = (
                        label_colour(comp)
                        or instance_colour(shapes.GetShape(comp))
                        or label_colour(ref)
                        or colour
                    )
                    name = part_name or (name_of(ref) or name_of(comp) if depth == 0 else "")
                    walk(ref, loc.Multiplied(shapes.GetLocation(comp)), here, name, depth + 1)
                return
            shape = shapes.GetShape(label)
            if shape is None or shape.IsNull():
                return
            own = label_colour(label)
            faces = face_colours(label, shape, own)
            colour = own or face_colour(label) or colour
            name = part_name or name_of(label)
            out.append((shape.Moved(loc), name, colour, faces))

        roots = TDF_LabelSequence()
        shapes.GetFreeShapes(roots)
        for i in range(roots.Length()):
            root = roots.Value(i + 1)
            walk(root, TopLoc_Location(), label_colour(root), "", 0)
        return [(s, n, c, f) for s, n, c, f in out if n]
    except Exception as exc:  # noqa: BLE001 - fall back to the previous reader
        logger.warning("XDE colour read failed (%s)", exc)
        return []


def _face_index(shape):
    """The shape's faces, each once, in a fixed order: the order ``face colours`` uses."""
    from OCC.Core.TopAbs import TopAbs_FACE
    from OCC.Core.TopExp import topexp
    from OCC.Core.TopTools import TopTools_IndexedMapOfShape

    index = TopTools_IndexedMapOfShape()
    topexp.MapShapes(shape, TopAbs_FACE, index)
    return index


def _get_sub_shapes(shape):
    """Extract child solids/shells from a compound shape."""
    from OCC.Core.TopAbs import TopAbs_SOLID
    from OCC.Core.TopExp import TopExp_Explorer

    solids = []
    explorer = TopExp_Explorer(shape, TopAbs_SOLID)
    while explorer.More():
        solids.append(explorer.Current())
        explorer.Next()
    return solids


def _tessellate_by_face(shape, deflection: float):
    """Tessellate a shape face by face, in ``_face_index`` order.

    Returns (vertices, triangles, vertex_face) where ``vertex_face[i]`` is the face
    index (0-based) that vertex ``i`` belongs to. Faces share no vertices here, so a
    per-vertex colour never bleeds across a face edge.
    """
    from OCC.Core.BRep import BRep_Tool
    from OCC.Core.BRepMesh import BRepMesh_IncrementalMesh
    from OCC.Core.TopLoc import TopLoc_Location
    from OCC.Core.TopoDS import topods

    BRepMesh_IncrementalMesh(shape, deflection, False, 0.5, True)
    index = _face_index(shape)
    vertices: list = []
    triangles: list = []
    vertex_face: list = []
    for f in range(1, index.Size() + 1):
        loc = TopLoc_Location()
        triangulation = BRep_Tool.Triangulation(topods.Face(index.FindKey(f)), loc)
        if triangulation is None:
            continue
        offset = len(vertices)
        for i in range(1, triangulation.NbNodes() + 1):
            pnt = triangulation.Node(i)
            if not loc.IsIdentity():
                pnt = pnt.Transformed(loc.Transformation())
            vertices.append([pnt.X(), pnt.Y(), pnt.Z()])
            vertex_face.append(f - 1)
        for i in range(1, triangulation.NbTriangles() + 1):
            n1, n2, n3 = triangulation.Triangle(i).Get()
            triangles.append([n1 - 1 + offset, n2 - 1 + offset, n3 - 1 + offset])
    if not vertices:
        return None, None, None
    return (
        np.array(vertices, dtype=np.float32),
        np.array(triangles, dtype=np.int32),
        np.array(vertex_face, dtype=np.int32),
    )


def _face_vertex_colours(vertex_face, face_colours, part_colour) -> np.ndarray:
    """RGBA bytes per vertex: its face's STEP colour, else the part's own colour."""
    fallback = part_colour or (1.0, 1.0, 1.0)
    rgb = np.array([face_colours[f] or fallback for f in vertex_face], dtype=np.float64)
    out = np.empty((len(vertex_face), 4), dtype=np.uint8)
    out[:, :3] = np.round(np.clip(rgb, 0.0, 1.0) * 255).astype(np.uint8)
    out[:, 3] = 255
    return out


def _tessellate(shape, deflection: float):
    """Tessellate a shape and return vertices + faces as numpy arrays."""
    from OCC.Core.BRep import BRep_Tool
    from OCC.Core.BRepMesh import BRepMesh_IncrementalMesh
    from OCC.Core.TopAbs import TopAbs_FACE
    from OCC.Core.TopExp import TopExp_Explorer
    from OCC.Core.TopLoc import TopLoc_Location

    BRepMesh_IncrementalMesh(shape, deflection, False, 0.5, True)

    all_vertices = []
    all_faces = []
    vertex_offset = 0

    explorer = TopExp_Explorer(shape, TopAbs_FACE)
    while explorer.More():
        face = explorer.Current()
        loc = TopLoc_Location()
        triangulation = BRep_Tool.Triangulation(face, loc)

        if triangulation is not None:
            nb_nodes = triangulation.NbNodes()
            nb_tris = triangulation.NbTriangles()

            for i in range(1, nb_nodes + 1):
                pnt = triangulation.Node(i)
                if not loc.IsIdentity():
                    pnt = pnt.Transformed(loc.Transformation())
                all_vertices.append([pnt.X(), pnt.Y(), pnt.Z()])

            for i in range(1, nb_tris + 1):
                tri = triangulation.Triangle(i)
                n1, n2, n3 = tri.Get()
                all_faces.append(
                    [
                        n1 - 1 + vertex_offset,
                        n2 - 1 + vertex_offset,
                        n3 - 1 + vertex_offset,
                    ]
                )

            vertex_offset += nb_nodes

        explorer.Next()

    if not all_vertices:
        return None, None
    return np.array(all_vertices, dtype=np.float32), np.array(all_faces, dtype=np.int32)


def _bounding_box(vertices: np.ndarray) -> dict:
    """Compute axis-aligned bounding box from vertices."""
    bb_min = vertices.min(axis=0).tolist()
    bb_max = vertices.max(axis=0).tolist()
    return {"min": bb_min, "max": bb_max}


def _source_format(path: str) -> str:
    """Determine the source CAD format from file extension."""
    ext = Path(path).suffix.lower()
    if ext in (".step", ".stp"):
        return "STEP-AP242"
    elif ext in (".iges", ".igs"):
        return "IGES"
    return "UNKNOWN"


def convert(input_path: str, quality: str, output_dir: str) -> dict:
    """Convert a STEP/IGES file to GLB + metadata JSON.

    Returns the metadata dict.
    """
    import trimesh

    deflection = QUALITY_TIERS.get(quality, QUALITY_TIERS["standard"])
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    logger.info("Reading CAD file: %s (quality=%s, deflection=%s)", input_path, quality, deflection)

    # Prefer named parts from the STEP product structure; fall back to
    # anonymous solid enumeration (IGES, unnamed STEP, or XDE failure).
    is_step = Path(input_path).suffix.lower() in (".step", ".stp")
    named = (
        _read_step_coloured_faces(input_path) or [(*n, None) for n in _read_step_named(input_path)]
        if is_step
        else []
    )
    if named:
        enumerated = named
        logger.info("Recovered %d named parts from STEP product structure", len(named))
    else:
        root_shape = _read_cad_file(input_path)
        sub_shapes = _get_sub_shapes(root_shape) or [root_shape]
        enumerated = [(shape, f"Part_{i + 1}", None, None) for i, shape in enumerate(sub_shapes)]
        logger.info("Using %d anonymous solid(s)", len(enumerated))

    from trimesh.visual.material import PBRMaterial

    scene = trimesh.Scene()
    parts: list[dict] = []
    materials: list[dict] = []
    total_triangles = 0
    used_names: dict[str, int] = {}
    node_extras: dict[str, dict] = {}

    for idx, (shape, product_name, src_color, face_colours) in enumerate(enumerated):
        vertex_face = None
        if face_colours:
            vertices, faces, vertex_face = _tessellate_by_face(shape, deflection)
        else:
            vertices, faces = _tessellate(shape, deflection)
        if vertices is None or faces is None:
            logger.warning("Skipping empty shape: %s", product_name)
            continue
        # A product name "Base [CMP-base]" carries its component id (the
        # gateway writes it); the part is shown as "Base".
        part_name, component_id = split_product_name(product_name)
        part_name = part_name or product_name

        # Keep node names unique for trimesh/glTF even if products repeat.
        node_name = part_name
        if part_name in used_names:
            used_names[part_name] += 1
            node_name = f"{part_name}_{used_names[part_name]}"
        else:
            used_names[part_name] = 0

        # A face-coloured part keeps its faces' vertices apart (process=False), so
        # merging cannot blend two faces' colours along their shared edge.
        mesh = trimesh.Trimesh(vertices=vertices, faces=faces, process=vertex_face is None)
        mesh.fix_normals()

        # Per-part shading: STEP colours are the source of truth. Apply the
        # model's own colour when present; otherwise leave the mesh's default
        # (no colour is fabricated). The R3F viewer renders the GLB's own
        # materials, so authored colours surface directly.
        rgba: list[int] | None = None
        face_colour_count = 0
        if vertex_face is not None:
            # FORGE-975: the STEP colours this part face by face. Each vertex takes its
            # face's colour (COLOR_0, linear like baseColorFactor), so the module's
            # shield, board and pads keep their own colours in one mesh.
            vertex_colours = _face_vertex_colours(vertex_face, face_colours, src_color)
            mesh.visual = trimesh.visual.ColorVisuals(mesh=mesh, vertex_colors=vertex_colours)
            # The part's listed colour is the face colour covering the most area, so the
            # metadata names a colour the viewer actually shows.
            area: dict[tuple, float] = {}
            for tri, tri_area in zip(faces, mesh.area_faces, strict=True):
                key = tuple(int(v) for v in vertex_colours[tri[0]])
                area[key] = area.get(key, 0.0) + float(tri_area)
            rgba = list(max(area, key=area.get))
            face_colour_count = len({c for c in face_colours if c is not None})
            materials.append(
                {"part": node_name, "baseColorFactor": rgba, "faceColours": face_colour_count}
            )
        elif src_color is not None:
            r, g, b = src_color
            rgba = [int(round(r * 255)), int(round(g * 255)), int(round(b * 255)), 255]
            mesh.visual = trimesh.visual.TextureVisuals(
                material=PBRMaterial(
                    name=node_name,
                    baseColorFactor=rgba,
                    metallicFactor=0.0,
                    roughnessFactor=0.75,
                )
            )
            materials.append({"part": node_name, "baseColorFactor": rgba})
        scene.add_geometry(mesh, node_name=node_name, geom_name=node_name)
        if component_id:
            node_extras[node_name] = {"component_id": component_id, "part_name": part_name}

        total_triangles += len(faces)
        parts.append(
            {
                "name": part_name,
                "meshName": node_name,
                "componentId": component_id,
                "children": [],
                "boundingBox": _bounding_box(vertices),
                "color": rgba,
                "colorSource": (
                    "step-faces"
                    if face_colour_count
                    else ("step" if src_color is not None else "none")
                ),
                "faceColorCount": face_colour_count,
            }
        )

    # Export GLB, then write each part's component id into its node extras
    # (three.js reads them as userData; the viewer selects by them).
    glb_path = out / "model.glb"
    glb_bytes = scene.export(file_type="glb")
    glb_bytes, with_ids = add_node_extras(glb_bytes, node_extras)
    glb_path.write_bytes(glb_bytes)
    file_size = glb_path.stat().st_size
    if node_extras:
        logger.info("Component ids written to %d of %d GLB nodes", with_ids, len(parts))

    metadata = {
        "format": "metaforge-twin-export",
        "schemaVersion": "1.0",
        "sourceFormat": _source_format(input_path),
        "convertedAt": datetime.now(UTC).isoformat(),
        "parts": parts,
        "materials": materials,
        "stats": {
            "triangleCount": total_triangles,
            "fileSize": file_size,
        },
    }

    meta_path = out / "metadata.json"
    meta_path.write_text(json.dumps(metadata, indent=2))

    logger.info(
        "Conversion complete: %d parts, %d triangles, %d bytes",
        len(parts),
        total_triangles,
        file_size,
    )
    return metadata


def main() -> None:
    parser = argparse.ArgumentParser(description="STEP/IGES → GLB converter")
    parser.add_argument("input", help="Path to STEP or IGES file")
    parser.add_argument(
        "--quality",
        choices=list(QUALITY_TIERS.keys()),
        default="standard",
        help="Tessellation quality tier (default: standard)",
    )
    parser.add_argument(
        "--output-dir",
        default="./output",
        help="Directory to write GLB and metadata (default: ./output)",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    try:
        metadata = convert(args.input, args.quality, args.output_dir)
        # Print metadata JSON to stdout for programmatic consumption
        print(json.dumps(metadata))
    except Exception as exc:
        logger.error("Conversion failed: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
