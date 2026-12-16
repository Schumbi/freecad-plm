# FreeCAD-PLM

Ein neues Django-basiertes PLM/PDM fuer FreeCAD-Dateien.

## Lokal starten

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python manage.py migrate
.venv/bin/python manage.py setup_plm_roles
.venv/bin/python manage.py createsuperuser
.venv/bin/python manage.py runserver
```

Die PLM-Oberflaeche startet unter <http://127.0.0.1:8000/> und nutzt
<http://127.0.0.1:8000/login/> fuer die normale Anmeldung. Die technische
Django-Admin-Oberflaeche liegt weiterhin unter <http://127.0.0.1:8000/admin/>.

## Tests unter Windows und Linux

Der gemeinsame Teststarter erzeugt beziehungsweise aktualisiert `.venv`,
installiert die Abhängigkeiten aus `requirements.txt` und führt Django-Systemchecks
sowie die vollständige Test-Suite aus:

Windows 11:

```powershell
python scripts/run_tests.py
```

Linux Mint:

```bash
python3 scripts/run_tests.py
```

Abhängigkeiten werden erneut installiert, wenn sich `requirements.txt`
geändert hat.

Die zusätzlichen HTTP-Vertragstests benötigen auch das Addon-Repository
(standardmäßig neben dem Server-Repository). Sie starten einen temporären
Django-Testserver, verwenden die Testdatenbank und sprechen ihn mit dem echten
Addon-Client an. FreeCAD, Slicer und ein laufender Produktivserver sind nicht nötig:

```powershell
python scripts/run_contract_tests.py
```

Unter Linux Mint: `python3 scripts/run_contract_tests.py`. Für eine andere
Verzeichnisstruktur: `--addon /pfad/zu/freecad-plm-addon`.
Ein fehlendes Addon führt zu einem Fehler, nicht zu übersprungenen Vertragstests.

`plm/test_review_regressions.py` enthält dauerhafte Regressionstests für die
behobenen Review-Befunde. Der Parallel-Schreibtest benötigt
PostgreSQL und wird unter SQLite ausdrücklich übersprungen. Die HTTP-Vertragstests
sind ein separater Pflichtlauf bei Änderungen an der Server/Addon-Schnittstelle.

## Serverbetrieb Mit Docker Compose

Der empfohlene Serverpfad nutzt Docker Compose mit PostgreSQL, lokalen Datenverzeichnissen und einem separaten Worker. Web und Worker werden aus getrennten Docker-Targets gebaut. Beide enthalten die PLM-Anwendung; nur das Worker-Image enthält FreeCAD/FreeCADCmd.

Der Forgejo-Workflow in `.forgejo/workflows/build-image.yml` baut bei jedem Push nach `main` oder `master` automatisch **zwei** Images aus dem lokalen `Dockerfile`, fuehrt die Django-Tests aus und veroeffentlicht nur bei bestandenen Tests. Das Web-Image nutzt das Build-Target `web` ohne FreeCAD und bleibt dadurch klein; nur das Target `worker` enthaelt das auf FreeCAD 1.1.1 gepinnte und per SHA-256 gepruefte offizielle AppImage:

```text
git.home.schumbi.de/ralf/freecad-plm-web:latest
git.home.schumbi.de/ralf/freecad-plm-web:<commit-sha>
git.home.schumbi.de/ralf/freecad-plm-worker:latest
git.home.schumbi.de/ralf/freecad-plm-worker:<commit-sha>
```

### Server Mit Fertigem Image Starten

```bash
git clone ssh://home.schumbi.de/ralf/freecad-plm.git /opt/freecad-plm
cd /opt/freecad-plm
cp .env.example .env
$EDITOR .env
```

In `.env` mindestens setzen:

```env
DJANGO_SECRET_KEY=replace-with-a-long-random-secret
DJANGO_ALLOWED_HOSTS=plm.example.local,localhost,127.0.0.1
DJANGO_CSRF_TRUSTED_ORIGINS=https://plm.example.local
PLM_PUBLIC_URL=https://plm.example.local
DJANGO_SECURE_SSL_REDIRECT=0
DJANGO_SECURE_HSTS_SECONDS=0
DJANGO_SESSION_COOKIE_SECURE=1
DJANGO_CSRF_COOKIE_SECURE=1
PLM_LOG_LEVEL=INFO
DJANGO_LOG_LEVEL=INFO
DJANGO_DB_LOG_LEVEL=WARNING
GUNICORN_LOG_LEVEL=info
GUNICORN_ACCESS_LOG=1
POSTGRES_PASSWORD=replace-with-a-strong-database-password
PLM_WEB_IMAGE=git.home.schumbi.de/ralf/freecad-plm-web:latest
PLM_WORKER_IMAGE=git.home.schumbi.de/ralf/freecad-plm-worker:latest
PLM_USER=plm
PLM_UID=1000
PLM_GID=1000
FREECADCMD_COMMAND=freecadcmd
PLM_MAX_FCSTD_UPLOAD_BYTES=200000000
PLM_MAX_CAD_UPLOAD_BYTES=200000000
PLM_MAX_PROJECT_ZIP_BYTES=500000000
PLM_MAX_ZIP_MEMBERS=2000
PLM_MAX_ZIP_UNCOMPRESSED_BYTES=2147483648
PLM_MAX_ZIP_MEMBER_BYTES=200000000
BAMBUDDY_URL=http://bambuddy.example.local:8000
BAMBUDDY_API_KEY=bb_...
BAMBUDDY_TIMEOUT_SECONDS=10
BAMBUDDY_SOURCE_SYNC_ENABLED=0
BAMBUDDY_SOURCE_SYNC_PRINTER_IDS=
```

Das Runtime-Image enthaelt den User `plm` mit UID/GID `1000:1000`. `PLM_USER` sollte deshalb auf `plm` bleiben. `PLM_UID` und `PLM_GID` dokumentieren, wem die lokalen Verzeichnisse auf dem Host gehoeren sollen; die Werte zeigt `id` oder `id <user>`.

Die `PLM_MAX_*`-Werte begrenzen FCStd-, STEP-/STL-, Projekt-ZIP- und 3MF-Uploads gegen sehr große Dateien und ZIP-Bomben. Die Defaults sind für ein LAN-Team konservativ und können bei Bedarf höher gesetzt werden.

Für lesende Bambuddy-Abfragen genügt ein eigener API-Key mit `Read Status`.
Der automatische Source-3MF- und Revisionslink-Sync benötigt zusätzlich
`Manage Archives` sowie
eine explizite Drucker-ID, beispielsweise
`BAMBUDDY_SOURCE_SYNC_PRINTER_IDS=1`. Der Key bleibt in der Laufzeitumgebung
und wird weder in der Datenbank noch im Browser ausgegeben.
`PLM_PUBLIC_URL` ist die von Bambuddy aus erreichbare Browser-Basisadresse des
PLM. Der Worker setzt daraus bei laufenden und abgeschlossenen Drucken einen
Link direkt auf die eindeutig erkannte Revision; bereits vorhandene externe
Links werden nicht überschrieben.
`BAMBUDDY_TIMEOUT_SECONDS` darf zwischen 1 und 60 Sekunden liegen. Unter
`Verwaltung -> Integrationen` zeigt der Verbindungstest auch, ob der Key den
Source-Upload ausführen darf.

Der Compose-Worker laeuft zusaetzlich mit `cap_drop: ALL`, `no-new-privileges`, read-only Root-FS, `tmpfs` fuer `/tmp` und `/var/tmp` sowie einfachen CPU-/RAM-/PID-Grenzen.

Lokale Verzeichnisse fuer Modelle/Uploads und statische Dateien anlegen:

```bash
mkdir -p storage staticfiles
sudo chown -R 1000:1000 storage staticfiles
```

Start:

```bash
docker compose -f docker-compose.image.yml pull
docker compose -f docker-compose.image.yml up -d
```

`storage/` liegt neben der Compose-Datei und enthaelt hochgeladene Modelle, Revisionen und erzeugte Artefakte. `staticfiles/` enthaelt nur neu generierbare Django-Static-Dateien.

Die verbindliche Reihenfolge fuer Update, Zustandspruefung, konsistentes Backup
und Restore-Test steht in
[`planning/PRODUCTION_CHECKLIST.md`](planning/PRODUCTION_CHECKLIST.md).

Nach dem ersten Start:

```bash
docker compose -f docker-compose.image.yml exec web python manage.py setup_plm_roles
docker compose -f docker-compose.image.yml exec web python manage.py createsuperuser
```

### Betrieb Hinter Nginx

Wenn Django hinter einem Reverse Proxy per HTTPS erreichbar ist, muessen die
oeffentlichen Hosts und Origins in `.env` stehen:

```env
DJANGO_ALLOWED_HOSTS=jellyfin.schumbi.de,localhost,127.0.0.1
DJANGO_CSRF_TRUSTED_ORIGINS=https://jellyfin.schumbi.de
PLM_HTTP_PORT=8000
```

Eine einfache nginx-Site fuer den lokalen Compose-Port:

```nginx
server {
    listen 443 ssl http2;
    server_name jellyfin.schumbi.de;

    ssl_certificate /etc/letsencrypt/live/jellyfin.schumbi.de/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/jellyfin.schumbi.de/privkey.pem;

    client_max_body_size 512m;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Port $server_port;
    }
}
```

Nach Aenderungen an `.env` den Web-Container neu erstellen:

```bash
docker compose -f docker-compose.image.yml up -d --force-recreate web worker
```

### Debugging Und Logs

Web- und Worker-Logs landen auf stdout/stderr und sind direkt ueber Docker
Compose abrufbar:

```bash
cd /opt/freecad-plm
docker compose -f docker-compose.image.yml logs -f --tail=200 web
docker compose -f docker-compose.image.yml logs -f --tail=200 worker
docker compose -f docker-compose.image.yml logs -f --tail=300 web worker
```

Fuer die lokale Testing-Instanz entsprechend:

```bash
cd ~/freecad-plm-testing
docker compose -f docker-compose.image.yml logs -f --tail=300 web worker
```

Die Ausfuehrlichkeit laesst sich in `.env` steuern:

```env
PLM_LOG_LEVEL=DEBUG
DJANGO_LOG_LEVEL=DEBUG
DJANGO_DB_LOG_LEVEL=WARNING
GUNICORN_LOG_LEVEL=debug
GUNICORN_ACCESS_LOG=1
```

- `PLM_LOG_LEVEL`: App-Logger fuer `plm.*` und Root-Logger.
- `DJANGO_LOG_LEVEL`: Django-Logger inklusive Request-/Exception-Logging.
- `DJANGO_DB_LOG_LEVEL`: SQL-Logging ueber `django.db.backends`; `DEBUG` ist
  sehr laut und nur fuer gezielte Datenbankdiagnose gedacht.
- `GUNICORN_LOG_LEVEL`: Gunicorn-Loglevel.
- `GUNICORN_ACCESS_LOG`: `1` schreibt HTTP-Access-Logs nach stdout, `0`
  deaktiviert sie.

Nach Aenderungen an diesen Werten:

```bash
docker compose -f docker-compose.image.yml up -d --force-recreate web worker
```

`DJANGO_DEBUG=1` kann in einer lokalen Testumgebung zusaetzlich helfen, sollte
aber nicht fuer oeffentlich erreichbare Instanzen gesetzt werden.

### Image Manuell Bauen

Normalerweise baut der Forgejo-Workflow in diesem Repo die Images. Manuell geht es so (Web ohne FreeCAD, Worker mit FreeCAD):

```bash
git clone ssh://home.schumbi.de/ralf/freecad-plm.git /opt/freecad-plm-build
cd /opt/freecad-plm-build
docker build --target web -t git.home.schumbi.de/ralf/freecad-plm-web:latest .
docker build --target worker -t git.home.schumbi.de/ralf/freecad-plm-worker:latest .
docker push git.home.schumbi.de/ralf/freecad-plm-web:latest
docker push git.home.schumbi.de/ralf/freecad-plm-worker:latest
```

### Image-Build Ausloesen

Im Normalfall reicht ein Push ins App-Repo:

```bash
cd /home/ralf/devel/freecad-plm/freecad-plm
git push
```

Der Forgejo-Workflow `Test and Build FreeCAD PLM Images` startet bei Push nach `main` oder
`master` automatisch. Er baut Web- und Worker-Image, fuehrt die Tests aus und pusht nur
bei gruenen Tests. Den Lauf findest du in Forgejo unter:

```text
ralf/freecad-plm -> Actions -> Test and Build FreeCAD PLM Images
```

Wenn ein Build ohne neuen Commit erneut laufen soll, kann der Workflow dort auch
manuell ueber `Run workflow` gestartet werden. Nach einem erfolgreichen Lauf sind
die Registry-Images aktualisiert:

```text
git.home.schumbi.de/ralf/freecad-plm-web:latest
git.home.schumbi.de/ralf/freecad-plm-web:<commit-sha>
git.home.schumbi.de/ralf/freecad-plm-worker:latest
git.home.schumbi.de/ralf/freecad-plm-worker:<commit-sha>
```

### Updates

Wenn das Image neu gebaut wurde:

```bash
cd /opt/freecad-plm
git pull
docker compose -f docker-compose.image.yml pull
docker compose -f docker-compose.image.yml up -d
```

### Lokaler Compose-Build

Alternativ kann das App-Repo lokal ein Image bauen. Das ist fuer Entwicklung praktisch, auf dem Server aber langsamer als das fertige Registry-Image:

```bash
docker compose up -d --build
```

## Rollen

Die V1-Rollen werden als Django-Gruppen angelegt:

```bash
.venv/bin/python manage.py setup_plm_roles
```

- `reader`: ansehen und herunterladen
- `editor`: ansehen, herunterladen und Revisionen hochladen
- `admin`: volle PLM-Verwaltung

PLM-Admins koennen Benutzer und Addon-Tokens in der normalen Weboberflaeche
unter `Verwaltung` pflegen. Die normale Anmeldung fuehrt direkt in das PLM-WebUI.
Der Django-Admin unter `/admin/` bleibt als technische Fallback-Verwaltung
erhalten und ist von der Login-Seite aus verlinkt.

Die Web-Verwaltung kann:

- Benutzer anlegen, aktivieren/deaktivieren und Rollen setzen.
- Passwoerter fuer Benutzer neu setzen.
- API-Tokens fuer Benutzer anlegen, bearbeiten und widerrufen.

Token-Rechte werden ueber Presets vergeben:

- `Nur Lesen`: `read`
- `Addon Standard`: `read`, `write`, `checkout`
- `Admin/Vollzugriff`: `read`, `write`, `checkout`, `admin`

`Admin/Vollzugriff` kann nur fuer Benutzer mit PLM-Admin-Rolle oder Superuser
vergeben werden. Der Klartext eines API-Tokens wird nur direkt nach dem
Anlegen angezeigt; danach bleibt nur der Prefix sichtbar.

## Kurzworkflow

1. Projekt als `admin`/Superuser in der PLM-Oberflaeche anlegen oder vorhandenes Projekt oeffnen.
2. Teil oder Baugruppe im Projekt mit initialer `.FCStd`-, `.step`-, `.stp`- oder `.stl`-Datei anlegen.
3. Bei FCStd die FreeCAD-Metadaten prüfen. Teilenummer und Name können leer bleiben; dann nutzt das PLM FreeCAD-`Id`/`Label`. Bei STEP/STL wird der Dateiname als Name verwendet. Fehlt eine Nummer, vergibt das PLM automatisch `P-001`, `P-002`, ...
4. Neue Revisionen werden automatisch kanonisch als `R0001`, `R0002`, ... vergeben; alte oder testweise abweichende Codes werden bei der naechsten Nummer ignoriert.
5. Beim Hochladen einer neuen Revision fehlende oder abweichende FreeCAD-Property `PLMRevision` verwerfen oder als PLM-normalisierte Kopie speichern.
6. Optional Anmerkungen ergaenzen.
7. Optional Revision freigeben (nur `admin`/Superuser).
8. Aeltere freigegebene Revision als obsolet markieren (nur `admin`/Superuser), wenn eine neuere Revision gueltig ist.
9. Globale Suche in der Topbar nutzen: Projekte, Teile, Revisionen und Dateipfade finden (`/search/?q=...`).

## Suche

Die globale Suche in der Topbar durchsucht Projekte, Teile, Revisionen und
Dateipfade in Projektständen. Auf der Ergebnisseite kann zusätzlich nach
Projekt, Revisionsstatus, CAD-Format und Teilekategorie gefiltert werden; die
Facetten funktionieren auch ohne Suchtext. Auf Listen-Seiten gibt es weiterhin
einen lokalen Filter in der jeweiligen Toolbar.

Die Teilseite verbindet Revisionen, Freigaben, synchronisierte
3MF-Druckprojektstände, Fertigungsdateien und Fertigungsläufe in einem gemeinsamen
Lebenszyklus. Baugruppen zeigen außerdem einen aufklappbaren Referenzbaum aus
dem historischen Projektstand. CAD-Revisionen und Fertigungsdateien können per
Drag-and-drop hochgeladen werden. Admins können unbenutzte, temporäre
Fertigungsdateien nach einer Bestätigung dauerhaft löschen; mit einem
Fertigungslauf verknüpfte Dateien bleiben geschützt. Im 3D-Viewer lassen sich
PLM-Anmerkungen an einem Modellpunkt verankern.

Über **Fertigung** auf der Teilseite öffnet sich die Fertigungsübersicht unter
`/parts/<id>/manufacturing/`. Sie listet die Fertigungsdateien aller
Revisionen des Teils, filterbar nach Revision, Dateityp und Sortierung. Berechtigte
Benutzer und Admins können dort direkt Dateien hochladen, ohne den Umweg über
den Revisionsdialog.

Dialoge wie Eigenschaften, Fertigung, Anmerkungen und der 3D-Viewer nutzen das
native `<dialog>`-Element des Browsers. Sie schließen per Schaltfläche oder
`Esc`; ein geschlossener Dialog bleibt unsichtbar. Die Oberfläche benötigt dafür
keine Bootstrap- oder sonstige Frontend-Bibliothek.

## Projektstaende

Projekte mit `.FCStd`-, `.step`-, `.stp`- und `.stl`-Dateien können als ZIP importiert werden. Das PLM legt einen Projektstand an und speichert, welche Revisionen unter welchen relativen Pfaden zusammengehören. Der Projektstand kann wieder als ZIP heruntergeladen werden.

STEP und STL können entweder primäre, unveränderliche CAD-Revisionen sein oder als von einer FCStd-Revision abgeleitete Artefakte vorliegen. Primäre STL-Dateien werden direkt im Web-Viewer angezeigt. Primäre STEP-Dateien laufen für Vorschau und Analyse durch den FreeCADCmd-Worker. Nur FCStd-Revisionen können ausgecheckt und bearbeitet werden; STEP/STL in einem FCStd-Projektstand bleiben schreibgeschützte Begleitdateien.

Wird später eine FCStd-Revision zu einem bisher als STEP/STL geführten Teil hochgeladen, kann im Uploadformular optional ein Projektstand ausgewählt werden. Das PLM erzeugt dann einen neuen Stand, ersetzt darin den bisherigen STEP/STL-Pfad durch den FCStd-Pfad und lässt den gewählten Ausgangsstand unverändert. Ohne Auswahl wird nur die neue Revision angelegt.

Der normale Download einer Revision liefert eine einzelne `.FCStd` nur dann, wenn sie keine FreeCAD-Referenzen enthaelt. Hat eine Datei Referenzen, liefert der Download automatisch ein ZIP mit der Datei und ihren rekursiv referenzierten Dateien aus demselben Projektstand.

Projektstand, Planung und V1-Abnahme-Checkliste stehen in `planning/`; fuer die manuelle V1-Abnahme siehe `planning/V1_ACCEPTANCE.md`.

## FreeCAD-Addon-API

Das PLM stellt JSON-Endpunkte unter `/api/` bereit. Sie sind fuer ein vanilla-FreeCAD-Addon gedacht und unterstuetzen Bearer Tokens:

```bash
.venv/bin/python manage.py create_api_token addon-user "FreeCAD Addon" --scope read --scope write --scope checkout
```

Der ausgegebene Token wird nur einmal angezeigt und danach als Header gesendet:

```http
Authorization: Bearer plm_pat_...
```

Token-Scopes:

- `read`: Projekte, Teile, Revisionen und Dateien lesen
- `write`: Teile bearbeiten/anlegen und Anmerkungen schreiben
- `checkout`: Checkout, Check-in und Cancel
- `admin`: Projektanlage/-bearbeitung ueber API

- `GET/POST /api/projects/`
- `POST /api/projects/import/`
- `GET/POST /api/projects/<id>/`
- `POST /api/projects/<id>/snapshots/import/`
- `GET/POST /api/folders/` (Schreiben mit Scope `admin`)
- `POST/DELETE /api/folders/<id>/` (Scope `admin`)
- `GET/POST /api/projects/<id>/documents/`
- `GET/POST /api/documents/<id>/`
- `GET /api/document-versions/<id>/file/`
- `GET/POST /api/projects/<id>/parts/`
- `POST /api/projects/<id>/parts/create-fcstd/`
- `GET/POST /api/parts/<id>/`
- `GET /api/revisions/<id>/`
- `POST /api/revisions/<id>/notes/`
- `GET /api/revisions/<id>/file/`
- `GET /api/revisions/<id>/manifest/`
- `GET/POST /api/revisions/<id>/slicer-project/` (Kompatibilität für ältere Addon-Stände)
- `GET/POST /api/print-projects/`
- `GET/POST /api/print-projects/<id>/slicer-project/`
- `GET /api/print-projects/<id>/slicer-project/file/`
- `POST /api/print-projects/<id>/sources/`
- `GET /api/print-project-plates/<id>/preview/` (Token mit `read`)
- `GET /api/manufacturing-files/<id>/file/`
- `POST /api/revisions/<id>/checkout/`
- `GET /api/checkouts/active/`
- `GET /api/checkouts/<id>/manifest/`
- `POST /api/checkouts/<id>/files/add/`
- `POST /api/checkouts/<id>/files/remove/`
- `POST /api/checkouts/<id>/checkin/`
- `POST /api/checkouts/<id>/cancel/`
- `GET/POST /api/parts/<id>/annotations/`
- `POST/DELETE /api/annotations/<id>/`

Projektbearbeitung ueber `POST /api/projects/<id>/` braucht Scope `admin` und
akzeptiert dieselben Stammdaten wie das WebUI: `code`, `name`, `status`,
`project_date`, `description` und `is_archived`.

Lokale FreeCAD-Dateisets koennen als Projektstand importiert werden. Das Addon
sendet dafür ein ZIP mit relativen `.FCStd`-, `.step`-, `.stp`- und `.stl`-Pfaden an
`POST /api/projects/<id>/snapshots/import/` mit Scope `write`. Fuer den
Kombiflow "Projekt anlegen und ZIP importieren" nutzt es
`POST /api/projects/import/` mit Scope `admin`.

Für `Neues Teil` nutzt das Addon
`POST /api/projects/<id>/parts/create-fcstd/` mit den Scopes `write` und
`checkout`. Das Addon erzeugt die leere FCStd-Datei intern; eine vorher lokal
gespeicherte Benutzerdatei ist nicht erforderlich. Der Server legt Teil und
Revision `R0001` gemeinsam an. Mit `checkout_id` wird die neue Datei direkt in
den lokal geöffneten Projekt-Checkout aufgenommen. Ohne `checkout_id` entsteht
ein eigener Checkout für das neue Teil. Schlägt die serverseitige Teilanlage
oder Aufnahme in den Checkout fehl, werden Teil, Revision und Audit-Einträge
nicht als unvollständiger Datenbankstand gespeichert.

Das aktuelle Addon arbeitet mit projektbezogenen `PrintProject`-Objekten. Beim
Anlegen wird eine CAD-Revision als primäre Quelle festgelegt; weitere
Revisionen desselben PLM-Projekts und externe STL-Dateien können als Quellen
hinzukommen. Das Druckprojekt besitzt genau eine veränderliche 3MF mit ihren
Druckplatten und Vorschaubildern. Der Download erfolgt über den eigenen
`.../slicer-project/file/`-Endpunkt. Normale hochgeladene Fertigungsdateien
bleiben davon getrennt und unveränderlich.

`GET/POST /api/revisions/<id>/slicer-project/` bleibt für ältere Addon-Stände
verfügbar. Dieser ältere Endpunkt verwaltet einen Arbeitsstand unmittelbar an
der CAD-Revision.

Auch der aktuelle PrintProject-Endpunkt schützt Uploads mit einem Basis-Hash:
Der Client sendet beim Update die zuletzt gelesene `slicer_project.sha256` als
Feld `base_sha256`. Stimmt dieser Wert nicht mit dem aktuellen Serverstand
überein, antwortet der Server mit HTTP `409` und dem Feld `current_sha256`; der
Client muss den Stand neu laden und den Upload wiederholen. Ein leerer
`base_sha256` ist nur für das erstmalige Hochladen ohne vorhandene Datei gültig.

Checkout ist exklusiv pro Teil/Baugruppe. Das Checkout-Manifest enthaelt Root-Datei, referenzierte Revisionen, relative Pfade, Hashes und Download-URLs. Der Check-in erzeugt nur fuer modellrelevante FCStd-Aenderungen neue unveraenderliche Revisionen; reine FreeCAD-Speicherartefakte wie `GuiDocument.xml`, `ShapeAppearance*`, `LastModified*`, `PLMRevision`, lokale Checkout-Pfade in BOM-/XML-Attributen und winziges Placement-Floating-Point-Rauschen werden durch die technische Signatur ignoriert.

### Projektdateien im Checkout

Jeder neue Checkout pinnt alle beim Anlegen aktiven Projektdateien in ihrer
jeweils hoechsten Version, unabhaengig vom expliziten oder automatisch
ermittelten Projektstand. Das Manifest fuehrt sie zusaetzlich zu `files` in
`documents` (Felder `path`, `document_id`, `version_id`, `version_number`,
`filename`, `sha256`, `size_bytes`, `download_url`) und setzt
`documents_pinned: true`. Die Liste ist nach `path` sortiert; eine leere Liste
bei neuen Checkouts ist ein gueltiger Zustand. Altcheckouts haben
`documents_pinned: false` und keine nachtraeglich erfundene Baseline.

Fuer Projektdateien im Checkout ist mindestens Addon **0.1.16** erforderlich
(bei älteren Ständen Addon aktualisieren und FreeCAD neu starten).

- Projektdateien liegen direkt im gemeinsamen `files/`-Namensraum des
  Checkouts, nicht unter `Dokumente/`. Revisions- und Dokumentpfade duerfen
  sich weder gleichen noch als Datei-/Verzeichnis-Praefix ueberschneiden;
  verglichen wird Unicode-NFC und ohne Groß-/Kleinschreibung. Kollisionen
  lehnen Checkout bzw. `files/add` mit HTTP `409` ab, ohne Teilanlage.
- Ein Checkout-Manifest pinnt hoechstens 10.000 Projektdateien mit insgesamt
  hoechstens 2 GiB `size_bytes`; darueber wird der Checkout mit `409`
  abgelehnt statt Dateien still auszulassen.
- Spaetere Uploads, neue Versionen oder Archivierungen aendern bestehende
  Checkouts nicht. Ein gepinnter Download bleibt auch nach Archivierung
  verfuegbar. Projektdateien werden nicht ueber `files/remove` entfernt;
  Loeschungen werden nicht synchronisiert.
- Dokumentuploads nutzen weiterhin `POST /api/projects/<id>/documents/` und
  sind keine Transaktion mit dem CAD-Check-in. Der Dokument-POST braucht
  Scope `write` und das bestehende Upload-Recht; Manifest und Downloads
  brauchen `read`, Checkout-Erzeugung `checkout`. Fuer den gesamten Ablauf
  sind daher `read`, `write` und `checkout` noetig.
- Der beim Check-in erzeugte Projektstand uebernimmt gegebenenfalls die
  Dokumentversionen des Ausgangsstands, nicht die gerade hochgeladenen
  Dateien. Ohne Ausgangsstand werden keine Dokument-Pins ergaenzt.
- Draft-ShapeString-Schriften werden nicht automatisch umgeschrieben. Im
  FreeCAD-Eigenschaftseditor `FontFile` relativ zur jeweiligen FCStd setzen,
  z. B. `./fonts/Logo.ttf` fuer `files/Modell.FCStd` und
  `files/fonts/Logo.ttf` oder `../fonts/Logo.ttf` aus einem Unterordner.
  Existenz und Lizenz der Schrift prueft der Nutzer; das PLM installiert
  keine Schriften.


## FreeCADCmd

Exportjobs werden mit `FREECADCMD_COMMAND` ausgefuehrt. Das Docker-Worker-Image enthaelt FreeCAD 1.1.1 aus dem offiziellen x86_64-AppImage; Version und SHA-256 sind im Dockerfile fest gepinnt. Ohne eigene Einstellung versucht das PLM zuerst `FreeCADCmd` und faellt auf lokalen Installationen auf Flatpak `org.freecad.FreeCAD` mit `--command=FreeCADCmd` und `/tmp`-Freigabe zurueck, wenn Flatpak vorhanden ist.

Beispiel fuer eine explizite Flatpak-Konfiguration:

```bash
FREECADCMD_COMMAND='flatpak run --filesystem=/tmp --branch=stable --arch=x86_64 --command=FreeCADCmd org.freecad.FreeCAD' .venv/bin/python manage.py process_export_jobs
```

PNG-Ansichten werden ohne FreeCAD-GUI erzeugt. Der Worker exportiert die Revision mit `FreeCADCmd` zuerst als STEP-Artefakt und als temporaeres STL-Vorschau-Mesh. Danach rendert das PLM aus dem STL-Mesh feste PNG-Ansichten. Dafuer wird kein FreeCAD-Fenster, kein Qt-Viewport und kein `xvfb-run` benoetigt.

Empfohlene Server-Konfiguration:

```bash
FREECADCMD_COMMAND='freecadcmd'
PREVIEW_PNG_WIDTH=400
PREVIEW_PNG_HEIGHT=300
PROCESS_EXPORT_JOBS_INLINE=0
```

Mit `PROCESS_EXPORT_JOBS_INLINE=0` legt die Weboberflaeche Export- und PNG-Jobs nur an. Der Docker-Worker verarbeitet sie im Hintergrund. So muss der Webprozess kein FreeCAD starten.

Auf einem Server mit nativer FreeCAD-Installation reicht meistens:

```bash
FREECADCMD_COMMAND=/usr/bin/FreeCADCmd .venv/bin/python manage.py process_export_jobs
```

Druckprojekt-Synchronisation nach Bambuddy erkennt auch Plattennamen wie
`<Projektcode>_<Druckprojektcode>_plate_1`. Bereits vorhandene Source-Dateien
werden nicht ersetzt. Ohne vorhandenen Snapshot muss der PLM-Stand vor dem
Druckstart gespeichert worden sein; neuere oder zeitlich nicht prüfbare Stände
werden nicht automatisch als Original eines älteren Drucks hochgeladen.

## Projekte mit Tags organisieren

Projekte können mehrere zentral verwaltete Tags tragen. Unter **Eigenschaften bearbeiten**
vorhandene Tags auswählen oder neue Namen durch Kommas getrennt eingeben.
Groß-/Kleinschreibung und überzählige Leerzeichen erzeugen keine doppelten Tags.
Projekt-Tags und Teile-Tags sind getrennte Systeme; Teile-Tags werden unter
[Teile-Tags](#teile-tags) beschrieben.

Die Projektübersicht bietet Textsuche, Tag-Auswahl mit Projektanzahlen und die
Kombination **Alle ausgewählten** (UND) oder **Mindestens eines** (ODER).
**Ohne Tags** hilft beim Einsortieren; **Alle Projekte** setzt die Filter zurück.
Ein Klick auf einen Tag am Projekt zeigt die zugehörigen Projekte.
Tags sind außerdem über die globale Textsuche auffindbar.

Unter **Tags verwalten** können Administratoren Tags umbenennen, durch Umbenennen
in einen bestehenden Namen zusammenführen oder bestätigt entfernen. Dabei bleiben
Projekte, Dateien und Revisionen erhalten, auch bei archivierten Projekten.
Die Verwaltung wird im Audit protokolliert.

`GET /api/projects/` und `GET /api/projects/<id>/` liefern `tags` als Liste aus
`{"id": 1, "name": "Modellbau"}`. Beim Anlegen/Bearbeiten nimmt `tags` eine Liste
von Namen entgegen; eine leere Liste entfernt die Zuordnungen, ein fehlendes Feld
lässt sie unverändert. Die Projektliste unterstützt `q`, wiederholtes `tag=<id>`,
`mode=all|any` (Standard: all) und `untagged=1` (ignoriert ausgewählte Tags).
Bestehende Authentifizierung und Administratorrechte für Änderungen gelten weiter.

Die Datenbankmigration `0026` ergänzt Tags und Zuordnungen; bestehende Projekte
starten ohne Tags. Das Addon unterstützt Anzeige, Filter und Bearbeitung ab 0.1.9.

## Teile-Tags

Teile und Baugruppen tragen eigene, projektübergreifende Tags. Sie sind zentral
als `PartTag` gespeichert und unabhängig von den Projekt-Tags.

- In der Web-UI: Teilseite öffnen, **Eigenschaften** wählen und dort unter
  **Tags bearbeiten** die Namen durch Kommas getrennt eintragen oder entfernen.
  Das Feld ist mit den vorhandenen Tags vorbefüllt; leer speichern entfernt alle.
- Tags erscheinen als Chips auf der Teilseite; die Eigenschaften zeigen sie im
  vorbefüllten Bearbeitungsfeld.
- Die globale Suche findet Teile auch über ihre Tag-Namen.

Normalisierung: Tags werden an Kommas getrennt. Unicode-Leerraum an den Rändern
wird entfernt und innerhalb eines Tags zu einem Leerzeichen zusammengefasst.
Leere Einträge werden verworfen; für die Eindeutigkeit vergleicht der Server
Namen per Unicode-Casefolding. Die zuerst verwendete Schreibweise bleibt als
Anzeigename erhalten. Ein Tag darf höchstens 255 Zeichen enthalten, pro Teil
sind höchstens 100 Tags erlaubt. Ein Komma kann nicht Teil eines Tag-Namens sein.

`GET /api/parts/<id>/` und `GET /api/projects/<id>/parts/` liefern weiterhin
`tags` als kommagetrennten String (abwärtskompatibel für ältere Add-ons) und
zusätzlich `tag_items` als Liste aus `{"id": 1, "name": "Montage"}`. Beim
Anlegen/Bearbeiten akzeptiert `tags` entweder den bisherigen String oder eine
Liste von Namen. Ein fehlendes Feld lässt die Tags unverändert, `""` oder `[]`
entfernt alle Zuordnungen. `tag_items` ist nur lesend gedacht.

Die Migrationen `0036` bis `0038` führen das relationale Tag-System ein:
`0036` legt `PartTag` samt Zuordnungstabelle an, `0037` überträgt die bisherigen
kommagetrennten `Part.tags`-Werte, `0038` entfernt das alte CharField. Vor dem
Update muss `python manage.py migrate` (beziehungsweise der Migrationsschritt im
Container) abgeschlossen sein. Vorher ein Backup von Datenbank und `storage/`
anlegen. Die Rückmigration stellt die Tag-Menge semantisch wieder her, jedoch
nicht die ursprüngliche Formatierung der alten Freitextwerte.

## Projektimport und abhängige Dateien

Beim Import werden STEP- und STL-Dateien einer FCStd-Datei zugeordnet. Enthält
das ZIP genau eine FCStd-Datei, erfolgt die Zuordnung automatisch; bei mehreren
wird die gewünschte Datei ausgewählt. Enthält es keine FCStd-Datei, werden ein
bestehendes Projekt und ein darin vorhandenes FreeCAD-Teil ausgewählt. Die
Zuordnung wird im Projektstand gespeichert und beim Checkout berücksichtigt.
Weitere Dateitypen werden nicht importiert. STEP und STL bleiben im Checkout
schreibgeschützt.
