"""蓄排实验 HTTP 端到端测试：真实起线程服务器，走老师完整操作流程。"""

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
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


MAP = {
    "width": 4, "height": 3,
    "elevations": {
        "0,0": 9, "1,0": 9, "2,0": 9, "3,0": 9,
        "0,1": 0, "1,1": 0, "2,1": 1, "3,1": 9,
        "0,2": 9, "1,2": 9, "2,2": 9, "3,2": 9,
    },
}


class StorageApiTest(unittest.TestCase):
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
        status, m = http("POST", f"{self.base}/admin/map/init", MAP)
        self.assertEqual(status, 200, m)
        # 登记一道冻结时关闭的阀
        status, _ = http("POST", f"{self.base}/admin/gates", {"edge": [[1, 1], [2, 1]]})
        self.assertEqual(status, 200)
        status, v = http("POST", f"{self.base}/admin/versions", {"note": "蓄排图"})
        self.assertEqual(status, 200, v)
        self.version = v["version"]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.service.close()
        self.platform.close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def _open(self, **over):
        body = {
            "version": self.version,
            "name": "三(1)班蓄排",
            "cells": [[0, 1], [1, 1], [2, 1]],
            "valves": ["0,1|1,1", "1,1|2,1"],
            "max_surface": 5,
            "cups": [{"cup": "C1", "capacity": 20}, {"cup": "C2", "capacity": 20}],
            "initial_sources": {
                "cells": {"0,1": {"red": 2}, "2,1": {"blue": 1}},
                "cups": {"C1": {"green": 3}},
            },
        }
        body.update(over)
        return http("POST", f"{self.base}/storage-experiments", body)

    def test_full_teacher_workflow_over_http(self):
        status, exp = self._open()
        self.assertEqual(status, 200, exp)
        sid = exp["experiment_id"]
        self.assertEqual(sid, "STR-1")
        # 阀初始态：0,1|1,1 开（未登记），1,1|2,1 关（冻结图关闭）
        self.assertEqual(exp["valves"], {"0,1|1,1": False, "1,1|2,1": True})
        # 左体有红 2 -> 水面 2/2=1；右体(2,1) 有蓝 1 -> 水面 1-1=0 但底高1... 见下
        # (2,1) 底高 1，1 单位水 -> 水面 2

        # 列表与详情
        status, listing = http("GET", f"{self.base}/storage-experiments")
        self.assertEqual(status, 200)
        self.assertTrue(any(e["experiment_id"] == sid for e in listing))
        status, got = http("GET", f"{self.base}/storage-experiments/{sid}")
        self.assertEqual(status, 200, got)
        self.assertEqual(got["current_step"], 0)

        # 第1步：打开关着的阀 1,1|2,1，把三格并成一个水体；同时从 (0,1) 抽 1 到 C2。
        status, r1 = http("POST", f"{self.base}/storage-experiments/{sid}/steps", {
            "step": 1,
            "valve_changes": [{"edge": "1,1|2,1", "closed": False}],
            "pumps": [{"from": {"cell": "0,1"}, "to": {"cup": "C2"}, "amount": 1}],
        })
        self.assertEqual(status, 200, r1)
        self.assertEqual(r1["step"], 1)
        self.assertEqual(r1["valves"]["1,1|2,1"], False)
        # 涌出的 1 是合并后混合比例的份额（红 2、蓝 1 均分）
        self.assertEqual(r1["pumps"][0]["sources"], {"blue": "1/3", "red": "2/3"})
        self.assertEqual(r1["cups"]["C2"]["volume"], "1")
        self.assertIn("components", r1)
        self.assertEqual(len(r1["components"]), 1)

        # 幂等重放同一步同内容
        status, replay = http("POST", f"{self.base}/storage-experiments/{sid}/steps", {
            "step": 1,
            "valve_changes": [{"edge": "1,1|2,1", "closed": False}],
            "pumps": [{"from": {"cell": "0,1"}, "to": {"cup": "C2"}, "amount": 1}],
        })
        self.assertEqual(status, 200, replay)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["cups"], r1["cups"])

        # 同号不同内容 -> 409
        status, err = http("POST", f"{self.base}/storage-experiments/{sid}/steps", {
            "step": 1, "valve_changes": [], "pumps": []})
        self.assertEqual(status, 409, err)
        # 跳步 -> 409
        status, err = http("POST", f"{self.base}/storage-experiments/{sid}/steps",
                           {"step": 3, "pumps": []})
        self.assertEqual(status, 409, err)

        # 第2步：关阀 0,1|1,1 切出 (0,1)
        status, r2 = http("POST", f"{self.base}/storage-experiments/{sid}/steps", {
            "step": 2, "valve_changes": [{"edge": "0,1|1,1", "closed": True}], "pumps": [],
        })
        self.assertEqual(status, 200, r2)
        self.assertEqual(r2["valves"]["0,1|1,1"], True)

        # 查历史各步
        status, s0 = http("GET", f"{self.base}/storage-experiments/{sid}/steps/0")
        self.assertEqual(status, 200, s0)
        self.assertEqual(s0["valves"]["0,1|1,1"], False)
        status, s1 = http("GET", f"{self.base}/storage-experiments/{sid}/steps/1")
        self.assertEqual(status, 200, s1)
        self.assertEqual(s1["valve_changes"], [{"edge": "1,1|2,1", "closed": False}])
        status, steps = http("GET", f"{self.base}/storage-experiments/{sid}/steps")
        self.assertEqual(status, 200)
        self.assertEqual([s["step"] for s in steps], [0, 1, 2])

        # 从第 1 步开两条分支，试两种抽法
        status, a = http("POST", f"{self.base}/storage-experiments/{sid}/branch",
                         {"from_step": 1, "name": "抽法A"})
        self.assertEqual(status, 200, a)
        status, b = http("POST", f"{self.base}/storage-experiments/{sid}/branch",
                         {"from_step": 1, "name": "抽法B"})
        self.assertEqual(status, 200, b)
        sa, sb = a["experiment_id"], b["experiment_id"]
        # A：从格体抽 1 到 C1；B：从格体抽 2 到 C1
        status, ra = http("POST", f"{self.base}/storage-experiments/{sa}/steps", {
            "step": 2, "pumps": [{"from": {"cell": "1,1"}, "to": {"cup": "C1"},
                                 "amount": 1}]})
        self.assertEqual(status, 200, ra)
        status, rb = http("POST", f"{self.base}/storage-experiments/{sb}/steps", {
            "step": 2, "pumps": [{"from": {"cell": "1,1"}, "to": {"cup": "C1"},
                                 "amount": 2}]})
        self.assertEqual(status, 200, rb)
        self.assertEqual(ra["cups"]["C1"]["volume"], "4")
        self.assertEqual(rb["cups"]["C1"]["volume"], "5")
        # 原实验仍停在下一步 3
        status, orig = http("GET", f"{self.base}/storage-experiments/{sid}")
        self.assertEqual(orig["next_step"], 3)

    def test_error_status_codes(self):
        status, err = http("GET", f"{self.base}/storage-experiments/STR-999")
        self.assertEqual(status, 404)
        self.assertEqual(err["type"], "NotFoundError")
        status, err = self._open(version=99)
        self.assertEqual(status, 404)
        status, err = self._open(max_surface=1)  # 底高 1 的格 -> 严格不等
        self.assertEqual(status, 400)
        self.assertEqual(err["type"], "ValidationError")
        status, err = self._open(initial_sources={"cells": {"0,1": {"red": 100}}})
        self.assertEqual(status, 400)   # 水面超上限拒绝开立
        status, exp = self._open()
        sid = exp["experiment_id"]
        # 同一连通体内互泵 -> 409
        status, err = http("POST", f"{self.base}/storage-experiments/{sid}/steps", {
            "step": 1, "pumps": [{"from": {"cell": "0,1"}, "to": {"cell": "1,1"},
                                 "amount": 1}]})
        self.assertEqual(status, 409)
        self.assertEqual(err["type"], "StateError")
        # 量杯自泵 -> 409
        status, err = http("POST", f"{self.base}/storage-experiments/{sid}/steps", {
            "step": 1, "pumps": [{"from": {"cup": "C1"}, "to": {"cup": "C1"},
                                 "amount": 1}]})
        self.assertEqual(status, 409)
        # 未知阀 -> 400
        status, err = http("POST", f"{self.base}/storage-experiments/{sid}/steps", {
            "step": 1, "valve_changes": [{"edge": "0,1|0,2", "closed": True}], "pumps": []})
        self.assertEqual(status, 400)
        # 步号类型错误 -> 400
        status, err = http("POST", f"{self.base}/storage-experiments/{sid}/steps",
                           {"step": "x", "pumps": []})
        self.assertEqual(status, 400)
        # 查询不存在的步 -> 404
        status, err = http("GET", f"{self.base}/storage-experiments/{sid}/steps/9")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
