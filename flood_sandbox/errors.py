"""领域错误类型。API 层据此映射 HTTP 状态码。"""


class FloodSandboxError(Exception):
    """所有业务错误的基类。"""

    http_status = 400


class ValidationError(FloodSandboxError):
    """输入不合法（越界、参数缺失、凭据与模型不符等）。"""

    http_status = 400


class NotFoundError(FloodSandboxError):
    """引用的版本、保单、理赔或操作不存在。"""

    http_status = 404


class StateError(FloodSandboxError):
    """对象当前状态不允许该操作（例如已实付的申请还想撤回）。"""

    http_status = 409


class PlatformError(FloodSandboxError):
    """出款台暂时不可用。申请本身已持久化，可稍后对账重试。"""

    http_status = 503


class ConsoleUnavailableError(FloodSandboxError):
    """模拟控制台暂时不可达（宕机/故障注入 down/网络失败）。

    沙盘侧的受理与持久化不受影响；交接停在待确认、指令停在待送达，
    等控制台恢复后由对账续推，绝不在此期间宣称成功。
    """

    http_status = 503


class ConsoleReceiptLost(ConsoleUnavailableError):
    """控制台很可能已经动作，但回执在回程丢失。

    调用方面对的是“结果未知”，必须凭请求编号查询/对账，不能重发一条新指令。
    """

    http_status = 503
