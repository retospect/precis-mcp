# Worker-owned embedder downtime

The system worker admits and supervises the native embedder. It probes a
one-text embedding every two minutes after a four-minute warm-up window.
The worker logs the failed probe or exit, stops the service process group,
and retries admission after 30 seconds. Nursery raises
`worker-service-down:<host>:embedder` after ten minutes without a successful
probe, including time spent waiting for admission.

Check the owning worker's log for admission waits, process exit status, or
failed probes. The worker's heartbeat records the service's reserved and
measured CPU and memory in `meta.worker_services`. The service inherits the
worker's standard output and error. Verify an embedding through the same
local endpoint used by clients.

```bash
curl -fsS --max-time 15 -H 'content-type: application/json' \
  -d '{"texts":["hello"]}' http://127.0.0.1:8181/embed
```

The cluster redeploy provisions the model cache and
`/opt/precis/worker-embedder.json`, retires the standalone embedder and
watchdog units, and restarts the owning worker.

## Coordinator with a per-user worker

Run the system worker natively on the host that serves the loopback
endpoint. It also reads `.config/precis/worker-embedder.json` relative to the
worker user's home when the cluster definition is absent. Use the same
fields as the cluster definition. Set `argv` to an absolute path to the
embedding venv's `precis` executable followed by `serve-embeddings` and its
options. Set `url` to that service's loopback endpoint, positive
`cpu_milli` and `mem_mb` budgets, and `env` with the warmed local model cache
and offline flags. See
`deploy/roles/precis_embedder/templates/worker-embedder.json.j2`.

For the macOS per-user cutover, run these commands as the user who
installed the agents. Boot out each loaded job before removing its
LaunchAgent definition. Skip the corresponding `bootout` if that job
is already unloaded.

```bash
launchctl bootout "gui/$(id -u)/com.precis.embedder-reload"
launchctl bootout "gui/$(id -u)/com.precis.embedder"
rm -f "$HOME/Library/LaunchAgents/com.precis.embedder-reload.plist" \
      "$HOME/Library/LaunchAgents/com.precis.embedder.plist"
```

The reload watcher is retired. Restart the owning worker after updating
the embedder's code or service definition so it starts the new version
through admission. Bring up the native worker with heartbeat enabled to
publish available resources, then confirm the probe above and check the
worker log for admission and liveness state.
