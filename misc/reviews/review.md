# i3x2ua — Comprehensive Professional Review (v1.21.0)

**Date:** 2026-12-08
**Scope:** FastAPI gateway over OPC UA ("i3X API Gateway"). Python `>=3.14,<3.16`. `asyncua==2.2.0` (deliberately pinned). AGPLv3+. Hexagonal/layered architecture. ~200 Python files. Deployment targets: Raspberry Pi / Revolution Pi / industrial IPCs.

**Method:** Read-only analysis across four parallel review areas (core app code, infrastructure/async, tests/CI/docs, deployment/security), plus direct evidence reads of key files. Every finding cites concrete file paths, line numbers, and code excerpts.

---

## 1. Dimension Scores (1–10)

| Dimension | Score | Rationale |
|---|---|---|
| **Quality** | **7/10** | Disciplined async patterns, typed contracts, documented lock ordering — but dead code, three parallel implementations, and correctness-level bugs (unanchored regex, unguarded `int(str)`) pull it down. |
| **Production readiness** | **7/10** | Genuinely hardened stack (digest pins, fail-closed auth/TLS, two-layer rate limiting, audit logging). But weaknesses concentrate in helper scripts (`deploy.sh`, `cert-manager.sh`), the jaeger companion, bulk-write memory bound, and config footguns. No Critical findings. |
| **Maintainability** | **6/10** | Import contracts and typed state are real strengths, but the application layer carries substantial dead code and divergent semantics that make the "single source of truth" claim false. |
| **Security** | **7/10** | Strong posture (CSP, sanitized request IDs, origin gates, CI-gapped Trivy/pip-audit/CodeQL). But git-history private keys remain recoverable (High), Trivy gates CRITICAL only, and `deploy.sh` backs up secrets verbatim. |
| **Architecture** | **8/10** | Hexagonal layering, composition root, typed `GatewayState`, reverse-order shutdown, documented lock ordering — architecturally sound. But `.importlinter` does not enforce the layering the docs claim (schemas→asyncua, application→fastapi leaks). |

---

## 2. Structure

The repository is a clean, layered package layout (~200 Python files):

- `i3x_server/` — the gateway package: `bootstrap/` (composition root), `api/` (v1 routes + MCP), `application/` (services, state, ports), `domain/` (utils, ports, errors), `infrastructure/` (opcua client/recovery/connection, subscriptions monitoring/registry/updates/streams/items).
- `frontend/` — SvelteKit SPA (4 viewer pages + layout, one test).
- `conf-test-server/` — in-process asyncua server used for conformance and real-server contract tests.
- `tests/` — ~75 flat modules + `tests/features/` (9 feature packages), ~1,256 test functions.
- `docs/` — 14 `.md` + 4 ADRs + 2 example stacks, plus two deployment executables (`cert-manager.sh`, `deploy.sh`) parked among markdown.
- `scripts/` — `check_coverage.py`, `run_tests.py`, cert generation scripts.
- `.github/workflows/` — quality, docker, codeql, dco.
- `i3X/` git submodule carrying `conformance-tests`.

**Verdict:** Structure is coherent and matches the ownership map in `docs/architecture.md:202-208`. The only structural smell is executables living inside `docs/` and the absence of `CHANGELOG.md`, `CODEOWNERS`, `.pre-commit-config.yaml`.

---

## 3. Architecture

The architecture is intentionally hexagonal/layered: `bootstrap > api > application > domain`, with `infrastructure` adapters. `.importlinter` contracts enforce direction and forbid `asyncua` in domain (`domain/ports/opcua.py` is the single source of truth with frozen DTOs `DataValueDTO`, `OpcUaValue` at the adapter boundary).

**Strengths:** Composition root (`bootstrap/app_factory.py`) assembles lifespan in order; typed `GatewayState` (`application/state.py`) replaces stringly-typed `app.state`; reverse-order shutdown + signal chaining (`runtime_setup.py:512-546, 433-488`); explicit lock ordering documented (`items.py:169-170, 256-257`; `monitoring.py:239/248`); round-trips deliberately run outside locks.

**Weakness:** The documented layering leaks. `docs/architecture.md:30` places `model/*, schemas/*` inside domain and forbids framework runtime primitives, but `.importlinter` only guards `i3x_server.domain` and `application.services.model_query`. The real violations sit outside both contracts:

