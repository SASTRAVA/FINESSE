ALTER TABLE connector_sync_schedules ENABLE ROW LEVEL SECURITY;
ALTER TABLE connector_sync_schedules FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_policy ON connector_sync_schedules;
CREATE POLICY tenant_isolation_policy ON connector_sync_schedules
    USING (tenant_id::text = current_setting('app.current_tenant_id', true))
    WITH CHECK (tenant_id::text = current_setting('app.current_tenant_id', true));
