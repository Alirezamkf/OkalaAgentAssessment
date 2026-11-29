# Scheduled retention worker (Issue #193)

The retention worker is a standalone process. It does not run in FastAPI startup
and does not introduce a scheduler platform. It polls on an interval, processes
a bounded batch of eligible exams, and shuts down cooperatively on SIGTERM or
SIGINT.

```bash
cd backend
python -m app.worker.retention_worker
```

In Docker Compose, the `retention-worker` service builds the existing backend
image and runs the same command. It is present in both `docker-compose.yml` and
`docker-compose.prod.yml`, and is disabled by default.

The worker is disabled by default. When disabled, it exits successfully with
code 0 and remains stopped. Both Compose files therefore use `restart: "no"`
for this service, so a disabled worker is not restarted repeatedly. Other
services keep their existing restart policies. Operators must explicitly start
the worker after the required configuration and DD-14 business approval
prerequisites have been satisfied.

## Policy boundary

The PRD's 90-day retention period (DD-14) is an assumption requiring business
approval. The worker never presents it as approved policy. Destructive
processing requires all of these explicit settings:

| Variable | Default | Meaning |
| --- | --- | --- |
| `RETENTION_WORKER_ENABLED` | `false` | Master switch. Disabled means no discovery, no claims, no deletion. |
| `RETENTION_WORKER_POLL_INTERVAL_SECONDS` | `60` | Delay between polls. Must be a positive number. |
| `RETENTION_WORKER_BATCH_SIZE` | `10` | Maximum exams claimed per poll. Must be a positive integer. |
| `RETENTION_WORKER_LEASE_SECONDS` | `300` | Lease passed to the Issue #192 claim API. Must be a positive integer. |
| `RETENTION_DAYS` | `90` | Retention window owned by Issue #190. The worker never reads it directly. |
| `RETENTION_PURGE_ENABLED` | `false` | Issue #191 fail-closed purge gate. |
| `RETENTION_POLICY_APPROVED` | `false` | Issue #191 policy-approval gate. Setting it is a technical precondition, not business approval. |
| `RETENTION_STORAGE_FACTORY` | empty | Dotted import path to a zero-argument `ObjectStorage` factory. Required when enabled. |
| `LOG_LEVEL` | `INFO` | Standard Python logging level. |

Invalid values fail at startup with exit code 2. No secret values are logged.

## Governance gap

The project has no mechanism for recording business approval of the DD-14
assumption. The worker does not invent an approval table, API, or fake approval
record. Deployment must record that approval in whatever governance system the
business uses before setting the purge flags in production.

## Service delegation

- Eligibility comes only from `app.services.retention_eligibility.find_eligible_exams`.
- Claims, leases, ownership fences, and stage order come only from
  `app.services.retention_processing`.
- Deletion comes only from `app.services.retention_purge` through the canonical
  `execute_next_stage` path.

The worker commits after each stage so an interruption leaves a durable
`last_successful_stage`. A resumed worker continues from that stage and is
marked Completed only after the final stage succeeds.
