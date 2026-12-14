#!/usr/bin/env node
// Adds the runtime overrides to a freshly dumped SDK.
//
// Event wrappers also stop calling the compiled lookup address, which only fits
// the dumped build, and find their function by name. Interface wrappers look on
// the object's own class first, then on the interface. Every wrapper skips the
// call and logs once when its function is not found, or when the game's
// parameters differ in size from the compiled ones. Sizes only skip a call once
// they are proven to be read right; until then, and when they read wrong, one
// line is logged and calls are made as before. A skipped call leaves its return
// value and outputs at their defaults, and an empty FText reads as empty. Such
// an FText has no data: passing it back into the game is likely to crash, and a
// skipped FText output replaces the caller's text with it.
// The lookups by class and function name, and the object searches by name,
// ignore case, as the engine does.
//
// It also repairs wrapper files the dumper writes so they don't compile: it
// includes the header of a Params struct that belongs to another package, and
// returns the struct's own return member where the body names it ReturnValue.
//
// Usage: node tools/apply-runtime-overrides.mjs [repository root]
//
// Every override starts with a "// runtime-override:" comment. An edit that is
// already in place is skipped, so the script is safe to run again, and one an
// earlier version wrote is brought up to date. Each edit must otherwise find
// its dumped text exactly once, or nothing is written.
// The wrapper edits, in every *_functions.cpp, carry no comment: a wrapper that
// already calls InSDKUtils::CanCall is left alone. A wrapper of an unknown shape
// is an error, like a missing anchor.
//
// The one exception: a client or server dump that never names
// FindFunctionChecked has no lookup to override, so the lookup edits are left
// out for it and the rest are applied.

