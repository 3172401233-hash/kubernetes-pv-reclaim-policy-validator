"""Unit tests for the offline PV lifecycle validator."""

import unittest

from pv_lifecycle import (
    PVC,
    PV,
    PodReference,
    ReclaimController,
    ReclaimPolicy,
    SnapshotRestoreError,
    VolumeSnapshot,
    PV_PROTECTION_FINALIZER,
)


def make_pv(policy=ReclaimPolicy.DELETE, finalizers=()):
    return PV(
        name="pv-data",
        reclaim_policy=policy,
        volume_handle="vol-0001",
        claim_namespace="app",
        claim_name="data",
        finalizers=list(finalizers),
    )


def make_pvc():
    return PVC(name="data", namespace="app", volume_name="pv-data")


def make_snapshot(namespace="app"):
    return VolumeSnapshot(
        name="snap-1",
        namespace=namespace,
        source_pvc_name="data",
        source_pvc_namespace="app",
        volume_handle="vol-0001",
    )


def make_pod(namespace="app"):
    return PodReference(
        pod_name="web-0",
        namespace=namespace,
        pvc_name="data",
        pvc_namespace="app",
    )


class DeletePolicyTest(unittest.TestCase):
    def test_delete_without_blockers_removes_volume(self):
        controller = ReclaimController()
        deleted = controller.reclaim(make_pv(), make_pvc())
        self.assertTrue(deleted)
        self.assertEqual(controller.report.deletable_volumes, ["vol-0001"])
        self.assertEqual(controller.report.blocking_objects, [])

    def test_snapshot_blocks_volume_deletion(self):
        controller = ReclaimController()
        deleted = controller.reclaim(make_pv(), make_pvc(),
                                     snapshots=[make_snapshot()])
        self.assertFalse(deleted)
        self.assertEqual(controller.report.deletable_volumes, [])
        self.assertIn("snapshot:app/snap-1", controller.report.blocking_objects)

    def test_cross_namespace_snapshot_blocks_with_evidence(self):
        controller = ReclaimController()
        deleted = controller.reclaim(make_pv(), make_pvc(),
                                     snapshots=[make_snapshot(namespace="backup")])
        self.assertFalse(deleted)
        blockers = controller.report.blocking_objects
        self.assertTrue(any("cross-namespace" in b for b in blockers))
        self.assertTrue(any(b.startswith("snapshot:backup/snap-1") for b in blockers))


class RetainPolicyTest(unittest.TestCase):
    def test_retain_keeps_volume_and_records_evidence(self):
        controller = ReclaimController()
        deleted = controller.reclaim(make_pv(policy=ReclaimPolicy.RETAIN),
                                     make_pvc())
        self.assertFalse(deleted)
        self.assertEqual(controller.report.deletable_volumes, [])
        evidence = controller.report.retained_evidence
        self.assertEqual(len(evidence), 1)
        self.assertIn("vol-0001", evidence[0])
        self.assertIn("Retain", evidence[0])

    def test_retain_volume_remains_restorable_for_snapshot(self):
        controller = ReclaimController()
        controller.reclaim(make_pv(policy=ReclaimPolicy.RETAIN), make_pvc())
        restored = controller.restore_snapshot(make_snapshot())
        self.assertEqual(restored, "restored-volume-from-snapshot:app/snap-1")


class FinalizerTest(unittest.TestCase):
    def test_protection_finalizer_blocks_deletion(self):
        controller = ReclaimController()
        pv = make_pv(finalizers=[PV_PROTECTION_FINALIZER])
        deleted = controller.reclaim(pv, make_pvc())
        self.assertFalse(deleted)
        self.assertTrue(any(b.startswith("finalizer:")
                            for b in controller.report.blocking_objects))

    def test_late_finalizer_still_blocks(self):
        controller = ReclaimController()
        pv = make_pv()
        pvc = make_pvc()
        # Deletion is requested before the protection finalizer lands.
        pv.deletion_requested = True
        pvc.deleted = True
        controller.add_finalizer(pv, PV_PROTECTION_FINALIZER)
        deleted = controller.reclaim(pv, pvc)
        self.assertFalse(deleted)
        self.assertEqual(controller.report.deletable_volumes, [])
        self.assertTrue(any(b.startswith("finalizer:")
                            for b in controller.report.blocking_objects))


