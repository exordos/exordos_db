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

import enum
import re
import secrets
import typing as tp

from gcl_sdk.agents.universal.dm import models as ua_models
from restalchemy.common import exceptions as ra_exc
from restalchemy.dm import filters as dm_filters
from restalchemy.dm import models
from restalchemy.dm import properties
from restalchemy.dm import relationships
from restalchemy.dm import types

from exordos_db.common import audit as audit_models
from exordos_db.common import utils as u
from exordos_db.common import version_ref as vr
from exordos_db.common.pg_auth import passwd
from exordos_db.user_api.dm import backups


class PGValidationError(ra_exc.ValidationErrorException):
    message = "%(details)s"


class PGStatus(str, enum.Enum):
    NEW = "NEW"
    IN_PROGRESS = "IN_PROGRESS"
    ACTIVE = "ACTIVE"
    ERROR = "ERROR"


class PGNameType(types.BaseCompiledRegExpTypeFromAttr):
    # https://www.postgresql.org/docs/current/sql-syntax-lexical.html#SQL-SYNTAX-IDENTIFIERS
    pattern = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,62}$")


class PGRoleNameType(types.BaseCompiledRegExpTypeFromAttr):
    # NOTE: don't forget to update dataplane filters too!
    # pg_*, dbaas_*, postgres are reserved names (use dbaas_* for our needs)
    pattern = re.compile(
        r"^(?!pg_)(?!dbaas_)(?!postgres$)[a-zA-Z_][a-zA-Z0-9_$]{0,62}$"
    )


class PGVersion(
    models.ModelWithUUID,
    models.ModelWithNameDesc,
    models.ModelWithTimestamp,
    audit_models.AuditLogSQLStorableMixin,
    ua_models.TargetResourceMixin,
):
    __tablename__ = "postgres_versions"
    __audit_resource_type__ = "postgres_versions"

    image = properties.property(types.String(max_length=2048))
    version_ref = properties.property(types.String(max_length=4096), default="")

    def insert(self, session=None):
        self.version_ref = vr.build_version_ref(str(self.uuid), self.image)
        super().insert(session=session)

    def update(self, session=None, force=False):
        self.version_ref = vr.build_version_ref(str(self.uuid), self.image)
        super().update(session=session, force=force)


