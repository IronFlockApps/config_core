"""Register the config RPCs on an injected ironflock SDK handle.

Requires ironflock >= 1.6.0 (proper error propagation on every call). The
registered URI is ``{swarm_key}.{device_key}.{app_key}.{env}.{topic}`` -- the
device key is part of the topic, so the platform routes an agent's tool call
to exactly one gateway's instance, and this instance only ever configures
itself. The SDK replays registrations on reconnect, so one call here is
durable.

Two entry points, one wire contract:

* ``register_asset_tools`` -- the collector preset: the ``assets`` /
  ``datapoints`` (read-only catalog) / ``datapoint_settings`` /
  ``assetstatus`` tables, the collector_core contract columns seeded and
  coerced, the datapoint tools, collector prose.
* ``register_config_tools`` -- the generic form: any named-row config table,
  no seeding beyond what the app declares, no datapoint tools. The wire
  vocabulary (topics ``app_assets.*``, parameter ``asset_name``, response
  fields) is deliberately the same, so agent tool schemas are identical for
  both.

A third entry point serves the asset model of collector_core >= 4.0:

* ``register_asset_model_tools`` -- connections, asset types (as YAML
  documents) and assets with their own datapoint rows, keyed by generated
  ids, on their own topics (``MODEL_TOPICS``). ``write_preset_type`` is the
  seam through which the app's own code writes preset types.
"""

import os

from .handlers import (
    ASSET_NAME_PATTERN,
    ToolConfig,
    _Entity,
    _generic_hints,
    rpc_handlers,
)
from .model import ModelConfig, model_handlers
from .model import write_preset_type as _write_preset_type
from .model_store import ModelStore
from .store import AssetStore

DEFAULT_TOPICS = {
    "list": "app_assets.list",
    "get": "app_assets.get",
    "create": "app_assets.create",
    "update": "app_assets.update",
    "delete": "app_assets.delete",
    "list_datapoints": "app_datapoints.list",
    "set_datapoints": "app_datapoints.set",
}

# The operations a generic entity has -- everything but the datapoint tools.
_CRUD_OPS = ("list", "get", "create", "update", "delete")

# The asset-model tools (register_asset_model_tools): operation -> topic.
MODEL_TOPICS = {
    "list_connections": "app_connections.list",
    "get_connection": "app_connections.get",
    "create_connection": "app_connections.create",
    "update_connection": "app_connections.update",
    "delete_connection": "app_connections.delete",
    "list_types": "app_asset_types.list",
    "get_type": "app_asset_types.get",
    "put_type": "app_asset_types.put",
    "delete_type": "app_asset_types.delete",
    "copy_type": "app_asset_types.copy",
    "export_type": "app_asset_types.export",
    "import_type": "app_asset_types.import",
    "list_assets": "app_asset_instances.list",
    "get_asset": "app_asset_instances.get",
    "create_asset": "app_asset_instances.create",
    "update_asset": "app_asset_instances.update",
    "set_asset_datapoints": "app_asset_instances.set_datapoints",
    "delete_asset": "app_asset_instances.delete",
    "create_asset_with_connection": "app_asset_instances.create_with_connection",
}

# 3.4: the asset-model tools that store a file, registered only when the app
# names a namespace for them (register_asset_model_tools' export_namespace).
# Kept out of MODEL_TOPICS, which apps read as "every topic the gateway
# registers": an app that names no namespace registers exactly what it did.
FILE_TOPICS = {
    "export_type_file": "app_asset_types.export_file",
}


