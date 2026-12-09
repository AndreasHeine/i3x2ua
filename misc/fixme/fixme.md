# i3x2ua — Merged Implementation Roadmap

**Generated:** 2026-12-08
**Sources:** `misc/reviews/REVIEW_2026-11.md` (old roadmap) + `misc/reviews/review.md` (new review, 26 fixes)
**Workflow:** AGENTS.md — REVIEW → ANALYZE → PLAN → TEST → VERIFY FAIL → IMPLEMENT → VERIFY → SELF-CRITIQUE → REVIEW → COMMIT

---

## Passing bar

Use the required checks in `.github/workflows/quality.yml` as the definition of passing. A phase is not complete until all applicable checks pass; for a release-ready result, all of these gates must pass:

- [ ] Frontend dependencies install with `npm ci` and the frontend builds with `npm run build`.
- [ ] `uv run lint-imports` passes.
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass.
- [ ] `uv run mypy .` passes.
- [ ] `uv run pytest -q` and `uv run python scripts/check_coverage.py` pass on Python 3.14 and 3.15, using `uv sync --extra otel --group dev --frozen`.
- [ ] `uv run pip-audit` passes against the locked development environment.
- [ ] The headless i3X conformance suite passes with the verdict `Full 1.0 Compliance`.

---

## Completed phases (from old roadmap)

### [x] Phase 1 — Immediate reliability and security (days)

All tasks checked off. Key accomplishments:
- Subscription mapping cycle protection (visited nodes, node/depth budgets, locked section limited to committing results).
- Regression tests for cyclic mappings (maxDepth=0 case, event loop responsive).
- Upstream exception text no longer returned in API error responses; diagnostic details in server-side logs.
- OpenTelemetry consistency between published image and deployment configuration.
- Request IDs in nginx access logs (useful when app INFO/uvicorn access logs disabled).
- Readiness endpoint based on model-built/upstream-connected state (liveness static).
- Graceful-shutdown budget in container/server (accommodates task, MCP, SSE cleanup).
- Working default credentials removed from compose / fail-safe when defaults used with writes/MCP.
- Tracked private sample keys removed; safe setup-time generation; rotate/revoke credentials.
- Proxy-less README quickstart marked development-only; production security boundary explicit.
- Forwarded-header trust restricted to known proxy; rate-limit docs use trusted remote-address key.
- Dependency-bot rules preventing asyncua major/minor upgrades; Dependabot/Renovate consolidated.
- `workflow_dispatch` values passed through environment variables (not interpolated into shell/Docker tags).
- Stale CI/coverage comments corrected.
- Phase verified: passing bar checks pass; regression tests; compose/nginx/image/workflow inspection.

### [x] Phase 2 — Short-term performance, robustness, and CI (weeks)

All tasks checked off. Key accomplishments:
- Batched application-layer reads (current values, history) — eliminate per-component OPC UA round trips.
- Build-time indexes for model-node/object-type lookup (no repeated linear scans).
- Stable content token during model construction (no full-context serialization on cache misses).
- Lazy builds/refreshes coordinated through one in-flight build pipeline (no stale results replacing newer revisions).
- Read failures distinctly from missing values (no transport failures → GoodNoData).
- Observable sequence gap when subscription notifications dropped.
- Per-client admission/resource controls (subscriptions, MCP streams); response size caps, history range caps, base64 decode caps, stream queue caps; HTTP limiter enabled by default behind trusted proxy.
- Real asyncua-server contract tests (write access, variant types, method calls, malformed metadata, browse/handle reconciliation, reconnect resync).
- Unified divergent OPC UA test fakes; assertions validate response bodies/behavior (not only status codes/method presence).
- Wall-clock sleeps/deadlines replaced with injected clocks/deterministic synchronization (flake-prone tests).
- Parity test between `.env-example` and `Settings`; log-format config documented; template/compose aligned with defaults.
- HTTPS/auth deployment stack exercised in CI; conformance against secured stack.
- Duplicate CodeQL workflow removed (required language coverage retained).
- GitHub Actions pinned to immutable SHAs; permissions narrowed; `id-token` scoped; concurrency control added.
- Package build + metadata validation (`uv build` + metadata checks).
- Frontend lint/type-check/test/dependency-audit gates.
- Docker base images digest-pinned; `uv` installation pinned.
- Hot-path `BaseHTTPMiddleware` replaced with pure ASGI middleware; in-flight/shed/limiter/streaming-duration metrics.
- Handles retained for fire-and-forget tasks; failures surfaced; deprecated event-loop acquisition replaced with `asyncio.get_running_loop()`.
- Interpreter compatibility job for Python 3.13 (asyncua/uvicorn support claims).
- Phase verified: passing bar checks; targeted tests fail before fixes, pass after; batched reads/indexed lookups benchmarked.

