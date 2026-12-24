"""GitHub Actions. Updates existing, user-owned Google Drive files by id."""
import hashlib, os, re, sys, tempfile
from pathlib import Path
from urllib.parse import urlsplit
import requests
import finance2_options as core

BASE='https://www.googleapis.com/drive/v3/files'
UPLOAD='https://www.googleapis.com/upload/drive/v3/files/'
FIELDS='id,name,version,size,md5Checksum,sha256Checksum,parents,mimeType,trashed,capabilities(canEdit,canDownload,canModifyContent)'
FOLDER='application/vnd.google-apps.folder'

def safe_id(value):
    if not re.fullmatch(r'[a-zA-Z0-9_-]{5,200}',value or ''):
        raise ValueError('请设置 FINANCE2_DB_ID 为 db 文件夹 ID，仅填写 ID')
    return value

def assert_same_bytes(path,meta):
    if path.stat().st_size != int(meta['size']):
        raise IOError('文件长度不匹配')
    if meta.get('sha256Checksum'):
        ok=core.digest(path).hex()==meta['sha256Checksum'].lower()
    else:
        h=hashlib.md5(usedforsecurity=False)  # Drive integrity metadata only.
        with path.open('rb') as f:
            for block in iter(lambda:f.read(4*1024*1024),b''):
                h.update(block)
        ok=h.hexdigest()==meta.get('md5Checksum','').lower()
    if not ok: raise IOError('云端文件校验失败')

class Drive:
    def __init__(self,token):
        if not token: raise ValueError('未取得 Drive 临时访问令牌')
        self.http=requests.Session()
        self.http.headers['Authorization']='Bearer '+token

    def request(self,method,url,**kwargs):
        parsed=urlsplit(url)
        if parsed.scheme!='https' or parsed.netloc not in {'www.googleapis.com','content.googleapis.com','drive.googleapis.com'}:
            raise ValueError('Google API 返回了意外的上传地址')
        try:
            r=self.http.request(method,url,allow_redirects=False,timeout=(20,360),**kwargs)
        except requests.RequestException as exc:
            raise RuntimeError('Drive 连接中断，请先核对云端版本，再手动重跑') from None
        if r.status_code not in (200,201):
            http_status=r.status_code
            r.close()
            raise RuntimeError(f'Drive HTTP {http_status}，检查授权、文件权限、配额和网络')
        return r

    def info(self,fid):
        with self.request('GET',BASE+'/'+safe_id(fid),params={'fields':FIELDS}) as response:
            return response.json()

    def find_child(self,parent,name):
        if not re.fullmatch(r'[A-Z0-9.-]+(?:\.db)?',name): raise ValueError('名称错误')
        q=f"'{safe_id(parent)}' in parents and name = '{name}' and trashed = false"
        files=[]
        params={'q':q,'spaces':'drive','fields':f'nextPageToken,files({FIELDS})','pageSize':100}
        while True:
            with self.request('GET',BASE,params=params) as response: data=response.json()
            files.extend(data.get('files',[]))
            if not data.get('nextPageToken'): break
            params['pageToken']=data['nextPageToken']
        if len(files)!=1: raise RuntimeError('应有且仅有一个 '+name+'，请检查共享、重名或预建年度库')
        return files[0]

    def year_folder(self,dbid,year):
        parent=self.info(dbid)
        if parent['name'].lower()!='db' or parent['mimeType']!=FOLDER or parent.get('trashed'):
            raise RuntimeError('请使用 Finance2/db 的文件夹 ID')
        item=self.find_child(dbid,year)
        if item['mimeType']!=FOLDER: raise ValueError('年份对应的项目并非文件夹')
        return safe_id(item['id'])

    def download(self,meta,path):
        caps=meta.get('capabilities',{})
        if (meta['mimeType'].startswith('application/vnd.google-apps.') or
           not caps.get('canModifyContent') or not caps.get('canDownload')):
            raise PermissionError('请检查是否为实际的 .db 文件，且对服务账号开放编辑与下载权限')
        with self.request('GET',BASE+'/'+safe_id(meta['id']),params={'alt':'media'},stream=True) as r:
            with path.open('xb') as f:
                for block in r.iter_content(2*1024*1024):
                    f.write(block)
        assert_same_bytes(path,meta)

    def replace(self,meta,path):
        fid=safe_id(meta['id'])
        before=self.info(fid)
        if (before.get('trashed') or not before.get('version') or
            any(before.get(k)!=meta.get(k) for k in ('version','name','parents','md5Checksum'))):
            raise RuntimeError('源文件已变化，未回写。请勿同时运行其他下载器')
        kind=meta['mimeType']
        headers={'X-Upload-Content-Type':kind,'X-Upload-Content-Length':str(path.stat().st_size)}
        with self.request('PATCH',UPLOAD+fid,params={'uploadType':'resumable','fields':'id'},headers=headers,json={}) as r:
            target=r.headers['Location']
        with path.open('rb') as f:
            with self.request('PUT',target,headers={'Content-Type':kind},data=f) as r:
                if r.json()['id']!=fid: raise IOError('Drive 上传返回了意外的文件 ID')
        assert_same_bytes(path,self.info(fid))

def run(drive,dbid,mode):
    if mode not in ('check','update'): raise ValueError('请选择 check 或 update')
    day=core.today_et() if mode=='check' else core.scheduled_day()
    if not day: return 0
    year=day[:4]
    parent=drive.year_folder(dbid,year)
    failures=[]
    for tk in core.tickers():
        print('检查',tk,day,flush=True)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base=Path(tmp)
                path=base/year/(tk+'.db')
                path.parent.mkdir()
                meta=drive.find_child(parent,path.name)
                drive.download(meta,path)
                core.verify_existing(path,tk,year)
                if mode=='check':
                    print(tk,'版本、校验值及写入权限检查通过，本次未写入')
                    continue
                s=core.get_complete(tk,day)
                if core.save_complete(s,base):
                    core.verify_existing(path,tk,year)
                    drive.replace(meta,path)
                    print(tk,'Drive 已回读校验',flush=True)
        except requests.RequestException:
            print(tk,'Drive 网络异常，请检查云端文件再重试')
            failures.append(tk)
        except Exception as ex:
            print(tk,'失败',type(ex).__name__,str(ex)[:200],flush=True)
            failures.append(tk)
    if failures:
        print('需要重试或检查的标的',', '.join(failures))
        return 1
    return 0

if __name__=='__main__':
    d=Drive(os.environ.pop('DRIVE_ACCESS_TOKEN',''))
    sys.exit(run(d,safe_id(os.environ.get('FINANCE2_DB_ID','')),os.environ.get('MODE','check')))
