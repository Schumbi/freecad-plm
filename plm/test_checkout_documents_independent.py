"""Unabhängige Tests für „Projektdateien im Checkout“ (AP-ASSET-4).

Diese Tests sind eigenständig formuliert und prüfen den Vertrag aus
planning/PROJECT_DOCUMENTS_CHECKOUT_PLAN.md aus Sicht eines externen
API-Verwenders, ohne die Entwicklertests zu kopieren.
"""
import json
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
    ProjectSnapshotDocument,
    ProjectSnapshotEntry,
    Revision,
)
from .permissions import ROLE_ADMIN, ROLE_EDITOR
from .services import create_revision_from_upload
from .services.documents import upload_document
from .tests import fcstd_upload_from_bytes, fcstd_with_plm_revision, make_fcstd_bytes


class CheckoutDocumentsIndependentTests(TestCase):
    """End-to-end checks over the HTTP API."""

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        media = override_settings(MEDIA_ROOT=self.temp.name)
        media.enable()
        self.addCleanup(media.disable)

        self.owner = get_user_model().objects.create_superuser(
            username="indep-owner", password="test"
        )
        self.colleague = get_user_model().objects.create_user(username="indep-peer")
        self.colleague.groups.add(
            Group.objects.get_or_create(name=ROLE_EDITOR)[0]
        )
        self.project = Project.objects.create(code="INDP", name="Independent")
        self.part = Part.objects.create(project=self.project, number="IP-1", name="Part")
        self.revision = create_revision_from_upload(
            self.part,
            fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Part"), "R0001"),
                name="part.FCStd",
            ),
            self.owner,
        )
        self.token, self.raw_token = create_api_token(
            user=self.owner,
            name="owner",
            scopes=[
                ApiToken.Scope.READ,
                ApiToken.Scope.CHECKOUT,
                ApiToken.Scope.WRITE,
            ],
        )
        self.auth = {"HTTP_AUTHORIZATION": "Bearer " + self.raw_token}

    # ---------------------------------------------------------------- helpers

    def authorize(self, user, scopes):
        _, raw = create_api_token(user=user, name=f"tok-{user.username}", scopes=scopes)
        self.auth = {"HTTP_AUTHORIZATION": "Bearer " + raw}

    def post_json(self, url, payload=None, **extra):
        return self.client.post(
            url,
            json.dumps(payload or {}),
            content_type="application/json",
            **self.auth,
            **extra,
        )

    def checkout(self, **payload):
        response = self.post_json(
            reverse("plm:api_revision_checkout", args=[self.revision.id]), payload
        )
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def upload(self, path, content, actor=None):
        return upload_document(
            self.project,
            path,
            SimpleUploadedFile(path.rsplit("/", 1)[-1], content),
            actor or self.owner,
        )

    def document_entries(self, checkout_id):
        response = self.client.get(
            reverse("plm:api_checkout_manifest", args=[checkout_id]), **self.auth
        )
        self.assertEqual(response.status_code, 200)
        return response.json()["manifest"]["documents"]

    # ------------------------------------------------------------ 1. contract

    def test_manifest_contract_urls_and_sorting(self):
        v_b, _ = self.upload("B folder/doc.pdf", b"b")
        v_a, _ = self.upload("a.txt", b"a")

        data = self.checkout()
        manifest = data["manifest"]

        self.assertTrue(manifest["documents_pinned"])
        self.assertEqual(
            [item["path"] for item in manifest["documents"]], ["B folder/doc.pdf", "a.txt"]
        )
        for item, version in zip(manifest["documents"], [v_b, v_a]):
            self.assertEqual(
                item["download_url"],
                f"http://testserver/api/document-versions/{version.id}/file/",
            )
            self.assertRegex(item["sha256"], r"^[0-9a-f]{64}$")
            self.assertIsInstance(item["size_bytes"], int)
            self.assertIn("document_id", item)
            self.assertIn("version_number", item)
            self.assertIn("filename", item)
        for item in manifest["files"]:
            self.assertTrue(item["download_url"].startswith("http://testserver/api/"))

        # Download over the pinned URL yields the exact bytes as attachment.
        response = self.client.get(manifest["documents"][1]["download_url"], **self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"a")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        response.close()

    def test_empty_document_set_is_pinned_with_empty_list(self):
        manifest = self.checkout()["manifest"]
        self.assertTrue(manifest["documents_pinned"])
        self.assertEqual(manifest["documents"], [])

    def test_revision_manifest_stays_unchanged(self):
        self.upload("readme.txt", b"r")
        response = self.client.get(
            reverse("plm:api_revision_manifest", args=[self.revision.id]), **self.auth
        )
        self.assertEqual(response.status_code, 200)
        manifest = response.json()["manifest"]
        self.assertNotIn("documents", manifest)
        self.assertNotIn("documents_pinned", manifest)
        for item in manifest["files"]:
            self.assertNotIn("document_id", item)

    def test_add_and_remove_file_responses_keep_document_sections(self):
        self.upload("readme.txt", b"r")
        checkout_id = self.checkout()["checkout"]["id"]
        other_part = Part.objects.create(project=self.project, number="IP-2", name="Extra")
        other = create_revision_from_upload(
            other_part,
            fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Extra"), "R0001"),
                name="extra.FCStd",
            ),
            self.owner,
        )
        added = self.post_json(
            reverse("plm:api_checkout_add_file", args=[checkout_id]),
            {"revision_id": other.id},
        )
        self.assertEqual(added.status_code, 201)
        for key in ("documents", "documents_pinned"):
            self.assertIn(key, added.json()["manifest"])
        self.assertTrue(added.json()["manifest"]["documents_pinned"])
        self.assertEqual(len(added.json()["manifest"]["documents"]), 1)

    # -------------------------------------------------------------- 2. pinning

    def test_pins_highest_version_only_and_excludes_archived(self):
        self.upload("doc.txt", b"one")
        self.upload("doc.txt", b"two")
        latest, _ = self.upload("doc.txt", b"three")
        gone, _ = self.upload("gone.txt", b"gone")
        gone.document.is_archived = True
        gone.document.save(update_fields=["is_archived", "updated_at"])

        checkout_id = self.checkout()["checkout"]["id"]
        documents = self.document_entries(checkout_id)
        self.assertEqual(len(documents), 1)
        self.assertEqual(documents[0]["version_id"], latest.id)
        self.assertEqual(documents[0]["version_number"], 3)
        self.assertFalse(
            ProjectDocument.objects.filter(path="gone.txt", is_archived=False).exists()
        )

    def test_active_document_without_version_rejects_with_409(self):
        ProjectDocument.objects.create(project=self.project, path="empty.txt")
        response = self.post_json(
            reverse("plm:api_revision_checkout", args=[self.revision.id])
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("empty.txt", response.json()["error"])
        self.assertFalse(Checkout.objects.exists())
        self.assertFalse(CheckoutDocument.objects.exists())

    def test_later_changes_do_not_alter_pinned_state_or_download(self):
        pinned, _ = self.upload("stable.txt", b"pinned")
        checkout_id = self.checkout()["checkout"]["id"]

        self.upload("stable.txt", b"replaced")
        self.upload("later.txt", b"later")
        pinned.document.is_archived = True
        pinned.document.save(update_fields=["is_archived", "updated_at"])

        documents = self.document_entries(checkout_id)
        self.assertEqual([item["version_id"] for item in documents], [pinned.id])

        response = self.client.get(
            reverse("plm:api_project_document_file", args=[pinned.id]), **self.auth
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"pinned")
        response.close()

    # ------------------------------------------------------------ 3. collisions

    def test_document_vs_document_collisions_reject_checkout(self):
        # Same path after casefold (docs collide with each other, not the CAD).
        self.upload("Notes.txt", b"n")
        self.upload("notes.TXT", b"n")
        response = self.post_json(
            reverse("plm:api_revision_checkout", args=[self.revision.id])
        )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Checkout.objects.exists())

    def test_document_vs_document_prefix_collision_rejects_checkout(self):
        self.upload("lib", b"file at lib")
        self.upload("lib/inner.txt", b"file inside folder lib")
        response = self.post_json(
            reverse("plm:api_revision_checkout", args=[self.revision.id])
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("kollidiert", response.json()["error"])
        self.assertFalse(CheckoutDocument.objects.exists())

    def test_unicode_nfc_collision_between_documents_rejects_checkout(self):
        self.upload("Cafe\u0301.txt", b"decomposed")
        self.upload("Café.txt", b"composed")
        response = self.post_json(
            reverse("plm:api_revision_checkout", args=[self.revision.id])
        )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Checkout.objects.exists())

    def test_snapshot_reference_collision_rejects_checkout(self):
        snapshot = ProjectSnapshot.objects.create(
            project=self.project, name="Ref", created_by=self.owner
        )
        ProjectSnapshotEntry.objects.create(
            snapshot=snapshot, path="shared/Link.FCStd", revision=self.revision
        )
        self.upload("shared/Link.FCStd", b"document")
        response = self.post_json(
            reverse("plm:api_revision_checkout", args=[self.revision.id]),
            {"snapshot_id": snapshot.id},
        )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Checkout.objects.exists())
        self.assertFalse(CheckoutDocument.objects.exists())

    def test_add_file_collides_with_pinned_document(self):
        self.upload("extra.FCStd", b"document")
        checkout_id = self.checkout()["checkout"]["id"]
        extra_part = Part.objects.create(project=self.project, number="IP-3", name="Extra")
        extra = create_revision_from_upload(
            extra_part,
            fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Extra"), "R0001"),
                name="extra.FCStd",
            ),
            self.owner,
        )
        response = self.post_json(
            reverse("plm:api_checkout_add_file", args=[checkout_id]),
            {"revision_id": extra.id},
        )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(
            Checkout.objects.get(id=checkout_id).added_files.exists()
        )

    def test_remove_file_keeps_documents_intact(self):
        pinned, _ = self.upload("keep.txt", b"keep")
        extra_part = Part.objects.create(project=self.project, number="IP-4", name="Extra")
        extra = create_revision_from_upload(
            extra_part,
            fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Extra"), "R0001"),
                name="extra.FCStd",
            ),
            self.owner,
        )
        data = self.checkout()
        checkout_id = data["checkout"]["id"]
        self.post_json(
            reverse("plm:api_checkout_add_file", args=[checkout_id]),
            {"revision_id": extra.id},
        )
        removed = self.post_json(
            reverse("plm:api_checkout_remove_file", args=[checkout_id]),
            {"path": "extra.FCStd"},
        )
        self.assertEqual(removed.status_code, 200)
        documents = self.document_entries(checkout_id)
        self.assertEqual([item["version_id"] for item in documents], [pinned.id])
        self.assertTrue(
            CheckoutDocument.objects.filter(checkout_id=checkout_id, version=pinned).exists()
        )

        # Documents themselves can never be removed.
        denied = self.post_json(
            reverse("plm:api_checkout_remove_file", args=[checkout_id]),
            {"path": "keep.txt"},
        )
        self.assertEqual(denied.status_code, 409)
        self.assertTrue(
            CheckoutDocument.objects.filter(checkout_id=checkout_id, version=pinned).exists()
        )

    # ---------------------------------------------------------------- 4. limits

    def test_document_count_budget_rejects_checkout(self):
        self.upload("x.txt", b"x")
        self.upload("y.txt", b"y")
        with mock.patch("plm.services.checkouts.CHECKOUT_DOCUMENT_LIMIT", 1):
            response = self.post_json(
                reverse("plm:api_revision_checkout", args=[self.revision.id])
            )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Checkout.objects.exists())
        self.assertFalse(CheckoutDocument.objects.exists())

    def test_total_bytes_budget_rejects_checkout(self):
        self.upload("big.bin", b"0123456789")
        with mock.patch(
            "plm.services.checkouts.CHECKOUT_DOCUMENT_TOTAL_BYTES_LIMIT", 4
        ):
            response = self.post_json(
                reverse("plm:api_revision_checkout", args=[self.revision.id])
            )
        self.assertEqual(response.status_code, 409)
        self.assertIn("2 GiB", response.json()["error"])
        self.assertFalse(Checkout.objects.exists())

    # ------------------------------------------------------- 5. rights / status

    def test_manifest_and_downloads_require_read_scope(self):
        self.upload("a.txt", b"a")
        checkout_id = self.checkout()["checkout"]["id"]
        manifest_url = reverse("plm:api_checkout_manifest", args=[checkout_id])

        self.assertEqual(self.client.get(manifest_url).status_code, 401)
        self.authorize(self.owner, [ApiToken.Scope.WRITE, ApiToken.Scope.CHECKOUT])
        self.assertEqual(self.client.get(manifest_url, **self.auth).status_code, 403)
        self.authorize(self.owner, [ApiToken.Scope.READ])
        self.assertEqual(self.client.get(manifest_url, **self.auth).status_code, 200)

        entry = self.document_entries(checkout_id)[0]
        self.authorize(self.owner, [ApiToken.Scope.WRITE, ApiToken.Scope.CHECKOUT])
        self.assertEqual(
            self.client.get(
                reverse("plm:api_project_document_file", args=[entry["version_id"]]),
                **self.auth,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(
                reverse("plm:api_project_document_file", args=[entry["version_id"]]),
                HTTP_AUTHORIZATION="Bearer does-not-exist",
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.get(
                reverse("plm:api_project_document_file", args=[999999]),
                HTTP_AUTHORIZATION="Bearer " + self.raw_token,
            ).status_code,
            404,
        )

    def test_checkout_creation_requires_checkout_scope_and_model_right(self):
        url = reverse("plm:api_revision_checkout", args=[self.revision.id])
        # No token at all → 401
        self.auth = {}
        self.assertEqual(
            self.client.post(url, "{}", content_type="application/json").status_code, 401
        )
        # Scopes complete, but user may not mutate models → 403
        reader = get_user_model().objects.create_user(username="indep-reader")
        self.authorize(reader, [ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT, ApiToken.Scope.WRITE])
        self.assertEqual(
            self.client.post(url, "{}", content_type="application/json", **self.auth).status_code,
            403,
        )
        # CHECKOUT scope missing → 403, even with READ and WRITE
        self.authorize(self.colleague, [ApiToken.Scope.READ, ApiToken.Scope.WRITE])
        self.assertEqual(
            self.client.post(url, "{}", content_type="application/json", **self.auth).status_code,
            403,
        )

    def test_checkin_is_owner_or_admin_only(self):
        checkout_id = self.checkout()["checkout"]["id"]
        # Non-owner editor without admin role → 403
        self.authorize(self.colleague, [ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT, ApiToken.Scope.WRITE])
        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {"file": SimpleUploadedFile("part.FCStd", make_fcstd_bytes("Part", "changed"))},
            **self.auth,
        )
        self.assertEqual(response.status_code, 403)

        # Admin colleague may check in.
        admin2 = get_user_model().objects.create_user(username="indep-admin2")
        admin2.groups.add(Group.objects.get_or_create(name=ROLE_ADMIN)[0])
        self.authorize(admin2, [ApiToken.Scope.READ, ApiToken.Scope.CHECKOUT, ApiToken.Scope.WRITE])
        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {"file": fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Part", "changed"), "R0002"), name="part.FCStd"
            )},
            **self.auth,
        )
        self.assertEqual(response.status_code, 201, response.content)

    def test_document_upload_needs_write_scope_and_upload_right(self):
        url = reverse("plm:api_project_documents", args=[self.project.id])
        payload = {"path": "up.txt", "file": SimpleUploadedFile("up.txt", b"up")}

        reader = get_user_model().objects.create_user(username="indep-ro")
        self.authorize(reader, [ApiToken.Scope.WRITE])
        self.assertEqual(self.client.post(url, payload, **self.auth).status_code, 403)

        editor = get_user_model().objects.create_user(username="indep-ed")
        editor.groups.add(Group.objects.get_or_create(name=ROLE_EDITOR)[0])
        self.authorize(editor, [ApiToken.Scope.READ])
        self.assertEqual(self.client.post(url, payload, **self.auth).status_code, 403)

        self.authorize(editor, [ApiToken.Scope.READ, ApiToken.Scope.WRITE])
        response = self.client.post(url, payload, **self.auth)
        self.assertEqual(response.status_code, 201, response.content)

    # ------------------------------------------------ 6. dedupe / audit / baseline

    def test_dedupe_audit_and_unchanged_baseline(self):
        url = reverse("plm:api_project_documents", args=[self.project.id])

        first = self.client.post(
            url,
            {"path": "audit.txt", "file": SimpleUploadedFile("audit.txt", b"same")},
            **self.auth,
        )
        self.assertEqual(first.status_code, 201)
        self.assertTrue(first.json()["created"])

        again = self.client.post(
            url,
            {"path": "audit.txt", "file": SimpleUploadedFile("audit.txt", b"same")},
            **self.auth,
        )
        self.assertEqual(again.status_code, 200)
        self.assertFalse(again.json()["created"])
        self.assertEqual(
            again.json()["version"]["id"], first.json()["version"]["id"]
        )

        events = AuditEvent.objects.filter(
            action=AuditEvent.Action.PROJECT_DOCUMENT_UPLOADED
        ).order_by("id")
        self.assertEqual(events.count(), 2)
        self.assertEqual([event.metadata["created"] for event in events], [True, False])
        self.assertTrue(all(event.metadata.get("path") == "audit.txt" for event in events))

        # Baseline of a checkout created afterwards is unaffected by dedupe.
        self.upload("pinned.txt", b"base")
        data = self.checkout()
        documents = data["manifest"]["documents"]
        self.assertEqual(len(documents), 2)
        before = {item["path"]: item["sha256"] for item in documents}
        self.client.post(
            url,
            {"path": "pinned.txt", "file": SimpleUploadedFile("pinned.txt", b"base")},
            **self.auth,
        )
        after = {
            item["path"]: item["sha256"] for item in self.document_entries(data["checkout"]["id"])
        }
        self.assertEqual(before, after)

    # -------------------------------------------------- 7. snapshot semantics

    def test_checkin_snapshot_takes_source_snapshot_documents_not_pins(self):
        original, _ = self.upload("sheet.txt", b"original")
        snapshot = ProjectSnapshot.objects.create(
            project=self.project, name="Quelle", created_by=self.owner
        )
        ProjectSnapshotDocument.objects.create(
            snapshot=snapshot, version=original, path="sheet.txt"
        )
        # Checkout pins the newer version at creation time.
        self.upload("sheet.txt", b"newer")

        data = self.checkout(snapshot_id=snapshot.id)
        checkout_id = data["checkout"]["id"]
        pinned = data["manifest"]["documents"]
        self.assertEqual(pinned[0]["version_number"], 2)
        # Structural change so the completed snapshot exists.
        extra_part = Part.objects.create(project=self.project, number="IP-5", name="Extra")
        extra = create_revision_from_upload(
            extra_part,
            fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Extra"), "R0001"),
                name="extra.FCStd",
            ),
            self.owner,
        )
        self.post_json(
            reverse("plm:api_checkout_add_file", args=[checkout_id]),
            {"revision_id": extra.id},
        )
        # Concurrent new upload after the checkout must not leak into the snapshot.
        self.upload("sheet.txt", b"newest")
        self.upload("uploaded-now.txt", b"brand new")

        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {"file": fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Part", "changed"), "R0002"), name="part.FCStd"
            )},
            **self.auth,
        )
        self.assertEqual(response.status_code, 201, response.content)
        completed = ProjectSnapshot.objects.order_by("-id").first()
        self.assertIsNotNone(completed)
        self.assertNotEqual(completed.id, snapshot.id)
        pinned_paths = list(completed.documents.values_list("path", flat=True))
        self.assertIn("sheet.txt", pinned_paths)
        self.assertNotIn("uploaded-now.txt", pinned_paths)
        sheet_version_id = completed.documents.get(path="sheet.txt").version_id
        self.assertEqual(sheet_version_id, original.id)

    def test_checkin_without_source_snapshot_creates_no_document_pins(self):
        self.upload("plain.txt", b"p")
        checkout_id = self.checkout()["checkout"]["id"]
        response = self.client.post(
            reverse("plm:api_checkout_checkin", args=[checkout_id]),
            {"file": fcstd_upload_from_bytes(
                fcstd_with_plm_revision(make_fcstd_bytes("Part", "changed"), "R0002"), name="part.FCStd"
            )},
            **self.auth,
        )
        self.assertEqual(response.status_code, 201, response.content)
        completed = ProjectSnapshot.objects.order_by("-id").first()
        if completed is not None:
            self.assertFalse(completed.documents.exists())