import { closeSync, openSync, readdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const MARKER = '// runtime-override:';
// Dropped from a header an earlier run edited: the lookup no longer behaves as dumped.
const OLD_SENTENCE = ' Left unset, the SDK behaves as dumped.';
const lines = (...text) => text.join('\n') + '\n';

const declarationsAnchor = lines(
	'namespace InSDKUtils',
	'{',
	'\tuintptr_t GetImageBase();');

const declarations = lines(
	`${MARKER} values a host can supply at run time.`,
	'#define SDK_RUNTIME_OVERRIDES 1',
	'',
	'class UObject;',
	'class UFunction;',
	'',
	'namespace InSDKUtils',
	'{',
	"\t// Replaces FindFunctionChecked. Name is the FName's 8 bytes. Must never return null.",
	'\tinline UFunction* (*FindFunctionOverride)(const UObject* Obj, uint64 Name) = nullptr;',
	'',
	'\t// Address of a UWorld pointer that UWorld::GetWorld reads instead of the dumped one.',
	'\tinline void* const* GWorldOverride = nullptr;',
	'',
	"\t// Writable stand-in for a UFunction the host can't supply. UObject::ProcessEvent skips it.",
	'\talignas(16) inline thread_local unsigned char InertFunction[0x100]{};',
	'}',
	'') + declarationsAnchor;

const SDKS = ['Client', 'Server'];
const LOOKUP = 'FindFunctionChecked';
const lookupFile = (sdk) => `${sdk}/SDK/Basic.hpp`;

const findFunctionHead = lines(
	'\tinline UFunction* FindFunctionChecked(const UObject* Obj, const FName& Name)',
	'\t{');

const findFunctionBody = lines(
	'\t\tusing FFindFunctionCheckedType = UFunction*(__fastcall*)(const UObject*, uint64);',
	'\t\tauto FindFunctionCheckedAddress = reinterpret_cast<FFindFunctionCheckedType>(GetImageBase() + Offsets::FindFunctionChecked);',
	'',
	'\t\treturn CallGameFunction(FindFunctionCheckedAddress, Obj, *reinterpret_cast<const uint64*>(&Name));',
	'\t}');

const findFunctionOverride = lines(
	`\t\t${MARKER} ask the host for the function when it has set a lookup.`,
	'\t\tif (FindFunctionOverride)',
	'\t\t\treturn FindFunctionOverride(Obj, *reinterpret_cast<const uint64*>(&Name));',
	'');

const byNameComment = `\t\t${MARKER} never call the dumped address, which only fits the dumped build.`;

const declareByName = [
	`\t${MARKER} defined in Basic.cpp, where UObject is complete.`,
	'\tUFunction* FindFunctionByName(const UObject* Obj, const FName& Name);',
];

const lookupHead = lines(
	`\t${MARKER} defined in Basic.cpp, where UObject is complete.`,
	'\tUFunction* FindFunctionByName(const UObject* Obj, const FName& Name);',
	'') + findFunctionHead;

const byNameLookup = lookupHead + findFunctionOverride + lines(
	byNameComment,
	'\t\treturn FindFunctionByName(Obj, Name);',
	'\t}');

// What every wrapper uses, with or without a lookup in the dump.
const supportAnchor = lines('\tuintptr_t GetImageBase();');

const support = supportAnchor + lines(
	'',
	`\t${MARKER} bytes of a Params struct up to the end of its last parameter.`,
	'#define SDK_PARMS_SIZE(Struct, Member) (offsetof(Struct, Member) + sizeof(Struct::Member))',
	'',
	`\t${MARKER} defined in Basic.cpp.`,
	'\tvoid WarnMissingFunction(const char* ClassName, const char* FuncName);',
	"\t// The object's own function when its class chain has one, else the interface's.",
	'\tUFunction* FindInterfaceFunction(const UObject* Obj, const UClass* Interface, const FName& Name);',
	'',
	'\t// False, and logged, when the game expects a different number of bytes of parameters.',
	'\tbool HasExpectedParmsSize(const UFunction* Function, size_t Expected, const char* ClassName, const char* FuncName);',
	'',
	`\t${MARKER} false, and logged, when a wrapper must not make its call.`,
	'\tinline bool CanCall(const UFunction* Function, const char* ClassName, const char* FuncName, size_t ParmsSize)',
	'\t{',
	'\t\tif (!Function || static_cast<const void*>(Function) == InertFunction)',
	'\t\t{',
	'\t\t\tWarnMissingFunction(ClassName, FuncName);',
	'\t\t\treturn false;',
	'\t\t}',
	'\t\treturn HasExpectedParmsSize(Function, ParmsSize, ClassName, FuncName);',
	'\t}',
	'');

// As an earlier version wrote it, when a different parameter size was only logged.
const logOnlySupport = support
	.replace('\t// False, and logged', lines(
		`\t${MARKER} true would skip a call when the game's parameters differ in size.`,
		'\tinline constexpr bool SkipOnParmsSizeMismatch = false;') + '\t// False, and logged')
	.replace('ClassName, FuncName);\n\t}', 'ClassName, FuncName) || !SkipOnParmsSizeMismatch;\n\t}');

// An FText that a skipped call leaves behind has no data.
const textHead = lines(
	'\tconst class FString& GetStringRef() const',
	'\t{');
const textBetween = lines(
	'\t\treturn TextData->TextSource;',
	'\t}',
	'\tstd::string ToString() const',
	'\t{');
const textTail = lines('\t\treturn TextData->TextSource.ToString();', '\t}');
const textDumped = textHead + textBetween + textTail;
const textOrEmpty = textHead + lines(
	`\t\t${MARKER} a skipped call leaves an FText with no data.`,
	'\t\tif (!TextData)',
	'\t\t{',
	'\t\t\tstatic const FString Empty;',
	'\t\t\treturn Empty;',
	'\t\t}') + textBetween + lines(
	'\t\tif (!TextData)',
	'\t\t\treturn std::string();') + textTail;

const findViaClass = lines(
	'UFunction* BasicFilesImplUtils::FindFunctionViaClass(UClass* SearchClass, const char* OuterClassName, const char* FuncName)',
	'{',
	'\treturn SearchClass->GetFunction(OuterClassName, FuncName);',
	'}');

const defineByName = lines(
	'',
	`${MARKER} the lookup used when no host has set one. It searches by name`,
	"// from the object's own class up, so a Blueprint override is the one found.",
	'// Interfaces are not searched here: FindInterfaceFunction does that.',
	'UFunction* InSDKUtils::FindFunctionByName(const UObject* Obj, const FName& Name)',
	'{',
	'\tUFunction* Function = Obj->Class->GetFunction(Name);',
	'\treturn Function ? Function : reinterpret_cast<UFunction*>(InertFunction);',
	'}');

// UClass::GetFunction by text: the dumped compares mind case, the engine's names don't.
const byTextBody = (skip, match) => lines(
	skip,
	'\t\t\tcontinue;',
	'\t\t\t',
	'\t\tfor (UField* Field = Clss->Children; Field; Field = Field->Next)',
	'\t\t{',
	match);

const byTextDumped = byTextBody(
	'\t\tif (Clss->GetName() != ClassName)',
	'\t\t\tif(Field->HasTypeFlag(EClassCastFlags::Function) && Field->GetName() == FuncName)');

const byTextIgnoringCase = `\t\t${MARKER} ignore case, as the engine does with names.\n` + byTextBody(
	'\t\tif (_stricmp(Clss->GetName().c_str(), ClassName) != 0)',
	'\t\t\tif(Field->HasTypeFlag(EClassCastFlags::Function) && _stricmp(Field->GetName().c_str(), FuncName) == 0)');

// The object searches behind FindObject, FindClass and StaticClass.
const searchByText = (what, dumped, ignoringCase) => ({
	from: lines(`\t\tif (Object->HasTypeFlag(RequiredType) && ${dumped})`),
	to: lines(
		`\t\t${MARKER} search by ${what}, ignoring case as the engine does.`,
		`\t\tif (Object->HasTypeFlag(RequiredType) && ${ignoringCase})`),
});

const searches = [
	{ name: 'search by name', ...searchByText('name', 'Object->GetName() == Name', '_stricmp(Object->GetName().c_str(), Name.c_str()) == 0') },
	{ name: 'search by full name', ...searchByText('full name', 'Object->GetFullName() == FullName', '_stricmp(Object->GetFullName().c_str(), FullName.c_str()) == 0') },
];

const supportSourceAnchor = lines(
	'UFunction* BasicFilesImplUtils::FindFunctionByFName(const FName* Name)',
	'{');

const supportSourceWith = (parmsSizeCheck) => lines(
	`${MARKER} the object's class chain wins, so an implementer's override is`,
	"// found. A function it doesn't declare is the interface's own.",
	'UFunction* InSDKUtils::FindInterfaceFunction(const UObject* Obj, const UClass* Interface, const FName& Name)',
	'{',
	'\tUFunction* Function = FindFunctionOverride',
	'\t\t? FindFunctionOverride(Obj, *reinterpret_cast<const uint64*>(&Name))',
	'\t\t: Obj->Class->GetFunction(Name);',
	'\tif (Function && static_cast<const void*>(Function) != InertFunction)',
	'\t\treturn Function;',
	'',
	'\tFunction = Interface ? Interface->GetFunction(Name) : nullptr;',
	'\treturn Function ? Function : reinterpret_cast<UFunction*>(InertFunction);',
	'}',
	'',
	`${MARKER} support for the warnings the wrappers log.`,
	'namespace',
	'{',
	'\t// True the first time it sees a function. A fixed table, so there is no lock',
	'\t// to hold and nothing to destroy at unload. Once it is full, further',
	'\t// functions are not logged.',
	'\tbool IsFirstWarning(volatile LONG64 (&Warned)[1024], const char* ClassName, const char* FuncName)',
	'\t{',
	'\t\t// FNV-1a of "Class.Function". Zero marks a free slot.',
	'\t\tuint64 Hash = 0xCBF29CE484222325;',
	'\t\tfor (const char* Part : { ClassName, ".", FuncName })',
	'\t\t{',
	'\t\t\tfor (; *Part; ++Part)',
	'\t\t\t\tHash = (Hash ^ static_cast<unsigned char>(*Part)) * 0x100000001B3;',
	'\t\t}',
	'\t\tconst LONG64 Key = static_cast<LONG64>(Hash | 1);',
	'',
	'\t\tfor (volatile LONG64& Slot : Warned)',
	'\t\t{',
	'\t\t\tconst LONG64 Held = InterlockedCompareExchange64(&Slot, Key, 0);',
	'\t\t\tif (Held == 0)',
	'\t\t\t\treturn true;',
	'\t\t\tif (Held == Key)',
	'\t\t\t\treturn false;',
	'\t\t}',
	'\t\treturn false;',
	'\t}',
	'',
	'\t// Goes to ModLoader.log when the loader exports ModLoaderSdkWarning. Looked up',
	'\t// at run time, so this DLL also loads where it does not.',
	'\tvoid LogWarning(const std::string& Message)',
	'\t{',
	'\t\tconst HMODULE Loader = GetModuleHandleW(L"StarRupture-ModLoader-Core.dll");',
	'\t\tconst auto Warn = reinterpret_cast<void (*)(const char*)>(Loader ? GetProcAddress(Loader, "ModLoaderSdkWarning") : nullptr);',
	'\t\tif (Warn)',
	'\t\t\tWarn(Message.c_str());',
	'\t\telse',
	'\t\t\tOutputDebugStringA((Message + "\\n").c_str());',
	'\t}',
	'}',
	'',
	`${MARKER} one warning per function, the first time it is not found.`,
	'void InSDKUtils::WarnMissingFunction(const char* ClassName, const char* FuncName)',
	'{',
	'\tstatic volatile LONG64 Warned[1024];',
	'\tif (IsFirstWarning(Warned, ClassName, FuncName))',
	'\t\tLogWarning(std::string("[SDK] Function ") + ClassName + "." + FuncName + " not found, so the call does nothing.");',
	'}',
	'') + parmsSizeCheck;

// As an earlier version wrote it, when the size read was trusted without proof.
const trustedSizeCheck = lines(
	`${MARKER} ProcessEvent copies as many bytes of parameters as the game's`,
	"// function declares, which may not be what was compiled for.",
	'bool InSDKUtils::HasExpectedParmsSize(const UFunction* Function, size_t Expected, const char* ClassName, const char* FuncName)',
	'{',
	'\t// UFunction::ParmsSize, which the dump leaves in padding.',
	'\tconst uint16 ParmsSize = *reinterpret_cast<const uint16*>(&Function->Pad_B4[2]);',
	'\tif (ParmsSize == Expected)',
	'\t\treturn true;',
	'',
	'\tstatic volatile LONG64 Warned[1024];',
	'\tif (IsFirstWarning(Warned, ClassName, FuncName))',
	'\t{',
	'\t\tLogWarning(std::string("[SDK] Function ") + ClassName + "." + FuncName + " takes " +',
	'\t\t\tstd::to_string(ParmsSize) + " bytes of parameters in this game, not the " + std::to_string(Expected) +',
	'\t\t\t" the SDK was built for.");',
	'\t}',
	'\treturn false;',
	'}',
	'',
	'');

// The state of the size read, as an earlier version wrote it: one function
// without a size was enough to keep trying.
const retryingState = lines(
	'\t// True once three engine functions, whose parameter sizes the engine\'s types',
	'\t// fix, have read right. They are found by walking the objects: a wrapper or a',
	'\t// name made from text would come back here. While one is not there to read,',
	'\t// this tries again at most once a second.',
	'\tbool IsParmsSizeProven()',
	'\t{',
	'\t\tif (!InSDKUtils::ParmsSizeProof && GetTickCount64() >= static_cast<uint64>(InSDKUtils::ParmsSizeRetryAt))',
	'\t\t{',
	'\t\t\tconst struct { const char* Class; const char* Function; uint16 Size; } Known[] = {',
	'\t\t\t\t{ "KismetMathLibrary", "Add_IntInt", 12 },',
	'\t\t\t\t{ "KismetMathLibrary", "Add_VectorVector", 72 },',
	'\t\t\t\t{ "KismetStringLibrary", "Len", 20 },',
	'\t\t\t};',
	'\t\t\tLONG Result = 1;',
	'\t\t\tfor (const auto& Expected : Known)',
	'\t\t\t{',
	'\t\t\t\tconst UClass* Class = UObject::FindClassFast(Expected.Class);',
	'\t\t\t\tconst UFunction* Function = Class ? Class->GetFunction(Expected.Class, Expected.Function) : nullptr;',
	'\t\t\t\tconst uint16 Size = Function ? ReadParmsSize(Function) : 0;',
	'\t\t\t\tif (Size == Expected.Size)',
	'\t\t\t\t\tcontinue;',
	'\t\t\t\tResult = Size ? 2 : 0;',
	'\t\t\t\tif (Size)',
	'\t\t\t\t\tbreak;',
	'\t\t\t}',
	'\t\t\tif (Result)',
	'\t\t\t\tInterlockedCompareExchange(&InSDKUtils::ParmsSizeProof, Result, 0);',
	'\t\t\telse',
	'\t\t\t\tInterlockedExchange64(&InSDKUtils::ParmsSizeRetryAt, GetTickCount64() + 1000);',
	'\t\t}',
	'\t\treturn InSDKUtils::ParmsSizeProof == 1;',
	'\t}');

const settlingState = lines(
	'\t// The state of the size read: 0 not known yet, 1 it reads right, 2 it reads',
	"\t// wrong. It is tested on three engine functions, whose parameter sizes the",
	"\t// engine's types fix. They are found by walking the objects: a wrapper or a",
	'\t// name made from text would come back here. While one is not there to read,',
	'\t// this tries again at most once a second.',
	'\tLONG ProveParmsSize()',
	'\t{',
	'\t\tif (!InSDKUtils::ParmsSizeProof && GetTickCount64() >= static_cast<uint64>(InSDKUtils::ParmsSizeRetryAt))',
	'\t\t{',
	'\t\t\tconst struct { const char* Class; const char* Function; uint16 Size; } Known[] = {',
	'\t\t\t\t{ "KismetMathLibrary", "Add_IntInt", 12 },',
	'\t\t\t\t{ "KismetMathLibrary", "Add_VectorVector", 72 },',
	'\t\t\t\t{ "KismetStringLibrary", "Len", 20 },',
	'\t\t\t};',
	'\t\t\tLONG Result = 1;',
	'\t\t\tsize_t Zeros = 0;',
	'\t\t\tfor (const auto& Expected : Known)',
	'\t\t\t{',
	'\t\t\t\tconst UClass* Class = UObject::FindClassFast(Expected.Class);',
	'\t\t\t\tconst UFunction* Function = Class ? Class->GetFunction(Expected.Class, Expected.Function) : nullptr;',
	'\t\t\t\tconst uint16 Size = Function ? ReadParmsSize(Function) : 0;',
	'\t\t\t\tif (Size == Expected.Size)',
	'\t\t\t\t\tcontinue;',
	'\t\t\t\tResult = Size ? 2 : 0;',
	'\t\t\t\tif (Size)',
	'\t\t\t\t\tbreak;',
	'\t\t\t\tif (Function)',
	'\t\t\t\t\t++Zeros;',
	'\t\t\t}',
	'\t\t\t// All three are there and read 0, so the size is not at this offset.',
	'\t\t\tif (Zeros == std::size(Known))',
	'\t\t\t\tResult = 2;',
	'\t\t\tif (Result)',
	'\t\t\t\tInterlockedCompareExchange(&InSDKUtils::ParmsSizeProof, Result, 0);',
	'\t\t\telse',
	'\t\t\t\tInterlockedExchange64(&InSDKUtils::ParmsSizeRetryAt, GetTickCount64() + 1000);',
	'\t\t}',
	'\t\treturn InSDKUtils::ParmsSizeProof;',
	'\t}');

// What a different size does while the read is not proven, as an earlier version
// wrote it: the same line whether that was still to come or had failed.
const oneUnprovenLine = lines(
	'\tif (!IsParmsSizeProven())',
	'\t{',
	'\t\tif (!InterlockedExchange(&ParmsSizeWarned, 1))',
	'\t\t{',
	'\t\t\tLogWarning(std::string("[SDK] Parameter sizes can\'t be checked in this game, so calls are made as before. ") +',
	'\t\t\t\t"First difference: " + ClassName + "." + FuncName + " reads " + std::to_string(ParmsSize) +',
	'\t\t\t\t" bytes, not the " + std::to_string(Expected) + " the SDK was built for.");',
	'\t\t}',
	'\t\treturn true;',
	'\t}');

const unprovenLines = lines(
	'\tconst LONG Proof = ProveParmsSize();',
	'\tif (Proof != 1)',
	'\t{',
	'\t\t// One line while it is too early to tell, one once it can\'t be told.',
	'\t\tconst LONG Line = Proof ? 2 : 1;',
	'\t\tif (!(InterlockedOr(&ParmsSizeWarned, Line) & Line))',
	'\t\t{',
	'\t\t\tLogWarning(std::string(Proof',
	'\t\t\t\t? "[SDK] Parameter sizes can\'t be checked in this game, so calls are made as before. "',
	'\t\t\t\t: "[SDK] Parameter sizes aren\'t checked yet, so calls are made as before until they are. ") +',
	'\t\t\t\t"First difference: " + ClassName + "." + FuncName + " reads " + std::to_string(ParmsSize) +',
	'\t\t\t\t" bytes, not the " + std::to_string(Expected) + " the SDK was built for.");',
	'\t\t}',
	'\t\treturn true;',
	'\t}');

// ParmsSize comes from an offset the dump doesn't name, so a different size only
// skips a call once that offset has read right.
const sizeCheckSource = (state, unproven) => lines(
	`${MARKER} what this DLL knows about its reading of ParmsSize: 0 nothing`,
	'// yet, 1 it reads right, 2 it reads wrong.',
	'namespace InSDKUtils',
	'{',
	'\tvolatile LONG ParmsSizeProof;',
	'\tvolatile LONG ParmsSizeWarned;',
	'\tvolatile LONG64 ParmsSizeRetryAt;',
	'}',
	'',
	`${MARKER} support for the parameter size check.`,
	'namespace',
	'{',
	'\t// UFunction::ParmsSize, which the dump leaves in padding.',
	'\tuint16 ReadParmsSize(const UFunction* Function)',
	'\t{',
	'\t\treturn *reinterpret_cast<const uint16*>(&Function->Pad_B4[2]);',
	'\t}',
	'') + state + lines(
	'}',
	'',
	`${MARKER} ProcessEvent copies as many bytes of parameters as the game's`,
	"// function declares, which may not be what was compiled for.",
	'bool InSDKUtils::HasExpectedParmsSize(const UFunction* Function, size_t Expected, const char* ClassName, const char* FuncName)',
	'{',
	'\tconst uint16 ParmsSize = ReadParmsSize(Function);',
	'\tif (ParmsSize == Expected)',
	'\t\treturn true;',
		'') + unproven + lines(
	'',
	'\tstatic volatile LONG64 Warned[1024];',
	'\tif (IsFirstWarning(Warned, ClassName, FuncName))',
	'\t{',
	'\t\tLogWarning(std::string("[SDK] Function ") + ClassName + "." + FuncName + " takes " +',
	'\t\t\tstd::to_string(ParmsSize) + " bytes of parameters in this game, not the " + std::to_string(Expected) +',
	'\t\t\t" the SDK was built for, so the call does nothing.");',
	'\t}',
	'\treturn false;',
	'}',
	'',
	'');

const supportSource = supportSourceWith(sizeCheckSource(settlingState, unprovenLines));
const retryingSupportSource = supportSourceWith(sizeCheckSource(retryingState, oneUnprovenLine));

const processEventHead = lines(
	'\tvoid ProcessEvent(class UFunction* Function, void* Parms) const',
	'\t{');

const processEventBody = lines(
	'\t\tInSDKUtils::CallGameFunction(InSDKUtils::GetVirtualFunction<void(*)(const UObject*, class UFunction*, void*)>(this, Offsets::ProcessEventIdx), this, Function, Parms);',
	'\t}');

const processEventOverride = lines(
	`\t\t${MARKER} skip a missing function and the stand-in.`,
	'\t\tif (!Function || static_cast<const void*>(Function) == InSDKUtils::InertFunction)',
	'\t\t\treturn;',
	'');

const sizeCheckAnchor = lines('DUMPER7_ASSERTS_UFunction;');

const sizeCheckAssert = 'static_assert(sizeof(UFunction) <= sizeof(InSDKUtils::InertFunction), "InSDKUtils::InertFunction is smaller than UFunction");';
const earlierSizeCheck = sizeCheckAnchor + lines(
	`${MARKER} wrappers read and write UFunction members through the stand-in.`,
	sizeCheckAssert);

const sizeCheck = sizeCheckAnchor + lines(
	`${MARKER} a lookup's caller may read UFunction members through the stand-in.`,
	sizeCheckAssert);

const getWorldHead = lines(
	'class UWorld* UWorld::GetWorld()',
	'{');

const getWorldBody = lines(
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

const getWorldOverride = lines(
	`\t${MARKER} read the host's world pointer when set. It may point at null.`,
	'\tif (InSDKUtils::GWorldOverride)',
	'\t\treturn static_cast<UWorld*>(*InSDKUtils::GWorldOverride);',
	'');

const insertInBody = (file, name, head, added, body) => ({ file, name, from: head + body, to: head + added + body });

// The second "from" is a header that already has the override. "earlier" is
// what this script wrote before, replaced even though the override is present.
const lookupEdits = (sdk) => [
	{
		file: lookupFile(sdk),
		name: LOOKUP,
		from: [findFunctionHead + findFunctionBody, findFunctionHead + findFunctionOverride + findFunctionBody],
		to: byNameLookup,
	},
	{ file: `${sdk}/SDK/Basic.cpp`, name: 'lookup by name', from: findViaClass, to: findViaClass + defineByName },
];

const edits = SDKS.flatMap((sdk) => [
	{ file: `${sdk}/SDK/Basic.hpp`, name: 'declarations', from: declarationsAnchor, to: declarations },
	{ file: `${sdk}/SDK/Basic.hpp`, name: 'wrapper support', from: supportAnchor, earlier: [logOnlySupport], to: support },
	{ file: `${sdk}/SDK/Basic.hpp`, name: 'FText with no data', from: textDumped, to: textOrEmpty },
	...lookupEdits(sdk).map((edit) => ({ lookupOf: sdk, ...edit })),
	{ file: `${sdk}/SDK/Basic.cpp`, name: 'wrapper support', from: supportSourceAnchor,
		earlier: [supportSourceWith(trustedSizeCheck) + supportSourceAnchor, retryingSupportSource + supportSourceAnchor],
		to: supportSource + supportSourceAnchor },
	insertInBody(`${sdk}/SDK/CoreUObject_classes.hpp`, 'UObject::ProcessEvent', processEventHead, processEventOverride, processEventBody),
	{ file: `${sdk}/SDK/CoreUObject_classes.hpp`, name: 'UFunction size check', from: sizeCheckAnchor, earlier: [earlierSizeCheck], to: sizeCheck },
	{ file: `${sdk}/SDK/CoreUObject_functions.cpp`, name: 'lookup by text', from: byTextDumped, to: byTextIgnoringCase },
	...searches.map((edit) => ({ file: `${sdk}/SDK/CoreUObject_functions.cpp`, ...edit })),
	insertInBody(`${sdk}/SDK/Engine_functions.cpp`, 'UWorld::GetWorld', getWorldHead, getWorldOverride, getWorldBody),
]);

// Every class the headers of one SDK declare, with its name in the game and its
// bases, to tell an interface's function from the class's own.
function readClasses(dir) {
	const classes = new Map();
	for (const name of readdirSync(dir).filter((entry) => entry.endsWith('_classes.hpp'))) {
		let current;
		for (const line of readFileSync(join(dir, name), 'utf8').split(/\r?\n/)) {
			const head = /^class (?:(?:alignas|SDK_ALIGN)\([^)]*\) )?(\w+)(?: final)?(?: : (.*))?$/.exec(line);
			if (head) {
				current = { bases: [...(head[2] ?? '').matchAll(/public (\w+)/g)].map((match) => match[1]) };
				classes.set(head[1], current);
				continue;
			}
			const named = current && /STATIC_CLASS_IMPL(?:_FULLNAME)?\("([^"]*)"\)/.exec(line);
			if (named) current.gameName = named[1].split('.').pop();
		}
	}
	return classes;
}

