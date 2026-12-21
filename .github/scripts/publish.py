"""Runs in the public package repository; never reads the private source repository."""
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import zipfile

REPO = 'winter0114/dt-sign'


def command(*args):
    return subprocess.check_output(args, text=True).strip()


def version_key(version, build):
    assert re.fullmatch(r'[0-9]{1,9}(\.[0-9]{1,9}){0,3}', version)
    assert isinstance(build, int) and 0 < build < 2147483647
    parts = tuple(map(int, version.split('.')))
    return parts + (0,) * (4 - len(parts)) + (build,)


def release_info(tag):
    return json.loads(command('gh', 'release', 'view', tag, '--repo', REPO,
                              '--json', 'body,url,isDraft,isPrerelease'))


def clean_notes(body, platform):
    lines = []
    for line in (body or '').splitlines():
        text = line.strip().lstrip('-* ').strip()
        if text in ('本次更新：', '更新内容：'):
            continue
        if text.startswith(('保留', 'iOS 提供无签名', '无签名 IPA，包含倒班')):
            continue
        if platform == 'ios' and re.search(r'安卓|Android|APK', text) and not re.search(r'iOS|IPA', text):
            continue
        if platform == 'android' and re.search(r'iOS|IPA|Liquid Glass', text) and not re.search(r'安卓|Android|APK', text):
            continue
        lines.append(line.rstrip())
    return '\n'.join(lines).strip()


def build_history(platform, releases, previous=None):
    assert platform in ('ios', 'android')
    entries = {}
    for item in (previous or {}).get('releases', []):
        if item.get('platform') == platform:
            entries[version_key(item['version'], item['build'])] = item
    prefix = 'android-' if platform == 'android' else ''
    pattern = re.compile(r'^' + prefix + r'v([0-9]{1,9}(?:\.[0-9]{1,9}){0,3})-build([1-9][0-9]*)$')
    for release in releases:
        match = pattern.fullmatch(release.get('tag_name', ''))
        if not match or release.get('draft') or release.get('prerelease'):
            continue
        version, build = match.group(1), int(match.group(2))
        notes = clean_notes(release.get('body'), platform)
        assert len(notes) <= 20000
        entries[version_key(version, build)] = dict(platform=platform, version=version, build=build, notes=notes)
    history = dict(schema=1, platform=platform, releases=[entries[key] for key in sorted(entries, reverse=True)])
    assert len(entries) <= 1000
    assert len((json.dumps(history, ensure_ascii=False, indent=2) + '\n').encode()) <= 500000
    return history


def collect_history(platform):
    pages = json.loads(command('gh', 'api', '--paginate', '--slurp', f'repos/{REPO}/releases?per_page=100'))
    previous_file = Path(f'{platform}-history.json')
    previous = json.loads(previous_file.read_text()) if previous_file.exists() else None
    return build_history(platform, [release for page in pages for release in page], previous)


def commit_feed(platform, info, history):
    command('git', 'fetch', 'origin', 'main')
    command('git', 'checkout', '-B', 'main', 'origin/main')
    path = Path(f'{platform}.json')
    if path.exists():
        previous = json.loads(path.read_text())
        if version_key(previous['version'], previous['build']) > version_key(info['version'], info['build']):
            print('Preserved newer update feed')
            return
    history_path = Path(f'{platform}-history.json')
    if history_path.exists():
        history = build_history(platform, [], dict(releases=json.loads(history_path.read_text())['releases'] + history['releases']))
    history_path.write_text(json.dumps(history, ensure_ascii=False, indent=2) + '\n')
    path.write_text(json.dumps(info, ensure_ascii=False, indent=2) + '\n')
    command('git', 'config', 'user.name', 'github-actions[bot]')
    command('git', 'config', 'user.email', '41898282+github-actions[bot]@users.noreply.github.com')
    command('git', 'add', str(path), str(history_path))
    if subprocess.run(['git', 'diff', '--cached', '--quiet']).returncode == 0:
        return
    command('git', 'commit', '-m', f'Update {platform} {info["version"]} build {info["build"]}')
    command('git', 'push', 'origin', 'HEAD:main')


