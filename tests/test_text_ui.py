"""Optional offscreen GUI smoke test; skipped when PySide6 is not installed."""
import os
import pytest
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
pytest.importorskip('PySide6')
from PySide6.QtCore import QMimeData
from PySide6.QtWidgets import QApplication
from app.ui.main_window import MainWindow
from app.transports.serial_transport import SerialTransport


def test_paste_auto_manual_receive_and_session_guard(tmp_path,monkeypatch):
    monkeypatch.setenv('LOCALAPPDATA',str(tmp_path))
    monkeypatch.setattr(SerialTransport,'list_ports',staticmethod(lambda:[]))
    app=QApplication.instance() or QApplication([])
    window=MainWindow();calls=[]
    monkeypatch.setattr(window,'_send_text',lambda:calls.append(window._text_snapshot()))
    try:
        mime=QMimeData();mime.setText('中文\n\t  code 😀')
        window.text_input.insertFromMimeData(mime)
        assert calls==['中文\n\t  code 😀']
        window.auto_text.setChecked(False);window.text_input.clear();window.text_input.insertFromMimeData(mime)
        assert len(calls)==1
        window._session=7;window._session_text(6,'stale');assert not window.text_copy.isEnabled()
        window._session_text(7,'最新\n\t内容');assert window.text_receive.toPlainText()=='最新\n\t内容'
        assert window.tabs.currentIndex()==window.text_tab and len(calls)==1
        window.text_copy.click();assert app.clipboard().text()=='最新\n\t内容'
        window._clear_received_text();assert not window.text_copy.isEnabled()
    finally:window.close();app.processEvents()
