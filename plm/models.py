from hashlib import sha256
from uuid import uuid4

from django.db import models
from django.core.exceptions import ValidationError
from django.conf import settings
from django.utils import timezone


class TimeStampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class ProjectTag(models.Model):
    name = models.CharField(max_length=80)
    key = models.CharField(max_length=240, unique=True, editable=False)

    class Meta:
        ordering = ["key"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.name = " ".join(self.name.split())
        self.key = self.name.casefold()
        super().save(*args, **kwargs)


class PartTag(models.Model):
    name = models.CharField(max_length=255)
    identity_hash = models.CharField(max_length=64, unique=True, editable=False)

    class Meta:
        ordering = ["name", "pk"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.name = " ".join(self.name.split())
        if not self.name or "," in self.name:
            raise ValidationError("Ein Teile-Tag darf nicht leer sein oder ein Komma enthalten.")
        self.identity_hash = sha256(self.name.casefold().encode("utf-8")).hexdigest()
        super().save(*args, **kwargs)


class ProjectFolder(models.Model):
    name = models.CharField(max_length=200)
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="children")

    class Meta:
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["parent", "name"], name="unique_folder_name_per_parent"),
            models.UniqueConstraint(fields=["name"], condition=models.Q(parent__isnull=True), name="unique_root_folder_name"),
        ]

    def __str__(self):
        return self.name


class Project(TimeStampedModel):
    class Status(models.TextChoices):
        RUNNING = "running", "Laufend"
        COMPLETED = "completed", "Abgeschlossen"
        IDEA = "idea", "Idee"
        IMPORTANT = "important", "Wichtig"
        ORDER = "order", "Auftrag"

    folder = models.ForeignKey(ProjectFolder, null=True, blank=True, on_delete=models.PROTECT, related_name="projects")
    main_part = models.ForeignKey("Part", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    variant_assembly_family = models.ForeignKey("PartFamily", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    variant_print_family = models.ForeignKey("PartFamily", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    tags = models.ManyToManyField(ProjectTag, blank=True, related_name="projects")
    code = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.RUNNING,
    )
    project_date = models.DateField(default=timezone.localdate)
    is_archived = models.BooleanField(default=False)

    class Meta:
        ordering = ["code"]

    def __str__(self):
        return f"{self.code} - {self.name}"

    def clean(self):
        super().clean()
        for field in ("variant_assembly_family", "variant_print_family"):
            family = getattr(self, field)
            if family is not None and family.project_id != self.pk:
                raise ValidationError({field: "Die Teilefamilie gehört zu einem anderen Projekt."})


class PartFamily(TimeStampedModel):
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="part_families")
    name = models.CharField(max_length=200)

    def __str__(self):
        return self.name


class ProjectVariant(TimeStampedModel):
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="variants")
    name = models.CharField(max_length=200)
    position = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["position", "pk"]
        constraints = [models.UniqueConstraint(fields=["project", "name"], name="unique_project_variant_name")]

    def __str__(self):
        return f"{self.project.code} - {self.name}"


class Part(TimeStampedModel):
    class Category(models.TextChoices):
        PART = "part", "Teil"
        ASSEMBLY = "assembly", "Baugruppe"

    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="parts")
    family = models.ForeignKey(
        PartFamily, on_delete=models.PROTECT, related_name="parts", null=True, blank=True,
    )
    project_variant = models.ForeignKey(
        ProjectVariant, on_delete=models.PROTECT, related_name="parts", null=True, blank=True,
    )
    variant_source_revision = models.ForeignKey(
        "Revision", on_delete=models.PROTECT, related_name="derived_variants", null=True, blank=True,
    )
    number = models.CharField(max_length=80)
    name = models.CharField(max_length=200)
    category = models.CharField(
        max_length=20,
        choices=Category.choices,
        default=Category.PART,
    )
    description = models.TextField(blank=True)
    material = models.CharField(max_length=120, blank=True)
    supplier = models.CharField(max_length=160, blank=True)
    tags = models.ManyToManyField(
        PartTag,
        blank=True,
        related_name="parts",
    )
    is_archived = models.BooleanField(default=False)

    class Meta:
        ordering = ["project__code", "number"]
        constraints = [
            models.UniqueConstraint(
                fields=["project", "number"],
                name="unique_part_number_per_project",
            ),
        ]

    def __str__(self):
        return f"{self.number} - {self.name}"

    def clean(self):
        super().clean()
        if self.project_variant_id and self.project_variant.project_id != self.project_id:
            raise ValidationError({"project_variant": "Die Ausführung gehört zu einem anderen Projekt."})

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.is_archived:
            Project.objects.filter(main_part_id=self.pk).update(main_part=None)


