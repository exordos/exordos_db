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
from __future__ import annotations

import datetime
import typing as tp
from urllib import parse

import psycopg

if tp.TYPE_CHECKING:
    from exordos_db.user_api.dm import models


def _safe_error(error: Exception, password: str) -> str:
    message = f"{type(error).__name__}: {error}"
    secrets = {
        password,
        parse.quote(password, safe=""),
        parse.quote_plus(password),
    }
    for secret in secrets:
        if secret:
            message = message.replace(secret, "<redacted>")
    return message[:2048]


def check_connection(instance: models.AttachedPGInstance, password: str) -> None:
    instance.last_checked_at = datetime.datetime.now(datetime.timezone.utc)
    instance.observed_version = None
    instance.is_replica = None
    try:
        with psycopg.connect(
            host=instance.host,
            port=instance.port,
            dbname=instance.database,
            user=instance.username,
            password=password,
            sslmode=instance.sslmode,
            connect_timeout=5,
            application_name="exordos_db_attached_observer",
        ) as connection:
            if instance.mode in ("sql", "managed"):
                row = connection.execute(
                    "SELECT current_setting('server_version'), pg_is_in_recovery()"
                ).fetchone()
                assert row is not None
                version, is_replica = row
            else:
                connection.execute("SELECT 1")
    except (psycopg.Error, OSError) as error:
        instance.status = "ERROR"
        instance.error = _safe_error(error, password)
    else:
        instance.status = "ACTIVE"
        instance.error = None
        if instance.mode in ("sql", "managed"):
            instance.observed_version = version
            instance.is_replica = is_replica
