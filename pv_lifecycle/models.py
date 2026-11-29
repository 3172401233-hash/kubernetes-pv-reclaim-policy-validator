"""Input model for the PV lifecycle validator.

Everything here is a plain in-memory description of the objects a
Kubernetes cluster would contain.  No API server is ever contacted.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import List

# Finalizer that the Kubernetes PV protection controller adds while a PV
# is still in use.  A volume must not be physically deleted while this
# finalizer is present.
PV_PROTECTION_FINALIZER = "kubernetes.io/pv-protection"


class ReclaimPolicy(Enum):
    """PersistentVolume reclaim policies relevant to this validator."""

    RETAIN = "Retain"
    DELETE = "Delete"


@dataclass
class PVC:
    """A PersistentVolumeClaim that has (or had) a bound PV."""

    name: str
    namespace: str
    volume_name: str
    deleted: bool = False


@dataclass
class PV:
    """A PersistentVolume backed by a physical volume handle."""

    name: str
    reclaim_policy: ReclaimPolicy
    volume_handle: str
    claim_namespace: str = ""
    claim_name: str = ""
    finalizers: List[str] = field(default_factory=list)
    deletion_requested: bool = False


@dataclass
class VolumeSnapshot:
    """A snapshot whose backing data depends on a volume handle."""

    name: str
    namespace: str
    source_pvc_name: str
    source_pvc_namespace: str
    volume_handle: str
    ready_to_use: bool = True


@dataclass
class PodReference:
    """A pod that mounts a PVC, possibly from another namespace."""

    pod_name: str
    namespace: str
    pvc_name: str
    pvc_namespace: str