def revision_upload_path(instance, filename):
    project_id = instance.part.project_id or "unassigned-project"
    part_id = instance.part_id or "unassigned-part"
    return f"projects/{project_id}/parts/{part_id}/revisions/{instance.revision_code}/{filename}"


def revision_artifact_upload_path(instance, filename):
    revision = instance.revision
    project_id = revision.part.project_id or "unassigned-project"
    part_id = revision.part_id or "unassigned-part"
    artifact_type = instance.artifact_type or "artifact"
    return (
        f"projects/{project_id}/parts/{part_id}/revisions/"
        f"{revision.revision_code}/artifacts/{artifact_type}/{filename}"
    )


def manufacturing_file_upload_path(instance, filename):
    revision = instance.revision
    project_id = revision.part.project_id or "unassigned-project"
    part_id = revision.part_id or "unassigned-part"
    return (
        f"projects/{project_id}/parts/{part_id}/revisions/"
        f"{revision.revision_code}/manufacturing/{instance.storage_key}/{filename}"
    )


def manufacturing_thumbnail_upload_path(instance, filename):
    revision = instance.revision
    project_id = revision.part.project_id or "unassigned-project"
    part_id = revision.part_id or "unassigned-part"
    return (
        f"projects/{project_id}/parts/{part_id}/revisions/"
        f"{revision.revision_code}/manufacturing/{instance.storage_key}/preview/{filename}"
    )


def manufacturing_run_attachment_upload_path(instance, filename):
    manufacturing_file = instance.run.manufacturing_file
    revision = manufacturing_file.revision
    project_id = revision.part.project_id or "unassigned-project"
    part_id = revision.part_id or "unassigned-part"
    return (
        f"projects/{project_id}/parts/{part_id}/revisions/"
        f"{revision.revision_code}/manufacturing/{manufacturing_file.storage_key}/"
        f"runs/{instance.run_id}/attachments/{filename}"
    )


def print_project_upload_path(instance, filename):
    project = instance
    return f"projects/{project.project_id}/print-projects/{project.storage_key}/{filename}"


def print_project_source_upload_path(instance, filename):
    return (
        f"projects/{instance.print_project.project_id}/print-projects/"
        f"{instance.print_project.storage_key}/sources/{instance.storage_key}/{filename}"
    )


def print_project_snapshot_upload_path(instance, filename):
    return (
        f"projects/{instance.print_project.project_id}/print-projects/"
        f"{instance.print_project.storage_key}/snapshots/{instance.storage_key}/{filename}"
    )


def print_project_plate_preview_upload_path(instance, filename):
    return (
        f"projects/{instance.print_project.project_id}/print-projects/"
        f"{instance.print_project.storage_key}/plates/{instance.plate_number}/{filename}"
    )


