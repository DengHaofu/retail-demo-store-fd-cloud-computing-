"""课程平台共享服务；不依赖命令流程，不在导入时执行 I/O。"""

OWNER = {"course.retail/managed-by": "environment"}


class ServiceError(RuntimeError):
    """平台配置或派生事实不符合契约。"""


def require(condition: object, message: str) -> None:
    if not condition:
        raise ServiceError(message)