- `i3x_server/schemas/objecttype_schema.py:19` — `from asyncua import ua`
- `i3x_server/schemas/opcua_value.py:12` — `from asyncua.ua.status_codes import StatusCodes`
- `i3x_server/application/services/subscription.py:16` — `from fastapi import HTTPException, Request`
- `i3x_server/application/state.py:24` — `from fastapi import FastAPI, Request`

`lint-imports` passes 6/6 contracts while the documented layering leaks. This is the single highest-value architectural fix: convert a documented claim into a machine-enforced invariant.

---

## 4. Code Quality

The presentation layer (`api/v1/`) is careful and well-documented — status-code-based error classification (`object_value_helpers.py:108-163`), admission bounds everywhere (bulk caps `contracts.py:62` `MAX_BULK_ITEMS=500`, depth caps, history range, SSE/session caps, base64 decode limits checked *before* decode).

**The application layer is the weak point.** It imports FastAPI it claims to be framework-agnostic (`application/services/subscription.py:16`, `object_value.py:15`, `dependencies.py`), duplicates presentation logic with divergent semantics, and carries substantial dead code:

- **Three parallel implementations of the same functionality** (routes vs application services vs tests):
  - `model_query.py:246-266` `_to_object_instance` vs `api/v1/object_helpers.py:457-489` — divergent `typeElementId`, `isComposition`, `isExtended`, metadata semantics.
  - `model_query.py:143-145` vs `object_helpers.py:95-137` — two different object-type element-ID generation schemes.
  - Two `VQT` classes: `contracts.py:309-313` (Pydantic) and `object_value.py:34-47` (plain class).
  - Duplicated composition traversal exists three times (`object_value_helpers.py:552-614`, `object_value.py:314-347`, `object_value.py:349-389`), the latter two using `list.pop(0)` (O(n) per pop) and dropping truncation semantics.

- **Dead production code:** `ObjectValueService` instantiated only in tests; `ModelQueryService.get_objects/get_object_types/get_namespace_infos` used only in tests; `SubscriptionAppService.delete_subscriptions/list_subscriptions` non-bulk variants unused; `map_public_sync_batches` unused. `dependencies.py` advertises dependency factories no route consumes.

**Verdict:** Heavy presentation-local modules justified by ADR-0004, but the application services that were supposed to hold business logic are either dead or divergent. `contracts.py` (725 lines) + `object_helpers.py` (593) + `object_value_helpers.py` (711) + `objecttype_type_resolution.py` (502) are heavy, and four copies of the `HasParent/HasChildren/HasComponent/ComponentOf` table exist.

---

## 5. Python Best Practices

**Strengths:** Disciplined, deliberate async patterns rare in FastAPI codebases — `asyncio.gather(..., strict=True)` alignment guarantees (`object_value_helpers.py:247,261,271,378`; `objecttype_helpers.py:294`), `await asyncio.sleep(0)` chunking (`object_routes.py:133`), `asyncio.timeout` + `request.is_disconnected()` (`api/mcp/router.py:135-141`), `asyncio.shield` in stream `finally` (`application/services/subscription.py:400-401`), bounded semaphore for write concurrency (`object_value_helpers.py:277`). Status-code-based error classification instead of matching exception text.

**Weaknesses:**
- `assert` in production path (`infrastructure/opcua/values.py:447-448`) — stripped under `python -O`, guard vanishes.
- Raw `asyncio.create_task` for model/preload/retry tasks (`bootstrap/runtime_setup.py:278, 498, 508, 509, 378`) bypasses the tracked-task failure reporter (`background_tasks.py:23-36`).
- `BaseException` re-raise inside HTTP handlers (`object_value_helpers.py:284, 299, 357`) bypasses FastAPI's exception pipeline.
- Import-time settings snapshot frozen as module constants (`objecttype_runtime_flags.py:13-15`) — silent staleness trap for edge deployments.

---

## 6. Type Safety

