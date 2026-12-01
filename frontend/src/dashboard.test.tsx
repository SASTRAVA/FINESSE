import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ApprovalsView,
  ConnectorsView,
  IntelligenceView,
  SystemHealthView,
  type DashboardData,
} from "./dashboard";

function props(data: DashboardData = {}) {
  return {
    data,
    request: vi.fn(async (_path: string, _init?: RequestInit) => ({})),
    refresh: vi.fn(),
    setError: vi.fn(),
    setNotice: vi.fn(),
  };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("operator dashboard API views", () => {
  it("previews a pinned automation before allowing tenant approval", async () => {
    const view = props({
      "/api/v1/automations/runs/pending-approval": {
        runs: [{
          job_id: "job-1",
          pack_id: "starter",
          automation_id: "daily-report",
          trigger: "daily",
          requested_by: "user-1",
          action_preview: {
            name: "Daily report",
            description: "Create a report",
            external_side_effects: ["github_issue_create"],
            steps: [{ capability: "github_create_issue", input_fields: ["title"] }],
          },
        }],
      },
    });
    render(<ApprovalsView {...view} />);

    expect(screen.getByText("github_create_issue")).toBeTruthy();
    expect(screen.getByText(/fields: title/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));

    await waitFor(() => expect(view.request).toHaveBeenCalledWith(
      "/api/v1/jobs/job-1/approve", { method: "POST" },
    ));
    expect(view.refresh).toHaveBeenCalled();
  });

  it("fails closed on approval when the action preview is unavailable", () => {
    render(<ApprovalsView {...props({
      "/api/v1/automations/runs/pending-approval": {
        runs: [{ job_id: "job-2", action_preview: null }],
      },
    })} />);

    expect(screen.getByRole("button", { name: "Approve" })).toHaveProperty("disabled", true);
    expect(screen.getByRole("button", { name: "Reject" })).toHaveProperty("disabled", false);
  });

  it("renders exact citations and handles insufficient evidence from the advisor", async () => {
    const view = props({
      "/api/v1/intelligence/kpis": { kpis: [] },
      "/api/v1/intelligence/recommendations": {
        recommendations: [{
          recommendation_id: "rec-1",
          recommendation: "Improve retention",
          priority: 1,
          estimated_effort: "2 weeks",
          success_metric: "Renewals",
          supporting_evidence: [{
            source_type: "kpi", source_id: "renewal-rate",
            source_name: "Renewal rate", evidence: "Below target",
          }],
        }],
      },
    });
    view.request.mockResolvedValueOnce({
      status: "INSUFFICIENT_EVIDENCE",
      recommendations: [],
      detail: "No accessible evidence.",
    });
    render(<IntelligenceView {...view} />);

    expect(screen.getByText("renewal-rate")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Generate recommendations" }));
    await waitFor(() => expect(screen.getByText(/INSUFFICIENT_EVIDENCE/)).toBeTruthy());
    expect(view.request).toHaveBeenCalledWith(
      "/api/v1/intelligence/recommendations", { method: "POST" },
    );
    fireEvent.click(screen.getByRole("button", { name: "Log outcome" }));
    await waitFor(() => expect(view.request).toHaveBeenCalledWith(
      "/api/v1/intelligence/recommendations/rec-1/outcomes",
      expect.objectContaining({ method: "POST" }),
    ));
  });

  it("starts OAuth with read-only scopes and sends connector purge to its tenant API", async () => {
    const view = props({
      "/api/connectors": {
        connectors: [{ connector_id: "drive-1", provider: "gdrive", status: "ACTIVE" }],
      },
    });
    view.request.mockResolvedValueOnce({ authorization_url: "https://provider.test/oauth" });
    vi.spyOn(window, "confirm").mockReturnValue(true);
    render(<ConnectorsView {...view} />);

    fireEvent.change(screen.getByLabelText("Connector ID"), { target: { value: "sp-1" } });
    fireEvent.change(screen.getByLabelText("Provider"), { target: { value: "sharepoint" } });
    fireEvent.click(screen.getByRole("button", { name: "Start OAuth (read-only)" }));
    await waitFor(() => expect(view.request).toHaveBeenCalledWith(
      "/api/connectors/oauth/start",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          provider: "sharepoint", connector_id: "sp-1", scope_profile: "user_files",
        }),
      }),
    ));
    expect(screen.getByRole("link", { name: "Continue provider sign-in" }).getAttribute("href"))
      .toBe("https://provider.test/oauth");

    fireEvent.click(screen.getByRole("button", { name: "Revoke & purge" }));
    await waitFor(() => expect(view.request).toHaveBeenCalledWith(
      "/api/connectors/gdrive/drive-1", { method: "DELETE" },
    ));
  });

  it("shows host-local encrypted backup commands and health data", () => {
    render(<SystemHealthView {...props({
      "/readyz": { status: "ready", store: "sqlite" },
      "/api/v1/platform/runtime": { environment: "portable", setup_ready: true },
      "/api/v1/portable/status": {
        license: { required: true, status: "valid", expires_at: 1893456000 },
        active_packs: [{ pack_id: "starter", version: "1.2.0", tier: "starter" }],
      },
      "/api/v1/jobs/dlq": { queue: [] },
    })} />);

    expect(screen.getByText(/Readiness:/).textContent).toContain("ready");
    expect(screen.getByText(/expires/)).toBeTruthy();
    expect(screen.getByRole("listitem").textContent).toContain("1.2.0");
    expect(screen.getByText(/python scripts\/portable_backup.py create/)).toBeTruthy();
  });
});
