# Projektdateien im Checkout

Stand: 2026-12-16 · AP-ASSET-1 · Schnittstellenvertrag für AP-ASSET-2/3

## Ziel und Grenzen

Ein Checkout enthält neben den bisherigen Revisionsdateien **alle beim
Anlegen aktiven Projektdateien** in deren Projektpfaden, jeweils auf ihre
damals aktuelle Version festgelegt. Eine spätere Änderung, Archivierung oder
ein anderer Snapshot verändert diesen Bestand nicht. Geänderte und neue
Projektdateien können beim Check-in einzeln bestätigt und hochgeladen werden.
Keine automatische Ausführung, Installation oder Interpretation von Dateien.
Nicht-Ziele: Fontconfig/TechDraw-Schriftfamilien, automatisches Umschreiben
von FCStd, Dokumentlöschung, allgemeine Synchronisation und atomarer
Mehrdateien-Check-in.

## Nutzerfluss und Fontpfade

1. Checkout wie bisher auswählen; Server pinnt aktuelle aktive Dokumente
   **unabhängig** vom expliziten oder automatisch inferierten Snapshot.
   Das Addon prüft das gesamte Manifest vor dem Schreiben, lädt Revisions-
   und Dokumentdateien nach `checkout-<id>/files/<path>`, prüft Größen und
   SHA-256 und speichert Baselines. Fehler zeigen, Checkout bleibt auf dem
   Server aktiv und ist wiederaufnehmbar; keine vorhandene lokale Änderung
   beim Wiederaufnehmen überschreiben.
2. Der Nutzer bearbeitet Dateien im Checkout. Beim Check-in speichert FreeCAD
   zunächst offene CAD-Dokumente; das Addon ermittelt CAD-Änderungen wie bisher
   und Dokumentkandidaten gemäß unten. Ein gemeinsamer Dialog zeigt die
   Revisionsänderungen und eine getrennte Auswahlliste der Projektdateien.
   Dokumentkästchen sind zunächst **nicht** angehakt. Erst ausdrückliche
   Bestätigung startet Uploads; Abbrechen sendet nichts.
3. Ausgewählte Dokumente werden einzeln und vor dem CAD-Check-in hochgeladen.
   Anschließend folgt der bestehende Revisions-Check-in. Dokumentuploads sind
   sofort projektweit sichtbar; sie sind keine Transaktion mit dem Check-in.
4. Draft ShapeString: Im FreeCAD-Eigenschaftseditor `FontFile` bewusst auf
   einen relativen Pfad mit führendem `.` setzen, z. B. `./fonts/Logo.ttf`
   für `files/Modell.FCStd` und `files/fonts/Logo.ttf`; liegt die FCStd in
   `files/baugruppe/`, z. B. `../fonts/Logo.ttf`. Den Pfad relativ zum
   **jeweiligen FCStd-Verzeichnis** wählen und Datei speichern. Der
   FreeCAD-Dateidialog schreibt absolute Pfade; der Nutzer muss die
   Eigenschaft selbst ändern. Dokumentation und manueller FreeCAD-Smoke-Test
   erklären dies. Keine neue Addon-Aktion: automatische Konvertierung kann
   fremde Dateien, Mehrdeutigkeiten und Symlinks betreffen. Kein ZIP-Rewrite.
   Die Eigenschaftsänderung ist eine echte CAD-Änderung und erscheint im
   technischen Check-in-Diff. Existenz und Lizenz der Schrift prüft der
   Nutzer; eine Fontinstallation ist nicht Teil des Features.

## Datenmodell und Migration

Neue Tabelle `CheckoutDocument`: `checkout` FK CASCADE, `version` FK PROTECT
auf `ProjectDocumentVersion`, `path` CharField(500); eindeutiges
`(checkout, path)`, Sortierung nach `path`. Service validiert Projektgleichheit
über `version.document.project_id`, eindeutige Version pro Checkout und alle
Kollisionsregeln; zusätzliche Unique-Constraint `(checkout, version)`.
Version und gepinnter Pfad werden danach nicht geändert. PROTECT verhindert
hartes Löschen referenzierter Versionen bzw. Dokumente; Archivierung bleibt
erlaubt. Fehlende Storage-Datei ist ein Fehler, kein stilles Überspringen.