---

## Open phases (from old roadmap) — relevance check

### [ ] Phase 3 — Medium-term architecture and deployment (months)

**Relevance check against new review (review.md):**

| Old item | New stage overlap | Still relevant? |
|---|---|---|
| Make application layer framework-free + remove asyncua from schemas + extend import-linter | **Stage 1** (import-linter enforcement) — direct overlap | **YES** — Stage 1 covers exactly this |
| Split `GatewayState` by ownership (runtime tasks, presentation caches, MCP state) | Related to typed state architecture | **YES** — still relevant |
| Module-boundary convention for subscription internals (OPC UA adapter seam checks) | **Stage 3** (concurrency guards) — related | **YES** — still relevant |
| Kubernetes manifests / Helm deployment (readiness, resource requests/limits, PodDisruptionBudget) | **Stage 5** (security/supply-chain) — related but different scope | **YES** — still relevant |
| Reduce subscription contention (lock sharding, batched releases, node-based refresh dedup) | **Stage 3** (concurrency guards) — related | **YES** — still relevant |
| Paginate `GET /v1/objects`, cap history ranges, gzip minimum size | **POSTPONED by maintainer** ("postponed by maintainer! see i3X Spec. 1.0 and/or vNext") | **NO** — explicitly postponed, not relevant anymore |
| Extend mypy coverage to scripts, conformance server, samples, root-level runners | Related to type safety | **YES** — still relevant |
| Add `.venv-conformance/` and `.import_linter_cache/` to `.gitignore` | **Stage 8** (config/docs alignment) — related | **YES** — still relevant |

**Verdict:** Phase 3 is still relevant except for the pagination item (postponed). The import-linter item directly overlaps with Stage 1 and should be prioritized.

### [ ] Phase 4 — Long-term scalability and event-driven operations

**Relevance check against new review:**

| Old item | New stage overlap | Still relevant? |
|---|---|---|
| Shared/distributed subscription state (multiple workers/instances) | Not covered by new stages | **YES** — still relevant (long-term) |
| Multi-worker/multi-instance validation + benchmark | Not covered | **YES** — still relevant |
| Reduce model memory use (slotted nodes, shared indexes, incremental refresh) | **Stage 4** (performance) — related | **YES** — still relevant |
| Replace polling fallback with event-driven outbox | Not covered | **YES** — still relevant |
| Alerts for upstream disconnection, model-build failures, dropped updates + runbooks | **Stage 6** (observability) — related | **YES** — still relevant |

**Verdict:** Phase 4 is still relevant — long-term scalability/ops work not directly covered by new stages but related.

---

## New staged roadmap (from review.md, 26 fixes)

### [x] Stage 0 — Immediate Correctness Fixes (One-Line, Low-Risk)

**Goal:** Fix correctness-level bugs (unhandled 500s, misclassified namespace URIs, sticky validator failures). Independent, one-line changes. No dependencies.

| # | Fix | File | Line | Severity | Impact |
|---|---|---|---|---|---|
| 1 | [x] Anchor `namespace_uri_for_node_id` regex | `domain/utils.py:66` | `re.search` → `re.match` | Medium | Mis-resolves namespace URIs |
| 2 | [x] Guard `int(str(raw_code))` against non-numeric payloads | `common_helpers.py:157-158` | try/except or explicit check | Medium | Unhandled 500 from error-mapping |
| 3 | [x] Drop `if self.request:` conditional in clientId enforcement | `subscription.py:173-180, 213-220` | Remove conditional | Medium | Empty clientId → unscoped registration |
| 4 | [x] Replace `isinstance(..., int)` + `or 0` with explicit `None` checks | `subscription.py:352, 377` | Explicit None check | Low | `bool` as `int`, `None`/`0` conflated |
| 5 | [x] Replace `assert` with explicit raises | `values.py:447-448` | `if ... is None: raise` | Low | Guard vanishes under `python -O` |

