import json, os, select, socket, subprocess, tempfile, threading, time, statistics
from pathlib import Path

ROOT = Path(r'D:\Skills\TheoVideoSummary')
OUT = Path(tempfile.mkdtemp(prefix='theo-git-benchmark-'))
SSH = r'C:/Program Files/Git/usr/bin/ssh.exe'
SOCAT = r'C:/Library/Software/Net/Proxy/socat/socat.exe'
HTTPS = 'https://github.com/tifish/TheoVideoSummary.git'
SSHU = 'git@github.com:tifish/TheoVideoSummary.git'

class Relay:
    def __init__(self):
        self.up = self.down = 0
        self.active = 0
        self.lock = threading.Lock()
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1',0))
        self.listener.listen()
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.accept,daemon=True).start()
    def accept(self):
        while True:
            try: client,_ = self.listener.accept()
            except OSError: return
            threading.Thread(target=self.pump,args=(client,),daemon=True).start()
    def pump(self,client):
        with self.lock: self.active += 1
        remote = None
        try:
            remote=socket.create_connection(('127.0.0.1',1980),timeout=15)
            remote.settimeout(None)
            peers={client:remote,remote:client}
            while peers:
                ready,_,_=select.select(list(peers),[],[],1)
                for s in ready:
                    data=s.recv(65536)
                    if not data: return
                    peers[s].sendall(data)
                    with self.lock:
                        if s is client: self.up+=len(data)
                        else: self.down+=len(data)
        except OSError: pass
        finally:
            client.close()
            if remote: remote.close()
            with self.lock: self.active-=1

relay=Relay()
proxy=f'"{SOCAT}" STDIO SOCKS4A:127.0.0.1:%h:%p,socksport={relay.port}'
ssh_cmd=f'"{SSH}" -o BatchMode=yes -o ConnectTimeout=20 -o ControlMaster=no -o ControlPath=none -o ProxyCommand=\'{proxy}\''
env=os.environ.copy()
env.update(GIT_TERMINAL_PROMPT='0',GCM_INTERACTIVE='never',GIT_SSH_COMMAND=ssh_cmd)
base=['git','-c',f'http.proxy=socks5h://127.0.0.1:{relay.port}','-c','http.lowSpeedLimit=1','-c','http.lowSpeedTime=30']
results=[]
def run(kind,proto,i,cmd,valid=(0,)):
    with relay.lock: up,down=relay.up,relay.down
    start=time.perf_counter()
    try:
        p=subprocess.run(cmd,cwd=ROOT,env=env,capture_output=True,timeout=90)
        elapsed=time.perf_counter()-start
        entry={'kind':kind,'protocol':proto,'run':i,'seconds':round(elapsed,4),'exit':p.returncode,
               'up_bytes':relay.up-up,'down_bytes':relay.down-down,'ok':p.returncode in valid}
        if not entry['ok']: entry['error']=p.stderr.decode(errors='replace')[-1200:]
        if kind=='tls': entry['timings']=p.stdout.decode(errors='replace').strip()
        if kind=='clone' and entry['ok']:
            pack=list(Path(cmd[-1]).glob('objects/pack/*.pack'))
            entry['pack_bytes']=sum(x.stat().st_size for x in pack)
        results.append(entry)
        print(json.dumps(entry),flush=True)
    except subprocess.TimeoutExpired:
        results.append({'kind':kind,'protocol':proto,'run':i,'ok':False,'error':'timeout'})
        print('timeout',kind,proto,flush=True)
    (OUT/'results.json').write_text(json.dumps({'output':str(OUT),'results':results},indent=2),encoding='utf-8')

print('OUTPUT '+str(OUT),flush=True)
for i in range(1,6):
    for proto in (['SSH','HTTPS'] if i%2 else ['HTTPS','SSH']):
        run('ls-remote',proto,i,base+['ls-remote',SSHU if proto=='SSH' else HTTPS])
for i in range(1,4):
    for proto in (['SSH','HTTPS'] if i%2 else ['HTTPS','SSH']):
        run('clone',proto,i,base+['clone','--bare',SSHU if proto=='SSH' else HTTPS,str(OUT/f'{proto}-{i}.git')])
for i in range(1,4):
    for proto in (['SSH','HTTPS'] if i%2 else ['HTTPS','SSH']):
        run('push-dry-run',proto,i,base+['push','--dry-run',SSHU if proto=='SSH' else HTTPS,'HEAD:refs/heads/main'])
for i in range(1,4):
    run('tls','HTTPS',i,['curl.exe','--silent','--show-error','--head','--output',os.devnull,
        '--proxy',f'socks5h://127.0.0.1:{relay.port}','--max-time','40',
        '--write-out','{"connect":%{time_connect},"tls_done":%{time_appconnect},"first_byte":%{time_starttransfer},"total":%{time_total}}',
        'https://github.com/tifish/TheoVideoSummary.git/info/refs?service=git-upload-pack'])
summary=[]
for kind in ['ls-remote','clone','push-dry-run','tls']:
    for proto in ['SSH','HTTPS']:
        rows=[r for r in results if r['kind']==kind and r['protocol']==proto and r['ok']]
        if rows:
            summary.append({'kind':kind,'protocol':proto,'n':len(rows),
                'median_seconds':round(statistics.median(r['seconds'] for r in rows),4),
                'min_seconds':min(r['seconds'] for r in rows),'max_seconds':max(r['seconds'] for r in rows),
                'median_up_bytes':statistics.median(r['up_bytes'] for r in rows),
                'median_down_bytes':statistics.median(r['down_bytes'] for r in rows)})
data={'output':str(OUT),'results':results,'summary':summary,
 'notes':['SSH uses authenticated ssh.github.com:443 via SOCKS4A; HTTPS uses github.com:443 via SOCKS5h, same upstream proxy 127.0.0.1:1980.',
 'Counts are bytes between local client and proxy, including SOCKS negotiation and encrypted framing, excluding TCP/IP headers.',
 'ls-remote and clone HTTPS reads are public/anonymous; SSH reads authenticate. push-dry-run is authenticated only when credentials available.',
 'clone --bare excludes working-tree checkout; full repository transfer is small, so total throughput is dominated by startup.',
 'Independent processes, SSH multiplexing disabled. Sequential paired order alternates. Remote caches uncontrolled.']}
(OUT/'results.json').write_text(json.dumps(data,indent=2),encoding='utf-8')
print('SUMMARY '+json.dumps(summary),flush=True)
