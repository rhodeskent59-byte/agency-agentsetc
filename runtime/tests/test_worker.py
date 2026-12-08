import io, json, os, socket, subprocess, sys, tempfile, threading, time, unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from runtime import worker as w

class QueueTests(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path=Path(d.name)/"jobs.sqlite"
        self.q=w.Queue(self.path)
    def submit(self,j="job1",mode="offline"):
        return self.q.submit(j,"sales-draft","Fictional equipment records pilot",mode,
                             "test-model" if mode=="openai" else "")
    def test_approval_binds_exact_job_and_survives_restart(self):
        job=self.submit()
        self.assertIsNone(self.q.claim("offline","",4))
        with self.assertRaises(w.Rejected): self.q.review("job1","0"*64,True)
        self.q.review("job1",job["digest"],True)
        q=w.Queue(self.path)
        self.assertTrue(w.run_once(q,"offline","",4))
        self.assertFalse(w.run_once(q,"offline","",4))
        self.assertEqual(q.read("job1")["state"],"done")
        self.assertEqual([e["event"] for e in q.audit("job1")],["submitted","approved","claimed","done"])
    def test_replay_reject_and_immutable_scope(self):
        self.assertEqual(self.submit()["digest"],self.submit()["digest"])
        with self.assertRaises(w.Rejected): self.q.submit("job1","sales-draft","changed","offline","")
        j=self.submit("job2")
        self.q.review("job2",j["digest"],False)
        self.assertFalse(w.run_once(self.q,"offline","",4))
        self.assertEqual(self.q.read("job2")["state"],"rejected")
    def test_concurrent_claim_cannot_duplicate(self):
        j=self.submit(); self.q.review("job1",j["digest"],True)
        gate=threading.Barrier(3)
        answers=[]
        def claim():
            gate.wait()
            answers.append(self.q.claim("offline","",4))
        workers=[threading.Thread(target=claim) for _ in range(2)]
        for t in workers: t.start()
        gate.wait()
        for t in workers: t.join()
        self.assertEqual(sum(r is not None for r in answers),1)
    def test_caps_provider_scope_and_never_retries_uncertain(self):
        for name in ["job1","job2"]:
            j=self.submit(name,"openai")
            self.q.review(name,j["digest"],True)
        self.assertFalse(w.run_once(self.q,"offline","",1))
        self.assertFalse(w.run_once(self.q,"openai","wrong-model",1))
        def uncertain(*args): raise TimeoutError()
        self.assertTrue(w.run_once(self.q,"openai","test-model",1,provider=uncertain))
        self.assertFalse(w.run_once(self.q,"openai","test-model",1,provider=uncertain))
        self.assertEqual(self.q.read("job1")["state"],"needs_review")
        self.assertEqual(self.q.read("job2")["state"],"approved")
    def test_expired_claim_not_replayed(self):
        j=self.submit(); self.q.review("job1",j["digest"],True)
        with patch.object(w.time,"time",return_value=1000): self.q.claim("offline","",5)
        with patch.object(w.time,"time",return_value=2000):
            self.assertIsNone(self.q.claim("offline","",5))
        self.assertEqual(self.q.read("job1")["state"],"needs_review")
    def test_live_adapter_disables_storage_and_tools(self):
        j=self.submit(mode="openai")
        reply={"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"Review draft"}]}]}
        class Reply(io.BytesIO):
            status=200
        class Opener:
            def open(self,req,timeout):
                body=json.loads(req.data)
                assert req.full_url=="https://api.openai.com/v1/responses"
                assert not body["store"] and body["tools"]==[] and body["max_output_tokens"]<=600
                return Reply(json.dumps(reply).encode())
        with patch.dict(os.environ,{"OPENAI_API_KEY":"not-a-real-key"}), patch.object(w,"opener",return_value=Opener()):
            self.assertEqual(w.openai(j),"Review draft")
    def test_watchdog_sends_systemd_notification(self):
        addr=str(self.path.with_name("notify"))
        client=MagicMock()
        with patch.dict(os.environ,{"NOTIFY_SOCKET":addr}), patch.object(w.socket,"socket",return_value=client) as factory:
            w.watchdog()
        factory.assert_called_once_with(socket.AF_UNIX,socket.SOCK_DGRAM)
        client.__enter__.return_value.sendto.assert_called_once_with(b"WATCHDOG=1",addr)
    def test_backup_restores_integrity_and_private_permissions(self):
        self.submit()
        backup=self.path.with_name("backup.db")
        self.q.backup(backup)
        self.assertEqual(w.Queue(backup).read("job1")["state"],"pending")
        self.assertEqual(backup.stat().st_mode & 0o077,0)
        with self.assertRaises(FileExistsError): self.q.backup(backup)

class CLITest(unittest.TestCase):
    def test_daemon_picks_up_approved_job_and_stops(self):
        with tempfile.TemporaryDirectory() as d:
            db=Path(d)/"jobs.db"
            q=w.Queue(db)
            j=q.submit("daemon","evidence-review","Synthetic record","offline","")
            proc=subprocess.Popen([sys.executable,"-m","runtime.worker","--db",str(db),"serve"],
                                  stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                q.review("daemon",j["digest"],True)
                end=time.monotonic()+6
                while q.read("daemon")["state"]!="done" and time.monotonic()<end:
                    time.sleep(.05)
                self.assertEqual(q.read("daemon")["state"],"done")
                proc.terminate()
                self.assertEqual(proc.wait(4),0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
    def test_end_to_end_cli(self):
        with tempfile.TemporaryDirectory() as d:
            def invoke(*a):
                return json.loads(subprocess.check_output([sys.executable,"-m","runtime.worker","--db",d+"/jobs.db",*a],text=True))
            j=invoke("submit","check-01","sales-draft","Synthetic equipment pilot")
            self.assertFalse(invoke("run-once")["processed"])
            invoke("review","check-01",j["digest"],"approve")
            self.assertTrue(invoke("run-once")["processed"])
            self.assertEqual(invoke("show","check-01")["state"],"done")
