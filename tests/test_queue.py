import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))

from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch
import json,os,time
import service as s


class QueueTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.b=self.root/'bridge'
        self.b.mkdir()
        self.device=Mock()
        self.device.submit.side_effect=lambda *a,copies: 71 if copies() else None
        self.device.status.return_value=('completed','打印完成')
        self.q=s.Queue(self.root,self.device)
        self.addCleanup(lambda:self.q.db.close())
        stub=patch('service.convert_file',return_value=(self.root/'a.pdf',2))
        self.convert=stub.start()
        self.addCleanup(stub.stop)

    def accept(self,n=1,peer='alice',raw=b'abc'):
        return self.q.accept(f'{n:032x}',peer,'作业.pdf',raw)

    def test_receipts(self):
        self.accept()
        self.q.exchange()
        p=self.b/'out-0000000001.json'
        msg=json.loads(p.read_text(encoding='utf8'))
        self.assertEqual(msg['peer'],'alice')
        self.assertIn('已收到',msg['text'])
        p.with_suffix('.ok').touch()
        self.q.step()
        self.assertEqual(self.q.job(1)['state'],'printing')
        self.q.step()
        self.q.exchange()
        self.assertFalse(p.exists())
        msg=json.loads((self.b/'out-0000000002.json').read_text(encoding='utf8'))
        self.assertEqual(msg['peer'],'alice')
        self.assertIn('打印完成',msg['text'])
        self.assertEqual(self.q.job(1)['pages'],2)
        self.assertEqual(self.q.source(self.q.job(1)).read_bytes(),b'abc')
        self.accept(2,raw=b'new')
        self.q.purge()
        self.assertFalse(self.q.source(self.q.job(1)).exists())

    def test_duplicate_and_two_senders(self):
        self.accept()
        self.assertIsNone(self.accept())
        self.accept(2)
        self.accept(3,'bob')
        self.assertEqual(self.q.job(2)['state'],'duplicate')
        self.assertEqual(self.q.job(3)['state'],'queued')
        self.q.accept('a'*32,'bob','',b'',cmd='状态')
        r=self.q.db.execute('select peer,text from notices order by id desc limit 1').fetchone()
        self.assertEqual(r[0],'bob')
        self.assertIn('#0003',r[1])
        self.assertNotIn('#0001',r[1])

    def test_restart_after_submit_only_polls(self):
        self.accept()
        self.q.step()
        self.q.db.close()
        self.q=s.Queue(self.root,self.device)
        self.q.step()
        self.device.submit.assert_called_once()
        self.device.status.assert_called_once_with(71,'HP-'+'0'*16)
        self.assertEqual(self.q.job(1)['state'],'completed')

    def test_interrupted_send_never_replayed(self):
        self.accept()
        self.q.change(self.q.job(1),'sending','',tell=False)
        self.q.db.close()
        self.q=s.Queue(self.root,self.device)
        self.q.step()
        self.device.submit.assert_not_called()
        self.assertEqual(self.q.job(1)['state'],'unknown')

    def test_uncertain_no_resend(self):
        self.device.submit.side_effect=s.Uncertain('中断')
        self.accept()
        self.q.step()
        self.q.step()
        self.assertEqual(self.q.job(1)['state'],'unknown')
        self.device.submit.assert_called_once()

    def test_failed_wake(self):
        self.device.submit.side_effect=s.NotSent('离线')
        self.accept()
        self.q.step()
        self.assertEqual(self.q.job(1)['state'],'failed')
        self.assertIn('离线',self.q.job(1)['note'])

    def test_poll_deadline(self):
        self.accept()
        self.q.step()
        self.device.status.side_effect=TimeoutError()
        with patch('service.time.time',return_value=time.time()+601):
            self.q.step()
        self.assertEqual(self.q.job(1)['state'],'unknown')
        self.device.submit.assert_called_once()

    def test_duplex_next_only(self):
        self.q.accept('f'*32,'alice','',b'',cmd='双面')
        self.accept()
        self.accept(2,raw=b'different')
        self.assertEqual(self.q.job(1)['duplex'],1)
        self.assertEqual(self.q.job(2)['duplex'],0)

    def test_bad_format(self):
        self.q.accept('f'*32,'alice','a.exe',b'xx')
        self.q.step()
        self.device.submit.assert_not_called()
        self.assertEqual(self.q.job(1)['state'],'failed')

    def test_exchange(self):
        key='in-'+'1'*32
        (self.b/(key+'.bin')).write_bytes(b'hello')
        (self.b/(key+'.json')).write_text(json.dumps(dict(peer='abc',name='a.png')))
        self.q.exchange()
        self.assertEqual(self.q.job(1)['state'],'queued')
        self.assertFalse(list(self.b.glob('in-*')))

    @unittest.skipUnless(os.name=='posix','Linux only')
    def test_symlink(self):
        f=self.b/'link'
        f.symlink_to(self.q.data/'jobs.db')
        with self.assertRaises(OSError):
            s.read_file(f,s.LIMIT)

    def test_copies_before_submit_prints_n_in_one_batch(self):
        submitted=[]
        self.device.submit.side_effect=lambda pdf,title,duplex,copies: (submitted.append((title,copies())), 71)[1]
        self.accept()
        self.q.accept('2'*32,'alice','',b'',cmd='10')
        self.assertEqual(self.q.job(1)['target'],10)
        self.q.step()
        self.assertEqual(submitted,[('HP-'+'0'*16,10)])
        self.assertEqual(self.q.job(1)['state'],'printing')
        self.assertEqual(self.q.job(1)['batch'],10)
        self.q.step()
        self.assertEqual(self.q.job(1)['state'],'completed')
        self.assertEqual(self.q.job(1)['finished'],10)
        self.assertEqual(self.q.job(1)['batch'],0)
        self.assertFalse(self.q.step())

    def test_copies_arriving_during_convert_merges_into_first_batch(self):
        submitted=[]
        self.device.submit.side_effect=lambda pdf,title,duplex,copies: (submitted.append(copies()), 72)[1]
        def slow_convert(path,tmp):
            key='in-'+'9'*32
            (self.b/(key+'.json')).write_text(json.dumps(dict(peer='alice',cmd='10')),encoding='utf-8')
            return (self.root/'a.pdf',2)
        self.convert.side_effect=slow_convert
        self.accept()
        self.q.step()
        self.assertEqual(submitted,[10])
        self.assertEqual(self.q.job(1)['batch'],10)
        self.assertEqual(self.q.job(1)['target'],10)
        self.q.step()
        self.assertEqual(self.q.job(1)['state'],'completed')
        self.assertEqual(self.q.job(1)['finished'],10)

    def test_copies_while_printing_supplements_n_minus_1(self):
        submitted=[]
        self.device.submit.side_effect=lambda pdf,title,duplex,copies: (submitted.append((title,copies())), 70+len(submitted))[1]
        self.accept()
        self.q.step()
        self.assertEqual(submitted,[('HP-'+'0'*16,1)])
        self.assertEqual(self.q.job(1)['state'],'printing')
        self.q.accept('2'*32,'alice','',b'',cmd='10')
        self.assertEqual(self.q.job(1)['target'],10)
        notice=self.q.db.execute('select text from notices order by id desc limit 1').fetchone()[0]
        self.assertIn('补 9 份',notice)
        # First batch finishes -> automatically queues remaining 9
        self.q.step()
        self.assertEqual(self.q.job(1)['state'],'queued')
        self.assertEqual(self.q.job(1)['finished'],1)
        self.assertEqual(self.q.job(1)['batch'],0)
        # Second batch submits 9 copies with distinct title suffix -1
        self.q.step()
        self.assertEqual(submitted,[('HP-'+'0'*16,1),('HP-'+'0'*16+'-1',9)])
        self.assertEqual(self.q.job(1)['state'],'printing')
        self.q.step()
        self.assertEqual(self.q.job(1)['state'],'completed')
        self.assertEqual(self.q.job(1)['finished'],10)
        self.assertIn('共 10 份',self.q.job(1)['note'])

    def test_copies_after_completed_reprints_remaining(self):
        submitted=[]
        self.device.submit.side_effect=lambda pdf,title,duplex,copies: (submitted.append(copies()), 80+len(submitted))[1]
        self.accept()
        self.q.step()
        self.q.step()
        self.assertEqual(self.q.job(1)['state'],'completed')
        self.assertEqual(self.q.job(1)['finished'],1)
        self.q.accept('3'*32,'alice','',b'',cmd='10')
        self.assertEqual(self.q.job(1)['state'],'queued')
        self.assertEqual(self.q.job(1)['target'],10)
        self.q.step()
        self.q.step()
        self.assertEqual(submitted,[1,9])
        self.assertEqual(self.q.job(1)['state'],'completed')
        self.assertEqual(self.q.job(1)['finished'],10)

    def test_copies_idempotent_incremental_validation_and_clear(self):
        submitted=[]
        self.device.submit.side_effect=lambda pdf,title,duplex,copies: (submitted.append(copies()), 90+len(submitted))[1]
        # No latest file yet
        self.q.accept('1'*32,'alice','',b'',cmd='5')
        self.assertIn('没有可补印',self.q.db.execute('select text from notices order by id desc limit 1').fetchone()[0])
        self.accept(2)
        self.q.step()
        self.q.step()
        # Fullwidth digits '１０' work
        self.q.accept('3'*32,'alice','',b'',cmd='１０')
        self.q.step()
        self.q.step()
        self.assertEqual(submitted,[1,9])
        # Duplicate '10' does nothing
        self.q.accept('4'*32,'alice','',b'',cmd='10')
        self.assertEqual(self.q.job(1)['state'],'completed')
        self.assertIn('没有追加',self.q.db.execute('select text from notices order by id desc limit 1').fetchone()[0])
        # Raising from 10 to 12 only prints 2 more
        self.q.accept('5'*32,'alice','',b'',cmd='12')
        self.q.step()
        self.q.step()
        self.assertEqual(submitted,[1,9,2])
        self.assertEqual(self.q.job(1)['finished'],12)
        # Invalid counts rejected
        for idx,bad in enumerate(('0','100'),start=6):
            self.q.accept(f'{idx:032x}','alice','',b'',cmd=bad)
            self.assertIn('1 到 99',self.q.db.execute('select text from notices order by id desc limit 1').fetchone()[0])
        # Clear latest removes cached source on purge
        self.q.accept('9'*32,'alice','',b'',cmd='清除补印')
        self.assertEqual(self.q.job(1)['latest'],0)
        self.q.purge()
        self.assertFalse(self.q.source(self.q.job(1)).exists())
        self.q.accept('a'*32,'alice','',b'',cmd='15')
        self.assertIn('没有可补印',self.q.db.execute('select text from notices order by id desc limit 1').fetchone()[0])

    def test_migrate_copies_from_legacy_schema(self):
        import sqlite3
        now=int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'data').mkdir(parents=True)
            (root/'bridge').mkdir(parents=True)
            db=sqlite3.connect(root/'data'/'jobs.db')
            db.executescript(f"""
              CREATE TABLE jobs (
                id INTEGER PRIMARY KEY, ref TEXT UNIQUE, peer TEXT NOT NULL, name TEXT,
                digest TEXT, state TEXT, note TEXT, pages INTEGER, ipp INTEGER,
                created INTEGER, updated INTEGER, duplex INTEGER);
              INSERT INTO jobs VALUES (1,'a','alice','old.pdf','d1','completed','ok',1,10,{now-10},{now-10},0);
              INSERT INTO jobs VALUES (2,'b','alice','new.pdf','d2','completed','ok',1,11,{now},{now},0);
            """)
            db.commit()
            db.close()
            q=s.Queue(root,self.device)
            try:
                self.assertEqual(q.job(1)['latest'],0)
                self.assertEqual(q.job(1)['finished'],1)
                self.assertEqual(q.job(2)['latest'],1)
                self.assertEqual(q.job(2)['target'],1)
                self.assertEqual(q.job(2)['finished'],1)
            finally:
                q.db.close()
