# Windows Task Scheduler

The project is designed to run about once per hour from Windows Task Scheduler, but operators should normally manage the task from the local dashboard.

`C:\log-csv-gather` in examples is only a placeholder. The project can live in any stable directory. Relative paths inside YAML are resolved from the config file directory.

## Operator Flow

Normal instruction:

```text
Double-click run.bat
```

`run.bat` starts the FastAPI dashboard on `127.0.0.1`. The dashboard prefers port `8765`, falls back to the next free port, reuses an existing healthy server, and throttles browser auto-open events so double-clicking does not open repeated tabs.

On first launch, `run.bat` creates or uses `configs\active.yaml`. If both production templates are present and active config is missing, it asks for the PC role once and saves the selected template as `active.yaml`.

After the dashboard opens:

1. Open Setup and save the PC-specific values.
2. Click Auth if OAuth has not been completed on this PC.
3. Click Doctor manually.
4. Run Dry-run.
5. Run Once.
6. Turn auto-run on (the switch in [현황]) only after checks pass.

Saving setup never registers the scheduler automatically. Saving setup (or Settings Reset) unregisters an existing scheduled task; the operator turns auto-run back on.

Field PCs enter only the inspector name in Setup; `pc_id` is saved equal to `machine_id`. `pc_id` only names the scheduled task (`LogCsvGather-<pc_id>-<role>`) and the Drive status files; log paths use `machine_id`.

## Recommended Auth Mode

Use OAuth for personal Google Drive or a shared folder owned by a normal Google account.

1. Create a Google Cloud OAuth Desktop client.
2. Save the downloaded JSON as:

```powershell
<project-dir>\secrets\oauth-client.json
```

3. Set each template or active config:

```yaml
credentials_file: "../secrets/oauth-client.json"
token_file: "../secrets/production/uploader/token.json"
```

Use a different `token_file` per PC role or per Windows user.

Service account UX is not part of the current operator flow.

## Dashboard Scheduler Control

The dashboard can query, register/update, enable, disable, and unregister the hourly task. The auto-run switch and interval select are on [현황]; scheduler details are in [관리자]. Turning the switch on always (re)registers the task; turning it off disables it. The YAML stores the interval in minutes.

The scheduler panel persists these values back to `configs\active.yaml`:

```yaml
scheduler:
  enabled: true
  interval_minutes: 60
  task_name:
```

The registered task runs the portable `pythonw.exe` (no console window), preferring `<project-dir>\python\pythonw.exe`, then `.venv\Scripts\pythonw.exe`:

```powershell
<project-dir>\python\pythonw.exe -X utf8 -s -m log_csv_gather upload --config <project-dir>\configs\active.yaml
```

or `download` for a downloader. If no `pythonw.exe` is found or the command exceeds the `schtasks /TR` length limit, it falls back to `run.bat upload-once|download-once <config>`.

The task command is fixed at registration time. After upgrading an install that was registered by an older version (which used `run.bat` and showed a console window), restart the web UI and toggle auto-run on once to re-register. In [관리자], confirm the command shows `pythonw.exe`.

Scheduled CLI runs record their result with source `scheduler`, so they appear in the dashboard's last run and run history.

The task runs under the current Windows user. If the PC policy blocks task creation, use a Windows account allowed to create scheduled tasks or register the task manually.

Web actions and CLI/scheduled actions share a machine-local operation lock for the same config directory. If a manual run overlaps a scheduled run, the later request exits with a `busy` message instead of starting a second transfer. Wait for the active run to finish; the next scheduler interval or a later manual Once can retry.

## Manual Uploader Command

For source-checkout development or manual diagnosis:

```powershell
python -m log_csv_gather upload --config <project-dir>\configs\active.yaml --dry-run
python -m log_csv_gather upload --config <project-dir>\configs\active.yaml
```

For portable operation:

```powershell
<project-dir>\run.bat upload-once <project-dir>\configs\active.yaml
```

## Manual Downloader Command

For source-checkout development or manual diagnosis:

```powershell
python -m log_csv_gather download --config <project-dir>\configs\active.yaml --dry-run
python -m log_csv_gather download --config <project-dir>\configs\active.yaml
```

For portable operation:

```powershell
<project-dir>\run.bat download-once <project-dir>\configs\active.yaml
```

## Drive Stability Options

These values are recommended for field PCs where the network can be unstable:

```yaml
drive_timeout_seconds: 60
drive_num_retries: 3
```

`drive_timeout_seconds` controls the per-request HTTP timeout. `drive_num_retries` is passed to Google Drive API request execution.

Workflow hardening should treat network failures as retryable, continue to the next file, and retry failed items once near the end of the job. Structural Auth, Drive root, permission, quota, or local root errors should stop early.

## Progress And Logs

Console progress is controlled by:

```yaml
progress_every: 10
```

The dashboard Current Job panel will show structured progress. Feed should show major events only.

Logs are written under:

```powershell
{state_dir}\logs\app.log
```

The launcher sets UTF-8 related environment variables so Korean paths and machine names are preserved in the web log tail.

Drive status files:

```text
status/uploaders/{pc_id}.json
status/downloaders/{pc_id}.json
status/doctor/{pc_id}.json
```

Uploader status JSON includes `scheduler_interval_minutes`. On each download run the management PC reads `status/uploaders/*.json` (only files whose md5 changed) into `<state_dir>/uploader_status.json` for the dashboard's field PC status card.

Every active PC or portable installation must have a unique `pc_id`. If legacy status-file duplicates exist, the adapter logs a warning, marks one verified active file as the stable canonical target, and reuses it on later runs. Stale duplicates should be moved to Drive trash after their IDs and timestamps are verified. Duplicate folders are treated as an error and must be inspected instead of selecting one branch silently.

If the status JSON update fails, upload/download results are still preserved locally in SQLite and the warning is written to the app log.
