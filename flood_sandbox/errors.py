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
