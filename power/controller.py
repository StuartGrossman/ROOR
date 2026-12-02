"""External Fly power controller. Default mode observes; never stops machines.

Wake-only mode establishes the external controller first. Active mode also
requires this controller process to have actually started each stopped target
and obtained a successful audit afterward. No broker keys leave the target.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import time
import threading
import urllib.error
import urllib.request
import zlib

from probe import moment, NoRedirect

ROOT = Path(__file__).resolve().parent
TARGETS = (
    dict(profile='enceladus', app='stu-enceladus-s2-paper', machine='d8952d5a152768',
         token_env='ENCELADUS_FLY_TOKEN'),
    dict(profile='core', app='wispy-song-231', machine='8d9625df215e98',
         token_env='CORE_FLY_TOKEN'),
)


def choose_action(machine_state, now, deadline, evidence, mode, wake_verified):
    if mode not in ('observe', 'wake', 'active'):
        raise ValueError('Unknown power mode')
    if mode == 'observe':
        return 'observe'
    if machine_state in ('stopped', 'suspended'):
        # Lost/restarted controller => wake conservatively, even overnight.
        return 'start' if deadline is None or now >= deadline else 'wait'
    if machine_state != 'started':
        return 'wait'
    if mode != 'active' or not wake_verified or evidence is None:
        return 'keep_running'
    try:
        fresh = 0 <= (now-moment(evidence['observed_at'])).total_seconds() <= 60
        wake = moment(evidence['next_wake_at'])
        valid_wake = now+timedelta(minutes=5) < wake <= now+timedelta(days=7)
        if fresh and valid_wake and evidence['eligible_to_stop'] is True and evidence['blockers'] == []:
            return 'stop'
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return 'keep_running'


def remote_command(profile):
    sources = {'probe': (ROOT/'probe.py').read_text(),
               'policy': (ROOT.parent/'core/power_policy.py').read_text()}
    encoded = base64.b64encode(zlib.compress(json.dumps(sources).encode())).decode()
    code = (
        "import base64,json,zlib;"
        "s=json.loads(zlib.decompress(base64.b64decode('"+encoded+"')));"
        "p={};exec(compile(s['policy'],'<power-policy>','exec'),p);"
        "q={};exec(compile(s['probe'],'<read-only-power-probe>','exec'),q);"
        "q['run']("+repr(profile)+",p['assess'])"
    )
    return shlex.join(['python', '-B', '-c', code])


class CredentialMissing(RuntimeError):
    pass


class Fly:
    def __init__(self, target):
        self.base = 'https://api.machines.dev/v1/apps/'+target['app']+'/machines/'+target['machine']
        self.token = os.environ.get(target['token_env'], '')
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def call(self, method='GET', path='', payload=None):
        if not self.token:
            raise CredentialMissing()
        body = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(self.base+path, data=body, method=method,
            headers={'Authorization': 'Bearer '+self.token, 'Content-Type': 'application/json'})
        with self.opener.open(request, timeout=55) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}

    def audit(self, profile):
        result = self.call('POST', '/exec', {'cmd': remote_command(profile), 'timeout': 45})
        # Missing completion evidence is not success. Do not log raw output.
        if result.get('exit_code') != 0 or result.get('exit_signal') or result.get('stderr'):
            raise ValueError('Probe did not complete cleanly')
        evidence = json.loads(result['stdout'])
        if evidence['profile'] != profile:
            raise ValueError('Wrong audit profile')
        return evidence


def log(target, **fields):
    print(json.dumps(dict(at=datetime.now(timezone.utc).isoformat(),
                         app=target['app'], **fields)), flush=True)


class TargetController:
    def __init__(self, target, mode, api=None):
        self.target, self.mode = target, mode
        self.api = api if api is not None else Fly(target)
        self.next_wake = None
        self.start_requested = False
        self.wake_verified = False
        self.commission_attempted = False

    def cycle(self):
        target = self.target
        evidence = None
        try:
            machine = self.api.call()
            if machine['id'] != target['machine']:
                raise ValueError('Wrong machine')
            state = machine['state']
            if state == 'started':
                evidence = self.api.audit(target['profile'])
                # A valid future wake indicates successful broker/calendar reads.
                # Strategy-specific stop blockers can still keep the bot awake.
                if self.start_requested and evidence.get('next_wake_at'):
                    now = datetime.now(timezone.utc)
                    if 0 <= (now-moment(evidence['observed_at'])).total_seconds() <= 60:
                        self.wake_verified = True
                        self.start_requested = False
                        log(target, event='wake_verified')
            now = datetime.now(timezone.utc)
            action = choose_action(state, now, self.next_wake, evidence, self.mode, self.wake_verified)
            # Commission automatically only in a freshly verified safe shutdown
            # window. Keep no overnight deadline until a real restart is proven.
            # One attempt per controller boot; an uncertain outcome never loops
            # through repeated stops of a running trader.
            if (action == 'keep_running' and self.mode == 'active' and not self.wake_verified
                    and not self.commission_attempted
                    and choose_action(state, now, None, evidence, 'active', True) == 'stop'):
                action = 'commission'
            if action == 'start':
                self.api.call('POST', '/start', {})
                self.start_requested = True
                self.next_wake = None
            elif action == 'commission':
                # Starting an already running Machine is idempotent; verify
                # the start route before the guarded stop/start exercise.
                self.api.call('POST', '/start', {})
                self.commission_attempted = True
                self.next_wake = None
                self.api.call('POST', '/stop', {'signal': 'SIGTERM', 'timeout': '60s'})
            elif action == 'stop':
                self.next_wake = moment(evidence['next_wake_at'])
                try:
                    self.api.call('POST', '/stop', {'signal': 'SIGTERM', 'timeout': '60s'})
                except Exception:
                    # Outcome unknown: next successful cycle wakes it, not leaves
                    # an unverified stop asleep until the following trading day.
                    self.next_wake = None
                    raise
            log(target, state=state, action=action, mode=self.mode,
                wake_verified=self.wake_verified,
                next_wake_at=self.next_wake.isoformat() if self.next_wake else None,
                blockers=evidence.get('blockers') if evidence else None,
                diagnostics=evidence.get('diagnostics') if evidence else None)
        except Exception as exc:
            # Exception strings and HTTP response bodies may contain secrets.
            log(target, event='controller_error', error_type=type(exc).__name__,
                http_status=exc.code if isinstance(exc, urllib.error.HTTPError) else None)


class Health(BaseHTTPRequestHandler):
    last_cycle = time.monotonic()

    def do_GET(self):
        if self.path != '/health':
            self.send_error(404)
            return
        healthy = time.monotonic()-Health.last_cycle < 180
        self.send_response(200 if healthy else 503)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(b'{"ok":true}' if healthy else b'{"ok":false}')

    def log_message(self, *args):
        pass


def main():
    mode = os.environ.get('POWER_MODE', 'observe')
    if mode not in ('observe', 'wake', 'active'):
        raise ValueError('Invalid POWER_MODE')
    controllers = [TargetController(target, mode) for target in TARGETS]
    server = ThreadingHTTPServer(('0.0.0.0', 8080), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with ThreadPoolExecutor(max_workers=len(controllers)) as pool:
        while True:
            started = time.monotonic()
            # A slow audit in one app must not serialize another app's wake.
            list(pool.map(lambda controller: controller.cycle(), controllers))
            Health.last_cycle = time.monotonic()
            time.sleep(max(1, 30-(time.monotonic()-started)))


if __name__ == '__main__':
    main()
