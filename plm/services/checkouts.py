import unicodedata
from pathlib import PurePosixPath

from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.utils import timezone

from ..derivatives import prepare_revision_derivatives
from ..cad_files import validate_project_file_upload
from ..models import (
    AuditEvent,
    Checkout,
    CheckoutDocument,
    CheckoutFileAddition,
    ProjectDocument,
    ProjectDocumentVersion,
)
from .common import safe_snapshot_path
from .documents import clean_document_path
from .manifests import (
    manifest_entries_by_path,
    manifest_entries_for_checkout,
    manifest_entries_for_revision,
)
from .revisions import create_revision_from_upload, fcstd_model_changed
from .snapshots import (
    create_snapshot_from_checkout_revisions,
    snapshot_entry_for_revision,
)


CHECKOUT_DOCUMENT_LIMIT = 10_000
CHECKOUT_DOCUMENT_TOTAL_BYTES_LIMIT = 2 * 1024 * 1024 * 1024


def collision_key(path):
    return tuple(
        unicodedata.normalize("NFC", part).casefold()
        for part in PurePosixPath(str(path)).parts
    )


def path_prefix_collisions(paths):
    grouped = {}
    for path in paths:
        grouped.setdefault(collision_key(path), []).append(path)
    collisions = []
    for group in grouped.values():
        if len(group) > 1:
            collisions.extend(group)
    for key, group in grouped.items():
        for index in range(1, len(key)):
            other = grouped.get(key[:index])
            if other:
                collisions.extend(other)
                collisions.extend(group)
                break
    return sorted(set(collisions))


def _latest_version_field(field):
    return Subquery(
        ProjectDocumentVersion.objects.filter(document=OuterRef("pk"))
        .order_by("-number")
        .values(field)[:1]
    )


def active_document_pins(project):
    """Pin every active document at its highest version in one query."""
    documents = list(
        ProjectDocument.objects.filter(project=project, is_archived=False)
        .annotate(
            latest_version_id=_latest_version_field("id"),
            latest_version_number=_latest_version_field("number"),
            latest_filename=_latest_version_field("filename"),
            latest_sha256=_latest_version_field("sha256"),
            latest_size=_latest_version_field("size"),
            latest_file=_latest_version_field("file"),
        )
        .order_by("path")
    )
    pins = []
    for document in documents:
        if document.latest_version_id is None:
            raise ValidationError(
                f"Aktive Projektdatei ohne Version: {document.path}. "
                "Der Checkout wurde nicht angelegt."
            )
        clean_document_path(document.path)
        if not document.latest_file or not default_storage.exists(document.latest_file):
            raise ValidationError(
                f"Datei der Projektdatei fehlt im Speicher: {document.path}."
            )
        pins.append(
            {
                "path": document.path,
                "document_id": document.id,
                "version_id": document.latest_version_id,
                "version_number": document.latest_version_number,
                "filename": document.latest_filename,
                "sha256": document.latest_sha256,
                "size_bytes": document.latest_size,
                "file": document.latest_file,
            }
        )
    if len(pins) > CHECKOUT_DOCUMENT_LIMIT:
        raise ValidationError(
            "Der Checkout enthält zu viele Projektdateien "
            f"(mehr als {CHECKOUT_DOCUMENT_LIMIT}). Der Checkout wurde nicht angelegt."
        )
    total_bytes = sum(pin["size_bytes"] or 0 for pin in pins)
    if total_bytes > CHECKOUT_DOCUMENT_TOTAL_BYTES_LIMIT:
        raise ValidationError(
            "Die gepinnten Projektdateien überschreiten 2 GiB. "
            "Der Checkout wurde nicht angelegt."
        )
    return pins


def validate_checkin_upload(uploaded_file):
    metadata = validate_project_file_upload(uploaded_file)
    if metadata["file_format"] != "fcstd":
        raise ValidationError("Beim Check-in sind nur FreeCAD-Dateien erlaubt.")
    return metadata


