# config_core

Agent-facing **configuration tools** for IronFlock apps: WAMP RPCs that let
the platform's AI agents list, inspect, create, update and delete an app's
config rows on the gateway the agent targets.

Three entry points. The first two share one wire contract:

- **`register_asset_tools`** — the collector preset (MTConnect, Modbus,
  BACnet, IO-Link, PLC, …, on collector_core v3): manages the `assets`
  table, reads the gateway's `datapoints` catalog and `assetstatus`, writes
  the per-datapoint `datapoint_settings`, seeds and coerces the
  collector_core contract columns, and adds the per-datapoint settings
  tools.
- **`register_config_tools`** — the generic form for any other app: manages
  ONE named-row config table of the app's choosing, seeds nothing the app
  did not declare, and has no datapoint tools.

Both register the same topics with the same parameter names and response
envelope, so agent tool schemas and prompts written for one work for the
other.

- **`register_asset_model_tools`** — the asset model of collector_core 4.0
  (connections, asset types written as YAML, assets keyed by generated ids,
  their own datapoint rows), on topics of its own. A collector moves to it
  when it moves to collector_core 4.0; until then it keeps
  `register_asset_tools`. See
  [Asset-model tools](#asset-model-tools-register_asset_model_tools).

## Ownership principle

The app owns its config table. Its shape and configuration parameters
differ per app and are decided by the app, not by this library.
`config_core` encapsulates only the repetitive parts that are identical in
every app: the reads, the append/echo-merge/soft-delete write mechanics,
idempotent no-change skips, read-back verification and the never-raise
agent responses. The app contributes exactly two things:

1. **One validation function** — receives a candidate asset config and
   returns either problems or the valid (normalized, defaults applied)
   config. Every app-specific rule (columns, drivers, required fields,
   datapoint-spec grammar) lives inside it.
2. **Its ai-template tool declarations** — the app documents its config
   fields to the agent in its own tool descriptions and system prompt
   (copy-paste blocks below).

Diagnostics are deliberately **not** tools: enable `data_access: true` on
the agent in the app's ai-template so it inspects `error-logs`,
`measurements` and `assetstatus` with SQL, guided by
`SQL_DIAGNOSTICS_GUIDANCE` (below).

## Wiring (the whole app-side integration)

`requirements.txt` (git tag pin, no PyPI; the image needs the `git` binary):

```
ironflock>=1.6.0
ironflock-config-core @ git+https://github.com/RecordEvolutionApps/config_core.git@v3.3.0
```

In the app's `ProtocolAdapter.start_background(collector)` — the seam where
a live WAMP session exists (import inside the method so a broken package
degrades the assistant, never collection):

```python
try:
    from config_core import register_asset_tools
    from protocols.asset_validation import validate_my_asset
except Exception as e:
    await collector.report_error(
        f"config tools unavailable: {e}", level="warn",
        user_message="The AI assistant's configuration tools could not be "
                     "loaded - it can advise but not apply changes.")
else:
    await register_asset_tools(collector.ironflock, validate_my_asset)
```

`register_asset_tools(ironflock, validate, topics=DEFAULT_TOPICS,
name_pattern=..., audit_column=None, max_assets=200, device_key=None,
settings_table="datapoint_settings", clear_on_delete=())` returns the list of topics that
FAILED to register (empty = success) and never raises. Optional knobs:
`topics` may be a partial dict (an operation mapped to `None` is skipped,
e.g. no delete tool), `audit_column` (e.g. `"configured_by"`) is stamped
`"agent"` on every write — `assets` rows and `datapoint_settings` rows —
when the app's data-template declares that column, `max_assets` caps
creations per gateway, `device_key` defaults to the platform-injected
`DEVICE_KEY` env var, `settings_table` names the per-datapoint settings
table (`None` drops the `set_datapoints` tool).

### Tables of the collector preset (one writer per table)

| Table | Writer | What the tools do with it |
|---|---|---|
| `assets` | the board and these tools | read, create, update, soft delete |
| `datapoints` | the gateway only (the catalog: `datapoint_id`, `name`, `units`, `path`, default `demo_value`/`demo_variance`, protocol columns) | read only — never written; on an asset delete the gateway soft-deletes the asset's catalog rows itself |
| `datapoint_settings` | the board and these tools (`maintainLatestFlagFor` `[gateway_id, asset_name, datapoint_id]`; columns `tsp`, `gateway_id`, `asset_name`, `datapoint_id`, `enabled`, `change_detection`, `demo_value`, `demo_variance`, `configured_by`) | read, partial rows written by `set_datapoints` |
| `assetstatus` | the gateway | read (`live_status`) |

The gateways table is not read. A datapoint's **effective** setting is its
non-null `datapoint_settings` value, else the catalog's value (the demo
pair), else the built-in default (`enabled` true, `change_detection`
false).

**Gateway scoping is automatic.** The RPC URIs are device-scoped
(`{swarm}.{device_key}.{app}.{env}.{topic}`), so the agent targets one
gateway's instance and that instance only ever configures itself:
`gateway_id` is hard-coded to the local device key on every read and write,
and no tool accepts a gateway parameter.

## Generic config tools (`register_config_tools`)

For apps whose config rows are not collector assets — an egress connection,
a target definition, any named-row config table:

```python
await register_config_tools(
    ironflock, validate_my_row,
    "connections",                     # the app's config table
    noun="connection",                 # prose in hints and toasts
    create_defaults={"enabled": True}, # seeded UNDER agent fields on create
    status_table="assetstatus",        # or None: no live_status join
    # topics=, name_pattern=, audit_column=, max_entries=200, device_key=,
    # clear_on_delete=("auth_password",)  # secret columns a delete nulls
)
```

Same return convention as `register_asset_tools` (failed topics, never
raises) and the same wire contract: default topics
`app_assets.list/get/create/update/delete`, parameter `asset_name`, identity
`(gateway_id, asset_name)`, identical response envelope. The differences:

- **Nothing is seeded beyond `create_defaults`.** A validate function that
  rejects unknown columns works — an empty create passes it exactly
  `asset_name` and `gateway_id` (plus your own declared defaults).
- **No column coercion.** The collector's `enabled`/`demo_mode`/
  `collect_interval`/`datapoint_spec` hygiene does not run; a string
  `"false"` for a boolean column reaches your validate as-is. Coerce there.
- **No datapoint tools**, no datapoint summary in `get`, no
  `datapoints_to_delete` on a `delete` dry run, no `datapoint_spec`
  preview in `list`.
- **`status_table=None`** also drops `live_status` from `list`/`get`.

Everything else in this README — the validate contract, response envelope,
write semantics, secret scan, concurrency — applies to both entry points;
collector-only behavior is marked as such.

## Asset-model tools (`register_asset_model_tools`)

For collectors on collector_core >= 4.0, whose configuration lives in the
tables of the asset model instead of one `assets` row per connection:

| Table | Key | Writer | What the tools do with it |
|---|---|---|---|
| `connections` | `connection_id` | the board and these tools | create, change, delete, list |
| `asset_types` | `asset_type_id` | the board and these tools (preset rows: the app, see below) | write and read as a YAML document, delete, list |
| `asset_type_datapoints` | `asset_type_id`, `datapoint_id` | as `asset_types` | written with the type's document |
| `asset_instances` | `asset_id` | the board and these tools | create, change, delete, list, read |
| `asset_datapoints` | `asset_id`, `datapoint_id` | the board and these tools | add, change, remove rows of one asset |
| `resolved_datapoints` | `asset_id`, `datapoint_id` | the gateway | read (`get_asset`) |
| `asset_status` | `asset_id` | the gateway | read (`get_asset`, the lists) |

The tables are entity tables: every write appends a row, a column the row
leaves out keeps its value (fleetdb carry-over), an explicit null clears it,
and a delete is a row with `deleted: true`. Every row the tools write
carries `configured_by` and `deleted: false` (or `true`).

**The model is flat.** An asset type is a reading recipe that many assets
share: its datapoint rows say what to read and how. A type does not derive
from another type; to start from one (a preset included), copy it. An asset
is one machine or device on one connection, with its own rows over the
type's; it does not contain other assets. Classification with inheritance
and plant or machine structure are not kept here (a later master-data app
may write flattened types into a collector). Since 3.0 there is no
`parent_type_id` or `parent_asset_id`: a type document that names a
`parent` (or `parent_type_id`) and a call that passes `parent_asset_id` are
refused (`invalid_value`) with that reason.

### Wiring

```python
from config_core import register_asset_model_tools

failed = await register_asset_model_tools(
    collector.ironflock,
    connection_columns=("driver", "host", "port", "rack", "slot", "slave_id",
                        "endpoint_url", ...),   # the app's own columns
    validate_connection=validate_connection,    # optional, see below
    validate_datapoint=validate_datapoint,      # optional, see below
    # secret_columns=(), topics=None, name_pattern=ASSET_NAME_PATTERN,
    # max_connections=200, max_assets=1000, max_types=500,
    # device_key=None, bundled_presets=None,
    # import_namespaces=(), export_namespace=None,     # 3.4, type files in file storage
)
```

It returns the topics that failed to register (empty = success) and never
raises, like the other entry points. It can run next to
`register_asset_tools`: the topics do not overlap.

- `connection_columns` — the app's columns of `connections`. The core's
  are `name`, `collect_interval`, `enabled` and `demo_mode`;
  `connection_id`, `gateway_id`, `configured_by` and `deleted` are set by
  the tools. Any other column is rejected (with a "did you mean").
- `secret_columns` — `secret: true` connection columns: a placeholder or
  `"(set)"` echo is never written back, responses show `"(set)"`, a delete
  nulls them (the `clear_on_delete` of the other entry points).
- `name_pattern` — the rule for connection and asset names
  (`ASSET_NAME_PATTERN` by default; the Industrial Collector passes its own).
