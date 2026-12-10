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
"""pgBackRest on the data plane.

The control plane sends a backup spec:

    {
        "stanza": "<instance uuid>",
        "options": {"repo1-type": "s3", ...},
        "schedule": {"full_interval_hours": 168, "incr_interval_hours": 24},
    }

The agent renders it into pgbackrest.conf and keeps the spec next to it, so
both the agent and the backup timer read the applied state from one place.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import typing as tp

from exordos_db.common import constants as cc

LOG = logging.getLogger(__name__)

CONF_DIR = "/etc/pgbackrest"
CONF_FILE = f"{CONF_DIR}/pgbackrest.conf"
SPEC_FILE = f"{CONF_DIR}/exordos_backup.json"
# Delivered by the control plane before the cluster is bootstrapped
RESTORE_SPEC_FILE = f"{CONF_DIR}/exordos_restore.json"
# The restore config is referenced by restore_command until the recovery
# ends, so it lives next to the data until the agent sees a primary
RESTORE_CONF_FILE = f"{cc.PATRONI_DIR}/pgbackrest-restore.conf"
# The progress of the restore a cluster is bootstrapped with, see
# exordos_db.cmd.pg_restore; removed once the node is a primary
RESTORE_STATE_FILE = f"{cc.PATRONI_DIR}/exordos_restore_state.json"
# Why the last attempt to reach the repository failed: the agent creating
# the stanza or the backup timer. In a directory of postgres, so both may
# replace it; the first line of a pgBackRest error only, no credentials.
BACKUP_ERROR_FILE = f"{cc.PATRONI_DIR}/exordos_backup_error.txt"
# Errors reach the API, a pgBackRest error may be long
ERROR_MAX_LENGTH = 1024
# Fingerprint of the repository the stanza was created in on this node
STANZA_MARKER_FILE = f"{cc.WORK_DIR}/backup_stanza.sha256"
# The backups of the stanza and the last run of the backup timer, written by
# the timer on the primary, see docs/monitoring.md
METRICS_FILE = f"{cc.NODE_EXPORTER_TEXTFILE_DIR}/exordos_db_backup.prom"

PG_DATA_DIR = f"{cc.PATRONI_DIR}/data"
PG_SOCKET_DIR = "/var/run/postgresql"

DISABLED_ARCHIVE_COMMAND = ":"
# How old the archived WAL may get, i.e. how much a restore to the latest
# moment loses. PostgreSQL doesn't switch a segment nothing was written to.
ARCHIVE_TIMEOUT = "300s"

FIXED_GLOBAL_OPTIONS = {
    "archive-async": "y",
    "spool-path": "/var/spool/pgbackrest",
    "log-path": "/var/log/pgbackrest",
    "log-level-console": "warn",
    "log-level-file": "info",
    "compress-type": "zst",
    "process-max": "2",
    "start-fast": "y",
    "delta": "y",
}


class PgBackRestError(RuntimeError):
    pass


def archive_command(spec: dict[str, tp.Any] | None) -> str:
    if spec is None:
        return DISABLED_ARCHIVE_COMMAND
    return f"pgbackrest --stanza={spec['stanza']} archive-push %p"


def archive_timeout(spec: dict[str, tp.Any] | None) -> str:
    # Switching segments early is of no use without archiving
    return "0" if spec is None else ARCHIVE_TIMEOUT


def _check_line(key: str, value: str) -> None:
    if any(c in f"{key}{value}" for c in "\r\n"):
        raise ValueError(f"Line break in pgBackRest option {key}")


def render_config(spec: dict[str, tp.Any]) -> str:
    options = {**FIXED_GLOBAL_OPTIONS, **spec["options"]}
    lines = ["[global]"]
    for key in sorted(options):
        _check_line(key, options[key])
        lines.append(f"{key}={options[key]}")

    _check_line("stanza", spec["stanza"])
    lines += [
        "",
        f"[{spec['stanza']}]",
        f"pg1-path={PG_DATA_DIR}",
        f"pg1-socket-path={PG_SOCKET_DIR}",
    ]
    return "\n".join(lines) + "\n"


def repo_fingerprint(spec: dict[str, tp.Any]) -> str:
    """Identify the repository and stanza, ignoring unrelated options."""
    repo = {k: v for k, v in spec["options"].items() if k.startswith("repo")}
    data = json.dumps({"stanza": spec["stanza"], "repo": repo}, sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()


def _read(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read()
    except FileNotFoundError:
        return None


def _write(path: str, content: str, mode: int, group: str | None) -> None:
    """Replace the file at once. `group` makes it root's with that group."""
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(content)
    os.chmod(tmp, mode)
    if group is not None:
        shutil.chown(tmp, user="root", group=group)
    os.replace(tmp, path)


