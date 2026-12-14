# Mangarr

Mangarr is a self-hosted manga library manager for MangaDex. You search MangaDex, add series to your library, and Mangarr downloads their volumes as ebooks, converts them to your preferred format and keeps them up to date as new chapters are released.

## Features

- Search MangaDex by title or author, with tag and status filters, and add one series or up to 50 at once.
- Press Random beside Search to see up to 5 random manga from MangaDex. Each one has the usual Add button, and nothing is added to the library until you press it. MangaDex cannot pick random manga in a given language, so Mangarr asks up to 8 times and skips manga that list no chapters in the preferred language. If fewer than 5 turn up, the results say so; press Random again for more.
- Download volumes with [mangadex-downloader](https://github.com/mansuf/mangadex-downloader), then convert them to EPUB, CBZ, PDF, MOBI or AZW3 with Calibre. You can set the format for each series.
- Scheduled update checks that queue newly released volumes. You can also start a check by hand.
- A library dashboard and a detail page for each series, with custom titles, renaming, and deleting series or volumes (with or without their files).
- Resync from MangaDex on a series' page fetches its titles, description, authors, tags, status and chapters again, refreshes the volume list and downloads the main cover again. If the cover download fails, the old cover is kept and the notification says so. New volumes are queued when automatic download is on. If a new MangaDex title changes the series' name, its folder and files are renamed as after a custom-title change; a custom title still decides the name. Any signed-in user can resync, also for series that are not monitored.
- Stop monitoring and Start monitoring on a series' page choose whether the scheduled update check looks at that series. Files, volumes and chapters are kept, the status line shows "Not monitored", and Check now and Resync still work. Any signed-in user can use it.
- Manual import for Administrators: upload files or a folder from the browser, or place them in the import folder on the server. Mangarr guesses the series from the name, you confirm it or search again, and you say which volume or volumes the file holds. See [Manual import](#manual-import).
- Database backups for Administrators: back up now, save any backup to your device, and restore an uploaded backup without restarting Mangarr. See [Backups and restore](#backups-and-restore).
- Log files: the supervisor, the web process and the background worker each write rotating log files in the data folder. An Administrator sets the level, file size and number of files on the settings page. See [Log files](#log-files).
- A Tasks page for Administrators shows each scheduled background task with its interval, last run and outcome, next run, recent runs and recent log lines, and can start one with Run now. See [Scheduled tasks](#scheduled-tasks).
- Multiple user accounts with Administrator and Standard roles. Accounts lock out after repeated failed sign-ins, and every form is protected against cross-site request forgery.

## How it runs

Mangarr runs in one container as two processes, started and watched by a small supervisor:

- **Web process:** Gunicorn with Uvicorn workers serving the web interface.
- **Background worker:** a single process that runs downloads, conversions, update checks and bulk adds, at a lower CPU and I/O priority.

The two processes share only the SQLite database. If the worker is offline, the web interface keeps working, queues new requests and shows a banner.

## Save to device

Each user chooses the format that Save to device gives them, under "Saving to your device" on their Profile page: EPUB, CBZ, PDF, MOBI, AZW3, or "Same as the library file" (the default, which never converts).

- When a volume's file is already in that format, Save to device downloads the library file as before.
- When it is in another format, Save to device asks the background worker to convert a copy with Calibre. The volume shows whether the copy is waiting or being made, then offers it when it is ready. The file in the library is never changed.
- Calibre cannot create CBZ files. With CBZ chosen, volumes in other formats are saved as they are, with a note saying why.
- While the worker is offline, the copy waits for it and the library file can be saved instead.

Converted copies are kept in the data folder under `device-copies/` for 7 days. Users who choose the same format share one copy. A copy is never served again once the library file it was made from changes, for example after a re-download, and the worker deletes it at its next start or conversion.

## Manual import

Administrators bring their own files into the library from the Import page in the navigation.

Files come from one of two places:

- Upload files or a whole folder from the browser. The upload limit is `MANGARR_IMPORT_MAX_UPLOAD_MB` (2048 MB by default) for all files of one upload together. Uploads wait in `import-uploads/` in the data folder until they are imported, and uploads nobody imports are deleted after 7 days.
- Place them in `import/` in the data folder on the server (the page shows the full path). Nothing is uploaded, and files are moved into the library, not copied.

Each of these is one import:

- an ebook file (EPUB, CBZ, PDF, MOBI or AZW3) at the top of the import folder or of an upload;
- each ebook file directly inside a folder there, with the folder name used to guess the series;
- a folder with no ebook file but page images (JPG, JPEG, PNG, WEBP or GIF) directly in it. It becomes one CBZ, with the pages in natural name order.

Files in deeper folders, names starting with a dot, other file types and links are not listed. An upload with files more than one folder deep is refused.

Mangarr guesses the series from the name. It drops bracketed parts such as `[Group]` and `(2019)`, volume and chapter markers such as `v03`, `Vol. 3`, `c012` and `#3`, and underscores and dots, then shows the five best MangaDex matches, marking the ones already in the library. If the guess is wrong, Search again with another title. A series that is not in the library yet is added when the import runs, like a normal add, and with automatic download on its other volumes are queued.

Then say which volumes the file holds:

- one volume: `3`
- a range: `1-3`
- a list: `1, 2, 5`
- chapters without a volume: `Unknown`
- or tick Whole manga.

A file that holds several volumes is linked to each of them, and the downloader treats them as present. If a chosen volume already has a file, a popup names that file and asks before replacing it; Cancel changes nothing. A volume that is queued or downloading cannot be imported until that download ends or is cancelled.

Imported files keep their format and go into the series' folder:

- one volume: `<Title> Vol. 3.<ext>`
- every volume: `<Title> Complete.<ext>`
- a run of volumes: `<Title> Vol. 1-3.<ext>`
- any other list: `<Title> Vol. 1, 3.<ext>`

A file that holds several volumes keeps its name when the series is renamed, and Convert all leaves it as it is. Deleting it marks every volume it held as missing, and the delete dialog names those volumes.

## Backups and restore

Administrators manage database backups from the Backups page in the navigation. It lists every backup in `backups/` in the data folder, newest first, with its kind, size and time. The kinds are Manual backup, Uploaded, Before a restore and Before a migration (the copies the migrate step makes).

- **Back up now** copies the live database with SQLite's backup API, so changes still in the write-ahead log are included. The copy is named `mangarr-backup-<UTC time>.db`.
- **Save to device** downloads a backup file, so you can keep a copy outside the server.
- **Restore** takes an uploaded backup file of up to 1 GB. Mangarr first checks that it is an undamaged Mangarr database from this version or an older one, with the same SQLite page size. Then it:
  1. pauses the background worker. The worker stops at its next poll and the supervisor starts it again, but the new worker waits until the restore is done. A running download goes back to the queue.
  2. backs up the current database as `mangarr-pre-restore-<UTC time>.db`.
  3. writes the backup into the live database through SQLite rather than copying the file, so the write-ahead log cannot bring old data back, and migrates it if it comes from an older Mangarr. If that fails, the previous database is put back.
  4. signs everyone out. Everyone, including the Administrator who restored, signs in again with the accounts in the restored database.

The page does not reload during a restore. The uploaded file stays in the list as `mangarr-uploaded-<UTC time>.db`. If the worker does not pause within 30 seconds, nothing is restored and you can try again. Only one restore runs at a time. A worker started by hand with `python main.py worker` instead of by the supervisor has to be started again after a restore.

## Log files

Each process writes its own set of log files in `logs/` in the data folder:

- `supervisor.log`: the supervisor and the migrate step at start-up;
- `web.log`: the web process and its workers;
- `worker.log`: the background worker (update checks, downloads, conversions).

The same lines still go to the container log. When a file reaches its maximum size it becomes `<name>.log.1`, older files move up one number, and the oldest beyond the kept count is deleted. With one file kept, the file starts over instead. The `<name>.log.lock` files coordinate the processes that share a log file; leave them in place.

Administrators set three values in the "Log files" group on the settings page:

- **Log level:** Errors, Warnings, Info (the default) or Verbose. Verbose adds debugging detail, including the downloader's own output. The level also applies to the container log.
- **Largest log file (MB):** 1 to 1024, default 4.
- **Log files kept per process:** 1 to 50, default 5, counting the file being written. With the defaults each process uses at most about 20 MB.

Changes apply in every process within about 5 seconds, without a restart. Lowering the number of files deletes the extra old files.

## Scheduled tasks

The Tasks page (Administrators only, in the navigation) lists the tasks the background worker runs on its own:

- **Library update check:** checks every monitored series for new chapters and volumes, at the check interval from the settings page.
- **Worker request cleanup:** once a day, deletes finished background requests older than 7 days.

For each task the page shows its interval, whether it is running now, its next run, its last run (time, outcome and duration), how many runs in a row failed, its last 10 runs and its 50 most recent lines from `logs/worker.log`, newest first. The page refreshes every 10 seconds. Times are UTC, except the log lines, which carry the server's local time (UTC in the Docker image).

**Run now** starts a task straight away. For the update check it queues the same check as Check Library now, so one queued check serves both buttons, and while a check is running nothing more is queued. While the background worker is offline, the run waits and starts when the worker is back. Mangarr keeps the newest 50 runs of each task, and a run that was going on when the worker stopped is shown as Interrupted. Check now on a series' page is not part of the update check's history.

## Running with Docker

Every push to `main` is tested, then published as a GitHub release and as an amd64 image on GitHub Container Registry and Docker Hub:

```sh
docker pull ghcr.io/taylormock03/mangarr:latest
docker pull taylormock03/mangarr:latest
```

Or build the image yourself:

```sh
docker build -t mangarr .
```

Run it:

```sh
docker run -d --name mangarr \
  -p 8000:8000 \
  -v /path/to/mangarr-data:/data \
  -v /path/to/manga:/data/library \
  mangarr
```

Open `http://localhost:8000`. On first start the setup page creates the first Administrator account.

- `/data` holds the database, its backups, the secret key, the cover cache and the converted copies for Save to device.
- `/data/import` is the import folder for manual import, and `/data/import-uploads` holds browser uploads waiting to be imported.
- `/data/logs` holds the log files.
- `/data/library` is the default library folder, where downloaded volumes are stored. You can change it on the settings page.
- The container runs as user and group `1000:1000`, so both mounted folders must be writable by that user.
- The image includes Calibre and has a health check on `/health`.

To build for both `linux/amd64` and `linux/arm64`, use `scripts/docker-build.sh` (it needs Docker Buildx; pass `--push` to publish the result).

## Running locally

Mangarr needs Python 3.10 or newer, and Calibre's `ebook-convert` and `ebook-meta` on `PATH` for format conversion.

```sh
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python main.py
```

`main.py` takes one command, `supervise` by default:

| Command | What it does |
|---|---|
| `supervise` | Runs the migrate step, then starts the web process and the background worker and restarts them if they exit. This is what the container runs. |
| `web` | Runs only the web process. |
| `worker` | Runs only the background worker. Only one worker can run against a data folder at a time. |
| `migrate` | Backs up the database and upgrades its schema, restoring the backup if the upgrade fails. |

## Configuration

Mangarr reads these environment variables. Everything else, such as the default format, preferred language, library folder and check interval, is set on the settings page.

| Variable | Default | Purpose |
|---|---|---|
| `MANGARR_DATA_DIR` | `./user-files` (`/data` in the image) | Folder for the database, backups, secret key, cover cache and Save to device copies. It also holds `import/` (files waiting to be imported, moved into the library on import) and `import-uploads/` (browser uploads waiting to be imported, removed once imported or after 7 days). It also holds `logs/` (the log files). |
| `MANGARR_PORT` | `8000` | Port the web interface listens on. |
| `MANGARR_WEB_WORKERS` | `2` | Number of web worker processes, from 1 to 8. |
| `MANGARR_WORKER_NICE` | `10` | CPU nice level of the background worker, from 0 to 19. |
| `MANGARR_WORKER_IO_CLASS` | `best-effort` | I/O priority class of the background worker: `best-effort` or `idle`. |
| `MANGARR_SECRET_KEY` | generated | Secret key. If unset, one is generated on first start and stored in the data folder. |
| `MANGARR_SECURE_COOKIES` | off | Marks session cookies as Secure. Turn it on when Mangarr is served over HTTPS. |
| `MANGARR_DEBUG` | off | Serves the API docs at `/docs`, `/redoc` and `/openapi.json` to signed-in Administrators. |
| `MANGARR_IMPORT_MAX_UPLOAD_MB` | `2048` | Largest manual-import upload in MB, counting all files of one upload together, from 1 to 102400. |

`MANGARR_SECURE_COOKIES` and `MANGARR_DEBUG` are turned on by `1`, `true` or `yes`.

## Development

Install the development dependencies and run the tests:

```sh
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

The tests make no network calls. MangaDex responses, the downloader and Calibre are all replaced with fakes, and temporary files go under `tmp/`.

To run the suite on the image's Python 3.12 instead of your local interpreter:

```sh
scripts/docker-test.sh
```

Database schema changes are Alembic revisions under `migrations/`.

## License

MIT. See [LICENSE](LICENSE).
