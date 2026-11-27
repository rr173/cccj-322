class ApiError(Exception):
    """业务拒绝：携带 HTTP 状态码与可读明细。

    在写事务中抛出 ApiError 时，事务会提交已写入的审计记录
    （失败原因、竞争事件等），再向调用方返回错误。
    """

    def __init__(self, status_code: int, detail):
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail
