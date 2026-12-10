#    Copyright 2026 Genesis Corporation.
#
#    All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

import importlib.util
import pathlib
import subprocess
import types
import uuid

import pytest
from restalchemy.api import constants as api_c
from restalchemy.api import field_permissions

from exordos_db.common import audit
from exordos_db.infra.dm import models as infra_models
from exordos_db.infra.services import builder
from exordos_db.user_api.api import controllers
from exordos_db.user_api.dm import models


def instance(password=None):
    return infra_models.PGInstance(
        name="test",
        cpu=1,
        ram=512,
        disk_size=8,
        nodes_number=1,
        version=models.PGVersion(name="v", image="image"),
        project_id=uuid.uuid4(),
        patroni_password=password,
    )


def test_creation_generates_independent_credentials_and_loading_keeps_them(monkeypatch):
    monkeypatch.setattr(audit.AuditLogSQLStorableMixin, "insert", lambda *a, **kw: None)
    first, second = instance(), instance()
    first.insert()
    second.insert()
    assert len(first.patroni_password) == 64
    assert first.patroni_password != second.patroni_password
    restored = instance(first.patroni_password)
    assert restored.patroni_password == first.patroni_password
    assert instance(None).patroni_password is None
    assert "patroni_password" not in first.to_ua_resource().value


@pytest.mark.parametrize("method", api_c.ALL_RA_METHODS)
def test_credentials_are_hidden_in_the_user_api(method):
    permissions = controllers.PGInstanceController.__resource__._fields_permissions
    request = types.SimpleNamespace(
        api_context=types.SimpleNamespace(get_active_method=lambda: method)
    )
    assert permissions.permission_of("patroni_password", request) == (
        field_permissions.Permissions.HIDDEN
    )


def test_config_with_credentials_is_private():
    config = instance("a" * 64)._create_config(uuid.uuid4(), uuid.uuid4())
    assert config.mode == "0600"
    assert config.owner == config.group == "postgres"


def test_authentication_cutover_restarts_once_and_retries_failure(tmp_path):
    marker = tmp_path / "marker"
    log = tmp_path / "calls"
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\n[ ! -f "$FAIL" ]\n'
    )
    systemctl.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "CALLS": str(log),
        "FAIL": str(tmp_path / "fail"),
    }
    password = "a" * 64
    command = builder.patroni_on_change(password).command.replace(
        "/run/exordos-db-raft-auth.sha256", str(marker)
    )
    assert password not in command
    pathlib.Path(env["FAIL"]).touch()
    assert subprocess.run(command, shell=True, env=env, check=False).returncode != 0
    assert not marker.exists()
    pathlib.Path(env["FAIL"]).unlink()
    subprocess.run(command, shell=True, env=env, check=True)
    subprocess.run(command, shell=True, env=env, check=True)
    assert log.read_text().splitlines() == [
        "restart exordos-patroni",
        "restart exordos-patroni",
        "reload-or-restart exordos-patroni",
    ]
    assert marker.stat().st_mode & 0o777 == 0o600


def migration_module():
    path = (
        pathlib.Path(__file__).parents[3]
        / "migrations/0003-add-patroni-password-d7e854.py"
    )
    spec = importlib.util.spec_from_file_location("raft_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "count,content,expected",
    [
        (0, "", False),
        (2, "raft: {self_addr: n1, partner_addrs: [n1, n2]}", False),
        (1, "raft: {self_addr: n1, partner_addrs: [n1, n2]}", False),
        (1, "", False),
        (1, "[invalid", False),
        (1, "raft: null", False),
        (1, "raft: []", False),
        (1, "raft: {self_addr: n1, partner_addrs: 1}", False),
        (1, "raft: {self_addr: n1, partner_addrs: n1}", False),
        (1, "raft: {self_addr: n1, partner_addrs: [[n1]]}", False),
        (1, "raft: {self_addr: [n1], partner_addrs: [n1]}", False),
        (1, "raft: {partner_addrs: [null]}", False),
        (1, "raft: {self_addr: null, partner_addrs: [null]}", False),
        (1, "raft: {self_addr: '', partner_addrs: ['']}", False),
        (1, "raft: {self_addr: n1, partner_addrs: [n1]}", True),
        (1, "raft: {self_addr: n1, partner_addrs: [n1, n1]}", True),
    ],
)
def test_migration_excludes_incomplete_and_scaling_clusters(count, content, expected):
    class Session:
        def execute(self, sql, values=None):
            if "kind = 'node_set'" in sql:
                self.rows = [
                    {"value": {"nodes": {str(index): {} for index in range(count)}}}
                ]
            else:
                self.rows = [{"value": {"body": {"content": content}}}]
            return self

        def fetchall(self):
            return self.rows

    assert migration_module().stable_singleton(Session(), uuid.uuid4()) is expected