Zusätzlich `Checkout.documents_pinned` Boolean, Migration-Default `False`
für bestehende Datensätze. Bei neuem Checkout atomar inklusive Pin-Erfassung,
Kollisionsprüfung, Flag `True` und Audit anlegen; bei Fehler kein Checkout.
Leere aktive Dokumentmenge ist damit von Altbestand unterscheidbar. Keine
historische Rückbefüllung: damaliger Zustand ist nicht zuverlässig bekannt.
Erfasse in **einer DB-Abfrage** aktive Dokumente mit jeweils höchster
Versionsnummer per korrelierter Subquery, Materialisierung in der
Checkout-Transaktion; das ist der einheitliche Lesezeitpunkt auch bei
parallelen Uploads. Aktives Dokument ohne Version: Checkout mit erklärendem
Fehler ablehnen, nicht auslassen. DB-Isolationsverhalten auf SQLite und
PostgreSQL testen; bei konkurrierendem Schreiben ist die vor oder nach dem
Commit sichtbare Version gültig, nie ein gemischtes Nachladen.

`upload_document` bleibt maßgeblich: gleicher Hash wie neueste Version ergibt
200/`created:false`, ältere identische Inhalte dürfen Storage teilen, erzeugen
aber eine neue Nummer; Upload eines archivierten Dokuments reaktiviert es.
Ein gepinnter Download bleibt auch nach Archivierung verfügbar.
Der beim CAD-Check-in erzeugte Snapshot behält **bestehendes** Verhalten:
bei Quell-Snapshot werden dessen Dokument-Pins kopiert, nicht die Checkout-
Pins oder gerade hochgeladene Dokumente; ohne Quell-Snapshot werden keine
Dokument-Pins ergänzt. Diese wichtige Einschränkung explizit in UI/Doku
nennen. Eine Änderung der Snapshot-Semantik ist nicht Teil dieses Pakets.

## API-Vertrag

Nur Checkout-Manifeste erweitern, Revisionsmanifest unverändert. Bestehende
Felder von `files`, Response-Wrapper und URLs bleiben kompatibel.
`POST /api/revisions/<revision_id>/checkout/` antwortet 201 mit
`{"checkout": {...}, "manifest": {...}}`; `GET
/api/checkouts/<checkout_id>/manifest/` antwortet 200 mit demselben Wrapper.
Auch die bestehenden Add-/Remove-File-Responses enthalten das erweiterte
Manifest. Im Manifest:

```json
{
  "checkout_id": 42,
  "files": [{"path": "Modell.FCStd", "revision_id": 9, "sha256": "...", "download_url": "https://plm.example/api/revisions/9/file/"}],
  "documents_pinned": true,
  "documents": [{
    "path": "fonts/Logo.ttf",
    "document_id": 17,
    "version_id": 33,
    "version_number": 2,
    "filename": "Logo.ttf",
    "sha256": "64 lowercase hex characters",
    "size_bytes": 12345,
    "download_url": "https://plm.example/api/document-versions/33/file/"
  }]
}
```

Beispiel zeigt nur relevante bestehende Felder; echte `files` bleiben vollständig.
`documents` ist immer vorhanden und nach `path` sortiert, bei leerer Menge
`[]`. `documents_pinned:false` kennzeichnet ausschließlich Alt-Checkouts;
deren Liste ist leer und darf nicht als vollständiger damaliger Bestand
interpretiert werden. Download-URL ist absolut über `reverse` und
`request.build_absolute_uri`, analog den Revisionen; `GET` liefert Bytes als
Attachment mit `nosniff`, authentifiziert. Addon verwendet seine vorhandene
versionsbasierte Downloadmethode und sendet Tokens nur an den konfigurierten
Server; fremde Origins/unsichere Redirects ablehnen.

Dokument-Upload bleibt `POST /api/projects/<project_id>/documents/`,
`multipart/form-data`: `file` (Bytes), `path` (vollständiger relativer
Projektpfad), optional `note` (max. 255 Zeichen). Response:
`{"document": {...}, "version": {"id": 33, "number": 2, "filename":
"Logo.ttf", "sha256": "...", "size": 12345, "note": "", "created_at":
"..."}, "created": true}`; `document` enthält `id`, `project_id`, `path`,
`is_archived`, `current_version`. 201 bei neuer Version, 200 bei Dedupe.
Kein neuer gebündelter Endpunkt und keine Dokumente im bestehenden
`files_metadata`-CAD-Check-in. Dokumentuploads sind nicht durch
Checkout-Besitz beschränkt; bestehende Projekt-Upload-Berechtigung gilt.

