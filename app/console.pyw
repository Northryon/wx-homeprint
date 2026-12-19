"""Windows management console. The actual print service runs on the NAS."""
import base64
import hashlib
import json
from pathlib import Path
import queue
import re
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import paramiko

import os
def _load_cfg():
    cfg_path = Path(__file__).resolve().parent / 'console_config.json'
    if cfg_path.is_file():
        return json.loads(cfg_path.read_text(encoding='utf-8'))
    return {}
_CFG = _load_cfg()
HOST = os.environ.get('HOMEPRINT_NAS_HOST') or _CFG.get('host', '192.168.1.10')
USER = os.environ.get('HOMEPRINT_NAS_USER') or _CFG.get('user', 'your-nas-user')
FINGERPRINT = os.environ.get('HOMEPRINT_SSH_FINGERPRINT') or _CFG.get('ssh_fingerprint', 'REPLACE_WITH_YOUR_ED25519_SHA256_BASE64')
REMOTE_ROOT = os.environ.get('HOMEPRINT_ROOT') or _CFG.get('remote_root', '/vol1/homeprint')
COLORS={'bg':'#F1F5F5','ink':'#173136','muted':'#476166','accent':'#006859'}
NAMES={'saved':'已暂存','queued':'等待中','printing':'打印中','sending':'提交中','failed':'失败',
       'unknown':'待核对','completed':'已完成','duplicate':'已去重','expired':'已到期'}
FONT='Microsoft YaHei UI'


class Pinned(paramiko.MissingHostKeyPolicy):
    def missing_host_key(self,client,hostname,key):
        if key.get_name()!='ssh-ed25519' or base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode()!=FINGERPRINT:
            raise ValueError('NAS 的 SSH 主机密钥不匹配。请先确认设备身份。')


def request(action,password):
    allowed={'status':f'python3 -B {REMOTE_ROOT}/app/manage.py status',
             'login':'docker exec homeprint-wechat python3 -B /app/manage.py login'}
    if isinstance(action,int) and action>0:
        command=f'python3 -B {REMOTE_ROOT}/app/manage.py get '+str(action)
    else:
        command=allowed[action]
    with paramiko.SSHClient() as client:
        client.set_missing_host_key_policy(Pinned())
        client.connect(HOST,username=USER,password=password,allow_agent=False,look_for_keys=False,
                       timeout=6,auth_timeout=8,banner_timeout=8)
        stdin,out,err=client.exec_command("sudo -kS -p '' -- "+command,timeout=45)
        stdin.write(password+'\n')
        stdin.flush()
        stdin.close()
        payload=out.read(26*1024*1024)
        if out.channel.recv_exit_status()!=0:
            raise RuntimeError('读取失败。请检查 NAS 服务状态和暂存文件有效期。')
        return payload if isinstance(action,int) else json.loads(payload)