async def register_asset_tools(ironflock, validate, topics=DEFAULT_TOPICS,
                               name_pattern=ASSET_NAME_PATTERN,
                               audit_column=None, max_assets=200,
                               device_key=None,
                               settings_table="datapoint_settings",
                               clear_on_delete=()):
    """Register the collector asset CRUD endpoints. Returns the list of
    topics that FAILED to register (empty = success). Never raises: a
    config-tools outage must degrade the assistant, not the app.

    ``validate`` is the app's ONE contribution: (a)sync
    ``validate(config, existing) -> (valid_config, problems)`` -- it owns
    every app-specific rule (columns, drivers, required fields, datapoint
    spec grammar) and may normalize/default the config it returns. No valid
    config means no write.

    What ``validate`` receives differs per path:

    * create -- ``config`` is ``CORE_DEFAULTS`` (the collector contract
      columns ``datapoint_spec``, ``collect_interval``, ``enabled``,
      ``demo_mode``) with the agent's fields on top, plus ``asset_name`` and
      ``gateway_id`` already stamped; ``existing`` is None. An app whose
      assets table does not have those columns is not a collector -- use
      ``register_config_tools`` instead of dropping them in validate.
    * update -- ``config`` is the stored row minus the platform columns
      (``tsp``, ``latest_flag``, ``authid``, ``device_key``) with the
      agent's changes on top; ``existing`` is the full stored row. Nothing
      is seeded here -- the echo-merge supplies the defaults.
    * both -- the agent's input has already been through the
      protected-column partition, the core-column coercion and the secret
      scan, so ``validate`` never sees a write to a protected column.

    Whatever ``validate`` returns is written verbatim once the protected
    columns are re-stamped (``asset_name``, ``gateway_id``, ``deleted``,
    audit column, fresh ``tsp``): anything left in the dict lands in the
    table, anything dropped from it does not.

    ``topics`` may be a partial dict -- missing operations use the defaults;
    an operation mapped to None is skipped entirely (e.g. an app that wants
    no delete tool). ``audit_column`` (e.g. "configured_by") is stamped
    "agent" on every write when the app's data-template declares the column.
    ``device_key`` defaults to the platform-injected DEVICE_KEY env var.

    ``clear_on_delete`` names columns the delete row sets to null - an
    app's ``secret: true`` columns. Without it a delete writes only the
    tombstone and the platform's carry-over merge keeps every other column,
    secrets included: a later board form re-creating the name with an empty
    secret field (which leaves the column out) would inherit the old secret.

    Datapoints (collector_core >= 3.0.0, one writer per table): the
    ``datapoints`` catalog is the gateway's and is only READ;
    ``settings_table`` (default "datapoint_settings") holds the user-owned
    per-datapoint settings, which ``set_datapoints`` writes as partial rows
    and ``list_datapoints`` merges over the catalog. ``settings_table=None``
    drops the ``set_datapoints`` tool (and shows catalog/default values
    only). The audit column, when given, is stamped on settings rows too.
    Deleting an asset writes only its ``assets`` tombstone: the gateway
    soft-deletes the asset's catalog rows itself.

    All operator notification -- registration failures, applied-write audit
    toasts, failure warns -- goes through ``ironflock.report_error``
    directly; there is no report callback.
    """
    merged = dict(DEFAULT_TOPICS)
    merged.update(topics or {})
    wanted = {op: topic for op, topic in merged.items()
              if op in DEFAULT_TOPICS and topic}
    if not settings_table:
        wanted.pop("set_datapoints", None)

    def make_tools(device_key_int):
        store = AssetStore(ironflock, device_key_int,
                           settings_table=settings_table)
        cfg = ToolConfig(validate, name_pattern=name_pattern,
                         audit_column=audit_column, max_assets=max_assets,
                         clear_on_delete=clear_on_delete)
        return store, cfg

    return await _register(ironflock, validate, wanted, device_key,
                           make_tools)