**Strengths:** Typed `GatewayState` replaces stringly-typed `app.state`; frozen DTOs (`DataValueDTO`, `OpcUaValue`) at adapter boundary; `Quality`/`SecurityMode` `StrEnum`; typed contracts with deliberate validators (`extra="forbid"` on request models, `ClientId` trimming `contracts.py:41-56`, null/quality consistency validators, RFC 3339 regexes); domain purity (`domain/utils.py`, `domain/ports/opcua.py` framework-agnostic).

**Weaknesses:**
- `application/state.py:171` — `app.state = cast(State, state)` is the load-bearing lie: `State` is dict-backed, `GatewayState` is a `@dataclass`; the `cast` makes mypy accept it but dict semantics break silently. `gateway_state(target: FastAPI | Request | Any)` accepting `Any` test doubles makes type safety nominal, not real.
- Defensive `getattr` on declared Protocol methods (`health.py:52`, `ua.py:105`, `metrics.py:61`, `model_query.py:297`) masks protocol violations as "unavailable" instead of surfacing them, contradicting the `state.py` docstring rationale.
- Two `VQT` classes with duplicated `_vqt_from_data_value` logic and deliberately different encoding behavior.

---

## 7. Dependencies

`uv.lock` is frozen-synced everywhere (`quality.yml:84,108,186,233,273,309,357`). `asyncua==2.2.0` is deliberately pinned with written justification tied to internals in `recovery.py`/`conf-test-server/server.py` (`renovate.json:48-59` disables major/minor bumps, keeps patches CI-gated). FastAPI `0.165.2`, pydantic `2.14.4`, uvicorn `>=0.55,<0.56`.

**Weaknesses:**
- Builder-stage `pip install --upgrade pip setuptools` (`Dockerfile:22-24`) — no version pin; build toolchain floats.
- Jaeger image `jaegertracing/all-in-one:1.76.0` (`docker-compose.yml:103-114`) — tag, not digest (can be re-tagged upstream); no hardening parity.
- Stale Renovate `python-versions` rule (`renovate.json:20-26`) — `matchCurrentValue: "3.13"` but workflows now pin 3.14/3.15; the rule is inert dead text.
- Committed plaintext CI credentials (`quality.yml:392-393` — `NGINX_BASIC_AUTH_USER=ci-user`, `NGINX_BASIC_AUTH_PASSWORD=ci-runner-local`).

---

## 8. Security

**Genuinely hardened stack for the two shipped services:**

- Container hardening: `read_only: true`, tmpfs `noexec,nosuid`, `cap_drop: ALL`, `no-new-privileges:true`, `pids_limit` (gateway 256, nginx 128 + targeted `cap_add` for privileged ports).
- Fail-closed auth/TLS: `nginx/entrypoint.sh:59-62` exits when auth unset; `:219-224` exits when cert/key missing; `htpasswd -cbB` (bcrypt).
- Rate limiting at two edges, keyed correctly (`nginx.conf:56-61` on `$binary_remote_addr`, never on forwarded-for; `http_rate_limit.py:28-31,106-109` sliding window, bounded 10k LRU client-key set).
- Secret handling: `.env`/`certs/` git-ignored; `.dockerignore` excludes `certs/` and `.env`; sample key bundles declared **withdrawn** (`SECURITY.md:115-137`); `tests/test_no_committed_key_material.py` enforces.
- Supply chain: digest-pinned base images, Trivy scan before publish + CRITICAL exit-code gate + SARIF, pip-audit on frozen lock, npm audit, CodeQL covering python/JS/actions.
- App-side: SSRF config-only (never request-driven), path traversal via `StaticFiles` + nginx normalization, injection sanitized at both edges (request-id regex map + app pattern), auth bypass gated (MCP origin gate covers all helper routes), CSP hashed inline scripts.

**Findings (severity):**

