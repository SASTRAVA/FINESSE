import { useState, type FormEvent, type ReactNode } from "react";

type JsonValue = null | boolean | number | string | JsonValue[] | { [key: string]: JsonValue };
export type DashboardData = Record<string, JsonValue>;
type ApiRequest = (path: string, init?: RequestInit) => Promise<Record<string, unknown>>;
type DashboardProps = {
  data: DashboardData;
  request: ApiRequest;
  refresh: () => void;
  setError: (message: string) => void;
  setNotice: (message: string) => void;
};

const APPROVALS = "/api/v1/automations/runs/pending-approval";
const KPIS = "/api/v1/intelligence/kpis";
const RECOMMENDATIONS = "/api/v1/intelligence/recommendations";
const CONNECTORS = "/api/connectors";

function object(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

function string(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}

function records(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value)
    ? value.map(object).filter((item): item is Record<string, unknown> => item !== null)
    : [];
}

function unavailable(value: JsonValue | undefined): string | null {
  const record = object(value);
  return record && typeof record.unavailable === "string" ? record.unavailable : null;
}

function JsonCard({ title, children }: { title: string; children: ReactNode }) {
  return <article className="card">
    <h2>{title}</h2>
    {children}
  </article>;
}

function useAction({ request, refresh, setError, setNotice }: DashboardProps) {
  const [busy, setBusy] = useState(false);
  async function act(path: string, init: RequestInit, notice: string) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await request(path, init);
      setNotice(notice);
      refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Request failed");
    } finally {
      setBusy(false);
    }
  }
  return { busy, act };
}

export function ApprovalsView(props: DashboardProps) {
  const { busy, act } = useAction(props);
  const source = props.data[APPROVALS];
  const problem = unavailable(source);
  const runs = records(object(source)?.runs);
  return <>
    {problem && <p className="alert error">{problem}</p>}
    {!source && <p role="status">Loading pending approvals…</p>}
    {source && !problem && runs.length === 0 && <p className="card">No runs are waiting for approval.</p>}
    {runs.map((run) => {
      const jobId = string(run.job_id);
      const preview = object(run.action_preview);
      const steps = records(preview?.steps);
      const hasPreview = Boolean(
        preview && typeof preview.name === "string" &&
        typeof preview.description === "string" &&
        steps.length > 0 && steps.every((step) => typeof step.capability === "string"),
      );
      return <article className="card approval-card" key={jobId}>
        <div className="card-heading">
          <div>
            <h2>{string(preview?.name, string(run.automation_id, "Automation run"))}</h2>
            <p>{string(preview?.description, "Action preview unavailable.")}</p>
          </div>
          <span className="status-badge">{string(run.trigger, "unknown trigger")}</span>
        </div>
        <p className="hint">Pack {string(run.pack_id, "unknown")} {string(run.manifest_version)} · requested by {string(run.requested_by, "unknown")}</p>
        {hasPreview && preview ? <>
          <h3>Action preview</h3>
          <ol className="preview-steps">
            {steps.map((step, index) => <li key={`${string(step.capability)}-${index}`}>
              <strong>{string(step.capability)}</strong>
              {Array.isArray(step.input_fields) && step.input_fields.length > 0 &&
                <span> · fields: {step.input_fields.map((field) => string(field)).join(", ")}</span>}
            </li>)}
          </ol>
          {Array.isArray(preview.external_side_effects) &&
            <p><strong>External side effects:</strong> {preview.external_side_effects.map((item) => string(item)).join(", ") || "none"}</p>}
        </> : <p className="alert error">The pinned manifest preview is unavailable. Approval is disabled; reject or investigate this run.</p>}
        <div className="action-row">
          <button disabled={busy || !hasPreview || !jobId} onClick={() =>
            void act(`/api/v1/jobs/${encodeURIComponent(jobId)}/approve`, { method: "POST" }, "Automation approved.")}>
            Approve
          </button>
          <button className="danger" disabled={busy || !jobId} onClick={() =>
            void act(`/api/v1/jobs/${encodeURIComponent(jobId)}/reject`, { method: "POST" }, "Automation rejected.")}>
            Reject
          </button>
        </div>
      </article>;
    })}
  </>;
}

