"""Operate the dedicated X11 client through Qt accessibility and ordinary clipboard actions."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlparse, unquote

try:
    import dbus
except ImportError:
    dbus = None

A = 'org.a11y.atspi.'
ROOT = ('org.a11y.atspi.Registry','/org/a11y/atspi/accessible/root')
PROPS = 'org.freedesktop.DBus.Properties'
MAX = 25*1024*1024
CHATS = ('Chats','会话','聊天')
MSGS = ('Messages','消息')
UNREAD = re.compile(r'^(.+?) (\d{1,4}) (?:unread message\(s\)|unread messages?|条未读消息) ',re.I)


def cmd(*args,timeout=5):
    return subprocess.check_output(args,stderr=subprocess.DEVNULL,timeout=timeout)


def xd(*args):
    return cmd('xdotool',*map(str,args))


def clip(mime):
    return cmd('xclip','-selection','clipboard','-t',mime,'-o',timeout=8)


def setclip(text):
    subprocess.run(['xclip','-selection','clipboard','-t','UTF8_STRING','-i'],
                   input=text.encode(),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                   check=True,timeout=3)


def match_attachment_name(disk_name, bubble_text):
    """Match exact filename or WeChat's auto-renamed duplicate suffix like foo(1).pdf."""
    for raw in bubble_text.splitlines():
        expected = raw.strip()
        if not expected:
            continue
        if disk_name == expected:
            return expected
        exp_path = Path(expected)
        if exp_path.suffix:
            pat = re.escape(exp_path.stem) + r'(?:\s*[\(（]\d+[\)）])' + re.escape(exp_path.suffix)
        else:
            pat = re.escape(expected) + r'(?:\s*[\(（]\d+[\)）])'
        if re.fullmatch(pat, disk_name):
            return expected
    return None


class Node:
    def __init__(self,bus,ref):
        self.bus,self.ref=bus,ref
        self.o=bus.get_object(*ref,introspect=False)

    def call(self,op,*args,iface='Accessible'):
        return self.o.get_dbus_method(op,A+iface)(*args,timeout=3)

    def get(self,key,iface='Accessible'):
        return self.o.Get(A+iface,key,dbus_interface=PROPS,timeout=3)

    @property
    def id(self):
        return str(self.ref[1])

    @property
    def name(self):
        return str(self.get('Name'))

    @property
    def role(self):
        return str(self.call('GetRoleName'))

    @property
    def rect(self):
        return tuple(int(v) for v in self.call('GetExtents',dbus.UInt32(0),iface='Component'))

    @property
    def kids(self):
        return [Node(self.bus,r) for r in self.call('GetChildren')]

    def walk(self,depth=0):
        if depth>25:
            return
        role=self.role
        if role not in ('application','desktop frame') and not any(self.rect):
            return
        yield self,role
        if role not in ('list','list item','table','table cell','text','entry'):
            for child in self.kids:
                yield from child.walk(depth+1)


