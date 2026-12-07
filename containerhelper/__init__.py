"""Sizing VeraCrypt containers and calibrating by accumulated measurements."""

#: The program's version, `X.Y.Z`. A release is tagged `vX.Y.Z` on the
#: commit that carries this number, and the update check compares the two:
#: a tag ahead of the number here would offer the running copy to itself.
__version__ = "0.1.0"

from .model import (
    DEFAULT_CLUSTER_BYTES,
    DEFAULT_SAFETY_BYTES,
    MIB,
    VC_HEADERS_BYTES,
    CopySlackModel,
    MetadataModel,
    Payload,
    Solution,
    ceil_div,
    round_up,
    solve_container_mib,
)
from .records import (
    Issue,
    Record,
    Store,
    StoreError,
    build_models,
    forecast,
    validate,
)
from .sizes import ScanResult, cluster_size, mounted_drives, scan_path, volume_usage

__all__ = [
    "MIB",
    "VC_HEADERS_BYTES",
    "DEFAULT_CLUSTER_BYTES",
    "DEFAULT_SAFETY_BYTES",
    "MetadataModel",
    "CopySlackModel",
    "Payload",
    "Solution",
    "solve_container_mib",
    "ceil_div",
    "round_up",
    "Record",
    "Issue",
    "Store",
    "StoreError",
    "validate",
    "build_models",
    "forecast",
    "ScanResult",
    "scan_path",
    "volume_usage",
    "cluster_size",
    "mounted_drives",
]
