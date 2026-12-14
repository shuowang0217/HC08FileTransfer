from pathlib import Path
import hashlib
import os
import tempfile
import zipfile
from app.models import PreparedFile

ARCHIVES={'.zip','.rar','.7z','.gz','.bz2','.xz'}
BLOCK=1024*1024

class PreparationCancelled(Exception): pass

def check_cancel(cancel):
    if cancel is not None and cancel.is_set(): raise PreparationCancelled('任务已取消')

def hash_file(path, cancel=None):
    digest=hashlib.sha256()
    with Path(path).open('rb') as stream:
        while True:
            check_cancel(cancel)
            block=stream.read(BLOCK)
            if not block: break
            digest.update(block)
    check_cancel(cancel)
    return digest.hexdigest()

def prepare(path: Path, cancel=None) -> PreparedFile:
    path=Path(path)
    check_cancel(cancel)
    folder=path.is_dir()
    display=path.name+'.zip' if folder else path.name
    fd,temp_name=tempfile.mkstemp(prefix='hc08_',suffix='.zip' if folder else path.suffix)
    os.close(fd)
    target=Path(temp_name)
    try:
        if folder:
            # 顺序固定、沿用源文件时间戳，使未改变的目录重新打包时可以续传。
            with zipfile.ZipFile(target,'w',zipfile.ZIP_DEFLATED,allowZip64=True) as zf:
                for item in sorted(path.rglob('*')):
                    check_cancel(cancel)
                    if not item.is_file(): continue
                    info=zipfile.ZipInfo.from_file(item,item.relative_to(path.parent),strict_timestamps=False)
                    info.compress_type=zipfile.ZIP_DEFLATED
                    with item.open('rb') as src,zf.open(info,'w',force_zip64=info.file_size>=zipfile.ZIP64_LIMIT) as dst:
                        while block:=src.read(BLOCK):
                            check_cancel(cancel); dst.write(block)
            digest=hash_file(target,cancel)
        else:
            # 一次流式遍历同时复制和计算哈希，避免再次完整读取快照。
            h=hashlib.sha256()
            with path.open('rb') as src,target.open('wb') as dst:
                before=os.fstat(src.fileno())
                while block:=src.read(BLOCK):
                    check_cancel(cancel); dst.write(block); h.update(block)
                after=os.fstat(src.fileno())
                if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
                    raise OSError('源文件在准备过程中发生变化，请重试')
            digest=h.hexdigest()
        check_cancel(cancel)
        return PreparedFile(target,display,target.stat().st_size,digest,True)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
