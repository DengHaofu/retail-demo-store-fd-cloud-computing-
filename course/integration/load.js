// T01 diagnostic load only: real HTTP requests, bounded lifetime, no CPU injection.
const http = require('http');
const options = JSON.parse(process.argv[1]);
const agent = new http.Agent({keepAlive: true, maxSockets: options.concurrency});
const deadline = Date.now() + options.seconds * 1000;
const result = {startedAt: new Date().toISOString(), url: options.url,
  concurrency: options.concurrency, seconds: options.seconds,
  sent: 0, completed: 0, failed: 0, cancelled: 0, statuses: {}};
let inflight = 0;
let stopped = false;
let printed = false;
function finish() {
  if (stopped && inflight === 0 && !printed) {
    printed = true;
    result.finishedAt = new Date().toISOString();
    console.log(JSON.stringify(result));
    process.exit(0);
  }
}
function stop() {
  stopped = true;
  agent.destroy();
  finish();
}
function next() {
  if (stopped || Date.now() >= deadline) { finish(); return; }
  result.sent++;
  inflight++;
  let finished = false;
  function done(status) {
    if (finished) return;
    finished = true;
    inflight--;
    if (status) {
      result.statuses[status] = (result.statuses[status] || 0) + 1;
      if (status >= 200 && status < 300) result.completed++;
      else result.failed++;
    } else if (stopped) result.cancelled++;
    else result.failed++;
    if (!stopped) setImmediate(next);
    finish();
  }
  const request = http.get(options.url, {agent}, response => {
    response.resume();
    response.on('end', () => done(response.statusCode));
    response.on('error', () => done(null));
  });
  request.on('error', () => done(null));
  request.setTimeout(5000, () => request.destroy(new Error('timeout')));
}
process.on('SIGTERM', stop);
setTimeout(stop, options.seconds * 1000);
for (let i = 0; i < options.concurrency; i++) next();