| ID | Severity | Finding | Evidence |
|---|---|---|---|
| F1 | **High** | Private keys remain recoverable in public git history | `commit 2c94af0` removed keys from HEAD but commit message states "the keys stay reachable in git history"; repo is public, old TLS private key and OPC UA client key are extractable |
| F2 | **Medium** | `deploy.sh` backups copy `.env` verbatim | `deploy.sh:271-283` comment claims "without secrets visible" but copies entire file including `NGINX_BASIC_AUTH_PASSWORD`; `deploy.sh:113-115` exports secrets into shell env; `deploy.sh:235` passes credentials via `curl -u` |
| F3 | **Medium** | Bulk-write decode pressure on edge devices | 500 items × 1 MiB ≈ 512 MB per request (`settings.py:76-79`, `nginx.conf:66`); compose sets **no memory limit**; one bulk write can OOM a Raspberry Pi |
| F4 | **Medium** | x-principal header trust trap vs shipped proxy | `settings.py:92-95` defaults False (good), but shipped nginx never sets `X-Principal`; operator setting `I3X_TRUST_PRINCIPAL_HEADER=1` lets any caller forge audit identity |
| F5 | **Medium** | Production example multi-instance vars silently ignored | `docs/.env.production.example` defines `I3X_OPCUA_ENDPOINT_1/_2/_3` but `settings.py:20` reads single `I3X_OPCUA_ENDPOINT` with `extra="ignore"` |
| F6 | **Medium** | Docker-run quickstart exposes unauthenticated API | `.env:67-68` binds `0.0.0.0:8000` with no auth/TLS while `I3X_ENABLE_WRITES=1` |
| F7 | **Medium** | nginx HTTP-only entrypoint serves plaintext auth | `entrypoint.sh:270-300` HTTP server block still applies `auth_block` when HTTPS disabled |
| F8 | **Medium** | Jaeger lacks hardening parity, tag-pinned | `docker-compose.yml:103-114` — no `read_only`, `cap_drop`, `pids_limit`, `security_opt`, `tmpfs` |
| F9 | **Medium** | Certificate management manual only, no automated renewal | `docs/cert-manager.sh:204-223` manual copy; healthcheck uses `wget --no-check-certificate` |
| F10 | **Medium** | Trivy gates CRITICAL only; HIGH/MEDIUM publish anyway | `docker.yml:165-174` fail-on-CRITICAL gate; HIGH/MEDIUM reported via SARIF but don't block publish |
| F11 | **Low** | Unpinned pip/setuptools in builder stage | `Dockerfile:22-24` no version pin |
| F12 | **Low** | Wildcard CORS in local `.env` | `.env:70` `I3X_CORS_ALLOWED_ORIGINS=["*"]` |
| F13 | **Low** | No explicit `ssl_ciphers` list | `entrypoint.sh:243-244` |
| F14 | **Low** | compose registry tag `:master` floats intentionally | `docker-compose.yml:10` commented |
| F15 | **Low** | npm audit gated at high only | `frontend/package.json:13` |

---

## 9. Reliability

**Strengths:** Bounded resources everywhere (`_max_updates_per_subscription` 10000, `mcp_sse_queue_max_size` 64, `MCP_MAX_TRANSPORT_SESSIONS` 200 + 900s idle TTL, mapping budgets reject instead of truncate); deterministic failure paths (`_gather_cancelled_on_failure` `browse.py:350-366`, `_wait_for_updates` `streams.py:118-126`); tracked background tasks (`background_tasks.py:23-36`); reverse-order shutdown + signal chaining; degraded-startup supervisor (`_retry_opcua_connect` `runtime_setup.py:341-379`); stale-served metadata refresh (`metadata_cache.py:104-119`); mutations never replayed (`values.py:467, 525, 709` — critical for industrial process integrity); loss observable (overflow drops as sequence gaps, MCP slow consumers closed).

**Weaknesses:**

| ID | Severity | Finding | Evidence |
|---|---|---|---|
| F1 | **High** | asyncua private-internal coupling across 5+ integration points | `recovery.py:17,139,141,144-188`; `client.py:791`; `connection.py:163,153,156` — version bump silently breaks reconnect/subscription recreation/state mirroring |
| F2 | **High/Medium** | `updates_after` near-quadratic deque walk | `updates.py:263-278` — `deque[index]` middle access is O(n); walking saturated 10000-entry buffer is near-quadratic per SSE poll |
| F3 | **Medium** | Unsynchronized `_native_backoff_until_monotonic` write | `monitoring.py:196,213` — lost update across awaits |
| F4 | **Medium** | `_event_loop` cross-thread assignment race | `updates.py:147-218`, `registry.py:29-35` — TOCTOU on `is_closed()` |
| F5 | **Low/Medium** | `_close` sets `_closed=True` outside lock | `registry.py:130-167` |
| F6 | **Medium** | Unbounded `browse_tree` stack/visited growth | `browse.py:83-130` |
| F7 | **Low** | `assert` in production path | `values.py:447-448` — stripped under `python -O` |
| F8 | **Low/Medium** | String-substring error classification fragility | `recovery.py:247-249`, `values.py:687-699` — `GoodData` misclassified as "missing" |
| F9 | **Low/Medium** | Untracked raw tasks vs tracked background tasks | `runtime_setup.py:278,498,508,509,378` |
| F10 | **Low** | MCP legacy session map without lock | `jsonrpc.py:88,111-116`, `router.py:173` — contained by single-thread |
| F11 | **Low/Medium** | `_shared_polling_loop` fan-out without per-node error isolation | `monitoring.py:605-609` |
| F12 | **Low** | `watch_connection_state`/`reconnect_handler_loop` await without timeout | `connection.py:150-199` |

