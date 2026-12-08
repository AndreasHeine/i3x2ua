# ADR 0004: V1 API Ownership Model

- Status: Accepted
- Date: 2026-07-02

## Context

The original v1 API implementation lived in a single monolithic route module. As the API grew, that structure mixed unrelated concerns:

- HTTP route registration
- request and response contracts
- object and object-type graph helpers
- serialization helpers
- compatibility behavior used by tests

That made the route layer harder to navigate, increased merge pressure, and encouraged route modules to share private helpers implicitly through a single file.

## Decision

Adopt a service-centric orchestration model with presentation-local helper modules.

### Ownership rules

1. Route modules under `i3x_server/api/v1/*_routes.py` own HTTP adaptation only:
- request parsing
- dependency injection
- response shaping
- protocol-specific status handling

2. Application services under `i3x_server/application/services/*` own multi-step workflow orchestration and business-facing behavior.

3. Shared API request/response models and generic bulk-response helpers live in `i3x_server/api/v1/contracts.py`.

4. Presentation-local helper logic that is HTTP-adjacent but not business orchestration lives in focused helper modules:
- `object_helpers.py`
- `objecttype_helpers.py`
- `common_helpers.py`
- `object_value_helpers.py`

5. `i3x_server/api/v1/__init__.py` is the only router aggregator for v1.

6. `i3x_server/api/v1/monolithic.py` becomes a compatibility-oriented module only:
- transitional re-exports
- small compatibility shims still needed by tests or downstream imports
- no new route ownership

## Consequences

Positive:

- lower coupling between unrelated v1 features
- clearer separation between transport adaptation and orchestration
- easier targeted testing for object, object-type, value, and subscription behavior
- smaller future refactor surface for API evolution

Trade-offs:

- more modules to navigate
- temporary compatibility layer remains until tests/imports stop targeting `monolithic.py`
- helper boundaries inside presentation must still be curated to avoid recreating a hidden monolith

## Follow-up

1. Keep moving direct imports away from `monolithic.py` when practical.
2. Prefer adding new shared DTOs to `contracts.py` instead of route modules.
3. Prefer adding new presentation-local helpers to focused helper modules instead of `monolithic.py`.

## Decision update (2026-11-08)

Phase 9.3 applied rule 4 to the value/write/history/metrics cluster that previously lived in
`monolithic.py`. It moved to a new presentation-local helper module, `object_value_helpers.py`,
which is added to the rule 4 list above:

- The write path depends on `write_validation.py` (presentation), so moving it into an application
  service would invert the layering contract (application must not depend on presentation).
- The bulk endpoints own behavior that the application `ObjectValueService` does not implement:
  per-item diagnostics and status classification, HTTP 206 composition-truncation responses, and
  the `GoodNoData` history-range contract. Wiring the routes onto `ObjectValueService` would change
  behavior, so the service stays consciously justified as application-facing scaffolding for
  future endpoint work rather than the current bulk routes.
- `monolithic.py` keeps its role under rule 6 (compatibility module) for the object-type machinery
  that tests still target. Its remaining size above the module guidance threshold is a deliberate
  deferral until test imports stop targeting it.

## Decision update (2026-11-13)

The condition in rule 6 and in the 2026-11-08 update is now met, so `i3x_server/api/v1/monolithic.py`
has been removed rather than kept:

- every direct import and test targets the owning module (`contracts.py`, the feature route modules,
  the helper modules, `config/settings.py`, `domain/utils.py`)
- the helpers that still had no owning home (`_audit_principal`, `_not_implemented`,
  `_namespace_index_from_node_id`) moved to `common_helpers.py`
- the `_`-prefixed re-export chains of domain helpers in `object_helpers.py` are gone; callers import
  `domain.utils` directly, which also removes the wrapper layer tests had to monkeypatch through

Rule 3 and the "tests target source modules, not wrapper re-exports" rule in
`docs/architecture.md` now hold without an exception.

## Decision update (2026-12-08): retire unused value-service scaffolding

The application `ObjectValueService` was not used by any route. The active v1 bulk endpoints
continue to use presentation-local helpers because they own per-item diagnostics, request-wide
composition budgets, HTTP 206 truncation responses, write validation, and the `GoodNoData`
history-range contract. The unused service and its duplicate traversal/VQT implementation have
therefore been removed rather than wired into routes with different semantics.

## Decision update (2026-12-08)

The unused application `ObjectValueService` scaffolding has been retired. No v1 route used it;
the active bulk value/history endpoints remain presentation-owned because their per-item error
classification, request-wide budgets, truncation reporting, and `GoodNoData` range semantics are
specific to the HTTP contract. This preserves the 2026-11-08 layering rationale without retaining
an unreferenced second implementation of those workflows.
