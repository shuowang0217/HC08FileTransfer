from abc import ABC, abstractmethod
from typing import Callable
class TransportBase(ABC):
    def __init__(self):
        self.on_received: Callable[[bytes],None]=lambda data: None
        self.on_connected: Callable[[],None]=lambda: None
        self.on_disconnected: Callable[[],None]=lambda: None
        self.on_error: Callable[[str],None]=lambda text: None
        self.on_status: Callable[[str],None]=lambda text: None
    @abstractmethod
    def connect(self): ...
    @abstractmethod
    def disconnect(self): ...
    @abstractmethod
    def send(self,data: bytes,on_sent=None): ...
    @abstractmethod
    def is_connected(self)->bool: ...
    def discard_pending(self):
        """丢弃尚未交给底层的待发送数据；传输取消时由协议层调用。"""
        return None
