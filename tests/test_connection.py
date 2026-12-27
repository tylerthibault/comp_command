import io
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from compcommand.connection import connect, _key, KEY_SERVICE, LEGACY_KEY_SERVICE
from compcommand.core import BridgeError

class LocalLauncher(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.client=Path(self.temp.name)/'client'; self.client.touch(); self.client.chmod(0o700)
    def run_fake(self, codes, clock):
        calls=[]
        def fake(argv, **kwargs):
            calls.append((list(argv),dict(kwargs['env'])))
            return subprocess.CompletedProcess(argv,next(codes))
        with patch('compcommand.connection._key',return_value='private-key'), \
             patch('compcommand.connection._run_client',side_effect=fake), \
             patch('compcommand.connection.time.monotonic',side_effect=clock), \
             patch('compcommand.connection.time.sleep'), redirect_stdout(io.StringIO()) as out:
            rc=connect(self.client)
        self.assertNotIn('private-key',out.getvalue())
        self.assertTrue(all('private-key' not in ' '.join(args) for args,_ in calls))
        self.assertTrue(all(e['CONTROL_PLANE_API_KEY']=='private-key' for _,e in calls))
        return rc,calls
    def test_doctor_and_run(self):
        rc,calls=self.run_fake(iter([0,0]),[0,40]); self.assertEqual(rc,0)
        self.assertEqual([a[1] for a,_ in calls],['doctor','run'])
        self.assertIn('127.0.0.1:0',calls[1][0])
    def test_bounded_reconnect_after_session_loss(self):
        rc,calls=self.run_fake(iter([0,1,0]),[0,40,45,80]); self.assertEqual(rc,0); self.assertEqual(len(calls),3)
    def test_fast_failure_does_not_retry(self):
        rc,calls=self.run_fake(iter([0,1]),[0,1]); self.assertEqual(rc,1); self.assertEqual(len(calls),2)
    def test_invalid_profile(self):
        with self.assertRaises(BridgeError): connect(self.client,'../../bad')


    def test_keychain_prefers_current_service_then_legacy(self):
        with patch.dict('compcommand.connection.os.environ',{},clear=True), \
             patch('compcommand.connection.sys.platform','darwin'), \
             patch('compcommand.connection.getpass.getuser',return_value='owner'), \
             patch('compcommand.connection.subprocess.run',side_effect=[
                subprocess.CompletedProcess([],1,stdout=''),
                subprocess.CompletedProcess([],0,stdout='legacy runtime key')
             ]) as call:
            self.assertEqual(_key(),'legacy runtime key')
            services=[c.args[0][c.args[0].index('-s')+1] for c in call.call_args_list]
            self.assertEqual(services,[KEY_SERVICE,LEGACY_KEY_SERVICE])

if __name__=='__main__': unittest.main()