def _remove(path: str) -> bool:
    try:
        os.remove(path)
    except FileNotFoundError:
        return False
    return True


def load_spec(path: str = SPEC_FILE) -> dict[str, tp.Any] | None:
    content = _read(path)
    return None if content is None else json.loads(content)


def apply_spec(spec: dict[str, tp.Any] | None) -> bool:
    """Bring the config files to the spec, return whether anything changed."""
    if spec is None:
        removed = _remove(CONF_FILE)
        return _remove(SPEC_FILE) or removed

    config = render_config(spec)
    if load_spec() == spec and _read(CONF_FILE) == config:
        return False

    os.makedirs(CONF_DIR, exist_ok=True)
    # Both carry repository credentials
    _write(CONF_FILE, config, 0o640, "postgres")
    _write(SPEC_FILE, json.dumps(spec, sort_keys=True), 0o640, "postgres")
    return True


def stanza_ready(spec: dict[str, tp.Any]) -> bool:
    marker = _read(STANZA_MARKER_FILE)
    return marker is not None and marker.strip() == repo_fingerprint(spec)


def mark_stanza_ready(spec: dict[str, tp.Any] | None) -> None:
    if spec is None:
        _remove(STANZA_MARKER_FILE)
        return
    _write(STANZA_MARKER_FILE, repo_fingerprint(spec), 0o644, "root")


def run(
    stanza: str,
    *args: str,
    timeout: float | None = 600,
) -> str:
    cmd = ["pgbackrest", f"--stanza={stanza}", *args]
    # The agent runs as root, the backup timer as postgres
    if os.geteuid() == 0:
        cmd = ["runuser", "-u", "postgres", "--", *cmd]

    LOG.info("Running %s", " ".join(cmd))
    result = subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, check=False
    )
    if result.returncode != 0:
        output = result.stderr.strip() or result.stdout.strip()
        # The cause follows the warnings, from the line of the error on
        start = output.rfind("\n", 0, max(output.find("ERROR:"), 0)) + 1
        raise PgBackRestError(
            f"{' '.join(args)} failed with code {result.returncode}: {output[start:]}"
        )
    return result.stdout