**Validation:** [x] Regression tests added and verified failing before implementation, passing afterward.
- `uv run pytest -q`: 1735 passed, 1 skipped.
- `uv run ruff check .`: passed.
- `uv run mypy .`: passed.
- `uv run lint-imports`: passed (6 contracts kept).
- Headless i3X conformance: 56 passed, 0 failed, 2 warnings, 2 skipped; verdict `Full 1.0 Compliance`.
**Commit:** `fix(domain): anchor namespace_uri regex`, `fix(application): guard error mapping`, `fix(subscriptions): enforce clientId`, `fix(opcua): replace assert with raise`.
**Rollback:** Independent one-line fixes — revert individual commits.

### [x] Stage 1 — Import-Linter Enforcement (Machine-Enforced Invariants)

**Goal:** Convert documented architectural claims into machine-enforced invariants. Extend `.importlinter` to cover real leaks (schemas→asyncua, application→fastapi).

| # | Fix | File | Severity | Impact |
|---|---|---|---|---|
| 6 | [x] Extend `.importlinter` with forbidden contracts | `.importlinter` | High | Documented layering leaks; `lint-imports` passes 6/6 while leaks exist |

**Implementation:** Added contracts for `i3x_server.schemas` → `asyncua` and `i3x_server.application.services` → `fastapi`. Migrated application-service HTTP failures to `ApplicationServiceError`, retained FastAPI request injection in the dependency boundary, and removed direct asyncua imports from schema modules while retaining generated-structure lookup through already-loaded modules.
**Validation:** [x] `uv run lint-imports` — 8 contracts kept; `uv run ruff check .` and `uv run ruff format --check .` pass; `uv run mypy .` passes; `uv run pytest -q` — 1736 passed, 1 skipped; coverage gates — 90.22% line / 79.70% branch; headless i3X conformance — 56 passed, 0 failed, 2 warnings, 2 skipped; verdict `Full 1.0 Compliance`.
**Commit:** `chore(import-linter): enforce schemas/application layering`.
**Rollback:** Remove contracts if unexpected violations — but goal is to surface leaks.

**Overlap with old Phase 3:** This directly overlaps with old Phase 3 item "Make application layer framework-free + import-linter." Prioritize this.

### [x] Stage 2 — Deduplication / Collapse Duplicate Mapping Layer

**Goal:** Retire unused parallel application mappings and service scaffolding while preserving the active route-owned HTTP contracts.

| # | Fix | File | Severity | Impact |
|---|---|---|---|---|
| 7 | [x] Collapse duplicate mapping layer | `model_query.py`, `object_value.py`, `subscription.py`, `subscription_mapper.py` | High | Unused mappings and service scaffolding duplicated active presentation behavior |

**Implementation:** Deleted the unused `ModelQueryService.get_objects/get_object_types/get_namespace_infos` methods, `ObjectValueService` and its factory/tests, unused `SubscriptionAppService` non-bulk methods, their DTO mappers, and `map_public_sync_batches`. Active v1 bulk value/history behavior remains presentation-owned per ADR 0004; subscription routes use the active per-item service mappings. Removing the dead service also removes its duplicate composition traversals (including the list `pop(0)` history walk). The remaining API traversal (which reports HTTP 206 and enforces request budgets) and infrastructure subscription traversal (which rejects over-budget monitoring) are intentionally separate because their policies differ.
**Validation:** [x] `uv run pytest -q` — 1698 passed, 1 skipped; coverage — 90.11% line / 79.54% branch; Ruff and formatting, Mypy, and `lint-imports` (8 contracts) pass; headless i3X conformance — 56 passed, 0 failed, 2 warnings, 2 skipped; verdict `Full 1.0 Compliance`.
**Commit:** `refactor(application): collapse duplicate mapping layer`.
**Rollback:** Large refactor — revert if conformance fails. Keep ADR-0004 rationale.

### [x] Stage 3 — Concurrency Guards (Cross-Thread Races)

**Goal:** Close the only true cross-thread races. Guard `_event_loop`, `_native_backoff_until_monotonic`, `_close`/`_initiate_shutdown` with locks.

| # | Fix | File | Severity | Impact |
|---|---|---|---|---|
| 8 | [x] Guard event-loop ownership with a thread lock | `service.py`, `registry.py` | Medium | Cross-thread shutdown signaling |
| 9 | [x] Guard `_native_backoff_until_monotonic` with `service._lock` | `monitoring.py` | Medium | Concurrent admissions must retain the furthest cooldown deadline |
| 10 | [x] Guard close state and subscription snapshots | `registry.py`, `monitoring.py` | Low/Medium | Prevent late admission and duplicate teardown; avoid unlocked subscription iteration |