class Revision(TimeStampedModel):
    class FileFormat(models.TextChoices):
        FCSTD = "fcstd", "FreeCAD"
        STEP = "step", "STEP"
        STL = "stl", "STL"

    class Status(models.TextChoices):
        DRAFT = "draft", "Entwurf"
        RELEASED = "released", "Freigegeben"
        OBSOLETE = "obsolete", "Obsolet"

    part = models.ForeignKey(Part, on_delete=models.PROTECT, related_name="revisions")
    revision_code = models.CharField(max_length=20)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.DRAFT,
    )
    file = models.FileField(upload_to=revision_upload_path)
    file_format = models.CharField(
        max_length=10,
        choices=FileFormat.choices,
        default=FileFormat.FCSTD,
    )
    original_filename = models.CharField(max_length=255)
    sha256 = models.CharField(max_length=64)
    size_bytes = models.PositiveBigIntegerField()
    notes = models.TextField(blank=True)
    extracted_metadata = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_revisions",
    )
    released_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["part__project__code", "part__number", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["part", "revision_code"],
                name="unique_revision_code_per_part",
            ),
        ]

    def __str__(self):
        return f"{self.part.number} {self.revision_code}"

    @property
    def png_status(self):
        """Ein zusammengefasster Status fuer die PNG-Ansichten.

        Die Einzelansichten sind technische Artefakte; in der Revisionskarte
        zaehlt nur, ob der letzte Lauf erfolgreich war.
        """
        artifacts = [a for a in self.artifacts.all() if a.artifact_type == "png"]
        jobs = [
            job for job in self.export_jobs.all()
            if job.job_type == ExportJob.JobType.PNG_VIEWS
        ]
        latest = jobs[0] if jobs else None
        if latest is not None:
            if latest.status == ExportJob.Status.FAILED:
                return {"state": "failed", "job": latest}
            if latest.status in (ExportJob.Status.QUEUED, ExportJob.Status.RUNNING):
                return {"state": "pending", "job": latest}
            if latest.status == ExportJob.Status.SUCCEEDED and artifacts:
                return {"state": "success", "job": latest}
        if artifacts:
            return {"state": "success", "job": latest}
        return {"state": "missing", "job": latest}

    @property
    def preview_summary(self):
        """Kurze, nutzerlesbare Zusammenfassung der erzeugten Vorschauen."""
        counts = {}
        for artifact in self.artifacts.all():
            counts[artifact.artifact_type] = counts.get(artifact.artifact_type, 0) + 1
        labels = []
        if counts.get("3mf"):
            labels.append("3D")
        for artifact_type in ("step", "stl"):
            if counts.get(artifact_type):
                labels.append(artifact_type.upper())
        return " · ".join(labels)


class ExportJob(TimeStampedModel):
    class JobType(models.TextChoices):
        INSPECT = "inspect", "FreeCAD-Analyse"
        EXPORT = "export", "Export"
        PNG_VIEWS = "png_views", "PNG-Ansichten"
        VIEWER = "viewer", "3D-Vorschau"

    class Status(models.TextChoices):
        QUEUED = "queued", "Wartend"
        RUNNING = "running", "Läuft"
        SUCCEEDED = "succeeded", "Erfolgreich"
        FAILED = "failed", "Fehlgeschlagen"

    class ExportFormat(models.TextChoices):
        STEP = "step", "STEP"
        STL = "stl", "STL"
        THREEMF = "3mf", "3MF"

    revision = models.ForeignKey(
        Revision,
        on_delete=models.PROTECT,
        related_name="export_jobs",
    )
    job_type = models.CharField(max_length=20, choices=JobType.choices)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.QUEUED,
    )
    export_format = models.CharField(
        max_length=10,
        choices=ExportFormat.choices,
        blank=True,
    )
    selected_objects = models.JSONField(default=list, blank=True)
    parameters = models.JSONField(default=dict, blank=True)
    log = models.TextField(blank=True)
    error = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_export_jobs",
    )
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.revision} {self.job_type} {self.status}"


class RevisionArtifact(TimeStampedModel):
    class ArtifactType(models.TextChoices):
        STEP = "step", "STEP"
        STL = "stl", "STL"
        THREEMF = "3mf", "3MF"
        GLB = "glb", "GLB"
        PNG = "png", "PNG"

    revision = models.ForeignKey(
        Revision,
        on_delete=models.PROTECT,
        related_name="artifacts",
    )
    job = models.ForeignKey(
        ExportJob,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="artifacts",
    )
    artifact_type = models.CharField(max_length=10, choices=ArtifactType.choices)
    view_name = models.CharField(max_length=40, blank=True)
    file = models.FileField(upload_to=revision_artifact_upload_path)
    original_filename = models.CharField(max_length=255)
    sha256 = models.CharField(max_length=64)
    size_bytes = models.PositiveBigIntegerField()
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["revision__part__project__code", "revision__part__number", "artifact_type", "view_name", "created_at"]

    def __str__(self):
        label = self.view_name or self.artifact_type
        return f"{self.revision} {label}"


