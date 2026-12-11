"""Manual: return a stuck alert to the queue after confirming in Telegram it never arrived."""
import os
import re
import sys
import time
from daily_engine import release_undelivered
from github_history import GitHubHistory,StateStore


def main():
    prefix=os.getenv('EVENT_KEY_PREFIX','').strip().lower()
    if not re.fullmatch(r'[0-9a-f]{8,64}',prefix):raise SystemExit('EVENT_KEY_PREFIX must be 8-64 hex characters')
    store=StateStore(GitHubHistory(os.getenv('GITHUB_TOKEN','')))
    state=store.load()
    if state is None:raise SystemExit('No durable state')
    matches=[k for k in state['outbox'] if k.startswith(prefix)]
    if len(matches)!=1:raise SystemExit(f'Expected exactly one event for the prefix, found {len(matches)}')
    key=matches[0];event=state['outbox'][key]
    state=release_undelivered(state,key,now=int(time.time()),confirmation=os.getenv('CONFIRM',''))
    store.save(state)
    print(f"Released {event['fund']} {event['beforeDate']} -> {event['afterDate']} ({key[:12]}) back to pending")


if __name__=='__main__':sys.exit(main())