- `bundled_presets` (3.3) — the presets the app itself ships and writes at
  its start: a list, or a callable returning one, of `{"preset": name,
  "asset_type_id": id}`. `import_type` refuses a file that claims such a
  name or id (see [Types as files](#types-as-files-export_type-and-import_type)).
- `import_namespaces` (3.4) — the file namespaces `import_type` may read a
  stored type file from (`namespace` and `key`, as a chat tile with
  `fileNamespace` names an attached file). None by default: a stored file is
  refused (`files_unavailable`) and only pasted text is taken.
- `export_namespace` (3.4) — the namespace `export_type_file` stores an
  exported file in; the tool is registered only when it is set. See [Type
  files in the app's file storage](#type-files-in-the-apps-file-storage-34).
- `max_connections` caps the live connections per gateway, `max_assets`
  and `max_types` the live assets and types of the project.

### Which gateway, which rows

The RPC URIs are device-scoped, so every call runs on one gateway, and only
on one that is online. Types and assets belong to the project (an asset has
no `gateway_id`; it reaches its gateway through its connection), connections
to a gateway:

- **Reads** are project-wide: `list_connections` shows this gateway's
  connections (`all_gateways: true` shows all), the other lists show
  everything.
- **Connections** are created on the gateway the call runs on
  (`gateway_id` = its device key). They are **changed and deleted through
  any gateway** (since 3.5, see below): `update_connection` and
  `delete_connection` take a connection of another gateway as they take
  their own. The connection keeps its `gateway_id`; a tool never writes
  that column of a connection that exists. Moving a connection to another
  gateway is a board action: `gateway_id` in `changes` is refused
  (`protected_column`) unless it echoes the connection's own gateway.
- **Assets** are created, changed and deleted through any gateway,
  whichever gateway their connection is on. `connection_id` may name a
  connection of any gateway, also when it changes: an asset moved between
  the connections of two gateways is let go by one and taken over by the
  other, as collector_core does it for a row a board form saved.
- **Types** can be written through any gateway.

#### A change for a connection of another gateway

Why it is allowed: a call can only run on a gateway that is online, and the
connection's own gateway may be the one that is not. The tables are the
project's, a board form writes any gateway's rows without asking a
gateway, and a gateway applies the rows that name it when it is online. The
tools do the same. No gateway knows whether another one is online
(`gateway_registry` has no heartbeat), so the rule does not depend on it.

What the caller gets: every response that writes, and its dry run, carries
`applies_elsewhere` when another gateway than the one the call ran on has
to apply the change:

```
"applies_elsewhere": {
  "gateway_ids": [12],        # who applies the change (two for an asset moved
                              # between two other gateways; [] for a connection
                              # that names no gateway): the device keys a
                              # call is addressed with
  "gateways": [{"gateway_id": 12, "name": "Hall 2 PC"}],
                              # the same gateways with the name users know
                              # them by (null when the gateway has none)
  "called_on": 11,            # the gateway the call ran on
  "note": "Connection 'Press line' belongs to gateway 12, and this call ran
           on gateway 11. The change is saved in the table: gateway 12
           restarts the connection's session with the new settings when it
           is online (no gateway can tell whether another one is).",
  "not_checked": ["whether gateway 12 reaches the device with these settings:
                   ...", "the result: live_status and resolved_datapoints are
                   written by gateway 12 and stay as they are until it is
                   online, so get_asset cannot confirm the change now"]
}
```

The `hint` says the same in sentences (the note, `Not checked: ...`, and
"Tell the user that gateway 'Hall 2 PC' (12) applies the change when it is
online"), in place of the hints that ask for a read-back a few seconds
later; the toast of the change ends with "Gateway 'Hall 2 PC' applies it
when it is online.". A response for a connection of the gateway the call
ran on is unchanged and has no such field.

Users know a gateway by its name, not by its device key. The name is the
`gateway_name` of the gateway's live row in `gateway_registry` (the row a
collector_core gateway writes at its start, key `gateway_id`), read once
per call and only when another gateway applies the change. The toast, which
users read, says the name alone; the texts for the assistant say the name
with the device key in brackets, because a call is addressed with the key:
the "Tell the user" sentence, the hints of `get_connection` and `get_asset`
for another gateway's connection ("It belongs to gateway 'Hall 2 PC'
(12): ..."), the refusal of a `gateway_id` change and the undo sentence of
`delete_connection`. `note` and `not_checked` name gateways by their key. A
gateway without a live row or without a name there, and a registry that
cannot be read, give the key alone ("Gateway 12 applies it when it is
online.", `"name": null`); the read never fails a tool.

What is checked, and what cannot be. Everything the tools check, they check
on rows, so it runs unchanged for another gateway's connection: names,
references, values, address parameters, `in_use`, `expected_tsp`, the secret
rules and both hooks (with the connection row as it is, its own `gateway_id`
included). What depends on a gateway is decided as follows:

| Depends on the gateway | For a connection of another gateway |
|---|---|
| The connection's name is unique per gateway | checked among the connections of the connection's own gateway |
| `gateway_id` of the written row | the stored one is kept; `ModelStore` refuses to append any other gateway's id than its own, so no tool can move a connection |
| A name instead of an id | this gateway's connection first, else the one live connection of that name; a name several connections have is refused (`invalid_value`, `matches`) |
| The cap `max_connections` | applies where a connection is created, so not here |
| Whether the gateway reaches the device as the row now says | cannot be checked: `not_checked` says so when the change touches an app column or leaves demo mode. The tools probe nothing themselves; an app's probe run through another gateway would describe the wrong network |
| The app's rules (`validate_connection`, `validate_datapoint`) | run as they are, on rows; `not_checked` says that they are those of the app version on the gateway of the call when an app column changes |
| What the gateway found on the device (`set_asset_datapoints` matches entries against `resolved_datapoints`) | the list the connection's gateway wrote when it last ran is used, never this gateway's; `not_checked` says so, with the number of rows |
| The read-back of the write (`verified`) | unchanged: it reads the table |
| The effect (`live_status`, `resolved_datapoints`, "verify with get_asset in ~15 seconds") | cannot be confirmed: `not_checked` says so, and the hint does not ask for it |

A hook is therefore called for connections this gateway does not serve. It
has to judge the row and nothing else: a check that needs the gateway
itself (a serial port that exists, a host that answers) would judge another
gateway's connection by this gateway's facts, and a hook has no way to say
what it left out. Such a check belongs in a tool of the app that runs on
the connection's own gateway.

Still refused, as before: creating a connection for another gateway
(`create_connection` and `create_asset_with_connection` with another
`gateway_id`: `protected_column`), and changing `gateway_id`.

### Ids and names

- **Connections, types, assets:** a UUID the tool generates when the
  caller gives none. A board form may send one it generated (`connection_id`,
  `asset_id`, or `id` in a type document); any UUID spelling is accepted
  and stored in its canonical lower-case form. Giving the id of a deleted
  row revives it (its stale columns are nulled). A tool that addresses one
  connection, type or asset (and the `connection_id` and `asset_type_id`
  references) also takes the exact name of a live one (connections: this
  gateway's first; a name several live rows have is refused with their ids
  in `matches`); the list filters take ids.
- **Datapoints:** a short readable id, made from the name when the
  datapoint is created and never changed afterwards; renaming changes
  `name` only. The rule (`datapoint_id_from_name`): ä/ö/ü/ß are spelled out
  (`ae`, `oe`, `ue`, `ss`), other accents dropped, a camelCase boundary
  becomes `_`, the text is lower-cased, every run of other characters
  becomes one `_`, it is cut to 48 characters, an empty result is
  `datapoint`, and a taken id gets `_2`, `_3`, ... An id made from a name
  always matches `DATAPOINT_ID_PATTERN` (`^[a-z0-9_]{1,64}$`): `Glue
  temperature` -> `glue_temperature`, `GlueTemp` -> `glue_temp`. A caller
  may give the id explicitly when the datapoint is created (`id:` in the
  entry); since 3.1 such an id matches `EXPLICIT_DATAPOINT_ID_PATTERN`
  (`^[A-Za-z0-9_]{1,64}$`), so upper and mixed case are allowed when the
  document gives them. That is how a type takes over the old tag names of
  migrated machines (`SET_ACT_POSITION`, `rChamberTemp1`), under which
  their readings are stored. Existing ids of another shape (a migrated
  datapoint keeps its old tag name, spaces or dots included) are accepted
  as they are.
  Ids are compared **without regard to case** when a new one is made or
  given: next to a migrated `PV_B1`, a new datapoint named "PV B1" gets
  `pv_b1_2`, and an explicit new id `pv_b1` is refused (give `PV_B1` to
  change that datapoint); two new ids of one document that differ only in
  case are refused too. Between a type and the own rows of its assets
  (`put_type` adding a datapoint, `update_asset` giving an asset a type):
  a type datapoint id that differs from an asset's own row only in case
  would make the gateway collect both, so it is refused when the type's id
  has upper-case letters, and a warning naming the id to use when it is
  lower case (3.0 accepted that, so 3.1 does not refuse it).
  An entry without an id whose name equals a live datapoint's name is that
  datapoint (so a document written without ids does not re-create every
  datapoint under a new id). Ids are unique within the type, or within
  the asset's list (type, discovered and own rows).
- **Asset names** are labels but unique among the project's live assets
  (decision C7): readings, boards and alarms filter by `asset_name`. A
  deleted asset's name can be reused; a name differing only in case is a
  warning.
- **Connection names** are unique among the live connections of one
  gateway; the same name on another gateway is a warning.
- **Type names** are unique among the project's live types, one line of at
  most 100 characters (the assistant and the board pick types by name).

### Tools and topics

Default topics (`config_core.MODEL_TOPICS`); `topics=` may override or
drop (`None`) any of them. Every mutating tool takes `dry_run` (validate
everything, write nothing, return `would_write`) and `configured_by`.

| Operation | Default topic | Parameters | Result |
|---|---|---|---|
| `list_connections` | `app_connections.list` | `all_gateways`, `include_deleted` | `connections` (with the `assets` on each) |
| `get_connection` | `app_connections.get` | `connection_id` | `connection`, its `assets` with their status, `_meta` |
| `create_connection` | `app_connections.create` | `fields`, `connection_id`?, `dry_run` | `connection_id`, `applied` |
| `update_connection` | `app_connections.update` | `connection_id`, `changes`, `expected_tsp`, `dry_run` | `changed_fields`, `previous` |
| `delete_connection` | `app_connections.delete` | `connection_id`, `expected_tsp`, `dry_run` | `previous` |
| `list_types` | `app_asset_types.list` | `include_deleted` | `asset_types` (with `datapoint_count`, `asset_count`; 3.2: `preset_type`, `preset_installed_version`, `preset_outdated`, see [Presets and their copies](#presets-and-their-copies)) |
| `get_type` | `app_asset_types.get` | `asset_type_id` | `yaml` (the document), `asset_type`, `used_by`, `_meta`; 3.2: `preset_type`, and on a copy of a preset `preset_installed_version`, `preset_outdated`, `preset_types` |
| `put_type` | `app_asset_types.put` | `document`, `asset_type_id`?, `expected_tsp`, `dry_run` | `asset_type_id`, `created`, `type_changes`, `datapoints` {`added`, `changed`, `removed`, `unchanged`}, `generated_ids`, `affected_assets`, `affected_count` (3.1, see [What a type change reaches](#what-a-type-change-reaches)) |
| `copy_type` (3.1) | `app_asset_types.copy` | `asset_type_id`, `name`, `description`?, `dry_run` | as `put_type`, plus `copied_from` {`asset_type_id`, `name`, `preset`, `preset_version`}; since 3.2 the copy of a preset records `preset` and `preset_version` |
| `export_type` (3.3) | `app_asset_types.export` | `asset_type_id` | `file` (the type file as YAML text), `file_name`, `kind`, `bytes`, `datapoint_count`; see [Types as files](#types-as-files-export_type-and-import_type) |
| `import_type` (3.3) | `app_asset_types.import` | `file`, or (3.4) `namespace` and `key`; `dry_run`, `confirm`, `configured_by` | `result` (`written`, `would_write`, `unchanged`, `ignored`, `refused`), `kind`, `needs_confirmation`, `confirm`, and `put_type`'s fields (`asset_type_id`, `type_changes`, `datapoints`, `affected_assets`, ...); a preset file also `outdated_copies`; a stored file (3.4) also `source` |
| `export_type_file` (3.4, only with `export_namespace`) | `app_asset_types.export_file` (`FILE_TOPICS`) | `asset_type_id` | as `export_type`, with `url`, `namespace`, `key`, `stored: true` instead of `file`; see [Type files in the app's file storage](#type-files-in-the-apps-file-storage-34) |
| `delete_type` | `app_asset_types.delete` | `asset_type_id`, `expected_tsp`, `dry_run` | `previous_yaml` |
| `list_assets` | `app_asset_instances.list` | `connection_id`, `asset_type_id`, `include_deleted` | `assets` (with `connection_name`, `gateway_id`, `type_name`, `live_status`) |
| `get_asset` | `app_asset_instances.get` | `asset_id` | `asset`, `connection`, `asset_type` (3.2: with `preset_type`, `preset_installed_version`, `preset_outdated`), `own_datapoints`, `deviations` (3.1, see [An asset's own datapoints](#an-assets-own-datapoints)), `resolved_datapoints` (at most 500; `resolved_count`), `live_status`, `checks`, `_meta` |
| `create_asset` | `app_asset_instances.create` | `fields`, `asset_id`?, `datapoints`, `defaults`, `dry_run` | `asset_id`, `applied`, `datapoints` |
| `update_asset` | `app_asset_instances.update` | `asset_id`, `changes`, `expected_tsp`, `dry_run` | `changed_fields`, `previous` |
| `set_asset_datapoints` | `app_asset_instances.set_datapoints` | `asset_id`, `datapoints`, `defaults`, `replace`, `dry_run` | `datapoints` {`added`, `changed`, `removed`, `unchanged`, `generated_ids`} |
| `delete_asset` | `app_asset_instances.delete` | `asset_id`, `expected_tsp`, `dry_run` | `previous`, `previous_datapoints` |
| `create_asset_with_connection` | `app_asset_instances.create_with_connection` | `connection` (fields), `asset` (fields), `datapoints`, `defaults`, `dry_run` | `connection_id`, `asset_id`, `datapoints`, `applied` {`connection`, `asset`} |

The envelope, `expected_tsp`, `no_change`, `verified` / `superseded`,
toasts and never-raise wrapping are those of the [response
contract](#response-contract). Writes that change several rows return
`verified` (every row read back), `rows_written`, and `superseded` /
`unverified_rows` when some could not be confirmed. A failed append stops
the call: `status: failed`, `code: write_failed`, with `written` and
`not_written` (table and key of each row). A change another gateway applies
carries `applies_elsewhere` ([above](#a-change-for-a-connection-of-another-gateway)).
Codes added by these tools (`other_gateway`, the refusal of a change to
another gateway's connection up to 3.4, is gone: nothing is refused for
that reason any more):

- `in_use` — a delete that would leave rows pointing at nothing (below).
- `preset` — a change to a preset type; since 3.3 also an import that would
  replace a user's type with a preset, or a preset's type with a plain file.
- `bundled_preset` (3.3) — an import claims a preset name or type id the
  app ships.
- `confirmation_required` (3.3) — an import that overwrites a stored type
  without the `confirm` of its dry run.
- `files_unavailable`, `namespace_not_allowed`, `not_text`,
  `file_read_failed` and `file_write_failed` (3.4) — type files in the app's
  file storage, see [there](#type-files-in-the-apps-file-storage-34).

**Fields.** A connection: `name`, `collect_interval` (whole seconds >= 1),
`enabled`, `demo_mode` and the app's columns; created with
`collect_interval: 5`, `enabled: true`, `demo_mode: false` unless given. An
asset: `name`, `asset_type_id`, `connection_id`,
`address_params` (`db=11, unit=3`, or an object of text and number values;
names of lower-case letters, digits and underscores; stored as the object, or as
the text with `address_params_as_text`), `description`, `enabled` (created
`true`). Updates send only what changes, and write only the changed columns.

**`configured_by`.** "agent" unless the call says `configured_by: "board"`
(a board widget calling the tool). Only these two values are accepted; the
gateway writes "migration" and "discovery" itself. Declare the parameter in
the board's call only, never in the assistant's tool schema. Writes by the
agent raise an info toast; a board caller gets the response instead.

**`create_asset_with_connection`** is the common case "add this PLC as a
machine": it validates the connection and the asset (and its datapoints)
completely before it writes anything, then appends the connection, the
asset and the asset's datapoint rows in that order. The asset's name
defaults to the connection's; its `connection_id` is the new connection's.
A rejection names the `part` (`connection` or `asset`) at fault.

### Validation

What can be checked without the device is checked before anything is
written:

- the connection exists and is live (on whichever gateway); the type exists
  and is live;
- **address parameters**: the asset's list as the gateway will merge it
  (the type's rows, the asset's own rows over them) needs every `{name}`
  placeholder in `address` and in the top-level text values of `protocol`
  to be set in `address_params`; a placeholder must be `{name}` with
  `[a-z0-9_]+`, `{{` and `}}` are literal braces, a single brace is an error
  (collector_core's `resolver` rules). Checked when an asset is created,
  when its type or `address_params` change, and when its datapoints
  change. `put_type` warns about the assets of the type that lack a
  parameter it now needs; `get_asset` reports them under `checks`;
- new datapoint ids are well-formed and unique; every new datapoint has a
  name (an id alone becomes the name on a type);
- the app's hooks (next), on the rows a call writes **and on the datapoints
  an asset collects from its type** (below).

**Only what a change breaks is refused.** A datapoint (or an address
parameter) that already failed before the change, and still does, is a
warning, never a refusal: a type, an asset or a connection that is broken
today (written before 2.3, or migrated) can be fixed one step at a time,
and an edit of one part never fails because of another. Likewise a row a
call leaves as stored is not judged again.

#### Inherited datapoints

The datapoints an asset collects from its type (the type's rows with the
asset's own row merged over them) are judged by `validate_datapoint`
with the asset's connection, its address parameters and `inherited: true`
whenever a call changes that combination:

| Call | What is judged |
|---|---|
| `create_asset`, `create_asset_with_connection` | the type's datapoints the call does not write |
| `update_asset` with another `asset_type_id`, `connection_id` or `address_params` | the asset's whole list (the type's and its own rows) |
| `update_connection` changing an app column (`driver`, a unit, ...) | the whole list of every live asset on the connection |
| `put_type` (and `write_preset_type`) | the datapoints whose row changes, on every live asset of the type that has a live connection |
| `set_asset_datapoints` removing an own row over a type's datapoint | that datapoint as the type says it |

Nothing is judged for an asset without a live connection (nothing collects
it), and without a `validate_datapoint` hook nothing is judged (`put_type`
still reads the own rows of the type's assets, for `affected_assets`).

A refusal is `validation_error` with one line per broken datapoint, naming
the first asset it fails on and how many others (`datapoint state on asset
'Press 00': ... (it fails on 39 more asset(s) too: ...)`), at most 20 lines,
and `failing_assets` (`asset_id`, `name`, `datapoints`; at most 100). The
hint says how to get out: fix the datapoint, override it on those assets,
or move them to a connection that fits.

**Bounds.** At most 20000 hook calls per tool call for these checks (past
that, a warning; the gateway reports the rest). Table reads beyond the
call's usual ones:

| Call | Reads for the check |
|---|---|
| `create_asset`, `create_asset_with_connection` | none beyond the type's datapoint rows (1), which the call reads anyway |
| `update_asset` | the asset's own rows (1), the datapoint rows of the old and of the new type (1 each) |
| `update_connection` | `asset_instances` (1), `asset_types` (1), the datapoint rows of the assets' types and the assets' own rows |
| `put_type` | `asset_instances` (1), `connections` (1), the own rows of the type's assets (read since 3.1 also without a hook, for what the change reaches) |
| `set_asset_datapoints` | none beyond its usual reads |

"The rows of several types or assets" is one read per type or asset up to
10 of them, else one read of the whole table (if that read hits the
10000-row limit, what it finds is a warning, not a refusal). A type with 40
assets costs `put_type` 5 reads in all.

#### What a type change reaches

Since 3.1 `put_type` (and `copy_type`, `write_preset_type`) tells, in its
dry run, its applied response and its `validation_error` refusal alike,
which assets the change reaches, so the caller can show it before saving:

- `affected_count`: the live assets of the type; `affected_assets`: at most
  100 of them (`affected_truncated: true` when there are more), those the
  change breaks first, then by name. A response that writes nothing
  (`no_change`) has neither.
- Per asset: `asset_id`, `name`, `connection_id`, `gateway_id` (of its
  connection), `collected` (it has a live connection; an asset without
  one is reached but not judged),
  - `datapoints` {`added`, `changed`, `removed`}: what changes in the list
    the gateway collects for this asset, its own rows over the type's
    (a datapoint whose change the asset's own row hides is not `changed`);
  - `unchanged_by_own_rows`: datapoints the type changes but this asset's
    own rows say otherwise, so nothing changes for it;
  - `kept_by_own_rows`: datapoints the type drops that the asset keeps
    through its own row (then only that row says how to read it; a warning
    says so);
  - `missing_params`: address parameters the asset's list needs after the
    change and the asset does not set;
  - `breaks`: datapoints the app's hook refuses on this asset after the
    change and accepted before (what makes the call a refusal), and
    `fails_already`: datapoints that failed before as well (warnings).

A change that breaks an asset is refused as before (`validation_error`
with `failing_assets`); the refusal carries `affected_assets` and
`affected_count` too, so one dry run tells what the change reaches and
what it would break.

### The validation hooks

```python
async def validate_connection(config, existing):   # sync also accepted
    """(valid_config, problems): config is the full candidate connections
    row (core and app columns, connection_id, gateway_id); existing is the
    stored row or None on create."""

async def validate_datapoint(datapoint, context):  # sync also accepted
    """(valid_datapoint, problems) for one datapoint row a tool writes."""
```

Both follow the contract of `register_asset_tools`' validate: return the
(normalized) value with no problems, or the problems as strings (all at
once); raising rejects with the message; no valid value means no write.
Both are called for connections of other gateways too (`config["gateway_id"]`
and `context["connection"]["gateway_id"]` name the connection's own), so
they judge rows, never the gateway they run on (see [A change for a
connection of another
gateway](#a-change-for-a-connection-of-another-gateway)).

`validate_datapoint` gets the row being written: the core columns `name`,
`unit`, `data_type`, `scale`, `semantic`, `values`, `description`,
`demo_value`, `demo_variance`, `address`, and `protocol` (a dict of the
protocol's keys), plus `change_detection` on an asset. `context`:

| Key | Type datapoint | Asset datapoint |
|---|---|---|
| `level` | `"type"` | `"asset"` |
| `datapoint_id` | the id | the id |
| `driver` | `None` (a type names no protocol) | the connection's `driver`, or `None` without a connection |
| `connection` | `None` | the connection row, or `None` |
| `asset_type_id` | the type | the asset's type, or `None` |
| `asset` | `None` | the asset row (candidate) |
| `merged` | the row itself | the row over the type's (or discovered) datapoint, as the gateway merges it |
| `inherited` | `False` | `True` when the datapoint comes from the type and the call does not write it (see [Inherited datapoints](#inherited-datapoints)); `False` for a row the call writes, or an own row judged again |
| `resolved` | `None` | `merged` with the asset's `address_params` filled in as the gateway's resolver fills them (`{{`/`}}` are literal braces), or `None` when a parameter is missing or malformed (the tools report that themselves) |

On an inherited check `datapoint` is the merged row (plus the asset's
`change_detection`) and the hook's returned row is not written: only its
problems count. A type's addresses may hold `{name}` placeholders, so a
check of an address shape has to tolerate them there (or check `resolved`
on the asset). The problems come back prefixed with `datapoint <id>: `. A
hook that returns a column that is not a datapoint column is reported as an
app bug.

### Asset types as YAML

`get_type` returns a type as one document and `put_type` writes one. The
document is the whole type: writing it replaces the type's datapoint list
(a datapoint missing from the document gets `deleted: true`), and reading a
type and writing the result back writes nothing. `document` may be YAML
text, JSON text or an already parsed object.

```yaml
id: 6f1c2d4e-0b7a-4c55-9d0e-3a5b8f7e2c11   # left out on a new type: generated
name: Carton packer P200                    # unique among live types
description: Packs cartons, glue unit from 2021 on
defaults:                                   # written into each datapoint that does not set the key
  word_order: little
  slave_id: "{unit}"
datapoints:
  - id: state                               # left out on a new datapoint: made from the name
    name: State
    address: "DB{db}.DBW0"                  # {db} comes from each asset's address_params
    data_type: INT
    values: {0: stopped, 1: running, 2: idle, 3: fault, 4: glue heating up}
  - id: carton_count
    name: Carton count
    address: "DB{db}.DBD2"
    data_type: DINT
    unit: pcs
    semantic: counter.cartons
    demo_value: 1200
    demo_variance: 300
  - name: Glue temperature                  # new: gets the id glue_temperature
    address: "DB{db}.DBD6"
    data_type: REAL
    unit: degC
    scale: 0.1
    word_order: big                         # overrides the default for this datapoint
```

- **Top-level keys:** `id` (or `asset_type_id`), `name`, `description`,
  `defaults`, `datapoints` (required; `[]` for a type without datapoints,
  so a document missing the list never deletes a type's datapoints). `preset` and `preset_version` appear on a
  preset type when it is read. Any other key is refused; `driver` and
  `protocol` with the reason that a type names no protocol (decision C6),
  `parent` and `parent_type_id` with the reason that types do not derive
  from each other (copy the type instead).
- **A datapoint entry:** `id` (or `datapoint_id`), the core keys `name`,
  `unit`, `data_type`, `scale`, `semantic`, `values`, `description`,
  `demo_value`, `demo_variance`, `address` into their columns; **every
  other key is a key of the protocol** and goes into the JSON column
  `protocol` (decision D3). A nested `protocol:` mapping is accepted too
  and is how a protocol key named like a core key is written. A protocol
  key that looks like a misspelt core key (`units`) is written, with a
  warning. `change_detection` belongs to an asset, not to a type.
- **`defaults`:** core or protocol keys (not `id` or `name`) written into
  each datapoint that does not set them itself, on save (decision D8). An
  entry that sets a key to null sets it, and keeps the default out. When a
  type is read, protocol keys that all datapoints share with one value are
  given as `defaults`.
- **Reading:** datapoints are sorted by id; empty columns are left out;
  numbers and the `demo_value` text come back as numbers or booleans.
- **Presets:** a preset's own type (`preset` set, written by the app's
  preset loader, see [Presets and their copies](#presets-and-their-copies))
  cannot be changed: `put_type` and `delete_type` refuse it (`code:
  preset`). To change one, a user copies it with `copy_type` (below) and
  changes the copy. A copy's document names the preset it was made from
  (`preset`, `preset_version`): written back as read, or left out, the
  copy keeps them; `put_type` never sets or changes them (`code: preset`).

### Copying a type: `copy_type`

Types do not derive from each other (decision D16): a type like another
one is a copy of it. `copy_type` (3.1) reads the source type (by id or
exact name) and writes its document as a new type under `name` (required,
unique among live types) and, when given, `description` (else the
source's). It goes through `put_type`'s checks, so everything is validated
before anything is written, and `dry_run` shows the copy first. The copy:

- has a new id and datapoint rows of its own under the **same datapoint
  ids** (upper or mixed case included), with every column, the protocol
  keys and the demo values; nothing is generated;
- is independent of its source: a later change, or the deletion, of either
  leaves the other as it is, and no asset moves to the copy (give machines
  the copy with `update_asset asset_type_id`);
- records the preset it comes from (3.2, decision D16): the copy of a
  preset's type, or of a copy of one, gets the source's `preset` and
  `preset_version`. Written by a user (`configured_by` agent or board), it
  is not a preset type and changes like any other; a newer version of the
  preset never changes it. The response names the source under
  `copied_from`. (3.1 wrote neither column on a copy; such copies stay
  types without a preset.)

A copy of a type with many datapoints is one call, where the alternative
(`get_type`, the document re-written without `id`, `put_type`) would make
the caller repeat the whole document. Refusals: `invalid_name` (no name),
`already_exists` (the name is taken), `not_found` (no such type, or it was
deleted), and what `put_type` refuses.

### Types as files: `export_type` and `import_type`

A type travels as one YAML file (3.3, decision D13): out of one
installation with `export_type`, into the same or another with
`import_type`. The file carries the type's id and the ids of its
datapoints, so importing it again updates the same type, anywhere.

```yaml
# a plain type file: what export_type gives
type:                                   # exactly the document of get_type
  id: 6f1c2d4e-0b7a-4c55-9d0e-3a5b8f7e2c11
  name: Carton packer P200
  description: Packs cartons
  datapoints:
    - {id: state, name: State, address: "DB{db}.DBW0", data_type: INT}
```

```yaml
# a preset file: the same, with a preset name and version on top
preset: Acme press data
preset_version: "2.1"                   # in quotes: 2.10 is not 2.1
content_sha256:                         # optional: version -> hash of `type`
  "2.1": 9f2c...
type:
  id: acme.press                        # the preset's fixed id: any text without spaces
  name: Acme press
  datapoints: [...]
```

- **Keys.** A file has `type` (required), and `preset` with
  `preset_version` (both or neither), and `content_sha256`. Any other key,
  a `type` without id, name or a `datapoints` list, a bare type document
  (the YAML of `get_type` without the `type:` wrapper), several YAML
  documents, a YAML alias (`*name`; an alias bomb stays small as text) and
  a file over `MAX_FILE_BYTES` (512 KiB) are refused. Nothing is written
  for a refused file. The bundled preset files of an app are this format.
- **`content_sha256`** is the ledger an app keeps in its own bundled files so
  that a shipped version never changes silently
  (`type_content_hash(document)`: SHA-256 over the canonical JSON of the type
  document without the preset keys). `export_type` does not write it; a
  machine builder may add it, and an import refuses a file whose ledger
  entry for its own version does not match its type (the type was edited
  without a new version). A plain file's ledger is ignored.
- **`export_type`** (read-only) returns `file` (the text; `file_name` suggests
  `carton-packer-p200.type.yml`) and `kind`: `type` (a user's type), `copy`
  (a copy of a preset: the file keeps `preset` and `preset_version` *inside*
  `type`, as `get_type` shows them, so it stays a plain file and an import
  records the same origin; it never becomes a preset by accident), or
  `preset` (a preset's own type: the file names the preset and version at the
  top, so importing it where the app does not ship that preset installs the
  read-only preset). A machine builder turns the export of a copy into a
  preset file by adding `preset` and `preset_version` at the top (the origin
  inside `type` is then dropped, with a warning).

**`import_type`** (`file`, `dry_run`, `confirm`, `configured_by`) always
answers with `result`:

| `result` | Meaning |
|---|---|
| `would_write` | dry run: valid; the response is `put_type`'s (or the loader's) with `type_changes`, `datapoints`, `affected_assets` and the machines the change reaches |
| `written` | the type was created or changed |
| `unchanged` | the stored type says exactly this already |
| `ignored` | a preset file whose version is not newer than the stored one (`older_version`, `stored_preset_version`; a same version with other content has `same_version_differs`) |
| `refused` | `ok: false` with `code` and `problems`; nothing was written |

- **A plain file** (no preset name) is written under its ids like
  `put_type`. A new type is written at once. A stored type of the same id
  is overwritten only by a call that names the `confirm` of a dry run
  (`needs_confirmation: true`): the token fingerprints that file and the
  change the dry run showed (changes and reached machines), so a changed
  file, or a type changed meanwhile, is refused again with `confirm`
  and the new reach (`confirmation_required`). The file's id must be a
  UUID (what `export_type` gives); a deleted type of that id is revived.
- **A preset file** goes through `write_preset_type`
  (`configured_by` `preset_file`, `IMPORTED_PRESET_LABEL`: any label but
  `agent` and `board` marks a preset's own row, so the tables need no
  column and the tools and boards treat it like a bundled preset; the label
  tells imported from bundled rows). A new preset is written at once. A
  newer version replaces the preset's rows (machines on the preset's type
  follow; a version that would break one is refused with the reach) and
  needs the same `confirm` as an overwrite; copies are never touched and
  `outdated_copies` names those made from an older version. An older or the
  same version changes nothing (`ignored`): unlike the app's own loader,
  an import does not rewrite the rows of the same version.
- **Refusals.** `invalid_value` (not a type file, unknown keys, ...),
  `limit_exceeded` (too large), `bundled_preset` (the file's preset name or
  type id is one `bundled_presets` names: the app would write it back at its
  next start), `preset` (a plain file whose id is a preset's own type; a
  preset file whose id is a user's type or copy, or belongs to another
  preset), `already_exists` (the type name belongs to another type id: an
  import never merges by name), `confirmation_required`, and what
  `put_type` and `write_preset_type` refuse (`validation_error` with
  `failing_assets`).
- **Origin.** A plain file may record where a copy came from (`preset`,
  `preset_version` inside `type`): written for a new type, and for a stored
  type its own record is kept (a warning names a different claim). The file
  is a claim; nothing checks that the preset exists here.
- **Locks.** `import_type` takes the registration's lock itself; it is not
  wrapped as a mutating operation (`write_preset_type` takes the same lock).

### Type files in the app's file storage (3.4)

An IronFlock chat tile (widget-aichat 1.1 with `fileNamespace`) stores every
file a user attaches to a message in that file namespace of the app, under
`<conversation id>/<random>/<file name>`, and tells the agent each stored
file's namespace and key, "to pass to a tool that takes a file". The
platform assistant stores nothing; there the user still pastes the text.

**Import from a stored file.** `import_type` takes `namespace` and `key`
instead of `file`: exactly one source per call (both, neither, or a
namespace without a key are `invalid_value`). They are named exactly as
the agent is told them, top-level and not nested, so an agent passes them
on unchanged, and so the next tool that takes a file can take the same two.
The gateway reads the file with the SDK's file store
(`ironflock.files`), and from then on everything is the path of pasted
text: the dry run, the `confirm` (it fingerprints the file's content and the
change, not where the file came from, so a stored file's dry run and pasted
text of the same file share it) and every code. The response carries
`source` (`namespace`, `key`, `file_name`, `bytes`). Before a byte is read:

| Code | When |
|---|---|
| `files_unavailable` | the app allows no namespace (`import_namespaces` empty, the default), or the SDK handle has no file store |
| `namespace_not_allowed` | the namespace is not one of `import_namespaces` (`allowed_namespaces` lists them) |
| `invalid_value` | a key with an empty, `.` or `..` segment, a leading or trailing `/`, a `\` or a control character, or over 900 bytes |
| `not_found` | the file service has no such file (never stored, deleted, or expired where the app's namespace sets a retention) |
| `limit_exceeded` | the file service reports more than `MAX_FILE_BYTES` (512 KiB), checked with `files.stat` before the file is read, and again on the bytes read |
| `not_text` | the stored content type is `application/pdf`, `image/*`, `video/*` or `audio/*`, or the bytes are not UTF-8 text (a UTF-8 byte order mark is dropped; NUL is refused). The problem says what the bytes look like (a PDF, a PNG, a zip archive, UTF-16, ...) |
| `file_read_failed` | `status: failed`: the file service refused or did not answer within `FILE_IO_TIMEOUT` (15 s); `file_error` is the service's code (`NOT_AUTHORIZED`, `NO_SUCH_NAMESPACE`, `TIMEOUT`, ...) |

No refusal or failure of these steps carries the file's content or the file
service's prose (only its code). After the text is read, the import answers
as it does for pasted text: a dry run shows the type it would write, and a
parse error names the line.

**What the namespace limit guards, and what it does not.** The tool cannot
know which conversation, or which user, a key belongs to: a tool call
carries no conversation. The platform checks that when the message is sent
(the AI service accepts a stored file only in the tile's own namespace and
under the conversation's own key prefix), but a tool call is an RPC that any
caller allowed to call the app's device functions can make with any key. So
the guard here is the namespace: the gateway reads only from the namespaces
the app names, which hold only files users attached in the app's chat (and
the app's own exports), never another namespace of the app (device
documents, form uploads) or another app's. Inside that namespace a caller
who knows the key of another conversation's file can import it; what comes
back is what a dry run shows of a type file (a file that is not one is
refused without its content). People with read access to the app's data can
open every file of the namespace by its link anyway, so this is no wider
than the namespace's own access, provided the namespace holds only chat
attachments and exports. Do not allow a namespace that holds anything else.

**Export to a stored file.** `export_type_file` (`asset_type_id`) stores the
file of `export_type` in `export_namespace` as `application/yaml`, under
`type-exports/<YYYY-MM-DD>/<32 random hex digits>/<file name>`, and returns
`url` (the permanent link from `files.put`, which opens for people signed in
to IronFlock with read access to the app's data; a download is named after
the last segment), `namespace`, `key`, `file_name`, `bytes`, `stored: true`
and `export_type`'s other fields, without `file`. The random segment keeps
every export apart (a put replaces what a key holds); the path holds the
type's file name, which is not secret, and no id or user. Where the
deployment has no file edge (a plain-HTTP appliance) `url` is null and the
text comes back as `file` too. A refused store is `status: failed`,
`code: file_write_failed` with `file_error` (`CONTENT_TYPE_NOT_ALLOWED`:
the namespace must accept `application/yaml`; `QUOTA_EXCEEDED`, ...).

**A second topic, not a parameter.** `export_type` stays read-only and
unchanged. A file write is not a read, and IronFlock's tool annotations
allow `readOnlyHint: true` only for reads, the same for every alias of one
topic; a `store` parameter on `export_type` would have turned the plain
export into a write as well. So the stored export is its own tool on its own
topic, `FILE_TOPICS["export_type_file"]` (`app_asset_types.export_file`),
registered only when the app names `export_namespace`. It is kept out of
`MODEL_TOPICS`, which apps read as "every topic the gateway registers": an
app that names no namespace registers exactly the topics of 3.3. Mark it
`readOnlyHint: false`, `destructiveHint: false` (it adds a new file and
never replaces one), `idempotentHint: false` (each call stores another
file) and `openWorldHint: false` (the app's own file storage). It takes no
lock and writes no table.

```yaml
    export_type_file:
      title: Export asset type as a download link
      annotations:
        readOnlyHint: false
        destructiveHint: false
        idempotentHint: false
        openWorldHint: false
      topic: app_asset_types.export_file
      parameters:
        type: object
        properties:
          device_key: {type: integer, description: Any gateway running this app.}
          asset_type_id: {type: string, description: The type's id, or its exact name.}
        required: [device_key, asset_type_id]
        additionalProperties: false
```

The app declares the namespace under `files:` in its `data-template.yml`.
For a chat tile's `fileNamespace` its `contentTypes` must take whatever users
attach there, not only YAML (the tile refuses every file the namespace does
not take); the 512 KiB limit is the tool's. A browser that knows no type for
a file (often `.yml`) stores it as `application/octet-stream`.

### An asset's own datapoints

`create_asset` (and `create_asset_with_connection`) take `datapoints`, and
`set_asset_datapoints` changes them later. `datapoints` is a list of
entries in the format of a type document (with `change_detection` allowed),
or a YAML text of such a list or of a `{defaults, datapoints}` mapping;
`defaults` may also be passed as its own parameter.

- An entry whose id (or name) is a datapoint of the asset's type, or one
  the gateway discovered, is a **deviation**: only the columns it sets
  differ, an empty column means "as the type says". Any other entry is a
  datapoint **only this asset has** and needs a name.
- `set_asset_datapoints` **merges** by default: an entry changes only the
  columns it names (protocol keys one by one; a protocol key set to null is
  removed, a column set to null goes back to what the type says),
  `{id: x, deleted: true}` removes the asset's own row (a type's datapoint
  itself cannot be removed from one asset). With `replace: true` the list
  is the asset's whole set of own rows: each entry's row is written whole
  and own rows not listed are deleted.
- **Resetting to the type:** removing the own row of a type's datapoint
  (`{id: x, deleted: true}`) is the reset: the gateway's resolver skips a
  deleted own row, so the asset collects the datapoint as the type says
  (address, unit, demo values, and `change_detection` off). Removing the own
  row of a datapoint the type does not have takes it out of the asset's
  list. Since 3.1 a removed row is written with every datapoint column null
  (and `deleted: true`): a column a row leaves out carries over from the
  row before, so without the nulls a later partial write of the same key,
  such as a board form that saves only the recording, would bring the
  removed deviation back.
- **`deviations`** in `get_asset` (3.1) say where the asset differs from
  its type, one entry per own row: `id`, `kind` and `columns`. `kind` is
  `overrides` (the row sets a column to something else than the type
  says), `same_as_type` (it sets nothing that differs: a redundant row, or
  only `change_detection`), `added` (a datapoint the type does not have) or
  `own` (the asset has no type, its rows are its whole list). `columns`
  holds, per column the row sets that differs from the type, `{type,
  asset}`: what the type says (null when it says nothing) and what the
  asset collects (`values` and `protocol` merged key by key).
- There is no per-datapoint `enabled` (decision C3); pause the asset or the
  connection instead.

### Deleting

- **A connection** with live assets on it is refused (`in_use`, the assets
  named): delete them or move them (`update_asset connection_id`) first.
- **A type** that live assets use is refused (`in_use`, the assets
  named). Otherwise the type and all its datapoint
  rows get `deleted: true`; `previous_yaml` re-creates it through
  `put_type`.
- **An asset**: the asset and all its own datapoint rows get
  `deleted: true`; its readings stay, its name can be reused, and
  `previous` / `previous_datapoints` re-create it through `create_asset`
  with the same `asset_id`.
- Deleting something already deleted is `no_change`.

### Presets and their copies

An industry preset (PackML, EUROMAP 77) is a bundle of types an app ships,
with ids fixed by the preset and the same on every installation (decision
D5). Two kinds of type rows carry `preset` and `preset_version`; which one
a row is, its `configured_by` says (no column of its own, so the tables of
collector_core 5 stay as they are):

| Row | `preset`, `preset_version` | `configured_by` | The tools |
|---|---|---|---|
| **A preset's own type**, loaded by the app | the preset and the version loaded | `preset` (anything but `agent` and `board`; `preset_file` for a preset imported with `import_type`) | read it; `put_type` and `delete_type` refuse it (`code: preset`) |
| **A copy of a preset**, made with `copy_type` | the preset and the version it was **made from** | `agent` or `board` | like any user type |

`config_core.model_rows.is_preset_row(row)` and `is_preset_copy(row)` are
the rule. Rows written by 3.0 and 3.1 fit it: their loader wrote preset
rows with `configured_by: preset` (or another label the app chose), and
their `copy_type` wrote no `preset` on a copy.

**What the tools tell** (3.2), on every type row with `preset` set:

| Field | Where | Meaning |
|---|---|---|
| `preset_type` | `list_types` entries, `get_type`, `get_asset`'s `asset_type` | `true`: a preset's own type, read-only; `false`: a user's copy |
| `preset_installed_version` | the same, on a copy | the newest version of that preset among its own live types in this project; `null` when none is installed |
| `preset_outdated` | the same, on a copy | `true` when `preset_installed_version` is newer than the copy's `preset_version` |
| `preset_types` | `get_type` of a copy | the preset's own live types (`asset_type_id`, `name`, `preset_version`), to compare the copy with |

```json
{"asset_type_id": "6f1c…", "name": "Line 2 unit", "preset": "PackML",
 "preset_version": "3.0", "configured_by": "agent", "datapoint_count": 12,
 "asset_count": 4, "preset_type": false, "preset_installed_version": "3.1",
 "preset_outdated": true}
```

No tool changes a copy because its preset has a newer version. What a user
does about an outdated copy is their choice; the assistant may offer to
compare it with the preset's type and take changes over with `put_type`
(the copy keeps the version it was made from), or make a new copy.

Versions are compared part by part (`compare_versions`): numbers as
numbers (`1.10` is newer than `1.9`), other text as text, a leading `v`
ignored, a missing part as 0 (`1` is `1.0`), text after a number a
pre-release (`1.0rc1` is older than `1.0`). Plain dotted numbers are the
safe choice for a preset's versions.

#### Loading a preset: `write_preset_type`

Who loads preset rows is the app's decision (an app's gateways at start,
decided in the Industrial Collector on 2026-12-09; files the assistant
imports through `import_type`, 3.3). The seam is a plain function for the app's own code, not a registered tool, so
either can call it: a gateway at its start, or a tool handler the app
wraps around it.

```python
from config_core import write_preset_type

result = await write_preset_type(
    collector.ironflock, packml_document,      # YAML or dict, with its fixed id
    preset="PackML", preset_version="3.0",
    # validate_datapoint=..., dry_run=False, configured_by="preset", device_key=None,
)
```

One call loads one type of the preset. It writes the document like
`put_type` (the fixed `id` may be any text without spaces; a name already
in use is only a warning), with `preset` and `preset_version` on the type
row, and compares the version with the stored row of that id:

- **Not there yet:** the type is created.
- **The same version:** only what differs from the stored rows is written,
  normally nothing (`no_change`). A difference (a load that stopped
  midway, or a document changed without a new version) is written again,
  with a warning.
- **A newer version:** the preset's rows are replaced: changed and added
  datapoints are written, a datapoint the version drops gets a `deleted`
  row, and the type row with the new version comes **last**. Assets that
  use the preset's type directly follow it; the response says which
  (`affected_assets`, `affected_count`, as `put_type`), and a version that
  would break one of them is refused like a type change (`validation_error`
  with `failing_assets` and the reach), nothing written.
- **An older version:** ignored, nothing written: `status: no_change`,
  `older_version: true`, `stored_preset_version`. A gateway still on an
  older release of the app must not take the project back (D7). Right
  before writing, the loader reads the type row again, so a newer version
  another loader wrote meanwhile also wins.

**A load that fails midway** stops at the failed row (`status: failed`,
`written`, `not_written`). Because the version is written last, the stored
version is still the old one: the next load of the new version sees it as
newer and writes exactly what is missing. Until then the preset's type has
some rows of each version. A first load that stopped before its type row
left datapoint rows without a type; the next load reads them too, and
deletes those its version does not have.

The response is `put_type`'s, plus `preset`, `preset_version`,
`stored_preset_version` (what the project had before; `null` when the type
was new) and `outdated_copies` (the live copies of the preset made from an
older version than the one loaded: `asset_type_id`, `name`,
`preset_version`; they stay as they are). A copy's id is refused (`code:
preset`); copies are never touched. Rows carry `configured_by: "preset"`,
or the label the caller passes; `agent` and `board`, which mark a user's
rows, are written as `preset` with a warning. It never raises.

A preset type the app no longer ships is not removed by loading the
others: one call knows one type.

### Checking a document without a store: `parse_datapoint_document`

An app checks a type document or an asset's datapoint list before anything
is written (its validation RPC, the examples in its documentation) with the
code `put_type` and `set_asset_datapoints` run:

```python
from config_core import parse_datapoint_document   # parse_datapoint_document_async for an async hook

doc = parse_datapoint_document(
    document,                  # YAML/JSON text or parsed: type document, {defaults, datapoints} or a list
    level=None,                # "type" | "asset"; None: a mapping with other keys is a type
    defaults=None,             # a separate defaults block, as set_asset_datapoints takes it
    known_ids=(),              # ids that exist: kept in any shape, never generated again
    validate_datapoint=None,   # the app's hook, called per row with the tools' context
    connection=None, asset=None, asset_type_id=None,   # what the context says
)
doc.ok, doc.kind, doc.rows, doc.problems, doc.warnings
doc.generated_ids, doc.header, doc.defaults, doc.sources, doc.deleted
```

`rows` are the full rows `put_type` writes (`datapoint_id` and every column
of the level, `protocol` a dict), for the entries without problems, in
document order. `problems` name the datapoint or the key; `sources` maps an
id to the entry as written (for checks on the raw text, e.g. an unquoted
YAML number); `deleted` lists asset entries with `deleted: true`. The id
rule, the defaults, the name rule per level and the hook (with the
`context` of `datapoint_context(...)`, `merged` being the row itself) are
the tools'. What it cannot know without a store: the datapoints that exist
(pass `known_ids`), names taken by other types, and the
assets of a type. `preset` keys are a warning (`write_preset_type` and
`copy_type` write them; `put_type` keeps a copy's as they are). Never
raises for a bad document.

### Rows the migration wrote

The gateway migrates an install by writing `connections`,
`asset_instances` and `asset_datapoints` directly (`configured_by:
migration`), not through these tools. Those rows stay readable and
editable:

- **Old tag names as ids** (`SET_ACT_POSITION`, `Spannung_L1_N`,
  `rChamberTemp1`) are kept and never renamed. `get_asset` followed by
  `set_asset_datapoints` with its `own_datapoints` unchanged (merge or
  `replace`, list or YAML) writes nothing; changing one entry writes only
  that row's changed columns. New ids never collide with them in any case.
- **Names off the pattern** (`PLC-1`, `S7-1214C DB1`, `123`): an update
  that sends the stored name back (a board form sends the whole row) is not
  refused and does not re-check uniqueness; renaming to a name that does
  not match the pattern still is. Reviving a deleted id with its old name
  (the undo of a delete) is accepted too, and the revived asset keeps its
  old datapoint ids.
- **Doubled braces** in addresses and protocol text are literal braces,
  never address parameters.
- **Missing or null optional columns**, text numbers, `address_params`
  stored as JSON text, assets without type or datapoints: read, compared
  and written like any other row.
- An edited row gets the caller's `configured_by` (`agent` or `board`).
- A stored row the app's hook would word differently today is not judged
  again until it is changed.

### YAML

Reading and writing YAML needs PyYAML (`pip install
"ironflock-config-core[yaml] @ git+..."`, or any PyYAML the app already has;
collector apps do). Without it the type tools accept and return JSON, which
is YAML too.

### Moving an app from `register_asset_tools`

1. Pin collector_core 4.0 and this version; the data-template has the
   tables of the asset model (collector_core's `data-template.yml`).
2. Register the new tools next to (later: instead of) the old ones:
   `register_asset_model_tools(ironflock, connection_columns=..., ...)`.
   The old `register_asset_tools` keeps working on `assets` for gateways
   that have not migrated; drop it once the app no longer has the old
   tables in its board and assistant.
3. Split today's validate function: the connection part (driver, required
   columns per driver, endpoint checks) becomes `validate_connection`; the
   datapoint-spec part becomes `validate_datapoint`, which now gets one
   datapoint at a time with its protocol keys in `protocol` and the driver
   in `context` (None for a type).
4. The `datapoint_spec` YAML has no successor column: it becomes a type
   document (`put_type`) or an untyped asset's `datapoints`. Keys stay
   (`unit`, not `units`); `word_order` / `byte_order` move from the
   connection into the datapoints, once, through `defaults`.
5. ai-template: new tool declarations on the `MODEL_TOPICS` topics, each
   with a required integer `device_key`; ids are strings, `datapoints` an
   array or YAML text, `document` YAML text. Do not declare
   `configured_by`. Tell the assistant that names are labels, ids never
   change, and a type is changed by reading it with `get_type` and writing
   the edited document whole with `put_type`.
6. Drift tests: the ai-template's topics are a subset of
   `MODEL_TOPICS.values()`, the board's asset-name rule equals the
   `name_pattern` passed, and the board's id rule for datapoints equals
   `DATAPOINT_ID_PATTERN`.

## Form save feedback (`SubmitFeedback`)

A board's `widget-form` publishes its row and closes: the user never hears
whether the app can use what they saved. `SubmitFeedback` answers from the app,
which is the only party that knows, with one `error-logs` row per save that a
board's `widget-toast` pops up.

```python
from config_core import SubmitFeedback

feedback = SubmitFeedback(ironflock, check_row, noun="connection")

# in the table subscription handler, once the row has been checked/applied:
await feedback.acknowledge(row)               # or acknowledge(row, error=exc)
```

- **Only a person's save is answered.** A row whose `authid` is digits only
  came from a browser session (an account key); app containers authenticate
  as `app-<n>-<stage>-e<k>@<serial>` or the device serial. The assistant's
  writes and the app's own echoes therefore stay silent.
- **Once per row**, keyed on `asset_name` + `tsp`.
- **`check(row)` is not the tools' validate function.** It returns the
  problems that stop the row from running (sync or async). A form may write
  what the assistant may not - a password - so the tools' secret and
  unknown-column refusals do not belong in it.
- **Severities are `success` and `error`**, the toast widget's vocabulary
  (it renders unknown values as `info`). A delete is acknowledged without a
  check. `report(message, user_message, level, name)` replaces the default
  `ironflock.report_error`, e.g. to route through an app's rate-limited
  reporter keyed on the entity name. It never raises.
- **Call it from the live subscription only**, never while loading rows at
  startup - every form-created row carries a person's authid.

## The validate function (the app contract)

```python
async def validate_my_asset(config, existing):   # sync also accepted
    """Return (valid_config, problems).

    config:   the full candidate row. On update it is the existing row
              echo-merged with the agent's changes; on create it is the
              core defaults plus the agent's fields. The collector_core
              contract columns (enabled, demo_mode, collect_interval,
              datapoint_spec) arrive pre-normalized: real booleans, int
              interval >= 1.
    existing: the current latest row, or None on create.
    """
```

On update, a set `secret: true` column arrives as the platform's
placeholder string `"__secret__"` (that is what reads return); return it
as-is or drop it — either way the stored secret is kept (see *Secret
columns* below).

Return the valid — possibly normalized, defaults filled — config with an
empty problems list, or any problems as a list of strings (return all of
them at once so the agent fixes everything in one round). Raising also
rejects, with the exception message as the problem. **Fail-closed:** no
valid config means no write. After your function returns, the library
re-stamps the protected columns (`asset_name`, `gateway_id`, `deleted`,
audit column, fresh `tsp`) — a validate function cannot rename, move or
tombstone an asset.

### What `config` holds at call time

| | create | update |
|---|---|---|
| base | the create defaults — preset: `CORE_DEFAULTS` (`datapoint_spec=""`, `collect_interval=5`, `enabled=True`, `demo_mode=False`); generic: your `create_defaults` or nothing | the stored row minus the platform columns `tsp`/`latest_flag`/`authid`/`device_key` |
| on top | the agent's fields | the agent's changes (explicit `null` blanks, omitted keys stay) |
| identity | `asset_name` and `gateway_id` already stamped | already in the stored row |
| `existing` | `None` | the full stored row |

Both paths run the protected-column partition and the secret scan on the
agent's input **before** calling you — plus, on the collector preset only,
the core-column coercion — so `config` never contains a write to a
protected column. What you return is written verbatim after the re-stamp:
anything left in the dict lands in the table, anything you drop does not.

**Non-collector apps: do not use `register_asset_tools`.** Its create path
seeds `CORE_DEFAULTS` whether or not your table has those columns, so a
validate function that rejects unknown column names — the right behaviour
against a hallucinating agent — rejects *every* create, an empty one
included, naming `datapoint_spec`, `collect_interval` and `demo_mode`.
`register_config_tools` exists precisely for this: it seeds only your own
`create_defaults`. (It also seeds no `enabled=True` — an app whose contract
is "missing `enabled` means OFF" simply leaves it out of its defaults.)

## Tools and topics

| Operation        | Default topic          | Purpose |
|------------------|------------------------|---------|
| `list`           | `app_assets.list`      | all assets of this gateway + live status |
| `get`            | `app_assets.get`       | one asset: full config, live status, datapoint summary |
| `create`         | `app_assets.create`    | new asset (collection starts immediately) |
| `update`         | `app_assets.update`    | partial update via echo-merge |
| `delete`         | `app_assets.delete`    | soft delete (the gateway then removes the asset's datapoint catalog) |
| `list_datapoints`| `app_datapoints.list`  | *(preset only)* the live datapoint catalog of one asset with the effective settings |
| `set_datapoints` | `app_datapoints.set`   | *(preset only)* writes `enabled` / `change_detection` / `demo_value` / `demo_variance` to `datapoint_settings` |

All apps share these topic names — the platform scopes the URIs per device.
`register_config_tools` registers only the five `app_assets.*` operations.

## Response contract

Every response is a JSON-serializable dict and every handler is never-raise
(an exception would reach the agent as an opaque WAMP error; a structured
dict tells it how to recover). Envelope:

```
{"ok": bool,
 "status": "ok|applied|deleted|no_change|dry_run|rejected|conflict|failed|unverified",
 "code":   when not ok: not_found | already_exists | invalid_name |
           protected_column | invalid_value | secret_rejected |
           limit_exceeded | validation_error | conflict | link_error |
           write_failed | internal_error
           (asset-model tools also: in_use | preset | bundled_preset |
           confirmation_required),
 "problems": [...], "warnings": [...], "ignored": [...],
 "suggestions": [...], "hint": "..."}
```

Notable per-tool fields:

- **list** — `count`, `assets` (platform columns stripped; preset adds
  `datapoint_spec` as `{chars, preview}`; `live_status` joined from the
  status table when one is configured).
- **get** — `asset` (full row, spec capped at 32 KB in the response),
  `_meta` `{tsp, last_changed_by, auto_registered?, <audit_column>?}`;
  `live_status` when a status table is configured; preset adds the
  `datapoints` summary `{count, disabled, change_detection, ids}` (counts
  of the EFFECTIVE settings).
  Unknown names return difflib `suggestions` plus the `available` names.
- **create / update** — `applied` (the written row) or `would_write`
  (dry_run), `changed_fields` `{col: {from, to}}`, `previous` (pre-write row
  → one-call undo), `verified` (read-back confirmed our row is latest);
  `superseded: true` + `current` when a concurrent writer landed after us
  (`ok` stays true — our row is in the append-only history).
- **delete** — `previous`, `verified`; a preset dry run adds
  `datapoints_to_delete` (the catalog entries the gateway will remove).
- **list_datapoints** *(preset)* — `count`, `datapoints`: each live catalog
  row (platform columns stripped) with `enabled`, `change_detection`,
  `demo_value`, `demo_variance` replaced by their effective values, plus
  `user_set` (the columns that come from the user's setting; omitted when
  none do).
- **set_datapoints** *(preset)* — per-item `results` (`status`
  applied/no_change/dry_run/rejected/failed; `applied` or `would_write`
  holds the changed columns only; applied items carry `verified`, and
  `superseded: true` + `current` + `detail` when a newer settings write
  landed after ours), `applied`/`no_change`/`rejected`/`failed` counts.

Failure classes: `rejected` (your input; fix and retry), `conflict`
(`expected_tsp` mismatch; re-read), `failed` (`link_error` /
`write_failed` / `internal_error` — the platform link or the tool itself;
the `error` field carries the SDK's real message). Hint strings are
steering text for the agent and are NOT part of the semver contract.

## Write semantics

- **Append-only tables with carry-over.** Assets live in an append-only
  table with identity `(gateway_id, asset_name)`; the platform serves the
  latest row per identity and **merges every append onto it** (fleetdb
  carry-over for entity tables — this library requires it): columns present
  in the payload overwrite, absent columns carry over. For the agent the
  semantics are unchanged — **omitted fields are preserved and an explicit
  `null` blanks a field** — but an update now writes only the changed
  columns, so it can no longer clobber a concurrent writer's edits to other
  columns. The library still reads and echo-merges the stored row in memory
  first: your validate function always sees the full candidate, and the
  no-change skip / `changed_fields` diff / `previous` undo come from that
  read. Creates write the full validated row; re-creating a deleted name
  explicitly nulls the dead row's columns the new config does not set, so
  carry-over across the tombstone cannot revive stale values.
- **Idempotence.** Every applied asset write restarts that asset's
  collection task, so writes that change nothing are skipped
  (`no_change`, numeric/boolean-normalized comparison) — re-applying a
  config is free. Only the configuration counts: the protected columns the
  tools re-stamp (`deleted` null vs false, the audit column "board" vs
  "agent") are not a change, so an agent re-applying a board-saved asset
  writes nothing.
- **Live pickup.** The running collector subscribes to the assets table:
  a write reconfigures the asset immediately, and the adapter's
  `prepare_datapoints` regenerates the datapoints catalog from the asset
  config. No restart, no extra plumbing, **no app-side extraction function**.
- **Datapoints.** The `datapoints` catalog is the gateway's and is never
  written. The user-owned settings — `enabled`, `change_detection`,
  `demo_value`, `demo_variance` — live in `datapoint_settings`;
  `set_datapoints` checks that each target is live in the catalog (else it
  rejects with suggestions), then appends a PARTIAL row: `tsp`,
  `gateway_id`, `asset_name`, `datapoint_id`, the changed columns and the
  audit column. Omitted settings keep their value; an explicit `null`
  clears one back to its default. A request that matches the effective
  value (or clears a setting that is not set) is `no_change` and writes
  nothing. The gateway follows the table live: all four apply on the next
  publish cycle WITHOUT restarting the connection, and every write is read
  back from `datapoint_settings` (`verified` / `superseded`). The demo pair
  shapes what demo mode emits for the datapoint — `demo_value` is the value
  it sits at in engineering units (a boolean instead gives a resting state),
  `demo_variance` how far it may wander. Machine-written catalog columns
  are rejected.
- **Delete** is a soft delete (measurement history is retained, the name
  becomes reusable) and writes only the `assets` tombstone; the gateway
  soft-deletes the asset's catalog rows when it sees it. Deleting an
  already-deleted asset is `no_change`. Settings rows are left alone (the
  table has no `deleted` column). `clear_on_delete=(...)` names columns the
  tombstone sets to null — pass the app's `secret: true` columns: carry-over
  otherwise keeps a deleted row's secrets, and a board form re-creating the
  name with an empty secret field (which leaves the column out) would
  inherit them. A board's own delete dialog has to clear them too.
- **Secret columns.** Apps may declare `secret: true` columns on `assets`;
  reads return the placeholder `"__secret__"` for a set secret. The tools
  never write the placeholder back: every append drops a column holding it
  (carry-over keeps the stored secret), no-change diffs ignore it (also when
  validate drops the column), and responses show a set secret as `"(set)"`.
  An agent echoing `"(set)"` or `"__secret__"` back — e.g. re-creating from
  `previous` — has the column listed in `ignored`; on a revived name the
  stored secret is kept. Setting a secret is still the user's job (the
  secret scan below rejects secret-looking columns).
- **Concurrency.** Mutations are serialized per instance with a lock;
  concurrent board/discovery writers are handled by optional `expected_tsp`
  (compare-and-set against the tsp from `get`, matched at millisecond
  precision in any form: epoch ms as a number or text, or ISO) and by
  `superseded` detection on the read-back. Editing an `auto_registered`
  asset only notes that network discovery created it: a gateway adds
  discovered rows and never changes them.
- **Secrets never go into tables.** Column names matching
  password/token/key/certificate patterns and values containing PEM blocks,
  URL-embedded credentials or JWTs are rejected — use the platform secret
  store / device environment. The PEM rule is block-type-blind on purpose: a
  **public certificate is refused too**, whatever the column is called, so
  the agent cannot write a CA or client certificate and a create carrying one
  fails as a whole. TLS apps let the user paste certificates into the app's
  own form; editing such an asset later still works, because the scan only
  sees the agent's changed fields, never the echo-merged row.
- **Operator visibility.** Applied mutations emit an info toast (a live
  audit feed on the board); write failures warn;
  internal errors report as errors. Rejections and no-ops stay silent.

## ai-template blocks (copy-paste per app)

Paste into your configuring agent's `tools`, edit the two spots marked
`app-specific`, review the tool markings for your app, set `data_access: true`
on the agent, append the two
guidance texts to its system prompt and give it a few extra
`max_iterations` for the list → dry_run → apply → verify loop.

Every topic tool has a human-readable `title` and MCP `annotations`. These
are developer assertions about the handler, not a safety guarantee. The examples
mark reads as read-only and closed-world because they read stored configuration
and status. Creating an asset is additive; updating or deleting assets and
changing datapoint settings can overwrite existing state. The writes are marked
idempotent. Asset creation and updates are marked open-world; deletion and
datapoint settings operate on stored configuration. Recheck these claims when
adapting the handlers or their validation hooks to another app.
A `dry_run` argument does not change a tool's marking: the same handler can
apply a write. Keep aliases of the same topic consistently marked across agents.
Do not put annotations on delegation tools.

Every block declares `device_key`. The platform adds that parameter to any
tool with a `topic` and strips it before your handler runs — it addresses
the call to one gateway, and the agent resolves it with the built-in
`list_devices` tool. Declaring it is what gives it a useful description,
and it is what keeps it legal under the `additionalProperties: false` these
blocks set. Keep it in `required`.

```yaml
    list_assets:
      description: >-
        Lists every configured asset on the given gateway with its fields,
        enabled/paused state, demo mode, collect interval and live status
        (online/offline/paused plus last error detail). Call it first to
        see what exists before creating, updating, deleting or
        troubleshooting anything.
      topic: app_assets.list
      title: List assets
      annotations:
        readOnlyHint: true
        openWorldHint: false
      parameters:
        type: object
        properties:
          device_key:
            type: integer
            description: >-
              Gateway to act on, from list_devices. Assets live per
              gateway - use the same one all session.
          include_deleted:
            type: boolean
            description: Also list soft-deleted assets. Default false.
        required: [device_key]
        additionalProperties: false

    get_asset:
      description: >-
        Fetches one asset by name: every configured field, the live status
        (online/offline/paused with error detail) and a datapoint summary.
        ALWAYS call it a few seconds after create_asset/update_asset to
        verify the collector accepted the change (status online = data is
        flowing). Unknown names return closest-match suggestions. Pass the
        returned _meta.tsp as expected_tsp on later updates to guard
        against concurrent edits.
      topic: app_assets.get
      title: Read asset settings
      annotations:
        readOnlyHint: true
        openWorldHint: false
      parameters:
        type: object
        properties:
          device_key:
            type: integer
            description: >-
              Gateway to act on, from list_devices. Assets live per
              gateway - use the same one all session.
          asset_name:
            type: string
            description: Asset name from list_assets.
        required: [device_key, asset_name]
        additionalProperties: false

    create_asset:
      description: >-
        Creates a new asset on the given gateway and starts collecting
        immediately. asset_name must be unique, 3-50 chars, letters, digits
        and spaces only. Pass the connection fields in fields (see the
        field reference in your instructions). Always call with dry_run
        true first, show the user exactly what will be created and apply
        only after they confirm.
      topic: app_assets.create
      title: Create asset
      annotations:
        readOnlyHint: false
        destructiveHint: false
        idempotentHint: true
        openWorldHint: true
      parameters:
        type: object
        properties:
          device_key:
            type: integer
            description: >-
              Gateway to act on, from list_devices. Assets live per
              gateway - use the same one all session.
          asset_name:
            type: string
            description: Unique name, 3-50 chars, letters/digits/spaces.
          fields:
            type: object
            # app-specific: document your columns here
            description: >-
              Connection fields for this app, e.g. {"host": "192.168.0.10"}.
              Optional core fields: collect_interval (seconds), enabled,
              demo_mode, datapoint_spec.
          dry_run:
            type: boolean
            description: Validate and preview without writing.
        required: [device_key, asset_name, fields]
        additionalProperties: false

    update_asset:
      description: >-
        Partially updates one asset: send ONLY the fields to change in
        changes; omitted fields keep their values; an explicit null clears
        a field. asset_name and gateway cannot change (rename = create new
        + delete old). An applied update briefly restarts the asset's
        collection; unchanged values are skipped without a restart. Use
        dry_run true to preview, confirm with the user, then apply and
        verify with get_asset.
      topic: app_assets.update
      title: Update asset settings
      annotations:
        readOnlyHint: false
        destructiveHint: true
        idempotentHint: true
        openWorldHint: true
      parameters:
        type: object
        properties:
          device_key:
            type: integer
            description: >-
              Gateway to act on, from list_devices. Assets live per
              gateway - use the same one all session.
          asset_name:
            type: string
            description: Asset to update (from list_assets).
          changes:
            type: object
            # app-specific: document your columns here
            description: >-
              Only the fields to change, e.g. {"collect_interval": 30}.
          expected_tsp:
            type: string
            description: _meta.tsp from get_asset; rejects if changed since.
          dry_run:
            type: boolean
            description: Validate and preview without writing.
        required: [device_key, asset_name, changes]
        additionalProperties: false

    delete_asset:
      description: >-
        Soft-deletes one asset; collection stops immediately, the gateway
        removes its datapoint catalog, measurement history is kept and the
        name becomes reusable. This is destructive: state exactly what will be deleted
        and get the user's explicit confirmation before calling. The
        response includes the previous config so an accidental delete can
        be undone via create_asset.
      topic: app_assets.delete
      title: Delete asset
      annotations:
        readOnlyHint: false
        destructiveHint: true
        idempotentHint: true
        openWorldHint: false
      parameters:
        type: object
        properties:
          device_key:
            type: integer
            description: >-
              Gateway to act on, from list_devices. Assets live per
              gateway - use the same one all session.
          asset_name:
            type: string
            description: Asset to delete (from list_assets).
          expected_tsp:
            type: string
            description: _meta.tsp from get_asset; rejects if changed since.
        required: [device_key, asset_name]
        additionalProperties: false

    list_datapoints:
      description: >-
        Lists the live datapoint catalog of one asset (id, name, units,
        address details) with the effective per-datapoint settings enabled,
        change_detection, demo_value and demo_variance; user_set names the
        ones the user set (stored in the datapoint_settings table), the rest
        are defaults. The catalog itself is derived from the asset's
        configuration (or device discovery) - to add or remove datapoints,
        update the asset instead.
      topic: app_datapoints.list
      title: List datapoints
      annotations:
        readOnlyHint: true
        openWorldHint: false
      parameters:
        type: object
        properties:
          device_key:
            type: integer
            description: >-
              Gateway to act on, from list_devices. Assets live per
              gateway - use the same one all session.
          asset_name:
            type: string
            description: Asset whose datapoints to list.
        required: [device_key, asset_name]
        additionalProperties: false

    set_datapoints:
      description: >-
        Sets the user-owned fields of one asset's datapoints: enabled (false
        stops collecting that datapoint), change_detection (true stores only
        value changes), and for demo mode demo_value (the value it should
        sit at, in engineering units - or a boolean for a resting state) and
        demo_variance (how far it may wander). Stored in the
        datapoint_settings table (null clears a setting back to its
        default); applies on the next cycle WITHOUT restarting the asset's
        connection. Everything else about a datapoint (address, type,
        scale) is defined by the asset's configuration - change that
        instead.
      topic: app_datapoints.set
      title: Set datapoint settings
      annotations:
        readOnlyHint: false
        destructiveHint: true
        idempotentHint: true
        openWorldHint: false
      parameters:
        type: object
        properties:
          device_key:
            type: integer
            description: >-
              Gateway to act on, from list_devices. Assets live per
              gateway - use the same one all session.
          asset_name:
            type: string
            description: Asset whose datapoints to change.
          changes:
            type: array
            maxItems: 100
            items:
              type: object
              properties:
                datapoint_id:
                  type: string
                  description: Id from list_datapoints.
                enabled:
                  type: boolean
                change_detection:
                  type: boolean
                demo_value:
                  description: >-
                    Demo mode: the value this datapoint should sit at, in
                    engineering units, or a boolean for a resting state.
                    null restores the default range.
                demo_variance:
                  type: number
                  description: >-
                    Demo mode: how far the reading may wander from
                    demo_value (same units); for a boolean demo_value, the
                    per-sample chance (0-1) of blipping out of that state.
              required: [datapoint_id]
              additionalProperties: false
        required: [device_key, asset_name, changes]
        additionalProperties: false
```

## Prompt guidance (system-prompt text, shipped as constants)

Both constants are written for the **collector preset** ("data flows",
datapoint diagnostics); a `register_config_tools` app writes its own prompt
text, reusing the write-discipline ideas as it sees fit.

`config_core.RECOMMENDED_PROMPT_GUIDANCE` — the write discipline:

> You can list, inspect, create, update and delete assets yourself with the
> asset tools. Every one of them runs ON a gateway and needs its device_key:
> take it from list_devices, ask the user which gateway if several run this
> app, and keep the same one all session - assets are per gateway. Before
> any create/update/delete: run it with dry_run true, show the user exactly
> what will change and apply only after they agree. After applying, verify
> with get_asset a few seconds later - status online means data flows.
> Renaming means create new + delete old.

`config_core.SQL_DIAGNOSTICS_GUIDANCE` — for agents with `data_access`
enabled: the table schema (`error-logs` with the `msg LIKE 'AssetName: %'`
prefix convention, `measurements.data` keyed by datapoint id,
`assetstatus`, the `datapoints` catalog vs. the user's switches in
`datapoint_settings`), the latest/deleted filtering rule on config tables, the
change_detection / demo_mode / store_data caveats and canned example
queries. Compress both texts as needed to fit your agent's system-prompt
budget (the ai-template caps it at 25000 chars, and a shorter prompt is
cheaper on every turn) — the constants are the uncompressed reference.

## Testing your integration

The library's own suite runs with `just test`. For the app side, import
your validate function in the app's pytest suite and drive the registered
handlers against a fake SDK handle (see `tests/_fakes.py` for the model:
latest-per-identity reads, raising failures, report_error recording). Keep
a drift test asserting your ai-template's config-tool topics are a subset
of `config_core.DEFAULT_TOPICS` values, that every tool with a `topic`
declares a required integer `device_key`, and that your board's asset-name
validation equals `config_core.ASSET_NAME_PATTERN`.

## Migrating from 1.x

2.0.0 follows collector_core v3.0.0's one-writer-per-table split; the two
are released together.

1. **Pin both:** `collector_core` v3.0.0 and `ironflock-config-core`
   v2.0.0. 2.0.0 against collector_core 2.x writes switches the gateway
   does not read; 1.x against 3.0.0 writes the catalog the gateway owns.
2. **data-template:** add the `datapoint_settings` table —
   `maintainLatestFlagFor: [gateway_id, asset_name, datapoint_id]`,
   columns `tsp`, `gateway_id`, `asset_name`, `datapoint_id`, `enabled`,
   `change_detection`, `demo_value`, `demo_variance`, `configured_by`, with
   "written by the board and the AI assistant" as its description. The
   `datapoints` catalog's own column changes (no more `enabled` /
   `change_detection`) come with collector_core v3.0.0.
3. **ai-template:** update the `list_datapoints`, `set_datapoints` and
   `delete_asset` descriptions from the blocks above (switches are stored
   in `datapoint_settings`, the gateway removes the catalog on delete) and
   re-paste `SQL_DIAGNOSTICS_GUIDANCE` into the system prompt.
4. **Code:** `register_asset_tools` takes the new optional
   `settings_table="datapoint_settings"`; nothing else in the call
   changes. Drift tests on `USER_DATAPOINT_COLUMNS` keep working.

Contract changes an app or prompt may notice:

- `delete` no longer returns `datapoints_deleted` / `datapoints_failed`
  (there is no cascade to count); deleting an already-deleted asset is
  always `no_change` (no orphan re-sweep).
- `list_datapoints` returns effective values plus `user_set`, and
  rejects a deleted asset (`not_found`); `set_datapoints` writes only the
  columns that change, carries `verified` per applied item and rejects a
  deleted asset.
- `get`'s `datapoints.disabled` / `change_detection` count effective
  settings.
- Set `secret: true` values show as `"(set)"` in every response.
- An update whose only differences are the re-stamped protected columns
  (`deleted`, the audit column) is `no_change`; `changed_fields` never lists
  them.
- `SQL_DIAGNOSTICS_GUIDANCE` now says how to pick the current rows in SQL
  (newest per key first, then `deleted IS NOT TRUE`); re-paste it.
- `AssetStore` (internal) lost `append_datapoint`,
  `check_datapoint_payload` and `cascade_delete_datapoints`, and gained
  `read_settings`, `append_setting`, `check_setting_payload`,
  `verify_settings`.

## Versioning and releases

There is no PyPI package: apps install straight from this repo and pin a
tag, so a release is a version bump committed on `main` plus a matching
`vX.Y.Z` tag (`just release 1.1.0` / `just release-patch` automate it —
keep the git tag and `pyproject.toml` version identical). After a release,
re-pin each consuming app.

Semver is judged by the app- and agent-facing contract:

- **MAJOR** — removing/renaming a response field or default topic, changing
  the `register_asset_tools` / `register_config_tools` /
  `register_asset_model_tools` or validate/hook-function signature,
  tightening core-column validation so previously-valid writes reject, a
  change to the datapoint id rule that changes a generated id or refuses
  an id that was accepted.
- **MINOR** — new optional response fields, parameters, tools or topics,
  and inputs accepted that were refused before (3.1: ids in upper or mixed
  case given explicitly).

**3.6.0** (minor, nothing 3.5.0 accepts is refused, no response field
removed or renamed, no signature changed; inputs are accepted that were
refused before): an asset's `address_params` may be the text users type,
`db=11, unit=3` (pairs separated by commas, semicolons or line breaks; a
quoted value is kept as it is; a number without a leading zero is a
number; names in lower case), next to the JSON object as before.
`model_rows.parse_address_params` reads both, mirroring collector_core's
parser, and `model_rows.format_address_params` writes the text. The new
keyword `address_params_as_text` of `register_asset_model_tools` (default
`False`, so nothing changes for an app that does not pass it) makes the
tools store the text form; set it together with a collector_core pin that
reads it. The hints and problems about address parameters now give the
example as `db=11, unit=3`, and two values that differ only in form (the
text and the object of the same pairs) compare as equal in deviations.
Needed by the Industrial Collector, whose board takes the pairs as text.

**3.5.0** (minor, nothing 3.4.0 accepts is refused, no response field
removed or renamed, no signature changed; inputs are accepted that were
refused before): a connection of another gateway, and the assets on it, are
changed and deleted through whichever gateway the call runs on (see [A
change for a connection of another
gateway](#a-change-for-a-connection-of-another-gateway)). Before, the
assistant could not touch a connection whose gateway was offline, because a
call runs on the gateway it is addressed to, and users had to do it on the
board. `update_connection` and `delete_connection` take any gateway's
connection, keep its `gateway_id` and check its name among its own
gateway's connections; `create_asset`, `update_asset`,
`set_asset_datapoints` and `delete_asset` take an asset on any gateway's
connection, and `connection_id` may name one (also when it moves the asset
between gateways). The responses of such a change, dry runs included, gain
the optional field `applies_elsewhere` (`gateway_ids`, `gateways`,
`called_on`, `note`, `not_checked`), their hint says who applies the change
and what was not checked, and the toast names the
gateway by its name from `gateway_registry` (by its device key when it has
none). The code `other_gateway` is no
longer returned. A name that several live rows have is refused with
`invalid_value` and `matches` (it was `not_found` with the same name as a
suggestion). `create_connection` reviving a deleted connection of another
gateway warns that it creates it on the gateway of the call. Unchanged:
connections are created only on the gateway of the call, and `gateway_id`
is never changed by a tool. Apps: see each app's wrapper and prompt; a
prompt that tells the assistant to use a connection's own gateway and
expects `other_gateway` has to change with this version.

**3.4.0** (minor, nothing 3.3.0 accepts is refused, no response field
removed or renamed): type files in the app's file storage (see
[there](#type-files-in-the-apps-file-storage-34)). `import_type` also takes
a stored file as `namespace` and `key` (appended to its positional order),
read only from the new optional `import_namespaces` of
`register_asset_model_tools` (none by default), and answers it with
`source`; the new tool `export_type_file` on `app_asset_types.export_file`
(`FILE_TOPICS`, registered only with the new optional `export_namespace`;
`MODEL_TOPICS` is unchanged) stores the exported file and returns its link.
New codes `files_unavailable`, `namespace_not_allowed`, `not_text`,
`file_read_failed` and `file_write_failed`. A call to `import_type` without
any file now says "no type file" instead of "the file must be YAML text"
(same code, `invalid_value`).

**3.3.0** (minor, nothing 3.2.0 accepts is refused, no response field
removed or renamed): types as files (see [Types as
files](#types-as-files-export_type-and-import_type)). New tools
`export_type` on `app_asset_types.export` and `import_type` on
`app_asset_types.import` (default topics: an app that offers every
registered topic declares them), the optional `bundled_presets` of
`register_asset_model_tools`, the codes `bundled_preset` and
`confirmation_required`, and `parse_type_file`, `type_content_hash`,
`MAX_FILE_BYTES` and `IMPORTED_PRESET_LABEL` in the package. `write_preset_type`
is unchanged.

**3.2.0** (minor, nothing 3.1.0 accepts is refused, no response field
removed or renamed): preset types and their copies (see [Presets and their
copies](#presets-and-their-copies)). `copy_type` records the preset's
`preset` and `preset_version` on a copy, which stays a type users change
(a preset's own type is one with `preset` set that `agent` or `board` did
not write); `put_type` accepts a copy's `preset` and `preset_version`
written back unchanged, and `delete_type` deletes a copy. `list_types`,
`get_type` and `get_asset`'s `asset_type` gain `preset_type`,
`preset_installed_version` and `preset_outdated`, `get_type` of a copy
`preset_types`. `write_preset_type` ignores an older version than the
stored one (`no_change`, `older_version`), writes the type row last,
reads a preset's datapoint rows also without a type row, writes `agent` or
`board` as `configured_by: preset`, and adds `preset`, `preset_version`,
`stored_preset_version` and `outdated_copies` to its response; a failed
write of it no longer raises. `compare_versions`, `is_preset_row` and
`is_preset_copy` in `model_rows`.

**3.1.0** (minor, nothing 3.0.0 accepts is refused, no response field
removed or renamed): `copy_type` on `app_asset_types.copy` (a default
topic: an app that offers every registered topic declares it);
`affected_assets` / `affected_count` / `affected_truncated` in `put_type`'s
responses and refusals; `deviations` in `get_asset`; explicit datapoint ids
in upper or mixed case (`EXPLICIT_DATAPOINT_ID_PATTERN`), with the case
checks between a type and its assets' own rows; own rows removed with every
datapoint column null. `put_type` reads its assets' own rows also without a
`validate_datapoint` hook.
- **PATCH** — hint/toast wording, suggestion quality, bug fixes.

The `ironflock` SDK is **not** a dependency — the session handle is
injected. Apps must pin `ironflock >= 1.6.0` (proper error propagation on
every call; this library surfaces the SDK's error text to the agent and
treats a legacy `None` return as failure defensively).

**Platform floor:** since v1.3.0 writes are diff-only and depend on the
fleetdb **carry-over merge for entity tables** (tables with
`maintainLatestFlagFor`): an append is merged onto the previous latest row
of its identity — payload columns (explicit `null` included) overwrite,
absent columns carry over, across tombstones too. On a platform without
carry-over, a partial append would drop every omitted column; pin v1.2.0
there.
