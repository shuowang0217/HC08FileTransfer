"""Text transfer uses the existing file transport without touching the filesystem."""
import hashlib
import time
import pytest
from app.constants import MessageType as M, MAX_TEXT_BYTES, TEXT_CAPABILITY
from app.models import AppState as S
from app.protocol.engine import ProtocolEngine
from app.protocol.frame import Frame
from app.transfer.manager import TransferManager
from test_transfer import Wire, pair, until, done

@pytest.mark.parametrize('text',['普通中文 English 日本語 😀\n\t  缩进\n','', 'abc中文😀\n\t'*1000, 'a\u00a0b\x00c\r\n'])
def test_text_roundtrip(pair,tmp_path,text):
    a,b,ea,eb,ma,mb=pair
    received=[]; mb.text_callback=received.append
    assert TEXT_CAPABILITY in ea.peer_capabilities and TEXT_CAPABILITY in eb.peer_capabilities
    ma.send_text(text); until(lambda:done(ma) and done(mb))
    assert received==[text] and ma.current.kind==mb.current.kind=='text'
    assert not (tmp_path/'a').exists() and not (tmp_path/'b').exists()
    assert not any(f.type==M.FILE_OFFER for f in a.frames)


def test_reverse_and_file_after_text(pair,tmp_path):
    a,b,ea,eb,ma,mb=pair; ra=[];rb=[];ma.text_callback=ra.append;mb.text_callback=rb.append
    ma.send_text('第一条');until(lambda:done(ma) and done(mb)); first=ma.current.transfer_id
    ma.send_text('第二条');until(lambda:done(ma) and done(mb) and ma.current.transfer_id!=first)
    mb.send_text('B → A');until(lambda:done(ma) and done(mb))
    assert rb==['第一条','第二条'] and ra==['B → A']
    f=tmp_path/'file.dat';f.write_bytes(b'file remains supported')
    ma.send_path(f);until(lambda:done(ma) and done(mb))
    assert (tmp_path/'b'/f.name).read_bytes()==f.read_bytes()
    assert ma.current.kind==mb.current.kind=='file'


def test_text_loss_duplicate_and_result_loss(pair,tmp_path):
    a,b,ea,eb,ma,mb=pair; received=[];mb.text_callback=received.append;lost=set();result_loss=0
    def drop(f):
        if f.type==M.DATA and f.seq==0 and not lost:lost.add(0);return True
        return False
    def drop_result(f):
        nonlocal result_loss
        if f.type==M.RESULT and result_loss<3:result_loss+=1;return True
        return False
    a.drop=drop;b.drop=drop_result
    text='中文😀\n'*1000;ma.send_text(text);until(lambda:done(ma) and done(mb),8)
    assert received==[text] and ma.current.retries>=1 and result_loss==3
    assert sum(f.type==M.FINISH for f in a.frames)>=2 and not ea.pending


def test_text_cancel_and_resend(pair,tmp_path):
    a,b,ea,eb,ma,mb=pair; received=[];mb.text_callback=received.append
    a.drop=lambda f:f.type==M.DATA and f.seq>=2
    text='中文'*1000;ma.send_text(text)
    until(lambda:mb.current is not None and mb.current.transferred>=512)
    ma.cancel();until(lambda:mb.current.state==S.CANCELLED)
    assert not received and not mb._receiver['data'] and not (tmp_path/'b').exists()
    a.drop=lambda f:False;ma.send_text(text);until(lambda:done(ma) and done(mb))
    assert received==[text] and min(f.seq for f in a.frames if f.type==M.DATA and f.transfer_id==ma.current.transfer_id)==0


def test_text_retry_failure_then_file(pair,tmp_path):
    a,b,ea,eb,ma,mb=pair; received=[];mb.text_callback=received.append
    a.drop=lambda f:f.type==M.DATA;ma.send_text('失效'*1000)
    until(lambda:ma.current.state==S.FAILED and mb.current.state==S.FAILED)
    assert not received and not ea.pending and not mb._receiver['data']
    a.drop=lambda f:False;f=tmp_path/'ok';f.write_bytes(b'ok');ma.send_path(f);until(lambda:done(ma) and done(mb));assert (tmp_path/'b'/'ok').read_bytes()==b'ok'