class ManufacturingMachine(TimeStampedModel):
    class MachineType(models.TextChoices):
        PRINTER_3D = "printer_3d", "3D-Drucker"
        CNC = "cnc", "CNC"
        LASER = "laser", "Laser"
        EXTERNAL = "external", "Externer Fertiger"
        OTHER = "other", "Sonstige"

    name = models.CharField(max_length=160)
    machine_type = models.CharField(
        max_length=20,
        choices=MachineType.choices,
        default=MachineType.PRINTER_3D,
    )
    manufacturer = models.CharField(max_length=120, blank=True)
    model = models.CharField(max_length=120, blank=True)
    serial_number = models.CharField(max_length=120, blank=True)
    network_address = models.CharField(max_length=255, blank=True)
    integration_kind = models.CharField(
        max_length=80,
        blank=True,
        help_text="Spaeter z.B. bambulab, octoprint, moonraker oder vendor-api.",
    )
    metadata = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class ManufacturingFile(TimeStampedModel):
    class FileType(models.TextChoices):
        SLICER_3MF = "slicer_3mf", "Slicer-3MF"
        SLICER_PROJECT_3MF = "slicer_project_3mf", "Slicer-Projekt (Arbeitsstand)"
        GCODE = "gcode", "G-Code"
        BGCODE = "bgcode", "Bambu/Prusa BGCode"
        STL_PRINT = "stl_print", "STL Fertigung"
        STEP_VENDOR = "step_vendor", "STEP Fertiger"
        PDF_DRAWING = "pdf_drawing", "Fertigungs-PDF"
        OTHER = "other", "Sonstige"

    class Purpose(models.TextChoices):
        PRINT = "print", "3D-Druck"
        EXTERNAL_MANUFACTURING = "external_manufacturing", "Externe Fertigung"
        INSPECTION = "inspection", "Prüfung"
        DOCUMENTATION = "documentation", "Dokumentation"

    class Status(models.TextChoices):
        DRAFT = "draft", "Entwurf"
        APPROVED = "approved", "Freigegeben"
        PRINTED = "printed", "Gedruckt"
        OBSOLETE = "obsolete", "Obsolet"

    revision = models.ForeignKey(
        Revision,
        on_delete=models.PROTECT,
        related_name="manufacturing_files",
    )
    storage_key = models.UUIDField(default=uuid4, editable=False, unique=True)
    file_type = models.CharField(
        max_length=30,
        choices=FileType.choices,
        default=FileType.SLICER_3MF,
    )
    purpose = models.CharField(
        max_length=30,
        choices=Purpose.choices,
        default=Purpose.PRINT,
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.APPROVED,
    )
    file = models.FileField(upload_to=manufacturing_file_upload_path, max_length=500)
    thumbnail = models.FileField(
        upload_to=manufacturing_thumbnail_upload_path,
        max_length=500,
        blank=True,
    )
    thumbnail_original_filename = models.CharField(max_length=255, blank=True)
    original_filename = models.CharField(max_length=255)
    sha256 = models.CharField(max_length=64)
    size_bytes = models.PositiveBigIntegerField()
    label = models.CharField(max_length=160, blank=True)
    description = models.TextField(blank=True)
    slicer_name = models.CharField(max_length=120, blank=True)
    slicer_version = models.CharField(max_length=80, blank=True)
    machine = models.ForeignKey(
        ManufacturingMachine,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="manufacturing_files",
    )
    machine_label = models.CharField(max_length=160, blank=True)
    printer_profile = models.CharField(max_length=160, blank=True)
    material = models.CharField(max_length=120, blank=True)
    material_brand = models.CharField(max_length=120, blank=True)
    nozzle_diameter = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    layer_height = models.DecimalField(max_digits=5, decimal_places=3, null=True, blank=True)
    estimated_print_time_seconds = models.PositiveIntegerField(null=True, blank=True)
    estimated_material_g = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="uploaded_manufacturing_files",
    )

    class Meta:
        ordering = ["revision__part__project__code", "revision__part__number", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["revision", "sha256"],
                name="unique_manufacturing_file_sha_per_revision",
            ),
            models.UniqueConstraint(
                fields=["revision", "file_type"],
                condition=models.Q(file_type="slicer_project_3mf"),
                name="unique_slicer_project_per_revision",
            ),
        ]

    def __str__(self):
        label = self.label or self.original_filename
        return f"{self.revision} {label}"


