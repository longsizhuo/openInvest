"""Operator activation for new automatic size-free holder notices. Default: shadow."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import sqlite3
from contextlib import closing

from openinvest.core.decision_evidence import code_version, config_snapshot
from openinvest.core.evidence_eligibility import Eligibility, digest
from openinvest.core.evaluation_protocol import timestamp, validate_protocol


log = logging.getLogger(__name__)


class ReleaseNotApproved(ValueError):
    """The release or its reviewed dependencies do not authorize this notice."""


OBJECTIVES = {'BUY':'growth','ACCUMULATE':'growth','TRIM':'protection','SELL':'protection'}


def _scope(root):
    path = root / 'db/notification_outbox.sqlite'
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        row = db.execute("SELECT value FROM notification_meta WHERE key='scope'").fetchone()
    if not row or not re.fullmatch('[a-f0-9]{32}',row[0]):
        raise ValueError('unbound_notification_scope')
    return row[0]


def identity(root, symbol, objective):
    if not isinstance(symbol,str) or not symbol or objective not in ('growth','protection'):
        raise ValueError('invalid_holder_notice_scope')
    config = config_snapshot()
    return {'schema':'openinvest.holder_notice_release.v1','notification_scope':_scope(root),
            'instrument':symbol,'objective':objective,'code_sha256':code_version(),
            'runtime_config_sha256':digest(config),'model_version':config['model_runtime']['model']}


def _enabled_file(root, symbol, objective):
    return root/'integrity/holder_notice_activation'/(digest([symbol,objective])+'.json')


def _check(root, symbol, objective, model, bundle):
    release, protocol, score, reviews = (bundle[k] for k in ('release','protocol','score','reviews'))
    active = identity(root,symbol,objective)
    if not model or model=='unknown' or model!=active['model_version'] or any(release.get(k)!=v for k,v in active.items()):
        raise ReleaseNotApproved('runtime_or_scope_changed')
    ph, sh = digest(protocol), digest(score)
    if (protocol['schema']!='openinvest.shadow_score.v1' or protocol['designation']!='prospective'
            or protocol['instrument']!=symbol or protocol['model_version']!=model
            or protocol['version_sha256']['code']!=active['code_sha256']
            or protocol['action_policy']['objective']!=objective
            or score['schema']!='openinvest.shadow_score_result.v2' or score['designation']!='prospective'
            or score['prediction']['status']!='passed' or score['action']['status']!='passed'
            or score['publication_authorized'] is not False or score['execution_authorized'] is not False
            or score['learning_authorized'] is not False or score['protocol_sha256']!=ph
            or release['protocol_sha256']!=ph or release['score_sha256']!=sh):
        raise ReleaseNotApproved('prospective_prediction_and_use_not_proved')
    candidate=protocol['candidate_id']
    if not isinstance(candidate,str) or not re.fullmatch('[A-Za-z0-9_-]{1,128}',candidate):
        raise ReleaseNotApproved('invalid_candidate')
    journal=root/'integrity'
    prereg=json.loads((journal/'candidates'/(candidate+'.json')).read_text())
    data_hash=release['final_dataset_sha256']
    uses=json.loads((journal/'final_set_uses.json').read_text())
    registered = prereg['payload']
    legacy = registered['protocol']
    validate_protocol(legacy)
    if (not re.fullmatch('[a-f0-9]{64}',data_hash) or prereg['sha256']!=digest(registered)
            or registered['protocol_sha256']!=digest(legacy)
            or legacy['designation']!='prospective_investment_evaluation'
            or registered['candidate']['id']!=candidate or registered['candidate']['shadow_protocol_sha256']!=ph
            or uses['datasets'].get(data_hash)!=candidate
            or not any(w['candidate']==candidate and w['start']==legacy['final_start'] and w['end']==legacy['final_end']
                       for w in uses['windows'])
            or timestamp(prereg['registered_at'])>timestamp(protocol['frozen_at'])
            or timestamp(protocol['frozen_at'])>=timestamp(legacy['final_start'])
            or timestamp(protocol['blocks'][0][0])!=timestamp(legacy['final_start'])
            or timestamp(protocol['blocks'][-1][1])!=timestamp(legacy['final_end'])
            or timestamp(legacy['final_end'])>datetime.now(timezone.utc)):
        raise ReleaseNotApproved('missing_or_late_preregistration_and_holdout')
    parent_payloads={'protocol:'+ph:protocol,'evaluation:'+sh:score}
    release_hash = digest(release)
    author = release['author']
    if (not isinstance(author,str) or not author.strip() or not isinstance(reviews,list) or len(reviews)!=3
            or {r['role'] for r in reviews}!={'engineering','data','statistics'}
            or len({r['reviewer'] for r in reviews})!=3):
        raise ReleaseNotApproved('independent_reviews_missing')
    for review in reviews:
        if (not isinstance(review['reviewer'],str) or not review['reviewer'].strip() or review['reviewer']==author
                or review['release_sha256']!=release_hash or review['conclusion']!='passed' or review['open_blockers']!=[]):
            raise ReleaseNotApproved('independent_review_blocked')
        parent_payloads['review:'+digest(review)]=review
    gate=Eligibility(root)
    artifact='release:holder_notices:'+release_hash
    registry=json.loads((journal/'eligibility.json').read_text())['artifacts']
    required={*parent_payloads,'dataset:'+data_hash}
    if (set(registry.get(artifact,{}).get('parents',()))!=required
            or registry.get('dataset:'+data_hash,{}).get('sha256')!=data_hash):
        raise ReleaseNotApproved('release_lineage_missing')
    if not all(gate.allows(k,v,'advice') for k,v in parent_payloads.items()) or not gate.allows(artifact,release,'advice'):
        raise ReleaseNotApproved('independent_advice_grants_missing_or_revoked')
    return release_hash


def approved_release(root, symbol, direction, model):
    """Recheck for each recipient attempt. Missing, corrupt or revoked records stay in shadow."""
    if not isinstance(symbol,str) or not symbol or not isinstance(direction,str) or not isinstance(model,str):
        return None
    objective=OBJECTIVES.get(direction)
    if not objective:
        return None
    root = Path(root)
    path = _enabled_file(root, symbol, objective)
    try:
        bundle = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    try:
        return _check(root, symbol, objective, model, bundle)
    except (ReleaseNotApproved, FileNotFoundError) as error:
        log.warning(
            "holder direction release is unavailable",
            extra={"symbol": symbol, "objective": objective,
                   "reason": str(error) if isinstance(error, ReleaseNotApproved) else "review_evidence_missing"},
        )
        return None


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation',choices=['identity','enable','disable','status'])
    parser.add_argument('--data-root',type=Path,required=True)
    parser.add_argument('--symbol',required=True)
    parser.add_argument('--objective',choices=['growth','protection'],required=True)
    parser.add_argument('--bundle',type=Path)
    args = parser.parse_args(argv)
    root = args.data_root.resolve()
    from openinvest.paths import INVEST_ROOT
    if root!=INVEST_ROOT.resolve():
        parser.error('Use the actual account INVEST_HOME for runtime configuration and evidence.')
    path=_enabled_file(root,args.symbol,args.objective)
    from openinvest.core.memory_store import _atomic_write_text,_file_lock
    if args.operation=='disable':
        with _file_lock(path):
            path.unlink(missing_ok=True)
        print('shadow')
        return
    if args.operation=='status' and not path.exists():
        print('shadow')
        return
    active=identity(root,args.symbol,args.objective)
    if args.operation=='identity':
        print(json.dumps(active, sort_keys=True))
        return
    if args.operation=='status':
        direction='BUY' if args.objective=='growth' else 'TRIM'
        print(approved_release(root, args.symbol, direction, active['model_version']) or 'shadow')
        return
    if not args.bundle:
        parser.error('enable requires an independently reviewed release bundle')
    bundle=json.loads(args.bundle.read_text())
    try:
        with _file_lock(path):
            digest_value=_check(root,args.symbol,args.objective,active['model_version'],bundle)
            path.parent.chmod(0o700)
            _atomic_write_text(path,json.dumps(bundle,ensure_ascii=False,sort_keys=True))
            path.chmod(0o600)
    except (OSError,ValueError,KeyError,IndexError,TypeError,AttributeError,sqlite3.Error) as err:
        parser.exit(1,f'release refused: {err}\n')
    print(digest_value)


if __name__ == '__main__':
    main()