401 bei fehlendem/ungültigem Token, 403 bei fehlendem Scope oder Rollenrecht,
404 bei unbekannter Ressource, 400 bei fehlender Datei, ungültigem Pfad,
Note oder Größenlimit, 409 bei Checkout-/Pfadkonflikt bzw. ungültigem
Checkoutzustand; Fehler-JSON `{"error": "..."}` nach bestehender API.
Transport-/Storagefehler können 5xx oder Verbindungsabbruch ergeben und
dürfen nicht als Erfolg gelten. `CHECKOUT` plus bestehendes
`user_can_mutate_models` für Checkout-Erzeugung, `READ` für Manifest und
beide Downloads, `CHECKOUT` plus Besitzer/Admin für CAD-Check-in;
Dokument-POST braucht `WRITE` und `can_upload_revision`. `ADMIN`-Scope
ersetzt Scopes gemäß bestehender Auth, nicht die Benutzerrechte. Für den
gesamten Workflow benötigt das Token folglich READ, CHECKOUT und WRITE.
Kein implizites READ/WRITE durch CHECKOUT. Für Addon-Nutzer ohne WRITE muss
CAD-Check-in ohne Dokumentauswahl weiter funktionieren.

## Pfade und Kollisionen

Projektdateipfade liegen **direkt** im gemeinsamen `files/`-Namensraum,
nicht unter `Dokumente/` wie beim Snapshot-ZIP. Pfadnormalisierung wie
`safe_snapshot_path`/`clean_document_path`, zusätzlich Datei statt Ordner:
relativer POSIX-Pfad, nicht leer/`.`; keine absoluten Pfade, Laufwerke, NUL,
`..`, abschließenden Schrägstriche oder leeren Dateinamen. Maximal 500
Zeichen pro Dokumentpfad, 255 pro Dateinamen; jedes Segment maximal 255
Zeichen. Ordner werden implizit erzeugt, leere `ProjectDocumentFolder`
werden nicht übertragen. Bestehende ungültige Daten führen zu Ablehnung
statt stiller Änderung.

Vor Erstellung alle Revisionspfade einschließlich Snapshot-Referenzen und
alle Dokumentpfade als Dateien gemeinsam prüfen; keine gleichen Pfade und
kein Datei-/Verzeichnis-Präfix (`a` gegen `a/b`). Für portable Workspaces
zusätzlich je Segment Unicode NFC und `casefold()` für Kollisionsvergleich,
Originalschreibweise bleibt erhalten. Das gilt auch innerhalb jeder Gruppe.
Kollision = 409 mit betroffenen Pfaden, kein Filter, keine Teilanlage.
Auch `add_checkout_file` prüft gegen gepinnte Dokumente und Präfixe, bevor
ein Zusatz angelegt wird; Entfernen einer Revision löscht keine Dokumente.
Der Client wiederholt die Prüfung vor jedem Download/Manifest-Merge;
zusätzlich OS-spezifisch nicht darstellbare Pfade führen zu sicherem Fehler.
Symlinks in Zielpfad und Quellscan ablehnen, `safe_join` und unmittelbar vor
Zugriff erneute Prüfung verwenden; keine Überschreibung vorhandener
unbekannter Dateien. `.fcstd`, `.step`, `.stp`, `.stl` bleiben als bereits
angelegte Projektdateien erlaubt und werden gepinnt; Dateiendung allein
verwandelt sie nicht in Revisionen. Neue lokale CAD-Dateien dieser Endungen
werden nicht als neue Projektdatei angeboten, sondern über den bestehenden
Teile-Hinzufügen-Workflow behandelt. Gepinnte Dokumente dieser Endungen
werden dagegen als Dokumente auf Änderungen geprüft.

## Check-in, Fehler und Grenzen

