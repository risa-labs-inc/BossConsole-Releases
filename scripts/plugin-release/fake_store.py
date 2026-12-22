#!/usr/bin/env python3
"""An in-memory plugin store with the candidate routes, for the tests and for a release rehearsal.

As a program it serves on a free port and prints the URL: `fake_store.py <file to write the URL to>`.
"""
import hashlib
import io
import json
import sys
import threading
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


class FakeStore:
    def __init__(self, candidates=True):
        self.has_candidates = candidates
        self.candidates, self.objects, self.versions = [], {}, {}
        self.calls, self.events, self.hook_headers = [], [], []
        self.failures = []  # statuses to answer with first, whatever is asked
        self.drop_after = None  # a path suffix whose next answer is lost after the work is done
        store = self

        class Handler(BaseHTTPRequestHandler):
            def handle_any(self):
                body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                store.calls.append(f'{self.command} {self.path}')
                if store.failures:
                    return self.answer(store.failures.pop(0), {'error': 'boom'})
                status, answer = store.route(self.command, self.path, body, self.headers)
                if store.drop_after and self.path.endswith(store.drop_after):
                    store.drop_after = None
                    return self.answer(503, {'error': 'lost'})
                self.answer(status, answer)

            do_GET = do_POST = do_PUT = handle_any

            def answer(self, status, answer):
                data = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def states(self):
        return [(c['version'], c['state'], c.get('reason')) for c in self.candidates]

    def route(self, method, target, body, headers):
        url = urlsplit(target)
        parts = url.path.strip('/').split('/')
        if parts[0] == 'hook':
            self.events += json.loads(body).get('events', [])
            self.hook_headers.append((dict(headers), body))
            return 202, {'accepted': True}
        if parts[0] == 'object':
            if method == 'GET':
                return 200, self.objects[parts[1]]
            if parts[1] in self.objects:
                return 400, {'error': 'Duplicate'}
            self.objects[parts[1]] = body
            return 200, {}
        if parts[0] == 'github':
            version = getattr(self, 'github_version', ('0.0.0', ''))
            if version[0] in self.versions:
                return 400, {'success': False, 'error': f'Version {version[0]} already exists'}
            self.versions[version[0]] = version[1]
            return 201, {'success': True}
        if len(parts) == 3 and parts[1] == 'download':
            return 200, {'sha256': self.versions.get(parts[2])}
        if parts[0] != 'candidate' or not self.has_candidates:
            return 404, {'error': 'Not Found'}
        if headers.get('X-API-Key') == '':
            return 401, {'success': False, 'error': 'Authentication required'}
        if len(parts) == 1:
            if method == 'GET':
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                rows = [c for c in self.candidates if c['pluginId'] == query['pluginId'] and c['state'] == query['state']]
                return 200, {'success': True, 'candidates': rows[::-1]}
            return self.create(json.loads(body))
        c = next((c for c in self.candidates if c['candidateId'] == parts[1]), None)
        if not c:
            return 404, {'success': False, 'code': 'candidate_not_found', 'error': 'Candidate not found'}
        if len(parts) == 2:
            return 200, {'success': True, 'candidate': {**c, 'downloadUrl': f'{self.url}/object/{c["candidateId"]}'}}
        return getattr(self, parts[2])(c, json.loads(body or b'{}'))

    def conflict(self, code):
        return 409, {'success': False, 'code': code, 'error': code}

    def create(self, new):
        same = ('pluginId', 'version', 'sha256', 'commit')
        c = next((c for c in self.candidates if c['state'] != 'withdrawn' and all(c[k] == new[k] for k in same)), None)
        status = 200
        if not c:
            if new['version'] in self.versions:
                return self.conflict('version_exists')
            c, status = {**new, 'candidateId': str(uuid.uuid4()), 'state': 'uploading'}, 201
            self.candidates.append(c)
        answer = {'success': True, 'candidateId': c['candidateId'], 'state': c['state']}
        if c['state'] == 'uploading':
            answer['uploadUrl'] = f'{self.url}/object/{c["candidateId"]}'
        return status, answer

    def ready(self, c, _):
        if c['state'] == 'withdrawn':
            return self.conflict('candidate_withdrawn')
        if c['state'] == 'uploading':
            data = self.objects.get(c['candidateId'])
            if data is None:
                return 502, {'success': False, 'code': 'jar_unreadable', 'error': 'no jar'}
            if hashlib.sha256(data).hexdigest() != c['sha256']:
                del self.objects[c['candidateId']]
                return 400, {'success': False, 'code': 'sha256_mismatch', 'error': 'other bytes'}
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                manifest = json.loads(z.read('META-INF/boss-plugin/plugin.json'))
            if (manifest['pluginId'], manifest['version']) != (c['pluginId'], c['version']):
                return 400, {'success': False, 'code': 'manifest_mismatch', 'error': 'other plugin'}
            c['state'] = 'ready'
        return 200, {'success': True, 'candidateId': c['candidateId'], 'state': c['state'], 'sha256': c['sha256']}

    def promote(self, c, body):
        if body['sha256'] != c['sha256']:
            return self.conflict('sha256_mismatch')
        if c['state'] != 'promoted':
            if c['state'] != 'ready':
                return self.conflict('candidate_withdrawn' if c['state'] == 'withdrawn' else 'candidate_not_ready')
            if c['version'] in self.versions:
                return self.conflict('version_exists')
            c['state'], self.versions[c['version']] = 'promoted', c['sha256']
        return 200, {'success': True, 'candidateId': c['candidateId'], 'state': 'promoted', 'version': c['version'], 'sha256': c['sha256']}

    def withdraw(self, c, body):
        if c['state'] == 'promoted':
            return self.conflict('already_promoted')
        if c['state'] != 'withdrawn':
            c['state'], c['reason'] = 'withdrawn', body['reason']
            self.objects.pop(c['candidateId'], None)
        return 200, {'success': True, 'candidateId': c['candidateId'], 'state': 'withdrawn'}


if __name__ == '__main__':
    fake = FakeStore()
    with open(sys.argv[1], 'w', encoding='utf-8') as out:
        out.write(fake.url)
    print(fake.url, flush=True)
    threading.Event().wait()
