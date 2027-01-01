"""Contract tests for Osprey's GHCR image-deploy dispatch to divine-iac-coreconfig."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILD_PAYLOAD_SCRIPT = REPO_ROOT / 'divine' / 'scripts' / 'build-deploy-payload.sh'
WAIT_CI_SCRIPT = REPO_ROOT / 'divine' / 'scripts' / 'wait-for-ci-runs.sh'
CHECK_SCHEMA_SCRIPT = REPO_ROOT / 'divine' / 'scripts' / 'check_coreconfig_schema.py'
OSPREY_SCHEMA_SQL = REPO_ROOT / 'divine' / 'clickhouse-schema' / '001_osprey_events.sql'
BUILD_AND_PUSH_WORKFLOW = REPO_ROOT / '.github' / 'workflows' / 'build-and-push.yaml'
PUBLISH_COORDINATOR_WORKFLOW = REPO_ROOT / '.github' / 'workflows' / 'publish-coordinator-image.yml'

VALID_SHA = '3ef03baccef7ad01dbeee7d834adc4b45f6c18c9'
SHORT_SHA = VALID_SHA[:7]
EXPECTED_IMAGES = [
    'osprey-coordinator',
    'osprey-divine-worker',
    'osprey-nostr-bridge',
]
DIGESTS = {
    'osprey-coordinator': 'sha256:' + 'a' * 64,
    'osprey-divine-worker': 'sha256:' + 'b' * 64,
    'osprey-nostr-bridge': 'sha256:' + 'c' * 64,
}


def write_valid_digests(digest_dir: Path, tag: str = SHORT_SHA) -> None:
    digest_dir.mkdir(parents=True, exist_ok=True)
    for image in EXPECTED_IMAGES:
        (digest_dir / f'{image}.json').write_text(
            json.dumps({'name': image, 'tag': tag, 'digest': DIGESTS[image]}),
            encoding='utf-8',
        )


def run_build_payload(
    digest_dir: Path,
    *,
    event_name: str = 'push',
    ref: str = 'refs/heads/main',
    sha: str = VALID_SHA,
    repository: str = 'divinevideo/osprey',
    ref_name: str = 'main',
    auto_deploy: str | None = 'true',
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if auto_deploy is None:
        env.pop('AUTO_DEPLOY_PRODUCTION', None)
    else:
        env['AUTO_DEPLOY_PRODUCTION'] = auto_deploy
    return subprocess.run(
        [
            'bash',
            str(BUILD_PAYLOAD_SCRIPT),
            event_name,
            ref,
            sha,
            repository,
            ref_name,
            str(digest_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_build_payload_valid_main_push(tmp_path: Path) -> None:
    digest_dir = tmp_path / 'digests'
    write_valid_digests(digest_dir)

    result = run_build_payload(digest_dir)
    assert result.returncode == 0, result.stderr

    payload = json.loads(result.stdout)
    assert payload == {
        'event_type': 'image-deploy',
        'client_payload': {
            'application': 'osprey',
            'environments': ['production'],
            'auto_promote': True,
            'images': [
                {'name': 'osprey-coordinator', 'tag': SHORT_SHA, 'digest': DIGESTS['osprey-coordinator']},
                {'name': 'osprey-divine-worker', 'tag': SHORT_SHA, 'digest': DIGESTS['osprey-divine-worker']},
                {'name': 'osprey-nostr-bridge', 'tag': SHORT_SHA, 'digest': DIGESTS['osprey-nostr-bridge']},
            ],
            'source_repo': 'divinevideo/osprey',
            'source_sha': VALID_SHA,
            'source_ref': 'main',
        },
    }


@pytest.mark.parametrize('auto_deploy', [None, '', 'false', 'TRUE', '1'])
def test_build_payload_fails_closed_when_auto_deploy_disabled(tmp_path: Path, auto_deploy: str | None) -> None:
    digest_dir = tmp_path / 'digests'
    write_valid_digests(digest_dir)

    result = run_build_payload(digest_dir, auto_deploy=auto_deploy)
    assert result.returncode != 0
    assert 'AUTO_DEPLOY_PRODUCTION' in result.stderr


@pytest.mark.parametrize(
    ('event_name', 'ref', 'ref_name'),
    [
        ('pull_request', 'refs/heads/main', 'main'),
        ('workflow_dispatch', 'refs/heads/main', 'main'),
        ('push', 'refs/heads/divine/dev', 'divine/dev'),
        ('push', 'refs/tags/divine-v1.0.0', 'divine-v1.0.0'),
    ],
)
def test_build_payload_rejects_non_main_push(
    tmp_path: Path,
    event_name: str,
    ref: str,
    ref_name: str,
) -> None:
    digest_dir = tmp_path / 'digests'
    write_valid_digests(digest_dir)

    result = run_build_payload(digest_dir, event_name=event_name, ref=ref, ref_name=ref_name)
    assert result.returncode != 0


def test_build_payload_rejects_wrong_repo_and_bad_sha(tmp_path: Path) -> None:
    digest_dir = tmp_path / 'digests'
    write_valid_digests(digest_dir)

    assert run_build_payload(digest_dir, repository='other/osprey').returncode != 0
    assert run_build_payload(digest_dir, sha='not-a-sha').returncode != 0


@pytest.mark.parametrize('excluded_image', ['osprey-ui', 'osprey-clickhouse-schema', 'osprey-worker'])
def test_build_payload_rejects_excluded_or_unexpected_image_file(tmp_path: Path, excluded_image: str) -> None:
    digest_dir = tmp_path / 'digests'
    write_valid_digests(digest_dir)
    (digest_dir / f'{excluded_image}.json').write_text(
        json.dumps({'name': excluded_image, 'tag': SHORT_SHA, 'digest': 'sha256:' + 'd' * 64}),
        encoding='utf-8',
    )

    result = run_build_payload(digest_dir)
    assert result.returncode != 0
    assert excluded_image in result.stderr


def test_build_payload_rejects_missing_or_corrupt_digest_metadata(tmp_path: Path) -> None:
    digest_dir = tmp_path / 'missing'
    write_valid_digests(digest_dir)
    (digest_dir / 'osprey-nostr-bridge.json').unlink()
    assert run_build_payload(digest_dir).returncode != 0

    bad_digest_dir = tmp_path / 'bad-digest'
    write_valid_digests(bad_digest_dir)
    (bad_digest_dir / 'osprey-coordinator.json').write_text(
        json.dumps({'name': 'osprey-coordinator', 'tag': SHORT_SHA, 'digest': 'sha256:short'}),
        encoding='utf-8',
    )
    assert run_build_payload(bad_digest_dir).returncode != 0

    bad_tag_dir = tmp_path / 'bad-tag'
    write_valid_digests(bad_tag_dir)
    (bad_tag_dir / 'osprey-divine-worker.json').write_text(
        json.dumps({'name': 'osprey-divine-worker', 'tag': '0000000', 'digest': DIGESTS['osprey-divine-worker']}),
        encoding='utf-8',
    )
    assert run_build_payload(bad_tag_dir).returncode != 0


def _install_stub_gh(bin_dir: Path, script_body: str) -> Path:
    gh_path = bin_dir / 'gh'
    gh_path.write_text(script_body, encoding='utf-8')
    gh_path.chmod(gh_path.stat().st_mode | stat.S_IXUSR)
    return gh_path


def test_wait_for_ci_runs_succeeds_after_polling(tmp_path: Path) -> None:
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    counter_file = tmp_path / 'counter'
    counter_file.write_text('0', encoding='utf-8')

    _install_stub_gh(
        bin_dir,
        f"""#!/usr/bin/env bash
