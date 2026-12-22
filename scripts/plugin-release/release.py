#!/usr/bin/env python3
"""Release a plugin while its tests run.

Used by plugin-package.yml and plugin-publish.yml. The jar is built and handed to the plugin store as a *candidate* while
the caller's tests are still running. Green tests publish exactly those bytes; red ones withdraw them, and nothing is
bumped, tagged or released.

    plan       Does this push need a release, and which version is it? Writes build.gradle.kts, never commits.
    candidate  Upload the built jar as a candidate. `latest` does not move.
    publish    Tests are green: promote the candidate, tag, make the GitHub release, record the version on the branch.
    withdraw   Tests are red, or the run was cancelled.

Every command can run again: a rerun finds what the last attempt finished and does the rest. No state is kept between
jobs except the jar and its version.

A store that has no candidates yet, or a jar over its 50 MiB limit, falls back to the old way: publish from the GitHub
release, after the tests.

Environment: GITHUB_REPOSITORY, GITHUB_SHA, GH_TOKEN, BOSS_STORE_PLUGIN_PUBLISH_KEY; optionally RELEASE_HOOK_URL and
RELEASE_HOOK_SECRET (release events, best effort), STORE_URL, and REHEARSAL=true, which makes no change on GitHub.
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

STORE_URL = 'https://api.risaboss.com/functions/v1/plugin-store'
STORE_LIMIT = 50 * 1024 * 1024
BUILD_FILE = 'build.gradle.kts'
VERSION_LINE = re.compile(r'^version = "([^"]*)"', re.M)
# These cannot reach the built jar; anything else releases. Dotfiles only at the root: one under src/main/resources ships.
NOT_SHIPPED = re.compile(r'\.(md|txt)$|^docs/|(^|/)(LICENSE|NOTICE)$|^(\.gitignore|\.gitattributes|\.editorconfig)$')
RETRY_WAITS = [2, 5, 15, 30, 60]


class Stop(Exception):
    """The release cannot go on. The message is shown on the run."""


def notice(text, level='notice'):
    print(f'::{level}::{text}', flush=True)


def run(*args, cwd=None, check=True):
    done = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if check and done.returncode:
        raise Stop(f'{" ".join(args[:3])} failed: {done.stderr.strip()[-400:]}')
    return done


def sha256_of(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def next_version(version, increment):
    major, minor, patch = version
    return {'patch': (major, minor, patch + 1), 'minor': (major, minor + 1, 0), 'major': (major + 1, 0, 0)}[increment]


def parse(version):
    m = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)', version or '')
    return tuple(map(int, m.groups())) if m else None


def text_of(version):
    return '.'.join(map(str, version))


# ---------------------------------------------------------------------------
# HTTP, the store, and the release events
# ---------------------------------------------------------------------------

def http(method, url, data=None, headers=None, waits=None, timeout=60):
    """(status, body). Network errors, 429 and 5xx are tried again with growing waits; status 0 is no answer at all."""
    waits = RETRY_WAITS if waits is None else waits
    for attempt in range(len(waits) + 1):
        try:
            request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as e:
            status, body, why = e.code, e.read(), f'HTTP {e.code}'
        except OSError as e:  # URLError, timeouts, resets
            status, body, why = 0, b'', type(e).__name__
        if status and status != 429 and status < 500:
            return status, body
        if attempt < len(waits):
            # The path only: an upload URL carries a token in its query.
            print(f'{method} {urllib.parse.urlsplit(url).path[:120]}: {why}; trying again in {waits[attempt]} s', flush=True)
            time.sleep(waits[attempt])
    return status, body


class NoCandidates(Exception):
    """This store does not have candidates (yet), or cannot take this jar as one."""


class Store:
    def __init__(self, url, key):
        self.url, self.key = url.rstrip('/'), key

    def call(self, method, path, payload=None):
        headers = {'X-API-Key': self.key}
        data = None
        if payload is not None:
            data, headers['Content-Type'] = json.dumps(payload).encode(), 'application/json'
        status, body = http(method, self.url + path, data, headers)
        try:
            answer = json.loads(body)
        except ValueError:
            answer = {}
        return status, answer if isinstance(answer, dict) else {}

    def candidate_call(self, method, path, payload=None):
        status, answer = self.call(method, path, payload)
        # A store without these routes answers 404 as well, but without a code.
        if status == 404 and 'code' not in answer:
            raise NoCandidates()
        return status, answer

    def candidates(self, plugin, state):
        query = urllib.parse.urlencode({'pluginId': plugin, 'state': state})
        status, answer = self.candidate_call('GET', f'/candidate?{query}')
        if status != 200:
            raise refused('list candidates', status, answer)
        return answer['candidates']


def refused(what, status, answer):
    return Stop(f'The store refused to {what}: HTTP {status} {answer.get("code", "")} {answer.get("error", "")}'.rstrip())


def post_events(plugin, version, *stages):
    """Tell the provisioner how far this release is: (stage, when or None for now, detail). Never fails a release."""
    url, secret = os.environ.get('RELEASE_HOOK_URL'), os.environ.get('RELEASE_HOOK_SECRET')
    if not url or not secret:
        print('No release hook configured; events not sent:', ', '.join(s[0] for s in stages))
        return
    now = int(time.time() * 1000)
    attempt = min(int(os.environ.get('GITHUB_RUN_ATTEMPT') or 1), 99)
    events = [{'target': f'{plugin}@{version}', 'release_id': None, 'stage': stage, 'ts': ts or now,
               'attempt': 1 if stage == 'ci_merge' else attempt, 'detail': detail} for stage, ts, detail in stages]
    body = json.dumps({'v': 1, 'kind': 'events', 'events': events}, separators=(',', ':')).encode()
    signature = hmac.new(secret.encode(), str(now).encode() + b'.' + body, hashlib.sha256).hexdigest()
    headers = {'Content-Type': 'application/json', 'X-Optimist-Timestamp': str(now),
               'X-Optimist-Signature': f'sha256={signature}'}
    status, _ = http('POST', url, body, headers, waits=[1, 4], timeout=5)
    if status not in (200, 202):
        notice(f'Release events not delivered (HTTP {status}); the release goes on.', 'warning')


# ---------------------------------------------------------------------------
# The jar
# ---------------------------------------------------------------------------

class Jar:
    def __init__(self, path):
        self.path = Path(path)
        self.size, self.sha256 = self.path.stat().st_size, sha256_of(path)
        with zipfile.ZipFile(path) as z:
            manifest = json.loads(z.read('META-INF/boss-plugin/plugin.json'))
        self.plugin, self.version = manifest['pluginId'], manifest['version']


def built_jar(folder, version):
    """The largest jar is the plugin: some projects also build a thin one."""
    jars = sorted(Path(folder).glob('*.jar'), key=lambda p: p.stat().st_size, reverse=True)
    if not jars:
        raise Stop(f'No jar in {folder}')
    jar = Jar(jars[0])
    if jar.version != version:
        raise Stop(f'{jars[0].name} says version {jar.version}, this release is {version}')
    return jar


# ---------------------------------------------------------------------------
# Git and GitHub
# ---------------------------------------------------------------------------

class Repo:
    def __init__(self, name, sha, rehearsal=False, cwd=None):
        self.name, self.sha, self.rehearsal, self.cwd = name, sha, rehearsal, cwd

    def git(self, *args, check=True, cwd=None):
        return run('git', *args, cwd=cwd or self.cwd, check=check)

    def merged_at(self):
        return int(self.git('show', '-s', '--format=%ct', self.sha).stdout.split()[-1]) * 1000

    def tags(self):
        """{version: commit} of the release tags on the remote."""
        out = {}
        for line in self.git('ls-remote', '--tags', 'origin').stdout.splitlines():
            sha, ref = line.split('\t')
            version = parse(ref.removeprefix('refs/tags/').removesuffix('^{}'))
            if version:
                out[version] = sha  # the peeled line of an annotated tag comes second and wins
        return out

    def release_of_this_commit(self, tags):
        """The version already tagged for this commit, by an earlier attempt of this run."""
        for version in sorted(tags, reverse=True)[:3]:
            self.git('fetch', '-q', '--no-tags', 'origin', tags[version])
            parents = self.git('show', '-s', '--format=%P', tags[version]).stdout.split()
            if parents == [self.sha] and self.changed(self.sha, tags[version]) == [BUILD_FILE]:
                return version
        return None

    def changed(self, before, after):
        # -z: no quoting, so a path with a space or an accent is still itself.
        return self.git('diff', '-z', '--name-only', before, after).stdout.split('\0')[:-1]

    def tag_release(self, version):
        """Tag a commit that is this one plus the version line, so the tag holds exactly the source in the jar."""
        tag, wanted, tags = f'v{version}', parse(version), self.tags()
        if wanted in tags:
            if self.release_of_this_commit(tags) != wanted:
                raise Stop(f'{tag} already exists for another commit')
            print(f'{tag} exists already.')
            return tags[wanted]
        commit = self.bump_commit(self.sha, version)
        done = self.push(commit, f'refs/tags/{tag}')
        if done:
            raise Stop(f'Could not push {tag}: {done}')
        return commit

    def bump_commit(self, parent, version):
        """A commit on `parent` that only changes the version line. The checkout is left alone."""
        with tempfile.TemporaryDirectory() as folder:
            tree = f'{folder}/tree'
            self.git('worktree', 'add', '-q', '--detach', tree, parent)
            try:
                write_version(Path(tree) / BUILD_FILE, version)
                self.git('add', BUILD_FILE, cwd=tree)
                self.git('-c', 'user.name=Risa Labs', '-c', 'user.email=enterprise@risalabs.ai', 'commit', '-q', '-m',
                         f'🔖 Bump version to {version} [skip ci]', cwd=tree)
                return self.git('rev-parse', 'HEAD', cwd=tree).stdout.strip()
            finally:
                self.git('worktree', 'remove', '--force', tree, check=False)

    def push(self, commit, ref):
        """'' when the ref took the commit, else why not. Never forces."""
        if self.rehearsal:
            print(f'[rehearsal] push {commit[:12]} to {ref}')
            return ''
        done = self.git('push', 'origin', f'{commit}:{ref}', check=False)
        return (done.stderr.strip()[-300:] or 'refused') if done.returncode else ''

    def record_version(self, branch, version, tagged):
        """Put the version line on the branch. The next version also counts tags, so failing here costs nothing."""
        for wait in (0, 2, 5):
            time.sleep(wait)
            self.git('fetch', '-q', '--no-tags', 'origin', branch)
            head = self.git('rev-parse', 'FETCH_HEAD').stdout.strip()
            current = parse(VERSION_LINE.search(self.git('show', f'{head}:{BUILD_FILE}').stdout).group(1))
            if current and current >= parse(version):
                print(f'{branch} already says {text_of(current)}.')
                return
            # When nothing landed since, the tagged commit itself is the branch's next one.
            if not self.push(tagged if head == self.sha else self.bump_commit(head, version), f'refs/heads/{branch}'):
                return
        notice(f'{branch} did not take the version bump to {version} (is it protected?). The release is complete, and '
               'the next version is counted from the tags.', 'warning')

    def gh(self, *args, check=True):
        return run('gh', *args, '-R', self.name, check=check)

    def notes(self, version):
        if self.rehearsal:
            return ''
        done = run('gh', 'api', f'repos/{self.name}/releases/generate-notes', '-f', f'tag_name=v{version}',
                   '-f', f'target_commitish={self.sha}', '-q', '.body', check=False)
        return done.stdout.strip() if done.returncode == 0 else ''

    def download_asset(self, version, folder):
        Path(folder).mkdir(parents=True, exist_ok=True)
        return self.gh('release', 'download', f'v{version}', '-p', '*.jar', '-D', str(folder), '--clobber',
                       check=False).returncode == 0

    def github_release(self, version, jar):
        """Create the release, or finish a half-made one. Never replaces published bytes."""
        tag = f'v{version}'
        if self.rehearsal:
            print(f'[rehearsal] GitHub release {tag} with {jar.path.name}')
            return
        seen = self.gh('release', 'view', tag, '--json', 'isDraft,assets', check=False)
        if seen.returncode:
            self.gh('release', 'create', tag, str(jar.path), '--verify-tag', '--title', tag, '--generate-notes', '--latest')
            return
        release = json.loads(seen.stdout)
        asset = next((a for a in release['assets'] if a['name'] == jar.path.name), None)
        same = asset and asset.get('digest') == f'sha256:{jar.sha256}'
        if asset and not same and not release['isDraft']:
            raise Stop(f'The GitHub release {tag} already has another {jar.path.name}')
        if not same:
            self.gh('release', 'upload', tag, str(jar.path), '--clobber')
        if release['isDraft']:
            self.gh('release', 'edit', tag, '--draft=false', '--latest')
        print(f'GitHub release {tag} is complete.')


def write_version(path, version):
    text, count = VERSION_LINE.subn(f'version = "{version}"', path.read_text(encoding='utf-8'), count=1)
    if not count:
        raise Stop(f'No version line in {path}')
    path.write_text(text, encoding='utf-8')


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def needs_release(repo, before):
    """Only a push that touches nothing but documents is skipped. In doubt, release: a redundant one is cheap."""
    if not before or set(before) == {'0'} or repo.git('cat-file', '-e', f'{before}^{{commit}}', check=False).returncode:
        return True
    changed = repo.changed(before, repo.sha)
    return not changed or any(not NOT_SHIPPED.search(p) for p in changed)


def plan(repo, store, plugin, increment, before, folder):
    """What this run releases. `built`: an earlier attempt already published it, and its jar is in `folder`."""
    if not needs_release(repo, before):
        notice('Nothing in this push reaches the built plugin; no release.')
        return {'skip': True, 'version': '', 'built': False}
    build_file = Path(repo.cwd or '.') / BUILD_FILE
    current = parse(VERSION_LINE.search(build_file.read_text(encoding='utf-8')).group(1))
    if not current:
        raise Stop(f'{BUILD_FILE} has no x.y.z version')
    tags = repo.tags()
    try:
        promoted = store.candidates(plugin, 'promoted')
    except NoCandidates:
        promoted = []

    # A rerun of a release that already went out finishes it, with the same version and the same bytes.
    mine = next((c for c in promoted if c['commit'] == repo.sha), None)
    tagged = repo.release_of_this_commit(tags)
    version = mine['version'] if mine else tagged and text_of(tagged)
    if version:
        write_version(build_file, version)
        built = fetch_released(store, repo, mine, version, folder)
        notice(f'{version} already went out from this commit; finishing it.')
        return {'skip': False, 'version': version, 'built': built}

    released = [current, *tags, *filter(None, (parse(c['version']) for c in promoted))]
    version = text_of(next_version(max(released), increment))
    write_version(build_file, version)
    return {'skip': False, 'version': version, 'built': False}


def fetch_released(store, repo, candidate, version, folder):
    if not candidate:
        return repo.download_asset(version, folder)
    status, answer = store.candidate_call('GET', f'/candidate/{candidate["candidateId"]}')
    body = b''
    if status == 200:
        status, body = http('GET', answer['candidate']['downloadUrl'], timeout=120)
    if status != 200 or hashlib.sha256(body).hexdigest() != candidate['sha256']:
        raise Stop(f'{version} is published, but the store did not return its jar, so the release cannot be finished')
    Path(folder).mkdir(parents=True, exist_ok=True)
    (Path(folder) / f'{repo.name.split("/")[-1]}-{version}.jar').write_bytes(body)
    return True


def ensure_candidate(store, repo, jar):
    """The jar's candidate, uploaded and verified, whatever earlier attempts left behind."""
    if jar.size > STORE_LIMIT:
        raise NoCandidates()
    payload = {'pluginId': jar.plugin, 'version': jar.version, 'sha256': jar.sha256, 'jarSize': jar.size,
               'repo': repo.name, 'commit': repo.sha, 'mergedAt': repo.merged_at()}
    for last in (False, True):
        status, made = store.candidate_call('POST', '/candidate', payload)
        if status not in (200, 201):
            raise refused('take the candidate', status, made)
        if made['state'] != 'uploading':
            return made
        # The URL takes one object and refuses a second: after a lost answer, that refusal means it is there.
        status, _ = http('PUT', made['uploadUrl'], jar.path.read_bytes(), {'Content-Type': 'application/java-archive'},
                         timeout=180)
        if status not in (200, 201, 400, 409):
            raise Stop(f'Uploading the jar failed: HTTP {status}')
        status, ready = store.candidate_call('POST', f'/candidate/{made["candidateId"]}/ready')
        if status == 200:
            return ready
        # Half an upload: the store dropped it, so send it once more.
        if ready.get('code') != 'sha256_mismatch' or last:
            raise refused('verify the jar', status, ready)


