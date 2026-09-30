"""Read-only execution of the inspected site's pure normalization helpers."""
import json
import subprocess


def normalize_schedule(data, source_path):
    source = source_path.read_text()
    start = source.find('const uid =')
    end = source.find('/* ============================== generic table')
    if start < 0 or end <= start:
        raise ValueError('Unknown source layout')
    program = """
const fs=require('fs'),vm=require('vm');
const payload=JSON.parse(fs.readFileSync(0,'utf8'));
const ctx=vm.createContext({input:payload.input,performance:require('perf_hooks').performance});
vm.runInContext(payload.source,ctx,{timeout:15000});
const out=vm.runInContext('normalizeStoredData(input)',ctx,{timeout:180000});
process.stdout.write(JSON.stringify({schedule:out.schedule,config:out.config,loads:out.loads}));
"""
    proc = subprocess.run(['node', '-e', program],
                          input=json.dumps({'source': source[start:end], 'input': data}),
                          capture_output=True, text=True, timeout=200, check=True)
    return {**data, **json.loads(proc.stdout)}