// The base of cppClass the game calls gameName, nearest first.
function findBase(classes, cppClass, gameName) {
	const queue = [...(classes.get(cppClass)?.bases ?? [])];
	for (const base of queue) {
		if (classes.get(base)?.gameName === gameName) return base;
		queue.push(...(classes.get(base)?.bases ?? []));
	}
}

const CALL = /\bProcessEvent\(Func, /;
// A call in any spelling, to catch one the guard did not take.
const ANY_CALL = /(?:->|\.)\s*ProcessEvent\s*\(|^\s+ProcessEvent\s*\(/;
const CHECKED = /^\tclass UFunction\* Func = InSDKUtils::FindFunctionChecked\((this|AsUObject\(\)), (GetStaticName\(L"([^"]*)", FnName\))\);$/;
const BY_INTERFACE = /^\t\tFunc = AsUObject\(\)->Class->GetFunction\("([^"]*)", "([^"]*)"\);$/;
const BY_CLASS = /^\t\tFunc = (?:Static)?[Cc]lass(?:\(\))?->GetFunction\("([^"]*)", "([^"]*)"\);$/;
const RELOADABLE = /^\tclass UFunction\* Func = GetStaticFunction\((?:Static)?[Cc]lass(?:\(\))?, "([^"]*)", "([^"]*)", FuncInfo\);$/;

const PARAMS_INCLUDE = /^#include "(\w+_parameters\.hpp)"$/;

// The last parameter of every Params struct of one SDK, by offset, its return
// member and the headers that declare it, and which parameter headers each one
// includes. A struct that holds only a Blueprint's local variables has no last
// parameter.
function readParams(dir) {
	const params = new Map();
	params.includes = new Map();
	for (const name of readdirSync(dir).filter((entry) => entry.endsWith('_parameters.hpp'))) {
		let current;
		params.includes.set(name, []);
		for (const line of readFileSync(join(dir, name), 'utf8').split(/\r?\n/)) {
			const include = PARAMS_INCLUDE.exec(line)?.[1];
			if (include) params.includes.get(name).push(include);
			const head = /^struct (?:(?:alignas|SDK_ALIGN)\([^)]*\) )?(\w+) final$/.exec(line);
			if (head) {
				current = { offset: -1, headers: [...(params.get(head[1])?.headers ?? []), name] };
				params.set(head[1], current);
				continue;
			}
			const flags = current && /\/\/ 0x([0-9A-F]+)\(0x[0-9A-F]+\)\(([^()]*)\)$/.exec(line);
			if (!flags || !flags[2].split(', ').includes('Parm')) continue;
			const member = /\s(\w+)(?:\[0x[0-9A-F]+\])?(?: : \d+)?;\s*\/\//.exec(line)?.[1] ?? null;
			if (flags[2].split(', ').includes('ReturnParm')) current.returns = member;
			const offset = parseInt(flags[1], 16);
			if (offset <= current.offset) continue;
			current.offset = offset;
			current.member = member;
		}
	}
	return params;
}

// The dumper writes some wrapper files so they don't compile: a Params struct
// that another package's header declares is not included, and a body returns
// Parms.ReturnValue where the struct's return member has another name.
function repairFile(name, text, params, errors) {
	const eol = text.includes('\r\n') ? '\r\n' : '\n';
	const source = text.split(eol);
	let included;
	// The parameter headers the file has, directly or through one of them.
	const reached = () => {
		if (included) return included;
		included = new Set(source.map((line) => PARAMS_INCLUDE.exec(line)?.[1]).filter(Boolean));
		for (const header of included) {
			for (const next of params().includes.get(header) ?? []) included.add(next);
		}
		return included;
	};
	const missing = new Set();
	let struct;
	for (let i = 0; i < source.length; i++) {
		if (source[i] === '{') struct = undefined;
		const declared = /^\tParams::(\w+) Parms\{\};$/.exec(source[i])?.[1];
		if (declared) {
			struct = params().get(declared);
			if (!struct || struct.headers.some((header) => reached().has(header))) continue;
			if (struct.headers.length === 1) missing.add(struct.headers[0]);
			else errors.push(`${name}: ${declared} is declared in ${struct.headers.join(' and ')}, and neither is included`);
		} else if (struct?.returns && struct.returns !== 'ReturnValue') {
			source[i] = source[i].replace(/\bParms\.ReturnValue\b/g, `Parms.${struct.returns}`);
		}
	}
	if (missing.size) {
		const last = source.findLastIndex((line) => line.startsWith('#include '));
		source.splice(last + 1, 0, ...[...missing].sort().map((header) => `#include "${header}"`));
	}
	return source.join(eol);
}

// The size a wrapper's call was compiled for, or nothing when it can't be told.
function parmsSize(body, params) {
	const declared = body.map((line) => /^\tParams::(\w+) Parms\{\};$/.exec(line)?.[1]).filter(Boolean);
	const passed = body.some((line) => CALL.test(line) && line.includes('&Parms'));
	if (!declared.length) return passed ? undefined : '0';
	const struct = params().get(declared[0]);
	if (declared.length > 1 || !struct || struct.member === null) return;
	return struct.member ? `SDK_PARMS_SIZE(Params::${declared[0]}, ${struct.member})` : '0';
}

// Guards one wrapper body, given as lines. Returns its new lines, or a reason.
function guardWrapper(body, comment, signature, classes, params) {
	let lines_ = [...body];
	const declared = /^\/\/ Function [^.]+\.([^.]+)\./.exec(comment)?.[1];
	const owner = /(\w+)::\w+\(/.exec(signature)?.[1];
	if (!declared || !owner) return 'no function comment or class';

	let names;
	for (let i = 0; i < lines_.length && !names; i++) {
		let match;
		if ((match = CHECKED.exec(lines_[i]))) {
			const [, object, name, func] = match;
			names = [declared, func];
			let type;
			if (object !== 'this') type = 'StaticClass()';
			else if (owner.slice(1) !== declared && classes().get(owner)?.gameName !== declared) {
				const base = findBase(classes(), owner, declared);
				if (!base) return `${owner} has no base named ${declared}`;
				type = `${base}::StaticClass()`;
			}
			if (type) lines_[i] = `\tclass UFunction* Func = InSDKUtils::FindInterfaceFunction(${object}, ${type}, ${name});`;
		} else if ((match = BY_INTERFACE.exec(lines_[i]))) {
			// The object's class decides which function, so nothing is cached here.
			const [, type, func] = match;
			names = [type, func];
			if (lines_[i - 3] !== '\tstatic class UFunction* Func = nullptr;' || lines_[i - 2] !== '' || lines_[i - 1] !== '\tif (Func == nullptr)')
				return 'unexpected cache around the interface lookup';
			lines_.splice(i - 3, 4,
				'\tstatic class FName FnName;',
				`\tclass UFunction* Func = InSDKUtils::FindInterfaceFunction(AsUObject(), StaticClass(), GetStaticName(L"${func}", FnName));`);
		} else if ((match = BY_CLASS.exec(lines_[i]) ?? RELOADABLE.exec(lines_[i]))) {
			names = [match[1], match[2]];
		}
	}
	if (!names) return 'unknown lookup';
	const size = parmsSize(lines_, params);
	if (size === undefined) return 'the parameter struct is not understood';

	const calls = lines_.flatMap((line, at) => (CALL.test(line) ? [at] : []));
	if (calls.length !== 1) return `${calls.length} calls`;
	let [start] = calls;
	let end = start;
	if (lines_[start - 3] === '\tauto Flgs = Func->FunctionFlags;') {
		if (lines_[end + 2] !== '\tFunc->FunctionFlags = Flgs;') return 'flags are not put back';
		start -= 3;
		end += 2;
	}
	const block = lines_.slice(start, end + 1).map((line) => (line ? `\t${line}` : line));
	lines_.splice(start, end + 1 - start,
		`\tif (InSDKUtils::CanCall(Func, "${names[0]}", "${names[1]}", ${size}))`, '\t{', ...block, '\t}');

	const inside = start + block.length + 3;
	if (lines_.some((line, at) => line.includes('Func->Function') && (at < start || at >= inside)))
		return 'the function is read outside the call';
	return lines_;
}

// Adds an error for every call that is not inside a CanCall block.
function checkGuarded(name, source, errors) {
	let comment = '';
	let guarded = false;
	for (const line of source) {
		if (line.startsWith('// Function ')) comment = line.slice('// Function '.length);
		if (line.startsWith('\tif (InSDKUtils::CanCall(')) guarded = true;
		else if (line === '\t}') guarded = false;
		else if (!guarded && ANY_CALL.test(line)) errors.push(`${name}: ${comment}: unguarded call: ${line.trim()}`);
	}
}

// Returns the new text of one *_functions.cpp, adding what it cannot guard to errors.
function guardFile(name, text, classes, params, errors) {
	const eol = text.includes('\r\n') ? '\r\n' : '\n';
	const source = text.split(eol);
	const result = [];
	const reported = errors.length;
	let comment = '';
	for (let i = 0; i < source.length; i++) {
		result.push(source[i]);
		if (source[i].startsWith('// Function ')) comment = source[i];
		if (source[i] !== '{') continue;
		const end = source.indexOf('}', i);
		if (end === -1) continue;
		const body = source.slice(i + 1, end);
		if (body.some((line) => CALL.test(line)) && !body.some((line) => line.includes('InSDKUtils::CanCall('))) {
			const guarded = guardWrapper(body, comment, source[i - 1], classes, params);
			if (typeof guarded === 'string') {
				errors.push(`${name}:${i}: ${source[i - 1]}: ${guarded}`);
				result.push(...body);
			} else {
				result.push(...guarded);
			}
		} else {
			result.push(...body);
		}
		result.push('}');
		i = end;
	}
	if (errors.length === reported) checkGuarded(name, result, errors);
	return result.join(eol);
}

// Loads and guards every wrapper file of both SDKs that the other edits haven't
// already loaded into files.
function guardWrappers(root, files, errors) {
	for (const sdk of SDKS) {
		const dir = join(root, sdk, 'SDK');
		let names;
		try {
			names = readdirSync(dir).filter((entry) => entry.endsWith('_functions.cpp'));
		} catch {
			continue; // the edits above already report a missing SDK
		}
		let read;
		const classes = () => (read ??= readClasses(dir));
		let readStructs;
		const params = () => (readStructs ??= readParams(dir));
		for (const entry of names) {
			const name = `${sdk}/SDK/${entry}`;
			const file = files.get(name) ?? load(root, name, errors);
			if (!file) continue;
			file.text = guardFile(name, repairFile(name, file.text, params, errors), classes, params, errors);
			files.set(name, file);
		}
	}
}

function load(root, name, errors) {
	const path = join(root, name);
	let bytes;
	try {
		bytes = readFileSync(path);
	} catch (error) {
		errors.push(`${name}: cannot read (${error.code})`);
		return;
	}
	const text = bytes.toString('utf8');
	if (!Buffer.from(text, 'utf8').equals(bytes)) {
		errors.push(`${name}: not valid UTF-8`);
		return;
	}
	return { path, original: text, text, eol: text.includes('\r\n') ? '\r\n' : '\n' };
}

// Matches whole lines only: the text must begin at the start of a line.
function positions(text, part) {
	const found = [];
	for (let at = text.indexOf(part); at !== -1; at = text.indexOf(part, at + 1)) {
		if (at === 0 || text[at - 1] === '\n' || text[at - 1] === '﻿') found.push(at);
	}
	return found;
}

// Whether any source of one SDK names the lookup. The declarations this script
// adds name it in a comment, so they don't count.
function namesLookup(root, sdk) {
	const first = join(root, lookupFile(sdk));
	let paths;
	try {
		readFileSync(first);
		paths = readdirSync(join(root, sdk), { recursive: true, withFileTypes: true })
			.filter((entry) => entry.isFile() && /\.(h|hpp|inl|cpp)$/i.test(entry.name))
			.map((entry) => join(entry.parentPath, entry.name));
	} catch {
		return true; // keep the edit, so an unreadable file is reported
	}
	const added = declarations.slice(0, -declarationsAnchor.length);
	return [first, ...paths].some((path) =>
		readFileSync(path, 'utf8').replaceAll('\r\n', '\n').replace(OLD_SENTENCE, '').replace(added, '').includes(LOOKUP));
}

// Writes every file beside its target first, so a failed write changes nothing.
function replaceFiles(changed) {
	const temporary = [];
	const replaced = [];
	try {
		for (const [name, file] of changed) {
			const path = `${file.path}.runtime-overrides.tmp`;
			const handle = openSync(path, 'wx');
			temporary.push({ name, path, target: file.path });
			try {
				writeFileSync(handle, file.text, 'utf8');
			} finally {
				closeSync(handle);
			}
		}
		for (const { name, path, target } of temporary) {
			renameSync(path, target);
			replaced.push(name);
		}
	} catch (error) {
		error.replaced = replaced;
		throw error;
	} finally {
		for (const { path } of temporary) rmSync(path, { force: true });
	}
}

function apply(root) {
	const files = new Map();
	const errors = [];
	const withoutLookup = SDKS.filter((sdk) => !namesLookup(root, sdk));

	for (const edit of edits) {
		if (withoutLookup.includes(edit.lookupOf)) continue;

		let file = files.get(edit.file);
		if (!file) {
			file = load(root, edit.file, errors);
			if (!file) continue;
			file.text = file.text.replace(OLD_SENTENCE, '');
			files.set(edit.file, file);
		}

		const forms = [edit.from].flat().map((form) => form.replaceAll('\n', file.eol));
		const to = edit.to.replaceAll('\n', file.eol);
		if (positions(file.text, to).length === 1) continue;

		const find = (from) => positions(file.text, from).map((at) => ({ at, from }));
		const earlier = (edit.earlier ?? []).flatMap((form) => find(form.replaceAll('\n', file.eol)));
		const matches = earlier.length ? earlier : forms.flatMap(find);
		// An override that is present but not exactly as written here must not be applied over.
		const added = edit.to.split('\n').filter((line) => !forms[0].split(file.eol).includes(line));
		const ownMarker = added.find((line) => line.includes(MARKER)).trim();
		if (!earlier.length && file.text.includes(ownMarker)) {
			errors.push(`${edit.file}: ${edit.name}: the override is present but has been changed`);
		} else if (matches.length !== 1) {
			errors.push(`${edit.file}: ${edit.name}: expected the dumped text exactly once, found ${matches.length}. ` +
				'The anchor is missing or the dumped body has changed.');
		} else {
			const [{ at, from }] = matches;
			file.text = file.text.slice(0, at) + to + file.text.slice(at + from.length);
		}
	}

	guardWrappers(root, files, errors);

	if (errors.length) throw new Error(errors.slice(0, 20).join('\n') + (errors.length > 20 ? `\nand ${errors.length - 20} more` : ''));

	const changed = [...files].filter(([, file]) => file.text !== file.original);
	replaceFiles(changed);
	return { changed: changed.map(([name]) => name), withoutLookup };
}

const root = resolve(process.argv[2] ?? join(dirname(fileURLToPath(import.meta.url)), '..'));
try {
	const { changed, withoutLookup } = apply(root);
	console.log(changed.length ? changed.map((name) => `changed ${name}`).join('\n') : 'Runtime overrides already applied.');
	for (const sdk of withoutLookup) {
		console.log(`note: the ${sdk.toLowerCase()} dump has no ${LOOKUP}, so there is no function lookup to override.`);
	}
} catch (error) {
	const outcome = error.replaced?.length
		? `stopped after replacing ${error.replaced.join(', ')}. Run it again.`
		: 'nothing written.';
	console.error(`apply-runtime-overrides: ${outcome}\n${error.message}`);
	process.exitCode = 1;
}
