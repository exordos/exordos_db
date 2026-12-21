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

import datetime
import pathlib
import types
from unittest import mock
import uuid

import psycopg
import pytest
from restalchemy.api import applications
from restalchemy.common import contexts
import webob
import yaml

from exordos_db.common import attached_pg
from exordos_db.common import openapi
from exordos_db.common.api.middlewares import errors
from exordos_db.user_api.api import app
from exordos_db.user_api.api import controllers
from exordos_db.user_api.dm import models

PROJECT = uuid.uuid4()
SECRET = uuid.uuid4()
SERVICE = uuid.uuid4()
PASSWORD = "external-postgres-password"


def _instance(**fields):
    values = {
        "name": "external",
        "project_id": PROJECT,
        "host": "postgres.example.com",
        "username": "observer",
        "password_secret": SECRET,
        "mode": "sql",
    }
    values.update(fields)
    return models.AttachedPGInstance(**values)


def _connection(version="18.1", replica=False):
    connection = mock.MagicMock()
    connection.execute.return_value.fetchone.return_value = (version, replica)
    return connection


@pytest.mark.parametrize("mode", ["sql", "managed"])
def test_sql_health_check_reports_version_and_role(monkeypatch, mode):
    instance = _instance(mode=mode)
    connection = _connection()
    connect = mock.MagicMock()
    connect.return_value.__enter__.return_value = connection
    monkeypatch.setattr(attached_pg.psycopg, "connect", connect)

    attached_pg.check_connection(instance, PASSWORD)

    assert instance.status == models.PGStatus.ACTIVE.value
    assert instance.observed_version == "18.1"
    assert instance.is_replica is False
    assert instance.error is None
    assert instance.last_checked_at.tzinfo == datetime.timezone.utc
    connect.assert_called_once_with(
        host="postgres.example.com",
        port=5432,
        dbname="postgres",
        user="observer",
        password=PASSWORD,
        sslmode="verify-full",
        connect_timeout=5,
        application_name="exordos_db_attached_observer",
    )
    connection.execute.assert_called_once_with(
        "SELECT current_setting('server_version'), pg_is_in_recovery()"
    )


def test_observe_health_check_only_checks_connection(monkeypatch):
    instance = _instance(mode="observe")
    connection = _connection()
    connect = mock.MagicMock()
    connect.return_value.__enter__.return_value = connection
    monkeypatch.setattr(attached_pg.psycopg, "connect", connect)

    attached_pg.check_connection(instance, PASSWORD)

    assert instance.status == models.PGStatus.ACTIVE.value
    assert instance.observed_version is None
    assert instance.is_replica is None
    connection.execute.assert_called_once_with("SELECT 1")


def test_health_check_error_does_not_expose_password(monkeypatch):
    instance = _instance()
    connect = mock.Mock(
        side_effect=psycopg.OperationalError(
            f"connection failed: password={PASSWORD}"
        )
    )
    monkeypatch.setattr(attached_pg.psycopg, "connect", connect)

    attached_pg.check_connection(instance, PASSWORD)

    assert instance.status == models.PGStatus.ERROR.value
    assert instance.observed_version is None
    assert instance.is_replica is None
    assert PASSWORD not in instance.error
    assert "<redacted>" in instance.error
    assert instance.last_checked_at is not None


@pytest.fixture
def api(monkeypatch):
    ctx = mock.Mock()
    ctx.iam_context.introspection_info.return_value = {"project_id": str(PROJECT)}
    ctx.iam_context.enforcer.enforce.return_value = True
    ctx.iam_context.token_info.token = "user-token"
    contexts.ContextWithStorage._store_context_session(ctx)
    monkeypatch.setattr(models.AttachedPGInstance, "insert", mock.Mock())
    application = errors.ErrorsHandlerMiddleware(
        applications.Application(app.UserApiApp)
    )
    try:
        yield application
    finally:
        contexts.ContextWithStorage._clear_context()


def _create_body(**fields):
    body = {
        "name": "external",
        "project_id": str(PROJECT),
        "host": "postgres.example.com",
        "username": "observer",
        "password_secret": str(SECRET),
        "mode": "sql",
        "sslmode": "require",
    }
    body.update(fields)
    return body


def test_create_checks_postgres_and_hides_credentials(api, monkeypatch):
    resolve = mock.Mock(return_value=PASSWORD)
    monkeypatch.setattr(controllers, "_read_password_secret", resolve)
    connection = _connection()
    connect = mock.MagicMock()
    connect.return_value.__enter__.return_value = connection
    monkeypatch.setattr(attached_pg.psycopg, "connect", connect)
    request = webob.Request.blank("/v1/attached_pg_instances/", method="POST")
    request.json_body = _create_body()

    response = request.get_response(api)

    assert response.status_int == 201, response.text
    result = response.json
    assert result["status"] == "ACTIVE"
    assert result["observed_version"] == "18.1"
    assert result["is_replica"] is False
    assert result["password_secret"] == str(SECRET)
    assert "password" not in result
    assert "value" not in result
    assert PASSWORD not in response.text
    resolve.assert_called_once_with(SECRET, PROJECT)
    assert connect.call_args.kwargs["password"] == PASSWORD


