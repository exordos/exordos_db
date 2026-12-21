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

import uuid

ATTACHED = "/v1/attached_pg_instances/"
PASSWORDS = "/v1/secret/passwords/"


def test_attach_check_update_and_detach(api, instances):
    cluster = instances("attached-source", nodes=1)
    password = "attached-observer-password"
    cluster.create_user("attached_observer", password)
    host = cluster.leader()
    secret = api.core_call(
        "POST",
        PASSWORDS,
        {
            "name": f"attached-{uuid.uuid4().hex[:8]}",
            "project_id": api.project_id,
            "method": "MANUAL",
            "value": password,
        },
        201,
    ).json()
    attached_uuid = None
    try:
        body = {
            "name": "attached-stage",
            "project_id": api.project_id,
            "host": host,
            "port": 5432,
            "database": "postgres",
            "username": "attached_observer",
            "password_secret": secret["uuid"],
            "sslmode": "disable",
            "mode": "sql",
        }
        attached = api.call("POST", ATTACHED, body, 201).json()
        attached_uuid = attached["uuid"]
        assert attached["status"] == "ACTIVE", attached
        assert attached["observed_version"]
        assert attached["is_replica"] is False
        assert password not in str(attached)

        listed = api.get(ATTACHED)
        assert attached_uuid in {item["uuid"] for item in listed}

        broken = api.call(
            "PUT", f"{ATTACHED}{attached_uuid}", {"port": 1}, 200
        ).json()
        assert broken["status"] == "ERROR"
        assert broken["error"]

        recovered = api.call(
            "PUT", f"{ATTACHED}{attached_uuid}", {"port": 5432}, 200
        ).json()
        assert recovered["status"] == "ACTIVE", recovered
        assert recovered.get("error") is None

        api.call("DELETE", f"{ATTACHED}{attached_uuid}", expect=204)
        attached_uuid = None
        assert cluster.sql("SELECT 1", ip=host) == "1"
    finally:
        if attached_uuid is not None:
            api.call("DELETE", f"{ATTACHED}{attached_uuid}")
        api.core_call("DELETE", f"{PASSWORDS}{secret['uuid']}")