export function IntelligenceView(props: DashboardProps) {
  const { busy, act } = useAction(props);
  const [generation, setGeneration] = useState<Record<string, unknown> | null>(null);
  const [generating, setGenerating] = useState(false);
  const kpiSource = props.data[KPIS];
  const recommendationSource = props.data[RECOMMENDATIONS];
  const recommendationProblem = unavailable(recommendationSource);
  const kpis = records(object(kpiSource)?.kpis);
  const recommendations = records(object(recommendationSource)?.recommendations);
  const generatedRecommendations = records(generation?.recommendations);
  const displayedRecommendations = generatedRecommendations.length
    ? generatedRecommendations
    : recommendations;
  const insufficient = generation?.status === "INSUFFICIENT_EVIDENCE";
  const submitKpi = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const metric = String(form.get("metric_name") ?? "");
    const body = {
      metric_name: metric,
      current_value: Number(form.get("current_value")),
      target_value: Number(form.get("target_value")),
      unit: String(form.get("unit") ?? ""),
      timeframe: String(form.get("timeframe") ?? ""),
      status: String(form.get("status") ?? "NOT_SET"),
    };
    void act(`${KPIS}/${encodeURIComponent(String(form.get("kpi_id") ?? metric.trim().toLowerCase().replace(/[^a-z0-9]+/g, "-")))}`,
      { method: "PUT", body: JSON.stringify(body) }, "KPI saved.");
  };
  const generate = async () => {
    setGenerating(true);
    props.setError("");
    props.setNotice("");
    try {
      setGeneration(await props.request(RECOMMENDATIONS, { method: "POST" }));
      props.refresh();
    } catch (cause) {
      props.setError(cause instanceof Error ? cause.message : "Recommendation generation failed");
    } finally {
      setGenerating(false);
    }
  };
  return <>
    <form className="card form-grid" onSubmit={submitKpi}>
      <h2>Manage KPI</h2>
      <label htmlFor="kpi-id">KPI record ID</label><input id="kpi-id" name="kpi_id" placeholder="monthly-revenue" required />
      <label htmlFor="metric-name">Metric name</label><input id="metric-name" name="metric_name" required maxLength={120} />
      <label htmlFor="current-value">Current value</label><input id="current-value" name="current_value" type="number" step="any" required />
      <label htmlFor="target-value">Target value</label><input id="target-value" name="target_value" type="number" step="any" required />
      <label htmlFor="kpi-unit">Unit</label><input id="kpi-unit" name="unit" required maxLength={40} />
      <label htmlFor="kpi-timeframe">Timeframe</label><input id="kpi-timeframe" name="timeframe" required maxLength={80} />
      <label htmlFor="kpi-status">Status</label>
      <select id="kpi-status" name="status" defaultValue="NOT_SET">
        {["NOT_SET", "ON_TRACK", "AT_RISK", "OFF_TRACK", "ACHIEVED"].map((status) =>
          <option key={status}>{status}</option>)}
      </select>
      <button disabled={busy}>Save KPI</button>
    </form>
    <JsonCard title="KPIs">
      {!kpiSource ? <p role="status">Loading KPIs…</p> :
        unavailable(kpiSource) ? <p className="alert error">{unavailable(kpiSource)}</p> :
        kpis.length === 0 ? <p>No KPIs yet. Add one above to provide structured business evidence.</p> :
        <ul className="data-list">{kpis.map((kpi) => <li key={string(kpi.kpi_id, string(kpi.metric_name))}>
          <strong>{string(kpi.metric_name)}</strong>: {String(kpi.current_value ?? "—")} / {String(kpi.target_value ?? "—")} {string(kpi.unit)}
          <span className="hint"> · {string(kpi.timeframe)} · {string(kpi.status)}</span>
        </li>)}</ul>}
    </JsonCard>
    <JsonCard title="Evidence-grounded recommendations">
      <button disabled={busy || generating} onClick={() => void generate()}>
        {generating ? "Generating…" : "Generate recommendations"}
      </button>
      {recommendationProblem && <p className="alert error">{recommendationProblem}</p>}
      {!recommendationSource && <p role="status">Loading recommendations…</p>}
      {insufficient && <p className="alert">INSUFFICIENT_EVIDENCE: {string(generation?.detail, "Add accessible evidence before requesting recommendations.")}</p>}
      {recommendationSource && !recommendationProblem && generatedRecommendations.length === 0 &&
        recommendations.length === 0 && !insufficient &&
        <p className="hint">No recommendations yet. Generate one when the tenant has accessible evidence.</p>}
      {displayedRecommendations.map((item, index) => {
        const recommendationId = string(item.recommendation_id);
        const citations = records(item.supporting_evidence);
        return <article className="recommendation" key={recommendationId || `${index}-${string(item.recommendation)}`}>
          <h3>{string(item.recommendation)}</h3>
          <p>Priority {String(item.priority ?? "—")} · {string(item.estimated_effort)} · success metric: {string(item.success_metric)}</p>
          <h4>Supporting evidence</h4>
          <ul>{citations.map((citation, citationIndex) => <li key={`${string(citation.source_id)}-${citationIndex}`}>
            {string(citation.source_type)}: <strong>{string(citation.source_name)}</strong> <code>{string(citation.source_id)}</code>
          </li>)}</ul>
          {recommendationId && <form className="outcome-form" onSubmit={(event) => {
            event.preventDefault();
            const form = new FormData(event.currentTarget);
            const valueText = String(form.get("actual_value") ?? "");
            const body: Record<string, unknown> = {
              status: String(form.get("status") ?? "ACCEPTED"),
              actual_outcome: String(form.get("actual_outcome") ?? "") || null,
            };
            if (valueText) {
              body.actual_value = Number(valueText);
              body.actual_unit = String(form.get("actual_unit") ?? "");
            }
            void act(`${RECOMMENDATIONS}/${encodeURIComponent(recommendationId)}/outcomes`,
              { method: "POST", body: JSON.stringify(body) }, "Recommendation outcome recorded.");
          }}>
            <label>Status
              <select name="status" defaultValue="ACCEPTED">
                {["ACCEPTED", "REJECTED", "COMPLETED"].map((status) => <option key={status}>{status}</option>)}
              </select>
            </label>
            <label>Actual outcome<input name="actual_outcome" maxLength={1000} /></label>
            <label>Actual value<input name="actual_value" type="number" step="any" /></label>
            <label>Unit<input name="actual_unit" maxLength={40} /></label>
            <button disabled={busy}>Log outcome</button>
          </form>}
        </article>;
      })}
    </JsonCard>
  </>;
}

