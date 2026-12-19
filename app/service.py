"""Durable single-worker queue. Only the NAS owns the IPP submission boundary."""
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import time

from convert import SUPPORTED, convert_file
from printer import Printer, NotSent, Uncertain

ROOT = Path(os.environ.get('HOMEPRINT_ROOT', '/vol1/homeprint'))
DEVICE = os.environ.get('HOMEPRINT_PRINTER_UUID', '').strip() or None
FINAL = ('completed','failed','unknown','duplicate')
LIMIT = 25 * 1024 * 1024


def publish(path, raw):
    tmp = path.parent / ('.' + secrets.token_hex(12))
    with tmp.open('xb') as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def read_file(path, limit):
    if path.is_symlink():
        raise OSError("link")
    flags = os.O_RDONLY | getattr(os,'O_NOFOLLOW',0) | getattr(os,'O_NONBLOCK',0) | getattr(os,'O_BINARY',0)
    with os.fdopen(os.open(path,flags),'rb') as f:
        import stat
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit or info.st_nlink != 1:
            raise ValueError('附件过大或不是普通文件')
        data = f.read(limit+1)
        if len(data) != info.st_size:
            raise ValueError('附件不完整')
        return data


class Queue:
    def __init__(self, root=ROOT, printer=None):
        self.data = root/'data'
        self.bridge = root/'bridge'
        self.files = self.data/'files'
        self.work = self.data/'work'
        self.saved = self.data/'saved'
        for p in [self.files,self.work,self.saved]:
            p.mkdir(exist_ok=True,parents=True)
        self.printer = printer or Printer(
            uri=os.environ.get('HOMEPRINT_PRINTER_URI', 'ipp://192.168.1.100/ipp/print'),
            mac=os.environ.get('HOMEPRINT_PRINTER_MAC', '00:11:22:33:44:55'),
            broadcast=os.environ.get('HOMEPRINT_PRINTER_BROADCAST', '192.168.1.255'),
            uuid=DEVICE,
        )
        self.db = sqlite3.connect(self.data/'jobs.db',timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          PRAGMA journal_mode=WAL;
          PRAGMA synchronous=FULL;
          CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY, ref TEXT UNIQUE, peer TEXT NOT NULL, name TEXT,
            digest TEXT, state TEXT, note TEXT, pages INTEGER, ipp INTEGER,
            created INTEGER, updated INTEGER, duplex INTEGER);
          CREATE TABLE IF NOT EXISTS notices (
            id INTEGER PRIMARY KEY, peer TEXT, text TEXT, created INTEGER, delivered INTEGER DEFAULT 0);
          CREATE TABLE IF NOT EXISTS events (ref TEXT PRIMARY KEY, created INTEGER);
          CREATE TABLE IF NOT EXISTS prefs (peer TEXT PRIMARY KEY, duplex INTEGER, expires INTEGER);
          CREATE TABLE IF NOT EXISTS save_next (peer TEXT PRIMARY KEY, created INTEGER);
        """)
        self.migrate_copies()
        for r in self.db.execute("SELECT * FROM jobs WHERE state='sending'").fetchall():
            self.change(r,'unknown','提交期间服务重启，请核对出纸情况，未自动重发。')
        for d in self.work.glob('job-*'):
            if d.is_dir() and not d.is_symlink():
                shutil.rmtree(d)
        self.purge()

    def migrate_copies(self):
        # One durable row per document. Only a confirmed IPP completion advances finished.
        columns={r[1] for r in self.db.execute('PRAGMA table_info(jobs)')}
        if 'target' in columns:
            return
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            for name,default in (('target',1),('finished',0),('batch',0),('latest',0)):
                self.db.execute(f'ALTER TABLE jobs ADD COLUMN {name} INTEGER NOT NULL DEFAULT {default}')
            self.db.execute("UPDATE jobs SET finished=1 WHERE state='completed'")
            self.db.execute("UPDATE jobs SET batch=1 WHERE state IN ('sending','printing')")
            self.db.execute("""UPDATE jobs SET latest=1 WHERE peer!='' AND id IN
                             (SELECT max(id) FROM jobs GROUP BY peer)
                             AND state IN ('queued','printing','completed')""")
            self.db.execute("CREATE UNIQUE INDEX latest_by_sender ON jobs(peer) WHERE latest=1")

    def job(self, key):
        return self.db.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()

    def notify(self, peer, body):
        if peer:
            self.db.execute("INSERT INTO notices(peer,text,created) VALUES(?,?,?)",
                            (peer,body,int(time.time())))

    def change(self, r, state, note, ipp=None, pages=None, tell=True):
        with self.db:
            self.db.execute("""UPDATE jobs SET state=?, note=?, updated=?,
                            ipp=COALESCE(?,ipp),pages=COALESCE(?,pages) WHERE id=?""",
                            (state,note,int(time.time()),ipp,pages,r['id']))
            if tell:
                self.notify(r['peer'],f"#{r['id']:04d} {r['name']}\n{note}")
        if state in FINAL and not (state=='completed' and self.job(r['id'])['latest']):
            self.source(r).unlink(missing_ok=True)

    def source(self,r):
        return self.files/(r['ref']+Path(r['name']).suffix.lower())

    def submit_local(self, path):
        raw = read_file(path,LIMIT)
        return self.accept(secrets.token_hex(16),'',path.name,raw)

    def copies(self,peer,cmd):
        if not re.fullmatch(r'[0-9０-９]{1,2}',cmd) or not 1<=int(cmd)<=99:
            self.notify(peer,'请输入 1 到 99 的整数作为总份数。本次未更改。')
            return
        n=int(cmd)
        row=self.db.execute('SELECT * FROM jobs WHERE peer=? AND latest=1',(peer,)).fetchone()
        if not row:
            self.notify(peer,'没有可补印的文件。请先发文件，再单独发送总份数。')
            return
        label=f"#{row['id']:04d} {row['name']}\n"
        if row['state'] not in ('queued','printing','completed'):
            self.notify(peer,label+'上次打印失败或结果不明确。请核对出纸情况，未追加。')
            return
        if not self.source(row).is_file():
            self.notify(peer,label+'补印文件已不可用，请重新发文件。')
            return
        total=row['target']
        if n<=total:
            self.notify(peer,label+f'当前总份数为 {total} 份，没有追加。')
            return
        committed=row['finished']+row['batch']
        note=f'目标共 {n} 份。'
        if row['state']=='printing':
            note+=f'已提交 {committed} 份，确认完成后再补 {n-committed} 份。'
        elif row['finished']:
            note+=f"已完成 {row['finished']} 份，将补印 {n-row['finished']} 份。"
        else:
            note+=f'将一次提交 {n} 份。'
        self.db.execute("""UPDATE jobs SET target=?, note=?,
                         updated=CASE WHEN state='completed' THEN ? ELSE updated END,
                         state=CASE WHEN state='completed' THEN 'queued' ELSE state END
                         WHERE id=?""",(n,note,int(time.time()),row['id']))
        self.notify(peer,label+note)

    def command(self,peer,cmd):
        if re.fullmatch(r'[0-9０-９]+',cmd):
            self.copies(peer,cmd)
        elif cmd=='清除补印':
            self.db.execute('UPDATE jobs SET latest=0 WHERE peer=? AND latest=1',(peer,))
            self.notify(peer,'已取消最近文件的补印资格。已排队的任务仍会执行。')
        elif cmd in ('只存','只保存'):
            self.db.execute('REPLACE INTO save_next VALUES(?,?)',(peer,int(time.time())))
            self.notify(peer,'下一份支持的文件或照片只存到 NAS，不打印。可在电脑端管理器取回，保留 24 小时。发「取消只存」可取消。')
        elif cmd == '取消只存':
            self.db.execute('DELETE FROM save_next WHERE peer=?',(peer,))
            self.notify(peer,'已取消只存。以后发来的新文件会直接打印。')
        elif cmd == '双面':
            self.db.execute('REPLACE INTO prefs VALUES(?,1,?)',(peer,int(time.time())+600))
            self.notify(peer,'下一份文件将使用双面长边打印，10 分钟内有效。')
        elif cmd == '单面':
            self.db.execute('DELETE FROM prefs WHERE peer=?',(peer,))
            self.notify(peer,'已恢复单面打印。')
        elif cmd in ('状态','记录'):
            rows = self.db.execute('SELECT * FROM jobs WHERE peer=? ORDER BY id DESC LIMIT 4',(peer,))
            self.notify(peer,'\n'.join(f"#{r['id']:04d} {r['name']} · {r['note']}" for r in rows) or '还没有打印记录。')
        elif cmd == '帮助':
            self.notify(peer,'发照片、PDF 或 Office 文件立即打印 1 份。发文件后单独发数字 1–99 表示总份数，例 10 表示共 10 份。重复数字不会多打。发「清除补印」可清除最近文件。默认 A4 黑白单面，限 25 MiB、30 页。「双面」设置下一份，「状态」查记录，「只存」并等回执后传下一份到 NAS。')

    def accept(self, ref, peer, name, raw, error='', cmd=''):
        if not re.fullmatch('[0-9a-f]{32}',ref) or not isinstance(peer,str) or len(peer)>160:
            raise ValueError('invalid event')
        if self.db.execute('SELECT 1 FROM events WHERE ref=?',(ref,)).fetchone():
            return
        now = int(time.time())
        with self.db:
            self.db.execute('INSERT INTO events VALUES (?,?)',(ref,now))
            if cmd:
                self.command(peer,cmd)
                return
            name = re.sub(r'[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069/\\]','_',name).strip()[-90:] or '附件'
            ext = Path(name).suffix.lower()
            digest = hashlib.sha256(raw).hexdigest()
            prior = self.db.execute("""SELECT id,latest FROM jobs WHERE digest=? AND peer=? AND created>?
                                  AND state IN ('queued','sending','printing','completed','unknown') ORDER BY id DESC LIMIT 1""",
                                  (digest,peer,now-120)).fetchone()
            duplex = bool(self.db.execute('SELECT 1 FROM prefs WHERE peer=? AND expires>?',(peer,now)).fetchone())
            store = bool(self.db.execute('SELECT 1 FROM save_next WHERE peer=?',(peer,)).fetchone())
            state,note = 'queued','已收到，正在准备打印。'
            if error or not 0 < len(raw) <= LIMIT or ext not in SUPPORTED:
                state,note = 'failed','未打印。'+(error[:110] or '请发送 25 MiB 内的照片、PDF 或 Office 文件。')
            elif store:
                if sum(p.stat().st_size for p in self.saved.iterdir())+len(raw)>512*1024*1024:
                    state,note='failed','暂存空间不足，未打印。请稍后再试。'
                else:
                    publish(self.saved/ref,raw)
                    self.db.execute('DELETE FROM save_next WHERE peer=?',(peer,))
                    state,note='saved','已存到 NAS，未打印。请在 24 小时内取回。下一份恢复打印。'
            elif prior:
                state,note = 'duplicate',f"与 #{prior[0]:04d} 内容相同，2 分钟内已防重未重复打印。如需加印，请直接发送总份数数字（如 2）。"
            else:
                self.db.execute('DELETE FROM prefs WHERE peer=?',(peer,))
                publish(self.files/(ref+ext),raw)
                if duplex:
                    note = '已收到，正在准备双面打印。'
            job_id = self.db.execute("""INSERT INTO jobs(ref,peer,name,digest,state,note,created,updated,duplex)
                      VALUES(?,?,?,?,?,?,?,?,?)""",(ref,peer,name,digest,state,note,now,now,int(duplex))).lastrowid
            if peer and not (state=='duplicate' and prior['latest']):
                self.db.execute('UPDATE jobs SET latest=0 WHERE peer=? AND latest=1',(peer,))
                if state=='queued':
                    self.db.execute('UPDATE jobs SET latest=1 WHERE id=?',(job_id,))
            self.notify(peer,f'#{job_id:04d} {name}\n{note}')
            return job_id

    def exchange(self):
        for item in sorted(self.bridge.glob('in-*.json'),key=lambda p:p.stat().st_mtime_ns)[:30]:
            ref = item.stem[3:]
            if not re.fullmatch('[0-9a-f]{32}',ref):
                continue
            payload = item.with_suffix('.bin')
            try:
                msg = json.loads(read_file(item,8192))
                peer = msg['peer']
                if not peer:
                    raise ValueError('empty peer')
                raw = read_file(payload,LIMIT) if payload.exists() else b''
                self.accept(ref,peer,msg.get('name',''),raw,msg.get('error',''),msg.get('cmd',''))
            except (KeyError,TypeError,ValueError,AttributeError,FileNotFoundError) as exc:
                logging.warning('invalid incoming event: %s',type(exc).__name__)
            except OSError as exc:
                if not item.is_symlink() and not payload.is_symlink():
                    raise
                logging.warning('link rejected')
            item.unlink(missing_ok=True)
            payload.unlink(missing_ok=True)
        with self.db:
            for r in self.db.execute('SELECT * FROM notices WHERE delivered=0 ORDER BY id LIMIT 50').fetchall():
                key = f"out-{r['id']:010d}"
                done = self.bridge/(key+'.ok')
                path = self.bridge/(key+'.json')
                delivered = 1 if done.is_file() else (-1 if time.time()-r['created']>1800 else 0)
                if delivered:
                    self.db.execute('UPDATE notices SET delivered=? WHERE id=?',(delivered,r['id']))
                    path.unlink(missing_ok=True)
                elif not path.exists():
                    publish(path,json.dumps(dict(r),ensure_ascii=False).encode())
        for done in self.bridge.glob('out-*.ok'):
            if time.time()-done.stat().st_mtime > 3600:
                done.unlink(missing_ok=True)

    def step(self):
        r = self.db.execute("""SELECT * FROM jobs WHERE state IN ('queued','printing')
                                ORDER BY state='printing' DESC,id LIMIT 1""").fetchone()
        if not r:
            return False
        title = "HP-"+r['ref'][:16]+(f"-{r['finished']}" if r['finished'] else '')
        if r['state']=='printing':
            try:
                state,note = self.printer.status(r['ipp'],title)
            except Exception:
                state,note = 'unknown','暂时无法查询打印机'
            if state=='completed':
                finished=r['finished']+r['batch']
                remains=r['target']-finished
                if not r['batch'] or remains<0:
                    self.change(r,'unknown','份数无法核对，请检查出纸情况。')
                    return True
                note+=f" · 共 {finished} 份，每份 {r['pages']} 页"
                if remains:
                    note=f"已完成 {finished} 份，准备补印 {remains} 份。"
                with self.db:
                    self.db.execute("""UPDATE jobs SET finished=?,batch=0,state=?,note=?,updated=?
                                       WHERE id=?""",(finished,'queued' if remains else 'completed',
                                       note,int(time.time()),r['id']))
                    if not remains:
                        self.notify(r['peer'],f"#{r['id']:04d} {r['name']}\n{note}")
                if not remains and not r['latest']:
                    self.source(r).unlink(missing_ok=True)
            elif state=='failed':
                self.change(r,'failed',note)
            elif time.time()-r['updated']>max(600,60+6*(r['pages'] or 1)*r['batch']):
                self.change(r,'unknown','暂时无法确认是否完成，请核对出纸情况，未自动重发。')
            return True
        if time.time()-r['updated']>1200:
            self.change(r,'failed','等待超过 20 分钟，已停止，请重新发送。')
            return True
        try:
            with tempfile.TemporaryDirectory(dir=self.work,prefix='job-') as tmp:
                if r['finished'] and hashlib.sha256(read_file(self.source(r),LIMIT)).hexdigest()!=r['digest']:
                    raise ValueError('补印文件校验失败，请重新发送。')
                pdf,pages = convert_file(self.source(r),Path(tmp))
                def reserve():
                    # No grace period. Drain only events already published before
                    # constructing Print-Job, after conversion and wake-up.
                    self.exchange()
                    with self.db:
                        cur=self.job(r['id'])
                        batch=cur['target']-cur['finished']
                        if cur['state']!='queued' or cur['batch'] or not 1<=batch<=99:
                            raise ValueError('任务状态已改变，未提交。')
                        self.db.execute("""UPDATE jobs SET state='sending',batch=?,pages=?,updated=?,note=?
                                           WHERE id=?""",(batch,pages,int(time.time()),
                                           f'正在提交 {batch} 份。',r['id']))
                    return batch
                job = self.printer.submit(pdf,title,bool(r['duplex']),copies=reserve)
                batch=self.job(r['id'])['batch']
                if not batch:
                    raise Uncertain('设备提交份数不明确，请核对出纸情况。')
                self.change(r,'printing',f'打印机已接收 {batch} 份，每份 {pages} 页。',ipp=job,tell=False)
        except NotSent as exc:
            self.change(r,'failed',f'打印失败。{exc}')
        except Uncertain as exc:
            self.change(r,'unknown',str(exc))
        except Exception as exc:
            logging.error('job %s: %s',r['id'],type(exc).__name__)
            if self.job(r['id'])['state'] == 'sending':
                self.change(r,'unknown','提交结果未知，请核对出纸情况，未自动重发。')
            elif self.job(r['id'])['state']=='queued':
                self.change(r,'failed','打印失败。'+(str(exc)[:120] if isinstance(exc,ValueError) else '文件处理异常。'))
        return True

    def purge(self):
        cutoff=int(time.time())-7*86400
        with self.db:
            self.db.execute("UPDATE jobs SET state='expired',note='暂存已到期，未打印。' WHERE state='saved' AND created<=?",(int(time.time())-86400,))
            for table in ('events','notices'):
                self.db.execute(f'DELETE FROM {table} WHERE created<?',(cutoff,))
            self.db.execute("""DELETE FROM jobs WHERE latest=0 AND updated<?
                               AND state NOT IN ('queued','sending','printing')""",(cutoff,))
            self.db.execute('DELETE FROM prefs WHERE expires<?',(int(time.time()),))
        for f in self.files.iterdir():
            row=self.db.execute('SELECT state,latest FROM jobs WHERE ref=?',(f.stem,)).fetchone()
            if not row or (row[0] in FINAL and not (row[0]=='completed' and row[1])):
                f.unlink(missing_ok=True)
        for f in self.saved.iterdir():
            if not self.db.execute("SELECT 1 FROM jobs WHERE ref=? AND state='saved'",(f.name,)).fetchone():
                f.unlink(missing_ok=True)

    def loop(self):
        last=0
        while True:
            self.exchange()
            if time.time()-last>60:
                self.purge()
                last=time.time()
            busy=self.step()
            self.exchange()
            time.sleep(1 if busy else 1.5)


if __name__=='__main__':
    import fcntl
    os.umask(0o077)
    if len(sys.argv)>1 and sys.argv[1]=='status':
        db=sqlite3.connect(f'file:{ROOT}/data/jobs.db?mode=ro',uri=True)
        for row in db.execute("SELECT id,datetime(created,'unixepoch','localtime'),state,pages,ipp,note FROM jobs ORDER BY id DESC LIMIT 12"):
            print(*row)
    else:
        lock=(ROOT/'data/daemon.lock').open('a')
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        Queue().loop()
