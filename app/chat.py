"""Read new direct messages only. This process has no printer access or NAS credentials."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import time
import re

BRIDGE=Path('/bridge')
CMDS={'帮助','状态','记录','双面','单面','只存','只保存','取消只存','清除补印'}
UNREAD=re.compile(r'^(.+?) (\d{1,4}) (?:unread message\(s\)|unread messages?|条未读消息)(?: |$)',re.I)
TIME=re.compile(r'^(?:.+\s+)?\d{1,2}:\d{2}(?:\s?[AP]M)?$')


def classify(name):
    lines=name.splitlines()
    head=lines[0].strip() if lines else ''
    if head in ('Image','Photo','图片','[图片]') and not name[len(head):].strip():
        return 'photo'
    if head in ('File','文件') and len(lines)>1 and lines[1].strip():
        return 'file'
    if name.strip() in CMDS or re.fullmatch(r'[0-9０-９]+',name.strip()):
        return 'cmd'
    return ''


def atomic(path,data):
    temp=path.parent/('.'+secrets.token_hex(10))
    with temp.open('xb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    # Some filesystems give two consecutive WeChat events the same coarse mtime.
    # Set it before publishing so the attachment sorts ahead of its count.
    if path.name.startswith('in-') and path.suffix=='.json':
        stamp=time.time_ns()
        os.utime(temp,ns=(stamp,stamp))
    temp.replace(path)


def save(path,data):
    atomic(path,json.dumps(data,ensure_ascii=False).encode())


def load(path):
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding='utf-8'))


def anchor(item):
    return item.id+'-'+hashlib.sha256(item.name.encode()).hexdigest()[:24]


def visible_new(rows,last):
    ids=[anchor(r) for r in rows]
    if not last or last not in ids:
        return []
    pos=len(ids)-1-ids[::-1].index(last)
    return rows[pos+1:]


class Agent:
    def __init__(self,ui,bridge=BRIDGE):
        self.ui=ui
        self.bridge=bridge
        self.pairs=load(bridge/'pair.json')
        self.heads=load(bridge/'last.json')
        self.seen=load(bridge/'seen.json')
        self.current=None
        self.ignored={}
        self.retry={}
        self.last_status=0
        self.last_scan=0
        self.last_error=''
        self.ready=False

    def status(self,mode):
        if time.time()-self.last_status>=12 or not self.ready:
            save(self.bridge/'wechat.json',{'time':int(time.time()),'mode':mode,'error':self.last_error})
            self.last_status=time.time()
            self.ready=True

    def remember(self,peer,row):
        token=self.ui.token(row,peer)
        self.current=token
        if token not in self.pairs:
            self.pairs[token]=[peer,row.id]
            self.pairs=dict(list(self.pairs.items())[-160:])
            save(self.bridge/'pair.json',self.pairs)
        return token

    def take(self,peer,row,item):
        token=self.ui.token(row,peer)
        if self.current!=token or not self.ui.direct(peer):
            raise RuntimeError('会话切换')
        name=item.name
        kind=classify(name)
        if not kind:
            return
        # Qt can keep reporting an unread badge while an already open chat has focus.
        # Make observations of the same bubble idempotent, including across restarts.
        marker=hashlib.sha256((token+'|'+anchor(item)).encode()).hexdigest()
        if marker in self.seen and time.time()-self.seen[marker]<120:
            return
        ref=secrets.token_hex(16)
        desc={'peer':token}
        raw=None
        if kind=='cmd':
            desc['cmd']=name.strip()[:50]
        else:
            photo=kind=='photo'
            desc['name']='微信照片.png' if photo else name.splitlines()[1]
            for attempt in range(3):
                try:
                    if item.name!=name or not self.ui.direct(peer):
                        raise RuntimeError('会话已变化')
                    filename,raw=self.ui.extract(item,photo)
                    if not 0<len(raw)<=25*1024*1024:
                        raise ValueError('附件为空或超过 25 MiB。')
                    desc['name']=filename
                    break
                except (ValueError,OSError,TimeoutError) as exc:
                    raw=None
                    if attempt<2:
                        time.sleep(1.25*(attempt+1))
                    else:
                        desc['error']=str(exc) if isinstance(exc,ValueError) else '未能读取附件，请重新发送。'
        if not self.ui.direct(peer):
            raise RuntimeError('收件前会话变化')
        path=self.bridge/('in-'+ref+'.json')
        if raw is not None:
            atomic(path.with_suffix('.bin'),raw)
        save(path,desc)
        self.seen[marker]=time.time()
        self.seen={k:v for k,v in self.seen.items() if time.time()-v<120}
        save(self.bridge/'seen.json',self.seen)

    def messages(self,peer,row,unread=0):
        token=self.remember(peer,row)
        rows=self.ui.msgs.kids
        if not rows:
            return
        if unread:
            # Unread count excludes datetime separators. Never replay earlier history.
            meaningful=[n for n in rows if not TIME.fullmatch(n.name.strip())]
            new=meaningful[-unread:]
        else:
            new=visible_new(rows,self.heads.get(token))
        for item in new:
            self.take(peer,row,item)
            self.heads[token]=anchor(item)
            save(self.bridge/'last.json',self.heads)
        if self.heads.get(token)!=anchor(rows[-1]):
            self.heads[token]=anchor(rows[-1])
            self.heads={k:v for k,v in self.heads.items() if k in self.pairs}
            save(self.bridge/'last.json',self.heads)

    def scan_active(self):
        if not self.current:
            for n,r in self.ui.controls:
                if r in ('text','entry') and n.name and self.ui.direct(n.name):
                    peer=n.name
                    row=self.ui.unique(peer)
                    if row:
                        self.remember(peer,row)
                    break
        if self.current:
            peer,saved=self.pairs[self.current]
            row=self.ui.unique(peer)
            if row and row.id==saved and self.ui.direct(peer):
                self.messages(peer,row)
            else:
                self.current=None

    def incoming(self):
        for row,text in self.ui.rows():
            m=UNREAD.match(text)
            if not m:
                self.ignored.pop(row.id,None)
                continue
            if self.ignored.get(row.id)==text:
                continue
            peer,count=m[1],int(m[2])
            if not count or peer in ('File Transfer','文件传输助手','Official Accounts','Subscription Accounts','订阅号消息','Weixin Team','微信团队'):
                continue
            if not self.ui.unique(peer):
                self.ignored[row.id]=text
                continue
            if self.current and self.ui.token(row,peer)==self.current and self.ui.direct(peer):
                # scan_active already processed this conversation by its cursor.
                self.ignored[row.id]=text
                continue
            self.current=None
            if self.ui.select(row,peer):
                self.messages(peer,row,count)
            self.ignored[row.id]=text
            return True
        return False

    def reply(self):
        waiting=set()
        for msg in sorted(self.bridge.glob('out-*.json')):
            done=msg.with_suffix('.ok')
            if done.exists():
                continue
            obj=load(msg)
            if not obj or time.time()-obj['created']>1800:
                continue
            key=obj['peer']
            if key not in self.pairs or key in waiting:
                continue
            # A delayed notice must not be overtaken by a later one for this peer.
            waiting.add(key)
            if self.retry.get(msg.name,0)>time.time():
                continue
            peer,saved=self.pairs[key]
            row=self.ui.unique(peer)
            if not row or row.id!=saved or self.ui.token(row,peer)!=key:
                continue
            # Linux Weixin can keep the unread badge on the open chat until
            # the editor gains focus. Use the actual consumed message as proof.
            if UNREAD.match(row.name):
                if self.current!=key or not self.ui.direct(peer):
                    continue
                rows=self.ui.msgs.kids
                if not rows or anchor(rows[-1])!=self.heads.get(key):
                    continue
            if not self.ui.select(row,peer):
                continue
            self.current=key
            body=obj['text']
            recent=self.ui.msgs.kids[-1:]
            if not any(n.name.strip()==body for n in recent):
                self.retry[msg.name]=time.time()+6
                self.ui.send(peer,body)
                recent=self.ui.msgs.kids[-5:]
                if not any(n.name.strip()==body for n in recent):
                    raise RuntimeError('未核实发出结果')
            done.touch()
            self.retry.pop(msg.name,None)
            return True
        return False

    def once(self):
        if time.time()-self.last_scan>20 or not self.ui.chats:
            self.ui.refresh()
            self.last_scan=time.time()
        if not self.ui.chats:
            self.status('login')
            return
        if not (self.bridge/'enabled').exists():
            self.status('paused')
            return
        self.scan_active()
        if not self.incoming():
            self.reply()
        self.status('online')


def run():
    import fcntl
    from wxui import UI
    os.umask(0o077)
    lock=(BRIDGE/'chat.lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    agent=None
    failures=0
    while True:
        try:
            if agent is None:
                agent=Agent(UI())
            agent.once()
            agent.last_error=''
            failures=0
            time.sleep(1.35 if agent.ui.chats else 6)
        except Exception as exc:
            failures+=1
            kind=type(exc).__name__
            if failures==1 or failures%15==0:
                print('微信界面暂不可用',kind,flush=True)
            if agent:
                agent.last_error=kind
                agent.last_scan=0
            if failures>=3:
                save(BRIDGE/'wechat.json',{'time':int(time.time()),'mode':'check','error':kind})
                agent=None
            time.sleep(min(15,failures*2))


if __name__=='__main__':
    run()
