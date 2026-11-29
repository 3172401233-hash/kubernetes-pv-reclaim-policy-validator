# kubernetes-pv-reclaim-policy-validator

验证 PV reclaim、快照和删除保护。

## 说明

这是一个**纯离线模拟器**：不连接 Kubernetes，不访问 API Server，不依赖
`kubectl` 或任何集群凭证。所有对象（PVC、PV、reclaim policy、finalizer、
volume handle、快照、Pod 引用）都以内存中的 dataclass 描述，控制器逻辑在
本地计算可删除卷与阻塞对象。

兼容 Python 3.8.2（不使用 3.9+ 语法），无第三方依赖。

## 功能

- 输入 PVC、PV（reclaim policy、finalizer、volume handle）、快照和 Pod 引用
- 计算可删除卷（`deletable_volumes`）与阻塞对象（`blocking_objects`）
- `Retain`：保留底层卷并输出保留证据（`retained_evidence`）
- `Delete`：存在快照、Pod 引用或保护 finalizer 时阻塞物理删除
- finalizer 晚到：删除请求之后才附加的 finalizer 仍会阻塞回收
- 跨命名空间引用：其他命名空间的快照 / Pod 引用同样阻塞并标注
- 错误删除：`force_delete_volume` 模拟绕过保护的控制器，记录
  `erroneous_deletions`，此后快照恢复抛出 `SnapshotRestoreError`
- 恢复顺序（`recovery_order`）：先恢复底层卷（优先从快照），再重建 PV、
  重新绑定 PVC、恢复快照，最后重启 Pod

## 运行测试

```bash
python -m unittest
```

## 代码结构

- `pv_lifecycle/models.py` — PVC / PV / VolumeSnapshot / PodReference 输入模型
- `pv_lifecycle/controller.py` — 回收评估、阻塞检测、错误删除与恢复顺序
- `test_pv_lifecycle.py` — 快照保护、finalizer（含晚到）、跨命名空间引用、
  卷恢复等 15 个用例

## 示例

```python
from pv_lifecycle import (PVC, PV, ReclaimController, ReclaimPolicy,
                          VolumeSnapshot)

controller = ReclaimController()
pv = PV(name="pv-data", reclaim_policy=ReclaimPolicy.DELETE,
        volume_handle="vol-0001", claim_namespace="app", claim_name="data")
pvc = PVC(name="data", namespace="app", volume_name="pv-data")
snap = VolumeSnapshot(name="snap-1", namespace="backup",
                      source_pvc_name="data", source_pvc_namespace="app",
                      volume_handle="vol-0001")

controller.reclaim(pv, pvc, snapshots=[snap])   # False：被快照阻塞
print(controller.report.blocking_objects)        # 跨命名空间快照证据
```