class Window:
    def __init__(self,root):
        self.root=root
        self.q=queue.Queue()
        self.jobs={}
        self.busy=False
        self.login=None
        root.title('家庭打印  ·  HP M233dw')
        root.geometry('870x620')
        root.minsize(780,550)
        root.configure(bg=COLORS['bg'])
        style=ttk.Style()
        style.theme_use('clam')
        style.configure('Treeview',font=(FONT,10),rowheight=35,background='white',fieldbackground='white',
                        foreground=COLORS['ink'],borderwidth=0)
        style.configure('Treeview.Heading',font=(FONT,10,'bold'),background='#DFE9E9',foreground=COLORS['ink'],relief='flat',padding=7)
        style.map('Treeview',background=[('selected','#CAEBE4')],foreground=[('selected','#00443D')])
        def label(parent,text,size=10,bold=False,fg=None,bg=None):
            return tk.Label(parent,text=text,font=(FONT,size,'bold' if bold else 'normal'),
                            fg=fg or COLORS['ink'],bg=bg or COLORS['bg'],anchor='w')
        def button(parent,text,cb,main=False):
            return tk.Button(parent,text=text,font=(FONT,10,'bold'),command=cb,relief='flat',bd=0,cursor='hand2',
                             padx=16,pady=8,background=COLORS['accent'] if main else '#DCEAE7',
                             foreground='white' if main else '#00594F',activebackground='#AEDFD5')
        head=tk.Frame(root,bg=COLORS['ink'],padx=26,pady=18)
        head.pack(fill='x')
        label(head,'家庭打印',19,True,'white',COLORS['ink']).pack(side='left')
        label(head,'LAN IPP Printer   /   '+HOST,10,False,'#C9E7DE',COLORS['ink']).pack(side='right')
        area=tk.Frame(root,bg=COLORS['bg'],padx=26,pady=18)
        area.pack(fill='both',expand=True)
        bar=tk.Frame(area,bg=COLORS['bg'])
        bar.pack(fill='x')
        label(bar,'NAS 密码',10,True).pack(side='left')
        self.entry=tk.Entry(bar,show='●',font=(FONT,11),width=22,bd=0,highlightthickness=1,highlightbackground='#A1B8B8')
        self.entry.pack(side='left',ipady=7,padx=12)
        self.entry.bind('<Return>',lambda e:self.run('status'))
        self.entry.focus_set()
        button(bar,'连接 / 刷新',lambda:self.run('status'),True).pack(side='left')
        button(bar,'微信登录',lambda:self.run('login')).pack(side='right')
        self.info=label(area,'通过 SSH 连接飞牛。密码仅在此窗口内使用，关闭后清除。',10,False,COLORS['muted'])
        self.info.pack(fill='x',pady=(12,19))
        title=tk.Frame(area,bg=COLORS['bg'])
        title.pack(fill='x',pady=(0,10))
        label(title,'最近任务',13,True).pack(side='left')
        button(title,'取回选中的暂存文件',self.take).pack(side='right')
        box=tk.Frame(area,bg='white')
        box.pack(fill='both',expand=True)
        self.tree=ttk.Treeview(box,show='headings',columns=('id','time','name','pages','state'),selectmode='browse')
        for col,title,width in [('id','编号',74),('time','时间',126),('name','文件',280),('pages','页数',66),('state','状态',98)]:
            self.tree.heading(col,text=title,anchor='w')
            self.tree.column(col,width=width,stretch=col=='name',anchor='w')
        scroll=ttk.Scrollbar(box,command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right',fill='y')
        self.tree.pack(side='left',fill='both',expand=True)
        self.tree.bind('<<TreeviewSelect>>',self.show_note)
        self.note=label(area,'选择一条记录查看详情。',10,False,COLORS['muted'])
        self.note.configure(wraplength=780)
        self.note.pack(fill='x',pady=10)
        label(area,'微信私聊  ·  默认 A4 黑白单面    /    发文件后再发数字 1–99 可多份打印，发「双面」或「只存」等回执后再发下一份。',10,True,COLORS['accent']).pack(fill='x')
        root.after(150,self.update)

    def run(self,action):
        if self.busy:
            return
        password=self.entry.get()
        if not password:
            self.info.configure(text='请输入 NAS 账号 '+USER+' 的密码。')
            return
        self.busy=True
        self.info.configure(text='正在连接 NAS…')
        def work():
            try:
                self.q.put((action,request(action,password),None))
            except paramiko.AuthenticationException:
                self.q.put((action,None,'NAS 登录失败，请检查密码。'))
            except Exception as e:
                message=str(e) if isinstance(e,(RuntimeError,ValueError)) else '连接失败。请检查家庭网络、SSH 和 NAS 服务。'
                self.q.put((action,None,message))
        threading.Thread(target=work,daemon=True).start()

    def update(self):
        self.root.after(150,self.update)
        try:
            what,obj,error=self.q.get_nowait()
        except queue.Empty:
            return
        self.busy=False
        if error:
            self.info.configure(text=error)
        elif what=='status':
            self.render(obj)
        elif what=='login':
            self.login_result(obj)
        else:
            name=self.jobs[what]['name']
            name=re.sub(r'[\\/:*?"<>|\x00-\x1f]','_',name)
            self.info.configure(text='选一个本地保存位置，NAS 副本仍按原时间到期。')
            file=filedialog.asksaveasfilename(initialfile=name,title='另存到电脑')
            if file:
                try:
                    Path(file).write_bytes(obj)
                    self.info.configure(text='已取回文件。')
                except OSError:
                    self.info.configure(text='无法保存到所选位置。')

    def render(self,report):
        state={'online':'在线','login':'等待登录','check':'请检查','paused':'已暂停'}.get(report['wechat'],'请检查')
        self.info.configure(text='微信  '+state+'       打印服务  '+('运行中' if report['queue'] else '已停止')+
                            '       待发回执  '+str(report['pending'])+'       任务记录保留 7 天')
        self.tree.delete(*self.tree.get_children())
        self.jobs={j['id']:j for j in report['jobs']}
        for i,j in self.jobs.items():
            self.tree.insert('','end',iid=str(i),values=(f'#{i:04d}',j['dt'][5:16],j['name'],j['pages'] or '—',NAMES.get(j['state'],j['state'])))
        if self.jobs:
            self.tree.selection_set(str(next(iter(self.jobs))))

    def show_note(self,event=None):
        chosen=self.tree.selection()
        if chosen:
            j=self.jobs[int(chosen[0])]
            extra=''
            if j.get('target',1)>1:
                extra+=f"    份数 {j.get('finished',0)}/{j['target']}"
            if j['ipp']:
                extra+='    打印机任务 '+str(j['ipp'])
            self.note.configure(text=j['note']+extra)

    def take(self):
        chosen=self.tree.selection()
        if not chosen or self.jobs[int(chosen[0])]['state']!='saved':
            messagebox.showinfo('取回文件','请先选择状态为「已暂存」的文件。')
            return
        self.run(int(chosen[0]))

    def login_result(self,result):
        if self.login and self.login.winfo_exists():
            self.login.destroy()
        mode=result['mode']
        if mode=='qr':
            top=self.login=tk.Toplevel(self.root)
            top.title('用打印专用小号扫码')
            self.pic=tk.PhotoImage(data=result['image'])
            tk.Label(top,image=self.pic).pack()
            self.info.configure(text='请用打印小号扫码，在手机上确认，然后点击「连接 / 刷新」。')
        elif mode=='confirm':
            self.info.configure(text='请在手机微信上确认登录，稍后刷新。')
        elif mode=='online':
            self.info.configure(text='微信已经登录。')
            self.run('status')
        else:
            self.info.configure(text='微信当前有其他窗口，请检查 NAS 上的客户端。')


if __name__=='__main__':
    root=tk.Tk()
    Window(root)
    root.mainloop()