def test_managed_create_uses_existing_core_service(api, monkeypatch):
    resolve = mock.Mock(return_value=PASSWORD)
    monkeypatch.setattr(controllers, "_read_password_secret", resolve)
    read_service = mock.Mock(
        return_value={"project_id": str(PROJECT), "target_status": "enabled"}
    )
    update_service = mock.Mock()
    monkeypatch.setattr(controllers, "_read_core_service", read_service)
    monkeypatch.setattr(controllers, "_update_core_service", update_service)
    connection = _connection()
    connect = mock.MagicMock()
    connect.return_value.__enter__.return_value = connection
    monkeypatch.setattr(attached_pg.psycopg, "connect", connect)
    request = webob.Request.blank("/v1/attached_pg_instances/", method="POST")
    request.json_body = _create_body(mode="managed", service=str(SERVICE))

    response = request.get_response(api)

    assert response.status_int == 201, response.text
    assert response.json["service"] == str(SERVICE)
    assert response.json["target_status"] == "enabled"
    assert response.json["observed_version"] == "18.1"
    read_service.assert_called_once_with(SERVICE, PROJECT)
    update_service.assert_not_called()


def test_managed_create_requires_core_service(api):
    request = webob.Request.blank("/v1/attached_pg_instances/", method="POST")
    request.json_body = _create_body(mode="managed")

    response = request.get_response(api)

    assert response.status_int == 400, response.text
    assert "service is required" in response.text
    models.AttachedPGInstance.insert.assert_not_called()


def test_managed_update_changes_core_service_target_status(api, monkeypatch):
    instance = _instance(mode="managed", service=SERVICE, target_status="enabled")
    update = mock.Mock()
    monkeypatch.setattr(instance, "update", update)
    monkeypatch.setattr(
        models.AttachedPGInstance,
        "objects",
        mock.Mock(get_one=mock.Mock(return_value=instance)),
    )
    monkeypatch.setattr(
        controllers, "_read_password_secret", mock.Mock(return_value=PASSWORD)
    )
    monkeypatch.setattr(
        controllers,
        "_read_core_service",
        mock.Mock(return_value={"project_id": str(PROJECT), "target_status": "enabled"}),
    )
    update_service = mock.Mock()
    monkeypatch.setattr(controllers, "_update_core_service", update_service)
    connection = _connection()
    connect = mock.MagicMock()
    connect.return_value.__enter__.return_value = connection
    monkeypatch.setattr(attached_pg.psycopg, "connect", connect)
    request = webob.Request.blank(
        f"/v1/attached_pg_instances/{instance.uuid}", method="PUT"
    )
    request.json_body = {"target_status": "disabled"}

    response = request.get_response(api)

    assert response.status_int == 200, response.text
    assert response.json["target_status"] == "disabled"
    update_service.assert_called_once_with(SERVICE, "disabled")
    update.assert_called_once_with()


def test_core_service_from_another_project_is_rejected(monkeypatch):
    response = mock.Mock()
    response.json.return_value = {
        "project_id": str(uuid.uuid4()),
        "target_status": "enabled",
    }
    monkeypatch.setattr(controllers, "_core_request", mock.Mock(return_value=response))

    with pytest.raises(models.PGValidationError, match="another project"):
        controllers._read_core_service(SERVICE, PROJECT)


def test_create_persists_a_sanitized_connection_error(api, monkeypatch):
    monkeypatch.setattr(
        controllers, "_read_password_secret", mock.Mock(return_value=PASSWORD)
    )
    monkeypatch.setattr(
        attached_pg.psycopg,
        "connect",
        mock.Mock(side_effect=psycopg.OperationalError("connection refused")),
    )
    request = webob.Request.blank("/v1/attached_pg_instances/", method="POST")
    request.json_body = _create_body()

    response = request.get_response(api)

    assert response.status_int == 201, response.text
    assert response.json["status"] == "ERROR"
    assert response.json["error"] == "OperationalError: connection refused"
    assert response.json.get("observed_version") is None
    models.AttachedPGInstance.insert.assert_called()


def test_secret_from_another_project_is_rejected(api, monkeypatch):
    monkeypatch.setattr(
        controllers,
        "_read_password_secret",
        mock.Mock(side_effect=models.PGValidationError(details="project mismatch")),
    )
    connect = mock.Mock()
    monkeypatch.setattr(attached_pg.psycopg, "connect", connect)
    request = webob.Request.blank("/v1/attached_pg_instances/", method="POST")
    request.json_body = _create_body()

    response = request.get_response(api)

    assert response.status_int == 400, response.text
    connect.assert_not_called()
    models.AttachedPGInstance.insert.assert_not_called()


