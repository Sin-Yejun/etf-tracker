import unittest
from daily_engine import release_undelivered,pending_parts,_aggregate

def state_with(states):
    parts=[{'partKey':f'k:{i}','index':i,'text':'t','state':s,'attempts':[{'attemptId':f'a{i}','startedAt':1,'outcome':s}] if s!='pending' else []} for i,s in enumerate(states)]
    for p in parts:
        if p['state']!='pending':p.update(attemptId=p['attempts'][0]['attemptId'],startedAt=1)
    event={'recipientKey':'r','fund':'time','afterDate':'2026-12-04','beforeDate':'2026-12-03','parts':parts,'state':'pending'}
    event['state']=_aggregate(event)
    return {'schemaVersion':1,'funds':{},'outbox':{'k':event},'updatedAt':1}

class ReleaseTests(unittest.TestCase):
    def test_requires_confirmation(self):
        with self.assertRaises(ValueError):release_undelivered(state_with(['uncertain']),'k',now=10,confirmation='yes')
    def test_uncertain_and_sending_return_to_pending(self):
        for s in ('uncertain','sending'):
            out=release_undelivered(state_with([s]),'k',now=10,confirmation='NOT_DELIVERED')
            self.assertEqual(out['outbox']['k']['state'],'pending')
            self.assertEqual(out['outbox']['k']['parts'][0]['attempts'][0]['outcome'],'not_delivered_confirmed')
            self.assertEqual(len(pending_parts(out,now=10)),1)
    def test_sent_parts_untouched(self):
        out=release_undelivered(state_with(['sent','uncertain']),'k',now=10,confirmation='NOT_DELIVERED')
        self.assertEqual([p['state'] for p in out['outbox']['k']['parts']],['sent','pending'])
    def test_nothing_stuck_is_an_error(self):
        with self.assertRaises(ValueError):release_undelivered(state_with(['sent']),'k',now=10,confirmation='NOT_DELIVERED')
    def test_unknown_key(self):
        with self.assertRaises(ValueError):release_undelivered(state_with(['uncertain']),'x',now=10,confirmation='NOT_DELIVERED')
if __name__=='__main__':unittest.main()
