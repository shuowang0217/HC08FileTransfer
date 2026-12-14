import asyncio, logging, queue, threading
from .base import TransportBase
class BleTransport(TransportBase):
    def __init__(self,address,characteristic_uuid,write_size=0,interval_ms=5):
        super().__init__(); self.address=address; self.uuid=characteristic_uuid
        self.write_size=write_size; self.interval=interval_ms/1000; self._client=None
        self._loop=None; self._thread=None; self._writes=queue.Queue(); self._stop=threading.Event(); self._queue_lock=threading.Lock(); self._generation=0; self._notifying=False
    @staticmethod
    def scan(timeout=5):
        async def work():
            from bleak import BleakScanner
            devices=await BleakScanner.discover(timeout=timeout,return_adv=True)
            return [(d.name or "未知设备",d.address,a.rssi) for d,a in devices.values()]
        return asyncio.run(work())
    def connect(self):
        if self._thread and self._thread.is_alive(): return
        self.discard_pending(); self._stop.clear(); self._thread=threading.Thread(target=self._thread_main,daemon=True); self._thread.start()
    def _thread_main(self):
        self._loop=asyncio.new_event_loop(); asyncio.set_event_loop(self._loop)
        try: self._loop.run_until_complete(self._main())
        except Exception as exc:
            logging.exception("BLE 工作线程失败")
            detail=str(exc).strip() or repr(exc)
            self.on_error(f"BLE 通信失败：{type(exc).__name__}: {detail}")
        finally:
            self._stop.set(); self._notifying=False; self._client=None; self.discard_pending()
            self._loop.close(); self._loop=None; self.on_disconnected()
    async def _main(self):
        from bleak import BleakClient
        self.on_status(f"正在连接 BLE 设备 {self.address}…")
        async with BleakClient(self.address,disconnected_callback=lambda _: self._stop.set()) as client:
            self._client=client
            self.on_status("BLE 已连接，正在读取 GATT 特征…")
            characteristic=client.services.get_characteristic(self.uuid)
            if characteristic is None or "notify" not in characteristic.properties or not ({"write","write-without-response"}&set(characteristic.properties)):
                compatible=[]
                for service in client.services:
                    for item in service.characteristics:
                        props=set(item.properties)
                        if "notify" in props and ({"write","write-without-response"}&props): compatible.append(item)
                if not compatible:
                    available=", ".join(f"{c.uuid}({','.join(c.properties)})" for s in client.services for c in s.characteristics)
                    raise RuntimeError(f"没有同时支持 Notify 和 Write 的特征。实际特征：{available}")
                characteristic=compatible[0]
                self.on_status(f"输入 UUID 不可用，已自动选择特征 {characteristic.uuid}")
            else:
                self.on_status(f"使用 GATT 特征 {characteristic.uuid}")
            await client.start_notify(characteristic,lambda _,data:self.on_received(bytes(data)))
            if self._stop.is_set(): return
            self.on_status("Notify 已开启，开始协议握手")
            self._notifying=True
            self.on_connected()
            reported=getattr(characteristic,"max_write_without_response_size",20)
            chunk=self.write_size or (reported if isinstance(reported,int) and reported>0 else 20)
            while not self._stop.is_set():
                try: generation,data,on_sent=self._writes.get_nowait()
                except queue.Empty: await asyncio.sleep(.01); continue
                if generation!=self._generation: continue
                for pos in range(0,len(data),chunk):
                    if self._stop.is_set(): return
                    await client.write_gatt_char(characteristic,data[pos:pos+chunk],response="write-without-response" not in characteristic.properties)
                    if self.interval: await asyncio.sleep(self.interval)
                if on_sent:on_sent()
            await client.stop_notify(characteristic); self._client=None
    def send(self,data,on_sent=None):
        with self._queue_lock:
            if not self.is_connected(): raise ConnectionError("BLE 未连接")
            self._writes.put((self._generation,bytes(data),on_sent))
    def discard_pending(self):
        with self._queue_lock:
            self._generation+=1
            try:
                while True:self._writes.get_nowait()
            except queue.Empty:pass
    def disconnect(self):
        self._stop.set(); self.discard_pending()
        if self._thread and self._thread is not threading.current_thread(): self._thread.join(2)
    def is_connected(self): return bool(not self._stop.is_set() and self._notifying and self._client and self._client.is_connected)
