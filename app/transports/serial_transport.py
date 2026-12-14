import queue, threading, time
from .base import TransportBase
class SerialTransport(TransportBase):
    def __init__(self,port: str,baudrate=115200,write_chunk_size=20,write_interval_ms=5,write_batch_size=65536):
        super().__init__(); self.port=port; self.baudrate=baudrate; self._serial=None
        self.write_chunk_size=max(1,int(write_chunk_size)); self.write_interval=max(0,write_interval_ms)/1000
        self.write_batch_size=max(self.write_chunk_size,int(write_batch_size))
        self._stop=threading.Event(); self._writes=queue.Queue(); self._queue_lock=threading.Lock(); self._generation=0; self._fault_lock=threading.Lock(); self._write_lock=threading.Lock(); self._reader_thread=None; self._writer_thread=None
    @staticmethod
    def list_ports():
        from serial.tools import list_ports
        return [(p.device,p.description) for p in list_ports.comports()]
    def connect(self):
        if self.is_connected(): return
        if any(t and t.is_alive() for t in (self._reader_thread,self._writer_thread)): raise RuntimeError("旧串口线程尚未退出")
        self.discard_pending()
        try:
            import serial
            self._serial=serial.Serial(self.port,self.baudrate,timeout=.01,write_timeout=2,
                bytesize=8,parity="N",stopbits=1,rtscts=False,dsrdtr=False)
            buffer_status="驱动缓冲区 1 MB"
            try:self._serial.set_buffer_size(rx_size=1024*1024,tx_size=1024*1024)
            except Exception as exc:buffer_status=f"驱动不支持缓冲扩容（{type(exc).__name__}）"
            self._stop.clear()
            self._reader_thread=threading.Thread(target=self._read_loop,name="SerialReader",daemon=True)
            self._writer_thread=threading.Thread(target=self._write_loop,name="SerialWriter",daemon=True)
            self._reader_thread.start();self._writer_thread.start()
            self.on_status(f"串口已打开：{self.port}，驱动波特率 {self._serial.baudrate}，{buffer_status}")
            self.on_connected()
        except Exception as exc: self._fault(f"串口连接失败：{exc}")
    def _read_loop(self):
        try:
            while not self._stop.is_set():
                waiting=self._serial.in_waiting
                data=self._serial.read(waiting or 1)
                if data: self.on_received(data)
        except Exception as exc:
            if not self._stop.is_set(): self._fault(f"串口通信中断：{exc}")
    def _write_loop(self):
        carry=None
        try:
            while not self._stop.is_set():
                if carry is not None: item=carry;carry=None
                else:
                    try: item=self._writes.get(timeout=.05)
                    except queue.Empty: continue
                with self._queue_lock:
                    generation,data,on_sent=item
                    if generation!=self._generation: continue
                    batch=bytearray(data);callbacks=[on_sent] if on_sent else []
                    while len(batch)<self.write_batch_size:
                        try: next_item=self._writes.get_nowait()
                        except queue.Empty: break
                        next_gen,next_data,next_callback=next_item
                        if next_gen!=generation: continue
                        if len(batch)+len(next_data)>self.write_batch_size:
                            carry=next_item;break
                        batch.extend(next_data)
                        if next_callback:callbacks.append(next_callback)
                # 已开始的完整批次正常送完，不截断 COBS 帧；取消清除其余队列及 carry。
                self._write_paced(batch)
                if self._stop.is_set(): return
                with self._write_lock:self._serial.flush()
                if not self._stop.is_set():
                    for callback in callbacks:callback()
        except Exception as exc:
            if not self._stop.is_set(): self._fault(f"串口写入中断：{exc}")
    def _fault(self,text):
        with self._fault_lock:
            if self._stop.is_set(): return
            self._stop.set()
        self.discard_pending()
        self.on_error(text)
        self.on_disconnected()
    def _write_paced(self,data):
        """分片参数可兼容旧 HC-08；纯串口直连使用大分片和零间隔。"""
        for pos in range(0,len(data),self.write_chunk_size):
            if self._stop.is_set():return
            with self._write_lock:
                part=data[pos:pos+self.write_chunk_size]
                if self._serial.write(part)!=len(part): raise OSError("串口短写")
            if self.write_interval:time.sleep(self.write_interval)
    def send(self,data,on_sent=None):
        with self._queue_lock:
            if not self.is_connected(): raise ConnectionError("串口未连接")
            self._writes.put((self._generation,bytes(data),on_sent))
    def discard_pending(self):
        with self._queue_lock:
            self._generation+=1
            try:
                while True:self._writes.get_nowait()
            except queue.Empty:pass
    def disconnect(self):
        self._stop.set(); self.discard_pending()
        if self._serial:
            try:
                for method in ("cancel_read","cancel_write"):
                    fn=getattr(self._serial,method,None)
                    if fn:
                        try:fn()
                        except OSError:pass
                self._serial.close()
            except Exception as exc: self.on_error(f"关闭串口失败：{exc}")
        for thread in (self._reader_thread,self._writer_thread):
            if thread and thread is not threading.current_thread():thread.join(1)
        self._serial=None; self.on_disconnected()
    def is_connected(self): return bool(not self._stop.is_set() and self._serial and self._serial.is_open)
