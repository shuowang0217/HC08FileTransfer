import hashlib
import threading
import time
import pytest
from app.constants import MessageType as M
from app.models import AppState as S
from app.protocol.engine import ProtocolEngine
from app.protocol.frame import Frame
from app.transfer.manager import TransferManager
from app.transfer.resume_store import ResumeInfo,ResumeStore
from app.transfer.zip_worker import prepare,PreparationCancelled
from app.transports.base import TransportBase

class Wire(TransportBase):
    def __init__(self):
        super().__init__(); self.peer=None; self.connected=True; self.drop=lambda f:False; self.frames=[]
    def connect(self): self.connected=True; self.on_connected()
    def disconnect(self): self.connected=False; self.on_disconnected()
    def is_connected(self): return self.connected
    def send(self,data,on_sent=None):
        if not self.connected: raise ConnectionError('offline')
        f=Frame.decode(data); self.frames.append(f)
        if on_sent: on_sent()
        if not self.drop(f) and self.peer.connected: self.peer.on_received(data)

def until(fn,timeout=6):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        if fn(): return
        time.sleep(.005)
    assert fn(), 'condition timed out'

@pytest.fixture
def pair(tmp_path):
    a,b=Wire(),Wire(); a.peer=b;b.peer=a
    ea,eb=ProtocolEngine(a,256,4,.12,3),ProtocolEngine(b,256,4,.12,3)
    ma,mb=TransferManager(ea,tmp_path/'a'),TransferManager(eb,tmp_path/'b')
    ea.start();eb.start();until(lambda:ea.ready and eb.ready)
    yield a,b,ea,eb,ma,mb
    ma.shutdown();mb.shutdown();ea.stop();eb.stop()

def done(m): return m.current is not None and m.current.state==S.COMPLETED

@pytest.mark.parametrize('size',[0,1,8193])
def test_sizes(pair,tmp_path,size):
    *_,ma,mb=pair
    p=tmp_path/'file.bin';p.write_bytes(b'a'*size)
    ma.send_path(p);until(lambda:done(ma) and done(mb))
    assert (tmp_path/'b'/p.name).read_bytes()==p.read_bytes()

def test_loss_and_duplicate_accept(pair,tmp_path):
    a,b,ea,eb,ma,mb=pair
    dropped=set()
    def drop(f):
        if f.type==M.DATA and f.seq==0 and not dropped:dropped.add(0);return True
        return False
    a.drop=drop;original=b.send
    def double(data,on_sent=None):
        original(data,on_sent)
        if Frame.decode(data).type==M.FILE_ACCEPT:original(data)
    b.send=double
    p=tmp_path/'demo';p.write_bytes(bytes(range(256))*100+b'last')
    ma.send_path(p);until(lambda:done(ma) and done(mb))
    assert (tmp_path/'b'/p.name).read_bytes()==p.read_bytes() and ma.current.retries>=1 and not ea.pending

def test_wrong_task_and_invalid_data(pair,tmp_path):
    a,b,ea,eb,ma,mb=pair; data=b'a'*512;tid=123;digest=hashlib.sha256(data).hexdigest()
    ea.send_control(M.FILE_OFFER,{'name':'x','size':512,'sha256':digest,'chunk_size':256},tid)
    until(lambda:mb.current is not None)
    ea.send(Frame(M.DATA,tid+1,0,payload=b'z'*256));ea.send(Frame(M.DATA,tid,100000,payload=b'z'*256));ea.send(Frame(M.DATA,tid,0,payload=b'x'))
    ea.send_control(M.ERROR,{'reason':'unrelated'},tid+1);time.sleep(.1)
    assert mb.current.transferred==0 and not mb._receiver['buffer'] and mb.current.state==S.RECEIVING
    ea.send(Frame(M.DATA,tid,0,payload=data[:256]));ea.send(Frame(M.DATA,tid,1,payload=data[256:]));ea.send_control(M.FINISH,{'sha256':digest},tid)
    until(lambda:done(mb));assert (tmp_path/'b'/'x').read_bytes()==data

def test_retry_failure_and_retry_new_task(pair,tmp_path):
    a,b,ea,eb,ma,mb=pair;a.drop=lambda f:f.type==M.DATA
    p=tmp_path/'bad';p.write_bytes(b'b'*3000);ma.send_path(p)
    until(lambda:ma.current.state==S.FAILED and mb.current.state==S.FAILED);assert not ea.pending
    a.drop=lambda f:False;ma.send_path(p);until(lambda:done(ma) and done(mb))
    assert (tmp_path/'b'/p.name).read_bytes()==p.read_bytes()

