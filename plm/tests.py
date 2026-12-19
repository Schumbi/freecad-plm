import json
import struct
import sys
import types
from datetime import date, timedelta
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from zipfile import ZipFile, ZipInfo

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from .auth import create_api_token
from .cad_files import validate_project_file_upload
from .fcstd import fcstd_with_plm_revision, validate_fcstd_upload
from .fcstd_signature import fcstd_document_signature
from .models import (
    Annotation,
    ApiToken,
    AuditEvent,
    Checkout,
    CheckoutFileAddition,
    ExportJob,
    ManufacturingFile,
    ManufacturingMachine,
    ManufacturingRun,
    ManufacturingRunAttachment,
    Part,
    Project,
    ProjectSnapshot,
    ProjectSnapshotEntry,
    Revision,
    RevisionArtifact,
)
from .permissions import (
    can_edit_revision_notes,
    ROLE_ADMIN,
    ROLE_EDITOR,
    ROLE_READER,
    can_release_revision,
    can_upload_revision,
)
from .services import (
    PLMRevisionConflict,
    checkout_snapshot_name,
    create_checkout,
    create_manufacturing_file_from_upload,
    create_revision_from_upload,
    create_snapshot_with_replaced_external_revision,
    import_project_snapshot,
    next_revision_code,
    obsolete_revision,
    release_revision,
    search_plm,
    snapshot_base_name,
    sync_slicer_project_from_upload,
)
from .freecadcmd import (
    FREECADCMD_SCRIPT,
    PREVIEW_GENERATOR_VERSION,
    PNG_VIEW_NAMES,
    create_export_job,
    export_job_stale_seconds,
    freecadcmd_command,
    process_export_job,
    process_queued_export_jobs,
    recover_stale_export_jobs,
    stage_revision_inputs,
    with_flatpak_worker_options,
)
from .mesh_preview import render_stl_views


FREECAD_DOCUMENT_XML = """
    <Document SchemaVersion="4" ProgramVersion="1.1R1" FileVersion="1">
        <Properties Count="4">
            <Property name="Label" type="App::PropertyString">
                <String value="Testteil aus FreeCAD"/>
            </Property>
            <Property name="License" type="App::PropertyString">
                <String value="CC-BY"/>
            </Property>
                    <Property name="CreatedBy" type="App::PropertyString">
                        <String value="Ralf Warmuth"/>
                    </Property>
                    <Property name="Id" type="App::PropertyString">
                        <String value="FC-P-123"/>
                    </Property>
                    <Property name="PLMRevision" type="App::PropertyString">
                        <String value="R0001"/>
                    </Property>
                    <Property name="Uid" type="App::PropertyUUID">
                        <Uuid value="11111111-2222-3333-4444-555555555555"/>
            </Property>
        </Properties>
    </Document>
"""

STEP_DATA = b"""ISO-10303-21;
HEADER;
FILE_DESCRIPTION(('test'),'2;1');
ENDSEC;
DATA;
#1=CARTESIAN_POINT('',(0.,0.,0.));
ENDSEC;
END-ISO-10303-21;
"""

ASCII_STL_DATA = b"""solid test
facet normal 0 0 1
  outer loop
    vertex 0 0 0
    vertex 1 0 0
    vertex 0 1 0
  endloop
endfacet
endsolid test
"""


def write_zip_member(archive, name, content):
    info = ZipInfo(name)
    info.date_time = (2026, 1, 1, 0, 0, 0)
    archive.writestr(info, content)


def replace_zip_member(data, member_name, transform):
    buffer = BytesIO()
    with ZipFile(BytesIO(data)) as source, ZipFile(buffer, "w") as target:
        for info in source.infolist():
            content = source.read(info.filename)
            if info.filename == member_name:
                content = transform(content)
            write_zip_member(target, info.filename, content)
    return buffer.getvalue()


def make_zip_upload(name="part.FCStd", members=None):
    members = members or {
        "Document.xml": FREECAD_DOCUMENT_XML,
    }
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for member_name, content in members.items():
            write_zip_member(archive, member_name, content)
    return SimpleUploadedFile(name, buffer.getvalue())


def make_step_upload(name="part.step"):
    return SimpleUploadedFile(name, STEP_DATA)


def make_stl_upload(name="part.stl"):
    return SimpleUploadedFile(name, ASCII_STL_DATA)


class UploadWithoutReportedSize(BytesIO):
    def __init__(self, name, data):
        super().__init__(data)
        self.name = name

    def chunks(self, chunk_size=64 * 1024):
        self.seek(0)
        while True:
            chunk = self.read(chunk_size)
            if not chunk:
                break
            yield chunk
        self.seek(0)


MINIMAL_3MF_MODEL = """<?xml version="1.0" encoding="UTF-8"?>
<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter">
  <resources>
    <object id="1" type="model">
      <mesh>
        <vertices>
          <vertex x="0" y="0" z="0" />
          <vertex x="1" y="0" z="0" />
          <vertex x="0" y="1" z="0" />
        </vertices>
        <triangles><triangle v1="0" v2="1" v3="2" /></triangles>
      </mesh>
    </object>
  </resources>
  <build><item objectid="1" /></build>
</model>"""


def make_3mf_upload(name="plate.3mf", members=None):
    members = members or {
        "3D/3dmodel.model": MINIMAL_3MF_MODEL,
        "Metadata/project_settings.config": """
            printer_model = Bambu Lab X1C
            print_settings_id = 0.20mm Standard @BBL X1C
            filament_type = PETG
            filament_vendor = Bambu Lab
            nozzle_diameter = 0.4
            layer_height = 0.2
        """,
        "Metadata/thumbnail.png": b"\x89PNG\r\n\x1a\n",
    }
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for member_name, content in members.items():
            write_zip_member(archive, member_name, content)
    return SimpleUploadedFile(name, buffer.getvalue())


def make_bambu_json_3mf_upload(name="bambu.3mf"):
    return make_3mf_upload(
        name=name,
        members={
            "3D/3dmodel.model": "<model unit=\"millimeter\"></model>",
            "Metadata/project_settings.config": json.dumps(
                {
                    "printer_model": "Bambu Lab A1",
                    "print_settings_id": "0.08mm Extra Fine @BBL A1",
                    "filament_type": ["PLA", "PLA", "ABS"],
                    "filament_vendor": ["SUNLU", "Bambu Lab", "Bambu Lab"],
                    "nozzle_diameter": ["0.4"],
                    "layer_height": "0.08",
                }
            ),
            "Metadata/slice_info.config": """
                <?xml version="1.0" encoding="UTF-8"?>
                <config>
                  <header>
                    <header_item key="X-BBL-Client-Type" value="slicer"/>
                    <header_item key="X-BBL-Client-Version" value="02.07.01.57"/>
                  </header>
                </config>
            """,
            "Metadata/plate_1.json": json.dumps(
                {
                    "nozzle_diameter": 0.4,
                    "layer_height": 0.2,
                    "bed_type": "hot_plate",
                }
            ),
            "Metadata/plate_1.png": b"\x89PNG\r\n\x1a\n",
        },
    )


def freecad_document_xml(label, freecad_id="", object_type="PartDesign::Body", xlinks=None):
    xlinks = xlinks or []
    xlink_xml = "\n".join(
        f'<XLink file="{file_name}" name="{name}"/>' for file_name, name in xlinks
    )
    return f"""
        <Document SchemaVersion="4" ProgramVersion="1.1R1" FileVersion="1">
            <Properties Count="2">
                <Property name="Label" type="App::PropertyString">
                    <String value="{label}"/>
                </Property>
                <Property name="Id" type="App::PropertyString">
                    <String value="{freecad_id}"/>
                </Property>
            </Properties>
            <Objects Count="1">
                <Object type="{object_type}" name="{label}" id="1" />
            </Objects>
            <ObjectData Count="1">
                <Object name="{label}">
                    <Properties Count="1">
                        <Property name="LinkedObject" type="App::PropertyXLink">
                            {xlink_xml}
                        </Property>
                    </Properties>
                </Object>
            </ObjectData>
        </Document>
    """


def make_fcstd_bytes(label, freecad_id="", object_type="PartDesign::Body", xlinks=None):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        write_zip_member(
            archive,
            "Document.xml",
            freecad_document_xml(label, freecad_id, object_type, xlinks),
        )
    return buffer.getvalue()


def make_project_zip_upload(name="project.zip", members=None):
    members = members or {
        "Chip.FCStd": make_fcstd_bytes("Chip", object_type="App::VarSet"),
        "Box.FCStd": make_fcstd_bytes("Box", xlinks=[("Chip.FCStd", "VarSet")]),
        "Deckel.FCStd": make_fcstd_bytes(
            "Deckel",
            xlinks=[("Chip.FCStd", "VarSet")],
        ),
        "Druck.FCStd": make_fcstd_bytes(
            "Druck",
            object_type="Assembly::AssemblyObject",
            xlinks=[("Box.FCStd", "Body"), ("Deckel.FCStd", "Body")],
        ),
        "Zusammenbau.FCStd": make_fcstd_bytes(
            "Zusammenbau",
            object_type="Assembly::AssemblyObject",
            xlinks=[("Box.FCStd", "Body"), ("Deckel.FCStd", "Body")],
        ),
    }
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for member_name, content in members.items():
            write_zip_member(archive, member_name, content)
    return SimpleUploadedFile(name, buffer.getvalue())


def fcstd_upload_from_bytes(data, name="part.FCStd"):
    return SimpleUploadedFile(name, data)


def noisy_fcstd_bytes(data, plm_revision="R0099"):
    updated = fcstd_with_plm_revision(data, plm_revision)
    buffer = BytesIO()
    with ZipFile(BytesIO(updated)) as source, ZipFile(buffer, "w") as target:
        for info in source.infolist():
            content = source.read(info.filename)
            if info.filename == "Document.xml":
                content = content.replace(
                    b"<Document",
                    b'<Document status="1" stamp="2" Touched="1"',
                    1,
                )
            write_zip_member(target, info.filename, content)
        write_zip_member(target, "GuiDocument.xml", "<GuiDocument><Camera /></GuiDocument>")
        write_zip_member(target, "Body.brp", b"rewritten-cache")
    return buffer.getvalue()


def colored_fcstd_bytes(data, packed_color, *, modern=False, camera="default", member="ShapeAppearance"):
    buffer = BytesIO()
    if modern:
        prop = f'<Property name="ShapeAppearance"><MaterialList file="{member}" version="3"/></Property>'
    else:
        prop = f'<Property name="ShapeColor"><PropertyColor value="{packed_color}"/></Property>'
    gui = f'<GuiDocument camera="{camera}"><ViewProvider name="Body"><Properties>{prop}</Properties></ViewProvider></GuiDocument>'
    with ZipFile(BytesIO(data)) as source, ZipFile(buffer, "w") as target:
        for info in source.infolist():
            if info.filename not in {"GuiDocument.xml", member}:
                target.writestr(info, source.read(info.filename))
        target.writestr("GuiDocument.xml", gui)
        if modern:
            target.writestr(member, struct.pack("<IIIIIff", 1, 0x555555ff, packed_color, 0x888888ff, 0xff, 0.9, 0.0))
    return buffer.getvalue()


def freecad_build_migration_bytes():
    legacy_xml = """
        <Document ProgramVersion="1.1R44874 (Git)">
            <ObjectData>
                <Object name="Sketch001">
                    <Properties Count="2">
                        <Property name="AttacherEngine" type="App::PropertyEnumeration">
                            <Integer value="0" CustomEnum="true" />
                            <CustomEnumList count="4">
                                <Enum value="Engine 3D" />
                                <Enum value="Engine Plane" />
                                <Enum value="Engine Line" />
                                <Enum value="Engine Point" />
                            </CustomEnumList>
                        </Property>
                        <Property name="AttacherType" type="App::PropertyString">
                            <String value="Attacher::AttachEnginePlane" />
                        </Property>
                    </Properties>
                </Object>
            </ObjectData>
        </Document>
    """
    migrated_xml = legacy_xml.replace(
        'ProgramVersion="1.1R44874 (Git)"',
        'ProgramVersion="1.1R44987 (Git)"',
    ).replace(
        '<Integer value="0" CustomEnum="true" />',
        '<Integer value="1" CustomEnum="true" />',
    ).replace(
        '<Properties Count="2">',
        """
        <Properties Count="3">
            <Property name="FuzzyTolerance" type="App::PropertyLength">
                <Float value="-1.0000000000000000" />
            </Property>
        """,
    )
    return (
        make_zip_upload(members={"Document.xml": legacy_xml}).read(),
        make_zip_upload(members={"Document.xml": migrated_xml}).read(),
    )


class SnapshotNamingTests(SimpleTestCase):
    def test_snapshot_base_name_strips_checkout_suffixes(self):
        self.assertEqual(
            snapshot_base_name(
                "Sommerrodelbahn-Chipbox - Checkout 1 - Checkout 2 - Checkout 3"
            ),
            "Sommerrodelbahn-Chipbox",
        )

    def test_snapshot_base_name_strips_v_suffixes(self):
        self.assertEqual(
            snapshot_base_name("Arbeitsstand - V4 - V7"),
            "Arbeitsstand",
        )

    def test_checkout_snapshot_name_uses_v_prefix(self):
        self.assertEqual(
            checkout_snapshot_name("Sommerrodelbahn-Chipbox - Checkout 8", 9),
            "Sommerrodelbahn-Chipbox - V9",
        )


class FcstdValidationTests(SimpleTestCase):
    def test_accepts_fcstd_zip_and_returns_metadata(self):
        upload = make_zip_upload(
            members={
                "Document.xml": FREECAD_DOCUMENT_XML,
                "GuiDocument.xml": "<GuiDocument />",
            },
        )

        metadata = validate_fcstd_upload(upload)

        self.assertEqual(metadata["original_filename"], "part.FCStd")
        self.assertEqual(metadata["zip_member_count"], 2)
        self.assertTrue(metadata["has_document_xml"])
        self.assertTrue(metadata["has_gui_document_xml"])
        self.assertEqual(
            metadata["freecad_document"]["properties"]["Label"],
            "Testteil aus FreeCAD",
        )
        self.assertEqual(
            metadata["freecad_document"]["properties"]["License"],
            "CC-BY",
        )
        self.assertEqual(
            metadata["freecad_document"]["properties"]["Id"],
            "FC-P-123",
        )
        self.assertEqual(
            metadata["freecad_document"]["properties"]["PLMRevision"],
            "R0001",
        )
        self.assertEqual(metadata["freecad_document"]["program_version"], "1.1R1")
        self.assertEqual(len(metadata["sha256"]), 64)
        self.assertEqual(
            len(metadata["technical_signature"]["document_xml_sha256"]),
            64,
        )
        self.assertEqual(metadata["technical_signature"]["rules_version"], 4)
        self.assertGreater(metadata["size_bytes"], 0)

    @override_settings(PLM_MAX_FCSTD_UPLOAD_BYTES=32)
    def test_rejects_fcstd_upload_above_size_budget(self):
        upload = SimpleUploadedFile("part.FCStd", b"x" * 64)

        with self.assertRaises(ValidationError) as context:
            validate_fcstd_upload(upload)

        self.assertIn("Upload-Budget", str(context.exception))

    @override_settings(PLM_MAX_ZIP_MEMBERS=1)
    def test_rejects_fcstd_upload_with_too_many_zip_members(self):
        upload = make_zip_upload(
            members={
                "Document.xml": FREECAD_DOCUMENT_XML,
                "GuiDocument.xml": "<GuiDocument />",
            },
        )

        with self.assertRaises(ValidationError) as context:
            validate_fcstd_upload(upload)

        self.assertIn("zu viele ZIP-Mitglieder", str(context.exception))

    def test_rejects_fcstd_upload_with_dangerous_xml(self):
        upload = make_zip_upload(
            members={
                "Document.xml": """<!DOCTYPE foo [
                    <!ENTITY xxe SYSTEM "file:///etc/passwd">
                ]>
                <Document />""",
            },
        )

        with self.assertRaises(ValidationError) as context:
            validate_fcstd_upload(upload)

        self.assertIn("Document.xml konnte nicht gelesen werden", str(context.exception))

    def test_technical_signature_ignores_gui_plm_revision_and_brep_cache(self):
        base = make_fcstd_bytes("Druck", xlinks=[("Box.FCStd", "Body")])
        noisy = noisy_fcstd_bytes(base)

        self.assertEqual(
            fcstd_document_signature(base),
            fcstd_document_signature(noisy),
        )

    def test_technical_signature_detects_colors_but_ignores_camera_and_material_filenames(self):
        data = make_zip_upload().read()
        for modern in (False, True):
            with self.subTest(modern=modern):
                red = colored_fcstd_bytes(data, 0xff0000ff, modern=modern)
                blue = colored_fcstd_bytes(data, 0x0000ffff, modern=modern)
                camera = colored_fcstd_bytes(data, 0xff0000ff, modern=modern, camera="rotated", member="ShapeAppearance7")
                self.assertNotEqual(fcstd_document_signature(red), fcstd_document_signature(blue))
                self.assertEqual(fcstd_document_signature(red), fcstd_document_signature(camera))

    def test_technical_signature_ignores_checkout_path_rewrites(self):
        base = make_zip_upload(
            members={
                "Document.xml": """
                    <Document>
                        <ObjectData>
                            <Object name="Bill_of_Materials">
                                <Properties>
                                    <Property name="cells">
                                        <Cells>
                                            <Cell address="D2" content="'/home/ralf/FreeCAD-PLM/localhost-8000/CB/checkout-2/files/Box.FCStd" />
                                        </Cells>
                                    </Property>
                                </Properties>
                            </Object>
                        </ObjectData>
                    </Document>
                """,
            }
        ).read()
        rewritten = replace_zip_member(
            base,
            "Document.xml",
            lambda content: content.replace(
                b"checkout-2/files/Box.FCStd",
                b"checkout-3/files/Box.FCStd",
            ),
        )

        self.assertEqual(
            fcstd_document_signature(base),
            fcstd_document_signature(rewritten),
        )

    def test_technical_signature_ignores_tiny_placement_rounding_noise(self):
        base = make_zip_upload(
            members={
                "Document.xml": """
                    <Document>
                        <ObjectData>
                            <Object name="Body_Deckel">
                                <Properties>
                                    <Property name="Placement">
                                        <PropertyPlacement
                                            Px="0.0000000000045562"
                                            Py="-0.0000000000000167"
                                            Pz="26.6250000000000000"
                                            Q3="1.0000000000000000" />
                                    </Property>
                                </Properties>
                            </Object>
                        </ObjectData>
                    </Document>
                """,
            }
        ).read()
        rewritten = replace_zip_member(
            base,
            "Document.xml",
            lambda content: content.replace(
                b"0.0000000000045562",
                b"0.0000000000045567",
            ).replace(
                b"-0.0000000000000167",
                b"-0.0000000000000191",
            ),
        )

        self.assertEqual(
            fcstd_document_signature(base),
            fcstd_document_signature(rewritten),
        )

    def test_technical_signature_ignores_freecad_build_migration(self):
        legacy, migrated = freecad_build_migration_bytes()

        self.assertEqual(
            fcstd_document_signature(legacy),
            fcstd_document_signature(migrated),
        )

    def test_technical_signature_detects_non_default_fuzzy_tolerance(self):
        _legacy, migrated = freecad_build_migration_bytes()
        changed = replace_zip_member(
            migrated,
            "Document.xml",
            lambda content: content.replace(
                b"-1.0000000000000000",
                b"0.0100000000000000",
            ),
        )

        self.assertNotEqual(
            fcstd_document_signature(migrated),
            fcstd_document_signature(changed),
        )

    def test_technical_signature_detects_attacher_type_change(self):
        _legacy, migrated = freecad_build_migration_bytes()
        changed = replace_zip_member(
            migrated,
            "Document.xml",
            lambda content: content.replace(
                b"Attacher::AttachEnginePlane",
                b"Attacher::AttachEngine3D",
            ),
        )

        self.assertNotEqual(
            fcstd_document_signature(migrated),
            fcstd_document_signature(changed),
        )

    def test_technical_signature_changes_for_model_relevant_document_xml(self):
        base = make_fcstd_bytes("Druck")
        changed = make_fcstd_bytes("Druck geaendert")

        self.assertNotEqual(
            fcstd_document_signature(base),
            fcstd_document_signature(changed),
        )

    def test_can_set_plm_revision_in_document_xml(self):
        upload = make_zip_upload(members={"Document.xml": "<Document />"})

        updated = fcstd_with_plm_revision(upload.read(), "R0007")
        metadata = validate_fcstd_upload(SimpleUploadedFile("part.FCStd", updated))

        self.assertEqual(
            metadata["freecad_document"]["properties"]["PLMRevision"],
            "R0007",
        )

    def test_rejects_wrong_extension(self):
        upload = make_zip_upload(name="part.zip")

        with self.assertRaises(ValidationError):
            validate_fcstd_upload(upload)

    def test_rejects_non_zip_fcstd(self):
        upload = SimpleUploadedFile("part.FCStd", b"not a zip")

        with self.assertRaises(ValidationError):
            validate_fcstd_upload(upload)

    def test_rejects_empty_fcstd(self):
        upload = SimpleUploadedFile("part.FCStd", b"")

        with self.assertRaises(ValidationError):
            validate_fcstd_upload(upload)


class ProjectFileValidationTests(SimpleTestCase):
    def test_accepts_step_and_stp(self):
        for filename in ("part.step", "part.stp", "PART.STEP"):
            metadata = validate_project_file_upload(make_step_upload(filename))

            self.assertEqual(metadata["file_format"], "step")
            self.assertEqual(metadata["original_filename"], filename)
            self.assertEqual(metadata["size_bytes"], len(STEP_DATA))
            self.assertEqual(len(metadata["sha256"]), 64)

    def test_accepts_ascii_stl(self):
        metadata = validate_project_file_upload(make_stl_upload())

        self.assertEqual(metadata["file_format"], "stl")
        self.assertEqual(metadata["size_bytes"], len(ASCII_STL_DATA))

    def test_rejects_invalid_step_and_stl(self):
        for filename in ("part.step", "part.stl"):
            with self.subTest(filename=filename), self.assertRaises(ValidationError):
                validate_project_file_upload(SimpleUploadedFile(filename, b"invalid"))

    def test_rejects_unsupported_project_file(self):
        with self.assertRaises(ValidationError):
            validate_project_file_upload(SimpleUploadedFile("part.obj", b"object"))


