"""Deployment failure recovery must not erase unrelated schedule changes."""
import copy
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import subprocess
import sys
import pytest

release_dir = Path(__file__).parents[1] / 'deploy/aws-ecs/release'
sys.path.insert(0, str(release_dir))
spec = importlib.util.spec_from_file_location('track_release', release_dir / 'release.py')
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


def test_carrier_versions_distinguish_behavior_changes_from_shared_image_rollout():
    old = {name: {'version': 0, 'summary': 'Baseline'} for name in (*release.CARRIERS, 'shared')}
    current = {**old, 'one': {'version': 1, 'summary': 'ONE return handling'}}
    changed = release.changed_components(current, old, (*release.CARRIERS, 'shared'))
    schedules = {f'track-trace-{name}-every-6h': {'Target': {'EcsParameters': {
        'TaskDefinitionArn': f'track-trace-{name}:10'}}} for name in release.CARRIERS}
    provenance = {'pr_author': 'author', 'merged_by': 'merger',
                  'deployment_triggering_actor': 'deployer'}
    result = release.deployment_record('sha', 'image@digest', current, changed,
                                       release.CARRIERS, schedules, provenance, 'role')
    assert result['provenance'] == provenance
    assert result['carriers']['one']['carrier_change']
    assert not result['carriers']['msc']['carrier_change']
    assert result['carriers']['msc']['task_definition'] == 'track-trace-msc:10'
    with pytest.raises(ValueError, match='Increment'):
        release.changed_components({**old, 'one': {'version': 0, 'summary': 'Changed'}},
                                   old, (*release.CARRIERS, 'shared'))


def test_iam_drift_stops_release_before_any_aws_write(monkeypatch, tmp_path):
    sha = 'a' * 40
    monkeypatch.setenv('RELEASE_SHA', sha)
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/main')
    monkeypatch.setenv('GITHUB_REPOSITORY', 'mtmlx/track')
    monkeypatch.setattr(release.subprocess, 'check_output', lambda *a, **k: sha)
    monkeypatch.setattr(release, 'manifest_changes', lambda: ({}, []))
    monkeypatch.setattr(release, 'github_provenance', lambda _: {})
    client = Mock()
    client.get_caller_identity.return_value = {'Account': release.ACCOUNT}
    session = Mock()
    session.client.return_value = client
    monkeypatch.setattr(release.boto3, 'Session', lambda **k: session)
    monkeypatch.setattr(release, 'EVIDENCE', tmp_path)
    commands = []
    def reject_guard(command, **kwargs):
        commands.append(command)
        raise subprocess.CalledProcessError(1, command)
    monkeypatch.setattr(release.subprocess, 'run', reject_guard)
    with pytest.raises(subprocess.CalledProcessError):
        release.main()
    assert len(commands) == 1
    assert commands[0][1] == str(release.ROOT.parents[2] / 'scripts/check_cloudwatch_iam.py')
    assert '--live' in commands[0]
    assert [call[0] for call in client.method_calls] == ['get_caller_identity']

class Scheduler:
    def __init__(self, state, fail=None, concurrent=False):
        self.state = copy.deepcopy(state)
        self.fail = fail
        self.concurrent = concurrent
        shape = SimpleNamespace(members={'Name':None,'Target':None,'State':None,'Description':None})
        self.meta = SimpleNamespace(service_model=SimpleNamespace(operation_model=lambda _:SimpleNamespace(input_shape=shape)))
    def get_schedule(self, Name, GroupName):
        return copy.deepcopy(self.state[Name])
    def update_schedule(self, **request):
        self.state[request['Name']] = copy.deepcopy(request)
        if request['Name'] == self.fail:
            self.fail = None
            if self.concurrent:
                self.state[request['Name']]['Description'] = 'operator changed this'
            raise TimeoutError('ambiguous response after applied update')

def test_release_promotes_msc_revision_without_enabling_schedule():
    name = 'track-trace-msc-every-6h'
    before = {name: {'Name': name, 'State': 'DISABLED', 'Target': {
        'Arn': f'arn:aws:ecs:{release.REGION}:{release.ACCOUNT}:cluster/{release.CLUSTER}',
        'EcsParameters': {'TaskDefinitionArn': 'track-trace-msc:71'},
    }}}
    release.validate_schedule_scope('msc', before[name])
    with pytest.raises(RuntimeError, match='scope/state'):
        release.validate_schedule_scope('one', before[name])
    after = copy.deepcopy(before)
    after[name]['Target']['EcsParameters']['TaskDefinitionArn'] = 'track-trace-msc:72'
    scheduler = Scheduler(before)
    release.promote(scheduler, before, after, Mock())
    assert scheduler.state == after
    assert scheduler.state[name]['State'] == 'DISABLED'


