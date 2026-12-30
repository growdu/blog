#!/usr/bin/env python3
"""Build the lab directory and local study pages before Hexo renders them."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'src'))
from blog_builder.study import build


def main():
    labs, pages, syllabus = build()
    source = ROOT / 'source'
    for view, title in [('labs', '实验中心'), ('study', '我的学习'), ('picks', '编辑精选')]:
        folder = source / view
        folder.mkdir(exist_ok=True)
        (folder/'index.md').write_text(f'''---
title: {title}
date: 2026-12-30 00:00:00
layout: learning
type: learning
study_view: {view}
---
''', encoding='utf-8')
    guides = dict(courses=syllabus['courses'], guides=syllabus.pop('guides'), routes=syllabus.pop('routes'))
    picks = syllabus.pop('picks')
    for name, value in [('_data/learning_guides', guides), ('_data/picks', {'topics':picks}), ('labs/catalog', labs), ('study/courses', syllabus), ('_data/study', pages),
                        ('_data/labs', {'items': labs})]:
        (source/(name+'.json')).write_text(json.dumps(value, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    print(f'实验中心：{len(labs)} 个场景；学习记录：{len(pages)} 篇文章，{len(syllabus["courses"])} 个系列')


if __name__ == '__main__':
    main()