class RevisionUploadServiceTests(TestCase):
    def setUp(self):
        self.media_root = TemporaryDirectory()
        self.settings_override = override_settings(MEDIA_ROOT=self.media_root.name)
        self.settings_override.enable()

        self.user = get_user_model().objects.create_user(
            username="editor",
            password="test",
        )
        self.project = Project.objects.create(code="PRJ", name="Projekt")
        self.part = Part.objects.create(
            project=self.project,
            number="P-001",
            name="Testteil",
        )

    def tearDown(self):
        self.settings_override.disable()
        self.media_root.cleanup()

    def create_stored_revision(self, revision_code):
        return Revision.objects.create(
            part=self.part,
            revision_code=revision_code,
            file=f"{revision_code or 'invalid'}.FCStd",
            original_filename=f"{revision_code or 'invalid'}.FCStd",
            sha256=f"{Revision.objects.count():064d}",
            size_bytes=1,
            created_by=self.user,
        )

    def test_next_revision_code_starts_at_r0001(self):
        self.assertEqual(next_revision_code(self.part), "R0001")

    def test_next_revision_code_uses_four_digit_format(self):
        self.create_stored_revision("R0009")

        self.assertEqual(next_revision_code(self.part), "R0010")

    def test_next_revision_code_increments_from_highest_existing_code(self):
        self.create_stored_revision("R0001")
        self.create_stored_revision("R0002")

        self.assertEqual(next_revision_code(self.part), "R0003")

    def test_next_revision_code_does_not_reuse_gaps(self):
        self.create_stored_revision("R0001")
        self.create_stored_revision("R0003")

        self.assertEqual(next_revision_code(self.part), "R0004")

    def test_next_revision_code_ignores_invalid_existing_codes(self):
        for code in ["A0009", "R001", "R0000", "R10000", "R12A4", "R-001", ""]:
            self.create_stored_revision(code)
        self.create_stored_revision("R0002")

        self.assertEqual(next_revision_code(self.part), "R0003")

    def test_create_revision_from_upload_stores_revision_metadata_and_audit(self):
        upload = make_zip_upload(
            members={
                "Document.xml": FREECAD_DOCUMENT_XML,
                "GuiDocument.xml": "<GuiDocument />",
            },
        )

        revision = create_revision_from_upload(self.part, upload, self.user)

        self.assertEqual(revision.revision_code, "R0001")
        self.assertEqual(revision.status, Revision.Status.DRAFT)
        self.assertEqual(revision.original_filename, "part.FCStd")
        self.assertEqual(len(revision.sha256), 64)
        self.assertGreater(revision.size_bytes, 0)
        self.assertEqual(revision.extracted_metadata["zip_member_count"], 2)
        self.assertTrue(revision.extracted_metadata["has_document_xml"])
        self.assertEqual(
            revision.extracted_metadata["freecad_document"]["properties"]["Label"],
            "Testteil aus FreeCAD",
        )
        self.assertEqual(
            revision.extracted_metadata["freecad_document"]["properties"]["License"],
            "CC-BY",
        )
        self.assertEqual(
            revision.extracted_metadata["freecad_document"]["properties"]["Id"],
            "FC-P-123",
        )
        self.assertTrue(revision.file.storage.exists(revision.file.name))
        self.assertEqual(AuditEvent.objects.count(), 1)

    def test_create_step_revision_without_fcstd_revision_property(self):
        revision = create_revision_from_upload(self.part, make_step_upload(), self.user)

        self.assertEqual(revision.revision_code, "R0001")
        self.assertEqual(revision.file_format, Revision.FileFormat.STEP)
        self.assertEqual(revision.original_filename, "part.step")
        self.assertEqual(revision.extracted_metadata["file_format"], "step")
        self.assertNotIn("freecad_document", revision.extracted_metadata)

    def test_create_stl_revision_without_fcstd_revision_property(self):
        revision = create_revision_from_upload(self.part, make_stl_upload(), self.user)

        self.assertEqual(revision.revision_code, "R0001")
        self.assertEqual(revision.file_format, Revision.FileFormat.STL)
        self.assertEqual(revision.original_filename, "part.stl")
        self.assertEqual(revision.extracted_metadata["file_format"], "stl")

    def test_step_revision_cannot_be_checked_out_as_editable_root(self):
        revision = create_revision_from_upload(self.part, make_step_upload(), self.user)

        with self.assertRaisesRegex(ValidationError, "Nur FreeCAD-Revisionen"):
            create_checkout(revision, self.user)

    def test_fcstd_revision_can_replace_external_file_in_new_snapshot(self):
        external_revision = create_revision_from_upload(
            self.part,
            make_step_upload("Bracket.step"),
            self.user,
        )
        other_part = Part.objects.create(
            project=self.project,
            number="P-002",
            name="Other",
        )
        other_revision = create_revision_from_upload(
            other_part,
            make_zip_upload("Other.FCStd"),
            self.user,
            normalize_plm_revision=True,
        )
        source = ProjectSnapshot.objects.create(
            project=self.project,
            name="Lieferstand",
            created_by=self.user,
        )
        ProjectSnapshotEntry.objects.create(
            snapshot=source,
            path="vendor/Bracket.step",
            revision=external_revision,
        )
        ProjectSnapshotEntry.objects.create(
            snapshot=source,
            path="Other.FCStd",
            revision=other_revision,
        )
        fcstd_revision = create_revision_from_upload(
            self.part,
            make_zip_upload(
                "Bracket.FCStd",
                members={
                    "Document.xml": FREECAD_DOCUMENT_XML.replace("R0001", "R0002")
                },
            ),
            self.user,
        )

        replacement = create_snapshot_with_replaced_external_revision(
            source,
            self.part,
            fcstd_revision,
            self.user,
        )

        self.assertEqual(replacement.name, "Lieferstand - R0002")
        self.assertEqual(
            source.entries.get(path="vendor/Bracket.step").revision_id,
            external_revision.id,
        )
        self.assertEqual(
            replacement.entries.get(path="vendor/Bracket.FCStd").revision_id,
            fcstd_revision.id,
        )
        self.assertEqual(
            replacement.entries.get(path="Other.FCStd").revision_id,
            other_revision.id,
        )

    def test_create_revision_from_upload_increments_revision_code(self):
        create_revision_from_upload(self.part, make_zip_upload(), self.user)

        revision = create_revision_from_upload(
            self.part,
            make_zip_upload(
                members={
                    "Document.xml": """
                        <Document changed="yes">
                            <Properties Count="1">
                                <Property name="PLMRevision" type="App::PropertyString">
                                    <String value="R0002"/>
                                </Property>
                            </Properties>
                        </Document>
                    """,
                }
            ),
            self.user,
        )

        self.assertEqual(revision.revision_code, "R0002")

    def test_missing_plm_revision_raises_conflict_without_normalization(self):
        upload = make_zip_upload(members={"Document.xml": "<Document />"})

        with self.assertRaises(PLMRevisionConflict) as context:
            create_revision_from_upload(self.part, upload, self.user)

        self.assertEqual(context.exception.expected, "R0001")
        self.assertEqual(context.exception.actual, "")
        self.assertFalse(Revision.objects.exists())

    def test_normalization_adds_plm_revision_and_audits_original_hash(self):
        upload = make_zip_upload(members={"Document.xml": "<Document />"})
        original_hash = validate_fcstd_upload(upload)["sha256"]

        revision = create_revision_from_upload(
            self.part,
            upload,
            self.user,
            normalize_plm_revision=True,
        )

        stored_metadata = validate_fcstd_upload(revision.file)
        self.assertEqual(
            stored_metadata["freecad_document"]["properties"]["PLMRevision"],
            "R0001",
        )
        self.assertNotEqual(revision.sha256, original_hash)
        self.assertTrue(revision.extracted_metadata["plm_revision"]["normalized"])
        self.assertEqual(
            revision.extracted_metadata["plm_revision"]["original_upload_sha256"],
            original_hash,
        )
        self.assertEqual(
            AuditEvent.objects.get().metadata["plm_revision"]["original_upload_sha256"],
            original_hash,
        )

    def test_wrong_plm_revision_raises_conflict(self):
        upload = make_zip_upload(
            members={
                "Document.xml": """
                    <Document>
                        <Properties Count="1">
                            <Property name="PLMRevision" type="App::PropertyString">
                                <String value="R0099"/>
                            </Property>
                        </Properties>
                    </Document>
                """,
            }
        )

        with self.assertRaises(PLMRevisionConflict) as context:
            create_revision_from_upload(self.part, upload, self.user)

        self.assertEqual(context.exception.expected, "R0001")
        self.assertEqual(context.exception.actual, "R0099")

    def test_duplicate_file_for_same_part_is_rejected(self):
        create_revision_from_upload(self.part, make_zip_upload(), self.user)

        with self.assertRaises(ValidationError):
            create_revision_from_upload(self.part, make_zip_upload(), self.user)

        self.assertEqual(Revision.objects.count(), 1)

    def test_invalid_upload_does_not_create_revision(self):
        upload = SimpleUploadedFile("part.FCStd", b"not a zip")

        with self.assertRaises(ValidationError):
            create_revision_from_upload(self.part, upload, self.user)

        self.assertFalse(Revision.objects.exists())
        self.assertFalse(AuditEvent.objects.exists())

    def test_import_project_snapshot_creates_entries_and_revisions(self):
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload("Sommerrodelbahn-Chipbox.zip"),
            self.user,
        )

        self.assertEqual(snapshot.name, "Sommerrodelbahn-Chipbox")
        self.assertEqual(snapshot.entries.count(), 5)
        self.assertEqual(Revision.objects.count(), 5)
        self.assertEqual(Part.objects.get(name="Chip").number, "P-002")
        self.assertEqual(Part.objects.get(name="Box").number, "P-003")
        self.assertEqual(Part.objects.get(name="Deckel").number, "P-004")
        self.assertEqual(Part.objects.get(name="Druck").number, "A-001")
        self.assertEqual(Part.objects.get(name="Zusammenbau").number, "A-002")
        self.assertEqual(Part.objects.get(name="Chip").category, Part.Category.PART)
        druck = Part.objects.get(name="Druck")
        self.assertEqual(druck.category, Part.Category.ASSEMBLY)
        druck_revision = druck.revisions.get()
        self.assertEqual(
            druck_revision.extracted_metadata["freecad_document"]["document_kind"],
            "assembly",
        )
        self.assertEqual(
            {
                reference["file"]
                for reference in druck_revision.extracted_metadata["freecad_document"][
                    "references"
                ]
            },
            {"Box.FCStd", "Deckel.FCStd"},
        )

    def test_import_project_snapshot_accepts_step_and_stl_files(self):
        root = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload("vendor-files.zip", members={"vendor/Bracket.step": STEP_DATA, "mesh/Handle.stl": ASCII_STL_DATA}),
            self.user,
            dependency_revision_id=root.pk,
        )
        self.assertEqual(snapshot.entries.count(), 3)
        self.assertEqual(set(Revision.objects.values_list("file_format", flat=True)), {"fcstd", "step", "stl"})
        self.assertEqual(snapshot.entries.filter(dependency_root_path=root.original_filename).count(), 2)

    def test_import_project_snapshot_reuses_unchanged_revision(self):
        first = import_project_snapshot(
            self.project,
            make_project_zip_upload("first.zip"),
            self.user,
        )
        second = import_project_snapshot(
            self.project,
            make_project_zip_upload("second.zip"),
            self.user,
        )

        self.assertEqual(first.entries.count(), 5)
        self.assertEqual(second.entries.count(), 5)
        self.assertEqual(Revision.objects.count(), 5)
        self.assertEqual(second.import_summary["created_revisions"], 0)
        self.assertEqual(second.import_summary["reused_revisions"], 5)

    def test_import_project_snapshot_uses_freecad_id_as_part_number(self):
        import_project_snapshot(
            self.project,
            make_project_zip_upload(
                "identified.zip",
                members={
                    "Box.FCStd": make_fcstd_bytes(
                        "Box",
                        freecad_id="FC-BOX-001",
                    ),
                    "Druck.FCStd": make_fcstd_bytes(
                        "Druck",
                        freecad_id="ASM-DRUCK-001",
                        object_type="Assembly::AssemblyObject",
                    ),
                },
            ),
            self.user,
        )

        self.assertEqual(Part.objects.get(name="Box").number, "FC-BOX-001")
        self.assertEqual(Part.objects.get(name="Druck").number, "ASM-DRUCK-001")

    def test_import_project_snapshot_numbers_parts_and_assemblies_separately(self):
        project = Project.objects.create(code="EMPTY", name="Leeres Projekt")

        import_project_snapshot(
            project,
            make_project_zip_upload(
                "mixed.zip",
                members={
                    "Box.FCStd": make_fcstd_bytes("Box"),
                    "Deckel.FCStd": make_fcstd_bytes("Deckel"),
                    "Druck.FCStd": make_fcstd_bytes(
                        "Druck",
                        object_type="Assembly::AssemblyObject",
                    ),
                },
            ),
            self.user,
        )

        self.assertEqual(project.parts.get(name="Box").number, "P-001")
        self.assertEqual(project.parts.get(name="Deckel").number, "P-002")
        self.assertEqual(project.parts.get(name="Druck").number, "A-001")

    def test_import_project_snapshot_creates_revision_for_changed_member_only(self):
        import_project_snapshot(
            self.project,
            make_project_zip_upload("first.zip"),
            self.user,
        )
        changed_box = make_fcstd_bytes("Box geaendert")

        second = import_project_snapshot(
            self.project,
            make_project_zip_upload(
                "second.zip",
                members={
                    "Chip.FCStd": make_fcstd_bytes("Chip", object_type="App::VarSet"),
                    "Box.FCStd": changed_box,
                    "Deckel.FCStd": make_fcstd_bytes(
                        "Deckel",
                        xlinks=[("Chip.FCStd", "VarSet")],
                    ),
                    "Druck.FCStd": make_fcstd_bytes(
                        "Druck",
                        object_type="Assembly::AssemblyObject",
                        xlinks=[("Box.FCStd", "Body"), ("Deckel.FCStd", "Body")],
                    ),
                    "Zusammenbau.FCStd": make_fcstd_bytes(
                        "Zusammenbau",
                        object_type="Assembly::AssemblyObject",
                        xlinks=[("Box.FCStd", "Body"), ("Deckel.FCStd", "Body")],
                    ),
                },
            ),
            self.user,
        )

        self.assertEqual(Revision.objects.count(), 6)
        self.assertEqual(Part.objects.get(name="Box").revisions.count(), 2)
        self.assertEqual(
            second.entries.get(path="Box.FCStd").revision.revision_code,
            "R0002",
        )
        self.assertEqual(
            second.entries.get(path="Chip.FCStd").revision.revision_code,
            "R0001",
        )
        self.assertEqual(second.import_summary["created_revisions"], 1)
        self.assertEqual(second.import_summary["reused_revisions"], 4)

    @override_settings(PLM_MAX_ZIP_MEMBERS=1)
    def test_import_project_snapshot_rejects_zip_with_too_many_members(self):
        with self.assertRaises(ValidationError) as context:
            import_project_snapshot(
                self.project,
                make_project_zip_upload(),
                self.user,
            )

        self.assertIn("zu viele ZIP-Mitglieder", str(context.exception))

    def test_import_project_snapshot_rejects_zip_above_size_budget_without_size_attribute(self):
        data = make_project_zip_upload().read()
        upload = UploadWithoutReportedSize("project.zip", data)

        with override_settings(PLM_MAX_PROJECT_ZIP_BYTES=len(data) - 1):
            with self.assertRaises(ValidationError) as context:
                import_project_snapshot(self.project, upload, self.user)

        self.assertIn("Upload-Budget", str(context.exception))

    def test_release_revision_sets_status_timestamp_and_audit(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        AuditEvent.objects.all().delete()

        release_revision(revision, self.user)

        revision.refresh_from_db()
        self.assertEqual(revision.status, Revision.Status.RELEASED)
        self.assertIsNotNone(revision.released_at)
        self.assertEqual(
            AuditEvent.objects.get().action,
            AuditEvent.Action.REVISION_RELEASED,
        )

    def test_release_revision_rejects_already_released_revision(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        release_revision(revision, self.user)

        with self.assertRaises(ValidationError):
            release_revision(revision, self.user)

    def test_obsolete_revision_sets_status_and_audit(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        release_revision(revision, self.user)
        AuditEvent.objects.all().delete()

        obsolete_revision(revision, self.user)

        revision.refresh_from_db()
        self.assertEqual(revision.status, Revision.Status.OBSOLETE)
        self.assertEqual(
            AuditEvent.objects.get().action,
            AuditEvent.Action.REVISION_OBSOLETED,
        )

    def test_obsolete_revision_rejects_draft(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)

        with self.assertRaises(ValidationError):
            obsolete_revision(revision, self.user)

    def test_obsolete_revision_rejects_already_obsolete(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        release_revision(revision, self.user)
        obsolete_revision(revision, self.user)

        with self.assertRaises(ValidationError):
            obsolete_revision(revision, self.user)


class RevisionUploadViewTests(TestCase):
    def setUp(self):
        self.media_root = TemporaryDirectory()
        self.settings_override = override_settings(MEDIA_ROOT=self.media_root.name)
        self.settings_override.enable()

        self.user = get_user_model().objects.create_user(
            username="viewer",
            password="test",
            is_superuser=True,
        )
        self.project = Project.objects.create(code="PRJ", name="Projekt")
        self.part = Part.objects.create(
            project=self.project,
            number="P-001",
            name="Testteil",
        )

    def tearDown(self):
        self.settings_override.disable()
        self.media_root.cleanup()

    def create_second_revision(self):
        return create_revision_from_upload(
            self.part,
            make_zip_upload(
                members={
                    "Document.xml": FREECAD_DOCUMENT_XML.replace(
                        "Testteil aus FreeCAD",
                        "Testteil geaendert",
                    )
                }
            ),
            self.user,
            normalize_plm_revision=True,
        )

    def create_png_artifacts(self, revision):
        for view_name in PNG_VIEW_NAMES:
            content = b"\x89PNG\r\n\x1a\n"
            RevisionArtifact.objects.create(
                revision=revision,
                artifact_type=RevisionArtifact.ArtifactType.PNG,
                view_name=view_name,
                file=ContentFile(content, name=f"{revision.revision_code}-{view_name}.png"),
                original_filename=f"{revision.revision_code}-{view_name}.png",
                sha256=f"{revision.id:032d}{len(view_name):032d}",
                size_bytes=len(content),
                metadata={"preview_generator_version": PREVIEW_GENERATOR_VERSION},
            )

    def create_viewer_3mf_artifact(self, revision):
        content = b"3MF preview data"
        return RevisionArtifact.objects.create(
            revision=revision,
            artifact_type=RevisionArtifact.ArtifactType.THREEMF,
            view_name="viewer-preview",
            file=ContentFile(content, name="preview.3mf"),
            original_filename="preview.3mf",
            sha256="b" * 64,
            size_bytes=len(content),
            metadata={"preview_generator_version": PREVIEW_GENERATOR_VERSION},
        )

    def create_external_snapshot(self):
        revision = create_revision_from_upload(
            self.part,
            make_step_upload("Bracket.step"),
            self.user,
        )
        snapshot = ProjectSnapshot.objects.create(
            project=self.project,
            name="Lieferstand",
            created_by=self.user,
        )
        ProjectSnapshotEntry.objects.create(
            snapshot=snapshot,
            path="vendor/Bracket.step",
            revision=revision,
        )
        return snapshot

    def test_project_list_requires_login(self):
        response = self.client.get(reverse("plm:project_list"))

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("plm:login"), response["Location"])

    def test_login_uses_plm_page_and_redirects_to_webui(self):
        response = self.client.get(reverse("plm:login"))

        self.assertContains(response, "FreeCAD-PLM")
        # Der technische Admin-Link erscheint nur fuer Staff-Nutzer.
        self.assertNotContains(response, "Technische Administration")
        self.assertContains(response, "plm/icons/favicon.ico")
        self.assertContains(response, "plm/icons/apple-touch-icon.png")

        response = self.client.post(
            reverse("plm:login"),
            {
                "username": self.user.username,
                "password": "test",
            },
        )

        self.assertRedirects(response, reverse("plm:project_list"))

    def test_logged_in_user_can_logout_from_topbar(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("plm:project_list"))

        self.assertContains(response, self.user.username)
        self.assertContains(response, "Abmelden")
        self.assertContains(response, reverse("plm:logout"))
        self.assertContains(response, "plm/icons/favicon-32.png")

        response = self.client.post(reverse("plm:logout"))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("plm:login"))
        response = self.client.get(reverse("plm:project_list"))
        self.assertIn(reverse("plm:login"), response["Location"])

    def test_part_detail_shows_upload_form(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("plm:part_detail", args=[self.part.id]))

        self.assertContains(response, "Neue Revision hochladen")
        self.assertContains(response, "Neue Revision anlegen")
        self.assertContains(response, "Die Revisionsnummer wird automatisch fortgeführt")
        self.assertContains(response, "data-cad-file-guide")

    def test_part_detail_collapses_older_revisions_by_revision_number(self):
        older = Revision.objects.create(
            part=self.part, revision_code="R0001", file="older.FCStd",
            original_filename="older.FCStd", sha256="1" * 64,
            size_bytes=1, created_by=self.user,
        )
        current = Revision.objects.create(
            part=self.part, revision_code="R0002", file="current.FCStd",
            original_filename="current.FCStd", sha256="2" * 64,
            size_bytes=1, created_by=self.user,
        )
        Revision.objects.filter(pk=older.pk).update(created_at=current.created_at + timedelta(days=1))
        self.client.force_login(self.user)

        response = self.client.get(reverse("plm:part_detail", args=[self.part.id]))

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        # AP-B4: H2 "Aktuelle Revision" entfernt, nur noch H3 in der Liste
        self.assertNotIn("Aktuelle Revision", html)
        self.assertIn("Revisionen (1)", html)
        self.assertLess(html.index(f'id="revision-{current.id}"'), html.index('id="older-revisions"'))
        self.assertGreater(html.index(f'id="revision-{older.id}"'), html.index('id="older-revisions"'))
        self.assertIn('id="older-revisions"', html)
        self.assertNotIn('id="older-revisions" open', html)
        project_response = self.client.get(reverse("plm:project_detail", args=[self.project.id]))
        self.assertEqual(project_response.context["parts"][0].latest_revision.id, current.id)

    def test_part_detail_offers_external_snapshot_as_optional_replacement(self):
        snapshot = self.create_external_snapshot()
        self.client.force_login(self.user)

        response = self.client.get(reverse("plm:part_detail", args=[self.part.id]))

        self.assertContains(response, "Optional in Projektstand übernehmen")
        self.assertContains(response, "Der bestehende Stand bleibt erhalten")
        self.assertContains(response, "data-snapshot-toggle")
        self.assertContains(response, f'value="{snapshot.id}"')

    def test_project_detail_explains_snapshot_import_formats(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("plm:project_detail", args=[self.project.id]))

        self.assertContains(response, "Ordnerstruktur als Projektstand übernehmen")
        self.assertContains(response, "STEP- und STL-Dateien werden einer FreeCAD-Datei")
        self.assertContains(response, "Projektstand importieren")

    def test_fcstd_upload_option_creates_new_replacement_snapshot(self):
        source = self.create_external_snapshot()
        self.client.force_login(self.user)
        upload = make_zip_upload(
            "Bracket.FCStd",
            members={
                "Document.xml": FREECAD_DOCUMENT_XML.replace("R0001", "R0002")
            },
        )

        response = self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {"file": upload, "target_snapshot": source.id},
        )

        revision = self.part.revisions.get(revision_code="R0002")
        replacement = ProjectSnapshot.objects.exclude(id=source.id).get()
        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        self.assertEqual(replacement.entries.count(), 1)
        self.assertEqual(
            replacement.entries.get(path="vendor/Bracket.FCStd").revision_id,
            revision.id,
        )
        self.assertEqual(
            source.entries.get(path="vendor/Bracket.step").revision.file_format,
            Revision.FileFormat.STEP,
        )

    def test_fcstd_upload_without_option_keeps_snapshot_list_unchanged(self):
        source = self.create_external_snapshot()
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {
                "file": make_zip_upload(
                    "Bracket.FCStd",
                    members={
                        "Document.xml": FREECAD_DOCUMENT_XML.replace("R0001", "R0002")
                    },
                )
            },
        )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        self.assertEqual(list(ProjectSnapshot.objects.all()), [source])

    def test_part_detail_shows_freecad_annotations_with_status_and_target(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        Annotation.objects.create(
            project=self.project,
            part=self.part,
            revision=revision,
            object_name="Body",
            subelement="Face12",
            text="Kante beim nächsten Check-in abrunden.",
            status=Annotation.Status.OPEN,
            created_by=self.user,
        )
        Annotation.objects.create(
            project=self.project,
            part=self.part,
            text="Druckprobe abgeschlossen.",
            status=Annotation.Status.RESOLVED,
            created_by=self.user,
        )
        self.client.force_login(self.user)

        response = self.client.get(reverse("plm:part_detail", args=[self.part.id]))

        self.assertContains(response, "FreeCAD-Anmerkungen")
        self.assertContains(response, "1 offen · 2 gesamt")
        self.assertContains(response, "Kante beim nächsten Check-in abrunden.")
        self.assertContains(response, "Offen")
        self.assertContains(response, revision.revision_code)
        self.assertContains(response, "Body")
        self.assertContains(response, "Face12")
        self.assertContains(response, "Druckprobe abgeschlossen.")
        self.assertContains(response, "Erledigt")
        self.assertContains(response, "Teilübergreifend")

    def test_part_detail_does_not_show_annotations_from_other_parts(self):
        other_part = Part.objects.create(
            project=self.project,
            number="P-002",
            name="Anderes Teil",
        )
        Annotation.objects.create(
            project=self.project,
            part=other_part,
            text="Gehört nicht zu P-001.",
            created_by=self.user,
        )
        self.client.force_login(self.user)

        response = self.client.get(reverse("plm:part_detail", args=[self.part.id]))

        self.assertNotContains(response, "Gehört nicht zu P-001.")
        self.assertContains(response, "Noch keine FreeCAD-Anmerkungen vorhanden.")

    def test_part_detail_shows_freecad_metadata(self):
        create_revision_from_upload(self.part, make_zip_upload(), self.user)
        self.client.force_login(self.user)

        response = self.client.get(reverse("plm:part_detail", args=[self.part.id]))

        self.assertContains(response, "Testteil aus FreeCAD")
        self.assertContains(response, "CC-BY")
        self.assertContains(response, "1.1R1")

    def test_part_detail_shows_3d_viewer_buttons(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        RevisionArtifact.objects.create(
            revision=revision,
            artifact_type=RevisionArtifact.ArtifactType.STL,
            file=ContentFile(b"solid model\nendsolid model\n", name="artifact.stl"),
            original_filename="artifact.stl",
            sha256="c" * 64,
            size_bytes=25,
        )
        create_manufacturing_file_from_upload(
            revision=revision,
            uploaded_file=make_3mf_upload(),
            uploaded_by=self.user,
            label="Slicer-Datei",
        )
        self.client.force_login(self.user)

        response = self.client.get(reverse("plm:part_detail", args=[self.part.id]))

        self.assertContains(response, "3D anzeigen")
        self.assertContains(response, "Kanten hervorheben")
        self.assertContains(response, 'id="model-viewer-edges"')
        self.assertContains(response, reverse("plm:revision_viewer_source", args=[revision.id]))
        self.assertContains(response, reverse("plm:create_revision_viewer_preview", args=[revision.id]))
        self.assertContains(response, reverse("plm:revision_viewer_status", args=[revision.id]))
        artifact = RevisionArtifact.objects.get(original_filename="artifact.stl")
        self.assertContains(response, reverse("plm:artifact_viewer_source", args=[artifact.id]))
        manufacturing_file = ManufacturingFile.objects.get()
        self.assertContains(
            response,
            reverse("plm:manufacturing_file_viewer_source", args=[manufacturing_file.id]),
        )

    def test_upload_revision_creates_revision(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {"file": make_zip_upload()},
        )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        revision = Revision.objects.get()
        self.assertEqual(revision.revision_code, "R0001")
        self.assertEqual(revision.created_by, self.user)
        self.assertEqual(
            set(revision.export_jobs.values_list("job_type", flat=True)),
            {ExportJob.JobType.INSPECT, ExportJob.JobType.PNG_VIEWS},
        )
        self.assertEqual(AuditEvent.objects.count(), 3)

    def test_upload_step_revision_prepares_freecadcmd_jobs(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {"file": make_step_upload()},
        )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        revision = Revision.objects.get()
        self.assertEqual(revision.file_format, Revision.FileFormat.STEP)
        self.assertEqual(
            set(revision.export_jobs.values_list("job_type", flat=True)),
            {ExportJob.JobType.INSPECT, ExportJob.JobType.PNG_VIEWS},
        )

    def test_upload_stl_revision_is_immediately_available_in_viewer(self):
        self.client.force_login(self.user)
        self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {"file": make_stl_upload()},
        )
        revision = Revision.objects.get()

        status = self.client.get(reverse("plm:revision_viewer_status", args=[revision.id]))
        source = self.client.get(reverse("plm:revision_viewer_source", args=[revision.id]))
        try:
            self.assertEqual(status.json()["status"], "ready")
            self.assertEqual(source.status_code, 200)
            self.assertEqual(source["Content-Type"], "model/stl")
        finally:
            source.close()

    def test_duplicate_upload_shows_error_and_creates_no_new_revision(self):
        self.client.force_login(self.user)
        self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {"file": make_zip_upload()},
        )

        response = self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {"file": make_zip_upload()},
        )

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "bereits hochgeladen", status_code=400)
        self.assertEqual(Revision.objects.count(), 1)

    def test_invalid_upload_shows_error_and_creates_no_revision(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {"file": SimpleUploadedFile("part.FCStd", b"not a zip")},
        )

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "gueltiges ZIP-Archiv", status_code=400)
        self.assertFalse(Revision.objects.exists())
        self.assertFalse(AuditEvent.objects.exists())

    def test_missing_plm_revision_shows_confirmation_page(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {"file": make_zip_upload(members={"Document.xml": "<Document />"})},
        )

        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "PLMRevision prüfen", status_code=409)
        self.assertContains(response, "R0001", status_code=409)
        self.assertContains(response, "keine PLMRevision", status_code=409)
        self.assertFalse(Revision.objects.exists())

    def test_pending_plm_revision_upload_can_be_discarded(self):
        self.client.force_login(self.user)
        self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {"file": make_zip_upload(members={"Document.xml": "<Document />"})},
        )

        response = self.client.post(
            reverse("plm:confirm_revision_upload", args=[self.part.id]),
            {"action": "discard"},
        )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        self.assertFalse(Revision.objects.exists())

    def test_pending_plm_revision_upload_can_be_normalized(self):
        self.client.force_login(self.user)
        self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {"file": make_zip_upload(members={"Document.xml": "<Document />"})},
        )

        response = self.client.post(
            reverse("plm:confirm_revision_upload", args=[self.part.id]),
            {"action": "normalize"},
        )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        revision = Revision.objects.get()
        metadata = validate_fcstd_upload(revision.file)
        self.assertEqual(
            metadata["freecad_document"]["properties"]["PLMRevision"],
            "R0001",
        )
        self.assertTrue(revision.extracted_metadata["plm_revision"]["normalized"])
        self.assertEqual(revision.export_jobs.count(), 2)

    def test_pending_normalization_keeps_optional_snapshot_replacement(self):
        source = self.create_external_snapshot()
        self.client.force_login(self.user)

        conflict_response = self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {
                "file": make_zip_upload(
                    "Bracket.FCStd",
                    members={"Document.xml": "<Document />"},
                ),
                "target_snapshot": source.id,
            },
        )
        response = self.client.post(
            reverse("plm:confirm_revision_upload", args=[self.part.id]),
            {"action": "normalize"},
        )

        self.assertContains(conflict_response, "Lieferstand", status_code=409)
        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        revision = self.part.revisions.get(revision_code="R0002")
        replacement = ProjectSnapshot.objects.exclude(id=source.id).get()
        self.assertEqual(
            replacement.entries.get(path="vendor/Bracket.FCStd").revision_id,
            revision.id,
        )

    def test_external_upload_cannot_replace_external_snapshot_entry(self):
        source = self.create_external_snapshot()
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {"file": make_stl_upload("Bracket.stl"), "target_snapshot": source.id},
        )

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "Nur eine neue FCStd-Revision", status_code=400)
        self.assertEqual(self.part.revisions.count(), 1)
        self.assertEqual(ProjectSnapshot.objects.count(), 1)

    def test_download_revision_requires_login(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)

        response = self.client.get(reverse("plm:download_revision", args=[revision.id]))

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("plm:login"), response["Location"])

    def test_download_revision_returns_file_and_audits_download(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        AuditEvent.objects.all().delete()

        response = self.client.get(reverse("plm:download_revision", args=[revision.id]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Disposition"],
            'attachment; filename="part.FCStd"',
        )
        self.assertEqual(
            AuditEvent.objects.get().action,
            AuditEvent.Action.REVISION_DOWNLOADED,
        )
        response.close()

    def test_png_views_button_processes_job_immediately(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)

        def mark_succeeded(job):
            job.status = ExportJob.Status.SUCCEEDED
            job.save(update_fields=["status", "updated_at"])
            return job

        with (
            override_settings(PROCESS_EXPORT_JOBS_INLINE=True),
            patch("plm.views.revisions.process_export_job", side_effect=mark_succeeded) as process,
        ):
            response = self.client.post(
                reverse("plm:create_revision_png_job", args=[revision.id])
            )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        job = ExportJob.objects.get()
        self.assertEqual(job.job_type, ExportJob.JobType.PNG_VIEWS)
        self.assertEqual(job.status, ExportJob.Status.SUCCEEDED)
        process.assert_called_once_with(job)

    def test_png_views_button_only_queues_job_when_inline_processing_is_disabled(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)

        with (
            override_settings(PROCESS_EXPORT_JOBS_INLINE=False),
            patch("plm.views.revisions.process_export_job") as process,
        ):
            response = self.client.post(
                reverse("plm:create_revision_png_job", args=[revision.id])
            )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        job = ExportJob.objects.get()
        self.assertEqual(job.job_type, ExportJob.JobType.PNG_VIEWS)
        self.assertEqual(job.status, ExportJob.Status.QUEUED)
        process.assert_not_called()

    def test_viewer_preview_button_uses_png_preview_pipeline(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)

        with patch("plm.views.revisions.ensure_revision_viewer_preview", return_value="queued") as ensure:
            response = self.client.post(
                reverse("plm:create_revision_viewer_preview", args=[revision.id])
            )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        ensure.assert_called_once_with(revision, self.user)

    def test_viewer_preview_ajax_returns_status_payload(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)

        with patch("plm.views.revisions.ensure_revision_viewer_preview", return_value="queued"):
            response = self.client.post(
                reverse("plm:create_revision_viewer_preview", args=[revision.id]),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "missing")
        self.assertIn("message", response.json())

    def test_legacy_viewer_preview_is_regenerated_on_demand(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        content = b"solid legacy\nendsolid legacy\n"
        RevisionArtifact.objects.create(
            revision=revision,
            artifact_type=RevisionArtifact.ArtifactType.STL,
            view_name="viewer-preview",
            file=ContentFile(content, name="legacy.stl"),
            original_filename="legacy.stl",
            sha256="f" * 64,
            size_bytes=len(content),
            metadata={},
        )

        with override_settings(PROCESS_EXPORT_JOBS_INLINE=False):
            response = self.client.post(
                reverse("plm:create_revision_viewer_preview", args=[revision.id]),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], ExportJob.Status.QUEUED)
        self.assertTrue(
            ExportJob.objects.filter(
                revision=revision,
                job_type=ExportJob.JobType.VIEWER,
                status=ExportJob.Status.QUEUED,
            ).exists()
        )

    def test_viewer_status_reports_ready_preview(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        self.create_viewer_3mf_artifact(revision)

        response = self.client.get(reverse("plm:revision_viewer_status", args=[revision.id]))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "ready")
        self.assertEqual(
            payload["source_url"],
            reverse("plm:revision_viewer_source", args=[revision.id]),
        )

    def test_previous_viewer_preview_is_served_while_current_is_queued(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        self.create_viewer_3mf_artifact(revision)
        artifact = revision.artifacts.get(view_name="viewer-preview")
        artifact.metadata["preview_generator_version"] = 4
        artifact.save(update_fields=["metadata"])
        response = self.client.get(reverse("plm:revision_viewer_source", args=[revision.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-PLM-Viewer-Refresh-Required"], "1")
        response.close()
        with override_settings(PROCESS_EXPORT_JOBS_INLINE=False):
            queued = self.client.post(reverse("plm:create_revision_viewer_preview", args=[revision.id]), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(queued.json()["status"], "queued")
        artifact.metadata["preview_generator_version"] = PREVIEW_GENERATOR_VERSION
        artifact.save(update_fields=["metadata"])
        # Ein aktuelles 3MF reicht noch nicht: Solange kein GLB existiert,
        # bleibt die Aktualisierung angefordert.
        response = self.client.get(reverse("plm:revision_viewer_source", args=[revision.id]))
        self.assertEqual(response["X-PLM-Viewer-Refresh-Required"], "1")
        response.close()
        glb = RevisionArtifact.objects.create(
            revision=revision,
            artifact_type=RevisionArtifact.ArtifactType.GLB,
            view_name="viewer-preview",
            file=ContentFile(b"glTF", name="preview.glb"),
            original_filename="preview.glb",
            sha256="e" * 64,
            size_bytes=4,
            metadata={"preview_generator_version": PREVIEW_GENERATOR_VERSION},
        )
        response = self.client.get(reverse("plm:revision_viewer_source", args=[revision.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "model/gltf-binary")
        self.assertEqual(response["ETag"], '"' + glb.sha256 + '"')
        self.assertNotIn("X-PLM-Viewer-Refresh-Required", response)
        response.close()

    def test_revision_viewer_source_requires_login(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        self.create_viewer_3mf_artifact(revision)

        response = self.client.get(reverse("plm:revision_viewer_source", args=[revision.id]))

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("plm:login"), response["Location"])

    def test_revision_viewer_source_returns_preview_3mf_inline(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        self.create_viewer_3mf_artifact(revision)

        response = self.client.get(reverse("plm:revision_viewer_source", args=[revision.id]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "model/3mf")
        self.assertEqual(response["X-PLM-Viewer-Coordinates"], "cad")
        self.assertIn("inline", response["Content-Disposition"])
        response.close()

    def test_revision_viewer_source_reports_missing_preview(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)

        response = self.client.get(reverse("plm:revision_viewer_source", args=[revision.id]))

        self.assertEqual(response.status_code, 404)
        self.assertContains(response, "keine 3D-Vorschau", status_code=404)

    def test_artifact_viewer_source_returns_direct_stl(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        artifact = RevisionArtifact.objects.create(
            revision=revision,
            artifact_type=RevisionArtifact.ArtifactType.STL,
            file=ContentFile(b"solid model\nendsolid model\n", name="artifact.stl"),
            original_filename="artifact.stl",
            sha256="d" * 64,
            size_bytes=25,
        )

        response = self.client.get(reverse("plm:artifact_viewer_source", args=[artifact.id]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "model/stl")
        response.close()

    def test_manufacturing_viewer_source_returns_direct_3mf(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        manufacturing_file = create_manufacturing_file_from_upload(
            revision=revision,
            uploaded_file=make_3mf_upload(),
            uploaded_by=self.user,
        )

        response = self.client.get(
            reverse("plm:manufacturing_file_viewer_source", args=[manufacturing_file.id])
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "model/3mf")
        response.close()

    def test_user_export_jobs_status_lists_active_jobs_for_current_user(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        job = create_export_job(
            revision=revision,
            job_type=ExportJob.JobType.PNG_VIEWS,
            created_by=self.user,
        )

        response = self.client.get(reverse("plm:user_export_jobs_status"))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["active_count"], 1)
        self.assertTrue(payload["poll"])
        self.assertEqual(len(payload["jobs"]), 1)
        self.assertEqual(payload["jobs"][0]["id"], job.id)
        self.assertEqual(payload["jobs"][0]["revision_code"], revision.revision_code)
        self.assertEqual(
            payload["jobs"][0]["part_url"],
            reverse("plm:part_detail", args=[self.part.id]),
        )

    def test_user_export_jobs_status_excludes_other_users_jobs(self):
        other_user = get_user_model().objects.create_user(
            username="other",
            password="secret",
        )
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        create_export_job(
            revision=revision,
            job_type=ExportJob.JobType.INSPECT,
            created_by=other_user,
        )
        own_job = create_export_job(
            revision=revision,
            job_type=ExportJob.JobType.PNG_VIEWS,
            created_by=self.user,
        )
        self.client.force_login(self.user)

        response = self.client.get(reverse("plm:user_export_jobs_status"))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["active_count"], 1)
        self.assertEqual([job["id"] for job in payload["jobs"]], [own_job.id])

    def test_base_template_includes_export_jobs_panel(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("plm:project_list"))

        self.assertContains(response, 'id="export-jobs-panel"')
        self.assertContains(response, reverse("plm:user_export_jobs_status"))

    def test_revision_compare_queues_missing_png_views_for_selected_revisions(self):
        self.client.force_login(self.user)
        left = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        right = self.create_second_revision()

        with (
            override_settings(PROCESS_EXPORT_JOBS_INLINE=False),
            patch("plm.derivatives.process_export_job") as process,
        ):
            response = self.client.get(
                reverse("plm:revision_compare", args=[self.part.id]),
                {"left": left.id, "right": right.id},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            list(
                ExportJob.objects.order_by("revision_id").values_list(
                    "revision_id",
                    "job_type",
                    "status",
                )
            ),
            [
                (left.id, ExportJob.JobType.PNG_VIEWS, ExportJob.Status.QUEUED),
                (right.id, ExportJob.JobType.PNG_VIEWS, ExportJob.Status.QUEUED),
            ],
        )
        process.assert_not_called()

    def test_revision_compare_status_reports_pending_jobs(self):
        self.client.force_login(self.user)
        left = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        right = self.create_second_revision()
        create_export_job(
            revision=left,
            job_type=ExportJob.JobType.PNG_VIEWS,
            created_by=self.user,
        )

        response = self.client.get(
            reverse("plm:revision_compare_status", args=[self.part.id]),
            {"left": left.id, "right": right.id},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["comparisons_count"], 0)
        self.assertTrue(payload["poll"])
        self.assertEqual(
            payload["revisions"][str(left.id)]["status"],
            ExportJob.Status.QUEUED,
        )

    def test_revision_compare_status_reports_ready_when_pngs_exist(self):
        self.client.force_login(self.user)
        left = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        right = self.create_second_revision()
        self.create_png_artifacts(left)
        self.create_png_artifacts(right)

        response = self.client.get(
            reverse("plm:revision_compare_status", args=[self.part.id]),
            {"left": left.id, "right": right.id},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ready"])
        self.assertGreater(payload["comparisons_count"], 0)
        self.assertFalse(payload["poll"])

    def test_revision_compare_includes_live_status_banner(self):
        self.client.force_login(self.user)
        left = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        right = self.create_second_revision()

        response = self.client.get(
            reverse("plm:revision_compare", args=[self.part.id]),
            {"left": left.id, "right": right.id},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="revision-compare-status"')
        self.assertContains(response, "/parts/1/compare/status/")
        self.assertContains(response, "left=1")
        self.assertContains(response, "right=2")

    def test_revision_compare_uses_existing_png_views_without_new_jobs(self):
        self.client.force_login(self.user)
        left = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        right = self.create_second_revision()
        self.create_png_artifacts(left)
        self.create_png_artifacts(right)

        with override_settings(PROCESS_EXPORT_JOBS_INLINE=False):
            response = self.client.get(
                reverse("plm:revision_compare", args=[self.part.id]),
                {"left": left.id, "right": right.id},
            )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(ExportJob.objects.exists())
        self.assertContains(response, "front")

    def test_revision_compare_ignores_pngs_from_older_preview_generator(self):
        self.client.force_login(self.user)
        left = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        right = self.create_second_revision()
        for revision in (left, right):
            for view_name in PNG_VIEW_NAMES:
                RevisionArtifact.objects.create(
                    revision=revision,
                    artifact_type=RevisionArtifact.ArtifactType.PNG,
                    view_name=view_name,
                    file=ContentFile(b"legacy", name=f"legacy-{view_name}.png"),
                    original_filename=f"legacy-{view_name}.png",
                    sha256=f"{revision.id:032d}{len(view_name):032d}",
                    size_bytes=6,
                    metadata={"preview_generator_version": PREVIEW_GENERATOR_VERSION - 1},
                )

        with override_settings(PROCESS_EXPORT_JOBS_INLINE=False):
            response = self.client.get(
                reverse("plm:revision_compare", args=[self.part.id]),
                {"left": left.id, "right": right.id},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["comparisons"], [])
        self.assertEqual(
            set(ExportJob.objects.values_list("revision_id", flat=True)),
            {left.id, right.id},
        )

    def test_process_export_jobs_button_runs_queued_jobs_once(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        job = create_export_job(
            revision=revision,
            job_type=ExportJob.JobType.INSPECT,
            created_by=self.user,
        )

        def mark_succeeded():
            job.status = ExportJob.Status.SUCCEEDED
            job.save(update_fields=["status", "updated_at"])
            return [job]

        with (
            override_settings(PROCESS_EXPORT_JOBS_INLINE=True),
            patch("plm.views.parts.process_queued_export_jobs", side_effect=mark_succeeded) as process,
        ):
            response = self.client.post(
                reverse("plm:process_export_jobs_once", args=[self.part.id])
            )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        job.refresh_from_db()
        self.assertEqual(job.status, ExportJob.Status.SUCCEEDED)
        process.assert_called_once_with()

    def test_process_export_jobs_button_does_not_run_in_server_mode(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        job = create_export_job(
            revision=revision,
            job_type=ExportJob.JobType.INSPECT,
            created_by=self.user,
        )

        with (
            override_settings(PROCESS_EXPORT_JOBS_INLINE=False),
            patch("plm.views.parts.process_queued_export_jobs") as process,
        ):
            response = self.client.post(
                reverse("plm:process_export_jobs_once", args=[self.part.id])
            )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        job.refresh_from_db()
        self.assertEqual(job.status, ExportJob.Status.QUEUED)
        process.assert_not_called()

    def test_referenced_revision_without_snapshot_cannot_be_downloaded_alone(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(
            self.part,
            make_zip_upload(
                members={
                    "Document.xml": freecad_document_xml(
                        "Druck",
                        xlinks=[("Box.FCStd", "Body")],
                    ),
                }
            ),
            self.user,
            normalize_plm_revision=True,
        )
        AuditEvent.objects.all().delete()

        response = self.client.get(reverse("plm:download_revision", args=[revision.id]))

        self.assertEqual(response.status_code, 403)
        self.assertFalse(AuditEvent.objects.exists())

    def test_referenced_snapshot_revision_download_returns_zip(self):
        self.client.force_login(self.user)
        import_project_snapshot(
            self.project,
            make_project_zip_upload(),
            self.user,
            name="Druckstand",
        )
        druck_revision = Revision.objects.get(
            part__name="Druck",
            extracted_metadata__freecad_document__document_kind="assembly",
        )
        AuditEvent.objects.all().delete()

        response = self.client.get(
            reverse("plm:download_revision", args=[druck_revision.id])
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Disposition"],
            'attachment; filename="PRJ-Druck-with-references.zip"',
        )
        content = b"".join(response.streaming_content)
        with ZipFile(BytesIO(content)) as archive:
            self.assertEqual(
                set(archive.namelist()),
                {"Box.FCStd", "Chip.FCStd", "Deckel.FCStd", "Druck.FCStd"},
        )
        self.assertEqual(
            AuditEvent.objects.get().metadata["download_mode"],
            "referenced_zip",
        )

    def test_release_revision_requires_login(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)

        response = self.client.post(reverse("plm:release_revision", args=[revision.id]))

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("plm:login"), response["Location"])

    def test_superuser_can_release_revision(self):
        self.client.force_login(self.user)
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        AuditEvent.objects.all().delete()

        response = self.client.post(reverse("plm:release_revision", args=[revision.id]))

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        revision.refresh_from_db()
        self.assertEqual(revision.status, Revision.Status.RELEASED)
        self.assertEqual(
            AuditEvent.objects.get().action,
            AuditEvent.Action.REVISION_RELEASED,
        )

    def test_project_snapshot_upload_and_download_zip(self):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("plm:upload_project_snapshot", args=[self.project.id]),
            {
                "name": "Druckstand",
                "file": make_project_zip_upload(),
            },
        )

        snapshot = ProjectSnapshot.objects.get()
        self.assertRedirects(
            response,
            reverse("plm:project_detail", args=[self.project.id]),
        )
        self.assertEqual(snapshot.entries.count(), 5)
        self.assertEqual(ExportJob.objects.count(), 10)
        messages = list(response.wsgi_request._messages)
        self.assertIn("5 neue Revisionen", str(messages[0]))
        self.assertIn("0 unveraenderte Dateien", str(messages[0]))
        self.assertIn("10 Analyse-/PNG-Jobs", str(messages[0]))

        response = self.client.get(
            reverse("plm:download_project_snapshot", args=[snapshot.id])
        )

        self.assertEqual(response.status_code, 200)
        content = b"".join(response.streaming_content)
        with ZipFile(BytesIO(content)) as archive:
            self.assertEqual(
                set(archive.namelist()),
                {
                    "Box.FCStd",
                    "Chip.FCStd",
                    "Deckel.FCStd",
                    "Druck.FCStd",
                    "Zusammenbau.FCStd",
                },
            )

class RolePermissionTests(TestCase):
    def setUp(self):
        call_command("setup_plm_roles", stdout=StringIO())
        self.reader = get_user_model().objects.create_user(
            username="reader",
            password="test",
        )
        self.reader.groups.add(Group.objects.get(name=ROLE_READER))
        self.editor = get_user_model().objects.create_user(
            username="editor-role",
            password="test",
        )
        self.editor.groups.add(Group.objects.get(name=ROLE_EDITOR))
        self.admin = get_user_model().objects.create_user(
            username="admin-role",
            password="test",
        )
        self.admin.groups.add(Group.objects.get(name=ROLE_ADMIN))
        self.project = Project.objects.create(code="PRJ", name="Projekt")
        self.part = Part.objects.create(
            project=self.project,
            number="P-001",
            name="Testteil",
        )

    def test_reader_cannot_upload_revision(self):
        self.assertFalse(can_upload_revision(self.reader))

        self.client.force_login(self.reader)
        response = self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {"file": make_zip_upload()},
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Revision.objects.exists())

    def test_reader_does_not_see_upload_form(self):
        self.client.force_login(self.reader)

        response = self.client.get(reverse("plm:part_detail", args=[self.part.id]))

        self.assertNotContains(response, "Neue Revision hochladen")
        self.assertNotContains(response, "Revision hochladen")

    def test_admin_sees_project_create_link(self):
        self.client.force_login(self.admin)

        response = self.client.get(reverse("plm:project_list"))

        self.assertContains(response, "Neues Projekt")

    def test_admin_can_create_project(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("plm:create_project"),
            {
                "code": "new",
                "name": "Neues Projekt",
                "status": Project.Status.IDEA,
                "project_date": "2026-06-28",
                "description": "Aus der PLM-Oberflaeche.",
            },
        )

        project = Project.objects.get(code="NEW")
        self.assertRedirects(response, reverse("plm:project_detail", args=[project.id]))
        self.assertEqual(project.name, "Neues Projekt")
        self.assertEqual(project.status, Project.Status.IDEA)
        self.assertEqual(project.project_date.isoformat(), "2026-06-28")
        self.assertEqual(
            AuditEvent.objects.filter(action=AuditEvent.Action.PROJECT_CREATED).count(),
            1,
        )

    def test_project_defaults_to_running_and_today(self):
        project = Project.objects.create(code="DEF", name="Default")

        self.assertEqual(project.status, Project.Status.RUNNING)
        self.assertEqual(project.project_date, timezone.localdate())

    def test_project_list_shows_status_and_date(self):
        self.project.status = Project.Status.ORDER
        self.project.project_date = date(2026, 6, 28)
        self.project.save(update_fields=["status", "project_date", "updated_at"])
        self.client.force_login(self.reader)

        response = self.client.get(reverse("plm:project_list"))

        self.assertContains(response, "Auftrag")
        self.assertContains(response, "28.06.2026")

    def test_project_detail_uses_properties_sidebar_and_fallback_page(self):
        self.client.force_login(self.reader)

        response = self.client.get(reverse("plm:project_detail", args=[self.project.id]))
        content = response.content.decode()

        self.assertContains(response, 'class="properties-panel"')
        self.assertContains(response, "Eigenschaften anzeigen")
        self.assertContains(response, "Laufend")
        self.assertLess(
            content.index("Teile und Baugruppen"),
            content.index("Projektstände"),
        )

        response = self.client.get(reverse("plm:project_properties", args=[self.project.id]))
        self.assertContains(response, "Eigenschaften")
        self.assertContains(response, "Laufend")

    def test_project_detail_shows_edit_button_for_admin(self):
        self.client.force_login(self.admin)

        response = self.client.get(reverse("plm:project_detail", args=[self.project.id]))

        self.assertContains(response, "Projekt bearbeiten")
        self.assertContains(response, reverse("plm:edit_project", args=[self.project.id]))

    def test_admin_can_edit_project_properties(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("plm:edit_project", args=[self.project.id]),
            {
                "code": "prj",
                "name": "Projekt aktualisiert",
                "status": Project.Status.COMPLETED,
                "project_date": "2026-07-01",
                "description": "Neue Eigenschaften.",
            },
        )

        self.assertRedirects(response, reverse("plm:project_detail", args=[self.project.id]))
        self.project.refresh_from_db()
        self.assertEqual(self.project.name, "Projekt aktualisiert")
        self.assertEqual(self.project.status, Project.Status.COMPLETED)
        self.assertEqual(self.project.project_date.isoformat(), "2026-07-01")
        self.assertEqual(
            AuditEvent.objects.filter(action=AuditEvent.Action.PROJECT_UPDATED).count(),
            1,
        )

    def test_editor_cannot_edit_project_properties(self):
        self.client.force_login(self.editor)

        response = self.client.post(
            reverse("plm:edit_project", args=[self.project.id]),
            {
                "code": "prj",
                "name": "Nicht erlaubt",
                "status": Project.Status.IMPORTANT,
                "project_date": "2026-07-01",
                "description": "",
            },
        )

        self.assertEqual(response.status_code, 403)
        self.project.refresh_from_db()
        self.assertEqual(self.project.name, "Projekt")
        self.assertEqual(self.project.status, Project.Status.RUNNING)

    def test_editor_cannot_create_project(self):
        self.client.force_login(self.editor)

        response = self.client.post(
            reverse("plm:create_project"),
            {
                "code": "NEW",
                "name": "Neues Projekt",
                "status": Project.Status.RUNNING,
                "project_date": "2026-06-28",
                "description": "",
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Project.objects.filter(code="NEW").exists())

    def test_duplicate_project_code_shows_error(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("plm:create_project"),
            {
                "code": "prj",
                "name": "Doppelt",
                "status": Project.Status.RUNNING,
                "project_date": "2026-06-28",
                "description": "",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "existiert bereits", status_code=400)
        self.assertEqual(Project.objects.filter(code="PRJ").count(), 1)

    def test_admin_sees_management_navigation(self):
        self.client.force_login(self.admin)

        response = self.client.get(reverse("plm:project_list"))

        self.assertContains(response, "Verwaltung")
        self.assertContains(response, reverse("plm:user_management"))
        self.assertContains(
            response,
            "https://git.home.schumbi.de/ralf/freecad-plm/wiki/Verwendung",
        )

    def test_reader_sees_documentation_navigation(self):
        self.client.force_login(self.reader)

        response = self.client.get(reverse("plm:project_list"))

        self.assertContains(
            response,
            "https://git.home.schumbi.de/ralf/freecad-plm/wiki/Verwendung",
        )

    def test_reader_cannot_access_user_management(self):
        self.client.force_login(self.reader)

        response = self.client.get(reverse("plm:user_management"))

        self.assertEqual(response.status_code, 403)

    def test_admin_can_create_user_with_role(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("plm:create_user"),
            {
                "username": "new-user",
                "first_name": "New",
                "last_name": "User",
                "email": "new@example.test",
                "is_active": "on",
                "role": ROLE_EDITOR,
                "password": "SehrSicher123!",
            },
        )

        self.assertRedirects(response, reverse("plm:user_management"))
        user = get_user_model().objects.get(username="new-user")
        self.assertTrue(user.check_password("SehrSicher123!"))
        self.assertTrue(user.groups.filter(name=ROLE_EDITOR).exists())
        self.assertEqual(
            AuditEvent.objects.filter(action=AuditEvent.Action.USER_CREATED).count(),
            1,
        )

    def test_admin_can_edit_user_role_and_status(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("plm:edit_user", args=[self.reader.id]),
            {
                "username": self.reader.username,
                "first_name": "Read",
                "last_name": "Only",
                "email": "reader@example.test",
                "is_active": "on",
                "role": ROLE_EDITOR,
                "password": "",
            },
        )

        self.assertRedirects(response, reverse("plm:user_management"))
        self.reader.refresh_from_db()
        self.assertEqual(self.reader.email, "reader@example.test")
        self.assertTrue(self.reader.groups.filter(name=ROLE_EDITOR).exists())
        self.assertFalse(self.reader.groups.filter(name=ROLE_READER).exists())

    def test_admin_cannot_deactivate_self(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("plm:edit_user", args=[self.admin.id]),
            {
                "username": self.admin.username,
                "first_name": "",
                "last_name": "",
                "email": "",
                "role": ROLE_ADMIN,
                "password": "",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

    def test_admin_can_set_user_password(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("plm:set_user_password", args=[self.reader.id]),
            {
                "new_password1": "NeuesPasswort123!",
                "new_password2": "NeuesPasswort123!",
            },
        )

        self.assertRedirects(response, reverse("plm:user_management"))
        self.reader.refresh_from_db()
        self.assertTrue(self.reader.check_password("NeuesPasswort123!"))
        self.assertEqual(
            AuditEvent.objects.filter(action=AuditEvent.Action.USER_PASSWORD_SET).count(),
            1,
        )

    def test_admin_can_create_addon_token(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("plm:create_user_token", args=[self.editor.id]),
            {
                "name": "FreeCAD Addon",
                "preset": "addon",
                "expires_at": "",
            },
        )

        self.assertEqual(response.status_code, 201)
        self.assertContains(response, "plm_pat_", status_code=201)
        token = ApiToken.objects.get(user=self.editor)
        self.assertEqual(
            token.scopes,
            [ApiToken.Scope.READ, ApiToken.Scope.WRITE, ApiToken.Scope.CHECKOUT],
        )
        self.assertEqual(
            AuditEvent.objects.filter(action=AuditEvent.Action.API_TOKEN_CREATED).count(),
            1,
        )

    def test_admin_preset_requires_admin_user(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("plm:create_user_token", args=[self.editor.id]),
            {
                "name": "Zu viel",
                "preset": "admin",
                "expires_at": "",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "Admin/Vollzugriff", status_code=400)
        self.assertFalse(ApiToken.objects.filter(user=self.editor).exists())

    def test_admin_can_revoke_token(self):
        token, _raw_token = create_api_token(
            user=self.editor,
            name="FreeCAD Addon",
            scopes=[ApiToken.Scope.READ],
        )
        self.client.force_login(self.admin)

        response = self.client.post(reverse("plm:revoke_api_token", args=[token.id]))

        self.assertRedirects(response, reverse("plm:user_management"))
        token.refresh_from_db()
        self.assertTrue(token.is_revoked)
        self.assertEqual(
            AuditEvent.objects.filter(action=AuditEvent.Action.API_TOKEN_REVOKED).count(),
            1,
        )

    def test_admin_can_delete_only_revoked_token_and_audits_deletion(self):
        token, _ = create_api_token(user=self.editor, name="Alt", scopes=[ApiToken.Scope.READ])
        self.client.force_login(self.admin)
        url = reverse("plm:delete_api_token", args=[token.id])
        self.assertNotContains(self.client.get(reverse("plm:user_management")), url)
        self.assertRedirects(self.client.post(url), reverse("plm:user_management"))
        self.assertTrue(ApiToken.objects.filter(id=token.id).exists())
        self.assertFalse(AuditEvent.objects.filter(action=AuditEvent.Action.API_TOKEN_DELETED).exists())

        token.revoked_at = timezone.now()
        token.save(update_fields=["revoked_at"])
        self.assertContains(self.client.get(reverse("plm:user_management")), url)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertRedirects(self.client.post(url), reverse("plm:user_management"))
        self.assertFalse(ApiToken.objects.filter(id=token.id).exists())
        event = AuditEvent.objects.get(action=AuditEvent.Action.API_TOKEN_DELETED)
        self.assertEqual(event.actor, self.admin)
        self.assertEqual(event.metadata, {"user_id": self.editor.id, "token_id": token.id})

    def test_non_admin_cannot_delete_revoked_token(self):
        token, _ = create_api_token(user=self.editor, name="Alt", scopes=[ApiToken.Scope.READ])
        token.revoked_at = timezone.now()
        token.save(update_fields=["revoked_at"])
        self.client.force_login(self.reader)
        response = self.client.post(reverse("plm:delete_api_token", args=[token.id]))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(ApiToken.objects.filter(id=token.id).exists())

    def test_editor_can_upload_revision(self):
        self.assertTrue(can_upload_revision(self.editor))

        self.client.force_login(self.editor)
        response = self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {"file": make_zip_upload()},
        )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        self.assertEqual(Revision.objects.count(), 1)
        self.assertEqual(ExportJob.objects.count(), 2)

    def test_upload_revision_stores_change_summary_as_notes(self):
        self.client.force_login(self.editor)

        response = self.client.post(
            reverse("plm:upload_revision", args=[self.part.id]),
            {
                "file": make_zip_upload(),
                "change_summary": "Bohrbild auf M4 angepasst.",
            },
        )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        revision = Revision.objects.get()
        self.assertEqual(revision.notes, "Bohrbild auf M4 angepasst.")
        self.assertEqual(revision.export_jobs.count(), 2)
        self.assertEqual(
            AuditEvent.objects.get(action=AuditEvent.Action.REVISION_UPLOADED)
            .metadata["change_summary"],
            "Bohrbild auf M4 angepasst.",
        )

    def test_editor_cannot_release_revision(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.editor)
        self.assertFalse(can_release_revision(self.editor))

        self.client.force_login(self.editor)
        response = self.client.post(reverse("plm:release_revision", args=[revision.id]))

        self.assertEqual(response.status_code, 403)
        revision.refresh_from_db()
        self.assertEqual(revision.status, Revision.Status.DRAFT)

    def test_admin_can_obsolete_released_revision(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.editor)
        release_revision(revision, self.admin)
        AuditEvent.objects.all().delete()

        self.client.force_login(self.admin)
        response = self.client.post(reverse("plm:obsolete_revision", args=[revision.id]))

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        revision.refresh_from_db()
        self.assertEqual(revision.status, Revision.Status.OBSOLETE)
        self.assertEqual(
            AuditEvent.objects.get().action,
            AuditEvent.Action.REVISION_OBSOLETED,
        )

    def test_editor_cannot_obsolete_revision(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.editor)
        release_revision(revision, self.admin)

        self.client.force_login(self.editor)
        response = self.client.post(reverse("plm:obsolete_revision", args=[revision.id]))

        self.assertEqual(response.status_code, 403)
        revision.refresh_from_db()
        self.assertEqual(revision.status, Revision.Status.RELEASED)

    def test_reader_can_use_global_search(self):
        revision = create_revision_from_upload(
            self.part,
            make_zip_upload(name="Sonderteil.FCStd"),
            self.editor,
        )
        revision.original_filename = "Sonderteil.FCStd"
        revision.save(update_fields=["original_filename"])

        self.client.force_login(self.reader)
        response = self.client.get(reverse("plm:global_search"), {"q": "Sonderteil"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sonderteil.FCStd")
        self.assertContains(response, self.part.number)

    def test_editor_can_update_revision_notes(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.editor)
        AuditEvent.objects.all().delete()
        self.assertTrue(can_edit_revision_notes(self.editor))

        self.client.force_login(self.editor)
        response = self.client.post(
            reverse("plm:update_revision_notes", args=[revision.id]),
            {"notes": "Naechster Schritt: in Baugruppe pruefen."},
        )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        revision.refresh_from_db()
        self.assertEqual(revision.notes, "Naechster Schritt: in Baugruppe pruefen.")
        self.assertEqual(
            AuditEvent.objects.get().action,
            AuditEvent.Action.REVISION_NOTES_UPDATED,
        )

    def test_reader_can_see_revision_notes_but_not_edit_form(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.editor)
        revision.notes = "Einbau mit zwei Schrauben."
        revision.save(update_fields=["notes"])

        self.client.force_login(self.reader)
        response = self.client.get(reverse("plm:part_detail", args=[self.part.id]))

        self.assertContains(response, "Einbau mit zwei Schrauben.")
        self.assertNotContains(response, "Speichern")

    def test_revision_notes_and_metadata_open_in_modals(self):
        create_revision_from_upload(self.part, make_zip_upload(), self.editor)

        self.client.force_login(self.reader)
        response = self.client.get(reverse("plm:part_detail", args=[self.part.id]))

        self.assertContains(response, 'data-dialog-target="#notes-')
        self.assertContains(response, 'data-dialog-target="#revision-properties-')
        self.assertContains(response, 'data-dialog-target="#freecad-')
        self.assertContains(response, 'class="plm-dialog"')
        self.assertContains(response, "hidden")
        self.assertNotContains(response, "?properties_revision=")
        self.assertNotContains(response, "<summary>Anmerkungen</summary>")
        self.assertNotContains(response, "<summary>Metadaten</summary>")

    def test_reader_cannot_update_revision_notes(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.editor)
        self.assertFalse(can_edit_revision_notes(self.reader))

        self.client.force_login(self.reader)
        response = self.client.post(
            reverse("plm:update_revision_notes", args=[revision.id]),
            {"notes": "Soll nicht gespeichert werden."},
        )

        self.assertEqual(response.status_code, 403)
        revision.refresh_from_db()
        self.assertEqual(revision.notes, "")

    def test_editor_can_create_part_from_project(self):
        self.client.force_login(self.editor)

        response = self.client.post(
            reverse("plm:create_part", args=[self.project.id]),
            {
                "number": "P-002",
                "name": "Neues Teil",
                "category": Part.Category.PART,
                "description": "Aus der Weboberflaeche angelegt.",
                "material": "PLA",
                "supplier": "",
                "tags": "test",
                "file": make_zip_upload(),
            },
        )

        part = Part.objects.get(number="P-002")
        self.assertRedirects(response, reverse("plm:part_detail", args=[part.id]))
        self.assertEqual(part.project, self.project)
        self.assertEqual(part.name, "Neues Teil")
        self.assertEqual(
            AuditEvent.objects.filter(action=AuditEvent.Action.PART_CREATED).count(),
            1,
        )
        self.assertEqual(part.revisions.count(), 1)
        self.assertEqual(part.revisions.get().revision_code, "R0001")
        self.assertEqual(part.revisions.get().export_jobs.count(), 2)
        self.assertEqual(list(part.tags.values_list("name", flat=True)), ["test"])

    def test_empty_part_number_is_generated(self):
        self.client.force_login(self.editor)

        response = self.client.post(
            reverse("plm:create_part", args=[self.project.id]),
            {
                "number": "",
                "name": "Automatisch nummeriert",
                "category": Part.Category.PART,
                "file": make_zip_upload(members={"Document.xml": "<Document />"}),
            },
        )

        part = Part.objects.get(name="Automatisch nummeriert")
        self.assertRedirects(response, reverse("plm:part_detail", args=[part.id]))
        self.assertEqual(part.number, "P-002")
        self.assertEqual(part.revisions.get().export_jobs.count(), 2)

    def test_empty_part_number_uses_freecad_id_when_present(self):
        self.client.force_login(self.editor)

        response = self.client.post(
            reverse("plm:create_part", args=[self.project.id]),
            {
                "number": "",
                "name": "",
                "category": Part.Category.PART,
                "file": make_zip_upload(),
            },
        )

        part = Part.objects.get(number="FC-P-123")
        self.assertRedirects(response, reverse("plm:part_detail", args=[part.id]))
        self.assertEqual(part.name, "Testteil aus FreeCAD")
        self.assertEqual(part.revisions.count(), 1)
        self.assertEqual(part.revisions.get().export_jobs.count(), 2)

    def test_empty_part_number_uses_next_available_p_number(self):
        Part.objects.create(project=self.project, number="P-010", name="Zehn")
        self.client.force_login(self.editor)

        response = self.client.post(
            reverse("plm:create_part", args=[self.project.id]),
            {
                "number": "",
                "name": "Naechstes Teil",
                "category": Part.Category.PART,
                "file": make_zip_upload(members={"Document.xml": "<Document />"}),
            },
        )

        part = Part.objects.get(name="Naechstes Teil")
        self.assertRedirects(response, reverse("plm:part_detail", args=[part.id]))
        self.assertEqual(part.number, "P-011")

    def test_reader_cannot_create_part(self):
        self.client.force_login(self.reader)

        response = self.client.post(
            reverse("plm:create_part", args=[self.project.id]),
            {
                "number": "P-002",
                "name": "Neues Teil",
                "category": Part.Category.PART,
                "file": make_zip_upload(),
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Part.objects.filter(number="P-002").exists())

    def test_duplicate_part_number_shows_error(self):
        self.client.force_login(self.editor)

        response = self.client.post(
            reverse("plm:create_part", args=[self.project.id]),
            {
                "number": "P-001",
                "name": "Doppelt",
                "category": Part.Category.PART,
                "file": make_zip_upload(),
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "bereits", status_code=400)
        self.assertEqual(Part.objects.filter(number="P-001").count(), 1)

    def test_create_part_requires_initial_cad_file(self):
        self.client.force_login(self.editor)

        response = self.client.post(
            reverse("plm:create_part", args=[self.project.id]),
            {
                "number": "",
                "name": "Ohne Datei",
                "category": Part.Category.PART,
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Part.objects.filter(name="Ohne Datei").exists())

    def test_create_part_from_step_uses_filename_and_stores_format(self):
        self.client.force_login(self.editor)

        response = self.client.post(
            reverse("plm:create_part", args=[self.project.id]),
            {
                "number": "",
                "name": "",
                "category": Part.Category.PART,
                "file": make_step_upload("VendorBracket.step"),
            },
        )

        part = Part.objects.get(name="VendorBracket")
        self.assertRedirects(response, reverse("plm:part_detail", args=[part.id]))
        self.assertEqual(part.number, "P-002")
        self.assertEqual(part.revisions.get().file_format, Revision.FileFormat.STEP)

    def test_part_detail_uses_properties_sidebar_and_fallback_page(self):
        self.client.force_login(self.reader)

        response = self.client.get(reverse("plm:part_detail", args=[self.part.id]))

        self.assertContains(response, 'class="properties-panel"')
        self.assertContains(response, "Eigenschaften anzeigen")
        self.assertContains(response, self.part.number)

        response = self.client.get(reverse("plm:part_properties", args=[self.part.id]))
        self.assertContains(response, "Eigenschaften")
        self.assertContains(response, self.part.number)

    def test_create_part_form_does_not_show_supplier(self):
        self.client.force_login(self.editor)

        response = self.client.get(reverse("plm:create_part", args=[self.project.id]))

        self.assertContains(response, "Neues Teil oder Baugruppe")
        self.assertContains(response, "CAD-Datei auswählen")
        self.assertContains(response, "Teil mit Revision anlegen")
        self.assertContains(response, "data-cad-file-guide")
        self.assertNotContains(response, "Lieferant")

    def test_revision_properties_can_be_shown_in_sidebar_or_page(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.editor)
        self.client.force_login(self.reader)

        response = self.client.get(
            reverse("plm:part_detail", args=[self.part.id]),
            {"properties_revision": revision.id},
        )

        self.assertContains(response, f"Revision {revision.revision_code}")
        self.assertContains(response, "Teileigenschaften anzeigen")

        response = self.client.get(reverse("plm:revision_properties", args=[revision.id]))
        self.assertContains(response, f"Revision {revision.revision_code}")
        self.assertContains(response, "Erstellungsdatum")
        self.assertContains(response, "Testteil aus FreeCAD")
        self.assertContains(response, "PLMRevision")
        self.assertNotContains(response, revision.sha256)
        self.assertNotContains(response, "FreeCAD-Version")


class ManufacturingFileTests(TestCase):
    def setUp(self):
        self.media_root = TemporaryDirectory()
        self.settings_override = override_settings(MEDIA_ROOT=self.media_root.name)
        self.settings_override.enable()
        call_command("setup_plm_roles", stdout=StringIO())
        self.admin = get_user_model().objects.create_user(
            username="manufacturing-admin",
            password="test",
        )
        self.admin.groups.add(Group.objects.get(name=ROLE_ADMIN))
        self.editor = get_user_model().objects.create_user(
            username="manufacturing-editor",
            password="test",
        )
        self.editor.groups.add(Group.objects.get(name=ROLE_EDITOR))
        self.project = Project.objects.create(code="MFG", name="Fertigung")
        self.part = Part.objects.create(
            project=self.project,
            number="P-001",
            name="Druckteil",
        )
        self.revision = create_revision_from_upload(
            self.part,
            make_zip_upload(),
            self.admin,
        )

    def tearDown(self):
        self.settings_override.disable()
        self.media_root.cleanup()

    def test_service_creates_manufacturing_file_with_machine_context(self):
        machine = ManufacturingMachine.objects.create(
            name="Bambu X1C",
            manufacturer="Bambu Lab",
            model="X1 Carbon",
            integration_kind="bambulab",
        )

        manufacturing_file = create_manufacturing_file_from_upload(
            revision=self.revision,
            uploaded_file=make_3mf_upload(),
            uploaded_by=self.editor,
            label="PETG 0.20mm",
            slicer_name="Bambu Studio",
            machine=machine,
            material="PETG",
        )

        self.assertEqual(
            manufacturing_file.file_type,
            ManufacturingFile.FileType.SLICER_3MF,
        )
        self.assertEqual(manufacturing_file.machine, machine)
        self.assertEqual(manufacturing_file.status, ManufacturingFile.Status.APPROVED)
        self.assertEqual(manufacturing_file.metadata["container"], "3mf")
        self.assertTrue(manufacturing_file.metadata["has_thumbnail"])
        self.assertEqual(manufacturing_file.thumbnail_original_filename, "thumbnail.png")
        self.assertTrue(Path(manufacturing_file.thumbnail.path).exists())
        self.assertEqual(
            manufacturing_file.metadata["extracted_fields"]["printer_profile"],
            "0.20mm Standard @BBL X1C",
        )
        self.assertTrue(Path(manufacturing_file.file.path).exists())
        event = AuditEvent.objects.get(
            action=AuditEvent.Action.MANUFACTURING_FILE_UPLOADED
        )
        self.assertEqual(event.metadata["manufacturing_file_id"], manufacturing_file.id)

    def test_bambu_3mf_metadata_prefills_manufacturing_fields(self):
        manufacturing_file = create_manufacturing_file_from_upload(
            revision=self.revision,
            uploaded_file=make_3mf_upload(),
            uploaded_by=self.editor,
        )

        self.assertEqual(manufacturing_file.slicer_name, "Bambu Studio")
        self.assertEqual(manufacturing_file.machine_label, "Bambu Lab X1C")
        self.assertEqual(manufacturing_file.printer_profile, "0.20mm Standard @BBL X1C")
        self.assertEqual(manufacturing_file.material, "PETG")
        self.assertEqual(manufacturing_file.material_brand, "Bambu Lab")
        self.assertEqual(str(manufacturing_file.nozzle_diameter), "0.4")
        self.assertEqual(str(manufacturing_file.layer_height), "0.2")

    def test_bambu_json_3mf_metadata_prefills_manufacturing_fields(self):
        manufacturing_file = create_manufacturing_file_from_upload(
            revision=self.revision,
            uploaded_file=make_bambu_json_3mf_upload(),
            uploaded_by=self.editor,
        )

        self.assertEqual(manufacturing_file.slicer_name, "Bambu Studio")
        self.assertEqual(manufacturing_file.slicer_version, "02.07.01.57")
        self.assertEqual(manufacturing_file.machine_label, "Bambu Lab A1")
        self.assertEqual(manufacturing_file.printer_profile, "0.08mm Extra Fine @BBL A1")
        self.assertEqual(manufacturing_file.material, "PLA, ABS")
        self.assertEqual(manufacturing_file.material_brand, "SUNLU, Bambu Lab")
        self.assertEqual(str(manufacturing_file.nozzle_diameter), "0.4")
        self.assertEqual(str(manufacturing_file.layer_height), "0.08")

    def test_manual_manufacturing_fields_override_3mf_metadata(self):
        manufacturing_file = create_manufacturing_file_from_upload(
            revision=self.revision,
            uploaded_file=make_3mf_upload(),
            uploaded_by=self.editor,
            slicer_name="OrcaSlicer",
            machine_label="P1S",
            material="PLA",
        )

        self.assertEqual(manufacturing_file.slicer_name, "OrcaSlicer")
        self.assertEqual(manufacturing_file.machine_label, "P1S")
        self.assertEqual(manufacturing_file.material, "PLA")
        self.assertEqual(manufacturing_file.material_brand, "Bambu Lab")

    @override_settings(PLM_MAX_ZIP_MEMBERS=2)
    def test_service_rejects_3mf_with_too_many_zip_members(self):
        with self.assertRaises(ValidationError) as context:
            create_manufacturing_file_from_upload(
                revision=self.revision,
                uploaded_file=make_3mf_upload(),
                uploaded_by=self.editor,
            )

        self.assertIn("zu viele ZIP-Mitglieder", str(context.exception))

    def test_service_rejects_3mf_above_size_budget_without_size_attribute(self):
        data = make_3mf_upload().read()
        upload = UploadWithoutReportedSize("plate.3mf", data)

        with override_settings(PLM_MAX_PROJECT_ZIP_BYTES=len(data) - 1):
            with self.assertRaises(ValidationError) as context:
                create_manufacturing_file_from_upload(
                    revision=self.revision,
                    uploaded_file=upload,
                    uploaded_by=self.editor,
                )

        self.assertIn("Upload-Budget", str(context.exception))

    def test_duplicate_manufacturing_file_for_revision_is_rejected(self):
        content = make_3mf_upload().read()
        create_manufacturing_file_from_upload(
            revision=self.revision,
            uploaded_file=SimpleUploadedFile("first.3mf", content),
            uploaded_by=self.editor,
        )

        with self.assertRaises(ValidationError):
            create_manufacturing_file_from_upload(
                revision=self.revision,
                uploaded_file=SimpleUploadedFile("second.3mf", content),
                uploaded_by=self.editor,
            )

    def test_editor_can_upload_and_download_manufacturing_file(self):
        self.client.force_login(self.editor)

        response = self.client.post(
            reverse("plm:upload_manufacturing_file", args=[self.revision.id]),
            {
                "file": make_3mf_upload(),
                "file_type": ManufacturingFile.FileType.SLICER_3MF,
                "purpose": ManufacturingFile.Purpose.PRINT,
                "label": "Bambu PETG",
                "slicer_name": "Bambu Studio",
                "machine_label": "Bambu X1C",
                "material": "PETG",
            },
        )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        manufacturing_file = ManufacturingFile.objects.get()
        self.assertEqual(manufacturing_file.status, ManufacturingFile.Status.APPROVED)

        detail = self.client.get(reverse("plm:part_detail", args=[self.part.id]))
        self.assertContains(detail, "Fertigung")
        self.assertContains(detail, "Bambu PETG")
        self.assertContains(detail, "Bambu Studio")
        self.assertContains(detail, "data-manufacturing-browser")
        self.assertContains(
            detail,
            f'data-manufacturing-select="#manufacturing-detail-{manufacturing_file.id}"',
        )
        self.assertContains(detail, "Ausgewählte Fertigungsdatei")
        self.assertContains(detail, "Druckprofil")
        self.assertContains(detail, "Layerhöhe")
        self.assertContains(detail, "Düse")
        self.assertContains(detail, manufacturing_file.printer_profile)
        self.assertContains(
            detail,
            reverse("plm:manufacturing_file_thumbnail", args=[manufacturing_file.id]),
        )

        download = self.client.get(
            reverse("plm:download_manufacturing_file", args=[manufacturing_file.id])
        )
        self.assertEqual(download.status_code, 200)
        self.assertEqual(
            download["Content-Disposition"],
            'attachment; filename="plate.3mf"',
        )
        download.close()
        thumbnail = self.client.get(
            reverse("plm:manufacturing_file_thumbnail", args=[manufacturing_file.id])
        )
        self.assertEqual(thumbnail.status_code, 200)
        self.assertEqual(
            thumbnail["Content-Disposition"],
            'inline; filename="thumbnail.png"',
        )
        thumbnail.close()

    def test_admin_can_delete_temporary_manufacturing_file_and_storage(self):
        manufacturing_file = create_manufacturing_file_from_upload(
            revision=self.revision,
            uploaded_file=make_3mf_upload(),
            uploaded_by=self.editor,
            label="Temporärer Testdruck",
        )
        manufacturing_id = manufacturing_file.id
        file_path = Path(manufacturing_file.file.path)
        thumbnail_path = Path(manufacturing_file.thumbnail.path)
        self.client.force_login(self.admin)

        confirm = self.client.get(
            reverse("plm:delete_manufacturing_file", args=[manufacturing_id])
        )
        self.assertEqual(confirm.status_code, 200)
        self.assertContains(confirm, "Temporärer Testdruck")
        self.assertContains(confirm, "Fertigungsdatei dauerhaft löschen")

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("plm:delete_manufacturing_file", args=[manufacturing_id])
            )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        self.assertFalse(ManufacturingFile.objects.filter(id=manufacturing_id).exists())
        self.assertFalse(file_path.exists())
        self.assertFalse(thumbnail_path.exists())
        event = AuditEvent.objects.get(
            action=AuditEvent.Action.MANUFACTURING_FILE_DELETED
        )
        self.assertEqual(event.metadata["manufacturing_file_id"], manufacturing_id)
        self.assertEqual(event.metadata["original_filename"], "plate.3mf")
        self.assertEqual(event.metadata["revision_id"], self.revision.id)

    def test_editor_cannot_delete_manufacturing_file(self):
        manufacturing_file = create_manufacturing_file_from_upload(
            revision=self.revision,
            uploaded_file=make_3mf_upload(),
            uploaded_by=self.editor,
        )
        self.client.force_login(self.editor)

        detail = self.client.get(reverse("plm:part_detail", args=[self.part.id]))
        self.assertNotContains(
            detail,
            reverse("plm:delete_manufacturing_file", args=[manufacturing_file.id]),
        )
        response = self.client.post(
            reverse("plm:delete_manufacturing_file", args=[manufacturing_file.id])
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(ManufacturingFile.objects.filter(id=manufacturing_file.id).exists())

    def test_manufacturing_file_with_run_cannot_be_deleted(self):
        machine = ManufacturingMachine.objects.create(name="Bambu X1C")
        manufacturing_file = create_manufacturing_file_from_upload(
            revision=self.revision,
            uploaded_file=make_3mf_upload(),
            uploaded_by=self.editor,
            machine=machine,
        )
        ManufacturingRun.objects.create(
            manufacturing_file=manufacturing_file,
            machine=machine,
            operator=self.admin,
        )
        file_path = Path(manufacturing_file.file.path)
        self.client.force_login(self.admin)

        confirm = self.client.get(
            reverse("plm:delete_manufacturing_file", args=[manufacturing_file.id])
        )
        self.assertContains(confirm, "kann deshalb nicht gelöscht werden")
        self.assertNotContains(confirm, "Fertigungsdatei dauerhaft löschen")
        response = self.client.post(
            reverse("plm:delete_manufacturing_file", args=[manufacturing_file.id]),
            follow=True,
        )

        self.assertContains(response, "kann nur als obsolet markiert werden")
        self.assertTrue(ManufacturingFile.objects.filter(id=manufacturing_file.id).exists())
        self.assertTrue(file_path.exists())
        self.assertFalse(
            AuditEvent.objects.filter(
                action=AuditEvent.Action.MANUFACTURING_FILE_DELETED
            ).exists()
        )

    def test_admin_can_mark_manufacturing_file_obsolete(self):
        manufacturing_file = create_manufacturing_file_from_upload(
            revision=self.revision,
            uploaded_file=make_3mf_upload(),
            uploaded_by=self.editor,
            status=ManufacturingFile.Status.APPROVED,
        )
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("plm:obsolete_manufacturing_file", args=[manufacturing_file.id])
        )

        self.assertRedirects(response, reverse("plm:part_detail", args=[self.part.id]))
        manufacturing_file.refresh_from_db()
        self.assertEqual(manufacturing_file.status, ManufacturingFile.Status.OBSOLETE)
        self.assertTrue(
            AuditEvent.objects.filter(
                action=AuditEvent.Action.MANUFACTURING_FILE_STATUS_CHANGED
            ).exists()
        )

    def test_project_delete_removes_manufacturing_files_and_run_attachments(self):
        machine = ManufacturingMachine.objects.create(name="Bambu X1C")
        manufacturing_file = create_manufacturing_file_from_upload(
            revision=self.revision,
            uploaded_file=make_3mf_upload(),
            uploaded_by=self.editor,
            machine=machine,
        )
        run = ManufacturingRun.objects.create(
            manufacturing_file=manufacturing_file,
            machine=machine,
            operator=self.admin,
        )
        attachment = ManufacturingRunAttachment.objects.create(
            run=run,
            attachment_type=ManufacturingRunAttachment.AttachmentType.PHOTO,
            file=ContentFile(b"\x89PNG\r\n\x1a\n", name="result.png"),
            original_filename="result.png",
            sha256="b" * 64,
            size_bytes=8,
            uploaded_by=self.admin,
        )
        manufacturing_path = Path(manufacturing_file.file.path)
        thumbnail_path = Path(manufacturing_file.thumbnail.path)
        attachment_path = Path(attachment.file.path)
        self.assertTrue(manufacturing_path.exists())
        self.assertTrue(thumbnail_path.exists())
        self.assertTrue(attachment_path.exists())
        self.client.force_login(self.admin)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("plm:delete_project", args=[self.project.id]),
                {"confirmation": "MFG"},
            )
            self.assertTrue(manufacturing_path.exists())
            self.assertTrue(thumbnail_path.exists())
            self.assertTrue(attachment_path.exists())

        self.assertRedirects(response, reverse("plm:project_list"))
        self.assertFalse(ManufacturingFile.objects.exists())
        self.assertFalse(ManufacturingRun.objects.exists())
        self.assertFalse(ManufacturingRunAttachment.objects.exists())
        self.assertFalse(manufacturing_path.exists())
        self.assertFalse(thumbnail_path.exists())
        self.assertFalse(attachment_path.exists())


class ProjectDeleteTests(TestCase):
    def setUp(self):
        self.media_root = TemporaryDirectory()
        self.settings_override = override_settings(MEDIA_ROOT=self.media_root.name)
        self.settings_override.enable()
        call_command("setup_plm_roles", stdout=StringIO())
        self.admin = get_user_model().objects.create_user(
            username="delete-admin",
            password="test",
        )
        self.admin.groups.add(Group.objects.get(name=ROLE_ADMIN))
        self.editor = get_user_model().objects.create_user(
            username="delete-editor",
            password="test",
        )
        self.editor.groups.add(Group.objects.get(name=ROLE_EDITOR))
        self.project = Project.objects.create(code="DEL", name="Loeschprojekt")
        self.part = Part.objects.create(
            project=self.project,
            number="P-001",
            name="Testteil",
        )

    def tearDown(self):
        self.settings_override.disable()
        self.media_root.cleanup()

    def create_project_content(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.admin)
        artifact = RevisionArtifact.objects.create(
            revision=revision,
            artifact_type=RevisionArtifact.ArtifactType.PNG,
            view_name="front",
            file=ContentFile(b"\x89PNG\r\n\x1a\n", name="front.png"),
            original_filename="front.png",
            sha256="a" * 64,
            size_bytes=8,
        )
        snapshot = ProjectSnapshot.objects.create(
            project=self.project,
            name="Stand",
            created_by=self.admin,
        )
        ProjectSnapshotEntry.objects.create(
            snapshot=snapshot,
            path="Testteil.FCStd",
            revision=revision,
        )
        Checkout.objects.create(
            part=self.part,
            base_revision=revision,
            checked_out_by=self.admin,
        )
        Annotation.objects.create(
            project=self.project,
            part=self.part,
            revision=revision,
            text="Pruefen",
            created_by=self.admin,
        )
        return revision, artifact

    def test_admin_can_delete_project_with_contents_and_files(self):
        revision, artifact = self.create_project_content()
        revision_path = Path(revision.file.path)
        artifact_path = Path(artifact.file.path)
        self.assertTrue(revision_path.exists())
        self.assertTrue(artifact_path.exists())
        self.client.force_login(self.admin)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("plm:delete_project", args=[self.project.id]),
                {"confirmation": "DEL"},
            )
            self.assertTrue(revision_path.exists())
            self.assertTrue(artifact_path.exists())

        self.assertRedirects(response, reverse("plm:project_list"))
        self.assertFalse(Project.objects.filter(id=self.project.id).exists())
        self.assertFalse(Part.objects.exists())
        self.assertFalse(Revision.objects.exists())
        self.assertFalse(RevisionArtifact.objects.exists())
        self.assertFalse(ProjectSnapshot.objects.exists())
        self.assertFalse(Checkout.objects.exists())
        self.assertFalse(Annotation.objects.exists())
        self.assertFalse(revision_path.exists())
        self.assertFalse(artifact_path.exists())
        event = AuditEvent.objects.get(action=AuditEvent.Action.PROJECT_DELETED)
        self.assertEqual(event.metadata["project_code"], "DEL")
        self.assertEqual(event.metadata["parts"], 1)

    def test_project_delete_requires_exact_code(self):
        self.create_project_content()
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("plm:delete_project", args=[self.project.id]),
            {"confirmation": "WRONG"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertTrue(Project.objects.filter(id=self.project.id).exists())
        self.assertTrue(Revision.objects.exists())

    def test_editor_cannot_delete_project(self):
        self.client.force_login(self.editor)

        response = self.client.post(
            reverse("plm:delete_project", args=[self.project.id]),
            {"confirmation": "DEL"},
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(Project.objects.filter(id=self.project.id).exists())


class FreeCADCmdJobTests(TestCase):
    def setUp(self):
        self.media_root = TemporaryDirectory()
        self.settings_override = override_settings(MEDIA_ROOT=self.media_root.name)
        self.settings_override.enable()
        self.user = get_user_model().objects.create_user(
            username="editor",
            password="test",
        )
        self.project = Project.objects.create(code="PRJ", name="Projekt")
        self.part = Part.objects.create(
            project=self.project,
            number="P-001",
            name="Testteil",
        )
        self.revision = create_revision_from_upload(
            self.part,
            make_zip_upload(),
            self.user,
        )

    def tearDown(self):
        self.settings_override.disable()
        self.media_root.cleanup()

    def freecadcmd_script_namespace(self):
        namespace = {"__name__": "plm_freecadcmd_test"}
        freecad_module = types.ModuleType("FreeCAD")
        with patch.dict(sys.modules, {"FreeCAD": freecad_module}):
            exec(FREECADCMD_SCRIPT, namespace)
        return namespace

    def test_preview_objects_use_visible_top_level_solids_only(self):
        class Shape:
            def __init__(self, volume):
                self.Volume = volume
                self.Solids = [object()] if volume else []

            def isNull(self):
                return False

        class Obj:
            def __init__(self, name, volume, *, visible=True, parents=None):
                self.Name = name
                self.Label = name
                self.TypeId = "PartDesign::Feature"
                self.Shape = Shape(volume)
                self.Visibility = visible
                self.InList = parents or []
                self.PropertiesList = []

        body = Obj("Body", 42)
        tip = Obj("Pocket", 42, parents=[body])
        intermediate = Obj("Pad", 80, visible=False, parents=[body])
        axis = Obj("X_Axis", 0)
        separate_body = Obj("Body002", 12)
        document = types.SimpleNamespace(
            Objects=[body, tip, intermediate, axis, separate_body]
        )

        namespace = self.freecadcmd_script_namespace()

        self.assertEqual(
            [obj.Name for obj in namespace["preview_objects"](document)],
            ["Body", "Body002"],
        )
        self.assertEqual(
            [item["name"] for item in namespace["inspect_document"](document)["objects"]],
            ["Body", "Body002"],
        )

    def test_preview_prefers_single_visible_assembly_but_not_multiple_or_hidden_ones(self):
        namespace = self.freecadcmd_script_namespace()

        def obj(name, type_id, visible=True):
            return types.SimpleNamespace(
                Name=name, TypeId=type_id, Visibility=visible, InList=[],
                Shape=types.SimpleNamespace(Solids=[object()], isNull=lambda: False),
            )

        body = obj("Body", "PartDesign::Body")
        assembly = obj("Assembly", "Assembly::AssemblyObject")
        other_assembly = obj("Assembly002", "Assembly::AssemblyObject")
        document = types.SimpleNamespace(Objects=[body, assembly])
        self.assertEqual(namespace["preview_objects"](document), [assembly])
        self.assertEqual(namespace["exportable_objects"](document), [body, assembly])

        document.Objects.append(other_assembly)
        self.assertEqual(namespace["preview_objects"](document), [body, assembly, other_assembly])
        assembly.Visibility = other_assembly.Visibility = False
        self.assertEqual(namespace["preview_objects"](document), [body])

    def test_3d_and_png_preview_sources_export_only_unique_assembly(self):
        namespace = self.freecadcmd_script_namespace()
        shape = types.SimpleNamespace(Solids=[object()], isNull=lambda: False)
        body = types.SimpleNamespace(Name="Body", TypeId="PartDesign::Body", Visibility=True, InList=[], Shape=shape)
        assembly = types.SimpleNamespace(Name="Assembly", TypeId="Assembly::AssemblyObject", Visibility=True, InList=[], Shape=shape)
        document = types.SimpleNamespace(Objects=[body, assembly])
        import_module = types.SimpleNamespace(export=Mock())
        mesh_module = types.SimpleNamespace(export=Mock())
        namespace["export_viewer_preview"] = Mock()
        with patch.dict(sys.modules, {"Import": import_module, "Mesh": mesh_module}):
            result = namespace["create_preview_sources"](
                document, {"revision_code": "R0008"}, Path(self.media_root.name),
            )
        self.assertEqual(import_module.export.call_args.args[0], [assembly])
        self.assertEqual(mesh_module.export.call_args.args[0], [assembly])
        self.assertEqual(namespace["export_viewer_preview"].call_args.args[0], [assembly])
        self.assertEqual(result["preview_mesh_path"], str(Path(self.media_root.name) / "R0008-preview.stl"))

    def test_viewer_export_preserves_each_solid_and_closes_temporary_document(self):
        namespace = self.freecadcmd_script_namespace()
        solids = [object(), object(), object()]
        obj = types.SimpleNamespace(Name="Assembly", Label="Assembly", Shape=types.SimpleNamespace(Solids=solids))
        meshes = []
        def add_object(*args):
            mesh = types.SimpleNamespace()
            meshes.append(mesh)
            return mesh
        preview_doc = types.SimpleNamespace(Name="Preview", addObject=add_object)
        freecad = namespace["FreeCAD"]
        freecad.newDocument = Mock(return_value=preview_doc)
        freecad.closeDocument = Mock()
        meshpart = types.SimpleNamespace(meshFromShape=Mock(side_effect=solids))
        namespace["write_viewer_3mf"] = Mock()
        with patch.dict(sys.modules, {"MeshPart": meshpart}):
            namespace["export_viewer_preview"]([obj], Path("preview.3mf"))
        self.assertEqual([mesh.Mesh for mesh in meshes], solids)
        namespace["write_viewer_3mf"].assert_called_once_with(meshes, ["#8193A1"] * 3, Path("preview.3mf"))
        for call, solid in zip(meshpart.meshFromShape.call_args_list, solids):
            self.assertIs(call.kwargs["Shape"], solid)
            self.assertFalse(call.kwargs["Relative"])
            self.assertLessEqual(call.kwargs["LinearDeflection"], 0.03)
        freecad.closeDocument.assert_called_once_with("Preview")
        namespace["write_viewer_3mf"].side_effect = RuntimeError("export failed")
        with patch.dict(sys.modules, {"MeshPart": types.SimpleNamespace(meshFromShape=Mock())}):
            with self.assertRaisesRegex(RuntimeError, "export failed"):
                namespace["export_viewer_preview"]([obj], Path("preview.3mf"))
        self.assertEqual(freecad.closeDocument.call_count, 2)

    def test_viewer_3mf_keeps_material_assignments_geometry_and_white(self):
        from xml.etree import ElementTree as ET
        namespace = self.freecadcmd_script_namespace()
        points = [types.SimpleNamespace(x=x, y=y, z=0) for x, y in [(0, 0), (1, 0), (0, 1)]]
        meshes = [types.SimpleNamespace(Label=name, Mesh=types.SimpleNamespace(Topology=(points, [(0, 1, 2)])))
                  for name in ["Red", "White", "Red again"]]
        path = Path(self.media_root.name) / "colors.3mf"
        namespace["write_viewer_3mf"](meshes, ["#FF0000", "#FFFFFF", "#FF0000"], path)
        with ZipFile(path) as archive:
            self.assertEqual(set(archive.namelist()), {"3D/3dmodel.model", "_rels/.rels", "[Content_Types].xml"})
            root = ET.fromstring(archive.read("3D/3dmodel.model"))
        ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
        self.assertEqual(root.get("unit"), "millimeter")
        self.assertEqual([m.get("displaycolor") for m in root.findall("m:resources/m:basematerials/m:base", ns)], ["#FF0000", "#FFFFFF"])
        objects = root.findall("m:resources/m:object", ns)
        self.assertEqual([o.get("pindex") for o in objects], ["0", "1", "0"])
        self.assertEqual([o.get("pid") for o in objects], ["1"] * 3)
        self.assertEqual([o.get("name") for o in objects], ["Red", "White", "Red again"])
        for obj in objects:
            self.assertEqual(len(obj.findall("m:mesh/m:vertices/m:vertex", ns)), 3)
            self.assertEqual(obj.find("m:mesh/m:triangles/m:triangle", ns).attrib, {"v1": "0", "v2": "1", "v3": "2"})

    def test_compound_preview_uses_matching_child_color(self):
        namespace = self.freecadcmd_script_namespace()
        solid = Mock()
        other_solid = object()
        child_solid = object()
        solid.isSame.side_effect = lambda candidate: candidate is child_solid
        other = types.SimpleNamespace(Name="Other", Shape=types.SimpleNamespace(Solids=[other_solid]))
        child = types.SimpleNamespace(Name="Child", Shape=types.SimpleNamespace(Solids=[child_solid]))
        compound = types.SimpleNamespace(Name="Assembly", TypeId="Part::Compound", OutList=[other, child])
        self.assertEqual(namespace["solid_viewer_color"](compound, solid, {"Child": "#FF0000", "Assembly": "#FFFFFF"}), "#FF0000")
        self.assertEqual(namespace["solid_viewer_color"](compound, solid, {"Assembly": "#FFFFFF"}), "#FFFFFF")

    def test_linked_preview_uses_source_document_color_and_transformed_geometry(self):
        namespace = self.freecadcmd_script_namespace()
        root_doc = types.SimpleNamespace(Name="Root", FileName="/tmp/Root.FCStd")
        part_doc = types.SimpleNamespace(Name="Deckel", FileName="/tmp/Deckel.FCStd")
        solid = Mock()
        transformed = object()
        solid.isSame.side_effect = lambda other: other is transformed
        body = types.SimpleNamespace(Name="Body", TypeId="PartDesign::Body", Document=part_doc,
                                     Shape=types.SimpleNamespace(Solids=[object()]))
        part = types.SimpleNamespace(Name="Part", Document=part_doc)
        link = types.SimpleNamespace(Name="Deckel", TypeId="App::Link", Document=root_doc,
                                     getSubObjects=lambda: ["Body."], getLinkedObject=lambda: part)
        shapes = {"Deckel.": None, "Deckel.Body.": types.SimpleNamespace(Solids=[transformed])}
        objects = {"Deckel.": link, "Deckel.Body.": body}
        root = types.SimpleNamespace(Name="Assembly", TypeId="Assembly::AssemblyObject", Document=root_doc,
                                     getSubObjects=lambda: ["Deckel."],
                                     getSubObject=lambda path, *args: objects[path] if args else shapes[path])
        self.assertEqual(namespace["solid_viewer_color"](
            root, solid, {"Body": "#FF0000"}, document_colors={
                str(Path("/tmp/Root.FCStd").resolve()): {"Body": "#FF0000"},
                str(Path("/tmp/Deckel.FCStd").resolve()): {"Body": "#F8E45C"},
            }), "#F8E45C")

    def test_copied_compound_solid_requires_coincident_geometry(self):
        namespace = self.freecadcmd_script_namespace()
        bounds = types.SimpleNamespace(XMin=0, YMin=0, ZMin=0, XMax=1, YMax=1, ZMax=1)
        solid = types.SimpleNamespace(Volume=1, BoundBox=bounds, isSame=Mock(return_value=False),
                                      common=Mock(return_value=types.SimpleNamespace(Volume=1)))
        candidate = types.SimpleNamespace(Volume=1, BoundBox=bounds)
        self.assertTrue(namespace["same_viewer_solid"](solid, candidate))
        solid.common.return_value.Volume = 0.5
        self.assertFalse(namespace["same_viewer_solid"](solid, candidate))
        candidate.BoundBox = types.SimpleNamespace(**{**vars(bounds), "XMin": 2})
        solid.common.reset_mock()
        self.assertFalse(namespace["same_viewer_solid"](solid, candidate))
        solid.common.assert_not_called()

    def test_draft_array_preview_preserves_link_color_at_each_placement(self):
        namespace = self.freecadcmd_script_namespace()
        root_doc = types.SimpleNamespace(Name="Root", FileName="/tmp/Root.FCStd")
        source_doc = types.SimpleNamespace(Name="Chip", FileName="/tmp/Chip.FCStd")
        source = types.SimpleNamespace(Name="Body", Document=source_doc)
        link = types.SimpleNamespace(Name="ChipLink", TypeId="App::Link", Document=root_doc,
                                     getSubObjects=lambda: [], getLinkedObject=lambda: source)
        solids = [Mock(), Mock()]
        for solid in solids:
            solid.isSame.side_effect = lambda other, current=solid: other is current
        array = types.SimpleNamespace(Name="Array", TypeId="Part::FeaturePython", ArrayType="ortho",
                                      Document=root_doc, getSubObjects=lambda: ["0.", "1."],
                                      getSubObject=lambda path, *args: link if args else
                                      types.SimpleNamespace(Solids=[solids[int(path[:-1])]]))
        colors = {str(Path("/tmp/Chip.FCStd").resolve()): {"Body": "#ED333B"}}
        self.assertEqual([namespace["solid_viewer_color"](
            array, solid, {}, document_colors=colors) for solid in solids], ["#ED333B"] * 2)

    def fake_freecadcmd(self, result_code):
        script = Path(self.media_root.name) / "fake_freecadcmd.py"
        script.write_text(
            f"""#!/usr/bin/env python3
import json
import sys
from pathlib import Path

spec = json.loads(Path(sys.argv[-2]).read_text())
output_dir = Path(spec["output_dir"])
artifact_path = output_dir / "artifact.step"
artifact_path.write_bytes(b"STEP DATA")
result = {{
    "metadata": {{
        "objects": [
            {{"name": "Body", "label": "Gehaeuse", "type": "PartDesign::Body", "visible": True, "exportable": True}}
        ],
        "varsets": [
            {{"name": "Parameters", "label": "Parameters", "properties": [
                {{"name": "Width", "type": "App::PropertyFloat", "value": "42.0"}}
            ]}}
        ],
    }},
    "artifacts": {json.dumps(result_code)},
}}
Path(sys.argv[-1]).write_text(json.dumps(result))
""",
            encoding="utf-8",
        )
        script.chmod(0o755)
        return str(script)

    def fake_preview_freecadcmd(self, required_files=None):
        required_files = required_files or []
        script = Path(self.media_root.name) / "fake_preview_freecadcmd.py"
        script.write_text(
            """#!/usr/bin/env python3
import json
import sys
from pathlib import Path

spec = json.loads(Path(sys.argv[-2]).read_text())
output_dir = Path(spec["output_dir"])
workdir = Path(spec["fcstd_path"]).parent
missing = [name for name in __REQUIRED_FILES__ if not (workdir / name).exists()]
if missing:
    raise SystemExit("Missing staged files: " + ", ".join(missing))
step_path = output_dir / "preview.step"
stl_path = output_dir / "preview.stl"
step_path.write_bytes(b"STEP DATA")
viewer_path = output_dir / "viewer.3mf"
viewer_path.write_bytes(b"3MF DATA")
stl_path.write_text(
    "solid triangle\\n"
    "facet normal 0 0 1\\n"
    "outer loop\\n"
    "vertex 0 0 0\\n"
    "vertex 10 0 0\\n"
    "vertex 0 10 0\\n"
    "endloop\\n"
    "endfacet\\n"
    "endsolid triangle\\n"
)
result = {
    "metadata": {"objects": [], "varsets": []},
    "preview_mesh_path": str(stl_path),
    "artifacts": [
        {"path": str(step_path), "artifact_type": "step", "view_name": "preview"},
        {"path": str(viewer_path), "artifact_type": "3mf", "view_name": "viewer-preview"}
    ],
}
Path(sys.argv[-1]).write_text(json.dumps(result))
""".replace("__REQUIRED_FILES__", json.dumps(required_files)),
            encoding="utf-8",
        )
        script.chmod(0o755)
        return str(script)

    def test_export_job_stale_seconds_defaults_to_timeout_plus_grace(self):
        with override_settings(FREECADCMD_TIMEOUT_SECONDS=300, EXPORT_JOB_STALE_SECONDS=None):
            self.assertEqual(export_job_stale_seconds(), 600)

    def test_primary_stl_png_job_does_not_start_freecadcmd(self):
        stl_revision = create_revision_from_upload(
            self.part,
            make_stl_upload(),
            self.user,
        )
        job = create_export_job(
            revision=stl_revision,
            job_type=ExportJob.JobType.PNG_VIEWS,
            created_by=self.user,
        )

        with override_settings(FREECADCMD_COMMAND="/does/not/exist"):
            process_export_job(job)

        job.refresh_from_db()
        self.assertEqual(job.status, ExportJob.Status.SUCCEEDED)
        self.assertEqual(
            RevisionArtifact.objects.filter(
                job=job,
                artifact_type=RevisionArtifact.ArtifactType.PNG,
            ).count(),
            len(PNG_VIEW_NAMES),
        )

    def test_recover_stale_export_jobs_marks_old_running_jobs_failed(self):
        job = create_export_job(
            revision=self.revision,
            job_type=ExportJob.JobType.PNG_VIEWS,
            created_by=self.user,
        )
        stale_started_at = timezone.now() - timedelta(minutes=15)
        ExportJob.objects.filter(pk=job.pk).update(
            status=ExportJob.Status.RUNNING,
            started_at=stale_started_at,
        )

        with override_settings(EXPORT_JOB_STALE_SECONDS=600):
            recovered = recover_stale_export_jobs()

        self.assertEqual(len(recovered), 1)
        job.refresh_from_db()
        self.assertEqual(job.status, ExportJob.Status.FAILED)
        self.assertIn("running haengen", job.error)
        self.assertIsNotNone(job.finished_at)
        self.assertTrue(
            AuditEvent.objects.filter(
                action=AuditEvent.Action.EXPORT_JOB_FAILED,
                metadata__job_id=job.id,
                metadata__recovered_stale=True,
            ).exists()
        )

    def test_recover_stale_export_jobs_ignores_recent_running_jobs(self):
        job = create_export_job(
            revision=self.revision,
            job_type=ExportJob.JobType.PNG_VIEWS,
            created_by=self.user,
        )
        ExportJob.objects.filter(pk=job.pk).update(
            status=ExportJob.Status.RUNNING,
            started_at=timezone.now() - timedelta(minutes=2),
        )

        with override_settings(EXPORT_JOB_STALE_SECONDS=600):
            recovered = recover_stale_export_jobs()

        self.assertEqual(recovered, [])
        job.refresh_from_db()
        self.assertEqual(job.status, ExportJob.Status.RUNNING)

    def test_process_queued_export_jobs_recovers_stale_jobs_before_processing(self):
        stale_job = create_export_job(
            revision=self.revision,
            job_type=ExportJob.JobType.INSPECT,
            created_by=self.user,
        )
        queued_job = create_export_job(
            revision=self.revision,
            job_type=ExportJob.JobType.PNG_VIEWS,
            created_by=self.user,
        )
        ExportJob.objects.filter(pk=stale_job.pk).update(
            status=ExportJob.Status.RUNNING,
            started_at=timezone.now() - timedelta(minutes=20),
        )

        def mark_succeeded(job):
            job.status = ExportJob.Status.SUCCEEDED
            job.finished_at = timezone.now()
            job.save(update_fields=["status", "finished_at", "updated_at"])
            return job

        with (
            override_settings(EXPORT_JOB_STALE_SECONDS=600),
            patch("plm.freecadcmd.process_export_job", side_effect=mark_succeeded),
        ):
            processed = process_queued_export_jobs(limit=1)

        stale_job.refresh_from_db()
        self.assertEqual(stale_job.status, ExportJob.Status.FAILED)
        self.assertEqual(len(processed), 1)
        self.assertEqual(processed[0].id, queued_job.id)

    def test_inspect_job_stores_freecadcmd_metadata(self):
        executable = self.fake_freecadcmd([])
        job = create_export_job(
            revision=self.revision,
            job_type=ExportJob.JobType.INSPECT,
            created_by=self.user,
        )

        with override_settings(FREECADCMD_COMMAND=executable):
            process_export_job(job)

        job.refresh_from_db()
        self.revision.refresh_from_db()
        self.assertEqual(job.status, ExportJob.Status.SUCCEEDED)
        self.assertEqual(
            self.revision.extracted_metadata["freecadcmd"]["objects"][0]["name"],
            "Body",
        )
        self.assertEqual(
            self.revision.extracted_metadata["freecadcmd"]["varsets"][0]["properties"][0]["name"],
            "Width",
        )

    def test_export_job_creates_revision_artifact(self):
        executable = self.fake_freecadcmd(
            [{"path": "", "artifact_type": "step", "view_name": ""}]
        )
        # The fake writes artifact.step; point the result at that file at runtime.
        script = Path(executable)
        text = script.read_text()
        text = text.replace('"path": ""', '"path": str(artifact_path)')
        script.write_text(text)
        job = create_export_job(
            revision=self.revision,
            job_type=ExportJob.JobType.EXPORT,
            export_format=ExportJob.ExportFormat.STEP,
            selected_objects=["Body"],
            created_by=self.user,
        )

        with override_settings(FREECADCMD_COMMAND=executable):
            process_export_job(job)

        job.refresh_from_db()
        artifact = RevisionArtifact.objects.get()
        self.assertEqual(job.status, ExportJob.Status.SUCCEEDED)
        self.assertEqual(artifact.artifact_type, RevisionArtifact.ArtifactType.STEP)
        self.assertEqual(artifact.size_bytes, len(b"STEP DATA"))

    def test_png_job_renders_preview_mesh_without_freecad_gui(self):
        executable = self.fake_preview_freecadcmd()
        job = create_export_job(
            revision=self.revision,
            job_type=ExportJob.JobType.PNG_VIEWS,
            created_by=self.user,
        )

        with override_settings(FREECADCMD_COMMAND=executable):
            process_export_job(job)

        job.refresh_from_db()
        self.assertEqual(job.status, ExportJob.Status.SUCCEEDED)
        self.assertEqual(
            RevisionArtifact.objects.filter(
                artifact_type=RevisionArtifact.ArtifactType.STEP,
                view_name="preview",
            ).count(),
            1,
        )
        self.assertEqual(
            RevisionArtifact.objects.filter(
                artifact_type=RevisionArtifact.ArtifactType.THREEMF,
                view_name="viewer-preview",
            ).count(),
            1,
        )
        self.assertEqual(
            RevisionArtifact.objects.filter(
                artifact_type=RevisionArtifact.ArtifactType.PNG,
            ).count(),
            7,
        )

    def test_png_job_stages_referenced_project_files_for_freecadcmd(self):
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload(),
            self.user,
            name="Arbeitsstand",
        )
        revision = snapshot.entries.get(path="Druck.FCStd").revision
        executable = self.fake_preview_freecadcmd(
            ["Box.FCStd", "Deckel.FCStd", "Chip.FCStd"]
        )
        job = create_export_job(
            revision=revision,
            job_type=ExportJob.JobType.PNG_VIEWS,
            created_by=self.user,
        )

        with override_settings(FREECADCMD_COMMAND=executable):
            process_export_job(job)

        job.refresh_from_db()
        self.assertEqual(job.status, ExportJob.Status.SUCCEEDED)
        self.assertEqual(
            RevisionArtifact.objects.filter(
                job=job,
                artifact_type=RevisionArtifact.ArtifactType.PNG,
            ).count(),
            7,
        )

    def test_preview_job_pins_latest_dependencies_and_invalidates_stale_cache(self):
        root_bytes = make_fcstd_bytes(
            "Druck",
            object_type="Assembly::AssemblyObject",
            xlinks=[("Box.FCStd", "Body")],
        )
        first = import_project_snapshot(
            self.project,
            make_project_zip_upload(
                name="first.zip",
                members={
                    "Box.FCStd": make_fcstd_bytes("Box alt"),
                    "Druck.FCStd": root_bytes,
                },
            ),
            self.user,
            name="Erster Stand",
        )
        second = import_project_snapshot(
            self.project,
            make_project_zip_upload(
                name="second.zip",
                members={
                    "Box.FCStd": make_fcstd_bytes("Box neu"),
                    "Druck.FCStd": root_bytes,
                },
            ),
            self.user,
            name="Zweiter Stand",
        )
        root_revision = first.entries.get(path="Druck.FCStd").revision
        self.assertEqual(
            second.entries.get(path="Druck.FCStd").revision_id,
            root_revision.id,
        )
        old_dependency = first.entries.get(path="Box.FCStd").revision
        new_dependency = second.entries.get(path="Box.FCStd").revision
        self.assertNotEqual(old_dependency.id, new_dependency.id)
        job = create_export_job(
            revision=root_revision,
            job_type=ExportJob.JobType.PNG_VIEWS,
            created_by=self.user,
        )

        self.assertEqual(job.parameters["preview_snapshot_id"], second.id)
        artifact = RevisionArtifact.objects.create(
            revision=root_revision, artifact_type="3mf", view_name="viewer-preview",
            original_filename="preview.3mf", sha256="c" * 64, size_bytes=1,
            file=ContentFile(b"x", name="preview.3mf"),
            metadata={"preview_generator_version": PREVIEW_GENERATOR_VERSION, "parameters": job.parameters},
        )
        from .views.common import revision_viewer_artifact, viewer_preview_response
        self.assertEqual(revision_viewer_artifact(root_revision), artifact)
        third = import_project_snapshot(
            self.project,
            make_project_zip_upload(name="third.zip", members={
                "Box.FCStd": make_fcstd_bytes("Box danach"), "Druck.FCStd": root_bytes,
            }), self.user, name="Dritter Stand",
        )
        self.assertIsNone(revision_viewer_artifact(root_revision))
        self.assertEqual(revision_viewer_artifact(root_revision, allow_previous=True), artifact)
        response = viewer_preview_response(artifact)
        self.assertEqual(response["X-PLM-Viewer-Refresh-Required"], "1")
        response.close()
        from .derivatives import revision_has_pending_png_job
        self.assertFalse(revision_has_pending_png_job(root_revision))
        new_dependency.notes = "Änderung der Farbe im Modell"
        new_dependency.save(update_fields=["notes"])
        AuditEvent.objects.create(actor=self.user, action=AuditEvent.Action.CHECKOUT_COMPLETED,
                                  object_repr="Checkout", metadata={
            "part_id": root_revision.part_id, "base_revision_id": root_revision.id,
            "completed_revision_id": None, "revisions": [{"revision_id": new_dependency.id}],
        })
        self.client.force_login(self.user)
        page = self.client.get(reverse("plm:part_detail", args=[root_revision.part_id]))
        self.assertContains(page, "Änderung der Farbe im Modell")
        self.assertContains(page, "Verknüpfte Teile eingecheckt")
        root_revision.refresh_from_db()
        self.assertEqual(root_revision.notes, "")

        with TemporaryDirectory() as temp_dir:
            root_path = stage_revision_inputs(job, Path(temp_dir))
            staged_dependency = root_path.parent / "Box.FCStd"
            # The queued job keeps its pinned inputs even after another check-in.
            with new_dependency.file.open("rb") as source:
                self.assertEqual(staged_dependency.read_bytes(), source.read())

    def test_missing_freecadcmd_marks_job_failed(self):
        job = create_export_job(
            revision=self.revision,
            job_type=ExportJob.JobType.INSPECT,
            created_by=self.user,
        )

        with override_settings(FREECADCMD_COMMAND="/missing/FreeCADCmd"):
            process_export_job(job)

        job.refresh_from_db()
        self.assertEqual(job.status, ExportJob.Status.FAILED)
        self.assertIn("FreeCADCmd wurde nicht gefunden", job.error)

    def test_flatpak_command_gets_tmp_access_for_worker_files(self):
        command = with_flatpak_worker_options(
            [
                "flatpak",
                "run",
                "--branch=stable",
                "--command=FreeCADCmd",
                "org.freecad.FreeCAD",
            ]
        )

        self.assertIn("--filesystem=/tmp", command)
        self.assertLess(command.index("--filesystem=/tmp"), command.index("org.freecad.FreeCAD"))

    def test_png_default_flatpak_fallback_stays_headless(self):
        job = create_export_job(
            revision=self.revision,
            job_type=ExportJob.JobType.PNG_VIEWS,
            created_by=self.user,
        )

        with (
            patch("plm.freecadcmd.shutil.which") as which,
            override_settings(FREECADCMD_COMMAND="FreeCADCmd"),
        ):
            which.side_effect = lambda name: "/usr/bin/flatpak" if name == "flatpak" else None
            command = freecadcmd_command(job)

        self.assertIn("--command=FreeCADCmd", command)
        self.assertNotIn("--command=FreeCAD", command)

    def test_mesh_preview_renderer_creates_png_views(self):
        stl_path = Path(self.media_root.name) / "triangle.stl"
        output_dir = Path(self.media_root.name) / "preview"
        output_dir.mkdir()
        stl_path.write_text(
            """solid triangle
facet normal 0 0 1
outer loop
vertex 0 0 0
vertex 10 0 0
vertex 0 10 0
endloop
endfacet
endsolid triangle
""",
            encoding="utf-8",
        )

        artifacts = render_stl_views(stl_path, output_dir, "R0001", width=80, height=60)

        self.assertEqual(len(artifacts), 7)
        for artifact in artifacts:
            path = Path(artifact["path"])
            self.assertEqual(artifact["artifact_type"], "png")
            self.assertTrue(path.exists())
            self.assertEqual(path.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")

    def test_reader_cannot_create_export_job(self):
        reader = get_user_model().objects.create_user(
            username="reader-job",
            password="test",
        )
        call_command("setup_plm_roles", stdout=StringIO())
        reader.groups.add(Group.objects.get(name=ROLE_READER))
        self.client.force_login(reader)

        response = self.client.post(
            reverse("plm:create_revision_inspect_job", args=[self.revision.id])
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(ExportJob.objects.exists())


class AddonApiWorkflowTests(TestCase):
    def setUp(self):
        self.media_root = TemporaryDirectory()
        self.settings_override = override_settings(
            MEDIA_ROOT=self.media_root.name,
            ALLOWED_HOSTS=["testserver"],
        )
        self.settings_override.enable()
        call_command("setup_plm_roles", stdout=StringIO())

        self.user = get_user_model().objects.create_user(
            username="addon-user",
            password="test",
            is_superuser=True,
        )
        self.project = Project.objects.create(code="PRJ", name="Projekt")
        self.part = Part.objects.create(
            project=self.project,
            number="P-001",
            name="Testteil",
        )

    def tearDown(self):
        self.settings_override.disable()
        self.media_root.cleanup()

    def authorize_token(self, scopes=None, user=None):
        token, raw_token = create_api_token(
            user=user or self.user,
            name="FreeCAD Addon",
            scopes=scopes or [ApiToken.Scope.READ],
        )
        self.client.defaults["HTTP_AUTHORIZATION"] = f"Bearer {raw_token}"
        return token, raw_token

    def post_json(self, url, payload):
        return self.client.post(
            url,
            json.dumps(payload),
            content_type="application/json",
        )

    def test_part_api_orders_revisions_by_number(self):
        older = Revision.objects.create(
            part=self.part, revision_code="R0001", file="older.FCStd",
            original_filename="older.FCStd", sha256="1" * 64,
            size_bytes=1, created_by=self.user,
        )
        current = Revision.objects.create(
            part=self.part, revision_code="R0002", file="current.FCStd",
            original_filename="current.FCStd", sha256="2" * 64,
            size_bytes=1, created_by=self.user,
        )
        Revision.objects.filter(pk=older.pk).update(created_at=current.created_at + timedelta(days=1))
        self.authorize_token([ApiToken.Scope.READ])

        response = self.client.get(reverse("plm:api_part", args=[self.part.id]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["revision_code"] for item in response.json()["revisions"]],
            ["R0002", "R0001"],
        )

    def test_api_lists_projects_and_creates_parts(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.WRITE])

        response = self.client.get(reverse("plm:api_projects"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["projects"][0]["code"], "PRJ")

        response = self.post_json(
            reverse("plm:api_project_parts", args=[self.project.id]),
            {
                "number": "P-002",
                "name": "Addon-Teil",
                "category": Part.Category.PART,
            },
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["part"]["number"], "P-002")
        self.assertTrue(Part.objects.filter(number="P-002").exists())

    def test_api_creates_fcstd_part_revision_and_checkout_atomically(self):
        self.authorize_token([ApiToken.Scope.WRITE, ApiToken.Scope.CHECKOUT])

        response = self.client.post(
            reverse("plm:api_create_fcstd_part", args=[self.project.id]),
            {
                "name": "Klebeschale",
                "category": Part.Category.PART,
                "workspace_hint": "/workspace",
                "file": make_zip_upload(
                    "Klebeschale.FCStd",
                    members={"Document.xml": "<Document />"},
                ),
            },
        )

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        part = Part.objects.get(name="Klebeschale")
        revision = part.revisions.get()
        checkout = part.checkouts.get()
        self.assertEqual(part.number, "P-002")
        self.assertEqual(revision.revision_code, "R0001")
        self.assertEqual(revision.original_filename, "Klebeschale.FCStd")
        self.assertEqual(checkout.status, Checkout.Status.ACTIVE)
        self.assertEqual(checkout.workspace_hint, "/workspace")
        self.assertEqual(payload["part"]["id"], part.id)
        self.assertEqual(payload["revision"]["id"], revision.id)
        self.assertEqual(payload["checkout"]["id"], checkout.id)
        self.assertEqual(payload["manifest"]["base_revision"]["id"], revision.id)

    def test_api_creates_fcstd_part_inside_active_project_checkout(self):
        self.authorize_token([ApiToken.Scope.WRITE, ApiToken.Scope.CHECKOUT])
        root_revision = create_revision_from_upload(
            self.part,
            make_zip_upload("Assembly.FCStd"),
            self.user,
            normalize_plm_revision=True,
        )
        snapshot = ProjectSnapshot.objects.create(
            project=self.project,
            name="Arbeitsstand",
            created_by=self.user,
        )
        ProjectSnapshotEntry.objects.create(
            snapshot=snapshot,
            revision=root_revision,
            path="Assembly.FCStd",
        )
        checkout = create_checkout(root_revision, self.user, snapshot=snapshot)

        response = self.client.post(
            reverse("plm:api_create_fcstd_part", args=[self.project.id]),
            {
                "name": "Deckel",
                "category": Part.Category.PART,
                "checkout_id": checkout.id,
                "source": "addon_local_fcstd",
                "file": make_zip_upload(
                    "Deckel.FCStd",
                    members={"Document.xml": "<Document />"},
                ),
            },
        )

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        part = Part.objects.get(name="Deckel")
        revision = part.revisions.get()
        addition = CheckoutFileAddition.objects.get(checkout=checkout)
        self.assertEqual(addition.revision, revision)
        self.assertEqual(addition.path, "Deckel.FCStd")
        self.assertEqual(payload["checkout"]["id"], checkout.id)
        self.assertEqual(payload["added_file"]["revision_id"], revision.id)
        self.assertIn("Deckel.FCStd", [item["path"] for item in payload["manifest"]["files"]])
        self.assertEqual(
            revision.notes,
            "Vorhandene lokale FreeCAD-Datei im Addon hinzugefügt.",
        )
        self.assertTrue(
            AuditEvent.objects.filter(
                object_repr=str(part), metadata__source="addon_local_fcstd"
            ).exists()
        )

    def test_api_fcstd_part_creation_requires_checkout_scope(self):
        self.authorize_token([ApiToken.Scope.WRITE])

        response = self.client.post(
            reverse("plm:api_create_fcstd_part", args=[self.project.id]),
            {
                "name": "Nicht erlaubt",
                "file": make_zip_upload(
                    "Blocked.FCStd",
                    members={"Document.xml": "<Document />"},
                ),
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Part.objects.filter(name="Nicht erlaubt").exists())

    def test_api_fcstd_part_creation_rolls_back_on_checkout_path_collision(self):
        self.authorize_token([ApiToken.Scope.WRITE, ApiToken.Scope.CHECKOUT])
        root_revision = create_revision_from_upload(
            self.part,
            make_zip_upload("Standalone.FCStd"),
            self.user,
            normalize_plm_revision=True,
        )
        checkout = create_checkout(root_revision, self.user)

        response = self.client.post(
            reverse("plm:api_create_fcstd_part", args=[self.project.id]),
            {
                "name": "Nicht halb anlegen",
                "checkout_id": checkout.id,
                "file": make_zip_upload(
                    "Standalone.FCStd",
                    members={"Document.xml": "<Document />"},
                ),
            },
        )

        self.assertEqual(response.status_code, 409)
        self.assertFalse(Part.objects.filter(name="Nicht halb anlegen").exists())
        self.assertFalse(
            AuditEvent.objects.filter(metadata__source="addon_blank_fcstd").exists()
        )

    def test_api_admin_token_can_update_project_metadata(self):
        self.authorize_token([ApiToken.Scope.ADMIN])

        response = self.post_json(
            reverse("plm:api_project", args=[self.project.id]),
            {
                "code": " neu ",
                "name": " Aktualisiert ",
                "status": Project.Status.ORDER,
                "project_date": "2026-07-08",
                "description": " Via Addon ",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.project.refresh_from_db()
        self.assertEqual(self.project.code, "NEU")
        self.assertEqual(self.project.name, "Aktualisiert")
        self.assertEqual(self.project.status, Project.Status.ORDER)
        self.assertEqual(self.project.project_date.isoformat(), "2026-07-08")
        self.assertEqual(self.project.description, "Via Addon")
        self.assertTrue(
            AuditEvent.objects.filter(
                action=AuditEvent.Action.PROJECT_UPDATED,
                metadata__project_id=self.project.id,
            ).exists()
        )

    def test_api_imports_project_snapshot_into_existing_project(self):
        self.authorize_token([ApiToken.Scope.WRITE])

        response = self.client.post(
            reverse("plm:api_project_snapshot_import", args=[self.project.id]),
            {
                "name": "Arbeitsstand",
                "file": make_project_zip_upload(
                    members={
                        "Box.FCStd": make_fcstd_bytes("Box"),
                        "Assembly.FCStd": make_fcstd_bytes(
                            "Assembly",
                            object_type="Assembly::AssemblyObject",
                            xlinks=[("Box.FCStd", "Body")],
                        ),
                    }
                ),
            },
        )

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.assertEqual(payload["project"]["id"], self.project.id)
        self.assertEqual(payload["snapshot"]["name"], "Arbeitsstand")
        self.assertEqual(payload["import_summary"]["created_parts"], 2)
        self.assertEqual(payload["import_summary"]["created_revisions"], 2)
        self.assertEqual(
            sorted(entry["path"] for entry in payload["snapshot"]["entries"]),
            ["Assembly.FCStd", "Box.FCStd"],
        )
        self.assertTrue(
            Part.objects.filter(
                project=self.project,
                name="Assembly",
                category=Part.Category.ASSEMBLY,
            ).exists()
        )
        self.assertTrue(
            AuditEvent.objects.filter(
                action=AuditEvent.Action.PROJECT_SNAPSHOT_CREATED,
                metadata__project_id=self.project.id,
            ).exists()
        )

    def test_api_creates_project_and_imports_snapshot(self):
        self.authorize_token([ApiToken.Scope.ADMIN])

        response = self.client.post(
            reverse("plm:api_project_import"),
            {
                "code": " imp ",
                "name": "Importprojekt",
                "status": Project.Status.ORDER,
                "project_date": "2026-07-08",
                "description": "Via Addon",
                "snapshot_name": "Initial",
                "file": make_project_zip_upload(
                    members={
                        "parts/Box.FCStd": make_fcstd_bytes("Box", freecad_id="BOX-001"),
                        "Assembly.FCStd": make_fcstd_bytes(
                            "Assembly",
                            object_type="Assembly::AssemblyObject",
                            xlinks=[("parts/Box.FCStd", "Body")],
                        ),
                    }
                ),
            },
        )

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        project = Project.objects.get(code="IMP")
        self.assertEqual(project.name, "Importprojekt")
        self.assertEqual(project.status, Project.Status.ORDER)
        self.assertEqual(project.project_date.isoformat(), "2026-07-08")
        self.assertEqual(project.description, "Via Addon")
        self.assertEqual(payload["project"]["id"], project.id)
        self.assertEqual(payload["snapshot"]["name"], "Initial")
        self.assertEqual(
            sorted(entry["path"] for entry in payload["snapshot"]["entries"]),
            ["Assembly.FCStd", "parts/Box.FCStd"],
        )
        self.assertTrue(project.parts.filter(number="BOX-001").exists())

    def test_api_snapshot_import_requires_write_scope(self):
        self.authorize_token([ApiToken.Scope.READ])

        response = self.client.post(
            reverse("plm:api_project_snapshot_import", args=[self.project.id]),
            {"name": "Arbeitsstand", "file": make_project_zip_upload()},
        )

        self.assertEqual(response.status_code, 403)

    def test_api_rejects_missing_authentication(self):
        response = self.client.get(reverse("plm:api_projects"))

        self.assertEqual(response.status_code, 401)

    def test_api_creates_updates_and_downloads_slicer_project(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.WRITE])
        revision = create_revision_from_upload(
            self.part, make_zip_upload("Part.FCStd"), self.user
        )
        first_upload = make_3mf_upload("Part_R0001.3mf")

        created = self.client.post(
            reverse("plm:api_revision_slicer_project", args=[revision.id]),
            {
                "file": first_upload,
                "label": "Druckprojekt",
                "slicer_name": "Bambu Studio",
            },
        )

        self.assertEqual(created.status_code, 201)
        first_payload = created.json()["slicer_project"]
        self.assertEqual(first_payload["file_type"], "slicer_project_3mf")
        self.assertEqual(first_payload["status"], ManufacturingFile.Status.DRAFT)
        self.assertTrue(first_payload["metadata"]["editable_working_copy"])
        self.assertEqual(ManufacturingFile.objects.count(), 1)

        duplicate = self.client.post(
            reverse("plm:api_revision_slicer_project", args=[revision.id]),
            {"file": make_3mf_upload("Part_R0001.3mf")},
        )
        self.assertEqual(duplicate.status_code, 200)
        self.assertFalse(duplicate.json()["changed"])

        second_upload = make_3mf_upload(
            "Part_R0001.3mf",
            members={
                "3D/3dmodel.model": MINIMAL_3MF_MODEL.replace(
                    'vertex x="1"', 'vertex x="2"'
                ),
                "Metadata/project_settings.config": "layer_height = 0.12",
            },
        )
        updated = self.client.post(
            reverse("plm:api_revision_slicer_project", args=[revision.id]),
            {
                "file": second_upload,
                "base_sha256": first_payload["sha256"],
            },
        )

        self.assertEqual(updated.status_code, 200)
        second_payload = updated.json()["slicer_project"]
        self.assertNotEqual(second_payload["sha256"], first_payload["sha256"])
        self.assertEqual(second_payload["metadata"]["sync_generation"], 2)
        self.assertEqual(ManufacturingFile.objects.count(), 1)

        current = self.client.get(
            reverse("plm:api_revision_slicer_project", args=[revision.id])
        )
        self.assertEqual(current.status_code, 200)
        self.assertEqual(
            current.json()["slicer_project"]["sha256"], second_payload["sha256"]
        )

        download = self.client.get(
            reverse("plm:api_manufacturing_file", args=[second_payload["id"]])
        )
        self.assertEqual(download.status_code, 200)
        self.assertEqual(
            b"".join(download.streaming_content), make_3mf_upload(
                "Part_R0001.3mf",
                members={
                    "3D/3dmodel.model": MINIMAL_3MF_MODEL.replace(
                        'vertex x="1"', 'vertex x="2"'
                    ),
                    "Metadata/project_settings.config": "layer_height = 0.12",
                },
            ).read(),
        )

    def test_api_rejects_stale_slicer_project_upload(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.WRITE])
        revision = create_revision_from_upload(
            self.part, make_zip_upload("Part.FCStd"), self.user
        )
        project, _created, _changed = sync_slicer_project_from_upload(
            revision=revision,
            uploaded_file=make_3mf_upload(),
            uploaded_by=self.user,
        )

        response = self.client.post(
            reverse("plm:api_revision_slicer_project", args=[revision.id]),
            {
                "file": make_3mf_upload(
                    members={
                        "3D/3dmodel.model": MINIMAL_3MF_MODEL.replace(
                            'vertex x="1"', 'vertex x="3"'
                        )
                    }
                ),
                "base_sha256": "0" * 64,
            },
        )

        self.assertEqual(response.status_code, 409)
        project.refresh_from_db()
        self.assertNotEqual(project.sha256, "0" * 64)

    def test_api_rejects_geometryless_slicer_project(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.WRITE])
        revision = create_revision_from_upload(
            self.part, make_zip_upload("Part.FCStd"), self.user
        )

        response = self.client.post(
            reverse("plm:api_revision_slicer_project", args=[revision.id]),
            {
                "file": make_3mf_upload(
                    members={
                        "3D/3dmodel.model": (
                            '<model xmlns="http://schemas.microsoft.com/'
                            '3dmanufacturing/core/2015/02"><resources /></model>'
                        )
                    }
                )
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("Geometriedreieck", response.json()["error"])
        self.assertFalse(revision.manufacturing_files.exists())

    def test_api_slicer_project_requires_write_scope_and_editor_role(self):
        revision = create_revision_from_upload(
            self.part, make_zip_upload("Part.FCStd"), self.user
        )
        self.authorize_token([ApiToken.Scope.READ])
        response = self.client.post(
            reverse("plm:api_revision_slicer_project", args=[revision.id]),
            {"file": make_3mf_upload()},
        )
        self.assertEqual(response.status_code, 403)

    def test_api_rejects_browser_session_without_token(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("plm:api_projects"))

        self.assertEqual(response.status_code, 401)

    def test_read_token_lists_projects_and_updates_last_used(self):
        token, raw_token = self.authorize_token([ApiToken.Scope.READ])

        response = self.client.get(reverse("plm:api_projects"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["projects"][0]["code"], "PRJ")
        token.refresh_from_db()
        self.assertIsNotNone(token.last_used_at)
        self.assertNotEqual(token.token_hash, raw_token)
        self.assertTrue(token.token_hash)

    def test_read_token_cannot_create_part(self):
        self.authorize_token([ApiToken.Scope.READ])

        response = self.post_json(
            reverse("plm:api_project_parts", args=[self.project.id]),
            {
                "number": "P-002",
                "name": "Nicht erlaubt",
                "category": Part.Category.PART,
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Part.objects.filter(number="P-002").exists())

    def test_write_token_can_create_part_when_user_role_allows_it(self):
        self.authorize_token([ApiToken.Scope.WRITE])

        response = self.post_json(
            reverse("plm:api_project_parts", args=[self.project.id]),
            {
                "number": "P-002",
                "name": "Token-Teil",
                "category": Part.Category.PART,
            },
        )

        self.assertEqual(response.status_code, 201)
        self.assertTrue(Part.objects.filter(number="P-002").exists())

    def test_write_token_still_respects_django_roles(self):
        reader = get_user_model().objects.create_user(username="api-reader")
        reader.groups.add(Group.objects.get(name=ROLE_READER))
        self.authorize_token([ApiToken.Scope.WRITE], user=reader)

        response = self.post_json(
            reverse("plm:api_project_parts", args=[self.project.id]),
            {
                "number": "P-002",
                "name": "Nicht erlaubt",
                "category": Part.Category.PART,
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Part.objects.filter(number="P-002").exists())

    def test_revoked_token_is_rejected(self):
        token, _raw_token = self.authorize_token([ApiToken.Scope.READ])
        token.revoked_at = timezone.now()
        token.save(update_fields=["revoked_at", "updated_at"])

        response = self.client.get(reverse("plm:api_projects"))

        self.assertEqual(response.status_code, 401)

    def test_unknown_token_is_rejected(self):
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer plm_pat_unknown"

        response = self.client.get(reverse("plm:api_projects"))

        self.assertEqual(response.status_code, 401)

    def test_expired_token_is_rejected(self):
        self.authorize_token([ApiToken.Scope.READ])
        token = ApiToken.objects.get()
        token.expires_at = timezone.now() - timedelta(minutes=1)
        token.save(update_fields=["expires_at", "updated_at"])

        response = self.client.get(reverse("plm:api_projects"))

        self.assertEqual(response.status_code, 401)

    def test_checkout_manifest_contains_snapshot_exact_dependencies(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload(),
            self.user,
            name="Arbeitsstand",
        )
        root_revision = Revision.objects.get(part__name="Druck")

        response = self.post_json(
            reverse("plm:api_revision_checkout", args=[root_revision.id]),
            {"snapshot_id": snapshot.id, "workspace_hint": "~/FreeCAD-PLM/PRJ"},
        )

        self.assertEqual(response.status_code, 201)
        manifest = response.json()["manifest"]
        self.assertEqual(manifest["snapshot"]["id"], snapshot.id)
        self.assertEqual(manifest["part"]["number"], "A-001")
        self.assertEqual(
            sorted(item["path"] for item in manifest["files"]),
            ["Box.FCStd", "Chip.FCStd", "Deckel.FCStd", "Druck.FCStd"],
        )
        self.assertEqual(Checkout.objects.get().status, Checkout.Status.ACTIVE)

    def test_checkout_without_snapshot_can_add_part_and_create_snapshot(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])
        root_revision = create_revision_from_upload(
            self.part,
            fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Pferdekopf"), "R0001"),
                name="Pferdekopf.FCStd",
            ),
            self.user,
        )
        extra_part = Part.objects.create(
            project=self.project,
            number="P-002",
            name="Befestigungsscheibe",
        )
        extra_revision = create_revision_from_upload(
            extra_part,
            fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Scheibe"), "R0001"),
                name="Scheibe.FCStd",
            ),
            self.user,
        )
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[root_revision.id]),
            {},
        )
        self.assertEqual(checkout_response.status_code, 201)
        self.assertIsNone(checkout_response.json()["checkout"]["snapshot_id"])
        checkout_id = checkout_response.json()["checkout"]["id"]

        response = self.post_json(
            reverse("plm:api_checkout_add_file", args=[checkout_id]),
            {"revision_id": extra_revision.id},
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["added_file"]["path"], "Scheibe.FCStd")
        self.assertEqual(
            {entry["path"] for entry in response.json()["manifest"]["files"]},
            {"Pferdekopf.FCStd", "Scheibe.FCStd"},
        )

        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {"files_metadata": "[]", "change_summary": "Scheibe hinzugefügt."},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["checkout"]["status"], Checkout.Status.COMPLETED)
        snapshot = self.project.snapshots.get()
        self.assertEqual(snapshot.entries.get(path="Pferdekopf.FCStd").revision_id, root_revision.id)
        self.assertEqual(snapshot.entries.get(path="Scheibe.FCStd").revision_id, extra_revision.id)

    def test_checkout_can_add_unlinked_part_and_complete_snapshot(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload(
                members={
                    "praxis/Box.FCStd": make_fcstd_bytes("Box"),
                    "praxis/Druck.FCStd": make_fcstd_bytes(
                        "Druck",
                        object_type="Assembly::AssemblyObject",
                        xlinks=[("Box.FCStd", "Body")],
                    ),
                }
            ),
            self.user,
            name="Arbeitsstand",
        )
        root_revision = Revision.objects.get(part__name="Druck")
        extra_part = Part.objects.create(
            project=self.project,
            number="P-099",
            name="Big Bottle",
        )
        extra_revision = create_revision_from_upload(
            extra_part,
            fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Big Bottle"), "R0001"),
                name="bigBottle.FCStd",
            ),
            self.user,
        )
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[root_revision.id]),
            {"snapshot_id": snapshot.id},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]

        response = self.post_json(
            reverse("plm:api_checkout_add_file", args=[checkout_id]),
            {"revision_id": extra_revision.id},
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["added_file"]["path"], "praxis/bigBottle.FCStd")
        self.assertEqual(
            response.json()["manifest"]["added_paths"],
            ["praxis/bigBottle.FCStd"],
        )
        self.assertTrue(
            CheckoutFileAddition.objects.filter(
                checkout_id=checkout_id,
                revision=extra_revision,
                path="praxis/bigBottle.FCStd",
            ).exists()
        )

        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {
                "files_metadata": "[]",
                "change_summary": "Big Bottle zum Projektstand hinzugefügt.",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["checkout"]["status"], Checkout.Status.COMPLETED)
        completed_snapshot = self.project.snapshots.order_by("-created_at").first()
        self.assertNotEqual(completed_snapshot.id, snapshot.id)
        self.assertEqual(
            completed_snapshot.entries.get(path="praxis/bigBottle.FCStd").revision_id,
            extra_revision.id,
        )
        self.assertTrue(
            AuditEvent.objects.filter(
                action=AuditEvent.Action.CHECKOUT_FILE_ADDED,
                metadata__checkout_id=checkout_id,
                metadata__path="praxis/bigBottle.FCStd",
            ).exists()
        )

    def test_removing_pending_addition_cancels_it(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload(),
            self.user,
            name="Arbeitsstand",
        )
        root_revision = Revision.objects.get(part__name="Druck")
        extra_part = Part.objects.create(
            project=self.project,
            number="P-099",
            name="Big Bottle",
        )
        extra_revision = create_revision_from_upload(
            extra_part,
            fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Big Bottle"), "R0001"),
                name="bigBottle.FCStd",
            ),
            self.user,
        )
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[root_revision.id]),
            {"snapshot_id": snapshot.id},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]
        self.post_json(
            reverse("plm:api_checkout_add_file", args=[checkout_id]),
            {"revision_id": extra_revision.id},
        )

        response = self.post_json(
            reverse("plm:api_checkout_remove_file", args=[checkout_id]),
            {"path": "bigBottle.FCStd"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["manifest"]["added_paths"], [])
        self.assertFalse(CheckoutFileAddition.objects.filter(checkout_id=checkout_id).exists())
        checkout = Checkout.objects.get(id=checkout_id)
        self.assertEqual(checkout.removed_paths, [])

    def test_checkout_cannot_add_part_with_active_checkout(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload(),
            self.user,
            name="Arbeitsstand",
        )
        root_revision = Revision.objects.get(part__name="Druck")
        extra_part = Part.objects.create(
            project=self.project,
            number="P-099",
            name="Big Bottle",
        )
        extra_revision = create_revision_from_upload(
            extra_part,
            fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Big Bottle"), "R0001"),
                name="bigBottle.FCStd",
            ),
            self.user,
        )
        create_checkout(extra_revision, self.user)
        master_checkout = create_checkout(root_revision, self.user, snapshot=snapshot)

        response = self.post_json(
            reverse("plm:api_checkout_add_file", args=[master_checkout.id]),
            {"revision_id": extra_revision.id},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()["error"],
            "Das hinzuzufügende Teil ist bereits eigenständig ausgecheckt.",
        )
        self.assertFalse(CheckoutFileAddition.objects.exists())

    def test_checkout_can_remove_non_root_file_from_manifest(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload(),
            self.user,
            name="Arbeitsstand",
        )
        root_revision = Revision.objects.get(part__name="Druck")
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[root_revision.id]),
            {"snapshot_id": snapshot.id},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]

        response = self.post_json(
            reverse("plm:api_checkout_remove_file", args=[checkout_id]),
            {"path": "Box.FCStd"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["removed_file"]["path"], "Box.FCStd")
        self.assertEqual(response.json()["manifest"]["removed_paths"], ["Box.FCStd"])
        self.assertNotIn(
            "Box.FCStd",
            [item["path"] for item in response.json()["manifest"]["files"]],
        )
        checkout = Checkout.objects.get(id=checkout_id)
        self.assertEqual(checkout.removed_paths, ["Box.FCStd"])
        self.assertTrue(
            AuditEvent.objects.filter(
                action=AuditEvent.Action.CHECKOUT_FILE_REMOVED,
                metadata__checkout_id=checkout_id,
                metadata__path="Box.FCStd",
            ).exists()
        )

    def test_checkout_cannot_remove_root_file(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload(),
            self.user,
            name="Arbeitsstand",
        )
        root_revision = Revision.objects.get(part__name="Druck")
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[root_revision.id]),
            {"snapshot_id": snapshot.id},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]

        response = self.post_json(
            reverse("plm:api_checkout_remove_file", args=[checkout_id]),
            {"path": "Druck.FCStd"},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()["error"],
            "Das Hauptteil kann nicht aus dem Checkout entfernt werden.",
        )
        self.assertEqual(Checkout.objects.get(id=checkout_id).removed_paths, [])

    def test_removal_only_checkin_creates_snapshot_without_removed_file(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload(),
            self.user,
            name="Arbeitsstand",
        )
        root_revision = Revision.objects.get(part__name="Druck")
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[root_revision.id]),
            {"snapshot_id": snapshot.id},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]
        self.post_json(
            reverse("plm:api_checkout_remove_file", args=[checkout_id]),
            {"path": "Box.FCStd"},
        )

        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {
                "files_metadata": "[]",
                "change_summary": "Box aus Projektstand entfernt.",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["checkout"]["status"], Checkout.Status.COMPLETED)
        checkout = Checkout.objects.get(id=checkout_id)
        self.assertEqual(checkout.status, Checkout.Status.COMPLETED)
        self.assertIsNone(checkout.completed_revision)
        completed_snapshot = self.project.snapshots.order_by("-created_at").first()
        self.assertNotEqual(completed_snapshot.id, snapshot.id)
        self.assertEqual(
            list(completed_snapshot.entries.values_list("path", flat=True)),
            ["Chip.FCStd", "Deckel.FCStd", "Druck.FCStd", "Zusammenbau.FCStd"],
        )

    def test_checkout_rejects_snapshot_from_different_project(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])
        other_project = Project.objects.create(code="OTHER", name="Anderes Projekt")
        foreign_snapshot = import_project_snapshot(
            other_project,
            make_project_zip_upload("foreign.zip"),
            self.user,
            name="Fremdstand",
        )
        root_revision = create_revision_from_upload(
            self.part,
            make_zip_upload(),
            self.user,
        )

        response = self.post_json(
            reverse("plm:api_revision_checkout", args=[root_revision.id]),
            {"snapshot_id": foreign_snapshot.id},
        )

        self.assertEqual(response.status_code, 404)
        self.assertFalse(Checkout.objects.exists())

    def test_read_token_fetches_single_revision_manifest_without_checkout(self):
        self.authorize_token([ApiToken.Scope.READ])
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)

        response = self.client.get(
            reverse("plm:api_revision_manifest", args=[revision.id])
        )

        self.assertEqual(response.status_code, 200)
        expected_download_url = (
            f"http://testserver{reverse('plm:api_revision_file', args=[revision.id])}"
        )
        manifest = response.json()["manifest"]
        self.assertEqual(manifest["part"]["number"], "P-001")
        self.assertEqual(manifest["revision"]["id"], revision.id)
        self.assertEqual(manifest["revision"]["download_url"], expected_download_url)
        self.assertIsNone(manifest["snapshot"])
        self.assertEqual(len(manifest["files"]), 1)
        self.assertEqual(
            manifest["files"][0],
            {
                "path": "part.FCStd",
                "is_root": True,
                "revision_id": revision.id,
                "part_id": self.part.id,
                "part_number": "P-001",
                "revision_code": "R0001",
                "filename": "part.FCStd",
                "file_format": "fcstd",
                "sha256": revision.sha256,
                "size_bytes": revision.size_bytes,
                "download_url": expected_download_url,
                "reference_files": [],
            },
        )
        self.assertFalse(Checkout.objects.exists())

    def test_revision_manifest_with_snapshot_contains_exact_dependencies(self):
        self.authorize_token([ApiToken.Scope.READ])
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload(),
            self.user,
            name="Arbeitsstand",
        )
        root_revision = Revision.objects.get(part__name="Druck")

        response = self.client.get(
            reverse("plm:api_revision_manifest", args=[root_revision.id]),
            {"snapshot_id": snapshot.id},
        )

        self.assertEqual(response.status_code, 200)
        manifest = response.json()["manifest"]
        self.assertEqual(manifest["snapshot"]["id"], snapshot.id)
        self.assertEqual(manifest["revision"]["id"], root_revision.id)
        self.assertEqual(
            sorted(item["path"] for item in manifest["files"]),
            ["Box.FCStd", "Chip.FCStd", "Deckel.FCStd", "Druck.FCStd"],
        )
        self.assertEqual(
            [item["path"] for item in manifest["files"] if item["is_root"]],
            ["Druck.FCStd"],
        )
        self.assertTrue(all(item["download_url"] for item in manifest["files"]))
        self.assertFalse(Checkout.objects.exists())

    def test_revision_manifest_rejects_referenced_revision_without_snapshot(self):
        self.authorize_token([ApiToken.Scope.READ])
        revision = create_revision_from_upload(
            self.part,
            make_zip_upload(
                members={
                    "Document.xml": freecad_document_xml(
                        "Druck",
                        xlinks=[("Box.FCStd", "Body")],
                    ),
                }
            ),
            self.user,
            normalize_plm_revision=True,
        )

        response = self.client.get(
            reverse("plm:api_revision_manifest", args=[revision.id])
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()["error"],
            "Referenzierte Revisionen koennen nur mit Projektstand geladen werden.",
        )
        self.assertFalse(Checkout.objects.exists())

    def test_checkout_token_lists_only_own_active_checkouts(self):
        other_user = get_user_model().objects.create_user(username="other-addon-user")
        active_revision = create_revision_from_upload(
            self.part,
            make_zip_upload("active.FCStd"),
            self.user,
        )
        active_checkout = create_checkout(
            base_revision=active_revision,
            checked_out_by=self.user,
            workspace_hint="/home/ralf/FreeCAD-PLM",
        )
        other_part = Part.objects.create(
            project=self.project,
            number="P-002",
            name="Fremdes Teil",
        )
        other_revision = create_revision_from_upload(
            other_part,
            make_zip_upload("other.FCStd"),
            self.user,
        )
        other_checkout = create_checkout(
            base_revision=other_revision,
            checked_out_by=other_user,
        )
        completed_part = Part.objects.create(
            project=self.project,
            number="P-003",
            name="Eingechecktes Teil",
        )
        completed_revision = create_revision_from_upload(
            completed_part,
            make_zip_upload("completed.FCStd"),
            self.user,
        )
        completed_checkout = create_checkout(
            base_revision=completed_revision,
            checked_out_by=self.user,
        )
        completed_checkout.status = Checkout.Status.COMPLETED
        completed_checkout.completed_at = timezone.now()
        completed_checkout.save(update_fields=["status", "completed_at", "updated_at"])
        canceled_part = Part.objects.create(
            project=self.project,
            number="P-004",
            name="Abgebrochenes Teil",
        )
        canceled_revision = create_revision_from_upload(
            canceled_part,
            make_zip_upload("canceled.FCStd"),
            self.user,
        )
        canceled_checkout = create_checkout(
            base_revision=canceled_revision,
            checked_out_by=self.user,
        )
        canceled_checkout.status = Checkout.Status.CANCELED
        canceled_checkout.canceled_at = timezone.now()
        canceled_checkout.save(update_fields=["status", "canceled_at", "updated_at"])
        self.authorize_token([ApiToken.Scope.CHECKOUT])

        response = self.client.get(reverse("plm:api_active_checkouts"))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload["checkouts"]), 1)
        checkout = payload["checkouts"][0]
        self.assertEqual(checkout["id"], active_checkout.id)
        self.assertEqual(checkout["status"], Checkout.Status.ACTIVE)
        self.assertEqual(checkout["workspace_hint"], "/home/ralf/FreeCAD-PLM")
        self.assertEqual(checkout["project"]["code"], "PRJ")
        self.assertEqual(checkout["part"]["number"], "P-001")
        self.assertEqual(checkout["revision"]["id"], active_revision.id)
        self.assertEqual(
            checkout["manifest_url"],
            reverse("plm:api_checkout_manifest", args=[active_checkout.id]),
        )
        self.assertNotEqual(checkout["id"], other_checkout.id)
        self.assertNotEqual(checkout["id"], completed_checkout.id)
        self.assertNotEqual(checkout["id"], canceled_checkout.id)

    def test_read_token_cannot_list_active_checkouts(self):
        self.authorize_token([ApiToken.Scope.READ])

        response = self.client.get(reverse("plm:api_active_checkouts"))

        self.assertEqual(response.status_code, 403)

    def test_active_checkout_manifest_url_can_be_loaded(self):
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        checkout = create_checkout(
            base_revision=revision,
            checked_out_by=self.user,
        )
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])

        active_response = self.client.get(reverse("plm:api_active_checkouts"))
        manifest_url = active_response.json()["checkouts"][0]["manifest_url"]
        manifest_response = self.client.get(manifest_url)

        self.assertEqual(manifest_response.status_code, 200)
        self.assertEqual(manifest_response.json()["checkout"]["id"], checkout.id)
        self.assertEqual(
            manifest_response.json()["manifest"]["files"][0]["is_root"],
            True,
        )

    def test_second_active_checkout_for_same_part_is_rejected(self):
        self.authorize_token([ApiToken.Scope.CHECKOUT])
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        url = reverse("plm:api_revision_checkout", args=[revision.id])

        first = self.post_json(url, {})
        second = self.post_json(url, {})

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(Checkout.objects.count(), 1)

    def test_checkin_creates_new_revision_and_completes_checkout(self):
        self.authorize_token([ApiToken.Scope.CHECKOUT])
        create_revision_from_upload(self.part, make_zip_upload(), self.user)
        base_revision = Revision.objects.get(revision_code="R0001")
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[base_revision.id]),
            {},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]
        updated_data = fcstd_with_plm_revision(
            make_fcstd_bytes("Updated Part"),
            "R0002",
        )

        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {
                "file": SimpleUploadedFile("updated.FCStd", updated_data),
                "change_summary": "Geometrie angepasst.",
            },
        )

        self.assertEqual(response.status_code, 201)
        checkout = Checkout.objects.get(id=checkout_id)
        revision = Revision.objects.get(revision_code="R0002")
        self.assertEqual(checkout.status, Checkout.Status.COMPLETED)
        self.assertEqual(checkout.completed_revision, revision)
        self.assertEqual(revision.notes, "Geometrie angepasst.")

    def test_checkin_normalizes_plm_revision_for_older_base_revision(self):
        self.authorize_token([ApiToken.Scope.CHECKOUT])
        base_revision = create_revision_from_upload(
            self.part,
            make_zip_upload(),
            self.user,
        )
        create_revision_from_upload(
            self.part,
            fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Neuer Serverstand"), "R0002"),
                name="part.FCStd",
            ),
            self.user,
        )
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[base_revision.id]),
            {},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]
        updated_data = fcstd_with_plm_revision(
            make_fcstd_bytes("Updated Part"),
            "R0002",
        )

        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {
                "file": SimpleUploadedFile("updated.FCStd", updated_data),
                "change_summary": "Aeltere Basis aktualisiert.",
            },
        )

        self.assertEqual(response.status_code, 201, response.content)
        checkout = Checkout.objects.get(id=checkout_id)
        revision = Revision.objects.get(part=self.part, revision_code="R0003")
        self.assertEqual(checkout.status, Checkout.Status.COMPLETED)
        self.assertEqual(checkout.completed_revision, revision)
        stored = validate_fcstd_upload(revision.file)
        self.assertEqual(
            stored["freecad_document"]["properties"]["PLMRevision"],
            "R0003",
        )

    def test_checkin_queues_derivative_jobs_for_new_revision(self):
        self.authorize_token([ApiToken.Scope.CHECKOUT])
        create_revision_from_upload(self.part, make_zip_upload(), self.user)
        base_revision = Revision.objects.get(revision_code="R0001")
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[base_revision.id]),
            {},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]
        updated_data = fcstd_with_plm_revision(
            make_fcstd_bytes("Updated Part"),
            "R0002",
        )

        with override_settings(PROCESS_EXPORT_JOBS_INLINE=False):
            response = self.client.post(
                reverse("plm:api_checkout_checkin", args=[checkout_id]),
                {
                    "file": SimpleUploadedFile("updated.FCStd", updated_data),
                    "change_summary": "Geometrie angepasst.",
                },
            )

        self.assertEqual(response.status_code, 201)
        revision = Revision.objects.get(revision_code="R0002")
        self.assertEqual(
            set(
                revision.export_jobs.values_list("job_type", "status")
            ),
            {
                (ExportJob.JobType.INSPECT, ExportJob.Status.QUEUED),
                (ExportJob.JobType.PNG_VIEWS, ExportJob.Status.QUEUED),
            },
        )

    def test_checkin_ignores_technical_only_single_file_change(self):
        self.authorize_token([ApiToken.Scope.CHECKOUT])
        create_revision_from_upload(self.part, make_zip_upload(), self.user)
        base_revision = Revision.objects.get(revision_code="R0001")
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[base_revision.id]),
            {},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]
        noisy_data = noisy_fcstd_bytes(make_zip_upload().read(), plm_revision="R0002")

        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {
                "file": SimpleUploadedFile("updated.FCStd", noisy_data),
                "change_summary": "Nur gespeichert.",
            },
        )

        self.assertEqual(response.status_code, 200)
        checkout = Checkout.objects.get(id=checkout_id)
        self.assertEqual(checkout.status, Checkout.Status.ACTIVE)
        self.assertIsNone(checkout.completed_revision)
        self.assertEqual(Revision.objects.count(), 1)
        payload = response.json()
        self.assertIsNone(payload["revision"])
        self.assertEqual(payload["revisions"], [])
        self.assertEqual(
            payload["ignored_files"],
            [{"path": "part.FCStd", "reason": "no_model_change"}],
        )

    def test_color_only_checkin_creates_revision_with_old_signature_cache(self):
        self.authorize_token([ApiToken.Scope.CHECKOUT])
        for modern in (False, True):
            with self.subTest(modern=modern):
                part = Part.objects.create(project=self.project, number=f"COLOR-{modern}", name="Farbtest")
                source = colored_fcstd_bytes(make_zip_upload().read(), 0xff0000ff, modern=modern)
                revision = create_revision_from_upload(part, SimpleUploadedFile("part.FCStd", source), self.user)
                metadata = revision.extracted_metadata
                metadata["technical_signature"]["rules_version"] = 3
                revision.save(update_fields=["extracted_metadata"])
                checkout_id = self.post_json(reverse("plm:api_revision_checkout", args=[revision.id]), {}).json()["checkout"]["id"]
                blue = colored_fcstd_bytes(source, 0x0000ffff, modern=modern)
                from .cad_files import validate_project_file_upload
                with patch("plm.services.checkouts.validate_project_file_upload", wraps=validate_project_file_upload) as validate, patch("plm.services.revisions.validate_project_file_upload", wraps=validate_project_file_upload) as revalidate:
                    response = self.client.post(reverse("plm:api_checkout_checkin", args=[checkout_id]), {
                        "file": SimpleUploadedFile("part.FCStd", fcstd_with_plm_revision(blue, "R0002")),
                        "change_summary": "Nur Farbe geändert.",
                    })
                self.assertEqual(validate.call_count, 1)
                self.assertEqual(revalidate.call_count, 0)
                self.assertEqual(response.status_code, 201, response.content)
                self.assertEqual(part.revisions.count(), 2)
                checkout = Checkout.objects.get(id=checkout_id)
                self.assertIsNotNone(checkout.completed_revision)
                self.assertEqual(checkout.completed_revision.revision_code, "R0002")

    def test_checkin_recalculates_base_signature_after_rules_update(self):
        self.authorize_token([ApiToken.Scope.CHECKOUT])
        legacy, migrated = freecad_build_migration_bytes()
        base_revision = create_revision_from_upload(
            self.part,
            SimpleUploadedFile("part.FCStd", legacy),
            self.user,
            normalize_plm_revision=True,
        )
        extracted_metadata = dict(base_revision.extracted_metadata)
        extracted_metadata["technical_signature"] = {
            "rules_version": 2,
            "document_xml_sha256": "0" * 64,
            "diagnostic_hashes": {"brep": {}},
        }
        base_revision.extracted_metadata = extracted_metadata
        base_revision.save(update_fields=["extracted_metadata"])
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[base_revision.id]),
            {},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]

        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {
                "file": SimpleUploadedFile(
                    "updated.FCStd",
                    fcstd_with_plm_revision(migrated, "R0002"),
                ),
                "change_summary": "Nur mit neuer FreeCAD-Version gespeichert.",
            },
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Revision.objects.count(), 1)
        self.assertEqual(
            response.json()["ignored_files"],
            [{"path": "part.FCStd", "reason": "no_model_change"}],
        )

    def test_multi_file_checkin_can_update_referenced_file_only(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload(),
            self.user,
            name="Arbeitsstand",
        )
        root_revision = Revision.objects.get(part__name="Druck")
        box_revision = Revision.objects.get(part__name="Box")
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[root_revision.id]),
            {"snapshot_id": snapshot.id},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]
        updated_box = fcstd_with_plm_revision(
            make_fcstd_bytes("Box geaendert", xlinks=[("Chip.FCStd", "VarSet")]),
            "R0002",
        )
        metadata = [
            {
                "field": "file_0",
                "path": "Box.FCStd",
                "revision_id": box_revision.id,
                "base_sha256": box_revision.sha256,
                "sha256": sha256(updated_box).hexdigest(),
                "is_root": False,
            }
        ]

        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {
                "files_metadata": json.dumps(metadata),
                "file_0": SimpleUploadedFile("Box.FCStd", updated_box),
                "change_summary": "Box angepasst.",
            },
        )

        self.assertEqual(response.status_code, 201)
        checkout = Checkout.objects.get(id=checkout_id)
        self.assertEqual(checkout.status, Checkout.Status.COMPLETED)
        self.assertIsNone(checkout.completed_revision)
        payload = response.json()
        self.assertIsNone(payload["revision"])
        self.assertEqual(payload["revisions"][0]["path"], "Box.FCStd")
        created_revision = Revision.objects.get(id=payload["revisions"][0]["revision"]["id"])
        self.assertEqual(created_revision.part.name, "Box")
        self.assertEqual(created_revision.revision_code, "R0002")
        self.assertEqual(created_revision.notes, "Box angepasst.")

    def test_multi_file_checkin_normalizes_plm_revision_for_pinned_referenced_file(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload(),
            self.user,
            name="Arbeitsstand",
        )
        root_revision = Revision.objects.get(part__name="Druck")
        box_revision = Revision.objects.get(part__name="Box")
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[root_revision.id]),
            {"snapshot_id": snapshot.id},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]
        create_revision_from_upload(
            box_revision.part,
            fcstd_upload_from_bytes(
                fcstd_with_plm_revision(
                    make_fcstd_bytes("Box neuer Serverstand", xlinks=[("Chip.FCStd", "VarSet")]),
                    "R0002",
                ),
                name="Box.FCStd",
            ),
            self.user,
        )
        updated_box = fcstd_with_plm_revision(
            make_fcstd_bytes("Box geaendert", xlinks=[("Chip.FCStd", "VarSet")]),
            "R0002",
        )
        metadata = [
            {
                "field": "file_0",
                "path": "Box.FCStd",
                "revision_id": box_revision.id,
                "base_sha256": box_revision.sha256,
                "sha256": sha256(updated_box).hexdigest(),
                "is_root": False,
            }
        ]

        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {
                "files_metadata": json.dumps(metadata),
                "file_0": SimpleUploadedFile("Box.FCStd", updated_box),
                "change_summary": "Box angepasst.",
            },
        )

        self.assertEqual(response.status_code, 201, response.content)
        revision = Revision.objects.get(part=box_revision.part, revision_code="R0003")
        self.assertEqual(
            response.json()["revisions"][0]["revision"]["id"],
            revision.id,
        )
        stored = validate_fcstd_upload(revision.file)
        self.assertEqual(
            stored["freecad_document"]["properties"]["PLMRevision"],
            "R0003",
        )

    def test_multi_file_checkin_can_update_root_and_referenced_file(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload(),
            self.user,
            name="Arbeitsstand",
        )
        root_revision = Revision.objects.get(part__name="Druck")
        box_revision = Revision.objects.get(part__name="Box")
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[root_revision.id]),
            {"snapshot_id": snapshot.id},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]
        updated_root = fcstd_with_plm_revision(
            make_fcstd_bytes(
                "Druck geaendert",
                object_type="Assembly::AssemblyObject",
                xlinks=[("Box.FCStd", "Body"), ("Deckel.FCStd", "Body")],
            ),
            "R0002",
        )
        updated_box = fcstd_with_plm_revision(
            make_fcstd_bytes("Box geaendert", xlinks=[("Chip.FCStd", "VarSet")]),
            "R0002",
        )
        metadata = [
            {
                "field": "file_0",
                "path": "Druck.FCStd",
                "revision_id": root_revision.id,
                "base_sha256": root_revision.sha256,
                "sha256": sha256(updated_root).hexdigest(),
                "is_root": True,
            },
            {
                "field": "file_1",
                "path": "Box.FCStd",
                "revision_id": box_revision.id,
                "base_sha256": box_revision.sha256,
                "sha256": sha256(updated_box).hexdigest(),
                "is_root": False,
            },
        ]

        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {
                "files_metadata": json.dumps(metadata),
                "file_0": SimpleUploadedFile("Druck.FCStd", updated_root),
                "file_1": SimpleUploadedFile("Box.FCStd", updated_box),
                "change_summary": "Baugruppe und Box angepasst.",
            },
        )

        self.assertEqual(response.status_code, 201)
        checkout = Checkout.objects.get(id=checkout_id)
        self.assertEqual(checkout.status, Checkout.Status.COMPLETED)
        payload = response.json()
        self.assertEqual(payload["revision"]["revision_code"], "R0002")
        self.assertEqual(
            [item["path"] for item in payload["revisions"]],
            ["Druck.FCStd", "Box.FCStd"],
        )
        root_created = Revision.objects.get(id=payload["revision"]["id"])
        self.assertEqual(checkout.completed_revision, root_created)
        self.assertEqual(root_created.part.name, "Druck")
        self.assertTrue(
            Revision.objects.filter(part=box_revision.part, revision_code="R0002").exists()
        )
        new_snapshot = ProjectSnapshot.objects.exclude(id=snapshot.id).get()
        self.assertEqual(new_snapshot.name, f"Arbeitsstand - V{checkout_id}")
        self.assertEqual(
            new_snapshot.entries.get(path="Druck.FCStd").revision,
            root_created,
        )

        next_checkout = self.post_json(
            reverse("plm:api_revision_checkout", args=[root_created.id]),
            {},
        )

        self.assertEqual(next_checkout.status_code, 201)
        self.assertEqual(
            next_checkout.json()["manifest"]["snapshot"]["id"],
            new_snapshot.id,
        )

    def test_multi_file_checkin_ignores_technical_only_files_and_keeps_real_changes(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload(),
            self.user,
            name="Arbeitsstand",
        )
        root_revision = Revision.objects.get(part__name="Druck")
        box_revision = Revision.objects.get(part__name="Box")
        deckel_revision = Revision.objects.get(part__name="Deckel")
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[root_revision.id]),
            {"snapshot_id": snapshot.id},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]
        updated_box = fcstd_with_plm_revision(
            make_fcstd_bytes("Box geaendert", xlinks=[("Chip.FCStd", "VarSet")]),
            "R0002",
        )
        with deckel_revision.file.open("rb") as source:
            noisy_deckel = noisy_fcstd_bytes(source.read(), plm_revision="R0002")
        metadata = [
            {
                "field": "file_0",
                "path": "Box.FCStd",
                "revision_id": box_revision.id,
                "base_sha256": box_revision.sha256,
                "sha256": sha256(updated_box).hexdigest(),
                "is_root": False,
            },
            {
                "field": "file_1",
                "path": "Deckel.FCStd",
                "revision_id": deckel_revision.id,
                "base_sha256": deckel_revision.sha256,
                "sha256": sha256(noisy_deckel).hexdigest(),
                "is_root": False,
            },
        ]

        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {
                "files_metadata": json.dumps(metadata),
                "file_0": SimpleUploadedFile("Box.FCStd", updated_box),
                "file_1": SimpleUploadedFile("Deckel.FCStd", noisy_deckel),
                "change_summary": "Box angepasst, Deckel nur gespeichert.",
            },
        )

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.assertEqual([item["path"] for item in payload["revisions"]], ["Box.FCStd"])
        self.assertEqual(
            payload["ignored_files"],
            [{"path": "Deckel.FCStd", "reason": "no_model_change"}],
        )
        self.assertTrue(
            Revision.objects.filter(part=box_revision.part, revision_code="R0002").exists()
        )
        self.assertFalse(
            Revision.objects.filter(part=deckel_revision.part, revision_code="R0002").exists()
        )
        new_snapshot = ProjectSnapshot.objects.exclude(id=snapshot.id).get()
        self.assertEqual(new_snapshot.entries.get(path="Deckel.FCStd").revision, deckel_revision)

    def test_multi_file_checkin_with_only_technical_changes_keeps_checkout_active(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload(),
            self.user,
            name="Arbeitsstand",
        )
        root_revision = Revision.objects.get(part__name="Druck")
        box_revision = Revision.objects.get(part__name="Box")
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[root_revision.id]),
            {"snapshot_id": snapshot.id},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]
        with box_revision.file.open("rb") as source:
            noisy_box = noisy_fcstd_bytes(source.read(), plm_revision="R0002")
        metadata = [
            {
                "field": "file_0",
                "path": "Box.FCStd",
                "revision_id": box_revision.id,
                "base_sha256": box_revision.sha256,
                "sha256": sha256(noisy_box).hexdigest(),
                "is_root": False,
            }
        ]

        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {
                "files_metadata": json.dumps(metadata),
                "file_0": SimpleUploadedFile("Box.FCStd", noisy_box),
            },
        )

        self.assertEqual(response.status_code, 200)
        checkout = Checkout.objects.get(id=checkout_id)
        self.assertEqual(checkout.status, Checkout.Status.ACTIVE)
        payload = response.json()
        self.assertIsNone(payload["revision"])
        self.assertEqual(payload["revisions"], [])
        self.assertEqual(
            payload["ignored_files"],
            [{"path": "Box.FCStd", "reason": "no_model_change"}],
        )
        self.assertEqual(ProjectSnapshot.objects.count(), 1)
        self.assertFalse(
            Revision.objects.filter(part=box_revision.part, revision_code="R0002").exists()
        )

    def test_multi_file_checkin_rejects_unknown_manifest_path_and_keeps_checkout_active(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT])
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload(),
            self.user,
            name="Arbeitsstand",
        )
        root_revision = Revision.objects.get(part__name="Druck")
        box_revision = Revision.objects.get(part__name="Box")
        checkout_response = self.post_json(
            reverse("plm:api_revision_checkout", args=[root_revision.id]),
            {"snapshot_id": snapshot.id},
        )
        checkout_id = checkout_response.json()["checkout"]["id"]
        updated_box = fcstd_with_plm_revision(
            make_fcstd_bytes("Box geaendert", xlinks=[("Chip.FCStd", "VarSet")]),
            "R0002",
        )
        metadata = [
            {
                "field": "file_0",
                "path": "../Box.FCStd",
                "revision_id": box_revision.id,
                "base_sha256": box_revision.sha256,
                "sha256": sha256(updated_box).hexdigest(),
                "is_root": False,
            }
        ]

        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {
                "files_metadata": json.dumps(metadata),
                "file_0": SimpleUploadedFile("Box.FCStd", updated_box),
            },
        )

        self.assertEqual(response.status_code, 409)
        checkout = Checkout.objects.get(id=checkout_id)
        self.assertEqual(checkout.status, Checkout.Status.ACTIVE)
        self.assertFalse(
            Revision.objects.filter(part=box_revision.part, revision_code="R0002").exists()
        )

    def test_annotations_can_target_freecad_objects(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.WRITE])
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)

        response = self.post_json(
            reverse("plm:api_part_annotations", args=[self.part.id]),
            {
                "revision_id": revision.id,
                "object_name": "Body",
                "subelement": "Face12",
                "text": "Kante beim naechsten Check-in abrunden.",
            },
        )

        self.assertEqual(response.status_code, 201)
        annotation = Annotation.objects.get()
        self.assertEqual(annotation.object_name, "Body")
        self.assertEqual(annotation.subelement, "Face12")
        self.assertEqual(annotation.revision, revision)

        response = self.client.get(
            reverse("plm:api_part_annotations", args=[self.part.id])
        )
        self.assertEqual(response.json()["annotations"][0]["object_name"], "Body")

    def test_annotation_create_ignores_non_string_optional_targets(self):
        self.authorize_token([ApiToken.Scope.READ, ApiToken.Scope.WRITE])
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)

        response = self.post_json(
            reverse("plm:api_part_annotations", args=[self.part.id]),
            {
                "revision_id": revision.id,
                "object_name": False,
                "subelement": None,
                "text": "Panel-Button ohne Selektion.",
            },
        )

        self.assertEqual(response.status_code, 201)
        annotation = Annotation.objects.get()
        self.assertEqual(annotation.object_name, "")
        self.assertEqual(annotation.subelement, "")

    def test_api_can_update_revision_notes_without_new_revision(self):
        self.authorize_token([ApiToken.Scope.WRITE])
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)

        response = self.post_json(
            reverse("plm:api_revision_notes", args=[revision.id]),
            {"notes": "  In Baugruppe pruefen.  "},
        )

        self.assertEqual(response.status_code, 200)
        revision.refresh_from_db()
        self.assertEqual(revision.notes, "In Baugruppe pruefen.")
        self.assertEqual(Revision.objects.count(), 1)
        self.assertEqual(response.json()["revision"]["notes"], "In Baugruppe pruefen.")
        self.assertTrue(
            AuditEvent.objects.filter(
                action=AuditEvent.Action.REVISION_NOTES_UPDATED,
                metadata__revision_id=revision.id,
            ).exists()
        )

    def test_api_can_delete_annotation_without_new_revision(self):
        self.authorize_token([ApiToken.Scope.WRITE])
        revision = create_revision_from_upload(self.part, make_zip_upload(), self.user)
        annotation = Annotation.objects.create(
            project=self.project,
            part=self.part,
            revision=revision,
            created_by=self.user,
            text="Nicht mehr relevant.",
        )

        response = self.client.delete(reverse("plm:api_annotation", args=[annotation.id]))

        self.assertEqual(response.status_code, 204)
        self.assertFalse(Annotation.objects.filter(id=annotation.id).exists())
        self.assertEqual(Revision.objects.count(), 1)
        self.assertTrue(
            AuditEvent.objects.filter(
                action=AuditEvent.Action.ANNOTATION_DELETED,
                metadata__annotation_id=annotation.id,
            ).exists()
        )