---

## 10. Logging

nginx logs every request including successful ones (`nginx.conf:33-38`) with upstream timing and request id — matches `SECURITY.md:112` promise. App logs properly in some places (`_raise_opcua_error` `common_helpers.py:88-92`, `router.py:284`).

**Weakness:** Silent upstream failure swallowing with no log in three places:

- `common_helpers.py:105-114` `_fetch_namespace_infos` — `except Exception: return []`, used by every subscription route; namespace-read failure silently produces unexpanded element IDs with zero observability.
- `objecttype_helpers.py:568-571` — `except Exception:` sets empty dicts and `mark_not_cacheable(request)` with no `logger` call, despite module defining a `logger` (:65).
- `jsonrpc.py`/`router.py` do log, so the v1 silence is anomalous.

Operators cannot distinguish "server has no namespaces" from "namespace read failed".

---

## 11. Performance

**Strengths:** Bounded resources, admission caps, round-trips outside locks, bounded semaphore for write concurrency.

**Weaknesses:**
- `updates_after` near-quadratic deque walk (F2) — biggest CPU burn on a hot subscription.
- Unbounded `browse_tree` memory growth (F6).
- Bulk-write decode pressure: 500×1 MiB ≈ 512 MB per request, no memory limit (F3).
- `list.pop(0)` O(n) per pop in duplicated traversal copies.

---

## 12. Concurrency

**Strengths:** Explicit lock ordering documented (registry → state; admission → registry); round-trips outside locks; tracked-task pattern consistent across registry/metadata.

**Weaknesses:**
- Unsynchronized `_event_loop` / `_native_backoff_until_monotonic` cross-thread races (F3, F4) — the only true cross-thread races.
- `_close` / `_initiate_shutdown` outside lock (F5).
- MCP session map without lock (F10, contained).
- Fan-out without error isolation (F11).

---

## 13. Configuration

`Settings` with `I3X_` env prefix, validator-based config, cached `get_settings()`. Browse roots config-validated (`settings.py:140-169` — numeric ids bounded to `0xFFFFFFFF`, UUID/base64 `validate=True`, control chars rejected).

**Weaknesses:**
- Import-time settings snapshot in runtime flags (`objecttype_runtime_flags.py:13-15`) — staleness trap.
- Production example multi-instance vars silently ignored (F5).
- x-principal guidance mismatch vs shipped proxy (F4).
- docker-run quickstart unauthenticated (F6).
- Sticky validator failure in `WriteValueValidator` (`write_validation.py:73-81`).

---

## 14. Testing

~1,256 test functions across ~75 modules, split so feature behavior lives in `tests/features/<feature>/` and service/adapter behavior in flat modules — matching ownership map. `tests/conftest.py:209-224` builds clients via `monkeypatch.setenv` + `create_app()` + `TestClient`, env mutations restored even when startup raises. Coverage gating single source of truth (`scripts/check_coverage.py:27-28` — 85/75), called by both CI and local runner; measured 0.9023/0.7968 passes both. Meta-tests standout (`test_workflow_hardening.py`, `test_ci_comments_are_current.py`, `test_docker_images_are_pinned.py`, `test_no_committed_key_material.py`). Real-server contract tests (`tests/test_opcua_real_server_contract.py`) close the omitted-adapter gap.

