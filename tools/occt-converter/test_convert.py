"""Tests for the OCCT STEP→GLB converter.

These tests verify the converter logic without requiring actual OCCT
installation — they use cadquery (optional) to generate sample STEP
files, or fall back to testing the CLI argument parsing and metadata
schema validation.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

CONVERTER = Path(__file__).parent / "convert.py"


class TestQualityTiers:
    """Verify quality tier configuration."""

    def test_quality_tiers_defined(self):
        from convert import QUALITY_TIERS

        assert "preview" in QUALITY_TIERS
        assert "standard" in QUALITY_TIERS
        assert "fine" in QUALITY_TIERS

    def test_deflection_ordering(self):
        from convert import QUALITY_TIERS

        assert QUALITY_TIERS["preview"] > QUALITY_TIERS["standard"] > QUALITY_TIERS["fine"]


class TestFileTypeDetection:
    """Verify CAD file type detection by extension."""

    def test_step_extensions(self):
        from convert import _read_cad_file

        for ext in (".step", ".stp", ".STEP", ".STP"):
            # Should attempt to read STEP — will fail without OCCT
            # but should NOT raise ValueError for unsupported format
            with pytest.raises((RuntimeError, ImportError)):
                _read_cad_file(f"/fake/model{ext}")

    def test_iges_extensions(self):
        from convert import _read_cad_file

        for ext in (".iges", ".igs"):
            with pytest.raises((RuntimeError, ImportError)):
                _read_cad_file(f"/fake/model{ext}")

    def test_unsupported_extension(self):
        from convert import _read_cad_file

        with pytest.raises(ValueError, match="Unsupported"):
            _read_cad_file("/fake/model.stl")


class TestBoundingBox:
    """Verify bounding box computation."""

    def test_bounding_box(self):
        import numpy as np
        from convert import _bounding_box

        verts = np.array(
            [
                [0, 0, 0],
                [1, 2, 3],
                [-1, -2, -3],
            ],
            dtype=np.float32,
        )

        bb = _bounding_box(verts)
        assert bb["min"] == pytest.approx([-1, -2, -3])
        assert bb["max"] == pytest.approx([1, 2, 3])


class TestMetadataSchema:
    """Verify metadata JSON structure."""

    def test_metadata_has_required_fields(self):
        """Ensure metadata dict follows the expected schema."""
        metadata = {
            "parts": [
                {
                    "name": "Part_1",
                    "meshName": "mesh_0",
                    "children": [],
                    "boundingBox": {"min": [0, 0, 0], "max": [1, 1, 1]},
                }
            ],
            "materials": [],
            "stats": {"triangleCount": 12, "fileSize": 1024},
        }

        assert "parts" in metadata
        assert "stats" in metadata
        assert isinstance(metadata["parts"], list)
        assert metadata["parts"][0]["meshName"] == "mesh_0"
        assert metadata["stats"]["triangleCount"] == 12


class TestSourceFormat:
    """Verify source format detection from file extension."""

    def test_step_format(self):
        from convert import _source_format

        assert _source_format("/some/file.step") == "STEP-AP242"
        assert _source_format("/some/file.stp") == "STEP-AP242"
        assert _source_format("/some/file.STEP") == "STEP-AP242"
        assert _source_format("/some/file.STP") == "STEP-AP242"

    def test_iges_format(self):
        from convert import _source_format

        assert _source_format("/some/file.iges") == "IGES"
        assert _source_format("/some/file.igs") == "IGES"

    def test_unknown_format(self):
        from convert import _source_format

        assert _source_format("/some/file.stl") == "UNKNOWN"


class TestMetadataVersioningFields:
    """Verify format, schemaVersion, sourceFormat, and convertedAt fields."""

    def _make_metadata_sample(self) -> dict:
        """Build a metadata dict mimicking what convert() produces."""
        from datetime import UTC

        from convert import _source_format

        return {
            "format": "metaforge-twin-export",
            "schemaVersion": "1.0",
            "sourceFormat": _source_format("/model.step"),
            "convertedAt": datetime.now(UTC).isoformat(),
            "parts": [],
            "materials": [],
            "stats": {"triangleCount": 0, "fileSize": 0},
        }

    def test_format_field(self):
        meta = self._make_metadata_sample()
        assert meta["format"] == "metaforge-twin-export"

    def test_schema_version_field(self):
        meta = self._make_metadata_sample()
        assert meta["schemaVersion"] == "1.0"

    def test_source_format_field(self):
        meta = self._make_metadata_sample()
        assert meta["sourceFormat"] == "STEP-AP242"

    def test_converted_at_is_iso8601(self):
        meta = self._make_metadata_sample()
        # Should parse without error
        parsed = datetime.fromisoformat(meta["convertedAt"])
        assert parsed is not None

    def test_converted_at_is_utc(self):
        meta = self._make_metadata_sample()
        parsed = datetime.fromisoformat(meta["convertedAt"])
        assert parsed.tzinfo is not None


class TestNamedPartReading:
    """Verify XDE named-part recovery degrades gracefully."""

    def test_named_read_falls_back_on_bad_input(self):
        """Without OCCT (CI) or on an unreadable path, the helper must return
        [] rather than raise, so convert() falls back to anonymous solids."""
        from convert import _read_step_named

        assert _read_step_named("/fake/missing.step") == []


class TestPartShading:
    """STEP colours are the source of truth — honoured verbatim, none fabricated."""

    class _C:
        def __init__(self, r, g, b):
            self._r, self._g, self._b = r, g, b

        def Red(self):
            return self._r

        def Green(self):
            return self._g

        def Blue(self):
            return self._b

    def test_color_rgb_none_when_no_color_object(self):
        from convert import _color_rgb

        assert _color_rgb(None) is None

    def test_color_rgb_honours_step_color_verbatim(self):
        """Any defined colour — including grays — is returned as-is, not dropped."""
        from convert import _color_rgb

        assert _color_rgb(self._C(0.1, 0.2, 0.9)) == pytest.approx((0.1, 0.2, 0.9))
        assert _color_rgb(self._C(0.5, 0.5, 0.5)) == pytest.approx((0.5, 0.5, 0.5))
        assert _color_rgb(self._C(0.0, 0.0, 0.0)) == pytest.approx((0.0, 0.0, 0.0))

    def test_color_rgb_none_on_non_color_object(self):
        from convert import _color_rgb

        assert _color_rgb(object()) is None


class TestColorizeMaterialMap:
    """The material/role colour heuristic used when baking colours into STEP."""

    def test_known_materials_map_to_distinct_colors(self):
        from colorize import material_color

        battery = material_color("battery_pack")
        motor = material_color("front_left_motor")
        prop = material_color("rear_right_prop")
        lens = material_color("lens_main")
        assert None not in (battery, motor, prop, lens)
        assert len({battery, motor, prop, lens}) == 4  # all distinct

    def test_match_is_case_insensitive_and_substring(self):
        from colorize import material_color

        assert material_color("FrontLeft_MOTOR_01") == material_color("motor")

    def test_unknown_part_left_uncoloured(self):
        from colorize import material_color

        assert material_color("mystery_widget") is None

    def test_colors_in_unit_range(self):
        from colorize import material_color

        for name in ("battery", "prop", "lens", "fuselage", "main_pcb"):
            r, g, b = material_color(name)
            assert all(0.0 <= v <= 1.0 for v in (r, g, b))


class TestCLIArgs:
    """Test command-line argument parsing."""

    def test_cli_help(self):
        result = subprocess.run(
            [sys.executable, str(CONVERTER), "--help"],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0
        assert "--quality" in result.stdout
        assert "--output-dir" in result.stdout


class TestColourChain:
    """FORGE-517: table RGB -> STEP COLOUR_RGB (sRGB) -> GLB baseColorFactor
    (linear, per the glTF spec) -> viewer output (sRGB) must round-trip, so a
    0.87 table value displays as about 0.87.

    The sample STEP carries the birch plywood table colour (0.87, 0.74, 0.54).
    OCCT reads STEP colours as sRGB and hands back linear values, so the GLB
    factor is ~0.73 for 0.87; that is the CORRECT glTF value, not a darkening.
    Needs pythonocc + trimesh (the converter image); skipped elsewhere.
    """

    TABLE_SRGB = (0.87, 0.74, 0.54)

    @staticmethod
    def _linear_to_srgb(c: float) -> float:
        return 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055

    def test_step_colour_survives_to_displayed_srgb(self, tmp_path):
        pytest.importorskip("OCC")
        trimesh = pytest.importorskip("trimesh")
        from convert import convert

        sample = Path(__file__).parent / "samples" / "birch_box.step"
        convert(str(sample), "standard", str(tmp_path))
        scene = trimesh.load(str(tmp_path / "model.glb"))
        factor = next(iter(scene.geometry.values())).visual.material.baseColorFactor
        linear = [c / 255.0 for c in factor[:3]]
        # the glTF factor is linear: darker than the sRGB table value
        assert linear[0] < self.TABLE_SRGB[0] - 0.05
        displayed = [self._linear_to_srgb(c) for c in linear]
        for got, want in zip(displayed, self.TABLE_SRGB, strict=True):
            assert got == pytest.approx(want, abs=0.01)


class TestStepColours:
    """A part keeps the colour its STEP gives it, wherever XDE stores it (needs pythonocc)."""

    def test_face_and_solid_colours_reach_the_parts(self, tmp_path: Path) -> None:
        pytest.importorskip("OCC.Core.STEPCAFControl")
        cq = pytest.importorskip("cadquery")
        sys.path.insert(0, str(CONVERTER.parent))
        from convert import _read_step_coloured

        assy = cq.Assembly()
        assy.add(cq.Workplane().box(10, 10, 2), name="case", color=cq.Color(0.28, 0.29, 0.32))
        assy.add(
            cq.Workplane().box(4, 4, 4).translate((20, 0, 0)),
            name="part",
            color=cq.Color(0.1, 0.6, 0.2),
        )
        path = tmp_path / "pair.step"
        assy.save(str(path))
        found = {name: colour for _shape, name, colour in _read_step_coloured(str(path))}
        assert set(found) == {"case", "part"}
        assert all(colour is not None for colour in found.values())
        assert tuple(round(c, 2) for c in found["part"]) == (0.1, 0.6, 0.2)


class TestFaceColours:
    """FORGE-975: a part coloured face by face keeps each face's colour (needs pythonocc).

    A KiCad model is one part whose faces carry the colours (a module's shield, board
    and pads). The converter used to paint the whole part its dominant colour.
    """

    @staticmethod
    def _write_face_coloured_box(path: Path) -> None:
        """A 10 mm box: solid coloured grey, then two faces red and blue (face colours win)."""
        from OCC.Core.BRepPrimAPI import BRepPrimAPI_MakeBox
        from OCC.Core.Quantity import Quantity_Color, Quantity_TOC_RGB
        from OCC.Core.STEPCAFControl import STEPCAFControl_Writer
        from OCC.Core.STEPControl import STEPControl_AsIs
        from OCC.Core.TDocStd import TDocStd_Document
        from OCC.Core.TopAbs import TopAbs_FACE
        from OCC.Core.TopExp import TopExp_Explorer
        from OCC.Core.XCAFDoc import XCAFDoc_ColorSurf, XCAFDoc_DocumentTool

        doc = TDocStd_Document("pythonocc-doc")
        shapes = XCAFDoc_DocumentTool.ShapeTool(doc.Main())
        colours = XCAFDoc_DocumentTool.ColorTool(doc.Main())
        box = BRepPrimAPI_MakeBox(10.0, 10.0, 10.0).Shape()
        label = shapes.AddShape(box, False)  # XCAF labels it "SOLID", which the reader keeps
        colours.SetColor(label, Quantity_Color(0.5, 0.5, 0.5, Quantity_TOC_RGB), XCAFDoc_ColorSurf)
        explorer = TopExp_Explorer(box, TopAbs_FACE)
        for rgb in ((1.0, 0.0, 0.0), (0.0, 0.0, 1.0)):
            face_label = shapes.AddSubShape(label, explorer.Current())
            colours.SetColor(face_label, Quantity_Color(*rgb, Quantity_TOC_RGB), XCAFDoc_ColorSurf)
            explorer.Next()
        writer = STEPCAFControl_Writer()
        writer.SetColorMode(True)
        writer.SetNameMode(True)
        writer.Transfer(doc, STEPControl_AsIs)
        writer.Write(str(path))

    def test_reader_returns_a_colour_per_face(self, tmp_path: Path) -> None:
        pytest.importorskip("OCC.Core.STEPCAFControl")
        sys.path.insert(0, str(CONVERTER.parent))
        from convert import _read_step_coloured_faces

        path = tmp_path / "faces.step"
        self._write_face_coloured_box(path)
        parts = _read_step_coloured_faces(str(path))
        assert len(parts) == 1
        _shape, _name, _colour, faces = parts[0]
        assert faces is not None and len(faces) == 6
        distinct = {tuple(round(c, 2) for c in f) for f in faces if f is not None}
        assert len(distinct) == 3  # the two face colours and the solid's, on the other four faces

    def test_converted_mesh_keeps_each_face_colour(self, tmp_path: Path) -> None:
        pytest.importorskip("OCC.Core.STEPCAFControl")
        trimesh = pytest.importorskip("trimesh")
        np = pytest.importorskip("numpy")
        sys.path.insert(0, str(CONVERTER.parent))
        from convert import convert

        path = tmp_path / "faces.step"
        self._write_face_coloured_box(path)
        meta = convert(str(path), "standard", str(tmp_path / "out"))
        part = meta["parts"][0]
        assert part["colorSource"] == "step-faces"
        assert part["faceColorCount"] == 3
        mesh = next(iter(trimesh.load(str(tmp_path / "out" / "model.glb")).geometry.values()))
        assert mesh.visual.kind == "vertex"
        colours = {tuple(c[:3]) for c in np.unique(mesh.visual.vertex_colors, axis=0)}
        assert len(colours) == 3
        # pure red and blue survive (linear 1.0 and 0.0 are the same in sRGB)
        assert (255, 0, 0) in colours and (0, 0, 255) in colours
        # four faces keep the solid's colour, so it covers the most area and is the part's colour
        assert tuple(part["color"][:3]) not in {(255, 0, 0), (0, 0, 255)}

    def test_single_colour_part_keeps_its_material(self, tmp_path: Path) -> None:
        """A part with one colour still gets a plain material, not vertex colours."""
        pytest.importorskip("OCC")
        trimesh = pytest.importorskip("trimesh")
        from convert import convert

        sample = Path(__file__).parent / "samples" / "birch_box.step"
        meta = convert(str(sample), "standard", str(tmp_path))
        assert meta["parts"][0]["faceColorCount"] == 0
        mesh = next(iter(trimesh.load(str(tmp_path / "model.glb")).geometry.values()))
        assert mesh.visual.kind != "vertex"