class ManufacturingRun(TimeStampedModel):
    class Status(models.TextChoices):
        PLANNED = "planned", "Geplant"
        RUNNING = "running", "Läuft"
        SUCCEEDED = "succeeded", "Erfolgreich"
        FAILED = "failed", "Fehlgeschlagen"
        SCRAPPED = "scrapped", "Ausschuss"

    manufacturing_file = models.ForeignKey(
        ManufacturingFile,
        on_delete=models.PROTECT,
        related_name="runs",
    )
    machine = models.ForeignKey(
        ManufacturingMachine,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="runs",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PLANNED,
    )
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="manufacturing_runs",
    )
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    quantity = models.PositiveIntegerField(default=1)
    material_batch = models.CharField(max_length=160, blank=True)
    result_notes = models.TextField(blank=True)
    machine_report = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.manufacturing_file} {self.get_status_display()}"


class PrintProject(TimeStampedModel):
    """A multi-source, editable slicer project owned by a PLM project."""

    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="print_projects")
    primary_revision = models.ForeignKey(
        Revision, on_delete=models.PROTECT, related_name="primary_print_projects"
    )
    code = models.CharField(max_length=40)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    storage_key = models.UUIDField(default=uuid4, editable=False, unique=True)
    slicer_file = models.FileField(upload_to=print_project_upload_path, max_length=500, blank=True)
    slicer_original_filename = models.CharField(max_length=255, blank=True)
    slicer_sha256 = models.CharField(max_length=64, blank=True)
    slicer_size_bytes = models.PositiveBigIntegerField(default=0)
    slicer_metadata = models.JSONField(default=dict, blank=True)
    slicer_updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name="updated_print_projects",
    )

    class Meta:
        ordering = ["project__code", "code"]
        constraints = [
            models.UniqueConstraint(fields=["project", "code"], name="unique_print_project_code"),
        ]

    def __str__(self):
        return f"{self.project.code} {self.code} - {self.name}"


class PrintProjectSource(TimeStampedModel):
    class SourceType(models.TextChoices):
        REVISION = "revision", "PLM-Revision"
        EXTERNAL_STL = "external_stl", "Externe STL"

    print_project = models.ForeignKey(PrintProject, on_delete=models.CASCADE, related_name="sources")
    source_type = models.CharField(max_length=20, choices=SourceType.choices)
    revision = models.ForeignKey(Revision, on_delete=models.PROTECT, null=True, blank=True)
    storage_key = models.UUIDField(default=uuid4, editable=False, unique=True)
    file = models.FileField(upload_to=print_project_source_upload_path, max_length=500, blank=True)
    original_filename = models.CharField(max_length=255, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    size_bytes = models.PositiveBigIntegerField(default=0)
    label = models.CharField(max_length=160, blank=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["print_project", "revision"],
                condition=models.Q(source_type="revision"),
                name="unique_print_project_revision_source",
            ),
        ]

    def __str__(self):
        return self.label or self.original_filename or str(self.revision)


class PrintProjectPlate(TimeStampedModel):
    """Derived plate information from the current 3MF slicer project."""

    print_project = models.ForeignKey(
        PrintProject, on_delete=models.CASCADE, related_name="plates"
    )
    plate_number = models.PositiveIntegerField()
    name = models.CharField(max_length=255)
    preview = models.FileField(
        upload_to=print_project_plate_preview_upload_path,
        max_length=500,
        blank=True,
    )

    class Meta:
        ordering = ["plate_number"]
        constraints = [
            models.UniqueConstraint(
                fields=["print_project", "plate_number"],
                name="unique_print_project_plate_number",
            ),
        ]

    def __str__(self):
        return f"{self.print_project} – {self.name}"


