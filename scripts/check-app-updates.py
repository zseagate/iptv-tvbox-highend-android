#!/usr/bin/env python3
"""Check upstream GitHub releases for apps in configs/app-updates.json.

For each app: fetch latest release info, compare versionCode with manifest.tsv.
When a newer build exists: download the APK, verify its SHA256, then rewrite
apk/, manifest.tsv and checksums.sha256. Writes /tmp/updated.json (consumed by
the workflow's commit step). Exits 1 on any failure.

manifest.tsv 支持两种格式（自动识别）：
  - 无表头：package label versionName versionCode minSdk targetSdk size_bytes sha256 file
  - 有表头：列名可为 name/version/size/path 等同义列（按表头映射）
"""
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MANIFEST = os.path.join(HERE, 'manifest.tsv')
CHECKSUMS = os.path.join(HERE, 'checksums.sha256')
APKDIR = os.path.join(HERE, 'apk')
CFG = os.path.join(HERE, 'configs', 'app-updates.json')
UA = {'User-Agent': 'app-update-check/1.0'}

# canonical keys
CANON = ('package', 'label', 'versionName', 'versionCode', 'minSdk',
         'targetSdk', 'size', 'sha256', 'path')
SYNONYMS = {
    'label': ('label', 'name'),
    'versionName': ('versionName', 'version'),
    'size': ('size', 'size_bytes'),
    'path': ('path', 'file'),
}


def canon_key(header_name):
    for canon, syns in SYNONYMS.items():
        if header_name in syns:
            return canon
    return header_name


def load_manifest():
    with open(MANIFEST, encoding='utf-8') as f:
        lines = [l.rstrip('\n') for l in f if l.strip()]
    if not lines:
        return [], []
    fields = lines[0].split('\t')
    header_mode = 'package' in fields and 'versionCode' in fields
    if header_mode:
        cols = [canon_key(x) for x in fields]
        data_lines = lines[1:]
    else:
        cols = list(CANON)
        data_lines = lines
    rows = {}
    for line in data_lines:
        parts = line.split('\t')
        if len(parts) != len(cols) or not parts[0]:
            continue
        rows[parts[0]] = dict(zip(cols, parts))
    return rows, (fields if header_mode else None)


def save_manifest(rows, header_fields):
    with open(MANIFEST, 'w', encoding='utf-8') as f:
        if header_fields:
            f.write('\t'.join(header_fields) + '\n')
        for pkg in sorted(rows):
            r = rows[pkg]
            f.write('\t'.join(str(r[k]) for k in CANON) + '\n')


def save_checksums():
    names = sorted(n for n in os.listdir(APKDIR) if n.endswith('.apk'))
    with open(CHECKSUMS, 'w', encoding='utf-8') as f:
        for n in names:
            h = hashlib.sha256(open(os.path.join(APKDIR, n), 'rb').read()).hexdigest()
            f.write(f'{h}  apk/{n}\n')


def fetch_json(url, token=''):
    headers = dict(UA)
    headers['Accept'] = 'application/vnd.github+json'
    if token:
        headers['Authorization'] = f'Bearer {token}'
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def download(url, dest):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=600) as r, open(dest, 'wb') as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)


def main():
    token = os.environ.get('GH_TOKEN', '')
    cfg = json.load(open(CFG, encoding='utf-8'))
    manifest, header_fields = load_manifest()
    updated, current = [], []

    for app in cfg['apps']:
        name, pkg = app['name'], app['package']
        if pkg not in manifest:
            print(f'[SKIP] {name}: {pkg} 不在 manifest.tsv')
            continue
        rel = fetch_json(f'https://api.github.com/repos/{app["upstream"]}/releases/latest', token)
        tag = rel['tag_name']
        info = fetch_json(f'https://github.com/{app["upstream"]}/releases/download/{tag}/{app["info_asset"]}')
        latest_vc = int(info['versionCode'])
        cur = manifest[pkg]

        if latest_vc <= int(cur['versionCode']):
            print(f'[OK] {name} {cur["versionName"]} 已是最新 (upstream {tag})')
            current.append(name)
            continue

        # newer build: download with fallbacks and verify
        urls = [info.get('apkUrl'), info.get('apkFallbackUrl'),
                f'https://github.com/{app["upstream"]}/releases/download/{tag}/{app["apk_asset"]}']
        tmp = os.path.join(APKDIR, '.download.apk')
        ok = False
        for u in urls:
            if not u:
                continue
            try:
                print(f'[DL] {name}: {u}')
                download(u, tmp)
                actual = hashlib.sha256(open(tmp, 'rb').read()).hexdigest()
                if actual != info['apkSha256']:
                    print(f'[BAD] sha256 mismatch from {u}')
                    continue
                ok = True
                break
            except (urllib.error.URLError, OSError) as e:
                print(f'[WARN] {u} failed: {e}')
        if not ok:
            print(f'[FAIL] {name}: 所有下载地址都失败或校验不通过')
            sys.exit(1)

        new_name = app['file_pattern'].format(version=info['versionName'])
        old_name = cur['path'].split('/')[-1]
        if old_name != new_name and os.path.exists(os.path.join(APKDIR, old_name)):
            os.remove(os.path.join(APKDIR, old_name))
        os.replace(tmp, os.path.join(APKDIR, new_name))

        cur.update(versionName=info['versionName'], versionCode=str(latest_vc),
                   minSdk=str(info.get('minSdk', cur['minSdk'])),
                   targetSdk=str(info.get('targetSdk', cur['targetSdk'])),
                   size=str(info.get('apkSize', os.path.getsize(os.path.join(APKDIR, new_name)))),
                   sha256=info['apkSha256'], path=f'apk/{new_name}')
        print(f'[UPD] {name}: {cur["versionName"]} <- {tag} (sha256 verified)')
        updated.append(name)

    if updated:
        save_manifest(manifest, header_fields)
        save_checksums()
    with open('/tmp/updated.json', 'w', encoding='utf-8') as f:
        json.dump({'updated': updated, 'current': current}, f)
    print(f'done: updated={updated} current={current}')


if __name__ == '__main__':
    main()
