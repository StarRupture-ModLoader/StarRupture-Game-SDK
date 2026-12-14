// node --test tools/wrapper-lookup.test.mjs
//
// Builds generated wrappers of both SDKs with MSVC and runs them against a fake
// object world (wrapper-lookup.test.cpp). Needs Visual Studio's C++ tools.

import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { after, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const root = dirname(here);
const harness = join(here, 'wrapper-lookup.test.cpp');
const scratch = mkdtempSync(join(tmpdir(), 'wrapper-lookup-'));
after(() => rmSync(scratch, { recursive: true, force: true }));

const vswhere = join(process.env['ProgramFiles(x86)'] ?? '', 'Microsoft Visual Studio/Installer/vswhere.exe');
const installed = existsSync(vswhere)
	? spawnSync(vswhere, ['-latest', '-products', '*', '-property', 'installationPath'], { encoding: 'utf8', windowsHide: true }).stdout.trim()
	: '';
const vcvars = installed && join(installed, 'VC/Auxiliary/Build/vcvars64.bat');

const WRAPPERS = ['Basic', 'CoreUObject_functions', 'AuInventory_functions', 'BPI_SetWeakpointState_functions',
	'FacialAnimation_functions', 'WBP_DentLine_functions',
	'BPFL_GenericWeaponAbilitiesHelpers_functions'];

// The server dump has no widgets or facial animation, so the harness, which is
// the same code for both, only builds against the client SDK.
function build(dir) {
	const sdk = join(root, 'Client');
	const sources = [harness, ...WRAPPERS.map((name) => join(sdk, 'SDK', `${name}.cpp`))];
	const flags = '/nologo /std:c++latest /EHsc /MT /MP /W0';
	const script = join(dir, 'build.cmd');
	writeFileSync(script, [
		'@echo off',
		`call "${vcvars}" >nul || exit /b 1`,
		`cl ${flags} /LD /DTEST_LOADER_STUB "${harness}" /Fe:StarRupture-ModLoader-Core.dll /Fo:stub.obj || exit /b 1`,
		`cl ${flags} /I "${sdk}" ${sources.map((source) => `"${source}"`).join(' ')} /Fe:wrappers.exe user32.lib || exit /b 1`,
	].join('\r\n'));
	return spawnSync('cmd.exe', ['/d', '/c', script], { cwd: dir, encoding: 'utf8', windowsHide: true, maxBuffer: 1 << 26 });
}

test('wrappers find, skip and log as expected', { skip: !vcvars && 'no Visual Studio C++ tools' }, (t) => {
	const built = build(scratch);
	assert.equal(built.status, 0, built.stdout + built.stderr);
	const run = spawnSync(join(scratch, 'wrappers.exe'), { cwd: scratch, encoding: 'utf8', windowsHide: true, timeout: 60000 });
	for (const line of run.stdout.trim().split(/\r?\n/)) t.diagnostic(line);
	assert.equal(run.status, 0, `${run.stdout}\nexit ${run.status} ${run.signal ?? ''}`);
});
