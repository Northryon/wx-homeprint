"""Console helper, over SSH only. No network listener."""
from pathlib import Path
import base64
import hashlib
import json
from contextlib import closing
import re
import sqlite3
import subprocess
import sys
import time
from service import ROOT, LIMIT, read_file


def connect():
    con=sqlite3.connect(f'file:{ROOT}/data/jobs.db?mode=ro',uri=True)
    con.row_factory=sqlite3.Row
    con.execute('PRAGMA trusted_schema=OFF')
    return con


def status():
    db=connect()
    result={}
    try:
        w=json.loads(read_file(ROOT/'bridge/wechat.json',1024))
        result['wechat']=w['mode'] if 0<=time.time()-w['time']<65 else 'check'
    except Exception:
        result['wechat']='check'
    result['queue']=subprocess.run(['systemctl','is-active','--quiet','homeprint.service']).returncode==0
    result['pending']=db.execute('select count(*) from notices where delivered=0').fetchone()[0]
    result['jobs']=[dict(r) for r in db.execute(
        """SELECT id,datetime(created,'unixepoch','localtime') AS dt,name,pages,state,note,ipp,target,finished
           FROM jobs WHERE state='saved' OR id IN (SELECT id FROM jobs ORDER BY id DESC LIMIT 40)
           ORDER BY id DESC""")]
    db.close()
    return result


def retrieve(number):
    with closing(connect()) as db:
        row=db.execute("""SELECT ref,digest FROM jobs WHERE id=? AND state='saved'
                       AND created>?""",(number,int(time.time())-86400)).fetchone()
    if not row or not re.fullmatch('[a-f0-9]{32}',row['ref']):
        raise ValueError('文件不存在或已到期。')
    data=read_file(ROOT/'data'/'saved'/row['ref'],LIMIT)
    if hashlib.sha256(data).hexdigest()!=row['digest']:
        raise ValueError('文件校验失败。')
    return data


def login(action):
    from wxui import UI,xd
    from PIL import ImageGrab
    import io
    ui=UI()
    if ui.chats:
        return {'mode':'online'}
    x,y,w,h=ui.frame.rect
    if not (200<=w<=430 and 240<=h<=650):
        return {'mode':'check'}
    actions={'Scan again','重新扫码','刷新二维码','Log In','登录','Enter Weixin','进入微信'}
    if action=='login':
        for n,r in ui.controls:
            if r=='push button' and n.name in actions and n.rect[2]>0:
                xd('windowfocus',int(xd('search','--onlyvisible','--name','^(Weixin|WeChat|微信)$').split()[0]))
                ui.center(n)
                time.sleep(.8)
                ui.refresh()
                break
    if ui.chats:
        return {'mode':'online'}
    if not any(r=='push button' and n.name in ('QR Code','二维码','Scan again','重新扫码') for n,r in ui.controls):
        return {'mode':'confirm'}
    # Limit the image to the login window, never expose the chat desktop.
    if ui.frame.rect[2]>430:
        return {'mode':'check'}
    scale=25/24
    im=ImageGrab.grab(bbox=tuple(round(v*scale) for v in (x,y,x+w,y+h)),xdisplay=':91')
    buf=io.BytesIO()
    im.save(buf,format='PNG')
    return {'mode':'qr','image':base64.b64encode(buf.getvalue()).decode()}


if __name__=='__main__':
    action=sys.argv[1]
    if action=='get':
        sys.stdout.buffer.write(retrieve(int(sys.argv[2])))
    elif action=='status':
        print(json.dumps(status()))
    elif action in ('login','observe'):
        print(json.dumps(login(action)))
