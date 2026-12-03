# OpenHarness patches required by this pipeline

The M2S v3 dispatcher (`m2s-mcp-server/coord/`) and the permission model need a few
changes that the upstream release does not have. They live here as a patch series
because the fork has not been published separately.

- Upstream: <https://github.com/HKUDS/OpenHarness.git>
- Base commit: **9b2efd7** (the commit this series was generated against)
- Branch/commit the series was generated from: `feat/cli-settings-flags` @ **e4eb3f0**

## Apply

```bash
git clone https://github.com/HKUDS/OpenHarness.git
cd OpenHarness
git checkout 9b2efd7
git am /path/to/known-issues/openharness-m2s/*.patch   # in filename order
# install as usual (pip install -e . or the project's own instructions)
```

`git apply` works too, in the same order. If upstream has moved past 9b2efd7, the
series may need a rebase; the commit subjects below identify the changes.

## What each patch does

| Patch | Change | Needed by |
|---|---|---|
| 0001 | `task-worker` stdin is decoded as UTF-8, not the OS codepage | Windows with a non-UTF-8 console (GBK/Chinese locale) |
| 0002 | Retry transient transport errors in the OpenAI-compatible client | every long run (model network errors) |
| 0003 | Retry transport errors from the vendored HTTP stacks (openai 3.x httpx2/httpcore2) | every long run |
| 0004 | `--settings`, tool and MCP flags actually take effect in `-p` mode | **the v3 dispatcher** — it passes a per-task `--settings` and `--mcp-config`; without this the worker's `m2s-server` lacks `M2S_COORD_DIR`/`M2S_TASK_ID` and `submit_task` fails with "not started by the v3 dispatcher" |
| 0005 | Read/write-scoped path rules, `writable_paths`, deny-before-allow | the v3 dispatcher's per-task permission overlays (`deny_read`, scope) |
| 0006 | Subagents inherit the parent's permission overlay and definition limits | both orchestration paths (a worker cannot escape its restrictions by spawning a subagent) |
| 0007 | `assistant_complete` carries token usage in `stream-json` mode | the run report's token column (without it the column stays 0) |
| 0008 | In-place empty-response retry and actual shell context | integration robustness; no extra pipeline stages |

The v1 skill path (`m2s-migrate` driven by one `oh -p` session) only needs 0001; the
v3 dispatcher needs the whole series.


## Checks

- `git log --oneline -8` shows the eight subjects in the table above.
- The integration test `m2s-mcp-server/tests/test_coord_perm.py` (gated by
  `M2S_RUN_LLM_TESTS=1`) exercises the permission overlay with a real worker;
  `tests/test_coord_j1_perm.py` covers the read isolation of the judge line.
- `python -m coord.toolchain install` installs the pinned `br` / `agent_mail` tools
  the dispatcher uses.

## Integration follow-up (2026-12-03)

Apply 0001–0008 in filename order from the same upstream base 9b2efd7.
0001–0007 are copied unchanged from M2S origin/master; do not reapply them
to a checkout already carrying the series. Patch 0008 is generated from local
OpenHarness commit 2102713 on top of 8eac4ad: finite in-place retries for empty
model responses, usage accounting, and the actual execution shell in prompts.
It introduces no new pipeline stages or permissions. For an existing patched
installation, first check that its source matches the 0001–0007 result, then
apply only 0008. Do not replace the M2S OpenHarness gitlink with an unpublished
local commit. The tested source tree hash is recorded in the verification report.

Offline verification: ../../docs/PREPUSH_VERIFICATION.txt (paths relative to this directory).
