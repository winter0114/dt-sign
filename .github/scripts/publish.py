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


def commit_feed(platform, info):
    command('git', 'fetch', 'origin', 'main')
    command('git', 'checkout', '-B', 'main', 'origin/main')
    path = Path(f'{platform}.json')
    if path.exists():
        previous = json.loads(path.read_text())
        if version_key(previous['version'], previous['build']) > version_key(info['version'], info['build']):
            print('Preserved newer update feed')
            return
    path.write_text(json.dumps(info, ensure_ascii=False, indent=2) + '\n')
    command('git', 'config', 'user.name', 'github-actions[bot]')
    command('git', 'config', 'user.email', '41898282+github-actions[bot]@users.noreply.github.com')
    command('git', 'add', str(path))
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
    commit_feed(platform, info)
    # Packages live in Release assets; remove the temporary upload branch.
    if command('git', 'ls-remote', '--heads', 'origin', f'refs/heads/{branch}'):
        command('git', 'push', 'origin', '--delete', branch)


def sync_notes():
    tag = os.environ['EDITED_TAG']
    platform = 'android' if tag.startswith('android-') else 'ios'
    command('git', 'fetch', 'origin', 'main')
    raw = command('git', 'show', f'origin/main:{platform}.json')
    info = json.loads(raw)
    if info['releaseURL'] != f'https://github.com/{REPO}/releases/tag/{tag}':
        return
    release = release_info(tag)
    if release['isDraft'] or release['isPrerelease']:
        return
    assert len(release['body']) <= 20000
    info['notes'] = release['body']
    commit_feed(platform, info)


if __name__ == '__main__':
    assert os.environ['GH_REPO'] == REPO
    if os.environ['EVENT'] == 'release':
        sync_notes()
    else:
        publish()
