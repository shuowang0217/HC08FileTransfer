from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
import json
import os

@dataclass
class ResumeInfo:
    name:str; size:int; sha256:str; chunk_size:int; next_seq:int=0; received_bytes:int=0; updated_at:str=''

class ResumeStore:
    def __init__(self,part_path:Path):
        self.part=Path(part_path); self.meta=Path(str(part_path)+'.meta.json')
    def save(self,info):
        info.updated_at=datetime.now(timezone.utc).astimezone().isoformat()
        temp=Path(str(self.meta)+'.tmp')
        try:
            with temp.open('w',encoding='utf-8') as stream:
                json.dump(asdict(info),stream,ensure_ascii=False)
                stream.flush(); os.fsync(stream.fileno())
            os.replace(temp,self.meta)
        finally: temp.unlink(missing_ok=True)
    def matches(self,offer):
        if not self.part.is_file() or not self.meta.is_file(): return False
        try:
            raw=json.loads(self.meta.read_text(encoding='utf-8'))
            return all(raw[k]==offer[k] for k in ('name','size','sha256','chunk_size'))
        except (OSError,ValueError,TypeError,KeyError): return False
    def load(self,offer):
        if not self.matches(offer): return None
        try:
            info=ResumeInfo(**json.loads(self.meta.read_text(encoding='utf-8')))
            if type(info.received_bytes) is not int or type(info.next_seq) is not int or info.received_bytes<0 or info.next_seq<0: return None
            actual=self.part.stat().st_size
            valid=min(actual,info.received_bytes,info.size,info.next_seq*info.chunk_size)
            if valid!=info.size: valid=valid//info.chunk_size*info.chunk_size
            if valid!=actual:
                with self.part.open('r+b') as stream:
                    stream.truncate(valid); stream.flush(); os.fsync(stream.fileno())
            info.received_bytes=valid
            info.next_seq=(valid+info.chunk_size-1)//info.chunk_size
            self.save(info)
            return info
        except (OSError,ValueError,TypeError,ZeroDivisionError): return None
    def clear(self): self.meta.unlink(missing_ok=True)
