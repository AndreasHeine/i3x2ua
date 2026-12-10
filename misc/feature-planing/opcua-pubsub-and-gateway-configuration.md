# i3x2ua 2.0.0 implementation plan: independent OPC UA PubSub and gateway configuration

**Target release:** i3x2ua **2.0.0**, a major release.  
**Status:** Proposed; implementation has not started.  
**Scope:** i3x2ua gateway, its web UI, deployment configuration and tests.  
**First transport:** OPC UA PubSub UADP over UDP, subscriber only.  
**Future transport:** OPC UA PubSub JSON over MQTT, after [opcua-asyncio PR #2140](https://github.com/FreeOpcUa/opcua-asyncio/pull/2140) is merged and released.

## 1. Outcome and acceptance criteria

The gateway starts its web UI and administration API even if no Client/Server endpoint and no PubSub connection have been configured. There is **no deployment-mode switch**. Client/Server and each PubSub connection are independently configured integrations; zero, one or several may be present.

A user with administrative access can:

1. Open the UI on a fresh installation with no saved configuration file.
2. Add and configure an OPC UA Client/Server integration, a UDP/UADP subscriber, or both.
3. For UDP, observe discoverable traffic, select a candidate where enough information exists, or enter reader settings and metadata manually.
4. Review and save the configuration. The first successful save creates the gateway configuration file.
5. Activate the saved integration without restarting the whole gateway, where the integration supports it, and see an honest status and useful failure message.
6. Browse a PubSub DataSet through the i3X API, read last-known values, and receive updates via the existing i3X subscription interfaces.
7. Restart the gateway and recover the saved integrations and stable i3X element identities.
8. Continue using the UI if an integration is unavailable, the configuration is invalid, or the configuration store cannot be written.

**Scope boundary:** The gateway is a PubSub **subscriber/consumer**, not a DataSet publisher. Do not implement local WriterGroups, DataSetWriters, an outgoing telemetry publisher, or a new event-bus framework. A future discovery probe, if approved, is a subscriber-originated discovery request, not a telemetry publisher.

The first release includes a shared configuration foundation and editable UI for the Client/Server and UDP PubSub integrations. Subscription, MCP, observability and other advanced settings are not automatically made editable merely because the foundation can later support them.

## 2. Current state and architectural constraints

### Repository findings

- `i3x_server/bootstrap/app_factory.py` builds and awaits the Client/Server connection before yielding the FastAPI lifespan. An unavailable configured upstream can prevent the UI from serving.
- `i3x_server/bootstrap/runtime_setup.py` owns current connection, model, subscription and shutdown orchestration. `GatewayState` in `i3x_server/application/state.py` holds the active collaborators.
- `i3x_server/config/settings.py` uses `I3X_*` environment variables, `.env`, a process-level `settings` snapshot and `get_settings()`; it currently has a built-in `opcua.umati.app` endpoint. A migration cannot assume that absence of an environment variable means absence of a connection today.
- `i3x_server/model/builder.py` builds a `BuildResult` by browsing one OPC UA client. `application/services/model_cache.py` publishes snapshots with an atomic sequence-checked swap.
- `i3x_server/api/v1/object_value_routes.py`, application dependencies and parts of the subscription runtime assume an `OpcUaClientProtocol`. PubSub-only operation requires explicit source routing, not synthetic NodeIds sent to the upstream client.
- `i3x_server/infrastructure/subscriptions/` already provides bounded notification fan-out, per-subscription queues, overflow reporting, sync and SSE. Reuse its delivery contract, not its assumption that every source is an OPC UA monitored item.
- `/health` is static liveness. `/ready` in `i3x_server/api/health.py` currently requires a built model and a connected Client/Server upstream; its response fields and reason tokens are existing contracts.
- `frontend/` is a prerendered SvelteKit application served by FastAPI and, in Compose, by nginx. UI pages must function with the current static build and routing setup.
- The gateway itself does not authenticate HTTP clients. The reverse proxy is the documented security boundary (`SECURITY.md`). The sample nginx Basic Auth authenticates users but does not by itself distinguish administrators.
- `docker-compose.yml` runs the application as a non-root user with a read-only filesystem. Existing mounted overrides and certificates are read-only; there is no persistent writable gateway configuration mount.
- `pyproject.toml` pins `asyncua==2.2.0`. Its installed `asyncua.pubsub` includes UDP/UADP readers and discovery message structures, but does not establish a complete automatic discovery-to-reader workflow. `ReaderGroup.handle_msg` matches a configured PublisherId and the DataSetReader maps fields using metadata. Test actual support rather than assuming it.
- `.importlinter` prohibits `asyncua` imports in domain and schema modules. Follow existing layer direction and avoid new frameworks, persistence systems and unnecessary dependencies.

### Important distinction: i3X projection versus OPC UA address space

The production gateway is an OPC UA **client**, not an OPC UA server. The first release creates a gateway-owned i3X model inspired by the subscriber side of [OPC UA Part 14 §9.1](https://reference.opcfoundation.org/specs/OPC-10000-14/9.1). It does not create an OPC UA endpoint or claim that the projection is a conforming Part 14 OPC UA information model.

UaExpert/Prosys browsing of gateway-hosted OPC UA nodes would require a separately designed optional OPC UA server. That is outside the first release and requires a separate approval.

## 3. Intended architecture and ownership

```text
                  Web UI / administrative HTTP API
                              |
                      configuration service
                     /                     \
      persistent gateway config       integration lifecycle
                                            |
       OPC UA Client/Server adapter         |      OPC UA PubSub subscriber
       i3x_server/infrastructure/opcua     |      i3x_server/infrastructure/opcua_pubsub
                     |                      |                |
            upstream model/values           |        normalized DataSets
                     \                      |                /
                      \-------- source routing / model composition
                                             |
                          i3X browse / current values / subscriptions
```

Suggested placement; exact filenames may change after the Phase 0 spike:

- `i3x_server/infrastructure/opcua_pubsub/`: UDP/UADP adapter, input validation at the transport boundary, decoding/normalization and lifecycle-specific transport code.
- `i3x_server/domain/ports/` or `i3x_server/application/ports/`: small transport-neutral DataSet, source and configuration contracts as appropriate. Do not leak asyncua objects.
- `i3x_server/application/services/`: integration lifecycle, configuration management, source routing, candidate discovery policy and atomic model composition.
- `i3x_server/infrastructure/`: bounded last-known-value storage and atomic file persistence behind application-owned interfaces; do not introduce a database.
- `i3x_server/api/`: dedicated administration routes and request/response contracts, excluded from MCP tool discovery by default. These are gateway management endpoints, not additions to the i3X standard API.
- `frontend/src/routes/`: gateway settings and integration onboarding; keep compatible with SvelteKit prerendering and existing CSP handling.
- `i3x_server/bootstrap/`: assemble services, load configuration, start background integration tasks and stop them in reverse order.

Maintain independent source ownership and identifiers. An upstream OPC UA server might already expose its own `PublishSubscribe` object; it remains a browsed upstream object. The gateway's subscriber representation is separate and must not be merged with it merely because names match. **Both roots must use one shared i3X structural mapping for equivalent Part 14 PubSub configurations**, regardless of whether the source is Client/Server browsing or UDP/UADP subscription; see the mandatory parity contract in §4.1.

## 4. i3X PubSub representation

```text
PublishSubscribe                                [gateway-owned i3X root]
├── UDP_Connection_1
│   ├── TransportProfileUri
│   ├── Address
│   │   ├── Url
│   │   └── NetworkInterface
│   ├── Status
│   └── ReaderGroup_1
│       ├── Status
│       └── DataSetReader_1
│           ├── PublisherId                     [typed remote-source filter]
│           ├── WriterGroupId                   [remote-source filter]
│           ├── DataSetWriterId                 [remote-source filter]
│           ├── DataSetMetaData
│           ├── MessageReceiveTimeout
│           ├── Status
│           └── SubscribedDataSet
│               └── SensorData                  [mirror-like i3X object]
│                   ├── SensorId                [composition property]
│                   ├── Temperature             [composition property]
│                   └── Pressure                [composition property]
└── MQTT_Connection_1                           [future, not created in UDP release]
```

- Treat the drawing as a browsing view, not a claim that every edge is an identical i3X relationship. Specify hierarchy, composition and graph planes explicitly. DataSet fields must be composition properties so existing composition-based value/subscription traversal can reach them.
- A DataSetReader selects and decodes received messages; its SubscribedDataSet represents processing. The field object is a mirror-like i3X projection, not an actual OPC UA `SubscribedDataSetMirrorType` instance.
- Use the actual UADP/UDP transport profile URI: `http://opcfoundation.org/UA-Profile/Transport/pubsub-udp-uadp`.
- Separate metadata, live value/quality/timestamp (VQT) and gateway diagnostics. A gateway receive timestamp is not a publisher source timestamp. Do not label custom counters as standard Part 14 diagnostics.
- Define stable gateway-owned element IDs from a versioned encoding of persisted source/connection/reader/field identity. Preserve the UA type of PublisherId and avoid collisions across connections and with real upstream NodeIds. Do not use display names or discovery order as the sole identity.
- Resolve duplicate or missing field IDs and ambiguous source identity explicitly; reject unsafe automatic mapping. Document ID behavior for manual schema edits, publisher changes, rename, delete/recreate and restart.

### 4.1 Mandatory Client/Server–PubSub structural parity

**2.0.0 acceptance criterion:** A `PublishSubscribe` root obtained by browsing an external OPC UA server and the gateway-owned UADP subscriber root must look structurally identical in i3X **when they represent the same subscriber configuration and the same modeled members**. This is a shared model contract, not merely similar display names. An i3X consumer should be able to traverse and interpret either equivalent subtree using the same logic without needing a transport-specific special case.

- Define and version one canonical, Part 14-informed i3X projection for `PublishSubscribe`, connections, ReaderGroups, DataSetReaders, status, SubscribedDataSets, mirror objects and fields, including the supported standard properties. Account for the standard `PublishSubscribe` object's location under the OPC UA `Server` object and configured browse-root selection; do not assume it is directly under `Objects` or is always in the existing default browse scope.
- Audit and reuse the real Client/Server mapping path (`model/builder.py`, `model/reference_graph.py`, `model/node_mapping.py`, `model/mapper.py` and semantic profiles). Use a shared source-neutral mapping contract/path or the smallest shared mapping changes needed so that both sources produce the **same externally observable i3X result**. Do not construct two independently drifting hard-coded trees. Verify how Part 14 reference subtypes such as `HasPubSubConnection`, `HasReaderGroup` and `HasDataSetReader` are classified by the existing reference ancestry logic.
- Compare public i3X browse/query results, not just internal nodes: corresponding object/property kinds, names and qualified names, type/schema semantics, parent/child links, relationship names/directions and hierarchy/composition/graph planes, field types/array metadata, root discovery, traversal depth, and `isComposition`. Include value and subscription traversal for corresponding fields.
- Preserve distinct, stable source-qualified element IDs and actual source provenance. Comparisons normalize only source-specific IDs, real NodeIds, source endpoint/origin, runtime diagnostic counters and live VQT; IDs and UA provenance must remain truthful in actual responses. A synthetic PubSub node must never claim a real upstream UA NodeId or a server-provided capability. Equal shape does not imply shared identity, live values, authorization, write/history support or timestamps.
- Structural equality is required for **equivalent, fully modeled fixture instances**. Real external servers may expose different optional members, publisher-side WriterGroups, methods, extensions, permissions or metadata; preserve actual browse results and do not fabricate local writer components or erase legitimate server content to force equality. Mark unavailable/not-supported capabilities honestly. If an equivalent required member or relationship cannot be represented consistently, fix the shared mapping or treat it as a 2.0.0 blocker—not an undocumented exception.
- Gateway-only discovery and operational diagnostics must not be inserted into the canonical comparison subtree in a way that breaks parity. Expose such additional information through a clearly distinguished gateway diagnostics/management view or an explicitly identified extension outside the standard-equivalent subtree.
- **Differential TDD test:** build an independent Part 14-style OPC UA server fixture with matching connection, reader and mirror metadata; ingest the same configuration through the UADP subscriber adapter. Browse both through the actual i3X API, normalize only the stated source-specific fields, and assert equal canonical subtrees. Exercise direct object browsing, relationship planes, composition recursion, value reads and subscriptions; verify distinct IDs, correct routing and honest unsupported operations. Include optional-member absence, a server containing WriterGroups, metadata differences, and both sources running together. Use an actual fixture/independent golden contract, not expected output generated by the same implementation under test.
- Re-run parity tests for future MQTT/JSON: transport is a connection attribute, not a reason to introduce a different i3X PubSub model. The same condition applies to equivalent standard-defined subtrees.

This requirement aligns the **i3X projections**; it does not turn the gateway into an OPC UA server or assert overall OPC UA Part 14 certification.

## 5. Configuration model and compatibility

### 5.1 Source of truth and precedence

Use one versioned, validated gateway-managed configuration file, initially JSON, in a configured application-owned writable directory. No file is required on first start; opening the UI or canceling onboarding must not create one. The first successful save creates it. Configuration is distinct from discovered candidates and from live values.

Recommended effective precedence, to be finalized with regression tests:

1. Explicit process environment and deployment-controlled settings.
2. Saved gateway configuration.
3. Built-in defaults.

Determine explicit sources correctly: `BaseSettings` currently reads both environment and `.env`, while `settings` and `get_settings()` have different access patterns. Audit every affected setting and define whether `.env` is deployment-controlled and its exact precedence; do not treat a default returned by `Settings` as proof that an endpoint was explicitly configured. The UI shows effective value, origin, editability and whether a restart is required. Saving a shadowed value must not imply it is active.

Keep the file schema versioned, validate unknown/invalid versions, and define migrations before making schema changes. Restrict the UI to server-defined settings and a server-owned path; never accept arbitrary filesystem paths from a browser. Secrets are not returned in reads, placed in URLs or logs, or stored in the general JSON file as plaintext by default.

### 5.2 Existing endpoint migration

The existing built-in demo endpoint conflicts with the desired empty first start. **Proposed intentional change:** no explicitly configured endpoint and no saved endpoint means Client/Server is unconfigured; never silently attempt the demo server merely because the UI is starting.

This is an intentional **2.0.0 breaking change** for installations relying on the implicit default. Do not guess whether a first start is a new installation or an upgrade. Before release:

- Document the 1.x-to-2.0.0 change prominently and provide the exact environment/configuration setting to retain the former endpoint.
- Keep explicit existing `I3X_OPCUA_ENDPOINT`, security and credential settings working, with their documented precedence, unless another change is explicitly approved and documented.
- Test legacy `.env`, environment-driven, saved-file and empty-first-start scenarios.
- Validate the concrete release and migration procedure against representative 1.x installations.

### 5.3 Persistence and concurrency

- Validate the complete candidate and schema version before writing. Write a restrictive-permission temporary file in the same directory, flush and atomically replace the target; handle platform-specific semantics and clean only temporary files created by the operation.
- Serialize save/apply operations. Use a content revision/ETag and conditional update so two browser sessions or an external file edit cannot silently overwrite one another.
- Failed validation or a failed write preserves the last valid file and currently active integrations. An absent, unreadable, invalid or newer-version file must never be automatically overwritten with empty defaults.
- Apply external file changes on restart initially; detect file revision changes before a UI save and return a conflict instead of overwriting them.
- Report save errors such as read-only mount, permission denied, full disk or missing directory; do not expose sensitive paths unnecessarily.
- Configuration storage is separate from runtime state. No background task should silently rewrite a manually maintained configuration.

### 5.4 Save versus apply

For integration changes, use explicit **save then apply** semantics:

1. Validate, check revision and persist the desired configuration atomically.
2. Reconcile only the affected integration. Report `saved` separately from `active`/`error`; do not claim a distributed transaction between disk, sockets and live model.
3. On activation failure keep the desired configuration and a visible error; retain or stop the prior runtime according to a documented per-operation rule, with no silent mixed state. Retry/edit must be possible without restarting the gateway.
4. After a crash/restart the persisted desired state is authoritative and is reconciled again. Ensure partial socket/task startup is cleaned up.
5. Disabling/deleting a reader closes its resources and invalidates or removes its model/value entries according to a documented contract. Unaffected integrations continue serving.

For this release, define live-apply support for integration changes; classify future settings individually as immediate or restart-required. Integration tests must cover failures at every boundary. Support the repository's existing one-worker deployment; reject/document unsupported multi-worker configuration rather than implying cross-process locks or shared runtime state.

## 6. UDP discovery and onboarding behavior

### 6.1 What discovery can and cannot do

- The operator must supply at least a reachable multicast address/port and, when needed, the network interface. A listener cannot discover all multicast groups, ports or VLANs on a plant network merely by joining one group.
- Ordinary UADP messages can reveal identifiers only if their headers contain them. Variant/DataValue encodings may carry types but not meaningful field names; RawData can require metadata before values can be decoded.
- Part 14 defines discovery announcements and probes ([§7.2.4.6.1](https://reference.opcfoundation.org/specs/OPC-10000-14/7.2.4.6.1)) and [DataSet metadata announcements](https://reference.opcfoundation.org/specs/OPC-10000-14/7.2.4.6.4). Availability depends on publisher implementation/configuration, multicast delivery and timing; UDP announcements can be missed.
- The pinned asyncua library's complete support for announcements, correlation, metadata updates, wildcard observation and probes is **unverified**. Phase 0 must test it and record upstream gaps. Discovery must degrade honestly to manual configuration, not delay the entire feature indefinitely.
- Passive discovery is the initial target. Active probes are a separate future opt-in, subject to publisher support, correct scope, rate limits and security review. No telemetry Publisher is introduced.

### 6.2 UI workflow

1. **Select integration and transport:** UDP/UADP initially; MQTT/JSON appears only after it is supported.
2. **Connection:** name/stable ID, URL/port and optional interface. Validate locally; give clear multicast/container-networking guidance.
3. **Observe:** user explicitly starts a short, bounded passive discovery session. Display observed identifiers with types, metadata availability, last seen and reason for missing/unsupported information. Candidates are temporary, not configured readers.
4. **Select or enter:** choose a candidate only if its identity is sufficiently unambiguous; otherwise enter filters and schema manually. Show field order, types, arrays and supported layout parameters. Do not guess names or silently infer a RawData schema.
5. **Review:** present desired settings, source/security limitations and effective overrides; explicitly confirm exposure to i3X.
6. **Save and apply:** create or update the file and reconcile the integration. Distinguish save success from activation success; show retry and remediation.
7. **Verify:** show reader state, metadata, messages/errors/drops, latest received time and a link to browse values when active.

A canceled/timed-out session releases its socket/tasks, does not create a file or expose data, and cannot disrupt existing readers. Define how a temporary observer shares a configured UDP port safely across supported platforms; test port reuse and conflict instead of assuming it works.

### 6.3 Candidate safety and optional future auto-activation

The first release requires explicit user confirmation. PublisherId and source address filters are **not authentication**: unsecured UDP is spoofable. Treat all observed traffic and metadata as untrusted. Automatic creation of readers from arbitrary traffic is out of the first release.

Future opt-in automatic activation requires unambiguous typed identity, validated supported metadata/layout, acceptance policy, resource limits and a defined trust/security model. Missing identity, duplicate identity, conflicting metadata or unsupported security must be visible and must not result in guessed field mappings.

### 6.4 Future MQTT/JSON

After [PR #2140](https://github.com/FreeOpcUa/opcua-asyncio/pull/2140) is merged and released, reevaluate its actual API and update the exact asyncua pin and lock deliberately. Reuse the same configuration, normalized DataSet and i3X model boundary. MQTT onboarding needs broker address, authentication/TLS, topic scope, QoS and potentially retained metadata. Custom topic trees and broker permissions mean wildcard discovery cannot promise complete discovery. Test with a real broker and independent OPC UA stack. Do not depend on an unreleased PR branch in the UDP release.

## 7. Data, quality, lifecycle and resource contracts

- Initial field state is no-data until a valid message has been received. Preserve UA value/type, status/quality and source timestamp when supplied; never invent a source timestamp. Keep gateway receive time separately for diagnostics.
- The feature is read-only for PubSub data. History, writes and actions without a real backing capability must return the appropriate existing contract error rather than being routed to a Client/Server node or claimed as supported.
- Explicitly document supported UADP message types, masks, field encodings, arrays, sizes and security modes. Reject unsupported modes rather than silently accepting unsecured data.
- For delta frames, do not produce a misleading complete snapshot without a valid base. On a detectable sequence gap or metadata mismatch, invalidate/pause according to the supported profile and wait for an appropriate valid key frame/metadata. When sequence information is absent, do not claim that loss is detectable.
- Handle metadata versions and schema updates atomically: verify source correlation and compatibility, preserve field identities only when justified, rebuild indexes/revisions and avoid mixing old schema with new values. Test metadata-before-data, data-before-metadata, version changes and malformed/oversized metadata.
- Bound connections, readers, candidates, fields, message and metadata sizes, queues, task concurrency, discovery time and retained values. Establish bounds **before or at the actual asyncua receive boundary**; a queue after an unbounded task-per-packet path is not sufficient. Make overload and loss visible.
- Preserve the existing subscription system's ordering, queue overflow/sequence gap and acknowledgment semantics. Clearly define whether one received DataSet is delivered atomically or as per-field updates; test the chosen behavior.
- UDP multicast operation depends on interface selection, firewall, VLAN/routing, container network topology and OS-specific socket behavior. Docker port publishing alone must not be advertised as sufficient.

## 8. Independent startup, source routing and health

- Initialize the UI, management/configuration services, subscription runtime and an empty consistent i3X model without awaiting any integration network connection. Start configured integrations as supervised lifecycle tasks; a failed connection must never block the UI.
- Source failures and retries are independently scoped. Restoring/rebuilding one source cannot replace or remove another source's current valid model. Compose per-source immutable snapshots into an atomic published `BuildResult`, preserving revision, indexes, caches, relationship planes and source ownership.
- Route reads, subscriptions, capabilities and source-specific operations by explicit source identity. Mixed-source bulk requests must preserve order and per-item failures; do not turn one failed integration into a whole-request failure where the contract permits per-item outcomes.
- Address all Client/Server-specific dependencies, `/ua` endpoints, model/type/namespace queries, writes/history/actions and MCP tools when no client exists. Return documented appropriate unavailable/unsupported responses instead of 500s. Do not accidentally expose administrative endpoints as MCP tools.
- Keep `/health` as process liveness. Define and document `/ready` for empty configuration, one failed source and partial availability, including HTTP status, existing `model_built`/`upstream_connected` fields and reason-token compatibility. Do not overload readiness to claim data freshness. If an orchestrator removes a not-ready instance from all traffic, ensure operators still have a supported administrative route to onboard or repair it.
- Show per-integration configured/starting/operational/degraded/error/disabled status as gateway states, not as claims of exact Part 14 state-machine conformance unless implemented and tested.
- Client/Server credentials and settings modified by the UI must not leak into logs, API responses, i3X metadata or MCP output. Define secret references/storage and connection-test behavior before enabling secret editing.

## 9. Management API, access control and deployment

- Add a dedicated management router, separate from i3X APIs. Provide minimal operations for effective configuration with origin/revision, validation, conditional save, integration status, apply/retry/disable/delete, and bounded passive discovery. Finalize HTTP contracts and error semantics before implementation; do not expose arbitrary file access or uncontrolled networking.
- Configuration writes and discovery are privileged. The application currently relies on a reverse proxy for authentication; shipped Basic Auth does not provide admin roles. Management must be **disabled by default** unless the deployment explicitly enables it and establishes an administrative authorization boundary. Supply nginx configuration/examples that actually restrict all management operations to administrators, not merely all authenticated users. Document that direct app-port access bypasses the proxy; bind/filter networks appropriately. The UI must clearly show when administration is disabled and how to enable it.
- For browser requests, enforce same-origin/CSRF defenses compatible with the real proxy setup, validate `Origin`/`Host` with a trusted configuration rather than trusting arbitrary forwarded headers, and verify CORS cannot bypass the policy. Limit request sizes and discovery concurrency; avoid arbitrary network scans and unexpected outbound requests.
- Log administrator actions, target integration, outcome and correlation ID without credentials, payloads or sensitive metadata. Never trust a client-supplied identity header unless the established trusted-proxy policy explicitly permits it.
- Add a dedicated persistent writable mount (e.g. `/app/config`) with non-root ownership while keeping the rest of the container read-only. Document initialization and backup, volume ownership, permissions, upgrade, missing/read-only volume and disaster recovery. Do not mount all of `/app` writable.
- Keep confidential values in deployment-managed secrets or explicitly designed secret references. Do not invent a home-grown secret store. Support non-secret Client/Server setup first if secure credential handling has not been approved; do not silently persist plaintext passwords.

## 10. Implementation sequence and TDD deliverables

Each step is a small reviewable change. Follow the repository's `AGENTS.md` loop: review and analyze, write tests first, run them and confirm the expected failure, implement minimally, run checks, self-critique and review. Documentation-only/spike work records evidence rather than pretending tests have been run. Do not change `AGENTS.md`.

### 0. Capability and design spike

- Verify pinned asyncua UADP decoding, metadata, filtering, discovery structures/announcements, multicast joins and cancellation against controlled publishers; inspect per-platform socket behavior and receive-task bounds.
- Map all current `Settings` consumers, source-independent endpoints, i3X error contracts, health/MCP behavior and frontend proxy/static routing.
- Browse and record an independent standard-style `PublishSubscribe` server fixture through the existing Client/Server adapter and i3X API. Establish canonical equivalent subscriber members, relationship classification and a differential parity test oracle before designing the UDP projection.
- Decide the supported initial UADP profile, durable identity encoding, configuration precedence/migration, security boundary, source-composition and readiness contracts. Record unknowns and upstream blockers. Identify necessary upstream asyncua fixes without assuming they exist.
- **Exit:** reproducible evidence, explicit decisions and no claimed universal automatic discovery.

### 1. Configuration foundation

- Tests first: absent file, version validation, explicit env/`.env` precedence, implicit-demo migration, atomic writes, stale revision, external edits, failed disk operations, permissions and secret redaction.
- Implement the minimum versioned config repository and application service. No creation on read; no network effects merely from reading configuration.
- **Exit:** effective settings are explainable and old explicit environment configuration remains supported.

### 2. Empty startup and lifecycle separation

- Tests first: no config, failed initial upstream, saved PubSub only, both sources, partial failures, recovery, cancellation and repeated startup/shutdown.
- Change bootstrap so the UI serves and an empty model is available without awaiting an upstream. Introduce independent supervised integration lifecycles; preserve existing single-source behavior when explicitly configured.
- **Exit:** no-integration startup works; a broken integration cannot block onboarding.

### 3. Source model and operation routing

- Tests first: deterministic IDs, collisions, same-named upstream PubSub root, atomic model refresh, mixed-source bulk operations, unavailable source, composition semantics, existing `/ua`/MCP contracts and unsupported operations. Add the independent fixture/golden differential parity tests in §4.1 and verify they initially fail for the intended missing mapping.
- Add explicit source ownership, independently composed model snapshots, source-aware value/capability routing and subscription registration. Share the canonical PubSub-to-i3X mapping across Client/Server and subscriber sources; keep upstream source IDs stable.
- **Exit:** isolated fake sources demonstrate correct model, reads and streaming; equivalent Client/Server and gateway subscriber fixture subtrees satisfy the complete public structural parity contract.

### 4. Static UDP/UADP subscriber

- Tests first: configuration validation; typed IDs and filters; field metadata; VQT; supported/unsupported encodings; no-data; malformed/oversized inputs; timeout; duplicate/reordered/gapped messages; bounded reception; teardown.
- Add `i3x_server/infrastructure/opcua_pubsub/` and adapt the verified asyncua reader. Map to the transport-neutral contract and bounded store. Do not modify the existing Client/Server adapter to own PubSub transport.
- **Exit:** controlled publisher -> gateway -> i3X browse/current value/sync/SSE works for the documented subset.

### 5. Management API and secure deployment

- Tests first: disabled management, proxy authorization assumptions, CSRF/origin, conditional saves, path restrictions, redaction, audit, apply failures and concurrent modifications.
- Implement narrowly scoped management operations and per-integration reconciliation. Add persistent volume and protected nginx example; verify non-root read-only container behavior.
- **Exit:** a permitted administrator can safely configure integrations; untrusted access cannot mutate or discover them.

### 6. Guided UI and passive discovery

- Tests first: wizard navigation, accessible labels/errors, empty state, unavailable management, validation, manual fallback, cancel/timeout, stale edits, save-versus-apply errors and restart recovery.
- Build the Svelte onboarding flow and, subject to Phase 0 results, a bounded passive discovery view. Where asyncua cannot safely provide discovery, make the limitation clear and deliver manual onboarding; track discovery/upstream work explicitly rather than fabricate it.
- **Exit:** a user can create the first file and bring an explicitly configured UDP subscriber online through the UI. Demonstrate discovery only for the verified supported subset.

### 7. End-to-end hardening and 2.0.0 release

- Set the application distribution version in `pyproject.toml` to `2.0.0` as part of the release change and update `uv.lock` using the project's normal lock workflow. Verify built distribution metadata and version consistency with the release tag and published container image.
- Verify how `.github/workflows/docker.yml` derives `BUILD_VERSION` from a release tag, how the `Dockerfile` writes `server-version.txt`, and how `i3x_server/version.py` reports it; test the actual release/tag convention rather than assuming it is identical to package metadata. Update release-facing documentation and examples as needed.
- The application version `2.0.0` does **not** imply renaming the i3X `/v1` API or changing its specification version. Document and test any separately approved API compatibility changes.
- Add integrated tests for empty start -> UI -> Client/Server or PubSub onboarding -> saved file -> source activation -> i3X values -> restart restoration; also mixed integrations, source outages, malformed config and volume errors.
- Run an independent UADP publisher interoperability scenario and realistic high-rate/bounded-memory tests on a supported deployment/network.
- Update architecture, configuration reference, security, migration, container and operations docs; record exact limitations, backward compatibility changes and rollback.
- **Exit:** all release gates below pass and security/architecture reviews are complete.

### Later: MQTT and optional OPC UA server

- MQTT/JSON: only after upstream merge/release, dependency assessment, broker security design and real-broker/independent-stack interoperability tests.
- Embedded OPC UA server: separate proposal and approval if UaExpert/Prosys must browse gateway-created OPC UA nodes. Specify standard types/references, endpoint, security, lifecycle and conformance subset; do not confuse it with the existing i3X projection.

## 11. Test matrix and release gates

### Automated tests

- **Configuration:** absent/invalid file, migrations, explicit environment and `.env` precedence, defaults, secrets redaction, conditional writes, partial failures, permissions and restart.
- **Lifecycle:** no sources; Client/Server only; PubSub only; combined; failures and recovery independently; activation/deactivation; cleanup and restart. These are test combinations, **not deployment modes**.
- **PubSub:** filtered publishers/writers, exact PublisherId types, missing headers/metadata, metadata timing/version changes, keys/deltas, malformed/oversized input, unsupported security and bounded overload.
- **i3X:** differential parity of equivalent Client/Server-browsed and UADP subscriber `PublishSubscribe` subtrees as defined in §4.1, including public browse/relationship/value/subscription behavior, distinct identities and legitimate optional differences; also empty model, mixed sources, VQT, sync/SSE, drops and source-specific unsupported operations.
- **Management/UI:** privileged access, disabled administration, CSRF, invalid input, discovery cancel, manual fallback, stale revision, configuration conflict, no file before save, clear activation failure and persisted recovery.
- **Deployment:** non-root writable volume with read-only root, wrong ownership, persistent restart, proxy protection and multicast reachability on supported targets.

### Repository validation

- `uv run pytest -q` and `uv run python scripts/check_coverage.py`.
- `uv run ruff check .` and `uv run ruff format --check .`.
- `uv run mypy .` and `uv run lint-imports`.
- `uv build` and the repository's applicable distribution metadata validation.
- In `frontend/`: `npm run lint`, `npm run check`, `npm run test`, `npm run build`, and the applicable dependency audit.
- Run existing real OPC UA/conformance tests and the CI-supported Python versions; document environment-dependent/skipped interoperability tests instead of claiming they passed.
- Review security, architecture, reliability and performance; ensure no unbounded task/queue growth, no unjustified dependencies and no secret leakage.

### 2.0.0 release acceptance

- [ ] Package metadata, lock file, release/tag and container build-version reporting have been verified for the `2.0.0` release; application versioning is not conflated with i3X `/v1`.
- [ ] A 1.x-to-2.0.0 migration guide enumerates intentional breaking changes, configuration precedence, endpoint migration and rollback.
- [ ] UI starts with zero configured integrations and no configuration file.
- [ ] First-run administrator can onboard Client/Server and UDP PubSub independently and recover saved settings after restart.
- [ ] Passive discovery limitations are honest; manual fallback works.
- [ ] Existing explicitly configured Client/Server deployments and i3X contracts pass regression tests; implicit-default migration is approved and documented.
- [ ] PubSub data is discoverable/readable/streamable through i3X with stable IDs, VQT, source routing and bounded resources.
- [ ] Equivalent Client/Server-browsed and UADP subscriber `PublishSubscribe` roots pass the independent public i3X structural parity tests in §4.1, with distinct source identities and no fabricated capabilities; the shared mapping and legitimate optional differences are documented.
- [ ] Failure of one integration does not block the UI or the other integration.
- [ ] Management security, persistent volume behavior, health/readiness and operator recovery are documented and tested.
- [ ] All applicable test, lint, type, architecture, build and review gates pass.

## 12. Rollout and rollback

1. Publish 2.0.0 release notes and a 1.x-to-2.0.0 migration guide, including intentional breaking changes, removal of reliance on the implicit demo endpoint, environment precedence, configuration volume and administration protection.
2. Back up the 1.x deployment settings and any existing configuration before upgrade; validate volume ownership and proxy policy. Record the previous image/package version so it can be restored.
3. Roll out 2.0.0 with no PubSub integrations, confirm UI and existing explicit upstream configuration, then add a controlled publisher on a segmented network.
4. Monitor per-integration state, dropped messages, decoding errors, CPU/memory and model revision behavior.
5. To roll back to 1.x, restore the previous image/package and backed-up 1.x deployment settings. Preserve the 2.0.0 file separately; do not assume 1.x can read it or that a downgrade migrates its settings automatically. Restore the earlier explicit Client/Server endpoint/deployment settings if needed.

## 13. Decisions and blockers to resolve before coding

1. **1.x-to-2.0.0 endpoint migration:** finalize and test the release procedure for installations that relied on the implicit demo endpoint; empty-by-default is an intentional 2.0.0 behavior change.
2. **Administrative authorization:** choose and test the concrete proxy/admin policy and local-development enablement. The existing generic Basic Auth alone is not role separation.
3. **Secrets:** specify safe Client/Server credential/certificate references and UI handling; do not persist plaintext passwords by default. Decide whether this is required for the first release or whether initial UI supports non-secret configurations only.
4. **Readiness:** define exact empty/partial failure behavior and compatibility of `/ready`; ensure the admin UI remains reachable even where readiness controls traffic.
5. **Discovery capability:** verify which publisher messages and metadata are supported by the pinned asyncua version and whether upstream changes are required. Manual onboarding is the required fallback.
6. **Identity and schema evolution:** approve stable ID encoding, collision/ambiguity handling, metadata version transitions and delete/recreate semantics.
7. **Integration reconfiguration:** specify whether an activation failure retains the old live runtime or leaves the changed integration stopped; report persisted desired and actual state separately either way.
