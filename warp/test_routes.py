import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest

BASE=Path(__file__).resolve().parent
UUID="dbaa0f88-74fb-4c57-a978-b563c4d85a8b"
def config():
    return {"inbounds":[{"protocol":"vless","tag":"t"+str(p),"port":p,"listen":"127.0.0.1",
        "settings":{"clients":[{"id":UUID}],"decryption":"none"}} for p in (18080,18081)],
        "outbounds":[{"protocol":"freedom","tag":"direct"},{"protocol":"blackhole","tag":"deny"}],
        "routing":{"rules":[{"type":"field","port":25,"outboundTag":"deny"},{"type":"field","network":"tcp,udp","outboundTag":"direct"}]}}

def transform(data,ports=("18080",),live=False):
    return json.loads(subprocess.run(["jq","-ce","--argjson","legacy","false","--argjson","live",json.dumps(live),"--argjson","existing",'["t18080"]',
        "--argjson","ports",json.dumps(ports),"-f",BASE/"route.jq"],input=json.dumps(data),capture_output=True,text=True,check=True).stdout)

class Test(unittest.TestCase):
    def test_only_selected(self):
        x=config()
        y=transform(x)
        self.assertEqual(y["inbounds"],x["inbounds"])
        self.assertEqual(y["outbounds"][:-1],x["outbounds"])
        self.assertEqual(y["routing"]["rules"][2:],x["routing"]["rules"])
        self.assertEqual(y["routing"]["rules"][1]["inboundTag"],["t18080"])
        self.assertEqual(y["routing"]["rules"][0]["outboundTag"],"deny")
        del x["inbounds"]
        self.assertEqual(transform(x,live=True)["routing"],y["routing"])
    def test_reject(self):
        for p in [[],["22"],["18081","18081"]]:
            with self.assertRaises(subprocess.CalledProcessError):transform(config(),p)
        for patch in [{"protocol":"socks"},{"tag":"t18081"},{"port":"18080-18090"}]:
            x=config();x["inbounds"][0].update(patch)
            with self.assertRaises(subprocess.CalledProcessError):transform(x)
        with self.assertRaises(subprocess.CalledProcessError):transform(transform(config()))
    def test_both(self):
        self.assertEqual(transform(config(),["18080","18081"])["routing"]["rules"][1]["inboundTag"],["t18080","t18081"])
    @unittest.skipUnless(os.getenv("XRAY_TEST"),"Requires official Linux Xray")
    def test_xray(self):
        with tempfile.TemporaryDirectory() as folder:
            d=Path(folder)
            launcher=d/"launch.sh"
            launcher.write_text((BASE/"launch.sh").read_text().replace("/var/lib/pg-node/hermes-warp",folder).replace("/tmp/hermes-warp-tags.json",folder+"/tags"))
            launcher.chmod(0o700)
            (d/"real").write_text(os.environ["XRAY_TEST"])
            (d/"legacy").write_text("false")
            (d/"ports").write_text('["18080"]')
            (d/"jq").symlink_to(shutil.which("jq"))
            shutil.copy(BASE/"route.jq",d)
            subprocess.run([launcher,"version"],check=True)
            proc=subprocess.Popen([launcher,"-c","stdin:"],stdin=subprocess.PIPE)
            try:
                fixture=config()
                fixture["outbounds"][0]={"protocol":"socks","tag":"direct","settings":{"address":"127.0.0.1","port":19844}}
                proc.stdin.write(json.dumps(fixture).encode());proc.stdin.close()
                for i in range(60):
                    if (d/"tags").exists():break
                    time.sleep(.1)
                time.sleep(.7)
                self.assertIsNone(proc.poll())
                x=fixture;del x["inbounds"]
                (d/"live.json").write_text(json.dumps(x))
                subprocess.run([launcher,"convert","pb","-o",d/"live.pb",d/"live.json"],check=True)
                self.assertIn(b'hermes-warp',(d/"live.pb").read_bytes())
                with socket.socket() as warp,socket.socket() as direct:
                    for s,p in [(warp,21819),(direct,19844)]:
                        s.bind(("127.0.0.1",p));s.listen();s.settimeout(3)
                    def request(port):
                        import uuid
                        c=socket.create_connection(("127.0.0.1",port),timeout=3)
                        self.addCleanup(c.close)
                        c.sendall(b'\x00'+uuid.UUID(UUID).bytes+b'\x00\x01'+(80).to_bytes(2,"big")+b'\x01\xc0\x00\x02\x01test' )
                    request(18081)
                    with direct.accept()[0] as target:self.assertEqual(target.recv(1),b'\x05')
                    request(18080)
                    with warp.accept()[0] as target:self.assertEqual(target.recv(1),b'\x05')
                    warp.close()
                    request(18080)
                    direct.settimeout(1.5)
                    with self.assertRaises(socket.timeout):direct.accept()
                self.assertIsNone(proc.poll())
            finally:
                proc.terminate();proc.wait(timeout=5)
if __name__=="__main__":unittest.main()
