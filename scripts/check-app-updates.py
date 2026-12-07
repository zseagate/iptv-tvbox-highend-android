#!/usr/bin/env python3
"""Check upstream GitHub releases for apps in configs/app-updates.json.

Two modes per app (set by "mode" in config):
  - info_asset (default): release carries a JSON (e.g. apk-info.json) with
    versionCode/versionName/apkSha256; download + verify sha256.
  - release_asset: release carries plain APK assets; pick the armeabi-v7a
    build, parse versionCode/versionName from the APK with androguard,
    and update when versionCode is newer.

On update: rewrite apk/, manifest.tsv, checksums.sha256; write /tmp/updated.json
(consumed by the workflow's commit step). Exits 1 on any failure.

manifest.tsv supports two formats (auto-detected):
  - no header: package label versionName versionCode minSdk targetSdk size_bytes sha256 file
  - header row: synonyms name/version/size/path map to canonical keys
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


def apk_meta(path):
    """versionName/versionCode/minSdk/targetSdk via androguard."""
    from loguru import logger
    logger.remove()
    from androguard.core.apk import APK
    a = APK(path)
    return {
        'versionName': a.get_androidversion_name() or '',
        'versionCode': str(a.get_androidversion_code()),
        'minSdk': str(a.get_min_sdk_version()),
        'targetSdk': str(a.get_target_sdk_version()),
        'size': str(os.path.getsize(path)),
    }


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
        mode = app.get('mode', 'info_asset')
        rel = fetch_json(f'https://api.github.com/repos/{app["upstream"]}/releases/latest', token)
        tag = rel.get('tag_name') or rel.get('name') or 'latest'
        cur = manifest[pkg]
        info = None

        if mode == 'info_asset':
            info = fetch_json(f'https://github.com/{app["upstream"]}/releases/download/{tag}/{app["info_asset"]}')
            latest_vc = int(info['versionCode'])
        else:
            # release_asset: decide after downloading (versionCode inside the APK)
            latest_vc = None

        if latest_vc is not None and latest_vc <= int(cur['versionCode']):
            print(f'[OK] {name} {cur["versionName"]} 已是最新 (upstream {tag})')
            current.append(name)
            continue

        # download candidate
        tmp = os.path.join(APKDIR, '.download.apk')
        ok = False
        if mode == 'info_asset':
            urls = [info.get('apkUrl'), info.get('apkFallbackUrl'),
                    f'https://github.com/{app["upstream"]}/releases/download/{tag}/{app["apk_asset"]}']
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
        else:
            # prefer armeabi-v7a build, else first apk asset
            abi_pref = app.get('abi_pref', 'v7a')
            assets = [a for a in rel.get('assets', []) if a['name'].endswith('.apk')]
            pick = next((a for a in assets if abi_pref in a['name']), assets[0] if assets else None)
            if pick is None:
                print(f'[FAIL] {name}: release {tag} 没有 APK 资产')
                sys.exit(1)
            try:
                print(f'[DL] {name}: {pick["name"]} (want > {cur["versionCode"]})')
                download(pick['browser_download_url'], tmp)
                meta = apk_meta(tmp)
                latest_vc = int(meta['versionCode'])
                if latest_vc <= int(cur['versionCode']):
                    print(f'[OK] {name} {cur["versionName"]} 不比 upstream 新 (upstream {tag} 构建 versionCode {latest_vc})')
                    current.append(name)
                    os.remove(tmp)
                    continue
                ok = True
            except (urllib.error.URLError, OSError, Exception) as e:
                print(f'[WARN] 下载/解析失败: {e}')

        if not ok:
            print(f'[FAIL] {name}: 所有下载地址都失败或校验不通过')
            sys.exit(1)

        # install the new build
        ver = info['versionName'] if info else apk_meta(tmp)['versionName']
        new_name = app.get('file_pattern')
        if not new_name:
            new_name = cur['path'].split('/')[-1]
        else:
            new_name = new_name.format(version=ver)
        old_name = cur['path'].split('/')[-1]
        if old_name != new_name and os.path.exists(os.path.join(APKDIR, old_name)):
            os.remove(os.path.join(APKDIR, old_name))
        os.replace(tmp, os.path.join(APKDIR, new_name))

        if mode == 'info_asset':
            cur.update(versionName=info['versionName'], versionCode=str(latest_vc),
                       minSdk=str(info.get('minSdk', cur['minSdk'])),
                       targetSdk=str(info.get('targetSdk', cur['targetSdk'])),
                       size=str(info.get('apkSize', os.path.getsize(os.path.join(APKDIR, new_name)))),
                       sha256=info['apkSha256'], path=f'apk/{new_name}')
        else:
            meta = apk_meta(os.path.join(APKDIR, new_name))
            cur.update(versionName=meta['versionName'], versionCode=meta['versionCode'],
                       minSdk=meta['minSdk'], targetSdk=meta['targetSdk'],
                       size=meta['size'],
                       sha256=hashlib.sha256(open(os.path.join(APKDIR, new_name), 'rb').read()).hexdigest(),
                       path=f'apk/{new_name}')
        print(f'[UPD] {name}: {cur["versionName"]} <- {tag} (verified)')
        updated.append(name)

    if updated:
        save_manifest(manifest, header_fields)
        save_checksums()
    with open('/tmp/updated.json', 'w', encoding='utf-8') as f:
        json.dump({'updated': updated, 'current': current}, f)
    print(f'done: updated={updated} current={current}')


if __name__ == '__main__':
    main()
