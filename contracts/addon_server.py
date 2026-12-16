"""Real HTTP contract tests. Run with scripts/run_contract_tests.py.

Kept outside test*.py discovery: the standalone server suite must also run
without an addon checkout. The explicit runner fails if that checkout is absent.
"""
import os
from pathlib import Path
import sys
from unittest.mock import Mock

from django.test import LiveServerTestCase
from django.utils import timezone

from plm.models import ApiToken, Project
from plm.review_test_support import PrintProjectFixture, mesh_upload


ADDON = Path(os.environ.get("PLM_ADDON_SOURCE", Path(__file__).resolve().parents[2] / "freecad-plm-addon"))
if not (ADDON / "freecad_plm_addon" / "api_client.py").is_file():
    raise RuntimeError("Addon checkout missing; set PLM_ADDON_SOURCE to freecad-plm-addon.")
sys.path.insert(0, str(ADDON))

from freecad_plm_addon.api_client import PLMClient
from freecad_plm_addon.errors import AuthenticationError, ConflictError, NotFoundError, PermissionDeniedError
from freecad_plm_addon.panel import PLMPanel
from freecad_plm_addon.slicer import read_sync_state, validate_3mf, write_sync_state
from freecad_plm_addon.workspace import sha256_file


class AddonServerContracts(PrintProjectFixture, LiveServerTestCase):
    def test_main_fcstd_file_roundtrip(self):
        from django.contrib.auth.models import Group
        from plm.permissions import ROLE_ADMIN

        self.user.groups.add(Group.objects.get_or_create(name=ROLE_ADMIN)[0])
        self.token.scopes.append(ApiToken.Scope.ADMIN)
        self.token.save()
        part_id = self.revision.part_id
        parts = self.api.get_parts(self.project.pk)
        self.assertEqual(parts[0]["latest_fcstd_revision"]["original_filename"], "model.FCStd")
        updated = self.api.update_project(self.project.pk, {"main_part_id": part_id})
        self.assertEqual(updated["main_part_id"], part_id)
        self.assertEqual(self.api.get_project(self.project.pk)["main_part_id"], part_id)

    def test_checkout_manifest_pins_documents_and_stays_stable(self):
        self.token.scopes.append(ApiToken.Scope.CHECKOUT)
        self.token.save()
        source = self.local / "Logo.ttf"
        source.write_bytes(b"font contract v1")
        uploaded = self.api.upload_project_document(
            self.project.pk, source, "fonts/Logo.ttf"
        )
        self.assertTrue(uploaded["created"])
        version = uploaded["version"]

        created = self.api.checkout_revision(self.revision.pk)
        manifest = created["manifest"]
        self.assertTrue(manifest["documents_pinned"])
        self.assertEqual(len(manifest["documents"]), 1)
        pinned = manifest["documents"][0]
        self.assertEqual(pinned["path"], "fonts/Logo.ttf")
        self.assertEqual(pinned["document_id"], uploaded["document"]["id"])
        self.assertEqual(pinned["version_id"], version["id"])
        self.assertEqual(pinned["version_number"], version["number"])
        self.assertEqual(pinned["filename"], "Logo.ttf")
        self.assertEqual(pinned["sha256"], version["sha256"])
        self.assertEqual(pinned["size_bytes"], source.stat().st_size)
        self.assertTrue(pinned["download_url"].startswith(self.live_server_url))

        target = self.local / "downloaded-Logo.ttf"
        self.api.download_project_document(pinned["version_id"], target, pinned["sha256"])
        self.assertEqual(target.read_bytes(), source.read_bytes())

        newer = self.local / "Logo-v2.ttf"
        newer.write_bytes(b"font contract v2")
        second = self.api.upload_project_document(
            self.project.pk, newer, "fonts/Logo.ttf"
        )
        self.assertTrue(second["created"])
        reloaded = self.api.get_checkout_manifest(created["checkout"]["id"])
        self.assertEqual(
            reloaded["manifest"]["documents"][0]["version_id"], version["id"]
        )
        self.assertEqual(reloaded["manifest"]["documents"][0]["sha256"], version["sha256"])

    def test_project_folders_and_document_roundtrip(self):
        from django.contrib.auth.models import Group
        from plm.permissions import ROLE_ADMIN
        from plm.models import ProjectFolder
        self.user.groups.add(Group.objects.get_or_create(name=ROLE_ADMIN)[0])
        self.token.scopes.append(ApiToken.Scope.ADMIN)
        self.token.save()
        folder = ProjectFolder.objects.create(name="Specs")
        self.api.update_project(self.project.pk, {"folder_id": folder.pk})
        self.assertEqual(self.api.get_project(self.project.pk)["folder_id"], folder.pk)
        self.assertEqual(self.api.get_folders()[0]["name"], "Specs")
        source = self.local / "requirements.pdf"
        source.write_bytes(b"%PDF-1.4 contract")
        uploaded = self.api.upload_project_document(self.project.pk, source, "Specs/requirements.pdf")
        version = uploaded["version"]
        self.assertEqual(self.api.get_project_documents(self.project.pk)[0]["path"], "Specs/requirements.pdf")
        target = self.local / "downloaded.pdf"
        self.api.download_project_document(version["id"], target, version["sha256"])
        self.assertEqual(target.read_bytes(), source.read_bytes())

    def test_variant_bundle_and_independent_reusable_slicer_project(self):
        from zipfile import ZipFile
        from plm.services import import_project_snapshot
        from plm.tests import make_project_zip_upload

        self.token.scopes.append(ApiToken.Scope.CHECKOUT)
        self.token.save()
        snapshot = import_project_snapshot(self.project, make_project_zip_upload(), self.user)
        source = snapshot.entries.get(path="Druck.FCStd").revision
        bundle = self.local / "variant.zip"
        with ZipFile(bundle, "w") as archive:
            for entry in snapshot.entries.select_related("revision"):
                if entry.path == "Zusammenbau.FCStd":
                    continue
                with entry.revision.file.open("rb") as file:
                    archive.writestr(entry.path, file.read())
        created = self.api.create_variant(
            self.project.pk, source.pk, {"name": "Chipbox – 20 Chips"}, bundle,
            source_snapshot_id=snapshot.pk,
        )
        self.assertEqual(len(created["manifest"]["files"]), 4)
        detail = self.api.get_part(created["part"]["id"])
        self.assertTrue(detail["can_create_variant"])
        self.assertEqual(detail["part"]["variant_source_revision_id"], source.pk)
        print_project = self.api.create_print_project(created["revision"]["id"], "BOX20", "20 Chips")
        saved = self.api.sync_print_project(print_project["id"], self.mesh)
        reopened = self.api.get_print_project(print_project["id"])
        self.assertEqual(saved["slicer_project"]["sha256"], reopened["slicer_project"]["sha256"])
        target = self.local / "saved-20.3mf"
        self.api.download_revision_file(reopened["slicer_project"]["download_url"], target, reopened["slicer_project"]["sha256"])
        self.assertEqual(target.read_bytes(), self.mesh.read_bytes())
        self.item.refresh_from_db()
        self.assertFalse(self.item.slicer_file)

    def setUp(self):
        super().setUp()
        self.api = PLMClient(self.live_server_url, self.raw_token, timeout=5)
        self.local = Path(self.media_root) / "local"
        self.local.mkdir()
        self.mesh = self.local / "Druckplatte ä.3mf"
        self.mesh.write_bytes(mesh_upload().read())

    def test_project_import_assigns_step_and_stl_to_selected_fcstd(self):
        from plm.tests import make_project_zip_upload, make_fcstd_bytes, STEP_DATA, ASCII_STL_DATA
        source = make_project_zip_upload(members={"one.FCStd": make_fcstd_bytes("One"), "two.FCStd": make_fcstd_bytes("Two"), "mesh/a.stl": ASCII_STL_DATA, "a.step": STEP_DATA})
        path = self.local / "import.zip"
        path.write_bytes(source.read())
        result = self.api.import_project_snapshot(self.project.id, path, "Imported", dependency_root_path="two.FCStd")
        entries = result["snapshot"]["entries"]
        root = next(item for item in entries if item["path"] == "two.FCStd")
        manifest = self.api.get_revision_manifest(root["revision_id"], snapshot_id=result["snapshot"]["id"])
        self.assertEqual({item["path"] for item in manifest["files"]}, {"two.FCStd", "mesh/a.stl", "a.step"})
        external = next(item for item in manifest["files"] if item["path"] == "mesh/a.stl")
        target = self.local / "a.stl"
        self.api.download_revision_file(external["download_url"], target, external["sha256"])
        self.assertEqual(target.read_bytes(), ASCII_STL_DATA)

    def test_create_list_detail_upload_and_verified_download(self):
        created = self.api.create_print_project(self.revision.pk, "DP-2", "Platte ä", "Contract")
        again = self.api.create_print_project(self.revision.pk, "DP-2", "Platte ä", "Contract")
        self.assertEqual(created["id"], again["id"])
        self.assertEqual(created["primary_revision_id"], self.revision.pk)
        self.assertIsNone(created["slicer_project"])
        self.assertEqual({p["id"] for p in self.api.get_print_projects()}, {self.item.pk, created["id"]})
        result = self.api.sync_print_project(created["id"], self.mesh)
        self.assertEqual(result["id"], created["id"])
        file = result["slicer_project"]
        self.assertEqual(file["original_filename"], self.mesh.name)
        self.assertEqual(file["sha256"], sha256_file(self.mesh))
        self.assertEqual(file["size_bytes"], self.mesh.stat().st_size)
        self.assertEqual(result["plates"][0]["name"], "first")
        self.assertEqual(self.api.get_print_project(created["id"])["slicer_project"], file)
        target = self.local / "download.3mf"
        self.api.download_revision_file(file["download_url"], target, file["sha256"])
        self.assertEqual(target.read_bytes(), self.mesh.read_bytes())
        validate_3mf(target)

    def test_real_panel_sync_accepts_server_payload_and_records_hash(self):
        write_sync_state(self.mesh, {"print_project_id": self.item.pk, "server_sha256": ""})
        panel = Mock()
        panel.client.return_value = self.api
        self.assertTrue(PLMPanel._sync_slicer_project_path(panel, self.mesh, {"id": self.revision.pk}))
        state = read_sync_state(self.mesh)
        self.assertEqual(state["print_project_id"], self.item.pk)
        self.assertEqual(state["server_sha256"], sha256_file(self.mesh))
        self.assertEqual(state["sync_status"], "synchronized")


    def test_stale_print_project_upload_maps_to_conflict(self):
        first = self.api.sync_print_project(self.item.pk, self.mesh)
        base = first["slicer_project"]["sha256"]
        newer = self.local / "newer.3mf"
        newer.write_bytes(mesh_upload(marker="newer").read())
        current = self.api.sync_print_project(self.item.pk, newer, base_sha256=base)
        with self.assertRaises(ConflictError) as raised:
            self.api.sync_print_project(self.item.pk, self.mesh, base_sha256=base)
        self.assertEqual(raised.exception.status, 409)
        self.assertEqual(
            self.api.get_print_project(self.item.pk)["slicer_project"]["sha256"],
            current["slicer_project"]["sha256"],
        )

    def test_sources_use_real_json_and_multipart_contracts(self):
        other = self.make_revision(self.project, "A-002")
        first = self.api.add_print_project_revision_source(self.item.pk, other.pk, "Deckel ä")
        second = self.api.add_print_project_revision_source(self.item.pk, other.pk, "Deckel ä")
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(first["source_id"], second["source_id"])
        source = self.local / "Figur ä.stl"
        source.write_bytes(b"solid figure\nendsolid figure\n")
        external = self.api.add_print_project_source(self.item.pk, source, "Figur ä")
        sources = {s["id"]: s for s in self.api.get_print_project(self.item.pk)["sources"]}
        self.assertEqual(sources[first["source_id"]]["revision_id"], other.pk)
        self.assertEqual(sources[external["source_id"]]["sha256"], sha256_file(source))
        self.assertEqual(sources[external["source_id"]]["label"], "Figur ä")

    def test_foreign_project_source_is_a_conflict_without_mutation(self):
        foreign = Project.objects.create(code="OTHER", name="Other")
        revision = self.make_revision(foreign, "A-001")
        with self.assertRaises(ConflictError) as raised:
            self.api.add_print_project_revision_source(self.item.pk, revision.pk)
        self.assertEqual(raised.exception.status, 409)
        self.assertFalse(self.item.sources.exists())

    def test_revoked_token_maps_to_authentication_error(self):
        self.token.revoked_at = timezone.now()
        self.token.save(update_fields=["revoked_at"])
        with self.assertRaises(AuthenticationError) as raised:
            self.api.get_print_projects()
        self.assertEqual(raised.exception.status, 401)

    def test_read_only_token_maps_to_permission_error(self):
        self.token.scopes = [ApiToken.Scope.READ]
        self.token.save()
        with self.assertRaises(PermissionDeniedError) as raised:
            self.api.sync_print_project(self.item.pk, self.mesh)
        self.assertEqual(raised.exception.status, 403)
        self.item.refresh_from_db()
        self.assertFalse(self.item.slicer_file)

    def test_missing_file_maps_to_not_found(self):
        with self.assertRaises(NotFoundError) as raised:
            self.api.download_revision_file(
                f"{self.live_server_url}{self.url}file/", self.local / "missing.3mf", "a" * 64
            )
        self.assertEqual(raised.exception.status, 404)
        self.assertFalse((self.local / "missing.3mf").exists())

    def test_legacy_revision_slicer_contract_remains_compatible(self):
        result = self.api.sync_slicer_project(self.revision.pk, self.mesh, base_sha256="")
        self.assertTrue(result["created"])
        self.assertEqual(result["slicer_project"]["sha256"], sha256_file(self.mesh))
        current = self.api.get_slicer_project(self.revision.pk)
        self.assertEqual(current["id"], result["slicer_project"]["id"])
