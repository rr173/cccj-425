"""演练调度的 HTTP 端到端测试：真实起线程服务器，用 urllib 走完整老师操作流程。"""

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from flood_sandbox.api import build_server


def http(method, url, body=None):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


CORRIDOR = {
    "width": 5,
    "height": 3,
    "elevations": {
        "0,0": 9, "1,0": 9, "2,0": 9, "3,0": 9, "4,0": 9,
        "0,1": 0, "1,1": 0, "2,1": 0, "3,1": 0, "4,1": 9,
        "0,2": 9, "1,2": 9, "2,2": 9, "3,2": 9, "4,2": 9,
    },
}


class DrillApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.httpd, self.service, self.platform = build_server(
            f"{self.tmp.name}/service.db",
            f"{self.tmp.name}/platform.db",
            host="127.0.0.1", port=0,
        )
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        # 冻结一张通道图 V1（门在冻结图中为开：不登记关闭边）
        status, m = http("POST", f"{self.base}/admin/map/init", CORRIDOR)
        self.assertEqual(status, 200, m)
        status, v = http("POST", f"{self.base}/admin/versions", {"note": "演练图"})
        self.assertEqual(status, 200, v)
        self.version = v["version"]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.service.close()
        self.platform.close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def _create_drill(self, **over):
        body = {
            "version": self.version,
            "name": "初一(3)班涨水疏散",
            "roads": [[[0, 1], [1, 1]], [[1, 1], [2, 1]], [[2, 1], [3, 1]]],
            "teams": [
                {"team_id": "T1", "start": [1, 1], "size": 12},
                {"team_id": "T2", "start": [2, 1], "size": 8},
            ],
            "shelter": {"cell": [3, 1], "capacity": 30},
            "gates": [[[0, 1], [1, 1]]],
            "beats": [
                {"water_level": 0, "maintenance": []},
                {"water_level": 1, "maintenance": []},
                {"water_level": 1, "maintenance": []},
            ],
        }
        body.update(over)
        return http("POST", f"{self.base}/drills", body)

    def test_full_teacher_workflow_over_http(self):
        # 1. 开立演练
        status, drill = self._create_drill()
        self.assertEqual(status, 200, drill)
        did = drill["drill_id"]
        self.assertEqual(did, "DRL-1")
        self.assertEqual(drill["next_beat"], 0)
        self.assertEqual(drill["gates"][0]["initial_closed"], False)
        self.assertEqual([t["team_id"] for t in drill["teams"]], ["T1", "T2"])

        # 列表 / 详情
        status, listing = http("GET", f"{self.base}/drills")
        self.assertEqual(status, 200)
        self.assertTrue(any(d["drill_id"] == did for d in listing))
        status, got = http("GET", f"{self.base}/drills/{did}")
        self.assertEqual(status, 200)
        self.assertEqual(got["beat_count"], 3)

        # 2. 求解可执行方案
        status, plan = http("POST", f"{self.base}/drills/{did}/plans", {})
        self.assertEqual(status, 200, plan)
        self.assertTrue(plan["feasible"], plan)
        pid = plan["plan_id"]
        self.assertEqual(pid, "PLN-1")
        self.assertEqual(plan["status"], "active")
        self.assertEqual(plan["last_entry_beat"], 1)
        self.assertEqual(plan["switch_count"], 1)
        self.assertEqual(len(plan["instructions"]), 3)
        # 方案详情与演练下方案列表
        status, plan2 = http("GET", f"{self.base}/plans/{pid}")
        self.assertEqual(status, 200)
        self.assertEqual(plan2["plan_id"], pid)
        status, plans = http("GET", f"{self.base}/drills/{did}/plans")
        self.assertEqual(status, 200)
        self.assertEqual(len(plans), 1)

        # 3. 逐拍执行：每拍门态/移动/入所一起生效
        status, r0 = http("POST", f"{self.base}/drills/{did}/execute",
                          {"plan_id": pid, "beat": 0})
        self.assertEqual(status, 200, r0)
        self.assertEqual(r0["beat"], 0)
        self.assertEqual([e["team_id"] for e in r0["entries"]], ["T2"])
        self.assertEqual(r0["shelter"]["occupancy"], 8)
        self.assertEqual(r0["next_beat"], 1)

        status, r1 = http("POST", f"{self.base}/drills/{did}/execute",
                          {"plan_id": pid, "beat": 1})
        self.assertEqual(status, 200, r1)
        self.assertEqual(r1["gate"]["edge"], "0,1|1,1")
        self.assertEqual(r1["gate"]["after_closed"], True)
        self.assertEqual([e["team_id"] for e in r1["entries"]], ["T1"])
        self.assertEqual(r1["shelter"]["occupancy"], 20)
        self.assertTrue(r1["all_sheltered"])

        status, r2 = http("POST", f"{self.base}/drills/{did}/execute",
                          {"plan_id": pid, "beat": 2})
        self.assertEqual(status, 200, r2)
        self.assertEqual(r2["next_beat"], 3)

        # 4. 同一方案同一拍重送 -> 原结果（replayed 标记，内容不变）
        status, replay = http("POST", f"{self.base}/drills/{did}/execute",
                               {"plan_id": pid, "beat": 1})
        self.assertEqual(status, 200, replay)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["entries"], r1["entries"])
        self.assertEqual(replay["gate"], r1["gate"])

        # 5. 老师可查下一待执行拍（已全部完成）、队伍/门态、已执行记录
        status, view = http("GET", f"{self.base}/drills/{did}")
        self.assertEqual(status, 200)
        self.assertEqual(view["next_beat"], 3)
        self.assertEqual(view["status"], "completed")
        self.assertTrue(all(t["status"] == "sheltered" for t in view["teams"]))
        self.assertEqual(view["gates"][0]["closed"], True)
        status, records = http("GET", f"{self.base}/drills/{did}/executions")
        self.assertEqual(status, 200)
        self.assertEqual([r["beat"] for r in records], [0, 1, 2])

    def test_revise_replan_and_continue_over_http(self):
        status, drill = self._create_drill(beats=[
            {"water_level": 0, "maintenance": []} for _ in range(6)])
        self.assertEqual(status, 200, drill)
        did = drill["drill_id"]
        pid1 = http("POST", f"{self.base}/drills/{did}/plans", {})[1]["plan_id"]
        # 执行第 0 拍（T2 紧邻避难，当拍入所）
        status, r0 = http("POST", f"{self.base}/drills/{did}/execute",
                          {"plan_id": pid1, "beat": 0})
        self.assertEqual(status, 200, r0)

        # 修订第 1 拍涨水且检修门 -> 原方案立即停用；新条件无解时明确告知
        status, rev = http("POST", f"{self.base}/drills/{did}/revise", {"updates": [
            {"beat": 1, "water_level": 1, "maintenance": ["0,1|1,1"]},
        ]})
        self.assertEqual(status, 200, rev)
        self.assertIsNone(rev["active_plan_id"])
        status, old_exec = http("POST", f"{self.base}/drills/{did}/execute",
                                {"plan_id": pid1, "beat": 1})
        self.assertEqual(status, 409)
        self.assertEqual(old_exec["type"], "StateError")
        # 旧第 0 拍仍可幂等重放
        status, rep = http("POST", f"{self.base}/drills/{did}/execute",
                           {"plan_id": pid1, "beat": 0})
        self.assertEqual(status, 200)
        self.assertTrue(rep["replayed"])

        # 规划：当前条件无解 -> 200 且 feasible=false，原因明确
        status, pbad = http("POST", f"{self.base}/drills/{did}/plans", {})
        self.assertEqual(status, 200, pbad)
        self.assertFalse(pbad["feasible"])
        self.assertEqual(pbad["status"], "infeasible")
        self.assertTrue(pbad["reason"])
        # 无解方案也不能执行
        status, _ = http("POST", f"{self.base}/drills/{did}/execute",
                         {"plan_id": pbad["plan_id"], "beat": 1})
        self.assertEqual(status, 409)

        # 老师改回安全水位并重新规划 -> 可执行，从第 1 拍继续
        status, _ = http("POST", f"{self.base}/drills/{did}/revise", {"updates": [
            {"beat": 1, "water_level": 0, "maintenance": []},
            {"beat": 2, "water_level": 0, "maintenance": []},
            {"beat": 3, "water_level": 0, "maintenance": []},
            {"beat": 4, "water_level": 0, "maintenance": []},
            {"beat": 5, "water_level": 0, "maintenance": []},
        ]})
        self.assertEqual(status, 200)
        status, p2 = http("POST", f"{self.base}/drills/{did}/plans", {})
        self.assertEqual(status, 200, p2)
        self.assertTrue(p2["feasible"], p2.get("reason"))
        self.assertEqual(p2["start_beat"], 1)
        pid2 = p2["plan_id"]
        for b in range(1, 6):
            status, r = http("POST", f"{self.base}/drills/{did}/execute",
                             {"plan_id": pid2, "beat": b})
            self.assertEqual(status, 200, r)
        status, view = http("GET", f"{self.base}/drills/{did}")
        self.assertEqual(view["next_beat"], 6)
        self.assertEqual(view["shelter"]["occupancy"], 20)
        status, records = http("GET", f"{self.base}/drills/{did}/executions")
        self.assertEqual([r["beat"] for r in records], list(range(6)))

    def test_error_status_codes_and_validation(self):
        # 不存在的演练
        status, err = http("GET", f"{self.base}/drills/DRL-999")
        self.assertEqual(status, 404)
        self.assertEqual(err["type"], "NotFoundError")
        # 引用不存在的冻结版
        status, err = http("POST", f"{self.base}/drills", {
            "version": 99, "roads": [],
            "teams": [{"team_id": "T1", "start": [0, 0], "size": 1}],
            "shelter": {"cell": [1, 1], "capacity": 1}, "gates": [],
            "beats": [{"water_level": 0}]})
        self.assertEqual(status, 404)
        # 非法输入 -> 400 ValidationError
        status, err = self._create_drill(teams=[])
        self.assertEqual(status, 400)
        self.assertEqual(err["type"], "ValidationError")
        status, err = self._create_drill(
            beats=[{"water_level": "high"}])
        self.assertEqual(status, 400)
        # 缺字段 / 类型错误也是 400，而不是 500
        status, err = http("POST", f"{self.base}/drills", {"teams": []})
        self.assertEqual(status, 400)
        self.assertEqual(err["type"], "ValidationError")
        status, drill = self._create_drill()
        did = drill["drill_id"]
        status, err = http("POST", f"{self.base}/drills/{did}/execute", {"beat": 0})
        self.assertEqual(status, 400)
        self.assertEqual(err["type"], "ValidationError")
        status, err = http("POST", f"{self.base}/drills/{did}/execute",
                           {"plan_id": "PLN-1", "beat": "x"})
        self.assertEqual(status, 400)
        # 不存在的方案
        status, err = http("GET", f"{self.base}/plans/PLN-999")
        self.assertEqual(status, 404)

    def test_concurrent_replay_requests_all_succeed(self):
        status, drill = self._create_drill()
        did = drill["drill_id"]
        pid = http("POST", f"{self.base}/drills/{did}/plans", {})[1]["plan_id"]
        http("POST", f"{self.base}/drills/{did}/execute", {"plan_id": pid, "beat": 0})
        results = []
        errors = []

        def replay():
            try:
                s, r = http("POST", f"{self.base}/drills/{did}/execute",
                            {"plan_id": pid, "beat": 0})
                results.append((s, r.get("replayed")))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=replay) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertFalse(errors)
        self.assertTrue(all(s == 200 for s, _ in results))
        # 首次执行之外的并发重放全部返回 replayed=True
        self.assertTrue(all(flag is True for _, flag in results))
        status, records = http("GET", f"{self.base}/drills/{did}/executions")
        self.assertEqual(len(records), 1)


if __name__ == "__main__":
    unittest.main()