**Implementation:** asyncua notification handlers and the adapter bridge are `async def`; they enqueue directly on the client loop instead of bouncing notifications through thread-safe loop scheduling. A dedicated `threading.Lock` now protects loop ownership only for synchronous shutdown signaling that may arrive from a foreign thread. Backoff reads/writes and close-state transitions/snapshots use `service._lock` in short sections. Cleanup-task creation is loop-confined, so no separate lifecycle thread lock is needed. No lock is held across OPC UA I/O. Shutdown signals the owning loop and no longer iterates the subscription map from the synchronous signal path. Concurrent close callers wait for teardown completion.
**Validation:** [x] Async callback contract and direct-loop enqueue regressions added; `uv run pytest -q` — 1703 passed, 1 skipped; coverage — 90.20% line / 79.59% branch; Ruff and formatting, Mypy, and `lint-imports` (8 contracts) pass; headless i3X conformance — 56 passed, 0 failed, 2 warnings, 2 skipped; verdict `Full 1.0 Compliance`.
**Commit:** `fix(subscriptions): guard event_loop/backoff/closed`.
**Rollback:** Revert if deadlock — subscription lock ordering remains documented (`items.py:169-170, 256-257`); the event-loop thread lock is never held across an await.

**Overlap with old Phase 3:** Related to old Phase 3 item "Module-boundary convention for subscription internals" and "Reduce subscription contention."

### [x] Stage 4 — Performance Fixes (Edge CPU/Memory)

**Goal:** Remove largest CPU burn on Pi/Revolution Pi. Bound memory growth.

| # | Fix | File | Severity | Impact |
|---|---|---|---|---|
| 11 | Replace `updates_after` deque walk with single-pass `reversed()` | `updates.py:263-278` | High/Medium | Near-quadratic per SSE poll |
| 12 | Bound total `browse_tree` stack/visited/output | `browse.py:83-130` | Medium | Unbounded growth on large servers |

**Implementation:** `updates_after` walks the deque with `reversed()` and stops at the acknowledged cursor, avoiding repeated deque indexing. `browse_tree` uses a FIFO deque and a unique discovered-node set capped at 50,000 nodes by default (`I3X_OPCUA_BROWSE_TREE_MAX_NODES`); it deduplicates cycles, bounds queued and returned nodes, and raises instead of silently publishing a partial model when the limit is exceeded.
**Validation:** [x] Regression tests prove deque reads do not index, browse traversal accepts the exact budget, deduplicates a cycle, and rejects an additional unique node. `uv run pytest -q` — 1706 passed, 1 skipped; coverage — 90.19% line / 79.56% branch; Ruff and formatting, Mypy, and `lint-imports` (8 contracts) pass; headless i3X conformance — 56 passed, 0 failed, 2 warnings, 2 skipped; verdict `Full 1.0 Compliance`.
**Commit:** `perf(opcua): bound browse and subscription traversal`.
**Rollback:** Revert if conformance fails — but performance critical for edge.

**Overlap with old Phase 4:** Related to old Phase 4 item "Reduce model memory use."

### [x] Stage 5 — Security / Supply-Chain Fixes

**Goal:** Close supply-chain and secret-handling gaps. Bound bulk-write memory. Harden jaeger. Pin builder tools. Fix deploy.sh.

| # | Fix | File | Severity | Impact | Status |
|---|---|---|---|---|---|
| 13 | Bound total decoded bytes per bulk request + memory limits | `settings.py:76-79`, `docker-compose.yml` | Medium | 500×1 MiB ≈ 512 MB/request; no memory limit; OOM Pi | ✅ Done |
| 14 | Digest-pin jaeger + harden it | `docker-compose.yml:103-114` | Medium | Tag-pinned, no hardening parity | ✅ Done |
| 15 | Pin pip/setuptools + extend Trivy to HIGH + scan both platforms | `Dockerfile:22-24`, `docker.yml:165-174` | Low/Medium | Unpinned builder; CRITICAL-only gate; arm64 unscanned | ✅ Done |
| 16 | Fix deploy.sh backup (chmod 600) + align production vars | `deploy.sh:271-283`, `docs/.env.production.example` | Medium | Backups copy secrets verbatim; multi-instance vars ignored | ✅ Done |
| 17 | Enforce cert generation + automated renewal + drop `--no-check-certificate` | `docs/cert-manager.sh`, `docker-compose.yml:185` | Medium | Manual cert management; healthcheck bypasses validation | ✅ Done |

