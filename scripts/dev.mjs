import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const root = process.cwd();
const venvPy = process.platform === 'win32'
  ? path.join(root, '.venv', 'Scripts', 'python.exe')
  : path.join(root, '.venv', 'bin', 'python');
const fallback = process.platform === 'win32' ? 'python' : 'python3';
const py = fs.existsSync(venvPy) ? venvPy : fallback;

const args = process.argv.slice(2);
const child = spawn(py, [path.join('app', 'dev_server.py'), ...args], {
  cwd: root,
  stdio: 'inherit',
  env: { ...process.env, PYTHONUTF8: '1' },
});
child.on('exit', (code) => process.exit(code ?? 0));
