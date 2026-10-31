"""Check every shared P1-11 golden byte-for-byte and expected-case consumers."""
import argparse
import hashlib
import json
from pathlib import Path

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--backend', type=Path, required=True)
    parser.add_argument('--mobile', type=Path, required=True)
    args = parser.parse_args()
    files = sorted((args.backend / 'tests/fixtures').glob('p111_*_golden.json'))
    assert files, 'No P1-11 golden fixtures'
    for source in files:
        target = args.mobile / 'features/exercise-tracking/fixtures' / source.name
        assert source.read_bytes() == target.read_bytes(), f'Golden differs: {source.name}'
        value = json.loads(source.read_text(encoding='utf-8'))
        assert value, f'Empty golden: {source.name}'
        assert any(source.name in p.read_text(encoding='utf-8') for p in (args.backend/'tests').glob('test_*.py')), source.name
        assert any(source.name in p.read_text(encoding='utf-8') for p in (args.mobile/'features/exercise-tracking/__tests__').glob('*.test.*')), source.name
        print(source.name, hashlib.sha256(source.read_bytes()).hexdigest(), 'identical; Python/TS consumers present')
    source=args.backend/'tests/fixtures/tracking_replacements.json'
    target=args.mobile/'features/exercise-tracking/__tests__/fixtures/replacements.json'
    assert source.read_bytes()==target.read_bytes(), 'Replacement golden differs'
    assert 'expected_ids' in json.loads(source.read_text())
    print(source.name,hashlib.sha256(source.read_bytes()).hexdigest(),'identical; expected ranking present')
    print(f'{len(files)+1} shared golden files verified; execute Python and TS tests separately')

if __name__ == '__main__':
    main()
