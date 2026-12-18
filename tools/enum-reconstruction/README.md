# Native enum reconstruction

This standalone tool compares generated Client or Server SDK enums with complete native enum records from the matching game PDB. It inventories every enumerator, creates a source-snapshot-bound correction plan, and applies only corrections supported by the evidence. Report-only is the default.

The tool is Python standard-library only for manifest qualification, scanning, reporting, repair, and verification. Native extraction uses the Windows x64 Visual Studio C++ toolchain and the installed DIA SDK. No DIA registration is required.

## Repeatable native evidence and plan production

`produce` is the one-command workflow for a new build. It scans the selected SDK, validates the executable/PDB pair, extracts native enum records with CodeView, uses registration-free DIA to collect native field type records, reconciles supported field anchors to the exact SDK source snapshot, and creates a report-only repair plan. It does not modify the SDK. No historical CSV inventory, use-site sidecar, or extracted field record is an input.

Prerequisites are Windows, Python 3.10 or later, Visual Studio with the C++ x64 tools and DIA SDK components, and `vswhere.exe` (installed with Visual Studio). The command discovers the latest matching Visual Studio installation and builds `NativeFieldUseSiteExtract.cpp` into `.native-tools` under the requested evidence output directory. `--vswhere` and `--dia-dll` can select a nonstandard installation. The evidence output directory must be outside both the SDK tree and contribution repository.

Set runtime paths for the matching target artifacts and a separate output directory. These example variables are intentionally generic:

```powershell
$sdkRoot = $env:CLIENT_SDK_ROOT
$executable = $env:CLIENT_EXECUTABLE
$pdb = $env:CLIENT_PDB
$evidenceDir = $env:ENUM_EVIDENCE_DIR
$buildId = $env:GAME_BUILD_ID

python src\enum_reconstruction.py produce `
  --target Client `
  --build-id $buildId `
  --sdk-root $sdkRoot `
  --executable $executable `
  --pdb $pdb `
  --output-dir $evidenceDir `
  --plain-char-mode signed
```

Run the same command with `--target Server` and that target's SDK, executable, PDB, and output directory. `produce` writes the versioned native manifest, source-bound use-site sidecar, raw native field TSV, and repair plan. Their filenames are `<Target>-NativeEvidence.v1.json`, `<Target>-UseSiteEvidence.v1.json`, `<Target>-NativeFieldUseSites.tsv`, and `<Target>-RepairPlan.v1.json`. The manifest and sidecar preserve target/build, executable and PDB SHA-256, PDB GUID/age, and complete SDK source fingerprint; they omit absolute input paths and embedded CodeView paths. Re-running production replaces artifacts only in the selected evidence directory.

Then report, apply, and verify separately:

```powershell
$plan = Join-Path $evidenceDir 'Client-RepairPlan.v1.json'
python src\enum_reconstruction.py repair --target Client --build-id $buildId --sdk-root $sdkRoot --evidence $plan --plain-char-mode signed
python src\enum_reconstruction.py repair --target Client --build-id $buildId --sdk-root $sdkRoot --evidence $plan --plain-char-mode signed --apply
python src\enum_reconstruction.py verify --target Client --build-id $buildId --sdk-root $sdkRoot --evidence $plan --plain-char-mode signed
```

Report is the default. `produce`, report-only repair, and verify do not write SDK files. Apply validates the complete plan and source snapshot before writing. A repeated apply reports `already-applied` and changes no files. Wrong PE/PDB identity, DIA validation failure, missing toolchain components, malformed or incomplete field output, and stale source evidence stop with an actionable error or defer affected datatype groups; none are silently accepted.

## Build the DIA extractor

Run from this directory in PowerShell. `vswhere` locates Visual Studio; the `amd64` DIA library is linked and loaded by absolute path at runtime.

```powershell
$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
$vs = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
$vcvars = Join-Path $vs 'Common7\Tools\VsDevCmd.bat'
$diaInclude = Join-Path $vs 'DIA SDK\include'
$diaLibrary = Join-Path $vs 'DIA SDK\lib\amd64'
New-Item -ItemType Directory -Force .\build | Out-Null
cmd /d /c "`"$vcvars`" -arch=amd64 && cl /nologo /std:c++17 /EHsc /W4 /I`"$diaInclude`" src\NativeEnumExtract.cpp /link /LIBPATH:`"$diaLibrary`" diaguids.lib advapi32.lib ole32.lib oleaut32.lib /OUT:build\NativeEnumExtract.exe"
```

The extractor validates the expected PDB GUID and age through `IDiaDataSource::loadAndValidateDataFromPdb`, using registration-free DIA loading. The manifest builder also checks the executable PE RSDS identity against the PDB and records executable/PDB SHA-256 values. Keep the executable, PDB, DIA DLL, and selected generated SDK from the same target and game build.

## Extract native evidence

Supply the exact build identifier and corresponding generated SDK root. The SDK root scopes the manifest to native enum names that could match declarations in that tree, while retaining every matching PDB record so duplicate and conflicting definitions remain visible.

```powershell
$gameRoot = $env:GAME_ROOT
python src\enum_reconstruction.py extract `
  --target Client `
  --build-id '++Earth20+Kobalt-CL-131596' `
  --executable "$gameRoot\Binaries\Win64\Client.exe" `
  --pdb "$gameRoot\Binaries\Win64\Client.pdb" `
  --dia-extractor .\build\NativeEnumExtract.exe `
  --dia-dll "$env:VSINSTALLDIR\DIA SDK\bin\amd64\msdia140.dll" `
  --sdk-root "$gameRoot\Client\SDK" `
  --output .\Client-NativeEvidence.v1.json
