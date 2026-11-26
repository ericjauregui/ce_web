"""Classify and select reels for the TV compilation only."""
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import random
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from build_loop import probe

CATEGORIES = {
    'product_closeup': 'Tight, clearly visible closeups of earrings, worn or unworn',
    'product_display': 'Trays, display cards, or grouped earring inventory with the earrings clearly visible',
    'older_male_speaker': 'Older man addressing the camera or visibly speaking in an interview',
    'speaker_focused': 'Other individual speaking to camera or in an interview',
    'booth_walkthrough': 'Company booth at a trade show shown in context',
    'showroom': 'Showroom interiors, counters, and displays shown in context',
    'packaging': 'Shipping, packing, unboxing, or boxes and bags dominate, with little visible jewelry',
    'trade_show_floor': 'Trade-show hall, aisles, badges, venue signage, or event crowds',
    'person_wearing': 'Jewelry visibly worn by a model',
    'hands_demo': 'Hands handling or presenting jewelry',
    'mixed': 'Multiple substantial visual modes',
    'other': 'None of the above',
}


def classify(path, duration, key):
    content = [{'type': 'input_text', 'text': 'Classify these frames from one wholesale earrings reel. Choose packaging when packages or the act of packing dominate. Choose product_display when actual earrings are clearly visible across trays or inventory. Distinguish a showroom interior from a booth at an event. Use older_male_speaker only when an older man appears to be the main speaker. Use a speaking category only when the frames show a person addressing a camera or interviewer. Distinguish wide booth scenes from trade-show venue scenes and close-up jewelry.'}]
    for fraction in (.15, .5, .85):
        image = subprocess.run(
            ['ffmpeg', '-v', 'error', '-ss', str(duration * fraction), '-i', str(path),
             '-frames:v', '1', '-vf', 'scale=320:-2', '-c:v', 'mjpeg', '-f', 'image2pipe', '-'],
            stdout=subprocess.PIPE, check=True).stdout
        if not image:
            raise RuntimeError(f'Could not sample {path.name}')
        content.append({'type': 'input_image',
                        'image_url': 'data:image/jpeg;base64,' + base64.b64encode(image).decode('ascii')})
    payload = {'model': 'gpt-6-luna', 'input': [{'role': 'user', 'content': content}],
               'questions': [{'name': 'visual_category', 'type': 'choice',
                              'instructions': 'Choose the dominant visual category.',
                              'choices': [{'value': name, 'description': desc}
                                          for name, desc in CATEGORIES.items()]}]}
    request = Request('https://api.openai.com/v1/decisions', data=json.dumps(payload).encode(),
                      headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=60) as response:
                answer = json.load(response)['answers'][0]
            if answer['name'] != 'visual_category' or answer['choice'] not in CATEGORIES:
                raise RuntimeError('Invalid Decisions classification')
            return answer['choice']
        except HTTPError as exc:
            if attempt == 2 or exc.code not in (429, 500, 502, 503, 504):
                raise
        except (TimeoutError, URLError):
            if attempt == 2:
                raise
        time.sleep(2 ** (attempt + 1))


def describe_reels(paths, *, use_ai):
    key = os.environ['OPENAI_API_KEY'] if use_ai else None
    def describe(path):
        duration, _ = probe(path)
        return {'filename': path.name, 'seconds': duration,
                'category': classify(path, duration, key) if key else 'other'}

    paths = sorted(paths)
    with ThreadPoolExecutor(max_workers=4) as workers:
        candidates = []
        for item in workers.map(describe, paths):
            candidates.append(item)
            if len(candidates) % 25 == 0 or len(candidates) == len(paths):
                print(f'Classified {len(candidates)}/{len(paths)} reels', flush=True)
    return candidates


RUNTIME_TARGETS = {'product': .50, 'venue': .30, 'speaking': .20}
CATEGORY_GROUP = {
    'product_closeup': 'product', 'product_display': 'product',
    'booth_walkthrough': 'venue', 'trade_show_floor': 'venue', 'showroom': 'venue',
    'older_male_speaker': 'speaking', 'speaker_focused': 'speaking',
}


