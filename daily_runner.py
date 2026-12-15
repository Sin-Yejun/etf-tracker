"""Daily private ETF disclosures. Scheduled/dispatched sends only; manual invocation is dry-run."""
import base64
import datetime as dt
from copy import deepcopy
import hashlib
import json
import os
import re
import sys
import time
from zoneinfo import ZoneInfo
from etf_collector.collect import download
from etf_collector.core import FUNDS,parse_official,source_url
from cu_validation import SOURCES,fetch_evidence,current_profile,parse_cu,CUError
from daily_engine import new_state,ingest_collection,pending_parts,begin_send,finish_send,recover_inflight,recipient_key
from github_history import GitHubHistory,StateStore,HistoryError
from telegram_test_send import request,EXPECTED_BOT

LOOKBACK_DAYS=7
MAX_SEND_PARTS=8
# Issuers that refuse GitHub-hosted runners; the home server fetches their raw
# responses before dispatch (home-server/relay_koact.py).
RELAY_FUNDS=('koact',)


def load_relay(history,fund,today):
    """Today's home-server relay of exact issuer responses, or None."""
    try:
        relay=json.loads(history.read(f'runtime/relay/{fund}/{today.isoformat()}.json') or b'null')
        fetched=dt.datetime.fromisoformat(relay['fetchedAt'])
        if (relay.get('version')!=1 or relay.get('fund')!=fund or relay.get('relayDate')!=today.isoformat()
                or fetched.tzinfo is None or fetched.astimezone(ZoneInfo('Asia/Seoul')).date()!=today
                or not isinstance(relay.get('disclosures'),list) or not isinstance(relay.get('cuEvidence'),dict)):
            return None
        return relay
    except Exception:
        return None


def _relay_body(entry,url):
    if not isinstance(entry,dict) or entry.get('url')!=url or entry.get('httpStatus') is None:
        raise ValueError('Relay entry missing or not for the exact issuer URL')
    raw=base64.b64decode(entry.get('body',''),validate=True)
    if hashlib.sha256(raw).hexdigest()!=entry.get('sha256'):raise ValueError('Relay body digest mismatch')
    return raw


def relay_sources(relay,fund):
    """fetch/cu_fetch stand-ins that replay relayed responses; parsing and validation are unchanged."""
    entries={e.get('date'):e for e in relay['disclosures'] if isinstance(e,dict)}
    def fetch(f,date):
        entry=entries.get(date);raw=_relay_body(entry,source_url(f,date))
        return raw,{'httpStatus':entry['httpStatus'],'contentType':entry.get('contentType',''),'contentDisposition':entry.get('contentDisposition',''),'responseUrl':entry.get('responseUrl'),'via':'home_server_relay'}
    def cu_fetch(f):
        entry=relay['cuEvidence']
        try:
            raw=_relay_body(entry,SOURCES[f])
            if entry['httpStatus']!=200 or entry.get('responseUrl')!=SOURCES[f]:raise ValueError()
            return raw
        except Exception:raise CUError('Relayed CU source unavailable') from None
    return fetch,cu_fetch,relay['cuEvidence'].get('fetchedAt')

def latest_collection(fund,today,fetch=download,cu_fetch=fetch_evidence,historical_profiles=None,cu_observed_at=None):
    attempts=[]
    for age in range(LOOKBACK_DAYS):
        date=(today-dt.timedelta(days=age)).isoformat()
        try:
            raw,headers=fetch(fund,date)
            digest=hashlib.sha256(raw).hexdigest()
            if headers.get('httpStatus')!=200:
                attempts.append({'date':date,'status':'http_error','httpStatus':headers.get('httpStatus'),'sha256':digest});continue
            parsed=parse_official(raw,fund,date,headers.get('contentDisposition',''))
            collection={'fund':fund,'requestedDate':date,'asOf':date,'status':'verified_no_baseline','provenanceMode':'live_issuer_probe',
                        'collectedAt':dt.datetime.now(dt.timezone.utc).isoformat(),'sourceUrl':source_url(fund,date),'sha256':digest,
                        'originalKey':f'runtime/originals/{fund}/{date}/{digest}'+('.xlsx' if FUNDS[fund]['issuer']=='time' else '.xls'),
                        'response':headers,'errors':[],**parsed}
        except Exception:
            attempts.append({'date':date,'status':'download_or_validation_error'});continue
        attempts.append({'date':date,'status':'verified_source','sha256':digest})
        evidence=None
        cu_stage='cu_fetch_failed'
        try:
            evidence=cu_fetch(fund)
            cu_stage='cu_identity_schema_or_value_unverified'
            current_cu=parse_cu(fund,evidence)
            cu_stage='historical_cu_evidence_missing' if date!=today.isoformat() else 'cu_date_proof_unverified'
            try:profile=current_profile(fund,date,evidence,cu_observed_at)
            except CUError:
                previous=(historical_profiles or {}).get(date)
                if not isinstance(previous,dict) or str(previous.get('cu'))!=str(current_cu):raise
                profile=deepcopy(previous)
            collection['cu']=profile['cu']
            collection['cuDiagnostic']='fresh_date_profile' if date==today.isoformat() else 'stored_historical_profile'
        except Exception:
            profile=None
            collection['cuDiagnostic']=cu_stage
            if date!=today.isoformat():
                collection['status']='cu_unverified_historical';collection['errors']=['Historical CU evidence unavailable; not inferred from current undated page']
        return collection,raw,profile,evidence,attempts
    return {'fund':fund,'requestedDate':today.isoformat(),'asOf':None,'status':'source_error','errors':['No date-verified official disclosure in bounded lookback']},None,None,None,attempts


