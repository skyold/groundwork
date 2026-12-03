#!/usr/bin/env python3
"""Unit tests for the offline receipt-binding checker."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


CHECKER_PATH = Path(__file__).resolve().parents[1] / 'scripts/check_receipt_record.py'
SPEC = importlib.util.spec_from_file_location('check_receipt_record', CHECKER_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f'cannot load {CHECKER_PATH}')
CHECKER = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = CHECKER
SPEC.loader.exec_module(CHECKER)

SHA = 'a' * 40
OTHER_SHA = 'b' * 40
RUN_ID = '5f0e3b52-9e2f-4a3e-8f57-4c1a2d3e4f50'
STATUSES = ('passed', 'failed', 'timed_out', 'unavailable')
FINGERPRINTS = CHECKER.producer_fingerprints()


RUNNER = CHECKER.verifier_module()
SPECS = CHECKER.selected_check_specs('R2')


def make_check(index: int, status: str) -> dict[str, object]:
    spec = SPECS[index]
    return {
        'id': spec['id'],
        'description': spec['description'],
        'command': list(spec['command']),
        'timeout_seconds': spec['timeout_seconds'],
        'max_output_bytes': spec['max_output_bytes'],
        'started_at': '2026-11-11T00:00:01+00:00',
        'finished_at': '2026-11-11T00:00:02+00:00',
        'duration_seconds': 1.0,
        'status': status,
        'returncode': 0 if status == 'passed' else None,
        'error': None,
        'stdout': {
            'bytes': 1,
            'sha256': 'd' * 64,
            'captured_bytes': 1,
            'truncated': False,
            'complete': True,
            'capture_error': None,
        },
        'stderr': {
            'bytes': 0,
            'sha256': 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
            'captured_bytes': 0,
            'truncated': False,
            'complete': True,
            'capture_error': None,
        },
    }


def make_receipt(statuses: tuple[str, ...] = ('passed',), **overrides: object) -> dict[str, object]:
    """Build a receipt with the same structure verify_repo.py actually emits."""
    checks = [
        make_check(index, statuses[index] if index < len(statuses) else 'passed')
        for index in range(len(SPECS))
    ]
    summary = {
        status: sum(1 for check in checks if check['status'] == status)
        for status in STATUSES
    }
    receipt: dict[str, object] = {
        'schema_version': CHECKER.RECEIPT_SCHEMA_VERSION,
        'run_id': RUN_ID,
        'runner': {
            'version': RUNNER.RUNNER_VERSION,
            'path': str(CHECKER.VERIFIER_PATH.relative_to(CHECKER.ROOT)),
            'sha256': FINGERPRINTS['runner'],
        },
        'started_at': '2026-11-11T00:00:00+00:00',
        'finished_at': '2026-11-11T00:01:00+00:00',
        'risk': 'R2',
        'target': {
            'commit': SHA,
            'head_commit': SHA,
            'tree': 'c' * 40,
            'clean': True,
            'post_check': {'clean': True},
            'stable_during_run': True,
        },
        'development_mode': False,
        'final_gate_eligible': True,
        'manifest': {
            'path': str(CHECKER.MANIFEST_PATH.relative_to(CHECKER.ROOT)),
            'sha256': FINGERPRINTS['manifest'],
        },
        'environment': {
            'python': '3.12.4',
            'python_implementation': 'CPython',
            'operating_system': 'Darwin',
            'machine': 'arm64',
            'git': 'git version 2.43.0',
            'forwarded_environment_keys': ['PATH'],
        },
        'gate_error': None,
        'checks': checks,
        'summary': summary,
        'overall_status': 'passed' if all(s == 'passed' for s in statuses) else 'failed',
    }
    receipt.update(overrides)
    target = receipt['target']
    target_invalid = bool(
        target['commit'] != target['head_commit']
        or not target['stable_during_run']
        or (
            not receipt['development_mode']
            and (not target['clean'] or not target['post_check']['clean'])
        )
    )
    if 'gate_error' not in overrides and target_invalid:
        receipt['gate_error'] = 'target was not a clean, stable checkout'
    if 'overall_status' not in overrides:
        passed = bool(receipt['checks']) and all(
            check['status'] == 'passed' for check in receipt['checks']
        )
        receipt['overall_status'] = (
            'invalid_target' if target_invalid else ('passed' if passed else 'failed')
        )
    if 'final_gate_eligible' not in overrides:
        receipt['final_gate_eligible'] = bool(
            receipt['overall_status'] == 'passed'
            and not receipt['development_mode']
            and target['clean']
            and target['post_check']['clean']
            and target['stable_during_run']
            and receipt['gate_error'] is None
        )
    return resign(receipt)


def resign(receipt: dict[str, object]) -> dict[str, object]:
    payload = {key: value for key, value in receipt.items() if key != 'receipt_digest'}
    receipt['receipt_digest'] = {
        'algorithm': 'sha256',
        'scope': 'canonical receipt without receipt_digest',
        'value': hashlib.sha256(CHECKER.canonical_json(payload)).hexdigest(),
    }
    return receipt


class ReceiptRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace = Path(tempfile.mkdtemp(prefix='receipt-binding-'))
        self.repo_root = self.workspace / 'repo'
        self.repo_root.mkdir()
        self.cases = self.workspace / 'cases'
        self.cases.mkdir()

    def write_receipt(self, receipt: object, name: str = 'receipt.json') -> Path:
        path = self.cases / name
        path.write_text(json.dumps(receipt, ensure_ascii=False), encoding='utf-8')
        return path

    def write_body(self, text: str, name: str = 'body.md') -> Path:
        path = self.cases / name
        path.write_text(text, encoding='utf-8')
        return path

    def git_output(self, repo: Path, *arguments: str) -> str:
        completed = subprocess.run(
            ['git', '-C', str(repo), *arguments],
            check=True,
            capture_output=True,
            text=True,
        )
        return completed.stdout.strip()

    def init_candidate_repo(
        self,
        *,
        manifest_bytes: bytes | None = None,
        name: str = 'candidate',
        marker: str | None = None,
    ) -> Path:
        repo = self.workspace / name
        repo.mkdir()
        self.git_output(repo, 'init', '--quiet')
        manifest = repo / CHECKER.MANIFEST_RELATIVE_PATH
        manifest.parent.mkdir(parents=True)
        manifest.write_bytes(
            CHECKER.MANIFEST_PATH.read_bytes()
            if manifest_bytes is None
            else manifest_bytes
        )
        tracked = [CHECKER.MANIFEST_RELATIVE_PATH]
        if marker is not None:
            (repo / marker).write_text(marker + '\n', encoding='utf-8')
            tracked.append(marker)
        self.git_output(repo, 'add', *tracked)
        self.git_output(
            repo,
            '-c',
            'user.name=receipt-test',
            '-c',
            'user.email=receipt-test@example.invalid',
            '-c',
            'commit.gpgsign=false',
            'commit',
            '--quiet',
            '-m',
            'candidate',
        )
        return repo

    def head_target(self, repo: Path, **overrides: object) -> dict[str, object]:
        commit = self.git_output(repo, 'rev-parse', 'HEAD^{commit}')
        tree = self.git_output(repo, 'rev-parse', 'HEAD^{tree}')
        target: dict[str, object] = {
            'commit': commit,
            'head_commit': commit,
            'tree': tree,
            'clean': True,
            'post_check': {'clean': True},
            'stable_during_run': True,
        }
        target.update(overrides)
        return target

    def evaluate(
        self,
        receipt_path: Path,
        body_path: Path,
        *,
        expected_sha: str | None = SHA,
        expected_risk: str | None = 'R2',
        repo_root: Path | None = None,
        **kwargs: object,
    ) -> dict:
        return CHECKER.evaluate(
            receipt_path,
            body_path,
            expected_sha=expected_sha,
            expected_risk=expected_risk,
            repo_root=self.repo_root if repo_root is None else repo_root,
            **kwargs,
        )

    def test_valid_binding_passes(self) -> None:
        receipt = make_receipt(statuses=('passed',) * len(SPECS))
        digest = receipt['receipt_digest']['value']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + SHA + ' digest ' + digest)
        result = self.evaluate(receipt_path, body_path, expected_sha=SHA)
        self.assertEqual(
            result,
            {
                'ok': True,
                'sha': SHA,
                'digest': digest,
                'passed': len(SPECS),
                'risk': 'R2',
            },
        )

    def test_runner_version_must_be_the_local_runner(self) -> None:
        receipt = make_receipt()
        receipt['runner'] = {**receipt['runner'], 'version': '1'}
        resign(receipt)
        digest = receipt['receipt_digest']['value']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + SHA + ' digest ' + digest)
        with self.assertRaises(CHECKER.ReceiptMismatchError):
            self.evaluate(receipt_path, body_path)

    def test_checks_must_match_the_manifest_selection(self) -> None:
        receipt = make_receipt()
        first = receipt['checks'][0]
        receipt['checks'] = [
            {**first, 'id': 'check-' + str(index)}
            for index in range(len(SPECS))
        ]
        receipts = resign(receipt)
        digest = receipts['receipt_digest']['value']
        receipt_path = self.write_receipt(receipts)
        body_path = self.write_body('SHA ' + SHA + ' digest ' + digest)
        with self.assertRaises(CHECKER.ReceiptMismatchError):
            self.evaluate(receipt_path, body_path)

    def test_check_count_must_match_the_manifest(self) -> None:
        receipt = make_receipt()
        receipt['checks'] = receipt['checks'][:-1]
        receipt['summary'] = {
            status: sum(1 for check in receipt['checks'] if check['status'] == status)
            for status in STATUSES
        }
        resign(receipt)
        digest = receipt['receipt_digest']['value']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + SHA + ' digest ' + digest)
        with self.assertRaises(CHECKER.ReceiptMismatchError):
            self.evaluate(receipt_path, body_path)

    def test_check_commands_must_match_the_manifest(self) -> None:
        receipt = make_receipt()
        receipt['checks'][0]['command'] = ['python3', 'evil.py']
        resign(receipt)
        digest = receipt['receipt_digest']['value']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + SHA + ' digest ' + digest)
        with self.assertRaises(CHECKER.ReceiptMismatchError):
            self.evaluate(receipt_path, body_path)

    def test_capture_fields_are_required(self) -> None:
        receipt = make_receipt()
        del receipt['checks'][0]['stdout']['sha256']
        resign(receipt)
        digest = receipt['receipt_digest']['value']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + SHA + ' digest ' + digest)
        with self.assertRaises(CHECKER.ReceiptInputError):
            self.evaluate(receipt_path, body_path)

    def test_tampered_digest_is_a_mismatch(self) -> None:
        receipt = make_receipt()
        receipt['overall_status'] = 'failed'
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body(SHA)
        with self.assertRaises(CHECKER.ReceiptMismatchError):
            self.evaluate(receipt_path, body_path, expected_sha=SHA)

    def test_risk_level_must_match(self) -> None:
        receipt = make_receipt(risk='R0')
        digest = receipt['receipt_digest']['value']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + SHA + ' digest ' + digest)
        with self.assertRaises(CHECKER.ReceiptMismatchError) as raised:
            self.evaluate(receipt_path, body_path, expected_risk='R2')
        self.assertIn('R0', str(raised.exception))
        with self.assertRaises(CHECKER.ReceiptInputError):
            self.evaluate(receipt_path, body_path, expected_risk='R9')

    def test_producer_fingerprints_are_enforced(self) -> None:
        body_path = self.write_body(SHA)
        for field, value, error in (
            ('runner', {'version': '1', 'path': str(CHECKER.VERIFIER_PATH.relative_to(CHECKER.ROOT)), 'sha256': 'f' * 64}, CHECKER.ReceiptMismatchError),
            ('manifest', {'path': str(CHECKER.MANIFEST_PATH.relative_to(CHECKER.ROOT)), 'sha256': 'e' * 64}, CHECKER.ReceiptMismatchError),
            ('runner', {'version': '1', 'path': 'elsewhere.py', 'sha256': FINGERPRINTS['runner']}, CHECKER.ReceiptInputError),
            ('environment', {'python': '3.12.4'}, CHECKER.ReceiptInputError),
            ('run_id', 'self-made', CHECKER.ReceiptInputError),
        ):
            with self.subTest(field=field, value=value):
                receipt = make_receipt(**{field: value})
                receipt_path = self.write_receipt(receipt, name='receipt-prod-' + field + '-' + str(abs(hash(str(value)))) + '.json')
                with self.assertRaises(error):
                    self.evaluate(receipt_path, body_path)
        for stamp in ('started_at', 'finished_at'):
            with self.subTest(stamp=stamp):
                receipt = make_receipt(**{stamp: 'not-a-timestamp'})
                receipt_path = self.write_receipt(receipt, name='receipt-stamp-' + stamp + '.json')
                with self.assertRaises(CHECKER.ReceiptInputError):
                    self.evaluate(receipt_path, body_path)

    def test_expected_sha_mismatch(self) -> None:
        receipt = make_receipt()
        digest = receipt['receipt_digest']['value']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body(SHA + ' ' + digest)
        with self.assertRaises(CHECKER.ReceiptMismatchError):
            self.evaluate(receipt_path, body_path, expected_sha=OTHER_SHA)

    def test_default_expect_sha_binds_to_the_candidate_head(self) -> None:
        repo = self.init_candidate_repo()
        receipt = make_receipt(target=self.head_target(repo))
        digest = receipt['receipt_digest']['value']
        commit = receipt['target']['commit']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + commit + ' digest ' + digest)
        result = self.evaluate(
            receipt_path, body_path, expected_sha=None, checkout_root=repo
        )
        self.assertEqual(result['sha'], commit)
        self.assertEqual(result['digest'], digest)
        discovered = self.evaluate(
            receipt_path, body_path, expected_sha=None, repo_root=repo
        )
        self.assertEqual(discovered['sha'], commit)
        self.assertEqual(
            CHECKER.main([
                '--receipt', str(receipt_path),
                '--pr-body', str(body_path),
                '--repo', str(repo),
                '--expect-risk', 'R2',
            ]),
            0,
        )

    def test_git_environment_is_minimal(self) -> None:
        poisoned = {
            'PATH': '/usr/bin:/bin',
            'HOME': '/tmp/receipt-home',
            'GIT_DIR': '/elsewhere/.git',
            'GIT_WORK_TREE': '/elsewhere',
            'GIT_COMMON_DIR': '/elsewhere/.git',
            'GIT_OBJECT_DIRECTORY': '/elsewhere/objects',
            'GIT_INDEX_FILE': '/elsewhere/index',
            'GIT_ALTERNATE_OBJECT_DIRECTORIES': '/elsewhere/objects',
            'GIT_NAMESPACE': 'other',
            'GIT_CONFIG': '/elsewhere/config',
            'GIT_CONFIG_COUNT': '1',
            'GIT_CONFIG_KEY_0': 'core.bare',
            'GIT_CONFIG_VALUE_0': 'true',
        }
        with mock.patch.dict(os.environ, poisoned, clear=True):
            self.assertEqual(
                CHECKER.git_environment(),
                {
                    'PATH': '/usr/bin:/bin',
                    'HOME': '/tmp/receipt-home',
                    'GIT_NO_REPLACE_OBJECTS': '1',
                },
            )
        self.assertEqual(CHECKER.GIT_COMMAND, ('git', '--no-replace-objects'))

    def test_git_redirect_environment_cannot_rebind_the_candidate(self) -> None:
        candidate = self.init_candidate_repo(name='candidate')
        decoy = self.init_candidate_repo(name='decoy', marker='decoy.txt')
        receipt = make_receipt(target=self.head_target(decoy))
        digest = receipt['receipt_digest']['value']
        commit = receipt['target']['commit']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + commit + ' digest ' + digest)
        redirects = (
            {'GIT_DIR': str(decoy / '.git')},
            {'GIT_DIR': str(decoy / '.git'), 'GIT_WORK_TREE': str(decoy)},
        )
        for redirect in redirects:
            with self.subTest(redirect=sorted(redirect)):
                with mock.patch.dict(os.environ, redirect):
                    with self.assertRaises(CHECKER.ReceiptMismatchError) as raised:
                        self.evaluate(
                            receipt_path,
                            body_path,
                            expected_sha=None,
                            checkout_root=candidate,
                        )
                    self.assertIn('current candidate HEAD', str(raised.exception))
                    self.assertEqual(
                        CHECKER.main([
                            '--receipt', str(receipt_path),
                            '--pr-body', str(body_path),
                            '--repo', str(candidate),
                            '--expect-risk', 'R2',
                        ]),
                        1,
                    )

    def test_repo_subdirectory_cannot_hide_a_receipt_inside_the_checkout(self) -> None:
        repo = self.init_candidate_repo()
        nested = repo / 'nested'
        nested.mkdir()
        receipt = make_receipt(target=self.head_target(repo))
        digest = receipt['receipt_digest']['value']
        commit = receipt['target']['commit']
        inside = repo / 'receipt.json'
        inside.write_text(json.dumps(receipt), encoding='utf-8')
        body_path = self.write_body('SHA ' + commit + ' digest ' + digest)
        with self.assertRaises(CHECKER.ReceiptMismatchError) as raised:
            self.evaluate(
                inside,
                body_path,
                expected_sha=None,
                repo_root=nested,
                checkout_root=nested,
            )
        self.assertIn('outside the repository checkout', str(raised.exception))
        self.assertEqual(
            CHECKER.main([
                '--receipt', str(inside),
                '--pr-body', str(body_path),
                '--repo', str(nested),
                '--expect-risk', 'R2',
            ]),
            1,
        )
        outside = self.write_receipt(receipt)
        self.assertEqual(
            CHECKER.main([
                '--receipt', str(outside),
                '--pr-body', str(body_path),
                '--repo', str(nested),
                '--expect-risk', 'R2',
            ]),
            0,
        )

    def test_default_binding_rejects_a_historical_receipt(self) -> None:
        repo = self.init_candidate_repo()
        old_target = self.head_target(repo)
        later = repo / 'after-receipt.txt'
        later.write_text('later state\n', encoding='utf-8')
        self.git_output(repo, 'add', 'after-receipt.txt')
        self.git_output(
            repo,
            '-c', 'user.name=receipt-test',
            '-c', 'user.email=receipt-test@example.invalid',
            '-c', 'commit.gpgsign=false',
            'commit', '--quiet', '-m', 'later',
        )
        receipt = make_receipt(target=old_target)
        digest = receipt['receipt_digest']['value']
        commit = old_target['commit']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + commit + ' digest ' + digest)
        with self.assertRaises(CHECKER.ReceiptMismatchError) as raised:
            self.evaluate(
                receipt_path, body_path, expected_sha=None, checkout_root=repo
            )
        self.assertIn('historical receipt cannot be replayed', str(raised.exception))
        self.assertEqual(
            CHECKER.main([
                '--receipt', str(receipt_path),
                '--pr-body', str(body_path),
                '--repo', str(repo),
                '--expect-risk', 'R2',
            ]),
            1,
        )

    def test_default_binding_requires_a_git_candidate(self) -> None:
        receipt = make_receipt()
        digest = receipt['receipt_digest']['value']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + SHA + ' digest ' + digest)
        with self.assertRaises(CHECKER.ReceiptInputError) as raised:
            self.evaluate(receipt_path, body_path, expected_sha=None)
        self.assertIn('--expect-sha', str(raised.exception))
        self.assertEqual(
            CHECKER.main([
                '--receipt', str(receipt_path),
                '--pr-body', str(body_path),
                '--repo', str(self.repo_root),
                '--expect-risk', 'R2',
            ]),
            2,
        )

    def test_git_replace_ref_cannot_rebind_the_candidate_tree(self) -> None:
        repo = self.init_candidate_repo(marker='base.txt')
        real_target = self.head_target(repo)
        real_commit = str(real_target['commit'])
        real_tree = str(real_target['tree'])
        (repo / 'base.txt').write_text('replacement\n', encoding='utf-8')
        self.git_output(repo, 'add', 'base.txt')
        self.git_output(
            repo,
            '-c', 'user.name=receipt-test',
            '-c', 'user.email=receipt-test@example.invalid',
            '-c', 'commit.gpgsign=false',
            'commit', '--quiet', '-m', 'replacement',
        )
        replacement_commit = self.git_output(repo, 'rev-parse', 'HEAD^{commit}')
        self.git_output(repo, 'reset', '--quiet', '--hard', real_commit)
        self.git_output(repo, 'replace', real_commit, replacement_commit)

        replaced_target = self.head_target(repo)
        self.assertEqual(replaced_target['commit'], real_target['commit'])
        self.assertNotEqual(replaced_target['tree'], real_tree)

        receipt = make_receipt(target=replaced_target)
        digest = receipt['receipt_digest']['value']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + real_commit + ' digest ' + digest)
        with self.assertRaises(CHECKER.ReceiptMismatchError) as raised:
            self.evaluate(
                receipt_path, body_path, expected_sha=None, checkout_root=repo
            )
        self.assertIn('tree', str(raised.exception))

        real_receipt = make_receipt(target=real_target)
        real_digest = real_receipt['receipt_digest']['value']
        real_receipt_path = self.write_receipt(real_receipt, name='real.json')
        real_body_path = self.write_body(
            'SHA ' + real_commit + ' digest ' + real_digest, name='real.md'
        )
        result = self.evaluate(
            real_receipt_path, real_body_path,
            expected_sha=None, checkout_root=repo,
        )
        self.assertEqual(result['sha'], real_commit)
        self.assertEqual(result['digest'], real_digest)

    def test_default_binding_checks_the_candidate_tree(self) -> None:
        repo = self.init_candidate_repo()
        target = self.head_target(repo, tree='c' * 40)
        receipt = make_receipt(target=target)
        digest = receipt['receipt_digest']['value']
        commit = target['commit']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + commit + ' digest ' + digest)
        with self.assertRaises(CHECKER.ReceiptMismatchError) as raised:
            self.evaluate(
                receipt_path, body_path, expected_sha=None, checkout_root=repo
            )
        self.assertIn('tree', str(raised.exception))

    def test_default_binding_checks_the_committed_manifest_blob(self) -> None:
        repo = self.init_candidate_repo(
            manifest_bytes=b'{"schema_version": 2}\n'
        )
        receipt = make_receipt(target=self.head_target(repo))
        digest = receipt['receipt_digest']['value']
        commit = receipt['target']['commit']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + commit + ' digest ' + digest)
        with self.assertRaises(CHECKER.ReceiptMismatchError) as raised:
            self.evaluate(
                receipt_path, body_path, expected_sha=None, checkout_root=repo
            )
        self.assertIn('manifest sha256', str(raised.exception))

    def test_explicit_expect_sha_mismatch_is_rejected(self) -> None:
        receipt = make_receipt()
        digest = receipt['receipt_digest']['value']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body(SHA + ' ' + digest)
        with self.assertRaises(CHECKER.ReceiptMismatchError) as raised:
            self.evaluate(receipt_path, body_path, expected_sha=OTHER_SHA)
        self.assertIn(OTHER_SHA, str(raised.exception))
        self.assertEqual(
            CHECKER.main([
                '--receipt', str(receipt_path),
                '--pr-body', str(body_path),
                '--expect-sha', OTHER_SHA,
                '--expect-risk', 'R2',
            ]),
            1,
        )

    def test_default_expect_sha_still_requires_body_to_record_the_commit(self) -> None:
        repo = self.init_candidate_repo()
        receipt = make_receipt(target=self.head_target(repo))
        digest = receipt['receipt_digest']['value']
        commit = receipt['target']['commit']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('sha ' + OTHER_SHA + ' digest ' + digest)
        with self.assertRaises(CHECKER.ReceiptMismatchError) as raised:
            self.evaluate(
                receipt_path, body_path, expected_sha=None, checkout_root=repo
            )
        self.assertIn(commit, str(raised.exception))

    def test_body_must_record_sha_and_digest(self) -> None:
        receipt = make_receipt()
        digest = receipt['receipt_digest']['value']
        receipt_path = self.write_receipt(receipt)
        for body, marker in (
            ('digest ' + digest, 'SHA'),
            ('sha ' + SHA, 'digest'),
            ('nothing here', 'SHA'),
        ):
            with self.subTest(marker=marker):
                body_path = self.write_body(body, name='body-' + marker + '.md')
                with self.assertRaises(CHECKER.ReceiptMismatchError) as raised:
                    self.evaluate(receipt_path, body_path, expected_sha=SHA)
                self.assertIn(marker, str(raised.exception))

    def test_receipt_inside_checkout_is_a_mismatch(self) -> None:
        receipt = make_receipt()
        path = self.repo_root / 'receipt.json'
        path.write_text(json.dumps(receipt), encoding='utf-8')
        body_path = self.write_body(SHA)
        with self.assertRaises(CHECKER.ReceiptMismatchError):
            self.evaluate(path, body_path, expected_sha=SHA)
        self.assertEqual(
            CHECKER.main([
                '--receipt', str(path),
                '--pr-body', str(body_path),
                '--expect-sha', SHA,
                '--expect-risk', 'R2',
            ]),
            1,
        )

    def test_final_gate_conditions_are_enforced(self) -> None:
        dirty_target = {
            'commit': SHA,
            'head_commit': SHA,
            'tree': 'c' * 40,
            'clean': False,
            'post_check': {'clean': False},
            'stable_during_run': True,
        }
        unstable_target = {
            'commit': SHA,
            'head_commit': SHA,
            'tree': 'c' * 40,
            'clean': True,
            'post_check': {'clean': True},
            'stable_during_run': False,
        }
        moved_target = {
            'commit': SHA,
            'head_commit': OTHER_SHA,
            'tree': 'c' * 40,
            'clean': True,
            'post_check': {'clean': True},
            'stable_during_run': True,
        }
        cases = (
            make_receipt(statuses=('passed', 'failed')),
            make_receipt(
                target=dirty_target,
                gate_error='checkout was dirty',
                overall_status='invalid_target',
                final_gate_eligible=False,
            ),
            make_receipt(
                target=unstable_target,
                gate_error='target changed during the run',
                overall_status='invalid_target',
                final_gate_eligible=False,
            ),
            make_receipt(development_mode=True, final_gate_eligible=False),
            make_receipt(
                statuses=(),
                target=moved_target,
                gate_error='target moved',
                overall_status='invalid_target',
                final_gate_eligible=False,
            ),
        )
        for index, receipt in enumerate(cases):
            with self.subTest(index=index):
                digest = receipt['receipt_digest']['value']
                receipt_path = self.write_receipt(receipt, name='receipt-gate-' + str(index) + '.json')
                body_path = self.write_body(SHA + ' ' + digest)
                with self.assertRaises(CHECKER.ReceiptMismatchError):
                    self.evaluate(receipt_path, body_path, expected_sha=SHA)

    def test_malformed_inputs_are_input_errors(self) -> None:
        body_path = self.write_body(SHA)
        bad_json = self.cases / 'bad.json'
        bad_json.write_text('{not json', encoding='utf-8')
        with self.assertRaises(CHECKER.ReceiptInputError):
            self.evaluate(bad_json, body_path)
        with self.assertRaises(CHECKER.ReceiptInputError):
            self.evaluate(self.cases / 'missing.json', body_path)
        short_commit = make_receipt()
        short_commit['target'] = {
            'commit': 'a' * 39,
            'head_commit': 'a' * 39,
            'tree': 'c' * 40,
            'clean': True,
            'post_check': {'clean': True},
            'stable_during_run': True,
        }
        resign(short_commit)
        bad_digest = make_receipt()
        bad_digest['receipt_digest'] = {'algorithm': 'sha512', 'value': 'a' * 64}
        cases = (make_receipt(schema_version=2), short_commit, bad_digest)
        for index, receipt in enumerate(cases):
            receipt_path = self.write_receipt(receipt, name=f'receipt-bad-{index}.json')
            with self.assertRaises(CHECKER.ReceiptInputError):
                self.evaluate(receipt_path, body_path, expected_sha=SHA)

    def test_a_simplified_self_certified_receipt_is_rejected(self) -> None:
        body_path = self.write_body(SHA)
        minimal: dict[str, object] = {
            'schema_version': CHECKER.RECEIPT_SCHEMA_VERSION,
            'run_id': 'self-made',
            'target': {
                'commit': SHA,
                'clean': True,
                'post_check': {'clean': True},
                'stable_during_run': True,
            },
            'summary': {'passed': 1, 'failed': 0, 'timed_out': 0, 'unavailable': 0},
            'overall_status': 'passed',
            'final_gate_eligible': True,
        }
        resign(minimal)
        receipt_path = self.write_receipt(minimal)
        with self.assertRaises(CHECKER.ReceiptInputError):
            self.evaluate(receipt_path, body_path, expected_sha=SHA)
        self.assertEqual(
            CHECKER.main([
                '--receipt', str(receipt_path),
                '--pr-body', str(body_path),
                '--expect-sha', SHA,
                '--expect-risk', 'R2',
            ]),
            2,
        )

    def test_producer_fields_are_required(self) -> None:
        body_path = self.write_body(SHA)
        for field in ('checks', 'runner', 'manifest', 'environment', 'gate_error', 'risk'):
            with self.subTest(field=field):
                receipt = make_receipt()
                del receipt[field]
                resign(receipt)
                receipt_path = self.write_receipt(receipt, name='receipt-missing-' + field + '.json')
                with self.assertRaises(CHECKER.ReceiptInputError):
                    self.evaluate(receipt_path, body_path, expected_sha=SHA)

    def test_body_hex_values_must_be_whole_tokens(self) -> None:
        receipt = make_receipt()
        digest = receipt['receipt_digest']['value']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + SHA + '0 digest ' + digest + '0')
        with self.assertRaises(CHECKER.ReceiptMismatchError) as raised:
            self.evaluate(receipt_path, body_path, expected_sha=SHA)
        self.assertIn('SHA', str(raised.exception))
        ok_body = self.write_body('sha:' + SHA + ' digest:' + digest)
        self.assertEqual(self.evaluate(receipt_path, ok_body, expected_sha=SHA)['sha'], SHA)

    def test_non_utf8_body_is_an_input_error(self) -> None:
        receipt = make_receipt()
        receipt_path = self.write_receipt(receipt)
        body_path = self.cases / 'binary-body.md'
        body_path.write_bytes(b'\xff\xfe-\x00-not-utf8')
        with self.assertRaises(CHECKER.ReceiptInputError):
            self.evaluate(receipt_path, body_path, expected_sha=SHA)
        self.assertEqual(
            CHECKER.main([
                '--receipt', str(receipt_path),
                '--pr-body', str(body_path),
                '--expect-sha', SHA,
                '--expect-risk', 'R2',
            ]),
            2,
        )

    def test_missing_gate_fields_are_input_errors(self) -> None:
        body_path = self.write_body(SHA)
        cases = []
        receipt = make_receipt()
        receipt['overall_status'] = None
        cases.append(resign(receipt))
        receipt = make_receipt()
        receipt['final_gate_eligible'] = None
        cases.append(resign(receipt))
        receipt = make_receipt()
        receipt['summary'] = None
        cases.append(resign(receipt))
        receipt = make_receipt()
        receipt['summary'] = {'passed': 14, 'failed': 0, 'timed_out': 0}
        cases.append(resign(receipt))
        for index, receipt in enumerate(cases):
            with self.subTest(index=index):
                receipt_path = self.write_receipt(receipt, name=f'receipt-gate-{index}.json')
                with self.assertRaises(CHECKER.ReceiptInputError):
                    self.evaluate(receipt_path, body_path, expected_sha=SHA)

    def test_cli_exit_codes(self) -> None:
        receipt = make_receipt()
        digest = receipt['receipt_digest']['value']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body(SHA + ' ' + digest)
        base = ['--receipt', str(receipt_path), '--pr-body', str(body_path), '--json']
        self.assertEqual(
            CHECKER.main(base + ['--expect-sha', SHA, '--expect-risk', 'R2']), 0
        )
        self.assertEqual(
            CHECKER.main(base + ['--expect-sha', OTHER_SHA, '--expect-risk', 'R2']), 1
        )
        self.assertEqual(
            CHECKER.main([
                '--receipt', str(self.cases / 'none.json'),
                '--pr-body', str(body_path),
                '--expect-sha', SHA,
                '--expect-risk', 'R2',
            ]),
            2,
        )
        with self.assertRaises(SystemExit):
            CHECKER.main(['--receipt', str(receipt_path), '--pr-body', str(body_path)])

    def test_malformed_capture_fields_are_rejected(self) -> None:
        mutations = {
            'negative bytes': lambda capture: capture.update(bytes=-1),
            'bogus digest': lambda capture: capture.update(sha256='z' * 64),
            'truncated not a boolean': lambda capture: capture.update(truncated='no'),
            'incomplete passed capture': lambda capture: capture.update(complete=False),
            'captured more than received': lambda capture: capture.update(
                captured_bytes=2
            ),
            'wrong empty digest': lambda capture: capture.update(
                bytes=0, captured_bytes=0, sha256='d' * 64
            ),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label):
                receipt = make_receipt()
                mutate(receipt['checks'][0]['stdout'])
                resign(receipt)
                digest = receipt['receipt_digest']['value']
                receipt_path = self.write_receipt(receipt)
                body_path = self.write_body('SHA ' + SHA + ' digest ' + digest)
                with self.assertRaises(CHECKER.ReceiptInputError):
                    self.evaluate(receipt_path, body_path)

    def test_check_timing_allows_a_late_finished_at(self) -> None:
        """duration_seconds is sampled before the captured output is written."""
        receipt = make_receipt()
        check = receipt['checks'][0]
        check['duration_seconds'] = 0.5
        check['finished_at'] = '2026-11-11T00:02:00+00:00'
        resign(receipt)
        digest = receipt['receipt_digest']['value']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + SHA + ' digest ' + digest)
        self.assertTrue(self.evaluate(receipt_path, body_path)['ok'])

    def test_check_timing_rejects_invalid_values(self) -> None:
        mutations = {
            'finished before started': lambda check: check.update(
                finished_at='2026-11-11T00:00:00+00:00'
            ),
            'negative duration': lambda check: check.update(duration_seconds=-1.0),
            'nan duration': lambda check: check.update(duration_seconds=float('nan')),
            'infinite duration': lambda check: check.update(
                duration_seconds=float('inf')
            ),
            'boolean duration': lambda check: check.update(duration_seconds=True),
            'text duration': lambda check: check.update(duration_seconds='1.0'),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label):
                receipt = make_receipt()
                mutate(receipt['checks'][0])
                resign(receipt)
                digest = receipt['receipt_digest']['value']
                receipt_path = self.write_receipt(receipt)
                body_path = self.write_body('SHA ' + SHA + ' digest ' + digest)
                with self.assertRaises(CHECKER.ReceiptInputError):
                    self.evaluate(receipt_path, body_path)

    def test_check_descriptions_must_match_the_manifest(self) -> None:
        receipt = make_receipt()
        receipt['checks'][0]['description'] = 'a different check'
        resign(receipt)
        digest = receipt['receipt_digest']['value']
        receipt_path = self.write_receipt(receipt)
        body_path = self.write_body('SHA ' + SHA + ' digest ' + digest)
        with self.assertRaises(CHECKER.ReceiptMismatchError):
            self.evaluate(receipt_path, body_path)


if __name__ == '__main__':
    unittest.main(verbosity=2)
