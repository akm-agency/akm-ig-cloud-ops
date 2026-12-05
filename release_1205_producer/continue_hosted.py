"""Hand the bounded Dec 5 production shift to the next hosted runner without a laptop."""
import json,os,time
from datetime import datetime,timedelta,timezone
from pathlib import Path
from urllib.request import Request,urlopen

def run():
    if os.environ.get('GITHUB_REPOSITORY')!='akm-agency/akm-ig-cloud-ops':return
    if datetime.now(timezone(timedelta(hours=3))).date().isoformat()!='2026-12-05':return
    f=Path('cloud_state/dec05_editor/continuation.json')
    if not f.exists():return
    rec=json.loads(f.read_text(encoding='utf8'))
    if rec.get('run_id')!=os.environ.get('GITHUB_RUN_ID') or rec.get('continue') is not True:return
    endpoint='https://api.github.com/repos/akm-agency/akm-ig-cloud-ops/actions/workflows/dec05-editor.yml'
    headers={'Authorization':'Bearer '+os.environ['GITHUB_TOKEN'],'Accept':'application/vnd.github+json','Content-Type':'application/json'}
    def queued():
        with urlopen(Request(endpoint+'/runs?per_page=24',headers=headers),timeout=18) as res:runs=json.load(res)['workflow_runs']
        return any(r['status'] in {'queued','pending','requested','waiting'} for r in runs)
    if queued():
        print('A queued production run already owns the next pass.');return
    delay=int(rec.get('retry_delay_seconds',0))
    if delay:
        if delay not in (480,900):raise ValueError('Unexpected provider retry delay')
        print('Waiting before another real provider probe.',flush=True)
        for _ in range(delay//60):
            time.sleep(60)
            if datetime.now(timezone(timedelta(hours=3))).date().isoformat()!='2026-12-05':return
            if queued():print('A queued production run owns the retry.');return
    data=json.dumps({'ref':'main','inputs':{'account':'all','limit':'8'}}).encode()
    with urlopen(Request(endpoint+'/dispatches',data=data,headers=headers,method='POST'),timeout=18) as res:
        if res.status!=204:raise ValueError('Continuation dispatch was not accepted')
    print('Dispatched next hosted pass for',len(rec.get('remaining_accounts',[])),'open accounts.')
if __name__=='__main__':run()
