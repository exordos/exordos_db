#    Copyright 2025 Genesis Corporation.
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

import typing as tp
import uuid as sys_uuid

from gcl_iam import controllers as iam_controllers
from oslo_config import cfg
import requests
from restalchemy.api import constants
from restalchemy.api import controllers as ra_controllers
from restalchemy.api import field_permissions as field_p
from restalchemy.api import resources as ra_resources
from restalchemy.common import contexts
from restalchemy.common import exceptions as ra_exc

from exordos_db.common import attached_pg
from exordos_db.user_api.api import versions
from exordos_db.user_api.dm import models

CONF = cfg.CONF


class ApiEndpointController(ra_controllers.RoutesListController):
    """Controller for /v1/ endpoint"""

    __TARGET_PATH__ = f"/{versions.API_VERSION_1_0}/"


class TypeController(ra_controllers.Controller):
    def filter(self, filters, order_by):
        return ["postgres"]


class PGController(ra_controllers.RoutesListController):
    """Controller for /v1/types/postgres/ endpoint"""

    __TARGET_PATH__ = f"/{versions.API_VERSION_1_0}/types/postgres/"


def _core_request(
    method: str,
    path: str,
    expected_status: int,
    action: str,
    **kwargs: tp.Any,
) -> requests.Response:
    token = contexts.get_context().iam_context.token_info.token
    if not token:
        raise models.PGValidationError(details="An authenticated token is required")
    core_api_base_url = CONF.iam.iam_endpoint.split("/v1/iam/clients/", 1)[0]
    url = f"{core_api_base_url.rstrip('/')}{path}"
    try:
        response = requests.request(
            method,
            url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
            **kwargs,
        )
    except requests.RequestException as error:
        raise models.PGValidationError(details=f"Unable to {action}") from error
    if response.status_code != expected_status:
        raise models.PGValidationError(
            details=f"Unable to {action} (Core returned HTTP {response.status_code})"
        )
    return response


def _read_password_secret(
    secret_uuid: sys_uuid.UUID, project_id: sys_uuid.UUID
) -> str:
    response = _core_request(
        "GET",
        f"/v1/secret/passwords/{secret_uuid}",
        200,
        "read password_secret from Core",
    )
    try:
        secret = response.json()
    except ValueError as error:
        raise models.PGValidationError(
            details="Core returned an invalid password_secret response"
        ) from error
    if secret.get("project_id") != str(project_id):
        raise models.PGValidationError(
            details="password_secret belongs to another project"
        )
    value = secret.get("value")
    if not isinstance(value, str) or not value:
        raise models.PGValidationError(details="password_secret has no value")
    return value


def _read_core_service(
    service_uuid: sys_uuid.UUID, project_id: sys_uuid.UUID
) -> dict[str, tp.Any]:
    response = _core_request(
        "GET", f"/v1/em/services/{service_uuid}", 200, "read managed Core Service"
    )
    try:
        service = response.json()
    except ValueError as error:
        raise models.PGValidationError(
            details="Core returned an invalid Service response"
        ) from error
    if service.get("project_id") != str(project_id):
        raise models.PGValidationError(details="service belongs to another project")
    return service


def _update_core_service(service_uuid: sys_uuid.UUID, target_status: str) -> None:
    _core_request(
        "PUT",
        f"/v1/em/services/{service_uuid}",
        200,
        "update managed Core Service",
        json={"target_status": target_status},
    )


