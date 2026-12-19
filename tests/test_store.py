import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))

import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock,patch
import time
from service import Queue
import manage


class TestStore(unittest.TestCase):
    def test_opt_in_and_expiry(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(manage,'ROOT',Path(tmp)):
            root=Path(tmp)
            (root/'bridge').mkdir()
            device=Mock()
            q=Queue(root,device)
            q.accept('1'*32,'alice','',b'',cmd='只存')
            q.accept('2'*32,'alice','报告.pdf',b'test')
            self.assertFalse(q.step())
            device.submit.assert_not_called()
            self.assertEqual(manage.retrieve(1),b'test')
            q.accept('3'*32,'alice','照片.jpg',b'photo')
            self.assertEqual(q.job(2)['state'],'queued')
            with patch('service.time.time',return_value=time.time()+86410):
                with self.assertRaises(ValueError):
                    manage.retrieve(1)
                q.purge()
            self.assertFalse(list(q.saved.iterdir()))
            self.assertEqual(q.job(1)['state'],'expired')
            q.db.close()

    def test_store_is_private_and_cancellable(self):
        with tempfile.TemporaryDirectory() as tmp:
            q=Queue(Path(tmp),Mock())
            q.accept('a'*32,'alice','',b'',cmd='只存')
            q.accept('b'*32,'bob','讲义.pdf',b'test')
            self.assertEqual(q.job(1)['state'],'queued')
            q.accept('c'*32,'alice','',b'',cmd='取消只存')
            q.accept('d'*32,'alice','备忘录.txt',b'hello')
            self.assertEqual(q.job(2)['state'],'queued')
            q.db.close()