def supersede(store, repo, jar):
    """Older ready candidates of this repository are builds nobody will release: runs are queued, so theirs is over."""
    for c in store.candidates(jar.plugin, 'ready'):
        if c['repo'] == repo.name and c['sha256'] != jar.sha256:
            store.candidate_call('POST', f'/candidate/{c["candidateId"]}/withdraw', {'reason': 'superseded'})


def candidate(store, repo, jar):
    merged = ('ci_merge', repo.merged_at(), {'merge_sha': repo.sha})
    try:
        supersede(store, repo, jar)
        made = ensure_candidate(store, repo, jar)
    except NoCandidates:
        notice('The store cannot take this jar as a candidate. It is published after the tests, from the GitHub release.')
        post_events(jar.plugin, jar.version, merged)
        return
    post_events(jar.plugin, jar.version, merged, ('rc_published', None, {'sha256': jar.sha256}))
    print(f'Candidate {made["candidateId"]} is {made["state"]}: {jar.version} {jar.sha256}')


def withdraw(store, repo, plugin, version, sha256, reason):
    """Withdraw this commit's candidates that never became a release. Quiet when there is nothing to withdraw."""
    withdrawn = False
    try:
        for state in ('ready', 'uploading'):
            for c in store.candidates(plugin, state):
                if c['commit'] != repo.sha:
                    continue
                status, answer = store.candidate_call('POST', f'/candidate/{c["candidateId"]}/withdraw', {'reason': reason})
                if status != 200:
                    raise refused('withdraw the candidate', status, answer)
                print(f'Withdrew {c["version"]} ({c["candidateId"]}).')
                withdrawn = True
    except NoCandidates:
        pass
    if withdrawn and version and sha256:
        post_events(plugin, version, ('rc_withdrawn', None, {'sha256': sha256, 'reason': reason}))