class PrintProjectSnapshot(TimeStampedModel):
    print_project = models.ForeignKey(PrintProject, on_delete=models.CASCADE, related_name="snapshots")
    storage_key = models.UUIDField(default=uuid4, editable=False, unique=True)
    file = models.FileField(upload_to=print_project_snapshot_upload_path, max_length=500)
    original_filename = models.CharField(max_length=255)
    sha256 = models.CharField(max_length=64)
    size_bytes = models.PositiveBigIntegerField()
    bambuddy_archive_id = models.PositiveIntegerField(null=True, blank=True, unique=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        ordering = ["-created_at"]


class ManufacturingRunAttachment(TimeStampedModel):
    class AttachmentType(models.TextChoices):
        PHOTO = "photo", "Foto"
        LOG = "log", "Log"
        REPORT = "report", "Report"
        MEASUREMENT = "measurement", "Messprotokoll"
        OTHER = "other", "Sonstige"

    run = models.ForeignKey(
        ManufacturingRun,
        on_delete=models.PROTECT,
        related_name="attachments",
    )
    attachment_type = models.CharField(
        max_length=20,
        choices=AttachmentType.choices,
        default=AttachmentType.PHOTO,
    )
    file = models.FileField(
        upload_to=manufacturing_run_attachment_upload_path,
        max_length=500,
    )
    original_filename = models.CharField(max_length=255)
    sha256 = models.CharField(max_length=64)
    size_bytes = models.PositiveBigIntegerField()
    caption = models.CharField(max_length=255, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="uploaded_manufacturing_run_attachments",
    )

    class Meta:
        ordering = ["run", "attachment_type", "created_at"]

    def __str__(self):
        return f"{self.run} {self.original_filename}"


class Checkout(TimeStampedModel):
    class Status(models.TextChoices):
        ACTIVE = "active", "Aktiv"
        COMPLETED = "completed", "Eingecheckt"
        CANCELED = "canceled", "Abgebrochen"

    part = models.ForeignKey(Part, on_delete=models.PROTECT, related_name="checkouts")
    base_revision = models.ForeignKey(
        Revision,
        on_delete=models.PROTECT,
        related_name="checkouts",
    )
    snapshot = models.ForeignKey(
        "ProjectSnapshot",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="checkouts",
    )
    checked_out_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="checkouts",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ACTIVE,
    )
    workspace_hint = models.CharField(max_length=500, blank=True)
    removed_paths = models.JSONField(default=list, blank=True)
    documents_pinned = models.BooleanField(default=False)
    completed_revision = models.ForeignKey(
        Revision,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="completed_checkouts",
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    canceled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["part"],
                condition=models.Q(status="active"),
                name="unique_active_checkout_per_part",
            ),
        ]

    def __str__(self):
        return f"{self.part.number} {self.base_revision.revision_code} {self.status}"


class CheckoutFileAddition(TimeStampedModel):
    checkout = models.ForeignKey(
        Checkout,
        on_delete=models.CASCADE,
        related_name="added_files",
    )
    revision = models.ForeignKey(
        Revision,
        on_delete=models.PROTECT,
        related_name="checkout_additions",
    )
    path = models.CharField(max_length=500)

    class Meta:
        ordering = ["path"]
        constraints = [
            models.UniqueConstraint(
                fields=["checkout", "path"],
                name="unique_added_path_per_checkout",
            ),
            models.UniqueConstraint(
                fields=["checkout", "revision"],
                name="unique_added_revision_per_checkout",
            ),
        ]

    def __str__(self):
        return f"{self.checkout_id} {self.path} -> {self.revision}"


class CheckoutDocument(TimeStampedModel):
    checkout = models.ForeignKey(
        Checkout,
        on_delete=models.CASCADE,
        related_name="documents",
    )
    version = models.ForeignKey(
        "ProjectDocumentVersion",
        on_delete=models.PROTECT,
        related_name="checkout_pins",
    )
    path = models.CharField(max_length=500)

    class Meta:
        ordering = ["path"]
        constraints = [
            models.UniqueConstraint(
                fields=["checkout", "path"],
                name="unique_document_path_per_checkout",
            ),
            models.UniqueConstraint(
                fields=["checkout", "version"],
                name="unique_document_version_per_checkout",
            ),
        ]

    def __str__(self):
        return f"{self.checkout_id} {self.path} -> {self.version}"


class Annotation(TimeStampedModel):
    class Status(models.TextChoices):
        OPEN = "open", "Offen"
        RESOLVED = "resolved", "Erledigt"

    project = models.ForeignKey(
        Project,
        on_delete=models.PROTECT,
        related_name="annotations",
    )
    part = models.ForeignKey(
        Part,
        on_delete=models.PROTECT,
        related_name="annotations",
    )
    revision = models.ForeignKey(
        Revision,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="annotations",
    )
    object_name = models.CharField(max_length=200, blank=True)
    subelement = models.CharField(max_length=200, blank=True)
    viewer_anchor = models.JSONField(default=dict, blank=True)
    viewer_camera = models.JSONField(default=dict, blank=True)
    text = models.TextField()
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.OPEN,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_annotations",
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        target = self.object_name or self.part.number
        return f"{target}: {self.text[:60]}"


