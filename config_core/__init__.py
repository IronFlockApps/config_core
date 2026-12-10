"""config_core -- agent-facing configuration tools for IronFlock apps.

The app owns its config-row shape and validates it through ONE injected
function; this library owns the repetitive CRUD plumbing (reads, echo-merge
writes, soft delete, verification, never-raise agent responses).
``register_asset_tools`` is the collector preset (assets, the read-only
datapoints catalog, datapoint_settings, assetstatus);
``register_config_tools`` manages any named-row config table.
``register_asset_model_tools`` serves the asset model of collector_core >= 4.0
(connections, asset types as YAML, assets keyed by generated ids);
``export_type`` / ``import_type`` move a type as a file (3.3), also through
the app's file storage (3.4: ``export_type_file``, a stored file's
``namespace`` and ``key``);
``parse_datapoint_document`` checks a type document or an asset's datapoint
list with the same rules, without a store.
See README.md for the full contract.
"""

__version__ = "3.4.0"

from .collector import (
    RECOMMENDED_PROMPT_GUIDANCE,
    SQL_DIAGNOSTICS_GUIDANCE,
)
from .documents import (
    DatapointDocument,
    datapoint_context,
    parse_datapoint_document,
    parse_datapoint_document_async,
)
from .handlers import (
    ASSET_NAME_PATTERN,
    coerce_rpc_args,
)
from .model_rows import (
    DATAPOINT_ID_PATTERN,
    EXPLICIT_DATAPOINT_ID_PATTERN,
    datapoint_id_from_name,
)
from .typefiles import (
    MAX_FILE_BYTES,
    content_hash as type_content_hash,
    parse_type_file,
)
from .register import (
    DEFAULT_TOPICS,
    FILE_TOPICS,
    MODEL_TOPICS,
    register_asset_model_tools,
    register_asset_tools,
    register_config_tools,
    write_preset_type,
)
from .model import IMPORTED_PRESET_LABEL
from .submit import (
    SubmitFeedback,
    submitted_by_person,
)

__all__ = [
    "__version__",
    "ASSET_NAME_PATTERN",
    "DATAPOINT_ID_PATTERN",
    "EXPLICIT_DATAPOINT_ID_PATTERN",
    "DEFAULT_TOPICS",
    "MODEL_TOPICS",
    "FILE_TOPICS",
    "RECOMMENDED_PROMPT_GUIDANCE",
    "SQL_DIAGNOSTICS_GUIDANCE",
    "DatapointDocument",
    "coerce_rpc_args",
    "datapoint_context",
    "datapoint_id_from_name",
    "parse_datapoint_document",
    "parse_datapoint_document_async",
    "register_asset_model_tools",
    "register_asset_tools",
    "register_config_tools",
    "write_preset_type",
    "IMPORTED_PRESET_LABEL",
    "MAX_FILE_BYTES",
    "parse_type_file",
    "type_content_hash",
    "SubmitFeedback",
    "submitted_by_person",
]
