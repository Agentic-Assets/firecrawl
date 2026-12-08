#!/usr/bin/env python3
"""Opt-in isolated PostgreSQL contract for Essex historical identity checks.

Creates only a uniquely labelled disposable PostgreSQL 17 container; never
accepts an application database URL. Run from a standalone no-hardlinks clone.
"""
import argparse
import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cre_essex_identity as identity
import cre_ingest

IMAGE = 'sha256:2d2b8998d31037bf721cfdf764d76ba74171b4fab3431b7f72c27c56ddbdf9e3'
ENV = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': str(Path.home()), 'LANG': 'C.UTF-8'}
BASE = 'https://essexrealtygroup.com/'


def call(argv, *, data=None, check=True, timeout=30):
    result = subprocess.run(argv, input=data, text=True, capture_output=True, env=ENV, timeout=timeout, check=False)
    if check and result.returncode:
        raise RuntimeError(f'fixture command failed ({result.returncode}): {argv[0]} {result.stderr[-500:]}')
    return result


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def page(url, *ids, invalid=False):
    return {'sourceKey': 'essex-realty', 'claims': [
        {'essexWordpressPage': {'type': 'wrong' if invalid else 'wordpress_properties_post',
                                'id': native, 'canonicalUrl': url}} for native in ids]}


