// Read-only adapter to the locally supplied site's instances-only generator.
// The worker entry point is deliberately not executed. No network or browser API.
import fs from 'node:fs';
import vm from 'node:vm';
import crypto from 'node:crypto';
import { performance } from 'node:perf_hooks';

const source = fs.readFileSync(process.argv[2], 'utf8');
const boundary = '\nimport fs from "node:fs";';
const index = source.indexOf(boundary);
if (index < 0 || source.indexOf(boundary, index + 1) >= 0) {
  throw new Error('Unknown scheduler source layout');
}
const data = JSON.parse(fs.readFileSync(0, 'utf8'));
data.schedule = null;
const context = vm.createContext({ input: data, performance });
vm.runInContext(source.slice(0, index), context, { timeout: 15000 });
const result = vm.runInContext('generateSchedule(input, null, { instancesOnly: true })', context, { timeout: 30000 });
if (!Array.isArray(result.instances) || Object.keys(result.assignment).length) {
  throw new Error('Instances-only contract violated');
}
process.stdout.write(JSON.stringify({
  instances: result.instances,
  sourceSha256: crypto.createHash('sha256').update(source).digest('hex'),
}));
