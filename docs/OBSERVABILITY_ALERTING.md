# Health and worker-failure alerts

## Health probes

- `GET /health` and the compatibility route `GET /healthz` are liveness probes.
- `GET /ready` and the compatibility route `GET /readyz` return `ready` only
  when the application lifecycle, platform database, expected workers, and
  portable license/pack checks are healthy.
- Readiness includes fixed component states for `database`, `workers`,
  `license`, and `connectors`. A connector token problem degrades only the
  aggregate `connectors` state; it does not make the entire multi-tenant
  service unready. Portable deployments report connector sync as disabled.
- Responses do not include tenant IDs, credentials, license claims, webhook
  destinations, or database backend details.

## Tenant worker-failure alerts

Tenant administrators (role tier 3 or higher) can configure one HTTPS webhook
endpoint for automation dead letters, automation runs needing reconciliation,
connector reauthorization, and repeated connector failures:

```http
PUT /api/alerts/worker-failures
Authorization: Bearer <tenant-admin-token>
Content-Type: application/json

{
  "endpoint_url": "https://alerts.example.invalid/finesse",
  "signing_secret": "<at-least-32-bytes>"
}
```

`GET /api/alerts/worker-failures` returns only whether the tenant's alerts are
enabled. `DELETE /api/alerts/worker-failures` disables delivery and cancels
pending deliveries. Configuration changes are written to the tenant's
hash-chained audit log.
Webhook delivery configuration is unavailable in Vercel and portable SSD mode;
the latter intentionally uses an egress-isolated container network.

The endpoint must be HTTPS, use the standard TLS port, contain no URL
credentials or fragment, and resolve only to public IP addresses. Redirects
are not followed. The signing secret and endpoint are stored in the
tenant-bound encrypted secret store; delivery records remain tenant-scoped
under forced RLS. Payloads contain a stable delivery ID, event type, timestamp,
status, and bounded attempt count; automation events may also include the
tenant's job ID. Raw exception details, connector credentials, and document
content are not sent.

Delivery is non-blocking for workers, retried with bounded backoff, and
dead-lettered after five failed attempts. No webhook is contacted unless a
tenant administrator explicitly configures one. A destination must verify the
`X-Finesse-Timestamp`, `X-Finesse-Signature`, and
`X-Finesse-Delivery-Id` headers using the configured signing secret.
