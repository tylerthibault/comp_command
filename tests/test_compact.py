import json
from pathlib import Path
import tempfile
import unittest
from compcommand.core import Bridge,BridgeError
from compcommand.jobs import Jobs

class Compact(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        base=Path(self.tmp.name).resolve(); self.root=base/'project'; self.root.mkdir()
        c=base/'private'; c.mkdir(mode=0o700); self.cfg=c/'config.json'
        self.cfg.write_text(json.dumps({'version':1,'workspaces':{'demo':{'root':str(self.root),'writable':True}}}));self.cfg.chmod(0o600)
        self.b=Bridge(self.cfg)
    def test_line_chunks(self):
        (self.root/'source.txt').write_text('first\nsecond\nthird\n')
        result=self.b.read_excerpt('demo','source.txt',2,1)
        self.assertEqual(result['text'],'second\n'); self.assertEqual(result['next_line'],3)
        self.assertEqual(result['sha256'],self.b.read_text('demo','source.txt')['sha256'])
    def test_unbounded_line(self):
        (self.root/'source.txt').write_text('x'*20000)
        r=self.b.read_excerpt('demo','source.txt');self.assertEqual(r['text'],'');self.assertTrue(r['truncated_long_line'])
    def test_page_cap_preserves_next_line(self):
        (self.root/'source.txt').write_text(('a'*5000+'\n')*5)
        r=self.b.read_excerpt('demo','source.txt');self.assertEqual(r['end_line'],3);self.assertEqual(r['next_line'],4)
        self.assertFalse(r['truncated_long_line'])
    def test_unavailable_other_project(self):
        data=json.loads(self.cfg.read_text()); data['workspaces']['other']={'root':str(self.root.parent/'missing'),'writable':True}
        self.cfg.write_text(json.dumps(data)); b=Bridge(self.cfg)
        self.assertEqual(b.workspaces()[1]['available'],False)
        self.assertEqual(b.list_files('demo')['entries'],[])
        with self.assertRaises(BridgeError): b.list_files('other')
        self.assertIsNone(b.roots['other'][1])
    def test_denied(self):
        with self.assertRaises(BridgeError):self.b.read_excerpt('demo','../private/config.json')

if __name__=='__main__':unittest.main()
