"""Platform I/O of the asset-model tools.

The tables of the asset model (collector_core >= 4.0) are keyed by generated
ids, not by gateway: asset types and assets belong to the project, and only
``connections`` names a gateway. So unlike ``AssetStore`` these reads are
project-wide; which rows the tools may change is decided in ``model.py``.

Same conventions as ``store.py``: every method catches SDK errors and returns
``(value, error)``; reads use the ``{"latest": True}`` marker and never filter
on ``deleted``; writes rely on the fleetdb carry-over merge for entity tables
(a column the payload omits keeps its value, an explicit null clears it), and
every append passes an invariant choke point first.
"""

import asyncio

from .store import (
    PLATFORM_COLUMNS,
    RUNTIME_KEYS,
    _error_text,
    _judge,
    drop_secret_placeholders,
)

# The tables and their entity keys (maintainLatestFlagFor).
CONNECTIONS = "connections"
ASSET_TYPES = "asset_types"
TYPE_DATAPOINTS = "asset_type_datapoints"
ASSETS = "asset_instances"
ASSET_DATAPOINTS = "asset_datapoints"
RESOLVED = "resolved_datapoints"
STATUS = "asset_status"

KEYS = {
    CONNECTIONS: ("connection_id",),
    ASSET_TYPES: ("asset_type_id",),
    TYPE_DATAPOINTS: ("asset_type_id", "datapoint_id"),
    ASSETS: ("asset_id",),
    ASSET_DATAPOINTS: ("asset_id", "datapoint_id"),
    RESOLVED: ("asset_id", "datapoint_id"),
    STATUS: ("asset_id",),
}

# The tables these tools write; the other two are the gateway's.
WRITABLE = (CONNECTIONS, ASSET_TYPES, TYPE_DATAPOINTS, ASSETS, ASSET_DATAPOINTS)

# One read returns at most this many rows (the SDK's limit; collector_core
# reads with the same).
READ_LIMIT = 10000


class ModelStore:
    """Reads and writes the asset-model tables. Never raises."""

    def __init__(self, ironflock, device_key, verify_retry_delay=1.0):
        self.ironflock = ironflock
        self.device_key = int(device_key)
        self.verify_retry_delay = verify_retry_delay

    async def notify(self, message, level="info", user_message=None):
        """Best-effort operator toast; a failed toast never fails the
        operation it reports on."""
        try:
            await self.ironflock.report_error(
                message, level=level, user_message=user_message
            )
        except Exception as e:
            print(f"config_core: toast failed ({e}): {message}")

    # -------------------------------------------------------------- reads

    async def read(self, table, **equals):
        """(rows, error) -- the latest row per entity of ``table``, live and
        deleted, optionally narrowed by ``column=value`` filters."""
        params = {
            "limit": READ_LIMIT,
            "filterAnd": [
                {"latest": True},
                *(
                    {"column": column, "operator": "=", "value": value}
                    for column, value in equals.items()
                ),
            ],
        }
        try:
            rows = await self.ironflock.getHistory(table, params)
        except Exception as e:
            return [], _error_text(e)
        if rows is None:
            return [], f"reading {table} failed (no response from the platform)"
        return list(rows), None

    # ------------------------------------------------------------- writes

    def check_payload(self, table, payload):
        """Poison-row invariants for an append; a problem string or None.
        A gateway follows these tables live, so a row without its key would
        be useless at best and break a subscription handler at worst."""
        if table not in WRITABLE:
            return f"{table} is not written by these tools"
        for column in KEYS[table]:
            value = payload.get(column)
            if not isinstance(value, str) or not value.strip():
                return f"payload must carry a non-empty {column}"
        if not payload.get("tsp"):
            return "payload must carry a tsp"
        for column in PLATFORM_COLUMNS:
            if column != "tsp" and column in payload:
                return f"platform column {column} must not be written"
        for key in RUNTIME_KEYS:
            if key in payload:
                return f"runtime key {key} must not be written"
        if "deleted" in payload and not isinstance(payload["deleted"], bool):
            return "payload deleted flag must be a real boolean"
        by = payload.get("configured_by")
        if not isinstance(by, str) or not by:
            return "payload must carry configured_by"
        if table == CONNECTIONS and "gateway_id" in payload \
                and payload["gateway_id"] != self.device_key:
            return (
                f"payload gateway_id must be this gateway's device key "
                f"({self.device_key}), got {payload.get('gateway_id')!r}"
            )
        return None

    async def append(self, table, payload):
        """(acked, error) -- append one row after the invariant check. A
        column holding the secret placeholder is dropped (carry-over keeps
        the stored secret)."""
        payload = drop_secret_placeholders(payload)
        problem = self.check_payload(table, payload)
        if problem:
            return False, f"internal invariant violated: {problem}"
        try:
            result = await self.ironflock.append_to_table(table, payload)
        except Exception as e:
            return False, _error_text(e)
        if result is None:
            return False, f"append to {table} was not acknowledged"
        return True, None

    # ------------------------------------------------------------- verify

    async def verify(self, table, written, **equals):
        """Read back and judge our writes.

        ``written`` maps an entity key (a tuple of the table's key values)
        to the tsp we stamped; ``equals`` narrows the read (e.g. one
        asset's datapoint rows). Returns ``{key: (verdict, row, detail)}``
        with verdicts "verified", "superseded" (a newer row by someone else
        landed after ours) or "unverified" (not visible after one retry)."""
        key_columns = KEYS[table]
        results, detail_text = {}, None
        for attempt in (0, 1):
            rows, err = await self.read(table, **equals)
            if err is not None:
                detail_text = err
            else:
                by_key = {
                    tuple(str(r.get(c)) for c in key_columns): r for r in rows
                }
                for key, tsp in written.items():
                    if key in results:
                        continue
                    row = by_key.get(tuple(str(k) for k in key))
                    verdict, detail = _judge(row, tsp)
                    if verdict == "verified":
                        results[key] = ("verified", row, None)
                    elif verdict == "superseded":
                        authid = (row or {}).get("authid")
                        results[key] = (
                            "superseded", row,
                            f"a newer write by {authid or 'another writer'} "
                            "landed after ours",
                        )
                    else:
                        detail_text = detail
            if len(results) == len(written):
                return results
            if attempt == 0 and self.verify_retry_delay:
                await asyncio.sleep(self.verify_retry_delay)
        for key in written:
            results.setdefault(key, ("unverified", None, detail_text))
        return results