@pytest.fixture
def snapshots():
    before = {n:{'Name':n,'Target':{'revision':1},'State':'ENABLED','Description':'keep'} for n in ['a','b']}
    after = copy.deepcopy(before)
    for v in after.values(): v['Target']['revision'] = 2
    return before,after

def test_success_preserves_optional_settings(snapshots):
    before,after = snapshots
    c = Scheduler(before)
    release.promote(c,before,after,lambda *_:None)
    assert c.state == after

def test_ambiguous_write_rolls_back_all_attempted_targets(snapshots):
    before,after = snapshots
    c = Scheduler(before,fail='b')
    reports=[]
    with pytest.raises(TimeoutError):release.promote(c,before,after,lambda *x:reports.append(x))
    assert c.state == before
    assert reports[0][1] == {'b':'restored','a':'restored'}

def test_concurrent_operator_change_is_not_overwritten(snapshots):
    before,after = snapshots
    c = Scheduler(before,fail='b',concurrent=True)
    reports=[]
    with pytest.raises(TimeoutError):release.promote(c,before,after,lambda *x:reports.append(x))
    assert c.state['a'] == before['a']
    assert c.state['b']['Description'] == 'operator changed this'
    assert 'manual recovery' in reports[0][1]['b']

def test_preexisting_drift_stops_before_write(snapshots):
    before,after = snapshots
    c = Scheduler(before)
    c.state['a']['State'] = 'DISABLED'
    with pytest.raises(RuntimeError,match='changed during'):release.promote(c,before,after,lambda *_:None)
    assert c.state['b'] == before['b']


def test_task_release_versions_maritime_scope_without_changing_credentials(monkeypatch):
    monkeypatch.delenv('TRACK_MAERSK_ARCHIVE_ARRIVAL_WRITE_TASK_IDS', raising=False)
    baseline = {'family':'track-trace-maersk', 'containerDefinitions':[{
        'name':'worker', 'image':'old',
        'environment':[{'name':'SHIPMENT_ALLOWED_LINES','value':'maersk'}],
        'secrets':[{'name':'CLICKUP_DISCOVERY_LIST_NAME_INCLUDE','valueFrom':'old-config'},
                   {'name':'CLICKUP_API_TOKEN','valueFrom':'keep-token'}],
    }]}
    before = copy.deepcopy(baseline)
    shape = SimpleNamespace(members={'family':None,'containerDefinitions':None})
    client = SimpleNamespace(meta=SimpleNamespace(service_model=SimpleNamespace(operation_model=lambda _:SimpleNamespace(input_shape=shape))))
    result = release.task_request(client, baseline, 'new-digest')
    container = result['containerDefinitions'][0]
    assert container['image'] == 'new-digest'
    assert container['environment'] == [
        {'name':'SHIPMENT_ALLOWED_LINES','value':'maersk'},
        {'name':'CLICKUP_DISCOVERY_LIST_NAME_INCLUDE','value':'shipment,maritimo'},
        {'name':'CLICKUP_CF_ETA','value':'a99e0008-d933-427c-a6b1-da42dd451ebc'},
        {'name':'MAERSK_ARCHIVE_ARRIVAL_WRITE_TASK_IDS','value':''},
    ]
    assert container['secrets'] == [{'name':'CLICKUP_API_TOKEN','valueFrom':'keep-token'}]
    assert baseline == before