def publish():
    submission = json.loads(Path('submission.json').read_text())
    platform, version, build, tag = (submission[k] for k in ['platform', 'version', 'build', 'tag'])
    assert platform in ['ios', 'android']
    version_key(version, build)
    assert tag == f'{"android-" if platform == "android" else ""}v{version}-build{build}'
    assert os.environ['GITHUB_REF_NAME'].startswith(f'updates/{tag}-')
    assert len(submission['notes']) <= 20000
    expected = ([('ios', f'Sign-v{version}-build{build}-unsigned.ipa')] if platform == 'ios' else
                [(abi, f'SubwaySign-Android-v{version}-build{build}-{abi}.apk')
                 for abi in ['arm64-v8a', 'armeabi-v7a', 'x86_64']])
    files = []
    downloads = []
    for abi, name in expected:
        path = Path('packages') / name
        checksum = Path(str(path) + '.sha256')
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        assert digest == checksum.read_text().split()[0]
        with zipfile.ZipFile(path) as archive:
            assert archive.testzip() is None
            if platform == 'android':
                assert {n.split('/')[1] for n in archive.namelist() if n.startswith('lib/') and n.endswith('.so')} == {abi}
        files.extend([str(path), str(checksum)])
        downloads.append(dict(abi=abi, url=f'https://github.com/{REPO}/releases/download/{tag}/{name}', sha256=digest))
    notes = Path('/tmp/sign-release-notes.md')
    notes.write_text(submission['notes'])
    exists = subprocess.run(['gh', 'release', 'view', tag, '--repo', REPO], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    if not exists:
        command('gh', 'release', 'create', tag, '--repo', REPO, '--target', 'main', '--draft',
                '--title', f'Sign {"Android " if platform == "android" else ""}{version} (build {build})',
                '--notes-file', str(notes))
    command('gh', 'release', 'upload', tag, '--repo', REPO, *files, '--clobber')
    command('gh', 'release', 'edit', tag, '--repo', REPO, '--draft=false', '--latest=false')
    release = release_info(tag)
    assert not release['isDraft'] and not release['isPrerelease']
    info = dict(schema=1, platform=platform, version=version, build=build,
                notes=release['body'], releaseURL=release['url'], downloads=downloads,
                publishedAt=datetime.datetime.now(datetime.timezone.utc).isoformat())
    branch = os.environ['GITHUB_REF_NAME']
    commit_feed(platform, info, collect_history(platform))
    # Packages live in Release assets; remove the temporary upload branch.
    if command('git', 'ls-remote', '--heads', 'origin', f'refs/heads/{branch}'):
        command('git', 'push', 'origin', '--delete', branch)


def sync_notes():
    tag = os.environ['EDITED_TAG']
    platform = 'android' if tag.startswith('android-') else 'ios'
    command('git', 'fetch', 'origin', 'main')
    raw = command('git', 'show', f'origin/main:{platform}.json')
    info = json.loads(raw)
    release = release_info(tag)
    if release['isDraft'] or release['isPrerelease']:
        return
    assert len(release['body']) <= 20000
    if info['releaseURL'] == f'https://github.com/{REPO}/releases/tag/{tag}':
        info['notes'] = release['body']
    commit_feed(platform, info, collect_history(platform))


def backfill_histories():
    for platform in ('ios', 'android'):
        info = json.loads(Path(f'{platform}.json').read_text())
        commit_feed(platform, info, collect_history(platform))


if __name__ == '__main__':
    assert os.environ['GH_REPO'] == REPO
    if os.environ['EVENT'] == 'release':
        sync_notes()
    elif os.environ['EVENT'] == 'workflow_dispatch':
        backfill_histories()
    else:
        publish()
