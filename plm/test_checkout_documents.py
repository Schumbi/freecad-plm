from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from .auth import create_api_token
from .models import (
    ApiToken,
    AuditEvent,
    Checkout,
    CheckoutDocument,
    Part,
    Project,
    ProjectDocument,
    ProjectSnapshot,
    ProjectSnapshotEntry,
    ProjectSnapshotDocument,
    Revision,
)
from .permissions import ROLE_EDITOR
from .services import (
    checkout_manifest,
    create_checkout,
    create_revision_from_upload,
    create_snapshot_from_checkout_revisions,
)
from .services.documents import upload_document
from .tests import fcstd_upload_from_bytes, fcstd_with_plm_revision, make_fcstd_bytes


class CheckoutDocumentTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.temp.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

        self.admin = get_user_model().objects.create_superuser(
            username="checkout-admin", password="test"
        )
        self.user = get_user_model().objects.create_user(username="checkout-user")
        self.user.groups.add(Group.objects.get_or_create(name=ROLE_EDITOR)[0])
        self.project = Project.objects.create(code="CDOC", name="Checkout Documents")
        self.part = Part.objects.create(
            project=self.project, number="P-001", name="Part"
        )
        self.revision = create_revision_from_upload(
            self.part,
            fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Part"), "R0001"),
                name="part.FCStd",
            ),
            self.admin,
        )
        self.token, raw_token = create_api_token(
            user=self.admin,
            name="checkout-admin",
            scopes=[
                ApiToken.Scope.READ,
                ApiToken.Scope.CHECKOUT,
                ApiToken.Scope.WRITE,
            ],
        )
        self.auth = {"HTTP_AUTHORIZATION": "Bearer " + raw_token}

    def post_json(self, url, payload=None):
        import json

        return self.client.post(
            url,
            json.dumps(payload or {}),
            content_type="application/json",
            **self.auth,
        )

    def authorize(self, user, scopes):
        _, raw_token = create_api_token(user=user, name="test", scopes=scopes)
        self.auth = {"HTTP_AUTHORIZATION": "Bearer " + raw_token}

    def create_checkout_api(self, **payload):
        return self.post_json(
            reverse("plm:api_revision_checkout", args=[self.revision.id]), payload
        )

    def upload(self, path, content, actor=None):
        return upload_document(
            self.project,
            path,
            SimpleUploadedFile(Path(path).name, content),
            actor or self.admin,
        )

    def test_checkout_pins_all_active_documents_at_latest_version(self):
        logo, _ = self.upload("fonts/Logo.ttf", b"logo-v1")
        self.upload("Specs/spec.pdf", b"%PDF-1.4")
        latest_logo, created = self.upload("fonts/Logo.ttf", b"logo-v2")
        self.assertTrue(created)
        archived, _ = self.upload("old.txt", b"old")
        archived.document.is_archived = True
        archived.document.save(update_fields=["is_archived", "updated_at"])

        response = self.create_checkout_api()

        self.assertEqual(response.status_code, 201)
        manifest = response.json()["manifest"]
        self.assertTrue(manifest["documents_pinned"])
        self.assertEqual(
            [item["path"] for item in manifest["documents"]],
            ["Specs/spec.pdf", "fonts/Logo.ttf"],
        )
        logo_payload = next(
            item for item in manifest["documents"] if item["path"] == "fonts/Logo.ttf"
        )
        self.assertEqual(
            logo_payload,
            {
                "path": "fonts/Logo.ttf",
                "document_id": logo.document_id,
                "version_id": latest_logo.id,
                "version_number": 2,
                "filename": "Logo.ttf",
                "sha256": latest_logo.sha256,
                "size_bytes": len(b"logo-v2"),
                "download_url": (
                    f"http://testserver/api/document-versions/{latest_logo.id}/file/"
                ),
            },
        )
        self.assertRegex(logo_payload["sha256"], r"^[0-9a-f]{64}$")
        checkout = Checkout.objects.get()
        self.assertTrue(checkout.documents_pinned)
        self.assertEqual(
            list(checkout.documents.values_list("path", flat=True)),
            ["Specs/spec.pdf", "fonts/Logo.ttf"],
        )
        self.assertEqual(
            AuditEvent.objects.get(action=AuditEvent.Action.CHECKOUT_CREATED).metadata[
                "document_count"
            ],
            2,
        )

    def test_checkout_without_documents_is_pinned_and_empty(self):
        response = self.create_checkout_api()

        self.assertEqual(response.status_code, 201)
        manifest = response.json()["manifest"]
        self.assertTrue(manifest["documents_pinned"])
        self.assertEqual(manifest["documents"], [])
        self.assertTrue(Checkout.objects.get().documents_pinned)

    def test_active_document_without_version_rejects_checkout(self):
        ProjectDocument.objects.create(project=self.project, path="unfinished.txt")

        response = self.create_checkout_api()

        self.assertEqual(response.status_code, 409)
        self.assertIn("Aktive Projektdatei ohne Version: unfinished.txt", response.json()["error"])
        self.assertFalse(Checkout.objects.exists())
        self.assertFalse(CheckoutDocument.objects.exists())

    def test_archived_documents_are_not_pinned(self):
        version, _ = self.upload("archived.txt", b"archived")
        version.document.is_archived = True
        version.document.save(update_fields=["is_archived", "updated_at"])

        response = self.create_checkout_api()

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["manifest"]["documents"], [])
        self.assertFalse(CheckoutDocument.objects.exists())

    def test_later_upload_and_archive_do_not_change_existing_checkout(self):
        pinned, _ = self.upload("readme.txt", b"v1")
        response = self.create_checkout_api()
        self.assertEqual(response.status_code, 201)
        checkout_id = response.json()["checkout"]["id"]

        self.upload("readme.txt", b"v2")
        self.upload("new.txt", b"new")
        version = self.upload("readme.txt", b"v1")[0]
        version.document.is_archived = True
        version.document.save(update_fields=["is_archived", "updated_at"])

        manifest_response = self.client.get(
            reverse("plm:api_checkout_manifest", args=[checkout_id]), **self.auth
        )
        self.assertEqual(manifest_response.status_code, 200)
        documents = manifest_response.json()["manifest"]["documents"]
        self.assertEqual(len(documents), 1)
        self.assertEqual(documents[0]["version_id"], pinned.id)
        self.assertEqual(documents[0]["path"], "readme.txt")

        download = self.client.get(
            reverse("plm:api_project_document_file", args=[pinned.id]), **self.auth
        )
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download["X-Content-Type-Options"], "nosniff")
        download.close()

    def test_legacy_checkout_has_false_flag_and_empty_document_list(self):
        checkout = Checkout.objects.create(
            part=self.part,
            base_revision=self.revision,
            checked_out_by=self.admin,
        )
        manifest = checkout_manifest(checkout)
        self.assertFalse(manifest["documents_pinned"])
        self.assertEqual(manifest["documents"], [])

    def assert_checkout_rejected(self, message_part):
        response = self.create_checkout_api()
        self.assertEqual(response.status_code, 409)
        self.assertIn(message_part, response.json()["error"])
        self.assertFalse(Checkout.objects.exists())
        self.assertFalse(CheckoutDocument.objects.exists())

    def test_same_revision_path_is_rejected(self):
        self.upload("part.FCStd", b"document")

        self.assert_checkout_rejected("kollidiert")

    def test_prefix_collision_is_rejected(self):
        self.upload("part.FCStd/sub.txt", b"document")

        self.assert_checkout_rejected("kollidiert")

    def test_casefold_collision_is_rejected(self):
        self.upload("PART.fcstd", b"document")

        self.assert_checkout_rejected("kollidiert")

    def test_unicode_nfc_collision_is_rejected(self):
        self.revision.original_filename = "Café.FCStd"
        self.revision.save(update_fields=["original_filename"])
        self.upload("Cafe\u0301.FCStd", b"document")

        self.assert_checkout_rejected("kollidiert")

    def test_snapshot_reference_collision_is_rejected(self):
        snapshot = ProjectSnapshot.objects.create(
            project=self.project, name="Stand", created_by=self.admin
        )
        ProjectSnapshotEntry.objects.create(
            snapshot=snapshot, path="ref/Shared.FCStd", revision=self.revision
        )
        self.upload("ref/Shared.FCStd", b"document")

        response = self.create_checkout_api(snapshot_id=snapshot.id)

        self.assertEqual(response.status_code, 409)
        self.assertIn("kollidiert", response.json()["error"])
        self.assertFalse(Checkout.objects.exists())

    def test_add_checkout_file_rejects_collision_with_pinned_document(self):
        self.upload("extra.FCStd", b"document")
        response = self.create_checkout_api()
        self.assertEqual(response.status_code, 201)
        checkout_id = response.json()["checkout"]["id"]
        extra_part = Part.objects.create(
            project=self.project, number="P-002", name="Extra"
        )
        extra_revision = create_revision_from_upload(
            extra_part,
            fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Extra"), "R0001"),
                name="extra.FCStd",
            ),
            self.admin,
        )

        response = self.post_json(
            reverse("plm:api_checkout_add_file", args=[checkout_id]),
            {"revision_id": extra_revision.id},
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn("kollidiert", response.json()["error"])
        self.assertFalse(
            Checkout.objects.get().added_files.filter(revision=extra_revision).exists()
        )

    def test_remove_checkout_file_keeps_pinned_documents(self):
        pinned, _ = self.upload("readme.txt", b"v1")
        response = self.create_checkout_api()
        self.assertEqual(response.status_code, 201)
        checkout_id = response.json()["checkout"]["id"]

        response = self.post_json(
            reverse("plm:api_checkout_remove_file", args=[checkout_id]),
            {"path": "readme.txt"},
        )

        self.assertEqual(response.status_code, 409)
        self.assertTrue(
            CheckoutDocument.objects.filter(
                checkout_id=checkout_id, version=pinned
            ).exists()
        )
        self.assertEqual(Checkout.objects.get().removed_paths, [])

    def test_web_delete_of_pinned_document_is_blocked_with_message(self):
        document, _ = self.upload("pinned.txt", b"pinned")
        create_checkout(self.revision, self.admin)

        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("plm:project_document_state", args=[document.document_id]),
            {"action": "delete"},
            follow=True,
        )

        self.assertContains(
            response,
            "Projekt-Snapshot oder einem aktiven Checkout verwendet",
        )
        self.assertTrue(
            ProjectDocument.objects.filter(pk=document.document_id).exists()
        )
        self.assertTrue(CheckoutDocument.objects.filter(version=document).exists())

    def test_document_with_cad_extension_is_pinned(self):
        document, _ = self.upload("external/Design.FCStd", b"document")

        response = self.create_checkout_api()

        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            response.json()["manifest"]["documents"][0]["document_id"],
            document.document_id,
        )
        self.assertFalse(Revision.objects.filter(original_filename="Design.FCStd").exists())

    def test_document_count_budget_rejects_checkout(self):
        self.upload("a.txt", b"a")
        self.upload("b.txt", b"b")

        with mock.patch("plm.services.checkouts.CHECKOUT_DOCUMENT_LIMIT", 1):
            response = self.create_checkout_api()

        self.assertEqual(response.status_code, 409)
        self.assertIn("zu viele Projektdateien", response.json()["error"])
        self.assertFalse(Checkout.objects.exists())

    def test_document_size_budget_rejects_checkout(self):
        self.upload("a.txt", b"0123456789")

        with mock.patch(
            "plm.services.checkouts.CHECKOUT_DOCUMENT_TOTAL_BYTES_LIMIT", 5
        ):
            response = self.create_checkout_api()

        self.assertEqual(response.status_code, 409)
        self.assertIn("2 GiB", response.json()["error"])
        self.assertFalse(Checkout.objects.exists())

    def test_manifest_requires_read_scope_and_reports_not_found(self):
        response = self.create_checkout_api()
        checkout_id = response.json()["checkout"]["id"]

        self.auth = {}
        self.assertEqual(
            self.client.get(
                reverse("plm:api_checkout_manifest", args=[checkout_id])
            ).status_code,
            401,
        )

        _, checkout_only = create_api_token(
            user=self.admin,
            name="checkout-only",
            scopes=[ApiToken.Scope.CHECKOUT],
        )
        self.assertEqual(
            self.client.get(
                reverse("plm:api_checkout_manifest", args=[checkout_id]),
                HTTP_AUTHORIZATION="Bearer " + checkout_only,
            ).status_code,
            403,
        )

        _, reader = create_api_token(
            user=self.admin,
            name="reader",
            scopes=[ApiToken.Scope.READ],
        )
        self.assertEqual(
            self.client.get(
                reverse("plm:api_checkout_manifest", args=[checkout_id]),
                HTTP_AUTHORIZATION="Bearer " + reader,
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                reverse("plm:api_checkout_manifest", args=[999999]),
                HTTP_AUTHORIZATION="Bearer " + reader,
            ).status_code,
            404,
        )

    def test_checkout_creation_requires_scope_and_user_permission(self):
        self.auth = {}
        self.assertEqual(self.create_checkout_api().status_code, 401)

        reader = get_user_model().objects.create_user(username="plain-reader")
        _, read_token = create_api_token(
            user=reader,
            name="read",
            scopes=[ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT],
        )
        self.auth = {"HTTP_AUTHORIZATION": "Bearer " + read_token}
        self.assertEqual(self.create_checkout_api().status_code, 403)

        self.authorize(
            self.user,
            [ApiToken.Scope.READ, ApiToken.Scope.WRITE],
        )
        self.assertEqual(self.create_checkout_api().status_code, 403)

        self.authorize(
            self.user,
            [ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT, ApiToken.Scope.WRITE],
        )
        self.assertEqual(self.create_checkout_api().status_code, 201)

    def test_upload_dedupe_reactivation_and_audit(self):
        url = reverse("plm:api_project_documents", args=[self.project.id])
        first = self.client.post(
            url,
            {"path": "Specs/brief.pdf", "file": SimpleUploadedFile("brief.pdf", b"v1")},
            **self.auth,
        )
        self.assertEqual(first.status_code, 201)
        self.assertTrue(first.json()["created"])
        first_version_id = first.json()["version"]["id"]

        dedupe = self.client.post(
            url,
            {"path": "Specs/brief.pdf", "file": SimpleUploadedFile("brief.pdf", b"v1")},
            **self.auth,
        )
        self.assertEqual(dedupe.status_code, 200)
        self.assertFalse(dedupe.json()["created"])
        self.assertEqual(dedupe.json()["version"]["id"], first_version_id)

        archive = self.client.post(
            reverse("plm:api_project_document", args=[dedupe.json()["document"]["id"]]),
            {"action": "archive"},
            **self.auth,
        )
        self.assertTrue(archive.json()["document"]["is_archived"])

        reactivated = self.client.post(
            url,
            {"path": "Specs/brief.pdf", "file": SimpleUploadedFile("brief.pdf", b"v2")},
            **self.auth,
        )
        self.assertEqual(reactivated.status_code, 201)
        self.assertTrue(reactivated.json()["created"])
        self.assertFalse(reactivated.json()["document"]["is_archived"])

        events = AuditEvent.objects.filter(
            action=AuditEvent.Action.PROJECT_DOCUMENT_UPLOADED
        ).order_by("created_at", "id")
        self.assertEqual(events.count(), 3)
        self.assertEqual(
            [event.metadata["created"] for event in events],
            [True, False, True],
        )
        for event in events:
            self.assertEqual(event.metadata["project_id"], self.project.id)
            self.assertEqual(event.metadata["path"], "Specs/brief.pdf")
            self.assertEqual(event.metadata["document_id"], first.json()["document"]["id"])
            self.assertNotIn(self.temp.name, str(event.metadata))
            self.assertNotIn("Bearer", str(event.metadata))
        self.assertEqual(
            [event.metadata["version_id"] for event in events],
            [first_version_id, first_version_id, reactivated.json()["version"]["id"]],
        )

    def test_upload_without_permission_is_rejected(self):
        reader = get_user_model().objects.create_user(username="upload-reader")
        _, read_token = create_api_token(
            user=reader, name="read", scopes=[ApiToken.Scope.READ]
        )
        response = self.client.post(
            reverse("plm:api_project_documents", args=[self.project.id]),
            {"path": "a.txt", "file": SimpleUploadedFile("a.txt", b"a")},
            HTTP_AUTHORIZATION="Bearer " + read_token,
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(AuditEvent.objects.filter(
            action=AuditEvent.Action.PROJECT_DOCUMENT_UPLOADED
        ).exists())

    def test_snapshot_creation_copies_source_snapshot_documents_not_checkout_pins(self):
        first, _ = self.upload("manual.txt", b"v1")
        snapshot = ProjectSnapshot.objects.create(
            project=self.project, name="Quelle", created_by=self.admin
        )
        ProjectSnapshotDocument.objects.create(
            snapshot=snapshot, version=first, path="manual.txt"
        )
        self.upload("manual.txt", b"v2")
        checkout = create_checkout(self.revision, self.admin, snapshot=snapshot)
        self.assertEqual(
            checkout.documents.get().version.number,
            2,
        )
        checkout.removed_paths = ["unused.FCStd"]
        checkout.save(update_fields=["removed_paths", "updated_at"])

        completed = create_snapshot_from_checkout_revisions(checkout, self.admin, [])

        self.assertIsNotNone(completed)
        self.assertEqual(
            completed.documents.get().version_id,
            first.id,
        )
