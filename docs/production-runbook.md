# Production Runbook

This runbook is the practical checklist for moving from a sample test folder to real field and management PCs.

## 1. Directory Layout

The project directory does not need to be `C:\log-csv-gather`. Pick one stable location per PC.

Suggested layout:

```text
<project-dir>\
  configs\
    active.yaml
    production.uploader.yaml
    production.downloader.yaml
  secrets\
    oauth-client.json
  runtime\
    production\
      uploader-state\
      downloader-state\
  run.bat
  requirements.txt
```

`configs`, `secrets`, and `runtime` are intentionally git-ignored because they contain local machine settings, credentials, tokens, logs, or SQLite state.

Relative paths in YAML are resolved from the config file directory. If the config is `configs/active.yaml`, then `../secrets/oauth-client.json` points to `<project-dir>\secrets\oauth-client.json`.

## 2. Operator Entry Point

For normal use, double-click:

```text
run.bat
```

On first launch, if `configs\active.yaml` does not exist and both production templates are present, the launcher asks for the PC role once:

```text
1. Field PC upload dashboard
2. Management PC download dashboard
```

The selected template is copied to `configs\active.yaml`. Future launches use `active.yaml` automatically.

The dashboard Setup button is the preferred way to finish or correct PC-specific settings. Setup edits only `configs\active.yaml`; production configs remain templates.

The dashboard Settings Reset button unregisters any existing scheduled task and deletes `configs\active.yaml` so the next `run.bat` launch starts again from role selection.

The dashboard Local State Reset button backs up and clears only `{state_dir}\state.sqlite`. It clears local upload/download history, action button state, conflict, and failed records. It does not delete `active.yaml`, OAuth `token.json`, original CSV logs, or Google Drive files.

Setup fields:

- role: field PC uploader or management PC downloader
- PC name: local program identity used for status files
- uploader source profile: legacy performance inspector, Current MES, or RANC Auto Inspector
- Drive root folder ID
- uploader machine name, for example `성능검사기_1`, `current-mes-01`, or `ranc-01`
- uploader log root folder; its meaning depends on the selected source profile
- downloader download root folder

The setup dialog includes a local folder browser. It shows drives and folders from the current PC, hides files, and validates the selected folder immediately. For uploaders, validation checks whether the expected source folders are present. For downloaders, validation checks whether the destination can be created and written.

Saving setup does not run Doctor and does not register the scheduler. After saving, run Doctor manually from the dashboard and review the result before registering the scheduled task.

If setup changes are saved while a scheduled task is already registered, the dashboard unregisters the old task and shows that Scheduler registration is needed again.

`pc_id` is the stable identity used for Drive status filenames. Every simultaneously active PC or portable copy must use a unique `pc_id`; do not run cloned installations with the same value.

## 3. Uploader Config

Production uploader templates should contain stable hidden defaults. Operators normally edit only through the dashboard.

Required values:

```yaml
role: uploader
pc_id: field-pc-01
source_profile: legacy_summary
group_name: Array_MIC
machine_id: 성능검사기_1
drive_root_folder_id: replace-with-google-drive-folder-id
source_root: "E:\\"
state_dir: "../runtime/production/uploader-state"
credentials_file: "../secrets/oauth-client.json"
token_file: "../secrets/production/uploader/token.json"
file_stable_minutes: 5
progress_every: 10
drive_timeout_seconds: 60
drive_num_retries: 3
web:
  host: "127.0.0.1"
  preferred_port: 8765
  open_browser: true
  browser_open_throttle_seconds: 3
scheduler:
  enabled: true
  interval_minutes: 60
  task_name:
```

`source_profile` accepts:

- `legacy_summary` (default): existing Array_MIC performance-inspector summaries
- `current_mes_daily`: Current MES daily result CSVs
- `ranc_daily`: RANC Auto Inspector daily result CSVs