def test_migration_assigns_secrets_only_to_singletons_and_retries_safely():
    module = migration_module()
    rows = [
        {"uuid": uuid.uuid4(), "nodes_number": nodes, "patroni_password": None}
        for nodes in (1, 1, 3)
    ]

    class Session:
        def execute(self, sql, values=None):
            if sql.startswith("SELECT uuid"):
                assert "nodes_number = 1" in sql
                self.selected = [
                    row.copy()
                    for row in rows
                    if row["nodes_number"] == 1 and row["patroni_password"] is None
                ]
            elif "kind = 'node_set'" in sql:
                self.selected = [{"value": {"nodes": {"node": {}}}}]
            elif "SELECT actual.value" in sql:
                self.selected = [
                    {
                        "value": {
                            "body": {
                                "content": "raft:\n  self_addr: node:5010\n"
                                "  partner_addrs: ['node:5010']\n"
                            }
                        }
                    }
                ]
            elif sql.startswith("UPDATE"):
                assert "updated_at = CURRENT_TIMESTAMP" in sql
                password, identifier = values
                for row in rows:
                    if row["uuid"] == identifier and row["patroni_password"] is None:
                        row["patroni_password"] = password
            return self

        def fetchall(self):
            return self.selected

    migration = module.MigrationStep()
    migration.upgrade(Session())
    passwords = [row["patroni_password"] for row in rows]
    assert len(passwords[0]) == len(passwords[1]) == 64
    assert passwords[0] != passwords[1]
    assert passwords[2] is None
    migration.upgrade(Session())
    assert [row["patroni_password"] for row in rows] == passwords
    with pytest.raises(RuntimeError, match="coordinated downgrade"):
        migration.downgrade(Session())


@pytest.mark.parametrize("password", [None, "a" * 64])
def test_rest_api_and_raft_share_the_cluster_password(password):
    import yaml

    config = yaml.safe_load(
        builder.PATRONI_CONF_TEMPLATE.format(
            cluster_name="test",
            node_name="node",
            node_ip="127.0.0.1",
            patroni_password=password or "patroni",
            raft_auth=builder.raft_auth(password),
            raft_partner_addrs=["127.0.0.1:5010"],
            sync_mode="false",
            sync_replica_number=0,
            bootstrap_method="",
        )
    )
    assert config["restapi"]["authentication"]["password"] == (password or "patroni")
    assert config["raft"].get("password") == password


def test_patroni_client_rereads_credentials_only_when_mtime_changes(
    tmp_path, monkeypatch
):
    import os
    from unittest import mock

    from exordos_db.agent.universal.drivers import pg

    path = tmp_path / "patroni.yml"

    def write(password):
        path.write_text(
            f"name: node\nrestapi:\n  authentication:\n    username: patroni\n    password: {password}\n"
        )

    write("patroni")
    monkeypatch.setattr(pg.constants, "PATRONI_CONFIG_FILE", str(path))
    client = pg.PatroniClient()
    client._client.patch = mock.Mock()
    with mock.patch.object(pg.yaml, "safe_load", wraps=pg.yaml.safe_load) as load:
        client.config_patch({})
        client.config_patch({})
        load.assert_not_called()
        previous = path.stat().st_mtime_ns
        write("a" * 64)
        os.utime(path, ns=(previous + 1000000, previous + 1000000))
        client.config_patch({})
        client.config_patch({})
        assert load.call_count == 1
        assert client._client.auth.password == "a" * 64
