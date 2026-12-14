// node --test tools/apply-runtime-overrides.test.mjs
//
// Runs the script on small stand-ins for the dumped files, holding only the
// text it looks for.

import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { after, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const script = join(here, 'apply-runtime-overrides.mjs');
const scratch = mkdtempSync(join(tmpdir(), 'runtime-overrides-'));
after(() => rmSync(scratch, { recursive: true, force: true }));

// A dumped file starts with a byte order mark.
const file = (...text) => '﻿#pragma once\n\n' + text.join('\n') + '\n';

const offsets = [
	'namespace Offsets',
	'{',
	'\tconstexpr int32 FindFunctionChecked  = 0x01780910;',
	'}',
	'',
].join('\n');

const finder = [
	'',
	'\tinline UFunction* FindFunctionChecked(const UObject* Obj, const FName& Name)',
	'\t{',
	'\t\tusing FFindFunctionCheckedType = UFunction*(__fastcall*)(const UObject*, uint64);',
	'\t\tauto FindFunctionCheckedAddress = reinterpret_cast<FFindFunctionCheckedType>(GetImageBase() + Offsets::FindFunctionChecked);',
	'',
	'\t\treturn CallGameFunction(FindFunctionCheckedAddress, Obj, *reinterpret_cast<const uint64*>(&Name));',
	'\t}',
	'',
].join('\n');

const text = [
	'class FText final',
	'{',
	'public:',
	'\tconst class FString& GetStringRef() const',
	'\t{',
	'\t\treturn TextData->TextSource;',
	'\t}',
	'\tstd::string ToString() const',
	'\t{',
	'\t\treturn TextData->TextSource.ToString();',
	'\t}',
	'};',
].join('\n');

const basic = (...members) => ['namespace InSDKUtils', '{', '\tuintptr_t GetImageBase();', ...members, '}', text].join('\n');

const coreClasses = file(
	'class UObject',
	'{',
	'public:',
	'\tvoid ProcessEvent(class UFunction* Function, void* Parms) const',
	'\t{',
	'\t\tInSDKUtils::CallGameFunction(InSDKUtils::GetVirtualFunction<void(*)(const UObject*, class UFunction*, void*)>(this, Offsets::ProcessEventIdx), this, Function, Parms);',
	'\t}',
	'};',
	'',
	'DUMPER7_ASSERTS_UFunction;');

const engineFunctions = file(
	'class UWorld* UWorld::GetWorld()',
	'{',
	'\tif constexpr (Offsets::GWorld != 0)',
	'\t\treturn *reinterpret_cast<UWorld**>(InSDKUtils::GetImageBase() + Offsets::GWorld);',
	'',
	'\tif (UEngine* Engine = UEngine::GetEngine())',
	'\t{',
	'\t\tif (!Engine->GameViewport)',
	'\t\t\treturn nullptr;',
	'',
	'\t\treturn Engine->GameViewport->World;',
	'\t}',
	'',
	'\treturn nullptr;',
	'}');

const basicSource = file(
	'UFunction* BasicFilesImplUtils::FindFunctionViaClass(UClass* SearchClass, const char* OuterClassName, const char* FuncName)',
	'{',
	'\treturn SearchClass->GetFunction(OuterClassName, FuncName);',
	'}',
	'',
	'UFunction* BasicFilesImplUtils::FindFunctionByFName(const FName* Name)',
	'{',
	'\treturn nullptr;',
	'}');

const search = (match) => [
	'{',
	`\t\tif (Object->HasTypeFlag(RequiredType) && ${match})`,
	'\t\t\treturn Object;',
	'}',
	''];

const coreFunctions = file(
	...search('Object->GetName() == Name'),
	...search('Object->GetFullName() == FullName'),
	'class UFunction* UClass::GetFunction(const char* ClassName, const char* FuncName) const',
	'{',
	'\tfor(const UStruct* Clss = this; Clss; Clss = Clss->SuperStruct)',
	'\t{',
	'\t\tif (Clss->GetName() != ClassName)',
	'\t\t\tcontinue;',
	'\t\t\t',
	'\t\tfor (UField* Field = Clss->Children; Field; Field = Field->Next)',
	'\t\t{',
	'\t\t\tif(Field->HasTypeFlag(EClassCastFlags::Function) && Field->GetName() == FuncName)',
	'\t\t\t\treturn static_cast<class UFunction*>(Field);',
	'\t\t}',
	'\t}',
	'',
	'\treturn nullptr;',
	'}');

const dumped = new Map([
	['Client/SDK/Basic.hpp', file(offsets, basic(finder))],
	['Client/SDK/Basic.cpp', basicSource],
	['Client/SDK/CoreUObject_classes.hpp', coreClasses],
	['Client/SDK/Engine_functions.cpp', engineFunctions],
	['Client/SDK/CoreUObject_functions.cpp', coreFunctions],
	['Server/SDK/Basic.hpp', file(offsets, basic(finder))],
	['Server/SDK/Basic.cpp', basicSource],
	['Server/SDK/CoreUObject_classes.hpp', coreClasses],
	['Server/SDK/Engine_functions.cpp', engineFunctions],
	['Server/SDK/CoreUObject_functions.cpp', coreFunctions],
]);
const FILES = [...dumped.keys()];

// Dumps from before one or both SDKs had a function lookup.
const withoutLookup = (...sdks) => (name, text) =>
	sdks.some((sdk) => name === `${sdk}/SDK/Basic.hpp`) ? text.replace(offsets, '').replace(finder, '') : text;

function copy(eol = '\n', change = (name, text) => text, extra = []) {
	const root = mkdtempSync(join(scratch, 'dump-'));
	for (const [name, text] of [...dumped, ...extra]) {
		const path = join(root, name);
		mkdirSync(dirname(path), { recursive: true });
		writeFileSync(path, change(name, text).replaceAll('\n', eol));
	}
	return root;
}

const run = (root) => spawnSync(process.execPath, [script, root], { encoding: 'utf8', windowsHide: true });
const snapshot = (root) => new Map(FILES.map((name) => [name, readFileSync(join(root, name), 'utf8')]));
const temporaries = (root) => readdirSync(root, { recursive: true }).filter((name) => name.endsWith('.tmp'));

// Edits only add lines: every dumped line is still there, in order. The
// exceptions are the lookup body and the compares by text, which are replaced.
function assertKept(name, before, after, eol) {
	if (name.endsWith('/CoreUObject_functions.cpp')) {
		assert.equal(after.split('_stricmp(').length, 5, name);
		assert.doesNotMatch(after, /Get(Full)?Name\(\) [!=]=/, name);
		return;
	}
	assert.ok(after.startsWith('﻿'), name);
	assert.equal(after.split(eol).join('').match(/[\r\n]/), null, name);
	const result = after.split(eol);
	let at = 0;
	for (const line of before.split(eol)) {
		at = result.indexOf(line, at) + 1;
		assert.notEqual(at, 0, `${name}: lost line ${line}`);
	}
}

for (const [label, eol] of [['LF', '\n'], ['CRLF', '\r\n']]) {
	test(`applies once and keeps ${label} endings and the byte order mark`, () => {
		const root = copy(eol);
		const original = snapshot(root);
		const first = run(root);
		assert.equal(first.status, 0, first.stderr);
		assert.doesNotMatch(first.stdout, /note:/);

		const applied = snapshot(root);
		for (const [name, text] of applied) {
			assert.match(text, /\/\/ runtime-override:/, name);
			if (!name.endsWith('/Basic.hpp')) assertKept(name, original.get(name), text, eol);
		}
		for (const sdk of ['Client', 'Server']) {
			const header = applied.get(`${sdk}/SDK/Basic.hpp`);
			assert.match(header, /if \(FindFunctionOverride\)/, sdk);
			assert.doesNotMatch(header, /GetImageBase\(\) \+ Offsets::FindFunctionChecked/, sdk);
			assert.match(header, /return FindFunctionByName\(Obj, Name\);/, sdk);
			assert.match(header, /return FindFunctionOverride\(Obj, /, sdk);
			assert.match(header, /inline bool CanCall\(/, sdk);
			assert.match(header, /return HasExpectedParmsSize\(Function, ParmsSize, ClassName, FuncName\);/, sdk);
			assert.match(header, /if \(!TextData\)/, sdk);
			const source = applied.get(`${sdk}/SDK/Basic.cpp`);
			assert.match(source, /UFunction\* InSDKUtils::FindFunctionByName\(/, sdk);
			assert.match(source, /void InSDKUtils::WarnMissingFunction\(/, sdk);
		}
		assert.deepEqual(temporaries(root), []);

		const second = run(root);
		assert.equal(second.status, 0, second.stderr);
		assert.match(second.stdout, /already applied/);
		assert.deepEqual(snapshot(root), applied);
	});

	for (const missing of [['Client'], ['Server'], ['Client', 'Server']]) {
		test(`applies the rest with no lookup in ${missing.join(' and ')} (${label})`, () => {
			const root = copy(eol, withoutLookup(...missing));
			const original = snapshot(root);
			const first = run(root);
			assert.equal(first.status, 0, first.stderr);

			const applied = snapshot(root);
			for (const [name, text] of applied) {
				const lacks = missing.some((sdk) => name.startsWith(`${sdk}/`));
				// With no lookup only the support the wrappers use is added.
				if (name.endsWith('/Basic.cpp') && lacks) {
					assert.doesNotMatch(text, /UFunction\* InSDKUtils::FindFunctionByName\(/, name);
					assert.match(text, /void InSDKUtils::WarnMissingFunction\(/, name);
				}
				assert.match(text, /\/\/ runtime-override:/, name);
				if (!name.endsWith('/Basic.hpp') || lacks) assertKept(name, original.get(name), text, eol);
			}

			const second = run(root);
			assert.equal(second.status, 0, second.stderr);
			assert.match(second.stdout, /already applied/);
			assert.deepEqual(snapshot(root), applied);

			for (const sdk of ['Client', 'Server']) {
				const header = applied.get(`${sdk}/SDK/Basic.hpp`);
				assert.match(header, /#define SDK_RUNTIME_OVERRIDES 1/, sdk);
				assert.match(header, /\(\*FindFunctionOverride\)\(const UObject\* Obj, uint64 Name\)/, sdk);
				const lacks = missing.includes(sdk);
				assert.equal(header.includes('if (FindFunctionOverride)'), !lacks, sdk);
				for (const { stdout } of [first, second]) {
					const note = `note: the ${sdk.toLowerCase()} dump has no FindFunctionChecked`;
					assert.equal(stdout.includes(note), lacks, sdk);
				}
			}
		});
	}
}

// The header as the first version of the script left it: the override in front
// of the dumped call, and nothing added to Basic.cpp.
const asEarlier = (header, eol) => header
	.replace('values a host can supply at run time.', '$& Left unset, the SDK behaves as dumped.')
	.replace(/\t\/\/ runtime-override: defined in Basic\.cpp.*\r?\n\tUFunction\* FindFunctionByName.*\r?\n\r?\n/, '')
	.replace(/\t\t\/\/ runtime-override: never call.*\r?\n\t\treturn FindFunctionByName.*\r?\n\t\}\r?\n/,
		() => finder.split('\n').slice(3).join(eol));

for (const [label, eol] of [['LF', '\n'], ['CRLF', '\r\n']]) {
	test(`moves already overridden headers to the lookup by name (${label})`, () => {
		const fresh = copy(eol);
		assert.equal(run(fresh).status, 0);

		const older = copy(eol);
		assert.equal(run(older).status, 0);
		for (const sdk of ['Client', 'Server']) {
			const header = join(older, sdk, 'SDK/Basic.hpp');
			const earlier = asEarlier(readFileSync(header, 'utf8'), eol);
			assert.match(earlier, /GetImageBase\(\) \+ Offsets::FindFunctionChecked/, sdk);
			assert.doesNotMatch(earlier, /FindFunctionByName/, sdk);
			writeFileSync(header, earlier);
			writeFileSync(join(older, sdk, 'SDK/Basic.cpp'), basicSource.replaceAll('\n', eol));
		}

		const result = run(older);
		assert.equal(result.status, 0, result.stderr);
		assert.deepEqual(snapshot(older), snapshot(fresh));
	});
}

// The header as the script left it when a different parameter size was only logged.
const logOnly = (header, eol) => header
	.replace('\t// False, and logged', () => [
		"\t// runtime-override: true would skip a call when the game's parameters differ in size.",
		'\tinline constexpr bool SkipOnParmsSizeMismatch = false;',
		'\t// False, and logged'].join(eol))
	.replace('ClassName, FuncName);' + eol + '\t}', () => 'ClassName, FuncName) || !SkipOnParmsSizeMismatch;' + eol + '\t}');

for (const [label, eol] of [['LF', '\n'], ['CRLF', '\r\n']]) {
	test(`makes an earlier header skip a call with a different parameter size (${label})`, () => {
		const fresh = copy(eol);
		assert.equal(run(fresh).status, 0);

		const older = copy(eol);
		assert.equal(run(older).status, 0);
		for (const sdk of ['Client', 'Server']) {
			const header = join(older, sdk, 'SDK/Basic.hpp');
			const earlier = logOnly(readFileSync(header, 'utf8'), eol);
			assert.match(earlier, /\|\| !SkipOnParmsSizeMismatch;/, sdk);
			writeFileSync(header, earlier);
		}

		const result = run(older);
		assert.equal(result.status, 0, result.stderr);
		assert.deepEqual(snapshot(older), snapshot(fresh));
	});
}

// The source as the script left it when the size read was trusted without proof.
const trusted = (source, eol) => source
	.replace(/\/\/ runtime-override: what this DLL knows[\s\S]*?(?=\/\/ runtime-override: ProcessEvent copies)/, '')
	.replace('const uint16 ParmsSize = ReadParmsSize(Function);', () => [
		'// UFunction::ParmsSize, which the dump leaves in padding.',
		'\tconst uint16 ParmsSize = *reinterpret_cast<const uint16*>(&Function->Pad_B4[2]);'].join(eol))
	.replace(/\tconst LONG Proof = ProveParmsSize\(\);[\s\S]*?(?=\tstatic volatile LONG64 Warned)/, '')
	.replace(', so the call does nothing.");' + eol + '\t}' + eol + '\treturn false;', () => '.");' + eol + '\t}' + eol + '\treturn false;');

for (const [label, eol] of [['LF', '\n'], ['CRLF', '\r\n']]) {
	test(`makes an earlier source prove the size read before skipping (${label})`, () => {
		const fresh = copy(eol);
		assert.equal(run(fresh).status, 0);

		const older = copy(eol);
		assert.equal(run(older).status, 0);
		for (const sdk of ['Client', 'Server']) {
			const source = join(older, sdk, 'SDK/Basic.cpp');
			const earlier = trusted(readFileSync(source, 'utf8'), eol);
			assert.doesNotMatch(earlier, /IsParmsSizeProven|ParmsSizeProof/, sdk);
			writeFileSync(source, earlier);
		}

		const result = run(older);
		assert.equal(result.status, 0, result.stderr);
		assert.deepEqual(snapshot(older), snapshot(fresh));
	});
}

function assertRefused(root, expected) {
	const before = snapshot(root);
	const result = run(root);
	assert.equal(result.status, 1, result.stdout);
	assert.match(result.stderr, /nothing written/);
	assert.match(result.stderr, expected);
	assert.deepEqual(snapshot(root), before);
}

for (const [label, name, find, replace] of [
	['a missing anchor', 'Server/SDK/CoreUObject_classes.hpp', 'DUMPER7_ASSERTS_UFunction;\n', ''],
	['a changed body', 'Server/SDK/Engine_functions.cpp', 'return Engine->GameViewport->World;', 'return nullptr;'],
	['a changed lookup body', 'Client/SDK/Basic.hpp', 'return CallGameFunction(', 'return Call('],
	['a lookup offset with no function', 'Client/SDK/Basic.hpp', finder, ''],
	['a changed server lookup body', 'Server/SDK/Basic.hpp', 'return CallGameFunction(', 'return Call('],
	['a changed client lookup source', 'Client/SDK/Basic.cpp', 'return SearchClass->', 'return Class->'],
	['a changed server lookup source', 'Server/SDK/Basic.cpp', 'return SearchClass->', 'return Class->'],
]) {
	test(`writes nothing on ${label}`, () => {
		const root = copy('\n', (file, text) => {
			if (file !== name) return text;
			assert.ok(text.includes(find));
			return text.replace(find, replace);
		});
		assertRefused(root, new RegExp(name));
	});
}

for (const sdk of ['Client', 'Server']) {
	test(`writes nothing when only a ${sdk} wrapper still names the lookup`, () => {
		const wrapper = file('\tFunc = InSDKUtils::FindFunctionChecked(this, Name);');
		assertRefused(copy('\n', withoutLookup(sdk), [[`${sdk}/SDK/Some_functions.cpp`, wrapper]]),
			new RegExp(`${sdk}/SDK/Basic\\.hpp: FindFunctionChecked`));
	});
}

// A cached static wrapper with no parameters, ending in the given lines.
const wrapper = (...calls) => file(
	'// Function Some.SomeClass.DoIt',
	'// (Final, Native, Static, Public)',
	'',
	'void USomeClass::DoIt()',
	'{',
	'\tstatic class UFunction* Func = nullptr;',
	'',
	'\tif (Func == nullptr)',
	'\t\tFunc = StaticClass()->GetFunction("SomeClass", "DoIt");',
	'',
	...calls,
	'}');
const withWrapper = (text) => copy('\n', undefined, [['Client/SDK/Some_functions.cpp', text]]);
const CALL = '\tGetDefaultObj()->ProcessEvent(Func, nullptr);';

test('guards a wrapper and accepts it on the next run', () => {
	const root = withWrapper(wrapper(CALL));
	const path = join(root, 'Client/SDK/Some_functions.cpp');
	assert.equal(run(root).status, 0);
	const applied = readFileSync(path, 'utf8');
	assert.ok(applied.includes(`\tif (InSDKUtils::CanCall(Func, "SomeClass", "DoIt", 0))\n\t{\n\t${CALL}\n\t}\n`));
	const second = run(root);
	assert.equal(second.status, 0, second.stderr);
	assert.match(second.stdout, /already applied/);
});

const guardedCall = ['\tif (InSDKUtils::CanCall(Func, "SomeClass", "DoIt", 0))', '\t{', `\t${CALL}`, '\t}'];
for (const [label, ...calls] of [
	['a call through another variable', '\tGetDefaultObj()->ProcessEvent(Function, nullptr);'],
	['a call with no object', '\tProcessEvent(Function, nullptr);'],
	['a second call after a guarded one', ...guardedCall, CALL],
]) {
	test(`writes nothing on a wrapper left with ${label}`, () => {
		const root = withWrapper(wrapper(...calls));
		const path = join(root, 'Client/SDK/Some_functions.cpp');
		const before = readFileSync(path, 'utf8');
		assertRefused(root, /Some_functions\.cpp.*(unguarded call|unknown lookup|calls)/);
		assert.equal(readFileSync(path, 'utf8'), before);
	});
}

test('writes nothing when an output cannot be written', () => {
	const root = copy();
	// A folder where the last output's temporary file goes makes that write fail.
	const blocker = join(root, 'Server/SDK/Engine_functions.cpp.runtime-overrides.tmp');
	mkdirSync(blocker);
	writeFileSync(join(blocker, 'keep'), '');
	assertRefused(root, /runtime-overrides\.tmp/);
	assert.ok(existsSync(join(blocker, 'keep')));
	assert.equal(temporaries(root).length, 1);
});

test('rejects an override that has been edited', () => {
	const root = copy();
	assert.equal(run(root).status, 0);
	const path = join(root, 'Client/SDK/Engine_functions.cpp');
	writeFileSync(path, readFileSync(path, 'utf8').replace('return static_cast<UWorld*>(*InSDKUtils::GWorldOverride);', 'return nullptr;'));
	assertRefused(root, /has been changed/);
});

// The source as the script left it when one function without a size was enough
// to keep trying, and a read still to come was logged like a wrong one.
const retrying = (source, eol) => source.replaceAll(eol, '\n')
	.replace(/\t\/\/ The state of the size read[\s\S]*?\tLONG ProveParmsSize\(\)\n/, () => [
		"\t// True once three engine functions, whose parameter sizes the engine's types",
		'\t// fix, have read right. They are found by walking the objects: a wrapper or a',
		'\t// name made from text would come back here. While one is not there to read,',
		'\t// this tries again at most once a second.',
		'\tbool IsParmsSizeProven()',
		''].join('\n'))
	.replace('\t\t\tsize_t Zeros = 0;\n', '')
	.replace('\t\t\t\tif (Function)\n\t\t\t\t\t++Zeros;\n', '')
	.replace(/\t\t\t\/\/ All three are there.*\n.*\n.*\n/, '')
	.replace('return InSDKUtils::ParmsSizeProof;', 'return InSDKUtils::ParmsSizeProof == 1;')
	.replace(/\tconst LONG Proof = ProveParmsSize\(\);[\s\S]*?(?=\t\tif \(!\(InterlockedOr)/, () => [
		'\tif (!IsParmsSizeProven())',
		'\t{',
		''].join('\n'))
	.replace(/\t\tif \(!\(InterlockedOr[\s\S]*?(?=\t\treturn true;)/, () => [
		'\t\tif (!InterlockedExchange(&ParmsSizeWarned, 1))',
		'\t\t{',
		'\t\t\tLogWarning(std::string("[SDK] Parameter sizes can\'t be checked in this game, so calls are made as before. ") +',
		'\t\t\t\t"First difference: " + ClassName + "." + FuncName + " reads " + std::to_string(ParmsSize) +',
		'\t\t\t\t" bytes, not the " + std::to_string(Expected) + " the SDK was built for.");',
		'\t\t}',
		''].join('\n'))
	.replaceAll('\n', eol);

for (const [label, eol] of [['LF', '\n'], ['CRLF', '\r\n']]) {
	test(`makes a source that retried for good settle (${label})`, () => {
		const fresh = copy(eol);
		assert.equal(run(fresh).status, 0);

		const older = copy(eol);
		assert.equal(run(older).status, 0);
		for (const sdk of ['Client', 'Server']) {
			const source = join(older, sdk, 'SDK/Basic.cpp');
			const earlier = retrying(readFileSync(source, 'utf8'), eol);
			assert.doesNotMatch(earlier, /ProveParmsSize|Zeros/, sdk);
			writeFileSync(source, earlier);
		}

		const result = run(older);
		assert.equal(result.status, 0, result.stderr);
		assert.deepEqual(snapshot(older), snapshot(fresh));
	});
}

// A wrapper file as dumped when its struct is in another package's header and
// its return member has another name than the body uses.
const misdumped = file(
	'#include "Basic.hpp"',
	'',
	'#include "Some_classes.hpp"',
	'#include "Some_parameters.hpp"',
	'',
	'// Function Some.SomeClass.DoIt',
	'// (Final, Native, Static, Public)',
	'',
	'int32 USomeClass::DoIt()',
	'{',
	'\tstatic class UFunction* Func = nullptr;',
	'',
	'\tif (Func == nullptr)',
	'\t\tFunc = StaticClass()->GetFunction("SomeClass", "DoIt");',
	'',
	'\tParams::SomeClass_DoIt Parms{};',
	'',
	'\tGetDefaultObj()->ProcessEvent(Func, &Parms);',
	'',
	'\treturn Parms.ReturnValue;',
	'}');
const struct = file(
	'struct SomeClass_DoIt final',
	'{',
	'public:',
	'\tint32                                         ReturnValue_DoIt;                                  // 0x0000(0x0004)(Parm, OutParm, ReturnParm)',
	'};');
const headers = (eol, own, extra) => copy(eol, undefined, [
	['Client/SDK/Some_functions.cpp', misdumped],
	['Client/SDK/Some_parameters.hpp', file(...own)],
	...extra,
]);
const wrapperText = (root) => readFileSync(join(root, 'Client/SDK/Some_functions.cpp'), 'utf8');

for (const [label, eol] of [['LF', '\n'], ['CRLF', '\r\n']]) {
	test(`repairs a wrapper file that would not compile (${label})`, () => {
		const root = headers(eol, [], [['Client/SDK/Other_parameters.hpp', struct]]);
		const result = run(root);
		assert.equal(result.status, 0, result.stderr);
		const repaired = wrapperText(root);
		assert.ok(repaired.includes(['#include "Some_parameters.hpp"', '#include "Other_parameters.hpp"', ''].join(eol)));
		assert.ok(repaired.includes(`\treturn Parms.ReturnValue_DoIt;${eol}`));
		assert.ok(repaired.includes('SDK_PARMS_SIZE(Params::SomeClass_DoIt, ReturnValue_DoIt)'));
		assert.doesNotMatch(repaired, /Parms\.ReturnValue;/);

		const second = run(root);
		assert.equal(second.status, 0, second.stderr);
		assert.match(second.stdout, /already applied/);
		assert.equal(wrapperText(root), repaired);
	});
}

test('adds no include for a struct reached through another header', () => {
	const root = headers('\n', ['#include "Middle_parameters.hpp"'], [
		['Client/SDK/Middle_parameters.hpp', file('#include "Other_parameters.hpp"')],
		['Client/SDK/Other_parameters.hpp', struct],
	]);
	const result = run(root);
	assert.equal(result.status, 0, result.stderr);
	assert.equal(wrapperText(root).match(/_parameters\.hpp"/g).length, 1);
});

test('writes nothing when two headers declare a struct that is not included', () => {
	const root = headers('\n', [], [
		['Client/SDK/Other_parameters.hpp', struct],
		['Client/SDK/Third_parameters.hpp', struct],
	]);
	const before = wrapperText(root);
	assertRefused(root, /Some_functions\.cpp: SomeClass_DoIt is declared in .* neither is included/);
	assert.equal(wrapperText(root), before);
});