**Weaknesses:**
- Frontend test coverage minimal — only `frontend/src/lib/format.test.js`; viewer pages have zero tests.
- Coverage gate aggregate-only and static — no per-file/per-module gate, no ratchet; `quality.yml:201` `fail_ci_if_error: false` makes Codecov upload failure invisible.
- Local runner parity narrower than CI — `run_tests.py:24-32` lacks pip-audit, frontend gates, conformance, package metadata.

---

## 15. CI/CD

Unusually complete for a project this size. `quality.yml` gates: ruff + format, strict mypy, import-linter, pytest on 3.14/3.15 matrix, pip-audit on frozen lock, npm lint/check/test/audit, package build + metadata validation, headless i3X conformance requiring "Full 1.0 Compliance", and secured conformance through real nginx image with TLS + Basic Auth + 401 assertions. `docker.yml` scans with Trivy before pushing + fails on CRITICAL. CodeQL covers python/JS/Actions. Every `uses:` SHA-pinned.

**Weaknesses:**
- Trivy scans one platform (`linux/amd64` only) but published image is two (`linux/amd64,linux/arm64/v8`) — arm64 variant ships unscanned.
- Stale Renovate `python-versions` rule (3.13 vs 3.14/3.15).
- Committed plaintext CI credentials.
- `dco.yml` misses `merge_group` (only `pull_request`/`push`).

---

## 16. Documentation

`docs/architecture.md` hexagonal diagram + module ownership; `README.md` architecture diagrams; `SECURITY.md`; `CONTRIBUTING.md`; docs inventory (14 `.md` + 4 ADRs + 2 example stacks). Meta-tests verify CI/docs claims against files they describe.

**Weaknesses:**
- Stale README example version (`README.md:588` `1.1.0` vs `pyproject.toml:2` `1.21.0`); no CHANGELOG.
- Import-linter does not enforce documented layering.
- Executables inside `docs/` (`cert-manager.sh`, `deploy.sh`); nothing type/lints shell scripts there.
- Missing repo hygiene files (CHANGELOG, CODEOWNERS, pre-commit).

---

## 17. Production Readiness

Genuinely hardened for the two shipped services. No Critical findings. Closest is F1 (git-history keys), already mitigated by explicit revocation. Weaknesses concentrate in helper scripts, jaeger companion, bulk-write memory bound, and documented-but-unmatched config guidance.

---

## 18. Technical Debt Register

| Item | Severity | Status |
|---|---|---|
| Three parallel implementations (routes vs services vs tests) | High | Unaddressed |
| Dead code (`ObjectValueService`, `ModelQueryService` methods, `SubscriptionAppService` non-bulk, `map_public_sync_batches`) | High | Unaddressed |
| Duplicated composition traversal (three copies, `list.pop(0)`) | Medium | Unaddressed |
| Import-linter gaps (schemas→asyncua, application→fastapi) | High | Unaddressed |
| Coverage gate aggregate-only/static, no ratchet | Medium | Unaddressed |
| Frontend minimal tests | Medium | Unaddressed |
| Local runner parity gap | Medium | Unaddressed |
| asyncua private-internal coupling | High | Unaddressed |
| Unsynchronized cross-thread races | Medium | Unaddressed |
| Bulk-write memory unbounded, no compose memory limit | Medium | Unaddressed |
| Stale Renovate rule, committed CI credentials | Medium/Low | Unaddressed |

---

## 19. Modernization

Python `>=3.14,<3.16` (modern), asyncua pinned, FastAPI/pydantic current, digest-pinned images, SHA-pinned actions, CodeQL. But: no CHANGELOG, stale docs version, `assert` in production, untracked raw tasks.

---

## 20. Final Recommendations (prioritized, with severity)

### Critical-priority correctness fixes (one-line, real behavior impact)

1. **Anchor `namespace_uri_for_node_id` regex** (`domain/utils.py:66` → `re.match`) — unanchored `re.search` mis-resolves namespace URIs across object_helpers, model_query, type-resolution paths.
2. **Guard `int(str(raw_code))`** in `_error_detail_from_payload` (`common_helpers.py:157-158`) against non-numeric payloads — unhandled 500 from error-mapping path.
3. **Drop `if self.request:` conditional** in `subscription.py:173-180/213-220` so empty clientIds always fail.
4. **Replace `isinstance(..., int)` + `or 0`** with explicit `None` checks in `iter_stream_events` (`subscription.py:352,377`) — `bool` accepted as `int`, `None`/`0` conflated.
5. **Replace `assert` with explicit raises** in `values.py:447-448` — guard vanishes under `python -O`.