def test_cancel_resume(pair,tmp_path):
    a,b,ea,eb,ma,mb=pair;a.drop=lambda f:f.type==M.DATA and f.seq>=5
    p=tmp_path/'resume';p.write_bytes(bytes(range(256))*40+b'end');ma.send_path(p)
    until(lambda:mb.current is not None and mb.current.transferred>=1280);ma.cancel();until(lambda:mb.current.state==S.CANCELLED)
    assert (tmp_path/'b'/'resume.part').stat().st_size==1280
    a.drop=lambda f:False;start=len(a.frames);ma.send_path(p);until(lambda:done(ma) and done(mb))
    assert min(f.seq for f in a.frames[start:] if f.type==M.DATA)==5
    assert (tmp_path/'b'/p.name).read_bytes()==p.read_bytes()

def test_disconnect(pair,tmp_path):
    a,b,ea,eb,ma,mb=pair;a.drop=lambda f:f.type==M.DATA and f.seq>=2
    p=tmp_path/'offline';p.write_bytes(b'c'*5000);ma.send_path(p)
    until(lambda:mb.current is not None and mb.current.transferred>=512);mb.shutdown('offline');eb.stop();b.disconnect()
    assert mb.current.state==S.PAUSED_RECONNECT and mb._receiver['stream'].closed
    assert (tmp_path/'b'/'offline.part').stat().st_size==512
    ma.shutdown('offline');assert ma.current.state==S.PAUSED_RECONNECT

def test_prepare_and_folder(tmp_path):
    p=tmp_path/'folder';p.mkdir();(p/'b').write_bytes(b'2');(p/'a').write_bytes(b'1')
    first=prepare(p);second=prepare(p)
    try:assert first.sha256==second.sha256
    finally:first.path.unlink();second.path.unlink()
    event=threading.Event();event.set()
    with pytest.raises(PreparationCancelled):prepare(p,event)

def test_resume_tail(tmp_path):
    p=tmp_path/'x.part';p.write_bytes(b'a'*513);store=ResumeStore(p)
    offer={'name':'x','size':513,'sha256':'a'*64,'chunk_size':256}
    store.save(ResumeInfo(**offer,next_seq=3,received_bytes=513));got=store.load(offer);assert got.next_seq==3 and got.received_bytes==513
    p.write_bytes(b'a'*400);got=store.load(offer);assert got.next_seq==1 and p.stat().st_size==256

def test_duplicate_prepare_and_cancel(pair,tmp_path,monkeypatch):
    *_,ma,mb=pair
    import app.transfer.manager as mm
    entered=threading.Event();release=threading.Event();original=mm.prepare
    def slow(path,cancel):
        entered.set();release.wait(2);return original(path,cancel)
    monkeypatch.setattr(mm,'prepare',slow)
    p=tmp_path/'p';p.write_bytes(b'abc');ma.send_path(p);assert entered.wait(1)
    with pytest.raises(RuntimeError):ma.send_path(p)
    ma.cancel();release.set();assert ma.current.state==S.CANCELLED
    ma.send_path(p);until(lambda:done(ma) and done(mb))

def test_high_speed_window(tmp_path):
    a,b=Wire(),Wire();a.peer=b;b.peer=a
    ea,eb=ProtocolEngine(a,4000,32,.5),ProtocolEngine(b,4000,32,.5)
    ma,mb=TransferManager(ea,tmp_path/'a'),TransferManager(eb,tmp_path/'b')
    ea.start();eb.start()
    try:
        until(lambda:ea.ready and eb.ready)
        p=tmp_path/'large';p.write_bytes(bytes(range(256))*8192+b'END')
        ma.send_path(p);until(lambda:done(ma) and done(mb),15)
        assert (tmp_path/'b'/p.name).read_bytes()==p.read_bytes()
        assert ea.chunk_size==4000 and ea.window_size==32
    finally:ma.shutdown();mb.shutdown();ea.stop();eb.stop()

def test_result_lost_then_repeated_finish(pair,tmp_path):
    a,b,ea,eb,ma,mb=pair;lost=0
    def drop(f):
        nonlocal lost
        if f.type==M.RESULT and lost<3:lost+=1;return True
        return False
    b.drop=drop
    p=tmp_path/'again';p.write_bytes(b'a'*1000);ma.send_path(p)
    until(lambda:done(ma) and done(mb));assert lost==3
    assert sum(f.type==M.FINISH for f in a.frames)>=2
    assert len(list((tmp_path/'b').iterdir()))==1

def test_sha_mismatch_does_not_keep_corrupt_partial(pair,tmp_path):
    a,b,ea,eb,ma,mb=pair;tid=777;digest=hashlib.sha256(b'a'*256).hexdigest()
    ea.send_control(M.FILE_OFFER,{'name':'bad','size':256,'sha256':digest,'chunk_size':256},tid)
    until(lambda:mb.current is not None)
    ea.send(Frame(M.DATA,tid,0,payload=b'b'*256));ea.send_control(M.FINISH,{'sha256':digest},tid)
    until(lambda:mb.current.state==S.FAILED)
    assert not list((tmp_path/'b').iterdir())
