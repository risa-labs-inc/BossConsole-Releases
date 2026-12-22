"""Tests for release.py: a real git remote in a temp folder, the fake store, and a stand-in for the gh command.

Run: python3 -m unittest discover -s scripts/plugin-release
"""
import contextlib
import hashlib
import hmac
import io
import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

import release
from fake_store import FakeStore

PLUGIN = 'ai.rever.test'


def git(cwd, *args):
    identity = ['-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'init.defaultBranch=main']
    return subprocess.run(['git', *identity, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class FakeRepo(release.Repo):
    """Real git; GitHub's releases are a dict."""
    releases = None

    def notes(self, version):
        return f'Notes for {version}'

    def github_release(self, version, jar):
        if self.fail_release:
            self.fail_release = False
            raise release.Stop('GitHub is down')
        self.releases.setdefault(version, jar.path.read_bytes())

    def download_asset(self, version, folder):
        if version not in self.releases:
            return False
        Path(folder).mkdir(parents=True, exist_ok=True)
        (Path(folder) / f'x-{version}.jar').write_bytes(self.releases[version])
        return True


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        release.RETRY_WAITS = [0, 0, 0]
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.remote, self.work = self.root / 'remote.git', self.root / 'work'
        git(self.root, 'init', '-q', '--bare', str(self.remote))
        git(self.remote, 'config', 'uploadpack.allowAnySHA1InWant', 'true')  # as GitHub does
        git(self.root, 'clone', '-q', str(self.remote), str(self.work))
        self.commit('build.gradle.kts', 'plugins {}\nversion = "1.2.3" // why\n')
        self.store = self.new_store()
        self.repo = self.repo_at()
        self.out = io.StringIO()
        redirect = contextlib.redirect_stdout(self.out)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        os.environ.update(RELEASE_HOOK_URL=f'{self.store.url}/hook', RELEASE_HOOK_SECRET='s' * 40, GITHUB_RUN_ATTEMPT='1')
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ('RELEASE_HOOK_URL', 'RELEASE_HOOK_SECRET')])

    def new_store(self, **options):
        store = FakeStore(**options)
        self.addCleanup(store.close)
        return store

    def commit(self, name, text, message='change'):
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(self.work, 'add', '-A')
        git(self.work, 'commit', '-q', '-m', message)
        git(self.work, 'push', '-q', 'origin', 'HEAD:main')

    def repo_at(self, sha=None, depth=None):
        """A fresh checkout, as actions/checkout makes it: the whole history to plan, one commit (depth=1) to publish."""
        sha = sha or git(self.remote, 'rev-parse', 'main')
        cwd = Path(tempfile.mkdtemp(dir=self.root))
        git(cwd, 'init', '-q')
        git(cwd, 'remote', 'add', 'origin', self.remote.as_uri())
        git(cwd, 'fetch', '-q', '--no-tags', *([f'--depth={depth}'] if depth else []), 'origin', sha)
        git(cwd, 'checkout', '-q', sha)
        repo = FakeRepo('owner/test-plugin', sha, cwd=str(cwd))
        repo.releases = getattr(getattr(self, 'repo', None), 'releases', None) or {}
        repo.fail_release = False
        return repo

    @property
    def client(self):
        return release.Store(self.store.url, 'key')

    def plan(self, repo=None, before='', increment='patch'):
        repo = repo or self.repo
        return release.plan(repo, self.client, PLUGIN, increment, before, Path(repo.cwd) / 'build/libs')

    def build(self, version, repo=None, salt=''):
        """What Gradle would leave in build/libs."""
        folder = Path((repo or self.repo).cwd) / 'build/libs'
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f'test-plugin-{version}.jar'
        with zipfile.ZipFile(path, 'w') as z:
            z.writestr('META-INF/boss-plugin/plugin.json', json.dumps({'pluginId': PLUGIN, 'version': version}))
            z.writestr('code', salt)
        return release.built_jar(folder, version)

    def publish(self, jar, repo=None):
        release.publish(self.client, repo or self.repo, jar, 'main')

    def main_version(self):
        return release.VERSION_LINE.search(git(self.remote, 'show', 'main:build.gradle.kts')).group(1)

    def tags(self):
        return git(self.remote, 'tag').split()

    def stages(self):
        return [e['stage'] for e in self.store.events]

    # --- green -------------------------------------------------------------

    def test_a_green_release_publishes_the_packaged_bytes_and_bumps_last(self):
        plan = self.plan()
        self.assertEqual(plan, {'skip': False, 'version': '1.2.4', 'built': False})
        self.assertIn('version = "1.2.4" // why', (Path(self.repo.cwd) / 'build.gradle.kts').read_text())
        jar = self.build('1.2.4')
        release.candidate(self.client, self.repo, jar)
        # While the tests run: a candidate, and nothing anybody can mistake for a release.
        self.assertEqual(self.store.states(), [('1.2.4', 'ready', None)])
        self.assertEqual((self.store.versions, self.tags(), self.main_version()), ({}, [], '1.2.3'))

        publisher = self.repo_at(depth=1)
        self.publish(jar, publisher)
        self.assertEqual(self.store.versions, {'1.2.4': jar.sha256})
        self.assertEqual(len(self.store.objects), 1, 'uploaded once')
        self.assertEqual(hashlib.sha256(publisher.releases['1.2.4']).hexdigest(), jar.sha256)
        self.assertEqual((self.tags(), self.main_version()), (['v1.2.4'], '1.2.4'))
        # Nothing landed in between: the tag is the branch's head, one commit over the merge.
        self.assertEqual(git(self.remote, 'rev-parse', 'v1.2.4'), git(self.remote, 'rev-parse', 'main'))
        self.assertEqual(git(self.remote, 'rev-parse', 'v1.2.4^'), self.repo.sha)
        self.assertEqual(self.stages(), ['ci_merge', 'rc_published', 'ci_tests_done', 'published'])

    def test_events_are_signed_and_carry_only_ids(self):
        self.plan()
        jar = self.build('1.2.4')
        release.candidate(self.client, self.repo, jar)
        headers, body = self.store.hook_headers[0]
        text = headers['X-Optimist-Timestamp'].encode() + b'.' + body
        self.assertEqual(headers['X-Optimist-Signature'], 'sha256=' + hmac.new(b's' * 40, text, hashlib.sha256).hexdigest())
        merge, rc = self.store.events
        self.assertEqual(merge, {'target': f'{PLUGIN}@1.2.4', 'release_id': None, 'stage': 'ci_merge',
                                 'ts': int(git(self.work, 'show', '-s', '--format=%ct')) * 1000, 'attempt': 1,
                                 'detail': {'merge_sha': self.repo.sha}})
        self.assertEqual(rc['detail'], {'sha256': jar.sha256})

    def test_a_lost_hook_does_not_stop_a_release(self):
        os.environ['RELEASE_HOOK_URL'] = 'http://127.0.0.1:9/hook'
        waits = release.time.sleep
        release.time.sleep = lambda s: None
        self.addCleanup(setattr, release.time, 'sleep', waits)
        self.plan()
        self.publish(self.build('1.2.4'))
        self.assertIn('1.2.4', self.store.versions)
        self.assertIn('not delivered', self.out.getvalue())

    # --- red ---------------------------------------------------------------

    def test_red_tests_withdraw_the_candidate_and_leave_no_trace(self):
        self.plan()
        jar = self.build('1.2.4')
        release.candidate(self.client, self.repo, jar)
        for _ in range(2):
            release.withdraw(self.client, self.repo_at(), PLUGIN, '1.2.4', jar.sha256, 'tests_failed')
        self.assertEqual(self.store.states(), [('1.2.4', 'withdrawn', 'tests_failed')])
        self.assertEqual((self.store.versions, self.tags(), self.main_version()), ({}, [], '1.2.3'))
        self.assertEqual(self.stages(), ['ci_merge', 'rc_published', 'rc_withdrawn'], 'told once')
        # The next merge reuses the number: nothing was burnt.
        self.commit('src.kt', 'fix')
        self.assertEqual(self.plan(self.repo_at())['version'], '1.2.4')

    def test_a_shard_that_passes_on_rerun_still_releases_after_the_withdrawal(self):
        self.plan()
        jar = self.build('1.2.4')
        release.candidate(self.client, self.repo, jar)
        release.withdraw(self.client, self.repo, PLUGIN, '1.2.4', jar.sha256, 'tests_failed')
        self.publish(jar, self.repo_at())
        self.assertEqual(self.store.versions, {'1.2.4': jar.sha256})
        self.assertEqual([s[1] for s in self.store.states()], ['withdrawn', 'promoted'])

    # --- a store that misbehaves ---------------------------------------------

    def test_a_failing_store_is_retried_and_publishes_once(self):
        self.plan()
        jar = self.build('1.2.4')
        self.store.failures = [503, 500, 429]
        release.candidate(self.client, self.repo, jar)
        self.store.drop_after = '/promote'  # it did promote, but the answer was lost
        self.publish(jar)
        self.assertEqual(self.store.versions, {'1.2.4': jar.sha256})
        self.assertEqual(self.store.states(), [('1.2.4', 'promoted', None)])

    def test_an_upload_whose_answer_was_lost_is_not_sent_twice(self):
        self.plan()
        jar = self.build('1.2.4')
        original = self.store.route

        def lose_first_upload(method, target, body, headers):
            answer = original(method, target, body, headers)
            if method == 'PUT' and not getattr(self, 'lost', False):
                self.lost = True
                return 502, {'error': 'gateway'}
            return answer

        self.store.route = lose_first_upload
        release.candidate(self.client, self.repo, jar)
        self.assertEqual(self.store.states(), [('1.2.4', 'ready', None)])

    def test_half_an_upload_is_sent_again(self):
        self.plan()
        jar = self.build('1.2.4')
        original = self.store.route

        def cut_first_upload(method, target, body, headers):
            if method == 'PUT' and not getattr(self, 'cut', False):
                self.cut, body = True, body[:10]
            return original(method, target, body, headers)

        self.store.route = cut_first_upload
        release.candidate(self.client, self.repo, jar)
        self.assertEqual(self.store.states(), [('1.2.4', 'ready', None)])

    def test_a_store_that_stays_down_fails_before_anything_is_tagged(self):
        self.plan()
        jar = self.build('1.2.4')
        self.store.failures = [503] * 50
        with self.assertRaises(release.Stop):
            release.promote(self.client, self.repo, jar)
        self.assertEqual((self.tags(), self.main_version()), ([], '1.2.3'))

    # --- reruns ----------------------------------------------------------------

    def test_a_rerun_after_a_half_finished_release_finishes_it(self):
        self.plan()
        jar = self.build('1.2.4')
        self.repo.fail_release = True
        with self.assertRaises(release.Stop):
            self.publish(jar)
        self.assertEqual((self.tags(), self.main_version()), (['v1.2.4'], '1.2.3'), 'published and tagged, no more')
        publisher = self.repo_at(self.repo.sha, depth=1)
        self.publish(jar, publisher)
        self.publish(jar, publisher)
        self.assertEqual((self.tags(), self.main_version()), (['v1.2.4'], '1.2.4'))
        self.assertEqual(self.store.versions, {'1.2.4': jar.sha256})

    def test_rerunning_every_job_after_a_release_reuses_its_version_and_bytes(self):
        self.plan()
        jar = self.build('1.2.4')
        self.publish(jar)
        again = self.repo_at(self.repo.sha)
        self.assertEqual(self.plan(again), {'skip': False, 'version': '1.2.4', 'built': True})
        same = release.built_jar(Path(again.cwd) / 'build/libs', '1.2.4')
        self.assertEqual(same.sha256, jar.sha256)
        release.candidate(self.client, again, same)
        self.publish(same, again)
        self.assertEqual((self.store.states(), self.tags()), ([('1.2.4', 'promoted', None)], ['v1.2.4']))

    def test_rebuilding_before_the_release_replaces_the_candidate(self):
        self.plan()
        release.candidate(self.client, self.repo, self.build('1.2.4', salt='first'))
        again = self.repo_at()
        self.assertEqual(self.plan(again)['version'], '1.2.4')
        jar = self.build('1.2.4', again, salt='second')
        release.candidate(self.client, again, jar)
        self.assertEqual(self.store.states(), [('1.2.4', 'withdrawn', 'superseded'), ('1.2.4', 'ready', None)])
        self.publish(jar, again)
        self.assertEqual(self.store.versions, {'1.2.4': jar.sha256})

    # --- two merges, and a branch that says no -----------------------------------

    def test_a_merge_that_lands_during_the_release_is_not_in_the_tag_and_gets_the_next_version(self):
        self.plan()
        jar = self.build('1.2.4')
        release.candidate(self.client, self.repo, jar)
        self.commit('second.kt', 'second')
        second = git(self.remote, 'rev-parse', 'main')
        self.publish(jar, self.repo_at(self.repo.sha, depth=1))
        self.assertEqual(git(self.remote, 'rev-parse', 'v1.2.4^'), self.repo.sha)
        self.assertNotIn('second.kt', git(self.remote, 'ls-tree', '--name-only', 'v1.2.4'))
        self.assertEqual((git(self.remote, 'rev-parse', 'main^'), self.main_version()), (second, '1.2.4'))
        # The second run was queued on its own commit, which still says 1.2.3.
        self.assertEqual(self.plan(self.repo_at(second))['version'], '1.2.5')

    def test_a_protected_branch_costs_only_a_warning_and_no_version_is_used_twice(self):
        hook = self.remote / 'hooks/update'
        hook.write_text('#!/bin/sh\n[ "$1" != refs/heads/main ]\n')
        hook.chmod(0o755)
        waits = release.time.sleep
        release.time.sleep = lambda s: None
        self.addCleanup(setattr, release.time, 'sleep', waits)
        self.plan()
        self.publish(self.build('1.2.4'))
        self.assertEqual((self.tags(), self.main_version()), (['v1.2.4'], '1.2.3'))
        self.assertIn('did not take the version bump', self.out.getvalue())
        hook.unlink()
        self.commit('src.kt', 'x')
        self.assertEqual(self.plan(self.repo_at())['version'], '1.2.5')

    def test_a_tag_of_another_commit_is_never_moved(self):
        self.commit('other.kt', 'x')
        git(self.work, 'tag', 'v1.2.4')
        git(self.work, 'push', '-q', 'origin', 'v1.2.4')
        with self.assertRaisesRegex(release.Stop, 'another commit'):
            self.repo.tag_release('1.2.4')

    # --- the old way -------------------------------------------------------------

    def test_a_store_without_candidates_is_published_from_the_github_release(self):
        self.store = self.new_store(candidates=False)
        self.assertEqual(self.plan()['version'], '1.2.4')
        jar = self.build('1.2.4')
        release.candidate(self.client, self.repo, jar)
        self.assertEqual(self.store.versions, {}, 'not before the tests')
        release.withdraw(self.client, self.repo, PLUGIN, '1.2.4', jar.sha256, 'cancelled')
        self.store.github_version = ('1.2.4', jar.sha256)
        for _ in range(2):
            self.publish(jar)
        self.assertEqual(self.store.versions, {'1.2.4': jar.sha256})
        again = self.repo_at(self.repo.sha)
        self.assertEqual(self.plan(again), {'skip': False, 'version': '1.2.4', 'built': True})

    def test_a_jar_over_the_stores_limit_goes_the_old_way(self):
        limit = release.STORE_LIMIT
        self.addCleanup(setattr, release, 'STORE_LIMIT', limit)
        release.STORE_LIMIT = 10
        self.plan()
        jar = self.build('1.2.4')
        self.store.github_version = ('1.2.4', jar.sha256)
        self.publish(jar)
        self.assertIn('POST /github/metadata', self.store.calls)
        self.assertEqual(self.store.candidates, [])

    # --- choosing ------------------------------------------------------------------

    def test_only_documents_do_not_release(self):
        before = self.repo.sha
        self.commit('docs/a.kt', 'x')
        self.commit('README.md', 'x')
        self.assertTrue(self.plan(self.repo_at(), before)['skip'])
        for name in ('src/main/resources/.gitignore', '.github/workflows/x.yml', 'src/a b.kt'):
            before = git(self.remote, 'rev-parse', 'main')
            self.commit(name, 'x')
            self.assertFalse(self.plan(self.repo_at(), before)['skip'], name)
        self.assertFalse(self.plan(self.repo_at(), '0' * 40)['skip'])
        self.assertFalse(self.plan(self.repo_at(), 'f' * 40)['skip'], 'an unknown commit')

    def test_increments_count_from_the_highest_known_version(self):
        self.assertEqual(self.plan(self.repo_at(), increment='minor')['version'], '1.3.0')
        self.assertEqual(self.plan(self.repo_at(), increment='major')['version'], '2.0.0')
        git(self.work, 'tag', 'v1.2.9')
        git(self.work, 'push', '-q', 'origin', 'v1.2.9')
        self.commit('src.kt', 'x')
        self.assertEqual(self.plan(self.repo_at())['version'], '1.2.10')

    def test_a_jar_of_another_version_is_refused(self):
        self.build('1.2.3')
        with self.assertRaisesRegex(release.Stop, 'says version 1.2.3'):
            release.built_jar(Path(self.repo.cwd) / 'build/libs', '1.2.4')

    def test_a_rehearsal_changes_nothing_on_github(self):
        rehearsal = release.Repo('owner/test-plugin', self.repo.sha, True, self.repo.cwd)
        self.plan(rehearsal)
        self.publish(self.build('1.2.4'), rehearsal)
        self.assertEqual((self.tags(), self.main_version()), ([], '1.2.3'))
        self.assertIn('[rehearsal] GitHub release v1.2.4', self.out.getvalue())


class GitHubReleaseTest(unittest.TestCase):
    """What github_release asks of the gh command, for each state an earlier attempt can leave."""

    def ask(self, seen):
        calls = []

        class Gh(release.Repo):
            def gh(self, *args, check=True):
                calls.append(args[:2] + tuple(a for a in args if a.startswith('--draft') or a == '--clobber'))
                found = seen is not None
                return subprocess.CompletedProcess(args, 0 if found else 1, json.dumps(seen), '')

        with tempfile.NamedTemporaryFile(suffix='.jar') as f, contextlib.redirect_stdout(io.StringIO()):
            jar = type('J', (), {'path': Path(f.name), 'sha256': 'a' * 64})
            if seen:
                for asset in seen['assets']:
                    asset['name'] = jar.path.name
            Gh('o/r', 's').github_release('1.0.0', jar)
        return calls[1:]

    def test_states(self):
        same, other = {'digest': 'sha256:' + 'a' * 64}, {'digest': 'sha256:' + 'b' * 64}
        self.assertEqual(self.ask(None), [('release', 'create')])
        self.assertEqual(self.ask({'isDraft': False, 'assets': [same]}), [])
        self.assertEqual(self.ask({'isDraft': False, 'assets': []}), [('release', 'upload', '--clobber')])
        self.assertEqual(self.ask({'isDraft': True, 'assets': [other]}),
                         [('release', 'upload', '--clobber'), ('release', 'edit', '--draft=false')])
        with self.assertRaisesRegex(release.Stop, 'already has another'):
            self.ask({'isDraft': False, 'assets': [other]})


if __name__ == '__main__':
    unittest.main()
