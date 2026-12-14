from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
import time

class AppState(str, Enum):
    DISCONNECTED="未连接"; LINK_CONNECTED="底层已连接"; READY="协议已就绪"
    PREPARING="正在准备文件"; OFFERING="等待对方接受"; SENDING="正在发送"
    RECEIVING="正在接收"; VERIFYING="正在校验"; PAUSED_RECONNECT="等待重连"
    COMPLETED="已完成"; CANCELLED="已取消"; FAILED="失败"

@dataclass
class TransferProgress:
    transfer_id: int; name: str; size: int; direction: str
    state: AppState; transferred: int=0; retries: int=0; error: str=""
    started_at: float=field(default_factory=time.monotonic)
    samples: list=field(default_factory=list,repr=False)
    initial_bytes: int=field(init=False,repr=False)
    kind: str="file"
    def __post_init__(self):self.initial_bytes=self.transferred;self.samples.append((self.started_at,self.transferred))
    def record_transfer(self,value):
        self.transferred=value;now=time.monotonic();self.samples.append((now,value))
        cutoff=now-3
        while len(self.samples)>2 and self.samples[1][0]<cutoff:self.samples.pop(0)
    @property
    def percent(self): return (100.0 if self.state==AppState.COMPLETED else 0.0) if self.size == 0 else min(100.0,self.transferred*100/self.size)
    @property
    def speed(self): return max(0,self.transferred-self.initial_bytes)/max(time.monotonic()-self.started_at, .001)
    @property
    def instant_speed(self):
        if len(self.samples)<2 or time.monotonic()-self.samples[-1][0]>3:return 0.0
        first,last=self.samples[0],self.samples[-1]
        return max(0,last[1]-first[1])/max(last[0]-first[0],.001)
    @property
    def eta(self):
        if self.transferred>=self.size:return 0.0
        if self.state not in (AppState.SENDING,AppState.RECEIVING):return None
        rate=self.instant_speed or self.speed
        return (self.size-self.transferred)/rate if rate>0 else None

@dataclass(frozen=True)
class PreparedFile:
    path: Path; display_name: str; size: int; sha256: str; temporary: bool=False