def publish(store, repo, jar, branch):
    post_events(jar.plugin, jar.version, ('ci_tests_done', None, {}))
    published = ('published', None, {'sha256': jar.sha256, 'merge_sha': repo.sha})
    promoted = promote(store, repo, jar)
    # The fleet follows the store, so the store goes first. From here on a rerun finishes whatever is left.
    if promoted:
        post_events(jar.plugin, jar.version, published)
    tagged = repo.tag_release(jar.version)
    repo.github_release(jar.version, jar)
    if not promoted:
        publish_from_github(store, repo, jar)
        post_events(jar.plugin, jar.version, published)
    repo.record_version(branch, jar.version, tagged)


def promote(store, repo, jar):
    try:
        made = ensure_candidate(store, repo, jar)
        status, answer = store.candidate_call('POST', f'/candidate/{made["candidateId"]}/promote',
                                              {'sha256': jar.sha256, 'changelog': repo.notes(jar.version)[:5000]})
    except NoCandidates:
        return False
    if status != 200:
        raise refused('promote the candidate', status, answer)
    if answer['sha256'] != jar.sha256:
        raise Stop('The store promoted other bytes than were tested')
    print(f'{jar.version} is published in the store.')
    return True


def publish_from_github(store, repo, jar):
    """The old way, for a store without candidates or a jar over its limit."""
    if repo.rehearsal:
        print('[rehearsal] publish to the store from the GitHub release')
        return
    path, payload = '/github', {'githubUrl': f'https://github.com/{repo.name}'}
    if jar.size > STORE_LIMIT:
        path, payload['sha256'] = '/github/metadata', jar.sha256
    status, answer = store.call('POST', path, payload)
    if status == 400 and 'already exists' in answer.get('error', ''):
        _, info = store.call('GET', f'/{jar.plugin}/download/{jar.version}')
        if info.get('sha256') != jar.sha256:
            raise Stop(f'The store already has {jar.version} with other bytes')
        print(f'The store already has {jar.version}.')
    elif status not in (200, 201):
        raise refused('publish the release', status, answer)