set -euo pipefail
count="$(cat "{counter_file}")"
count=$((count + 1))
echo "$count" > "{counter_file}"
if ((count <= 3)); then
  echo '[{{"status":"in_progress","conclusion":null}}]'
else
  echo '[{{"status":"completed","conclusion":"success"}}]'
fi
""",
    )

    env = os.environ.copy()
    env.update(
        {
            'PATH': f'{bin_dir}:{env["PATH"]}',
            'GITHUB_REPOSITORY': 'divinevideo/osprey',
            'HEAD_SHA': VALID_SHA,
            'WAIT_ATTEMPTS': '5',
            'WAIT_INTERVAL_SECONDS': '0',
            'MISSING_RUN_ATTEMPTS': '2',
        }
    )
    result = subprocess.run(['bash', str(WAIT_CI_SCRIPT)], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert 'All required main CI workflows passed' in result.stdout


def test_wait_for_ci_runs_fails_on_failed_workflow(tmp_path: Path) -> None:
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()

    _install_stub_gh(
        bin_dir,
        """#!/usr/bin/env bash
set -euo pipefail
workflow=""
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "--workflow" ]]; then
    workflow="$2"
    shift 2
  else
    shift
  fi
done
if [[ "$workflow" == "divine-integration-tests.yml" ]]; then
  echo '[{"status":"completed","conclusion":"failure"}]'
