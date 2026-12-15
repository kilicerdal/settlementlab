# V4.5 framework and recovery upgrades

These features ship in **V4.5.0**, in both the financial workbench and independent assurance engine as applicable. [Release, installation and schema-9 upgrade instructions](V4_5.md). Earlier wheels and historical evidence remain unchanged.

## Reusable API contracts

The standalone engine supports GET, POST, PUT, PATCH and DELETE. An empty HTTP 204 response is represented as JSON `null`. Existing exact `assert` mappings and response references remain supported.

A step can add up to 50 declarative `check` rules. Each requires `path`, `op` and `value`. Supported operators are `eq`, `ne`, `contains`, `gte`, `lte`, `length`, `type` and `exists`. Types are `object`, `array`, `string`, `number`, `integer`, `boolean` and `null`. Equality and list membership distinguish booleans from numbers. A missing path only satisfies an explicit `exists: false` check. There is no Python, shell or regex evaluation.

```json
{
  "action": "http",
  "path": "/jobs/${run_id}",
  "status": 200,
  "save": "completed",
  "assert": {"body.state": "READY"},
  "check": [{"path": "body.polls", "op": "gte", "value": 3}],
  "poll": {
    "max_attempts": 5,
    "interval": 0.1,
    "deadline": 3,
    "pending_statuses": [202]
  }
}
```

Polling is explicit and GET-only without a body. It stops on the first response meeting the status and assertion contract, after at most 20 attempts or the declared 0.05–60 second deadline. Intervals are 0.01–5 seconds. Only declared pending HTTP statuses and unmet readiness assertions can trigger another request. Unexpected statuses and transport failures fail immediately. Write requests are never automatically retried. A saved alias is committed only after the complete readiness contract passes. JSON reports and HTML diagnostics retain bounded attempt/status history. Request timeouts are capped by the remaining polling budget; this is not an operating-system hard real-time cancellation guarantee.

The complete JSON pack is validated before any scenario is executed. Invalid later files therefore prevent earlier writes. Authentication applies to the standalone `settlementlab-http-assure` CLI and `JsonClient(auth_headers=...)`; the financial demo retains its existing switchable personas.

## Authentication and diagnostics

CLI credentials come from environment variables, never scenario JSON or literal token flags:

```sh
settlementlab-http-assure --target owned-api --base-url https://your-owned-api.example \
  --scenario-dir your-pack --auth-bearer-env YOUR_API_TOKEN --report-dir artifacts/api-run

# Alternatively: --auth-header X-API-Key --auth-value-env YOUR_API_KEY
```

The variable must be set in your environment. Authentication headers are not recorded. Configured credential values, their URL-encoded forms and common sensitive JSON fields are redacted from response-derived failure diagnostics, including reflected JSON keys. Do not put secrets into scenario titles, IDs or literal assertions; this is not a universal detector for arbitrarily transformed confidential data. Non-loopback authenticated targets require HTTPS; redirects are not followed. Host/framing/cookie/idempotency headers cannot be overridden through authentication configuration.

The application and independent engine still have no required third-party runtime dependency.

## Run the independent asynchronous example

This synthetic API has no SettlementLab imports and does not run a real export job. Its third GET transitions a queued fixture to READY so polling behavior is reproducible.

```sh
# Terminal 1: demo-only token, not a real credential.
export SL_DEMO_API_KEY=synthetic-workflow-demo-token
python -m examples.async_service.server --port 8092

# Terminal 2: set the same demo variable, then use the source engine.
export SL_DEMO_API_KEY=synthetic-workflow-demo-token
PYTHONPATH=src python -m settlementlab.assurance.external_runner \
  --target owned-api --base-url http://127.0.0.1:8092 \
  --scenario-dir examples/scenario_packs/async_workflow \
  --auth-bearer-env SL_DEMO_API_KEY --report-dir artifacts/async-workflow
```

