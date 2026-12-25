"""Runs on the selected VPS through authenticated SSH, never accepts panel credentials."""
import hashlib
import io
import ipaddress
import json
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

APP = Path('/opt/pg-node')
ENV = APP / '.env'
DATA = Path('/var/lib/pg-node')
ROOT = DATA / 'hermes-warp'
BACKUP = APP / '.hermes-warp.env.bak'
UNIT = Path('/etc/systemd/system/hermes-warp.service')
SERVICE = UNIT.name
PROXY = 21819
COMPOSE = ['docker','compose','-f',str(APP/'docker-compose.yml')]
BIN = '/usr/local/bin/xray'
HOOK = str(ROOT/'launch.sh')
PINS = {
    'x86_64': ('amd64','b8af14794b4f11d2e50716bcdf03c1f7b7ccdeeae072b3861d8358d9beced6b8',
               '020468de7539ce70ef1bceaf7cde2e8c4f2ca6c3afb84642aabc5c97d9fc2a0d'),
    'aarch64': ('arm64','be6e8499dcf649f53120cb979efcdcb4712e859d17b037809e89b8c7d3e0215e',
                '6bc62f25981328edd3cfcfe6fe51b073f2d7e7710d7ef7fcdac28d4e384fc3d4')
}

def require(ok, code):
    if not ok:
        raise ValueError(code)

def command(*args, timeout=35, optional=False):
    p=subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                     stderr=subprocess.DEVNULL, timeout=timeout)
    if p.returncode and not optional:
        raise ValueError("command")
    return p.stdout.decode(errors="replace").strip() if not p.returncode else ""

