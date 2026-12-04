"""HTTP 端到端测试：真实起一个线程服务器，用 urllib 打 JSON 请求。"""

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
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.httpd, self.service, self.platform = build_server(
            f"{self.tmp.name}/service.db",
            f"{self.tmp.name}/platform.db",
            host="127.0.0.1", port=0,
            manual_platform=True,
        )
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.service.close()
        self.platform.close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def test_full_scenario_over_http(self):
        # 1. 建图（HTTP 下高程映射的键用 "x,y" 字符串）+ 冻结
        status, map_view = http("POST", f"{self.base}/admin/map/init", {
            "width": 3, "height": 1,
            "elevations": {"0,0": 0, "1,0": 0, "2,0": 0},
        })
        self.assertEqual(status, 200)
        self.assertEqual(map_view["width"], 3)

        # 非法高程映射结构被明确 400。
        status, err = http("POST", f"{self.base}/admin/map/init", {
            "width": 3, "height": 1, "elevations": [[0, 0, 0]],
        })
        self.assertEqual(status, 400)
        self.assertEqual(err["type"], "ValidationError")

        status, version = http("POST", f"{self.base}/admin/versions", {"note": "http版"})
        self.assertEqual(status, 200)
        self.assertEqual(version["version"], 1)

        # 2. 工作图淹水模拟
        status, flood = http("POST", f"{self.base}/map/flood", {"water_level": 1})
        self.assertEqual(status, 200)
        self.assertEqual(flood["count"], 3)

        # 3. 保单
        status, policy = http("POST", f"{self.base}/policies", {
            "cells": [[0, 0], [1, 0], [2, 0]],
            "version": 1, "water_level": 2,
            "amounts": {"0,0": 100, "1,0": 101, "2,0": 102},
        })
        self.assertEqual(status, 200)
        pid = policy["policy_id"]

        # 4. 旧申请 A、B（在途）与新申请 B、C：C 先付，B 等待
        status, old = http("POST", f"{self.base}/claims", {
            "policy_id": pid, "claimed_flooded": [[0, 0], [1, 0]],
        })
        self.assertEqual(status, 200)
        status, new = http("POST", f"{self.base}/claims", {
            "policy_id": pid, "claimed_flooded": [[1, 0], [2, 0]],
        })
        self.assertEqual(status, 200)
        states = {tuple(c["cell"]): c["state"] for c in new["cells"]}
        self.assertEqual(states[(2, 0)], "inflight")
        self.assertEqual(states[(1, 0)], "waiting")

        # 5. 台端手动裁决旧申请成功 -> 新申请的 B 转为 paid_elsewhere
        for cell in old["cells"]:
            status, _ = http("POST", f"{self.base}/admin/platform/settle", {
                "op_id": cell["op_id"], "status": "success",
            })
            self.assertEqual(status, 200)
        status, new = http("GET", f"{self.base}/claims/{new['claim_id']}")
        states = {tuple(c["cell"]): c["state"] for c in new["cells"]}
        self.assertEqual(states[(1, 0)], "paid_elsewhere")

        # 6. 台账金额与分片操作号查询
        status, ledger = http("GET", f"{self.base}/policies/{pid}/ledger")
        self.assertEqual(status, 200)
        self.assertEqual(ledger["paid_total"], 201)  # A100 + B101
        status, ops = http("GET", f"{self.base}/operations?claim_id={old['claim_id']}")
        self.assertEqual(status, 200)
        self.assertEqual(len(ops), 2)
        self.assertTrue(all(o["status"] == "success" for o in ops))

        # 7. 错误路径：不存在的资源返回 404 且带错误类型；
        #    申报保单关注集合之外的格属于凭据错误，明确 400。
        status, err = http("GET", f"{self.base}/claims/CLM-999")
        self.assertEqual(status, 404)
        self.assertEqual(err["type"], "NotFoundError")
        status, err = http("POST", f"{self.base}/claims", {
            "policy_id": pid, "claimed_flooded": [[0, 0], [2, 2]],  # (2,2) 越界且不在保单
        })
        self.assertEqual(status, 400)
        self.assertEqual(err["type"], "ValidationError")
        # 合法的分片子集申报应当被受理（只报一个确实被淹的关注格）。
        # 该格已在前面的旧申请中实付，因此这里直接得到 paid_elsewhere，绝不重复计费。
        status, partial = http("POST", f"{self.base}/claims", {
            "policy_id": pid, "claimed_flooded": [[0, 0]],
        })
        self.assertEqual(status, 200)
        self.assertEqual(partial["cells"][0]["state"], "paid_elsewhere")
        self.assertIsNotNone(partial["cells"][0]["op_id"])

        # 8. 故障注入 + 对账：台端宕机时 reconcile 明确报告 platform_down。
        status, _ = http("POST", f"{self.base}/admin/platform/fault", {"kind": "down"})
        self.assertEqual(status, 200)
        status, report = http("POST", f"{self.base}/admin/reconcile", {})
        self.assertEqual(status, 200)
        self.assertIsNotNone(report["platform_down"])
        status, _ = http("POST", f"{self.base}/admin/platform/fault", {"kind": None})
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
