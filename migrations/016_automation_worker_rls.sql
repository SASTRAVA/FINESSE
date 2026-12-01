ALTER TABLE automation_effects ENABLE ROW LEVEL SECURITY;
ALTER TABLE automation_effects FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_policy ON automation_effects;
CREATE POLICY tenant_isolation_policy ON automation_effects
    USING (tenant_id::text = current_setting('app.current_tenant_id', true))
    WITH CHECK (tenant_id::text = current_setting('app.current_tenant_id', true));

ALTER TABLE automation_reviewer_grants ENABLE ROW LEVEL SECURITY;
ALTER TABLE automation_reviewer_grants FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_policy ON automation_reviewer_grants;
CREATE POLICY tenant_isolation_policy ON automation_reviewer_grants
    USING (tenant_id::text = current_setting('app.current_tenant_id', true))
    WITH CHECK (tenant_id::text = current_setting('app.current_tenant_id', true));

ALTER TABLE automation_worker_index ENABLE ROW LEVEL SECURITY;
ALTER TABLE automation_worker_index FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_policy ON automation_worker_index;
CREATE POLICY tenant_isolation_policy ON automation_worker_index
    USING (tenant_id::text = current_setting('app.current_tenant_id', true))
    WITH CHECK (tenant_id::text = current_setting('app.current_tenant_id', true));
