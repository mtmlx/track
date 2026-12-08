"""Release a protected-main commit to existing Track schedules, never run writes early."""
import copy
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import boto3
from carrier_versions import changed_components, deployment_record, github_provenance

REGION = 'us-east-2'
ACCOUNT = '525753067477'
BUCKET = 'track-trace-artifacts-525753067477-us-east-2'
CLUSTER = 'track-trace-prod'
REPO = 'track-trace'
CARRIERS = ('maersk', 'wan-hai', 'cma-cgm', 'msc', 'one')
RUNTIME_CONFIG = {
    'CLICKUP_DISCOVERY_LIST_NAME_INCLUDE': 'shipment,maritimo',
    'CLICKUP_CF_ETA': 'a99e0008-d933-427c-a6b1-da42dd451ebc',
}
ARCHIVE_CARRIERS = {'track-trace-maersk': 'maersk', 'track-trace-cma-cgm': 'cma-cgm', 'track-trace-one': 'one'}
ROOT = Path(__file__).resolve().parent
EVIDENCE = Path('release-evidence')


def wait_until(read, ready, timeout, interval=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = read()
        if ready(value):
            return value
        time.sleep(interval)
    raise TimeoutError('Release verification timed out')


def schedule_request(client, snapshot):
    # UpdateSchedule resets omitted optional values: preserve every supported field.
    keys = client.meta.service_model.operation_model('UpdateSchedule').input_shape.members
    return {k: copy.deepcopy(v) for k, v in snapshot.items() if k in keys and k != 'ClientToken'}


def validate_schedule_scope(carrier, snapshot):
    allowed_states = {'ENABLED', 'DISABLED'} if carrier == 'msc' else {'ENABLED'}
    if (snapshot['State'] not in allowed_states
            or snapshot['Target']['Arn'] != f'arn:aws:ecs:{REGION}:{ACCOUNT}:cluster/{CLUSTER}'):
        raise RuntimeError('Unexpected schedule scope/state')


def task_request(client, baseline, image, family=None):
    keys = client.meta.service_model.operation_model('RegisterTaskDefinition').input_shape.members
    result = {k: copy.deepcopy(v) for k, v in baseline.items() if k in keys}
    if len(result['containerDefinitions']) != 1:
        raise RuntimeError('Unexpected multi-container task: manual review required')
    result['containerDefinitions'][0]['image'] = image
    container = result['containerDefinitions'][0]
    runtime_config = RUNTIME_CONFIG.copy()
    movement_lists = os.environ.get('TRACK_MOVEMENT_READ_ONLY_LIST_IDS', '').strip()
    archive_carrier = ARCHIVE_CARRIERS.get(baseline['family'])
    restored_lists = os.environ.get('TRACK_MOVEMENT_RESTORE_WRITE_LIST_IDS', '').split()
    if archive_carrier and restored_lists:
        current_lists = movement_lists.split()
        if (any(not re.fullmatch(r'[0-9]+', value) for value in current_lists + restored_lists)
                or not set(restored_lists).issubset(current_lists)):
            raise RuntimeError('Write restoration must name explicit configured read-only lists')
        remaining = ' '.join(value for value in current_lists if value not in restored_lists)
        runtime_config.update(MOVEMENT_ARCHIVE_READ_ONLY_LIST_IDS=remaining,
                              MOVEMENT_ARCHIVE_SCHEDULED_CARRIER=archive_carrier if remaining else '')
    if archive_carrier == 'one':
        return_ids = os.environ.get('TRACK_ONE_ARCHIVE_RETURN_WRITE_TASK_IDS', '').strip()
        if return_ids and (not movement_lists or not re.fullmatch(r'[a-z0-9]+(?: +[a-z0-9]+)*', return_ids)
                           or '86e345fnw' in return_ids.split()):
            raise RuntimeError('Invalid ONE archive return write scope')
        runtime_config['ONE_ARCHIVE_RETURN_WRITE_TASK_IDS'] = return_ids
    if archive_carrier == 'maersk':
        arrival_ids = os.environ.get('TRACK_MAERSK_ARCHIVE_ARRIVAL_WRITE_TASK_IDS', '').strip()
        if arrival_ids and (not movement_lists or not re.fullmatch(r'[a-z0-9]+(?: +[a-z0-9]+)*', arrival_ids)):
            raise RuntimeError('Invalid Maersk archive arrival write scope')
        runtime_config['MAERSK_ARCHIVE_ARRIVAL_WRITE_TASK_IDS'] = arrival_ids
    if movement_lists and archive_carrier:
        if not re.fullmatch(r'[0-9]+(?: +[0-9]+)*', movement_lists):
            raise RuntimeError('Invalid read-only archive list scope')
        if {'name': 'MOVEMENT_ARCHIVE_ENABLED', 'value': 'true'} not in container['environment']:
            raise RuntimeError('Restored movement publisher must be enabled in the selected schedule')
        if not restored_lists:
            runtime_config.update(MOVEMENT_ARCHIVE_READ_ONLY_LIST_IDS=movement_lists,
                                  MOVEMENT_ARCHIVE_SCHEDULED_CARRIER=archive_carrier)
    # Version the reviewed non-secret scope with the release, not shared credentials.
    container['environment'] = [v for v in container.get('environment', []) if v['name'] not in runtime_config]
    container['environment'] += [{'name':k, 'value':v} for k,v in runtime_config.items()]
    container['secrets'] = [v for v in container.get('secrets', []) if v['name'] not in runtime_config]
    if family:
        result['family'] = family
    return result


def promote(scheduler, before, after, save):
    attempted = []
    try:
        for name in before:
            current = schedule_request(scheduler, scheduler.get_schedule(Name=name, GroupName='default'))
            if current != before[name]:
                raise RuntimeError('Schedule changed during release: ' + name)
            attempted.append(name)  # Include ambiguous update responses in recovery.
            scheduler.update_schedule(**after[name])
            verified = schedule_request(scheduler, scheduler.get_schedule(Name=name, GroupName='default'))
            if verified != after[name]:
                raise RuntimeError('Schedule verification failed: ' + name)
    except BaseException:
        recovery = {}
        for name in reversed(attempted):
            try:
                current = schedule_request(scheduler, scheduler.get_schedule(Name=name, GroupName='default'))
                if current == before[name]:
                    recovery[name] = 'already at baseline'
                elif current == after[name]:
                    scheduler.update_schedule(**before[name])
                    restored = schedule_request(scheduler, scheduler.get_schedule(Name=name, GroupName='default'))
                    if restored != before[name]:
                        raise RuntimeError('rollback readback mismatch')
                    recovery[name] = 'restored'
                else:
                    recovery[name] = 'concurrent change: manual recovery required'
            except Exception as exc:
                recovery[name] = 'recovery failed: ' + type(exc).__name__
        save('rollback-result.json', recovery)
        raise


def manifest_changes():
    manifest_path = 'deploy/carrier-changes.json'
    manifest = json.loads(Path(manifest_path).read_text())
    parent = subprocess.check_output(['git', 'rev-parse', 'HEAD^'], text=True).strip()
    parent_paths = subprocess.check_output(['git', 'ls-tree', '--name-only', parent, manifest_path], text=True)
    previous = json.loads(subprocess.check_output(
        ['git', 'show', f'{parent}:{manifest_path}'], text=True)) if parent_paths.strip() else {}
    return manifest, changed_components(manifest, previous, (*CARRIERS, 'shared'))


def main():
    sha = os.environ['RELEASE_SHA']
    if not re.fullmatch('[0-9a-f]{40}', sha):
        raise ValueError('Expected immutable commit SHA')
    if os.environ.get('GITHUB_REF') != 'refs/heads/main' or os.environ.get('GITHUB_REPOSITORY') != 'mtmlx/track':
        raise RuntimeError('Only protected mtmlx/track main can release')
    if subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip() != sha:
        raise RuntimeError('Checkout does not match release SHA')
    manifest, changed = manifest_changes()
    provenance = github_provenance(sha)
    session = boto3.Session(region_name=REGION)
    identity = session.client('sts').get_caller_identity()
    if identity['Account'] != ACCOUNT:
        raise RuntimeError('Wrong AWS account')
    s3, cb, ecr, ecs, scheduler = [session.client(n) for n in ['s3', 'codebuild', 'ecr', 'ecs', 'scheduler']]
    EVIDENCE.mkdir(exist_ok=True)
    # Fail before builds, task revisions, or schedule changes if reviewed IAM
    # access was lost. This guard reads exact policies and never repairs them.
    subprocess.run([sys.executable, str(ROOT.parents[2] / 'scripts/check_cloudwatch_iam.py'),
                    '--live', '--evidence', str(EVIDENCE / 'cloudwatch-iam.json')], check=True)
    release_id = sha + '-' + os.environ['GITHUB_RUN_ID'] + '-' + os.environ.get('GITHUB_RUN_ATTEMPT', '1')
    def save(name, data):
        body = json.dumps(data, indent=2, default=str)
        (EVIDENCE / name).write_text(body)
        s3.put_object(Bucket=BUCKET, Key=f'github-releases/{release_id}/{name}', Body=body.encode(), ServerSideEncryption='AES256')
    source = EVIDENCE / 'source.zip'
    subprocess.run(['git', 'archive', '--format=zip', '-o', str(source), sha], check=True)
    key = f'github-releases/{release_id}/source.zip'
    s3.upload_file(str(source), BUCKET, key, ExtraArgs={'ServerSideEncryption': 'AES256'})
    source.unlink()  # Evidence artifact need not duplicate all source code.
    tag = 'github-' + release_id
    build = cb.start_build(projectName='track-trace-image-build', sourceLocationOverride=BUCKET+'/'+key,
        buildspecOverride=(ROOT/'buildspec.json').read_text(), environmentVariablesOverride=[
            {'name':'IMAGE_TAG','value':tag,'type':'PLAINTEXT'},
            {'name':'COMMIT_TAG','value':sha,'type':'PLAINTEXT'}])['build']
    save('build.json', {'id':build['id'], 'commit':sha})
    result = wait_until(lambda: cb.batch_get_builds(ids=[build['id']])['builds'][0],
                        lambda b: b['buildStatus'] != 'IN_PROGRESS', 2400)
    save('build-result.json', {'status':result['buildStatus'], 'logs':result.get('logs')})
    if result['buildStatus'] != 'SUCCEEDED':
        raise RuntimeError('Build/tests/dependency audit failed')
    digest = ecr.describe_images(repositoryName=REPO, imageIds=[{'imageTag':tag}])['imageDetails'][0]['imageDigest']
    def scan():
        try:
            return ecr.describe_image_scan_findings(repositoryName=REPO, imageId={'imageDigest':digest})
        except ecr.exceptions.ScanNotFoundException:
            return {'imageScanStatus':{'status':'IN_PROGRESS'}}
    scanned = wait_until(scan, lambda x: x['imageScanStatus']['status'] != 'IN_PROGRESS', 600)
    save('image-scan.json', scanned)
    if scanned['imageScanStatus']['status'] != 'COMPLETE':
        raise RuntimeError('Image scan unavailable')
    counts = scanned['imageScanFindings'].get('findingSeverityCounts', {})
    if counts.get('CRITICAL', 0) or counts.get('HIGH', 0):
        raise RuntimeError('Image has critical/high findings')
    image = f'{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/{REPO}@{digest}'
    before, definitions = {}, {}
    for carrier in CARRIERS:
        name = f'track-trace-{carrier}-every-6h'
        snap = scheduler.get_schedule(Name=name, GroupName='default')
        validate_schedule_scope(carrier, snap)
        before[name] = schedule_request(scheduler, snap)
        td = ecs.describe_task_definition(taskDefinition=snap['Target']['EcsParameters']['TaskDefinitionArn'])['taskDefinition']
        if td['family'] != f'track-trace-{carrier}':
            raise RuntimeError('Unexpected task family')
        definitions[name] = td
    save('rollback-schedules.json', before)
    # No production schedule changed before this live read-only integration check.
    sample_name = 'track-trace-maersk-every-6h'
    pilot = task_request(ecs, definitions[sample_name], image, 'track-trace-release-pilot')
    container = pilot['containerDefinitions'][0]
    container['command'] = ['python', '-c', (ROOT/'read_only_pilot.py').read_text()]
    overrides = {'CLICKUP_USE_TASK_STATUS':'false', 'SHIPMENT_ALLOWED_LINES':'maersk',
                 'SHIPMENT_COMMENT_ON_NO_CHANGE':'false', 'SHIPMENT_AUDIT_SOURCE':'release-read-only-pilot'}
    container['environment'] = [v for v in container.get('environment',[]) if v['name'] not in overrides] + [{'name':k,'value':v} for k,v in overrides.items()]
    container['secrets'] = [v for v in container.get('secrets',[]) if v['name'] not in overrides]
    td_arn = ecs.register_task_definition(**pilot)['taskDefinition']['taskDefinitionArn']
    net = before[sample_name]['Target']['EcsParameters']['NetworkConfiguration']['awsvpcConfiguration']
    net = {k[0].lower()+k[1:]:v for k,v in net.items()}
    run = ecs.run_task(cluster=CLUSTER, taskDefinition=td_arn, launchType='FARGATE',
                       networkConfiguration={'awsvpcConfiguration':net}, count=1, startedBy='github-track-release')
    if run.get('failures') or len(run.get('tasks',[])) != 1:
        raise RuntimeError('Pilot failed to start')
    task = run['tasks'][0]['taskArn']
    save('pilot.json', {'taskArn':task})
    try:
        done = wait_until(lambda: ecs.describe_tasks(cluster=CLUSTER,tasks=[task])['tasks'][0], lambda t:t['lastStatus']=='STOPPED', 600)
    except BaseException:
        ecs.stop_task(cluster=CLUSTER, task=task, reason='Release pilot timed out or interrupted')
        raise
    save('pilot-result.json', {'taskArn':task, 'containers':done['containers'], 'stoppedReason':done.get('stoppedReason')})
    if any(c.get('exitCode') != 0 for c in done['containers']):
        raise RuntimeError('Read-only pilot failed or had no candidates')
    after = copy.deepcopy(before)
    for name, baseline in definitions.items():
        new = ecs.register_task_definition(**task_request(ecs, baseline, image))['taskDefinition']['taskDefinitionArn']
        after[name]['Target']['EcsParameters']['TaskDefinitionArn'] = new
    save('planned-schedules.json', after)
    promote(scheduler, before, after, save)
    save('carrier-deployments.json', deployment_record(
        sha, image, manifest, changed, CARRIERS, after, provenance, identity['Arn']))
    save('release.json', {'commit':sha,'image':image,'schedules':after,'status':'schedule targets verified',
                          'note':'Workers execute on their existing schedules; production write results are not yet verified.'})
    print('Verified ECS schedule targets for', sha, digest)


if __name__ == '__main__':
    main()