class ApiToken(TimeStampedModel):
    class Scope(models.TextChoices):
        READ = "read", "Lesen"
        WRITE = "write", "Schreiben"
        CHECKOUT = "checkout", "Checkout"
        ADMIN = "admin", "Admin"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="api_tokens",
    )
    name = models.CharField(max_length=120)
    token_prefix = models.CharField(max_length=24, unique=True)
    token_hash = models.CharField(max_length=64, unique=True)
    scopes = models.JSONField(default=list, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["user__username", "name"]

    def __str__(self):
        return f"{self.name} ({self.user})"

    @property
    def is_revoked(self):
        return self.revoked_at is not None

    def is_expired(self, at_time=None):
        if self.expires_at is None:
            return False
        return self.expires_at <= (at_time or timezone.now())

    def is_active(self, at_time=None):
        return not self.is_revoked and not self.is_expired(at_time=at_time)


class ProjectSnapshot(models.Model):
    project = models.ForeignKey(
        Project,
        on_delete=models.PROTECT,
        related_name="snapshots",
    )
    name = models.CharField(max_length=200)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_project_snapshots",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.project.code} - {self.name}"


class ProjectSnapshotEntry(models.Model):
    dependency_root_path = models.CharField(max_length=500, blank=True)
    snapshot = models.ForeignKey(
        ProjectSnapshot,
        on_delete=models.CASCADE,
        related_name="entries",
    )
    path = models.CharField(max_length=500)
    revision = models.ForeignKey(
        Revision,
        on_delete=models.PROTECT,
        related_name="snapshot_entries",
    )

    class Meta:
        ordering = ["path"]
        constraints = [
            models.UniqueConstraint(
                fields=["snapshot", "path"],
                name="unique_path_per_project_snapshot",
            ),
        ]

    def __str__(self):
        return f"{self.path} -> {self.revision}"


def project_document_upload_path(instance, filename):
    return f"projects/{instance.document.project_id}/documents/{instance.document_id}/{uuid4().hex}/{filename}"


class ProjectDocument(TimeStampedModel):
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="documents")
    path = models.CharField(max_length=500)
    is_archived = models.BooleanField(default=False)

    class Meta:
        ordering = ["path"]
        constraints = [models.UniqueConstraint(fields=["project", "path"], name="unique_document_path_per_project")]

    def __str__(self):
        return self.path


class ProjectDocumentFolder(models.Model):
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="document_folders")
    path = models.CharField(max_length=500)

    class Meta:
        ordering = ["path"]
        constraints = [models.UniqueConstraint(fields=["project", "path"], name="unique_document_folder_per_project")]


class ProjectDocumentVersion(models.Model):
    document = models.ForeignKey(ProjectDocument, on_delete=models.CASCADE, related_name="versions")
    number = models.PositiveIntegerField()
    file = models.FileField(upload_to=project_document_upload_path, max_length=500)
    filename = models.CharField(max_length=255)
    sha256 = models.CharField(max_length=64)
    size = models.PositiveBigIntegerField()
    note = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-number"]
        constraints = [models.UniqueConstraint(fields=["document", "number"], name="unique_document_version_number")]


class ProjectSnapshotDocument(models.Model):
    snapshot = models.ForeignKey(ProjectSnapshot, on_delete=models.CASCADE, related_name="documents")
    version = models.ForeignKey(ProjectDocumentVersion, on_delete=models.PROTECT, related_name="snapshot_links")
    path = models.CharField(max_length=500)

    class Meta:
        ordering = ["path"]
        constraints = [models.UniqueConstraint(fields=["snapshot", "path"], name="unique_snapshot_document_path")]