@transaction.atomic
def create_checkout(base_revision, checked_out_by, snapshot=None, workspace_hint=""):
    part = base_revision.part
    if base_revision.file_format != "fcstd":
        raise ValidationError(
            "Nur FreeCAD-Revisionen können ausgecheckt und bearbeitet werden."
        )
    if Checkout.objects.filter(part=part, status=Checkout.Status.ACTIVE).exists():
        raise ValidationError("Dieses Teil ist bereits ausgecheckt.")
    if snapshot is None:
        root_entry = snapshot_entry_for_revision(base_revision)
        if root_entry is not None:
            snapshot = root_entry.snapshot
    entries = manifest_entries_for_revision(base_revision, snapshot=snapshot)
    pins = active_document_pins(part.project)
    revision_paths = [entry["path"] for entry in entries]
    collisions = path_prefix_collisions(revision_paths + [pin["path"] for pin in pins])
    if collisions:
        raise ValidationError(
            "Projektdatei kollidiert mit Checkout-Pfad: "
            f"{', '.join(collisions)}. Der Checkout wurde nicht angelegt."
        )
    checkout = Checkout.objects.create(
        part=part,
        base_revision=base_revision,
        snapshot=snapshot,
        checked_out_by=checked_out_by,
        workspace_hint=workspace_hint.strip(),
        documents_pinned=True,
    )
    CheckoutDocument.objects.bulk_create(
        [
            CheckoutDocument(
                checkout=checkout,
                version_id=pin["version_id"],
                path=pin["path"],
            )
            for pin in pins
        ]
    )
    AuditEvent.objects.create(
        actor=checked_out_by,
        action=AuditEvent.Action.CHECKOUT_CREATED,
        object_repr=str(checkout),
        metadata={
            "checkout_id": checkout.id,
            "part_id": part.id,
            "base_revision_id": base_revision.id,
            "base_revision_code": base_revision.revision_code,
            "snapshot_id": snapshot.id if snapshot else None,
            "documents_pinned": True,
            "document_count": len(pins),
        },
    )
    return checkout


@transaction.atomic
def cancel_checkout(checkout, actor):
    if checkout.status != Checkout.Status.ACTIVE:
        raise ValidationError("Nur aktive Checkouts koennen abgebrochen werden.")
    checkout.status = Checkout.Status.CANCELED
    checkout.canceled_at = timezone.now()
    checkout.save(update_fields=["status", "canceled_at", "updated_at"])
    AuditEvent.objects.create(
        actor=actor,
        action=AuditEvent.Action.CHECKOUT_CANCELED,
        object_repr=str(checkout),
        metadata={
            "checkout_id": checkout.id,
            "part_id": checkout.part_id,
            "base_revision_id": checkout.base_revision_id,
        },
    )
    return checkout


@transaction.atomic
def add_checkout_file(checkout, revision, actor):
    if checkout.status != Checkout.Status.ACTIVE:
        raise ValidationError("Teile können nur zu aktiven Checkouts hinzugefügt werden.")
    if revision.part.project_id != checkout.part.project_id:
        raise ValidationError("Das Teil gehört nicht zum Projekt des Checkouts.")
    if revision.part.is_archived:
        raise ValidationError("Archivierte Teile können nicht hinzugefügt werden.")
    if Checkout.objects.filter(
        part=revision.part,
        status=Checkout.Status.ACTIVE,
    ).exclude(id=checkout.id).exists():
        raise ValidationError("Das hinzuzufügende Teil ist bereits eigenständig ausgecheckt.")

    current_entries = manifest_entries_for_checkout(checkout)
    if any(entry["revision"].part_id == revision.part_id for entry in current_entries):
        raise ValidationError("Dieses Teil ist bereits im Checkout enthalten.")

    snapshot_entry = None
    if checkout.snapshot_id:
        snapshot_entry = (
            checkout.snapshot.entries.filter(revision__part=revision.part)
            .select_related("revision")
            .order_by("path")
            .first()
        )
    if snapshot_entry is not None:
        path = safe_snapshot_path(snapshot_entry.path)
    else:
        root_entry = next(entry for entry in current_entries if entry["is_root"])
        root_dir = PurePosixPath(root_entry["path"]).parent
        filename = PurePosixPath(revision.original_filename).name
        path = safe_snapshot_path(str(root_dir / filename))

    existing_paths = [entry["path"] for entry in current_entries]
    existing_paths.extend(checkout.documents.values_list("path", flat=True))
    collisions = path_prefix_collisions(existing_paths + [path])
    if collisions:
        raise ValidationError(
            "Projektdatei kollidiert mit Checkout-Pfad: "
            f"{', '.join(collisions)}."
        )

    addition = CheckoutFileAddition.objects.create(
        checkout=checkout,
        revision=revision,
        path=path,
    )
    AuditEvent.objects.create(
        actor=actor,
        action=AuditEvent.Action.CHECKOUT_FILE_ADDED,
        object_repr=str(checkout),
        metadata={
            "checkout_id": checkout.id,
            "part_id": revision.part_id,
            "revision_id": revision.id,
            "path": path,
        },
    )
    return addition