class PGInstance(
    models.ModelWithUUID,
    models.ModelWithNameDesc,
    models.ModelWithProject,
    models.ModelWithTimestamp,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "postgres_instances"
    __audit_resource_type__ = "postgres_instances"

    name = properties.property(types.String(min_length=1, max_length=255))
    status = properties.property(
        types.Enum([status.value for status in PGStatus]),
        default=PGStatus.NEW.value,
    )
    ipsv4 = properties.property(
        types.TypedList(types.String(max_length=15)),
        default=list,
    )
    cpu = properties.property(types.Integer(min_value=1, max_value=128))
    ram = properties.property(types.Integer(min_value=512, max_value=1024**3))
    disk_size = properties.property(types.Integer(min_value=8, max_value=1024**3))
    # TODO: restrict shrink/support shrink
    nodes_number = properties.property(types.Integer(min_value=1, max_value=16))
    sync_replica_number = properties.property(
        types.Integer(min_value=0, max_value=15), default=1
    )
    version = relationships.relationship(PGVersion, required=True, read_only=True)
    version_ref = properties.property(types.String(max_length=4096), default="")
    # Bootstrap the cluster from a backup instead of an empty database
    restore_from = properties.property(
        backups.RESTORE_SOURCE_TYPE, default=None, read_only=True
    )
    # Users and databases of a restored cluster exist on the data plane
    # before the control plane knows them. They aren't managed (so aren't
    # dropped) until they are imported.
    roles_imported = properties.property(types.Boolean(), default=False)
    # {"phase": ..., "error": ...} of the restore of a new instance as its
    # nodes report it, None when there is none in progress
    restore_status = properties.property(types.AllowNone(types.Dict()), default=None)
    # None is retained for legacy multi-node clusters until a coordinated
    # authentication cutover is supported. Never generate secrets on load.
    patroni_password = properties.property(
        types.AllowNone(types.String(min_length=64, max_length=64)),
        default=None,
        read_only=True,
    )

    def insert(self, session: tp.Any = None) -> None:
        self._validate_version_ref()
        self.properties["patroni_password"].set_value_force(secrets.token_hex(32))
        super().insert(session=session)

    def _validate_version_ref(self):
        # Empty references retain the legacy related-version image fallback.
        if self.version_ref and self.version_ref != vr.build_version_ref(
            str(self.version.uuid), self.version.image
        ):
            raise PGValidationError(
                details="version_ref must match the selected version UUID and image"
            )

    def get_resource_ignore_fields(self) -> set[str]:
        # Core resource reports and the PG resource carry no Raft credentials.
        return {"patroni_password"}

    def restore_failed(self) -> bool:
        return self.restore_status is not None and bool(self.restore_status["error"])

    def get_users(self, session=None):
        return PGUser.objects.get_all(
            session=session, filters={"instance": dm_filters.EQ(self)}
        )

    def get_databases(self, session=None):
        return PGDatabase.objects.get_all(
            session=session, filters={"instance": dm_filters.EQ(self)}
        )

    def get_backup_policy(self, session=None):
        # One per instance for now, see PGBackupPolicy
        return PGBackupPolicy.objects.get_one_or_none(
            session=session, filters={"instance": dm_filters.EQ(self)}
        )

    def _validate_update(self, session=None):
        disk_size = self.properties["disk_size"]
        if disk_size.is_dirty() and disk_size.old_value > self.disk_size:
            raise NotImplementedError("disk_size shrink is not supported yet")

    def update(self, session=None, force=False):
        self._validate_update(session=session)
        # Allow unrelated updates while a changed image propagates to consumers.
        if self.properties["version_ref"].is_dirty():
            self._validate_version_ref()
        super().update(session=session, force=force)

    def delete(self, session=None, **kwargs):
        u.remove_nested_dm(PGBackupPolicy, "instance", self, session=session)
        u.remove_nested_dm(PGDatabase, "instance", self, session=session)
        u.remove_nested_dm(PGUser, "instance", self, session=session)
        return super().delete(session=session, **kwargs)


class AttachedPGInstance(
    models.ModelWithUUID,
    models.ModelWithNameDesc,
    models.ModelWithProject,
    models.ModelWithTimestamp,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "attached_pg_instances"
    __audit_resource_type__ = "attached_pg_instances"

    name = properties.property(types.String(min_length=1, max_length=255))
    status = properties.property(
        types.Enum([status.value for status in PGStatus]),
        default=PGStatus.NEW.value,
    )
    mode = properties.property(
        types.Enum(["observe", "sql", "managed"]), default="observe"
    )
    service = properties.property(types.AllowNone(types.UUID()), default=None)
    target_status = properties.property(
        types.AllowNone(types.Enum(["enabled", "disabled"])), default=None
    )
    host = properties.property(types.String(min_length=1, max_length=255))
    port = properties.property(types.Integer(min_value=1, max_value=65535), default=5432)
    database = properties.property(
        types.String(min_length=1, max_length=63), default="postgres"
    )
    username = properties.property(types.String(min_length=1, max_length=255))
    password_secret = properties.property(types.UUID(), required=True)
    sslmode = properties.property(
        types.Enum(["disable", "require", "verify-ca", "verify-full"]),
        default="verify-full",
    )
    observed_version = properties.property(
        types.AllowNone(types.String(max_length=64)), default=None
    )
    is_replica = properties.property(types.AllowNone(types.Boolean()), default=None)
    error = properties.property(
        types.AllowNone(types.String(max_length=2048)), default=None
    )
    last_checked_at = properties.property(
        types.AllowNone(types.UTCDateTimeZ()), default=None
    )


class InstanceChildModel(
    models.ModelWithUUID,
    models.ModelWithNameDesc,
    models.ModelWithTimestamp,
    models.ModelWithProject,
    ua_models.TargetResourceMixin,
    audit_models.AuditLogSQLStorableMixin,
):
    instance = relationships.relationship(PGInstance, required=True, read_only=True)

    def touch_parent(self, session=None):
        # Now we enforce dataplane updates via parent model, so we don't need
        #  to implement explicit child entities' resources on dataplane level
        # TODO: optimize and bump only updated_at
        self.instance.update(force=True)

    def insert(self, session=None):
        super().insert(session=session)
        self.touch_parent(session=session)

    def update(self, session=None, force=False):
        super().update(session=session, force=force)
        self.touch_parent(session=session)

    def delete(self, session=None, **kwargs):
        res = super().delete(session=session, **kwargs)
        self.touch_parent(session=session)
        return res


class PGUser(InstanceChildModel):
    __tablename__ = "postgres_users"
    __audit_resource_type__ = "postgres_users"

    name = properties.property(PGRoleNameType(), required=True, read_only=True)
    status = properties.property(
        types.Enum([status.value for status in PGStatus]),
        default=PGStatus.ACTIVE.value,
    )
    # None for users imported from a restored cluster until it's set
    password = properties.property(
        types.AllowNone(types.String(min_length=8, max_length=99)),
        default=None,
    )
    password_hash = properties.property(types.String(min_length=1, max_length=512))

    def _update_pw_hash(self):
        if self.password is not None:
            self.password_hash = passwd.scram_sha_256(self.password)
        elif self.password_hash is None:
            raise ValueError("password is required")

    def insert(self, session=None):
        self._update_pw_hash()
        super().insert(session=session)

    def update(self, session=None, force=False):
        self._update_pw_hash()
        super().update(session=session, force=force)


class PGDatabase(InstanceChildModel):
    __tablename__ = "postgres_databases"
    __audit_resource_type__ = "postgres_databases"

    name = properties.property(PGNameType(), required=True)
    status = properties.property(
        types.Enum([status.value for status in PGStatus]),
        default=PGStatus.ACTIVE.value,
    )
    owner = relationships.relationship(PGUser, required=True)


class PGBackupPolicy(InstanceChildModel):
    """Continuous WAL archiving and periodic backups of the instance.

    A resource of its own rather than a field of the instance, so that
    backups can be turned on by other than the owner of the instance, e.g.
    by an element next to the one that created it. There is one policy per
    instance for now, it goes to the first pgBackRest repository.
    """

    __tablename__ = "postgres_backup_policies"
    __audit_resource_type__ = "postgres_backup_policies"

    storage = properties.property(backups.STORAGE_TYPE, required=True)
    full_interval_hours = properties.property(
        types.Integer(min_value=1, max_value=8784),
        default=168,
    )
    incr_interval_hours = properties.property(
        types.Integer(min_value=1, max_value=8784),
        default=24,
    )
    retention_full = properties.property(
        types.Integer(min_value=1, max_value=365),
        default=2,
    )
    # As the primary reports it: NEW until it has, then ACTIVE or ERROR
    status = properties.property(
        types.Enum([status.value for status in PGStatus]),
        default=PGStatus.NEW.value,
    )
    # Why the last attempt to use the storage failed
    error = properties.property(
        types.AllowNone(types.String(max_length=2048)), default=None
    )

    def pgbackrest_repo_options(self) -> dict[str, str]:
        return {
            **self.storage.storage_repo_options(),
            "repo1-retention-full": str(self.retention_full),
        }


# class PGDatabasePrivilege(str, enum.Enum):
#     ALL = "ALL"
#     CREATE = "CREATE"
#     CONNECT = "CONNECT"
#     TEMPORARY = "TEMPORARY"


# class PGTablePrivilege(str, enum.Enum):
#     ALL = "ALL"
#     SELECT = "SELECT"
#     INSERT = "INSERT"
#     UPDATE = "UPDATE"
#     DELETE = "DELETE"
#     TRUNCATE = "TRUNCATE"
#     REFERENCES = "REFERENCES"
#     TRIGGER = "TRIGGER"
#     MAINTAIN = "MAINTAIN"


# class DatabaseEntity(types_dynamic.AbstractKindModel):
#     KIND = "DATABASE"

#     privileges = properties.property(
#         types.TypedList(types.Enum([v.value for v in PGDatabasePrivilege])),
#         default=[PGDatabasePrivilege.ALL.value],
#     )

#     @property
#     def name(self):
#         # TODO: different kinds (for ex. tables) will have `name` prop
#         return ""


# class PGUserPrivilege(
#     models.ModelWithUUID,
#     models.ModelWithTimestamp,
#     orm.SQLStorableMixin,
# ):

#     __tablename__ = "postgres_user_privileges"
#     user = relationships.relationship(PGUser, required=True)
#     database = relationships.relationship(PGDatabase, required=True)
#     entity = properties.property(
#         types_dynamic.KindModelSelectorType(
#             types_dynamic.KindModelType(DatabaseEntity),
#         ),
#         required=True,
#     )
