# Gemini Dispatch Rules

- When the user asks to run a task, check status, or delegate work to another
  machine on their Tailscale network, use `list_nodes` first to confirm the
  target node name/IP and worker health.
- Prefer `mode="async"` for long-running tasks (builds, full test runs,
  large code edits) and report the returned `job_id` and target node to the
  user.
- Never assume a remote node's filesystem layout; pass `cwd` only if the user
  specified it or you discovered it from that node.