**Implementation:** Added a 4 MiB default aggregate decoded-ByteString budget per bulk request while retaining the per-item cap and result ordering; bounded gateway/Jaeger memory; digest-pinned and hardened Jaeger; pinned pip/setuptools; added HIGH+CRITICAL Trivy gates for amd64 and arm64; restricted backup permissions; aligned the production example with supported single-instance settings; and configured host Certbot webroot renewal with a deploy hook. The browse-tree node budget is configurable through `I3X_OPCUA_BROWSE_TREE_MAX_NODES` (default 50,000; minimum 1).
**Validation:** Regression tests cover aggregate current and historical writes, budget edge cases, browse configuration, deployment permissions, production environment keys, both Trivy architecture gates, and Certbot/ACME behavior. `uv run pytest -q` — 1724 passed, 1 skipped; coverage — 90.18% line / 79.61% branch; Ruff and formatting, Mypy, `lint-imports` (8 contracts), and `pip-audit` pass (the local project itself is not published on PyPI and is skipped by pip-audit). Compose config validation passes for the main and example stacks; deployment and certificate scripts pass shell syntax checks; headless i3X conformance — 56 passed, 0 failed, 2 warnings, 2 skipped; verdict `Full 1.0 Compliance`. Docker image build/run was not available because Docker Desktop's daemon was stopped.
**Commit:** `183602e` (`fix(security): harden deployment and bulk writes`).
**Rollback:** Revert if deployment fails — but security critical.

**Overlap with old Phase 3:** Related to old Phase 3 item "Kubernetes manifests/Helm."

### Stage 6 — Observability / Parity Fixes

**Goal:** Add observability to swallowed failures. Bring run_tests.py to CI parity. Coverage gate per-file/ratcheted. Tracked tasks.

| # | Fix | File | Severity | Impact | Status |
|---|---|---|---|---|---|
| 18 | Observability to swallowed failures | `common_helpers.py:105-114`, `objecttype_helpers.py:568-571` | Medium | Silent namespace failure indistinguishable | ✅ Done |
| 19 | run_tests.py CI parity | `scripts/run_tests.py:24-32` | Medium | Local "all passed" can coexist with CVE | ✅ Done (non-Docker CI gates; secured conformance remains in CI) |
| 20 | Coverage gate per-file/ratcheted | `scripts/check_coverage.py:51-73` | Medium | Aggregate-only, no ratchet | ✅ Done |
| 21 | `start_tracked_task` for all long-lived tasks | `runtime_setup.py:278, 498, 508, 509, 378` | Low/Medium | Raw create_task bypasses failure reporter | ✅ Done |

**Implementation:** Added sanitized `log_upstream_failure` records while preserving the existing namespace and object-type degradation responses. Routed lifecycle loops and the background object-type refresh through `start_tracked_task`; request-scoped/concurrent model builds and batched reads remain ordinary tasks. Expanded `run_tests.py` to cover Python, frontend, audit, package metadata, and headless conformance gates; its conformance report is written to the system temp directory. The Docker-dependent secured conformance remains in CI. Added reviewed per-module line/branch floors for 109 measured modules; new or removed modules fail until the baseline is deliberately regenerated with `scripts/check_coverage.py --update-baseline`.
**Validation:** `uv run --group dev python scripts/run_tests.py` passes. It includes Ruff/format, Mypy, `lint-imports` (8 contracts), npm lint/check/test/audit/build (7 frontend tests; no vulnerabilities), Python tests — 1737 passed, 1 skipped, pip-audit, package build/metadata, and headless i3X conformance — 56 passed, 0 failed, 2 warnings, 2 skipped; verdict `Full 1.0 Compliance`. Coverage — 90.25% line / 79.65% branch; all 109 per-module floors pass. Regression tests prove sanitized failure logs, tracked-task adoption, runner coverage/fail-fast behavior, and ratchet regression detection.
**Commit:** `fix(observability): complete Stage 6 parity and coverage gates`.
**Rollback:** Revert if tests fail — but observability critical for industrial gateway.