class GlobalSearchTests(TestCase):
    def setUp(self):
        self.media_root = TemporaryDirectory()
        self.settings_override = override_settings(MEDIA_ROOT=self.media_root.name)
        self.settings_override.enable()

        self.user = get_user_model().objects.create_user(
            username="searcher",
            password="test",
            is_superuser=True,
        )
        self.project = Project.objects.create(code="RODEL", name="Sommerrodelbahn")
        self.part = Part.objects.create(
            project=self.project,
            number="P-001",
            name="Chipbox",
        )
        self.revision = create_revision_from_upload(
            self.part,
            make_zip_upload(name="Chipbox.FCStd"),
            self.user,
        )
        self.revision.original_filename = "Chipbox.FCStd"
        self.revision.save(update_fields=["original_filename"])

    def tearDown(self):
        self.settings_override.disable()
        self.media_root.cleanup()

    def test_search_plm_finds_project_part_revision_and_filename(self):
        results = search_plm("RODEL")
        self.assertEqual(len(results.projects), 1)
        self.assertEqual(results.projects[0].code, "RODEL")

        results = search_plm("P-001")
        self.assertEqual(len(results.parts), 1)
        self.assertEqual(results.parts[0].number, "P-001")

        results = search_plm("R0001")
        self.assertEqual(len(results.revisions), 1)
        self.assertEqual(results.revisions[0].revision_code, "R0001")

        results = search_plm("Chipbox.FCStd")
        self.assertEqual(len(results.revisions), 1)
        self.assertEqual(results.revisions[0].original_filename, "Chipbox.FCStd")

    def test_search_plm_finds_snapshot_path(self):
        snapshot = import_project_snapshot(
            self.project,
            make_project_zip_upload("import.zip"),
            self.user,
        )
        entry = snapshot.entries.get(path="Box.FCStd")

        results = search_plm("Box.FCStd")

        self.assertEqual(len(results.snapshot_paths), 1)
        self.assertEqual(results.snapshot_paths[0].id, entry.id)

    def test_global_search_requires_login(self):
        response = self.client.get(reverse("plm:global_search"), {"q": "RODEL"})
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("plm:login"), response["Location"])

    def test_global_search_page_lists_matches(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("plm:global_search"), {"q": "Chipbox"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "RODEL")
        self.assertContains(response, "P-001")
        self.assertContains(response, "R0001")
        self.assertContains(response, "Chipbox.FCStd")