@transaction.atomic
def remove_checkout_file(checkout, path, actor):
    if checkout.status != Checkout.Status.ACTIVE:
        raise ValidationError("Nur aus aktiven Checkouts koennen Teile entfernt werden.")

    path = safe_snapshot_path(path.strip())
    if checkout.documents.filter(path=path).exists():
        raise ValidationError("Projektdateien können nicht aus dem Checkout entfernt werden.")
    entries_by_path = {
        entry["path"]: entry for entry in manifest_entries_for_checkout(checkout)
    }
    entry = entries_by_path.get(path)
    if entry is None:
        raise ValidationError("Dateipfad ist nicht Teil des Checkout-Manifests.")
    if entry["is_root"]:
        raise ValidationError("Das Hauptteil kann nicht aus dem Checkout entfernt werden.")

    addition = checkout.added_files.filter(path=path).first()
    canceled_addition = addition is not None
    if addition is not None:
        addition.delete()
    else:
        removed_paths = list(checkout.removed_paths or [])
        if path in removed_paths:
            raise ValidationError("Dieses Teil wurde bereits aus dem Checkout entfernt.")
        removed_paths.append(path)
        checkout.removed_paths = sorted(removed_paths)
        checkout.save(update_fields=["removed_paths", "updated_at"])

    AuditEvent.objects.create(
        actor=actor,
        action=AuditEvent.Action.CHECKOUT_FILE_REMOVED,
        object_repr=str(checkout),
        metadata={
            "checkout_id": checkout.id,
            "part_id": entry["revision"].part_id,
            "revision_id": entry["revision"].id,
            "path": path,
            "canceled_addition": canceled_addition,
        },
    )
    return entry


def complete_checkout(checkout, actor, completed_revision=None, revisions=None, change_summary=""):
    revisions = revisions or []
    checkout.status = Checkout.Status.COMPLETED
    checkout.completed_revision = completed_revision
    checkout.completed_at = timezone.now()
    checkout.save(
        update_fields=[
            "status",
            "completed_revision",
            "completed_at",
            "updated_at",
        ]
    )
    completed_snapshot = create_snapshot_from_checkout_revisions(
        checkout,
        actor,
        revisions,
    )
    AuditEvent.objects.create(
        actor=actor,
        action=AuditEvent.Action.CHECKOUT_COMPLETED,
        object_repr=str(checkout),
        metadata={
            "checkout_id": checkout.id,
            "part_id": checkout.part_id,
            "change_summary": change_summary,
            "base_revision_id": checkout.base_revision_id,
            "completed_revision_id": completed_revision.id if completed_revision else None,
            "completed_revision_code": (
                completed_revision.revision_code if completed_revision else ""
            ),
            "revisions": [
                {
                    "path": item["path"],
                    "revision_id": item["revision"].id,
                    "revision_code": item["revision"].revision_code,
                }
                for item in revisions
            ],
            "removed_paths": sorted(checkout.removed_paths or []),
            "added_paths": list(
                checkout.added_files.order_by("path").values_list("path", flat=True)
            ),
            "completed_snapshot_id": completed_snapshot.id if completed_snapshot else None,
        },
    )
    return checkout