def validate_recipient(token,cid,call=request):
    if not re.fullmatch(r'\d{5,20}:[A-Za-z0-9_-]{20,100}',token or '') or not re.fullmatch(r'[1-9]\d{0,15}',cid or ''):
        raise ValueError('Required Telegram secrets are missing or invalid')
    me=call(token,'getMe',{})
    if not isinstance(me,dict) or me.get('is_bot') is not True or str(me.get('username','')).lower()!=EXPECTED_BOT:
        raise ValueError('Expected bot identity not confirmed')
    chat=call(token,'getChat',{'chat_id':int(cid)})
    if not isinstance(chat,dict) or chat.get('type')!='private' or type(chat.get('id')) is not int or chat['id']!=int(cid):
        raise ValueError('Configured private recipient not confirmed')


def dispatch_pending(state,store,token,cid,run_id,call=request,sleep=time.sleep,eligible_funds=None):
    sent=0
    for sequence in range(MAX_SEND_PARTS):
        eligible=[p for p in pending_parts(state,now=int(time.time())) if p['recipientKey']==recipient_key(cid) and (eligible_funds is None or p['fund'] in eligible_funds)]
        if not eligible:break
        part=eligible[0];attempt=f'{run_id}:{sequence}'
        claimed,ok=begin_send(state,part['eventKey'],part['partIndex'],now=int(time.time()),attempt_id=attempt)
        if not ok:break
        store.save(claimed)  # MUST succeed and read back before any submission.
        state=claimed
        try:
            result=call(token,'sendMessage',{'chat_id':int(cid),'text':part['text'],'link_preview_options':{'is_disabled':True},'allow_paid_broadcast':False})
            if not isinstance(result,dict) or type(result.get('message_id')) is not int or result['message_id']<=0 or not isinstance(result.get('chat'),dict) or result['chat'].get('id')!=int(cid):
                raise ValueError('Unverified acceptance')
            completed=finish_send(state,part['eventKey'],part['partIndex'],now=int(time.time()),attempt_id=attempt,outcome='sent',receipt={'messageId':result['message_id'],'recipientKey':recipient_key(cid)})
        except Exception:
            # Even explicit errors are conservatively quarantined here. No blind
            # retries; uncertainty blocks later events for the affected fund.
            completed=finish_send(state,part['eventKey'],part['partIndex'],now=int(time.time()),attempt_id=attempt,outcome='uncertain')
        store.save(completed) # If this fails, persisted sending -> uncertain next run.
        state=completed
        if completed['outbox'][part['eventKey']]['parts'][part['partIndex']]['state']=='sent':sent+=1
        sleep(1.2) # Per-recipient rate limit across both funds.
    return state,sent


def notice_text(notice):
    name=FUNDS[notice['fund']]['name']
    if notice['kind']=='unchanged':
        return (f"{name} 보유수량 변동 없음\n"
                f"공시 기준일: {notice['beforeDate']} → {notice['afterDate']}")
    return (f"{name} 오늘 새 공시 없음\n"
            f"최신 공시 기준일: {notice['afterDate']}")


def send_notice(notice,token,cid,call=request):
    result=call(token,'sendMessage',{'chat_id':int(cid),'text':notice_text(notice),'link_preview_options':{'is_disabled':True},'allow_paid_broadcast':False})
    if not isinstance(result,dict) or type(result.get('message_id')) is not int or result['message_id']<=0 or not isinstance(result.get('chat'),dict) or result['chat'].get('id')!=int(cid):
        raise ValueError('Unverified acceptance')
    return result['message_id']


