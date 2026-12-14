from pathlib import Path
from PySide6.QtCore import QObject,Signal,Slot,Qt,QUrl
from PySide6.QtGui import QDesktopServices,QShortcut,QKeySequence
from PySide6.QtWidgets import (QMainWindow,QWidget,QVBoxLayout,QHBoxLayout,QFormLayout,QGroupBox,QComboBox,QPushButton,QLabel,QLineEdit,QFileDialog,QProgressBar,QPlainTextEdit,QStackedWidget,QMessageBox,QTabWidget,QCheckBox,QApplication)
from app.constants import DEFAULT_CHARACTERISTIC_UUID, TEXT_CAPABILITY, MAX_TEXT_BYTES
from app import __version__
from app.settings import SettingsStore
from app.transports.serial_transport import SerialTransport
from app.transports.ble_transport import BleTransport
from app.protocol.engine import ProtocolEngine
from app.transfer.manager import TransferManager
from app.models import AppState

class Bridge(QObject):
    status=Signal(str); progress=Signal(object); error=Signal(str); devices=Signal(list); session_status=Signal(int,str); session_progress=Signal(int,object); session_error=Signal(int,str); disconnected=Signal(int,str); cleanup_done=Signal(int); session_text=Signal(int,str)

class PasteTextEdit(QPlainTextEdit):
    pasted=Signal()
    def insertFromMimeData(self,source):
        if source.hasText():
            self.insertPlainText(source.text())
            self.pasted.emit()

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__(); self.setWindowTitle(f"HC-08 双电脑文件与文字传输工具 {__version__}"); self.resize(820,700); self.setAcceptDrops(True)
        self.settings=SettingsStore(); self.transport=self.engine=self.manager=None; self.selected=None; self.bridge=Bridge(); self._completion_seen=set(); self._session=0; self._disconnecting=False; self._received_text=""; self._received_count=0
        self.bridge.status.connect(self._status); self.bridge.progress.connect(self._progress); self.bridge.error.connect(self._error); self.bridge.devices.connect(self._show_devices)
        self.bridge.session_status.connect(self._session_status,Qt.ConnectionType.QueuedConnection)
        self.bridge.session_progress.connect(self._session_progress,Qt.ConnectionType.QueuedConnection)
        self.bridge.session_error.connect(self._session_error,Qt.ConnectionType.QueuedConnection)
        self.bridge.disconnected.connect(self._link_lost,Qt.ConnectionType.QueuedConnection); self.bridge.cleanup_done.connect(self._cleanup_done,Qt.ConnectionType.QueuedConnection)
        self.bridge.session_text.connect(self._session_text,Qt.ConnectionType.QueuedConnection)
        self._build(); self._refresh_ports(); self.send.setEnabled(False); self.cancel.setEnabled(False); self._update_text_controls()
    @Slot(int,str)
    def _session_status(self,token,text):
        if token==self._session and not self._disconnecting:self._status(text)
    @Slot(int,object)
    def _session_progress(self,token,p):
        if token==self._session and not self._disconnecting:self._progress(p)
    @Slot(int,str)
    def _session_error(self,token,text):
        if token==self._session and not self._disconnecting:self._error(text)
    def _build(self):
        root=QWidget(); layout=QVBoxLayout(root); self.setCentralWidget(root)
        head=QHBoxLayout(); head.addWidget(QLabel("<h2>HC-08 文件 / 文字传输</h2>")); self.status=QLabel("未连接"); head.addStretch(); head.addWidget(self.status); layout.addLayout(head)
        box=QGroupBox("连接"); form=QFormLayout(box); self.mode=QComboBox(); self.mode.addItems(["串口模式","BLE 模式"]); self.mode.currentIndexChanged.connect(lambda i:self.stack.setCurrentIndex(i)); form.addRow("工作模式",self.mode)
        self.stack=QStackedWidget(); serial=QWidget(); row=QHBoxLayout(serial); self.port=QComboBox(); self.baud=QComboBox(); self.baud.setEditable(True); self.baud.addItems(["9600","19200","38400","57600","115200","230400","460800","921600","1000000","1500000","2000000"]); self.baud.setCurrentText(str(self.settings.data.get("baudrate",115200))); refresh=QPushButton("刷新"); refresh.clicked.connect(self._refresh_ports); row.addWidget(self.port); row.addWidget(self.baud); row.addWidget(refresh); self.stack.addWidget(serial)
        ble=QWidget(); row=QHBoxLayout(ble); self.scan=QPushButton("扫描"); self.scan.clicked.connect(self._scan); self.devices=QComboBox(); self.uuid=QLineEdit(DEFAULT_CHARACTERISTIC_UUID); row.addWidget(self.scan); row.addWidget(self.devices,1); row.addWidget(self.uuid,1); self.stack.addWidget(ble); form.addRow(self.stack)
        self.performance=QComboBox(); self.performance.addItem("均衡（推荐）",("balanced",256,2,5)); self.performance.addItem("可靠（弱信号）",("reliable",128,1,8)); self.performance.addItem("高速（链路稳定）",("fast",512,2,4)); form.addRow("传输性能",self.performance)
        saved=self.settings.data.get("performance","balanced")
        for i in range(self.performance.count()):
            if self.performance.itemData(i)[0]==saved:self.performance.setCurrentIndex(i);break
        self.connect_btn=QPushButton("连接"); self.connect_btn.clicked.connect(self._toggle_connection); form.addRow(self.connect_btn); layout.addWidget(box)
        self.tabs=QTabWidget(); file_page=QWidget(); file_layout=QVBoxLayout(file_page); self.tabs.addTab(file_page,"文件传输"); layout.addWidget(self.tabs,3)
        transfer=QGroupBox("发送文件或文件夹（也可拖入窗口）"); v=QVBoxLayout(transfer); choose=QHBoxLayout(); f=QPushButton("选择文件"); d=QPushButton("选择文件夹"); f.clicked.connect(self._choose_file); d.clicked.connect(self._choose_dir); choose.addWidget(f);choose.addWidget(d);choose.addStretch();v.addLayout(choose)
        self.file_label=QLabel("尚未选择"); self.bar=QProgressBar(); self.detail=QLabel("0 B / 0 B"); actions=QHBoxLayout(); self.send=QPushButton("开始发送"); self.cancel=QPushButton("取消"); self.send.clicked.connect(self._send); self.cancel.clicked.connect(lambda:self.manager and self.manager.cancel()); actions.addWidget(self.send);actions.addWidget(self.cancel);actions.addStretch(); v.addWidget(self.file_label);v.addWidget(self.bar);v.addWidget(self.detail);v.addLayout(actions);file_layout.addWidget(transfer)
        receive=QHBoxLayout(); self.receive=QLineEdit(self.settings.data["receive_dir"]); self.receive.editingFinished.connect(self._save_receive_dir); change=QPushButton("更改接收目录"); change.clicked.connect(self._receive_dir); open_folder=QPushButton("打开接收文件夹"); open_folder.clicked.connect(self._open_receive_dir); receive.addWidget(QLabel("接收目录"));receive.addWidget(self.receive,1);receive.addWidget(change);receive.addWidget(open_folder);file_layout.addLayout(receive); file_layout.addStretch()
        self._build_text_page()
        layout.addWidget(QLabel("提示：链路未加密，请勿传输敏感文件或文字。接收内容不会自动执行。"))
        self.log=QPlainTextEdit(); self.log.setReadOnly(True); self.log.setMaximumBlockCount(3000);self.log.setMinimumHeight(90);layout.addWidget(self.log,1)
    def _build_text_page(self):
        page=QWidget(); layout=QVBoxLayout(page)
        hint=QLabel('粘贴即发送（可关闭）；两端均可发送文字。接收端直接显示最新完整文字，不生成文件。')
        hint.setWordWrap(True); layout.addWidget(hint)
        row=QHBoxLayout(); send_box=QGroupBox('发送文字'); send_layout=QVBoxLayout(send_box)
        self.text_input=PasteTextEdit(); self.text_input.setPlaceholderText('在此粘贴或输入文字、代码、多行内容…'); self.text_input.pasted.connect(self._text_pasted); self.text_input.textChanged.connect(self._text_changed)
        self.text_input.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap); send_layout.addWidget(self.text_input,1)
        self.text_count=QLabel('0 B / 1 MiB'); send_layout.addWidget(self.text_count)
        options=QHBoxLayout(); self.auto_text=QCheckBox('粘贴即发送'); self.auto_text.setChecked(bool(self.settings.data.get('auto_text_send',True))); self.auto_text.toggled.connect(self._save_text_setting); options.addWidget(self.auto_text); options.addStretch(); send_layout.addLayout(options)
        actions=QHBoxLayout(); paste=QPushButton('粘贴'); paste.clicked.connect(self.text_input.paste); clear=QPushButton('清空'); clear.clicked.connect(self.text_input.clear); self.text_send=QPushButton('发送文字'); self.text_send.clicked.connect(self._send_text); self.text_cancel=QPushButton('取消传输'); self.text_cancel.clicked.connect(lambda:self.manager and self.manager.cancel());
        for button in (paste,clear,self.text_send,self.text_cancel): actions.addWidget(button)
        send_layout.addLayout(actions); row.addWidget(send_box,1)
        receive_box=QGroupBox('接收文字（最新一条）'); receive_layout=QVBoxLayout(receive_box)
        self.text_receive=QPlainTextEdit(); self.text_receive.setReadOnly(True); self.text_receive.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap); self.text_receive.setPlaceholderText('对方发送的文字将在这里显示…'); receive_layout.addWidget(self.text_receive,1)
        self.text_received_info=QLabel('尚未收到文字'); receive_layout.addWidget(self.text_received_info)
        actions=QHBoxLayout(); self.text_copy=QPushButton('复制全部'); self.text_copy.setEnabled(False); self.text_copy.clicked.connect(lambda:QApplication.clipboard().setText(self._received_text)); clear_receive=QPushButton('清空显示'); clear_receive.clicked.connect(self._clear_received_text); actions.addWidget(self.text_copy); actions.addWidget(clear_receive); actions.addStretch(); receive_layout.addLayout(actions); row.addWidget(receive_box,1)
        layout.addLayout(row,1); self.text_state=QLabel('未连接'); self.text_state.setWordWrap(True); layout.addWidget(self.text_state)
        self.text_bar=QProgressBar(); self.text_bar.setValue(0); layout.addWidget(self.text_bar)
        self.text_tab=self.tabs.addTab(page,'文字传输')
        self.text_shortcut=QShortcut(QKeySequence('Ctrl+Return'),self.text_input); self.text_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut); self.text_shortcut.activated.connect(self._send_text)
        self.text_keypad_shortcut=QShortcut(QKeySequence('Ctrl+Enter'),self.text_input); self.text_keypad_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut); self.text_keypad_shortcut.activated.connect(self._send_text)
    def _text_snapshot(self):
        # QTextDocument stores line breaks as paragraph separators. Preserve spaces/tabs.
        return self.text_input.document().toRawText().replace('\u2029','\n')
    def _text_changed(self):
        text=self._text_snapshot()
        size=len(text.encode('utf-8',errors='replace'))
        self.text_count.setText(f'{size:,} B / 1 MiB'+('（超过上限）' if size>MAX_TEXT_BYTES else ''))
        self._update_text_controls()
    def _save_text_setting(self,checked):
        self.settings.data['auto_text_send']=bool(checked); self.settings.save()
    def _text_pasted(self):
        if self.auto_text.isChecked(): self._send_text()
    def _update_text_controls(self):
        manager=self.manager; engine=self.engine
        ready=bool(manager and engine and engine.ready and not self._disconnecting)
        supported=bool(ready and TEXT_CAPABILITY in engine.peer_capabilities)
        active=False; text_active=False
        if manager:
            with manager._lock:
                active=manager._active(); text_active=active and manager.current.kind=='text'
        self.text_send.setEnabled(supported and not active)
        self.text_cancel.setEnabled(text_active and not self._disconnecting)
    def _send_text(self):
        if not self.manager or not self.engine or not self.engine.ready:
            self.text_state.setText('尚未连接，文字已保留，请连接后手动发送'); return
        try:
            self.manager.send_text(self._text_snapshot()); self.text_state.setText('正在发送文字…'); self.text_bar.setValue(0)
            self.send.setEnabled(False); self.cancel.setEnabled(False); self._update_text_controls()
        except (RuntimeError,OSError,ValueError) as exc: self.text_state.setText(str(exc)+'；输入内容已保留')
    @Slot(int,str)
    def _session_text(self,token,text):
        if token!=self._session or self._disconnecting:return
        self._received_text=text; self._received_count+=1; self.text_receive.setPlainText(text); self.text_copy.setEnabled(True)
        self.text_received_info.setText(f'已接收第 {self._received_count} 条 · {len(text.encode("utf-8")):,} 字节')
        self.tabs.setCurrentIndex(self.text_tab)
    def _clear_received_text(self):
        self._received_text=''; self.text_receive.clear(); self.text_copy.setEnabled(False); self.text_received_info.setText('显示已清空（不影响对端）')
    def _refresh_ports(self): self.port.clear(); self.port.addItems([p[0] for p in SerialTransport.list_ports()])
    def _scan(self):
        import threading; self.scan.setEnabled(False); self._status("正在扫描 BLE…")
        def work():
            try:self.bridge.devices.emit(BleTransport.scan())
            except Exception as exc:self.bridge.devices.emit([]);self.bridge.error.emit(f"BLE 扫描失败：{exc}")
        threading.Thread(target=work,daemon=True).start()
    def _show_devices(self,items):
        self.devices.clear()
        for name,address,rssi in items:self.devices.addItem(f"{name} | {address} | {rssi} dBm",address)
        self.scan.setEnabled(True); self._status(f"扫描完成：{len(items)} 个设备")
    def _toggle_connection(self):
        if self._disconnecting: return
        if self.transport: self._disconnect(); return
        try:
            profile,chunk_size,window_size,ble_interval=self.performance.currentData()
            self.settings.data["performance"]=profile; self.settings.save()
            if self.mode.currentIndex()==0:
                if not self.port.currentText():raise ValueError("未找到可用串口")
                baudrate=int(self.baud.currentText())
                if not 1200<=baudrate<=2000000:raise ValueError("串口波特率必须在 1200～2000000 之间")
                # 纯串口直连不需要 HC-08 的 20 字节节流，并使用更大的协议窗口。
                serial_profiles={"reliable":(1024,8),"balanced":(2048,16),"fast":(4000,32)}
                chunk_size,window_size=serial_profiles[profile]
                self.settings.data["baudrate"]=baudrate;self.settings.save()
                batch=max(chunk_size+64,min(32768,baudrate//10))
                self.transport=SerialTransport(self.port.currentText(),baudrate,write_chunk_size=batch,write_interval_ms=0,write_batch_size=batch)
                # 按一帧 8N1 线路时间的 4 倍加调度余量计算；高速链路最低 0.5 秒。
                frame_time=(chunk_size+64)*10/baudrate
                protocol_timeout=max(.5,frame_time*4+.1)
            else:
                address=self.devices.currentData()
                if not address:raise ValueError("请先扫描并选择 BLE 设备")
                self.transport=BleTransport(address,self.uuid.text(),interval_ms=ble_interval)
                protocol_timeout=1.5
            self._session+=1; token=self._session
            transport=self.transport
            engine=ProtocolEngine(transport,chunk_size=chunk_size,window_size=window_size,timeout=protocol_timeout)
            self.engine=engine
            def connected():
                self.bridge.session_status.emit(token,"底层已连接，正在握手…")
                try:engine.send_hello()
                except (ConnectionError,OSError) as exc:self.bridge.disconnected.emit(token,str(exc))
            transport.on_connected=connected
            transport.on_disconnected=lambda:self.bridge.disconnected.emit(token,"连接已断开")
            transport.on_error=lambda text:self.bridge.disconnected.emit(token,text)
            transport.on_status=lambda text:self.bridge.session_status.emit(token,text)
            engine.on_ready=lambda:self.bridge.session_status.emit(token,f"协议已就绪（{engine.chunk_size} 字节 / 窗口 {engine.window_size} / 超时 {protocol_timeout:.1f}s）")
            engine.on_link_error=lambda text:self.bridge.disconnected.emit(token,text)
            self.manager=TransferManager(engine,self.receive.text()); self.manager.progress_callback=lambda p:self.bridge.session_progress.emit(token,p)
            self.manager.message_callback=lambda text:self.bridge.session_error.emit(token,text)
            self.manager.text_callback=lambda text:self.bridge.session_text.emit(token,text)
            self.connect_btn.setText("断开"); engine.start(); transport.connect()
        except Exception as exc:
            if self.transport:self._disconnect(str(exc))
            else:self._error(str(exc))
    @Slot(int,str)
    def _link_lost(self,token,reason):
        if token==self._session and not self._disconnecting and self.transport:self._disconnect(reason)
    def _disconnect(self,reason="用户断开连接",closing=False):
        if self._disconnecting or not self.transport:return
        import threading
        self._disconnecting=True; token=self._session
        manager,engine,transport=self.manager,self.engine,self.transport
        self.manager=self.engine=self.transport=None
        self.connect_btn.setEnabled(False); self.send.setEnabled(False); self.cancel.setEnabled(False); self._update_text_controls(); self.text_state.setText("连接已断开，输入和上次接收内容保留")
        self._status(reason+"，正在关闭连接…")
        def work():
            try:
                if manager:manager.shutdown(reason,notify_peer=transport.is_connected())
                if engine:engine.stop()
            finally:
                try:transport.disconnect()
                finally:self.bridge.cleanup_done.emit(token)
        if closing:work()
        else:threading.Thread(target=work,daemon=True).start()
    @Slot(int)
    def _cleanup_done(self,token):
        if token!=self._session:return
        self._session+=1;self._disconnecting=False;self.connect_btn.setEnabled(True);self.connect_btn.setText("连接");self._status("未连接（重新连接后可重发原文件续传）")
    def _save_receive_dir(self):
        path=self.receive.text().strip()
        if not path:return
        self.settings.data["receive_dir"]=path;self.settings.save()
        if self.manager:
            with self.manager._lock:self.manager.receive_dir=Path(path)
    def _choose_file(self):
        path,_=QFileDialog.getOpenFileName(self,"选择文件")
        if path:self._select(path)
    def _choose_dir(self):
        path=QFileDialog.getExistingDirectory(self,"选择文件夹")
        if path:self._select(path)
    def _select(self,path):self.selected=path;self.file_label.setText(path)
    def _receive_dir(self):
        path=QFileDialog.getExistingDirectory(self,"接收目录",self.receive.text())
        if path:self.receive.setText(path);self._save_receive_dir()
    def _open_receive_dir(self):
        path=Path(self.receive.text()).expanduser(); path.mkdir(parents=True,exist_ok=True)
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve()))):self._error(f"无法打开接收文件夹：{path}")
    def _send(self):
        if not self.manager or not self.engine.ready:return self._error("连接尚未完成协议握手")
        if not self.selected:return self._error("请先选择文件或文件夹")
        try:
            self.manager.send_path(self.selected);self.send.setEnabled(False);self.cancel.setEnabled(True);self._update_text_controls()
        except (RuntimeError,OSError,ValueError) as exc:self._error(str(exc))
    def _progress(self,p):
        active=p.state not in (AppState.COMPLETED,AppState.CANCELLED,AppState.FAILED,AppState.PAUSED_RECONNECT)
        self.cancel.setEnabled(active and p.kind!='text');self.send.setEnabled(not active and bool(self.engine and self.engine.ready)); self._update_text_controls()
        if p.kind=='text':
            self.text_bar.setValue(round(p.percent))
            self.text_state.setText(f'{p.direction}文字：{p.state.value} | {p.transferred:,} / {p.size:,} B'+(f' | {p.error}' if p.error else ''))
            if not active:
                self.log.appendPlainText(f'{p.direction}文字：{p.state.value}（{p.size:,} B）'+(f'：{p.error}' if p.error else ''))
                self.status.setText('协议已就绪' if self.engine and self.engine.ready else '未连接')
            else:self.status.setText(p.direction+'文字：'+p.state.value)
            return
        eta=self._format_eta(p.eta)
        self.status.setText(p.state.value);self.bar.setValue(round(p.percent));self.detail.setText(f"{p.transferred} / {p.size} 字节  |  瞬时 {p.instant_speed/1024:.1f} KB/s  |  平均 {p.speed/1024:.1f} KB/s  |  剩余 {eta}  |  重传 {p.retries}"+(f"  |  {p.error}" if p.error else ""))
        key=(p.transfer_id,p.state.value)
        if p.state.value=="已完成" and key not in self._completion_seen:
            self._completion_seen.add(key)
            self._reset_transfer_display()
            if p.direction=="接收":QMessageBox.information(self,"接收完成",f"文件已接收并通过 SHA-256 校验：\n{p.name}\n\n保存目录：{self.receive.text()}")
            else:QMessageBox.information(self,"发送完成",f"文件已发送完成，对端校验成功：\n{p.name}")
        elif p.state==AppState.CANCELLED:self._reset_transfer_display()
    def _reset_transfer_display(self):
        self.selected=None;self.file_label.setText("尚未选择");self.bar.setValue(0);self.detail.setText("0 B / 0 B")
        self.status.setText("协议已就绪" if self.engine and self.engine.ready else "未连接")
    @staticmethod
    def _format_eta(seconds):
        if seconds is None:return "计算中"
        total=max(0,int(round(seconds)));hours,remainder=divmod(total,3600);minutes,secs=divmod(remainder,60)
        if hours>=24:
            days,hours=divmod(hours,24);return f"{days}天 {hours:02d}:{minutes:02d}:{secs:02d}"
        if hours:return f"{hours:02d}:{minutes:02d}:{secs:02d}"
        return f"{minutes:02d}:{secs:02d}"
    def _status(self,text):
        self.status.setText(text);self.log.appendPlainText(text)
        if text.startswith("协议已就绪") and not self._disconnecting:
            self.send.setEnabled(True); self._update_text_controls()
            self.text_state.setText('已连接，可以粘贴或发送文字' if self.engine and TEXT_CAPABILITY in self.engine.peer_capabilities else '对端版本不支持文字传输，请升级至 V1.5.0 或更新版本')
    def _error(self,text):self.log.appendPlainText("错误："+text); QMessageBox.warning(self,"HC-08",text)
    def dragEnterEvent(self,event):
        if event.mimeData().hasUrls():event.acceptProposedAction()
    def dropEvent(self,event):
        urls=event.mimeData().urls()
        if urls:self._select(urls[0].toLocalFile());self.tabs.setCurrentIndex(0)
    def closeEvent(self,event):
        if self._disconnecting:
            event.ignore();return
        self._disconnect(closing=True);self.settings.save();event.accept()