@transaction.atomic
def checkin_checkout(checkout, uploaded_file, actor, notes=""):
    if checkout.status != Checkout.Status.ACTIVE:
        raise ValidationError("Nur aktive Checkouts koennen eingecheckt werden.")
    validated = validate_checkin_upload(uploaded_file)
    if not fcstd_model_changed(checkout.base_revision, uploaded_file, validated_metadata=validated):
        return {
            "root_revision": None,
            "revisions": [],
            "ignored_files": [
                {
                    "path": checkout.base_revision.original_filename,
                    "reason": "no_model_change",
                }
            ],
        }

    revision = create_revision_from_upload(
        part=checkout.part,
        uploaded_file=uploaded_file,
        created_by=actor,
        notes=notes,
        normalize_plm_revision=True,
        _validated_metadata=validated,
    )
    complete_checkout(
        checkout,
        actor,
        completed_revision=revision,
        change_summary=notes,
        revisions=[
            {
                "path": checkout.base_revision.original_filename,
                "revision": revision,
            }
        ],
    )
    prepare_revision_derivatives([revision], actor)
    return {
        "root_revision": revision,
        "revisions": [
            {
                "path": checkout.base_revision.original_filename,
                "revision": revision,
                "is_root": True,
            }
        ],
        "ignored_files": [],
    }


@transaction.atomic
def checkin_checkout_files(checkout, files_metadata, uploaded_files, actor, notes=""):
    if checkout.status != Checkout.Status.ACTIVE:
        raise ValidationError("Nur aktive Checkouts koennen eingecheckt werden.")
    has_structural_changes = bool(checkout.removed_paths) or checkout.added_files.exists()
    if not files_metadata and not has_structural_changes:
        raise ValidationError("Keine Dateien fuer den Check-in angegeben.")

    manifest_by_path = manifest_entries_by_path(checkout)
    revisions = []
    ignored_files = []
    root_revision = None

    for item in files_metadata:
        if not isinstance(item, dict):
            raise ValidationError("files_metadata muss Objekte enthalten.")
        field = (item.get("field") or "").strip()
        path = safe_snapshot_path((item.get("path") or "").strip())
        if path not in manifest_by_path:
            raise ValidationError("Dateipfad ist nicht Teil des Checkout-Manifests.")

        manifest_entry = manifest_by_path[path]
        manifest_revision = manifest_entry["revision"]
        if manifest_revision.file_format != "fcstd":
            raise ValidationError(
                "STEP- und STL-Projektdateien sind im Checkout schreibgeschützt."
            )
        if item.get("revision_id") != manifest_revision.id:
            raise ValidationError("Revision passt nicht zum Checkout-Manifest.")
        if item.get("base_sha256") != manifest_revision.sha256:
            raise ValidationError("Basis-Hash passt nicht zum Checkout-Manifest.")
        if bool(item.get("is_root")) != bool(manifest_entry["is_root"]):
            raise ValidationError("Root-Markierung passt nicht zum Checkout-Manifest.")

        uploaded_file = uploaded_files.get(field)
        if uploaded_file is None:
            raise ValidationError("Upload-Datei fehlt fuer files_metadata.")
        validated = validate_checkin_upload(uploaded_file)
        uploaded_sha256 = validated["sha256"]
        if item.get("sha256") and item["sha256"] != uploaded_sha256:
            raise ValidationError("Upload-Hash passt nicht zu files_metadata.")
        if not fcstd_model_changed(manifest_revision, uploaded_file, validated_metadata=validated):
            ignored_files.append(
                {
                    "path": path,
                    "reason": "no_model_change",
                }
            )
            continue

        revision = create_revision_from_upload(
            part=manifest_revision.part,
            uploaded_file=uploaded_file,
            created_by=actor,
            notes=notes,
            normalize_plm_revision=True,
            _validated_metadata=validated,
        )
        revision_entry = {
            "path": path,
            "revision": revision,
            "is_root": manifest_entry["is_root"],
        }
        revisions.append(revision_entry)
        if manifest_entry["is_root"]:
            root_revision = revision

    if revisions or has_structural_changes:
        complete_checkout(
            checkout,
            actor,
            completed_revision=root_revision,
            revisions=revisions,
            change_summary=notes,
        )
        prepare_revision_derivatives(
            [entry["revision"] for entry in revisions],
            actor,
        )
    return {
        "root_revision": root_revision,
        "revisions": revisions,
        "ignored_files": ignored_files,
    }
