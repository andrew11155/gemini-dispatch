---
name: dispatch-tasks
description: >-
  Discover Tailscale nodes running the Gemini Dispatch worker and dispatch
  synchronous or asynchronous tasks/prompts to Gemini via Antigravity (`agy`)
  on remote systems.
---

# Dispatching Tasks Across Tailscale Systems

Use the `gemini-dispatch` MCP tools to inspect connected Tailscale nodes and
delegate tasks to Gemini/Antigravity on another machine.

## Workflow

1. **Discover nodes**: Call `list_nodes` first to see which Tailscale peers
   are online and whether their `gemini-dispatch` worker daemon is reachable.
2. **Choose sync vs async**:
   - Use `mode: "sync"` for quick queries, inspections, or short commands
     where you need the answer immediately (default timeout: 120s).
   - Use `mode: "async"` for longer builds, refactors, test suites, or
     multi-step tasks. It returns a `job_id` immediately.
3. **Track async jobs**:
   - Call `get_task_status` with the `node` and `job_id` to check progress
     (`queued`, `running`, `completed`, `failed`, `cancelled`) and read output.
   - Call `list_tasks` to see recent jobs on a node.
   - Call `cancel_task` if a running job needs to be stopped.

## Tips

- Pass `cwd` only when you know the target machine's directory layout.
- Pass `model` (run `agy models` to see exact IDs) if you want a specific model tier on the remote node.