Kandidaten: gepinnte Dateien mit anderem SHA-256 als Baseline sowie reguläre
neue Dateien rekursiv unter `files/`, die weder Revisions- noch Dokumentpfad
sind. Dateien an Revisionspfaden niemals als Dokument hochladen. Neue
Unterordner sind erlaubt. Fehlende gepinnte Dokumente werden als „lokal
entfernt – keine Serverlöschung“ angezeigt; weder Archivierung noch Upload.
Versteckte Dateien **und Verzeichnisse** (Segment beginnt mit `.`), `*~`,
`*.lck`, `*.lock`, `*.tmp`, `*.swp`, `*.swo`, `*.FCStd1` und `*.FCStd2`
werden bei der Suche nach **neuen** Dateien case-insensitiv ausgeschlossen.
Bereits gepinnte Dateien sind davon nicht betroffen: „alle aktiven“ gilt
auch für solche Namen. Symlinks und spezielle Dateien nie hochladen; Fehler
für gepinnte solche Pfade, unbekannte ignorieren und melden.

Prüfgrenzen: Server pro Dokument vorhandenes konfigurierbares
`PLM_MAX_PROJECT_DOCUMENT_BYTES`, Standard 200 MiB; Client verhindert
Uploads über dem ihm bekannten Standard nicht als Ersatz für Serverprüfung.
Für ein Checkout-Manifest höchstens 10.000 Dokumente und insgesamt 2 GiB
gepinntes `size_bytes`; Grenzüberschreitung verweigert Checkout mit 409 und
Hinweis statt Dateien auszulassen. Client prüft dieselben Grenzen vor
Download; Zahl neuer Kandidaten ist auf 10.000 begrenzt, darüber kein Upload
bis zur Bereinigung. Keine ZIP-Extraktion für Dokumente; bestehende ZIP-
Budgets für FCStd/Import nicht lockern. Freien Speicher/IO-Fehler behandeln.

Nach Bestätigung lokale reguläre Dateien in private temporäre Kopien
überführen, Hash/Größe erneut ermitteln und gegen angezeigte Werte prüfen;
bei Änderung seit Dialog neu prüfen/bestätigen. In Pfadreihenfolge hochladen,
erst bei Erfolg aller ausgewählten Dateien CAD-Check-in starten. Nach jedem
Erfolg lokale Upload-Journal-Information (Pfad, Hash, Version) atomar
persistieren, **Baseline des gepinnten Manifests nicht überschreiben**.
Bei Fehler sofort stoppen, CAD nicht senden, Checkout aktiv lassen, Liste
erfolgreicher und ausstehender Dateien zeigen. Bei Netzwerkabbruch mit
unbekanntem Ergebnis auf Wiederholung hinweisen; Dedupe macht Wiederholung
identischer Inhalte normalerweise sicher. Auswahl bei erneutem Versuch
erneut bestätigen; kein stiller Retry. Wenn CAD-Check-in fehlschlägt oder
abgebrochen wird, bleiben bereits übertragene Dokumentversionen bestehen;
kein Rollback behaupten. Ein concurrenter Upload kann zwischenzeitlich eine
andere Version erzeugen: kein Compare-and-swap vorhanden, bestätigter Upload
kann diese als neueste Version ablösen, ohne alte Versionen zu löschen.
Dialog warnt ausdrücklich; bei erneutem Versuch aktuellen Serverstand
anzeigen und erneute Bestätigung verlangen. Dedupe garantiert keine
Idempotenz bei dazwischenliegendem fremdem Upload.

Nur Dokumentänderungen: nach bestätigten Uploads bestehenden CAD-Endpunkt
nicht künstlich als abgeschlossen darstellen; dessen No-change-Verhalten
bleibt erhalten und Checkout aktiv. UI meldet „Projektdateien übertragen;
Checkout bleibt aktiv“ und bietet bestehendes explizites Abbrechen an.
Ohne ausgewählte Dokumente und ohne CAD-/Strukturänderung bleibt bisheriger
No-change-Fluss erhalten. Nicht ausgewählte Dateien bleiben lokal.

## Addon-Metadaten und Kompatibilität

