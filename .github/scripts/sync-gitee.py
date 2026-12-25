"""Copy public Release assets to Gitee; publish the feed only after anonymous verification."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.parse import quote, urlparse

import requests

GITHUB_REPO = 'winter0114/dt-sign'
GITEE_REPO = 'winter0114/dt-sign'
API = f'https://gitee.com/api/v5/repos/{GITEE_REPO}'


def command(*args):
    return subprocess.check_output(args, text=True).strip()


def version_key(info):
    assert re.fullmatch(r'[0-9]{1,9}(\.[0-9]{1,9}){0,3}', info['version'])
    parts = tuple(map(int, info['version'].split('.')))
    assert type(info['build']) is int and info['build'] > 0
    return parts + (0,) * (4 - len(parts)) + (info['build'],)


class GiteeTemporaryError(RuntimeError):
    pass


class Gitee:
    def __init__(self):
        self.token = os.environ['GITEE_TOKEN']
        assert self.token, 'GITEE_TOKEN is not configured'

    def api(self, method, path, *, data=None, files=None, optional=False):
        for attempt in range(3):
            try:
                return self._request(method, path, data=data, files=files, optional=optional)
            except GiteeTemporaryError:
                # Uploads must be checked for a saved attachment before retrying.
                if method != 'GET' or attempt == 2:
                    raise
                time.sleep(3 * (attempt + 1))

    def _request(self, method, path, *, data=None, files=None, optional=False):
        if method != 'GET':
            assert not optional
            return self._write(method, path, data=data, files=files)
        # Never follow an authenticated request to another host or log its URL.
        params = {'access_token': self.token} if method == 'GET' else None
        payload = dict(data or {})
        if method != 'GET':
            payload['access_token'] = self.token
        try:
            response = requests.request(method, API + path, params=params, data=payload or None,
                                        files=files, timeout=(20, 300), allow_redirects=False)
        except requests.RequestException as error:
            raise GiteeTemporaryError(f'Gitee {method} {path}: network error ({type(error).__name__})') from None
        try:
            if optional and response.status_code == 404:
                return None
            if response.status_code == 429 or response.status_code >= 500:
                raise GiteeTemporaryError(f'Gitee {method} {path}: HTTP {response.status_code}')
            if response.status_code not in (200, 201):
                raise RuntimeError(f'Gitee {method} {path}: HTTP {response.status_code}')
            try:
                return response.json()
            except ValueError:
                raise RuntimeError(f'Gitee {method} {path}: invalid JSON response') from None
        finally:
            response.close()

    def _write(self, method, path, *, data=None, files=None):
        # Use curl's TLS/HTTP transport for writes; keep credentials off argv/logs.
        with tempfile.TemporaryDirectory(prefix='sign-gitee-response-') as folder:
            body = Path(folder, 'response.json')
            fields = dict(data or {})
            endpoint = API + path
            if files:
                # Authenticate before streaming a large multipart body.
                assert '?' not in path
                endpoint += '?access_token=' + quote(self.token, safe='')
            else:
                fields['access_token'] = self.token
            options = [
                'silent', 'show-error', 'proto = "=https"',
                'connect-timeout = 20', 'max-time = 300',
                'url = ' + json.dumps(endpoint),
                'request = ' + json.dumps(method),
                'output = ' + json.dumps(str(body)), 'write-out = "%{http_code}"',
            ]
            for key, value in fields.items():
                options.append(('form-string' if files else 'data-urlencode') + ' = ' +
                               json.dumps(f'{key}={value}', ensure_ascii=False))
            if files:
                name, upload = files['file']
                options.append('form = ' + json.dumps('file=@' + str(upload.name) + ';filename=' + name))
            config = '\n'.join(options) + '\n'
            result = subprocess.run(['curl', '--config', '-'], input=config, text=True, capture_output=True)
            if result.returncode:
                raise GiteeTemporaryError(f'Gitee {method} {path}: connection error (curl {result.returncode})')
            status = result.stdout.strip()
            if status == '429' or status.startswith('5'):
                raise GiteeTemporaryError(f'Gitee {method} {path}: HTTP {status}')
            if status == '204':
                return None
            if status not in ('200', '201'):
                raise RuntimeError(f'Gitee {method} {path}: HTTP {status}')
            if not body.is_file() or body.stat().st_size > 100_000:
                raise RuntimeError(f'Gitee {method} {path}: invalid response size')
            try:
                return json.loads(body.read_text())
            except ValueError:
                raise RuntimeError(f'Gitee {method} {path}: invalid JSON response') from None


def upload_package(client, rid, name, package):
    for attempt in range(3):
        try:
            # A failed request may have consumed the file; reopen for each attempt.
            with package.open('rb') as upload:
                return client.api('POST', f'/releases/{rid}/attach_files', files={'file': (name, upload)})
        except GiteeTemporaryError:
            # A timeout can occur after the server stored the complete attachment.
            assets = client.api('GET', f'/releases/{rid}/attach_files?per_page=100')
            saved = next((asset for asset in assets if asset['name'] == name), None)
            if saved:
                return saved
            if attempt == 2:
                raise
            print(f'Gitee attachment upload interrupted; retry {attempt + 2}/3', flush=True)
            time.sleep(3 * (attempt + 1))


class GiteeHashMismatchError(RuntimeError):
    pass


def _verify_public_once(url, expected, destination=None):
    # No Gitee or GitHub publishing credentials are used for this check.
    digest = hashlib.sha256()
    size = 0
    target = url
    for _ in range(9):
        parsed = urlparse(target)
        assert parsed.scheme == 'https' and not parsed.username and not parsed.password
        try:
            response = requests.get(target, stream=True, timeout=(20, 300), allow_redirects=False)
        except requests.RequestException as error:
            raise GiteeTemporaryError(f'Gitee public download error ({type(error).__name__})') from None
        if response.status_code in (301, 302, 303, 307, 308):
            from urllib.parse import urljoin
            target = urljoin(target, response.headers['Location'])
            response.close()
            continue
        if response.status_code == 429 or response.status_code >= 500:
            response.close()
            raise GiteeTemporaryError(f'Gitee public download HTTP {response.status_code}')
        assert response.status_code == 200, 'Gitee package is not publicly downloadable'
        try:
            for block in response.iter_content(1024 * 1024):
                size += len(block)
                assert size <= 512 * 1024 * 1024
                digest.update(block)
                if destination is not None:
                    destination.write(block)
        except requests.RequestException as error:
            raise GiteeTemporaryError(f'Gitee public download interrupted ({type(error).__name__})') from None
        finally:
            response.close()
        if size <= 4 or digest.hexdigest() != expected.lower():
            raise GiteeHashMismatchError('Gitee package hash mismatch')
        return
    raise RuntimeError('Too many public package redirects')


def verify_public(url, expected, destination=None):
    for attempt in range(3):
        if destination is not None:
            destination.seek(0)
            destination.truncate()
        try:
            return _verify_public_once(url, expected, destination=destination)
        except GiteeTemporaryError as error:
            if attempt == 2:
                raise
            print(f'{error}; retry {attempt + 2}/3', flush=True)
            time.sleep(3 * (attempt + 1))


def sync_history(client, platform):
    history = json.loads(command('gh', 'api', f'repos/{GITHUB_REPO}/contents/{platform}-history.json?ref=main',
                                 '-H', 'Accept: application/vnd.github.raw+json'))
    assert history['schema'] == 1 and history['platform'] == platform
    assert isinstance(history['releases'], list) and len(history['releases']) <= 1000
    for entry in history['releases']:
        version_key(entry)
        assert entry['platform'] == platform and isinstance(entry['notes'], str) and len(entry['notes']) <= 20000
    text = json.dumps(history, ensure_ascii=False, indent=2) + '\n'
    assert len(text.encode()) <= 500000
    name = platform + '-history.json'
    remote = client.api('GET', '/contents/' + name + '?ref=master', optional=True)
    if remote and base64.b64decode(remote['content']).decode() == text:
        return
    payload = dict(branch='master', message=f'Update {platform} release history',
                   content=base64.b64encode(text.encode()).decode())
    if remote:
        payload['sha'] = remote['sha']
    client.api('PUT' if remote else 'POST', '/contents/' + name, data=payload)
    print(f'Gitee {platform}: release history synchronized', flush=True)


def sync(platform):
    info = json.loads(command('gh', 'api', f'repos/{GITHUB_REPO}/contents/{platform}.json?ref=main',
                              '-H', 'Accept: application/vnd.github.raw+json'))
    version_key(info)
    assert info['platform'] == platform and info['schema'] == 1
    tag = f'{"android-" if platform == "android" else ""}v{info["version"]}-build{info["build"]}'
    assert info['releaseURL'] == f'https://github.com/{GITHUB_REPO}/releases/tag/{tag}'
    assert len(info['notes']) <= 20000
    print(f'Gitee {platform}: checking {tag}', flush=True)
    client = Gitee()
    remote = client.api('GET', '/contents/' + platform + '.json?ref=master', optional=True)
    if remote:
        current = json.loads(base64.b64decode(remote['content']))
        if version_key(current) > version_key(info):
            print(f'Gitee {platform}: preserved newer version')
            return
    release = client.api('GET', '/releases/tags/' + quote(tag, safe=''), optional=True)
    payload = dict(tag_name=tag, name=f'Sign {platform} {info["version"]} (build {info["build"]})',
                   body=info['notes'], prerelease='false')
    if release:
        if release.get('name') != payload['name'] or release.get('body', '').strip() != info['notes'].strip():
            release = client.api('PATCH', f'/releases/{release["id"]}', data=payload)
    else:
        release = client.api('POST', '/releases', data=dict(payload, target_commitish='master'))
    rid = release['id']
    assert type(rid) is int and rid > 0
    assets = client.api('GET', f'/releases/{rid}/attach_files?per_page=100')
    downloads = []
    with tempfile.TemporaryDirectory(prefix='sign-gitee-') as temporary:
        for item in info['downloads']:
            source = urlparse(item['url'])
            name = source.path.rsplit('/', 1)[-1]
            assert source.scheme == 'https' and source.netloc == 'github.com'
            assert source.path == f'/{GITHUB_REPO}/releases/download/{tag}/{name}' and not source.query
            assert re.fullmatch(r'[A-Za-z0-9._-]+\.(ipa|apk)', name)
            assert re.fullmatch(r'[0-9a-fA-F]{64}', item['sha256'])
            def fetch_and_upload():
                command('gh', 'release', 'download', tag, '--repo', GITHUB_REPO, '--pattern', name, '--dir', temporary, '--clobber')
                package = Path(temporary) / name
                assert hashlib.sha256(package.read_bytes()).hexdigest() == item['sha256'].lower()
                assert package.stat().st_size <= 100 * 1024 * 1024, 'Gitee attachment exceeds 100 MiB'
                print(f'Gitee {platform}: uploading {name} ({package.stat().st_size} bytes)', flush=True)
                return upload_package(client, rid, name, package)

            asset = next((asset for asset in assets if asset['name'] == name), None)
            reused_existing = asset is not None
            if not asset:
                asset = fetch_and_upload()
            aid = asset['id']
            assert type(aid) is int and aid > 0
            url = f'{API}/releases/{rid}/attach_files/{aid}/download'
            print(f'Gitee {platform}: verifying public download for {name}', flush=True)
            try:
                verify_public(url, item['sha256'])
            except GiteeHashMismatchError:
                if not reused_existing:
                    raise
                print(f'Gitee {platform}: replacing corrupted attachment {name}', flush=True)
                client.api('DELETE', f'/releases/{rid}/attach_files/{aid}')
                asset = fetch_and_upload()
                aid = asset['id']
                assert type(aid) is int and aid > 0
                url = f'{API}/releases/{rid}/attach_files/{aid}/download'
                print(f'Gitee {platform}: verifying public download for {name}', flush=True)
                verify_public(url, item['sha256'])
            downloads.append(dict(abi=item['abi'], url=url, sha256=item['sha256']))
    sync_history(client, platform)
    info['releaseURL'] = f'https://gitee.com/{GITEE_REPO}/releases/tag/{tag}'
    info['downloads'] = downloads
    text = json.dumps(info, ensure_ascii=False, indent=2) + '\n'
    # Re-read to avoid replacing a concurrently edited feed or a newer version.
    remote = client.api('GET', '/contents/' + platform + '.json?ref=master', optional=True)
    if remote:
        if version_key(json.loads(base64.b64decode(remote['content']))) > version_key(info):
            print(f'Gitee {platform}: preserved newer version')
            return
        if base64.b64decode(remote['content']).decode() == text:
            print(f'Gitee {platform}: already synchronized')
            return
    payload = dict(branch='master', message=f'Update {platform} {tag}',
                   content=base64.b64encode(text.encode()).decode())
    if remote:
        payload['sha'] = remote['sha']
    client.api('PUT' if remote else 'POST', f'/contents/{platform}.json', data=payload)
    print(f'Gitee {platform}: synchronized {tag}; public downloads verified', flush=True)


if __name__ == '__main__':
    assert os.environ['GH_REPO'] == GITHUB_REPO
    for platform in ('ios', 'android'):
        sync(platform)