def notice_already_sent(history,today,notice):
    """Same-day re-run guard based on the previous run report of this day.

    Snapshot acceptance already stops an 'unchanged' notice from repeating on
    a later day (the same disclosure ingests as 'duplicate' afterwards). On a
    same-day scheduled re-run the notice kind degrades for the same disclosure
    date, so dedup keys on fund and disclosure date, not on the kind.
    """
    if history is None:return False
    try:previous=json.loads(history.read('runtime/latest-run.json') or b'null')
    except Exception:return False
    if not isinstance(previous,dict) or not str(previous.get('checkedAt','')).startswith(today.isoformat()):return False
    # 'already_sent_today' carries the guard forward to a third same-day run.
    if any(isinstance(n,dict) and n.get('status') in ('sent','already_sent_today') and n.get('fund')==notice['fund'] and n.get('afterDate')==notice['afterDate'] for n in previous.get('notices',[])):return True
    # An earlier run today already reported this disclosure as changed or
    # unchanged; a later 'no new disclosure' notice for it would be wrong.
    return any(isinstance(r,dict) and r.get('fund')==notice['fund'] and isinstance(r.get('outcome'),dict) and r['outcome'].get('status') in ('changed','unchanged') and r['outcome'].get('asOf')==notice['afterDate'] for r in previous.get('results',[]))


def run_failed(report):
    return any(r['outcome']['status'] in ('source_error','held') or not r['cuVerified'] for r in report['results']) or report.get('outboxNeedsReview',0)>0 or report.get('pendingUnsent',0)>0 or any(n.get('status')=='send_failed' for n in report.get('notices',[]))


def completed_today(history,today):
    """True when a scheduled-mode run already finished cleanly today.

    The delayed GitHub schedule is only a fallback for the 08:00 home-server
    trigger, so it stands down once that run succeeded.
    """
    try:previous=json.loads(history.read('runtime/latest-run.json') or b'null')
    except Exception:return False
    if not isinstance(previous,dict) or previous.get('mode')!='scheduled' or not str(previous.get('checkedAt','')).startswith(today.isoformat()):return False
    try:return not run_failed(previous)
    except Exception:return False


def fallback_slot_passed(now):
    """True when a delayed fallback run has crossed into the next KST day.

    The cron slot is 23:00 UTC, which is 08:00 KST. A fallback that starts
    before 08:00 KST is at least 16 hours late and belongs to the previous
    day's slot, so it must not collect or send for the new day.
    """
    return now.astimezone(ZoneInfo('Asia/Seoul')).time()<dt.time(8,0)