```

Use a separate command and output manifest for `Server`. The native evidence format is `starrupture.native-enum-evidence` schema version 1. Its deterministic content hash covers target, build ID, PE/PDB identity and hashes, DIA validation, native enum identity, completeness, underlying type, and exact signed/unsigned integer values. Integer values are serialized as decimal strings; no float conversion is used. Completeness comes from the CodeView enum record and declared versus extracted member counts.

## Qualify the complete generated tree

Qualification recursively scans `.h`, `.hpp`, `.cpp`, `.inl`, `.cc`, and `.cxx` files, except hand-maintained `Basic.hpp`, which is outside reconstruction scope. It writes one plan containing every scanned enum declaration and enumerator, candidate matching evidence, correction actions, unresolved cases, and deferred type mismatches.

```powershell
python src\enum_reconstruction.py qualify `
  --target Client `
  --build-id '++Earth20+Kobalt-CL-131596' `
  --sdk-root 'C:\path\to\Client SDK' `
  --native-manifest .\Client-NativeEvidence.v1.json `
  --use-site-evidence .\Client-UseSiteEvidence.v1.json `
  --plain-char-mode signed `
  --output .\Client-RepairPlan.v1.json
```

The `--use-site-evidence` argument is optional. Without it, datatype corrections are limited to enums with no generated source uses other than their definition and editable forward declarations. Use-site sidecars are qualification inputs; the later `repair` command needs only the validated plan.

The plan format is `starrupture.enum-reconstruction-plan` schema version 1. It records SHA-256 for every supported SDK source file (excluding `Basic.hpp`) and the full source-tree fingerprint before and after the proposed patch. It also binds to the native evidence hash and the selected plain-char target contract. Matching uses complete native records plus names, values, type shape, and corroborating identity. A candidate needs at least one exactly agreeing member name or a prefix demonstrated by three unique value/name pairs; enum-name and numerical overlap alone never qualify. Conflicting or incomplete records do not establish non-membership. `matchDiagnostics` records same-name candidates that have no agreeing member names, including whether a proven prefix justified a match.

Plan schema version 1 has additive `datatypeGroups` and `forwardDeclarationEdits` fields. A datatype group binds one complete native enum definition to its generated declaration, verified source-use scan, any unique forward declarations, and the member corrections that depend on the native base type. Groups with no generated uses can be corrected when every member is resolved. Groups with uses can be corrected only when every use maps one-to-one to exact PDB field evidence for a supported storage form. Supported forms are direct scalar enum fields with matching native and reflected sizes, proven `TEnumAsByte` scalar fields represented by `T1ByteEnum`, and single-enum `TArray` fields with the qualified default allocator and exact 16-byte x64 header contract; array elements may be direct or proven byte-backed. Any unmatched field, other property wrapper, unsupported container, helper, value expression, or callable use defers the whole group. PDB field anchors qualify storage only; they do not prove native callable signatures.

