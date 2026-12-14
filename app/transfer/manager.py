from pathlib import Path
from collections import OrderedDict
from copy import deepcopy
import hashlib
import io
import logging
import os
import random
import threading
import time
from app.constants import MessageType, FrameFlags, MAX_FRAME_SIZE, MAX_TEXT_BYTES, TEXT_CAPABILITY
from app.models import AppState, TransferProgress
from app.protocol.frame import Frame
from app.protocol.messages import parse_json
from .resume_store import ResumeInfo, ResumeStore
from .zip_worker import prepare, hash_file, PreparationCancelled

TERMINAL={AppState.COMPLETED,AppState.CANCELLED,AppState.FAILED,AppState.PAUSED_RECONNECT}

def safe_filename(name):
    if not isinstance(name,str) or any(c in name for c in '/\\:'):
        raise ValueError('文件名不得包含路径')
    clean=name.strip().rstrip('. ')
    invalid='<>:"/\\|?*'; reserved={'CON','PRN','AUX','NUL',*[f'COM{i}' for i in range(1,10)],*[f'LPT{i}' for i in range(1,10)]}
    if not clean or any(c in invalid or ord(c)<32 for c in clean) or clean.split('.')[0].upper() in reserved or len(clean.encode())>240:
        raise ValueError('文件名不安全或不符合 Windows 规则')
    return clean

file_sha256=hash_file