def outputs(**values):
    lines = ''.join(f'{k}={str(v).lower() if isinstance(v, bool) else v}\n' for k, v in values.items())
    print(lines, end='', flush=True)
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as f:
            f.write(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=['plan', 'candidate', 'publish', 'withdraw'])
    parser.add_argument('--jar-dir', default='build/libs')
    parser.add_argument('--plugin', default='')
    parser.add_argument('--version', default='')
    parser.add_argument('--sha256', default='')
    parser.add_argument('--increment', default='patch', choices=['patch', 'minor', 'major'])
    parser.add_argument('--before', default='')
    parser.add_argument('--branch', default='main')
    parser.add_argument('--reason', default='tests_failed')
    args = parser.parse_args(argv)
    env = os.environ
    repo = Repo(env['GITHUB_REPOSITORY'], env['GITHUB_SHA'], env.get('REHEARSAL') == 'true')
    store = Store(env.get('STORE_URL') or STORE_URL, env.get('BOSS_STORE_PLUGIN_PUBLISH_KEY', ''))
    try:
        if args.command == 'plan':
            outputs(**plan(repo, store, args.plugin, args.increment, args.before, args.jar_dir))
        elif args.command == 'candidate':
            jar = built_jar(args.jar_dir, args.version)
            if jar.plugin != args.plugin:
                raise Stop(f'The jar is {jar.plugin}, not {args.plugin}')
            outputs(sha256=jar.sha256, size=jar.size)
            candidate(store, repo, jar)
        elif args.command == 'publish':
            jar = built_jar(args.jar_dir, args.version)
            if jar.sha256 != args.sha256:
                raise Stop(f'This jar is {jar.sha256}, the one that was packaged is {args.sha256}')
            publish(store, repo, jar, args.branch)
        else:
            withdraw(store, repo, args.plugin, args.version, args.sha256, args.reason)
    except Stop as e:
        notice(str(e), 'error')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