class AttachedPGInstanceController(
    iam_controllers.PolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    __policy_service_name__ = "exordos_db"
    __policy_name__ = "attached_pg_instance"

    __resource__ = ra_resources.ResourceByRAModel(
        model_class=models.AttachedPGInstance,
        convert_underscore=False,
        process_filters=True,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                "status": {constants.ALL: field_p.Permissions.RO},
                "observed_version": {constants.ALL: field_p.Permissions.RO},
                "is_replica": {constants.ALL: field_p.Permissions.RO},
                "error": {constants.ALL: field_p.Permissions.RO},
                "last_checked_at": {constants.ALL: field_p.Permissions.RO},
            },
        ),
    )

    _connection_fields = frozenset(
        {
            "mode",
            "host",
            "port",
            "database",
            "username",
            "password_secret",
            "sslmode",
            "target_status",
        }
    )
    _management_fields = frozenset({"mode", "service", "target_status"})

    @staticmethod
    def _reconcile_service(
        instance: models.AttachedPGInstance, target_status: str | None
    ) -> None:
        if instance.mode != "managed":
            if instance.service is not None or target_status is not None:
                raise models.PGValidationError(
                    details="service and target_status require managed mode"
                )
            instance.target_status = None
            return
        if instance.service is None:
            raise models.PGValidationError(
                details="service is required in managed mode"
            )
        service = _read_core_service(instance.service, instance.project_id)
        current_status = service.get("target_status")
        if target_status is not None and target_status != current_status:
            _update_core_service(instance.service, target_status)
            current_status = target_status
        if current_status not in ("enabled", "disabled"):
            raise models.PGValidationError(
                details="Core Service has no valid target_status"
            )
        instance.target_status = current_status

    @staticmethod
    def _check_connection(instance: models.AttachedPGInstance) -> None:
        password = _read_password_secret(
            instance.password_secret, instance.project_id
        )
        attached_pg.check_connection(instance, password)

    def create(self, **kwargs: tp.Any) -> models.AttachedPGInstance:
        target_status = kwargs.get("target_status")
        kwargs = self._apply_autovalues(kwargs)
        instance = self.model(**kwargs)
        self._reconcile_service(instance, target_status)
        self._check_connection(instance)
        instance.insert()
        return instance

    def update(
        self, uuid: sys_uuid.UUID, **kwargs: tp.Any
    ) -> models.AttachedPGInstance:
        instance = self.get(uuid=uuid)
        target_status = kwargs.get("target_status")
        kwargs = self._apply_autovalues(kwargs)
        instance.update_dm(values=kwargs)
        if instance.mode != "managed" and "mode" in kwargs:
            instance.service = None
            instance.target_status = None
        if self._management_fields & kwargs.keys():
            self._reconcile_service(instance, target_status)
        if self._connection_fields & kwargs.keys():
            self._check_connection(instance)
        instance.update()
        return instance


class PGVersionController(
    iam_controllers.PolicyBasedWithoutProjectController,
    ra_controllers.BaseResourceControllerPaginated,
):
    __policy_service_name__ = "exordos_db"
    __policy_name__ = "pg_version"

    __resource__ = ra_resources.ResourceByRAModel(
        model_class=models.PGVersion,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={"version_ref": {constants.ALL: field_p.Permissions.RO}},
        ),
        convert_underscore=False,
        process_filters=True,
    )


class PGInstanceController(
    iam_controllers.PolicyBasedController,
    ra_controllers.BaseResourceControllerPaginated,
):
    __policy_service_name__ = "exordos_db"
    __policy_name__ = "pg_instance"

    __resource__ = ra_resources.ResourceByRAModel(
        model_class=models.PGInstance,
        convert_underscore=False,
        process_filters=True,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                "status": {constants.ALL: field_p.Permissions.RO},
                "ipsv4": {constants.ALL: field_p.Permissions.RO},
                "roles_imported": {constants.ALL: field_p.Permissions.HIDDEN},
                "restore_status": {constants.ALL: field_p.Permissions.RO},
                "patroni_password": {constants.ALL: field_p.Permissions.HIDDEN},
            },
        ),
    )


class PGDatabaseController(
    iam_controllers.NestedPolicyBasedController,
    ra_controllers.BaseNestedResourceControllerPaginated,
):
    __policy_service_name__ = "exordos_db"
    __policy_name__ = "database"
    __pr_name__ = "instance"

    __resource__ = ra_resources.ResourceByRAModel(
        model_class=models.PGDatabase,
        convert_underscore=False,
        process_filters=True,
    )


class PGBackupPolicyController(
    iam_controllers.NestedPolicyBasedController,
    ra_controllers.BaseNestedResourceControllerPaginated,
):
    __policy_service_name__ = "exordos_db"
    __policy_name__ = "backup_policy"
    __pr_name__ = "instance"

    __resource__ = ra_resources.ResourceByRAModel(
        model_class=models.PGBackupPolicy,
        convert_underscore=False,
        process_filters=True,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                "status": {constants.ALL: field_p.Permissions.RO},
                "error": {constants.ALL: field_p.Permissions.RO},
            },
        ),
    )


class PasswordRequiredError(ra_exc.ValidationErrorException):
    message = "password is required"


class PGUserController(
    iam_controllers.NestedPolicyBasedController,
    ra_controllers.BaseNestedResourceControllerPaginated,
):
    __policy_service_name__ = "exordos_db"
    __policy_name__ = "user"
    __pr_name__ = "instance"

    __resource__ = ra_resources.ResourceByRAModel(
        model_class=models.PGUser,
        convert_underscore=False,
        process_filters=True,
        fields_permissions=field_p.FieldsPermissions(
            default=field_p.Permissions.RW,
            fields={
                "password_hash": {constants.ALL: field_p.Permissions.HIDDEN},
            },
        ),
    )

    # Only users imported from a restored cluster have no password, the API
    # asks for one as it always did
    def create(self, **kwargs):
        if kwargs.get("password") is None:
            raise PasswordRequiredError()
        return super().create(**kwargs)

    def update(self, parent_resource, uuid, **kwargs):
        if "password" in kwargs and kwargs["password"] is None:
            raise PasswordRequiredError()
        return super().update(parent_resource, uuid, **kwargs)
