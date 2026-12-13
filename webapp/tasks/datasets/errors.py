"""数据集执行器与来源、保存方式之间的失败约定。"""

class TransferError(Exception):
    def __init__(self, message, *, retry=True):
        super().__init__(message)
        self.retry = retry