`CHECKOUT_METADATA_VERSION` bleibt 6; optionale Sektion
`documents: [{"path": "...", "document_id": 17, "version_id": 33,
"sha256": "...", "size_bytes": 12345}]` sowie
`documents_pinned: true` enthalten unveränderliche Server-Baselines, nicht
Hash bereits bearbeiteter lokaler Dateien. `uploads` als optionales Journal.
`build_checkout_metadata`, `merge_checkout_metadata` und alle Schreibpfade
erhalten diese Sektionen; Merge darf sie nicht durch `files`-only-Ausgabe
verlieren. Dateien und Manifest zuerst sicher und vollständig laden, dann
Metadaten atomar schreiben. Erneutes Öffnen lädt fehlende Dateien nur nach
Prüfung; vorhandene lokale Dateien niemals ersetzen oder als neue Baseline
ausgeben. Hashvergleich beim Download, einschließlich Größe.

Alter Server ohne `documents_pinned`/`documents`: Legacy-Modus, Warnung
„Server unterstützt Projektdateien im Checkout nicht“; bestehender
CAD-Ablauf bleibt nutzbar, kein Dokumentenscan oder Upload. Neuer Server mit
`documents_pinned:false`: analog „Dieser ältere Checkout hat keine
Projektdatei-Baseline“; kein nachträgliches Pinning, kein Scan/Upload.
Falls neues Manifest gepinnt, aber lokale Sektion fehlt, Baseline nur aus
verifiziertem Manifest übernehmen, niemals aus lokalen Dateiinhalten;
vorhandene Dateien unverändert lassen und anhand Manifesthash vergleichen.
Fehlendes oder veraltetes CAD-`checkout.json` bleibt gemäß bestehender
Validierung Fehler; nicht durch Dokument-Fallback neu aufbauen.
Ein alter Addon-Client ignoriert neue Manifestfelder und erhält keine
Dokumente: Mindestversion und Aktualisierung in beiden READMEs dokumentieren.

## UX und Sicherheit

- „Projektdateien auswählen“: „Nur angehakte Dateien werden hochgeladen.
  Sie werden sofort projektweit sichtbar; ein späterer Check-in-Fehler
  macht sie nicht rückgängig. Zwischenzeitliche Serverversionen können
  durch eine neue Version abgelöst werden.“
- Pro Zeile Pfad, `Neu`/`Geändert`, Größe, Checkbox; CAD-Liste getrennt.
- „Projektdateien: 2 übertragen, 1 ausstehend. Check-in nicht gesendet.“
  „Lokale Löschung wird nicht auf den Server übertragen: …“
- „Projektdatei kollidiert mit Checkout-Pfad: … Checkout nicht angelegt.“
  „SHA-256 oder Dateigröße stimmt nicht: …“
- Snapshot-Warnung: „Der erzeugte Projektstand übernimmt gegebenenfalls
  Dokumentversionen des Ausgangsstands, nicht die gerade hochgeladenen.“

Keine Inhalte ausführen, Schriften nicht installieren, keine ZIP-Expansion.
Traversal, Symlink-Flucht, Präfix-/Case-Kollision und fremde Download-Origin
abwehren; bei Unsicherheit fail closed. Atomare temporäre Downloads im
Zielverzeichnis nach Prüfung umbenennen, keine unbekannte Datei ersetzen.
Keine Tokens, Dateiinhalte oder absolute private Pfade ins Audit/Logs.
Zusätzlich zu bestehendem `CHECKOUT_CREATED` je erfolgreichem Dokument-POST
Audit-Event mit Akteur, Projekt-, Dokument-, Versions-ID, Projektpfad und
`created`; auch Dedupe kennzeichnen. Dieses Audit gilt für alle Aufrufer des
Dokument-Endpunkts, nicht nur das Addon; transaktional zum Upload-Metadatum,
ohne Zugriffskontrollen zu lockern. Keine neue Autorisierung durch URL.

## Tests und Abnahme