export function ConnectorsView(props: DashboardProps) {
  const { busy, act } = useAction(props);
  const [authorizationUrl, setAuthorizationUrl] = useState("");
  const source = props.data[CONNECTORS];
  const connectors = records(object(source)?.connectors);
  const startOAuth = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const provider = String(form.get("provider") ?? "gdrive");
    const scopeProfile = provider === "gdrive" ? "read_only_all" : "user_files";
    try {
      const result = await props.request(`${CONNECTORS}/oauth/start`, {
        method: "POST",
        body: JSON.stringify({
          provider,
          connector_id: String(form.get("connector_id") ?? ""),
          scope_profile: scopeProfile,
        }),
      });
      if (typeof result.authorization_url !== "string") {
        throw new Error("OAuth response did not include an authorization URL");
      }
      const url = new URL(result.authorization_url);
      if (url.protocol !== "https:" || url.username || url.password) {
        throw new Error("OAuth response contained an unsafe authorization URL");
      }
      setAuthorizationUrl(url.toString());
    } catch (cause) {
      props.setError(cause instanceof Error ? cause.message : "OAuth could not be started");
    }
  };
  return <>
    <form className="card form-grid" onSubmit={(event) => void startOAuth(event)}>
      <h2>Connect a read-only provider</h2>
      <label htmlFor="connector-provider">Provider</label>
      <select id="connector-provider" name="provider" defaultValue="gdrive">
        <option value="gdrive">Google Drive · read-only</option>
        <option value="sharepoint">SharePoint · read-only</option>
      </select>
      <label htmlFor="connector-id">Connector ID</label><input id="connector-id" name="connector_id" required maxLength={128} />
      <button disabled={busy}>Start OAuth (read-only)</button>
      <p className="hint">Provider credentials stay with the backend; the requested scopes are read-only.</p>
      {authorizationUrl && <a href={authorizationUrl} target="_blank" rel="noreferrer">Continue provider sign-in</a>}
    </form>
    {!source && <p role="status">Loading connectors…</p>}
    {unavailable(source) && <p className="alert error">{unavailable(source)}</p>}
    {connectors.map((connector) => {
      const id = string(connector.connector_id);
      const provider = string(connector.provider);
      return <article className="card connector-card" key={id}>
        <div className="card-heading">
          <div><h2>{id}</h2><p>{provider} · {string(connector.status, "unknown status")}</p></div>
          <span className="hint">Last sync: {string(connector.last_sync_at, "never")}</span>
        </div>
        {Array.isArray(connector.scopes) && <p className="hint">Granted scopes: {connector.scopes.map((scope) => string(scope)).join(", ")}</p>}
        {typeof connector.last_sync_error === "string" && connector.last_sync_error &&
          <p className="alert error">{connector.last_sync_error}</p>}
        <div className="action-row">
          <button disabled={busy} onClick={() =>
            void act(`${CONNECTORS}/${encodeURIComponent(provider)}/${encodeURIComponent(id)}/sync`,
              { method: "POST" }, "Connector sync finished.")}>Sync now</button>
          <button className="danger" disabled={busy} onClick={() => {
            if (window.confirm("Revoke this connector and purge its synced index?")) {
              void act(`${CONNECTORS}/${encodeURIComponent(provider)}/${encodeURIComponent(id)}`,
                { method: "DELETE" }, "Connector revoked and synced data purged.");
            }
          }}>Revoke & purge</button>
        </div>
      </article>;
    })}
  </>;
}