class AuditEvent(models.Model):
    class Action(models.TextChoices):
        PROJECT_TAG_UPDATED = "project_tag_updated", "Projekt-Tag geändert"
        PROJECT_CREATED = "project_created", "Projekt angelegt"
        PROJECT_UPDATED = "project_updated", "Projekt geändert"
        PROJECT_DELETED = "project_deleted", "Projekt gelöscht"
        PART_CREATED = "part_created", "Teil angelegt"
        PART_ARCHIVED = "part_archived", "Teil archiviert"
        PART_RESTORED = "part_restored", "Teil wiederhergestellt"
        PART_DELETED = "part_deleted", "Teil gelöscht"
        REVISION_UPLOADED = "revision_uploaded", "Revision hochgeladen"
        REVISION_RELEASED = "revision_released", "Revision freigegeben"
        REVISION_OBSOLETED = "revision_obsoleted", "Revision obsolet gesetzt"
        REVISION_DOWNLOADED = "revision_downloaded", "Revision heruntergeladen"
        REVISION_NOTES_UPDATED = "revision_notes_updated", "Revisionsnotiz geändert"
        PROJECT_DOCUMENT_UPLOADED = "project_document_uploaded", "Projektdatei hochgeladen"
        PROJECT_SNAPSHOT_CREATED = "project_snapshot_created", "Projektstand angelegt"
        EXPORT_JOB_CREATED = "export_job_created", "Exportjob angelegt"
        EXPORT_JOB_FAILED = "export_job_failed", "Exportjob fehlgeschlagen"
        REVISION_ARTIFACT_CREATED = "revision_artifact_created", "Revisionsartefakt angelegt"
        MANUFACTURING_FILE_UPLOADED = "manufacturing_file_uploaded", "Fertigungsdatei hochgeladen"
        MANUFACTURING_FILE_DOWNLOADED = "manufacturing_file_downloaded", "Fertigungsdatei heruntergeladen"
        MANUFACTURING_FILE_UPDATED = "manufacturing_file_updated", "Fertigungsdatei geändert"
        MANUFACTURING_FILE_STATUS_CHANGED = "manufacturing_file_status_changed", "Fertigungsdatei-Status geändert"
        MANUFACTURING_FILE_DELETED = "manufacturing_file_deleted", "Fertigungsdatei gelöscht"
        PRINT_PROJECT_REASSIGNED = "print_project_reassigned", "Druckprojekt neu zugeordnet"
        PRINT_PROJECT_DELETED = "print_project_deleted", "Druckprojekt gelöscht"
        BAMBUDDY_SOURCE_ATTACHED = "bambuddy_source_attached", "3MF an Bambuddy-Druck angehängt"
        BAMBUDDY_REVISION_LINKED = "bambuddy_revision_linked", "PLM-Revision mit Bambuddy-Druck verknüpft"
        BAMBUDDY_ARCHIVE_DELETED = "bambuddy_archive_deleted", "Bambuddy-Archiv gelöscht"
        MANUFACTURING_RUN_CREATED = "manufacturing_run_created", "Fertigungslauf angelegt"
        MANUFACTURING_RUN_ATTACHMENT_ADDED = "manufacturing_run_attachment_added", "Fertigungslauf-Anhang angelegt"
        CHECKOUT_CREATED = "checkout_created", "Checkout angelegt"
        CHECKOUT_FILE_ADDED = "checkout_file_added", "Teil zu Checkout hinzugefügt"
        CHECKOUT_FILE_REMOVED = "checkout_file_removed", "Teil aus Checkout entfernt"
        CHECKOUT_CANCELED = "checkout_canceled", "Checkout abgebrochen"
        CHECKOUT_COMPLETED = "checkout_completed", "Checkout eingecheckt"
        ANNOTATION_CREATED = "annotation_created", "Anmerkung angelegt"
        ANNOTATION_UPDATED = "annotation_updated", "Anmerkung geändert"
        ANNOTATION_DELETED = "annotation_deleted", "Anmerkung gelöscht"
        USER_CREATED = "user_created", "Benutzer angelegt"
        USER_UPDATED = "user_updated", "Benutzer geändert"
        USER_PASSWORD_SET = "user_password_set", "Benutzerpasswort gesetzt"
        API_TOKEN_CREATED = "api_token_created", "API-Token angelegt"
        API_TOKEN_UPDATED = "api_token_updated", "API-Token geändert"
        API_TOKEN_REVOKED = "api_token_revoked", "API-Token widerrufen"
        API_TOKEN_DELETED = "api_token_deleted", "API-Token gelöscht"

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_events",
    )
    action = models.CharField(max_length=40, choices=Action.choices)
    object_repr = models.CharField(max_length=255)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M} {self.action} {self.object_repr}"
