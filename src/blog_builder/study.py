"""Join the knowledge registry to the live lab models and curated reading links."""
from collections import defaultdict
import json
import math
from pathlib import Path
import re
import subprocess
from urllib.parse import unquote

from site_root import rooted_path

ROOT = Path(__file__).resolve().parents[2]
KB = ROOT / 'data/knowledge'
CONTENT = KB / 'content'
INTRO = {'algorithms.array', 'redis.rehash', 'logical-replication.update',
         'pgvector.distance', 'gpu-systems.warp', 'postgresql.clock'}
ROUTE = re.compile(r'/labs/([\w-]+)/(?:\?from=([\w-]+/[\w-]+))?#([\w-]+)')


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def records(kind):
    for path in sorted((CONTENT / kind).glob('*.json')):
        yield read(path)


def registry():
    collections = {c['id']: c for c in records('collections')}
    series = {s['collection_id']+'/'+s['id']: s for s in records('series')}
    articles = {}
    for group in records('documents'):
        cid = group['collection_id']
        key = cid+'/'+group['series_id']
        for item in sorted(group['items'], key=lambda it: it['order']):
            if item['status'] != 'published':
                continue
            ref = cid+'/'+item['id']
            if ref in articles or key not in series:
                raise ValueError(f'重复文章或未知系列：{ref} {key}')
            articles[ref] = dict(item, group=key, url=rooted_path(item['permalink']))
    return collections, series, articles


def catalog(collections, series, models):
    labs, entries = {}, defaultdict(list)
    for cid, coll in collections.items():
        for sid, config in coll.get('series_topics', {}).items():
            group = cid+'/'+sid
            for link in config.get('labs', []):
                route = ROUTE.fullmatch(link['href'])
                if not route or group not in series:
                    raise ValueError(f'非法实验入口：{group} {link}')
                owner, origin, key = route.groups()
                ref = owner+'.'+key
                model = models[ref]
                if origin:
                    if origin != group:
                        raise ValueError(f'实验来源不匹配：{link}')
                else:
                    if owner != cid or model.get('series', sid) != sid or ref in labs:
                        raise ValueError(f'实验归属冲突：{ref} {group}')
                    # Estimates are a reading aid, not measured learning outcomes.
                    steps, branches = model['steps'], len(model['options'])
                    duration = max(2, math.ceil(steps / 3 + branches / 2))
                    level = ('beginner' if ref in INTRO or int(sid[1:]) <= 2 and duration <= 5
                             else 'advanced' if duration >= 8 or int(sid[1:]) >= 9 else 'intermediate')
                    labs[ref] = dict(id=ref, title=model['title'], question=model['question'],
                                     collection=cid, collection_title=coll['title'], series=sid,
                                     url=rooted_path(link['href']), topics=[series[group]['title'], link['text'], *model['options']],
                                     branches=branches, steps=steps, duration_minutes=duration,
                                     difficulty=level, recommended=ref in INTRO, readings=[], articles=[])
                entries[group].append((ref, link['href']))
    if labs.keys() != models.keys():
        raise ValueError(f'没有登记的实验：{models.keys() - labs.keys()}')
    for group, links in entries.items():
        for ref, href in links:
            labs[ref]['readings'].append(dict(title=series[group]['title'], url=rooted_path('/learning/'+group+'/')))
    return labs, entries


# Label each direction explicitly; experiment edges are not reversible articles.
RELATIONS = {'revisit': ('同题新读','早期笔记'), 'next': ('接着读','前置知识'), 'related': ('延伸','延伸'),
             'implementation': ('看实现','前置知识'), 'comparison': ('对照','对照'),
             'prerequisite': ('前置知识','接着读')}


def reading_picks(groups, articles, labs):
    experiments = defaultdict(list)
    for lab in labs.values():
        for article in lab['articles']:
            experiments[article['url']].append(lab)
    result, seen = [], set()
    for group in groups:
        items = []
        for ref, requires, why in group['items']:
            if ref not in articles or ref in seen or not requires.strip() or not why.strip():
                raise ValueError(f'精选文章无效或重复：{ref}')
            seen.add(ref)
            post = articles[ref]
            scenes = experiments[post['url']]
            scene = next((s for s in scenes if s['recommended']), scenes[0] if scenes else None)
            items.append(dict(title=post['title'], url=post['url'], requires=requires, why=why,
                              lab=dict(title=scene['title'], url=scene['url']) if scene else None))
        if not items:
            raise ValueError('精选主题不能为空')
        result.append(dict(topic=group['topic'], items=items))
    return result