The scenario creates with PUT, queues with PATCH, polls readiness, deletes with 204 and verifies absence with 404. `scripts.verify_assurance_package` runs the same pack through the independently installed engine wheel outside the checkout, alongside healthy/faulty collateral contracts, and checks that reports contain no demo token. This verifies actual packaging and framework reuse.

## Reviewed recovery for blocked position events

A checker can inspect and redrive an eligible BLOCKED event using the existing worker CLI or API. Review records retain the actor, reason, original attempt count and error, exact inspected payload hash and granted retry budget. Attempt counts remain monotonic. Each reviewed retry grants up to eight more deliveries, with a lifetime maximum of 64 attempts. Ordinary automatic delivery remains capped at the initial eight attempts until reviewed.

```sh
python -m settlementlab.position_worker --db YOUR_DATABASE --inspect P-EVENT --actor checker-sam

python -m settlementlab.position_worker --db YOUR_DATABASE --redrive P-EVENT \
  --actor checker-sam --expected-attempts 8 --payload-sha256 HASH_FROM_INSPECTION \
  --request-key UNIQUE_REVIEW_KEY --reason 'Reviewed source and transient observer failure'

python -m settlementlab.position_worker --db YOUR_DATABASE --once
```

The API equivalents are checker-only `GET /api/positions/{event_id}` and `POST /api/positions/{event_id}/redrive`. POST takes only `attempts`, `payload_sha256`, `reason`, with an `Idempotency-Key` header. Persona cookies follow the existing demo session flow. CLI `--actor` selects a freely switchable demo persona, not a verified human identity.

A matching repeated request returns the original stored result even after delivery. Conflicting reuse, stale attempts/hash, active or delivered events, invalid envelopes, wrong source-journal relationships and exhausted lifetime budgets are rejected. Recovery does not edit payloads, replay settlement, change financial approvals or post journal entries. Inbox deduplication and version ordering still protect against uncertain acknowledgment and older events arriving after compensation. Recovery audit nodes appear in investigation timelines and portable exports.

The hash fences the bytes inspected by the checker; it does not authenticate a counterparty or make direct database edits trustworthy. Corrupted payload repair is outside this workflow: invalid events remain blocked. Inspection does not expire leases; ordinary worker processing performs lease expiration. Do not delete events or inbox receipts to force a successful result.

## Schema 9 and rollback

Before opening an existing database with current source, take and verify an online backup. Schema 9 adds the retry limit and recovery audit table transactionally. A populated database built by the actual V4.4.2 source was rehearsed through upgrade: balances/journal rows and blocked-event bytes/status/attempts were preserved, the event recovered under review, a legacy processing claim recovered once, V4.4.2 refused the newer database, and the pre-upgrade backup reopened with the old code.

```sh
PYTHONPATH=src python -m scripts.v42_compatibility \
  --source-release v4.4.2 --output artifacts/schema9-upgrade
```

This rehearsal requires the real `v4.4.2` Git tag. Rollback requires the verified pre-upgrade backup and reconciliation of work accepted after its recovery point. Older releases must not write schema 9.

## Focused CI without dropping correctness gates

Feature branches run the workflow through their PR, avoiding duplicate push-plus-PR runs. Main pushes, version tags and manual dispatches still run the complete correctness matrix. New commits cancel older runs for the same PR; main, tag and manual runs have unique groups and are not canceled by this rule.

Both Python versions, coverage/type/lint checks, all browser regressions, real fresh-checkout startup, recovery, mutation/workload checks, compatibility rehearsals and installed-wheel reuse remain enabled. Only the full captioned video recording moves to version-tag runs or manual dispatch with `record_walkthrough=true`. Ordinary PR/main runs skip that media step while retaining the browser tests.

```sh
gh workflow run assurance.yml --ref main -f record_walkthrough=true
```

No timing speedup is claimed before measuring hosted runs. Trigger/condition behavior follows [GitHub workflow syntax](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax) and [dispatch input semantics](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_dispatch). The separate Thursday Codex maintenance task is unchanged. Website unchanged.
