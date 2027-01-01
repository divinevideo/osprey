# Divine Osprey Integration

Divine-specific adaptations to [Osprey](https://github.com/roostorg/osprey) for the Divine T&S stack.

## What's Changed

### ClickHouse replaces Druid

Divine runs ClickHouse on GKE (shared with Funnelcake). These adapters replace Osprey's Druid dependency:

| Original (Druid) | Divine (ClickHouse) |
|---|---|
| `KafkaOutputSink` → Kafka → Druid | `ClickHouseOutputSink` → ClickHouse directly |
| `ast_druid_translator.py` (JSON filters) | `ast_clickhouse_translator.py` (SQL WHERE) |
| `druid.py` (pydruid query builder) | `clickhouse.py` (SQL queries) |

### Files

```
divine/
  README.md                     ← this file
  clickhouse-schema/
    001_osprey_events.sql       ← ClickHouse table + materialized views

osprey_worker/src/osprey/
  worker/sinks/sink/
    clickhouse_output_sink.py   ← output sink (batch inserts)
  engine/query_language/
    ast_clickhouse_translator.py ← AST → SQL translator
  worker/ui_api/osprey/lib/
    clickhouse.py               ← query backend (timeseries, topN, scan, groupBy)
  worker/_stdlibplugin/
    sink_register_clickhouse.py ← sink registration with CH support
```

### Configuration

```env
# Enable ClickHouse output sink
OSPREY_CLICKHOUSE_OUTPUT_SINK=true
OSPREY_CLICKHOUSE_HOST=clickhouse.funnelcake.svc.cluster.local
OSPREY_CLICKHOUSE_PORT=8123
OSPREY_CLICKHOUSE_USER=default
OSPREY_CLICKHOUSE_PASSWORD=<from-secret>
OSPREY_CLICKHOUSE_DATABASE=osprey
OSPREY_CLICKHOUSE_TABLE=osprey_events
OSPREY_CLICKHOUSE_BATCH_SIZE=500
```

### Schema

Apply `divine/clickhouse-schema/001_osprey_events.sql` to your ClickHouse instance.
Follows the same pattern as `funnelcake-clickhouse-schema` in divine-iac-coreconfig.

### Production Image Deploy Dispatch

`.github/workflows/build-and-push.yaml` publishes GHCR images on pushes to `main` and, when enabled, dispatches `image-deploy` to `divinevideo/divine-iac-coreconfig` (matching `divine-iac-coreconfig#3860`) after `code-quality.yml`, `divine-integration-tests.yml`, and `integration-tests.yml` pass for the commit.

- **Dispatched stateless workloads:** `osprey-coordinator`, `osprey-divine-worker` (updates both `osprey-workers` and `osprey-ui-api` overlays), and `osprey-nostr-bridge`.
- **Excluded / held workloads:**
  - `osprey-ui` (`divine-iac-coreconfig#1819` — production HTTPRoute exposure hold).
  - `osprey-clickhouse-schema` (`divine-iac-coreconfig#3645` — ClickHouse schema app stays manual-sync only).
  - `osprey-worker` (upstream worker image, not in coreconfig's allowlist) and stateful stacks (`osprey-kafka`, `osprey-postgres`, `osprey-etcd`).
- **Schema-first and stale-rerun guards:**
  - Before dispatching, the `deploy` job checks that every column in `divine/clickhouse-schema/001_osprey_events.sql` is already declared in `divinevideo/divine-iac-coreconfig`'s `k8s/applications/osprey-clickhouse-schema/overlays/production/migrate-replicated.sh` (`divine/scripts/check_coreconfig_schema.py`). Because `ClickHouseOutputSink` discards a batch if any column is missing in production, merge and sync new ClickHouse columns in `divine-iac-coreconfig` **before** merging Osprey worker/rule changes that emit them.
  - Before dispatching, the `deploy` job also verifies that `github.sha` is still the current tip of `refs/heads/main`, so rerunning an older workflow run cannot silently roll production back.
- **Repository prerequisites (fail-closed until configured):**
  1. Share the organization secrets `CORECONFIG_DISPATCH_APP_ID` and `CORECONFIG_DISPATCH_APP_PRIVATE_KEY` with `divinevideo/osprey` (backed by the dispatch GitHub App installed on `divinevideo/divine-iac-coreconfig`).
  2. Set repository variable `AUTO_DEPLOY_PRODUCTION=true` on `divinevideo/osprey`. While unset (or set to values such as `false`), the `deploy` job is skipped. GitHub Actions string comparison in `if:` is case-insensitive, so non-lowercase variants like `TRUE` enter the job and then fail closed in `build-deploy-payload.sh`. If `AUTO_DEPLOY_PRODUCTION=true` is set before the secrets are shared, the `deploy` job fails fast with a clear error message.

## TODO

- [ ] Wire `clickhouse.py` into UI API views (replace `druid.py` imports)
- [ ] Divine-specific UDFs (NIP-86 enforcement, Sightengine, Nostr event parsing)
- [ ] Nostr event SML models (kind 0, 1, 7, 1984, video events)
- [ ] K8s manifests for divine-iac-coreconfig
- [ ] Funnelcake → Kafka bridge (publish Nostr events to Kafka topic)
- [ ] Integration tests with Divine's staging ClickHouse
