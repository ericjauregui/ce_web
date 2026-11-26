"""Read and validate the R2 reel inventory shared by website and TV builds."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import math
import subprocess
from urllib.parse import quote, urlencode
from xml.etree import ElementTree

from sync_tiktok import R2


CURL = ['curl', '--silent', '--show-error', '--fail', '--max-time', '180', '--config', '-']


def list_etags(config, prefix):
    ns = {'s': 'http://s3.amazonaws.com/doc/2006-03-01/'}
    query = {'list-type': '2', 'prefix': prefix}
    keys = {}
    while True:
        result = subprocess.run(CURL + [f'{R2}?{urlencode(query)}'], input=config,
                                text=True, stdout=subprocess.PIPE, check=True)
        listing = ElementTree.fromstring(result.stdout)
        keys.update((node.findtext('s:Key', namespaces=ns), node.findtext('s:ETag', namespaces=ns))
                    for node in listing.findall('s:Contents', ns))
        token = listing.findtext('s:NextContinuationToken', namespaces=ns)
        if not token:
            break
        query['continuation-token'] = token
    return keys


def list_keys(config, prefix):
    return list(list_etags(config, prefix))


def read_json(config, key):
    result = subprocess.run(CURL + ['--retry', '2', '--retry-all-errors', f'{R2}/{quote(key, safe="/")}'],
                            input=config, text=True, stdout=subprocess.PIPE, check=True)
    return json.loads(result.stdout)


def read_inventory(config, prefix):
    keys = set(list_keys(config, prefix))
    metadata = sorted(key for key in keys if key.startswith(prefix + 'metadata/')
                      and key.endswith('.json'))
    records = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for record in pool.map(lambda key: read_json(config, key), metadata):
            video = record['video_key']
            poster = record['poster_key']
            if video not in keys or poster not in keys:
                raise RuntimeError(f'Incomplete media for {video}')
            if video in records or not math.isfinite(record['timestamp']):
                raise RuntimeError(f'Invalid or duplicate metadata for {video}')
            records[video] = record
    return keys, records


def eligible_video_keys(keys, records, prefix, protected, now, *, archived=()):
    cutoff = (now - timedelta(days=365)).timestamp()
    return [
        key for key in sorted(keys)
        if key.startswith(prefix)
        and '/' not in key.removeprefix(prefix)
        and key.lower().endswith('.mp4')
        and (key in protected or (key not in archived and key in records
                                  and records[key]['timestamp'] >= cutoff))
    ]
