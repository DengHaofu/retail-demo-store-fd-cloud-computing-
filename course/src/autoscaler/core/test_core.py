"""core.decide 的离线单元测试：上升、回落、预算不足、指标异常 + 确定性。"""
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from autoscaler.core import InputError, ParameterError, decide, parse_policy

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)

POLICY = {
    "tolerance": 0.1,
    "staleSeconds": 45,
    "scaleUp": {"maxStep": 2},
    "scaleDown": {"maxStep": 1, "stabilizationSeconds": 60},
    "services": [
        {"name": "catalog", "minReplicas": 1, "maxReplicas": 4, "qpsPerPod": 50, "cpuTargetUtilization": 0.6},
        {"name": "carts", "minReplicas": 1, "maxReplicas": 4, "qpsPerPod": 30, "cpuTargetUtilization": 0.6},
    ],
}
RUNNING = {"catalog": {"recommendations": []}, "carts": {"recommendations": []}}  # past startup


def svc(desired, *, cpu=256.0, memory=256.0, created=None, scheduled=None, ready=None, terminating=0):
    created = desired if created is None else created
    return {"desired": desired, "created": created, "scheduled": created if scheduled is None else scheduled,
            "ready": created if ready is None else ready, "terminating": terminating,
            "podCpuMilli": cpu, "podMemoryMi": memory}


def resources(catalog, carts, *, nodes=None, quota=None):
    nodes = nodes if nodes is not None else [
        {"name": "w1", "freeCpuMilli": 2000, "freeMemoryMi": 4000, "targetCpuMilli": 0, "targetMemoryMi": 0},
        {"name": "w2", "freeCpuMilli": 2000, "freeMemoryMi": 4000, "targetCpuMilli": 0, "targetMemoryMi": 0},
    ]
    return {"observedAt": NOW.isoformat(), "services": {"catalog": catalog, "carts": carts},
            "nodes": nodes, "quota": quota, "pending": []}


def sig(value, *, valid=True, at=NOW):
    return {"value": value, "valid": valid, "at": at.isoformat(), "windowSeconds": 15}


def metrics(catalog_qps, carts_qps, *, catalog_cpu=None, carts_cpu=None):
    def one(qps, cpu):
        return {"qps": qps if isinstance(qps, dict) else sig(qps),
                "cpu": cpu if isinstance(cpu, dict) else sig(cpu if cpu is not None else 1.0)}
    return {"catalog": one(catalog_qps, catalog_cpu), "carts": one(carts_qps, carts_cpu)}


def run(m, r, history=RUNNING, now=NOW, policy=POLICY):
    return decide(metrics=m, resources=r, parameters=policy, history=history, now=now)


class ScaleUpTest(unittest.TestCase):
    def test_qps_increase_scales_up(self):
        out = run(metrics(120, 20), resources(svc(1), svc(1)))  # 120/50 = 2.4 -> 3
        self.assertEqual(out["changes"], {"catalog": 3})
        self.assertEqual(out["services"]["catalog"]["candidate"], 3)
        self.assertEqual(out["services"]["catalog"]["action"], "scale-up")
        self.assertEqual(out["services"]["carts"]["action"], "hold")

    def test_cpu_signal_also_drives_scale_up(self):
        # qps low but CPU 600m on one 256m pod at 60% target -> 600/153.6 = 3.9 -> 4, step 2 -> 3
        out = run(metrics(10, 10, catalog_cpu=600), resources(svc(1), svc(1)))
        self.assertEqual(out["changes"], {"catalog": 3})
        self.assertIn("scale-up step limit 2", " ".join(out["services"]["catalog"]["reasons"]))

    def test_max_replicas_clamp(self):
        out = run(metrics(1000, 10), resources(svc(3), svc(1)))
        self.assertEqual(out["changes"], {"catalog": 4})