def test_text_size_limit_and_unsupported_peer(pair,tmp_path):
    a,b,ea,eb,ma,mb=pair
    with pytest.raises(ValueError):ma.send_text('x'*(MAX_TEXT_BYTES+1))
    with pytest.raises(ValueError):ma.send_text('中'*(MAX_TEXT_BYTES//3+1))
    ea.peer_capabilities=frozenset({'resume'})
    with pytest.raises(RuntimeError,match='对端不支持'):ma.send_text('test')
    assert ma.current is None and not any(f.type==M.TEXT_OFFER for f in a.frames)
    f=tmp_path/'file';f.write_bytes(b'old peer file');ma.send_path(f);until(lambda:done(ma) and done(mb))
    assert (tmp_path/'b'/f.name).read_bytes()==f.read_bytes()


@pytest.mark.parametrize('data,digest_data',[(b'\xff',b'\xff'),(b'wrong',b'right')])
def test_text_invalid_content(pair,tmp_path,data,digest_data):
    a,b,ea,eb,ma,mb=pair;received=[];mb.text_callback=received.append;tid=1111;digest=hashlib.sha256(digest_data).hexdigest()
    ea.send_control(M.TEXT_OFFER,{'name':'文字','size':len(data),'sha256':digest,'chunk_size':256},tid)
    until(lambda:mb.current is not None)
    ea.send(Frame(M.DATA,tid+1,0,payload=data));time.sleep(.05);assert mb.current.transferred==0
    ea.send(Frame(M.DATA,tid,0,payload=data));ea.send_control(M.FINISH,{'sha256':digest},tid)
    until(lambda:mb.current.state==S.FAILED)
    assert not received and not mb._receiver['data'] and not (tmp_path/'b').exists()


def test_text_busy_no_file_interference(pair,tmp_path):
    a,b,ea,eb,ma,mb=pair;a.drop=lambda f:f.type==M.DATA
    f=tmp_path/'busy';f.write_bytes(b'a'*2000);ma.send_path(f);until(lambda:mb.current is not None)
    with pytest.raises(RuntimeError,match='已有活动任务'):ma.send_text('busy')
    with pytest.raises(RuntimeError,match='已有活动任务'):mb.send_text('busy')
    ma.cancel();until(lambda:mb.current.state==S.CANCELLED)
    a.drop=lambda f:False;received=[];mb.text_callback=received.append;ma.send_text('after cancel');until(lambda:done(ma) and done(mb));assert received==['after cancel']


def test_text_full_limit_high_speed(tmp_path):
    a,b=Wire(),Wire();a.peer=b;b.peer=a
    ea,eb=ProtocolEngine(a,4000,32,.5),ProtocolEngine(b,4000,32,.5)
    ma,mb=TransferManager(ea,tmp_path/'a'),TransferManager(eb,tmp_path/'b');received=[];mb.text_callback=received.append
    ea.start();eb.start()
    try:
        until(lambda:ea.ready and eb.ready)
        text='😀'*(MAX_TEXT_BYTES//4);ma.send_text(text);until(lambda:done(ma) and done(mb),10)
        assert received==[text] and ea.chunk_size==4000 and ea.window_size==32
        assert not (tmp_path/'b').exists()
    finally:ma.shutdown();mb.shutdown();ea.stop();eb.stop()


def test_text_disconnect_does_not_save_partial(pair,tmp_path):
    a,b,ea,eb,ma,mb=pair;received=[];mb.text_callback=received.append;a.drop=lambda f:f.type==M.DATA and f.seq>=2
    ma.send_text('中'*1000);until(lambda:mb.current is not None and mb.current.transferred>=512)
    mb.shutdown('offline');eb.stop();b.disconnect();ma.shutdown('offline')
    assert mb.current.state==S.PAUSED_RECONNECT and ma.current.state==S.PAUSED_RECONNECT
    assert not received and not mb._receiver['data'] and not (tmp_path/'b').exists()
