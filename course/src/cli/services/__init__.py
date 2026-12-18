"""定义平台服务共用的异常、资源归属标签和校验函数。"""

OWNER = {"course.retail/managed-by": "environment"}


class ServiceError(RuntimeError):
    """平台服务在校验或执行操作时发现的错误。"""


class ControllerUnavailable(ServiceError):
    """切换到 B2 所需的控制器配置缺失。"""


class ScaleRejected(ServiceError):
    """当前副本控制方或操作阶段不允许手动伸缩。"""


def require(condition: object, message: str) -> None:
    if not condition:
        raise ServiceError(message)