Use only one profile on each dedicated application PC. The dashboard sets `group_name` to `Array_MIC`, `Current_Mes`, or `ANCR_Sensor` when the corresponding profile is selected. It keeps the operator-entered `source_root` and `machine_id`, so verify both after changing profiles.

For `legacy_summary`, `source_root` is the parent of these source folders:

```yaml
log_type_mappings:
  "PAS Test data": "PAS"
  "HM-3203-011 Test data": "3203"
  "HM-3903-011 Test data": "3903"
  "LITE Test data": "LITE"
  "SMIC_Test data": "SMIC"
ignore_dirs:
  - fail
```

The uploader processes only date folders named exactly `YYYYMMDD` and CSV files whose name contains `总数据`.

For a Current MES-only PC, edit the actual `configs\active.yaml` to use:

```yaml
role: uploader
pc_id: current-mes-pc-01
source_profile: current_mes_daily
group_name: Current_Mes
machine_id: current-mes-01
source_root: 'C:\Users\USER\trip-work\py\shinwha\0 release\Current_Mes_SW\logs'
```

The scanner accepts only:

```text
{Digital|Analog|ANCRMIC|ANCRSensor}\YYMMDD\YYMMDD_Current_{type}.csv
```

The Drive destination is:

```text
logs/Current_Mes/{type}/{machine_id}/YYMMDD/YYMMDD_{type}.csv
```

For a RANC Auto Inspector-only PC, edit the actual `configs\active.yaml` to use:

```yaml
role: uploader
pc_id: ranc-pc-01
source_profile: ranc_daily
group_name: ANCR_Sensor
machine_id: ranc-01
source_root: 'C:\Users\USER\trip-work\py\shinwha\0 release\RANC_Auto_Inspector\data\output_results'
```

The scanner accepts only:

```text
{X|Y|Z}\YYMMDD\YYMMDD_RANC_{group}.csv
```

The Drive destination is:

```text
logs/ANCR_Sensor/{X|Y|Z}/{machine_id}/YYMMDD/YYMMDD_{X|Y|Z}.csv
```

`data\input_logs`, the legacy `inspection_results.csv`, and the continuously appended `inspector.log` are not included.

The two daily profiles enforce a D+1 finalized-file policy in Vietnam time (ICT, UTC+07:00). A candidate must have a filename/folder date before today and must also be older than `file_stable_minutes`. For example, a `260731` file remains deferred throughout 2026-07-31 in Vietnam and first becomes eligible at Vietnam midnight on 2026-08-01. This prevents a partially written daily file from being uploaded and later turning into a Drive conflict.

Both dedicated PCs must use the Windows Vietnam time zone (ICT, UTC+07:00). Doctor checks this for the daily profiles and reports a timezone failure when the PC is not on UTC+07:00.

Daily CSV headers are validated before upload. Current MES requires a UTF-8 BOM and its exact 8-column header; RANC requires BOM-free UTF-8 and its exact 9-column header. Empty files, header decoding failures, and header mismatches are counted as `invalid_content` and are never uploaded.

## 4. Downloader Config

Required values:

```yaml
role: downloader
pc_id: management-pc-01
drive_root_folder_id: replace-with-google-drive-folder-id
download_root: "../runtime/downloads"
state_dir: "../runtime/production/downloader-state"
credentials_file: "../secrets/oauth-client.json"
token_file: "../secrets/production/downloader/token.json"
progress_every: 10
drive_timeout_seconds: 60
drive_num_retries: 3
web:
  host: "127.0.0.1"
  preferred_port: 8765
  open_browser: true
  browser_open_throttle_seconds: 3
scheduler:
  enabled: true
  interval_minutes: 60
  task_name:
include_groups:
  - Array_MIC
  - Current_Mes
  - ANCR_Sensor
include_log_types:
  - PAS
  - "3203"
  - "3903"
  - LITE
  - SMIC
  - Digital
  - Analog
  - ANCRMIC
  - ANCRSensor
  - X
  - Y
  - Z
```

## 5. OAuth Setup