def write_restore_config(spec: dict[str, tp.Any]) -> None:
    # Written by the restore command running as postgres
    fd = os.open(RESTORE_CONF_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(render_config(spec))


def remove_restore_config() -> bool:
    return _remove(RESTORE_CONF_FILE)


def error_text(error: BaseException | str) -> str:
    """Shorten an error to report it to the control plane.

    Only the first line: pgBackRest follows an HTTP error with the request
    and the response, of an endpoint the user may have pointed anywhere.
    """
    text = str(error).strip().split("\n", 1)[0]
    return text if len(text) <= ERROR_MAX_LENGTH else f"{text[:ERROR_MAX_LENGTH]}..."


def load_backup_error() -> str | None:
    return _read(BACKUP_ERROR_FILE)


def save_backup_error(error: BaseException | str) -> None:
    _write(BACKUP_ERROR_FILE, error_text(error), 0o644, None)


def clear_backup_error() -> bool:
    return _remove(BACKUP_ERROR_FILE)


def _label(value: tp.Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render_metrics(
    info: dict[str, tp.Any] | None,
    missing: list[str] | None,
    succeeded: bool,
    now: float,
) -> str:
    """Render the metrics of the backups in the Prometheus text format.

    `info` is the stanza of `pgbackrest info --output=json`, None when the
    repository couldn't be read; `missing` the WAL segments missing from the
    archive since the last backup, None when not checked.
    """
    metrics: dict[str, tuple[str, list[tuple[str, float]]]] = {}

    def add(name: str, help_: str, value: float, **labels: tp.Any) -> None:
        samples = metrics.setdefault(f"exordos_db_backup_{name}", (help_, []))[1]
        text = ",".join(f'{k}="{_label(v)}"' for k, v in labels.items())
        samples.append((f"{{{text}}}" if text else "", value))

    add("run_timestamp_seconds", "When the backup timer last ran.", now)
    add(
        "run_success",
        "Whether the last run of the backup timer reached the repository and took the backup due.",
        int(succeeded),
    )

    backups = (info or {}).get("backup") or []
    for b in backups:
        labels = {"backup_name": b["label"], "backup_type": b["type"]}
        add(
            "start_timestamp_seconds",
            "When a backup started.",
            b["timestamp"]["start"],
            **labels,
        )
        add(
            "stop_timestamp_seconds",
            "When a backup finished.",
            b["timestamp"]["stop"],
            **labels,
        )
        add(
            "size_bytes",
            "Size of the database in a backup.",
            b["info"]["size"],
            **labels,
        )
        add(
            "repo_delta_bytes",
            "What a backup added to the repository, compressed.",
            b["info"]["repository"]["delta"],
            **labels,
        )
        add(
            "error",
            "Whether a backup has pages with checksum errors, it restores all the same.",
            int(bool(b.get("error"))),
            **labels,
        )

    # A full backup counts as a differential and an incremental one too, as
    # a differential one counts as an incremental one
    covers = {
        "full": {"full"},
        "diff": {"full", "diff"},
        "incr": {"full", "diff", "incr"},
    }
    for kind, kinds in covers.items():
        stops = [b["timestamp"]["stop"] for b in backups if b["type"] in kinds]
        if stops:
            add(
                "last_completion_timestamp_seconds",
                "When the last backup of the type, or a larger one, finished.",
                max(stops),
                backup_type=kind,
            )
    if backups:
        add(
            "recovery_window_start_timestamp_seconds",
            "The earliest moment a restore can reach: the end of the oldest backup.",
            min(b["timestamp"]["stop"] for b in backups),
        )
    if missing is not None:
        add(
            "archive_missing_segments",
            "WAL segments missing from the archive since the last backup.",
            len(missing),
        )

    lines = []
    for name, (help_, samples) in metrics.items():
        lines += [f"# HELP {name} {help_}", f"# TYPE {name} gauge"]
        lines += [f"{name}{labels} {value}" for labels, value in samples]
    return "\n".join(lines) + "\n"


def save_metrics(content: str) -> None:
    # Renamed in place, the collector never reads half of it
    _write(METRICS_FILE, content, 0o644, None)


def remove_metrics() -> bool:
    return _remove(METRICS_FILE)


def load_restore_state() -> dict[str, tp.Any] | None:
    content = _read(RESTORE_STATE_FILE)
    return None if content is None else json.loads(content)


def save_restore_state(state: dict[str, tp.Any]) -> None:
    # Written by the bootstrap running as postgres, no credentials in it
    _write(RESTORE_STATE_FILE, json.dumps(state, sort_keys=True), 0o644, None)


def remove_restore_state() -> bool:
    return _remove(RESTORE_STATE_FILE)


def restore_args(spec: dict[str, tp.Any]) -> list[str]:
    args = [f"--config={RESTORE_CONF_FILE}"]
    if spec["target_time"] is not None:
        args += [
            "--type=time",
            f"--target={spec['target_time']}",
            "--target-action=promote",
        ]
    # Without a target the archive is replayed to its end
    return [*args, "restore"]


def choose_backup_type(
    backups: list[dict[str, tp.Any]],
    schedule: dict[str, int],
    now: float,
) -> str | None:
    """Decide which backup is due, if any.

    `backups` is the `backup` list of `pgbackrest info --output=json`: a
    failed backup isn't there, `error` only flags pages with checksum errors
    in a backup that restores all the same.
    """
    fulls = [b["timestamp"]["stop"] for b in backups if b["type"] == "full"]
    if not fulls or now - max(fulls) >= schedule["full_interval_hours"] * 3600:
        return "full"

    last = max(b["timestamp"]["stop"] for b in backups)
    if now - last >= schedule["incr_interval_hours"] * 3600:
        return "incr"

    return None


# Segments of the default size, 16 MiB, 256 to a WAL file name's middle part
WAL_SEGMENT_SIZE = 16 * 1024 * 1024
SEGMENTS_PER_ID = 0x100000000 // WAL_SEGMENT_SIZE


def _segment(name: str) -> tuple[int, int]:
    """Return the timeline and the number of a WAL segment name."""
    return int(name[:8], 16), int(name[8:16], 16) * SEGMENTS_PER_ID + int(
        name[16:24], 16
    )


def _segment_name(timeline: int, number: int) -> str:
    return (
        f"{timeline:08X}{number // SEGMENTS_PER_ID:08X}{number % SEGMENTS_PER_ID:08X}"
    )


def parse_history(content: str) -> list[tuple[int, int]]:
    """Return the timeline switches of a history file, (parent, switch LSN)."""
    switches = []
    for line in content.splitlines():
        fields = line.split()
        if len(fields) < 2 or line.lstrip().startswith("#"):
            continue
        high, low = fields[1].split("/")
        switches.append((int(fields[0]), (int(high, 16) << 32) + int(low, 16)))
    return switches


def needed_wal(start: str, stop: str, switches: list[tuple[int, int]]) -> list[str]:
    """Return the WAL segments recovery from `start` to `stop` reads.

    `switches` are those of the history file of the timeline of `stop`:
    recovery takes each segment from the latest timeline begun by then.
    """
    timeline, first = _segment(start)
    stop_timeline, last = _segment(stop)
    # Each switch begins the next timeline, the last one that of `stop`
    children = [parent for parent, _ in switches[1:]] + [stop_timeline]
    begins = {
        lsn // WAL_SEGMENT_SIZE: child
        for (_, lsn), child in zip(switches, children, strict=False)
    }

    needed = []
    for number in range(first, last + 1):
        timeline = max(timeline, begins.get(number, timeline))
        needed.append(_segment_name(timeline, number))
    return needed


def archive_gap(stanza: str, info: dict[str, tp.Any]) -> list[str]:
    """Return the WAL segments missing from the archive since the last backup.

    `info` is the stanza of `pgbackrest info --output=json`. Recovery to any
    moment past a missing segment stops before it, until a backup is taken
    past it.
    """
    if not (backups := info.get("backup")):
        return []
    latest = max(backups, key=lambda b: b["timestamp"]["stop"])
    archive = next(
        a for a in info["archive"] if a["database"]["id"] == latest["database"]["id"]
    )

    stop = archive["max"]
    timeline, _ = _segment(stop)
    history = ""
    if timeline > 1:
        history = _read(f"{PG_DATA_DIR}/pg_wal/{timeline:08X}.history")
        if history is None:
            LOG.warning(
                "No history of timeline %s, the archive isn't checked", timeline
            )
            return []
    needed = needed_wal(latest["archive"]["start"], stop, parse_history(history))
    # Segments archive-push still sends, in parallel, aren't lost. Seen
    # before the listing: one that lands in between is in either
    status = f"{PG_DATA_DIR}/pg_wal/archive_status"
    sending = {name for name in needed if os.path.exists(f"{status}/{name}.ready")}

    archived = set()
    for directory in sorted({name[:16] for name in needed}):
        listing = run(
            stanza,
            "--output=json",
            "repo-ls",
            f"archive/{stanza}/{archive['id']}/{directory}",
        )
        archived.update(name[:24] for name in json.loads(listing))
    archived |= sending
    return [name for name in needed if name not in archived]