async def register_config_tools(ironflock, validate, table, *,
                                noun="entry", create_defaults=None,
                                status_table=None, topics=None,
                                name_pattern=ASSET_NAME_PATTERN,
                                audit_column=None, max_entries=200,
                                device_key=None, clear_on_delete=()):
    """Register generic config CRUD endpoints for one named-row table.
    Returns the list of topics that FAILED to register (empty = success).
    Never raises: a config-tools outage must degrade the assistant, not
    the app.

    The generic counterpart of ``register_asset_tools`` for apps whose
    config rows are not collector assets. The wire contract is identical --
    default topics ``app_assets.list/get/create/update/delete``, parameter
    ``asset_name``, the same response envelope -- so agent tool schemas and
    prompts written for one work for the other; ``noun`` (e.g.
    "connection") only shapes the prose in hints and operator toasts. There
    are no datapoint tools and none of the collector's column seeding or
    coercion:

    * ``table`` is the app's config table; rows are appended with identity
      ``(gateway_id, asset_name)`` exactly like collector assets.
    * ``create_defaults`` (dict, optional) is seeded UNDER the agent's
      fields on create -- declare only columns your table has; nothing else
      is ever added. On update the stored row is echo-merged instead.
    * ``status_table`` (optional) joins a live status row per entry into
      list/get responses (``live_status``); None omits the field and the
      read.
    * ``validate(config, existing)`` receives on create your
      ``create_defaults`` + the agent's fields + ``asset_name`` and
      ``gateway_id``; on update the stored row (minus platform columns) +
      the agent's changes. The agent's input has been through the
      protected-column partition and the secret scan, but NO type coercion
      -- a string "false" for a boolean column reaches you as-is; coerce in
      validate. The returned dict is written verbatim after the protected
      columns are re-stamped.

    ``topics`` may be a partial dict over list/get/create/update/delete --
    missing operations use the defaults; an operation mapped to None is
    skipped. ``audit_column``, ``device_key`` and ``clear_on_delete`` behave
    as in ``register_asset_tools``; ``max_entries`` caps creations per
    gateway.
    """
    defaults = {op: DEFAULT_TOPICS[op] for op in _CRUD_OPS}
    merged = dict(defaults)
    merged.update(topics or {})
    wanted = {op: topic for op, topic in merged.items()
              if op in defaults and topic}

    entity = _Entity(
        noun=noun,
        create_defaults=dict(create_defaults or {}),
        coerce=None,
        hints=_generic_hints(noun),
    )

    def make_tools(device_key_int):
        store = AssetStore(ironflock, device_key_int, table=table,
                           datapoints_table=None, settings_table=None,
                           status_table=status_table)
        cfg = ToolConfig(validate, name_pattern=name_pattern,
                         audit_column=audit_column, max_assets=max_entries,
                         entity=entity, clear_on_delete=clear_on_delete)
        return store, cfg

    return await _register(ironflock, validate, wanted, device_key,
                           make_tools)