def test_release_binds_read_only_archive_to_supported_carrier(monkeypatch):
    monkeypatch.setenv('TRACK_MOVEMENT_READ_ONLY_LIST_IDS', '1000')
    baseline = {'family': 'track-trace-one', 'containerDefinitions': [{
        'name': 'worker', 'image': 'old',
        'environment': [{'name': 'MOVEMENT_ARCHIVE_ENABLED', 'value': 'true'}],
    }]}
    shape = SimpleNamespace(members={'family': None, 'containerDefinitions': None})
    client = SimpleNamespace(meta=SimpleNamespace(service_model=SimpleNamespace(
        operation_model=lambda _: SimpleNamespace(input_shape=shape))))
    result = release.task_request(client, baseline, 'new')
    env = {v['name']: v['value'] for v in result['containerDefinitions'][0]['environment']}
    assert env['MOVEMENT_ARCHIVE_READ_ONLY_LIST_IDS'] == '1000'
    assert env['MOVEMENT_ARCHIVE_SCHEDULED_CARRIER'] == 'one'
    monkeypatch.setenv('TRACK_MAERSK_ARCHIVE_ARRIVAL_WRITE_TASK_IDS', 'test1')
    baseline['family'] = 'track-trace-maersk'
    maersk = release.task_request(client, baseline, 'new')['containerDefinitions'][0]['environment']
    assert {'name': 'MAERSK_ARCHIVE_ARRIVAL_WRITE_TASK_IDS', 'value': 'test1'} in maersk
    monkeypatch.delenv('TRACK_MOVEMENT_READ_ONLY_LIST_IDS')
    with pytest.raises(RuntimeError, match='Invalid Maersk archive arrival write scope'):
        release.task_request(client, baseline, 'new')
    monkeypatch.setenv('TRACK_MOVEMENT_READ_ONLY_LIST_IDS', '1000')
    baseline['family'] = 'track-trace-wan-hai'
    result = release.task_request(client, baseline, 'new')
    assert all(not v['name'].startswith('MOVEMENT_ARCHIVE_READ_ONLY')
               for v in result['containerDefinitions'][0]['environment'])


@pytest.mark.parametrize('carrier', release.ARCHIVE_CARRIERS)
@pytest.mark.parametrize(('restored', 'remaining'), [('1000', '2000'), ('1000 2000', '')])
def test_restore_approved_list_writeback(monkeypatch, carrier, restored, remaining):
    monkeypatch.setenv('TRACK_MOVEMENT_READ_ONLY_LIST_IDS', '1000 2000')
    monkeypatch.setenv('TRACK_MOVEMENT_RESTORE_WRITE_LIST_IDS', restored)
    baseline = {'family': carrier, 'containerDefinitions': [{
        'image': 'old', 'environment': [
            {'name': 'MOVEMENT_ARCHIVE_ENABLED', 'value': 'true'},
            {'name': 'MOVEMENT_ARCHIVE_READ_ONLY_LIST_IDS', 'value': '1000 2000'},
        ],
    }]}
    shape = SimpleNamespace(members={'family': None, 'containerDefinitions': None})
    client = SimpleNamespace(meta=SimpleNamespace(service_model=SimpleNamespace(
        operation_model=lambda _: SimpleNamespace(input_shape=shape))))
    definition = release.task_request(client, baseline, 'new')
    env = {v['name']: v['value'] for v in definition['containerDefinitions'][0]['environment']}
    assert env['MOVEMENT_ARCHIVE_READ_ONLY_LIST_IDS'] == remaining
    assert env['MOVEMENT_ARCHIVE_ENABLED'] == 'true'
    monkeypatch.setenv('TRACK_MOVEMENT_RESTORE_WRITE_LIST_IDS', '3000')
    with pytest.raises(RuntimeError, match='explicit configured read-only lists'):
        release.task_request(client, baseline, 'new')


@pytest.mark.parametrize('carrier', release.CARRIERS)
def test_all_carriers_use_replacement_eta_target(monkeypatch, carrier):
    monkeypatch.delenv('TRACK_MOVEMENT_READ_ONLY_LIST_IDS', raising=False)
    old_eta = {'name': 'CLICKUP_CF_ETA', 'valueFrom': 'previous-eta-config'}
    token = {'name': 'CLICKUP_API_TOKEN', 'valueFrom': 'keep-token'}
    baseline = {'family': f'track-trace-{carrier}', 'containerDefinitions': [{
        'name': 'worker', 'image': 'old', 'environment': [], 'secrets': [old_eta, token],
    }]}
    shape = SimpleNamespace(members={'family': None, 'containerDefinitions': None})
    client = SimpleNamespace(meta=SimpleNamespace(service_model=SimpleNamespace(
        operation_model=lambda _: SimpleNamespace(input_shape=shape))))
    container = release.task_request(client, baseline, 'new')['containerDefinitions'][0]
    env = {entry['name']: entry['value'] for entry in container['environment']}
    assert env['CLICKUP_CF_ETA'] == 'a99e0008-d933-427c-a6b1-da42dd451ebc'
    assert container['secrets'] == [token]
    assert baseline['containerDefinitions'][0]['secrets'] == [old_eta, token]
