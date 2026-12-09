# Running emu-scim-ad-sync

You can run the tool in two modes:

- **`sync`**: runs one reconciliation and exits. Use this mode with cron, Windows Task Scheduler, Kubernetes CronJobs, or any scheduler that starts a container once.
- **`serve`**: runs as a long-lived process that reconciles every `sync.interval_seconds`. Use this mode with systemd, a Windows service wrapper, or a Kubernetes Deployment.

> [!WARNING]
> Run only **one** instance at a time, and don't let any other system write to the enterprise's SCIM API. GitHub expects a single provisioning source.

Exit codes for `sync` (and for each `serve` cycle):

| Code | Meaning |
| --- | --- |
| 0 | Success (or a clean dry run) |
| 1 | At least one change failed, or the sync errored |
| 2 | Configuration error |
| 3 | Safety guard tripped (too many deprovisions). The tool made no changes. |

## First run

```bash
export LDAP_BIND_PASSWORD='...'
export GITHUB_SCIM_TOKEN='ghp_...'
emu-scim-ad-sync -c config.yaml check
emu-scim-ad-sync -c config.yaml sync --dry-run --plan-json plan.json
emu-scim-ad-sync -c config.yaml sync
```

The first real run can create many users. The tool paces user provisioning to `github.max_user_provisions_per_hour` (default 900). It also backs off automatically on HTTP 429 and secondary rate limits.

## cron (Linux)

```cron
# /etc/cron.d/emu-scim-ad-sync: every hour at :15
15 * * * * scim set -a; . /etc/emu-scim-ad-sync/env && { set +a; flock -n /tmp/emu-scim-ad-sync.lock /opt/emu-scim-ad-sync/.venv/bin/emu-scim-ad-sync -c /etc/emu-scim-ad-sync/config.yaml sync >> /var/log/emu-scim-ad-sync.log 2>&1; }
```

Make `/etc/emu-scim-ad-sync/env` readable only by the `scim` user (`chmod 600`). It uses `KEY=value` lines such as `LDAP_BIND_PASSWORD=...` and `GITHUB_SCIM_TOKEN=...`, with `set -a` around the source command to export them.

## Windows Task Scheduler

```powershell
python -m venv C:\emu-scim-ad-sync\.venv
C:\emu-scim-ad-sync\.venv\Scripts\pip install emu-scim-ad-sync   # or: pip install C:\path\to\checkout

$action  = New-ScheduledTaskAction -Execute "C:\emu-scim-ad-sync\.venv\Scripts\emu-scim-ad-sync.exe" `
             -Argument "-c C:\emu-scim-ad-sync\config.yaml sync"
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName "emu-scim-ad-sync" -Action $action -Trigger $trigger `
  -User "CORP\svc-github-scim" -Password (Read-Host "Service account password") -RunLevel Limited
```

To provide secrets, set `LDAP_BIND_PASSWORD` and `GITHUB_SCIM_TOKEN` as user environment variables for the service account. You can also use a wrapper script that reads them from the Windows Credential Manager or your vault. When the task runs on a domain-joined host as a gMSA or service account, you still need an explicit LDAP bind (simple bind over LDAPS).

## Docker (one-shot)

```bash
docker build -t emu-scim-ad-sync .
docker run --rm \
  -v /etc/emu-scim-ad-sync:/config:ro \
  -e LDAP_BIND_PASSWORD -e GITHUB_SCIM_TOKEN \
  emu-scim-ad-sync sync
```

The image reads `/config/config.yaml` by default (`EMU_SCIM_CONFIG`). If your domain controllers use an internal CA, mount the CA bundle and set `ldap.ca_cert_file`.

## Kubernetes CronJob

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: emu-scim-ad-sync
spec:
  schedule: "15 * * * *"
  concurrencyPolicy: Forbid          # never run two syncs at once
  jobTemplate:
    spec:
      backoffLimit: 0
      template:
        spec:
          restartPolicy: Never
          containers:
            - name: sync
              image: ghcr.io/YOUR-ORG/emu-scim-ad-sync:latest
              args: ["sync"]
              envFrom:
                - secretRef:
                    name: emu-scim-ad-sync   # LDAP_BIND_PASSWORD, GITHUB_SCIM_TOKEN
              volumeMounts:
                - { name: config, mountPath: /config, readOnly: true }
          volumes:
            - name: config
              configMap: { name: emu-scim-ad-sync }
```

## Service mode

### systemd

See [`examples/emu-scim-ad-sync.service`](../examples/emu-scim-ad-sync.service).

```bash
sudo systemctl enable --now emu-scim-ad-sync
journalctl -u emu-scim-ad-sync -f
```

### Container

```bash
docker run -d --name emu-scim-ad-sync --restart unless-stopped \
  -v /etc/emu-scim-ad-sync:/config:ro -e LDAP_BIND_PASSWORD -e GITHUB_SCIM_TOKEN \
  emu-scim-ad-sync serve --interval 1800
```

In service mode, a failed cycle is logged, and the loop continues on the next interval. SIGTERM and SIGINT stop the loop after the current cycle finishes. Set `sync.status_file` to write a JSON health file after every cycle, with `time`, `ok`, `counts`, and `failures`. Your monitoring can alert on that file.