### High-value architectural fixes

6. **Extend `.importlinter` to real leaks** — add forbidden contracts for `i3x_server.schemas` → `asyncua` and `i3x_server.application.services` → `fastapi`, mirroring `.importlinter:22-28, :46-52`. Converts documented claim into machine-enforced invariant.
7. **Collapse duplicate mapping layer** — delete dead `ModelQueryService.get_objects/get_object_types/get_namespace_infos`, `ObjectValueService` traversal/VQT helpers, `SubscriptionAppService` non-bulk variants; unify `_to_object_instance`/`_element_id_from_node_id` so element IDs and metadata come from one implementation. Removes F1/F2/F3 in one stroke.
8. **Guard `_event_loop` and `_native_backoff_until_monotonic` with `service._lock`** — close cross-thread races; perform read+write in same critical section; close `is_closed()` TOCTOU by re-checking after acquiring guard. Highest-value fix for deterministic behavior on embedded hardware.
9. **Replace `updates_after` deque walk with single-pass `reversed()` iteration** — removes largest CPU burn on Raspberry Pi/Revolution Pi.
10. **Add import-time regression tests asserting each asyncua private attribute exists** (`_supervisor_owns_requests`, `is_disconnect_requested`, `_monitored_items`, `_finalize_reconnect`, `subscribe_state`/`next_change`) — fail fast on version bump instead of silently breaking recovery.

### Security/supply-chain fixes

11. **Bound total decoded bytes per bulk request + add memory limits** — cap aggregate decoded payload (not just per-item, `settings.py:79`) so 500×1 MiB can't allocate ~512 MB per request; add `mem_limit` to compose and jaeger.
12. **Digest-pin jaeger image + harden it** (`docker-compose.yml:106`) — same read_only/cap_drop/pids_limit/no-new-privileges as other services.
13. **Pin pip/setuptools in builder stage** (`Dockerfile:22-24`) and extend Trivy gate to HIGH (`docker.yml:165-174`) before publish; scan both platforms (arm64).
14. **Fix `deploy.sh` backup** — chmod 600, don't copy secrets verbatim (`deploy.sh:281`); align production example multi-instance vars with what `settings.py` parses.
15. **Enforce per-environment certificate generation + automated renewal** — treat git-history keys as compromised, add certbot/ACME renewal path, drop `--no-check-certificate` from nginx healthcheck.

### Observability/parity fixes

16. **Add observability to every swallowed failure** — `_fetch_namespace_infos` (`common_helpers.py:105-114`) and `_get_object_endpoint_context` (`objecttype_helpers.py:568-571`) must call `log_upstream_failure` instead of returning `[]`/`{}` silently.
17. **Bring `scripts/run_tests.py` to CI parity** — add pip-audit, frontend gates, headless conformance to `COMMANDS`, or document the gap.
18. **Make coverage gate per-file and ratcheted** — report per-module rates so regressions are attributable.
19. **Use `start_tracked_task` for all long-lived tasks** (`runtime_setup.py:278,498,508,509,378`) matching registry/metadata pattern.
20. **Replace string-substring error classification with `UaStatusCodeError.code` enum** (`recovery.py:247-249`, `values.py:687-699`) — remove `"goodnodata"` from missing-token list.

---

## Verdict

**Proceed.** The presentation layer is careful and well-documented; the architecture is genuinely hexagonal and disciplined about locks, bounded resources, and observable loss. The application layer is the weak point — it imports FastAPI it claims to be framework-agnostic, duplicates presentation logic with divergent semantics, and carries substantial dead code. No Critical findings; the closest is git-history private keys, already mitigated by explicit revocation.

The three highest-value focused fixes are: (1) guard the cross-thread races, (2) replace the near-quadratic `updates_after` walk, (3) add import-time regression tests for asyncua private attributes. Everything else is incremental.

---

*Generated 2026-12-08 from four parallel read-only review sessions plus direct evidence reads.*