The optional use-site sidecar format is `starrupture.native-enum-use-site-evidence` schema version 1. It carries target/build, PDB GUID and age, executable and PDB hashes, exact generated source field locations and declaration text, native type-form matches, and storage sizes. Its source provenance must include the complete source-tree fingerprint and source-file count for the exact snapshot used to qualify the field anchors. The Phase 4A field ledger alone is not sufficient: anchors must be requalified against that snapshot and retained PDB field records. It must come from the same validated target/build as the enum manifest. The plan binds to its content hash. The matcher requires one-to-one agreement on source file, line, supported direct declaration, member, containing type, native field anchor, and source fingerprint; stale, duplicate, reused, missing, or incomplete anchors defer the group.

Native enums whose declared underlying type is plain `char` require an explicit target compilation contract. Use `--plain-char-mode signed` only for a target compiled with signed plain `char` (MSVC's default when `/J` is not enabled); use `unsigned` when the target uses `/J`, and leave the default `unknown` when the target configuration is not established. The tool defers datatype groups and dependent numeric corrections that require a signed plain-char interpretation unless the plan records `signed`. The selected mode is included in the plan hash and must be repeated for report, apply, and verification. This option is an explicit build-configuration attestation, not a compiler probe.

## Report, apply, and verify

`repair` is report-only unless `--apply` is supplied. The entire plan and source snapshot are validated and patched in memory before any write. Stale files, mismatched target/build, bad evidence hashes, overlapping edits, and unsupported source anchors are rejected. A second apply of the same plan is a no-op.

Every command that accepts `--sdk-root` first checks the trailing `CL-<number>` in `--build-id` against the exact numeric value in that SDK root's `build_cl.txt`. Missing or mismatched build stamps stop before evidence output or source changes.

```powershell
# Report only; no source files are written.
python src\enum_reconstruction.py repair --target Client --build-id '++Earth20+Kobalt-CL-131596' --sdk-root 'C:\path\to\Client SDK' --evidence .\Client-RepairPlan.v1.json --plain-char-mode signed

# Apply the validated plan.
python src\enum_reconstruction.py repair --target Client --build-id '++Earth20+Kobalt-CL-131596' --sdk-root 'C:\path\to\Client SDK' --evidence .\Client-RepairPlan.v1.json --plain-char-mode signed --apply

# Verify exact corrected source file hashes.
python src\enum_reconstruction.py verify --target Client --build-id '++Earth20+Kobalt-CL-131596' --sdk-root 'C:\path\to\Client SDK' --evidence .\Client-RepairPlan.v1.json --plain-char-mode signed
```

After creating both target plans, create one complete dependent-plugin review report. It lists every active removed and renamed enumerator with its enum identity, source file, prior name/value, and native name/value:

```powershell
python src\enum_reconstruction.py report `
  --client-plan .\Client-RepairPlan.v1.json `
  --server-plan .\Server-RepairPlan.v1.json `
  --output .\Client-Server-EnumeratorChanges.v1.json
```

Run qualification and apply from clean, isolated Client and Server working copies. Do not apply a plan to a tree with unrelated edits. Apply stages each output file before replacing sources, but process termination during the replacement phase can leave a partially changed tree. If that happens, discard that isolated working copy by restoring it from a fresh clean checkout/copy of the matching SDK, then rerun qualification and report-only review before applying again. Do not resume against a partially changed tree; its hashes intentionally fail the plan's source-snapshot check. Keep the original SDK untouched until the repaired copy passes verification.

The source editor changes only qualified member spans, qualified enum base-type spans, exact forward-declaration base-type spans, qualified field-storage spans, exact fully qualified reference tokens, and established `NumValues` annotations. It preserves UTF-8 BOMs and line endings, and it writes explicit values where removing an earlier implicit enumerator would otherwise change later values. It rejects ambiguous anchors and collisions. Unscoped token references that cannot be attributed safely are reported and deferred. Type changes do not use field-size annotations as a substitute for native PDB type evidence.

## Regression fixtures

Run the permanent standard-library test suite:

```powershell
python tests\test_enum_reconstruction.py
```

`fixtures\NativeEnumFixture.cpp` covers scoped/unscoped, nested, duplicate-valued, sparse, signed/unsigned boundary, flags, and explicit sentinel declarations. Its DIA evidence fixture was extracted from the compiled test PDB. `fixtures\GeneratedEnumFixture.hpp` exercises generated-only entries, incorrect names and values, missing members, comments, strings, implicit values, and source formatting. `fixtures\EnumStorageLayoutFixture.cpp` statically demonstrates how widening an enum without changing its byte-backed property representation changes the containing structure layout. It also checks the existing `T1ByteEnum` byte wrapper's size, alignment, standard-layout/trivial-copy properties, member offset, conversion behavior, and the MSVC x64 signed plain-`char` setting required by native `char` values.

Compile only these standalone fixtures and the standalone DIA utility. Do not build the generated SDK, plugins, or ModLoader as part of this tool's workflow.

## Accepted CL-131596 validation

The accepted Phase 5 evidence produced these reconstruction results:

| Target | Matched native enums | Generated-only members removed | Datatype corrections | Deferred datatype groups | Field-storage edits | Numeric corrections applied / deferred |
|---|---:|---:|---:|---:|---:|---:|
| Client | 2,350 | 2,017 | 472 | 86 | 241 | 11 / 4 |
| Server | 2,351 | 2,018 | 473 | 86 | 241 | 11 / 4 |

The original PR baseline had 41 permanent Python regression tests. The review follow-up adds coverage for conservative name qualification, `Basic.hpp` exclusion, build-stamp rejection, signed-char type decoding, complete target reports, and a fresh second qualification pass against a corrected SDK. Repeated application remains separately checked as idempotent. The CL-131596 totals below are the original pre-review qualification and must be regenerated with the strengthened matcher before integration. Under the signed plain-char MSVC configuration, both previously reconstructed `SDK.hpp` aggregators compiled successfully, including active layout assertions. Generated function implementation compilation succeeded for 773 of 778 Client translation units and 633 of 708 Server translation units. All five failing Client units were also compiled against the original inputs; four representative failing Server units were compiled against the originals. In both targets, every failing implementation file and its paired parameter header were unchanged from the original SDK inputs. The failures were pre-existing generated function/parameter declaration inconsistencies; no reconstruction-induced compilation blocker was identified. Full SDK compilation therefore did not pass.

Two out-of-range enum warning locations remain per target: `AuNotification_structs.hpp:20` and `InterchangeNodes_structs.hpp:339`. These correspond to deferred numeric corrections and were not altered to silence warnings.

For SDK generation integration, run `produce` separately for Client and Server after generating each target, review the report, then apply and verify the resulting plan before packaging or publishing the reconstructed SDK. Keep evidence outside the SDK and contribution trees. This contribution does not change repository generation workflows; maintainers can integrate the documented commands after review.

## Safety boundaries

- Artificial membership is determined from complete matching native definitions, never from sentinel names or numeric ranges.
- Proven generated-only members are removed; explicitly native members remain.
- Proven names and values are repaired only when source references and retained underlying types permit it.
- Missing native members are restored only with complete membership, exact values, an unambiguous identifier, and retained-type representability.
- Native underlying-type differences are changed only for complete groups whose uses are either absent or fully qualified by direct same-size PDB field evidence and exact `TEnumAsByte<enum E...>` field evidence. Proven byte-backed fields are rewritten to the SDK's `T1ByteEnum<E>` wrapper, while direct fields remain direct. Exact single-enum `TArray` fields are supported only when retained PDB evidence establishes exactly `TSizedDefaultAllocator<32>` and a 16-byte x64 outer header matching the SDK `TArray`; direct elements remain direct and `TEnumAsByte` elements use `TArray<T1ByteEnum<E>>`. Numeric values in the group are corrected against the native type at the same time. Any unresolved member or additional use defers the entire group.
- Other containers (including maps and sets), fixed arrays, helper and ordinary value expressions, reflected-parameter buffers, and native callable interfaces remain deferred unless every use has a supported exact disposition. A `TEnumAsByte` anchor is accepted only for an exact supported direct scalar or single-enum `TArray` declaration whose owner, member, offset, native wrapper form and storage contract agree. Equal outer `sizeof` or reflected parameter-buffer size alone is insufficient.
- Unmatched, conflicting, ambiguous, incomplete, and reflection-only declarations remain untouched and are reported. An unmatched enum is not presumed Blueprint-defined.
- The evidence manifest avoids reopening the PDB during qualification and repair. Extract a new manifest for each validated target/build pair.

No build-specific manifest, full SDK copy, PDB, game executable, or plugin material belongs in this directory's contribution. CI or generation-workflow integration should be proposed separately after maintainer review; this tool does not alter existing workflows.

