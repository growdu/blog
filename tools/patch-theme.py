#!/usr/bin/env python3
"""兼容旧入口：主题源码直接入库，只同步媒体，不再改写模板和样式。"""
from pathlib import Path
import shutil


def main():
    theme = Path('themes/matery')
    for name in ('layout.ejs', '_partial/head.ejs', '_partial/cn-banner.ejs'):
        source = theme / 'layout' / name
        if not source.is_file():
            raise SystemExit(f'缺少主题源码：{source}')
    assets = Path('theme-assets')
    media = theme / 'source/medias'
    if not assets.is_dir():
        print('未找到 theme-assets，跳过媒体同步')
        return
    shutil.copytree(assets, media, dirs_exist_ok=True)
    shutil.copy2(assets / 'logo.jpg', media / 'avatar.jpg')


if __name__ == '__main__':
    main()
