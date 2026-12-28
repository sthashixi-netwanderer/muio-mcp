"""Manual provider check. Only the user can authorize a GET via the desktop dialog."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from source_providers import catalog_entries
from setup import launcher


async def verify(args, directory):
    root = Path(__file__).resolve().parents[1]
    demo = 'CLEWs Demo'
    shutil.copytree(root / 'WebAPP/DataStorage' / demo, Path(directory) / 'muio/DataStorage' / demo)
    env = {k: os.environ[k] for k in ('DISPLAY', 'WAYLAND_DISPLAY', 'XDG_RUNTIME_DIR', 'XAUTHORITY',
                                     'DBUS_SESSION_BUS_ADDRESS', 'LANG') if k in os.environ}
    params = StdioServerParameters(**launcher(), cwd=directory,
                                   env=dict(env, XDG_DATA_HOME=directory))
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()

        async def call(tool, **arguments):
            result = await session.call_tool(tool, arguments, meta={'ai.opencode/sessionID': 'source-check'})
            if result.isError:
                raise RuntimeError(result.content[0].text)
            return result.structuredContent

        model = await call('open_model', name=demo)
        preview = await call('preview_source', series=args.series, country=args.country, start=args.start, end=args.end)
        print(json.dumps(preview, indent=2, ensure_ascii=False), flush=True)
        if not args.live:
            print('Preview only. No request sent.')
            return
        if input('Review the publisher, URL, measure and period above. Open desktop dialog? [y/N] ').strip().lower() != 'y':
            print('No request sent.')
            return
        staged = await call('retrieve_data', request_id=preview['request_id'])
        report = await call('dataset_quality', dataset_id=staged['id'])
        print(json.dumps(report, indent=2))
        if (not report['count'] or model['revision'] != report['revision'] or not staged.get('approved_at')
                or not staged.get('retrieved_at') or any(staged[k] != preview[k] for k in
                    ('series', 'indicator', 'publisher', 'unit', 'url', 'country', 'start', 'end'))):
            raise RuntimeError('No matching observations, incomplete provenance or unexpected revision change')
        print('Staged observations match the preview; working revision unchanged.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('series', choices=[item['series'] for item in catalog_entries()])
    parser.add_argument('--country', default='DEU')
    parser.add_argument('--start', type=int, default=2020)
    parser.add_argument('--end', type=int, default=2022)
    parser.add_argument('--live', action='store_true', help='Ask to open the real desktop consent dialog after preview')
    args = parser.parse_args()
    if args.live and not sys.stdin.isatty():
        parser.error('The live check requires an interactive terminal and a desktop session')
    with TemporaryDirectory(prefix='muio-source-') as tmp:
        asyncio.run(verify(args, tmp))