Server: alle aktiven Versionen inklusive leerem Bestand; archivierte
ausschließen, aktive ohne Version ablehnen; neue Version/Archivierung nach
Checkout ändern Manifest und Download nicht; expliziter und inferierter
Snapshot mit älteren Dokumentpins; Legacy-Flag/Migration; simultane Uploads
und einheitlicher Lesezeitpunkt; PROTECT; Sortierung; Pfad-/Case-/Unicode-/
Präfixkollision gegen Snapshot-Referenzen und spätere Zusätze, Rollback;
Dokument-CAD-Endung; Budgetgrenzen; READ/CHECKOUT/WRITE, Benutzerrecht,
Besitzer/Admin, 401/403/404/409; Upload-Dedupe/Reaktivierung und Audit;
Snapshot-Verhalten unverändert. Addon: vollständiger Download, Hash/Größe,
Traversal/Symlink/Origin/Kollision und Wiederaufnahme ohne Überschreiben;
v6-Merge, Legacy-Fallback, unveränderte Baseline und atomare Metadaten;
geändert/neu/fehlend/ignoriert, Unterordner, CAD-Endungen, Budget;
Checkbox-Vorgabe, Abbruch ohne Upload, Reihenfolge, Teilfehler und unbekanntes
Ergebnis, Wiederholung, nur Dokumentänderung, Serverkonflikt und fehlendes
WRITE. Fontpfad manuell in FreeCAD prüfen (auch verschachtelte FCStd);
automatisierte Tests behaupten keine Live-FreeCAD-Evidenz.
Vertragstest mit echtem Server und Addon-Client für Manifest, Version-URL,
Scopes und 200/201; Fixtures entsprechen obigem Vertrag.

## Arbeitspakete und Schreibrechte

Nach Freigabe dieses Vertrags parallel, je ein Writer pro Repo:

| ID | Zuständigkeit und exakte Schreibbereiche | Abhängigkeit / Abnahme / Checks |
|---|---|---|
| AP-ASSET-2 | Server-Developer: `freecad-plm/plm/models.py`, neue `freecad-plm/plm/migrations/0043_checkout_documents.py` (Nummer bei Konflikt anpassen), `freecad-plm/plm/services/checkouts.py`, `freecad-plm/plm/services/manifests.py`, `freecad-plm/plm/services/documents.py`, `freecad-plm/plm/api/common.py`, `freecad-plm/plm/api/documents.py`, falls Audit-Transaktion nötig; Tests `freecad-plm/plm/test_project_documents.py`, neue `freecad-plm/plm/test_checkout_documents.py`, bei Bedarf `freecad-plm/scripts/run_contract_tests.py`; Doku `freecad-plm/README.md`, `freecad-plm/CHANGELOG.md`. | AP-ASSET-1; obiger Serververtrag und Tests erfüllt; `.venv/bin/python manage.py test` und `python3 scripts/run_contract_tests.py` im Serverrepo, Migration prüfen. |
| AP-ASSET-3 | Addon-Developer: `freecad-plm-addon/freecad_plm_addon/workspace.py`, `freecad-plm-addon/freecad_plm_addon/panel_checkout.py`, `freecad-plm-addon/freecad_plm_addon/api_client.py`, falls nötig `freecad-plm-addon/freecad_plm_addon/panel_helpers.py`, `freecad-plm-addon/freecad_plm_addon/panel_state.py`; `freecad-plm-addon/tests/test_workspace.py`, `freecad-plm-addon/tests/test_checkin_flow.py`, `freecad-plm-addon/tests/test_api_client.py`, `freecad-plm-addon/tests/test_panel.py`; `freecad-plm-addon/README.md`, `freecad-plm-addon/CHANGELOG.md`. | AP-ASSET-1; gegen Vertragsfixtures parallel, UX/Kompatibilität oben; `python3 -m unittest discover -s tests` im Addonrepo. |
| AP-ASSET-4 | Tester/Reviewer: unabhängige Prüfung und Tests in gesondert vom Orchestrator zugewiesenen Testdateien; keine Produktdateien. | AP-ASSET-2/3; Vertrag, Rechte, Teilfehler, Live-Smoke und offene Findings dokumentieren. |
| AP-ASSET-5 | Orchestrator: Integration und Status in `TASKS.md`; keine parallelen Änderungen an Entwicklerdateien. | AP-ASSET-4; beide Checks, Vertragstest und dokumentierter FreeCAD-Smoke; keine offenen BLOCKER/MAJOR. |

Wenn Tests, bestehende Einstiegspunkte oder Migrationen weitere Dateien
erfordern, Schreibbereich vor Änderung mit dem Orchestrator abstimmen.
