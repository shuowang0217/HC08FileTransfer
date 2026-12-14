import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from collections import OrderedDict
from app import __version__
from app.constants import MessageType, FrameFlags, MAX_FRAME_SIZE, TEXT_CAPABILITY
from .frame import Frame
from .parser import FrameParser
from .messages import json_payload, parse_json

@dataclass
class Pending:
    frame: Frame
    sent_at: float | None = None
    retries: int = 0
    queued_at: float = field(default_factory=time.monotonic)

class ProtocolEngine:
    """协议接收线程 + 受锁保护的发送窗口。回调在锁外执行。"""
    def __init__(self, transport, chunk_size=256, window_size=2, timeout=1.5, max_retries=10):
        self.transport = transport
        self.chunk_size = min(MAX_FRAME_SIZE-24, max(1, chunk_size))
        self.window_size = min(32, max(1, window_size))
        self.timeout, self.max_retries = timeout, max_retries
        self.parser = FrameParser()
        self.inbox = queue.Queue()
        self.handlers = []
        self.pending = {}
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._cancelled = OrderedDict()
        self._highest = {}
        self.running = self.ready = False
        self.peer_capabilities = frozenset()
        self.capabilities = ["resume", "sha256", "folder_zip", TEXT_CAPABILITY]
        self.last_rx = time.monotonic()
        self._thread = None
        self._hello_sent_at = 0.0
        self._hello_retries = 0
        self.on_ready = lambda: None
        self.on_retransmit = lambda tid, total: None
        self.on_protocol_error = lambda tid, reason: None
        self.on_link_error = lambda reason: None
        self.on_tick = lambda now: None
        self._retransmit_totals = {}
        transport.on_received = self.inbox.put

    def add_handler(self, handler): self.handlers.append(handler)

    def start(self):
        with self._lock:
            if self.running: return
            self.running = True
            self._thread = threading.Thread(target=self._run, name='ProtocolEngine', daemon=True)
            self._thread.start()

    def stop(self):
        with self._changed:
            self.running = self.ready = False
            self.pending.clear()
            self._highest.clear()
            self._retransmit_totals.clear()
            self._changed.notify_all()
        self.inbox.put(None)
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(1)

    def send(self, frame, track=False, on_sent=None):
        with self._changed:
            if not self.running: raise ConnectionError('协议已停止')
            if frame.transfer_id in self._cancelled and frame.type not in (MessageType.CANCEL, MessageType.ERROR):
                return False
            key = (frame.transfer_id, frame.seq)
            item = Pending(frame) if track else None
            if track:
                self.pending[key] = item
                self._highest[frame.transfer_id] = max(frame.seq, self._highest.get(frame.transfer_id, -1))
            try:
                self.transport.send(frame.encode(), (lambda: self._mark_sent(key, item)) if track else on_sent)
            except Exception:
                if track: self.pending.pop(key, None)
                self._changed.notify_all()
                raise
            return True

    def _mark_sent(self, key, item):
        with self._changed:
            if self.pending.get(key) is item: item.sent_at = time.monotonic()
            self._changed.notify_all()

    def send_control(self, typ, value, transfer_id=0, seq=0, ack=0, on_sent=None):
        return self.send(Frame(typ, transfer_id, seq, ack, json_payload(value)), on_sent=on_sent)

    def wait_window(self, tid, limit, cancel):
        with self._changed:
            while self.running and not cancel.is_set() and tid not in self._cancelled:
                if sum(k[0] == tid for k in self.pending) < limit: return True
                self._changed.wait(.1)
            return False

    def wait_drained(self, tid, cancel):
        return self.wait_window(tid, 1, cancel)

    def retire_transfer(self, tid):
        with self._changed:
            for key in list(self.pending):
                if key[0] == tid: self.pending.pop(key, None)
            self._highest.pop(tid, None)
            self._retransmit_totals.pop(tid, None)
            self._changed.notify_all()

    def cancel_transfer(self, tid):
        with self._changed:
            if tid in self._cancelled: return
            self._cancelled[tid] = None
            while len(self._cancelled) > 256: self._cancelled.popitem(last=False)
            self.retire_transfer(tid)
            self.transport.discard_pending()

    def send_hello(self):
        with self._lock:
            if not self.running or self.ready or not self.transport.is_connected(): return
            if self._hello_sent_at and time.monotonic()-self._hello_sent_at < 2.9: return
            self.send_control(MessageType.HELLO, {'protocol':1, 'app_version':__version__, 'max_payload':self.chunk_size, 'max_window':self.window_size, 'capabilities':self.capabilities})
            self._hello_sent_at = time.monotonic()
            self._hello_retries += 1

    def _run(self):
        while self.running:
            try:
                try: data = self.inbox.get(timeout=.05)
                except queue.Empty: data = None
                if not self.running: break
                if data:
                    for frame in self.parser.feed(data):
                        if not self.running: break
                        try: self._handle(frame)
                        except (ValueError, KeyError, TypeError, OverflowError): logging.warning('忽略无效协议消息', exc_info=True)
                now = time.monotonic()
                if not self.ready and self.transport.is_connected() and now-self._hello_sent_at >= (3 if self._hello_retries < 3 else 10):
                    self.send_hello()
                self._check_retries(now)
                self.on_tick(now)
            except Exception as exc:
                logging.exception('协议工作线程失败')
                self.stop()
                self.on_link_error(str(exc))
                break

    def _check_retries(self, now):
        errors, updates = [], []
        with self._changed:
            oldest = {}
            for key, item in self.pending.items():
                if key[0] not in oldest or key[1] < oldest[key[0]][0][1]: oldest[key[0]] = (key,item)
            for key,item in oldest.values():
                # 正常计时仍从写入完成开始；驱动永久阻塞也不能无限等待。
                if item.sent_at is None:
                    baud=getattr(self.transport,"baudrate",None)
                    queue_timeout=max(180,2*self.window_size*(self.chunk_size+64)*10/baud) if baud else 180
                    if now-item.queued_at > queue_timeout:
                        self.cancel_transfer(key[0]); errors.append((key[0], '底层发送超时'))
                    continue
                if now-item.sent_at < self.timeout: continue
                if item.retries >= self.max_retries:
                    self.cancel_transfer(key[0]); errors.append((key[0], '重传次数已达上限')); continue
                f = item.frame
                retrans = Frame(f.type, f.transfer_id, f.seq, f.ack, f.payload, f.flags|FrameFlags.RETRANSMIT)
                item.sent_at = None
                item.queued_at = now
                item.retries += 1
                self.transport.send(retrans.encode(), lambda key=key,item=item:self._mark_sent(key,item))
                total = self._retransmit_totals.get(key[0],0)+1
                self._retransmit_totals[key[0]] = total
                updates.append((key[0],total))
        for tid,total in updates: self.on_retransmit(tid,total)
        for tid,reason in errors: self.on_protocol_error(tid,reason)

    @staticmethod
    def _positive(value, maximum):
        if type(value) is not int or not 1 <= value <= maximum: raise ValueError('协商参数无效')
        return value

    def _handle(self, frame):
        self.last_rx = time.monotonic()
        if frame.type in (MessageType.HELLO, MessageType.HELLO_ACK):
            peer = parse_json(frame.payload)
            hello = frame.type == MessageType.HELLO
            if hello and peer.get('protocol',1)!=1: raise ValueError('协议版本不兼容')
            chunk = self._positive(peer.get('max_payload',512) if hello else peer['chunk_size'], MAX_FRAME_SIZE-24)
            window = self._positive(peer.get('max_window',8) if hello else peer['window_size'], 32)
            with self._lock:
                caps = peer.get('capabilities')
                if isinstance(caps,list):
                    self.peer_capabilities = frozenset(c for c in caps if isinstance(c,str))
                if not self.ready:
                    self.chunk_size = min(self.chunk_size,chunk)
                    self.window_size = min(self.window_size,window)
                if hello: self.send_control(MessageType.HELLO_ACK, {'chunk_size':self.chunk_size,'window_size':self.window_size,'capabilities':self.capabilities})
                first = not self.ready
                self.ready = True
            if first: self.on_ready()
            return
        if not self.ready: return
        if frame.type == MessageType.ACK:
            with self._changed:
                if frame.ack > self._highest.get(frame.transfer_id,-1): return
                for key in list(self.pending):
                    if key[0]==frame.transfer_id and key[1]<=frame.ack: self.pending.pop(key,None)
                self._changed.notify_all()
        for handler in list(self.handlers):
            try: handler(frame)
            except Exception: logging.exception('协议消息处理失败')