def deduplicate_by_etag(candidates, required, etags, prefix):
    """Keep one source per identical R2 object, preferring protected filenames."""
    seen = set()
    unique = []
    for item in sorted(candidates, key=lambda row: row['filename'] not in required):
        name = item['filename']
        fingerprint = etags.get(prefix + name) or name
        if fingerprint in seen:
            if name in required:
                raise ValueError(f'Protected reel duplicates another protected source: {name}')
            continue
        seen.add(fingerprint)
        unique.append(item)
    return unique


def select_mixes(candidates, required, target_seconds, seed, count=3):
    rng = random.Random(seed)
    candidates = list(candidates)
    rng.shuffle(candidates)
    mandatory = [item for item in candidates if item['filename'] in required]
    curated = any(item['category'] != 'other' for item in candidates)
    optional = [item for item in candidates if item['filename'] not in required
                and (not curated or item['category'] in CATEGORY_GROUP)]
    if required - {item['filename'] for item in mandatory}:
        raise ValueError('The TV library is missing required reels')
    if len(candidates) < count:
        raise ValueError(f'At least {count} reels are required for distinct mixes')

    groups = [[] for _ in range(count)]
    durations = [0.0] * count
    for item in sorted(mandatory, key=lambda row: row['seconds'], reverse=True):
        index = min(range(count), key=lambda i: durations[i])
        groups[index].append(item)
        durations[index] += item['seconds']

    # Reserve each reel for a single mix across the batch.
    used = {item["filename"] for item in mandatory}
    for group in groups:
        if not group:
            item = next((row for row in optional if row['filename'] not in used), None)
            if item is None:
                raise ValueError('Too few eligible reels to seed distinct mixes')
            group.append(item)
            used.add(item['filename'])

    def bucket(item):
        return CATEGORY_GROUP.get(item['category'], 'other')

    targets = []
    screen_times = []
    category_times = []
    for group in groups:
        buckets = Counter()
        categories = Counter()
        for item in group:
            buckets[bucket(item)] += item['seconds']
            categories[item['category']] += item['seconds']
        screen_times.append(buckets)
        category_times.append(categories)
        budget = max(0, target_seconds - buckets['other'])
        targets.append({name: share * budget for name, share in RUNTIME_TARGETS.items()})

    # Fill one slot per mix per pass so every mix can draw from scarce categories.
    while True:
        added = False
        for index, group in enumerate(groups):
            screen_time = screen_times[index]
            category_time = category_times[index]
            seconds = sum(screen_time.values())
            fitting = [item for item in optional if item['filename'] not in used
                       and seconds + item['seconds'] <= target_seconds]
            if not fitting:
                continue

            def priority(item):
                category = item['category']
                group_name = bucket(item)
                target = targets[index].get(group_name, target_seconds)
                gap = target - screen_time[group_name]
                return (
                    max(0, item['seconds'] - gap) if curated else 0,
                    -gap / max(1, target) if curated else 0,
                    group_name == 'speaking' and category != 'older_male_speaker',
                    category_time[category] if group_name != 'speaking' else 0,
                )

            item = min(fitting, key=priority)
            used.add(item['filename'])
            group.append(item)
            screen_time[bucket(item)] += item['seconds']
            category_time[item['category']] += item['seconds']
            added = True
        if not added:
            break

    mixes = []
    for picked in groups:
        rng.shuffle(picked)
        ordered = []
        while picked:
            previous = ordered[-1]['category'] if ordered else None
            speaking = {'older_male_speaker', 'speaker_focused'}
            position = next((i for i, item in enumerate(picked)
                             if item['category'] != previous
                             and not (previous in speaking and item['category'] in speaking)), None)
            if position is None:
                position = next((i for i, item in enumerate(picked)
                                 if item['category'] != previous), 0)
            ordered.append(picked.pop(position))
        mixes.append(ordered)
    filenames = [item['filename'] for mix in mixes for item in mix]
    if len(filenames) != len(set(filenames)):
        raise ValueError('A reel was selected more than once across the batch')
    return mixes