class ScaleDownTest(unittest.TestCase):
    def test_stabilization_window_holds(self):
        history = {"catalog": {"recommendations": [[(NOW - timedelta(seconds=30)).isoformat(), 3]]},
                   "carts": {"recommendations": []}}
        out = run(metrics(20, 10), resources(svc(3), svc(1)), history=history)
        self.assertEqual(out["changes"], {})
        self.assertEqual(out["services"]["catalog"]["want"], 3)

    def test_scale_down_after_window_one_step(self):
        history = {"catalog": {"recommendations": [[(NOW - timedelta(seconds=90)).isoformat(), 3]]},
                   "carts": {"recommendations": []}}
        out = run(metrics(20, 10), resources(svc(3), svc(1)), history=history)
        self.assertEqual(out["changes"], {"catalog": 2})  # want 1, step limit 1
        self.assertEqual(out["services"]["catalog"]["action"], "scale-down")

    def test_startup_never_scales_down_immediately(self):
        out = run(metrics(20, 10), resources(svc(3), svc(1)), history={})
        self.assertEqual(out["changes"], {})
        self.assertIn("startup", " ".join(out["services"]["catalog"]["reasons"]))

    def test_tolerance_band_keeps_replicas(self):
        out = run(metrics(105, 10), resources(svc(2), svc(1)))  # 2.1 vs 2 -> within 10%
        self.assertEqual(out["changes"], {})


class BadMetricsTest(unittest.TestCase):
    def test_all_invalid_holds_even_when_values_look_like_zero(self):
        bad = {"value": 0, "valid": False, "reason": "scrape failed"}
        out = run(metrics(bad, 10, catalog_cpu=bad), resources(svc(3), svc(1)))
        self.assertNotIn("catalog", out["changes"])
        self.assertIn("metrics unavailable", " ".join(out["services"]["catalog"]["reasons"]))

    def test_stale_metrics_are_invalid(self):
        old = NOW - timedelta(seconds=300)
        out = run(metrics(sig(0, at=old), 10, catalog_cpu=sig(0, at=old)), resources(svc(3), svc(1)))
        signals = out["services"]["catalog"]["signals"]
        self.assertFalse(signals["qps"]["valid"])
        self.assertIn("stale", signals["qps"]["reason"])
        self.assertNotIn("catalog", out["changes"])

    def test_partial_metrics_block_scale_down_but_allow_scale_up(self):
        bad = {"valid": False, "reason": "metrics-server down"}
        down = run(metrics(5, 10, catalog_cpu=bad), resources(svc(3), svc(1)))
        self.assertNotIn("catalog", down["changes"])
        up = run(metrics(150, 10, catalog_cpu=bad), resources(svc(1), svc(1)))
        self.assertEqual(up["changes"], {"catalog": 3})

    def test_missing_service_metrics_hold(self):
        out = run({}, resources(svc(2), svc(2)))
        self.assertEqual(out["changes"], {})