def course_guides(collections, series, courses, entries, labs):
    guides = {}
    for cid, collection in collections.items():
        order = [cid+'/'+sid for sid in collection['series_order']]
        for i, group in enumerate(order):
            courses[group]['collection'] = collection['title']
            courses[group]['series'] = series[group]['title']
            exercises = [dict(id=k, title=labs[k]['title'], url=rooted_path(href))
                         for k, href in entries[group]]
            guides[group] = dict(goal=series[group].get('learning_goal'), labs=exercises,
                                 next=order[i+1] if i+1 < len(order) else None)
    return guides


def build():
    collections, series, articles = registry()
    models = json.loads(subprocess.check_output(['node', ROOT/'tools/lab-models.cjs']))
    labs, entries = catalog(collections, series, models)
    courses, exits, by_path = {}, {}, {}
    for ref, item in articles.items():
        group = item['group']
        course = courses.setdefault(group, dict(title=collections[group.split('/')[0]]['title']+' · '+series[group]['title'],
                                                url=rooted_path('/learning/'+group+'/'), articles=[]))
        course['articles'].append(item['url'])
        path = unquote(item['permalink']).strip('/').split('/', 3)[3]
        if path in by_path:
            raise ValueError(f'文章路径冲突：{path}')
        by_path[path] = item
        exits[ref] = []

    def link(ref, label, target):
        if not any(x['url'] == target['url'] for x in exits[ref]):
            exits[ref].append(dict(label=label, title=target['title'], url=target['url']))

    spines = {}
    for track in read(ROOT/'data/learning-path.json')['tracks']:
        if track.get('spine'):
            chain = [by_path[x['path_exact']] for x in track['spine']]
            spines[track['id']] = dict(title=track['title'], articles=[p['url'] for p in chain])
            for rule, item in zip(track['spine'], chain):
                if rule.get('next'):
                    link(track['id']+'/'+item['id'], '主线下一章', by_path[rule['next']])

    by_url = {a['url']: a for a in articles.values()}
    ref_by_url = {a['url']: ref for ref, a in articles.items()}
    # Prefer the next actual lesson over an arbitrary earlier item from this series.
    for course in courses.values():
        for current, following in zip(course['articles'], course['articles'][1:]):
            link(ref_by_url[current], '系列下一篇', by_url[following])

    for source, kind, target in read(KB/'relations/bridges.json'):
        if kind == 'experiment':
            link(source, '动手验证', labs[target])
        else:
            forward, reverse = RELATIONS[kind]
            link(source, forward, articles[target])
            link(target, reverse, articles[source])

    pages = {}
    for ref, item in articles.items():
        group = item['group']
        text = (ROOT/item['source']).read_text(encoding='utf-8')
        # A scene can be discussed outside its own series. Preserve every
        # explicit article backlink, but never infer one from a series fallback.
        mentioned = set()
        embeds = []
        for match in ROUTE.finditer(text):
            owner, _, key = match.groups()
            scene = owner+'.'+key
            if scene not in labs:
                raise ValueError(f'文章引用未知实验：{ref} {scene}')
            if scene not in mentioned:
                labs[scene]['articles'].append(dict(group=group, title=item['title'], url=item['url']))
                mentioned.add(scene)
                if scene in INTRO:
                    embeds.append(dict(id=scene, title=labs[scene]['title'], question=labs[scene]['question'],
                                       url=rooted_path(match.group(0))))
        matches = [(k, u) for k, u in entries[group] if u in text]
        for k, href in (matches or entries[group])[:2]:
            link(ref, '对应实验' if matches else '系列实验', dict(title=labs[k]['title'], url=rooted_path(href)))
        for other in courses[group]['articles']:
            if len(exits[ref]) >= 3:
                break
            if other != item['url']:
                link(ref, '同系列', by_url[other])
        pages[unquote(item['permalink']).strip('/')] = dict(url=item['url'], group=group,
            series_url=courses[group]['url'], links=exits[ref], embeds=embeds)

    for ref, source in read(ROOT/'data/source-links.json').items():
        post = articles[ref]
        body = (ROOT/post['source']).read_text(encoding='utf-8')
        if not source['base'].startswith('https://') or not all(
                symbol in body and line > 0 for symbol, file, line in source['symbols']):
            raise ValueError(f'源码对照失效：{ref}')
        pages[unquote(post['permalink']).strip('/')]['source_links'] = source

    picks = reading_picks(read(ROOT/'data/reading-picks.json'), articles, labs)
    guides = course_guides(collections, series, courses, entries, labs)
    routes = read(ROOT/'data/study-routes.json')
    for cid, paths in routes.items():
        for path in paths:
            groups = [cid+'/'+sid for sid in path['series']]
            if not groups or len(set(groups)) != len(groups) or not set(groups) <= courses.keys():
                raise ValueError(f'学习路线系列无效：{groups}')
            path['groups'] = groups
    return list(labs.values()), pages, dict(courses=courses, spines=spines, picks=picks,
                                            guides=guides, routes=routes)