def run(dry_run=True,fallback=False,now=None):
    now=now or dt.datetime.now(ZoneInfo('Asia/Seoul'));today=now.date()
    if fallback and not dry_run and fallback_slot_passed(now):
        print('Fallback schedule: started after midnight KST for an earlier slot; nothing to do');return 0
    if not dry_run and today.weekday()>4:
        print('Outside approved Korean weekday; no collection or send');return 0
    token=os.getenv('TELEGRAM_BOT_TOKEN','') if not dry_run else ''
    cid=os.getenv('TELEGRAM_CHAT_ID','') if not dry_run else '1'
    history=store=None
    if dry_run:state=new_state()
    else:
        history=GitHubHistory(os.getenv('GITHUB_TOKEN',''))
        if fallback and completed_today(history,today):
            print('Fallback schedule: today\'s run already completed; nothing to do');return 0
        validate_recipient(token,cid)
        store=StateStore(history)
        loaded=store.load()
        state=new_state() if loaded is None else loaded
        state=recover_inflight(state,now=int(time.time()));store.save(state)
    run_id=os.getenv('GITHUB_RUN_ID','local')+'-'+os.getenv('GITHUB_RUN_ATTEMPT','1')
    if not re.fullmatch(r'[A-Za-z0-9-]+',run_id):raise ValueError('Invalid run identity')
    report={'runId':run_id,'checkedAt':now.isoformat(),'mode':'dry_run' if dry_run else 'scheduled','results':[]}
    notices=[]
    for fund in FUNDS:
        prior={date:snap.get('cuProfile') for date,snap in state.get('funds',{}).get(fund,{}).get('snapshots',{}).items()}
        fetch,cu_fetch,observed,via=download,fetch_evidence,None,'direct'
        if history and fund in RELAY_FUNDS:
            relay=load_relay(history,fund,today)
            if relay:fetch,cu_fetch,observed=relay_sources(relay,fund);via='home_server_relay'
        collection,raw,profile,evidence,attempts=latest_collection(fund,today,fetch,cu_fetch,historical_profiles=prior,cu_observed_at=observed)
        if history and raw is not None:
            history.immutable(collection['originalKey'],raw)
            if evidence is not None:
                key=f"runtime/cu-evidence/{fund}/{hashlib.sha256(evidence).hexdigest()}.bin"
                history.immutable(key,evidence)
                if profile and isinstance(profile.get('evidence'),dict) and profile['evidence'].get('sha256')==hashlib.sha256(evidence).hexdigest():
                    profile['evidence']['originalKey']=key
        state,outcome=ingest_collection(state,collection,cid,profile,now=int(time.time()))
        if store:store.save(state)
        report['results'].append({'fund':fund,'outcome':outcome,'attempts':attempts,'cuVerified':profile is not None,'cuDiagnostic':collection.get('cuDiagnostic','not_checked'),'sourceStatus':collection['status'],'sourceVia':via})
        if outcome['status']=='unchanged':
            notices.append({'fund':fund,'kind':'unchanged','beforeDate':outcome['beforeDate'],'afterDate':outcome['asOf']})
        elif outcome['status']=='duplicate' and outcome.get('asOf'):
            notices.append({'fund':fund,'kind':'no_new_disclosure','afterDate':outcome['asOf'],'today':today.isoformat()})
        print(f"{fund}: {outcome['status']} · source {outcome.get('asOf') or 'unverified'}")
        print(json.dumps({'fund':fund,'sourceVia':via,'sourceStatus':collection['status'],'cuDiagnostic':collection.get('cuDiagnostic','not_checked'),'reason':outcome.get('reason'),'attempts':[{k:a[k] for k in ('date','status','httpStatus') if k in a} for a in attempts]},ensure_ascii=False,sort_keys=True))
    report['acceptedMessages']=0
    if not dry_run:
        # No fresh changed disclosure this run: do not send old queued data on
        # a holiday, duplicate disclosure, or source-failure-only run.
        if any(r['outcome']['status']=='changed' for r in report['results']):
            state,report['acceptedMessages']=dispatch_pending(state,store,token,cid,run_id,eligible_funds={r['fund'] for r in report['results'] if r['outcome']['status']=='changed'})
        # No-change confirmations are sent only after the snapshot was already
        # persisted above, so a later run cannot re-derive the same notice:
        # the same disclosure then ingests as 'duplicate' for a past date, and
        # same-day re-runs are filtered by notice_already_sent.
        report['notices']=[]
        for notice in notices:
            entry={'fund':notice['fund'],'kind':notice['kind'],'afterDate':notice['afterDate']}
            if notice_already_sent(history,today,notice):
                report['notices'].append({**entry,'status':'already_sent_today'});continue
            try:
                entry['messageId']=send_notice(notice,token,cid);entry['status']='sent'
            except Exception:
                entry['status']='send_failed'
            report['notices'].append(entry)
            time.sleep(1.2) # Same per-recipient pacing as dispatch_pending.
        report['noticeMessages']=sum(n['status']=='sent' for n in report['notices'])
        report['pendingBacklog']=sum(event['state'] in ('pending','retry_wait') for event in state['outbox'].values())
        # Backlog for a fund with no fresh change today is waiting by design (it goes out on
        # that fund's next changed disclosure), so only a fund we tried to send for fails the run.
        changed={r['fund'] for r in report['results'] if r['outcome']['status']=='changed'}
        report['pendingUnsent']=sum(event['state'] in ('pending','retry_wait') and event['fund'] in changed for event in state['outbox'].values())
        report['outboxNeedsReview']=sum(event['state'] in ('uncertain','blocked') or bool(event.get('holdReason')) for event in state['outbox'].values())
        report['runUrl']='https://github.com/Sin-Yejun/etf-tracker/actions/runs/'+os.getenv('GITHUB_RUN_ID','')
        report_bytes=(json.dumps(report,ensure_ascii=False,sort_keys=True)+'\n').encode()
        history.immutable(f'runtime/runs/{run_id}.json',report_bytes)
        history.put('runtime/latest-run.json',report_bytes,history.read('runtime/latest-run.json'))
    print('No messages sent in dry-run' if dry_run else 'Scheduled run recorded; accepted messages: '+str(report['acceptedMessages']))
    return int(run_failed(report))


def main():
    try:
        event=os.getenv('GITHUB_EVENT_NAME')
        if os.getenv('GITHUB_REPOSITORY')!='Sin-Yejun/etf-tracker' or os.getenv('GITHUB_REF')!='refs/heads/main':
            raise ValueError('Exact repository main-branch workflow required')
        # repository_dispatch comes from the home-server timer (on-time 08:00 KST);
        # schedule remains as a delayed fallback that stands down once today's run succeeded.
        if event not in ('schedule','repository_dispatch','workflow_dispatch'):raise ValueError('Unsupported trigger')
        return run(dry_run=event=='workflow_dispatch',fallback=event=='schedule')
    except BaseException as error:
        # HistoryError and engine ValueErrors carry fixed, non-secret messages.
        if isinstance(error,(HistoryError,ValueError,CUError)):print('Stop reason: '+type(error).__name__+': '+str(error))
        else:print('Stop reason: '+type(error).__name__)
        print('Daily run stopped safely. Do not infer unchanged holdings or retry an uncertain send. Inspect persisted status; no secret diagnostics are printed.')
        return 1
if __name__=='__main__':sys.exit(main())
