# AGENTS.md

## Overview

Inspire Queue (`gpu-queue`) combines a per-user SSH-backed Python GPU task queue service (`gpuqueue/`), macOS desktop widget (`launchers/macos/widget/`), and Flutter/ServerBox unified desktop app (`serverbox/`). The app is the only task console; `gpuqueue/web.py` serves its private `/api/*` and no pages.

Read `REVIEW.md` before modifying queue state, approval, resource lifecycle, or updater code.

## Verification Commands

- **Python unit tests (isolated, no GPU needed)**: `python3 -m unittest discover -s tests -p 'test_*.py' -v`
- **Node unit tests**: `node --test tests/*.cjs`
- **App queue and widget tests (no native build)**: `python3 scripts/test_queue_dart.py --widgets --flutter <flutter>`
- **Whitespace & diff hygiene**: `git diff --check`
- **Validate Agent Skill**: `npx skills add . --list`

## Core Invariants

- Keep submission and explicit start approval strictly separate; `Edit`/`Auto` and reconnects must never auto-approve tasks.
- Preserve the one-logical-execution contract across retries, duplicate clicks, and reconnects.
- Keep `SOURCE-SHA256.json` and `downloads/SHA256SUMS` accurate when modifying tracked release/source files.
- Never commit SSH keys, host configs, personal task databases, or runtime logs.
