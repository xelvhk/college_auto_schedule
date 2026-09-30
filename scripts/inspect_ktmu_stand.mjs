// Read-only diagnostic adapter for the inspected KТМУ frontend. No browser/network.
import fs from 'node:fs';
import vm from 'node:vm';
import crypto from 'node:crypto';

const [sourcePath, storagePath, outputPath] = process.argv.slice(2);
if (!sourcePath || !storagePath || !outputPath) throw new Error('Expected source, storage, new report');
if (fs.existsSync(outputPath)) throw new Error('Report already exists');
const source = fs.readFileSync(sourcePath, 'utf8');
const original = fs.readFileSync(storagePath);
const store = JSON.parse(original);
const data = store['schedule-data-v2'] ?? store;
// Auth records and publication history are not needed for this diagnostic.
delete data.users;
delete data.scheduleVersions;

function between(start, end, from = 0) {
  const a = source.indexOf(start, from), b = source.indexOf(end, a + start.length);
  if (a < 0 || b < 0) throw new Error(`Unknown source boundary: ${start}`);
  return source.slice(a, b);
}
const helpers = between('const uid =', '/* ============================== generic table');
const calendar = between('function datesBetween(', 'function ConflictCenterPanel(');
const overlays = between('function overlayForCell(', 'function csvEscape(');
const conflictBody = between('  const by=(arr,id)=>', '  const autoFix=', source.indexOf('function ConflictCenterPanel('));
const weightBody = between('    const overallPairWeight =', '    const rawInstById =', source.indexOf('  const overallSemesterStats ='));
const runtime = `${helpers}\n${overlays}\n${calendar}\n
function siteConflicts(data) {const showArchived=false;${conflictBody}\nreturn dedup;}
function diagnostics(data) {
  ${weightBody}
  const sched=data.schedule;
  const lookup=(kind,id)=>data[kind].find(x=>x.id===id)?.name||id;
  const byWeek={};
  let total=0, placed=0, unplaced=0;
  const pending=[];
  const pendingIds=new Set(sched.unplaced);
  for(const inst of sched.instances) {
    const weeks=weekNumbersForInstance(data.config,inst), weight=overallPairWeight(inst);
    const assigned=!!sched.assignment[inst.instId], missing=pendingIds.has(inst.instId);
    total+=weeks.length*weight;
    if(assigned) placed+=weeks.length*weight;
    if(missing) unplaced+=weeks.length*weight;
    for(const week of weeks) {
      byWeek[week]??={total:0,placed:0,unplaced:0,unplacedInstances:0};
      byWeek[week].total+=weight;
      if(assigned) byWeek[week].placed+=weight;
      if(missing) {byWeek[week].unplaced+=weight;byWeek[week].unplacedInstances++;}
    }
    if(missing) pending.push({id:inst.instId,loadId:inst.loadId,group:lookup('groups',inst.groupId),
      subject:lookup('subjects',inst.subjectId),teacher:lookup('teachers',inst.teacherId),
      weeks,weight,units:weeks.length*weight,format:inst.format,halfPair:!!inst.halfPair,
      participants:streamParticipants(inst),rawSubgroup:data.schedule.instances.find(x=>x.instId===inst.instId)?.subgroup,
      locked:sched.locked.includes(inst.instId),requiredCapacity:inst.requiredCapacity});
  }
  const conflicts=siteConflicts(data).map(c=>({...c,week:c.date?weekNumberOf(data.config.semesterStart,c.date):null}));
  const roomDetails=[];
  for(const o of scheduleOccurrences(data)) {
    if(o.inst.format==='remote') continue;
    const rooms=assignmentRoomIds(o.a).map(id=>data.rooms.find(x=>x.id===id)).filter(Boolean);
    const subject=data.subjects.find(x=>x.id===o.inst.subjectId);
    const bad=rooms.map(r=>roomMeetsSubject(r,subject,0)).find(x=>!x.ok);
    const capacity=rooms.reduce((s,r)=>s+(Number(r.capacity)||0),0);
    if(bad || (o.inst.requiredCapacity && capacity && capacity<o.inst.requiredCapacity))
      roomDetails.push({id:o.inst.instId,date:o.date,week:weekNumberOf(data.config.semesterStart,o.date),
        group:lookup('groups',o.inst.groupId),subject:subject?.name,teacher:lookup('teachers',o.teacherId),
        requiredCapacity:o.inst.requiredCapacity,capacity,rooms:rooms.map(r=>r.name),assignment:o.a,
        reason:bad?.reason||'capacity',locked:data.schedule.locked.includes(o.inst.instId)});
  }
  return {summary:{total,placed,unplaced,instances:sched.instances.length,unplacedInstances:pending.length},byWeek,
    conflicts,roomDetails,pending};
}`;
const ctx=vm.createContext({data,performance});
vm.runInContext(runtime,ctx,{timeout:15000});
const report=vm.runInContext('diagnostics(data)',ctx,{timeout:180000});
report.source_sha256=crypto.createHash('sha256').update(source).digest('hex');
report.storage_sha256=crypto.createHash('sha256').update(original).digest('hex');
report.storage_unchanged=fs.readFileSync(storagePath).equals(original);
if(!report.storage_unchanged) throw new Error('Working data changed during diagnostic; retry on a stable snapshot');
fs.writeFileSync(outputPath,JSON.stringify(report,null,2),{flag:'wx',mode:0o600});
process.stdout.write(JSON.stringify({summary:report.summary,byWeek:report.byWeek,
  critical:report.conflicts.filter(c=>c.severity==='critical').length,
  futureCritical:report.conflicts.filter(c=>c.severity==='critical'&&c.week>1).length,
  storage_unchanged:report.storage_unchanged}));