Use OAuth for the current production path. Service account UX is deferred.

1. Create a Google Cloud OAuth Desktop client.
2. Save the downloaded JSON as `secrets\oauth-client.json`.
3. Start the dashboard with `run.bat`.
4. Click Auth once on each PC while the Windows user is logged in.
5. Click Doctor manually after Auth and after setup changes.

Doctor should report:

```text
doctor: config=ok auth=ok drive_root=ok write_status=ok
```

For `current_mes_daily` and `ranc_daily`, Doctor must also report `source_timezone=ok`.

## 6. Scheduler Registration

Scheduler registration is always a separate operator action.

Before registering the hourly task:

- Setup has been saved in the dashboard.
- Auth has succeeded.
- Doctor has succeeded.
- Dry-run shows the expected candidate count.
- A manual Once run succeeds or has only expected retryable failures.

Then use the dashboard Scheduler panel:

1. Set the interval in hours. The default is `1`.
2. Click register/update.
3. Confirm the task is registered and enabled.

The dashboard persists scheduler settings back to `configs\active.yaml`.

## 7. Go/No-Go Checks

Before leaving the PC unattended:

- `/api/health` is reachable from the local dashboard.
- `status` shows upload or download counts.
- `{state_dir}\logs\app.log` has no repeated structural failures.
- Google Drive has `status/uploaders/{pc_id}.json` or `status/downloaders/{pc_id}.json`.
- The dashboard Scheduler panel can register, disable, enable, and unregister the task without errors.

## 8. Retry And Conflict Rules

Retryable network failures such as timeouts should not stop the whole batch. The workflow continues to the next file, then retries failed items once near the end of the job after a short wait. Any remaining `failed` items are retried by the next scheduler run or manual Once.

Structural errors stop early because retries are unlikely to help:

- OAuth token problems
- Drive root folder ID missing or inaccessible
- insufficient Drive permissions
- Google Drive API/project errors
- Drive storage quota errors
- uploader source root inaccessible
- downloader destination root cannot be created or written

`conflict` means different content already exists at the normalized target path and the grow-only rule below does not apply. Conflict items are re-evaluated on every run (they are not skipped forever), so they recover automatically once the grow-only rule applies.

Grow-only refresh rule (legacy performance-tester logs are append-only and may be uploaded mid-day when the tester pauses for more than `file_stable_minutes`):

- Upload: if the source file is larger than the existing Drive file, the Drive file content is replaced in place (`files.update`; same file id and folder) and the record becomes `uploaded`.
- Download: if the local copy is smaller than the Drive file, it is treated as an older truncated copy and re-downloaded through a `.part` temporary file that replaces the local file only after the download completes.
- Same size or shrunk with different content: still recorded as `conflict`; nothing is overwritten.

Operational conflict rule:

- Leave original files untouched.
- Check `status --details` and `{state_dir}\logs\app.log`.
- Compare the local source or destination file with the Drive file manually.
- Decide which file should be retained before deleting or renaming anything.

## 9. Safe Portable Upgrade

Do not delete the existing portable directory and replace it with an empty new directory. Use this sequence:

1. Confirm no job is running, unregister the Scheduler task, and close the dashboard.
2. Back up the entire portable directory.
3. Preserve these directories when applying the new program files:
   - `configs`: includes the effective `active.yaml`
   - `runtime`: includes SQLite state and application logs (and OAuth tokens created by older versions)
   - `secrets`: includes the OAuth client file and per-role OAuth tokens
   - `python`: the bundled portable Python runtime
4. Apply the new program files without deleting or replacing those four directories.
5. Update the effective `configs\active.yaml` through Setup or by editing that file directly. Updating `examples\uploader.config.yaml` or another template does not modify an existing installation.
6. Start the dashboard and check Config Summary. Run Auth only if the preserved token is no longer valid, then run Doctor, Dry-run, and Once in that order.
7. Register the Scheduler task again only after the manual Once run succeeds.