async def register_asset_model_tools(ironflock, *, connection_columns=(),
                                     validate_connection=None,
                                     validate_datapoint=None,
                                     secret_columns=(), topics=None,
                                     name_pattern=ASSET_NAME_PATTERN,
                                     max_connections=200, max_assets=1000,
                                     max_types=500, device_key=None,
                                     bundled_presets=None, import_namespaces=(),
                                     export_namespace=None, address_params_as_text=False):
    """Register the asset-model tools (collector_core >= 4.0 tables:
    ``connections``, ``asset_types``, ``asset_type_datapoints``,
    ``asset_instances``, ``asset_datapoints``; ``resolved_datapoints`` and
    ``asset_status`` are only read). Returns the list of topics that FAILED
    to register (empty = success). Never raises.

    The app contributes:

    * ``connection_columns`` -- its own columns of ``connections`` (driver,
      host, port, ...). The core's are ``name``, ``collect_interval``,
      ``enabled`` and ``demo_mode``; ``connection_id`` and ``gateway_id``
      are set by the tools. Any other column is rejected.
    * ``validate_connection(config, existing) -> (config, problems)`` --
      sync or async, the contract of ``register_asset_tools``' validate:
      ``config`` is the full candidate connection row, ``existing`` the
      stored row or None. Return the (normalized) row or the problems. The
      connection may be another gateway's (``config["gateway_id"]``): the
      hook judges the row, never the gateway it runs on.
    * ``validate_datapoint(datapoint, context) -> (datapoint, problems)`` --
      sync or async, called for every datapoint row a tool writes, of a type
      or of an asset. ``datapoint`` holds the columns of the row (the core's
      plus ``protocol``, a dict; ``change_detection`` on an asset).
      ``context``: ``level`` ("type" or "asset"), ``datapoint_id``,
      ``driver`` and ``connection`` (None for a type datapoint and for an
      asset without a connection), ``asset_type_id``, ``asset`` (None for a
      type), ``merged`` (the row over what the type says, as the gateway
      will merge it), ``inherited`` (True when the datapoint comes from the
      asset's type and the call does not write it) and ``resolved``
      (``merged`` with the asset's address parameters filled in, or None).
      A type datapoint's address may hold ``{name}`` placeholders.
    * ``secret_columns`` -- its ``secret: true`` connection columns: never
      echoed back, nulled on delete.

    ``topics`` may be a partial dict over ``MODEL_TOPICS``; an operation
    mapped to None is skipped. ``name_pattern`` is the rule for connection
    and asset names. ``max_connections`` caps the connections per gateway,
    ``max_assets`` and ``max_types`` the live assets and types of the
    project. ``device_key`` defaults to the DEVICE_KEY env var.

    ``bundled_presets`` (3.3) names the presets the app itself ships and
    writes at its start: a list (or a callable returning one) of
    ``{"preset": name, "asset_type_id": id}``. ``import_type`` refuses a file
    that claims such a preset name or type id, because the app would write
    it back. An app that loads no presets passes nothing.

    Type files in the app's file storage (3.4, see README "Type files in
    the app's file storage"):

    * ``import_namespaces`` -- the file namespaces ``import_type`` may read a
      stored file from (``namespace`` and ``key``, as an IronFlock chat tile
      with ``fileNamespace`` names an attached file). None by default: a
      stored file is then refused (``files_unavailable``) and only pasted
      text is taken.
    * ``export_namespace`` -- the namespace ``export_type_file`` stores an
      exported file in (it must accept ``application/yaml``). The tool, on
      ``FILE_TOPICS["export_type_file"]``, is registered only when this is
      set; ``topics`` may rename or drop it like the others.

    ``address_params_as_text`` (3.6): the tools write an asset's
    ``address_params`` as the text users type on the board (``db=11,
    unit=3``) instead of a JSON object. They read both forms either way;
    only a gateway on collector_core 5.2 or later reads the text, so an app
    sets it together with that pin.
    """
    merged = dict(MODEL_TOPICS)
    if export_namespace:
        merged.update(FILE_TOPICS)
    merged.update({op: topic for op, topic in (topics or {}).items()
                   if op in MODEL_TOPICS or (export_namespace and op in FILE_TOPICS)})
    wanted = {op: topic for op, topic in merged.items()
              if (op in MODEL_TOPICS or op in FILE_TOPICS) and topic}
    for label, hook in (("validate_connection", validate_connection),
                        ("validate_datapoint", validate_datapoint)):
        if hook is not None and not callable(hook):
            await _notify_failure(
                ironflock,
                f"config tools not registered: {label} must be a callable",
            )
            return sorted(wanted.values())

    def build(device_key_int):
        store = ModelStore(ironflock, device_key_int)
        cfg = ModelConfig(
            connection_columns=connection_columns,
            validate_connection=validate_connection,
            validate_datapoint=validate_datapoint,
            secret_columns=secret_columns, name_pattern=name_pattern,
            max_connections=max_connections, max_assets=max_assets,
            max_types=max_types, bundled_presets=bundled_presets,
            import_namespaces=import_namespaces, export_namespace=export_namespace,
            address_params_as_text=address_params_as_text,
        )
        return store, model_handlers(store, cfg)

    device_key_int = await _device_key(ironflock, device_key)
    if device_key_int is None:
        return sorted(wanted.values())
    _, handlers = build(device_key_int)
    return await _register_handlers(ironflock, wanted, handlers)


