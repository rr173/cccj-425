"""把 examples/handoff_walkthrough.py 当作可复跑脚本做端到端冒烟：

以独立子进程运行演示脚本（它内部再拉起一个 ``python -m flood_sandbox.console``
控制台子进程，并在剧情中途杀掉、同 DB/端口重启），断言退出码为 0 且所有关键
语义节点都打印通过。这样 README 里给老师的命令本身也被测试覆盖。
"""

import os
import socket
import subprocess
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO_ROOT, "examples", "handoff_walkthrough.py")


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class HandoffWalkthroughScriptTest(unittest.TestCase):
    def test_walkthrough_script_runs_end_to_end(self):
        sandbox_port = free_port()
        console_port = free_port()
        proc = subprocess.run(
            [sys.executable, SCRIPT,
             "--sandbox-port", str(sandbox_port),
             "--console-port", str(console_port)],
            cwd=REPO_ROOT,
            env=dict(os.environ, PYTHONPATH=REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=240,
        )
        output = proc.stdout.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            self.fail(f"walkthrough 退出码 {proc.returncode}\n输出末尾:\n{output[-4000:]}")

        markers = [
            "=== 课堂堤门交接演示完成：全部断言通过 ===",
            "冻结版本 V1",
            "开立演示 HND-1",
            "第一组接管 W：confirmed（任次 1）",
            "CMD-2 延迟送达",
            "第二组接管 W 成功（任次 2）",
            "tenure_superseded",
            "CMD-E 已送达但延迟动作",
            "CMD-N 回执丢失",
            "HO-W1 同号变更内容 -> 409 拒绝",
            "控制台不可达：HO-S 由沙盘受理但停在待确认",
            "控制台以同一 DB/端口重启",
            "重启后对账续定待确认交接",
            "终态四门实际全开：水位 1 淹 9 格",
        ]
        missing = [m for m in markers if m not in output]
        self.assertEqual(missing, [], f"演示输出缺少关键节点: {missing}\n输出末尾:\n{output[-3000:]}")


if __name__ == "__main__":
    unittest.main()