class UI:
    def __init__(self):
        self.buspath=Path('/tmp/wx-runtime/bus').read_text().strip()
        b=dbus.bus.BusConnection(self.buspath)
        self.bus=dbus.bus.BusConnection(b.get_object('org.a11y.Bus','/org/a11y/bus').GetAddress(dbus_interface='org.a11y.Bus'))
        self.app=next(n for n in Node(self.bus,ROOT).kids if n.name.lower()=='wechat')
        self.scale=25/24
        self.refresh()

    def refresh(self):
        self.frame=next(n for n in self.app.kids if n.role in ('frame','dialog') and n.name in ('Weixin','微信','WeChat') and n.rect[2]>200)
        self.controls=list(self.frame.walk())
        self.chats=next((n for n,r in self.controls if r=='list' and n.name in CHATS),None)
        self.msgs=next((n for n,r in self.controls if r=='list' and n.name in MSGS),None)
        if not self.chats:
            return
        windows=xd('search','--onlyvisible','--name','^(Weixin|WeChat|微信)$').split()
        if len(windows)!=1:
            raise RuntimeError('窗口状态不确定')
        self.win=int(windows[0])
        geom=xd('getwindowgeometry','--shell',self.win).decode()
        self.scale=int(re.search(r'WIDTH=(\d+)',geom)[1])/self.frame.rect[2]
        if not .95<self.scale<1.5:
            raise RuntimeError('缩放异常')

    def click(self,x,y,button=1):
        xd('mousemove',round(x*self.scale),round(y*self.scale),'click',button)

    def center(self,n):
        x,y,w,h=n.rect
        if min(w,h)<=0:
            raise RuntimeError('不可见')
        self.click(x+w/2,y+h/2)

    def rows(self):
        return [(row,row.name) for row in self.chats.kids if row.rect[2]>0]

    def direct(self,peer):
        # Private conversations have both call controls and an exact named editor.
        if not self.msgs or not peer or re.search(r'[(（]\d+[)）]$',peer):
            return None
        buttons=set(n.name for n,r in self.controls if r=='push button' and n.rect[2]>0)
        x,y,_,_=self.msgs.rect
        header=any(r=='label' and n.rect[0]>=x and n.rect[1]<y and n.name==peer for n,r in self.controls)
        if not (header and buttons.intersection({'Voice Call','语音通话','语音聊天'}) and
                buttons.intersection({'Video Call','视频通话','视频聊天'})):
            return None
        return next((n for n,r in self.controls if r in ('text','entry') and n.name==peer and n.rect[0]>=x),None)

    def token(self,row,peer):
        return hashlib.sha256((self.buspath+'|'+str(self.app.ref[0])+'|'+row.id+'|'+peer).encode()).hexdigest()

    def unique(self,peer):
        rows=[r for r,s in self.rows() if s.startswith(peer+' ')]
        return rows[0] if len(rows)==1 else None

    def select(self,row,peer):
        if not self.direct(peer):
            x,y,w,h=row.rect
            _,top,_,height=self.chats.rect
            if not top<=y+h/2<top+height:
                raise RuntimeError('会话不在窗口内')
            xd('windowfocus',self.win)
            self.center(row)
            time.sleep(.55)
            self.refresh()
        check=self.unique(peer)
        return bool(check and check.id==row.id and self.direct(peer))

    def bubble(self,item):
        # Only incoming bubbles have a context menu just to the right of the left avatar.
        x,top,w,height=self.msgs.rect
        _,y,_,h=item.rect
        cy=min(top+height-7,y+min(h/2,45))
        if not top+4<cy<top+height or cy<y+5:
            raise RuntimeError('消息不在窗口内')
        xd('windowfocus',self.win)
        for offset in (112,86,156):
            self.click(x+offset,cy,3)
            for _ in range(5):
                time.sleep(.12)
                menu=next((n for n in self.app.kids if n.role=='popup menu' and n.rect[2]>0),None)
                if menu:
                    break
            if menu:
                break
        if not menu:
            return False
        try:
            opts={n.name:n for n in menu.kids if n.role=='menu item'}
            cp=opts.get('Copy') or opts.get('复制')
            if cp is None or not set(opts).intersection({'Forward...','Forward…','转发','转发...','转发…'}):
                xd('key','Escape')
                return False
            self.center(cp)
            time.sleep(.35)
            return True
        except Exception:
            xd('key','Escape')
            raise

    def extract(self,item,photo):
        setclip('homeprint')
        try:
            if not self.bubble(item):
                raise ValueError('未能读取收到的附件，请重新发送。')
            targets=clip('TARGETS').decode(errors='replace').splitlines()
            if photo and 'image/png' in targets:
                raw=clip('image/png')
                if len(raw)>MAX and 'image/jpeg' in targets:
                    raw=clip('image/jpeg')
                    return '微信照片.jpg',raw
                return '微信照片.png',raw
            if 'text/uri-list' in targets:
                paths=[u for u in clip('text/uri-list').decode().splitlines() if u and not u.startswith('#')]
                if len(paths)==1:
                    u=urlparse(paths[0])
                    p=Path(unquote(u.path))
                    matched = match_attachment_name(p.name, item.name) if not photo else None
                    if (u.scheme=='file' and not u.netloc and not p.is_symlink() and
                        p.resolve().is_relative_to(Path('/home/wechat/xwechat_files').resolve()) and
                        p.resolve().parts[5:7] in (('msg','file'),('temp','RWTemp')) and
                        matched and
                        p.is_file() and p.stat().st_size<=MAX):
                        with p.open('rb') as f:
                            return matched,f.read(MAX+1)
            raise ValueError('附件未下载或超过上限，请发 25 MiB 内的文件。')
        finally:
            setclip('')

    def send(self,peer,body):
        edit=self.direct(peer)
        if not edit or int(edit.get('CharacterCount','Text'))!=0:
            raise RuntimeError('会话不匹配或输入框有草稿')
        xd('windowfocus',self.win)
        self.center(edit)
        setclip(body)
        try:
            xd('key','ctrl+v')
            time.sleep(.22)
            value=str(edit.call('GetText',dbus.Int32(0),dbus.Int32(-1),iface='Text'))
            if value.strip().replace('\u2029','\n')!=body.strip() or not self.direct(peer):
                raise RuntimeError('发送前核对失败')
            if int(xd('getwindowfocus').strip())!=self.win:
                raise RuntimeError('窗口焦点改变')
            xd('key','Return')
            time.sleep(.35)
            if int(edit.get('CharacterCount','Text')):
                raise RuntimeError('发送未确认')
        finally:
            setclip('')