export function SystemHealthView(props: DashboardProps) {
  const [copyError, setCopyError] = useState("");
  const readiness = object(props.data["/readyz"]);
  const runtime = object(props.data["/api/v1/platform/runtime"]);
  const portableSource = props.data["/api/v1/portable/status"];
  const portable = object(portableSource);
  const license = object(portable?.license);
  const packs = records(portable?.active_packs);
  const deadLetterSource = props.data["/api/v1/jobs/dlq"];
  const deadLetterProblem = unavailable(deadLetterSource);
  const deadLetters = records(object(deadLetterSource)?.queue);
  const readinessProblem = unavailable(props.data["/readyz"]);
  const runtimeProblem = unavailable(props.data["/api/v1/platform/runtime"]);
  const portableProblem = unavailable(portableSource);
  const copyCommand = async (operation: "create" | "restore") => {
    const command = `python scripts/portable_backup.py ${operation} <encrypted-backup-path>`;
    try {
      await navigator.clipboard.writeText(command);
      setCopyError("");
      props.setNotice(`${operation === "create" ? "Backup" : "Restore"} command copied. Run it on the SSD host; it prompts securely for the passphrase.`);
    } catch {
      setCopyError("Clipboard access is unavailable. Run the command shown below directly on the SSD host.");
    }
  };
  return <>
    <JsonCard title="Service health">
      <p>Readiness: <strong>{string(readiness?.status, "unavailable")}</strong> · storage: {string(readiness?.store, "unknown")}</p>
      <p>Environment: {string(runtime?.environment, "unknown")} · setup {runtime?.setup_ready === true ? "ready" : "not ready"}</p>
      {!props.data["/readyz"] && <p role="status">Loading service readiness…</p>}
      {readinessProblem && <p className="alert error">{readinessProblem}</p>}
      {runtimeProblem && <p className="alert error">{runtimeProblem}</p>}
    </JsonCard>
    <JsonCard title="Portable license">
      {!portableSource ? <p role="status">Loading license status…</p> : portableProblem
        ? <p className="alert error">{portableProblem}</p>
        : <p>{license?.required === true ? string(license.status) : "Not required for this deployment"}
          {typeof license?.expires_at === "number" && ` · expires ${new Date(license.expires_at * 1000).toLocaleString()}`}
        </p>}
    </JsonCard>
    <JsonCard title="Active automation packs">
      {!portableSource ? <p role="status">Loading active packs…</p> :
        portableProblem ? <p className="alert error">{portableProblem}</p> :
        packs.length === 0 ? <p>No active packs reported.</p> :
        <ul className="data-list">{packs.map((pack) => <li key={string(pack.pack_id)}>
          <strong>{string(pack.pack_id)}</strong> {string(pack.version)} · {string(pack.tier)}
        </li>)}</ul>}
    </JsonCard>
    <JsonCard title="Dead-letter and reconciliation failures">
      {!deadLetterSource ? <p role="status">Loading failures…</p> :
        deadLetterProblem ? <p className="alert error">{deadLetterProblem}</p> :
        deadLetters.length === 0 ? <p>No dead-letter failures reported.</p> :
        <ul className="data-list">{deadLetters.map((job, index) => <li key={string(job.id, String(index))}>
          <strong>{string(job.status)}</strong> · {string(job.job_type)} · {string(job.id)}
        </li>)}</ul>}
    </JsonCard>
    <JsonCard title="Encrypted backup and restore">
      <p>These operations stay on the SSD host. Replace the path placeholder; the helper prompts for the passphrase without putting it in the command line.</p>
      <div className="action-row">
        <button className="quiet" onClick={() => void copyCommand("create")}>Copy backup command</button>
        <button className="quiet" onClick={() => void copyCommand("restore")}>Copy restore command</button>
      </div>
      <pre>python scripts/portable_backup.py create &lt;encrypted-backup-path&gt;{"\n"}python scripts/portable_backup.py restore &lt;encrypted-backup-path&gt;</pre>
      {copyError && <p className="alert error" role="alert">{copyError}</p>}
    </JsonCard>
  </>;
}

