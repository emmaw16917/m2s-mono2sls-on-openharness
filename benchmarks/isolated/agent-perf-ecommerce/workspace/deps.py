import concurrent.futures, io, json, hashlib, urllib.request, zipfile
def install(line):
    name,version=line.split('==')
    for i in range(4):
        try:
            data=json.load(urllib.request.urlopen(f'https://pypi.org/pypi/{name}/{version}/json',timeout=30))
            wheel=next(x for x in data['urls'] if x['filename'].endswith('none-any.whl') or ('cp312-cp312-manylinux' in x['filename'] and 'aarch64' in x['filename']))
            raw=urllib.request.urlopen(wheel['url'],timeout=30).read()
            assert hashlib.sha256(raw).hexdigest()==wheel['digests']['sha256']
            zipfile.ZipFile(io.BytesIO(raw)).extractall('vendor')
            print(name,flush=True)
            return
        except Exception:
            if i==3: raise
with concurrent.futures.ThreadPoolExecutor(10) as pool:
    list(pool.map(install,open('requirements.txt').read().splitlines()+['MarkupSafe==3.0.2','Jinja2==3.1.6','click==8.1.8','blinker==1.9.0','itsdangerous==2.2.0']))