class TransferManager:
    """任务状态由一把锁管理；工作线程只持有自己的上下文，不访问下一任务的文件。"""
    def __init__(self,engine,receive_dir,auto_accept=True):
        self.engine=engine; self.receive_dir=Path(receive_dir); self.auto_accept=auto_accept
        self.current=None; self.progress_callback=lambda p:None; self.message_callback=lambda s:None; self.text_callback=lambda text:None
        self._lock=threading.RLock(); self._closed=False
        self._receiver=None; self._sender=None; self._cancelled_ids=OrderedDict(); self._results=OrderedDict()
        self._last_notify=0
        engine.add_handler(self.handle_frame); engine.on_retransmit=self._on_retransmit; engine.on_protocol_error=self._protocol_error; engine.on_tick=self._tick

    def _active(self): return self.current is not None and self.current.state not in TERMINAL
    def _matches(self,tid,direction=None):
        return self._active() and self.current.transfer_id==tid and (direction is None or self.current.direction==direction)
    def _remember(self,cache,tid,value=None):
        cache[tid]=value
        while len(cache)>128: cache.popitem(last=False)
    def _on_retransmit(self,tid,total):
        with self._lock:
            if self._matches(tid): self.current.retries=total; self._notify()
    def _protocol_error(self,tid,reason):
        with self._lock:
            if self._matches(tid): self._terminate(AppState.FAILED,reason,notify_peer=True)
    def _tick(self,now):
        with self._lock:
            if self._active() and self.current.state==AppState.RECEIVING and now-self._receiver["last_activity"]>120:
                self._terminate(AppState.FAILED,"文字接收超时，请重新发送" if self.current.kind=='text' else "接收超时，已保存断点",notify_peer=True)
    def send_path(self,path):
        with self._lock:
            if self._closed or not self.engine.ready: raise RuntimeError('协议尚未就绪')
            if self._active(): raise RuntimeError('已有活动任务')
            path=Path(path); tid=random.randint(1,0xffffffff)
            while tid in self._cancelled_ids or tid in self._results: tid=random.randint(1,0xffffffff)
            s={'tid':tid,'cancel':threading.Event(),'accepted':threading.Event(),'result':threading.Event(),'file':None,'thread':None,'verifying':False}
            self._sender=s; self._receiver=None
            self.current=TransferProgress(tid,path.name,0,'发送',AppState.PREPARING); self._notify(True)
            threading.Thread(target=self._prepare_and_offer,args=(path,s),daemon=True).start()
    def send_text(self,text):
        """Send an immutable UTF-8 snapshot, entirely in memory, using the reliable window."""
        if not isinstance(text,str): raise ValueError('文字必须为字符串')
        if len(text)>MAX_TEXT_BYTES: raise ValueError('单次文字最多 1 MiB UTF-8')
        data=text.encode('utf-8')
        if len(data)>MAX_TEXT_BYTES: raise ValueError('单次文字最多 1 MiB UTF-8')
        with self._lock:
            if self._closed or not self.engine.ready: raise RuntimeError('协议尚未就绪')
            if TEXT_CAPABILITY not in self.engine.peer_capabilities: raise RuntimeError('对端不支持文字传输，请升级到 V1.5.0 或更新版本')
            if self._active(): raise RuntimeError('已有活动任务，请完成或取消后再发送文字')
            tid=random.randint(1,0xffffffff)
            while tid in self._cancelled_ids or tid in self._results or (self.current and self.current.transfer_id==tid): tid=random.randint(1,0xffffffff)
            s={'tid':tid,'cancel':threading.Event(),'accepted':threading.Event(),'result':threading.Event(),'file':None,'thread':None,'verifying':False,'kind':'text','data':data}
            s['offer']={'name':'文字','size':len(data),'sha256':hashlib.sha256(data).hexdigest(),'chunk_size':self.engine.chunk_size}
            self._sender=s; self._receiver=None
            self.current=TransferProgress(tid,'文字',len(data),'发送',AppState.OFFERING,kind='text'); self._notify(True)
            threading.Thread(target=self._text_offer_loop,args=(s,),daemon=True).start()
    def _text_offer_loop(self,s):
        try: self._offer_loop(s)
        except Exception as exc: self._fail_context(s,f'文字发送请求失败：{exc}')
    def _prepare_and_offer(self,path,s):
        prepared=None
        try:
            prepared=prepare(path,s['cancel'])
            with self._lock:
                if not self._matches(s['tid'],'发送') or self._sender is not s: return
                s['file']=prepared
                s['offer']={'name':prepared.display_name,'size':prepared.size,'mtime':int(prepared.path.stat().st_mtime),'sha256':prepared.sha256,'chunk_size':self.engine.chunk_size}
                self.current=TransferProgress(s['tid'],prepared.display_name,prepared.size,'发送',AppState.OFFERING); self._notify(True)
            self._offer_loop(s)
        except PreparationCancelled: pass
        except Exception as exc: self._fail_context(s,f'准备文件或请求失败：{exc}')
        finally:
            with self._lock:
                # 发送线程接管后由它清理；未启动时由准备线程清理。
                if s['thread'] is None and prepared is not None: self._cleanup_file(prepared)
    def _offer_loop(self,s):
        for _ in range(5):
            with self._lock:
                if not self._matches(s['tid'],'发送') or s['accepted'].is_set(): return
                self.engine.send_control(MessageType.TEXT_OFFER if s.get("kind")=="text" else MessageType.FILE_OFFER,s['offer'],s['tid'])
            if s['accepted'].wait(2): return
        self._fail_context(s,'对端未确认接收请求，请检查连接后重试')
    def handle_frame(self,frame):
        with self._lock:
            if self._closed: return
            try:
                if frame.type in (MessageType.FILE_OFFER,MessageType.TEXT_OFFER): self._accept_offer(frame)
                elif frame.type==MessageType.FILE_ACCEPT: self._start_sender(frame)
                elif frame.type==MessageType.DATA: self._receive_data(frame)
                elif frame.type==MessageType.ACK: self._sender_ack(frame)
                elif frame.type==MessageType.FINISH: self._finish_receive(frame)
                elif frame.type==MessageType.RESULT: self._finish_sender(frame)
                elif frame.type==MessageType.CANCEL:
                    if self._matches(frame.transfer_id): self._terminate(AppState.CANCELLED,'对端取消')
                elif frame.type in (MessageType.FILE_REJECT,MessageType.ERROR):
                    if self._matches(frame.transfer_id): self._terminate(AppState.FAILED,str(parse_json(frame.payload).get('reason','对端拒绝或发生错误')))
                elif frame.type==MessageType.BUSY and self._matches(frame.transfer_id,'发送'):
                    if self.current.state==AppState.OFFERING: self._terminate(AppState.FAILED,'对端正在处理其他任务')
                    elif self._sender and parse_json(frame.payload).get('reason')=='verifying': self._sender['verifying']=True
            except (ValueError,KeyError,TypeError,OverflowError) as exc:
                logging.warning('任务消息无效: %s',exc)
            except Exception as exc:
                logging.exception('任务处理失败')
                if self._matches(frame.transfer_id): self._terminate(AppState.FAILED,str(exc),notify_peer=True)
    def _validate_offer(self,offer):
        offer=dict(offer); offer['name']=safe_filename(offer['name'])
        size,chunk,digest=offer['size'],offer['chunk_size'],offer['sha256']
        if type(chunk) is not int or not 1<=chunk<=min(self.engine.chunk_size,MAX_FRAME_SIZE-24): raise ValueError('数据块大小无效')
        if type(size) is not int or not 0<=size<=chunk*0x100000000: raise ValueError('文件长度无效')
        if not isinstance(digest,str) or len(digest)!=64 or any(c not in '0123456789abcdef' for c in digest): raise ValueError('SHA-256 无效')
        return offer
    def _accept_offer(self,frame):
        tid=frame.transfer_id
        is_text=frame.type==MessageType.TEXT_OFFER
        if not tid: return
        if tid in self._cancelled_ids:
            self.engine.send_control(MessageType.CANCEL,{'reason':'任务已结束'},tid); return
        if tid in self._results:
            self.engine.send_control(MessageType.RESULT,self._results[tid],tid); return
        if self._matches(tid,'接收') and self._receiver:
            r=self._receiver
            if (r.get('kind')=='text')==is_text: self._send_accept(r)
            return
        if self._active(): self.engine.send_control(MessageType.BUSY,{'reason':'busy'},tid); return
        stream=None
        try:
            offer=self._validate_offer(parse_json(frame.payload)); name=offer['name']
            if is_text:
                if offer['size']>MAX_TEXT_BYTES: raise ValueError('文字超过 1 MiB UTF-8')
                info=ResumeInfo('文字',offer['size'],offer['sha256'],offer['chunk_size'])
                r={'tid':tid,'offer':offer,'info':info,'data':bytearray(),'kind':'text','buffer':{},'cancel':threading.Event(),'accept_seq':0,'last_activity':time.monotonic()}
                self._receiver=r; self._sender=None
                self.current=TransferProgress(tid,'文字',offer['size'],'接收',AppState.RECEIVING,kind='text'); self._notify(True)
                self._send_accept(r); return
            self.receive_dir.mkdir(parents=True,exist_ok=True)
            target=self._unique_target(name,offer); part=Path(str(target)+'.part'); store=ResumeStore(part); info=store.load(offer)
            if info is None:
                info=ResumeInfo(name,offer['size'],offer['sha256'],offer['chunk_size'])
                with part.open('wb') as f: f.flush(); os.fsync(f.fileno())
                store.save(info)
            stream=part.open('ab')
            r={'tid':tid,'offer':offer,'target':target,'part':part,'store':store,'info':info,'stream':stream,'buffer':{},'last_save':time.monotonic(),'saved_bytes':info.received_bytes,'cancel':threading.Event(),'accept_seq':info.next_seq,'last_activity':time.monotonic()}
            self._receiver=r; self._sender=None
            self.current=TransferProgress(tid,name,offer['size'],'接收',AppState.RECEIVING,info.received_bytes); self._notify(True)
            self._send_accept(r)
        except Exception as exc:
            if stream and not stream.closed: stream.close()
            if self._matches(tid): self._terminate(AppState.FAILED,str(exc))
            self.engine.send_control(MessageType.FILE_REJECT,{'reason':str(exc)},tid)
    def _unique_target(self,name,offer=None):
        target=self.receive_dir/name
        for i in range(10000):
            candidate=target if i==0 else target.with_name(f'{target.stem} ({i}){target.suffix}')
            if candidate.exists(): continue
            store=ResumeStore(Path(str(candidate)+'.part'))
            if offer is None:
                if not store.part.exists() and not store.meta.exists(): return candidate
            elif store.matches(offer) or (not store.part.exists() and not store.meta.exists()): return candidate
        raise OSError('无法生成不重复的文件名')
    def _send_accept(self,r):
        self.engine.send_control(MessageType.FILE_ACCEPT,{'resume_seq':r['accept_seq'],'chunk_size':r['offer']['chunk_size'],'window_size':self.engine.window_size},r['tid'])
    def _start_sender(self,frame):
        if not self._matches(frame.transfer_id,'发送') or self.current.state!=AppState.OFFERING: return
        s=self._sender
        if not s or s['thread'] is not None: return
        reply=parse_json(frame.payload); chunk=s['offer']['chunk_size']; size=s['offer']['size']
        seq=reply.get('resume_seq',0); window=reply.get('window_size',self.engine.window_size)
        if type(seq) is not int or not 0<=seq<=(size+chunk-1)//chunk or reply.get('chunk_size',chunk)!=chunk or type(window) is not int or not 1<=window<=32 or (s.get('kind')=='text' and seq!=0):
            self._terminate(AppState.FAILED,'对端断点或窗口参数无效',notify_peer=True); return
        s['window']=min(window,self.engine.window_size); self.current.state=AppState.SENDING
        self.current.initial_bytes=min(seq*chunk,size); self.current.samples=[(time.monotonic(),self.current.initial_bytes)]; self.current.record_transfer(self.current.initial_bytes); self._notify(True)
        s['thread']=threading.Thread(target=self._send_loop,args=(s,seq),daemon=True)
        s['thread'].start(); s['accepted'].set()
    def _send_loop(self,s,resume_seq):
        item=s['file']; tid=s['tid']; chunk=s['offer']['chunk_size']; cancel=s['cancel']
        size=s['offer']['size']; digest=s['offer']['sha256']
        try:
            with (io.BytesIO(s['data']) if s.get('kind')=='text' else item.path.open('rb')) as stream:
                stream.seek(min(resume_seq*chunk,size)); seq=resume_seq
                while not cancel.is_set():
                    data=stream.read(chunk)
                    if not data: break
                    if not self.engine.wait_window(tid,s['window'],cancel): return
                    if not self.engine.send(Frame(MessageType.DATA,tid,seq,0,data,FrameFlags.ACK_REQUIRED),track=True): return
                    seq+=1
                if not self.engine.wait_drained(tid,cancel): return
            if cancel.is_set(): return
            # Large-file hash verification may exceed the original 16 s deadline.
            deadline=time.monotonic()+max(16,60+size/(8*1024*1024))
            while time.monotonic()<deadline and not cancel.is_set():
                with self._lock:
                    if not self._matches(tid,'发送'): return
                    s['finish_sent']=True
                    self.engine.send_control(MessageType.FINISH,{'sha256':digest},tid)
                if s['result'].wait(2): return
            if not cancel.is_set(): self._fail_context(s,'对端未返回校验结果')
        except Exception as exc: self._fail_context(s,f'发送失败：{exc}')
        finally:
            self._cleanup_file(item)
            if s.get("kind")=="text": s.pop("data",None)
    def _sender_ack(self,frame):
        if not self._matches(frame.transfer_id,'发送') or self.current.state!=AppState.SENDING: return
        value=min((frame.ack+1)*self._sender['offer']['chunk_size'],self.current.size)
        if value>self.current.transferred: self.current.record_transfer(value); self._notify()
    def _checkpoint(self,r):
        stream=r['stream']
        if not stream.closed:
            stream.flush(); os.fsync(stream.fileno()); r['store'].save(r['info'])
            r['saved_bytes']=r['info'].received_bytes; r['last_save']=time.monotonic()
    def _receive_data(self,frame):
        if not self._matches(frame.transfer_id,'接收') or self.current.state!=AppState.RECEIVING: return
        r=self._receiver; info=r['info']; seq=frame.seq; chunk=info.chunk_size
        expected=min(chunk,info.size-seq*chunk)
        if expected<=0 or len(frame.payload)!=expected: return
        r["last_activity"]=time.monotonic()
        if seq>=info.next_seq and seq<info.next_seq+self.engine.window_size:
            r['buffer'].setdefault(seq,frame.payload)
            while info.next_seq in r['buffer']:
                data=r['buffer'].pop(info.next_seq)
                if r.get('kind')=='text': r['data'].extend(data)
                elif r['stream'].write(data)!=len(data): raise OSError('文件写入不完整')
                info.next_seq+=1; info.received_bytes+=len(data)
            if info.received_bytes>self.current.transferred:
                self.current.record_transfer(info.received_bytes); self._notify()
        if r.get('kind')!='text' and (info.received_bytes-r['saved_bytes']>=1024*1024 or time.monotonic()-r['last_save']>=2): self._checkpoint(r)
        if info.next_seq>0: self.engine.send(Frame(MessageType.ACK,frame.transfer_id,ack=info.next_seq-1))
    def _finish_receive(self,frame):
        tid=frame.transfer_id
        if tid in self._results:
            self.engine.send_control(MessageType.RESULT,self._results[tid],tid); return
        if not self._matches(tid,'接收'): return
        r=self._receiver
        if self.current.state==AppState.VERIFYING:
            self.engine.send_control(MessageType.BUSY,{'reason':'verifying'},tid); return
        if self.current.state!=AppState.RECEIVING: return
        if r['info'].received_bytes!=r['info'].size or parse_json(frame.payload).get('sha256')!=r['info'].sha256:
            self._terminate(AppState.FAILED,'数据未接收完整或 FINISH 校验参数不匹配',notify_peer=True); return
        if r.get('kind')=='text':
            self._finish_text(r); return
        self._checkpoint(r); r['stream'].close(); self.current.state=AppState.VERIFYING; self._notify(True)
        threading.Thread(target=self._verify,args=(r,),daemon=True).start()
    def _finish_text(self,r):
        # Bounded to 1 MiB; no temporary file or resume metadata is created.
        info=r['info']; data=r['data']; digest=hashlib.sha256(data).hexdigest(); actual=len(data)
        success=digest==info.sha256 and actual==info.size; reason='' if success else 'sha256_mismatch'
        text=None
        if success:
            try: text=data.decode('utf-8',errors='strict')
            except UnicodeDecodeError: success=False; reason='invalid_utf8'
        data.clear(); r['buffer'].clear()
        self.current.state=AppState.COMPLETED if success else AppState.FAILED
        self.current.error='' if success else '文字校验失败：'+reason
        result={'success':success,'reason':reason,'actual_size':actual,'expected_size':info.size,'actual_sha256':digest}
        self._remember(self._results,r['tid'],result)
        if success:
            try: self.text_callback(text)
            except Exception: logging.exception('文字显示回调失败')
        self._notify(True); self.engine.retire_transfer(r['tid']); self._send_result_burst(result,r['tid'])
    def _verify(self,r):
        tid=r['tid']; info=r['info']
        try:
            digest=file_sha256(r['part'],r['cancel']); actual=r['part'].stat().st_size
            with self._lock:
                if r['cancel'].is_set() or not self._matches(tid,'接收') or self._receiver is not r: return
                success=digest==info.sha256 and actual==info.size
                if success:
                    target=r['target']
                    if target.exists(): target=self._unique_target(info.name)
                    # Windows rename fails rather than overwriting an existing destination.
                    if os.name=='nt': r['part'].rename(target)
                    else:
                        os.link(r['part'],target); r['part'].unlink()
                    r['store'].clear(); self.current.state=AppState.COMPLETED
                else:
                    # A corrupt completed partial must not be offered as a valid resume point.
                    r['store'].clear(); r['part'].unlink(missing_ok=True)
                    self.current.state=AppState.FAILED; self.current.error='SHA-256 校验失败'
                result={'success':success,'reason':'' if success else 'sha256_mismatch','actual_size':actual,'expected_size':info.size,'actual_sha256':digest}
                self._remember(self._results,tid,result); self._notify(True)
                self.engine.retire_transfer(tid)
                self._send_result_burst(result,tid)
        except PreparationCancelled: pass
        except Exception as exc: self._fail_context(r,f'文件校验或保存失败：{exc}')
    def _send_result_burst(self,result,tid):
        def work():
            for _ in range(3):
                with self._lock:
                    if self._closed: return
                    try: self.engine.send_control(MessageType.RESULT,result,tid)
                    except (ConnectionError,OSError): return
                time.sleep(.15)
        threading.Thread(target=work,daemon=True).start()
    def _finish_sender(self,frame):
        if not self._matches(frame.transfer_id,'发送') or self.current.state!=AppState.SENDING: return
        s=self._sender; result=parse_json(frame.payload)
        if not s.get('finish_sent') or type(result.get('success')) is not bool: return
        if result['success'] and (self.current.transferred!=self.current.size or result.get('actual_sha256',s['offer']['sha256'])!=s['offer']['sha256']): return
        self.current.state=AppState.COMPLETED if result['success'] else AppState.FAILED
        self.current.error=str(result.get('reason','')); s['result'].set(); self.engine.retire_transfer(frame.transfer_id); self._notify(True)
    def cancel(self):
        with self._lock:
            if self._active(): self._terminate(AppState.CANCELLED,'用户取消',notify_peer=True)
    def shutdown(self,reason='连接已断开',notify_peer=False):
        sent=threading.Event()
        with self._lock:
            if self._closed: return
            self._closed=True
            if self._active():
                tid=self.current.transfer_id
                self._terminate(AppState.PAUSED_RECONNECT,reason)
                if notify_peer:
                    try:self.engine.send_control(MessageType.CANCEL,{'reason':reason},tid,on_sent=sent.set)
                    except (ConnectionError,OSError):sent.set()
                else:sent.set()
            else:sent.set()
        # Best effort only; cable loss may make the remote unreachable.
        sent.wait(1.5)
    def _terminate(self,state,reason,notify_peer=False):
        if not self._active(): return
        tid=self.current.transfer_id
        self._remember(self._cancelled_ids,tid)
        if self._sender:
            for key in ('cancel','accepted','result'): self._sender[key].set()
            if self._sender.get('kind')=='text' and self._sender['thread'] is None: self._sender.pop('data',None)
        if self._receiver:
            r=self._receiver; r['cancel'].set()
            if r.get('kind')=='text': r['data'].clear(); r['buffer'].clear()
            else:
                try: self._checkpoint(r)
                except Exception: logging.exception('保存接收断点失败')
                finally:
                    try: r['stream'].close()
                    except OSError: logging.exception('关闭接收文件失败')
                    r['buffer'].clear()
        try:self.engine.cancel_transfer(tid)
        except Exception:logging.exception('清理发送队列失败')
        if notify_peer:
            try: self.engine.send_control(MessageType.ERROR if state==AppState.FAILED else MessageType.CANCEL,{'reason':reason},tid)
            except (ConnectionError,OSError): pass
        self.current.state=state; self.current.error=reason; self._notify(True)
    def _fail_context(self,ctx,reason):
        with self._lock:
            if self._matches(ctx['tid']) and (ctx is self._sender or ctx is self._receiver):
                self._terminate(AppState.FAILED,reason,notify_peer=True)
    @staticmethod
    def _cleanup_file(item):
        if item and item.temporary:
            try: item.path.unlink(missing_ok=True)
            except OSError: logging.warning('无法清理发送快照: %s',item.path)
    def _notify(self,force=False):
        now=time.monotonic()
        if force or now-self._last_notify>=.1:
            self._last_notify=now; self.progress_callback(deepcopy(self.current))