class BudgetTest(unittest.TestCase):
    QUOTA = {"hardCpuMilli": 1000, "hardMemoryMi": 10000, "usedCpuMilli": 512, "usedMemoryMi": 768,
             "targetUsedCpuMilli": 512, "targetUsedMemoryMi": 768}

    def test_reclaim_respects_missing_stale_and_partial_metrics(self):
        node = {"name": "w1", "freeCpuMilli": 0, "freeMemoryMi": 0,
                "targetCpuMilli": 1024, "targetMemoryMi": 1792}
        quota = dict(self.QUOTA, hardCpuMilli=1024, usedCpuMilli=1024, targetUsedCpuMilli=1024)
        stale = sig(1, at=NOW - timedelta(seconds=100))
        cases = {
            "missing": {"catalog": metrics(180, 1)["catalog"]},
            "stale": metrics(180, stale, carts_cpu=stale),
            "partial": metrics(180, 1, carts_cpu={"valid": False}),
        }
        for case, sample in cases.items():
            for limit in ({"nodes": [node]}, {"quota": quota}):
                with self.subTest(case=case, limit=next(iter(limit))):
                    out = run(sample, resources(svc(1), svc(3, memory=512), **limit))
                    self.assertFalse(out["services"]["carts"]["metricsComplete"])
                    self.assertEqual(out["changes"], {})
                    self.assertEqual(out["budget"]["fairShare"], {"catalog": 1, "carts": 3})
                    self.assertEqual(out["services"]["catalog"]["budget"]["unmetReplicas"], 3)

    def test_budget_pressure_cannot_cancel_scale_down_stabilization(self):
        quota = dict(self.QUOTA, hardCpuMilli=1024, usedCpuMilli=1024, targetUsedCpuMilli=1024)
        state = resources(svc(1), svc(3), quota=quota)
        first = run(metrics(180, 1), state, history={})
        self.assertEqual(first["changes"], {})
        self.assertEqual(first["services"]["carts"]["want"], 3)
        later = NOW + timedelta(seconds=61)
        fresh = {name: {"qps": sig(qps, at=later), "cpu": sig(1, at=later)}
                 for name, qps in (("catalog", 180), ("carts", 1))}
        self.assertEqual(run(fresh, state, history=first["history"], now=later)["changes"],
                         {"carts": 2})

    def test_quota_conflict_reports_unmet_and_is_deterministic(self):
        r = resources(svc(1), svc(1, memory=512), quota=self.QUOTA)
        m = metrics(200, 120)  # both want 4 (raw 4.0 each)
        out = run(m, r)
        self.assertTrue(out["budget"]["conflict"])
        # 1000m fits 3 pods: mins (1+1) then the tie goes to catalog (config order).
        self.assertEqual(out["budget"]["fairShare"], {"catalog": 2, "carts": 1})
        self.assertEqual(out["changes"], {"catalog": 2})
        self.assertEqual(out["services"]["carts"]["budget"]["unmetReplicas"], 3)
        self.assertEqual(out["services"]["carts"]["budget"]["limitedBy"], "quota-cpu")
        self.assertEqual(run(m, r), out)

    def test_config_order_breaks_equal_pressure_ties(self):
        policy = {**POLICY, "services": list(reversed(POLICY["services"]))}
        out = run(metrics(200, 120), resources(svc(1), svc(1), quota=self.QUOTA), policy=policy)
        self.assertEqual(out["budget"]["fairShare"], {"carts": 2, "catalog": 1})
        self.assertEqual(out["changes"], {"carts": 2})

    def test_higher_pressure_wins_the_spare_replica(self):
        out = run(metrics(200, 60), resources(svc(1), svc(1, memory=512), quota=self.QUOTA))
        self.assertEqual(out["budget"]["fairShare"], {"catalog": 2, "carts": 1})
        out = run(metrics(60, 120), resources(svc(1), svc(1, memory=512), quota=self.QUOTA))
        self.assertEqual(out["budget"]["fairShare"], {"catalog": 1, "carts": 2})

    def test_reclaim_then_wait_for_release(self):
        # One node, completely full: catalog 1 pod + carts 3 pods. Room for 4 target pods in total.
        full = [{"name": "w1", "freeCpuMilli": 0, "freeMemoryMi": 0,
                 "targetCpuMilli": 1024, "targetMemoryMi": 256 + 3 * 512}]
        m = metrics(180, 72)  # catalog raw 3.6 (want 4), carts raw 2.4 (want 3)
        out = run(m, resources(svc(1), svc(3, memory=512), nodes=full))
        self.assertEqual(out["budget"]["fairShare"], {"catalog": 2, "carts": 2})
        self.assertEqual(out["changes"], {"carts": 2})  # reclaim first...
        catalog = out["services"]["catalog"]
        self.assertEqual(catalog["final"], 1)           # ...catalog waits: space not released yet
        self.assertIn("waiting for capacity release", " ".join(catalog["reasons"]))
        self.assertEqual(catalog["budget"]["deferredReplicas"], 1)
        self.assertIn("budget reclaim", " ".join(out["services"]["carts"]["reasons"]))

        # Next cycle: the carts pod is still terminating -> still no free space -> still wait.
        out = run(m, resources(svc(1), svc(2, memory=512, terminating=1), nodes=full))
        self.assertEqual(out["changes"], {})

        # Release confirmed: the pod is gone and its space is free -> catalog scales up.
        released = [{"name": "w1", "freeCpuMilli": 256, "freeMemoryMi": 512,
                     "targetCpuMilli": 768, "targetMemoryMi": 256 + 2 * 512}]
        out = run(m, resources(svc(1), svc(2, memory=512), nodes=released))
        self.assertEqual(out["changes"], {"catalog": 2})

    def test_pending_pods_reserve_space(self):
        nodes = [{"name": "w1", "freeCpuMilli": 256, "freeMemoryMi": 4000, "targetCpuMilli": 512,
                  "targetMemoryMi": 768}]
        # carts already asked for 2 (one pod pending): the free 256m is promised to it.
        out = run(metrics(150, 50), resources(svc(1), svc(2, memory=512, created=2, scheduled=1), nodes=nodes))
        self.assertEqual(out["services"]["catalog"]["final"], 1)

    def test_uncreated_pod_reserves_quota_before_scale_up(self):
        quota = dict(self.QUOTA, hardCpuMilli=768)
        state = resources(svc(1), svc(2, created=1), quota=quota)
        out = run(metrics(200, 60), state)
        self.assertEqual(out["budget"]["fairShare"], {"catalog": 2, "carts": 1})
        self.assertEqual(out["changes"], {"carts": 1})
        budget = out["services"]["catalog"]["budget"]
        self.assertEqual((budget["limitedBy"], budget["deferredReplicas"]), ("quota-cpu", 1))

    def test_node_fragmentation_is_detected(self):
        # 400m CPU free in total but split 200m + 200m: a 256m pod fits on no single node.
        split = [{"name": "w1", "freeCpuMilli": 200, "freeMemoryMi": 4000, "targetCpuMilli": 0, "targetMemoryMi": 0},
                 {"name": "w2", "freeCpuMilli": 200, "freeMemoryMi": 4000, "targetCpuMilli": 0, "targetMemoryMi": 0}]
        out = run(metrics(150, 10), resources(svc(1), svc(1, memory=512), nodes=split))
        self.assertEqual(out["changes"], {})
        self.assertEqual(out["services"]["catalog"]["budget"]["limitedBy"], "node-cpu")
        # One node has the CPU, the other the memory, none has both.
        mixed = [{"name": "w1", "freeCpuMilli": 300, "freeMemoryMi": 100, "targetCpuMilli": 0, "targetMemoryMi": 0},
                 {"name": "w2", "freeCpuMilli": 100, "freeMemoryMi": 1000, "targetCpuMilli": 0, "targetMemoryMi": 0}]
        out = run(metrics(150, 10), resources(svc(1), svc(1, memory=512), nodes=mixed))
        self.assertEqual(out["services"]["catalog"]["budget"]["limitedBy"], "node-fragmentation")

    def test_minimum_kept_even_over_budget(self):
        nodes = [{"name": "w1", "freeCpuMilli": 0, "freeMemoryMi": 0, "targetCpuMilli": 256, "targetMemoryMi": 256}]
        out = run(metrics(10, 10), resources(svc(1), svc(1, memory=512), nodes=nodes))
        self.assertEqual(out["services"]["carts"]["final"], 1)
        self.assertIn("minimum replicas exceed budget", " ".join(out["services"]["carts"]["reasons"]))