def verify_positive_writer(container, lines):
    """Run the maintained real-schema writer and its scoped readback."""
    from tests.test_cre_essex_preseal import _two_member_artifact

    def sql(program, *, database='essex_positive', check=True):
        return call(['docker', 'exec', '-i', container, 'psql', '-X', '-qAt', '-v', 'ON_ERROR_STOP=1',
                     '-U', 'postgres', '-d', database], data=program, check=check)

    sql('CREATE DATABASE essex_positive;', database='postgres')
    source = Path(__file__).resolve().parents[2] / 'sql'
    schema = (source / '000_run_all.sql').read_text()
    schema = re.sub(r'^\\i (\S+)\s*$', lambda m: (source / m[1]).read_text(), schema, flags=re.MULTILINE)
    lifecycle = r"""
\set CRE_APPROVE_LISTING_LIFECYCLE 1
\set CRE_LISTING_LIFECYCLE_OPERATOR cayman
\set CRE_LISTING_LIFECYCLE_APPROVAL_REF AGENTIC-5272
\set CRE_LISTING_LIFECYCLE_CONFIRM 'APPLY 016_cre_listing_lifecycle'
"""
    sql(schema + lifecycle + (source / '016_cre_listing_lifecycle.sql').read_text())
    now = '2026-11-03T08:15:20Z'
    artifact = _two_member_artifact()
    held, peer = artifact['listings']
    held.update(name='Current contradicting claim', description='Different current description',
                transactionMode='sale', transactionType='Sale')
    peer.update(name='Verified new partial observation', description='Fresh evidence', photos=['https://example.test/new.jpg'],
                transactionMode='sale', transactionType='Sale')
    old_held = dict(held, name='Older claim', description='Historic description',
                    photos=['https://example.test/held.jpg'],
                    essexWordpressPage=dict(held['essexWordpressPage'], id='999'))
    old_peer = dict(peer, name='Previous peer title', description='Previous evidence',
                    photos=['https://example.test/prior.jpg'])
    old_rows = [cre_ingest.to_row(value, {}, now) for value in (old_held, old_peer)]
    job = [{'slug': 'essex-realty', 'discovered': 2, 'saved': 2, 'errors': 0, 'notes': 'synthetic'}]
    sql(cre_ingest.build_sql(old_rows, job, now, set()))
    sql("UPDATE credeals.cre_listings SET status='inactive', deleted_at='2026-11-01' "
        "WHERE external_id='properties/peer';")
    held_where = " WHERE external_id='properties/example';"
    held_before = sql('SELECT row_to_json(l)::text FROM credeals.cre_listings l' + held_where).stdout
    index_before = sql('SELECT row_to_json(i)::text FROM credeals.cre_source_index i ORDER BY external_id;').stdout
    fresh_url = BASE + 'properties/fresh-peer/'
    unrelated = dict(peer, id='properties/fresh-peer', url=fresh_url, name='Fresh peer', photos=[],
                     essexWordpressPage=dict(peer['essexWordpressPage'], id='222', canonicalUrl=fresh_url))
    artifact['listings'].append(unrelated)
    job[0]['discovered'] = job[0]['saved'] = 3
    rows = identity.stage_essex_identity(artifact)
    result = sql('BEGIN READ ONLY;\n' + identity.probe_sql(rows, include_partner_rows=True) + ';\nROLLBACK;').stdout.strip()
    values = result.split('|')
    fields = ('brokerages', 'staged', 'joined', 'claims', 'invalid', 'conflicts', 'held_external_ids', 'partner_witnesses')
    conflicts, held_ids, witnesses = identity.classify_probe_result(
        [dict(zip(fields, values, strict=True))], {row['external_id'] for row in rows}, include_partner_rows=True
    )
    assert conflicts == 1 and held_ids == ['properties/example'] and len(witnesses) == 1
    binding = {'artifact_sha256': 'a'*64, 'generation_id': 'generation', 'producer_sha': 'b'*40,
               'database_target_sha256': 'c'*64}
    report = {'schema': identity.PRESEAL_PARTNER_SCHEMA, 'source': 'essex-realty', **binding,
              'staged_count': len(rows), 'staged_sha256': identity.projection_digest(rows),
              'conflicts': conflicts, 'verdict': 'hold', 'held_external_ids': held_ids, 'partner_witnesses': witnesses}
    raw = json.dumps(report).encode()
    _, _, partition = identity.bind_preseal_report(rows, raw, binding, 'd'*64)
    claims = identity.positive_writer_claims(rows, raw, binding, 'd'*64, partition)
    ready_rows = [cre_ingest.to_row(item, {}, now) for item in artifact['listings']]
    normal = sql(cre_ingest.build_sql(ready_rows, job, now, set()), check=False)
    assert normal.returncode and 'Essex identity contradiction in historical rows' in normal.stderr
    guarded = cre_ingest.build_sql(ready_rows, job, now, set(), essex_positive_claims=claims)
    sql("UPDATE credeals.cre_listing_images SET alt_text='changed after proof' WHERE url='https://example.test/held.jpg';")
    stale = sql(guarded, check=False)
    assert stale.returncode and 'Essex positive partition changed before mutation' in stale.stderr
    sql("UPDATE credeals.cre_listing_images SET alt_text=NULL WHERE url='https://example.test/held.jpg';")
    sql(guarded)
    assert sql('SELECT row_to_json(l)::text FROM credeals.cre_listings l' + held_where).stdout == held_before
    assert sql('SELECT row_to_json(i)::text FROM credeals.cre_source_index i ORDER BY external_id;').stdout == index_before
    assert sql("SELECT status || '|' || (deleted_at IS NOT NULL)::text FROM credeals.cre_listings "
               "WHERE external_id='properties/peer';").stdout.strip() == 'inactive|true'
    assert sql("SELECT raw_data->>'name' FROM credeals.cre_listings WHERE external_id='properties/peer';").stdout.strip() == 'Previous peer title'
    assert sql("SELECT (status IS NULL)::text || '|' || transaction_type FROM credeals.cre_listings "
               "WHERE external_id='properties/fresh-peer';").stdout.strip() == 'true|sale'
    assert sql('SELECT count(*) FROM credeals.cre_listing_images;').stdout.strip() == '3'
    assert sql('BEGIN READ ONLY;\n' + identity.positive_readback_sql(claims) + ';\nROLLBACK;').stdout.strip() == '2|[]|t'
    sql("UPDATE credeals.cre_listing_images SET alt_text='changed after readback' WHERE url='https://example.test/held.jpg';")
    assert sql('BEGIN READ ONLY;\n' + identity.positive_readback_sql(claims) + ';\nROLLBACK;').stdout.strip() == '2|[]|f'
    read_history = "SELECT raw_data->>'latestEssexPositiveObservation' FROM credeals.cre_listings WHERE external_id='properties/peer';"
    history = sql(read_history).stdout
    sql(cre_ingest.build_sql([ready_rows[1]], job, now, set()))
    assert sql(read_history).stdout == history
    lines.append('PASS real-schema positive Essex peer write, preserved old source index, image children and held footprints')
    lines.append('PASS exact readback and same-held pre-write footprint drift refusal')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute-disposable-fixture', action='store_true', required=True)
    parser.add_argument('--proof-dir', required=True)
    parser.add_argument('--positive-writer-only', action='store_true')
    args = parser.parse_args()
    proof = Path(args.proof_dir).expanduser()
    if not proof.is_absolute() or proof.exists() or any(p.is_symlink() for p in (proof, *proof.parents)):
        raise ValueError('new unaliased proof directory required')
    proof.mkdir(mode=0o700)
    token = uuid.uuid4().hex
    name = 'cre-essex-contract-' + token
    container = None
    def docker(*args, check=True, timeout=30):
        return call(['docker', *args], check=check, timeout=timeout)
    def cleanup():
        target = container or name
        inspect = docker('inspect', '--format', '{{.Id}} {{.Name}} {{index .Config.Labels "com.agenticassets.fixture-token"}}',
                         target, check=False)
        if inspect.returncode:
            raise RuntimeError('owned fixture cleanup could not be confirmed')
        fields = inspect.stdout.strip().split()
        if len(fields) != 3 or not re.fullmatch('[0-9a-f]{64}', fields[0]) or fields[1] != '/' + name or fields[2] != token:
            raise RuntimeError('fixture identity mismatch; refusing removal')
        if container is not None and fields[0] != container:
            raise RuntimeError('fixture ID mismatch; refusing removal')
        docker('rm', '-f', fields[0])
        if docker('inspect', fields[0], check=False).returncode == 0:
            raise RuntimeError('fixture removal unconfirmed')
        docker('info', '--format', '{{.ID}}')
    try:
        result = docker('create', '--pull', 'never', '--name', name, '--label', 'com.agenticassets.fixture-token=' + token,
                        '--network', 'none', '--cpus', '0.5',
                        '--memory', '512m', '--memory-swap', '512m', '--pids-limit', '96',
                        '--tmpfs', '/var/lib/postgresql/data:rw,nosuid,size=128m',
                        '--env', 'POSTGRES_HOST_AUTH_METHOD=trust', IMAGE)
        container = result.stdout.strip()
        if not re.fullmatch('[0-9a-f]{64}', container):
            raise RuntimeError('unexpected fixture container ID')
        docker('start', container)
        details = json.loads(docker('inspect', container).stdout)[0]
        limits = details['HostConfig']
        if (details['Image'] != IMAGE or limits['NanoCpus'] != 500000000 or limits['Memory'] != 512 * 1024 * 1024
                or limits['PidsLimit'] != 96 or limits['NetworkMode'] != 'none'):
            raise RuntimeError('fixture image or resource limits differ')
        for _ in range(60):
            if docker('exec', container, 'pg_isready', '-U', 'postgres', check=False).returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError('fixture PostgreSQL readiness timed out')
        if details['NetworkSettings']['Ports']:
            raise RuntimeError('fixture unexpectedly published ports')
        (proof / 'container.json').write_text(json.dumps({
            'id': container, 'name': name, 'fixture_token': token, 'image': IMAGE,
            'network': 'none', 'cpus': 0.5, 'memory_bytes': 512 * 1024 * 1024,
            'pids_limit': 96,
        }, indent=2) + '\n')
        def sql(text, *, check=True):
            return call(['docker', 'exec', '-i', container, 'psql', '-X', '-qAt', '-v', 'ON_ERROR_STOP=1',
                         '-U', 'postgres', '-d', 'postgres'], data=text, check=check)
        for _ in range(60):
            probe = sql('SELECT 1;', check=False)
            if probe.returncode == 0 and probe.stdout.strip() == '1':
                break
            time.sleep(0.5)
        else:
            raise RuntimeError('isolated fixture PostgreSQL readiness timed out')
        version = int(sql('SHOW server_version_num;').stdout.strip())
        if not 170000 <= version < 180000:
            raise RuntimeError('fixture server is not PostgreSQL 17')
        if args.positive_writer_only:
            lines = [f'PASS PostgreSQL {version}, pinned image, network-none and resource limits']
            verify_positive_writer(container, lines)
            (proof / 'results.txt').write_text('\n'.join(lines) + '\n')
            print('\n'.join(lines))
            return
        sql('CREATE SCHEMA credeals; CREATE TABLE credeals.cre_listings '
            '(brokerage_id integer, external_id text, source_url text, raw_data jsonb, deleted_at timestamptz, '+
            "status text DEFAULT 'active', title text DEFAULT 'Title', address text DEFAULT 'Address', city text DEFAULT 'City', "+
            "state text DEFAULT 'IL', transaction_type text DEFAULT 'sale', description text DEFAULT 'Description', id serial); "+
            "CREATE TABLE credeals.cre_brokerages (id integer, slug text); INSERT INTO credeals.cre_brokerages VALUES (1, 'essex-realty'); "
            'CREATE TABLE credeals.cre_source_index (brokerage_id integer, external_id text, source_key text, url text, '+
            'observation_present boolean, soft_deleted boolean, id serial);')
        candidate_url = BASE + 'properties/foo/'
        stage = ("CREATE TEMP TABLE _src (brokerage_id integer, external_id text, source_url text, raw_data jsonb, title text DEFAULT 'Title', address text DEFAULT 'Address', city text DEFAULT 'City', state text DEFAULT 'IL', transaction_type text DEFAULT 'sale', description text DEFAULT 'Description');\n"
                 'INSERT INTO _src (brokerage_id, external_id, source_url, raw_data) VALUES (1, ' + literal('properties/foo') + ', ' + literal(candidate_url) + ', '
                 + literal(json.dumps(page(candidate_url, '101'))) + '::jsonb);\n')
        generated = cre_ingest.build_sql([], [], '2026-01-01T00:00:00Z', [])
        start = generated.index('-- Essex keeps historical literal property-path keys.')
        end = generated.index('-- (H4a) Capture prior watched values', start)
        guard = generated[start:end]
        incoming = identity.incoming_claims_sql().strip().rstrip(';')
        invalid = identity.invalid_incoming_sql().strip().rstrip(';')
        historical = identity.historical_claims_sql().strip().rstrip(';')
        conflict = identity.historical_conflicts_sql().strip().rstrip(';')
        if any(fragment not in guard for fragment in (incoming, invalid, historical, conflict)):
            raise AssertionError('precheck predicates are not the actual generated transaction guard')
        def inspect_count():
            program = ('BEGIN;\n' + stage +
                       'CREATE TEMP TABLE _essex_identity_claims ON COMMIT DROP AS ' + incoming + ';\n'
                       'CREATE TEMP TABLE _essex_historical_identity_claims ON COMMIT DROP AS ' + historical + ';\n'
                       'SELECT count(*) FROM (' + conflict + ') AS conflicts;\nROLLBACK;\n')
            result = sql(program)
            return int(result.stdout.strip())
        def invalid_count(raw_data):
            valid_json = literal(json.dumps(page(candidate_url, '101')))
            mutated = stage.replace(valid_json, literal(json.dumps(raw_data)))
            if mutated == stage:
                raise AssertionError('incoming fixture mutation did not change staging')
            program = ('BEGIN;\n' + mutated + 'CREATE TEMP TABLE _essex_identity_claims ON COMMIT DROP AS '
                       + incoming + ';\nSELECT count(*) FROM (' + invalid + ') AS invalid_rows;\nROLLBACK;\n')
            return int(sql(program).stdout.strip())
        for label, payload in (('malformed incoming native', page(candidate_url, '101', invalid=True)),
                               ('multiple incoming natives', page(candidate_url, '101', '102'))):
            if invalid_count(payload) != 1:
                raise AssertionError(label + ' must fail the actual incoming predicate')
            print('PASS', label)

        def history(external, url, ids=(), *, deleted=False, invalid=False, brokerage=1):
            value = literal(json.dumps(page(url, *ids, invalid=invalid))) + '::jsonb'
            sql('INSERT INTO credeals.cre_listings (brokerage_id, external_id, source_url, raw_data, deleted_at) VALUES (' + str(brokerage) + ', ' + literal(external) + ', '
                + literal(url) + ', ' + value + ', ' + ("'2026-01-01'" if deleted else 'NULL') + ');')
        other_url = BASE + 'properties/bar/'
        cases = [
            ('same URL, different key', 'properties/bar', candidate_url, (), True, False, 1, 1),
            ('same key, different URL', 'properties/foo', other_url, (), False, False, 1, 1),
            ('same native, other identity', 'properties/bar', other_url, ('101',), False, False, 1, 1),
            ('same identity, different native without index', 'properties/foo', candidate_url, ('102',), False, False, 1, 1),
            ('multiple historical natives', 'properties/foo', candidate_url, ('101', '102'), False, False, 1, 1),
            ('malformed historical native', 'properties/foo', candidate_url, ('101',), False, True, 1, 1),
            ('unknown historical native', 'properties/foo', candidate_url, (), False, False, 1, 0),
            ('different brokerage', 'properties/bar', candidate_url, ('101',), True, False, 2, 0),
        ]
        lines = [f'PASS PostgreSQL {version}, pinned image, network-none and resource limits']
        for label, external, url, ids, deleted, invalid, brokerage, expected in cases:
            sql('TRUNCATE credeals.cre_listings;')
            history(external, url, ids, deleted=deleted, invalid=invalid, brokerage=brokerage)
            actual = inspect_count()
            if actual != expected:
                raise AssertionError(f'{label}: expected {expected}, got {actual}')
            lines.append(f'PASS {label}: {actual}')
        sql('TRUNCATE credeals.cre_listings;')
        history('properties/foo', candidate_url, ('102',))
        sql("INSERT INTO credeals.cre_source_index (brokerage_id, external_id, source_key, url, observation_present, soft_deleted) VALUES (1, 'properties/foo', 'essex-realty', "
            + literal(candidate_url) + ", true, false);")
        if inspect_count() != 0:
            raise AssertionError('matching active republished identity should pass')
        lines.append('PASS matching active republished identity')
        projected = [{'slug': 'essex-realty', 'external_id': 'properties/foo', 'source_url': candidate_url,
                      'raw_data': page(candidate_url, '101'), 'title': 'Title', 'address': 'Address',
                      'city': 'City', 'state': 'IL', 'transaction_type': 'sale', 'description': 'Description'}]
        result = sql('BEGIN TRANSACTION READ ONLY;\n' + identity.probe_sql(projected) + ';\nROLLBACK;')
        if result.stdout.strip() != '1|1|1|1|0|0|[]':
            raise AssertionError('actual preseal query did not agree with generated guard')
        lines.append('PASS actual preseal query and transaction guard agree')
        peer_url = BASE + 'properties/peer/'
        peer = dict(projected[0], external_id='properties/peer', source_url=peer_url,
                    raw_data=page(peer_url, '201'))
        for slug in ('alias-one', 'alias-two'):
            history('properties/' + slug, BASE + 'properties/' + slug + '/', ('101',))
        result = sql('BEGIN TRANSACTION READ ONLY;\n' + identity.probe_sql([*projected, peer]) + ';\nROLLBACK;')
        if result.stdout.strip() != '1|2|2|2|0|2|["properties/foo"]':
            raise AssertionError('the preseal must return one distinct held identity for two historic pairs')
        lines.append('PASS two conflict pairs bind one staged hold and retain one eligible peer')

        cohort = [*projected, peer]
        external_ids = {row['external_id'] for row in cohort}
        binding = {'artifact_sha256': 'a' * 64, 'generation_id': 'fixture-generation',
                   'producer_sha': 'b' * 40, 'database_target_sha256': 'c' * 64}
        coverage_digest = 'd' * 64

        def locked_preseal_report():
            result = sql('BEGIN TRANSACTION ISOLATION LEVEL READ COMMITTED READ ONLY;\n'
                         + cre_ingest.lifecycle_transaction_lock_sql() + '\n'
                         + identity.probe_sql(cohort) + ';\nROLLBACK;')
            columns = ('brokerages', 'staged', 'joined', 'claims', 'invalid', 'conflicts', 'held_external_ids')
            row = dict(zip(columns, result.stdout.strip().splitlines()[-1].split('|'), strict=True))
            conflicts, held = identity.classify_probe_result([row], external_ids)
            return json.dumps({
                'schema': identity.PRESEAL_IDENTITY_SCHEMA, 'source': 'essex-realty', **binding,
                'staged_count': len(cohort), 'staged_sha256': identity.projection_digest(cohort),
                'conflicts': conflicts, 'held_external_ids': held, 'verdict': 'hold' if conflicts else 'clear',
            }, sort_keys=True).encode()

        raw = locked_preseal_report()
        report, held, partition = identity.bind_preseal_report(cohort, raw, binding, coverage_digest)
        assert held == ['properties/foo'] and partition['peer_count'] == 1
        assert partition['peer_staged_sha256'] == identity.projection_digest([peer])
        assert partition['write_authorized'] is False
        assert identity.bind_preseal_report(
            cohort, locked_preseal_report(), binding, coverage_digest, expected_partition=partition,
        )[2] == partition
        for slug in ('alias-one', 'alias-two'):
            alias = 'properties/' + slug
            new_raw = json.dumps(page(BASE + alias + '/', '201'))
            sql('UPDATE credeals.cre_listings SET raw_data = ' + literal(new_raw)
                + '::jsonb WHERE external_id = ' + literal(alias) + ';')
        changed = locked_preseal_report()
        changed_report, changed_held, _ = identity.bind_preseal_report(cohort, changed, binding, coverage_digest)
        assert changed_held == ['properties/peer'] and changed_report['conflicts'] == report['conflicts']
        try:
            identity.bind_preseal_report(cohort, changed, binding, coverage_digest, expected_partition=partition)
        except ValueError as error:
            if 'sealed peer partition' not in str(error):
                raise
        else:
            raise AssertionError('same-count historical turnover qualified the original Essex partition')
        lines.append('PASS exact historical membership reproof under lifecycle lock detects same-count turnover')
        sql("DELETE FROM credeals.cre_listings WHERE external_id IN ('properties/alias-one', 'properties/alias-two');")
        sql("INSERT INTO credeals.cre_source_index (brokerage_id, external_id, source_key, url, observation_present, soft_deleted) VALUES (1, 'properties/foo', 'essex-realty', "
            + literal(candidate_url) + ", true, false);")
        if inspect_count() != 1:
            raise AssertionError('duplicate matching index rows must hold')
        sql('DELETE FROM credeals.cre_source_index WHERE ctid IN '
            '(SELECT ctid FROM credeals.cre_source_index LIMIT 1);')
        lines.append('PASS duplicate matching source-index witnesses hold')
        sql("INSERT INTO credeals.cre_source_index (brokerage_id, external_id, source_key, url, observation_present, soft_deleted) VALUES (1, 'properties/foo', 'other', "
            + literal(candidate_url) + ", false, true);")
        if inspect_count() != 1:
            raise AssertionError('mixed source-index witnesses must hold')
        sql("DELETE FROM credeals.cre_source_index WHERE source_key='other';")
        lines.append('PASS mixed duplicate source-index witnesses hold')
        for label, mutation in [
            ('changed description', "description='other'"), ('missing address', 'address=NULL'),
            ('inactive', "status='inactive'"), ('deleted', "deleted_at='2026-01-01'"),
            ('terminal status', "status='sold'"),
        ]:
            sql("UPDATE credeals.cre_listings SET status='active', deleted_at=NULL, address='Address', "
                "description='Description'; UPDATE credeals.cre_listings SET " + mutation + ';')
            if inspect_count() != 1:
                raise AssertionError(label + ' must hold')
            lines.append('PASS ' + label + ' holds')
        sql("UPDATE credeals.cre_listings SET status='active', deleted_at=NULL, address='Address', description='Description';")
        if inspect_count() != 0:
            raise AssertionError('transition race precheck must clear')
        sql("UPDATE credeals.cre_listings SET deleted_at='2026-01-01'; "
            "CREATE TABLE credeals.fixture_child (value text); INSERT INTO credeals.fixture_child VALUES ('before');")
        final = sql("BEGIN; UPDATE credeals.fixture_child SET value='changed';\n" + stage + guard +
                    "\nUPDATE credeals.fixture_child SET value='replaced'; COMMIT;", check=False)
        if final.returncode == 0 or 'Essex identity contradiction in historical rows' not in final.stderr:
            raise AssertionError('post-lock guard did not refuse changed row')
        if sql('SELECT value FROM credeals.fixture_child;').stdout.strip() != 'before':
            raise AssertionError('guard failure did not roll back earlier DML')
        lines.append('PASS active precheck then deleted row: generated guard rolls back prior DML and children')
        # Hold the listing row in another transaction until the generated lock path waits.
        sql("UPDATE credeals.cre_listings SET deleted_at=NULL; UPDATE credeals.fixture_child SET value='before';")
        if inspect_count() != 0:
            raise AssertionError('concurrent transition precheck must clear')
        lock_start = generated.index('CREATE TEMP TABLE _present_source_locks')
        lock_end = generated.index('-- Essex keeps historical literal property-path keys.', lock_start)
        locks = generated[lock_start:lock_end]
        blocker = subprocess.Popen(
            ['docker', 'exec', '-i', container, 'stdbuf', '-oL', 'psql', '-X', '-qAt',
             '-v', 'ON_ERROR_STOP=1', '-U', 'postgres', '-d', 'postgres'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=ENV,
        )
        try:
            blocker.stdin.write("BEGIN; UPDATE credeals.cre_listings SET deleted_at='2026-01-01';\n"
                                "\\echo LOCKED\nSELECT pg_sleep(3); COMMIT;\n")
            blocker.stdin.flush()
            if blocker.stdout.readline().strip() != 'LOCKED':
                raise AssertionError('concurrent fixture did not lock listing')
            start_wait = time.monotonic()
            concurrent = sql("BEGIN; UPDATE credeals.fixture_child SET value='changed';\n" + stage + locks + guard +
                             "\nUPDATE credeals.fixture_child SET value='replaced'; COMMIT;", check=False)
            elapsed = time.monotonic() - start_wait
            if elapsed < 1 or concurrent.returncode == 0 or 'Essex identity contradiction in historical rows' not in concurrent.stderr:
                raise AssertionError(f'generated locks did not wait and recheck concurrent committed change: '
                                     f'{elapsed:.3f}s, rc={concurrent.returncode}, {concurrent.stderr}')
            if sql('SELECT value FROM credeals.fixture_child;').stdout.strip() != 'before':
                raise AssertionError('concurrent guard failure did not roll back child sentinel')
            lines.append('PASS generated locks wait for concurrent commit; guard refuses and rolls back child DML')
        finally:
            blocker.stdin.close()
            try:
                blocker.wait(timeout=10)
            except subprocess.TimeoutExpired:
                blocker.kill()
                blocker.wait(timeout=10)
                raise
            if blocker.returncode:
                raise AssertionError('concurrent fixture transaction failed')
        sql('TRUNCATE credeals.cre_source_index;')
        sql('TRUNCATE credeals.cre_listings;')
        null_claim = literal(json.dumps({'sourceKey': 'essex-realty', 'essexWordpressPage': None}))
        sql('INSERT INTO credeals.cre_listings (brokerage_id, external_id, source_url, raw_data, deleted_at) VALUES (1, ' + literal('properties/foo') + ', '
            + literal(candidate_url) + ', ' + null_claim + '::jsonb, NULL);')
        if inspect_count() != 0:
            raise AssertionError('null historical claim must remain unknown')
        lines.append('PASS null historical native remains unknown')
        sql('TRUNCATE credeals.cre_listings;')
        history('properties/foo', candidate_url, ('101',))
        if inspect_count() != 0:
            raise AssertionError('initial race precheck should be clear')
        history('properties/bar', candidate_url, ('101',), deleted=True)
        final = sql('BEGIN;\n' + stage + guard + '\nSELECT 1;\nCOMMIT;\n', check=False)
        if final.returncode == 0 or 'Essex identity contradiction in historical rows; refusing mutation' not in final.stderr:
            raise AssertionError('actual generated final guard failed to refuse the introduced race')
        if sql('SELECT count(*) FROM credeals.cre_listings;').stdout.strip() != '2':
            raise AssertionError('guard changed fixture history')
        lines.append('PASS clear precheck then injected history race: final generated guard refused before DML')
        verify_positive_writer(container, lines)
        (proof / 'results.txt').write_text('\n'.join(lines) + '\n')
        print('\n'.join(lines))
    finally:
        original = sys.exc_info()[1]
        try:
            cleanup()
        except Exception as error:
            if original is None:
                raise
            original.add_note('fixture cleanup unconfirmed: ' + str(error))
            print('fixture cleanup unconfirmed: ' + str(error), file=sys.stderr)
        else:
            (proof / 'cleanup.txt').write_text('unique labelled disposable container removed; no serving container targeted\n')


if __name__ == '__main__':
    main()