def write(path, data, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as t:
        name=t.name
        t.write(data if isinstance(data,bytes) else data.encode())
        if path==ENV:
            st=path.stat()
            os.fchown(t.fileno(),st.st_uid,st.st_gid)
            mode=stat.S_IMODE(st.st_mode)
        os.fchmod(t.fileno(),mode)
    os.replace(name,path)

def download(url,digest):
    blob=subprocess.check_output(['curl','-q','-fsSL','--proto','=https','--proto-redir','=https',
        '--max-time','100','--max-filesize','134217728',url],timeout=110,stderr=subprocess.DEVNULL)
    require(hashlib.sha256(blob).hexdigest()==digest,'digest')
    return blob

def prepare():
    machine=platform.machine()
    require(machine in PINS,'platform')
    arch,ah,jh=PINS[machine]
    raw=download('https://github.com/patterniha/Aether/releases/download/v2.5.4/aether-linux-'+machine+'-musl.tar.gz',ah)
    with tarfile.open(fileobj=io.BytesIO(raw),mode='r:gz') as archive:
        member,=[m for m in archive if m.isfile() and Path(m.name).name.lower()=='aether']
        binary=archive.extractfile(member).read()
    jq=download('https://github.com/jqlang/jq/releases/download/jq-1.8.1/jq-linux-'+arch,jh)
    return binary,jq

def legacy_format(cid,real):
    flat={"address":"127.0.0.1","port":PROXY}
    for legacy in (False,True):
        settings={"servers":[flat]} if legacy else flat
        raw=json.dumps({"outbounds":[{"protocol":"socks","settings":settings}]})
        result=subprocess.run(['docker','exec','-i',cid,real,'run','-test','-c','stdin:'],
            input=raw.encode(),timeout=15,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        if result.returncode==0:return json.dumps(legacy)
    raise ValueError('layout')

def unit(cfg):
    return f"""[Unit]
Description=Hermes WARP local SOCKS
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0
[Service]
DynamicUser=yes
StateDirectory=hermes-warp
WorkingDirectory=/var/lib/hermes-warp
UMask=0077
ExecStart={ROOT}/aether --masque --{cfg['transport']} --ip {cfg['ip']} --scan balanced --masque-sni {cfg['sni']} --bind 127.0.0.1:{PROXY} --log-level warn
Restart=always
RestartSec=5
PrivateTmp=yes
ProtectHome=yes
ProtectSystem=strict
NoNewPrivileges=yes
CapabilityBoundingSet=
[Install]
WantedBy=multi-user.target
"""

def probe():
    try:
        start=time.monotonic()
        result=command('curl','-q','-fsS','--max-time','9','--noproxy','','--proxy',
                       f'socks5h://127.0.0.1:{PROXY}','https://www.cloudflare.com/cdn-cgi/trace',timeout=12)
        trace=dict(x.split('=',1) for x in result.splitlines() if '=' in x)
        if trace.get('warp') in ('on','plus'):
            return {'ip':str(ipaddress.ip_address(trace['ip'])),'ms':round((time.monotonic()-start)*1000)}
    except Exception:
        pass
    return None

def wait_for(fn,seconds):
    deadline=time.monotonic()+seconds
    while True:
        v=fn()
        if v or time.monotonic()>=deadline:
            return v
        time.sleep(3)

def container():
    return command(*COMPOSE,'ps','-q','node',optional=True)

def inspect_node(cid):
    require(bool(re.fullmatch('[a-f0-9]{12,64}',cid)),'node')
    d=json.loads(command('docker','inspect',cid))[0]
    require(d['HostConfig']['NetworkMode']=='host' and any(m['Destination']==str(DATA)
        and m['Source']==str(DATA) for m in d['Mounts']),'layout')
    env=dict(s.split('=',1) for s in d['Config']['Env'] if '=' in s)
    return env.get('XRAY_EXECUTABLE_PATH') or BIN

def listening(ports):
    live=set()
    for file in ('/proc/net/tcp','/proc/net/tcp6'):
        if not Path(file).exists():continue
        for row in Path(file).read_text().splitlines()[1:]:
            f=row.split()
            if f[3]=='0A':live.add(int(f[1].split(':')[-1],16))
    return all(int(p) in live for p in ports)

def health(cfg):
    cid=container()
    if not cid or not listening(cfg['ports']):return False
    try:
        if inspect_node(cid)!=HOOK:return False
        raw=command('docker','exec',cid,'cat','/tmp/hermes-warp-tags.json',optional=True)
        return bool(raw and len(json.loads(raw))==len(cfg['ports']))
    except Exception:
        return False

def recreate():
    pull=['--pull','never'] if COMPOSE[0]=='docker' else []
    command(*COMPOSE,'up','-d','--no-deps','--force-recreate',*pull,'node',timeout=100)

def restore_service(old):
    if old is not None:
        write(UNIT,old,0o644)
        command('systemctl','daemon-reload')
        command('systemctl','restart',SERVICE)
    else:
        command('systemctl','disable','--now',SERVICE,optional=True)
        UNIT.unlink(missing_ok=True)
        command('systemctl','daemon-reload')

def validate(cfg):
    require(cfg['ip'] in ('v4','v6','both') and cfg['transport'] in ('h2','h3'),'invalid')
    require(re.fullmatch(r'auto|(?=.{3,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}',cfg['sni']),'invalid')
    ports=cfg['ports']
    require(1<=len(ports)<=16 and len(set(ports))==len(ports) and all(
        re.fullmatch('[1-9][0-9]{0,4}',p) and int(p)<=65535 and int(p) not in (22,PROXY) for p in ports),'invalid')

def setup(cfg,files,old):
    validate(cfg)
    require(listening(cfg['ports']),'ports')
    cid=container()
    real=inspect_node(cid)
    before=ENV.read_bytes()
    previous=UNIT.read_bytes() if old else None
    if old:
        require(real==HOOK and before==managed(old),'drift')
        real=old['real']
        cfg['real']=real
    else:
        require(not ROOT.exists() and not BACKUP.exists() and not BACKUP.is_symlink() and not UNIT.exists() and not UNIT.is_symlink(),'conflict')
        require(real in (BIN,str(DATA/'xray-core/xray')),'layout')
        require(not listening([PROXY]),'conflict')
        cfg['real']=real
        try: binary,jq=prepare()
        except ValueError:raise
        except Exception:raise ValueError('download')
    changed=False
    if not old:ROOT.mkdir(mode=0o755)
    try:
        if not old:
            os.chmod(ROOT,0o755)
            write(ROOT/'aether',binary,0o755)
            write(ROOT/'jq',jq,0o755)
            write(ROOT/'real',real)
            write(ROOT/'launch.sh',files['launch.sh'],0o755)
            write(ROOT/'route.jq',files['route.jq'])
            write(BACKUP,before)
            command('docker','exec',cid,str(ROOT/'jq'),'--version')
            command('docker','exec',cid,real,'version')
            write(ROOT/'legacy',legacy_format(cid,real))
        write(UNIT,unit(cfg),0o644)
        command('systemctl','daemon-reload')
        command('systemctl','enable',SERVICE)
        command('systemctl','restart',SERVICE)
        result=wait_for(probe,95)
        require(result,'tunnel')
        require(ENV.read_bytes()==before,'drift')
        write(ROOT/'ports',json.dumps(cfg['ports']))
        changed=True
        write(ENV,managed(cfg))
        recreate()
        require(wait_for(lambda:health(cfg),80),'listener')
        time.sleep(3)
        require(health(cfg),'listener')
        write(ROOT/'settings.json',json.dumps(cfg))
        return {'ok':'enabled','config':cfg,'test':result}
    except Exception as err:
        try:
            if old:write(ROOT/'ports',json.dumps(old['ports']))
            if changed:
                write(ENV,before)
                recreate()
                require(wait_for(lambda:health(old) if old else (container() and inspect_node(container())==real and listening(cfg['ports'])),75),'rollback')
            restore_service(previous)
            if not old:
                shutil.rmtree(ROOT)
                BACKUP.unlink(missing_ok=True)
        except Exception:raise ValueError('rollback')
        raise err

def managed(cfg):
    original=BACKUP.read_bytes()
    return re.sub(rb'(?m)^[ \t]*(?:export[ \t]+)?XRAY_EXECUTABLE_PATH[ \t]*=.*$',b'',original)+(
        '\n# Hermes WARP\nXRAY_EXECUTABLE_PATH='+HOOK+'\n').encode()

def remove(old):
    # Ports may have been retired in the panel since activation.
    previously_listening=[p for p in old['ports'] if listening([p])]
    require(ENV.read_bytes()==managed(old),'drift')
    write(ENV,BACKUP.read_bytes())
    try:
        recreate()
        require(wait_for(lambda:container() and inspect_node(container())==old['real'] and listening(previously_listening),80),'listener')
    except Exception:
        write(ENV,managed(old))
        recreate()
        raise ValueError('rollback')
    restore_service(None)
    shutil.rmtree(ROOT)
    BACKUP.unlink()
    return {'ok':'removed'}

def main(action,cfg,files):
    os.umask(0o077)
    require(ENV.is_file() and not ENV.is_symlink() and (APP/'docker-compose.yml').is_file() and DATA.is_dir(),'node')
    require(not ROOT.is_symlink() and not BACKUP.is_symlink() and not UNIT.is_symlink(),'conflict')
    os.chdir(APP)
    if not command('docker','compose','version',optional=True):
        require(shutil.which('docker-compose'),'layout')
        COMPOSE[:2]=['docker-compose']
    path=ROOT/'settings.json'
    old=json.loads(path.read_text()) if path.is_file() else None
    if old:
        validate(old)
        require(BACKUP.is_file() and UNIT.is_file(),'drift')
    if action=='apply':return setup(cfg,files,old)
    if not old:
        require(not ROOT.exists(),'conflict')
        return {'ok':'absent'}
    if action=='remove':return remove(old)
    if action=='restart':
        command('systemctl','restart',SERVICE)
        test=wait_for(probe,95)
    else:test=probe()
    return {'ok':'status','config':old,'test':test,'routed':health(old)}