else
  echo '[{"status":"completed","conclusion":"success"}]'
fi
""",
    )

    env = os.environ.copy()
    env.update(
        {
            'PATH': f'{bin_dir}:{env["PATH"]}',
            'GITHUB_REPOSITORY': 'divinevideo/osprey',
            'HEAD_SHA': VALID_SHA,
            'WAIT_ATTEMPTS': '3',
            'WAIT_INTERVAL_SECONDS': '0',
            'MISSING_RUN_ATTEMPTS': '2',
        }
    )
    result = subprocess.run(['bash', str(WAIT_CI_SCRIPT)], env=env, capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert 'divine-integration-tests.yml' in result.stdout


def test_wait_for_ci_runs_fails_when_runs_missing(tmp_path: Path) -> None:
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    _install_stub_gh(bin_dir, '#!/usr/bin/env bash\necho "[]"\n')

    env = os.environ.copy()
    env.update(
        {
            'PATH': f'{bin_dir}:{env["PATH"]}',
            'GITHUB_REPOSITORY': 'divinevideo/osprey',
            'HEAD_SHA': VALID_SHA,
            'WAIT_ATTEMPTS': '5',
            'WAIT_INTERVAL_SECONDS': '0',
            'MISSING_RUN_ATTEMPTS': '2',
        }
    )
    result = subprocess.run(['bash', str(WAIT_CI_SCRIPT)], env=env, capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert 'No push run' in result.stdout


def test_check_coreconfig_schema_passes_when_all_columns_present(tmp_path: Path) -> None:
    coreconfig_prod = tmp_path / 'migrate-replicated.sh'
    coreconfig_base = tmp_path / 'init-schema-job.yaml'
    sql = OSPREY_SCHEMA_SQL.read_text(encoding='utf-8')
    coreconfig_prod.write_text(sql, encoding='utf-8')
    coreconfig_base.write_text(sql, encoding='utf-8')

    result = subprocess.run(
        [
            'python3',
            str(CHECK_SCHEMA_SCRIPT),
            '--osprey-schema',
            str(OSPREY_SCHEMA_SQL),
            '--coreconfig-prod-migration',
            str(coreconfig_prod),
            '--coreconfig-base-schema',
            str(coreconfig_base),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert 'Verified all' in result.stdout


def test_check_coreconfig_schema_fails_when_column_missing(tmp_path: Path) -> None:
    osprey_schema = tmp_path / '001_osprey_events.sql'
    osprey_schema.write_text(
        """
CREATE TABLE IF NOT EXISTS osprey.osprey_events
(
    `__time` DateTime64(3, 'UTC'),
    `__action_id` UInt64,
    `EventId` String DEFAULT '',
    `BrandNewRule` UInt8 DEFAULT 0,
    INDEX idx_event_id EventId TYPE bloom_filter GRANULARITY 4
)
ENGINE = MergeTree();
ALTER TABLE osprey.osprey_events ADD COLUMN IF NOT EXISTS `BrandNewRule` UInt8 DEFAULT 0;
""",
        encoding='utf-8',
    )
    coreconfig_prod = tmp_path / 'migrate-replicated.sh'
    coreconfig_prod.write_text(
        "ALTER TABLE osprey_events ADD COLUMN IF NOT EXISTS `EventId` String DEFAULT '' SETTINGS alter_sync = 2;\n",
        encoding='utf-8',
    )
    coreconfig_base = tmp_path / 'init-schema-job.yaml'
    coreconfig_base.write_text(
        """
