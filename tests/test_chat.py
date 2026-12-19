import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))

from pathlib import Path
import json
import tempfile
import time
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import Mock,patch

import chat
from service import Queue


def node(key,text):
    return Obj(id=key,name=text)


class ChatTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.b=self.root/'bridge'
        self.b.mkdir()
        self.ui=Mock()
        self.ui.chats=True
        self.ui.controls=[]
        self.ui.msgs=Obj(kids=[node('1','11:30'),node('2','Image\n')])
        self.row=node('p1','李 四 1 unread message(s) [Photo] 11:30')
        self.ui.rows.return_value=[(self.row,self.row.name)]
        self.ui.unique.return_value=self.row
        self.ui.direct.return_value=True
        self.ui.select.return_value=True
        self.ui.token.return_value='peer1'
        self.ui.extract.return_value='微信照片.png',b'data'
        self.a=chat.Agent(self.ui,self.b)

    def test_labels(self):
        self.assertEqual(chat.classify('Image\n'),'photo')
        self.assertEqual(chat.classify('File\n讲义.docx\n21K\nWeixin'),'file')
        self.assertEqual(chat.classify('状态\n '),'cmd')
        self.assertEqual(chat.classify('10'),'cmd')
        self.assertEqual(chat.classify('１０\n'),'cmd')
        self.assertEqual(chat.classify('清除补印'),'cmd')
        self.assertFalse(chat.classify('10份'))
        self.assertFalse(chat.classify('给你发张照片'))
        self.assertFalse(chat.classify('#0001 微信照片.png\n打印完成'))

    def test_file_and_copy_count_preserve_order(self):
        self.ui.msgs.kids=[node('0','旧消息')]
        self.a.messages('李 四',self.row)
        self.ui.msgs.kids.extend([node('1','Image\n'),node('2','10')])
        self.a.messages('李 四',self.row)
        files=sorted(self.b.glob('in-*.json'),key=lambda p:p.stat().st_mtime_ns)
        self.assertEqual(len(files),2)
        first=json.loads(files[0].read_text(encoding='utf-8'))
        second=json.loads(files[1].read_text(encoding='utf-8'))
        self.assertIn('name',first)
        self.assertEqual(second.get('cmd'),'10')

    def test_duplicate_filename_suffix_matching(self):
        import wxui
        bubble='File\n沉淀溶解平衡的图像.pdf\n118.5K\nWeixin'
        self.assertEqual(wxui.match_attachment_name('沉淀溶解平衡的图像.pdf',bubble),'沉淀溶解平衡的图像.pdf')
        self.assertEqual(wxui.match_attachment_name('沉淀溶解平衡的图像(1).pdf',bubble),'沉淀溶解平衡的图像.pdf')
        self.assertEqual(wxui.match_attachment_name('沉淀溶解平衡的图像 (2).pdf',bubble),'沉淀溶解平衡的图像.pdf')
        self.assertEqual(wxui.match_attachment_name('沉淀溶解平衡的图像（3）.pdf',bubble),'沉淀溶解平衡的图像.pdf')
        self.assertIsNone(wxui.match_attachment_name('其他文件(1).pdf',bubble))
        self.assertIsNone(wxui.match_attachment_name('沉淀溶解平衡的图像(1).docx',bubble))

    def test_ambiguous_contact_ignored(self):
        self.ui.unique.return_value=None
        self.a.incoming()
        self.ui.select.assert_not_called()
        self.assertEqual(list(self.b.glob('in-*')),[])

    def test_group_ignored(self):
        self.ui.select.return_value=False
        self.a.incoming()
        self.ui.extract.assert_not_called()
        self.assertFalse(self.a.incoming())

    def test_restart_never_replays_visible_history(self):
        self.a.messages('李 四',self.row)
        self.assertFalse(self.ui.extract.called)
        self.ui.msgs.kids.append(node('3','Image\n'))
        self.a.messages('李 四',self.row)
        chat.Agent(self.ui,self.b).messages('李 四',self.row)
        self.ui.extract.assert_called_once()
        self.assertEqual(len(list(self.b.glob('in-*.json'))),1)

    def test_recycled_cursor_is_not_old_message(self):
        last=chat.anchor(node('7','已完成'))
        self.assertFalse(chat.visible_new([node('7','Image'),node('8','Image')],last))

    def test_unread_count_limits_history(self):
        self.ui.msgs.kids.append(node('3','File\n作业.docx\n120KB'))
        self.ui.extract.return_value='作业.docx',b'content'
        self.a.incoming()
        self.ui.select.assert_called_once_with(self.row,'李 四')
        self.ui.extract.assert_called_once_with(self.ui.msgs.kids[-1],False)
        payload=next(self.b.glob('*.bin'))
        self.assertEqual(payload.read_bytes(),b'content')

    def test_no_delivery_to_reused_name(self):
        self.a.incoming()
        device=Mock()
        q=Queue(self.root,device)
        self.addCleanup(q.db.close)
        q.exchange()
        self.ui.unique.return_value=node('different','李 四')
        self.a.reply()
        self.ui.send.assert_not_called()

    @patch('service.convert_file',return_value=(Path('a.pdf'),1))
    def test_full_cycle(self,convert):
        device=Mock()
        device.submit.side_effect=lambda *a,copies: 5 if copies() else None
        device.status.return_value=('completed','打印完成')
        q=Queue(self.root,device)
        self.addCleanup(q.db.close)
        self.a.incoming()
        self.row.name='李 四 [Photo] 11:30'
        self.ui.send.side_effect=lambda peer,body:self.ui.msgs.kids.append(node(str(time.time_ns()),body))
        for _ in range(4):
            q.exchange()
            self.a.reply()
            q.step()
        self.assertEqual(q.job(1)['state'],'completed')
        device.submit.assert_called_once()
        self.assertEqual(self.ui.send.call_count,2)
        self.assertTrue(all(c.args[0]=='李 四' for c in self.ui.send.call_args_list))
        self.assertIn('打印完成',self.ui.send.call_args_list[-1].args[1])

    def test_no_command_replay(self):
        self.a.messages('李 四',self.row)
        self.ui.msgs.kids.append(node('3','状态\n '))
        self.a.messages('李 四',self.row)
        self.a.messages('李 四',self.row)
        msgs=list(self.b.glob('in-*.json'))
        self.assertEqual(len(msgs),1)
        self.assertEqual(json.loads(msgs[0].read_text(encoding='utf-8'))['cmd'],'状态')

    def test_stale_unread_badge(self):
        self.ui.msgs.kids=[node('s','状态\n ')]
        self.a.incoming()
        for _ in range(12):
            self.a.scan_active()
            self.a.incoming()
        chat.Agent(self.ui,self.b).incoming()
        self.assertEqual(len(list(self.b.glob('in-*.json'))),1)
        self.ui.msgs.kids.append(node('s2','状态\n '))
        self.a.scan_active()
        self.assertEqual(len(list(self.b.glob('in-*.json'))),2)

    def test_two_commands_with_persistent_unread_badge(self):
        self.ui.msgs.kids=[node('0','旧消息')]
        self.a.messages('李 四',self.row)
        self.ui.msgs.kids.extend([node('D','双面'),node('S','状态')])
        self.row.name='李 四 2 unread message(s) 状态 11:52'
        self.ui.rows.return_value=[(self.row,self.row.name)]
        self.ui.send.side_effect=lambda peer,body:self.ui.msgs.kids.append(node(str(time.time_ns()),body))
        (self.b/'enabled').touch()
        q=Queue(self.root,Mock())
        self.addCleanup(q.db.close)
        for _ in range(8):
            self.a.once()
            q.exchange()
        self.assertEqual(self.ui.send.call_count,2)
        self.assertIn('双面',self.ui.send.call_args_list[0].args[1])
        self.assertIn('打印记录',self.ui.send.call_args_list[1].args[1])
        self.assertEqual(q.db.execute('select count(*) from notices where delivered=1').fetchone()[0],2)
        q.printer.submit.assert_not_called()

    def test_message_arriving_before_reply_is_not_skipped(self):
        self.ui.msgs.kids=[node('D','双面')]
        self.a.incoming()
        q=Queue(self.root,Mock())
        self.addCleanup(q.db.close)
        q.exchange()
        self.ui.msgs.kids.append(node('S','状态'))
        self.a.reply()
        self.ui.send.assert_not_called()
        self.a.scan_active()
        self.ui.send.side_effect=lambda peer,body:self.ui.msgs.kids.append(node('r',body))
        self.assertTrue(self.a.reply())
        self.ui.send.assert_called_once()

    def test_disabled(self):
        self.a.once()
        self.ui.extract.assert_not_called()
        self.assertEqual(json.loads((self.b/'wechat.json').read_text())['mode'],'paused')