**Overlap with old Phase 4:** Related to old Phase 4 item "Alerts for upstream disconnection/failures."

### Stage 7 — asyncua Regression Tests (Import-Time Assertions)

**Goal:** Import-time regression tests asserting asyncua private attributes exist. Fail fast on version bump.

| # | Fix | File | Severity | Impact |
|---|---|---|---|---|
| 22 | Import-time regression tests for asyncua internals | `tests/test_asyncua_internal_regression.py` (new) | High | asyncua coupling across 5+ points; bump silently breaks recovery |

**Implementation:** Assert `_supervisor_owns_requests`, `is_disconnect_requested`, `_monitored_items`, `_finalize_reconnect`, `subscribe_state`/`next_change`.
**Validation:** Run after asyncua bump — expect failure if attributes don't exist.
**Commit:** `test(deps): assert asyncua internal attributes`.
**Rollback:** Remove if asyncua changes internals — but keep `asyncua==2.2.0` pin.

### Stage 8 — Config / Docs Alignment

**Goal:** Align documented config with what `settings.py` parses. Fix stale README version. Add CHANGELOG.

| # | Fix | File | Severity | Impact |
|---|---|---|---|---|
| 23 | Align production example multi-instance vars | `docs/.env.production.example`, `settings.py:20` | Medium | **Resolved in Stage 5** — production example now uses supported single-instance keys; multi-instance path routing remains in its dedicated example |
| 24 | Fix stale README example version | `README.md:588` | Low | `1.1.0` vs `1.21.0` |
| 25 | Add CHANGELOG.md | (new file) | Low | No changelog to anchor version claims |

**Implementation:** Align `I3X_OPCUA_ENDPOINT_1/_2/_3` with `settings.py:20`. Update README version. Add CHANGELOG.
**Validation:** Regression test. Config aligned; docs current.
**Commit:** `docs(config): align production example`, `docs(readme): update version`, `docs(changelog): add`.
**Rollback:** Revert if docs diverge — but alignment critical.

**Overlap with old Phase 3:** Related to old Phase 3 item ".gitignore additions."

### [x] Stage 9 — Error Classification (Enum vs String-Substring)

**Goal:** Replace string-substring error classification with `UaStatusCodeError.code` enum. Remove `"goodnodata"` from missing-token list.

| # | Fix | File | Severity | Impact | Status |
|---|---|---|---|---|---|
| 26 | Enum-based error classification | `recovery.py:247-252`, `values.py:687-712` | Low/Medium | String-substring misclassifies `GoodData` as "missing" | ✅ Done |

**Implementation:** `is_history_missing_or_unsupported` decides on `UaStatusCodeError.code` (`BadHistoryOperationUnsupported`, `BadNoData`, `BadNoDataAvailable`) and `"goodnodata"` is gone, so a good status carrying no data is no longer a history gap; the wording fallback remains only for errors asyncua raises outside the status-code path. `is_too_many_operations_error` decides on `BadTooManyOperations`, so `BadTooManyMatches`/`BadTooManySessions`/`BadTooManyMonitoredItems` never trigger batch splitting. Codes matched by the previous substring list (`BadNoDataAvailable` via `badnodata`) stay classified as before.
**Validation:** Tests were added first and failed for `GoodNoData` before implementation: status-code and wording classification for both helpers, an unrelated history status that must stay an error instead of empty, and a `BadTooManyOperations` batch split. `uv run pytest -q` — 1743 passed; coverage — 90.58% line / 80.00% branch, all 109 per-module floors pass (values.py 79.95%/68.97%, recovery.py 95.80%/88.24%); Ruff and formatting, Mypy (239 files), `lint-imports` (8 contracts), `pip-audit`, package build/metadata pass; headless i3X conformance — 56 passed, 0 failed, 2 warnings, 2 skipped; verdict `Full 1.0 Compliance`. Frontend gates were not re-run: no frontend file changed.
**Commit:** `d7425f6` (`fix(opcua): classify errors by status code`).
**Rollback:** Revert if asyncua changes error codes — but keep `asyncua==2.2.0` pin.

---

## Summary: Stage Order

