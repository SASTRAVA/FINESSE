# Personal Intelligence

The advisor combines the tenant's `TenantBusinessProfile`, structured KPIs,
and only the synced Drive/SharePoint documents returned by the existing
tenant-, role-, and provider-ACL-aware retriever. The model receives excerpts
as untrusted evidence. It cannot provide replacement evidence: each cited KPI
ID or synced file ID/name must match the advisor's tenant-scoped evidence set.
Output that is malformed, uncited, or references unknown evidence is rejected.

## API

The authenticated API is rooted at `/api/v1/intelligence`:

- `GET /kpis` — list the tenant's metrics.
- `PUT /kpis/{kpi_id}` — create or update a KPI. The body contains
  `metric_name`, `current_value`, `target_value`, `unit`, `timeframe`, and
  `status` (`ON_TRACK`, `AT_RISK`, `OFF_TRACK`, `ACHIEVED`, or `NOT_SET`).
  Tenant reviewer roles may edit metrics.
- `POST /recommendations` — generate recommendations, ranked by `priority`
  (`1` is highest). If there is no accessible KPI or synced-document evidence,
  the endpoint returns `INSUFFICIENT_EVIDENCE` and an empty recommendation list
  without calling the LLM.
- `GET /recommendations` — list tenant recommendations.
- `POST /recommendations/{recommendation_id}/outcomes` — record an
  `ACCEPTED`, `REJECTED`, or `COMPLETED` outcome. A completed outcome requires
  an actual result (`actual_outcome` or `actual_value`; numeric values also
  require `actual_unit`). The recommendation owner or a tenant reviewer may
  record feedback.
- `GET /recommendations/{recommendation_id}/outcomes` — read the tenant's
  outcome history for that recommendation.

Every stored recommendation contains a non-empty `supporting_evidence` list.
Each item includes a `source_type`, exact `source_id`, exact `source_name`, and
the evidence excerpt or KPI values bound server-side; document citations also
include their `connector_id`. The advisor fails closed when the model returns
missing fields or references outside the evidence set.

The profile's `local` LLM preference pins inference to the configured local
backend. If that backend is unavailable, the request fails rather than falling
back to a cloud provider. `cloud` preference still obeys tenant egress
kill-switches and sensitivity policy. KPI/profile context is treated as
confidential for egress decisions.

KPI writes, recommendation generation, and outcome entries are tenant-scoped
and audited. Migration `017_personal_intelligence_rls.sql` applies forced RLS
to KPI, recommendation, and outcome tables. As with other migrations, verify
the policy against the production PostgreSQL role and deployment before
customer rollout.

Evidence IDs and names are validated exactly, but the model's interpretation
of evidence is not a substitute for human review. Review recommendations,
assumptions, risks, and measured outcomes before using them to make business
decisions.
