# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0.

from restalchemy.storage.sql import migrations


class MigrationStep(migrations.AbstarctMigrationStep):
    def __init__(self):
        self._depends = ["0004-version-ref-b4c31d.py"]

    @property
    def migration_id(self):
        return "e5a91c72-64d3-4a19-b92c-e3fd21c9de43"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute(
            """
CREATE TABLE attached_pg_instances (
    uuid UUID PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    description TEXT,
    project_id UUID NOT NULL,
    status VARCHAR(64) NOT NULL DEFAULT 'NEW',
    mode VARCHAR(16) NOT NULL,
    service UUID,
    target_status VARCHAR(16),
    host VARCHAR(255) NOT NULL,
    port INT NOT NULL CHECK (port BETWEEN 1 AND 65535),
    database VARCHAR(63) NOT NULL,
    username VARCHAR(255) NOT NULL,
    password_secret UUID NOT NULL,
    sslmode VARCHAR(16) NOT NULL,
    observed_version VARCHAR(64),
    is_replica BOOLEAN,
    error VARCHAR(2048),
    last_checked_at TIMESTAMP,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL
);

CREATE INDEX attached_pg_instances_project_id_idx
    ON attached_pg_instances (project_id);
"""
        )

    def downgrade(self, session):
        self._delete_table_if_exists(session, "attached_pg_instances")


migration_step = MigrationStep()