class ContractTest(unittest.TestCase):
    def test_preparsed_policy_reuses_validation_and_preserves_decision(self):
        sample = metrics(200, 20)
        state = resources(svc(1), svc(3))
        expected = run(sample, state)
        policy = parse_policy(POLICY)
        with patch("autoscaler.core.decision.parse_policy") as parse:
            self.assertEqual(run(sample, state, policy=policy), expected)
            parse.assert_not_called()

    def test_missing_qps_key_does_not_disable_the_signal(self):
        service = dict(POLICY["services"][0])
        del service["qpsPerPod"]
        with self.assertRaisesRegex(ParameterError, "missing 'qpsPerPod'"):
            parse_policy({**POLICY, "services": [service]})

    def test_rejects_bad_parameters(self):
        bad = {**POLICY, "services": [{**POLICY["services"][0], "maxReplicas": 0}]}
        with self.assertRaises(ParameterError):
            parse_policy(bad)
        with self.assertRaises(ParameterError):
            parse_policy({**POLICY, "tolerance": 2})

    def test_requires_aware_now(self):
        with self.assertRaises(InputError):
            run(metrics(10, 10), resources(svc(1), svc(1)), now=datetime(2026, 12, 13))

    def test_requires_service_state(self):
        with self.assertRaises(InputError):
            run(metrics(10, 10), {"services": {"catalog": svc(1)}, "nodes": [], "quota": None})

    def test_qps_disabled_uses_cpu_only(self):
        policy = {**POLICY, "services": [{**s, "qpsPerPod": None} for s in POLICY["services"]]}
        out = run(metrics(10_000, 10, catalog_cpu=10), resources(svc(2), svc(1)), policy=policy)
        self.assertFalse(out["services"]["catalog"]["signals"]["qps"]["used"])
        self.assertLessEqual(out["services"]["catalog"]["final"], 2)


if __name__ == "__main__":
    unittest.main()