class PodReferenceTest(unittest.TestCase):
    def test_same_namespace_pod_blocks(self):
        controller = ReclaimController()
        deleted = controller.reclaim(make_pv(), make_pvc(),
                                     pod_refs=[make_pod()])
        self.assertFalse(deleted)
        self.assertIn("pod:app/web-0", controller.report.blocking_objects)

    def test_cross_namespace_pod_blocks(self):
        controller = ReclaimController()
        deleted = controller.reclaim(make_pv(), make_pvc(),
                                     pod_refs=[make_pod(namespace="other")])
        self.assertFalse(deleted)
        blockers = controller.report.blocking_objects
        self.assertTrue(any(b.startswith("pod:other/web-0") for b in blockers))
        self.assertTrue(any("cross-namespace" in b for b in blockers))

    def test_unrelated_pod_does_not_block(self):
        controller = ReclaimController()
        stranger = PodReference(pod_name="x", namespace="other",
                                pvc_name="other-pvc", pvc_namespace="other")
        deleted = controller.reclaim(make_pv(), make_pvc(), pod_refs=[stranger])
        self.assertTrue(deleted)


class ErroneousDeletionTest(unittest.TestCase):
    def test_force_delete_with_snapshot_is_erroneous_and_restore_fails(self):
        controller = ReclaimController()
        pv = make_pv()
        snap = make_snapshot()
        safe = controller.force_delete_volume(pv, snapshots=[snap])
        self.assertFalse(safe)
        self.assertEqual(len(controller.report.erroneous_deletions), 1)
        self.assertIn("vol-0001", controller.report.erroneous_deletions[0])
        with self.assertRaises(SnapshotRestoreError):
            controller.restore_snapshot(snap)

    def test_force_delete_without_blockers_is_safe(self):
        controller = ReclaimController()
        safe = controller.force_delete_volume(make_pv())
        self.assertTrue(safe)
        self.assertEqual(controller.report.erroneous_deletions, [])
        self.assertEqual(controller.report.deletable_volumes, ["vol-0001"])


class RecoveryTest(unittest.TestCase):
    def test_recovery_order_restores_volume_before_consumers(self):
        controller = ReclaimController()
        pv = make_pv()
        pvc = make_pvc()
        snap = make_snapshot()
        pod = make_pod(namespace="other")
        controller.force_delete_volume(pv, snapshots=[snap], pod_refs=[pod])

        order = controller.recover(pv, pvc, snapshots=[snap], pod_refs=[pod])
        self.assertEqual(order[0],
                         "restore-volume:vol-0001 from snapshot:app/snap-1")
        self.assertEqual(order[1], "recreate-pv:pv-data reclaim=Delete")
        self.assertEqual(order[2], "rebind-pvc:app/data -> pv/pv-data")
        self.assertEqual(order[3], "restore-snapshot:app/snap-1")
        self.assertEqual(order[4], "restart-pod:other/web-0")
        # Volume must come back before anything that consumes it.
        self.assertLess(
            order.index("restore-volume:vol-0001 from snapshot:app/snap-1"),
            order.index("restart-pod:other/web-0"),
        )

    def test_volume_recovery_makes_snapshot_restorable_again(self):
        controller = ReclaimController()
        pv = make_pv()
        pvc = make_pvc()
        snap = make_snapshot()
        controller.force_delete_volume(pv, snapshots=[snap])
        with self.assertRaises(SnapshotRestoreError):
            controller.restore_snapshot(snap)
        controller.recover(pv, pvc, snapshots=[snap])
        restored = controller.restore_snapshot(snap)
        self.assertEqual(restored, "restored-volume-from-snapshot:app/snap-1")

    def test_recovery_without_snapshot_recreates_empty_volume(self):
        controller = ReclaimController()
        pv = make_pv()
        pvc = make_pvc()
        controller.force_delete_volume(pv)
        order = controller.recover(pv, pvc)
        self.assertEqual(order[0],
                         "recreate-empty-volume:vol-0001 (no snapshot available)")


if __name__ == "__main__":
    unittest.main()
