"""Reclaim-policy controller simulation.

The controller mirrors what the Kubernetes PV reclaim logic *should* do,
plus a ``force_delete_volume`` path that mirrors the buggy behaviour of
deleting the underlying volume while snapshots or pods still reference
it.  Everything is computed in memory; no cluster is contacted.
"""

from dataclasses import dataclass, field
from typing import List, Sequence

from .models import (
    PVC,
    PV,
    PodReference,
    ReclaimPolicy,
    VolumeSnapshot,
    PV_PROTECTION_FINALIZER,
)


class SnapshotRestoreError(Exception):
    """Raised when a snapshot cannot be restored because its backing
    volume was deleted underneath it."""


@dataclass
class ReclaimReport:
    """Computed result of a lifecycle validation run."""

    deletable_volumes: List[str] = field(default_factory=list)
    blocking_objects: List[str] = field(default_factory=list)
    erroneous_deletions: List[str] = field(default_factory=list)
    retained_evidence: List[str] = field(default_factory=list)
    recovery_order: List[str] = field(default_factory=list)


class ReclaimController:
    """Evaluates PV reclaim decisions against snapshots and pod refs."""

    def __init__(self):
        self._deleted_volumes = set()
        self.report = ReclaimReport()

    # ------------------------------------------------------------------
    # blocking analysis
    # ------------------------------------------------------------------
    def find_blockers(
        self,
        pv: PV,
        snapshots: Sequence[VolumeSnapshot] = (),
        pod_refs: Sequence[PodReference] = (),
    ) -> List[str]:
        """Return every object that must block physical volume deletion."""
        blockers = []
        if PV_PROTECTION_FINALIZER in pv.finalizers:
            blockers.append(
                "finalizer:%s on pv/%s" % (PV_PROTECTION_FINALIZER, pv.name)
            )
        for snap in snapshots:
            if snap.volume_handle != pv.volume_handle:
                continue
            scope = ""
            if snap.namespace != pv.claim_namespace:
                scope = " (cross-namespace, claim in %s)" % pv.claim_namespace
            blockers.append(
                "snapshot:%s/%s%s" % (snap.namespace, snap.name, scope)
            )
        for pod in pod_refs:
            if (
                pod.pvc_name != pv.claim_name
                or pod.pvc_namespace != pv.claim_namespace
            ):
                continue
            scope = ""
            if pod.namespace != pod.pvc_namespace:
                scope = " (cross-namespace, pvc in %s)" % pod.pvc_namespace
            blockers.append("pod:%s/%s%s" % (pod.namespace, pod.pod_name, scope))
        return blockers

    def is_deletable(
        self,
        pv: PV,
        snapshots: Sequence[VolumeSnapshot] = (),
        pod_refs: Sequence[PodReference] = (),
    ) -> bool:
        """A volume is deletable only under Delete policy with no blockers."""
        if pv.reclaim_policy is not ReclaimPolicy.DELETE:
            return False
        if pv.volume_handle in self._deleted_volumes:
            return False
        return not self.find_blockers(pv, snapshots, pod_refs)

    # ------------------------------------------------------------------
    # reclaim paths
    # ------------------------------------------------------------------
    def reclaim(
        self,
        pv: PV,
        pvc: PVC,
        snapshots: Sequence[VolumeSnapshot] = (),
        pod_refs: Sequence[PodReference] = (),
    ) -> bool:
        """Process a PVC deletion.  Returns True if the volume was deleted.

        Finalizers are re-read from the PV at reclaim time, so a
        protection finalizer that arrived *after* the deletion was
        requested still blocks the physical deletion.
        """
        pvc.deleted = True
        pv.deletion_requested = True

        if pv.reclaim_policy is ReclaimPolicy.RETAIN:
            self.report.retained_evidence.append(
                "retain: pv/%s volume:%s kept (policy=Retain, pvc=%s/%s deleted)"
                % (pv.name, pv.volume_handle, pvc.namespace, pvc.name)
            )
            return False

        blockers = self.find_blockers(pv, snapshots, pod_refs)
        if blockers:
            for blocker in blockers:
                if blocker not in self.report.blocking_objects:
                    self.report.blocking_objects.append(blocker)
            return False

        self._deleted_volumes.add(pv.volume_handle)
        if pv.volume_handle not in self.report.deletable_volumes:
            self.report.deletable_volumes.append(pv.volume_handle)
        return True

    def add_finalizer(self, pv: PV, finalizer: str) -> None:
        """Attach a finalizer; may be called after deletion was requested
        to simulate a late-arriving protection finalizer."""
        if finalizer not in pv.finalizers:
            pv.finalizers.append(finalizer)

    # ------------------------------------------------------------------
    # buggy controller / error detection
    # ------------------------------------------------------------------
    def force_delete_volume(
        self,
        pv: PV,
        snapshots: Sequence[VolumeSnapshot] = (),
        pod_refs: Sequence[PodReference] = (),
    ) -> bool:
        """Delete the underlying volume without honouring protections.

        Returns True when the deletion was actually safe.  When blockers
        existed the deletion is recorded as erroneous.
        """
        blockers = self.find_blockers(pv, snapshots, pod_refs)
        self._deleted_volumes.add(pv.volume_handle)
        if blockers:
            self.report.erroneous_deletions.append(
                "volume:%s (pv/%s) deleted despite: %s"
                % (pv.volume_handle, pv.name, ", ".join(blockers))
            )
            return False
        if pv.volume_handle not in self.report.deletable_volumes:
            self.report.deletable_volumes.append(pv.volume_handle)
        return True

    # ------------------------------------------------------------------
    # snapshot restore and recovery
    # ------------------------------------------------------------------
    def restore_snapshot(self, snapshot: VolumeSnapshot) -> str:
        """Restore a snapshot; fails if its backing volume was deleted."""
        if snapshot.volume_handle in self._deleted_volumes:
            raise SnapshotRestoreError(
                "snapshot:%s/%s cannot be restored: backing volume:%s "
                "was deleted" % (
                    snapshot.namespace,
                    snapshot.name,
                    snapshot.volume_handle,
                )
            )
        return "restored-volume-from-snapshot:%s/%s" % (
            snapshot.namespace,
            snapshot.name,
        )

    def recover(
        self,
        pv: PV,
        pvc: PVC,
        snapshots: Sequence[VolumeSnapshot] = (),
        pod_refs: Sequence[PodReference] = (),
    ) -> List[str]:
        """Emit the ordered recovery plan after an erroneous deletion.

        Order: restore the physical volume (from a snapshot when one
        exists), recreate the PV, rebind the PVC, restore remaining
        snapshots, then restart pods.
        """
        order = []
        related_snapshots = [
            s for s in snapshots if s.volume_handle == pv.volume_handle
        ]
        related_pods = [
            p
            for p in pod_refs
            if p.pvc_name == pv.claim_name
            and p.pvc_namespace == pv.claim_namespace
        ]

        if pv.volume_handle in self._deleted_volumes:
            if related_snapshots:
                source = related_snapshots[0]
                order.append(
                    "restore-volume:%s from snapshot:%s/%s"
                    % (pv.volume_handle, source.namespace, source.name)
                )
            else:
                order.append(
                    "recreate-empty-volume:%s (no snapshot available)"
                    % pv.volume_handle
                )
            self._deleted_volumes.discard(pv.volume_handle)

        order.append(
            "recreate-pv:%s reclaim=%s" % (pv.name, pv.reclaim_policy.value)
        )
        order.append(
            "rebind-pvc:%s/%s -> pv/%s" % (pvc.namespace, pvc.name, pv.name)
        )
        for snap in related_snapshots:
            order.append("restore-snapshot:%s/%s" % (snap.namespace, snap.name))
        for pod in related_pods:
            order.append("restart-pod:%s/%s" % (pod.namespace, pod.pod_name))

        self.report.recovery_order.extend(order)
        return order
