---
name: inspire-queue
description: >-
  Operate, inspect, verify, and package Inspire Queue (GPU Queue): a personal SSH-backed GPU job queue, macOS native desktop widget, and Flutter/ServerBox unified desktop workbench enforcing strict submission-vs-approval separation.
  Use when the user wants to manage or troubleshoot Inspire Queue GPU tasks, run isolated CPU/Node/Flutter verification suites, package macOS desktop widgets, or maintain ServerBox GPU bridge components.
  触发词：Inspire Queue 个人 GPU 任务队列、GPU 任务台与显式审批调度、ServerBox 统一桌面工作台、macOS GPU 桌面小组件打包与验证。
  Do NOT auto-approve unverified GPU jobs or commit SSH credentials, personal connection records, or runtime task databases.
compatibility: Python 3.10+, Node.js 20+ (Flutter/Xcode/Rust required only when building native ServerBox client)
---

# Inspire Queue (GPU Queue)

Work with the Inspire Queue codebase (`gpuqueue/`, `serverbox/`, `launchers/macos/widget/`, `scripts/`, and `tests/`) while preserving its safety and execution contracts.

## Repository Architecture

- `gpuqueue/` — Task snapshot pinning, start-approval verification, queue state machine, ServerBox bridge, and the private `/api/*` service the app uses (the web pages are retired)
- `serverbox/` — Native Flutter/Rust desktop workbench integrated with GPU queue cards, SSH terminal, and SFTP
- `launchers/macos/widget/` — macOS AppKit desktop widget and standalone ZIP updater
- `scripts/` — App and widget packagers, installers and test harnesses
- `tests/` — Isolated CPU unit tests (`test_*.py`), and Node tests (`*.cjs`)

## Short Read-Only Tasks

Use `gpuq short-task run` to prepare a reusable manifest with a custom command, pinned read-only inputs, expected output paths, actual GPU requirements, and a hard runtime limit. Follow the synthetic example in [Operations](../../docs/OPERATIONS.md) to validate and submit the manifest, then check `gpuq status <task_id>` for the owner's approval state. Keep the manifest for the next submission.

## Automatic Resume

Tasks that restore from a checkpoint and may outlast the platform's 18-hour instance limit can declare `"schema_version": 4` and `resume`. The service continues the identical snapshot after it has shown the old attempt to be gone. Write checkpoints outside `{outputs}`. See [Operations](../../docs/OPERATIONS.md#自动续跑) for the limits.

## Conversation Approval

When a member asks to start specific task versions from a conversation, use `gpuq chat prepare` with their explicit task IDs. Show every returned task name, ID, version digest and GPU budget alongside `confirmation_text`. The member sends that exact text in their configured Feishu group. Run `gpuq chat confirm <batch_id>` to verify the member's message and return each receipt ID. Use `gpuq chat receipt <receipt_id>` for the authorization record and `gpuq status <task_id>` for execution progress. See `docs/OPERATIONS.md` for setup and the five-minute confirmation flow.

## Verification Workflow

Run isolated CPU and Node tests before proposing or landing changes (never allocates real GPUs):

```sh
python3 -m unittest discover -s tests -p 'test_*.py' -v
node --test tests/*.cjs
```

When modifying the app's task page, also run:

```sh
python3 scripts/test_queue_dart.py --widgets --flutter <flutter>
```

When modifying macOS widget packaging:

```sh
python3 scripts/package-widget.py --output-dir ./build/widget
```

## Non-Negotiable Safety Contracts (from `REVIEW.md`)

1. **Submission vs. Approval Separation**: Submitting, editing, or reconnecting must never implicitly approve or start a GPU job. The standing approvals are Auto mode, which the owner turns on in the app and the service applies, and the bounded `resume` consent granted by starting a version that declares it. Agents must never turn Auto mode on or call the start API. Dispatch requires an explicit approval matching the exact task snapshot, digest, and selected resources.
2. **One-Logical-Execution Contract**: Reconcile ambiguous start/submit/stop/release states before retrying so crashes, duplicate clicks, or late responses never launch duplicate GPU runs.
3. **Resource Ownership**: Verify resource identity and per-user service ownership before mutating or releasing resources; preserve active and approved jobs during teardown.
4. **Provenance & Hygiene**: Update checksums (`downloads/SHA256SUMS`, `SOURCE-SHA256.json`) whenever tracked artifacts change, and never commit SSH credentials, hostnames, runtime logs, or user task databases.
