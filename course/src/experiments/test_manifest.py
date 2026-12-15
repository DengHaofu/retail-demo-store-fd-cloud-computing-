"""实验身份、一致性校验与预算条件的离线测试；不访问集群。"""
import unittest

from experiments import manifest as manifest_module


def _manifest(**overrides):
    """构造一份合法 manifest，可按需覆盖字段。"""
    values = {
        "experiment_id": "E01-B0",
        "mode": "fixed",
        "version": "v1.6.3",
        "image_digest": "sha256:" + "a" * 64,
        "params_sha256": "b" * 64,
        "manifest_sha256": "c" * 64,
        "load_params": {"plan": "smoke", "rps": 2},
        "node_budget": {"workers": 2, "cpuMilli": 1800},
        "load_location": "pod/checkout-abc",
        "files": ["records/load.jsonl"],
    }
    values.update(overrides)
    return manifest_module.build(**values)


class ManifestTest(unittest.TestCase):
    def test_build_keeps_every_declared_field(self):
        built = _manifest()
        self.assertEqual(set(built), set(manifest_module.MANIFEST_FIELDS))

    def test_three_group_comparison_fields_include_hashes(self):
        self.assertIn("paramsSha256", manifest_module.MANIFEST_FIELDS)
        self.assertIn("manifestSha256", manifest_module.MANIFEST_FIELDS)

    def test_blank_text_field_is_rejected(self):
        for field, value in (("experiment_id", ""), ("mode", "   "),
                             ("load_location", ""), ("image_digest", "")):
            with self.subTest(field=field):
                with self.assertRaises(manifest_module.ManifestError):
                    _manifest(**{field: value})

    def test_empty_object_and_list_are_rejected(self):
        with self.assertRaises(manifest_module.ManifestError):
            _manifest(load_params={})
        with self.assertRaises(manifest_module.ManifestError):
            _manifest(files=[""])

    def test_strategy_differences_do_not_fail_validation(self):
        base = _manifest()
        other = _manifest(mode="hpa", params_sha256="d" * 64, manifest_sha256="e" * 64)
        manifest_module.validate([base, other])

    def test_condition_mismatch_is_reported_with_field_and_group(self):
        base = _manifest()
        drifted = _manifest(load_location="pod/checkout-other")
        with self.assertRaises(manifest_module.ManifestError) as caught:
            manifest_module.validate([base, drifted])
        message = str(caught.exception)
        self.assertIn("loadLocation", message)
        self.assertIn("E01-B0", message)

    def test_identity_ignores_strategy_fields(self):
        base = _manifest()
        other = _manifest(mode="autoscaler", params_sha256="d" * 64)
        self.assertEqual(manifest_module.identity(base), manifest_module.identity(other))

    def test_identity_changes_when_conditions_change(self):
        self.assertNotEqual(manifest_module.identity(_manifest()),
                            manifest_module.identity(_manifest(version="v1.7.0")))


class DriftTest(unittest.TestCase):
    """P1-3：manifest 取实际部署值，声明值只用于核对漂移。"""

    def _record(self, manifest, label="B0"):
        return {"label": label, "manifest": manifest}

    def _manifest(self, **overrides):
        values = {
            "experiment_id": "E01-B0", "mode": "fixed", "version": "v1.6.3",
            "image_digest": "sha256:" + "a" * 64, "params_sha256": "b" * 64,
            "manifest_sha256": "c" * 64, "load_params": {"plan": "p"},
            "node_budget": {"workers": 2}, "load_location": "pod/x",
            "files": ["manifest.json"],
        }
        values.update(overrides)
        return manifest_module.build(**values)

    def test_no_drift_when_values_match(self):
        matrix = {"conditions": {"version": "v1.6.3",
                                 "imageDigest": "sha256:" + "a" * 64,
                                 "loadLocation": "pod/x"}}
        self.assertEqual(batch_drift(matrix, [self._record(self._manifest())]), [])

    def test_drift_reported_with_label_and_field(self):
        matrix = {"conditions": {"version": "v1.6.3",
                                 "imageDigest": "sha256:" + "f" * 64,
                                 "loadLocation": "pod/x"}}
        problems = batch_drift(matrix, [self._record(self._manifest())])
        self.assertTrue(problems)
        self.assertIn("B0", problems[0])
        self.assertIn("imageDigest", problems[0])


def batch_drift(matrix, records):
    """调用 __main__ 里的漂移检测（私有函数，测试内直接引用）。"""
    return manifest_module.detect_drift(matrix, records)


class P0ReviewTest(unittest.TestCase):
    """A 复验标记的 3 项 P0 回归测试；全部离线。"""

    # ---- P0-1: experiments run 归档崩溃（Mapping 未导入）

    def test_actual_budget_does_not_raise_name_error(self):
        """actual_budget 用 isinstance(..., Mapping)，所在模块必须导入 Mapping。"""
        # 之前这里会抛 NameError: name 'Mapping' is not defined
        result = manifest_module.actual_budget({"budget": {"nodes": []}}, {})
        self.assertIsInstance(result, dict)
        fallback = manifest_module.actual_budget({}, {"nodeBudget": {"workers": 2}})
        self.assertEqual(fallback["source"], "matrix-declared")

    # ---- P0-2: 只比较稳定的预算条件

    def _budget_manifest(self, label, budget):
        return manifest_module.build(
            experiment_id=label, mode="fixed", version="v1.6.3",
            image_digest="sha256:" + "a" * 64, params_sha256="b" * 64,
            manifest_sha256="c" * 64, load_params={"plan": "smoke"},
            node_budget=budget, load_location="pod/x",
            files=["manifest.json"])

    def test_budget_observed_at_difference_passes(self):
        """B0/B1 预算只差 observedAt 与实时用量时必须通过。"""
        base = {"nodeCount": 3, "allocatableCpuMilli": 1800.0,
                "allocatableMemoryBytes": 1000, "businessQuota": {"cpu": "3"},
                "controlReserved": {"cpu": "200m"},
                "observedAt": "2026-01-01T00:00:00Z"}
        later = dict(base, observedAt="2026-01-01T00:00:01Z")
        manifest_module.validate([self._budget_manifest("B0", base),
                                  self._budget_manifest("B1", later)])

    def test_budget_pod_uid_and_usage_difference_passes(self):
        base = {"nodeCount": 3, "allocatableCpuMilli": 1800.0,
                "allocatableMemoryBytes": 1000, "businessQuota": {"cpu": "3"},
                "controlReserved": {"cpu": "200m"},
                "categories": {"targets": [{"uid": "uid-a", "cpuMilli": "10"}]}}
        other = dict(base, categories={"targets": [{"uid": "uid-b", "cpuMilli": "99"}]})
        manifest_module.validate([self._budget_manifest("B0", base),
                                  self._budget_manifest("B1", other)])

    def test_budget_quota_change_fails_with_group_and_field(self):
        base = {"nodeCount": 3, "allocatableCpuMilli": 1800.0,
                "allocatableMemoryBytes": 1000, "businessQuota": {"cpu": "3"},
                "controlReserved": {"cpu": "200m"}}
        changed = dict(base, businessQuota={"cpu": "5"})
        with self.assertRaises(manifest_module.ManifestError) as caught:
            manifest_module.validate([self._budget_manifest("B0", base),
                                      self._budget_manifest("B1", changed)])
        message = str(caught.exception)
        self.assertIn("nodeBudget.businessQuota", message)
        self.assertIn("B1", message)


if __name__ == '__main__':
    unittest.main()