| Stage | Focus | Dependencies | Risk | Overlap with old phases |
|---|---|---|---|---|
| **0** | Correctness one-line fixes | None | Low | — |
| **1** | Import-linter enforcement | None | Low | **Phase 3** (direct overlap) |
| **2** | Deduplication / collapse | Stage 0 | Medium | — |
| **3** | Concurrency guards | Stage 2 | Medium | **Phase 3** (related) |
| **4** | Performance fixes | Stage 3 | Medium | **Phase 4** (related) |
| **5** | Security / supply-chain | Stage 4 | Medium | **Phase 3** (related) |
| **6** | Observability / parity | Stage 5 | Low | **Phase 4** (related) |
| **7** | asyncua regression tests | Stage 6 | Low | — |
| **8** | Config / docs alignment | Stage 7 | Low | **Phase 3** (related) |
| **9** | Error classification | Stage 8 | Low | — |

---

## Overlap analysis (old open items vs new stages)

| Old open item | New stage | Overlap type | Priority |
|---|---|---|---|
| Phase 3: "Make application layer framework-free + import-linter" | **Stage 1** | **Direct overlap** | **High — prioritize** |
| Phase 3: "Split GatewayState by ownership" | Related to typed state | Indirect | Medium |
| Phase 3: "Module-boundary convention for subscription internals" | **Stage 3** | Related | Medium |
| Phase 3: "Kubernetes/Helm deployment" | **Stage 5** | Related | Medium |
| Phase 3: "Reduce subscription contention" | **Stage 3** | Related | Medium |
| Phase 3: "Paginate GET /v1/objects" | **POSTPONED** | **Not relevant** | **Drop** |
| Phase 3: "Extend mypy coverage" | Related to type safety | Indirect | Medium |
| Phase 3: ".gitignore additions" | **Stage 8** | Related | Low |
| Phase 4: "Shared/distributed subscription state" | Not covered | Still relevant | High (long-term) |
| Phase 4: "Multi-worker validation" | Not covered | Still relevant | High (long-term) |
| Phase 4: "Reduce model memory use" | **Stage 4** | Related | Medium |
| Phase 4: "Event-driven outbox" | Not covered | Still relevant | Medium |
| Phase 4: "Alerts for disconnection/failures" | **Stage 6** | Related | Medium |

---

## Validation Approach (Per AGENTS.md)

Each stage follows:

1. **REVIEW:** Understand current implementation before changing.
2. **ANALYZE:** Identify functional requirements, edge cases, failure modes.
3. **PLAN:** Create implementation strategy with validation approach.
4. **TEST:** Define expected behavior before implementation. Tests must fail initially.
5. **VERIFY TEST FAILURE:** Prove tests are meaningful.
6. **IMPLEMENT:** Make tests pass with smallest possible change.
7. **VERIFY:** Validate entire repository (pytest, ruff, mypy, import-linter).
8. **SELF-CRITIQUE:** Assume implementation is wrong; identify hidden bugs.
9. **REVIEW:** Senior-level engineering review (correctness, maintainability, architecture, security, performance).
10. **COMMIT:** Commit only if all gates pass.

---

## Rollback Considerations

- **Stage 0:** Independent one-line fixes — revert individual commits.
- **Stage 1:** Import-linter contracts — remove if unexpected violations.
- **Stage 2:** Large refactor — revert if conformance fails.
- **Stage 3:** Lock guards — revert if deadlock occurs.
- **Stage 4:** Performance fixes — revert if conformance fails.
- **Stage 5:** Security fixes — revert if deployment fails.
- **Stage 6:** Observability/parity — revert if tests fail.
- **Stage 7:** asyncua regression tests — remove if asyncua changes internals.
- **Stage 8:** Config/docs alignment — revert if docs diverge.
- **Stage 9:** Error classification — revert if asyncua changes error codes.

---

## Final Notes

- **Keep `asyncua==2.2.0` pin** — recovery.py and conf-test-server/server.py depend on internals.
- **Treat git-history keys as compromised** — SECURITY.md:115-137 declares them withdrawn.
- **Lock ordering is documented** — `items.py:169-170, 256-257`; `monitoring.py:239/248`.
- **Round-trips outside locks** — `monitoring.py:388-394, 370-376`.
- **Tracked-task pattern** — `background_tasks.py:23-36`; registry/metadata consistent.
- **Pagination item postponed** — maintainer decided to postpone (see i3X Spec. 1.0 and/or vNext).

---

*Merged 2026-12-08 from `misc/reviews/REVIEW_2026-11.md` + `misc/reviews/review.md`.*