def test_update_rechecks_only_connection_changes(api, monkeypatch):
    instance = _instance()
    update = mock.Mock()
    monkeypatch.setattr(instance, "update", update)
    monkeypatch.setattr(
        models.AttachedPGInstance,
        "objects",
        mock.Mock(get_one=mock.Mock(return_value=instance)),
    )
    resolve = mock.Mock(return_value=PASSWORD)
    monkeypatch.setattr(controllers, "_read_password_secret", resolve)
    connection = _connection()
    connect = mock.MagicMock()
    connect.return_value.__enter__.return_value = connection
    monkeypatch.setattr(attached_pg.psycopg, "connect", connect)
    request = webob.Request.blank(
        f"/v1/attached_pg_instances/{instance.uuid}", method="PUT"
    )
    request.json_body = {"name": "renamed"}

    response = request.get_response(api)

    assert response.status_int == 200, response.text
    assert response.json["name"] == "renamed"
    resolve.assert_not_called()
    connect.assert_not_called()
    update.assert_called_once_with()

    request = webob.Request.blank(
        f"/v1/attached_pg_instances/{instance.uuid}", method="PUT"
    )
    request.json_body = {"port": 5433}

    response = request.get_response(api)

    assert response.status_int == 200, response.text
    resolve.assert_called_once_with(SECRET, PROJECT)
    assert connect.call_args.kwargs["port"] == 5433


def test_read_core_password_with_the_callers_token(monkeypatch):
    monkeypatch.setattr(
        controllers,
        "CONF",
        types.SimpleNamespace(
            iam=types.SimpleNamespace(
                iam_endpoint=(
                    "http://core/api/core/v1/iam/clients/"
                    "12345678-c625-4fee-81d5-f691897b8142"
                )
            )
        ),
    )
    response = mock.Mock(status_code=200)
    response.json.return_value = {
        "project_id": str(PROJECT),
        "value": PASSWORD,
    }
    request = mock.Mock(return_value=response)
    monkeypatch.setattr(controllers.requests, "request", request)
    ctx = mock.Mock()
    ctx.iam_context.token_info.token = "user-token"
    contexts.ContextWithStorage._store_context_session(ctx)
    try:
        value = controllers._read_password_secret(SECRET, PROJECT)
    finally:
        contexts.ContextWithStorage._clear_context()

    assert value == PASSWORD
    request.assert_called_once_with(
        "GET",
        f"http://core/api/core/v1/secret/passwords/{SECRET}",
        headers={"Authorization": "Bearer user-token"},
        timeout=10,
    )


def test_update_core_service_uses_the_callers_token(api, monkeypatch):
    monkeypatch.setattr(
        controllers,
        "CONF",
        types.SimpleNamespace(
            iam=types.SimpleNamespace(
                iam_endpoint=(
                    "http://core/api/core/v1/iam/clients/"
                    "12345678-c625-4fee-81d5-f691897b8142"
                )
            )
        ),
    )
    request = mock.Mock(return_value=mock.Mock(status_code=200))
    monkeypatch.setattr(controllers.requests, "request", request)

    controllers._update_core_service(SERVICE, "disabled")

    request.assert_called_once_with(
        "PUT",
        f"http://core/api/core/v1/em/services/{SERVICE}",
        headers={"Authorization": "Bearer user-token"},
        timeout=10,
        json={"target_status": "disabled"},
    )


def test_element_grants_attached_instance_permissions():
    root = pathlib.Path(__file__).resolve().parents[3]
    text = (root / "exordos/manifests/dbaas.yaml.j2").read_text()
    text = text.replace("{{ version }}", "0.0.0")
    for variable in ("exordos_db_raw_zst", "exordos_db_pg_raw_zst"):
        text = text.replace("{{ images." + variable + " }}", "image")
    resources = yaml.safe_load(text)["resources"]

    permissions = resources["$core.iam.permissions"]
    bindings = resources["$core.iam.permissionbinding"]
    for operation in ("create", "read", "update", "delete"):
        key = f"attached_pg_instance_{operation}"
        assert permissions[key] == {
            "name": f"exordos_db.attached_pg_instance.{operation}"
        }
        assert bindings[f"{key}_binding"] == {
            "role": "726f6c65-0000-0000-0000-000000000002",
            "permission": f"$core.iam.permissions.${key}:uuid",
            "project_id": "$core.iam.projects.$dbaas_project:uuid",
        }


def test_attached_instances_are_described_by_openapi():
    paths = openapi.build(openapi.USER_API)["paths"]

    assert "/v1/attached_pg_instances/" in paths
    assert "/v1/attached_pg_instances/{AttachedPGInstanceUuid}" in paths