CREATE TABLE IF NOT EXISTS osprey_events (
  `__time` DateTime64(3, 'UTC'),
  `__action_id` UInt64,
  `EventId` String DEFAULT ''
) ENGINE = MergeTree();
""",
        encoding='utf-8',
    )

    result = subprocess.run(
        [
            'python3',
            str(CHECK_SCHEMA_SCRIPT),
            '--osprey-schema',
            str(osprey_schema),
            '--coreconfig-prod-migration',
            str(coreconfig_prod),
            '--coreconfig-base-schema',
            str(coreconfig_base),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert 'BrandNewRule' in result.stderr


def test_check_coreconfig_schema_fails_closed_on_unparseable_schema(tmp_path: Path) -> None:
    empty_schema = tmp_path / 'empty.sh'
    empty_schema.write_text('#!/usr/bin/env bash\necho noop\n', encoding='utf-8')
    base_schema = tmp_path / 'init-schema-job.yaml'
    base_schema.write_text(OSPREY_SCHEMA_SQL.read_text(encoding='utf-8'), encoding='utf-8')

    result = subprocess.run(
        [
            'python3',
            str(CHECK_SCHEMA_SCRIPT),
            '--osprey-schema',
            str(OSPREY_SCHEMA_SQL),
            '--coreconfig-prod-migration',
            str(empty_schema),
            '--coreconfig-base-schema',
            str(base_schema),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert 'Failed to parse' in result.stderr


def test_build_and_push_workflow_contract() -> None:
    workflow = yaml.safe_load(BUILD_AND_PUSH_WORKFLOW.read_text(encoding='utf-8'))

    assert 'concurrency' not in workflow

    matrix_entries = workflow['jobs']['build-and-push']['strategy']['matrix']['include']
    deploy_enabled = [entry['image'] for entry in matrix_entries if entry.get('deploy_production') is True]
    deploy_disabled = [entry['image'] for entry in matrix_entries if entry.get('deploy_production') is False]
    assert deploy_enabled == EXPECTED_IMAGES
    assert 'osprey-ui' in deploy_disabled
    assert 'osprey-worker' in deploy_disabled
    assert 'osprey-clickhouse-schema' not in [entry['image'] for entry in matrix_entries]

    deploy_job = workflow['jobs']['deploy']
    assert deploy_job['needs'] == 'build-and-push'
    assert deploy_job['concurrency']['cancel-in-progress'] is False
    deploy_if = deploy_job['if']
    assert "github.event_name == 'push'" in deploy_if
    assert "github.ref == 'refs/heads/main'" in deploy_if
    assert "vars.AUTO_DEPLOY_PRODUCTION == 'true'" in deploy_if

    step_names = [step.get('name', '') for step in deploy_job['steps']]
    cred_idx = next(i for i, name in enumerate(step_names) if 'Coreconfig' in name)
    token_idx = next(
        i
        for i, step in enumerate(deploy_job['steps'])
        if step.get('uses', '').startswith('actions/create-github-app-token@')
    )
    schema_idx = next(i for i, name in enumerate(step_names) if 'ClickHouse schema compatibility' in name)
    tip_idx = next(i for i, name in enumerate(step_names) if 'tip of main' in name)
    dispatch_idx = next(i for i, name in enumerate(step_names) if 'Trigger image deploy' in name)
    assert cred_idx < token_idx < schema_idx < tip_idx < dispatch_idx

    raw_workflow = BUILD_AND_PUSH_WORKFLOW.read_text(encoding='utf-8')
    assert 'repos/divinevideo/divine-iac-coreconfig/dispatches' in raw_workflow
    assert 'divine/scripts/wait-for-ci-runs.sh' in raw_workflow
    assert 'divine/scripts/build-deploy-payload.sh' in raw_workflow
    assert 'divine/scripts/check_coreconfig_schema.py' in raw_workflow
    assert 'git/ref/heads/main' in raw_workflow

    upstream_coordinator = PUBLISH_COORDINATOR_WORKFLOW.read_text(encoding='utf-8')
    assert 'image-deploy' not in upstream_coordinator
    assert 'divine-iac-coreconfig' not in upstream_coordinator
