"""Stage the original Bookstore source plus the A3 entrypoint, without installing anything."""
from pathlib import Path
from shutil import copy2

INFRA = Path(__file__).resolve().parents[1]
MONOLITH = INFRA.parent.parents[2] / 'Mono2Sls-artifacts' / 'mono_benchmark' / 'bookstore'
APP_FILES = (
    'package.json', 'package-lock.json', 'server.js', 'config.js',
    'middleware/auth.js', 'routes/auth.js', 'routes/bestsellers.js', 'routes/books.js',
    'routes/cart.js', 'routes/orders.js', 'routes/search.js',
    'utils/bestsellers.js', 'utils/dynamodb.js', 'utils/jwt.js', 'utils/password.js',
)
ENTRY = 'rsi-bookstore-entry.cjs'


def prepare_bundle():
    bundle = INFRA / 'bundle_src'
    if bundle.is_symlink() or bundle.is_junction():
        raise RuntimeError('Staging directory must not redirect outside baseline_infra')
    files = {name: MONOLITH / name for name in APP_FILES}
    files[ENTRY] = INFRA / 'bundle_overlay' / ENTRY
    for source in files.values():
        if not source.is_file():
            raise FileNotFoundError(source)
    # Do not include leftovers such as .env or other files in a resumed upload.
    allowed = set(files)
    allowed_dirs = {str(Path(name).parent) for name in allowed} - {'.'}
    if bundle.exists():
        for item in bundle.iterdir():
            if item.name in allowed_dirs and item.is_dir() and not item.is_symlink() and not item.is_junction():
                if any(child.relative_to(bundle).as_posix() not in allowed or not child.is_file() or child.is_symlink()
                       for child in item.iterdir()):
                    raise RuntimeError(f'Unexpected staged files in {item}; review before packaging')
            elif item.name not in allowed or not item.is_file() or item.is_symlink():
                raise RuntimeError(f'Unexpected staged path {item}; review before packaging')
    for name, source in files.items():
        target = bundle / name
        target.parent.mkdir(parents=True, exist_ok=True)
        copy2(source, target)
    return bundle, len(files)


if __name__ == '__main__':
    bundle_path, count = prepare_bundle()
    print(f'Staged {count} files in {bundle_path}')