async def write_preset_type(ironflock, document, *, preset, preset_version,
                            validate_datapoint=None, dry_run=False,
                            configured_by="preset", device_key=None):
    """Load one type of a preset -- the seam for the app's OWN code (a
    gateway at its start, or a tool handler the app wraps around it); the
    RPC tools refuse to write or change a preset's own rows.

    ``document`` is a type document (YAML text or a dict) with the type's
    fixed ``id`` (any text without spaces, not necessarily a UUID). The type
    row gets ``preset`` and ``preset_version``. The same version again
    writes only what differs (normally nothing); a newer version replaces
    the datapoint rows and writes the type row, which carries the version,
    last, so a load that stops midway is completed by the next one; an
    older version than the stored one is ignored (``no_change``,
    ``older_version: true``). A user's type or copy with the same id is
    refused, and copies of the preset are never touched. Rows are stamped
    ``configured_by`` (default "preset"; "agent" and "board", which mark a
    user's rows, are written as "preset"). Returns the put_type response
    with ``preset``, ``preset_version``, ``stored_preset_version`` and
    ``outdated_copies``; never raises."""
    device_key_int = await _device_key(ironflock, device_key, notify=False)
    if device_key_int is None:
        return {"ok": False, "status": "failed", "code": "internal_error",
                "error": "DEVICE_KEY unavailable",
                "hint": "Pass device_key or run on a device."}
    store = ModelStore(ironflock, device_key_int)
    cfg = ModelConfig(validate_datapoint=validate_datapoint)
    try:
        return await _write_preset_type(store, cfg, document, preset,
                                        preset_version, dry_run=dry_run,
                                        configured_by=configured_by)
    except Exception as e:
        return {"ok": False, "status": "failed", "code": "internal_error",
                "error": f"{type(e).__name__}: {e}",
                "hint": "This is a library bug; report it."}


async def _device_key(ironflock, device_key, notify=True):
    """The device key as an int, or None after a failure toast."""
    if device_key is None:
        device_key = os.environ.get("DEVICE_KEY")
    try:
        return int(device_key)
    except (TypeError, ValueError):
        if notify:
            await _notify_failure(
                ironflock,
                f"config tools not registered: DEVICE_KEY unavailable "
                f"({device_key!r})",
            )
        return None


async def _register(ironflock, validate, wanted, device_key, make_tools):
    """Shared registration loop: resolve the device key, check validate,
    build the tools, register every wanted topic. Returns the failed
    topics."""
    device_key = await _device_key(ironflock, device_key)
    if device_key is None:
        return sorted(wanted.values())
    if not callable(validate):
        failed = sorted(wanted.values())
        await _notify_failure(
            ironflock,
            "config tools not registered: validate must be a callable "
            "(config, existing) -> (valid_config, problems)",
        )
        return failed

    store, cfg = make_tools(device_key)
    return await _register_handlers(ironflock, wanted, rpc_handlers(store, cfg))


async def _register_handlers(ironflock, wanted, handlers):
    """Register every wanted ``{op: topic}`` with its handler. Returns the
    failed topics and toasts once about them."""
    failed, reasons = [], []
    for op, topic in wanted.items():
        try:
            registration = await ironflock.register_device_function(
                topic, handlers[op]
            )
        except Exception as e:
            registration = None
            reasons.append(f"{topic}: {e}")
        else:
            # Defensive: SDKs <= 1.5.3 swallowed errors and returned None.
            if registration is None:
                reasons.append(f"{topic}: registration returned no handle")
        if registration is None:
            failed.append(topic)
    if failed:
        await _notify_failure(
            ironflock,
            "failed to register config RPC(s): " + "; ".join(reasons),
        )
    return failed


async def _notify_failure(ironflock, message):
    try:
        await ironflock.report_error(
            message,
            level="warn",
            user_message=(
                "The AI assistant's asset configuration tools could not be "
                "registered on this device - it can advise but not apply "
                "changes."
            ),
        )
    except Exception as e:
        print(f"config_core: registration failure toast failed ({e}): {message}")
