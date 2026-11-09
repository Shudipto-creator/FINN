const { spawn } = require('node:child_process');

// Node 20+ refuses to spawn a .cmd shim without a shell on Windows (EINVAL),
// so npm must be run through the shell there.
const isWindows = process.platform === 'win32';
const npm = isWindows ? 'npm.cmd' : 'npm';
const spawnOpts = { stdio: 'inherit', shell: isWindows };
const children = [
  spawn(npm, ['run', 'dev:api'], spawnOpts),
  spawn(npm, ['run', 'dev:mcp'], spawnOpts),
  spawn(npm, ['run', 'dev:fraud'], spawnOpts),
  spawn(npm, ['run', 'dev:support'], spawnOpts),
  spawn(npm, ['run', 'dev:support-mcp'], spawnOpts)
];

let stopping = false;
function stop(signal = 'SIGTERM') {
  if (stopping) return;
  stopping = true;
  for (const child of children) child.kill(signal);
}

for (const child of children) {
  child.on('exit', code => {
    if (!stopping && code !== 0) {
      process.exitCode = code || 1;
      stop();
    }
  });
}

process.once('SIGINT', () => stop('SIGINT'));
process.once('SIGTERM', () => stop('SIGTERM'));
